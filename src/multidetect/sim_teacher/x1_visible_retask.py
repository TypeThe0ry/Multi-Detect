"""C1 scoped retask recipes. Preview is read-only; the existing executor owns CAS."""

from __future__ import annotations

import sys
from dataclasses import asdict, dataclass, replace
from math import ceil, dist, isfinite

from multidetect.autonomy.mission_plan import validate_mission_plan
from multidetect.autonomy.serialization import canonical_sha256
from multidetect.autonomy.x1_contingency_executor import Decision
from multidetect.autonomy.x1_mission import X1AirborneStep
from multidetect.autonomy.x1_mission_first import (
    Action,
    Bounds,
    Environment,
    Evidence,
    Policy,
    Resources,
    evaluate,
)
from multidetect.autonomy.x1_motion_proof import ExecutionSweep
from multidetect.autonomy.x1_perception_tools import InjectedTargetReading
from multidetect.autonomy.x1_retask_menu import (
    AUTHORIZED_TASK,
    RECIPE_ID,
    SURVEY_RECIPE_ID,
    TRACK,
    menu,
    project_retask_resources,
    recipe,
)
from multidetect.autonomy.x1_sitl_policy import (
    RETASK_APPLY_MAX_AGE_MS, RETASK_DEFERRED_DECISION_MS, RETASK_DISPATCH_MAX_AGE_MS, RETASK_EVENT_PROFILE_ID,
    matches_package,
)
from multidetect.autonomy.x1_visible_calibration import FrameStamp
from multidetect.autonomy.x1_visible_recovery import JMask, PathPreview, PrimitivePreview

from .x1_live_clearance import _replace_proof
from .x1_native_handoff import px4_mode
from .x1_scenario_observation import same_finding, tool_identity
from .x1_visible_paths import _bound_path, _path_observation, _survey_matches, ticket_preview

PRODUCER_ID = "x1-visible-c1-pr2d/v1"
CLEAR = JMask.TERRAIN_CLEAR | JMask.OBSTACLE_CLEAR | JMask.LANDING_SURVEY | JMask.ACTION_EXECUTABLE


def suffix_sha256(steps):
    return canonical_sha256([asdict(step) for step in steps])


def _normalized_digest(plan):
    return canonical_sha256(asdict(plan))


def _key(request):
    state = request["state"]
    return (
        request["request_id"],
        request["event_id"],
        state["mission_id"],
        state["revision"],
        request["remaining_plan_sha256"],
    )


def _segment_distance(point, a, b):
    delta = tuple(y - x for x, y in zip(a, b, strict=True))
    length2 = sum(d * d for d in delta)
    f = (
        min(
            1.0,
            max(0.0, sum((x - y) * d for x, y, d in zip(point, a, delta, strict=True)) / length2),
        )
        if length2
        else 0
    )
    return dist(point, tuple(x + f * d for x, d in zip(a, delta, strict=True)))


def _same_ticket_finding(live, frame, request, reading):
    if (
        type(reading) is not InjectedTargetReading
        or reading.track_id != TRACK
        or reading.label != "survey_marker"
    ):
        return False
    state = request["state"]
    # Cadence has a synthetic event ID: bind to the latest actual event in its frozen state.
    event_id = (
        state["latest_event_id"] if request.get("trigger") == "cadence" else request["event_id"]
    )
    status = state["telemetry"].get("target")
    if (
        not status
        or status.get("track_ref") != TRACK
        or status.get("visible") is not True
        or status.get("source") != "fault"
        or not any(
            e["id"] == event_id
            and e["type"] == "target_found"
            and e["source"] == "fault"
            and e["t_ms"] == (reading.captured_ms if reading.first_seen_ms is None else reading.first_seen_ms)
            for e in state["events"]
        )
        or not 0 <= frame.t_ms - reading.captured_ms <= RETASK_APPLY_MAX_AGE_MS
        or (reading.first_seen_ms is not None
            and not 0 <= frame.t_ms - reading.first_seen_ms <= RETASK_DEFERRED_DECISION_MS)
        or frame.retask_finding_error_m != reading.error_bound_m
        or not 0 < reading.error_bound_m <= live.retask_bounds["finding_error_m"]
    ):
        return False
    point = live.terrain.local_from_wgs84(*reading.position_wgs84_amsl[:2])
    if frame.retask_finding_ne != point:
        return False
    # The entire finding uncertainty disk must be off the installed survey line.
    return all(
        _segment_distance(point, leg.start_ne, leg.end_ne) > reading.error_bound_m
        for leg in live.corridor.legs
    )


@dataclass(frozen=True, slots=True)
class RetaskPreview:
    key: tuple
    frame_stamp: FrameStamp
    previous_suffix_sha256: str
    boundary: int
    reading: InjectedTargetReading
    plan_sha256: str
    suffix_sha256: str
    steps: tuple[X1AirborneStep, ...]
    terminal_home_ne_amsl: tuple
    path: PathPreview
    sweep: ExecutionSweep
    limits: tuple
    anchors: tuple
    capacity_wh: float
    b: tuple | None
    h: tuple | None
    candidate_id: int = RECIPE_ID

    def wire(self):
        recovery = {}
        if self.b is not None:
            recovery["b"] = list(self.b)
        recovery["f"] = 0b10011
        if self.h is not None:
            recovery["h"] = list(self.h)
        recovery["r"] = [self.candidate_id, *self.path.j]
        return {
            "wire_v": 2,
            "recovery": recovery,
            "retask_menu": menu(self.candidate_id),
        }

    def matches_plan(self, plan):
        return plan is not None and _normalized_digest(plan) == self.plan_sha256

    def tools_match(self, tool_rows, reading=None):
        # Deferred tickets: the model looked at the stationary target from other poses than the boundary one,
        # so only the identity fields must agree, never the body-frame angles or the look time.
        if reading is not None:
            return all(
                any(
                    row.get("tool") == name
                    and row.get("source") == "fault"
                    and row.get("ok") is True
                    and tool_identity(name, row.get("data")) == tool_identity(name, reading.data(name))
                    for row in tool_rows
                )
                for name in ("look", "target_status")
            )
        return all(
            any(
                row.get("tool") == name
                and row.get("source") == "fault"
                and row.get("ok") is True
                and row.get("data") == self.reading.data(name)
                for row in tool_rows
            )
            for name in ("look", "target_status")
        )

    def resources_reachable(self):
        resources = project_retask_resources(
            Resources(Bounds(None, None), Bounds(None, None)),
            self.wire(),
            capacity_wh=self.capacity_wh,
        )
        if resources is None:
            return False
        evidence = Evidence(
            Action.RETASK,
            resources,
            Environment(),
            proof_bound=True,
            control_verified=True,
            authorized=True,
            action_valid=True,
        )
        # Geometry is required when constructing the offer, not inferred from resource reachability.
        return evaluate(Policy(), evidence).resources_reachable

    def build_motion_proof(self, live, decision, frame):
        if not self.steps or self.sweep is None:
            raise ValueError("a deferred forecast is not an installable offer")
        proof = live.builder.build(
            decision,
            frame,
            replace(self.sweep, decision_digest=decision.digest),
            retask_anchors=self.anchors,
        )
        return _replace_proof(proof, basis=live.basis)

    def install_template(self):
        return dict(
            previous_revision=self.key[3],
            previous_suffix_sha256=self.previous_suffix_sha256,
            revision=self.key[3] + 1,
            boundary=self.boundary,
            suffix_sha256=self.suffix_sha256,
            active_command=self.steps[0].command.to_dict(),
            terminal_primitive="vtol_land",
            home_ne_amsl=self.terminal_home_ne_amsl,
        )


def _same_generations(old, current):
    return (
        all(
            getattr(old, attr) == getattr(current, attr)
            for attr in (
                "identity",
                "timebase",
                "parameter_generation",
                "parameter_sha256",
                "fault_generation",
            )
        )
        and current.hrt_us >= old.hrt_us
        and current.received_us >= old.received_us
    )


def retask_none_reasons(live, frame, request, reading, *, task, route_slot, executor_supported, lifecycle=None):
    """Diagnostics only: name the first-stage guards that make preview_retask return None."""
    def safe(fn):
        try:
            return bool(fn())
        except (AttributeError, TypeError, ValueError, IndexError):
            return True

    cap = getattr(live, "_visible_capability", None)
    package = getattr(getattr(live, "builder", None), "package", None)
    checks = (
        ("task_not_authorized", lambda: task != AUTHORIZED_TASK),
        ("executor_unsupported", lambda: not executor_supported),
        ("mission_first_disabled", lambda: not live.mission_first_enabled),
        ("no_visible_provider", lambda: live.visible_provider is None),
        ("package_mismatch", lambda: not matches_package(cap, package)),
        ("no_corridor_or_bounds_or_pad", lambda: live.corridor is None or live.retask_bounds is None or live.pad is None),
        ("oversight_steps_present", lambda: bool(package.document["oversight_steps"])),
        ("lifecycle_not_none", lambda: lifecycle is not None),
        ("index_not_boundary", lambda: frame.active_motion_index != len(live.corridor.legs) + 1),
        ("route_slot_boundary_mismatch", lambda: route_slot.boundary != frame.active_motion_index),
        ("route_slot_ended", lambda: route_slot.end is not None),
        ("revision_not_1", lambda: frame.revision != 1),
        ("retask_boundary_false", lambda: frame.retask_boundary is not True),
        ("not_fw", lambda: frame.vtol_state != "fw"),
        ("gimbal_not_ready", lambda: frame.retask_gimbal_ready is not True),
        ("retask_not_offered", lambda: "retask" not in request["actions"]),
        ("finding_not_same_ticket", lambda: not _same_ticket_finding(live, frame, request, reading)),
    )
    return [label for label, check in checks if safe(check)]


def _preview_none(live):
    live._last_preview_none_line = sys._getframe(1).f_lineno
    return None


def preview_retask(
    live,
    frame,
    request,
    reading,
    *,
    task,
    route_slot,
    executor_supported,
    custom_mode,
    lifecycle,
    route_owner,
    native_available,
    plan_digest,
    offered=None,
):
    """Only this pre-approved plan at the current, proven FW install boundary."""
    package = live.builder.package
    cap = live._visible_capability
    index = frame.active_motion_index
    if (
        task != AUTHORIZED_TASK
        or not executor_supported
        or not live.mission_first_enabled
        or live.visible_provider is None
        or not matches_package(cap, package)
        or live.corridor is None
        or live.retask_bounds is None
        or live.pad is None
        or package.document["oversight_steps"]
        or lifecycle is not None
        or type(index) is not int
        or index != len(live.corridor.legs) + 1
        or route_slot.boundary != index
        or route_slot.end is not None
        or frame.revision != 1
        or frame.retask_boundary is not True
        or frame.vtol_state != "fw"
        or frame.retask_gimbal_ready is not True
        or "retask" not in request["actions"]
    ):
        return _preview_none(live)
    try:
        if not _same_ticket_finding(live, frame, request, reading):
            return _preview_none(live)
        paths = ticket_preview(
            live,
            frame,
            request,
            custom_mode=custom_mode,
            lifecycle=lifecycle,
            route_owner=route_owner,
            native_available=native_available,
            plan_digest=plan_digest,
        )
        if paths is None or paths.installed_suffix_sha256 is None:
            return _preview_none(live)
        captured = frame.mission_first_inputs.visible_proof
        stamp = captured.capture.scope.frame
        constants = captured.constants
        observation = _path_observation(captured.capture, frame, px4_mode(custom_mode))
        if (
            observation is None
            or observation[3] > constants.max_ground_speed_mps
            or observation[0].native_home_ne_amsl != live.pad.point
        ):
            return _preview_none(live)
        key = _key(request)
        if offered is not None and (
            offered.key != key
            or offered.boundary != index
            or offered.reading != reading
            or offered.previous_suffix_sha256 != paths.installed_suffix_sha256
            or not _same_generations(offered.frame_stamp, stamp)
        ):
            return _preview_none(live)
        candidate_id = SURVEY_RECIPE_ID if cap.profile_id == RETASK_EVENT_PROFILE_ID else RECIPE_ID
        public_plan = recipe(candidate_id)
        plan = validate_mission_plan(public_plan, capabilities=frozenset(package.document["capabilities"]))
        psha = _normalized_digest(plan)
        use_frame = replace(frame, event_id=key[1])
        d = Decision(
            "retask",
            key[0],
            key[1],
            key[2],
            key[3],
            canonical_sha256([key, candidate_id, psha]),
            {"plan": public_plan},
            plan,
        )
        # Use the C1 transition/runout bounds, not the evidence-follow 12 s / 90 s values.
        speed_floor = constants.continue_route.min_ground_speed_mps
        if (
            not speed_floor
            or constants.transition_max_s is None
            or constants.land_now_max_s is None
            or constants.max_ground_speed_mps > live.retask_bounds["max_ground_speed_mps"]
        ):
            return _preview_none(live)
        limits = retask_limits(live, constants)
        compiled = live.retask_sweep(
            d,
            use_frame,
            limits=limits,
            installed_steps=offered.steps if offered is not None else None,
        )
        if compiled is None:
            return _preview_none(live)
        sweep, anchors, steps, _ = compiled
        primitive = PrimitivePreview(
            "AirborneRouteSlot.replace_remaining CAS",
            "AUTO.LAND",
            live.pad.point,
            (
                "previous revision/suffix",
                "installed revision/active command/suffix",
                "MC landed within surveyed home",
            ),
        )
        path = _bound_path(
            live,
            d,
            use_frame,
            sweep,
            observation[1:3],
            constants,
            primitive,
            executable=True,
            retask_anchors=anchors,
        )
        if path is None or path.j[-1] & CLEAR != CLEAR:
            return _preview_none(live)
        sweep = replace(sweep, legs=path.legs)
        proof = live.builder.build(d, use_frame, sweep, retask_anchors=anchors)
        # A collision-free sweep is not sufficient if legacy AGL/transition or
        # landing interlocks would veto this exact suffix.
        if (
            proof.terrain_margin_m is None
            or proof.terrain_margin_m < 0
            or proof.min_transition_agl_m is None
            or proof.min_transition_agl_m < live.builder.profile.transition.minimum_height_m
            or proof.landing_site_clear is not True
        ):
            return _preview_none(live)
        return RetaskPreview(
            key,
            stamp,
            paths.installed_suffix_sha256,
            index,
            reading,
            psha,
            suffix_sha256(steps),
            steps,
            live.pad.point,
            path,
            sweep,
            tuple(sorted(limits.items())),
            anchors,
            constants.battery_capacity_wh,
            captured.battery_proof.b,
            paths.clock.h,
            candidate_id,
        )
    except (TypeError, ValueError, OSError, RuntimeError):
        return _preview_none(live)


def retask_limits(live, constants):
    """The C1 transition/runout bounds, not the evidence-follow 12 s / 90 s values."""
    return {
        **live.retask_bounds,
        "transition_s": constants.transition_max_s,
        "mc_s": max(live.retask_bounds["mc_s"], 18 + live.corridor.runout_m / constants.continue_route.min_ground_speed_mps),
        "landing_s": constants.land_now_max_s,
    }


FORECAST_PHASES = ("fw_s", "orbit_entry_s", "transition_s", "mc_s", "landing_s")


def forecast_none_reasons(live, frame, request, reading, preview, *, task, route_slot, executor_supported,
                          lifecycle):
    """Why forecast_retask would decline (audit only; empty means it can proceed to the bounds)."""
    package = live.builder.package
    cap = live._visible_capability
    index = frame.active_motion_index
    captured = getattr(getattr(frame, "mission_first_inputs", None), "visible_proof", None)
    gates = {
        "task": task != AUTHORIZED_TASK, "executor": not executor_supported, "no_visible_proof": captured is None,
        "no_preview": preview is None,
        "suffix_unconfirmed": preview is not None and preview.installed_suffix_sha256 is None,
        "mission_first": not live.mission_first_enabled, "provider": live.visible_provider is None,
        "package": not matches_package(cap, package), "corridor": live.corridor is None,
        "bounds": live.retask_bounds is None, "pad": live.pad is None,
        "oversight": bool(package.document["oversight_steps"]), "lifecycle": lifecycle is not None,
        "leg_index": not (type(index) is int and live.corridor is not None
                          and 1 <= index <= len(live.corridor.legs)),
        "slot_end": route_slot.end is not None, "revision": frame.revision != 1,
        "not_fw": frame.vtol_state != "fw", "no_retask_action": "retask" not in request["actions"],
        "reading": reading.first_seen_ms is None,
    }
    return [name for name, failed in gates.items() if failed]


def forecast_retask(live, frame, request, reading, preview, *, task, route_slot, executor_supported, lifecycle):
    """Deferred tickets (SITL-only): the retask offer as it can be predicted from the final FW leg's start.

    A prediction, never an authorization. Its resource intervals are upper bounds built from the pinned
    airborne_retask limits, the recipe's own dwell and the airframe's per-phase maximum power. Clearance bits
    are asserted as predicted only; the boundary candidate must prove every one of them itself, and may not
    exceed this forecast's Wh/s upper bounds. The offer carries no steps, sweep or anchors and can never be
    installed.
    """
    package = live.builder.package
    cap = live._visible_capability
    index = frame.active_motion_index
    captured = getattr(getattr(frame, "mission_first_inputs", None), "visible_proof", None)
    if (
        task != AUTHORIZED_TASK
        or not executor_supported
        or captured is None
        or preview is None
        or preview.installed_suffix_sha256 is None
        or not live.mission_first_enabled
        or live.visible_provider is None
        or not matches_package(cap, package)
        or live.corridor is None
        or live.retask_bounds is None
        or live.pad is None
        or package.document["oversight_steps"]
        or lifecycle is not None
        or type(index) is not int
        or not 1 <= index <= len(live.corridor.legs)
        or route_slot.end is not None
        or frame.revision != 1
        or frame.vtol_state != "fw"
        or "retask" not in request["actions"]
        or reading.first_seen_ms is None
    ):
        return _preview_none(live)
    try:
        constants = captured.constants
        if (
            not constants.continue_route.min_ground_speed_mps
            or constants.transition_max_s is None
            or constants.land_now_max_s is None
            or constants.max_ground_speed_mps > live.retask_bounds["max_ground_speed_mps"]
        ):
            return _preview_none(live)
        limits = retask_limits(live, constants)
        candidate_id = SURVEY_RECIPE_ID if cap.profile_id == RETASK_EVENT_PROFILE_ID else RECIPE_ID
        public_plan = recipe(candidate_id)
        dwell = sum(step["params"].get("duration_s", 0) for step in public_plan["steps"])
        seconds = sum(limits[name] for name in FORECAST_PHASES) + dwell
        e = live.builder.profile.endurance
        # A bound, not an estimate: every second at the airframe's highest power. Looser than the real
        # candidate by design; the boundary candidate must still come in under it.
        top_w = max(e.hover_power_w, e.cruise_power_w, e.loiter_power_w, e.climb_power_w, e.descent_power_w)
        # Visible intervals are quantized outward (0.1 Wh, whole seconds).
        wh_hi = ceil(10 * (top_w * seconds / 3600 + e.transition_energy_wh)) / 10
        seconds = ceil(seconds)
        plan = validate_mission_plan(public_plan, capabilities=frozenset(package.document["capabilities"]))
        path = PathPreview(
            "retask", (0.0, wh_hi, 0, seconds, int(CLEAR)), (), (),
            PrimitivePreview("deferred retask forecast", "AUTO.LAND", live.pad.point, ()),
        )
        return RetaskPreview(
            _key(request), captured.capture.scope.frame, preview.installed_suffix_sha256, len(live.corridor.legs) + 1, reading,
            _normalized_digest(plan), "", (), live.pad.point, path, None, tuple(sorted(limits.items())), (),
            constants.battery_capacity_wh, captured.battery_proof.b, preview.clock.h, candidate_id,
        )
    except (TypeError, ValueError, OSError, RuntimeError, KeyError):
        return _preview_none(live)


def candidate_vs_forecast(candidate, forecast):
    """Each predicate of candidate_within_forecast by name (audit)."""
    if candidate is None or forecast is None:
        return {"candidate": candidate is not None, "forecast": forecast is not None}
    return {
        "ticket": candidate.key[:4] == forecast.key[:4],
        "plan": candidate.plan_sha256 == forecast.plan_sha256,
        "recipe": candidate.candidate_id == forecast.candidate_id,
        "finding": same_finding(candidate.reading, forecast.reading, deferred=True),
        "boundary": candidate.boundary == forecast.boundary,
        "clear": candidate.path.j[-1] & CLEAR == CLEAR,
        "wh": candidate.path.j[1] <= forecast.path.j[1],
        "seconds": candidate.path.j[3] <= forecast.path.j[3],
        "j": [candidate.path.j[1], candidate.path.j[3], candidate.path.j[-1]],
        "forecast_j": [forecast.path.j[1], forecast.path.j[3], forecast.path.j[-1]],
    }


def candidate_within_forecast(candidate, forecast):
    """Boundary candidate vs forecast: same ticket, plan and finding; resources never above the forecast."""
    return (
        candidate is not None and forecast is not None
        and candidate.key[:4] == forecast.key[:4]
        and candidate.plan_sha256 == forecast.plan_sha256
        and candidate.candidate_id == forecast.candidate_id
        and same_finding(candidate.reading, forecast.reading, deferred=True)
        and candidate.boundary == forecast.boundary
        and candidate.path.j[-1] & CLEAR == CLEAR
        and candidate.path.j[1] <= forecast.path.j[1]
        and candidate.path.j[3] <= forecast.path.j[3]
    )


def _reprove_none(live, reason):
    live._last_reprove_reason = reason
    return _preview_none(live)


def reprove_scoped_dispatch(live, decision, frame, offer, steps, *, custom_mode):
    """Read-only first-dispatch check from a fresh fix on the same SIM generation."""
    captured = getattr(getattr(frame, "mission_first_inputs", None), "visible_proof", None)
    if captured is None or suffix_sha256(steps) != offer.suffix_sha256 or not frame.position_ok:
        return _reprove_none(live, "no_capture_or_suffix_or_position")
    scope = captured.capture.scope
    if (
        scope.capability is not live._visible_capability
        or not scope.verified()
        or scope.frame.frame_id != str(frame.frame_id)
        or not _same_generations(offer.frame_stamp, scope.frame)
        or not _survey_matches(live, scope)
        or frame.t_ms - offer.reading.captured_ms not in range(RETASK_DISPATCH_MAX_AGE_MS + 1)
    ):
        return _reprove_none(live, "scope_or_frame_or_generation_or_survey_or_age")
    observation = _path_observation(captured.capture, frame, px4_mode(custom_mode))
    if observation is None:
        return _reprove_none(live, "path_observation_none")
    if captured.constants.distance_error_m is None or captured.constants.max_ground_speed_mps is None:
        return _reprove_none(live, "package_constants_missing")
    if (
        live._corridor_wind is not None
        and 0 <= live._corridor_wind.age_ms(frame.t_ms) <= 1500
        and dist(live._corridor_wind.ned_mps[:2], (0, 0)) > scope.wind_upper_mps
    ):
        return _reprove_none(live, "wind_above_scope")
    if observation[3] > captured.constants.max_ground_speed_mps:
        return _reprove_none(
            live, f"ground_speed_above_scope:{observation[3]:.2f}>{captured.constants.max_ground_speed_mps:.2f}")
    if observation[0].native_home_ne_amsl != offer.terminal_home_ne_amsl:
        return _reprove_none(live, "native_home_differs_from_offer")
    compiled = live.retask_sweep(decision, frame, installed_steps=steps, limits=dict(offer.limits))
    if compiled is None:
        return _reprove_none(live, "retask_sweep_none")
    sweep, anchors, _, _ = compiled
    path = _bound_path(
        live,
        decision,
        frame,
        sweep,
        observation[1:3],
        captured.constants,
        offer.path.primitive,
        executable=True,
        retask_anchors=anchors,
    )
    if path is None or path.j[-1] & CLEAR != CLEAR:
        return _reprove_none(live, "bound_path_none_or_not_clear")
    # Runtime may veto a stale offer, but must not widen its energy/time bound.
    if path.j[1] > offer.path.j[1] or path.j[3] > offer.path.j[3]:
        return _reprove_none(live, "offer_bound_widened")
    proof = live.builder.build(
        decision, frame, replace(sweep, legs=path.legs), retask_anchors=anchors
    )
    return _replace_proof(proof, basis=live.basis)


def final_home_matches(
    offer,
    *,
    revision,
    suffix_digest,
    landed_state,
    vtol_state,
    position,
    radius_m,
    elevation_error_m,
):
    """Readback template; a landing marker alone cannot establish the final home."""
    return bool(
        revision == offer.key[3] + 1
        and suffix_digest == offer.suffix_sha256
        and landed_state == 1
        and vtol_state == 3
        and position is not None
        and len(position) == 3
        and all(isfinite(x) for x in position)
        and dist(position[:2], offer.terminal_home_ne_amsl[:2]) <= radius_m
        and abs(position[2] - offer.terminal_home_ne_amsl[2]) <= elevation_error_m
    )
