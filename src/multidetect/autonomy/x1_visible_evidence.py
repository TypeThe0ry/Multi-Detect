"""Deterministic X1 oracle inputs, not live evidence or flight authorization."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from fractions import Fraction
from math import inf, nextafter
from re import fullmatch
from sys import float_info
from typing import TYPE_CHECKING

from .x1_contingency_state import GROUPS, require_token
from .x1_mission_first import (
    Action,
    Battery,
    Bounds,
    Code,
    Emergency,
    Environment,
    Evidence,
    ImmediateLanding,
    Policy,
    Quality,
    Resources,
)
from .x1_request_wire import negotiate_x1_wire_version
from .x1_retask_menu import project_retask_resources
from .x1_visible_battery import BASIS, battery_from_visible_wh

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
    profile: AirframeProfile,
    package_constants: VisiblePackageConstants,
    tool_results: Sequence[Mapping] | None = None,
) -> Mapping[Action, Evidence]:
    """Project one exact visible turn; sidecars, clocks, and executor state are not inputs.

    If present, request.perception.results is authoritative. Otherwise tool_results
    may carry the ordered, model-visible results logged separately for this turn.
    """
    constants = package_constants
    progress = _object(request.get("mission_progress"))
    telemetry = _object(_object(request.get("state")).get("telemetry"))
    perception = _object(request.get("perception"))
    results = _array(perception.get("results", tool_results))
    endurance = profile.endurance
    v2 = negotiate_x1_wire_version(request) == 2
    scoped = constants.basis == BASIS and constants.scope == "SITL-only"
    capacity = _number(endurance.battery_wh, positive=True)
    if not v2 and scoped:
        # A legacy request is never reinterpreted with PR2a calibrations.
        constants = VisiblePackageConstants()
    if v2:
        # PR2a consumes only the frozen, visible Wh pair. A later tool result,
        # legacy pct or progress field must not supersede a frozen v2 reading.
        recovery = request.get("recovery")
        battery = battery_from_visible_wh(
            _object(recovery).get("b"), constants.battery_capacity_wh if scoped else None
        )
        if not isinstance(recovery, Mapping) or ("b" in recovery and recovery["b"] is None):
            battery = Battery(None, None, battery.capacity_wh, quality=Quality.INVALID)
    else:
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
    if v2 and scoped:
        reserve = _number(constants.energy_reserve_wh) or reserve
    # These are scoped route cost envelopes, not new action or landing approvals.
    fw_slice = (v2 and scoped and installed and mode == "fw" and phase == "cruise"
                and progress.get("primitive") == "fw_goto_waypoint"
                and progress.get("step_id") in constants.continue_step_ids
                and _object(progress.get("hold")).get("active") is False)
    terminal_mc = (v2 and scoped and installed and mode == "mc" and phase == "approach"
                   and progress.get("primitive") == "mc_return_to_home"
                   and progress.get("step_id") == constants.terminal_mc_step_id)
    environment = (
        Environment()
    )  # Point samples, AGL, hold refs and absence of conflict prove no sweep.
    emergency = Emergency(_UNKNOWN, immediate=immediate)
    candidates = {}
    for action in _ACTIONS:
        demand, duration = _UNKNOWN, _UNKNOWN
        route_applicable = not v2 or (fw_slice if action is Action.CONTINUE else terminal_mc)
        if action in (Action.CONTINUE, Action.RETURN) and route_applicable:
            demand, duration = _route_bounds(
                action, progress, phase, mode, profile, constants, watts
            )
        elif action is Action.LAND_NOW and immediate.applicable and route_applicable:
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
            action_valid=action.value in actions and applicable and (not v2 or route_applicable),
            installed_continue=installed,
            emergency=emergency,
            quality=Quality.VERIFIED if complete else Quality.MISSING,
        )
    if v2 and scoped and "retask_menu" in request:
        retask = candidates[Action.RETASK]
        projected = project_retask_resources(
            retask.resources, request, capacity_wh=constants.battery_capacity_wh
        )
        if projected is not None:
            # Replay can reproduce physical resource comparisons. It cannot
            # certify the runtime slot, tool source or first-command readback.
            candidates[Action.RETASK] = replace(retask, resources=projected)
    return candidates


def label_is_trainable(
    label: Action | str | None, live_admission: Collection[Action | str]
) -> bool:
    """Gate an already selected label against the live allowed-action set; never relabel."""
    if not isinstance(label, str) or label not in tuple(Action):
        return False
    if label == Action.CONTINUE:
        return True
    return not isinstance(live_admission, (str, bytes)) and label in live_admission
