"""Produce host-only recovery previews from the admitted C1 frame and ticket."""

from __future__ import annotations

from dataclasses import asdict, replace
from fractions import Fraction
from math import dist, inf, nextafter

from multidetect.autonomy.serialization import canonical_sha256, strict_json_loads
from multidetect.autonomy.x1_contingency_executor import Decision
from multidetect.autonomy.x1_mission import MC_RETURN_SPEED_MPS
from multidetect.autonomy.x1_mission_first import Clearance, Quality, _terrain
from multidetect.autonomy.x1_motion_proof import LandingPad, SweptLeg
from multidetect.autonomy.x1_sitl_policy import (
    MC_BATTERY_FAULT_PCT, MC_BATTERY_PROFILE_ID, MC_RETURN_57_PROFILES,
)
from multidetect.autonomy.x1_visible_battery import _scalar
from multidetect.autonomy.x1_visible_calibration import BASIS, _digest
from multidetect.autonomy.x1_visible_flight import FlightPreview, preview_flight
from multidetect.autonomy.x1_visible_recovery import (
    AlternateLandingPreview,
    JMask,
    MCImmediateDescentEnvelope,
    MC_LONGPHASE_PROVENANCE,
    MCLongPhaseBinding,
    MCRecoveryEnvelope,
    PathPreview,
    PathReadback,
    PrimitivePreview,
    RecoveryPreview,
    mc_longphase_frame_evidence_sha256,
    preview_clock,
    quantize,
)

from .x1_mc_propulsion import PROFILE_ID as PROPULSION_PROFILE_ID, preview_propulsion_flight
from .x1_mc_stress import (
    MC_CONTINUE_FLOOR_SOURCE,
    PROVENANCE as MC_PHASE_CAPS_PROVENANCE,
    cutoff_preview,
    mc_continue_resources,
)
from .x1_retask import NominalMCProgress
from .x1_native_handoff import AUTO_LAND, AUTO_LOITER, px4_mode

# This collector streams the host's compiled route in PX4 OFFBOARD, not AUTO.MISSION.
_OFFBOARD = (6, 0)
_ACTIONS = frozenset({"continue", "return", "land-now"})


def _survey_matches(live, scope):
    doc = live.builder.package.document["x1_live_evidence"]
    cap = scope.capability
    template = strict_json_loads(scope.template_bytes, name="ASSUMED_SIM template")
    try:
        if live._visible_site_bounds is None:
            return False
        survey = strict_json_loads(live._visible_site_bounds, name="site bounds")
        pad = live.pad
        expected = template["landing_pad"]["value"]
        return (
            doc["dem_sha256"] == live.terrain.source_sha256 == live.builder.terrain.source_sha256
            and canonical_sha256(survey) == cap.site_bounds_sha256
            and survey["base_mission_sha256"] == cap.base_mission_sha256
            and all(
                survey[k] == doc[k]
                for k in ("scope_sha256", "dem_sha256", "obstacle_coverage", "obstacles")
            )
            and doc["dem_error_m"]
            == live.builder.terrain_error_m
            == template["dem_error_m"]["value"]
            and doc["landing_pad"] == expected
            and pad is not None
            and pad.radius_m == expected["radius_m"]
            and pad.elevation_error_m == expected["elevation_error_m"]
            and pad.point == (*live.builder.home_ne, live.builder.home_z)
        )
    except (KeyError, AttributeError, ValueError):
        return False


def _path_observation(capture, frame, mode):
    scope = capture.scope
    readback = capture.path
    if (
        type(readback) is not PathReadback
        or readback.frame != scope.frame
        or not _digest(readback.source_sha256)
        or readback.px4_mode != mode
        or readback.point_ne_amsl != frame.position_ne_amsl
        or readback.revision != frame.revision
        or scope.position is None
        or mode is None
        or scope.position.fix_ne_m != frame.position_ne_amsl[:2]
    ):
        return None
    age = scope.frame.age(
        source_us=readback.source_us, received_us=readback.received_us, timebase=readback.timebase
    )
    if age is None:
        return None
    try:
        pos = scope.position  # Validity and component maxima already checked by PR2a.
        position_age = max(
            scope.frame.hrt_us - pos.source_us, scope.frame.received_us - pos.received_us
        )
        horizontal = (
            _scalar(pos.fix_and_sync_bound_m)
            + _scalar(pos.transform_bound_m)
            + _scalar(pos.reference_bound_m)
            + _scalar(pos.speed_upper_mps) * position_age / 1_000_000
        )
        vertical = _scalar(readback.altitude_error_m)
        speed = _scalar(readback.ground_speed_upper_mps)
        if vertical >= 0 and speed >= 0:
            return readback, horizontal, vertical, speed
    except ValueError:
        pass
    return None


def _native_ready(live, scope, readback, action):
    expected = strict_json_loads(scope.template_bytes, name="ASSUMED_SIM template")[
        "px4_native_parameters"
    ]["value"]
    try:
        actual = dict(readback.native_parameters)
        if (
            action not in readback.verified_native_actions
            or len(actual) != len(readback.native_parameters)
            or any(_scalar(actual[key]) != _scalar(value) for key, value in expected.items())
        ):
            return False
        # HOME_POSITION is not inferred from the mission plan. The adapter must
        # certify equivalence in the survey's datum (including quantization).
        return action != "return" or readback.native_home_ne_amsl == live.pad.point
    except (KeyError, TypeError, ValueError):
        return False


def _native_sweep(live, decision, frame, bound):
    start = frame.position_ne_amsl
    if decision.action == "land-now":
        pad = live.pad
        point = (*start[:2], pad.point[2])
        radius = pad.radius_m - dist(start[:2], pad.point[:2])
        if radius <= 0:
            return None
        inner_pad = LandingPad(point, radius, pad.elevation_error_m)
        return live._sweep(
            decision,
            frame,
            (
                SweptLeg(
                    "landing",
                    start,
                    point,
                    bound.padding_ne_m,
                    bound.padding_alt_m,
                    bound.duration_s,
                    bound.peak_power_w,
                ),
            ),
            bound,
            pad=inner_pad,
        )
    legs = []
    for leg in bound.legs:
        legs.append(
            SweptLeg(
                leg.phase,
                start,
                leg.end,
                leg.padding_ne_m,
                leg.padding_alt_m,
                leg.duration_s,
                leg.peak_power_w,
            )
        )
        start = leg.end
    return live._sweep(decision, frame, legs, bound, pad=live.pad)


def _overbound_leg(leg, ne, z):
    def upper(value, error):
        total = Fraction(value) + error
        rounded = float(total)
        return nextafter(rounded, inf) if rounded < total else rounded

    return replace(
        leg, padding_ne_m=upper(leg.padding_ne_m, ne), padding_alt_m=upper(leg.padding_alt_m, z)
    )


def _mc_return_envelope_bound(readback, envelope, scope):
    model_pin = readback.mc_longphase_model_sha256
    if (envelope.provenance != MC_LONGPHASE_PROVENANCE and envelope.longphase is None
            and readback.mc_longphase_certification_sha256 is None and model_pin is None):
        return True  # Existing collectors retain their existing admission path.
    return (envelope.provenance == MC_LONGPHASE_PROVENANCE
            and type(envelope.longphase) is MCLongPhaseBinding
            and envelope.longphase.position_truth_sha256 == readback.position_truth_sha256
            and _digest(readback.mc_longphase_certification_sha256)
            and envelope.certification_sha256 == readback.mc_longphase_certification_sha256
            and readback.frame == envelope.frame
            and readback.point_ne_amsl == envelope.entry_ne_amsl
            and (model_pin is None and envelope.longphase.model_sha256 is None
                 or _digest(model_pin) and envelope.longphase.model_sha256 == model_pin
                 and scope.wind_upper_mps == envelope.wind_upper_mps == 0
                 and scope.position_truth is not None
                 and scope.position_truth.truth_source_sha256 == readback.position_truth_sha256
                 and envelope.longphase.evidence_sha256 == mc_longphase_frame_evidence_sha256(
                     model_pin, readback, envelope.home_ne_amsl)))


def _bound_path(
    live, decision, frame, sweep, errors, constants, primitive, *,
    terminal=False, executable=False, retask_anchors=None, scope=None, readback=None,
    mc_continue=None,
):
    if sweep is None:
        return None
    horizontal, vertical = errors
    # Position uncertainty affects entry and contact. Expand the full envelope
    # rather than treating the current fix and planned centerline as truth.
    legs = tuple(_overbound_leg(leg, horizontal, vertical) for leg in sweep.legs)
    contact_radius = None
    if live.mc_battery and decision.action == "return":
        # The PR145 RTL descent starts after native home acquisition. The
        # terminal tube covers tracking around HOME_POSITION, not the entry
        # fix. This binding was verified within 1 m on each datum by the port.
        legs = (*legs[:-1], _overbound_leg(sweep.legs[-1], Fraction(1), Fraction(1)))
    elif live.mc_battery and decision.action == "land-now":
        # PR145's tracking radius and PR2a's horizontal fix envelope are
        # radial. Sum them for pad contact; keep the expanded AABB for DEM,
        # fences and obstacles. An AABB corner is not a reachable contact.
        contact_radius = nextafter(float(horizontal + _scalar(sweep.legs[-1].padding_ne_m)), inf)
    sweep = replace(sweep, legs=legs)
    turn_error = nextafter(float(horizontal), inf) if horizontal else 0.0
    proof = live.builder.build(
        decision, frame, sweep, preview_terminal=terminal, preview_turn_error_m=turn_error,
        retask_anchors=retask_anchors, preview_contact_radius_m=contact_radius,
        **({"preview_mc_targets": mc_continue[2]} if mc_continue else {}),
    )
    mf = getattr(proof, "mission_first", None)
    if mf is None or mf.quality is not Quality.VERIFIED or legs[-1].phase != "landing":
        return None
    terrain, invalid = _terrain(mf.environment)
    if invalid:
        return None
    mask = JMask(0)
    for observed, clear, collision in (
        (terrain, JMask.TERRAIN_CLEAR, JMask.TERRAIN_COLLISION),
        (mf.environment.obstacle, JMask.OBSTACLE_CLEAR, JMask.OBSTACLE_COLLISION),
    ):
        if observed is Clearance.CLEAR:
            mask |= clear
        elif observed is Clearance.COLLISION:
            mask |= collision
    if mf.environment.landing_survey_verified:
        mask |= JMask.LANDING_SURVEY
    clear_landing = JMask.TERRAIN_CLEAR | JMask.OBSTACLE_CLEAR | JMask.LANDING_SURVEY
    if (
        executable
        and proof.geofence_clear
        and (mask & clear_landing == clear_landing or decision.action == "continue")
    ):
        # A continue uses the installed slot; its geography may still be a HARD
        # negative. Native actions have no positive authorization on unsafe geometry.
        mask |= JMask.ACTION_EXECUTABLE
    immediate_requires = clear_landing | JMask.ACTION_EXECUTABLE
    if decision.action == "land-now" and mask & immediate_requires == immediate_requires:
        mask |= JMask.IMMEDIATE
    # The only independent lower power bound in C1 outside scoped MC continue is 0 W. Travel time's
    # direct-displacement lower bound stays valid with turns and waiting.
    start, target = legs[0].start[:2], legs[-1].end[:2]
    direct = dist(start, target)
    direct = max(0.0, nextafter(direct, -inf))
    displacement = max(
        Fraction(0), Fraction(direct) - horizontal - _scalar(sweep.landing_pad.radius_m)
    )
    vmax = _scalar(constants.max_ground_speed_mps)
    seconds = sum(Fraction(leg.duration_s) for leg in legs)
    d_hi = seconds * vmax  # Includes transients, turns, waits and touchdown drift.
    required_wh = None if live.mc_battery else live.builder._required_energy(legs, exact=True)
    bounds_sha256 = None
    if live.mc_battery:
        # The legacy 750 W template is not a measured pack-side cap for this fault.
        envelope = readback.mc_recovery if readback is not None else None
        descent = readback.mc_descent if readback is not None else None
        if (decision.action == "return" and type(envelope) is MCRecoveryEnvelope and scope is not None
                and _digest(readback.position_truth_sha256)
                and _mc_return_envelope_bound(readback, envelope, scope)):
            tightened = envelope.bounds(
                frame=scope.frame, entry=frame.position_ne_amsl, home=live.pad.point,
                error=_scalar(constants.distance_error_m), altitude_error=vertical,
                speed=_scalar(readback.ground_speed_upper_mps), wind=scope.wind_upper_mps,
                ground_speed_cap=vmax,
            )
            if tightened is not None:
                d_hi, seconds, required_wh = tightened
                bounds_sha256 = envelope.certification_sha256
        elif (decision.action == "land-now" and type(descent) is MCImmediateDescentEnvelope
              and scope is not None and descent.frame == scope.frame and descent.basis == BASIS
              and descent.entry_ne_amsl == frame.position_ne_amsl and _digest(descent.source_sha256)):
            try:
                peak = _scalar(descent.pack_power_upper_w)
                if (peak > 0 and descent.provenance == MC_PHASE_CAPS_PROVENANCE
                        and descent.max_seconds is not None and 0 < _scalar(descent.max_seconds) <= seconds):
                    # Geometry was checked over the longer template sweep.
                    seconds = _scalar(descent.max_seconds)
                    required_wh = peak * seconds / 3600
                    bounds_sha256 = descent.source_sha256
                elif (peak > 0 and descent.provenance != MC_PHASE_CAPS_PROVENANCE
                      and (descent.max_seconds is None or seconds <= _scalar(descent.max_seconds))):
                    required_wh = peak * seconds / 3600
                    bounds_sha256 = descent.source_sha256
            except ValueError:
                pass
        if (decision.action == "land-now" and scope is not None and scope.position_truth is not None
                and bounds_sha256 is None):
            mask &= ~JMask.IMMEDIATE
    if mc_continue is not None:
        resources, bounds_sha256, _ = mc_continue
        energy, time = resources[:2], resources[2:]
    else:
        time = quantize(displacement / vmax, seconds)
        energy = (None, None) if required_wh is None else quantize(0, required_wh, scale=10, max_units=9999)
    distance = quantize(displacement, d_hi) if decision.action == "return" else None
    if time is None or energy is None or (decision.action == "return" and distance is None):
        return None
    turn_boxes = ()
    index = frame.active_motion_index
    if decision.action == "continue" and not terminal and live.corridor is not None and index <= len(live.corridor.legs):
        turn_boxes = tuple(
            SweptLeg(
                "fw",
                leg.start_amsl,
                leg.start_amsl,
                live.builder._corridor_turn_pad_m() + turn_error,
                max(x.padding_alt_m for x in legs if x.phase == "fw"),
                0,
                0,
            ).box()
            for leg in live.corridor.legs[index - 1 :]
            if leg.vertex_turn_deg > 1e-6
        )
    return PathPreview(
        decision.action, (*energy, *time, int(mask)), legs, turn_boxes, primitive, distance, bounds_sha256
    )


def _mc_installed_progress(nominal, frame, key, plan_digest, *, cadence):
    if (type(nominal) is not NominalMCProgress or nominal.frame_id != frame.frame_id
            or nominal.revision != key[3] or nominal.revision != frame.revision
            or type(nominal.index) is not int or nominal.index not in (0, 1)
            or nominal.index != frame.active_motion_index or nominal.plan_sha256 != plan_digest
            or not _digest(plan_digest) or not _digest(nominal.suffix_sha256)
            or frame.installed_plan_sha256 is not None
            or key[-1] not in ((nominal.suffix_sha256,) if cadence else (plan_digest, nominal.suffix_sha256))):
        return None
    digest = canonical_sha256({"compiled_plan_sha256": plan_digest, "steps": [asdict(s) for s in nominal.steps]})
    return (nominal.index + 1, 2) if digest == nominal.suffix_sha256 else None


def _mc_continue_sweep(live, decision, frame, scope, readback, constants, nominal, bound, errors, speed):
    envelope = readback.mc_recovery
    horizontal, vertical = errors
    vmax = _scalar(constants.max_ground_speed_mps)
    entry, home = frame.position_ne_amsl, live.pad.point
    error = _scalar(constants.distance_error_m)
    if (type(envelope) is not MCRecoveryEnvelope or envelope.provenance != MC_PHASE_CAPS_PROVENANCE
            or not _digest(readback.position_truth_sha256) or scope.wind_upper_mps != 0
            or bound is None or envelope.bounds(frame=scope.frame, entry=entry, home=home,
                error=error, altitude_error=vertical, speed=speed, wind=scope.wind_upper_mps,
                ground_speed_cap=vmax) is None):
        return None
    legs, targets = [], []
    if max(horizontal, error) > _scalar(envelope.entry_error_m):
        return None
    suffix_vmax = vmax
    command_speed = MC_RETURN_SPEED_MPS
    speed_certificate = None
    if scope.capability.profile_id in MC_RETURN_57_PROFILES:
        template = strict_json_loads(scope.template_bytes, name="long return bounds")
        limits = template["mc_continue_speed"]["value"]
        native = template["px4_native_parameters"]["value"]
        if (nominal.index != 0 or scope.frame.fault_generation != 1
                or dict(readback.native_parameters) != native
                or native["MPC_XY_VEL_MAX"] != limits["setpoint_limit_mps"]
                or not 0 <= speed <= limits["entry_speed_upper_mps"]
                or envelope.cruise_min_progress_mps != limits["min_progress_mps"]
                or envelope.capture_seconds != limits["max_capture_s"]):
            return None
        suffix_vmax = _scalar(limits["ground_speed_upper_mps"])
        command_speed = limits["reposition_speed_mps"]
        speed_certificate = {
            "basis": "ASSUMED_SIM", "template_sha256": scope.capability.template_sha256,
            "scope_sha256": scope.capability.scope_sha256, "frame": asdict(scope.frame),
            "installed_suffix_sha256": nominal.suffix_sha256,
            "path_readback_sha256": readback.source_sha256,
            "effective_native_parameters": native,
            "limits": limits, "assumption": template["mc_continue_speed"]["justification"],
        }
    # The pinned lowering contains level MC repositions and a guided home
    # landing. Reuse the current descent budget only if the commanded
    # touchdown-entry altitude, with the same tolerance, cannot exceed it.
    for step in nominal.steps[:-1]:
        command = step.command
        if (command is None or command.kind != "mc_reposition" or command.mode != "MC"
                or command.speed_mps != command_speed or command.target_ned is None):
            return None
        n, e, d = command.target_ned
        targets.append((home[0] + n, home[1] + e, home[2] - d))
    if (len(targets) != 2 - nominal.index or targets[-1][:2] != home[:2]
            or any(t[2] != targets[-1][2] for t in targets) or nominal.steps[-1].primitive != "vtol_land"
            or nominal.steps[-1].command is not None
            or abs(entry[2] - targets[0][2]) + vertical > bound.legs[0].padding_alt_m
            or targets[-1][2] > entry[2]):
        return None
    result = mc_continue_resources(entry, targets, error=error, vmax=suffix_vmax, envelope=envelope)
    if result is None:
        return None
    resources, phases = result
    template_leg, template_land = bound.legs
    for start, end, (capture, cruise) in zip((entry, *targets), targets, phases):
        legs.append(SweptLeg("mc", start, end, template_leg.padding_ne_m + 2,
                             template_leg.padding_alt_m, capture + cruise,
                             max(envelope.capture_power_w, envelope.cruise_power_w)))
    legs.append(SweptLeg("landing", targets[-1], home, template_land.padding_ne_m + 2,
                         template_land.padding_alt_m, envelope.touchdown_seconds, envelope.touchdown_power_w))
    provenance = {
        **MC_CONTINUE_FLOOR_SOURCE, "frame_id": frame.frame_id, "revision": frame.revision,
        "suffix_sha256": nominal.suffix_sha256, "phase_readback_sha256": envelope.certification_sha256,
        "entry_error_m": float(error), "vmax_mps": float(suffix_vmax), "targets": targets,
        "capture_and_cruise_s": phases, "terminal_target": home, "touchdown_s": envelope.touchdown_seconds,
        "phase_caps_w": [envelope.capture_power_w, envelope.cruise_power_w, envelope.touchdown_power_w],
    }
    if speed_certificate is not None:
        provenance["ground_speed_certificate"] = speed_certificate
        provenance["ground_speed_certificate_sha256"] = canonical_sha256(speed_certificate)
    return live._sweep(decision, frame, legs, bound, pad=live.pad), resources, provenance


def ticket_preview(
    live, frame, request, *, custom_mode, lifecycle, route_owner, native_available, plan_digest,
    nominal_mc=None, mc_retask_unavailable=False, goal_only=False,
):
    captured = getattr(getattr(frame, "mission_first_inputs", None), "visible_proof", None)
    if captured is None or live.visible_provider is None:
        return None
    state = request["state"]
    key = (
        request["request_id"],
        request["event_id"],
        state["mission_id"],
        state["revision"],
        request["remaining_plan_sha256"],
    )
    alternates = tuple(
        AlternateLandingPreview(i, ref) for i, ref in enumerate(request["hold_refs"], 1) if i <= 8
    )
    selected = _ACTIONS.intersection(request["actions"])
    if goal_only:
        selected &= {"return"}
    gaps, paths = [], []
    capture, constants = captured.capture, captured.constants
    scope = capture.scope
    same_frame = (
        live.mission_first_enabled
        and constants.basis == BASIS
        and str(frame.frame_id) == scope.frame.frame_id
        and scope.capability is live._visible_capability
        and scope.verified()
        and (frame.mission_id, frame.revision) == key[2:4]
    )
    mode = px4_mode(custom_mode)
    # PR145 streams native MC waypoint reposition in AUTO.LOITER. In this
    # scope it is not a collector-issued contingency hold (owner must be free).
    reposition_mode = mode == _OFFBOARD or (live.mc_battery and mode == AUTO_LOITER)
    control_gates = (
        (same_frame, "control_scope_or_frame_unverified"),
        (route_owner is None, "route_writer_claimed"),
        (request["native_owner"] is None, "native_owner_claimed"),
        (frame.armed_in_air is True, "armed_in_air_unverified"),
        (frame.position_ok is True, "control_position_unverified"),
        (frame.px4_failsafe is False, "failsafe_active_or_unknown"),
        (not frame.native_hold_active, "native_hold_active"),
        ((lifecycle is None and reposition_mode) or (lifecycle == "approach" and mode == AUTO_LAND),
         "mode_or_lifecycle_unverified"),
    )
    control = all(ok for ok, _ in control_gates)
    gaps.extend(("f", reason) for ok, reason in control_gates if not ok)
    # Additional advertised motion/hold candidates cannot be assumed exempt.
    # The runtime auditor must cover the whole offered menu, not just paths PR2b emits.
    menu = frozenset(request["actions"]) | {f"loiter:{ref}" for ref in request["hold_refs"]}
    clock = preview_clock(
        scope.frame,
        capture.clock,
        menu,
        continuous=captured.clock_continuous,
        control_current=control,
    )
    if not goal_only:
        live._ticket_clock = (request["request_id"], menu, control)  # executor audit binding
    installed_sha = None
    path_gates = (
        (control, "control_gate_unverified"),
        (frame.position_ne_amsl is not None, "collector_position_missing"),
        (constants.distance_error_m is not None, "distance_error_unverified"),
        (_survey_matches(live, scope), "site_survey_unverified"),
    )
    gaps.extend(("paths", reason) for ok, reason in path_gates if not ok)
    if not all(ok for ok, _ in path_gates):
        return RecoveryPreview(key, None, clock, (), tuple(gaps), alternates)
    observation = _path_observation(capture, frame, mode)
    if observation is None:
        gaps.append(("paths", "missing_same_frame_path_readback"))
        return RecoveryPreview(key, None, clock, (), tuple(gaps), alternates)
    readback, horizontal, vertical, speed = observation
    live_wind = live._corridor_wind
    if (
        live_wind is not None
        and 0 <= live_wind.age_ms(frame.t_ms) <= 1500
        and dist(live_wind.ned_mps[:2], (0, 0)) > scope.wind_upper_mps
    ):
        return RecoveryPreview(
            key, None, clock, (), (("paths", "current_wind_conflicts_with_scope"),), alternates
        )
    index, start = frame.active_motion_index, frame.position_ne_amsl
    terminal = lifecycle == "approach" and frame.vtol_state == "mc"
    mc_battery = live.mc_battery
    last_corridor_slot = len(live.corridor.legs) + 2 if not mc_battery else None
    mc_slot = (type(index) is int and frame.vtol_state == "mc"
               and (index in (0, 1) if mc_battery else index == last_corridor_slot))
    steps = live.corridor.steps if not mc_battery else ()
    start_index = None
    if terminal and not mc_battery:
        start_index = len(steps) - 1
    elif not mc_battery and type(index) is int and 1 <= index <= last_corridor_slot:
        start_index = index + 1
    suffix = steps[start_index:] if start_index is not None and _digest(plan_digest) else ()
    if suffix and frame.installed_plan_sha256 is None and readback.suffix_envelope_verified is True:
        computed = canonical_sha256(
            {"compiled_plan_sha256": plan_digest, "steps": [asdict(step) for step in suffix]}
        )
        if (
            readback.installed_suffix_sha256 == computed
            and readback.confirmed_step_id == suffix[0].source_step_id
            and readback.confirmed_step_index == start_index
            and readback.confirmed_terminal_step_id == suffix[-1].source_step_id
            and readback.confirmed_terminal_primitive == suffix[-1].primitive
            and (key[-1] == computed if request.get("trigger") == "cadence"
                 else key[-1] in (plan_digest, computed))
        ):
            installed_sha = computed
    compact = (_mc_installed_progress(nominal_mc, frame, key, plan_digest,
                                    cadence=request.get("trigger") == "cadence")
               if (mc_battery and mc_slot and lifecycle is None and mode == AUTO_LOITER
                   and scope.capability.profile_id in MC_BATTERY_FAULT_PCT
                   and scope.capability.profile_id != MC_BATTERY_PROFILE_ID) else None)
    if compact is not None:
        installed_sha = nominal_mc.suffix_sha256
    continue_provenance = None
    native_rtl = live.native_returns.get(index if mc_battery else last_corridor_slot)
    landing_ceiling = (-inf if native_rtl is None else
                       native_rtl.entry[-1] if mc_battery else native_rtl.legs[-2].end[2])
    use_frame = replace(frame, event_id=key[1])
    for action in ("continue", "return", "land-now"):
        if action not in selected:
            continue
        decision = Decision(
            action, key[0], key[1], key[2], key[3], canonical_sha256([key, action, 0]), {}
        )
        sweep = None
        primitive = None
        executable = False
        mc_continue = None
        if action == "continue" and compact is not None:
            result = _mc_continue_sweep(live, decision, use_frame, scope, readback, constants, nominal_mc,
                                        native_rtl, (horizontal, vertical), speed)
            if result is not None:
                sweep, resources, continue_provenance = result
                mc_continue = resources, canonical_sha256(continue_provenance), tuple(continue_provenance["targets"])
                executable = True
                primitive = PrimitivePreview("none; execute installed MC suffix", "AUTO.LOITER",
                                             live.pad.point, ("active dispatch", "guided landing"))
        elif action == "continue" and installed_sha is not None:
            executable = True
            if terminal:
                bound = live.native_landings.get(len(live.corridor.legs) + 2)
                pad = live.pad
                # Already in AUTO.LAND: the installed final primitive is passive;
                # it is not permission to submit another command.
                if (
                    bound
                    and speed <= bound.max_entry_speed_mps
                    and _native_ready(live, scope, readback, "land-now")
                    and pad.point[2] < start[2] - vertical
                    and start[2] + vertical <= landing_ceiling
                ):
                    sweep = live._sweep(
                        decision,
                        use_frame,
                        (
                            SweptLeg(
                                "landing",
                                start,
                                pad.point,
                                bound.padding_ne_m,
                                bound.padding_alt_m,
                                bound.duration_s,
                                bound.peak_power_w,
                            ),
                        ),
                        bound,
                        pad=pad,
                    )
            elif speed <= _scalar(constants.max_ground_speed_mps) and (
                (
                    mc_slot
                    and native_rtl is not None
                    and speed <= native_rtl.max_entry_speed_mps
                    and start[2] + vertical <= landing_ceiling
                )
                or (not mc_slot and live._entered(("continue", index), start))
            ):
                sweep = live._corridor_continue_sweep(
                    decision,
                    use_frame,
                    index,
                    start,
                    preview_mc=mc_slot,
                    preview_entry_error_m=float(horizontal),
                )
            primitive = PrimitivePreview(
                "none; execute installed suffix",
                "AUTO.LAND",
                live.pad.point,
                (
                    "installed digest/revision",
                    "active step and terminal step",
                    "landed state",
                    "pose in survey disk",
                ),
            )
        elif (
            mc_slot
            and reposition_mode
            and native_available is True
            and frame.installed_plan_sha256 is None
            and action in {"return", "land-now"}
            and _native_ready(live, scope, readback, action)
        ):
            bound = (live.native_returns if action == "return" else live.native_landings).get(index)
            if bound is not None and speed <= bound.max_entry_speed_mps:
                if action == "return":
                    # Require the complete uncertain entry to be inside the pinned box.
                    entry = bound.entry
                    in_entry = all(
                        lo <= _scalar(x) - err and _scalar(x) + err <= hi
                        for lo, hi, x, err in zip(
                            entry[::2],
                            entry[1::2],
                            start,
                            (horizontal, horizontal, vertical),
                            strict=True,
                        )
                    )
                    if in_entry and start[2] + vertical <= landing_ceiling:
                        sweep = _native_sweep(live, decision, use_frame, bound)
                    executable = (mc_battery or live._corridor_rtl_available()) and live._entered(
                        (action, index), start
                    )
                    primitive = PrimitivePreview(
                        "MAV_CMD_NAV_RETURN_TO_LAUNCH",
                        "AUTO.RTL",
                        live.pad.point,
                        (
                            "HOME_POSITION",
                            "effective native parameters",
                            "fresh peer ACK",
                            "AUTO.RTL",
                            "landed state",
                            "pose in home disk",
                        ),
                    )
                elif (
                    live.pad.point[2] < start[2] - vertical
                    and start[2] + vertical <= landing_ceiling
                    and (not mc_battery or _digest(readback.position_truth_sha256))
                ):
                    sweep = _native_sweep(live, decision, use_frame, bound)
                    executable = (
                        live._entered((action, index), start)
                        and "vtol" in live.builder.profile.landing.methods
                    )
                    primitive = PrimitivePreview(
                        "MAV_CMD_DO_SET_MODE(AUTO.LAND)",
                        "AUTO.LAND",
                        (*start[:2], live.pad.point[2]),
                        (
                            "effective native parameters",
                            "fresh peer ACK",
                            "AUTO.LAND",
                            "landed state",
                            "pose in entry disk",
                        ),
                    )
        proof = (
            _bound_path(
                live,
                decision,
                use_frame,
                sweep,
                (horizontal, vertical),
                constants,
                primitive,
                terminal=terminal,
                executable=executable,
                scope=scope,
                readback=readback,
                mc_continue=mc_continue,
            )
            if sweep is not None
            else None
        )
        if proof is not None:
            paths.append(proof)
            if mc_battery and action == "return" and proof.bounds_sha256 is None:
                if not _digest(readback.position_truth_sha256):
                    gaps.append((action, "mc_position_truth_missing"))
                elif readback.mc_recovery is None:
                    gaps.append((action, "mc_phase_envelope_missing"))
                else:
                    gaps.append((action, "mc_phase_envelope_does_not_cover_entry"))
            if action == "return" and not (proof.j[-1] & JMask.ACTION_EXECUTABLE):
                gaps.append((action, "native_dispatch_gate_or_clearance_unproven"))
            if action == "land-now" and not (proof.j[-1] & JMask.IMMEDIATE):
                gaps.append((action, "immediate_contact_or_clearance_unproven"))
            if mc_battery and action == "land-now" and proof.bounds_sha256 is None:
                gaps.append((action, "mc_descent_power_missing" if readback.mc_descent is None
                             else "mc_descent_power_does_not_cover_entry"))
        elif mc_battery and action == "land-now" and not _digest(readback.position_truth_sha256):
            gaps.append((action, "mc_contact_position_truth_unproven"))
        else:
            gaps.append((action, "phase_entry_installation_or_native_envelope_unproven"))
    native_route_sha = None
    if (compact is None and mc_battery and mc_slot and paths and frame.installed_plan_sha256 is None
            and key[-1] == plan_digest and _digest(plan_digest)):
        native_route_sha = canonical_sha256({"compiled_plan_sha256": plan_digest,
            "steps": [asdict(step) for step in live._mc_visible_steps[index + 1:]],
        })
    flags = 0
    if compact is not None:
        if nominal_mc.waypoint_completed is True:
            flags |= 4
        # No scoped retask compiler/installer is present for this sealed MC runner.
        if mc_retask_unavailable:
            flags |= 16
        # The native adapter dispatches only home RTL and local AUTO.LAND. A
        # local landing cannot be executable outside the surveyed home disk.
        executable_paths = {path.action for path in paths if path.j[-1] & JMask.ACTION_EXECUTABLE}
        # The near-entry scope can use the already checked sample-age expansion
        # for the same-frame pad exclusion. Keep the full fixed distance error
        # for resource estimates and all legacy candidate-set attestations.
        pad_position_error = (horizontal if scope.capability.profile_id in MC_RETURN_57_PROFILES
                              and _digest(readback.position_truth_sha256)
                              else max(horizontal, _scalar(constants.distance_error_m)))
        outside_pad = dist(start[:2], live.pad.point[:2]) > live.pad.radius_m + pad_position_error
        if (not request["hold_refs"] and "return" in executable_paths
                and (outside_pad or "land-now" in executable_paths)):
            flags |= 32
    if not any(path.action == "continue" for path in paths):
        continue_provenance = None
    result = RecoveryPreview(key, installed_sha, clock, tuple(paths), tuple(gaps), alternates,
                             native_route_sha256=native_route_sha, compact_progress=compact,
                             verified_flags=flags, continue_provenance=continue_provenance)
    if live._visible_dynamics_sha256 is None:
        if mc_battery:
            flight = (cutoff_preview(capture, captured.battery_proof, mode=frame.vtol_state)
                      if not terminal and captured.clock_continuous
                      else FlightPreview("noncurrent_control_or_clock"))
            return replace(result, flight=flight)
        return result
    if terminal or not captured.clock_continuous:
        return replace(result, flight=FlightPreview("noncurrent_control_or_clock"))
    fields = result.recovery()
    flight_producer = (preview_propulsion_flight if scope.capability.profile_id == PROPULSION_PROFILE_ID
                       else preview_flight)
    flight = flight_producer(
        scope.frame,
        capture.flight,
        registered_dynamics=live._visible_dynamics_sha256,
        installed_suffix=installed_sha or native_route_sha,
        mode=frame.vtol_state,
        battery=captured.battery_proof.battery,
        n=fields.get("n"),
        l_rows=fields.get("l", []),
    )
    return replace(result, flight=flight)
