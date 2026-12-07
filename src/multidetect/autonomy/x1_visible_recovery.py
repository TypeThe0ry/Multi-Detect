"""PR2b C1 proof vocabulary, ASSUMED_SIM. No wire rollout or command dispatch."""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from enum import Enum, IntFlag
from fractions import Fraction
from math import ceil, floor
from typing import TYPE_CHECKING

from .serialization import canonical_sha256
from .x1_mission_first import Bounds, HardClock, HardClockStatus, Resources
from .x1_visible_battery import _scalar
from .x1_visible_calibration import BASIS, FrameStamp, _digest, chord_upper_m

if TYPE_CHECKING:
    from .x1_motion_proof import SweptLeg
    from .x1_visible_flight import FlightPreview

PRODUCER_ID = "x1-visible-c1-pr2b/v1"
CLOCK_SOURCES = frozenset(
    {
        "effective_px4_parameters_and_actions",
        "mission_and_mode",
        "runner_and_watchdog",
        "active_fault_scope",
        "hrt_and_gazebo_clock",
    }
)


class ClockRule(str, Enum):
    NONE = "no_independent_deadline"
    TOUCHDOWN_REQUIRED = "independent_touchdown_required"


@dataclass(frozen=True, slots=True)
class ClockReadback:
    """Trusted runtime audit, not a plan timer or a look into the fault schedule.

    The audit hash covers effective FC parameters/actions, mission authorization,
    runner and watchdog policy and the observed PX4 HRT/Gazebo clock relation.
    NONE also requires checking that all runner/owner limits are nonbinding in
    the claimed window. TOUCHDOWN_REQUIRED is a common physical/experiment
    cutoff expressly requiring touchdown, not a timed RTL or command timeout.
    """

    frame: FrameStamp
    source_us: int
    received_us: int
    timebase: str
    audit_sha256: str
    audited_sources: frozenset[str]
    continuous_and_aligned: bool
    scope_rule: ClockRule
    candidate_rules: tuple[tuple[str, ClockRule], ...]
    now_s: Bounds | None = None
    deadline_s: Bounds | None = None


@dataclass(frozen=True, slots=True)
class ClockPreview:
    status: HardClockStatus = HardClockStatus.UNKNOWN
    h: tuple[int, ...] | None = None
    reason: str = "missing_clock_audit"

    def apply_v2(self, resources: Resources) -> Resources:
        """Use only the public, outward-rounded interval (not tighter audit values)."""
        clock = (
            HardClock(Bounds(0, 0), Bounds(*self.h))
            if self.status is HardClockStatus.PRESENT
            else None
        )
        return replace(resources, hard_clock=clock, hard_clock_status=self.status)


def quantize(lo, hi, *, scale=1, max_units=9999):
    """Validate before rounding; never silently saturate or half-fill a pair."""
    try:
        a = lo if isinstance(lo, Fraction) else _scalar(lo)
        b = hi if isinstance(hi, Fraction) else _scalar(hi)
        if 0 <= a <= b <= Fraction(max_units, scale):
            low, high = floor(a * scale), ceil(b * scale)
            return (low, high) if scale == 1 else (low / scale, high / scale)
    except (TypeError, ValueError, OverflowError):
        pass
    return None


def preview_clock(
    frame: FrameStamp,
    audit: ClockReadback | None,
    candidates: frozenset[str],
    *,
    continuous: bool,
    control_current: bool,
) -> ClockPreview:
    if audit is None:
        return ClockPreview()
    if (
        not continuous
        or not control_current
        or type(audit) is not ClockReadback
        or audit.frame != frame
        or audit.audited_sources != CLOCK_SOURCES
        or audit.continuous_and_aligned is not True
        or not _digest(audit.audit_sha256)
        or frame.age(
            source_us=audit.source_us, received_us=audit.received_us, timebase=audit.timebase
        )
        is None
    ):
        return ClockPreview(reason="unverified_clock_domain_or_control")
    try:
        rules = dict(audit.candidate_rules)
        if (
            not candidates
            or rules.keys() != candidates
            or len(rules) != len(audit.candidate_rules)
            or not isinstance(audit.scope_rule, ClockRule)
            or not all(rule is audit.scope_rule for rule in rules.values())
        ):
            return ClockPreview(reason="incomplete_or_mixed_candidate_clock_audit")
        if audit.scope_rule is ClockRule.NONE:
            if audit.now_s is None and audit.deadline_s is None:
                return ClockPreview(
                    HardClockStatus.ABSENT_CERTIFIED, (), "certified_no_independent_deadline"
                )
        elif isinstance(audit.now_s, Bounds) and isinstance(audit.deadline_s, Bounds):
            nlo, nhi = _scalar(audit.now_s.lower), _scalar(audit.now_s.upper)
            dlo, dhi = _scalar(audit.deadline_s.lower), _scalar(audit.deadline_s.upper)
            if 0 <= nlo <= Fraction(frame.hrt_us, 1_000_000) <= nhi and 0 <= dlo <= dhi:
                h = quantize(max(0, dlo - nhi), max(0, dhi - nlo))
                if h is not None:
                    return ClockPreview(
                        HardClockStatus.PRESENT, h, "verified_independent_touchdown_deadline"
                    )
    except (TypeError, ValueError, OverflowError):
        pass
    return ClockPreview(reason="invalid_or_unrepresentable_clock_bounds")


class JMask(IntFlag):
    TERRAIN_CLEAR = 1 << 0
    OBSTACLE_CLEAR = 1 << 1
    LANDING_SURVEY = 1 << 2
    ACTION_EXECUTABLE = 1 << 3
    TERRAIN_COLLISION = 1 << 4
    OBSTACLE_COLLISION = 1 << 5
    ENERGY_NECESSARY = 1 << 6
    IMMEDIATE = 1 << 7


MC_LONGPHASE_PROVENANCE = "x1-mc-return-longphase/v1"
MC_LONGPHASE_DISTANCE_M = 208
MC_LONGPHASE_SPEED_MPS = 3.5  # Center of the highest collected grid point, v2.
MC_LONGPHASE_HEIGHT_M = (83, 86)  # Contiguous h1 [83, 85] and h2 [85, 86].
MC_LONGPHASE_WIND_MPS = 1.5


@dataclass(frozen=True, slots=True)
class MCLongPhaseBinding:
    evidence_sha256: str
    position_truth_sha256: str
    model_sha256: str | None = None


def mc_longphase_frame_evidence_sha256(model_sha256, readback, home):
    return canonical_sha256({
        "model_sha256": model_sha256,
        "frame": asdict(readback.frame),
        "entry_ne_amsl": readback.point_ne_amsl,
        "home_ne_amsl": home,
        "position_truth_sha256": readback.position_truth_sha256,
        "altitude_error_m": readback.altitude_error_m,
        "entry_speed_mps": readback.ground_speed_upper_mps,
        "wind_upper_mps": 0,
    })


def mc_longphase_entry_in_domain(entry, home, altitude_error, speed, wind):
    """The model's 208 m limit applies to the chord. bounds() charges error separately."""
    try:
        entry = tuple(map(_scalar, entry))
        home = tuple(map(_scalar, home))
        height = entry[2] - home[2]
        low, high = MC_LONGPHASE_HEIGHT_M
        return (len(entry) == len(home) == 3
                and chord_upper_m(entry[:2], home[:2]) <= MC_LONGPHASE_DISTANCE_M
                and 0 <= altitude_error <= min(height - low, high - height)
                and 0 <= speed <= MC_LONGPHASE_SPEED_MPS
                and 0 <= wind <= MC_LONGPHASE_WIND_MPS)
    except (IndexError, TypeError, ValueError):
        return False


@dataclass(frozen=True, slots=True)
class MCRecoveryEnvelope:
    """Trusted collector input for one native RTL, through touchdown (ASSUMED_SIM).

    The certificate must cover the pinned world/controller and the complete
    inflated entry and swept path: capture/braking, one monotone straight cruise,
    and terminal descent/touchdown. An in-tube trajectory alone does not bound
    its length. Cruise speed is along-track progress in still air; subtract the
    certified wind for minimum progress and add it for total speed. Power caps
    are pack-side, including avionics, transients and adverse conditions.
    """

    frame: FrameStamp
    certification_sha256: str
    entry_ne_amsl: tuple[float, float, float]
    home_ne_amsl: tuple[float, float, float]
    entry_error_m: float
    altitude_error_m: float
    entry_speed_mps: float
    wind_upper_mps: float
    capture_seconds: float
    capture_max_path_speed_mps: float
    cruise_min_progress_mps: float
    cruise_max_path_speed_mps: float
    touchdown_seconds: float
    touchdown_max_path_speed_mps: float
    capture_power_w: float
    cruise_power_w: float
    touchdown_power_w: float
    basis: str = BASIS
    provenance: str | None = None
    capture_radius_m: float | None = None
    longphase: MCLongPhaseBinding | None = None

    def longphase_digest(self):
        payload = asdict(self)
        del payload["certification_sha256"]
        if self.longphase is not None and self.longphase.model_sha256 is None:
            del payload["longphase"]["model_sha256"]  # Preserve PR 270 certificates.
        return canonical_sha256(payload)

    def bounds(self, *, frame, entry, home, error, altitude_error, speed, wind, ground_speed_cap):
        if (self.basis != BASIS or self.frame != frame or not _digest(self.certification_sha256)
                or self.entry_ne_amsl != entry or self.home_ne_amsl != home):
            return None
        try:
            (e, z, v, w, capture, progress, cruise, touchdown, p1, p2, p3) = map(_scalar, (
                self.entry_error_m, self.altitude_error_m, self.entry_speed_mps,
                self.wind_upper_mps, self.capture_seconds, self.cruise_min_progress_mps,
                self.cruise_max_path_speed_mps, self.touchdown_seconds, self.capture_power_w,
                self.cruise_power_w, self.touchdown_power_w,
            ))
            if not (0 <= error <= e and 0 <= altitude_error <= z and 0 <= speed <= v <= ground_speed_cap
                    and 0 <= _scalar(wind) <= w < progress <= cruise
                    and cruise + w <= ground_speed_cap and capture > 0 and touchdown > 0
                    and min(p1, p2, p3) > 0):
                return None
            if self.longphase is not None or self.provenance == MC_LONGPHASE_PROVENANCE:
                if (self.provenance != MC_LONGPHASE_PROVENANCE
                        or type(self.longphase) is not MCLongPhaseBinding
                        or not _digest(self.longphase.evidence_sha256)
                        or not _digest(self.longphase.position_truth_sha256)
                        or self.certification_sha256 != self.longphase_digest()
                        or self.capture_radius_m is not None
                        or not mc_longphase_entry_in_domain(entry, home, altitude_error, v, w)):
                    return None
            # Charge the capture displacement again as potential extra cruise progress.
            capture_speed = _scalar(self.capture_max_path_speed_mps)
            landing_speed = _scalar(self.touchdown_max_path_speed_mps)
            if not (v <= capture_speed <= ground_speed_cap and 0 <= landing_speed <= ground_speed_cap):
                return None
            capture_m = capture * capture_speed
            if self.capture_radius_m is not None and not 0 <= capture_m <= _scalar(self.capture_radius_m):
                return None
            chord = chord_upper_m(tuple(map(_scalar, entry[:2])), tuple(map(_scalar, home[:2])))
            # The admitted HOME_POSITION binding permits 1 m of horizontal datum error.
            cruise_s = (chord + error + 1 + capture_m) / (progress - w)
            return (capture_m + cruise_s * (cruise + w) + touchdown * landing_speed,
                    capture + cruise_s + touchdown,
                    (p1 * capture + p2 * cruise_s + p3 * touchdown) / 3600)
        except (TypeError, ValueError):
            return None


@dataclass(frozen=True, slots=True)
class MCImmediateDescentEnvelope:
    """Independent pack-side cap covering the full native AUTO.LAND sweep."""

    frame: FrameStamp
    source_sha256: str
    entry_ne_amsl: tuple[float, float, float]
    pack_power_upper_w: float
    basis: str = BASIS
    provenance: str | None = None
    max_seconds: float | None = None


@dataclass(frozen=True, slots=True)
class PathReadback:
    """One trusted collector snapshot, same boot/parameter/fault generation.

    A semantic check covers the pinned controller and full terminal behavior
    (including entry capture, timeout/revalidation and touchdown), not simply
    a successful parameter set/GET. The suffix verification covers the inflated
    entry, transitions/failure branches within the claimed bounds, C1 wind,
    global horizontal speed cap and installed landing target. Current local
    altitude/error, speed and target use the same captured datum. Installed
    suffix and native bindings are optional; missing inputs grant no proof.
    """

    frame: FrameStamp
    source_us: int
    received_us: int
    timebase: str
    source_sha256: str
    px4_mode: tuple[int, int]
    point_ne_amsl: tuple[float, float, float]
    altitude_error_m: float
    ground_speed_upper_mps: float
    installed_suffix_sha256: str | None = None
    confirmed_step_id: str | None = None
    revision: int | None = None
    confirmed_terminal_step_id: str | None = None
    suffix_envelope_verified: bool = False
    confirmed_step_index: int | None = None
    confirmed_terminal_primitive: str | None = None
    native_home_ne_amsl: tuple[float, float, float] | None = None
    native_parameters: tuple[tuple[str, float], ...] = ()
    verified_native_actions: frozenset[str] = frozenset()
    mc_recovery: MCRecoveryEnvelope | None = None
    position_truth_sha256: str | None = None
    mc_descent: MCImmediateDescentEnvelope | None = None
    # Independent pin supplied by the trusted readback port after admitting a certificate.
    mc_longphase_certification_sha256: str | None = None
    # Only the opt-in goal SITL readback supplies the independent model pin.
    mc_longphase_model_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class PrimitivePreview:
    command: str
    mode_after_command: str | None
    target_ne_amsl: tuple[float, float, float]
    expected_readbacks: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PathPreview:
    action: str
    j: tuple[float | int | None, ...]
    legs: tuple[SweptLeg, ...]
    turn_boxes: tuple[tuple[float, ...], ...]
    primitive: PrimitivePreview
    distance_m: tuple[int, int] | None = None
    bounds_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class AlternateLandingPreview:
    """Future adapter input. Hold alone confers no landing authorization."""

    pad: int
    hold_ref: str
    reason: str = "explicit_landing_authorization_survey_target_binding_and_adapter_required"


@dataclass(frozen=True, slots=True)
class RecoveryPreview:
    request_key: tuple
    installed_suffix_sha256: str | None
    clock: ClockPreview
    paths: tuple[PathPreview, ...]
    gaps: tuple[tuple[str, str], ...]
    alternates: tuple[AlternateLandingPreview, ...] = ()
    flight: FlightPreview | None = None
    # Binding for a native preview is not a verified continue envelope.
    native_route_sha256: str | None = None
    compact_progress: tuple[int, int] | None = None
    verified_flags: int = 0
    continue_provenance: dict | None = None

    def recovery(self):
        paths = {path.action: path for path in self.paths}
        fields = {}
        if "continue" in paths:
            fields["c"] = list(paths["continue"].j)
        if self.clock.h is not None:
            fields["h"] = list(self.clock.h)
        if "return" in paths and paths["return"].distance_m is not None:
            path = paths["return"]
            fields["l"] = [[0, *path.distance_m, *path.j]]
        if "land-now" in paths and paths["land-now"].j[-1] & JMask.IMMEDIATE:
            fields["n"] = [0, *paths["land-now"].j]
        if self.flight is not None and self.flight.u is not None:
            fields["u"] = list(self.flight.u)
        return fields
