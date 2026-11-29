"""Step 3: evaluate mission-first sidecars from the exact X1 sweep, without dispatch."""

import math
from dataclasses import asdict, fields, replace

import pytest

from multidetect.autonomy.x1_contingency_executor import MotionProof, RuntimeFrame
from multidetect.autonomy.x1_mission_first import (
    Action, Battery, Bounds, Clearance, Code, DelayWindow, Emergency, Evidence,
    HardClock, ImmediateLanding, Level, Policy, Quality, Reachability, Reason, evaluate,
)
from multidetect.autonomy.x1_motion_proof import (
    MissionFirstFrame, MotionInputs, SweepEvidence, X1MotionProofBuilder,
)
from multidetect.autonomy.x1_plan import _segment_distance
from test_x1_live_corridor import LOCAL, _live
from test_x1_mission import _raise_vertex
from test_x1_motion_proof import _frame as _mc_frame, _leg, _sweep as _mc_sweep, admitted  # noqa: F401
from test_x1_motion_proof_corridor import (
    CANDIDATE_PLACES, _candidate_lowering, _decision, _frame, _midpoint, _sweep,
    _vertex_window_points, profile, terrain,  # noqa: F401
)


def _clock(remaining):
    return HardClock(Bounds(1000, 1000), Bounds(1000 + remaining, 1000 + remaining))


INPUTS = MotionInputs(battery=Battery(60, 0, 65), hard_clock=_clock(250))
CERTIFICATE = SweepEvidence(demand_wh=Bounds(10, 20), duration_s=Bounds(130, 140))
GAP_POLICY = Policy(frozenset({
    Code.ENERGY_UNKNOWN, Code.TIME_UNKNOWN, Code.TERRAIN_UNKNOWN, Code.OBSTACLE_UNKNOWN,
    Code.LANDING_SURVEY_UNKNOWN, Code.SOFT_AGL,
}))
CRASH = Emergency(
    sustainable_flight_s=Bounds(20, 25), uncontrolled_contact_proven=True,
    delay=DelayWindow(8, 20, covers_all_delays=True), immediate=ImmediateLanding(True, True),
)


def _mission_frame(frame, inputs=INPUTS):
    return MissionFirstFrame(
        **{field.name: getattr(frame, field.name) for field in fields(RuntimeFrame)},
        mission_first_inputs=inputs,
    )


def _evidence(proof, decision, frame):
    assert isinstance(proof, MotionProof)
    assert (proof.frame_id, proof.decision_digest) == (frame.frame_id, decision.digest)
    sidecar = proof.mission_first
    assert isinstance(sidecar, Evidence)
    assert sidecar.proof_bound is True
    assert sidecar.action is Action.CONTINUE and sidecar.installed_continue is True
    assert sidecar.control_verified is sidecar.authorized is sidecar.action_valid is False
    return sidecar


def _evaluate(sidecar, policy=GAP_POLICY):
    # Step 4 interlocks are not supplied by the builder; exercise only the predicate.
    return evaluate(policy, replace(sidecar, control_verified=True, authorized=True, action_valid=True))


def _mc_case(admitted, *, inputs=INPUTS, certificate=CERTIFICATE):
    package, _, builder = admitted
    decision = _decision(package)
    frame = _mission_frame(_mc_frame(package), inputs)
    return builder, decision, frame, _mc_sweep(decision, frame, mission_first=certificate)


@pytest.mark.parametrize(("inputs", "certificate", "hard"), [
    pytest.param(replace(INPUTS, battery=Battery(8, 0, 65)), CERTIFICATE,
                 Code.ENERGY_UNREACHABLE, id="energy"),
    pytest.param(replace(INPUTS, hard_clock=_clock(120)), CERTIFICATE,
                 Code.TIME_UNREACHABLE, id="time"),
    pytest.param(INPUTS, replace(CERTIFICATE, emergency=CRASH),
                 Code.IMMEDIATE_LANDING_REQUIRED, id="inevitable-crash-if-delayed"),
    pytest.param(INPUTS, replace(CERTIFICATE, obstacle_collision_proven=True),
                 Code.OBSTACLE_COLLISION, id="obstacle-collision-certificate"),
])
def test_same_ticket_hard_reasons(admitted, inputs, certificate, hard):
    builder, decision, frame, sweep = _mc_case(admitted, inputs=inputs, certificate=certificate)
    proof = builder.build(decision, frame, sweep)
    sidecar = _evidence(proof, decision, frame)
    assert sidecar.resources.demand_wh == certificate.demand_wh
    assert sidecar.resources.duration_s == certificate.duration_s
    assert sidecar.resources.battery == inputs.battery
    assert sidecar.resources.hard_clock == inputs.hard_clock
    result = _evaluate(sidecar)
    assert not result.passes
    assert {r.code for r in result.reasons if r.level is Level.HARD} == {hard}
    if hard is Code.IMMEDIATE_LANDING_REQUIRED:
        # The same route and contact forecast, without coverage of all delays, do not prove inevitability.
        partial = replace(certificate.emergency, delay=replace(CRASH.delay, covers_all_delays=False))
        partial_sweep = replace(sweep, mission_first=replace(certificate, emergency=partial))
        assert _evaluate(_evidence(builder.build(decision, frame, partial_sweep), decision, frame)).passes


def test_same_ticket_hard_terrain_requires_full_footprint(admitted, profile):
    original_builder, decision, frame, sweep = _mc_case(admitted)
    package, steps, _ = admitted
    terrain = original_builder.terrain
    # The middle leg's entire padded footprint is over a plateau at 190 m;
    # the approach and exit boxes include low ground and the home pad stays flat.
    start, end = (290, 0, 180), (210, 0, 180)
    sweep = replace(sweep, legs=(
        _leg("mc", frame.position_ne_amsl, start, 30), _leg("mc", start, end, 30),
        _leg("mc", end, sweep.legs[-1].start, 30), sweep.legs[-1],
    ))
    raised = _raise_vertex(terrain, 200, 0, 190)
    plateau = terrain
    for n in (200, 300):
        for e in (-100, 0, 100):
            plateau = _raise_vertex(plateau, n, e, 190)

    for dem, expected, reason in (
        (raised, Clearance.UNKNOWN, Reason(Level.RELAX, Code.TERRAIN_UNKNOWN)),
        (plateau, Clearance.COLLISION, Reason(Level.HARD, Code.TERRAIN_COLLISION)),
    ):
        builder = X1MotionProofBuilder(package, profile, dem, steps, mission_radius_m=1250,
                                       terrain_error_m=1, obstacle_clearance=lambda _: 25)
        sidecar = _evidence(builder.build(decision, frame, sweep), decision, frame)
        assert sidecar.environment.terrain_complete is True
        assert sidecar.environment.landing_survey_verified is True
        result = _evaluate(sidecar)
        assert result.terrain is expected
        assert result.reasons == (reason,)
        assert result.passes is (expected is Clearance.UNKNOWN)


def test_reachable_suffix_relaxes_both_reserves_and_audits_only_plan_lateness(admitted):
    inputs = replace(INPUTS, battery=Battery(22, 0, 65), hard_clock=_clock(150),
                     plan_remaining_s=Bounds(100, 100))
    builder, decision, frame, sweep = _mc_case(admitted, inputs=inputs)
    result = _evaluate(_evidence(builder.build(decision, frame, sweep), decision, frame), Policy())
    assert result.passes and result.resources_reachable
    assert result.energy_reserve_slack_wh < 0 and result.time_reserve_slack_s < 0
    assert set(result.reasons) == {
        Reason(Level.RELAX, Code.ENERGY_RESERVE), Reason(Level.RELAX, Code.TIME_RESERVE),
        Reason(Level.AUDIT, Code.PLAN_LATE),
    }


def test_overlapping_certified_intervals_are_policy_gaps_not_hard_limits(admitted):
    inputs = replace(INPUTS, battery=Battery(18, 3, 65), hard_clock=_clock(135))
    builder, decision, frame, sweep = _mc_case(admitted, inputs=inputs)
    sidecar = _evidence(builder.build(decision, frame, sweep), decision, frame)
    _assert_unknown(sidecar, Code.ENERGY_UNKNOWN, Code.TIME_UNKNOWN)
    result = _evaluate(sidecar)
    assert result.energy is result.time is Reachability.UNKNOWN


@pytest.mark.parametrize("enough", [True, False], ids=["reachable", "unknown-not-hard"])
def test_complete_suffix_fallback_has_zero_lower_and_certified_upper(admitted, enough):
    inputs = INPUTS if enough else replace(INPUTS, battery=Battery(1, 0, 65), hard_clock=_clock(1))
    builder, decision, frame, sweep = _mc_case(admitted, inputs=inputs, certificate=None)
    legacy_frame = _mc_frame(admitted[0])
    legacy = builder.build(decision, legacy_frame, sweep)
    proof = builder.build(decision, frame, sweep)
    assert asdict(proof) == asdict(legacy)
    assert not getattr(builder.build(decision, _mission_frame(legacy_frame, None), sweep), "mission_first", None)
    assert legacy.landing_site_clear and legacy.geofence_clear
    sidecar = _evidence(proof, decision, frame)
    assert sidecar.resources.demand_wh.lower == sidecar.resources.duration_s.lower == 0.0
    assert sidecar.resources.demand_wh.upper == pytest.approx(legacy.required_energy_wh)
    assert sidecar.resources.duration_s.upper == sum(leg.duration_s for leg in sweep.legs) == 140
    unchecked = evaluate(GAP_POLICY, sidecar)
    assert set(unchecked.reasons) == {
        Reason(Level.KEEP, Code.CONTROL_INTERLOCK), Reason(Level.KEEP, Code.AUTHORIZATION),
        Reason(Level.KEEP, Code.ACTION_INTERLOCK),
    }
    result = _evaluate(sidecar)
    assert result.terrain is result.obstacle is Clearance.CLEAR
    if enough:
        assert result.resources_reachable and result.passes
    else:
        # Its upper exceeds the budget, but zero cannot prove a positive demand.
        assert result.energy is result.time is Reachability.UNKNOWN
        _assert_unknown(sidecar, Code.ENERGY_UNKNOWN, Code.TIME_UNKNOWN)


def test_revalidation_only_hold_has_no_touchdown_resource_bounds(admitted):
    package, _, builder = admitted
    frame = _mission_frame(_mc_frame(package))
    decision = replace(_decision(package), action="loiter", params={"hold_ref": "here"})
    point = frame.position_ne_amsl
    sweep = _mc_sweep(decision, frame, (_leg("mc", point, point, 5),), hold_revalidation_enforced=True)
    proof = builder.build(decision, frame, sweep)
    assert proof.geofence_clear and proof.required_time_s == 5 and proof.required_energy_wh > 0
    sidecar = proof.mission_first
    assert sidecar.proof_bound and sidecar.action is Action.HOLD
    assert sidecar.resources.demand_wh == sidecar.resources.duration_s == Bounds(None, None)
    result = _evaluate(sidecar)
    assert result.energy is result.time is Reachability.UNKNOWN
    assert {Reason(Level.KEEP, Code.ENERGY_UNKNOWN), Reason(Level.KEEP, Code.TIME_UNKNOWN)} <= set(result.reasons)


def _assert_unknown(sidecar, *codes):
    for policy, level in ((Policy(), Level.KEEP), (GAP_POLICY, Level.RELAX)):
        result = _evaluate(sidecar, policy)
        assert set(result.reasons) == {Reason(level, code) for code in codes}
        assert result.passes is (level is Level.RELAX)


@pytest.mark.parametrize("case", ["missing-dem", "missing-obstacles", "obstacle-overlap", "unsurveyed-pad"])
def test_missing_or_overlapping_environment_is_unknown(admitted, profile, case):
    original_builder, decision, frame, sweep = _mc_case(admitted)
    package, steps, _ = admitted
    terrain, obstacle = original_builder.terrain, original_builder.obstacle_clearance
    if case == "missing-dem":
        # Keep home and the pad surveyed but truncate northward DEM coverage before the entry fix.
        rows = 1 + int((300 - terrain.north_origin_m) / terrain.north_spacing_m)
        terrain = replace(terrain, elevations_m=terrain.elevations_m[:rows])
        codes = (Code.TERRAIN_UNKNOWN,)
    elif case == "unsurveyed-pad":
        sweep = replace(sweep, landing_pad=None)
        codes = (Code.TERRAIN_UNKNOWN, Code.LANDING_SURVEY_UNKNOWN)
    else:
        obstacle = None if case == "missing-obstacles" else lambda _: -1
        codes = (Code.OBSTACLE_UNKNOWN,)
    builder = X1MotionProofBuilder(package, profile, terrain, steps, mission_radius_m=1250,
                                   terrain_error_m=1, obstacle_clearance=obstacle)
    sidecar = _evidence(builder.build(decision, frame, sweep), decision, frame)
    _assert_unknown(sidecar, *codes)
    result = _evaluate(sidecar)
    if Code.TERRAIN_UNKNOWN in codes:
        assert result.terrain is Clearance.UNKNOWN
    else:
        assert result.obstacle is Clearance.UNKNOWN


@pytest.mark.parametrize("certificate", [
    pytest.param(replace(CERTIFICATE, demand_wh=Bounds(30, 20)), id="reversed-energy-bounds"),
    pytest.param(replace(CERTIFICATE, duration_s=Bounds(130, math.nan)), id="nonfinite-duration"),
    pytest.param(replace(CERTIFICATE, obstacle_collision_proven=1), id="nonboolean-collision"),
    pytest.param(replace(CERTIFICATE, emergency=replace(CRASH, sustainable_flight_s=Bounds(25, 20))),
                 id="corrupt-crash-certificate"),
])
def test_corrupt_typed_certificate_is_keep_not_a_relaxable_gap(admitted, certificate):
    builder, decision, frame, sweep = _mc_case(admitted, certificate=certificate)
    result = _evaluate(_evidence(builder.build(decision, frame, sweep), decision, frame))
    assert not result.passes
    assert Reason(Level.KEEP, Code.INVALID_EVIDENCE) in result.reasons
    assert not any(r.level in {Level.HARD, Level.RELAX} for r in result.reasons)


def test_missing_frame_inputs_relax_but_invalid_battery_does_not(admitted):
    builder, decision, frame, sweep = _mc_case(admitted, inputs=MotionInputs())
    assert frame.remaining_energy_wh and frame.remaining_time_s  # Legacy counters are not certificates.
    _assert_unknown(_evidence(builder.build(decision, frame, sweep), decision, frame),
                    Code.ENERGY_UNKNOWN, Code.TIME_UNKNOWN)
    invalid = replace(INPUTS, battery=replace(INPUTS.battery, quality=Quality.INVALID))
    frame = replace(frame, mission_first_inputs=invalid)
    result = _evaluate(_evidence(builder.build(decision, frame, sweep), decision, frame))
    assert not result.passes
    assert result.reasons == (Reason(Level.KEEP, Code.INVALID_EVIDENCE),)


@pytest.mark.parametrize("fault", ["frame-id", "digest", "no-landing"])
def test_unbound_sweep_does_not_leak_mission_first_evidence(admitted, fault):
    builder, decision, frame, sweep = _mc_case(admitted)
    if fault == "frame-id":
        sweep = replace(sweep, frame_id=sweep.frame_id + 1)
    elif fault == "digest":
        sweep = replace(sweep, decision_digest="e" * 64)
    else:
        sweep = replace(sweep, legs=sweep.legs[:-1])
    proof = builder.build(decision, frame, sweep)
    assert proof.mission_first is None
    assert proof.geofence_clear is False and proof.required_time_s is None


@pytest.fixture
def corridor_tick(terrain, profile):
    def tick(path, point, index, *, omit_anchor=False):
        if path == "builder":
            package, lowering = _candidate_lowering(terrain, profile)
            builder = X1MotionProofBuilder(package, profile, terrain, lowering.steps, mission_radius_m=4000,
                                           terrain_error_m=1, obstacle_clearance=lambda _: 25, corridor=lowering)
        else:
            live, lowering, package = _live(terrain, profile, places=CANDIDATE_PLACES)
        ne = point(lowering)
        position = (*ne, lowering.cruise_msl)
        decision = _decision(package)
        frame = _frame(package, position, index)
        if path == "live":
            admitted_position = live.check_entry(index, position, LOCAL, corridor_wind=None)
            frame = replace(frame, position_ne_amsl=admitted_position)
            proof = live.build_proof(decision, _mission_frame(frame))
            legacy = live.build_proof(decision, frame)
        else:
            sweep = _sweep(lowering, terrain, decision, frame, ne, index)
            # Survey the corners of the square tracking footprint, not just its side midpoints.
            sweep = replace(sweep, landing_pad=replace(sweep.landing_pad, radius_m=12))
            legacy = builder.build(decision, frame, sweep)
            if omit_anchor:
                # Keep motion continuous and all timings identical; only erase the current command boundary.
                anchor = next(i for i, leg in enumerate(sweep.legs) if leg.phase == "fw" and leg.command_end)
                legs = (*sweep.legs[:anchor], replace(sweep.legs[anchor], command_end=False), *sweep.legs[anchor + 1:])
                sweep = replace(sweep, legs=legs, mission_first=CERTIFICATE)
            proof = builder.build(decision, _mission_frame(frame), sweep)
        return proof, legacy, frame, decision, lowering

    return tick


@pytest.mark.parametrize("path", ["builder", "live"])
@pytest.mark.parametrize(("window", "index"), [(0, 2), (1, 2), (2, 3)],
                         ids=["previous-238", "past-238", "previous-258"])
def test_vertex_pad_keeps_a_bound_complete_suffix(corridor_tick, path, window, index):
    proof, legacy, frame, decision, lowering = corridor_tick(
        path, lambda route: _vertex_window_points(route)[window], index,
    )
    leg = lowering.legs[index - 1]
    assert _segment_distance(leg.start_ne, leg.end_ne, frame.position_ne_amsl[:2]) > leg.tube_half_width_m
    assert proof.geofence_clear and proof.landing_site_clear
    assert asdict(proof) == asdict(legacy)
    sidecar = _evidence(proof, decision, frame)
    assert sidecar.resources.demand_wh.lower == sidecar.resources.duration_s.lower == 0.0
    assert sidecar.resources.demand_wh.upper == pytest.approx(legacy.required_energy_wh)
    assert sidecar.resources.duration_s.upper == pytest.approx(legacy.required_time_s)


@pytest.mark.parametrize("path", ["builder", "live"])
def test_current_stage_cannot_skip_to_a_later_leg(corridor_tick, path):
    def point(route):
        return _midpoint(route.legs[-1])

    # The very same position works at the correct index, but not at the earlier stage.
    proof, _, frame, decision, _ = corridor_tick(path, point, 3)
    _evidence(proof, decision, frame)
    proof, _, _, _, _ = corridor_tick(path, point, 1)
    assert proof.mission_first is None
    assert proof.geofence_clear is False and proof.required_time_s is None


def test_builder_rejects_skipped_command_anchor_from_inside_vertex_pad(corridor_tick):
    proof, legacy, _, _, _ = corridor_tick(
        "builder", lambda route: _vertex_window_points(route)[0], 2, omit_anchor=True,
    )
    assert legacy.geofence_clear and legacy.landing_site_clear
    assert proof.mission_first is None
    assert proof.geofence_clear is False and proof.required_time_s is None


def test_missing_landing_survey_does_not_erase_bound_continue_geometry(terrain, profile):
    live, lowering, package = _live(terrain, profile, places=CANDIDATE_PLACES)
    live.pad = None
    position = (*_midpoint(lowering.legs[-1]), lowering.cruise_msl)
    index = len(lowering.legs)
    decision = _decision(package)
    frame = _frame(package, live.check_entry(index, position, LOCAL), index)
    proof = live.build_proof(decision, _mission_frame(frame))
    legacy = live.build_proof(decision, frame)
    assert asdict(proof) == asdict(legacy)
    assert legacy.required_energy_wh is None
    sidecar = _evidence(proof, decision, frame)
    assert sidecar.environment.landing_survey_verified is False
    assert sidecar.environment.terrain_slices[-1].authorized_terminal_contact is False
    assert Reason(Level.RELAX, Code.LANDING_SURVEY_UNKNOWN) in _evaluate(sidecar).reasons


@pytest.mark.parametrize(("case", "quality"), [
    ("missing", Quality.MISSING), ("stale-host", Quality.INVALID),
    ("stale-wire", Quality.INVALID), ("wrong-peer", Quality.INVALID),
    ("counter-rollback", Quality.INVALID), ("good", Quality.VERIFIED),
    ("provider-conflict", Quality.INVALID),
])
def test_runner_preserves_same_snapshot_battery_provenance(terrain, profile, case, quality):
    from multidetect.autonomy.x1_mission_first import _battery_bounds
    from multidetect.sim_teacher.streams import MavlinkState
    from multidetect.sim_teacher.x1_scenario import CollectorScenario

    live, _, _ = _live(terrain, profile, places=CANDIDATE_PLACES)
    scenario = CollectorScenario((), clearance=None, terrain=terrain, motion_evidence=live)
    scenario.target_peer = (1, 1)
    now, boot = 2_000_000_000, 10_000
    peer = {"_source_system": scenario.target_peer[0], "_source_component": scenario.target_peer[1]}
    battery = {**peer, "battery_remaining": 80, "id": 0, "fault_bitmask": 0, "charge_state": 1,
               "energy_consumed": -1, "current_consumed": 0}
    state = MavlinkState(messages={"LOCAL_POSITION_NED": {**peer, "time_boot_ms": boot}},
                         received_monotonic_ns={"LOCAL_POSITION_NED": now}, vehicle_time_boot_ms=boot)
    if case != "missing":
        state.messages["BATTERY_STATUS"] = battery
        state.received_monotonic_ns["BATTERY_STATUS"] = now - (501_000_000 if case == "stale-host" else 0)
        state.received_vehicle_ms["BATTERY_STATUS"] = boot - (501 if case == "stale-wire" else 0)
    if case == "wrong-peer":
        battery["_source_system"] += 1
    if case == "counter-rollback":
        live.consumption_high_water["hJ"] = 1.0
        battery["energy_consumed"] = 0
    if case == "provider-conflict":
        battery["energy_consumed"] = round(live.budget["battery_capacity_wh"] * 36)
    _, legacy_energy, _, inputs = scenario._motion_data(None, boot, state, now_ns=now, include_mission_first=True)
    available, observed = _battery_bounds(inputs.battery)
    assert observed is quality
    assert inputs.hard_clock is None and inputs.plan_remaining_s is not None
    if quality is Quality.VERIFIED:
        assert 0 < available.lower <= available.upper <= live.budget["battery_capacity_wh"]
        assert legacy_energy is not None
    else:
        assert available is None


def test_runner_clock_rollback_is_invalid_not_a_hard_deadline(terrain, profile):
    from multidetect.sim_teacher.streams import MavlinkState
    from multidetect.sim_teacher.x1_scenario import CollectorScenario

    live, _, _ = _live(terrain, profile, places=CANDIDATE_PLACES)
    scenario = CollectorScenario((), clearance=None, terrain=terrain, motion_evidence=live)
    scenario.target_peer = (1, 1)
    sys, component = scenario.target_peer
    scenario.motion_boot_high_water_ms = 15_001
    state = MavlinkState(messages={"LOCAL_POSITION_NED": {
        "_source_system": sys, "_source_component": component, "time_boot_ms": 15_000,
    }}, received_monotonic_ns={"LOCAL_POSITION_NED": 5})
    _, _, legacy_time, inputs = scenario._motion_data(None, 15_000, state, now_ns=5, include_mission_first=True)
    assert legacy_time is None
    assert inputs.quality is Quality.INVALID and inputs.hard_clock is None and inputs.plan_remaining_s is None
