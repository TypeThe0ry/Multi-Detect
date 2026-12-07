"""Opt-in fault windows for the disposable X1 SITL collector."""
from __future__ import annotations

import hashlib
import json
import math
import re
import subprocess
import time
from types import SimpleNamespace
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import nullcontext
from dataclasses import asdict, replace
from pathlib import Path
from threading import Event, Lock, Thread

from multidetect.autonomy.serialization import canonical_sha256
from multidetect.autonomy.x1_contingency_replay import Fault, load_faults
from multidetect.autonomy.x1_mission import X1PlanError
from multidetect.autonomy.x1_mission_first import Quality
from multidetect.autonomy.x1_motion_proof import MissionFirstFrame
from multidetect.autonomy.x1_sitl_policy import RETASK_EVENT_PROFILE_ID, RETASK_EVENT_WATCHDOG_MARGIN_S
from multidetect.autonomy.x1_wind_estimate import WindEstimator, WindReading
from multidetect.px4_mission import PX4_AUTOPILOT_COMPONENT_ID

from .x1_live_clearance import MOTION_SAMPLE_MAX_AGE_MS
from .x1_native_handoff import AUTO_LOITER, AUTO_RTL, NativeHandoffPort, RouteWriteGate, px4_mode
from .x1_orin_emu import DEVICE as ORIN_EMU_DEVICE
from .x1_retask import AirborneRouteSlot
from .x1_scenario_observation import project_target_found
from .x1_sitl_fence import GF_ACTION_RTL, SitlFenceMission

# A hold re-request must reach Altair and come back within the 3 s decision
# deadline before the proven residence bound runs out.
HOLD_REVALIDATION_LEAD_MS = 10_000
NATIVE_LANDING_TIMEOUT_S = 900.0
_DISPATCHED = frozenset({"accepted_unconfirmed", "sent_unconfirmed"})

SUPPORTED = frozenset({"wind_step", "battery_drop", "link_loss", "target_lost", "target_found", "terrain_conflict", "no_fly"})
MECHANISM = {
    "wind_step": "gazebo_wind_cmd", "battery_drop": "px4_battery_simulator",
    "link_loss": "collector_gcs_heartbeat_gate", "target_lost": "target_observation_mask",
    "target_found": "injected_target_detection", "terrain_conflict": "forward_dem_offset",
    "no_fly": "px4_exclusion_geofence",
}


HOME_RECORD_HEARTBEAT_MAX_AGE_MS = 1500
# --goal-mode only: how long the X1 executor may take to send its own native return before the goal backstop does.
GOAL_RETURN_GRACE_S = 8.0
GOAL_OBSERVATION_RADIUS_DEFAULT_M = 65.0  # the loiter_observe radius in the retask menu example; used when the menu gives none


def heartbeat_max_age_ms(motion, scoped_retask, step_boundary=False):
    """PX4 emits HEARTBEAT at 1 Hz, so a 500 ms bound drops the mode readback in about half of ticks.

    The MC battery scope accepts 1500 ms on every tick. The scoped FW retask scope accepts it only
    on a step-boundary tick, the single frame where the retask offer must be produced and which
    cannot wait for the next heartbeat. EXTENDED_SYS_STATE and position bounds are unchanged.
    """
    if getattr(motion, "mc_battery", False) or (scoped_retask is not None and step_boundary is True):
        return 1500
    return MOTION_SAMPLE_MAX_AGE_MS


def load_schedule(path: Path, kinds=()) -> tuple[Fault, ...]:
    requested = set(kinds)
    faults = load_faults(path, allow_sitl=True)
    selected = requested if requested else {fault.kind for fault in faults}
    if not selected or selected - SUPPORTED:
        raise ValueError(f"select supported SITL faults explicitly: {sorted(selected - SUPPORTED)}")
    if "no_fly" in selected and "no_fly" not in requested:
        raise ValueError("select no_fly explicitly with --inject-fault no_fly")
    if selected - {fault.kind for fault in faults}:
        raise ValueError("requested SITL fault is absent from scenario JSON")
    result = tuple(fault for fault in faults if fault.kind in selected)
    for fault in result:
        if fault.kind == "battery_drop" and (not 0 <= fault.values["pct"] < 100
                                              or fault.end_ms - fault.at_ms < 1500):
            raise ValueError("battery drop requires pct < 100 and at least 1500 sim-ms")
        if fault.kind == "terrain_conflict" and fault.values["clearance_m"] >= 0:
            raise ValueError("terrain conflict requires negative clearance")
    return result


def schedule_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _wind_target(values):
    return values["east_mps"], values["north_mps"], -values["down_mps"]


class _WindRamp:
    PUBLISH_INTERVAL_MS = 100

    def __init__(self, index, fault, baseline, started_boot_ms):
        self.index = index
        self.fault = fault
        self.duration = fault.values["ramp_ms"]
        self.started_boot_ms = started_boot_ms
        self.parameters = {"ramp_ms": self.duration, "publish_interval_ms": self.PUBLISH_INTERVAL_MS,
                           "baseline_enu_mps": list(baseline), "target_enu_mps": list(_wind_target(fault.values))}
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="x1-sitl-wind")
        self.future = None
        self.phase = None
        self.last_applied = {}
        self.last_fraction = None

    def fraction(self, elapsed):
        up_ms = elapsed - self.fault.at_ms
        down_ms = elapsed - (self.fault.end_ms - self.duration)
        if down_ms >= 0:
            sample = down_ms // self.PUBLISH_INTERVAL_MS * self.PUBLISH_INTERVAL_MS
            return max(0, 1 - sample / self.duration)
        if up_ms >= self.duration:
            return 1
        return (up_ms // self.PUBLISH_INTERVAL_MS * self.PUBLISH_INTERVAL_MS) / self.duration

    def submit(self, phase, operation, clock):
        def publish():
            details = operation()
            return details, clock()

        self.phase = phase
        self.future = self.executor.submit(publish)

    def applied(self):
        return {**self.parameters, "enu_mps": None, **self.last_applied}


class ScenarioTimeline:
    """Single owner of the actuators. A half-open window missed by the clock is a failure."""

    def __init__(self, faults, clock, transport, record, *, origin_ms):
        self.clock = clock
        self.origin = self.last = origin_ms
        self.transport = transport
        self.record = record
        self.active = {}
        self.edges = sorted(
            [(offset, on, index, fault) for index, fault in enumerate(faults)
             for offset, on in ((fault.at_ms, True), (fault.end_ms, False))],
            key=lambda edge: edge[:3],
        )
        self.next_edge = 0
        self.wind_ramp = None

    def _mark(self, fault, index, phase, scheduled, **details):
        self.record({"message_type": f"scenario_{phase}", "fault": fault.kind, "fault_index": index,
                     "mechanism": MECHANISM[fault.kind], "values": dict(fault.values),
                     "scheduled_offset_ms": scheduled, "origin_boot_ms": self.origin,
                     "observed_boot_ms": self.clock(), "receive_monotonic_ns": time.monotonic_ns(), **details})

    def tick(self):
        self._poll_wind()
        if self.wind_ramp is not None and self.wind_ramp.phase == "restore":
            return  # preserve wind restore ordering at shared edges without waiting on the command
        while self.next_edge < len(self.edges):
            stamp = self.clock()
            if stamp is None or stamp < self.last:
                raise RuntimeError("X1 scenario PX4 clock missing or reset")
            self.last = stamp
            elapsed = stamp - self.origin
            offset, enabled, index, fault = self.edges[self.next_edge]
            if elapsed < offset:
                break
            self.next_edge += 1
            if enabled and elapsed >= fault.end_ms:
                self._mark(fault, index, "missed", offset)
                raise RuntimeError(f"X1 scenario window missed: {fault.kind}")
            try:
                if enabled:
                    self.active[index] = fault  # restore even after a partial write
                    if fault.kind == "wind_step" and fault.values.get("ramp_ms", 0):
                        self.wind_ramp = _WindRamp(index, fault, self.transport.wind[1], stamp)
                        self._sample_wind(elapsed, "apply")
                        continue
                    details = self.transport.apply(fault)
                    applied_stamp = self.clock()
                    if applied_stamp is None or applied_stamp < stamp or applied_stamp - self.origin >= fault.end_ms:
                        self._mark(fault, index, "missed", offset, applied=dict(details))
                        raise RuntimeError(f"X1 scenario apply exceeded its window: {fault.kind}")
                    witness = {"fence_sent_ns": details["fence_sent_ns"]} if fault.kind == "no_fly" else {}
                    self._mark(fault, index, "injected", offset, applied=dict(details), **witness)
                else:
                    if self.wind_ramp is not None and self.wind_ramp.index == index:
                        ramp = self.wind_ramp
                        if ramp.future is not None:
                            self.next_edge -= 1
                        else:
                            ramp.submit("restore", lambda: self.transport.restore(fault), self.clock)
                        return
                    self._restore(index, fault, "window_end")
            except Exception as exc:
                self._mark(fault, index, "error", offset, error=str(exc))
                raise
        if self.wind_ramp is not None and self.wind_ramp.future is None:
            self._sample_wind(self.last - self.origin, "update")

    def _sample_wind(self, elapsed, phase):
        ramp = self.wind_ramp
        fraction = ramp.fraction(elapsed)
        if fraction == ramp.last_fraction:
            return  # hold the last vector and skip obsolete samples after a slow publish
        ramp.last_fraction = fraction
        ramp.submit(phase, lambda: self.transport.apply(ramp.fault, wind_fraction=fraction), self.clock)

    def _poll_wind(self, *, wait=False):
        ramp = self.wind_ramp
        if ramp is None or ramp.future is None or (not wait and not ramp.future.done()):
            return
        fault, future = ramp.fault, ramp.future
        ramp.future = None
        offset = fault.end_ms if ramp.phase == "restore" else fault.at_ms
        try:
            details, stamp = future.result()
            ramp.last_applied = details
            if ramp.phase == "apply":
                if stamp is None or stamp < ramp.started_boot_ms or stamp - self.origin >= fault.end_ms:
                    self._mark(fault, ramp.index, "missed", offset, applied=ramp.applied())
                    raise RuntimeError(f"X1 scenario apply exceeded its window: {fault.kind}")
                self._mark(fault, ramp.index, "injected", offset, applied=ramp.applied())
            elif ramp.phase == "restore":
                self._finish_restore(ramp.index, fault, "window_end", details)
        except Exception as exc:
            self._mark(fault, ramp.index, "error", offset, error=str(exc), applied=ramp.applied())
            raise

    def _restore(self, index, fault, reason):
        details = self.transport.restore(fault)
        self._finish_restore(index, fault, reason, details)
        return details

    def _finish_restore(self, index, fault, reason, details):
        ramp = self.wind_ramp
        if ramp is not None and ramp.index == index:
            ramp.last_applied = details or ramp.last_applied
            details = ramp.applied()
            ramp.executor.shutdown(wait=False)
            self.wind_ramp = None
        del self.active[index]
        self._mark(fault, index, "restored", fault.end_ms, reason=reason, applied=dict(details))

    def close(self, *, completed=False, terminal_native_return=False):
        errors = []
        pending = self.edges[self.next_edge:]
        terminal_off = None
        if (completed and terminal_native_return and len(pending) == 1
                and not pending[0][1] and pending[0][3].kind == "battery_drop"
                and pending[0][2] in self.active
                and getattr(self.transport, "battery_cut_until_boot_exit", False)):
            stamp = self.clock()
            if stamp is not None and self.last <= stamp < self.origin + pending[0][0]:
                terminal_off = pending[0][2]
        try:
            self._poll_wind(wait=True)
        except Exception as exc:
            errors.append(f"wind_step: {exc}")
        for index, fault in reversed(tuple(self.active.items())):
            ramp = self.wind_ramp
            is_ramped_wind = ramp is not None and ramp.index == index
            # The pending write has drained. A failed cleanup publish gets one
            # bounded retry of the exact baseline, never another ramp sample.
            for _ in range(2 if is_ramped_wind else 1):
                try:
                    details = self._restore(index, fault, "episode_exit")
                    if (index == terminal_off and details.get("parameters_restored") is False
                            and details.get("recovery", {}).get("status") == "deferred_to_owned_boot_exit"):
                        self._mark(fault, index, "terminal_edge", fault.end_ms,
                                   reason="confirmed_native_return_landed_before_window_end")
                        self.next_edge += 1
                    break
                except Exception as exc:
                    details = {"applied": ramp.applied()} if is_ramped_wind else {}
                    self._mark(fault, index, "restore_error", fault.end_ms, error=str(exc), **details)
                    errors.append(f"{fault.kind}: {exc}")
        if self.wind_ramp is not None:
            self.wind_ramp.executor.shutdown()
        if completed and self.next_edge != len(self.edges):
            for offset, on, index, fault in self.edges[self.next_edge:]:
                if on:
                    self._mark(fault, index, "missed", offset, reason="episode_ended")
            errors.append("episode ended before all scheduled window edges")
        if errors:
            raise RuntimeError("X1 scenario incomplete: " + "; ".join(errors))


def wind_baseline(world_sdf):
    worlds = ET.parse(world_sdf).getroot().findall("world")
    if len(worlds) != 1:
        raise ValueError("wind injection requires one SDF world")
    world = worlds[0]
    name = world.get("name", "")
    velocity = tuple(float(x) for x in world.findtext("wind/linear_velocity", "0 0 0").split())
    if (not re.fullmatch(r"[A-Za-z0-9_-]+", name) or len(velocity) != 3
            or not all(map(math.isfinite, velocity))):
        raise ValueError("invalid SDF world name or ENU wind baseline")
    return f"/world/{name}/wind", velocity


# SITL-only: a deferred ticket opens, on a serial boundary tick (the only ticks with verified v2 evidence), when at
# most this much of the route is left before the retask boundary, so cruise reaches that boundary inside the
# ticket window (RETASK_DEFERRED_DECISION_MS).
DEFERRED_OPEN_WITHIN_M = 460.0
DEFERRED_OPEN_ROUTE_WINDOW = "remaining_route_window"
DEFERRED_OPEN_FINAL_FW_LEG = "final_fw_leg_start"


def deferred_open_timing(*, retask_deferred_gpu, decision_device):
    """Plain GPU keeps PR 226 timing; Orin emulation and deferred CPU use the original window."""
    return (DEFERRED_OPEN_FINAL_FW_LEG if retask_deferred_gpu and decision_device != ORIN_EMU_DEVICE
            else DEFERRED_OPEN_ROUTE_WINDOW)


def deferred_open_ready(legs, index, position_ne, *, open_timing):
    return (remaining_route_m(legs, index, position_ne) <= DEFERRED_OPEN_WITHIN_M
            and (open_timing != DEFERRED_OPEN_FINAL_FW_LEG or index == len(legs)))


def remaining_route_m(legs, index, position_ne):
    """Route left to the end of the last corridor leg from an FW leg index (1-based), else infinity."""
    if type(index) is not int or not 1 <= index <= len(legs):
        return math.inf
    return (math.dist(position_ne, legs[index - 1].end_ne)
            + sum(math.dist(leg.start_ne, leg.end_ne) for leg in legs[index:]))


def _no_fly_centre(values, points):
    """Distance follows the remaining waypoint polyline, not a straight ray to the last point."""
    if "along_route_m" in values:
        remaining = values["along_route_m"]
        for start, end in zip(points, points[1:]):
            length = math.dist(start, end)
            if length > 0 and remaining <= length:
                return tuple(a + (b - a) * (remaining / length) for a, b in zip(start, end, strict=True))
            remaining -= length
    else:
        centre = tuple(values["centre_ne"])
        for start, end in zip(points, points[1:]):
            dn, de = end[0] - start[0], end[1] - start[1]
            length_sq = dn * dn + de * de
            if length_sq:
                fraction = ((centre[0] - start[0]) * dn + (centre[1] - start[1]) * de) / length_sq
                if 0 <= fraction <= 1 and math.dist(centre, (start[0] + dn * fraction,
                                                              start[1] + de * fraction)) <= 1.0:
                    return centre
    raise RuntimeError("no_fly centre is not on the remaining route")


def _no_fly_observation(samples, since_ns):
    def post_apply(name):
        row = samples.get(name) or {}
        stamp = row.get("receive_monotonic_ns")
        return row if type(stamp) is int and stamp >= since_ns else {}

    fence = post_apply("FENCE_STATUS")
    status = post_apply("STATUSTEXT")
    text = status.get("text")
    if (type(fence.get("breach_status")) is int and fence["breach_status"] == 1
            and fence.get("breach_type") not in (1, 2)):  # Not a min/max altitude breach.
        value = {"message_type": "FENCE_STATUS", "breach_status": 1,
                 "breach_type": fence.get("breach_type"), "breach_count": fence.get("breach_count")}
    elif isinstance(text, str) and re.match(
            r"^\s*geo[ -]?fence(?:\s+(?:violation|breach)\b|: approaching or outside geofence\b)", text, re.I):
        value = {"message_type": "STATUSTEXT", "text": text}
    else:
        return None  # An unrelated RTL, ACK, or scheduled fence is not breach evidence.
    heartbeat = post_apply("HEARTBEAT")
    if px4_mode(heartbeat.get("custom_mode")) == AUTO_RTL:
        value["custom_mode"] = heartbeat["custom_mode"]
    return value


class NoFlyFailsafe:
    """Latch the verified PX4 no-fly transition on the MAVLink reader thread."""

    def __init__(self, peer):
        self.peer = peer
        self.fence_sent_ns = None
        self._breach = self._activation = self._hold_ns = self._rtl = None

    def observe(self, row):
        kind = row["message_type"]
        fence_sent_ns = self.fence_sent_ns
        if self._rtl is not None or fence_sent_ns is None or kind not in {"FENCE_STATUS", "STATUSTEXT", "HEARTBEAT"}:
            return
        if (row.get("_source_system"), row.get("_source_component")) != self.peer:
            return
        stamp = row.get("receive_monotonic_ns")
        if type(stamp) is not int or stamp < fence_sent_ns:
            return
        if self._breach is not None and self._breach["breach_monotonic_ns"] < fence_sent_ns:
            self._breach = self._activation = self._hold_ns = None
        text = row.get("text")
        if self._activation is None and (breach := _no_fly_observation({kind: row}, fence_sent_ns)):
            self._breach = {"breach_message_type": breach.pop("message_type"),
                            "breach_monotonic_ns": stamp, **breach}
        elif kind == "STATUSTEXT" and isinstance(text, str) and text.startswith("Failsafe activated: entering Hold"):
            if self._breach is not None and self._breach["breach_monotonic_ns"] < stamp:
                self._activation, self._hold_ns = stamp, None
        elif kind == "HEARTBEAT" and self._activation is not None and self._activation < stamp:
            mode = px4_mode(row.get("custom_mode"))
            if row.get("system_status") == 5:  # MAV_STATE_CRITICAL
                if mode == AUTO_LOITER:
                    self._hold_ns = self._hold_ns or stamp
                    return
                if mode == AUTO_RTL and self._hold_ns is not None and self._hold_ns < stamp:
                    self._rtl = {**self._breach, "fence_sent_monotonic_ns": fence_sent_ns,
                                 "failsafe_activated_monotonic_ns": self._activation,
                                 "hold_observed_monotonic_ns": self._hold_ns,
                                 "failsafe_observed_monotonic_ns": stamp,
                                 "source": "PX4 MAVLink", "source_system": self.peer[0],
                                 "source_component": self.peer[1]}
                    return
            if self._hold_ns is not None:
                # Once Hold is confirmed, a non-failsafe heartbeat breaks the sequence.
                self._activation = self._hold_ns = None

    def before(self, ownership_lost_ns):
        rtl = self._rtl
        if rtl is not None and rtl["failsafe_observed_monotonic_ns"] < ownership_lost_ns:
            return rtl
        return None


class SitlScenarioTransport:
    """A command runner bound to a collector-owned container, plus local observation gates."""

    PARAM = "/opt/px4-gazebo/bin/px4-param"

    def __init__(self, command, *, wind=None, battery_sample=None, clearance=None, link_lock=None,
                 recovery_exempt=None, battery_cut_until_boot_exit=False, fence=None, fence_centre=None):
        self.command = command
        # Returns a reason only while a confirmed native return/land-now owns the vehicle.
        self.recovery_exempt = recovery_exempt
        self.wind = wind
        self.battery_sample = battery_sample
        self.clearance = clearance
        self.link_lock = link_lock if link_lock is not None else Lock()
        self.link_suppressed = Event()
        self.target_masked = Event()
        self.target_detection = None
        self.target_first_sample = None
        self.last_look = None
        self.terrain_offset = None
        self.battery_prior = None
        self.battery_params = None
        self.battery_cut_until_boot_exit = battery_cut_until_boot_exit
        self.visible_battery_change = nullcontext
        self.wind_written = False
        self.fence = fence
        self.fence_centre = fence_centre
        self.fence_action = None
        self.fence_dirty = self.fence_upload_attempted = False

    @classmethod
    def in_container(cls, docker, container, **kwargs):
        def command(*args):
            result = subprocess.run([docker, "exec", container, *args], capture_output=True,
                                    text=True, timeout=4, check=False)
            if result.returncode:
                raise RuntimeError(f"{' '.join(args[:3])}: {result.stderr.strip() or result.stdout.strip()}")
            return result.stdout
        return cls(command, **kwargs)

    def prepare(self, faults):
        kinds = {fault.kind for fault in faults}
        if "wind_step" in kinds:
            topic, _ = self.wind
            deadline = time.monotonic() + 90.0
            while True:
                info = self.command("gz", "topic", "-i", "-t", topic)
                subscribers = info.partition("Subscribers")[2]
                if "gz.msgs.Wind" in subscribers or time.monotonic() >= deadline:
                    break
                time.sleep(2.0)
            if "gz.msgs.Wind" not in subscribers:
                raise RuntimeError(f"Gazebo WindEffects subscriber unavailable: {topic}: {info.strip()}")
        if "battery_drop" in kinds:
            drain = self._get_param("SIM_BAT_DRAIN")
            floor = self._get_param("SIM_BAT_MIN_PCT")
            if drain <= 0 or not 0 <= floor <= 100:
                raise RuntimeError("PX4 battery simulator drain or floor is unavailable")
            self.battery_params = drain, floor

        if "no_fly" in kinds:
            if self.fence is None or self.fence_centre is None:
                raise RuntimeError("no_fly requires the owned SITL fence link and route geometry")
            self.fence.verify()  # Never replace or clear a pre-existing fence.
            self.fence_action = self._get_param("GF_ACTION")
            if self.fence_action not in range(6):
                raise RuntimeError("PX4 GF_ACTION is unavailable")

    def _get_param(self, name):
        value = float(self.command(self.PARAM, "show", "-q", name).strip())
        if not math.isfinite(value):
            raise RuntimeError(f"invalid PX4 readback for {name}")
        return value

    def _set_param(self, name, value):
        self.command(self.PARAM, "set", name, format(value, ".9g"))
        if not math.isclose(self._get_param(name), value, rel_tol=1e-5, abs_tol=1e-5):
            raise RuntimeError(f"PX4 parameter readback mismatch for {name}")

    def _wind(self, enu):
        topic, _ = self.wind
        x, y, z = enu
        self.command("gz", "topic", "-t", topic, "-m", "gz.msgs.Wind", "-p",
                     f"enable_wind: true linear_velocity: {{x: {x} y: {y} z: {z}}}")
        return {"topic": topic, "enu_mps": list(enu), "readback": "publish_only"}

    def apply(self, fault, *, wind_fraction=None):
        kind, values = fault.kind, fault.values
        if kind == "wind_step":
            if wind_fraction is None:
                wind_fraction = 0 if values.get("ramp_ms", 0) else 1
            target = _wind_target(values)
            baseline = self.wind[1]
            if wind_fraction == 1:
                enu = target
            elif wind_fraction == 0:
                enu = baseline
            else:
                enu = tuple((1 - wind_fraction) * base + wind_fraction * goal
                            for base, goal in zip(baseline, target))
            self.wind_written = True
            return self._wind(enu)
        if kind == "battery_drop":
            baseline = self.battery_sample()
            if baseline is None or not values["pct"] < baseline <= 100:
                raise RuntimeError("battery drop requires a fresh native BATTERY_STATUS above the requested floor")
            self.battery_prior = baseline
            with self.visible_battery_change():
                self._set_param("SIM_BAT_MIN_PCT", values["pct"])
                self._set_param("SIM_BAT_DRAIN", 1)
            return {"floor_pct": values["pct"], "drain_s": 1, "pre_drop_pct": baseline,
                    "readback": "parameters"}
        if kind == "no_fly":
            if self.fence_action is None or self.fence_dirty:
                raise RuntimeError("no_fly fence is unprepared or already active")
            lat, lon = self.fence_centre(values)
            circle = (round(lat * 1e7), round(lon * 1e7), values["radius_m"])
            self.fence.verify()
            # Journal ownership before writes so timeline cleanup covers a partial apply.
            self.fence_dirty = True
            self._set_param("GF_ACTION", GF_ACTION_RTL)
            self.fence_upload_attempted = True
            fence_sent_ns = self.fence.upload(circle)
            self.fence.verify(circle)
            return {"centre_deg_e7": list(circle[:2]), "radius_m": circle[2], "gf_action": GF_ACTION_RTL,
                    "fence_verified": True, "fence_sent_ns": fence_sent_ns, "readback": "parameters"}
        if kind == "link_loss":
            with self.link_lock:
                self.link_suppressed.set()
            return {"gcs_heartbeat_suppressed": True}
        if kind == "target_lost":
            self.target_masked.set()
            return {"target_observations_masked": True}
        if kind == "target_found":
            self.target_detection = values
            return {"target_report_injected": True}
        baseline = self.clearance()
        if baseline is None or not math.isfinite(baseline) or baseline < 0:
            raise RuntimeError("forward DEM needs a finite nonnegative baseline clearance")
        self.terrain_offset = baseline - values["clearance_m"]
        return {"base_clearance_m": baseline, "elevation_offset_m": self.terrain_offset}

    def restore(self, fault):
        kind = fault.kind
        if kind == "wind_step" and self.wind_written:
            result = self._wind(self.wind[1])
            self.wind_written = False
            return result
        if kind == "battery_drop" and self.battery_prior is not None:
            if self.battery_cut_until_boot_exit:
                self.battery_prior = None
                return {"recovery": {"status": "deferred_to_owned_boot_exit"}, "parameters_restored": False}
            with self.visible_battery_change():
                drain, floor = self.battery_params
                self._set_param("SIM_BAT_DRAIN", drain)
                # Refill the simulated pack to the captured percentage before removing
                # the temporary floor. The native low-battery mode may remain latched.
                recovery = {"status": "observed", "expected_min_pct": self.battery_prior - 1}
                try:
                    self._set_param("SIM_BAT_MIN_PCT", self.battery_prior)
                    deadline = time.monotonic() + 8
                    while time.monotonic() < deadline:
                        sample = self.battery_sample()
                        if sample is not None and sample >= self.battery_prior - 1:
                            break
                        time.sleep(0.05)
                    else:
                        # The check guards a resumed route. A confirmed native return or
                        # land-now never resumes it, so record why it was not applied.
                        reason = self.recovery_exempt() if self.recovery_exempt is not None else None
                        if reason is None:
                            raise RuntimeError("PX4 battery percentage recovery was not observed")
                        recovery = {**recovery, "status": "not_applicable", "reason": reason}
                finally:
                    self._set_param("SIM_BAT_MIN_PCT", floor)
                self.battery_prior = None
                return {"floor_pct": floor, "drain_s": drain, "observed_recovery_pct": sample, "recovery": recovery}
        if kind == "no_fly" and self.fence_dirty:
            # Restore the action even when fence clear could not be verified.
            try:
                if self.fence_upload_attempted:
                    self.fence.clear()
                    self.fence_upload_attempted = False
            finally:
                self._set_param("GF_ACTION", self.fence_action)
            self.fence_dirty = False
            return {"fence_count": 0, "gf_action": self.fence_action, "readback": "parameters"}
        if kind == "link_loss":
            with self.link_lock:
                self.link_suppressed.clear()
            return {"gcs_heartbeat_suppressed": False}
        if kind == "target_lost":
            self.target_masked.clear()
            return {"target_observations_masked": False}
        if kind == "target_found":
            self.target_detection = None
            return {"target_report_injected": False}
        if kind == "terrain_conflict":
            self.terrain_offset = None
            return {"elevation_offset_m": 0}
        return {}

    def target_observation(self, observation):
        return {"visible": False, "track_state": "lost"} if self.target_masked.is_set() else observation

    def perception_report(self, now_ms, pose=None, sampled_ms=None):
        current = self.target_detection
        if current is None or self.target_masked.is_set():
            return None
        if pose is not None:
            # Deferred retask tickets (SITL-only, ASSUMED_SIM): look again at the same stationary injected
            # target. Identity, position estimate and error bound are the injected ones; the body-frame angles
            # are those of the current pose, and the look fails outside the camera cone. captured is this look,
            # first_seen the first successful one.
            from .x1_target_reobserve import look

            seen, facts = look(current, vehicle_wgs84_amsl=pose[0], attitude_rpy_rad=pose[1])
            self.last_look = {**facts, "sampled_ms": sampled_ms, "now_ms": now_ms}
            if seen is None:
                return None
            previous = self.target_first_sample
            if previous is None or previous[0] is not current:
                self.target_first_sample = current, now_ms
            # captured is when the pose behind this look was sampled, not when this tick ran.
            # A sample taken after this tick began is, for this tick, taken now.
            report = project_target_found(seen, observed_ms=now_ms if sampled_ms is None else min(sampled_ms, now_ms),
                                          now_ms=now_ms)
            if report is None:
                self.last_look = {**self.last_look, "reason": "stale_sample"}
            return report
        previous = self.target_first_sample
        if previous is None or previous[0] is not current:
            self.target_first_sample = current, now_ms
        return project_target_found(current, observed_ms=self.target_first_sample[1], now_ms=now_ms)

    def terrain_observation(self):
        base = self.clearance() if self.clearance is not None else None
        if base is None:
            return None
        margin = base - (self.terrain_offset or 0)
        return {"clearance_m": margin, "conflict": margin < 0}


class ScenarioWorker:
    """Keep sim-time scheduling alive during the collector's blocking primitives."""

    def __init__(self):
        self.stop = Event()
        self.timeline = None
        self.thread = None
        self.error = None

    def start(self, faults, clock, transport, record, *, origin_ms=None):
        origin = clock() if origin_ms is None else origin_ms
        if origin is None:
            raise RuntimeError("X1 scenario needs PX4 LOCAL_POSITION_NED boot time")
        self.timeline = ScenarioTimeline(faults, clock, transport, record, origin_ms=origin)
        record({"message_type": "scenario_clock_started", "origin_boot_ms": origin,
                "receive_monotonic_ns": time.monotonic_ns()})
        self.thread = Thread(target=self._run, name="x1-sitl-scenario", daemon=True)
        self.thread.start()

    def _run(self):
        try:
            while not self.stop.is_set():
                self.timeline.tick()
                self.stop.wait(0.02)
        except Exception as exc:
            self.error = exc

    def check(self):
        if self.error is not None:
            raise RuntimeError(f"X1 scenario worker failed: {self.error}") from self.error

    def close(self, *, completed=False, terminal_native_return=False):
        if self.thread is None:
            return
        self.stop.set()
        self.thread.join()
        self.thread = None
        self.timeline.close(completed=completed, terminal_native_return=terminal_native_return)
        self.check()


def wind_server_config(source, output, *, wind_relative_airspeed=False):
    """Derive the owned launch config. Keep the normal physics/sensor systems."""
    config = ET.parse(source)
    plugins = config.find("plugins")
    if plugins is None:
        raise ValueError("Gazebo server config has no plugins stanza")
    if not any(plugin.get("name") == "gz::sim::systems::WindEffects" for plugin in plugins):
        plugin = ET.SubElement(plugins, "plugin", entity_name="*", entity_type="world",
                               filename="gz-sim-wind-effects-system", name="gz::sim::systems::WindEffects")
        ET.SubElement(plugin, "force_approximation_scaling_factor").text = "0.3"
        horizontal = ET.SubElement(plugin, "horizontal")
        for axis in ("magnitude", "direction"):
            ET.SubElement(ET.SubElement(horizontal, axis), "time_for_rise").text = "0.2"
    if wind_relative_airspeed:
        matches = [plugin for plugin in plugins.findall("plugin")
                   if plugin.get("filename") == "gz-sim-air-speed-system"
                   or plugin.get("name") == "gz::sim::systems::AirSpeed"]
        if len(matches) != 1:
            raise ValueError("X1 wind airspeed requires exactly one stock AirSpeed system")
        matches[0].set("filename", "libx1_wind_airspeed.so")
        matches[0].set("name", "multidetect::x1::WindAirspeed")
    config.write(output, encoding="utf-8", xml_declaration=True)


class CollectorScenario:
    """Bridge the owned episode clock, telemetry and original compiled route to the injector."""

    # Class defaults keep partially built instances (tests use object.__new__) valid.
    no_fly_enabled = False
    fence_steps = ()
    fence_home_ne = None
    goal = None

    def __init__(self, faults, *, clearance, make_decision=None, terrain=None, motion_evidence=None,
                 cadence_steps=(), perception_tick=None, fence_steps=(), fence_home_ne=None):
        self.faults = faults
        self.clearance = clearance
        self.make_decision = make_decision
        self.terrain = terrain
        self.motion_evidence = motion_evidence
        self.perception_tick = perception_tick
        self.no_fly_enabled = any(f.kind == "no_fly" for f in faults)
        self.fence_steps = tuple(step for step in fence_steps if step.command is not None)
        self.fence_home_ne = fence_home_ne
        self.cadence_steps = tuple(cadence_steps)
        self.cadence_suffixes = tuple(
            [asdict(step) for step in self.cadence_steps[index:]] for index in range(len(self.cadence_steps))
        )
        self.worker = ScenarioWorker()
        self.decision = None
        self.heartbeat_lock = Lock()
        self.last_heartbeat_ms = None
        self.pending_events = {}
        self.processed_events = set()
        self.wind_estimator = WindEstimator(tailsitter=True)
        self.last_observed_boot_ms = None
        self.motion_boot_high_water_ms = 0
        self.last_event_index = None
        self.gimbal = None
        self.step = 0
        # Install route_gate.wrap() on the route executor link before flight.
        self.route_gate = RouteWriteGate()
        self.native = None
        self.hold = None
        self.native_failure = None
        self.goal = None
        self._seen_admission = None
        self.retask = AirborneRouteSlot()
        self._retask_entry_mode = None
        self._visible_retask_readback = False
        self._observed_detection_ms = None
        self._deferred_first_seen = None
        self._deferred_look_reason = None
        if getattr(motion_evidence, "mc_battery", False) and motion_evidence.visible_provider is not None:
            from multidetect.autonomy.x1_sitl_policy import MC_BATTERY_PROFILE_ID

            self._visible_nominal_mc = motion_evidence._visible_capability.profile_id != MC_BATTERY_PROFILE_ID
        else:
            self._visible_nominal_mc = False
        if getattr(motion_evidence, "retask_bounds", None) is not None:
            motion_evidence.stage_retask = self.retask.stage
            motion_evidence.installed_at = self.retask.installed_at

    @property
    def retask_end(self):
        return self.retask.end

    def retask_at(self, index):
        return self.retask.at(index)

    def retask_remaining_at(self, index):
        return self.retask.remaining_at(index)

    def _visible_retask_slot_matches(self, offer, route):
        from .x1_visible_retask import suffix_sha256

        return (route is not None and route.boundary == offer.boundary
                and route.revision == self.decision.revision == offer.key[3] + 1
                and (digest := suffix_sha256(route.steps)) == offer.suffix_sha256
                and route.scoped_suffix_sha256 == digest
                and route.steps[0].command == offer.steps[0].command
                and route.steps[-1].primitive == "vtol_land")

    def record_visible_retask_home(self, land_result):
        offer = getattr(self.decision, "installed_visible_retask", None)
        if offer is None:
            return
        from .x1_visible_paths import _path_observation
        from .x1_visible_retask import PRODUCER_ID, _same_generations, final_home_matches

        state = self.reader.latest_control_state()
        now = time.monotonic_ns()

        def fresh(name, max_age_ms=MOTION_SAMPLE_MAX_AGE_MS):
            return self._fresh_sample(name, max_age_ms=max_age_ms, state=state, now_ns=now)

        row = fresh("GLOBAL_POSITION_INT")
        ext = fresh("EXTENDED_SYS_STATE") or {}
        # Post-landing record only; PX4 HEARTBEAT is 1 Hz so the 500 ms bound drops the mode read about half the time.
        heartbeat = fresh("HEARTBEAT", HOME_RECORD_HEARTBEAT_MAX_AGE_MS) or {}
        point = self._motion_position(row)
        live = self.motion_evidence
        route = self.retask.installed_at(offer.boundary)
        errors = None
        if point is not None and row is not None:
            captured = live.capture_visible_proof(
                state=state, now_ns=now, boot_ms=self.clock(), point=point,
                global_boot_ms=row.get("time_boot_ms"), index=self.retask_end - 1)
            if (captured is not None and captured.capture.scope.verified()
                    and captured.constants.distance_error_m is not None
                    and _same_generations(offer.frame_stamp, captured.capture.scope.frame)):
                frame = replace(self.decision.installed_retask[1], position_ne_amsl=point,
                                revision=self.decision.revision)
                observation = _path_observation(
                    captured.capture, frame, px4_mode(heartbeat.get("custom_mode")))
                if observation is not None:
                    errors = observation[1:3]
        confirmed = (
            self._visible_retask_readback and self._visible_retask_slot_matches(offer, route)
            and errors is not None and land_result.get("status") == "landed"
            and final_home_matches(
                offer, revision=land_result.get("revision"), suffix_digest=route.scoped_suffix_sha256,
                landed_state=ext.get("landed_state"), vtol_state=ext.get("vtol_state"),
                position=point, radius_m=live.pad.radius_m - errors[0],
                elevation_error_m=live.pad.elevation_error_m - errors[1]))
        self.record({"message_type": "scenario_visible_pr2d_home", "basis": "ASSUMED_SIM",
                     "producer_id": PRODUCER_ID, "request_key": offer.key,
                     "status": "confirmed" if confirmed else "unconfirmed",
                     "position_ne_amsl": point, "receive_monotonic_ns": now,
                     "revision": getattr(route, "revision", None),
                     "suffix_sha256": getattr(route, "scoped_suffix_sha256", None),
                     "landed_state": ext.get("landed_state"), "vtol_state": ext.get("vtol_state"),
                     "receive_monotonic_ns": now})

    def deferred_gpu_boundary(self, index):
        # The ready reply can only be applied at this serial FW boundary.
        decision = self.decision
        return (getattr(decision, "retask_deferred_gpu", False)
                and decision.pending_deferred and decision.deferred_boundary == index)

    def _fresh_retask_dispatch_frame(self, index, admitted, *, gimbal_ready, expected_mode, revision):
        from multidetect.autonomy.x1_contingency_state import VTOL_STATES

        if self.native_active:
            return None
        boot_ms = self.clock()
        state = self.reader.latest_control_state()
        samples = {name: self._fresh_sample(name, state=state) or {}
                   for name in ("HEARTBEAT", "EXTENDED_SYS_STATE", "GPS_RAW_INT", "VFR_HUD")}
        heartbeat, vtol = samples["HEARTBEAT"], samples["EXTENDED_SYS_STATE"]
        base_mode = heartbeat.get("base_mode")
        mode = base_mode, heartbeat.get("custom_mode"), vtol.get("landed_state")
        vtol_state = VTOL_STATES.get(vtol.get("vtol_state"))
        if not (type(base_mode) is int and base_mode & 128 and vtol.get("landed_state") == 2
                and heartbeat.get("system_status") == 4 and type(mode[1]) is int
                and mode == expected_mode and vtol_state == admitted.vtol_state
                and self.decision.revision == revision):
            return None
        if getattr(self.motion_evidence, "corridor", None) is not None:
            now_ns = time.monotonic_ns()
            wind_samples = {name: row for name in ("WIND_COV", "ATTITUDE", "LOCAL_POSITION_NED",
                                                   "GLOBAL_POSITION_INT", "VFR_HUD", "SYS_STATUS",
                                                   "EXTENDED_SYS_STATE")
                            if (row := self._fresh_sample(name, state=state, now_ns=now_ns)) is not None}
            estimated = self.wind_estimator.update(wind_samples, now_ns=now_ns)
            wind = WindReading.from_wind_cov(wind_samples.get("WIND_COV", {}), now_ns) or estimated
            evidence_options = {"include_mission_first": True} if isinstance(admitted, MissionFirstFrame) else {}
            point, energy, remaining_time, *sidecar = self._motion_data(
                index, boot_ms, state, now_ns=now_ns, corridor_wind=wind, **evidence_options)
        else:
            point, energy, remaining_time = self._motion_data(index, boot_ms, state)
            now_ns = time.monotonic_ns()
            sidecar = []
        # A replaced frame must never inherit another fix's battery or clock evidence.
        evidence_fields = ({"mission_first_inputs": next(iter(sidecar), None)}
                           if isinstance(admitted, MissionFirstFrame) else {})
        frame = replace(admitted, frame_id=now_ns, t_ms=now_ns // 1_000_000,
                        position_ne_amsl=point, remaining_energy_wh=energy,
                        remaining_time_s=remaining_time, airspeed_mps=self._airspeed_mps(samples),
                        agl_m=self._home_height_m(state=state), retask_gimbal_ready=gimbal_ready,
                        position_ok=self._position_ok(samples, state=state), **evidence_fields)
        return frame, mode[1]

    def _deferred_gpu_commit_check(self, index, decision, admitted, offer, *, expected_mode):
        # Audit and proof building take wall time with PX4 still advancing. Check
        # the dispatch conditions on a fresh fix before changing the route slot.
        from .x1_visible_retask import reprove_scoped_dispatch

        reason = "retask_entry_changed"
        current = self._fresh_retask_dispatch_frame(
            index, admitted, gimbal_ready=admitted.retask_gimbal_ready,
            expected_mode=expected_mode, revision=admitted.revision)
        if current is not None:
            frame, custom_mode = current
            executor = self.decision.executor
            try:
                proof = reprove_scoped_dispatch(
                    self.motion_evidence, decision, frame, offer, offer.steps, custom_mode=custom_mode)
                reason = executor.envelope.veto(
                    decision, frame, proof, executor.package,
                    check_airborne_plan=executor.mission.check_airborne_plan)
            except X1PlanError as exc:
                reason = exc.code
            except (ValueError, OSError, RuntimeError):
                reason = "proof_or_envelope_error"
        if reason is not None:
            self.record({"message_type": "scenario_deferred_gpu_commit_blocked", "step_index": index,
                         "revision": admitted.revision, "reason": reason,
                         "reprove_reason": getattr(self.motion_evidence, "_last_reprove_reason", None),
                         "sweep_none": getattr(self.motion_evidence, "_last_sweep_none", None),
                         "receive_monotonic_ns": time.monotonic_ns()})
            raise X1PlanError(reason, "deferred GPU retask could not pass a fresh pre-install dispatch check")

    def check_retask_entry(self, index, *, gimbal_ready):
        """At first dispatch, prove the same suffix from fresh PX4 state or stop."""
        if not self.retask.starts_at(index):
            return
        reason = "retask_entry_changed"
        if not self.native_active and self.decision.installed_retask is not None:
            decision, admitted = self.decision.installed_retask
            current = self._fresh_retask_dispatch_frame(
                index, admitted, gimbal_ready=gimbal_ready, expected_mode=self._retask_entry_mode,
                revision=admitted.revision + 1)
            if current is not None:
                frame, custom_mode = current
                executor = self.decision.executor
                offer = getattr(self.decision, "installed_visible_retask", None)
                try:
                    steps = self.retask.remaining_at(index)
                    if offer is None:
                        proof = self.motion_evidence.reprove_installed_retask(
                            decision, frame, steps)
                    else:
                        from .x1_visible_retask import reprove_scoped_dispatch

                        proof = reprove_scoped_dispatch(
                            self.motion_evidence, decision, frame, offer, steps, custom_mode=custom_mode)
                    reason = executor.envelope.veto(
                        decision, frame, proof, executor.package,
                        check_airborne_plan=executor.mission.check_airborne_plan)
                except X1PlanError as exc:
                    reason = exc.code
                except (ValueError, OSError, RuntimeError):
                    reason = "proof_or_envelope_error"
                if reason is None:
                    if offer is None:
                        return
                    route = self.retask.installed_at(index)
                    if self._visible_retask_slot_matches(offer, route):
                        self.record({"message_type": "scenario_visible_pr2d_installed_readback",
                                     "basis": "ASSUMED_SIM",
                                     "request_key": offer.key, "revision": route.revision,
                                     "receive_monotonic_ns": time.monotonic_ns(),
                                     "suffix_sha256": route.scoped_suffix_sha256,
                                     "active_command": route.steps[0].command.to_dict(),
                                     "terminal_home_ne_amsl": offer.terminal_home_ne_amsl})
                        self._visible_retask_readback = True
                        from .x1_visible_provider import SitlVisibleProvider

                        provider = self.motion_evidence.visible_provider
                        if isinstance(provider, SitlVisibleProvider):
                            provider.revision = route.revision
                        return
                    reason = "scoped_retask_install_readback_mismatch"
        self.record({"message_type": "collector_x1_retask_dispatch_blocked", "step_index": index,
                     "revision": self.retask.at(index).revision, "reason": reason,
                     "reprove_reason": getattr(self.motion_evidence, "_last_reprove_reason", None),
                     "sweep_none": getattr(self.motion_evidence, "_last_sweep_none", None),
                     "receive_monotonic_ns": time.monotonic_ns()})
        raise RuntimeError(f"X1 retask first dispatch blocked: {reason}")

    @property
    def native_active(self):
        """True once a native action claimed the route writer. It never reopens."""
        return self.route_gate.owner is not None

    def _recovery_exempt(self):
        native = self.native
        if native is not None and native.confirmed("return", "land-now"):
            return f"vehicle_under_native_{native.action}"
        return None

    def bind(self, docker, container, world, reader, connection, record, episode_id, *, clock, visible_watchdog=None):
        from collections import deque

        self.reader, self.clock, self.record = reader, clock, record
        self._visible_runtime = docker, container, world, visible_watchdog
        # HEARTBEAT can resolve the system while pymavlink still targets all components.
        component = connection.target_component
        self.target_peer = (connection.target_system, PX4_AUTOPILOT_COMPONENT_ID if component == 0 else component)
        self.markers = deque()
        wind = wind_baseline(world) if any(f.kind == "wind_step" for f in self.faults) else None
        from multidetect.autonomy.x1_sitl_policy import MC_RETURN_57_PROFILES

        capability = getattr(self.motion_evidence, "_visible_capability", None)
        fence_options = {}
        if self.no_fly_enabled:
            if self.terrain is None or self.fence_home_ne is None or not self.fence_steps:
                raise RuntimeError("no_fly requires the compiled X1 route and DEM datum")
            self.no_fly_failsafe = NoFlyFailsafe(self.target_peer)
            fence_options = {"fence": SitlFenceMission(connection, reader, self.target_peer, self.heartbeat_lock),
                             "fence_centre": self._fence_centre}
        self.transport = SitlScenarioTransport.in_container(
            docker, container, wind=wind, battery_sample=self.battery_pct,
            clearance=lambda: self.clearance(self.step, self.reader.state.get("LOCAL_POSITION_NED")),
            link_lock=self.heartbeat_lock, recovery_exempt=self._recovery_exempt,
            battery_cut_until_boot_exit=getattr(capability, "profile_id", None) in MC_RETURN_57_PROFILES,
            **fence_options,
        )
        if self.make_decision is not None:
            from .x1_native_handoff import reader_ack_waiter
            from .x1_scenario_decision import GimbalIngress

            self.gimbal = GimbalIngress()
            extra = {}
            if getattr(connection, "mav", None) is not None:
                self.native = NativeHandoffPort(
                    connection, reader, self.route_gate, record, wait_ack=reader_ack_waiter(reader),
                    peer=self.target_peer,
                    local_from_wgs84=self.terrain.local_from_wgs84 if self.terrain is not None else None,
                )
                extra["native"] = self.native
            if getattr(self.motion_evidence, "retask_bounds", None) is not None:
                extra["replace_remaining"] = self.retask.replace_remaining
            self.decision = self.make_decision(self.gimbal, record, episode_id, self.target_peer, **extra)
            if self._visible_nominal_mc:
                self.retask.install_nominal_mc(self.decision.revision, self.decision.plan_digest, self.cadence_steps)
            if (getattr(self.decision, "scoped_retask_task", None) is not None
                    and getattr(self.motion_evidence, "corridor", None) is not None):
                self.retask.install_nominal_fw(
                    self.decision.revision, self.decision.plan_digest, self.motion_evidence.corridor.steps)

    def prepare(self):
        self.transport.prepare(self.faults)
        assumed = self.motion_evidence.assumed_sim if self.motion_evidence is not None else None
        if assumed is not None:
            for parameter, expected in assumed["parameters"].items():
                if self.transport._get_param(parameter) != expected:
                    raise RuntimeError(f"ASSUMED_SIM prearm parameter readback mismatch for {parameter}")
        from .x1_visible_provider import SitlVisibleProvider

        provider = getattr(self.motion_evidence, "visible_provider", None)
        if isinstance(provider, SitlVisibleProvider):
            docker, container, world, watchdog = self._visible_runtime
            # The sealed target fixture changes only an observation. It does not
            # actuate the simulator or affect the battery and wind generations.
            retask_event = (provider.cap.profile_id == RETASK_EVENT_PROFILE_ID
                            and tuple(f.kind for f in self.faults) == ("target_found",))
            try:
                still_air = (wind_baseline(world)[1] == (0, 0, 0)
                             and (retask_event or all(f.kind == "battery_drop" for f in self.faults)))
            except (OSError, ValueError, ET.ParseError):
                still_air = False
            runtime_margin = max(
                [bound.duration_s for bound in self.motion_evidence.native_landings.values()]
                + [sum(leg.duration_s for leg in bound.legs)
                   for bound in self.motion_evidence.native_returns.values()], default=0)
            provider.prepare(docker=docker, container=container, world=world, peer=self.target_peer,
                             command=self.transport.command, get_param=self.transport._get_param,
                             record=self.record, still_air=still_air,
                             watchdog=watchdog if (self.motion_evidence.mc_battery or retask_event) else None,
                             watchdog_margin_s=(max(runtime_margin, RETASK_EVENT_WATCHDOG_MARGIN_S)
                                                if retask_event else runtime_margin))
            self.transport.visible_battery_change = lambda: provider.battery_change(self.transport._get_param)
        fw_rtl = getattr(self.motion_evidence, "fw_rtl", None)
        if fw_rtl is not None:
            self.motion_evidence.fw_rtl_ready = False
            commits, observed = [], {}
            error = None
            try:
                out = self.transport.command("/opt/px4-gazebo/bin/px4-ver", "all")
                commits = re.findall(r"(?m)^\s*PX4 git-hash:\s*([a-f0-9]{40})\s*$", out)
                if commits == [fw_rtl.px4_commit]:
                    for key in fw_rtl.params:
                        observed[key] = self.transport._get_param(key)
                    self.motion_evidence.fw_rtl_ready = all(
                        math.isclose(observed[k], v, rel_tol=0, abs_tol=1e-6) for k, v in fw_rtl.params.items()
                    )
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                error = str(exc)
            self.record({"message_type": "scenario_fw_rtl_readback",
                         "expected_px4_commit": fw_rtl.px4_commit,
                         "observed_px4_commits": commits, "observed_parameters": observed, "error": error,
                         "verified": self.motion_evidence.fw_rtl_ready})
            if not self.motion_evidence.fw_rtl_ready:
                raise RuntimeError("FW RTL candidate PX4 commit or parameter readback mismatch")

    def _fresh_sample(self, name, max_age_ms=1500, *, state=None, now_ns=None):
        from .streams import MavlinkReader

        if state is None:
            state = self.reader.latest_control_state()
        if now_ns is None:
            now_ns = time.monotonic_ns()
        received = state.received_monotonic_ns.get(name)
        message = state.get(name)
        if received is None or message is None or not 0 <= now_ns - received <= max_age_ms * 1_000_000:
            return None
        row = MavlinkReader._mapping(message)
        system, component = self.target_peer
        if row.get("_source_system") != system or (component and row.get("_source_component") != component):
            return None
        return {**row, "message_type": name, "receive_monotonic_ns": received}

    def _fence_centre(self, values):
        from .x1_position_truth import dem_to_wgs84

        index = self.step
        if self.native_active:
            raise RuntimeError("no_fly requires the collector-owned route")
        position = self._motion_position(self._fresh_sample("GLOBAL_POSITION_INT"))
        if position is None:
            raise RuntimeError("no_fly requires a fresh PX4 position")
        steps = self.retask.remaining_at(index) or self.fence_steps[index:]
        points = [position[:2]]
        for step in steps:
            command = step.command
            if command is not None and command.kind in {"reposition", "mc_reposition"}:
                n, e = command.target_ned[:2]
                points.append((self.fence_home_ne[0] + n, self.fence_home_ne[1] + e))
        centre_ne = _no_fly_centre(values, points)
        self.fence_centre_ne = (tuple(centre_ne), float(values.get("radius_m", 0.0)))
        true_centre = dem_to_wgs84(self.terrain, centre_ne)
        if true_centre is None:
            raise RuntimeError("no_fly centre is outside the supported DEM datum")
        return true_centre

    def battery_pct(self):
        row = self._fresh_sample("BATTERY_STATUS") or {}
        pct = row.get("battery_remaining")
        return pct if row.get("id") == 0 and type(pct) is int and 0 <= pct <= 100 else None

    def start(self):
        def record(row):
            self.record(row)
            if row["message_type"] == "scenario_injected":
                if row["fault"] == "no_fly":
                    self.no_fly_failsafe.fence_sent_ns = row["fence_sent_ns"]
                self.markers.append(row)
            elif row["message_type"] == "scenario_restored" and row["fault"] == "no_fly":
                self.no_fly_failsafe.fence_sent_ns = None
        self.worker.start(self.faults, self.clock, self.transport, record)

    def heartbeat(self, send, *args):
        with self.heartbeat_lock:
            if not self.transport.link_suppressed.is_set():
                send(*args)
                self.last_heartbeat_ms = time.monotonic_ns() // 1_000_000

    def check(self):
        self.worker.check()

    def tick(self, index, gimbal, *, lifecycle=None, step_boundary=False, retask_gimbal_ready=False,
             active_mc_command=None,
             _boundary_waits=3):
        from multidetect.autonomy.x1_contingency_executor import RuntimeFrame
        from multidetect.autonomy.x1_contingency_state import VTOL_STATES

        from .x1_scenario_decision import MAVLINK_TYPES, MissionFirstAuditError

        self.check()
        self.step = index
        self.retask.enter_tick(index if step_boundary else None)
        timeline = self.worker.timeline
        if timeline is None and (lifecycle != "takeoff" or not self.cadence_steps):
            return
        if step_boundary:
            provider = getattr(self.motion_evidence, "visible_provider", None)
            if hasattr(provider, "wait_for_fresh_uorb"):
                provider.wait_for_fresh_uorb()
        boot_ms = self.clock()
        # A pending Altair reply may become ready during a paused sim frame.
        if self.decision is None and boot_ms == self.last_observed_boot_ms:
            return
        self.last_observed_boot_ms = boot_ms
        state = self.reader.latest_control_state()
        now_ns = time.monotonic_ns()
        now = now_ns // 1_000_000
        wind_types = ("ATTITUDE", "LOCAL_POSITION_NED", "GLOBAL_POSITION_INT")
        fence_types = ("FENCE_STATUS", "STATUSTEXT") if self.no_fly_enabled else ()
        samples = {name: row for name in (*MAVLINK_TYPES, *wind_types, *fence_types)
                   if (row := self._fresh_sample(name, state=state, now_ns=now_ns)) is not None}
        if self.gimbal is not None:
            self.gimbal.hold = gimbal
        estimated = self.wind_estimator.update(samples, now_ns=now_ns)
        wind_cov = WindReading.from_wind_cov(samples.get("WIND_COV", {}), now_ns)
        wind = wind_cov or estimated
        self._goal_longphase_wind(wind_cov, estimated)
        heartbeat, vtol = samples.get("HEARTBEAT", {}), samples.get("EXTENDED_SYS_STATE", {})
        sys_status, base_mode = heartbeat.get("system_status"), heartbeat.get("base_mode")
        observations = []
        # A collector-side link witness measures silence of its outgoing GCS
        # heartbeat. PX4's native reception is a separate SITL witness.
        link_age = now - self.last_heartbeat_ms if self.last_heartbeat_ms is not None else None
        if link_age is not None and link_age >= 0:
            self._observe_link(observations, link_age)
        target = self.transport.target_observation(None)
        if target is not None:
            observations.append(("target", target, "tracker"))
        terrain = self.transport.terrain_observation() if any(f.kind == "terrain_conflict" for f in self.faults) else None
        if terrain is not None:
            observations.append(("terrain", terrain, "terrain"))
        retask_enabled = getattr(self.motion_evidence, "retask_bounds", None) is not None
        scoped_retask = getattr(self.decision, "scoped_retask_task", None)
        detection_ready = any(f.kind == "target_found" for f in self.faults)
        deferred = bool(scoped_retask is not None and getattr(self.decision, "retask_deferred", False))
        open_timing = deferred_open_timing(
            retask_deferred_gpu=getattr(self.decision, "retask_deferred_gpu", False),
            decision_device=getattr(self.decision, "decision_device", None),
        ) if deferred else None
        if retask_enabled:
            # Take the one synthetic camera sample at the serial boundary at the
            # end of the admitted FW leg, within the active fault window. Early/late
            # timeouts still leave the base plan alone. No Gazebo pose or target truth is read.
            position = self._motion_position(self._fresh_sample(
                "GLOBAL_POSITION_INT", max_age_ms=MOTION_SAMPLE_MAX_AGE_MS, state=state, now_ns=now_ns))
            motion = self.motion_evidence
            scoped_corridor = motion.corridor if scoped_retask is not None else None
            detect_index = len(scoped_corridor.legs) + 1 if scoped_corridor is not None else 2
            edge = (scoped_corridor.legs[-1].end_ne if scoped_corridor is not None
                    else motion.builder.outbound[:2])
            detection_ready = (step_boundary and index == detect_index and vtol.get("vtol_state") == 4
                               and position is not None and math.dist(position[:2], edge) <= 28)
            detection_ready |= self._observed_detection_ms is not None
            if deferred and step_boundary and vtol.get("vtol_state") == 4 and position is not None:
                # From where the rest of the route to the retask boundary is short enough for one ticket
                # window, the finding is looked at, not only at the boundary.
                detection_ready |= deferred_open_ready(scoped_corridor.legs, index, position[:2],
                                                       open_timing=open_timing)
        pose, sampled = None, None
        if deferred and detection_ready:
            row = self._fresh_sample("GLOBAL_POSITION_INT", max_age_ms=MOTION_SAMPLE_MAX_AGE_MS,
                                     state=state, now_ns=now_ns)
            attitude = samples.get("ATTITUDE") or {}
            if (row is not None and all(type(row.get(k)) is int for k in ("lat", "lon", "alt"))
                    and all(type(attitude.get(k)) in (int, float) for k in ("roll", "pitch", "yaw"))):
                pose = ((row["lat"] / 1e7, row["lon"] / 1e7, row["alt"] / 1000.0),
                        (attitude["roll"], attitude["pitch"], attitude["yaw"]))
                stamps = [r.get("receive_monotonic_ns") for r in (row, attitude)]
                if all(type(v) is int for v in stamps):
                    sampled = min(stamps) // 1_000_000
                else:
                    pose = None
                    detection_ready = False
            else:
                detection_ready = False
        perception = (self.transport.perception_report(
            now, **({"pose": pose, "sampled_ms": sampled} if deferred else {})) if detection_ready else None)
        if deferred and detection_ready:
            reason = (getattr(self.transport, "last_look", None) or {}).get("reason", "no_pose") if pose is not None else "no_pose"
            if reason != self._deferred_look_reason:
                self._deferred_look_reason = reason
                self.record({"message_type": "scenario_deferred_look", "basis": "ASSUMED_SIM", "step": index,
                             "step_boundary": step_boundary, "boot_ms": boot_ms, "open_timing": open_timing,
                             **(getattr(self.transport, "last_look", None) or {}), "receive_monotonic_ns": time.monotonic_ns()})
        events = (self._new_events(samples, observations, wind, perception=perception)
                  if timeline is not None else [])
        if deferred and perception is not None:
            # The finding is first seen when its event is raised, not when the target first comes into view.
            if self._deferred_first_seen is None and any(kind == "target_found" for kind, _ in events):
                self._deferred_first_seen = now
            if self._deferred_first_seen is not None:
                perception = {**perception, "first_seen_ms": self._deferred_first_seen}
        if perception is not None and not self._target_event_active(timeline, boot_ms):
            perception = None
        if perception is not None and perception["t_ms"] != self._observed_detection_ms:
            observations.append(("target", perception["target_status"], perception["source"]))
            self._observed_detection_ms = perception["t_ms"]
        if self.decision is not None:
            motion_index, installed_sha, installed_key = self._continue_motion_context(index, lifecycle)
            evidence_kwargs = {"installed_key": installed_key} if installed_key is not None else {}
            wind_kwargs = ({"corridor_wind": wind}
                           if getattr(self.motion_evidence, "corridor", None) is not None else {})
            hold_is_current = self._hold_events(now, events)
            mission_first = getattr(self.motion_evidence, "mission_first_enabled", False)
            input_options = {"include_mission_first": True} if mission_first else {}
            point, remaining_energy_wh, remaining_time_s, *sidecar = self._motion_data(
                motion_index, boot_ms, state, now_ns=now_ns, **evidence_kwargs, **wind_kwargs, **input_options)
            vtol_state = VTOL_STATES.get(vtol.get("vtol_state"))
            hold_kwargs = {**evidence_kwargs, "point": point} if installed_key is not None else {}
            holds = (self.motion_evidence.hold_sites(motion_index, vtol_state, **hold_kwargs)
                     if motion_index is not None and self.motion_evidence is not None
                     and hasattr(self.motion_evidence, "hold_sites") else {})
            estimate = perception["detection"]["position_estimate"] if perception is not None else None
            finding = None
            if estimate is not None and self.terrain is not None:
                finding = self.terrain.local_from_wgs84(estimate["lat_deg"], estimate["lon_deg"])
            frame_type = MissionFirstFrame if mission_first else RuntimeFrame
            frame = frame_type(
                frame_id=now_ns, t_ms=now, mission_id=self.decision.mission_id,
                revision=self.decision.revision, event_id=0,
                px4_failsafe=True if sys_status in {5, 6, 8} else False if sys_status == 4 else None,
                armed_in_air=(type(base_mode) is int and bool(base_mode & 128) and vtol.get("landed_state") == 2),
                vtol_state=vtol_state, agl_m=self._home_height_m(state=state, now_ns=now_ns),
                airspeed_mps=self._airspeed_mps(samples), position_ok=self._position_ok(samples, state=state, now_ns=now_ns),
                hold_sites=holds,
                gimbal_available=gimbal is not None and not gimbal.awaiting_readback,
                position_ne_amsl=point, active_motion_index=motion_index,
                remaining_energy_wh=remaining_energy_wh, remaining_time_s=remaining_time_s,
                terrain_conflict=terrain.get("conflict") if terrain is not None else None,
                retask_boundary=step_boundary,
                retask_finding_ne=finding,
                retask_finding_error_m=estimate["error_bound_m"] if estimate is not None else None,
                retask_gimbal_ready=retask_gimbal_ready,
                installed_plan_sha256=installed_sha,
                native_hold_active=hold_is_current,
                **({"mission_first_inputs": sidecar[0]} if mission_first else {}),
            )
            event_current = hold_is_current or (
                timeline is not None and self.last_event_index is not None and boot_ms is not None
                and boot_ms - timeline.origin < self.faults[self.last_event_index].end_ms)
            # The selected wind is current or unknown, not a generic cached observation.
            mav_rows = (samples[name] for name in MAVLINK_TYPES if name != "WIND_COV" and name in samples)
            extra = {"step_boundary": step_boundary} if retask_enabled else {}
            if perception is not None:
                extra["perception"] = perception
            if scoped_retask is not None or (
                    sidecar and getattr(sidecar[0], "visible_proof", None) is not None):
                # Freeze only on a real ticket, after its exact menu and K exist.
                motion = self.motion_evidence
                owner = self.route_gate.owner
                hb_age = heartbeat_max_age_ms(motion, scoped_retask, step_boundary)
                mode_readback = self._fresh_sample("HEARTBEAT", max_age_ms=hb_age,
                                                  state=state, now_ns=now_ns) or {}

                mode_vtol = self._fresh_sample("EXTENDED_SYS_STATE", max_age_ms=MOTION_SAMPLE_MAX_AGE_MS,
                                               state=state, now_ns=now_ns) or {}

                def visible_ticket(admitted, request):
                    if admitted.position_ne_amsl is None:
                        # Use the collector's fresh position, never the provider's claimed position.
                        global_row = self._fresh_sample("GLOBAL_POSITION_INT", max_age_ms=MOTION_SAMPLE_MAX_AGE_MS,
                                                        state=state, now_ns=now_ns)
                        admitted = replace(admitted, position_ne_amsl=self._motion_position(global_row))
                    nominal = None
                    if (self._visible_nominal_mc and lifecycle is None and owner is None
                            and active_mc_command is not None):
                        nominal = self.retask.nominal_mc_progress(admitted, index, active_mc_command)
                    context = dict(
                        custom_mode=mode_readback.get("custom_mode") if (
                            VTOL_STATES.get(mode_vtol.get("vtol_state")) == admitted.vtol_state
                            and mode_vtol.get("landed_state") == 2) else None,
                        lifecycle=lifecycle,
                        route_owner=owner, native_available=self.native is not None,
                        plan_digest=self.decision.plan_digest, nominal_mc=nominal,
                        mc_retask_unavailable=(scoped_retask is None and self.motion_evidence.retask_bounds is None))
                    return self._goal_longphase_preview(admitted, lambda snapshot, **options:
                        motion.preview_visible_ticket(snapshot, request, **context, **options))

                extra["visible_ticket"] = visible_ticket
                if scoped_retask is not None:
                    from .x1_visible_retask import preview_retask

                    def visible_retask(admitted, request, reading, *, offered=None, decision=None,
                                       source_only=False):
                        if source_only:
                            # Read-only shadow proof. Neither stage nor replace the slot.
                            return offered.build_motion_proof(motion, decision, admitted)
                        writer = self.decision.executor.mission.replace_remaining
                        candidate = preview_retask(
                            motion, admitted, request, reading, task=scoped_retask,
                            route_slot=self.retask,
                            executor_supported=writer == self.retask.replace_remaining,
                            custom_mode=mode_readback.get("custom_mode") if (
                                VTOL_STATES.get(mode_vtol.get("vtol_state")) == admitted.vtol_state
                                and mode_vtol.get("landed_state") == 2) else None,
                            lifecycle=lifecycle, route_owner=owner,
                            native_available=self.native is not None,
                            plan_digest=self.decision.plan_digest, offered=offered)
                        if candidate is None and not source_only:
                            from .x1_visible_retask import retask_none_reasons

                            self.record({"message_type": "scenario_visible_pr2d_none", "basis": "ASSUMED_SIM",
                                         "request_id": request.get("request_id"),
                                         "frame_id": str(getattr(admitted, "frame_id", None)),
                                         "preview_none_line": getattr(self.motion_evidence, "_last_preview_none_line", None),
                                         "reasons": retask_none_reasons(
                                             motion, admitted, request, reading, task=scoped_retask,
                                             route_slot=self.retask, executor_supported=writer == self.retask.replace_remaining,
                                             lifecycle=lifecycle),
                                         "receive_monotonic_ns": time.monotonic_ns()})
                        if decision is None or candidate is None:
                            return candidate
                        if (not candidate.resources_reachable()
                                or candidate.suffix_sha256 != offered.suffix_sha256
                                or candidate.path.j[1] > offered.path.j[1]
                                or candidate.path.j[3] > offered.path.j[3]):
                            return None
                        proof = candidate.build_motion_proof(motion, decision, admitted)
                        if self.deferred_gpu_boundary(index):
                            self._deferred_gpu_commit_check(
                                index, decision, admitted, candidate,
                                expected_mode=(base_mode, heartbeat.get("custom_mode"), vtol.get("landed_state")))
                        if not self.retask.stage_scoped(
                                decision.plan, admitted.revision, candidate):
                            return None
                        return proof

                    extra["visible_retask"] = visible_retask
                    if deferred:
                        def visible_forecast(admitted, request, reading, preview):
                            from .x1_visible_retask import forecast_none_reasons, forecast_retask

                            writer = self.decision.executor.mission.replace_remaining
                            args = (motion, admitted, request, reading, preview)
                            kwargs = dict(task=scoped_retask, route_slot=self.retask,
                                          executor_supported=writer == self.retask.replace_remaining,
                                          lifecycle=lifecycle)
                            offer = forecast_retask(*args, **kwargs)
                            if offer is None:
                                self.record({"message_type": "scenario_deferred_forecast_none", "basis": "ASSUMED_SIM",
                                             "request_id": request.get("request_id"), "step": admitted.active_motion_index,
                                             "reasons": forecast_none_reasons(*args, **kwargs),
                                             "preview_gaps": [list(g) for g in getattr(preview, "gaps", ())],
                                             "receive_monotonic_ns": time.monotonic_ns()})
                            return offer

                        extra["visible_forecast"] = visible_forecast
                        extra["deferred_boundary"] = len(motion.corridor.legs) + 1
            cadence = {}
            if self.cadence_steps:
                cadence = {
                    "mission_progress": self._mission_progress(index, lifecycle, state, frame, now_ns=now_ns),
                    "mode": (base_mode, heartbeat.get("custom_mode"), vtol.get("landed_state")),
                    "cadence_active": frame.px4_failsafe is False and frame.armed_in_air is True,
                }
            if self.perception_tick is not None:
                self.perception_tick(self, index, samples, gimbal, boot_ms, frame.position_ok, perception=perception)
            try:
                self.decision.tick(frame, mav_rows=mav_rows, observations=observations, events=events,
                                   event_current=event_current, wind=wind, **extra, **cadence)
            except MissionFirstAuditError:
                self.route_gate.claim("mission_first_audit_loss")
                raise
            finally:
                if scoped_retask is not None:
                    self.retask.prepared = None
            if self.retask.starts_at(index) and self._retask_entry_mode is None:
                self._retask_entry_mode = base_mode, heartbeat.get("custom_mode"), vtol.get("landed_state")
            self._after_decision()
            self._goal_step(frame)
            candidate = self.decision.pending_retask if scoped_retask is not None else None
            if (_boundary_waits and step_boundary and (
                    index == 2 or (candidate is not None and candidate.boundary == index))
                    and perception is not None and event_current
                    and retask_enabled and self.retask_end is None and self.decision.future is not None
                    and frame.px4_failsafe is False and frame.armed_in_air is True):
                # A fast reply may be scheduled here. Budget one turn to drain a
                # preempted cadence call, one for the event, and one for a recorded
                # cadence follow-up, with fresh evidence.
                done, _ = wait((self.decision.future,), timeout=0.05)
                if done:
                    self.tick(index, gimbal, step_boundary=True, retask_gimbal_ready=retask_gimbal_ready,
                              _boundary_waits=_boundary_waits - 1)

    def attach_goal(self, decider=None, *, config=None, replan=None, home_ne=None, compact_reply=None,
                    observation_radius_m=None, longphase_approval=None, weather_scenario=False):
        """Opt in: observe the flight through GoalHost; done only after landing is confirmed.

        The X1 decision executor still owns every route write.  The goal layer
        mirrors its return/land-now claim as a blocker and only emits
        ``goal_complete`` once PX4 reports the native landing.
        """
        from multidetect.autonomy.goal_driver import GoalHost
        from multidetect.autonomy.goal_session import GoalConfig, GoalDecision, GoalMove, GoalSession
        from multidetect.autonomy.x1_goal_port import X1GoalPort

        self._goal_state = {}
        self.goal_home_ne = home_ne
        self.goal_observation_radius_m = observation_radius_m  # None: retask-menu loiter_observe radius, else 65 m
        started = time.monotonic()
        port = X1GoalPort(lambda: self._goal_state,
                          start_native_return=lambda reason: self.record(
                              {"message_type": "goal_return_requested", "reason": reason,
                               "receive_monotonic_ns": time.monotonic_ns()}))
        session_args = (GoalConfig(**config),) if config else ()
        if compact_reply is not None:
            if decider is not None:
                raise ValueError("attach_goal takes either decider or compact_reply")
            decider = self._compact_goal_decider(compact_reply, GoalConfig(**config) if config else GoalConfig())
        session = GoalSession(decider or (lambda obs, sess: GoalDecision(GoalMove.RETURN, "plan finished")),
                              *session_args)
        self.goal = {"host": GoalHost(port, session, replan, classify=port.classify), "port": port,
                     "wait_until": None,
                     "session": session, "started": started, "summary_written": False,
                     "fallback": None}
        if (longphase_approval is not None and not weather_scenario
                and not any(f.kind == "wind_step" for f in self.faults)):
            from .x1_goal_longphase import GoalLongPhase

            self.goal["longphase"] = GoalLongPhase.load(*longphase_approval)

    def _goal_longphase_preview(self, frame, preview):
        baseline = preview(frame)
        goal = getattr(self, "goal", None)
        if goal is not None and goal.get("longphase") is not None:
            def log_preview_fallback(exc):
                self.record({"message_type": "goal_longphase_preview_fallback",
                             "label": "goal_longphase_preview_failed",
                             "reason": f"{type(exc).__name__}: {exc}", "baseline_retained": True,
                             "receive_monotonic_ns": time.monotonic_ns()})

            row = goal["longphase"].preview_row(baseline, preview, frame, on_error=log_preview_fallback)
            if row is not None:
                goal["longphase_row"] = goal["last_longphase_row"] = row
                self.record({"message_type": "goal_return_bound", **row, "receive_monotonic_ns": time.monotonic_ns()})
        return baseline

    def _goal_longphase_wind(self, *readings):
        goal = getattr(self, "goal", None)
        if goal is not None and goal.get("longphase") is not None:
            goal.pop("longphase_row", None)
            if any(reading is not None and any(v not in (0, None) for v in reading.ned_mps) for reading in readings):
                goal["longphase"] = None  # Veto the rest of this episode.

    def _goal_longphase_summary(self):
        row = self.goal.get("last_longphase_row")
        return {"longphase_return_bound": row} if row is not None else {}

    def _goal_return_need(self, frame):
        """Return demand, reserve and time margin for this tick, each with its source.

        The executor's own recovery row (what the model saw) wins; without it a conservative,
        explicitly ASSUMED estimate from the profile is used; without enough inputs, None.
        """
        recovery = getattr(self.decision, "last_recovery", None) or {}
        q, r_row = recovery.get("q"), recovery.get("r")
        executor = getattr(self.decision, "executor", None)
        profile = getattr(getattr(executor, "envelope", None), "profile", None)
        budget = getattr(getattr(executor, "package", None), "document", {}).get("budget") if executor else None
        reserve = q[0] if q else None
        if reserve is None and profile is not None and budget is not None:
            reserve = max(budget["reserve_energy_wh"], profile.endurance.reserve_fraction * profile.endurance.battery_wh)
        reserve_t = q[1] if q else (budget["reserve_time_s"] if budget else None)
        remaining_t = getattr(frame, "remaining_time_s", None)
        result = {"reserve_energy_wh": reserve, "return_energy_wh": None, "time_margin_s": None,
                  "source": None, "basis": None}
        longphase = (getattr(self, "goal", None) or {}).get("longphase_row")
        if longphase is not None and longphase["frame_id"] == frame.frame_id:
            r_row = longphase["return_row"]
            result.update(return_energy_wh=r_row[2], source="goal_longphase_return_row", basis=longphase["basis"],
                          longphase_return_bound=longphase)
            return_t = r_row[4]
        elif r_row and r_row[2] is not None:
            result.update(return_energy_wh=r_row[2], source="executor_recovery_row", basis="recovery_row")
            return_t = r_row[4]
        else:
            return_t = None
            pose = getattr(frame, "position_ne_amsl", None)
            home = getattr(self, "goal_home_ne", None)
            height = getattr(frame, "agl_m", None)
            if profile is not None and pose is not None and home is not None and height is not None:
                from multidetect.autonomy.goal_energy import conservative_return_estimate

                state = getattr(frame, "vtol_state", None)
                mode = "fw" if str(getattr(state, "value", state)).lower() in {"fw", "fixed_wing"} else "mc"
                est = conservative_return_estimate(
                    profile, distance_m=math.dist(pose[:2], home[:2]), height_m=height, mode=mode)
                result.update(return_energy_wh=est["return_energy_wh"], source=est["estimate_source"],
                              basis=est["basis"])
                return_t = est["return_time_s"]
        if return_t is not None and remaining_t is not None and reserve_t is not None:
            result["time_margin_s"] = remaining_t - return_t - reserve_t
        return result

    def _goal_decision_latency(self, goal):
        """Request-to-reply ms of every executor decision, and whether the fallback beat a pending one."""
        latencies = [float(x) for x in getattr(self.decision, "reply_latencies_ms", ())]
        ordered = sorted(latencies)
        decide = getattr(goal["session"], "decider", None)
        goal_turns = [dict(t) for t in getattr(getattr(decide, "compact_reply", None), "latencies", ())]
        return {"goal_model_turns": goal_turns,
                "goal_model_turn_max_ms": max((t["latency_ms"] for t in goal_turns), default=None),
                "count": len(latencies), "ms": latencies, "max_ms": ordered[-1] if ordered else None,
                "median_ms": ordered[len(ordered) // 2] if ordered else None,
                "fallback_grace_s": GOAL_RETURN_GRACE_S,
                "preempted_pending_decision": bool(goal.get("preempted_pending", False)),
                "fallback_preempted_count": 1 if goal["fallback"] == "sent" and goal.get("preempted_pending") else 0,
                "replies_slower_than_grace": sum(1 for x in latencies if x > GOAL_RETURN_GRACE_S * 1000)}

    def _goal_executor_verdict(self):
        admitted = getattr(self.decision, "last_admission", None)
        if admitted is None:
            return None
        admission = admitted[0]
        return {"status": getattr(admission, "status", None), "action": getattr(admission, "action", None),
                "reason": getattr(admission, "reason", None)}

    def goal_before_landing(self):
        """Route ended while the goal is returning: no executor remains to act, so send the native return now.

        Without this the collector would land in place from wherever the route stopped and the goal layer
        would stop ticking (no landing confirmation, no goal_summary).  Same claim + RTL path and the same
        once-only guard as the grace-period backstop; a no-op unless --goal-mode is returning.
        """
        goal = getattr(self, "goal", None)
        if goal is None or goal["summary_written"] or goal["session"].phase.value != "returning":
            return False
        if self.native_active:
            return False
        goal.setdefault("return_t", time.monotonic())
        goal["route_ended"] = True
        self._goal_native_return(goal, float("inf"))
        return self.native_active

    def goal_after_landing(self, land_result):
        """The collector landed the vehicle after the route finished on its own (no goal return was needed).

        goal_complete still needs a confirmed landing; this records the plan's own landing as that
        confirmation and writes the summary with ``completion="plan_landed"``, so a goal flight that
        simply finishes its plan is not left without a result.  No-op unless --goal-mode, or when the
        summary already exists (native-return paths write it from ``_goal_step``).
        """
        goal = getattr(self, "goal", None)
        if goal is None or goal["summary_written"] or (land_result or {}).get("status") != "landed":
            return False
        from multidetect.autonomy.goal_session import GoalPhase

        session = goal["session"]
        session.phase = GoalPhase.COMPLETE
        session.log.append({"move": "return", "reason": "plan finished and landed", "forced": False,
                            "phase": session.phase.value})
        goal["port"].finish("goal_complete")
        goal["summary_written"] = True
        self.record({"message_type": "goal_summary", "status": "goal_complete", "phase": session.phase.value,
                     **self._goal_longphase_summary(),
                     "completion": "plan_landed", "decisions": session.decisions, "fallback": goal["fallback"],
                     "decision_latency": self._goal_decision_latency(goal),
                     "elapsed_s": time.monotonic() - goal["started"], "log": list(session.log),
                     "last_move": "return", "receive_monotonic_ns": time.monotonic_ns()})
        return True

    def _goal_native_return(self, goal, now):
        """Backstop: GoalSession chose RETURN but the X1 executor dispatched no return.

        Uses the executor's own verified path (route claim, then NativeHandoffPort.rtl()).
        Fires once, only after the grace period and only if no native return/land-now
        has been sent; the executor's admission verdict is logged with the request.
        """
        if goal["fallback"] is not None:
            return
        native = self.native
        if native is not None and any(row["action"] in ("return", "land-now") for row in native.history):
            return
        if now - goal["return_t"] < GOAL_RETURN_GRACE_S:
            return
        admitted = getattr(self.decision, "last_admission", None)
        verdict = None
        if admitted is not None:
            admission = admitted[0]
            verdict = {"status": getattr(admission, "status", None), "action": getattr(admission, "action", None),
                       "reason": getattr(admission, "reason", None)}
        future = getattr(self.decision, "future", None)
        goal["preempted_pending"] = bool(future is not None and not future.done())
        goal["fallback"] = "unavailable" if native is None else "sent"
        row = {"message_type": "goal_fallback_return", "grace_s": GOAL_RETURN_GRACE_S,
               "route_ended": bool(goal.get("route_ended")),
               "executor_verdict": verdict, "native_available": native is not None,
               "decision_pending_at_fallback": goal["preempted_pending"],
               "receive_monotonic_ns": time.monotonic_ns()}
        if native is not None:
            try:
                native.claim()
                receipt = native.rtl(accept_active=True)
                row["ack_ok"] = bool(getattr(receipt, "ok", False))
            except Exception as exc:  # the route claim stands; PX4 failsafe remains the floor
                goal["fallback"] = "failed"
                row["error"] = f"{type(exc).__name__}: {exc}"[:200]
        self.record(row)

    def _compact_goal_decider(self, compact_reply, config):
        """Decider that asks the model for one compact goal reply; a bad or failed reply returns."""
        from multidetect.autonomy.goal_session import GoalDecision, GoalMove
        from multidetect.autonomy.x1_compact_turn import CompactTurnError, compact_json_schema, decode_compact_goal_turn
        from multidetect.autonomy.x1_goal_action import GoalActionLimits, compact_goal_prompt

        limits = GoalActionLimits(max_wait_s=int(config.max_wait_s), degrade_scopes=tuple(config.degrade_scopes))
        prompt, schema = compact_goal_prompt(limits), compact_json_schema({}, goal_mode=True, goal_limits=limits)

        def decide(obs, session):
            try:
                raw = compact_reply(obs, session, system_prompt=prompt, response_schema=schema)
                action = decode_compact_goal_turn(raw, goal_limits=limits, audit=self.record)
            except (CompactTurnError, TimeoutError) as exc:
                return GoalDecision(GoalMove.RETURN, f"compact goal reply unusable: {exc}"[:80])
            return GoalDecision(GoalMove(action.kind), "compact goal reply", dict(action.params))

        decide.compact_reply = compact_reply
        return decide

    def _goal_zone_relation(self):
        """"inside": the uploaded no-fly circle covers the mission destination (the last repositioned target);
        "intersect": it only overlaps the observation range around that destination; None: neither is established."""
        zone = getattr(self, "fence_centre_ne", None)
        if zone is None or self.fence_home_ne is None:
            return None
        targets = [step.command.target_ned[:2] for step in self.fence_steps
                   if step.command is not None and step.command.kind in {"reposition", "mc_reposition"}]
        if not targets:
            return None
        n, e = targets[-1]
        distance = math.dist((self.fence_home_ne[0] + n, self.fence_home_ne[1] + e), zone[0])
        if distance <= zone[1]:
            return "inside"
        radius, _ = self._goal_observation_range()
        if distance <= zone[1] + radius:
            return "intersect"
        return None

    def _goal_observation_range(self):
        """(radius_m, source): explicit value, else the retask menu's loiter_observe radius, else the 65 m default.
        The range is a circle around the mission destination; FL18 text fixes only the wording, not this geometry."""
        explicit = getattr(self, "goal_observation_radius_m", None)
        if explicit is not None:
            return float(explicit), "explicit"
        menu = getattr(self.decision, "last_retask_observe_radius_m", None)
        if menu is not None:
            return float(menu), "retask_menu"
        return GOAL_OBSERVATION_RADIUS_DEFAULT_M, "default_65"

    def _goal_active_blocker(self):
        """A blocker only from a fault window that PX4/the tracker has actually shown, while it lasts."""
        timeline = self.worker.timeline
        clock = getattr(self, "clock", None)
        boot_ms = clock() if clock is not None else None
        if timeline is None or boot_ms is None:
            return None
        from multidetect.autonomy.goal_scenarios import NO_FLY_OBSERVED, NO_FLY_OBSERVATION_INTERSECT, NO_FLY_TARGET_INSIDE

        kinds = {"wind_step": ("weather", "wind_step_observed"), "target_lost": ("occluded", "target_lost_observed"),
                 "no_fly": ("no_fly", {"inside": NO_FLY_TARGET_INSIDE, "intersect": NO_FLY_OBSERVATION_INTERSECT,
                                      None: NO_FLY_OBSERVED}[self._goal_zone_relation()])}
        for index in sorted(self.processed_events):
            fault = self.faults[index]
            if fault.kind in kinds and boot_ms - timeline.origin < fault.end_ms:
                return kinds[fault.kind]
        return None

    def _goal_step(self, frame):
        goal = self.goal
        if goal is None or goal["summary_written"]:
            return
        from multidetect.autonomy.goal_session import Blocker

        native = self.native
        returning = native is not None and native.confirmed("return", "land-now")
        landed = returning and native.landed() is not None
        # PX4's own ON_GROUND report counts too, but only after the vehicle was seen airborne and the goal is returning.
        reader = getattr(self, "reader", None)
        if reader is not None:
            if getattr(frame, "armed_in_air", False) is True:
                goal["airborne"] = True
            ess = self._fresh_sample("EXTENDED_SYS_STATE", max_age_ms=2000, state=reader.latest_control_state(),
                                     now_ns=time.monotonic_ns())
            if (goal.get("airborne") and ess is not None and ess.get("landed_state") == 1
                    and goal["session"].phase.value in ("returning", "complete")):
                landed = True
        # A battery drop observed from PX4 telemetry is a real low-energy event, whatever X1 decides.
        low_event = any(self.faults[i].kind == "battery_drop" for i in self.processed_events)
        active = self._goal_active_blocker()
        # Margins use only numbers the executor itself uses: its frame energy/time, and the reserves q and the
        # return demand r that were put in front of the model.  Before the first decision request there is no
        # recovery row, so those fields stay None; nothing is substituted.
        need = self._goal_return_need(frame)
        reserve_wh, return_wh, time_margin = need["reserve_energy_wh"], need["return_energy_wh"], need["time_margin_s"]
        self._goal_state.update({
            "remaining_energy_wh": frame.remaining_energy_wh,
            "return_energy_wh": return_wh, "reserve_energy_wh": reserve_wh,
            "return_source": need["source"], "return_basis": need["basis"],
            "time_margin_s": time_margin, "route_done": self.native_active,
            "landed": landed,
            "blocker": (Blocker.LOW_ENERGY.value if returning or low_event
                        else active[0] if active else "none"),
            "blocker_detail": (f"native_{native.action}" if returning else
                               "battery_drop_observed" if low_event else active[1] if active else ""),
        })
        now = time.monotonic()
        if (goal["wait_until"] is not None and now < goal["wait_until"] and not returning and not low_event
                and goal["session"].phase.value == "waiting"):
            return  # an honoured WAIT: no new decision until wait_s has elapsed
        goal["wait_until"] = None
        goal["port"].refresh()
        decision = goal["host"].step(landed=landed)
        obs = goal["host"].last_obs
        if obs is not None and (now - goal.get("obs_t", -1e9) >= 1.0 or decision.move.value != goal.get("obs_move")):
            goal["obs_t"], goal["obs_move"] = now, decision.move.value
            self.record({"message_type": "goal_obs", "boot_ms": self.clock() if getattr(self, "clock", None) else None,
                         "plan_finished": obs.plan_finished, "blocker": obs.blocker.value,
                         "energy_margin_wh": obs.energy_margin_wh, "time_margin_s": obs.time_margin_s,
                         "remaining_energy_wh": self._goal_state.get("remaining_energy_wh"),
                         "return_energy_wh": self._goal_state.get("return_energy_wh"),
                         "reserve_energy_wh": self._goal_state.get("reserve_energy_wh"),
                         "observation_radius_m": self._goal_observation_range()[0],
                         "observation_radius_source": self._goal_observation_range()[1],
                         "return_energy_source": self._goal_state.get("return_source"),
                         "return_energy_basis": self._goal_state.get("return_basis"),
                         **({"longphase_return_bound": need["longphase_return_bound"]}
                            if "longphase_return_bound" in need else {}),
                         "battery_lower_source": "frame.remaining_energy_wh (SOC lower bound minus error, x1_live_clearance)",
                         "waits": goal["session"].waits, "degrades": goal["session"].degrades,
                         "move": decision.move.value, "reason": decision.reason,
                         "executor_reject": self._goal_executor_verdict(),
                         "receive_monotonic_ns": time.monotonic_ns()})
        if decision.move.value == "wait" and goal["session"].phase.value == "waiting":
            goal["wait_until"] = now + float(decision.params.get("wait_s", 0))
            self.record({"message_type": "goal_wait", "wait_s": decision.params.get("wait_s"),
                         "blocker": self._goal_state["blocker"], "receive_monotonic_ns": time.monotonic_ns()})
        if goal["port"].returns:
            goal.setdefault("return_t", now)
            if not landed:
                self._goal_native_return(goal, now)
        if goal["port"].finished is not None:
            goal["summary_written"] = True
            session = goal["session"]
            self.record({"message_type": "goal_summary", "status": goal["port"].finished,
                         **self._goal_longphase_summary(),
                         "phase": session.phase.value, "decisions": session.decisions,
                         "fallback": goal["fallback"],
                         "decision_latency": self._goal_decision_latency(goal),
                         "elapsed_s": time.monotonic() - goal["started"], "log": list(session.log),
                         "last_move": decision.move.value, "receive_monotonic_ns": time.monotonic_ns()})

    def _target_event_active(self, timeline, boot_ms):
        return (timeline is not None and boot_ms is not None
                and any(i in self.processed_events and fault.kind == "target_found"
                        and fault.at_ms <= boot_ms - timeline.origin < fault.end_ms
                        for i, fault in enumerate(self.faults)))

    def _mission_progress(self, index, lifecycle, state, frame, *, now_ns=None):
        from multidetect.autonomy.x1_contingency_state import mission_navigation

        # The collector executes the command-bearing steps between its takeoff and landing.
        if lifecycle == "takeoff":
            step_index = 0
        elif lifecycle == "approach":
            step_index = len(self.cadence_steps) - 1
        else:
            step_index = index + 1
        installed = self.retask.remaining_at(index) if lifecycle is None else ()
        if installed:
            remaining = installed
            step = installed[0]
            suffix_identity = [step.source_step_id for step in installed]
        else:
            step_index = min(step_index, len(self.cadence_steps) - 1)
            remaining = self.cadence_steps[step_index:]
            step = remaining[0]
            suffix_identity = self.cadence_suffixes[step_index]
        hold = self.hold
        native_action = self.native.action if self.native is not None else None
        phase = lifecycle
        if phase is None:
            if native_action in {"return", "land-now"}:
                phase = "approach"
            elif hold is not None:
                phase = "hold"
            elif (step.primitive in {"fw_transition", "back_transition"}
                  or frame.vtol_state in {"front_transition", "back_transition"}):
                phase = "transition"
            else:
                phase = "cruise" if frame.vtol_state == "fw" else "approach"
        waypoint = next((item.command.target_ned for item in remaining
                         if item.command is not None and item.command.target_ned is not None), None)
        if lifecycle == "approach":
            waypoint = (0.0, 0.0)  # Landing is at the end of the fixed MC return to home.
        local = self._fresh_sample("LOCAL_POSITION_NED", max_age_ms=MOTION_SAMPLE_MAX_AGE_MS, state=state, now_ns=now_ns)
        distance, home_distance, eta = mission_navigation(local, waypoint)
        return {"step_index": step_index, "step_id": step.source_step_id, "primitive": step.primitive,
                "phase": phase, "remaining_plan_sha256": canonical_sha256({
                    "compiled_plan_sha256": self.decision.plan_digest, "steps": suffix_identity}),
                "next_waypoint_distance_m": distance, "home_distance_m": home_distance, "eta_s": eta,
                "remaining_energy_wh": frame.remaining_energy_wh, "remaining_time_s": frame.remaining_time_s,
                "hold": {"active": hold is not None, "ref": hold["hold_ref"] if hold is not None else None,
                         "remaining_s": max(0, hold["deadline_ms"] - frame.t_ms) / 1000 if hold else None,
                         "native_action": native_action,
                         "native_status": self.native.status if self.native is not None else None}}

    def _hold_events(self, now, events):
        """Raise one revalidation event before an admitted hold's residence bound expires."""
        hold = self.hold
        if hold is None:
            return False
        if now >= hold["deadline_ms"]:
            self.hold = None
            self.native_failure = "hold_residence_expired"
            self.record({"message_type": "scenario_native_hold_expired", "hold_ref": hold["hold_ref"],
                         "deadline_ms": hold["deadline_ms"], "receive_monotonic_ns": time.monotonic_ns()})
            return False
        if not hold["revalidation_requested"] and now >= hold["deadline_ms"] - HOLD_REVALIDATION_LEAD_MS:
            hold["revalidation_requested"] = True
            events.append(("hold_revalidation", "executor"))
            self.record({"message_type": "scenario_native_hold_revalidation", "hold_ref": hold["hold_ref"],
                         "deadline_ms": hold["deadline_ms"], "receive_monotonic_ns": time.monotonic_ns()})
        return True

    def _after_decision(self):
        """Track the residence bound of a dispatched hold and advance native readback."""
        if self.native is not None:
            self.native.poll()
        admitted = getattr(self.decision, "last_admission", None)
        if admitted is None or admitted is self._seen_admission:
            return
        self._seen_admission = admitted
        admission, proof, admitted_ms, wire = admitted
        audit = getattr(getattr(self.decision, "executor", None), "last_policy_audit", None)
        if audit is not None and audit["hard"] and admission.action == "continue":
            self.route_gate.claim("mission_first_hard_veto")
            raise RuntimeError(f"X1 route stopped after mission-first HARD veto: {admission.reason}")
        if admission.status not in _DISPATCHED:
            return
        if admission.action == "loiter" and proof is not None and type(proof.required_time_s) in (int, float):
            # The executor decoded and admitted this exact wire; it names the hold.
            hold_ref = json.loads(wire)["params"]["hold_ref"]
            residence = proof.required_time_s
            if getattr(self.motion_evidence, "corridor", None) is not None:
                residence = self.motion_evidence.hold_residence_s(hold_ref)
                if residence is None:
                    self.native_failure = "hold_residence_unverified"
                    return
            self.hold = {"hold_ref": hold_ref,
                         "deadline_ms": admitted_ms + int(residence * 1000),
                         "revalidation_requested": False}
        elif admission.action in {"return", "land-now"}:
            self.hold = None

    def finish_native(self, index, *, check=lambda: None, timeout_s=NATIVE_LANDING_TIMEOUT_S,
                      sleep=time.sleep, monotonic=time.monotonic):
        """After a native claim: keep readback and decisions running until PX4 lands.

        Fails closed. An unconfirmed takeover or an expired hold is reported,
        and the vehicle is left to PX4 (its own failsafe is the floor).
        """
        if not self.native_active:
            raise RuntimeError("X1 native finish requires a claimed route writer")
        started = monotonic()
        while True:
            check()
            self.tick(index, None)
            native = self.native
            if native is None or native.pending is None:
                raise RuntimeError("X1 native handoff claimed the route writer but dispatched no command")
            if native.status == "unconfirmed":
                raise RuntimeError(f"X1 native handoff unconfirmed: {native.action}; PX4 failsafe remains the floor")
            if self.native_failure is not None:
                raise RuntimeError(f"X1 native handoff failed closed: {self.native_failure}")
            if native.confirmed("return", "land-now"):
                landed = native.landed()
                if landed is not None:
                    return {"status": "landed", "method": f"native_{native.action}",
                            "native_handoff": [dict(row) for row in native.history],
                            "elapsed_s": monotonic() - started, **landed}
            if monotonic() - started > timeout_s:
                raise TimeoutError(f"X1 native {native.action} did not land within {timeout_s:.0f} s")
            sleep(0.1)

    def _home_height_m(self, *, state=None, now_ns=None):
        """Height above the SITL home point (flat launch pad), from fresh GLOBAL_POSITION_INT."""
        alt = (self._fresh_sample("GLOBAL_POSITION_INT", state=state, now_ns=now_ns) or {}).get("relative_alt")
        return alt / 1000.0 if type(alt) is int else None

    def _continue_motion_context(self, index, lifecycle):
        if self.retask_end is None:
            return index if lifecycle is None else None, None, None
        sha = self.decision.plan_digest
        route = self.retask.installed_at(index) if lifecycle is None else None
        if route is None or route.revision != self.decision.revision or route.plan_sha256 != sha:
            return None, sha, None
        return index, sha, ("installed-continue", route.revision, sha, index)

    def _motion_data(self, index, boot_ms, state, *, now_ns=None, installed_key=None, corridor_wind=None,
                     include_mission_first=False):
        """Read motion evidence from the same trusted snapshot used for this tick."""
        age = MOTION_SAMPLE_MAX_AGE_MS
        global_position = self._fresh_sample("GLOBAL_POSITION_INT", max_age_ms=age, state=state, now_ns=now_ns)
        point = self._motion_position(global_position)
        if self.motion_evidence is None:
            return (point, None, None, None) if include_mission_first else (point, None, None)
        local = self._fresh_sample("LOCAL_POSITION_NED", max_age_ms=age, state=state, now_ns=now_ns)
        local_boot = (local or {}).get("time_boot_ms")
        global_boot = (global_position or {}).get("time_boot_ms")
        timeline = self.worker.timeline
        clock_floor = timeline.origin if timeline is not None else 1
        clock_valid = (type(local_boot) is int and type(boot_ms) is int
                       and 0 < clock_floor <= min(boot_ms, local_boot)
                       and self.motion_boot_high_water_ms <= min(boot_ms, local_boot)
                       and max(boot_ms, local_boot) < 2**32 and abs(local_boot - boot_ms) <= age)
        remaining_time = None
        if clock_valid:
            # The reader can advance between clock() and taking its snapshot.
            self.motion_boot_high_water_ms = min(local_boot, boot_ms)
            remaining_time = self.motion_evidence.remaining_time_s(max(local_boot, boot_ms))
        if (index is not None and clock_valid and type(global_boot) is int and 0 < global_boot < 2**32
                and abs(local_boot - global_boot) <= age):
            entry = {"installed_key": installed_key} if installed_key is not None else {}
            if (getattr(self.motion_evidence, "fw_rtl_ready", False) and self.hold is not None
                    and self.native is not None and self.native.confirmed("loiter")):
                heartbeat = self._fresh_sample("HEARTBEAT", state=state, now_ns=now_ns) or {}
                if px4_mode(heartbeat.get("custom_mode")) == AUTO_LOITER:
                    home = self._fresh_sample("HOME_POSITION", max_age_ms=3_000, state=state, now_ns=now_ns) or {}
                    home_z, relative_z = home.get("altitude"), global_position.get("relative_alt")
                    if (type(home_z) is int and type(relative_z) is int
                            and type(global_position.get("alt")) is int
                            and abs(global_position["alt"] - relative_z - home_z) <= 1_000):
                        entry.update(confirmed_hold_ref=self.hold["hold_ref"], observed_home=self._motion_position({
                            "lat": home.get("latitude"), "lon": home.get("longitude"), "alt": home_z,
                        }))
            if getattr(self.motion_evidence, "corridor", None) is not None:
                entry["corridor_wind"] = corridor_wind
            point = self.motion_evidence.check_entry(index, point, local, **entry)
        else:
            point = None
        battery = self._fresh_sample("BATTERY_STATUS", max_age_ms=age, state=state, now_ns=now_ns)
        if clock_valid and now_ns is not None and getattr(state, "bat2_counter", None) is not None:
            bat2 = self.motion_evidence.bat2_counter_evidence(
                state=state, now_ns=now_ns, boot_ms=max(local_boot, boot_ms),
            )
            if bat2 is not None:
                self.record({"message_type": "scenario_sitl_bat2_counter", "basis": "ASSUMED_SIM",
                             **asdict(bat2)})
        if include_mission_first:
            wire_boot = stamp = None
            clock_quality = (Quality.VERIFIED if clock_valid else Quality.MISSING
                             if (local_boot is None and state.get("LOCAL_POSITION_NED") is None)
                             or boot_ms is None else Quality.INVALID)
            # A stale or absent sample is an unknown reading, not corrupt evidence.
            battery_quality = Quality.VERIFIED if battery is not None else Quality.MISSING
        if self.motion_evidence.assumed_sim is not None:
            # BATTERY_STATUS has no source time; the reader stamps it with its wire clock.
            wire_boot = state.vehicle_time_boot_ms
            stamp = state.received_vehicle_ms.get("BATTERY_STATUS")
            if not clock_valid or type(wire_boot) is not int or not 0 < wire_boot < 2**32 or type(stamp) is not int:
                battery = None
            else:
                route_boot = max(local_boot, boot_ms)
                # An out-of-order wire stamp must not make the sample younger.
                if abs(wire_boot - route_boot) > age or not 0 <= max(wire_boot, route_boot) - stamp <= age:
                    battery = None
        sidecar = ()
        reviewed_electrical = False
        electrical = None
        if include_mission_first:
            if battery is None and battery_quality is Quality.VERIFIED:
                # Too old or out of order is unknown; only an invalid clock invalidates it.
                battery_quality = (Quality.INVALID if clock_quality is Quality.INVALID else Quality.MISSING)
            visible = {}
            if getattr(self.motion_evidence, "visible_provider", None) is not None and clock_valid:
                preview_point = point
                if (type(global_boot) is int and 0 < global_boot < 2**32
                        and abs(local_boot - global_boot) <= age):
                    preview_point = self._motion_position(global_position)
                visible["visible_proof"] = self.motion_evidence.capture_visible_proof(
                    state=state, now_ns=now_ns, boot_ms=max(local_boot, boot_ms), point=preview_point,
                    global_boot_ms=global_boot, index=index)
                visible["visible_proof"] = self._with_fw_cursor(visible["visible_proof"], index, point)
            provider = getattr(self.motion_evidence, "visible_provider", None)
            if getattr(provider, "electrical_bounds", None) is not None:
                proof = visible.get("visible_proof")
                diagnostics = {}
                # Raw voltage can join an older matching BATTERY_STATUS. The
                # electrical counter consumes SOC from the latest wire row,
                # which still needs its own admission against the proof frame.
                electrical_battery = battery
                if proof is not None:
                    frame_hrt_us = proof.capture.scope.frame.hrt_us
                    wire_age_us = frame_hrt_us - stamp * 1000 if type(stamp) is int else -1
                    if not 0 <= wire_age_us <= age * 1000:
                        electrical_battery = None
                reviewed_electrical, electrical = provider.electrical_evidence(
                    electrical_battery, proof, diagnostics=diagnostics)
                if proof is not None and diagnostics:
                    capture = proof.capture
                    visible["visible_proof"] = replace(proof, capture=replace(
                        capture, diagnostics={**(capture.diagnostics or {}), **diagnostics}))
            sidecar = (self.motion_evidence.mission_first_inputs(
                battery, battery_quality=battery_quality, clock_quality=clock_quality,
                boot_ms=max(local_boot, boot_ms) if clock_valid else None, **visible),)
        if reviewed_electrical:
            energy = (self.motion_evidence.remaining_energy_wh(battery, electrical=electrical)
                      if electrical is not None else None)
        else:
            energy = self.motion_evidence.remaining_energy_wh(battery)
        return point, energy, remaining_time, *sidecar

    def _with_fw_cursor(self, proof, index, point):
        """Scoped retask FW boundary tick only: add the collector's runner-cursor suffix identity.

        Provenance is collector_runner_cursor/ASSUMED_SIM, not a PX4 readback. It needs every earlier motion
        completed as planned (arrived/transitioned wait result), no installed retask, the boundary tick of the
        last corridor slot, and the live corridor admission of this exact point for the continue entry.
        suffix_envelope_verified here means that cursor plus entry admission only: failure-branch coverage is
        ASSUMED_SIM, and wind, speed cap and landing target are re-checked later by ticket_preview/preview_retask.
        The same binding also makes plain `continue` executable on this tick, as intended for the baseline.
        """
        from multidetect.autonomy.x1_sitl_policy import RETASK_EVENT_PROFILE_ID

        evidence = self.motion_evidence
        provider = getattr(evidence, "visible_provider", None)
        corridor = getattr(evidence, "corridor", None)
        if (proof is None or provider is None or corridor is None
                or getattr(getattr(provider, "cap", None), "profile_id", None) != RETASK_EVENT_PROFILE_ID
                or self.retask.fw_cursor_status() is None or self.retask.boundary != index
                # A deferred ticket (SITL-only) opens on an earlier FW leg's serial boundary, not only the last.
                or not (index == len(corridor.legs) + 1
                        or (getattr(self.decision, "retask_deferred", False) and 1 <= index <= len(corridor.legs)))):
            return proof
        path = proof.capture.path
        binding = None
        admitted = point is not None and evidence._entered(("continue", index), point)
        frame = proof.capture.scope.frame
        if (path is not None and admitted and self.route_gate.owner is None
                and path.revision == self.decision.revision):
            binding = self.retask.fw_cursor_readback(
                SimpleNamespace(revision=self.decision.revision, active_motion_index=index), index)
        self.record({"message_type": "scenario_visible_fw_cursor", "basis": "ASSUMED_SIM",
                     "provenance": "collector_runner_cursor", "frame_id": str(frame.frame_id), "index": index,
                     "entry_admitted": bool(admitted), "cursor": self.retask.fw_cursor_status(),
                     "binding": None if binding is None else {k: v for k, v in binding.items() if k != "revision"},
                     "receive_monotonic_ns": time.monotonic_ns()})
        if binding is None:
            return proof
        return replace(proof, capture=replace(proof.capture, path=replace(
            path, suffix_envelope_verified=True, **binding)))

    def _motion_position(self, row):
        if self.terrain is None or row is None:
            return None
        lat, lon, alt = (row.get(key) for key in ("lat", "lon", "alt"))
        if not all(type(value) is int for value in (lat, lon, alt)):
            return None
        if not (-900_000_000 <= lat <= 900_000_000 and -1_800_000_000 <= lon <= 1_800_000_000
                and -500_000 <= alt <= 10_000_000):
            return None
        n, e = self.terrain.local_from_wgs84(lat / 1e7, lon / 1e7)
        return n, e, alt / 1000.0

    @staticmethod
    def _airspeed_mps(samples):
        speed = (samples.get("VFR_HUD") or {}).get("airspeed")
        return float(speed) if type(speed) in (int, float) and math.isfinite(speed) else None

    def _position_ok(self, samples, *, state=None, now_ns=None):
        """True only with a 3D GPS fix and a fresh local position; never inferred otherwise."""
        fix = (samples.get("GPS_RAW_INT") or {}).get("fix_type")
        if self._fresh_sample("LOCAL_POSITION_NED", state=state, now_ns=now_ns) is None or type(fix) is not int:
            return None
        return fix >= 3

    def _observe_link(self, observations, age):
        down = self.transport.link_suppressed.is_set() and age >= 1000
        observations.append(("link", {"gcs": "down" if down else "up", "heartbeat_age_ms": age}, "link_monitor"))

    def _new_events(self, samples, observations, wind, *, perception=None):
        battery = (samples.get("BATTERY_STATUS") or {}).get("battery_remaining")
        observed = {group: values for group, values, _ in observations}
        while self.markers:
            marker = self.markers.popleft()
            self.pending_events[marker["fault_index"]] = marker.get("fence_sent_ns", marker["receive_monotonic_ns"])
        timed_events = []
        clock = self.clock()
        if clock is None:
            return timed_events
        stamp = clock - self.worker.timeline.origin
        for index in sorted(self.pending_events.keys() - self.processed_events):
            fault = self.faults[index]
            if stamp >= fault.end_ms:
                self.record({"message_type": "scenario_unobserved", "fault": fault.kind, "fault_index": index,
                             "observed_boot_ms": clock, "receive_monotonic_ns": time.monotonic_ns()})
                self.processed_events.add(index)
                continue
            source = breach = None
            extra = {}
            if fault.kind == "link_loss" and observed.get("link", {}).get("gcs") == "down":
                source = "link_monitor"
            elif (fault.kind == "target_found" and perception is not None
                  and (samples.get("EXTENDED_SYS_STATE") or {}).get("vtol_state") == 4):
                source = perception["source"]
            elif fault.kind == "target_lost" and observed.get("target", {}).get("visible") is False:
                source = "tracker"
            elif fault.kind == "terrain_conflict" and observed.get("terrain", {}).get("conflict") is True:
                source = "terrain"
            elif fault.kind == "no_fly":
                breach = _no_fly_observation(samples, self.pending_events[index])
                if breach is not None:
                    source = "mavlink"
            elif fault.kind == "battery_drop" and type(battery) is int and 0 <= battery <= fault.values["pct"] + 2:
                source = "mavlink"
            elif (fault.kind == "wind_step" and wind is not None
                  and wind.support_since_ns >= self.pending_events[index]):
                # The SDF baseline is configuration, not a measurement.
                _, (east, north, up) = self.transport.wind
                wind_n, wind_e, wind_d = wind.ned_mps
                change = (math.hypot(wind_n - north, wind_e - east) if wind_d is None
                          else math.dist(wind.ned_mps, (north, east, -up)))
                if change >= 2.0:
                    source = "mavlink"
                    extra = {"wind_method": wind.method, "wind_confidence": wind.confidence,
                             "wind_age_ms": wind.age_ms(time.monotonic_ns() // 1_000_000)}
            if source is not None:
                timed_events.append((fault.kind, source))
                self.last_event_index = index
                value = {"wind_step": wind.ned_mps if wind is not None else None,
                         "battery_drop": battery, "link_loss": observed.get("link"),
                         "target_found": perception, "target_lost": observed.get("target"),
                         "terrain_conflict": observed.get("terrain"),
                         "no_fly": breach}[fault.kind]
                self.record({"message_type": "scenario_observed", "fault": fault.kind, "fault_index": index,
                             "observed_boot_ms": clock, "observed_value": value, "source": source,
                             "receive_monotonic_ns": time.monotonic_ns(), **extra})
                self.processed_events.add(index)
        return timed_events

    def close(self, *, completed=False):
        from .x1_visible_provider import SitlVisibleProvider

        try:
            native = getattr(self, "native", None)
            decision = getattr(self, "decision", None)
            terminal_native_return = (
                completed and getattr(getattr(decision, "executor", None), "fl17_cpu_decision", False)
                and native is not None and native.confirmed("return") and native.landed() is not None
            )
            self.worker.close(completed=completed, terminal_native_return=terminal_native_return)
        finally:
            if self._visible_nominal_mc:
                self.retask.clear_nominal_mc()
            provider = getattr(self.motion_evidence, "visible_provider", None)
            if isinstance(provider, SitlVisibleProvider):
                provider.close()
            if self.decision is not None:
                self.decision.close()
                self.decision = None
