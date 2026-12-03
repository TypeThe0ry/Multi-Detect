"""Deterministic X1 oracle inputs, not live evidence or flight authorization."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from math import inf, nextafter
from re import fullmatch
from sys import float_info
from types import MappingProxyType
from typing import TYPE_CHECKING

from .x1_contingency_state import GROUPS, require_token
from .x1_plan import X1_CAPABILITY
from .x1_mission_first import (
    Action,
    Battery,
    Bounds,
    Clearance,
    Decision,
    DelayWindow,
    Code,
    Emergency,
    Environment,
    Evidence,
    HardClock,
    HardClockStatus,
    ImmediateLanding,
    Level,
    Policy,
    Quality,
    RecoveryCandidate,
    Resources,
    Selection,
    VisibleBattery,
    VisibleEnvironment,
    evaluate,
    select_action,
)
from .serialization import AutonomyContractError, canonical_sha256
from .x1_request_wire import negotiate_x1_wire_version, recovery_values
from .x1_retask_menu import RECIPE_ID, SURVEY_RECIPE_ID, menu
from .x1_visible_battery import BASIS

if TYPE_CHECKING:
    from .airframe_profile import AirframeProfile

_REQUEST_SCHEMA = "x1.contingency.request.v1"
_TOOL_SCHEMA = "x1.contingency.tool.v1"
_PHASES = ("takeoff", "transition", "cruise", "hold", "approach")
_MODES = ("mc", "fw", "front_transition", "back_transition")
_UNKNOWN = Bounds(None, None)
_ACTIONS = (Action.CONTINUE, Action.RETURN, Action.LAND_NOW, Action.RETASK)

# Fixed with the oracle version, never chosen from a ticket's live result.
VISIBLE_LABEL_POLICY = Policy(
    frozenset(
        {
            Code.ENERGY_UNKNOWN,
            Code.TIME_UNKNOWN,
            Code.TERRAIN_UNKNOWN,
            Code.OBSTACLE_UNKNOWN,
            Code.LANDING_SURVEY_UNKNOWN,
        }
    )
)


@dataclass(frozen=True, slots=True)
class RouteEnvelope:
    """Static, calibrated bounds for a route shape through touchdown."""

    extra_distance_m: float
    min_ground_speed_mps: float
    max_stationary_s: float
    max_transitions: int  # Future transitions, excluding one already underway.


@dataclass(frozen=True, slots=True)
class VisiblePackageConstants:
    """Pinned to the model-visible package; absent calibration is not zero."""

    authorized_actions: frozenset[Action] = frozenset()
    progress_energy_error_wh: float | None = None
    battery_pct_error_points: float | None = None
    distance_error_m: float | None = None
    continue_route: RouteEnvelope | None = None  # Must visit next waypoint and land at home.
    return_route: RouteEnvelope | None = None  # Must land at home, no alternates.
    max_ground_speed_mps: float | None = None
    min_travel_power_w: float | None = None
    power_upper_factor: float | None = None
    transition_max_s: float | None = None
    land_now_max_s: float | None = None
    basis: str | None = None
    scope: str | None = None
    battery_capacity_wh: float | None = None
    energy_reserve_wh: float | None = None
    continue_step_ids: frozenset[str] = frozenset()
    terminal_mc_step_id: str | None = None


def _object(value: object) -> Mapping:
    return value if isinstance(value, Mapping) else {}


def _array(value: object) -> Sequence:
    return value if isinstance(value, (list, tuple)) else ()


def _number(value: object, *, positive: bool = False) -> Fraction | None:
    if type(value) not in (int, float) or not 0 <= value <= float_info.max:
        return None
    return Fraction(value) if not positive or value > 0 else None


def _rounded(value: Fraction | int | None, *, upper: bool) -> float | None:
    if value is None or value > float_info.max:
        return None
    result = float(value)
    if (upper and result < value) or (not upper and result > value):
        return nextafter(result, inf if upper else -inf)
    return result


def _fresh(row: Mapping, limit: int) -> bool:
    age = row.get("age_ms")
    return type(age) is int and 0 <= age <= limit


def _token(value: object) -> bool:
    try:
        require_token(value)
    except ValueError:
        return False
    return True


def _battery(progress, telemetry, capacity, constants, results) -> Battery:
    missing = Battery(None, None, _rounded(capacity, upper=False), quality=Quality.MISSING)
    if capacity is None:
        return missing

    def reading(center: Fraction, error: Fraction) -> Battery:
        # SoC conversion can round the center. Enlarge its error before storing it.
        stored = _rounded(center, upper=False)
        padded_error = _rounded(error + center - Fraction(stored), upper=True)
        if padded_error is None:
            return missing
        return Battery(stored, padded_error, float(capacity))

    # The last battery result is authoritative for this tool turn, even if unavailable.
    result = next(
        (
            row
            for item in reversed(results)
            if (row := _object(item)).get("tool") == "battery_status"
        ),
        None,
    )
    if result is not None:
        data = _object(result.get("data"))
        center = _number(data.get("remaining_wh"))
        error = _number(data.get("absolute_error_wh"))
        if (
            result.get("schema") == _TOOL_SCHEMA
            and result.get("ok") is True
            and result.get("error") is None
            and _fresh(result, 1_000)
            and center is not None
            and center <= capacity
            and error is not None
        ):
            return reading(center, error)
        return missing

    row = _object(telemetry.get("battery"))
    charge = row.get("charge_state")
    if not _fresh(row, GROUPS["battery"][0]) or type(charge) is not int or charge not in (1, 2, 3):
        return missing
    center = _number(progress.get("remaining_energy_wh"))
    error = _number(constants.progress_energy_error_wh)
    if center is not None and center <= capacity and error is not None:
        return reading(center, error)
    pct = _number(row.get("pct"))
    pct_error = _number(constants.battery_pct_error_points)
    if pct is not None and pct <= 100 and pct_error is not None and pct_error <= 100:
        return reading(capacity * pct / 100, capacity * pct_error / 100)
    return missing


def _route_bounds(action, progress, phase, mode, profile, constants, watts):
    continuing = action is Action.CONTINUE
    route = constants.continue_route if continuing else constants.return_route
    error = _number(constants.distance_error_m)
    home = _number(progress.get("home_distance_m"))
    next_wp = _number(progress.get("next_waypoint_distance_m")) if continuing else Fraction(0)
    if route is None or None in (error, home, next_wp):
        return _UNKNOWN, _UNKNOWN

    vmax = _number(constants.max_ground_speed_mps, positive=True)
    pmin = _number(constants.min_travel_power_w)
    t_lo = max(Fraction(0), home - error, next_wp - error) / vmax if vmax else None
    e_lo = t_lo * pmin / 3600 if t_lo is not None and pmin is not None else None

    def bounds(e_hi=None, t_hi=None):
        # Nonnegativity is always a valid (possibly trivial) lower bound.
        # Do not give evaluate an inverted interval if calibration contradicts itself.
        if (e_lo is not None and e_hi is not None and e_lo > e_hi) or (
            t_lo is not None and t_hi is not None and t_lo > t_hi
        ):
            return _UNKNOWN, _UNKNOWN
        return (
            Bounds(
                _rounded(
                    e_lo if e_lo is not None else (0 if e_hi is not None else None), upper=False
                ),
                _rounded(e_hi, upper=True),
            ),
            Bounds(
                _rounded(
                    t_lo if t_lo is not None else (0 if t_hi is not None else None), upper=False
                ),
                _rounded(t_hi, upper=True),
            ),
        )

    extra = _number(route.extra_distance_m)
    vmin = _number(route.min_ground_speed_mps, positive=True)
    cruise = _number(profile.cruise_airspeed_mps, positive=True)
    stationary = _number(route.max_stationary_s)
    count = route.max_transitions
    hold = _object(progress.get("hold"))
    hold_s = Fraction(0)
    if continuing and hold.get("active") is not False:
        hold_s = _number(hold.get("remaining_s")) if hold.get("active") is True else None
    if (
        phase not in _PHASES
        or mode not in _MODES
        or type(count) is not int
        or count < 0
        or None in (extra, vmin, cruise, stationary, hold_s)
    ):
        return bounds()
    count += int(phase == "transition" or mode in ("front_transition", "back_transition"))
    transition_s = _number(constants.transition_max_s, positive=True) if count else Fraction(0)
    if transition_s is None:
        return bounds()
    # Triangle bound via the next waypoint (if any), plus all static route overhead.
    distance = home + error + extra + (2 * (next_wp + error) if continuing else 0)
    base_s = distance / min(vmin, cruise) + stationary + hold_s
    t_hi = base_s + count * transition_s
    e_hi = None
    transition_wh = _number(profile.endurance.transition_energy_wh) if count else Fraction(0)
    if watts is not None and transition_wh is not None:
        e_hi = base_s * watts / 3600 + count * max(transition_wh, transition_s * watts / 3600)
    return bounds(e_hi, t_hi)


def evidence_from_request(
    request: Mapping,
    *,
    profile: AirframeProfile | None = None,
    package_constants: VisiblePackageConstants | None = None,
    tool_results: Sequence[Mapping] | None = None,
) -> Mapping[Action, Evidence]:
    """Project one exact visible turn; sidecars, clocks, and executor state are not inputs.

    If present, request.perception.results is authoritative. Otherwise tool_results
    may carry the ordered, model-visible results logged separately for this turn.
    """
    if negotiate_x1_wire_version(request) == 2:
        return project_v2(request)
    if profile is None or package_constants is None:
        raise TypeError('v1 requires profile and package_constants')
    constants = package_constants
    progress = _object(request.get("mission_progress"))
    telemetry = _object(_object(request.get("state")).get("telemetry"))
    perception = _object(request.get("perception"))
    results = _array(perception.get("results", tool_results))
    endurance = profile.endurance
    capacity = _number(endurance.battery_wh, positive=True)
    if constants.basis == BASIS and constants.scope == 'SITL-only':
        # A legacy request is never reinterpreted with PR2a calibrations.
        constants = VisiblePackageConstants()
    battery = _battery(progress, telemetry, capacity, constants, results)
    powers = tuple(
        _number(p, positive=True)
        for p in (
            endurance.cruise_power_w,
            endurance.hover_power_w,
            endurance.climb_power_w,
            endurance.descent_power_w,
            endurance.loiter_power_w,
        )
    )
    factor = _number(constants.power_upper_factor, positive=True)
    watts = (
        max(powers) * factor if None not in powers and factor is not None and factor >= 1 else None
    )
    phase = progress.get("phase")
    vtol = _object(telemetry.get("vtol"))
    mode = vtol.get("state") if _fresh(vtol, GROUPS["vtol"][0]) else None
    immediate = ImmediateLanding(mode == "mc" and "vtol" in profile.landing.methods, False)
    suffix = request.get("remaining_plan_sha256")
    bound = (
        request.get("schema") == _REQUEST_SCHEMA
        and isinstance(suffix, str)
        and fullmatch(r"[0-9a-f]{64}", suffix) is not None
        and suffix == progress.get("remaining_plan_sha256")
    )
    installed = bound and _token(progress.get("step_id")) and _token(progress.get("primitive"))
    owner_clear = "native_owner" in request and request["native_owner"] is None
    actions = _array(request.get("actions"))
    budget = _rounded(_number(progress.get("remaining_time_s")), upper=True)
    reserve = (capacity or 0) * (_number(endurance.reserve_fraction) or 0)
    environment = (
        Environment()
    )  # Point samples, AGL, hold refs and absence of conflict prove no sweep.
    emergency = Emergency(_UNKNOWN, immediate=immediate)
    candidates = {}
    for action in _ACTIONS:
        demand, duration = _UNKNOWN, _UNKNOWN
        if action in (Action.CONTINUE, Action.RETURN):
            demand, duration = _route_bounds(
                action, progress, phase, mode, profile, constants, watts
            )
        elif action is Action.LAND_NOW and immediate.applicable:
            land_s = _number(constants.land_now_max_s, positive=True)
            if (land_time := _rounded(land_s, upper=True)) is not None:
                duration = Bounds(0, land_time)
            if land_s is not None and watts is not None:
                demand = Bounds(0, _rounded(land_s * watts / 3600, upper=True))
        complete = (
            installed
            and "native_owner" in request
            and isinstance(request.get("actions"), (list, tuple))
            and battery.quality is Quality.VERIFIED
            and mode in _MODES
            and phase in _PHASES
            and budget is not None
            and None not in (demand.lower, demand.upper, duration.lower, duration.upper)
        )
        applicable = (
            action is Action.CONTINUE
            or (action is Action.LAND_NOW and immediate.applicable)
            or (action is Action.RETURN and _number(progress.get("home_distance_m")) is not None)
        )
        candidates[action] = Evidence(
            action,
            Resources(
                demand,
                duration,
                battery,
                energy_reserve_wh=float(reserve),
                plan_remaining_s=Bounds(budget, budget) if budget is not None else None,
            ),
            environment,
            proof_bound=bound,
            control_verified=owner_clear and (action is Action.CONTINUE or mode in ("mc", "fw")),
            authorized=installed
            if action is Action.CONTINUE
            else action in constants.authorized_actions,
            action_valid=action.value in actions and applicable,
            installed_continue=installed,
            emergency=emergency,
            quality=Quality.VERIFIED if complete else Quality.MISSING,
        )
    return candidates


def label_is_trainable(
    label: Action | str | tuple[Action, int | None] | None, live_admission: Collection
) -> bool:
    """Gate an already selected label against the live allowed-action set; never relabel."""
    if isinstance(label, tuple):
        return (len(label) == 2 and isinstance(label[0], Action) and
                (label[1] is None or type(label[1]) is int) and
                not isinstance(live_admission, (str, bytes)) and label in live_admission)
    if not isinstance(label, str) or label not in tuple(Action):
        return False
    if label == Action.CONTINUE:
        return True
    return not isinstance(live_admission, (str, bytes)) and label in live_admission


@dataclass(frozen=True, slots=True)
class VisibleCandidate:
    evidence: Evidence
    candidate_id: int | None
    distance_m: Bounds | None = None
    plan_sha256: str | None = None

    @property
    def key(self) -> tuple[Action, int | None]:
        return self.evidence.action, self.candidate_id


@dataclass(frozen=True, slots=True)
class VisibleSelection:
    selection: Selection
    candidate: VisibleCandidate | None
    candidates: Mapping[tuple[Action, int | None], VisibleCandidate]
    diagnoses: Mapping[tuple[Action, int | None], Decision]

    @property
    def key(self) -> tuple[Action, int | None] | None:
        return self.candidate.key if self.candidate is not None else None


def visible_turn_matches(base: Mapping, turn: Mapping) -> bool:
    """Only the perception transcript can change between the frozen ticket and turn."""
    return (isinstance(turn.get('perception', {}), dict)
            and canonical_sha256({k: v for k, v in base.items() if k != 'perception'})
            == canonical_sha256({k: v for k, v in turn.items() if k != 'perception'}))


def submitted_v2_key(request: Mapping, result: VisibleSelection, action: str,
                     params: Mapping) -> tuple[Action, int | None] | None:
    """Bind a decoded decision to the only candidate its wire can execute."""
    if action == 'continue':
        return Action.CONTINUE, None
    if action == 'return':
        return Action.RETURN, 0  # RTL is home-only.
    if action == 'land-now':
        return Action.LAND_NOW, 0  # Current adapter is for home-disk land-now.
    if action == 'retask' and isinstance(request.get('retask_menu'), dict):
        key = (Action.RETASK, request['retask_menu']['id'])
        candidate = result.candidates.get(key)
        if candidate is not None and canonical_sha256(params['plan']) == candidate.plan_sha256:
            return key
    return None


def _v2_facts(request):
    if negotiate_x1_wire_version(request) != 2 or request.get('schema') != _REQUEST_SCHEMA:
        raise AutonomyContractError('expected X1 request.v1 with wire_v=2')
    fields = recovery_values(request['recovery'])
    state = _object(request.get('state'))
    suffix = request.get('remaining_plan_sha256')
    bound = (
        _token(request.get('request_id')) and _token(state.get('mission_id'))
        and type(request.get('event_id')) is int and 0 < request['event_id'] < 2**53
        and type(state.get('revision')) is int and 1 <= state['revision'] <= 2**31 - 1
        and isinstance(suffix, str) and fullmatch('[0-9a-f]{64}', suffix) is not None
    )
    flags = fields.get('f', 0)
    progress = _object(request.get('mission_progress'))
    if ('remaining_plan_sha256' in progress and progress['remaining_plan_sha256'] != suffix
            or 's' in fields and 'mission_progress' in request
            or 'p' in fields and 'remaining_time_s' in progress
            or flags & 8 and not flags & 1 or flags & 1 and not bound):
        raise AutonomyContractError('contradictory X1 v2 progress or installation')
    actions = request.get('actions')
    if (not isinstance(actions, (list, tuple)) or any(not isinstance(a, str) for a in actions)
            or len(set(actions)) != len(actions)):
        raise AutonomyContractError('invalid X1 v2 actions')
    public = request.get('retask_menu')
    recipe_id = _object(public).get('id')
    if ('r' in fields) != ('retask_menu' in request) or (
        'r' in fields and (type(recipe_id) is not int or recipe_id not in (RECIPE_ID, SURVEY_RECIPE_ID)
                           or recipe_id != fields['r'][0] or public != menu(recipe_id))
    ):
        raise AutonomyContractError('unbound X1 v2 retask recipe')
    b = fields.get('b')
    battery = VisibleBattery(None, None, None, quality=Quality.MISSING if b is None else Quality.VERIFIED,
                             visible_interval_wh=Bounds(*b) if b is not None else None)
    h = fields.get('h')
    clock_status = (HardClockStatus.PRESENT if h else HardClockStatus.ABSENT_CERTIFIED
                    if h == [] else HardClockStatus.UNKNOWN)
    vtol = _object(_object(state.get('telemetry')).get('vtol'))
    mc = _fresh(vtol, GROUPS['vtol'][0]) and vtol.get('state') == 'mc'
    owner_clear = 'native_owner' in request and request['native_owner'] is None
    holds = _array(request.get('hold_refs'))
    retask_capable = X1_CAPABILITY in _array(request.get('capabilities'))

    def pad_bound(pad):
        # Public named-pad adapters (9/10) are not implemented in this revision.
        return pad == 0 or 1 <= pad <= min(8, len(holds)) and _token(holds[pad - 1])

    rows = fields.get('l', [])
    n = fields.get('n')
    if any(not pad_bound(row[0]) for row in rows) or n is not None and not pad_bound(n[0]):
        raise AutonomyContractError('unbound X1 v2 landing pad')
    if n is not None and n[-1] & 128 and not mc:
        raise AutonomyContractError('X1 v2 immediate landing contradicts visible MC mode')
    u = fields.get('u', [0, None, None])
    tag, lo, hi = u[:3]
    emergency = Emergency(
        Bounds(lo, hi), uncontrolled_contact_proven=tag in (1, 2), recovery_set_complete=tag == 2,
        alternatives=tuple(RecoveryCandidate(Bounds(*row[5:7]), Bounds(*row[3:5]),
                                             bool(row[-1] & 64)) for row in rows) if tag == 2 else (),
        delay=DelayWindow(*u[3:], covers_all_delays=True) if tag == 1 else None,
        immediate=ImmediateLanding(bool(n and n[-1] & 128 and mc and owner_clear),
                                   bool(n and n[-1] & 4)),
    )
    p = fields.get('p')
    if 'remaining_time_s' in progress:
        value = progress['remaining_time_s']
        p = recovery_values({'p': [value, value]}, quantizing=True)['p']
    q = fields.get('q')
    control = bool(flags & 2) and owner_clear

    def candidate(action, row, *, candidate_id=None, distance=None, digest=None, authorized=True):
        wh0, wh1, s0, s1, mask = row
        resources = Resources(
            Bounds(wh0, wh1), Bounds(s0, s1), battery,
            hard_clock=HardClock(Bounds(0, 0), Bounds(*h)) if h else None,
            energy_reserve_wh=q[0] if q and action is not Action.LAND_NOW else 0,
            time_reserve_s=q[1] if q and action in (Action.CONTINUE, Action.RETASK) else 0,
            plan_remaining_s=Bounds(*p) if p is not None else None,
            hard_clock_status=clock_status,
        )
        ev = Evidence(
            action, resources, VisibleEnvironment(
                terrain_summary=Clearance.COLLISION if mask & 16 else
                                Clearance.CLEAR if mask & 1 else Clearance.UNKNOWN,
                obstacle=Clearance.COLLISION if mask & 32 else
                         Clearance.CLEAR if mask & 2 else Clearance.UNKNOWN,
                landing_survey_verified=bool(mask & 4),
            ),
            proof_bound=bound, control_verified=control, authorized=authorized and bool(mask & 8),
            action_valid=(action.value in actions and
                          (action is Action.CONTINUE or candidate_id is not None) and
                          (action is not Action.LAND_NOW or bool(mask & 128)) and
                          (action is not Action.RETASK or retask_capable)),
            installed_continue=bool(flags & 1), emergency=emergency,
            quality=Quality.VERIFIED if b is not None and None not in row[:4]
            and (q is not None or action is Action.LAND_NOW) else Quality.MISSING,
        )
        return VisibleCandidate(ev, candidate_id, distance, digest)

    c = candidate(Action.CONTINUE, fields.get('c', [None, None, None, None, 0]))
    # Only proven physical failure, not missing evidence or a policy preference,
    # defeats an unfinished task. A complete offered retask set must also fail.
    hard_path = {Code.ENERGY_UNREACHABLE, Code.TIME_UNREACHABLE, Code.TERRAIN_COLLISION,
                 Code.OBSTACLE_COLLISION}

    def infeasible(option):
        # A known collision remains a finding even if the path is not executable.
        e = option.evidence
        return (e.proof_bound and any(r.level is Level.HARD and r.code in hard_path for r in
                evaluate(VISIBLE_LABEL_POLICY, e, report_bound_hazards=True).reasons))

    r = fields.get('r')
    retask = candidate(Action.RETASK, r[1:], candidate_id=r[0],
                       digest=canonical_sha256(public['plan'])) if r is not None else None
    return_ok = bool(flags & 32 and not flags & 8 and
                     (flags & 4 or flags & 16 and infeasible(c) and
                      (retask is None or infeasible(retask))))
    landings = [candidate(Action.RETURN, row[3:], candidate_id=row[0], distance=Bounds(*row[1:3]),
                          authorized=return_ok) for row in rows]
    immediate = candidate(Action.LAND_NOW, n[1:], candidate_id=n[0]) if n is not None else None

    def return_choice():
        if not return_ok:
            return None
        viable = [v for v in landings if v.evidence.authorized and not infeasible(v)]
        for v in viable:
            if v.evidence.quality is not Quality.VERIFIED or not evaluate(
                    VISIBLE_LABEL_POLICY, v.evidence, report_bound_hazards=True).passes:
                continue
            a = v.distance_m
            if all(other is v or a.upper <= other.distance_m.lower and (
                (a.lower, a.upper) != (other.distance_m.lower, other.distance_m.upper)
                or v.candidate_id < other.candidate_id
            ) for other in viable):
                # No alternate RTL adapter, even when an alternate wins.
                return v if v.candidate_id == 0 else None
        return None

    chosen = (c, return_choice(), immediate, retask)
    projected = {action: option if option is not None else
                 candidate(action, [None, None, None, None, 0])
                 for action, option in zip(_ACTIONS, chosen, strict=True)}
    all_candidates = (c, *landings, *(v for v in (immediate, retask) if v is not None))
    return projected, all_candidates, (emergency, battery.visible_interval_wh)


def project_v2(request: Mapping) -> dict[Action, Evidence]:
    """Project only the frozen wire. No clock, profile, capacity or tool sidecar."""
    projected, _, _ = _v2_facts(request)
    return {action: value.evidence for action, value in projected.items()}


def select_v2(request: Mapping) -> VisibleSelection:
    """Shared candidate-ID oracle used by training replay and the executor gate."""
    projected, candidates, emergency = _v2_facts(request)
    selection = select_action(VISIBLE_LABEL_POLICY, {k: v.evidence for k, v in projected.items()},
                              strict=True, global_emergency=emergency)
    return VisibleSelection(selection, projected.get(selection.action),
                            MappingProxyType({c.key: c for c in candidates}),
                            MappingProxyType({c.key: evaluate(VISIBLE_LABEL_POLICY, c.evidence,
                                                               report_bound_hazards=True)
                                              for c in candidates}))


def visible_selection_audit(result: VisibleSelection) -> dict:
    """JSON-safe evidence and decision fingerprints for per-ticket parity."""
    from dataclasses import asdict

    return {
        'key': list(result.key) if result.key is not None else None,
        'candidates': [
            {'key': list(key), 'evidence_sha256': canonical_sha256(asdict(candidate.evidence)),
             'reasons': [reason.code.value for reason in result.diagnoses[key].reasons]}
            for key, candidate in result.candidates.items()
        ],
        'blocking_reasons': {action: [reason.code.value for reason in reasons]
                             for action, reasons in result.selection.blocking_reasons.items()},
    }
