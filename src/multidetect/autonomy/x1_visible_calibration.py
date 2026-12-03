"""X1 C1 scoped proof producers. ASSUMED_SIM，换真机必须实测.

Only a trusted collector can supply readbacks and same-frame observations. Neither
legacy MAVLink SOC nor the generated template is a runtime readback. The truth residual is an evidence bound, independent of navigation.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from fractions import Fraction
from hashlib import sha256
from math import ceil, dist, floor, inf, isqrt, isfinite
from typing import TYPE_CHECKING

from .airframe_profile import AirframeProfile
from .serialization import canonical_sha256, strict_json_loads
from .x1_corridor import X1CorridorLowering
from .x1_mission import FW_PASS_MAX_STEP_M, MC_RETURN_SPEED_MPS, POSITION_MARGIN_M
from .x1_mission_first import Action, Battery, Quality
from .x1_sitl_policy import (
    MC_BATTERY_FAULT_PCT, RETASK_EVENT_PROFILE_ID, SITLMissionFirstPolicy, is_issued, matches_package,
)
from .x1_visible_battery import BASIS, _round_float, _scalar, battery_from_visible_wh

if TYPE_CHECKING:
    from .mission_package import MissionPackage
    from .x1_visible_evidence import VisiblePackageConstants
    from .x1_visible_flight import FlightReadback
    from .x1_visible_recovery import ClockReadback, PathReadback

DISCLAIMER = "ASSUMED_SIM，换真机必须实测"
PRODUCER_ID = "x1-visible-c1-pr2a/v1"
PX4_PIN = "83c4f4e580558816f0e398918f66358988004696"
MAX_AGE_US = 500_000
TRUTH_JOIN_US = 50_000
PX4_TRUTH_IMAGE_ID = "sha256:871d3f3ea016a585834ce82e2f55c3116b7bf904940db45cbd7b4155de39c55d"
_CAPACITY = Fraction("95.04")
_MAX_COUNTER = 2**31 - 1
_DATUM = "iowa-dem-local-NE/AMSL"


def _ceil_tenth(x):
    return ceil(x * 10) / 10


def _wh_wire(lo, hi):
    return floor(lo * 10) / 10, _ceil_tenth(hi)


@dataclass(frozen=True, slots=True)
class SitlIdentity:
    """Read back, not filled from expected values; one collector-owned PX4 boot."""

    image_id: str
    px4_revision: str
    world_sha256: str
    model_sha256: str
    bridge_sha256: str
    transport: str
    session: str
    boot: str
    sysid: int
    compid: int


@dataclass(frozen=True, slots=True)
class BatteryReadback:
    generation: int
    parameter_sha256: str  # Effective snapshot, including source/overrides and failsafes.
    drain_s: float
    floor_pct: float
    capacity_mah: int
    cells: int
    empty_v: float
    charged_v: float
    simulator_only: bool
    current_override_off: bool
    applied: bool

    def model(self, *, fault_pct=17):
        drain, floor_pct, empty, charged = map(_scalar, (
            self.drain_s, self.floor_pct, self.empty_v, self.charged_v))
        if (type(self.generation) is not int or self.generation < 0
                or not _digest(self.parameter_sha256) or self.simulator_only is not True
                or self.current_override_off is not True or self.applied is not True
                or type(self.capacity_mah) is not int or self.capacity_mah != 6600
                or type(self.cells) is not int or self.cells != 4
                or (drain, floor_pct) not in {(1800, 50), (1, fault_pct)}
                or (empty, charged) != (Fraction("3.6"), Fraction("4.05"))):
            raise ValueError("unverified SITL battery parameter snapshot")
        return drain, floor_pct / 100, self.cells * empty, self.cells * (charged - empty)


def _digest(value):
    return (isinstance(value, str) and len(value) == 64
            and all(c in "0123456789abcdef" for c in value))


@dataclass(frozen=True, slots=True)
class FrameStamp:
    identity: SitlIdentity
    frame_id: str
    hrt_us: int
    received_us: int  # Host monotonic; never subtracted from HRT.
    parameter_generation: int
    parameter_sha256: str
    fault_generation: int
    timebase: str = "px4_hrt"

    def age(self, *, source_us, received_us, timebase):
        if (self.timebase != "px4_hrt" or timebase != self.timebase or not self.frame_id
                or not all(type(t) is int and t >= 0 for t in (
                    self.hrt_us, source_us, self.received_us, received_us, self.fault_generation))
                or not 0 <= self.hrt_us - source_us <= MAX_AGE_US
                or not 0 <= self.received_us - received_us <= MAX_AGE_US):
            return None
        return self.hrt_us - source_us


@dataclass(frozen=True, slots=True)
class PositionObservation:
    frame: FrameStamp
    source_us: int
    received_us: int
    timebase: str
    datum: str
    same_estimator_and_reference: bool
    gps_fix_type: int
    reset: bool
    fix_and_sync_bound_m: float  # Independent, per-ticket bound; not reported EKF sigma.
    transform_bound_m: float
    reference_bound_m: float
    speed_upper_mps: float
    fix_ne_m: tuple[float, float] | None = None  # Collector fix, never truth.


def assumed_sim_distance_error(frame: FrameStamp, observation: PositionObservation | None):
    """C1's fixed horizontal envelope, only for an admitted observation of this frame."""
    if (observation is None or observation.frame != frame or observation.datum != _DATUM
            or observation.same_estimator_and_reference is not True or observation.reset is not False
            or type(observation.gps_fix_type) is not int or observation.gps_fix_type < 3
            or frame.age(source_us=observation.source_us, received_us=observation.received_us,
                         timebase=observation.timebase) is None):
        return None
    try:
        for value, maximum in ((observation.fix_and_sync_bound_m, 8),
                               (observation.transform_bound_m, 1),
                               (observation.reference_bound_m, 1), (observation.speed_upper_mps, 21)):
            if not 0 <= _scalar(value) <= maximum:
                return None
    except ValueError:
        return None
    return 8 + 1 + 1 + 21 * MAX_AGE_US / 1_000_000


@dataclass(frozen=True, slots=True)
class VerifiedSITLScope:
    """Bindings from the admitted policy, exact files, and runtime readback port.

    expected_model/bridge_sha256 are a deployment allowlist, separate from the
    hashes observed inside the running container. Unresolved resources abstain.
    Position observations are optional and must refer to this exact frame.
    """

    capability: SITLMissionFirstPolicy
    template_bytes: bytes
    profile_bytes: bytes
    readback: SitlIdentity
    expected_model_sha256: str
    expected_bridge_sha256: str
    parameters: BatteryReadback
    frame: FrameStamp
    wind_upper_mps: float | None = None
    position: PositionObservation | None = None
    position_truth: PositionTruthPair | None = None

    def verified(self):
        cap, readback = self.capability, self.readback
        if not is_issued(cap):
            return False
        try:
            fault_pct = MC_BATTERY_FAULT_PCT.get(cap.profile_id)
            self.parameters.model(fault_pct=fault_pct)
            battery_state = (self.parameters.drain_s, self.parameters.floor_pct, self.frame.fault_generation)
            nominal = battery_state == (1800, 50, 0)
            injected = (fault_pct is not None
                        and battery_state == (1, fault_pct, 1) and self.parameters.generation == 1)
            return bool(
                readback == self.frame.identity
                and readback.image_id == cap.image_id and readback.px4_revision == PX4_PIN
                and readback.world_sha256 == cap.world_sha256 and readback.transport == "isolated-sitl"
                and readback.session == cap.run_nonce and readback.boot
                and all(type(i) is int and 1 <= i <= 255 for i in (readback.sysid, readback.compid))
                and _digest(self.expected_model_sha256) and _digest(self.expected_bridge_sha256)
                and readback.model_sha256 == self.expected_model_sha256
                and readback.bridge_sha256 == self.expected_bridge_sha256
                and sha256(self.template_bytes).hexdigest() == cap.template_sha256
                and sha256(self.profile_bytes).hexdigest() == cap.airframe_profile_sha256
                and (nominal or injected) and type(self.frame.fault_generation) is int
                and self.frame.age(source_us=self.frame.hrt_us, received_us=self.frame.received_us,
                                   timebase=self.frame.timebase) == 0
                and type(self.frame.parameter_generation) is int
                and self.frame.parameter_generation == self.parameters.generation
                and self.frame.parameter_sha256 == self.parameters.parameter_sha256)
        except (TypeError, ValueError):
            return False


def derive_visible_package_constants(
    package: MissionPackage, profile: AirframeProfile, compiled: X1CorridorLowering | None,
    scope: VerifiedSITLScope,
) -> VisiblePackageConstants:
    """Bind scoped constants to the real package, profile, lowering and readback.

    Route constants describe candidate shapes, not an action admission or a
    collision survey. Distance stays missing without a per-ticket position gate.
    """
    from .x1_visible_evidence import RouteEnvelope, VisiblePackageConstants

    empty = VisiblePackageConstants()
    cap = scope.capability
    if not scope.verified() or not matches_package(cap, package):
        return empty
    if cap.profile_id in MC_BATTERY_FAULT_PCT:
        if compiled is not None or package.document["budget"].get("battery_capacity_wh") != 95.04:
            return empty
        profile_doc = strict_json_loads(scope.profile_bytes, name="airframe profile")
        pinned_profile = AirframeProfile.from_mapping(profile_doc)
        # PR145's matched package authorizes native MC paths, not the C1 FW
        # suffix or its route formulas. Only scoped, frame-derived bounds.
        if profile != pinned_profile:
            return empty
        wind_ok = (type(scope.wind_upper_mps) in (int, float)
                   and 0 <= scope.wind_upper_mps <= profile.endurance.wind_margin_mps)
        distance_error = assumed_sim_distance_error(scope.frame, scope.position) if wind_ok else None
        truth = scope.position_truth
        if distance_error is not None and type(truth) is PositionTruthPair and truth.observation == scope.position:
            residual = position_truth_residual(truth)
            if residual is not None and isfinite(residual):
                distance_error = max(distance_error, residual)
        return VisiblePackageConstants(
            authorized_actions=frozenset({Action.RETURN, Action.LAND_NOW}),
            distance_error_m=distance_error,
            max_ground_speed_mps=21 if wind_ok else None, battery_capacity_wh=float(_CAPACITY),
            basis=BASIS, scope="SITL-only",
        )
    if (type(compiled) is not X1CorridorLowering or len(compiled.legs) != 3
            or compiled.standoff_gate_enabled or package.document["budget"].get("battery_capacity_wh") != 95.04):
        return empty
    pinned_profile = AirframeProfile.from_mapping(strict_json_loads(scope.profile_bytes, name="airframe profile"))
    template = strict_json_loads(scope.template_bytes, name="ASSUMED_SIM template")
    faults = template["scope"]["retask_event_faults"] if cap.profile_id == RETASK_EVENT_PROFILE_ID else []
    motion_digest = canonical_sha256(dict(steps=[asdict(s) for s in compiled.steps], faults=faults,
                                         profile_sha256=cap.airframe_profile_sha256,
                                         world_sha256=cap.world_sha256, image=template["scope"]["image"],
                                         wind_plugin_sha256=None))
    if pinned_profile != profile or motion_digest != cap.scope_sha256:
        return empty
    doc = package.document
    if (tuple(doc["home"]) != compiled.legs[0].start_ne or compiled.legs[-1].end_ne != tuple(doc["home"])
            or any(leg.end_ne != tuple(doc["places"].get(ref, ())) for leg, ref in zip(
                compiled.legs, ("poi:first-beacon", "poi:second-beacon")))
            or doc["budget"]["energy_wh"] != profile.endurance.battery_wh):
        return empty
    fw_phase = template["suffixes"]["1"]["value"]["legs"]
    mc, landing = fw_phase[-2:]
    transition = next(leg for leg in fw_phase if leg["phase"] == "transition")
    native = template["native"]
    rtl = native["return"]["3"]["value"]
    land = native["land-now"]["3"]["value"]
    # Check the actual admitted native/phase records rather than conferring rights
    # on a package that only copied the declared scope digest.
    evidence = doc["x1_live_evidence"]
    if (evidence.get("suffixes") != {k: x["value"] for k, x in template["suffixes"].items()}
            or evidence.get("native") != {kind: {k: x["value"] for k, x in rows.items()}
                                         for kind, rows in native.items()}):
        return empty
    bounds = package.assumed_sim_corridor
    if (bounds.fw_leg_peak_power_w != template["assumed_sim_corridor"]["fw_leg_peak_power_w"]
            or bounds.mc_peak_power_w != template["assumed_sim_corridor"]["mc_peak_power_w"]
            or bounds.min_ground_speed_mps != template["assumed_sim_corridor"]["min_ground_speed_mps"]):
        return empty
    home = tuple(doc["home"])
    legs = compiled.legs
    runout_m = FW_PASS_MAX_STEP_M + POSITION_MARGIN_M + profile.transition.timeout_s * (
        profile.max_airspeed_mps + profile.endurance.wind_margin_mps)
    duration_speed = min(bounds.min_ground_speed_mps,
                         profile.cruise_airspeed_mps - profile.endurance.wind_margin_mps)
    if compiled.runout_m != runout_m or duration_speed <= 0 or any(
        leg.duration_bound_s != leg.length_m / duration_speed for leg in legs
    ):
        return empty
    if (any(leg.index != i or leg.start_ne != (home if i == 1 else legs[i - 2].end_ne)
            or leg.end_ne != tuple(compiled.steps[i + 1].command.target_ned[:2][j] + home[j]
                                   for j in range(2))
            for i, leg in enumerate(legs, start=1))):
        return empty
    tail = max(0., *(sum(other.length_m for other in legs[i + 1:]) - dist(leg.end_ne, home)
                     for i, leg in enumerate(legs)))
    vmax = profile.max_airspeed_mps + profile.endurance.wind_margin_mps
    vmin = MC_RETURN_SPEED_MPS - profile.endurance.wind_margin_mps
    # C1's runout belongs to the separately charged MC leg, not tail excess.
    mc_s = max(template["airborne_retask"]["value"]["mc_s"], 18 + compiled.runout_m / vmin)
    overhead = mc_s + landing["duration_s"] + max(leg.duration_bound_s for leg in legs)
    powers = profile.endurance
    ref = max(powers.cruise_power_w, powers.hover_power_w, powers.climb_power_w,
              powers.descent_power_w, powers.loiter_power_w)
    cert = max(ref, bounds.fw_leg_peak_power_w, bounds.mc_peak_power_w,
               mc["peak_power_w"], landing["peak_power_w"], transition["peak_power_w"], land["peak_power_w"],
               *(leg["peak_power_w"] for leg in rtl["legs"]))
    rtl_first, rtl_last, _ = rtl["legs"]
    offset = dist(rtl_first["end"][:2], home)
    first_box = rtl["entry"]
    # The first leg charges 440 m longitudinally; the full surveyed entry
    # box is covered by its fixed time certificate, not by that nominal speed.
    first_distance = max(abs(n - rtl_first["end"][0]) for n in first_box[:2])
    rtl_speed = min(first_distance / rtl_first["duration_s"], offset / rtl_last["duration_s"])
    try:
        wind_ok = 0 <= _scalar(scope.wind_upper_mps) <= _scalar(profile.endurance.wind_margin_mps)
    except ValueError:
        wind_ok = False
    return VisiblePackageConstants(
        authorized_actions=frozenset({Action.CONTINUE, Action.RETURN, Action.LAND_NOW}),
        progress_energy_error_wh=float(_CAPACITY),
        battery_pct_error_points=ceil(100 * Fraction(1, 2) / _scalar(scope.parameters.drain_s)) + 3,
        distance_error_m=assumed_sim_distance_error(scope.frame, scope.position) if wind_ok else None,
        continue_route=RouteEnvelope(_ceil_tenth(tail + 1e-6), vmin, _ceil_tenth(overhead), 1) if wind_ok else None,
        return_route=RouteEnvelope(2 * offset, rtl_speed, sum(leg["duration_s"] for leg in rtl["legs"]), 0) if wind_ok else None,
        max_ground_speed_mps=vmax if wind_ok else None,
        min_travel_power_w=0.0, power_upper_factor=_round_float(Fraction(cert) / Fraction(ref), inf),
        transition_max_s=max(profile.transition.timeout_s, transition["duration_s"]),
        land_now_max_s=land["duration_s"],
        basis=BASIS, scope="SITL-only", battery_capacity_wh=float(_CAPACITY),
        energy_reserve_wh=max(doc["budget"]["reserve_energy_wh"], powers.reserve_fraction * doc["budget"]["energy_wh"]),
        continue_step_ids=frozenset(leg.source_step_id for leg in legs),
        terminal_mc_step_id=compiled.steps[-2].source_step_id,
    )


@dataclass(frozen=True, slots=True)
class CounterCalibration:
    source: str
    unit: str  # hJ or mAh; absent channels are declared absent, never autodropped.
    anchor_wh: tuple[float, float]
    count_error: float
    voltage_max_v: float | None = None
    voltage_min_v: float | None = None

    def remaining(self, count, extra_wh):
        start_lo, start_hi = map(_scalar, self.anchor_wh)
        err = _scalar(self.count_error)
        if not 0 <= start_lo <= start_hi <= _CAPACITY or not 0 <= err:
            raise ValueError("invalid counter calibration")
        lower, upper = max(0, count - err), count + err
        if self.unit == "hJ":
            used_lo, used_hi = lower / 36, upper / 36
        elif self.unit == "mAh":
            v_lo = 0 if self.voltage_min_v is None else _scalar(self.voltage_min_v)
            v_hi = _scalar(self.voltage_max_v)
            if not 0 <= v_lo <= v_hi or v_hi <= 0:
                raise ValueError("invalid mAh voltage bounds")
            used_lo, used_hi = lower * v_lo / 1000, upper * v_hi / 1000
        else:
            raise ValueError("unknown counter unit")
        return max(0, start_lo - used_hi - extra_wh), min(_CAPACITY, start_hi - used_lo)


@dataclass(frozen=True, slots=True)
class RawBatterySample:
    identity: SitlIdentity
    source_us: int  # uORB publication HRT
    received_us: int
    integration_us: int  # HRT of the last actual model integration, not wall time.
    min_frame_update_us: int  # Independently guaranteed integration after integration_us, or 0.
    timebase: str
    parameter_generation: int
    parameter_sha256: str
    fault_generation: int
    arm_epoch: str
    voltage_v: float
    voltage_error_v: float  # Raw/encoding/parameter error budget; assumed minimum below.
    integration_soc_error: float  # Cumulative update/interval arithmetic budget in SOC units.
    sequence: int
    battery_id: int
    charge_state: int
    fault_bitmask: int
    armed: bool
    force_empty: bool
    continuous_to_frame: bool
    counters: tuple[tuple[str, str, int], ...] = ()  # independent counts at the same source instant
    source: str = "uorb.battery_status.voltage_v"


@dataclass(frozen=True, slots=True)
class BatteryProof:
    quality: Quality
    reason: str
    b: tuple[float, float] | None = None
    basis: str = BASIS

    @property
    def battery(self):
        if self.quality is Quality.VERIFIED:
            return battery_from_visible_wh(self.b, float(_CAPACITY))
        return Battery(None, None, float(_CAPACITY), quality=self.quality)


class SitlBatteryProducer:
    """Single collector, one independently verified boot/pack/arm anchor.

    No implicit reset on a new parameter generation. Counters are audited and a
    credible rollback latches invalid until a new producer is explicitly bound
    to a verified new pack/boot (not merely a fault-parameter write-back).
    """

    def __init__(self, identity: SitlIdentity, arm_epoch: str, *,
                 counters: tuple[CounterCalibration, ...] = (), allow_battery_fault=False, fault_pct=17):
        self.identity = identity
        self.arm_epoch = arm_epoch
        self.allow_battery_fault = allow_battery_fault
        self.fault_pct = fault_pct
        self._channels = {(c.source, c.unit): c for c in counters}
        if not arm_epoch or len(self._channels) != len(counters) or any(not name for name, _ in self._channels):
            raise ValueError("counter sources and arm epoch must be independently bound")
        for calibration in self._channels.values():
            calibration.remaining(0, 0)
        # identity & pack are fixed, so (source, unit) completes the stream key.
        self._last = None
        self._invalid_counter = False

    def produce(self, frame: FrameStamp, parameters: BatteryReadback,
                sample: RawBatterySample | None) -> BatteryProof:
        missing = lambda reason: BatteryProof(Quality.MISSING, reason)
        invalid = lambda reason: BatteryProof(Quality.INVALID, reason)
        if (frame.identity != self.identity or frame.timebase != "px4_hrt"
                or self.identity.transport != "isolated-sitl" or self.identity.px4_revision != PX4_PIN):
            return invalid("wrong_session_boot_or_timebase")
        if self._invalid_counter:
            return invalid("counter_rollback_latched")
        if sample is None:
            return missing("no_raw_voltage")
        if (sample.identity != self.identity or sample.arm_epoch != self.arm_epoch
                or sample.timebase != frame.timebase or sample.source != "uorb.battery_status.voltage_v"
                or type(sample.battery_id) is not int or sample.battery_id != 0
                or type(sample.charge_state) is not int or sample.charge_state not in (1, 2, 3)
                or type(sample.fault_bitmask) is not int or sample.fault_bitmask != 0
                or sample.armed is not True or sample.force_empty is not False
                or sample.continuous_to_frame is not True):
            return invalid("unbound_or_faulted_battery")
        try:
            drain, floor_soc, v0, span = parameters.model(fault_pct=self.fault_pct)
        except ValueError:
            return invalid("parameters_not_read_back")
        if ((parameters.generation, parameters.parameter_sha256, frame.fault_generation) != (
                frame.parameter_generation, frame.parameter_sha256, sample.fault_generation)
                or (parameters.generation, parameters.parameter_sha256) != (
                    sample.parameter_generation, sample.parameter_sha256)
                or (drain == 1 and self.allow_battery_fault is not True)):
            return invalid("parameter_generation_race_or_fault_not_admitted")
        age = frame.age(source_us=sample.source_us, received_us=sample.received_us, timebase=sample.timebase)
        if age is None:
            return missing("sample_not_fresh")
        if (type(sample.integration_us) is not int or not 0 <= sample.integration_us <= sample.source_us
                or type(sample.min_frame_update_us) is not int
                or not 0 <= sample.min_frame_update_us <= frame.hrt_us - sample.integration_us):
            return invalid("integration_clock_unbound")
        age_hi = frame.hrt_us - sample.integration_us
        if age_hi > MAX_AGE_US:
            return missing("integration_not_fresh")
        if type(sample.sequence) is not int or not 0 <= sample.sequence < 2**63:
            return invalid("bad_sample_sequence")
        try:
            volts, voltage_error, soc_error = map(_scalar, (
                sample.voltage_v, sample.voltage_error_v, sample.integration_soc_error))
            if voltage_error < 0 or not 0 <= soc_error <= 1:
                raise ValueError("negative/unbounded error")
            voltage_error = max(voltage_error, Fraction("0.002"))
            measured_lo = max(floor_soc, (volts - voltage_error - v0) / span)
            measured_hi = min(1, (volts + voltage_error - v0) / span)
            if measured_lo > measured_hi:
                return invalid("voltage_outside_simulator_range")
            dt_hi = Fraction(age_hi, 1_000_000)
            dt_lo = Fraction(sample.min_frame_update_us, 1_000_000)
            lo = _CAPACITY * max(floor_soc, measured_lo - dt_hi / max(drain, 1) - soc_error)
            hi = _CAPACITY * min(1, max(floor_soc, measured_hi - dt_lo / max(drain, 1) + soc_error))
            counts = {(source, unit): count for source, unit, count in sample.counters}
        except (TypeError, ValueError):
            return invalid("malformed_sample_or_error_budget")
        if len(counts) != len(sample.counters) or set(counts) != set(self._channels):
            return invalid("counter_source_mismatch")
        if any(type(count) is not int or not 0 <= count <= _MAX_COUNTER for count in counts.values()):
            self._invalid_counter = True
            return invalid("counter_unavailable_or_overflow")
        if self._last is not None:
            old_sample, old_counts = self._last
            if (sample.sequence < old_sample.sequence or sample.source_us < old_sample.source_us
                    or sample.integration_us < old_sample.integration_us
                    or sample.parameter_generation < old_sample.parameter_generation
                    or sample.fault_generation < old_sample.fault_generation):
                return invalid("out_of_order_sample")
            if any(count < old_counts[channel] for channel, count in counts.items()):
                self._invalid_counter = True
                return invalid("counter_rollback")
            if sample.sequence == old_sample.sequence and sample != old_sample:
                return invalid("conflicting_sample_sequence")
        self._last = (sample, counts)
        # A discrete update after publication can also charge the preceding
        # scheduling gap. Use the whole integration-age budget conservatively.
        extra = _CAPACITY * (dt_hi / max(drain, 1) + soc_error)
        for channel, count in counts.items():
            other_lo, other_hi = self._channels[channel].remaining(count, extra)
            lo, hi = max(lo, other_lo), min(hi, other_hi)
        if lo > hi:
            return invalid("counter_and_voltage_disagree")
        return BatteryProof(Quality.VERIFIED, "raw_voltage_and_declared_counters", _wh_wire(lo, hi))


@dataclass(frozen=True, slots=True)
class VisibleFrameCapture:
    """Adapter output from the admitted host snapshot, never a model field."""

    scope: VerifiedSITLScope
    raw_battery: RawBatterySample | None
    clock: ClockReadback | None = None
    path: PathReadback | None = None
    flight: FlightReadback | None = None
    gaps: tuple[tuple[str, str], ...] = ()
    position_truth_manifest: dict | None = None
    mc_stress_manifest: dict | None = None
    diagnostics: dict | None = None


@dataclass(frozen=True, slots=True)
class VisibleFrameProof:
    capture: VisibleFrameCapture
    constants: VisiblePackageConstants
    battery_proof: BatteryProof
    clock_continuous: bool = False

    def recovery_b(self):
        """PR2a's composable v2 fragment, not a v2 renderer or action proof."""
        return {"b": list(self.battery_proof.b)} if self.battery_proof.b is not None else {}

    def ledger(self, *, request_key):
        scope = self.capture.scope
        cap = scope.capability
        return {
            "basis": BASIS, "scope": "SITL-only", "producer_id": PRODUCER_ID,
            "confidence": "T+D", "assumptions": DISCLAIMER,
            "position_sha256": canonical_sha256(asdict(scope.position)) if scope.position else None,
            "position_source_us": scope.position.source_us if scope.position else None,
            **({"position_truth_sha256": self.capture.path.position_truth_sha256}
               if self.capture.path and self.capture.path.position_truth_sha256 else {}),
            **({"position_truth_sha256": scope.position_truth.truth_source_sha256,
                "position_truth_status": scope.position_truth.publisher_status,
                "position_truth_residual_m": position_truth_residual(scope.position_truth),
                "position_truth_manifest": self.capture.position_truth_manifest}
               if scope.position_truth is not None else {}),
            **({"mc_stress_manifest": self.capture.mc_stress_manifest}
               if self.capture.mc_stress_manifest is not None else {}),
            "battery_source_us": self.capture.raw_battery.source_us if self.capture.raw_battery else None,
            "battery_received_us": self.capture.raw_battery.received_us if self.capture.raw_battery else None,
            "identity": asdict(scope.readback), "site_bounds_sha256": cap.site_bounds_sha256,
            "dem_sha256": cap.dem_sha256, "profile_sha256": cap.airframe_profile_sha256,
            "scope_sha256": cap.scope_sha256, "template_sha256": cap.template_sha256,
            "frame": asdict(scope.frame), "request_key": request_key,
            "sample_sha256": (canonical_sha256(asdict(self.capture.raw_battery))
                              if self.capture.raw_battery is not None else None),
            "battery_quality": self.battery_proof.quality.value, "battery_reason": self.battery_proof.reason,
            "b": self.battery_proof.b, "distance_error_m": self.constants.distance_error_m,
        }


@dataclass(frozen=True, slots=True)
class PositionTruthPair:
    """Time-joined truth and estimator in the same DEM datum."""

    observation: PositionObservation
    fix_ne_m: tuple[float, float]
    truth_ne_m: tuple[float, float] | None
    sync_error_m: float
    truth_datum: str
    phase: str
    seed: int
    truth_source_us: int | None = None  # HRT after clock alignment by the truth collector.
    truth_source_sha256: str | None = None
    publisher_status: str | None = None


def position_truth_residual(pair: PositionTruthPair):
    """Check the join before comparing the estimator with independent truth."""
    row = pair.observation
    publisher_join = pair.publisher_status in ("publisher_flagged", "sim_publisher_unflagged")
    if pair.publisher_status is not None and (
            not publisher_join or row.frame.identity.image_id != PX4_TRUTH_IMAGE_ID
            or row.frame.identity.transport != "isolated-sitl"
            or row.frame.identity.px4_revision != PX4_PIN or not row.frame.identity.boot
            or not row.frame.identity.session):
        return None
    join_limit = TRUTH_JOIN_US if publisher_join else MAX_AGE_US
    if (pair.truth_ne_m is None or pair.truth_datum != row.datum
            or not _digest(pair.truth_source_sha256)
            or type(pair.truth_source_us) is not int
            or not -(TRUTH_JOIN_US if publisher_join else 0) <= row.frame.hrt_us - pair.truth_source_us <= MAX_AGE_US
            or (row.fix_ne_m is not None and pair.fix_ne_m != row.fix_ne_m)):
        return None
    try:
        n, e = map(_scalar, pair.fix_ne_m)
        tn, te = map(_scalar, pair.truth_ne_m)
        sync = _scalar(pair.sync_error_m)
        # Include the bound on motion between the two source timestamps.
        speed = _scalar(row.speed_upper_mps)
        if sync < 0 or speed < 0 or abs(pair.truth_source_us - row.source_us) > join_limit:
            return None
        sync += speed * abs(pair.truth_source_us - row.source_us) / 1_000_000
        return _round_float(chord_upper_m((n, e), (tn, te)) + sync, inf)
    except (TypeError, ValueError, OverflowError):
        return None


def chord_upper_m(start, target):
    """Round the horizontal chord up to the next millimetre using exact arithmetic."""
    square_mm = sum((a - b) ** 2 for a, b in zip(start, target, strict=True)) * 1_000_000
    mm = isqrt(floor(square_mm))
    return Fraction(mm + (mm * mm != square_mm), 1000)


def validate_position_truth(pairs, *, edge_m=0.1):
    """Per-seed/phase replay coverage and boundary counts; never supplies live input."""
    groups = {}
    for pair in pairs:
        group = groups.setdefault((pair.seed, pair.phase), dict(samples=0, rejected=0, unmatched=0,
                                                              violations=0, edge=0, max_residual_m=None))
        group["samples"] += 1
        row = pair.observation
        residual = position_truth_residual(pair)
        if residual is None:
            group["unmatched"] += 1
            continue
        group["max_residual_m"] = max(group["max_residual_m"] or 0, residual)
        if assumed_sim_distance_error(row.frame, row) is None:
            group["rejected"] += 1
        elif residual > row.fix_and_sync_bound_m:
            group["violations"] += 1
        elif row.fix_and_sync_bound_m - residual <= edge_m:
            group["edge"] += 1
    return groups
