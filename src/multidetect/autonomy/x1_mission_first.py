"""Pure X1 SITL predicates. Results neither authorize nor dispatch any action.

The caller must validate provenance, freshness, units, and same-frame/suffix
binding. Inputs describe complete candidates through controlled touchdown;
never use legacy conservative planning costs as optimistic demand bounds.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from fractions import Fraction
from math import inf, isfinite, nextafter
from sys import float_info
from types import MappingProxyType


class Action(str, Enum):
    CONTINUE = "continue"
    RETASK = "retask"
    RETURN = "return"
    HOLD = "loiter"
    LAND_NOW = "land-now"


DEFAULT_PREFERENCE = (Action.RETASK, Action.CONTINUE, Action.RETURN, Action.LAND_NOW)


class HardClockStatus(str, Enum):
    """SITL wire v2 only: None on Resources preserves legacy clock semantics."""

    UNKNOWN = "unknown"
    PRESENT = "present"
    ABSENT_CERTIFIED = "absent_certified"


class Reachability(str, Enum):
    PROVEN_REACHABLE = "proven_reachable"
    PROVEN_UNREACHABLE = "proven_unreachable"
    UNKNOWN = "unknown"
    NOT_APPLICABLE = "not_applicable"


class Clearance(str, Enum):
    CLEAR = "clear"
    COLLISION = "collision"
    UNKNOWN = "unknown"


class Level(str, Enum):
    HARD = "hard"
    RELAX = "relax"
    KEEP = "keep"
    AUDIT = "audit"


class Code(str, Enum):
    ENERGY_UNREACHABLE = "mf_proven_unreachable_energy"
    TIME_UNREACHABLE = "mf_proven_unreachable_time"
    IMMEDIATE_LANDING_REQUIRED = "mf_immediate_landing_required"
    IMMEDIATE_LANDING_REQUIREMENT_UNPROVEN = "mf_immediate_landing_requirement_unproven"
    TERRAIN_COLLISION = "mf_terrain_collision_proven"
    OBSTACLE_COLLISION = "mf_obstacle_collision_proven"
    EMERGENCY_ACTION_UNAVAILABLE = "emergency_action_unavailable"
    EMERGENCY_SUCCESS_UNPROVEN = "mf_emergency_success_unproven"
    UNBOUND_PROOF = "mf_unbound_proof"
    CONTROL_INTERLOCK = "mf_control_interlock"
    AUTHORIZATION = "mf_authorization_required"
    ACTION_INTERLOCK = "mf_action_interlock"
    ACTION_NOT_PREFERRED = "mf_action_not_preferred"
    CONTINUE_NOT_INSTALLED = "mf_continue_not_installed"
    MISSING_EVIDENCE = "mf_missing_evidence"
    INVALID_EVIDENCE = "mf_invalid_evidence"
    ENERGY_UNKNOWN = "mf_energy_unknown"
    TIME_UNKNOWN = "mf_time_unknown"
    TERRAIN_UNKNOWN = "mf_terrain_unknown"
    OBSTACLE_UNKNOWN = "mf_obstacle_unknown"
    LANDING_SURVEY_UNKNOWN = "mf_landing_survey_unknown"
    SOFT_AGL = "mf_soft_agl"
    ENERGY_RESERVE = "mf_energy_reserve_shortfall"
    TIME_RESERVE = "mf_time_reserve_shortfall"
    PLAN_LATE = "mf_plan_late"


class Quality(str, Enum):
    VERIFIED = "verified"
    MISSING = "missing"
    INVALID = "invalid"  # E.g. stale, counter rollback, corrupt, or inconsistent.


@dataclass(frozen=True, slots=True)
class Policy:
    """Explicit set of named gaps allowed on an installed, bound continue."""

    continue_gaps: frozenset[Code] = frozenset()

    def __post_init__(self) -> None:
        gaps = frozenset(self.continue_gaps)
        allowed = {
            Code.ENERGY_UNKNOWN, Code.TIME_UNKNOWN, Code.TERRAIN_UNKNOWN,
            Code.OBSTACLE_UNKNOWN, Code.LANDING_SURVEY_UNKNOWN, Code.SOFT_AGL,
        }
        if any(not isinstance(code, Code) or code not in allowed for code in gaps):
            raise ValueError("continue_gaps must contain named relaxable Code values")
        object.__setattr__(self, "continue_gaps", gaps)


@dataclass(frozen=True, slots=True)
class Bounds:
    lower: float | None
    upper: float | None


@dataclass(frozen=True, slots=True)
class Battery:
    remaining_wh: float | None
    absolute_error_wh: float | None
    capacity_wh: float | None
    independent_remaining_wh: Bounds | None = None
    quality: Quality = Quality.VERIFIED


@dataclass(frozen=True, slots=True)
class VisibleBattery(Battery):
    """A direct wire interval, not inferred sensor center/error or pack capacity."""

    visible_interval_wh: Bounds | None = None


@dataclass(frozen=True, slots=True)
class HardClock:
    """One verified clock domain. A plan budget is never supplied here."""

    now_s: Bounds
    deadline_s: Bounds
    quality: Quality = Quality.VERIFIED


@dataclass(frozen=True, slots=True)
class Resources:
    demand_wh: Bounds
    duration_s: Bounds
    battery: Battery | None = None
    hard_clock: HardClock | None = None
    energy_reserve_wh: float = 0.0
    time_reserve_s: float = 0.0
    plan_remaining_s: Bounds | None = None
    hard_clock_status: HardClockStatus | None = None

    @property
    def available_wh(self) -> Bounds | None:
        return _battery_bounds(self.battery)[0]

    @property
    def available_time_s(self) -> Bounds | None:
        return _time_bounds(self.hard_clock)[0]


@dataclass(frozen=True, slots=True)
class TerrainSlice:
    altitude_m: Bounds
    dem_m: Bounds  # [inf_H(DEM - error), sup_H(DEM + error)] in the same datum.
    unavoidable: bool = False
    authorized_terminal_contact: bool = False


@dataclass(frozen=True, slots=True)
class Environment:
    terrain_slices: tuple[TerrainSlice, ...] = ()
    terrain_complete: bool = False
    # Caller has proved an unavoidable entity intersection for COLLISION;
    # a bounding-box overlap or incomplete obstacle coverage is UNKNOWN.
    obstacle: Clearance = Clearance.UNKNOWN
    landing_survey_verified: bool = False
    check_soft_agl: bool = False
    soft_agl_margin_m: float | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "terrain_slices", tuple(self.terrain_slices))


@dataclass(frozen=True, slots=True)
class VisibleEnvironment(Environment):
    """Certified wire summary; never synthesize a terrain slice from it."""

    terrain_summary: Clearance = Clearance.UNKNOWN


@dataclass(frozen=True, slots=True)
class RecoveryCandidate:
    touchdown_s: Bounds
    demand_wh: Bounds
    energy_necessary_for_control: bool = False


@dataclass(frozen=True, slots=True)
class DelayWindow:
    wait_lower_s: float
    fastest_touchdown_lower_s: float
    covers_all_delays: bool = False


@dataclass(frozen=True, slots=True)
class ImmediateLanding:
    applicable: bool  # Includes trusted MC mode, ownership, and executable primitive.
    qualified_pad: bool


@dataclass(frozen=True, slots=True)
class Emergency:
    sustainable_flight_s: Bounds
    uncontrolled_contact_proven: bool = False
    recovery_set_complete: bool = False
    alternatives: tuple[RecoveryCandidate, ...] = ()
    delay: DelayWindow | None = None
    immediate: ImmediateLanding | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "alternatives", tuple(self.alternatives))


@dataclass(frozen=True, slots=True)
class Evidence:
    action: Action
    resources: Resources
    environment: Environment
    proof_bound: bool = False
    control_verified: bool = False
    authorized: bool = False
    action_valid: bool = False
    installed_continue: bool = False
    emergency: Emergency | None = None
    quality: Quality = Quality.VERIFIED  # Integrity of host observations outside the individual intervals.


@dataclass(frozen=True, slots=True)
class Reason:
    level: Level
    code: Code


@dataclass(frozen=True, slots=True)
class Decision:
    reasons: tuple[Reason, ...]
    energy: Reachability = Reachability.UNKNOWN
    time: Reachability = Reachability.UNKNOWN
    terrain: Clearance = Clearance.UNKNOWN
    obstacle: Clearance = Clearance.UNKNOWN
    available_wh: Bounds | None = None
    available_time_s: Bounds | None = None
    energy_reserve_slack_wh: float | None = None
    time_reserve_slack_s: float | None = None

    @property
    def passes(self) -> bool:
        return not any(reason.level in (Level.HARD, Level.KEEP) for reason in self.reasons)

    @property
    def resources_reachable(self) -> bool:
        return self.energy is Reachability.PROVEN_REACHABLE and self.time in (
            Reachability.PROVEN_REACHABLE, Reachability.NOT_APPLICABLE)


def _finite(value: float | None) -> bool:
    return type(value) in (int, float) and -float_info.max <= value <= float_info.max


def _quality(value: float | None, *, signed: bool = False) -> Quality:
    if value is None:
        return Quality.MISSING
    return Quality.VERIFIED if _finite(value) and (signed or value >= 0) else Quality.INVALID


def _combine(*parts: Quality) -> Quality:
    if Quality.INVALID in parts:
        return Quality.INVALID
    return Quality.MISSING if Quality.MISSING in parts else Quality.VERIFIED


def _bounds(value: Bounds, *, signed: bool = False) -> Quality:
    quality = _combine(_quality(value.lower, signed=signed), _quality(value.upper, signed=signed))
    if quality is Quality.VERIFIED and value.lower > value.upper:
        return Quality.INVALID
    return quality


def _rounded(value: Fraction, direction: float) -> float:
    """Round derived endpoints outward so arithmetic cannot manufacture proof."""
    rounded = float(value)
    if (direction == -inf and rounded > value) or (direction == inf and rounded < value):
        return nextafter(rounded, direction)
    return rounded


def _battery_bounds(battery: Battery | None) -> tuple[Bounds | None, Quality]:
    if battery is None:
        return None, Quality.MISSING
    if isinstance(battery, VisibleBattery) and battery.visible_interval_wh is not None:
        quality = _combine(battery.quality, _bounds(battery.visible_interval_wh))
        return (battery.visible_interval_wh if quality is Quality.VERIFIED else None), quality
    independent = battery.independent_remaining_wh
    quality = _combine(
        battery.quality, _quality(battery.remaining_wh), _quality(battery.absolute_error_wh),
        _quality(battery.capacity_wh),
        _bounds(independent) if independent is not None else Quality.VERIFIED,
    )
    if quality is not Quality.VERIFIED:
        return None, quality
    r = Fraction(battery.remaining_wh)
    e = Fraction(battery.absolute_error_wh)
    cap = Fraction(battery.capacity_wh)
    low, high = max(0, min(cap, r - e)), max(0, min(cap, r + e))
    if independent is not None:
        low, high = max(low, independent.lower), min(high, independent.upper)
    if low > high:
        return None, Quality.INVALID
    return Bounds(_rounded(low, -inf), _rounded(high, inf)), quality


def _time_bounds(clock: HardClock | None) -> tuple[Bounds | None, Quality]:
    if clock is None:
        return None, Quality.MISSING
    quality = _combine(clock.quality, _bounds(clock.now_s), _bounds(clock.deadline_s))
    if quality is not Quality.VERIFIED:
        return None, quality
    low = max(0, Fraction(clock.deadline_s.lower) - Fraction(clock.now_s.upper))
    high = max(0, Fraction(clock.deadline_s.upper) - Fraction(clock.now_s.lower))
    return Bounds(_rounded(low, -inf), _rounded(high, inf)), quality


def _reach(demand: Bounds, available: Bounds | None) -> Reachability:
    if (
        available is None or _bounds(available) is not Quality.VERIFIED
        or _bounds(demand) is not Quality.VERIFIED
    ):
        return Reachability.UNKNOWN
    if demand.lower > available.upper:
        return Reachability.PROVEN_UNREACHABLE
    if demand.upper <= available.lower:
        return Reachability.PROVEN_REACHABLE
    return Reachability.UNKNOWN


def _slack(demand: Bounds, available: Bounds | None, reserve: float, *, fixed_point=False) -> float | None:
    if available is None or _bounds(demand) is not Quality.VERIFIED:
        return None
    # Saturation is not evidence. Keep unrepresentable audit values absent.
    if fixed_point:
        a, d, r = map(lambda x: Fraction(str(x)), (available.lower, demand.upper, reserve))
        return float(a - d - r)
    value = available.lower - demand.upper - reserve
    return value if isfinite(value) else None


def _terrain(environment: Environment) -> tuple[Clearance, bool]:
    if isinstance(environment, VisibleEnvironment):
        if (not isinstance(environment.terrain_summary, Clearance)
                or environment.terrain_slices or environment.terrain_complete):
            return Clearance.UNKNOWN, True
        return environment.terrain_summary, False
    clear = environment.terrain_complete is True and bool(environment.terrain_slices)
    collision = invalid = False
    for index, section in enumerate(environment.terrain_slices):
        quality = _combine(
            _bounds(section.altitude_m, signed=True), _bounds(section.dem_m, signed=True)
        )
        if quality is not Quality.VERIFIED:
            invalid |= quality is Quality.INVALID
            clear = False
        elif not (section.authorized_terminal_contact is True
                  and index == len(environment.terrain_slices) - 1):
            collision |= (
                section.unavoidable is True and section.altitude_m.upper <= section.dem_m.lower
            )
            clear &= section.altitude_m.lower > section.dem_m.upper
    result = Clearance.COLLISION if collision else Clearance.CLEAR if clear else Clearance.UNKNOWN
    return result, invalid


def _emergency_required(emergency: Emergency, available_wh: Bounds | None) -> bool:
    if emergency.uncontrolled_contact_proven is not True:
        return False
    flight = emergency.sustainable_flight_s
    timed = _bounds(flight) is not Quality.INVALID and flight.upper is not None

    def impossible(q: RecoveryCandidate) -> bool:
        return (
            timed and _bounds(q.touchdown_s) is not Quality.INVALID
            and q.touchdown_s.lower is not None and q.touchdown_s.lower > flight.upper
        ) or (
            q.energy_necessary_for_control is True
            and _reach(q.demand_wh, available_wh) is Reachability.PROVEN_UNREACHABLE
        )

    delay = emergency.delay
    if (
        timed and delay is not None and delay.covers_all_delays is True
        and _quality(delay.wait_lower_s) is Quality.VERIFIED
        and _quality(delay.fastest_touchdown_lower_s) is Quality.VERIFIED
        and Fraction(delay.wait_lower_s) + Fraction(delay.fastest_touchdown_lower_s) > flight.upper
    ):
        return True
    return (
        emergency.recovery_set_complete is True and bool(emergency.alternatives)
        and all(impossible(q) for q in emergency.alternatives)
    )


def _invalid_emergency(emergency: Emergency) -> bool:
    delay = emergency.delay
    return Quality.INVALID in (
        _bounds(emergency.sustainable_flight_s),
        *(_bounds(q.touchdown_s) for q in emergency.alternatives),
        *(_bounds(q.demand_wh) for q in emergency.alternatives),
    ) or (
        delay is not None and Quality.INVALID in (
            _quality(delay.wait_lower_s), _quality(delay.fastest_touchdown_lower_s)
        )
    )


def evaluate(policy: Policy, evidence: Evidence, *, report_bound_hazards: bool = False) -> Decision:
    """Collect independent findings, in HARD, KEEP, RELAX, then audit order."""
    if not isinstance(policy, Policy):
        raise TypeError("an explicit Policy is required")
    prerequisite_failures = tuple(
        Reason(Level.KEEP, code)
        for established, code in (
            (evidence.proof_bound, Code.UNBOUND_PROOF),
            (evidence.control_verified, Code.CONTROL_INTERLOCK),
            (evidence.authorized, Code.AUTHORIZATION),
            (evidence.action_valid and isinstance(evidence.action, Action), Code.ACTION_INTERLOCK),
            (evidence.action is not Action.CONTINUE or evidence.installed_continue,
             Code.CONTINUE_NOT_INSTALLED),
        )
        if established is not True
    )
    if prerequisite_failures and not (report_bound_hazards and evidence.proof_bound):
        return Decision(prerequisite_failures)

    reasons: list[Reason] = list(prerequisite_failures)

    def record(level: Level, code: Code) -> None:
        reason = Reason(level, code)
        if reason not in reasons:
            reasons.append(reason)

    def gap(code: Code) -> None:
        level = Level.KEEP
        if evidence.action is Action.CONTINUE and code in policy.continue_gaps:
            level = Level.RELAX
        record(level, code)

    if not isinstance(evidence.quality, Quality) or evidence.quality is Quality.INVALID:
        record(Level.KEEP, Code.INVALID_EVIDENCE)

    resources, environment = evidence.resources, evidence.environment
    available_wh, battery_quality = _battery_bounds(resources.battery)
    available_time, clock_quality = _time_bounds(resources.hard_clock)
    clock_status = resources.hard_clock_status
    if clock_status is not None and (
        not isinstance(clock_status, HardClockStatus)
        or (clock_status is HardClockStatus.PRESENT) != (resources.hard_clock is not None)
    ):
        available_time, clock_quality = None, Quality.INVALID
    energy = _reach(resources.demand_wh, available_wh)
    time = _reach(resources.duration_s, available_time)
    if clock_status is HardClockStatus.ABSENT_CERTIFIED and clock_quality is not Quality.INVALID:
        time = Reachability.NOT_APPLICABLE
    terrain, bad_terrain = _terrain(environment)
    obstacle = environment.obstacle
    if not isinstance(obstacle, Clearance):
        obstacle = Clearance.UNKNOWN
        record(Level.KEEP, Code.INVALID_EVIDENCE)
    for state, quality, hard, unknown in (
        (energy, _combine(battery_quality, _bounds(resources.demand_wh)),
         Code.ENERGY_UNREACHABLE, Code.ENERGY_UNKNOWN),
        (time, _combine(clock_quality, _bounds(resources.duration_s)),
         Code.TIME_UNREACHABLE, Code.TIME_UNKNOWN),
    ):
        if state is Reachability.PROVEN_UNREACHABLE:
            record(Level.HARD, hard)
        elif quality is Quality.INVALID:
            record(Level.KEEP, Code.INVALID_EVIDENCE)
        elif state is Reachability.UNKNOWN:
            gap(unknown)

    if bad_terrain:
        record(Level.KEEP, Code.INVALID_EVIDENCE)
    if terrain is Clearance.COLLISION:
        record(Level.HARD, Code.TERRAIN_COLLISION)
    elif terrain is Clearance.UNKNOWN and not bad_terrain:
        gap(Code.TERRAIN_UNKNOWN)
    if obstacle is Clearance.COLLISION:
        record(Level.HARD, Code.OBSTACLE_COLLISION)
    elif obstacle is Clearance.UNKNOWN:
        gap(Code.OBSTACLE_UNKNOWN)
    if environment.landing_survey_verified is not True:
        gap(Code.LANDING_SURVEY_UNKNOWN)
    if environment.check_soft_agl:
        margin = environment.soft_agl_margin_m
        quality = _quality(margin, signed=True)
        if quality is Quality.INVALID:
            record(Level.KEEP, Code.INVALID_EVIDENCE)
        elif quality is Quality.MISSING or margin < 0:
            gap(Code.SOFT_AGL)

    emergency = evidence.emergency
    if emergency is not None and _invalid_emergency(emergency):
        record(Level.KEEP, Code.INVALID_EVIDENCE)
    immediate = emergency.immediate if emergency is not None else None
    applicable = (
        immediate is not None and immediate.applicable is True and immediate.qualified_pad is True
    )
    if evidence.action is Action.LAND_NOW:
        if not applicable:
            record(Level.KEEP, Code.EMERGENCY_ACTION_UNAVAILABLE)
        else:
            flight = emergency.sustainable_flight_s
            if (
                energy is not Reachability.PROVEN_REACHABLE
                or _bounds(flight) is Quality.INVALID or flight.lower is None
                or _bounds(resources.duration_s) is not Quality.VERIFIED
                or resources.duration_s.upper > flight.lower
            ):
                record(Level.KEEP, Code.EMERGENCY_SUCCESS_UNPROVEN)
    elif emergency is not None and _emergency_required(emergency, available_wh):
        record(Level.HARD, Code.IMMEDIATE_LANDING_REQUIRED)
        if not applicable:
            record(Level.AUDIT, Code.EMERGENCY_ACTION_UNAVAILABLE)

    slacks = []
    for demand, available, reserve, state, code in (
        (resources.demand_wh, available_wh, resources.energy_reserve_wh,
         energy, Code.ENERGY_RESERVE),
        (resources.duration_s, available_time, resources.time_reserve_s, time, Code.TIME_RESERVE),
    ):
        slack = None
        if _quality(reserve) is not Quality.VERIFIED:
            record(Level.KEEP, Code.INVALID_EVIDENCE)
        else:
            slack = _slack(demand, available, reserve, fixed_point=isinstance(environment, VisibleEnvironment))
            if slack is not None and slack < 0 and state is Reachability.PROVEN_REACHABLE:
                both_reachable = energy is Reachability.PROVEN_REACHABLE and time in (
                    Reachability.PROVEN_REACHABLE, Reachability.NOT_APPLICABLE)
                level = (Level.KEEP if isinstance(environment, VisibleEnvironment)
                         and evidence.action is not Action.CONTINUE else
                         Level.RELAX if both_reachable else Level.AUDIT)
                record(level, code)
        slacks.append(slack)

    plan = resources.plan_remaining_s
    if plan is not None:
        if _bounds(plan) is Quality.INVALID:
            record(Level.KEEP, Code.INVALID_EVIDENCE)
        elif _reach(resources.duration_s, plan) is Reachability.PROVEN_UNREACHABLE:
            record(Level.AUDIT, Code.PLAN_LATE)
        elif (isinstance(environment, VisibleEnvironment) and evidence.action is Action.RETASK
              and _quality(resources.time_reserve_s) is Quality.VERIFIED
              and not any(r.code is Code.TIME_RESERVE for r in reasons)):
            # The executor refuses a retask whose remaining plan time cannot cover the
            # path plus the time reserve, even without a certified hard clock; label it the same way.
            slack = _slack(resources.duration_s, plan, resources.time_reserve_s, fixed_point=True)
            if slack is not None and slack < 0:
                record(Level.KEEP, Code.TIME_RESERVE)

    ordered = tuple(reason for level in Level for reason in reasons if reason.level is level)
    return Decision(ordered, energy, time, terrain, obstacle, available_wh, available_time, *slacks)


@dataclass(frozen=True, slots=True)
class Selection:
    """A selected label (or None) and per-candidate screening diagnostics."""

    action: Action | None
    blocking_reasons: Mapping[Action, tuple[Reason, ...]]
    decision: Decision | None
    emergency_unavailable: bool = False


_CONTINUE_INTERLOCKS = frozenset({
    Code.UNBOUND_PROOF, Code.CONTROL_INTERLOCK, Code.AUTHORIZATION,
    Code.ACTION_INTERLOCK, Code.CONTINUE_NOT_INSTALLED,
})


def select_action(
    policy: Policy,
    candidates: Mapping[Action, Evidence],
    *,
    preference: Sequence[Action] = DEFAULT_PREFERENCE,
    strict: bool = False,
    global_emergency: tuple[Emergency, Bounds | None] | None = None,
) -> Selection:
    """Pure oracle/gate selection: neither authorize nor dispatch anything.

    Pass same-frame, bound candidates, at most one per action. A RETURN must
    already target the nearest reachable qualified landing site by flyable
    path (home or alternate); Evidence has no destination or distance.
    An installed CONTINUE is zero-command, not an assertion of reachability:
    unknown energy may be tolerated, or bad overall observation quality may
    leave it as the only passive option. Neither waives HARD or interlocks.
    The chosen Decision is the unmodified evaluate result, including any
    tolerated findings. Blocking reasons describe this selector, not executor
    admission, and an empty tuple means no selector block for that candidate.
    """
    if not isinstance(policy, Policy):
        raise TypeError("an explicit Policy is required")
    preference = tuple(preference)
    if any(not isinstance(action, Action) for action in (*preference, *candidates)):
        raise TypeError("preference and candidate keys must be Action values")

    decisions = {}
    blockers = {}
    degraded_continue = False
    for action in Action:  # Diagnostic order does not depend on input mapping order.
        if action not in candidates:
            continue
        evidence = candidates[action]
        if evidence.action is not action:
            blockers[action] = (Reason(Level.KEEP, Code.ACTION_INTERLOCK),)
            continue
        decision = decisions[action] = evaluate(policy, evidence, report_bound_hazards=strict)
        degraded = evidence.quality is not Quality.VERIFIED
        reasons = tuple(r for r in decision.reasons if r.level in (Level.HARD, Level.KEEP))
        if action is Action.CONTINUE and not strict:
            degraded_continue = degraded
            reasons = tuple(
                r for r in reasons
                if r.level is Level.HARD or r.code in _CONTINUE_INTERLOCKS
                or (not degraded and r.code is not Code.ENERGY_UNKNOWN)
            )
        elif degraded:
            code = (Code.MISSING_EVIDENCE if evidence.quality is Quality.MISSING
                    else Code.INVALID_EVIDENCE)
            reason = Reason(Level.KEEP, code)
            if reason not in reasons:
                reasons += (reason,)
        blockers[action] = reasons

    def result(action: Action | None, *, unavailable: bool = False) -> Selection:
        return Selection(action, MappingProxyType(blockers), decisions.get(action), unavailable)

    immediate_required = Reason(Level.HARD, Code.IMMEDIATE_LANDING_REQUIRED)
    if (immediate_required in blockers.get(Action.CONTINUE, ())
            or (global_emergency is not None and _emergency_required(*global_emergency))):
        for action in blockers:
            if action is not Action.LAND_NOW and immediate_required not in blockers[action]:
                blockers[action] = (immediate_required, *blockers[action])
        if blockers.get(Action.LAND_NOW) == ():
            return result(Action.LAND_NOW)
        unavailable = Reason(Level.KEEP, Code.EMERGENCY_ACTION_UNAVAILABLE)
        reasons = blockers.get(Action.LAND_NOW, ())
        if unavailable not in reasons:
            blockers[Action.LAND_NOW] = (*reasons, unavailable)
        return result(None, unavailable=True)

    landing = decisions.get(Action.LAND_NOW)
    if landing is not None:
        emergency = candidates[Action.LAND_NOW].emergency
        if emergency is None or not _emergency_required(emergency, landing.available_wh):
            blockers[Action.LAND_NOW] += (
                Reason(Level.KEEP, Code.IMMEDIATE_LANDING_REQUIREMENT_UNPROVEN),
            )

    for action in blockers:
        if action not in preference:
            blockers[action] += (Reason(Level.KEEP, Code.ACTION_NOT_PREFERRED),)
    if degraded_continue and blockers.get(Action.CONTINUE) == ():
        return result(Action.CONTINUE)
    return result(next((action for action in preference if blockers.get(action) == ()), None))
