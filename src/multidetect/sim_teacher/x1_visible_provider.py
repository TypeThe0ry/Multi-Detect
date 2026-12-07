"""Collector-owned v2 readbacks for the sealed Iowa PX4/Gazebo deployment.

ASSUMED_SIM only. The flight thread supplies its existing motion snapshot;
this module does not fetch telemetry synchronously, poll a tool, or issue an
actuator command. Untimed MAVLink battery messages do not become HRT samples.
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import asdict, replace
from hashlib import file_digest, sha256
from pathlib import Path, PurePosixPath
from selectors import DefaultSelector, EVENT_READ
from threading import Condition, Event, Lock, Thread

from multidetect.autonomy.serialization import canonical_sha256, strict_json_loads
from multidetect.autonomy.x1_sitl_policy import (
    MC_BATTERY_FAULT_PCT, MC_LONG_RETURN_PROFILE, MC_RETURN_57_PROFILES,
    RETASK_EVENT_PROFILE_ID, RETASK_STILL_AIR_WIND_ESTIMATE_MPS, is_issued,
)
from multidetect.autonomy.x1_visible_calibration import (
    BASIS,
    MAX_AGE_US,
    PX4_PIN,
    BatteryReadback,
    FrameStamp,
    PositionObservation,
    PositionTruthPair,
    RawBatterySample,
    SitlBatteryProducer,
    SitlIdentity,
    VerifiedSITLScope,
    VisibleFrameCapture,
    assumed_sim_distance_error,
    position_truth_residual,
)
from multidetect.autonomy.x1_visible_recovery import (
    CLOCK_SOURCES,
    ClockReadback,
    ClockRule,
    MCImmediateDescentEnvelope,
    MCRecoveryEnvelope,
    PathReadback,
)

from .streams import MavlinkReader
from .x1_mc_propulsion import PROFILE_ID as PROPULSION_PROFILE_ID, propulsion_readback
from .x1_sitl_electrical_counter import (
    MAX_BURST_SAMPLES, CounterBounds, ElectricalBatteryEvidence, ElectricalCounter,
    parse_esc_batch, parse_vehicle_status,
)
from .x1_mc_stress import sign_mc_stress
from .x1_native_handoff import px4_mode
from .x1_position_truth import TOPIC, LiveTruthSample, live_position_truth

_TRUTH_WINDOW = 8
_TRUTH_IDLE_S = 4
_TRUTH_RECORD_BYTES = 8192
_TRUTH_HISTORY = 32
_TRUTH_PREFIX_BYTES = 256

_PX4 = "/opt/px4-gazebo/bin/px4"
# Archived executable (includes the GZ bridge), independently pinned to this image.
_PX4_SHA = "0bdc62d6292c2e64bd0529a77c3934050b4a8b79660d16936da451387cbb8162"
_WORLD = "/opt/px4-gazebo/share/gz/worlds/default.sdf"
_MODELS = "/opt/multidetect-gazebo-models"
_MODEL_PINS = {
    f"{_MODELS}/delta_tailsitter/model.sdf": (
        "8f27813d30d5630af661ef9d8de62499f115949ae09e09f8bc9e7d07e6b09d04"
    ),
    f"{_MODELS}/delta_tailsitter_gimbal_cam/model.sdf": (
        "55a64bfc7b0d1dcc836617ffb0b09d018915aba959beb2339a0f724419c10b48"
    ),
}
_BATTERY_PINS = {
    "BAT1_CAPACITY": 6600,
    "BAT1_N_CELLS": 4,
    "BAT1_V_EMPTY": 3.6,
    "BAT1_V_CHARGED": 4.05,
    "BAT1_SOURCE": 0,
    "BAT1_I_OVERWRITE": 0,
    "SYS_AUTOSTART": 4051,
}
_MENU = (
    "abort-transition",
    "continue",
    "gimbal-retarget",
    "land-now",
    "loiter",
    "retask",
    "return",
)
_READ_ERRORS = (OSError, ValueError, TypeError, KeyError, RuntimeError, subprocess.SubprocessError)

# Read PID and kernel start tick in the inspected container.
_PX4_PROCESS_IDENTITY = r"""
px4=$1
shift
process_tick() {
    IFS= read -r stat 2>/dev/null < "/proc/$1/stat" || return 1
    set -- ${stat##*) }
    [ "$#" -ge 20 ] && printf '%s\n' "${20}"
}
identity() {
    found=
    for proc in /proc/[0-9]*; do
        IFS= read -r comm 2>/dev/null < "$proc/comm" || continue
        [ "$comm" = px4 ] || continue
        [ "$(readlink "$proc/exe")" = "$px4" ] || continue
        [ -z "$found" ] || return 1
        pid=${proc##*/}
        tick=$(process_tick "$pid") || return 1
        found=$pid:$tick
    done
    [ -n "$found" ] && printf '%s\n' "$found"
}
"""
_TRUTH_EXEC = _PX4_PROCESS_IDENTITY + r"""
before=$(identity) || { printf 'x1-truth: pid unavailable\n' >&2; exit 74; }
X1_TRUTH_BOOT="$before" "$@"
status=$?
after=$(identity) || after=
if [ "$before" != "$after" ]; then
    printf '\nX1-PX4-BOOT-CHANGED\n'
    exit 75
fi
printf '\nX1-PX4-BOOT %s\n' "$before"
exit "$status"
"""
# Keep one Docker exec. Short local listener windows bound the age anchor
# and periodically check the unique PX4 identity. Release each complete
# notification only after rechecking the guarded process, without waiting for
# the last notification. PX4 client stdout needs line buffering on a pipe.
_TRUTH_STREAM_EXEC = _PX4_PROCESS_IDENTITY + r"""
boot_changed() { printf '\nX1-PX4-BOOT-CHANGED\n'; exit 75; }
command -v stdbuf >/dev/null || exit 74
boot=$(identity) || exit 74
pid=${boot%:*}
while :; do
    printf 'X1-READY %s\n' "$boot" || exit
    IFS= read -r request || exit 0
    [ "$request" = X1-LISTEN ] || exit 74
    [ "$(identity)" = "$boot" ] || boot_changed
    (
        LC_ALL=C stdbuf -oL "$@" </dev/null
        printf '\nX1-DONE %s\n' "$?"
    ) | while IFS= read -r line; do
        case $line in
            '    dead_reckoning: True'|'    dead_reckoning: False')
                [ "$(readlink "/proc/$pid/exe")" = "$px4" ] &&
                    [ "$(process_tick "$pid")" = "${boot#*:}" ] || boot_changed
                printf '%s\nX1-SAMPLE %s\n' "$line" "$boot" || exit
                ;;
            X1-DONE\ *)
                [ "$(identity)" = "$boot" ] || boot_changed
                printf '%s\n' "$line" || exit
                ;;
            *) printf '%s\n' "$line" || exit ;;
        esac
    done || exit "$?"
done
"""
_TRUTH_READY = re.compile(rb"X1-READY ([0-9]+:[0-9]+)\n")
_TRUTH_SAMPLE = re.compile(rb"X1-SAMPLE ([0-9]+:[0-9]+)\n")
_TRUTH_DONE = re.compile(rb"X1-DONE ([0-9]+)\n")
_TRUTH_BOOT = re.compile(rb"\nX1-PX4-BOOT ([0-9]+:[0-9]+)\n\Z")
_TRUTH_BOOT_CHANGED = b"\nX1-PX4-BOOT-CHANGED\n"

_UORB_READY = re.compile(rb"X1-UORB-READY ([0-9]+:[0-9]+)\n")
_UORB_DONE = re.compile(rb"X1-UORB-DONE ([0-9]+) ([0-9]+:[0-9]+)\n")
_UORB_POLL_EXEC = _PX4_PROCESS_IDENTITY + r"""
boot_changed() { printf '\nX1-PX4-BOOT-CHANGED\n'; exit 75; }
boot=$(identity) || exit 74
listener=$1
while :; do
    printf 'X1-UORB-READY %s\n' "$boot" || exit
    IFS= read -r topic || exit 0
    case $topic in
        battery_status|vehicle_local_position) ;;
        *) exit 74 ;;
    esac
    [ "$(identity)" = "$boot" ] || boot_changed
    LC_ALL=C "$listener" "$topic" -i 0 -n 1 </dev/null
    status=$?
    [ "$(identity)" = "$boot" ] || boot_changed
    printf '\nX1-UORB-DONE %s %s\n' "$status" "$boot" || exit
done
"""
_UORB_BATTERY_KEYS = frozenset({"timestamp", "voltage_v", "connected", "current_a"})
_UORB_RESET_KEYS = frozenset({
    "timestamp",
    "xy_reset_counter",
    "z_reset_counter",
    "vxy_reset_counter",
    "vz_reset_counter",
})


_ESC_VEHICLE = b"X1-VEHICLE-STATUS\n"
_ESC_HEADER = re.compile(rb"TOPIC: esc_status instance 0 #[0-9]+\n")
_ESC_CLEAR = b"\x1b[2J\x1b[H\n"
_ESC_STREAM_EXEC = _PX4_PROCESS_IDENTITY + r"""
listener=$1
boot=$X1_TRUTH_BOOT
check_boot() {
    [ -n "$boot" ] && [ "$(identity)" = "$boot" ] && return
    printf '\nX1-PX4-BOOT-CHANGED\n'
    exit 75
}
anchor() {
    check_boot
    status=$(LC_ALL=C timeout 2 "$listener" vehicle_status -i 0 -n 1 </dev/null) || exit 74
    check_boot
    printf 'X1-VEHICLE-STATUS\n%s\n\nX1-PX4-BOOT %s\n' "$status" "$boot"
}
command -v stdbuf >/dev/null || exit 74
dir=$(mktemp -d) || exit 74
reader=
watcher=
cleanup() {
    trap '' TERM PIPE
    if [ -n "$watcher" ]; then
        kill "$watcher" 2>/dev/null || :
        wait "$watcher" 2>/dev/null || :
    fi
    if [ -n "$reader" ]; then
        kill "$reader" 2>/dev/null || :
        wait "$reader" 2>/dev/null || :
    fi
    rm -rf "$dir"
}
trap cleanup EXIT
trap 'exit 74' TERM PIPE
mkfifo "$dir/esc" || exit 74
exec 3<&0
# Docker stdin closes with the host reader. End only this exec and its child.
( IFS= read -r ignored <&3; kill -TERM "$$" ) &
watcher=$!
anchor
while ! printf '%s\n' "$status" | awk '$1 == "arming_state:" && $2 == 2 { armed=1 } END { exit !armed }'; do
    sleep 0.1
    anchor
done
LC_ALL=C stdbuf -oL "$listener" esc_status -i 0 -n 2147483647 </dev/null 3<&- >"$dir/esc" &
reader=$!
count=0
while IFS= read -r line; do
    case $line in
        'TOPIC: esc_status instance 0 #'*)
            # The next header closes the previous notification. The listener
            # remains subscribed while we take the anchor for both windows.
            if [ "$count" -eq 8 ]; then
                anchor
                count=0
            fi
            count=$((count + 1))
            ;;
    esac
    printf '%s\n' "$line" || exit 74
done <"$dir/esc"
exit 74
"""


def _stream_lines(chunks):
    pending = b""
    for chunk in chunks:
        *complete, pending = (pending + chunk).split(b"\n")
        for line in complete:
            if len(line) > _TRUTH_RECORD_BYTES:
                raise ValueError("stream line too large")
            yield line + b"\n"
        if len(pending) > _TRUTH_RECORD_BYTES:
            raise ValueError("stream line too large")
    if pending:
        raise ValueError("unterminated stream line")


def _parse_stream_esc(data):
    # parse_esc_batch consumes known topics and selected fields. Also reject
    # unexpected headers/text here so they cannot silently drop a notification.
    lines = []
    for line in data.splitlines(keepends=True):
        if line == _ESC_CLEAR or not line.strip():
            continue
        if not _ESC_HEADER.fullmatch(line) and (not lines or not line.startswith(b" ")):
            raise ValueError("invalid ESC stream notification")
        lines.append(line)
    return parse_esc_batch(b"".join(lines).decode("utf-8"))


def _truth_summary(data):
    data = data or b""
    return {"bytes": len(data), "sha256": sha256(data).hexdigest(),
            "prefix_hex": data[:_TRUTH_PREFIX_BYTES].hex()}



def _sha(path):
    with Path(path).open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _mounted_source(mounts, path):
    target = PurePosixPath(path)
    choices = [
        (PurePosixPath(m["Destination"]), m)
        for m in mounts
        if target.is_relative_to(m["Destination"])
    ]
    prefix, row = max(choices, key=lambda item: len(item[0].parts))
    if row["Type"] != "bind" or row["RW"] is not False:
        raise ValueError("visible input is not an owned read-only bind mount")
    return Path(row["Source"]) / target.relative_to(prefix)


def _inspect(docker, container, world, cap, peer, command):
    (info,) = json.loads(
        subprocess.check_output([docker, "container", "inspect", container], text=True, timeout=4)
    )
    if info["Image"] != cap.image_id or not info["State"]["Running"]:
        raise ValueError("visible container image or running state mismatch")
    boot = info["Id"] + "/" + info["State"]["StartedAt"]
    mounts = info["Mounts"]
    if _mounted_source(mounts, _WORLD).resolve() != Path(world).resolve():
        raise ValueError("visible world mount mismatch")
    # Resolve the exact read-only staged model selected by the collector, not an
    # image default that the collector may shadow. Compare on both sides.
    if {p: _sha(_mounted_source(mounts, p)) for p in _MODEL_PINS} != _MODEL_PINS:
        raise ValueError("visible host model bytes not pinned")
    actual = {}
    for line in command("sha256sum", _PX4, _WORLD, *_MODEL_PINS).splitlines():
        digest, path = line.split()
        actual[path] = digest
    (revision,) = re.findall(
        r"(?m)^\s*PX4 git-hash:\s*([a-f0-9]{40})\s*$", command(_PX4 + "-ver", "all")
    )
    model_sha = canonical_sha256({p: actual[p] for p in _MODEL_PINS})
    return (
        SitlIdentity(
            info["Image"],
            revision,
            actual[_WORLD],
            model_sha,
            actual[_PX4],
            "isolated-sitl",
            cap.run_nonce,
            boot,
            *peer,
        ),
        canonical_sha256(_MODEL_PINS),
    )


def _listener(text, keys):
    """One instance, one notification; reject missing or duplicate fields."""
    fields = {}
    for line in text.splitlines():
        key, _, value = line.strip().partition(":")
        if key in keys:
            if key in fields:
                raise ValueError(f"duplicate uORB field {key}")
            tokens = value.strip().split()
            if not tokens:
                raise ValueError(f"empty uORB field {key}")
            fields[key] = tokens[0]
    if fields.keys() != keys:
        raise ValueError("missing uORB field")
    return fields


def _mav(state, name, peer, now_ns, *, max_age_us=MAX_AGE_US):
    message, ns = state.get(name), state.received_monotonic_ns.get(name)
    if message is None or type(ns) is not int or not 0 <= now_ns - ns <= max_age_us * 1000:
        return None, None
    row = MavlinkReader._mapping(message)
    if (row.get("_source_system"), row.get("_source_component")) != peer:
        return None, None
    return row, ns // 1000


def _time_us(row, name, scale=1):
    value = row.get(name) if row else None
    return value * scale if type(value) is int and 0 < value * scale < 2**32 * 1000 else None


def advances_frame_to_global(profile_id, mc_battery):
    """Scopes whose evidence frame may take the (one PX4 tick) newer global fix as its clock."""
    return bool(mc_battery) or profile_id == RETASK_EVENT_PROFILE_ID


def _log_esc_burst(end_us, before, after, samples, *, process_boot_sha256=None):
    """Diagnostic only (X1_ESC_RAW_LOG=<path>): keep the raw ESC bursts for the counter review record."""
    path = os.environ.get("X1_ESC_RAW_LOG")
    if not path:
        return
    row = {"end_us": end_us, "vehicle_before": before, "vehicle_after": after,
           "samples": [[sample.hrt_us, list(sample.speed_rad_s)] for sample in samples]}
    if process_boot_sha256 is not None:
        row["process_boot_sha256"] = process_boot_sha256
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(row) + "\n")
    except OSError:
        pass


def _log_truth_row(received_us, number, row):
    """Diagnostic only (X1_TRUTH_RAW_LOG=<path>): keep every parsed PX4 simulator ground-truth sample."""
    path = os.environ.get("X1_TRUTH_RAW_LOG")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"received_us": received_us, "notification": number, "row": row},
                                    default=str, sort_keys=True) + "\n")
    except OSError:
        pass


class SitlVisibleProvider:
    """One instance and one monotonic battery producer per owned collection run."""

    def __init__(self, capability, template_bytes, profile_bytes, *, terrain, revision, home, pad,
                 mc_bounds_readback=None, truth_seed=None, truth_diagnostics=False,
                 propulsion_sample=None, propulsion_dynamics_sha256=None, electrical_bounds=None):
        if not is_issued(capability):
            raise ValueError("visible provider requires issued SITL mission-first policy")
        if electrical_bounds is not None and (
            type(electrical_bounds) is not CounterBounds
            or capability.profile_id not in MC_RETURN_57_PROFILES
            or (electrical_bounds.template_sha256, electrical_bounds.scope_sha256, electrical_bounds.image_id)
            != (capability.template_sha256, capability.scope_sha256, capability.image_id)
            or sha256(template_bytes).hexdigest() != capability.template_sha256
        ):
            raise ValueError("electrical counters require the issued 57% return scope")
        self._init_readbacks(capability, template_bytes, profile_bytes, terrain=terrain, revision=revision,
                             home=home, pad=pad, mc_bounds_readback=mc_bounds_readback, truth_seed=truth_seed,
                             truth_diagnostics=truth_diagnostics, propulsion_sample=propulsion_sample,
                             propulsion_dynamics_sha256=propulsion_dynamics_sha256,
                             electrical_bounds=electrical_bounds)

    def _init_readbacks(self, capability, template_bytes, profile_bytes, *, terrain, revision, home, pad,
                        mc_bounds_readback=None, truth_seed=None, truth_diagnostics=False,
                        propulsion_sample=None, propulsion_dynamics_sha256=None, electrical_bounds=None):
        self._trace_process_binding = capability.profile_id == MC_LONG_RETURN_PROFILE
        self.electrical_bounds = electrical_bounds
        self._electrical = (ElectricalCounter(counter_rule=electrical_bounds.counter_rule)
                            if electrical_bounds is not None else None)
        self._electrical_thread = self._electrical_record = None
        self._electrical_last_log = None
        self.cap = capability
        self.template = template_bytes
        self.profile = profile_bytes
        self.terrain = terrain
        self.revision = revision
        self.home = (*home, terrain.sample_local(*home).elevation_m)
        self.pad_error = pad["elevation_error_m"]
        self.fault_pct = MC_BATTERY_FAULT_PCT.get(capability.profile_id)
        self.mc_battery = self.fault_pct is not None
        # Optional trusted, nonblocking collector port; never sourced from prompts or a template.
        self._mc_bounds_readback = mc_bounds_readback
        self._propulsion_sample = propulsion_sample
        self._propulsion_dynamics_sha256 = propulsion_dynamics_sha256
        self._propulsion_envelope = None
        if propulsion_sample is not None:
            if (capability.profile_id != PROPULSION_PROFILE_ID or not callable(propulsion_sample)
                    or sha256(template_bytes).hexdigest() != capability.template_sha256):
                raise ValueError("propulsion readback requires the independently issued low-pad scope")
            self._propulsion_envelope = strict_json_loads(template_bytes, name="low pad")["dynamics"]
            if propulsion_dynamics_sha256 != canonical_sha256({
                "template_sha256": capability.template_sha256, "dynamics": self._propulsion_envelope,
            }):
                raise ValueError("propulsion dynamics digest mismatch")
        self._truth_seed = truth_seed if self.mc_battery else None
        self._truth_thread = None
        self._truth_samples = ()
        self._truth_gap = "mc_position_truth_missing"
        self._truth_record = None
        self._truth_diagnostics = truth_diagnostics
        self._truth_started_us = self._truth_exited_us = None
        self._truth_exception = self._truth_trace_error = None
        self._truth_sequence = self._truth_epoch = 0
        self._truth_container_id = None
        self._truth_stream_cursor = None
        self.native = strict_json_loads(template_bytes, name="visible template")[
            "px4_native_parameters"
        ]["value"]
        self.lock, self.stop = Lock(), Event()
        self._uorb_ready = Condition(self.lock)
        self._uorb_waiters = 0
        self._uorb_wake_seq = 0
        self.identity = self.producer = self.thread = None
        self.parameters = self.reset_state = self.watchdog = None
        self._battery_samples = deque(maxlen=8)
        self._battery_generation_started_ns = 0
        self.guards = None
        self.generation = 0
        self._last_wire = None
        self._last_counts = {}
        self._bad_pack = self._armed_once = False
        self._watchdog_margin_s = None

    def prepare(
        self,
        *,
        docker,
        container,
        world,
        peer,
        command,
        get_param,
        record,
        still_air,
        watchdog,
        watchdog_margin_s,
    ):
        """Acquire static bindings once, before arming. A refusal does not abort SITL."""
        self.watchdog, self._watchdog_margin_s = watchdog, watchdog_margin_s
        self._truth_record = record if self._truth_diagnostics else None
        try:
            identity, model_sha = _inspect(docker, container, world, self.cap, peer, command)
            if (
                identity.px4_revision,
                identity.bridge_sha256,
                identity.world_sha256,
                identity.model_sha256,
            ) != (PX4_PIN, _PX4_SHA, self.cap.world_sha256, model_sha):
                raise ValueError("visible SITL executable, world or model mismatch")
            self.guards = {
                k: get_param(k)
                for k in (
                    *_BATTERY_PINS,
                    *self.native,
                    "COM_LOW_BAT_ACT",
                    "BAT_LOW_THR",
                    "BAT_CRIT_THR",
                    "BAT_EMERGEN_THR",
                )
            }
            if any(self.guards[k] != v for k, v in _BATTERY_PINS.items()):
                raise ValueError("visible battery source or electrical parameters mismatch")
            parameters = self._parameters(get_param)
            parameters.model(fault_pct=self.fault_pct)
            self.parameters = parameters
            self.identity = identity
            self.model_sha = model_sha
            self.still_air = still_air
            self.peer = peer
            self.producer = SitlBatteryProducer(
                identity, identity.boot + "/episode-arm", allow_battery_fault=self.mc_battery,
                fault_pct=self.fault_pct,
            )
            if self._electrical is not None:
                pins = {"CA_ROTOR_COUNT": 4, **{f"SIM_GZ_EC_FUNC{i}": i + 100 for i in range(1, 5)},
                        **{f"SIM_GZ_EC_MIN{i}": 0 for i in range(1, 5)},
                        **{f"SIM_GZ_EC_MAX{i}": 1100 for i in range(1, 5)}}
                self._electrical_record = record
                try:
                    if not still_air or any(get_param(name) != value for name, value in pins.items()):
                        raise ValueError("ESC mapping or ceiling differs from the counter manifest")
                except _READ_ERRORS as exc:
                    self._electrical.invalidate()
                    record({"message_type": "scenario_sitl_electrical_counter", "basis": BASIS,
                            "status": "prepare_failed", "reason": str(exc), "applies": False,
                            "bounds_sha256": self.electrical_bounds.sha256})
                else:
                    self._electrical_thread = Thread(
                        target=self._poll_electrical, args=(docker, identity.boot.split("/", 1)[0]),
                        kwargs={"record_binding": self._trace_process_binding},
                        name="x1-sitl-electrical", daemon=True,
                    )
                    self._electrical_thread.start()
            self.thread = Thread(
                target=self._poll,
                args=(command,),
                kwargs={"docker": docker, "container_id": identity.boot.split("/", 1)[0]},
                name="x1-visible-uorb",
                daemon=True,
            )
            self.thread.start()
            if self._truth_seed is not None:
                self._truth_container_id = identity.boot.split("/", 1)[0]
                self._truth_thread = Thread(
                    target=self._poll_truth, args=(docker, self._truth_container_id),
                    name="x1-visible-truth", daemon=True,
                )
                self._truth_thread.start()
        except _READ_ERRORS as exc:
            if self._truth_seed is not None:
                self._truth_exception = self._exception_details(exc)
                self._trace_truth("prepare_failed")
            record(
                {
                    "message_type": "scenario_visible_provider",
                    "basis": BASIS,
                    "status": "unavailable",
                    "reason": str(exc),
                }
            )
        else:
            record(
                {
                    "message_type": "scenario_visible_provider",
                    "basis": BASIS,
                    "status": "bound",
                    "parameter_sha256": parameters.parameter_sha256,
                    "image_id": identity.image_id,
                    "world_sha256": identity.world_sha256,
                    "model_sha256": model_sha,
                    "bridge_sha256": identity.bridge_sha256,
                }
            )

    def _parameters(self, read):
        values = {**self.guards, **{k: read(k) for k in ("SIM_BAT_DRAIN", "SIM_BAT_MIN_PCT")}}
        return BatteryReadback(
            self.generation,
            canonical_sha256(values),
            values["SIM_BAT_DRAIN"],
            values["SIM_BAT_MIN_PCT"],
            int(values["BAT1_CAPACITY"]),
            int(values["BAT1_N_CELLS"]),
            values["BAT1_V_EMPTY"],
            values["BAT1_V_CHARGED"],
            True,
            values["BAT1_I_OVERWRITE"] == 0,
            True,
        )

    @contextmanager
    def battery_change(self, get_param):
        """Fence off both parameter writes and all in-flight polls during a fault edge."""
        if self.producer is None:
            yield
            return
        with self.lock:
            self.generation += 1
            self.parameters = None
            self._battery_samples.clear()
            self._invalidate_truth("mc_truth_scope_mismatch")
            self._uorb_ready.notify_all()
        yield
        try:
            parameters = self._parameters(get_param)
            parameters.model(fault_pct=self.fault_pct)
        except _READ_ERRORS:
            return
        with self.lock:
            self._battery_generation_started_ns = time.monotonic_ns()
            self.parameters = parameters
            self._uorb_ready.notify_all()

    def _poll_electrical(self, docker, container_id, *, record_binding=False):
        argv = [docker, "exec", "-i", container_id, "/bin/sh", "-c", _TRUTH_EXEC, "x1-electrical", _PX4,
                "/bin/sh", "-c", _ESC_STREAM_EXEC, "x1-esc-stream", _PX4, _PX4 + "-listener"]
        try:
            with self._truth_stream(argv) as (_, lines):
                try:
                    self._run_electrical_stream(lines, container_id, record_binding=record_binding)
                finally:
                    # Drop cached evidence before waiting for child cleanup.
                    with self.lock:
                        self._electrical.invalidate()
        except _READ_ERRORS:
            # Includes failure to open the exec. Do not start a new billing
            # epoch without observing pre-arm on this run.
            with self.lock:
                self._electrical.invalidate()

    def _run_electrical_stream(self, lines, container_id, *, record_binding=False):
        boot = before = esc = None
        raw = bytearray()
        for line in lines:
            if line == _TRUTH_BOOT_CHANGED.lstrip(b"\n"):
                return
            if line == _ESC_VEHICLE:
                if esc is not None or (before is None and raw.strip()):
                    raise ValueError("unexpected vehicle anchor")
                esc = bytes(raw)
                raw.clear()
            elif tag := _TRUTH_BOOT.fullmatch(b"\n" + line):
                if esc is None or (boot is not None and tag[1] != boot):
                    raise ValueError("ESC boot changed or anchor missing")
                boot = tag[1]
                text = raw.decode("utf-8")
                if len(re.findall(r"(?m)^TOPIC: vehicle_status instance 0 #[0-9]+$", text)) != 1:
                    raise ValueError("missing instance-0 vehicle anchor")
                after = parse_vehicle_status(text)
                if before is not None and after[0] < before[0]:
                    raise ValueError("vehicle status clock moved backward")
                samples = ()
                same_armed_epoch = before is not None and before[1:] == after[1:] and after[1] == 2
                if same_armed_epoch:
                    try:
                        samples = _parse_stream_esc(esc)
                    except ValueError:
                        pass
                    if samples and abs(after[0] - samples[-1].hrt_us) > MAX_AGE_US:
                        samples = ()
                end_us = time.monotonic_ns() // 1000
                process_boot = f"{container_id}/{boot.decode('ascii')}"
                with self.lock:
                    if same_armed_epoch and not samples:
                        self._electrical.mark_gap()
                    self._electrical.update(process_boot, after, samples, end_us)
                if record_binding:
                    _log_esc_burst(end_us, before, after, samples,
                                   process_boot_sha256=sha256(process_boot.encode()).hexdigest())
                elif before is not None:
                    _log_esc_burst(end_us, before, after, samples)
                before, esc = after, None
                raw.clear()
            elif line.startswith(b"X1-"):
                raise ValueError("invalid ESC stream marker")
            else:
                raw.extend(line)
                limit = _TRUTH_RECORD_BYTES if esc is not None else MAX_BURST_SAMPLES * _TRUTH_RECORD_BYTES
                if len(raw) > limit:
                    raise ValueError("ESC stream record too large")

    def electrical_evidence(self, row, visible_proof, *, diagnostics=None):
        """Return whether this frame requests reviewed counters and its evidence."""
        if self._electrical is None:
            return False, None
        with self.lock:
            if self.generation == 0:
                return False, None
            bounds, params = self.electrical_bounds, self.parameters
            reviewed = bounds.review_sha256 is not None
            evidence = None
            reason = "same_frame_fault_battery_missing"
            stamp = None
            if visible_proof is not None:
                stamp = visible_proof.capture.scope.frame
                battery = visible_proof.battery_proof
                raw = visible_proof.capture.raw_battery
                if raw is not None and battery.b is not None and row is None:
                    reason = "same_frame_wire_soc_missing"
                if (stamp.identity == self.identity and params is not None
                        and stamp.parameter_generation == stamp.fault_generation == params.generation
                        and stamp.parameter_sha256 == params.parameter_sha256
                        and params.drain_s == 1 and params.floor_pct == self.fault_pct
                        and raw is not None and battery.b is not None
                        and row is not None and row.get("current_battery") == -1
                        and (row.get("energy_consumed"), row.get("current_consumed")) == (-1, 0)
                        and type(row.get("battery_remaining")) is int
                        and self.fault_pct <= row["battery_remaining"] <= 100):
                    reason = "electrical_counter_missing_or_stale"
                    reading = self._electrical.reading(stamp.hrt_us, stamp.received_us)
                    if reading is not None:
                        evidence = ElectricalBatteryEvidence(bounds, reading, row["battery_remaining"] - self.fault_pct,
                                                             battery.b[0])
                        reason = "bound"
            if stamp is not None:
                log_key = stamp.hrt_us // 1_000_000, reason
                log_due = log_key != self._electrical_last_log and self._electrical_record is not None
                if log_due or diagnostics is not None:
                    row = {
                        "message_type": "scenario_sitl_electrical_counter", "basis": BASIS, "scope": "SITL-only",
                        "status": reason, "applies": reviewed and evidence is not None,
                        "bounds_sha256": bounds.sha256, "review_sha256": bounds.review_sha256,
                        **({"counter_rule": bounds.counter_rule} if bounds.counter_rule is not None else {}),
                        "frame_id": stamp.frame_id, "frame_received_us": stamp.received_us,
                        "frame_hrt_us": stamp.hrt_us, "parameter_sha256": stamp.parameter_sha256,
                        "generation": stamp.parameter_generation,
                        **({"soc_error_pct": evidence.soc_error_pct, "wire_lower_wh": evidence.wire_lower_wh,
                            "counter": {**asdict(evidence.reading), "used_wh_upper": evidence.reading.used_wh_upper},
                            **({"raw_voltage_v": raw.voltage_v, "raw_voltage_source_us": raw.source_us}
                               if self._trace_process_binding else {})}
                           if evidence is not None else {}),
                    }
                    if diagnostics is not None:
                        diagnostics["scenario_sitl_electrical_counter"] = row
                    if log_due:
                        self._electrical_last_log = log_key
                        self._electrical_record(row)
            return reviewed, evidence

    _UORB_FRESH_MARGIN_US = 50_000
    _UORB_WAIT_BUDGET_S = 0.35

    def _clear_uorb_on_boot_change(self):
        with self.lock:
            self._battery_samples.clear()
            self.reset_state = None
            self._uorb_ready.notify_all()

    def _store_reset(self, source, ns, counts):
        with self.lock:
            prior = self.reset_state
            if prior is None or prior[0] < source:
                # Wait a full freshness window after a reset.
                stable = prior[3] if prior and prior[2] == counts else source
                self.reset_state = source, ns, counts, stable
                self._uorb_ready.notify_all()

    def _poll_one_cycle(self, params, read_topic):
        result, boot_changed = read_topic("battery_status")
        if boot_changed:
            self._clear_uorb_on_boot_change()
            return False
        if result is not None:
            text, before, after = result
            try:
                b = _listener(text, _UORB_BATTERY_KEYS)
                hrt = int(b["timestamp"])
                voltage = float(b["voltage_v"])
                if (
                    not 0 < hrt < 2**32 * 1000
                    or not 0 < voltage < 65
                    or b["connected"].lower() not in {"true", "1"}
                    or float(b["current_a"]) != -1
                ):
                    raise ValueError("not the pinned simulator battery publication")
                self._store_battery(params, hrt, before, after, voltage)
            except (ValueError, KeyError, TypeError):
                pass  # Last successful read still expires on both clocks.
        if self.stop.is_set():
            return True
        result, boot_changed = read_topic("vehicle_local_position")
        if boot_changed:
            self._clear_uorb_on_boot_change()
            return False
        if result is not None:
            text, _, _ = result
            try:
                reset = _listener(text, _UORB_RESET_KEYS)
                source = int(reset.pop("timestamp"))
                counts = tuple(int(reset[key]) for key in sorted(reset))
                if 0 < source < 2**32 * 1000 and all(0 <= count <= 255 for count in counts):
                    self._store_reset(source, time.monotonic_ns(), counts)
            except (ValueError, KeyError, TypeError):
                pass
        return True

    def _wait_poll_cycle(self, seen_wake):
        with self._uorb_ready:
            if self.stop.is_set() or self._uorb_wake_seq != seen_wake:
                return
            deadline = time.monotonic() + (0.015 if self._uorb_waiters else 0.04)
            while not self.stop.is_set() and self._uorb_wake_seq == seen_wake:
                if self._uorb_waiters:
                    deadline = min(deadline, time.monotonic() + 0.015)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                self._uorb_ready.wait(remaining)

    def _run_uorb_stream(self, docker, container_id):
        argv = [
            docker, "exec", "-i", container_id, "/bin/sh", "-c", _UORB_POLL_EXEC,
            "x1-uorb", _PX4, _PX4 + "-listener",
        ]
        boot = None
        with self._truth_stream(argv) as (control, lines):
            line_iter = iter(lines)

            def read_topic(topic):
                nonlocal boot
                ready_line = next(line_iter, None)
                if ready_line is None:
                    raise OSError("uORB stream closed before ready")
                if ready_line == _TRUTH_BOOT_CHANGED.lstrip(b"\n"):
                    return None, True
                ready = _UORB_READY.fullmatch(ready_line)
                if ready is None:
                    raise ValueError("invalid uORB stream ready marker")
                if boot is not None and ready[1] != boot:
                    return None, True
                boot = ready[1]
                payload = (topic + "\n").encode("ascii")
                before = time.monotonic_ns()
                if control.write(payload) != len(payload):
                    raise OSError("short uORB stream write")
                raw = bytearray()
                for line in line_iter:
                    if line == _TRUTH_BOOT_CHANGED.lstrip(b"\n"):
                        return None, True
                    if done := _UORB_DONE.fullmatch(line):
                        after = time.monotonic_ns()
                        if done[2] != boot:
                            return None, True
                        if int(done[1]) != 0:
                            return None, False
                        return (raw.decode("utf-8"), before, after), False
                    raw.extend(line)
                    if len(raw) > _TRUTH_RECORD_BYTES:
                        raise ValueError("uORB stream record too large")
                raise OSError("uORB stream closed mid-read")

            while not self.stop.is_set():
                with self.lock:
                    params = self.parameters
                    seen_wake = self._uorb_wake_seq
                if params is not None:
                    if not self._poll_one_cycle(params, read_topic):
                        return False
                self._wait_poll_cycle(seen_wake)
        return True

    def _poll(self, command, *, docker=None, container_id=None):
        # Persistent guarded exec avoids per-sample docker exec spawn latency under load;
        # falls back to one-shot command reads when no container exec target is provided.
        if docker is not None and container_id is not None:
            while not self.stop.is_set():
                try:
                    if not self._run_uorb_stream(docker, container_id):
                        return
                except (*_READ_ERRORS, TimeoutError):
                    # Back off so a persistently failing docker exec cannot respawn ~25 times per second under load.
                    self.stop.wait(0.5)
            return

        def read_topic(topic):
            try:
                before = time.monotonic_ns()
                text = command(_PX4 + "-listener", topic, "-i", "0", "-n", "1")
                after = time.monotonic_ns()
                return (text, before, after), False
            except _READ_ERRORS:
                return None, False

        while not self.stop.is_set():
            with self.lock:
                params = self.parameters
                seen_wake = self._uorb_wake_seq
            if params is not None:
                self._poll_one_cycle(params, read_topic)
            self._wait_poll_cycle(seen_wake)

    def _uorb_samples_fresh_locked(self, now_ns, *, margin_us=_UORB_FRESH_MARGIN_US):
        limit_ns = max(0, MAX_AGE_US - margin_us) * 1000
        if not self._battery_samples:
            return False
        _, before, after, _, confirmed = self._battery_samples[-1]
        if not confirmed or after > now_ns or not 0 <= now_ns - before <= limit_ns:
            return False
        resets = self.reset_state
        if resets is None or not 0 <= now_ns - resets[1] <= limit_ns:
            return False
        return True

    def wait_for_fresh_uorb(self, *, timeout_s=_UORB_WAIT_BUDGET_S, margin_us=_UORB_FRESH_MARGIN_US):
        """Wait within a bounded budget for the background uORB poller to commit fresh samples.

        Performs no synchronous I/O and never accepts a stale or missing sample as fresh:
        on timeout, the caller proceeds and FrameStamp.age(MAX_AGE_US) still vetoes stale evidence.
        """
        thread = self.thread
        if thread is None or not thread.is_alive() or self.stop.is_set():
            return False
        with self._uorb_ready:
            if self.parameters is None or self._bad_pack:
                return False
            if self._uorb_samples_fresh_locked(time.monotonic_ns(), margin_us=margin_us):
                return True
            deadline = time.monotonic() + max(0.0, timeout_s)
            self._uorb_waiters += 1
            self._uorb_wake_seq += 1
            self._uorb_ready.notify_all()
            try:
                while not self.stop.is_set() and self.parameters is not None and not self._bad_pack:
                    if self._uorb_samples_fresh_locked(time.monotonic_ns(), margin_us=margin_us):
                        return True
                    if not thread.is_alive():
                        return False
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    self._uorb_ready.wait(min(remaining, 0.05))
            finally:
                self._uorb_waiters -= 1
        return False

    def _truth_thread_state(self):
        return {"started_us": self._truth_started_us, "exited_us": self._truth_exited_us,
                "alive": (self._truth_thread is not None and self._truth_exited_us is None
                          and self._truth_thread.is_alive()),
                "exception": self._truth_exception, "trace_error": self._truth_trace_error,
                "container_id": self._truth_container_id}

    @staticmethod
    def _exception_details(exc):
        return {"type": type(exc).__name__, "message": str(exc)[:256]}

    def _trace_truth(self, event, **details):
        if self._truth_record is None:
            return
        try:
            self._truth_record({"message_type": "scenario_visible_truth_poll", "event": event,
                                "thread": self._truth_thread_state(), **details})
        except Exception as exc:
            # Trace failures cannot change samples, gates or flight execution.
            self._truth_trace_error = self._exception_details(exc)

    def _record_truth_sample(self, row, received, **binding):
        if self._truth_record is None:
            return
        try:
            self._truth_record({"message_type": "scenario_visible_truth_sample", "basis": "ASSUMED_SIM",
                                "hrt_us": row["timestamp"], "received_us": received, **binding,
                                **{key: row[key] for key in (
                                    "x", "y", "z", "vx", "vy", "vz", "ref_alt", "ref_lat", "ref_lon",
                                    "xy_reset_counter", "z_reset_counter", "vxy_reset_counter", "vz_reset_counter",
                                )}})
        except Exception as exc:
            self._truth_trace_error = self._exception_details(exc)

    def _poll_truth(self, docker, container_id):
        self._truth_started_us = time.monotonic_ns() // 1000
        self._trace_truth("started")
        # Long missions have exhibited temporary idle streams before reaching
        # the fault point. Keep the process and HRT fences across a reconnect.
        if self._trace_process_binding:
            self._truth_stream_cursor = [None, None]
        try:
            while not self.stop.is_set():
                try:
                    self._run_truth_poll(docker, container_id)
                    break
                except TimeoutError as exc:
                    if self._truth_stream_cursor is None:
                        raise
                    self._truth_exception = self._exception_details(exc)
                    self._clear_truth("mc_truth_listener_unavailable")
                    self._trace_truth("stream_idle", gap="mc_truth_listener_unavailable")
                    self.stop.wait(0.25)
        except Exception as exc:
            self._truth_exception = self._exception_details(exc)
            self._clear_truth("mc_truth_invalid_fields" if str(exc) == "mc_truth_invalid_fields"
                              else "mc_truth_listener_unavailable")
        finally:
            self._truth_exited_us = time.monotonic_ns() // 1000
            # The live reader uses this cache sentinel even when the ring is full.
            # At requested shutdown, report it as an exit gap only if still short.
            with self.lock:
                gap = self._truth_gap
                if self.stop.is_set() and gap == "mc_truth_insufficient_samples" and len(self._truth_samples) >= 3:
                    gap = None
            self._trace_truth("exited", gap=gap)

    @contextmanager
    def _truth_stream(self, argv):
        # A selector bounds shutdown even when PX4 or the Docker client stalls.
        with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, bufsize=0) as proc:
            with DefaultSelector() as selector:
                selector.register(proc.stdout, EVENT_READ)

                def chunks():
                    deadline = time.monotonic() + _TRUTH_IDLE_S
                    while not self.stop.is_set():
                        if not selector.select(0.1):
                            if time.monotonic() < deadline:
                                continue
                            raise TimeoutError("truth stream idle")
                        chunk = proc.stdout.read(_TRUTH_RECORD_BYTES)
                        if not chunk:
                            raise OSError(f"truth stream closed (exec status {proc.poll()})")
                        deadline = time.monotonic() + _TRUTH_IDLE_S
                        yield chunk

                def lines():
                    for line in _stream_lines(chunks()):
                        if self.stop.is_set():
                            return
                        yield line

                try:
                    yield proc.stdin, lines()
                finally:
                    proc.stdin.close()
                    try:
                        proc.wait(timeout=0.25)
                    except subprocess.TimeoutExpired:
                        proc.terminate()
                        try:
                            proc.wait(timeout=0.25)
                        except subprocess.TimeoutExpired:
                            proc.kill()

    def _run_truth_poll(self, docker, container_id):
        listener = (_PX4 + "-listener", TOPIC, "-i", "0", "-n", str(_TRUTH_WINDOW))
        argv = [docker, "exec", "-i", container_id, "/bin/sh", "-c", _TRUTH_STREAM_EXEC,
                "x1-truth", _PX4, *listener]
        cursor = self._truth_stream_cursor
        boot, last_hrt = cursor if cursor is not None else (None, None)
        params = begin = None
        raw = bytearray()
        number = 0
        measurements = []
        with self._truth_stream(argv) as (control, lines):
            for line in lines:
                if line == _TRUTH_BOOT_CHANGED.lstrip(b"\n"):
                    self._clear_truth("mc_truth_boot_changed")
                    return
                if ready := _TRUTH_READY.fullmatch(line):
                    if boot is not None and boot != ready[1]:
                        self._clear_truth("mc_truth_boot_changed")
                        return
                    if begin is not None:
                        raise ValueError("mc_truth_invalid_fields")
                    boot = ready[1]
                    if cursor is not None:
                        cursor[0] = boot
                    with self.lock:
                        params = self.parameters
                        begin = time.monotonic_ns() // 1000
                    if control.write(b"X1-LISTEN\n") != len(b"X1-LISTEN\n"):
                        raise OSError("short truth stream control write")
                    raw.clear()
                    number = 0
                    measurements.clear()
                elif sample := _TRUTH_SAMPLE.fullmatch(line):
                    if boot is None or sample[1] != boot:
                        self._clear_truth("mc_truth_boot_changed")
                        return
                    if begin is None or number >= _TRUTH_WINDOW:
                        raise ValueError("mc_truth_invalid_fields")
                    received = time.monotonic_ns() // 1000
                    number += 1
                    if params is not None:
                        try:
                            binding = (self.identity, params.generation, params.parameter_sha256, params.generation)
                            reading = LiveTruthSample.read_stream(
                                raw.decode("utf-8"), begin, received, binding,
                                px4_pid=boot.decode("ascii"), number=number,
                            )
                        except ValueError as exc:
                            reason = str(exc)
                            self._clear_truth(reason if reason == "mc_truth_stale" else "mc_truth_invalid_fields")
                        else:
                            _log_truth_row(received, number, reading.row)
                            hrt = reading.row["timestamp"], reading.row["timestamp_sample"]
                            if last_hrt is not None and any(a < b for a, b in zip(hrt, last_hrt, strict=True)):
                                self._clear_truth("mc_truth_hrt_not_increasing")
                                return
                            new_publication = last_hrt is None or hrt[0] != last_hrt[0]
                            duplicate = hrt == last_hrt
                            last_hrt = hrt
                            if cursor is not None:
                                cursor[1] = hrt
                            if not duplicate:
                                measurement = self._cache_truth(params, reading, received)
                                if measurement is not None:
                                    measurements.append(measurement)
                            if self._truth_diagnostics and new_publication:
                                self._record_truth_sample(reading.row, received, **(
                                    {"process_boot_sha256": sha256(container_id.encode() + b"/" + boot).hexdigest()}
                                    if self._trace_process_binding else {}))
                    raw.clear()
                elif done := _TRUTH_DONE.fullmatch(line):
                    if begin is None:
                        raise ValueError("mc_truth_invalid_fields")
                    status = int(done[1])
                    if status or not number or raw.strip():
                        self._clear_truth("mc_truth_listener_unavailable" if status or not number
                                          else "mc_truth_invalid_fields")
                    if self._truth_diagnostics:
                        end = time.monotonic_ns() // 1000
                        self._trace_truth("stream_window", boot=boot.decode("ascii"), begin_us=begin,
                                          end_us=end, elapsed_us=end - begin, exit_code=status,
                                          notifications=number, samples=measurements[:],
                                          cache_count=len(self._truth_samples), gap=self._truth_gap,
                                          tail=_truth_summary(raw))
                    begin = None
                    # Topic can be absent before startup. Avoid a hot retry loop.
                    if status or not number:
                        self.stop.wait(0.04)
                elif begin is not None:
                    raw.extend(line)
                    if len(raw) > _TRUTH_RECORD_BYTES:
                        raise ValueError("mc_truth_invalid_fields")
                elif line.strip():
                    raise ValueError("mc_truth_invalid_fields")

    def _cache_truth(self, params, reading, received):
        with self.lock:
            if self.parameters is not params:
                return None  # A window authorised before a fault cannot seed the new generation.
            # Stamp after validation, under the cache lock. A frame may only
            # use evidence committed before its receive time.
            cached = time.monotonic_ns() // 1000
            if cached - reading.oldest_host_us > MAX_AGE_US:
                self._invalidate_truth("mc_truth_stale")
                return None
            reading = replace(reading, host_end_us=cached)
            self._truth_samples = (*self._truth_samples, reading)[-_TRUTH_HISTORY:]
            self._truth_gap = "mc_truth_insufficient_samples"
            if self._truth_diagnostics:
                self._truth_sequence += 1
                return {"sequence": self._truth_sequence, "hrt_us": reading.row["timestamp"],
                        "sample_hrt_us": reading.row["timestamp_sample"], "raw_sha256": reading.sha256,
                        "received_us": received, "cached_us": cached,
                        "publication_to_cache_upper_us": cached - reading.oldest_host_us
                        - (reading.row["timestamp"] - reading.row["timestamp_sample"])}
        return None

    def _clear_truth(self, reason):
        with self.lock:
            self._invalidate_truth(reason)

    def _invalidate_truth(self, reason):
        # Caller holds the lock, including on the battery-write edge.
        self._truth_samples, self._truth_gap = (), reason
        self._truth_epoch += 1

    def mc_bounds_readback(self, position, path, *, diagnostics=None):
        """Join the latest cached samples to this frame; no I/O or power certification."""
        with self.lock:
            samples, gap, sequence = self._truth_samples, self._truth_gap, self._truth_sequence
            epoch = self._truth_epoch
        if diagnostics is not None:
            diagnostics.update(estimate_hrt_us=position.source_us, frame_hrt_us=position.frame.hrt_us,
                               estimate_received_us=position.received_us, frame_received_us=position.frame.received_us,
                               estimate_clock="GLOBAL_POSITION_INT.time_boot_ms × 1000", cache_count=len(samples),
                               cache_gap=gap, poll_sequence=sequence, candidates=[])
        if self.terrain.source_sha256 != self.cap.dem_sha256:
            return None, "mc_truth_scope_mismatch"
        if len(samples) < 2:
            return None, gap
        def distance(pair):
            hrt = pair[1].row["timestamp_sample"]
            return abs(hrt - position.frame.hrt_us), abs(hrt - position.source_us)

        pairs = sorted(zip(samples[:-1], samples[1:], strict=True), key=distance)
        best_gap = None
        for previous, current in pairs:
            candidate = None if diagnostics is None else {
                "truth_raw_sha256": current.sha256,
                "truth_sample_hrt_us": current.row["timestamp_sample"],
                "truth_publish_hrt_us": current.row["timestamp"],
                "sample_minus_estimate_us": current.row["timestamp_sample"] - position.source_us,
                "frame_minus_publish_us": position.frame.hrt_us - current.row["timestamp"],
                "frame_minus_truth_end_us": position.frame.received_us - current.host_end_us,
                "frame_minus_truth_oldest_us": position.frame.received_us - current.oldest_host_us,
            }
            evidence, reason = live_position_truth(position, path, previous, current, dem=self.terrain,
                                                   seed=self._truth_seed, diagnostics=candidate)
            if candidate is not None:
                diagnostics["candidates"].append({**candidate, "reason": reason})
            if evidence is not None:
                with self.lock:
                    if self._truth_epoch != epoch:
                        return None, self._truth_gap
                return evidence, None
            best_gap = best_gap or reason
        return None, best_gap

    def _store_battery(self, params, hrt, before, after, voltage):
        with self.lock:
            if self.parameters is not params:
                return
            prior = self._battery_samples[-1] if self._battery_samples else None
            if prior is not None and hrt < prior[0]:
                self._bad_pack = True
            if prior is None or hrt > prior[0]:
                # The first sample after an edge can still describe the previous
                # generation. Do not certify until we observe a later integration.
                self._battery_samples.append((hrt, before, after, voltage, prior is not None))
                self._uorb_ready.notify_all()

    def close(self):
        self.stop.set()
        with self._uorb_ready:
            self._uorb_ready.notify_all()
        if self.thread is not None:
            self.thread.join(timeout=4.5)
        if self._truth_thread is not None:
            self._truth_thread.join(timeout=6.5)
        if self._electrical_thread is not None:
            self._electrical_thread.join(timeout=4.5)

    def __call__(self, *, state, now_ns, boot_ms, point, index):
        if self.producer is None:
            return None
        diagnose = self._truth_diagnostics and self.mc_battery
        battery_join = {} if diagnose else None
        with self.lock:
            params, resets = self.parameters, self.reset_state
            if params is None:
                return None
            # The streams interleave; a current global or GPS fix can be newer than
            # LOCAL_POSITION_NED by one PX4 tick. Include those sources in the scoped
            # evidence frame only. Keep the watchdog on the collector clock.
            base_hrt = boot_ms * 1000
            frame_hrt = base_hrt
            # The FW retask scope has the same interleaving: a global or GPS fix one PX4 tick
            # newer than the local sample made retask tickets fail with global_outside_frame_age
            # or gps_outside_frame_age under host load.
            if advances_frame_to_global(self.cap.profile_id, self.mc_battery) and point is not None:
                for name, field, scale in (
                    ("GLOBAL_POSITION_INT", "time_boot_ms", 1000),
                    ("GPS_RAW_INT", "time_usec", 1),
                ):
                    row, _ = _mav(state, name, self.peer, now_ns)
                    source_hrt = _time_us(row, field, scale)
                    if source_hrt is not None and 0 < source_hrt - base_hrt <= MAX_AGE_US:
                        frame_hrt = max(frame_hrt, source_hrt)
            stamp = FrameStamp(
                self.identity,
                str(now_ns),
                frame_hrt,
                now_ns // 1000,
                params.generation,
                params.parameter_sha256,
                params.generation,
            )
            hb, _ = _mav(state, "HEARTBEAT", self.peer, now_ns, max_age_us=1_500_000)
            battery = self._battery(state, now_ns, stamp, hb, diagnostics=battery_join)
            position, path, position_gaps = self._position(state, now_ns, stamp, point, hb, resets)
        gaps = list(position_gaps)
        live_truth = None
        stress = None
        envelope = descent = None
        truth_join = {} if diagnose else None
        phase_inputs = {} if diagnose else None
        if self.mc_battery and path is not None:
            if self._mc_bounds_readback is not None:
                # Existing trusted power/readback port. The live listener never uses it.
                truth = None
                try:
                    truth, envelope, descent = self._mc_bounds_readback(position, path)
                except _READ_ERRORS:
                    gaps.append(("position_truth", "mc_bounds_readback_failed"))
                residual = (position_truth_residual(truth)
                            if type(truth) is PositionTruthPair and truth.observation == position else None)
                if residual is None:
                    gaps.append(("position_truth", "mc_position_truth_missing" if truth is None
                                 else "mc_position_truth_join_invalid"))
                elif residual > position.fix_and_sync_bound_m:
                    gaps.append(("position_truth", "mc_position_truth_residual_exceeds_bound"))
                    position = path = None
                elif assumed_sim_distance_error(stamp, position) is not None:
                    position = replace(position, fix_and_sync_bound_m=residual)
                    path = replace(path, position_truth_sha256=truth.truth_source_sha256,
                                   mc_recovery=envelope if type(envelope) is MCRecoveryEnvelope else None,
                                   mc_descent=descent if type(descent) is MCImmediateDescentEnvelope else None)
            elif self._truth_seed is not None:
                try:
                    live_truth, truth_gap = self.mc_bounds_readback(position, path, diagnostics=truth_join)
                except _READ_ERRORS:
                    truth_gap = "mc_bounds_readback_failed"
                if live_truth is None:
                    gaps.append(("position_truth", truth_gap))
            else:
                gaps.append(("position_truth", "mc_bounds_readback_unwired"))
        scope = VerifiedSITLScope(
            self.cap,
            self.template,
            self.profile,
            self.identity,
            self.model_sha,
            _PX4_SHA,
            params,
            stamp,
            ((RETASK_STILL_AIR_WIND_ESTIMATE_MPS if self.cap.profile_id == RETASK_EVENT_PROFILE_ID else 0.0)
             if self.still_air else None),
            position,
            live_truth.pair if live_truth is not None else None,
        )
        ext, _ = _mav(state, "EXTENDED_SYS_STATE", self.peer, now_ns, max_age_us=1_500_000)
        residual_ok = live_truth is not None and live_truth.residual_m <= position.fix_and_sync_bound_m
        airborne_mc = bool(ext and ext.get("vtol_state") == 3 and ext.get("landed_state") == 2)
        armed = bool(hb and type(hb.get("base_mode")) is int and hb["base_mode"] & 128)
        if phase_inputs is not None:
            phase_inputs.update({"provider_rejections": [reason for blocked, reason in (
                (path is None, "position_or_path_readback_missing"),
                (scope.position_truth is None, "joined_position_truth_missing"),
                (live_truth is not None and not residual_ok, "position_truth_residual_exceeds_bound"),
                (not airborne_mc, "extended_sys_state_airborne_mc_unverified"),
                (not armed, "heartbeat_armed_unverified"),
            ) if blocked], "residual_m": live_truth.residual_m if live_truth is not None else None,
                "residual_limit_m": position.fix_and_sync_bound_m if position is not None else None,
                "vtol_state": ext.get("vtol_state") if ext else None,
                "landed_state": ext.get("landed_state") if ext else None,
                "base_mode": hb.get("base_mode") if hb else None})
        if residual_ok and airborne_mc and armed:
            path = replace(path, position_truth_sha256=live_truth.pair.truth_source_sha256)
            envelope, descent, stress = sign_mc_stress(
                scope, path, home=self.home, dem_sha256=self.terrain.source_sha256,
                native=self.native, guards=self.guards, seed=self._truth_seed,
                truth_altitude_m=live_truth.truth_ne_amsl[2], diagnostics=phase_inputs,
            )
            path = replace(path, mc_recovery=envelope, mc_descent=descent,
                           position_truth_sha256=path.position_truth_sha256 if stress else None)
        if self.mc_battery and path is not None:
            if live_truth is not None and live_truth.residual_m > position.fix_and_sync_bound_m:
                gaps.append(("position_truth", "mc_position_truth_residual_exceeds_bound"))
            if type(envelope) is not MCRecoveryEnvelope:
                gaps.append(("mc_recovery", "mc_phase_envelope_missing"))
            if type(descent) is not MCImmediateDescentEnvelope:
                gaps.append(("mc_descent", "mc_descent_power_missing"))
        clock = None
        if (
            hb is not None
            and self.watchdog is not None
            and self._watchdog_margin_s is not None
            and self.watchdog(boot_ms, now_ns, self._watchdog_margin_s)
        ):
            clock = ClockReadback(
                stamp,
                stamp.hrt_us,
                stamp.received_us,
                stamp.timebase,
                canonical_sha256(
                    [
                        self.cap.scope_sha256,
                        params.parameter_sha256,
                        self._watchdog_margin_s,
                        boot_ms,
                        now_ns,
                        _MENU,
                    ]
                ),
                CLOCK_SOURCES,
                True,
                ClockRule.NONE,
                tuple((action, ClockRule.NONE) for action in _MENU),
            )
        if clock is None:
            gaps.append(("h", "heartbeat_unavailable" if hb is None else "watchdog_unverified"))
        diagnostics = None
        if diagnose:
            diagnostics = {"position_truth_poll": {"thread": self._truth_thread_state(),
                                                   "join": truth_join,
                                                   "gap": next((r for g, r in gaps if g == "position_truth"), None)},
                           "mc_phase_inputs": phase_inputs, "battery_join": battery_join}
        flight = None
        if self._propulsion_sample is not None:
            if airborne_mc and armed:
                flight = propulsion_readback(stamp, self._propulsion_sample(stamp),
                    dynamics_sha256=self._propulsion_dynamics_sha256, envelope=self._propulsion_envelope)
            if flight is None:
                gaps.append(("u", "propulsion_readback_unavailable"))
        return VisibleFrameCapture(scope, battery, clock=clock, path=path, flight=flight,
                                   gaps=tuple(gaps), position_truth_manifest=(
                                       live_truth.manifest if live_truth is not None else None),
                                   mc_stress_manifest=stress, diagnostics=diagnostics), self.producer

    def _battery(self, state, now_ns, stamp, hb, *, diagnostics=None):
        if diagnostics is not None:
            diagnostics.update(
                frame_hrt_us=stamp.hrt_us,
                raw_cache_count=len(self._battery_samples),
                latest_wire_vehicle_ms=state.received_vehicle_ms.get("BATTERY_STATUS"),
                latest_wire_receive_ns=state.received_monotonic_ns.get("BATTERY_STATUS"),
            )
        mode = hb.get("base_mode") if hb else None
        armed = type(mode) is int and bool(mode & 128)
        if hb is not None and not armed and self._armed_once:
            self._bad_pack = True  # The pinned simulator recharges on disarm.
        if not armed:
            return None
        self._armed_once = True
        row, wire_us = _mav(state, "BATTERY_STATUS", self.peer, now_ns)
        if row is None or row.get("id") != 0:
            return None
        counts = tuple(row.get(k) for k in ("current_consumed", "energy_consumed"))
        if wire_us != self._last_wire:
            for index, count in enumerate(counts):
                if type(count) is int and count >= 0:
                    self._bad_pack |= count < self._last_counts.get(index, count)
                    self._last_counts[index] = max(count, self._last_counts.get(index, count))
                elif (
                    index in self._last_counts
                ):  # Sentinel after a real count is a loss of continuity.
                    self._bad_pack = True
            self._last_wire = wire_us
        # In this exact image 0 mAh with unknown current is not an independent
        # calibrated meter, and -1 hJ is an unknown. Never normalize either to Wh.
        if (
            self._bad_pack
            or counts != (0, -1)
            or row.get("current_battery") != -1
        ):
            return None
        # The worker may commit a publication newer than the captured pose.
        # Use the latest poll that had completed and was published by this frame.
        sample = next((item for item in reversed(self._battery_samples)
                       if item[0] <= stamp.hrt_us and item[2] <= now_ns), None)
        if sample is None:
            return None
        hrt, before, after, volts, generation_confirmed = sample
        if diagnostics is not None:
            diagnostics.update(
                raw_source_us=hrt, raw_read_started_ns=before, raw_read_finished_ns=after,
                raw_generation_confirmed=generation_confirmed,
            )
        if (
            not generation_confirmed
            or stamp.age(source_us=hrt, received_us=before // 1000, timebase=stamp.timebase) is None
        ):
            return None
        wire_ms = state.received_vehicle_ms.get("BATTERY_STATUS")
        if (
            type(wire_ms) is int
            and wire_ms * 1000 > stamp.hrt_us
            and advances_frame_to_global(self.cap.profile_id, self.mc_battery)
        ):
            wire_ms = self._prior_battery_wire_ms(state, stamp, now_ns, row)
        if diagnostics is not None:
            diagnostics["selected_wire_vehicle_ms"] = wire_ms
        if type(wire_ms) is not int or not 0 <= stamp.hrt_us - wire_ms * 1000 <= MAX_AGE_US:
            return None
        pack = row.get("voltages")
        if (
            not isinstance(pack, (list, tuple))
            or len(pack) != 10
            or any(type(v) is not int for v in pack)
            or not 0 < pack[0] < 65535
            or any(v != 65535 for v in pack[1:])
        ):
            return None
        # The wire and uORB observations may sample different instants. Use
        # uORB for the actual HRT interval but reject conflicts, including an
        # old nominal voltage paired with the new low-battery event.
        drain = self.parameters.drain_s
        max_delta = 1.8 * (MAX_AGE_US / 1_000_000) / drain + 0.004
        if not 14398 <= pack[0] <= 16202 or abs(pack[0] / 1000 - volts) > max_delta:
            return None
        return RawBatterySample(
            stamp.identity,
            hrt,
            before // 1000,
            hrt,
            0,
            stamp.timebase,
            stamp.parameter_generation,
            stamp.parameter_sha256,
            stamp.fault_generation,
            self.producer.arm_epoch,
            volts,
            0.002,
            0,
            hrt,
            row["id"],
            row.get("charge_state"),
            row.get("fault_bitmask"),
            True,
            False,
            True,
        )

    def _prior_battery_wire_ms(self, state, stamp, now_ns, latest):
        # BATTERY_STATUS has no PX4 source time. A newer packet's receive clock
        # can lead the pose because it was stamped by another MAVLink stream.
        # Require an older packet with its original clocks and uninterrupted
        # agreement on every field used for the raw-voltage proof.
        fields = ("id", "voltages", "current_consumed", "energy_consumed",
                  "current_battery", "charge_state", "fault_bitmask")
        if not state.battery_history or state.battery_history[-1] != (
            state.get("BATTERY_STATUS"), state.received_monotonic_ns["BATTERY_STATUS"],
            state.received_vehicle_ms["BATTERY_STATUS"],
        ):
            return None
        for message, ns, boot_ms in reversed(state.battery_history[:-1]):
            row = MavlinkReader._mapping(message)
            if ((row.get("_source_system"), row.get("_source_component")) != self.peer
                    or any(row.get(key) != latest.get(key) for key in fields)
                    or type(boot_ms) is not int or ns < self._battery_generation_started_ns
                    or not 0 <= now_ns - ns <= MAX_AGE_US * 1000):
                break
            if 0 <= stamp.hrt_us - boot_ms * 1000 <= MAX_AGE_US:
                return boot_ms
        return None

    def _position(self, state, now_ns, stamp, point, hb, resets):
        fix, fix_us = _mav(state, "GPS_RAW_INT", self.peer, now_ns)
        global_row, pos_us = _mav(state, "GLOBAL_POSITION_INT", self.peer, now_ns)
        local, local_us = _mav(state, "LOCAL_POSITION_NED", self.peer, now_ns)
        gps = _time_us(fix, "time_usec")
        source = _time_us(global_row, "time_boot_ms", 1000)
        local_source = _time_us(local, "time_boot_ms", 1000)
        gaps = []
        if point is None:
            gaps.append(("position", "collector_position_missing"))
        if not fix or type(fix.get("fix_type")) is not int or fix["fix_type"] < 3:
            gaps.append(("position", "fresh_peer_3d_gps_missing"))
        if any(t is None for t in (gps, source, local_source)):
            for name, source_us in (("gps", gps), ("global", source), ("local", local_source)):
                if source_us is None:
                    gaps.append(("position", f"{name}_source_time_missing_or_invalid"))
        else:
            if max(source, gps, local_source) - min(source, gps, local_source) > MAX_AGE_US:
                gaps.append(("position", "position_source_skew_exceeded"))
            for name, source_us, received_us in (("global", source, pos_us), ("gps", gps, fix_us),
                                                  ("local", local_source, local_us)):
                if stamp.age(source_us=source_us, received_us=received_us, timebase=stamp.timebase) is None:
                    gaps.append(("position", f"{name}_outside_frame_age"))
        if resets is None:
            gaps.append(("position", "reset_counter_readback_missing"))
        else:
            if source is not None and source - resets[3] < MAX_AGE_US:
                gaps.append(("position", "position_reset_guard_window"))
            if stamp.age(source_us=resets[0], received_us=resets[1] // 1000, timebase=stamp.timebase) is None:
                gaps.append(("position", "reset_counter_outside_frame_age"))
        if gaps:
            return None, None, tuple(gaps)
        # PR2a's fixed horizontal ASSUMED_SIM envelope, not MAVLink h_acc sigma.
        position = PositionObservation(
            stamp,
            source,
            pos_us,
            stamp.timebase,
            "iowa-dem-local-NE/AMSL",
            True,
            fix["fix_type"],
            False,
            8,
            1,
            1,
            21,
            point[:2],
        )
        # HEARTBEAT is a 1 Hz mode observation, not a time-stamped fix. The
        # caller independently requires a current EXTENDED_SYS_STATE for paths.
        mode = px4_mode(hb.get("custom_mode")) if hb else None
        v = tuple(local.get(k) for k in ("vx", "vy", "vz"))
        if mode is None or not all(type(x) in (float, int) and math.isfinite(x) for x in v):
            return position, None, (("paths", "mode_readback_missing" if mode is None
                                     else "local_velocity_invalid"),)
        duration = max(stamp.hrt_us - local_source, stamp.received_us - local_us) / 1_000_000
        speed = math.hypot(*v) + 2.0 * duration
        # MC envelope uses the scoped GNSS/DEM datum, with a 2 m vertical fix
        # allowance and certified maximum 3 m/s climb while the fix ages.
        altitude_error = (
            2.0 + 3.0 * max(stamp.hrt_us - source, stamp.received_us - pos_us) / 1_000_000
        )
        home, _ = _mav(state, "HOME_POSITION", self.peer, now_ns, max_age_us=3_000_000)
        home_match = self._home(home, global_row)
        native = tuple((key, self.guards[key]) for key in self.native)
        actions = {"land-now"} if dict(native) == self.native and self.still_air else set()
        if home_match and actions:
            actions.add("return")
        path = PathReadback(
            stamp,
            source,
            pos_us,
            stamp.timebase,
            canonical_sha256(
                [stamp.frame_id, point, local_source, v, home_match, stamp.parameter_sha256]
            ),
            mode,
            point,
            altitude_error,
            speed,
            revision=self.revision,
            native_home_ne_amsl=self.home if home_match else None,
            native_parameters=native,
            verified_native_actions=frozenset(actions),
        )
        return position, path, ()

    def _home(self, home, global_row):
        if not home:
            return False
        latitude, longitude, altitude, rel = (
            home.get("latitude"),
            home.get("longitude"),
            home.get("altitude"),
            global_row.get("relative_alt"),
        )
        if not all(type(x) is int for x in (latitude, longitude, altitude, rel)):
            return False
        if not (
            -900_000_000 <= latitude <= 900_000_000 and -1_800_000_000 <= longitude <= 1_800_000_000
        ):
            return False
        ne = self.terrain.local_from_wgs84(latitude / 1e7, longitude / 1e7)
        return (
            math.dist(ne, self.home[:2]) <= 1
            and abs(altitude / 1000 - self.home[2]) <= 1
            and self.pad_error >= 1
            and abs(global_row["alt"] - rel - altitude) <= 1000
        )
