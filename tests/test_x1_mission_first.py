from dataclasses import FrozenInstanceError, replace
from math import inf, nan, nextafter

import pytest

from multidetect.autonomy.x1_mission_first import (
    Action,
    Battery,
    Bounds,
    Clearance,
    Code,
    DelayWindow,
    Emergency,
    Environment,
    Evidence,
    HardClock,
    ImmediateLanding,
    Level,
    Policy,
    Quality,
    Reachability,
    Reason,
    RecoveryCandidate,
    Resources,
    TerrainSlice,
    evaluate,
)

GAPS = frozenset({
    Code.ENERGY_UNKNOWN, Code.TIME_UNKNOWN, Code.TERRAIN_UNKNOWN,
    Code.OBSTACLE_UNKNOWN, Code.LANDING_SURVEY_UNKNOWN, Code.SOFT_AGL,
})
POLICY = Policy(GAPS)
CLOCK = HardClock(Bounds(100, 101), Bounds(110, 111))
RESOURCES = Resources(Bounds(14, 18), Bounds(7, 9), Battery(20, 2, 40), CLOCK)
CLEAR_SLICE = TerrainSlice(Bounds(108, 110), Bounds(100, 102), unavoidable=True)
CLEAR_ENV = Environment((CLEAR_SLICE,), True, Clearance.CLEAR, True)
EVIDENCE = Evidence(
    Action.CONTINUE, RESOURCES, CLEAR_ENV, proof_bound=True, control_verified=True,
    authorized=True, action_valid=True, installed_continue=True,
)


@pytest.mark.parametrize(
    "demand,state,reasons",
    [
        (Bounds(23, 27), Reachability.PROVEN_UNREACHABLE,
         (Reason(Level.HARD, Code.ENERGY_UNREACHABLE),)),
        (Bounds(14, 18), Reachability.PROVEN_REACHABLE, ()),
        (Bounds(22, 27), Reachability.UNKNOWN, (Reason(Level.RELAX, Code.ENERGY_UNKNOWN),)),
        (Bounds(19, 21), Reachability.UNKNOWN, (Reason(Level.RELAX, Code.ENERGY_UNKNOWN),)),
        (Bounds(None, 27), Reachability.UNKNOWN, (Reason(Level.RELAX, Code.ENERGY_UNKNOWN),)),
        (Bounds(23, None), Reachability.UNKNOWN, (Reason(Level.RELAX, Code.ENERGY_UNKNOWN),)),
        (Bounds(-1, 27), Reachability.UNKNOWN, (Reason(Level.KEEP, Code.INVALID_EVIDENCE),)),
        (Bounds(23, nan), Reachability.UNKNOWN, (Reason(Level.KEEP, Code.INVALID_EVIDENCE),)),
        (Bounds(23, inf), Reachability.UNKNOWN, (Reason(Level.KEEP, Code.INVALID_EVIDENCE),)),
        (Bounds(23, 22), Reachability.UNKNOWN, (Reason(Level.KEEP, Code.INVALID_EVIDENCE),)),
    ],
)
def test_energy_golden(demand, state, reasons):
    decision = evaluate(POLICY, replace(EVIDENCE, resources=replace(RESOURCES, demand_wh=demand)))
    assert (decision.available_wh, decision.energy, decision.reasons) == (
        Bounds(18, 22), state, reasons,
    )
    assert decision.resources_reachable == (state is Reachability.PROVEN_REACHABLE)


@pytest.mark.parametrize(
    "battery,available,code",
    [
        (Battery(20, 2, 40, Bounds(19, 21)), Bounds(19, 21), Code.ENERGY_UNREACHABLE),
        (Battery(3, 7, 9), Bounds(0, 9), Code.ENERGY_UNREACHABLE),
        (Battery(20, None, 40), None, Code.ENERGY_UNKNOWN),
        (Battery(20, -2, 40), None, Code.INVALID_EVIDENCE),
        (Battery(nan, 2, 40), None, Code.INVALID_EVIDENCE),
        (Battery(20, 2, 40, Bounds(23, 30)), None, Code.INVALID_EVIDENCE),
        (Battery(20, 2, 40, Bounds(18, None)), None, Code.ENERGY_UNKNOWN),
        (Battery(20, 2, 40, quality=Quality.INVALID), None, Code.INVALID_EVIDENCE),
    ],
)
def test_battery_calibration_and_source_conflicts(battery, available, code):
    resources = replace(RESOURCES, battery=battery, demand_wh=Bounds(23, 27))
    decision = evaluate(POLICY, replace(EVIDENCE, resources=resources))
    level = {
        Code.ENERGY_UNREACHABLE: Level.HARD, Code.ENERGY_UNKNOWN: Level.RELAX,
        Code.INVALID_EVIDENCE: Level.KEEP,
    }[code]
    assert (decision.available_wh, decision.reasons) == (available, (Reason(level, code),))


@pytest.mark.parametrize(
    "clock,plan,duration,available,state,reasons",
    [
        (CLOCK, None, Bounds(12, 14), Bounds(9, 11), Reachability.PROVEN_UNREACHABLE,
         (Reason(Level.HARD, Code.TIME_UNREACHABLE),)),
        (None, Bounds(9, 11), Bounds(12, 14), None, Reachability.UNKNOWN,
         (Reason(Level.RELAX, Code.TIME_UNKNOWN), Reason(Level.AUDIT, Code.PLAN_LATE))),
        (CLOCK, None, Bounds(7, 9), Bounds(9, 11), Reachability.PROVEN_REACHABLE, ()),
        (CLOCK, None, Bounds(11, 14), Bounds(9, 11), Reachability.UNKNOWN,
         (Reason(Level.RELAX, Code.TIME_UNKNOWN),)),
        (HardClock(Bounds(100, 101), Bounds(98, 99)), None, Bounds(0, 0), Bounds(0, 0),
         Reachability.PROVEN_REACHABLE, ()),
        (replace(CLOCK, quality=Quality.INVALID), None, Bounds(12, 14), None,
         Reachability.UNKNOWN, (Reason(Level.KEEP, Code.INVALID_EVIDENCE),)),
        (replace(CLOCK, now_s=Bounds(101, 1)), None, Bounds(12, 14), None,
         Reachability.UNKNOWN, (Reason(Level.KEEP, Code.INVALID_EVIDENCE),)),
    ],
)
def test_hard_time_and_plan_time_are_distinct(clock, plan, duration, available, state, reasons):
    resources = replace(RESOURCES, hard_clock=clock, plan_remaining_s=plan, duration_s=duration)
    decision = evaluate(POLICY, replace(EVIDENCE, resources=resources))
    assert (decision.available_time_s, decision.time, decision.reasons) == (
        available, state, reasons,
    )


def test_outward_rounding_cannot_create_an_unreachable_proof():
    # The exact sum lies a quarter of a float step above 1.0.
    boundary = nextafter(1.0, inf)
    resources = replace(RESOURCES, battery=Battery(1.0, 2.0**-54, 10),
                        demand_wh=Bounds(boundary, 2))
    decision = evaluate(POLICY, replace(EVIDENCE, resources=resources))
    assert decision.available_wh == Bounds(nextafter(1.0, -inf), boundary)
    assert decision.energy is Reachability.UNKNOWN


EMERGENCY = Emergency(
    Bounds(6, 8), uncontrolled_contact_proven=True, recovery_set_complete=True,
    alternatives=(RecoveryCandidate(Bounds(9, 10), Bounds(14, 18)),
                  RecoveryCandidate(Bounds(4, 6), Bounds(23, 27), True)),
    immediate=ImmediateLanding(True, True),
)


@pytest.mark.parametrize("action", [Action.CONTINUE, Action.HOLD, Action.RETURN, Action.RETASK])
def test_complete_recovery_set_can_prove_immediate_landing_required(action):
    decision = evaluate(POLICY, replace(EVIDENCE, action=action, emergency=EMERGENCY))
    assert decision.reasons == (Reason(Level.HARD, Code.IMMEDIATE_LANDING_REQUIRED),)
    assert not decision.passes


@pytest.mark.parametrize(
    "emergency",
    [
        replace(EMERGENCY, uncontrolled_contact_proven=False),
        replace(EMERGENCY, recovery_set_complete=False),
        replace(EMERGENCY, alternatives=()),
        replace(EMERGENCY, alternatives=(*EMERGENCY.alternatives,
                                        RecoveryCandidate(Bounds(8, 9), Bounds(14, 18)))),
        replace(EMERGENCY, alternatives=(RecoveryCandidate(Bounds(4, 6), Bounds(23, 27)),)),
        replace(EMERGENCY, alternatives=(RecoveryCandidate(Bounds(None, 10), Bounds(14, 18)),)),
    ],
    ids=["no-uncontrolled-contact-proof", "glide-not-surveyed", "empty-Q", "nearby-recovery",
         "energy-not-needed-for-control", "missing-touchdown-lower"],
)
def test_no_emergency_hard_without_universal_proof(emergency):
    assert evaluate(POLICY, replace(EVIDENCE, emergency=emergency)).reasons == ()


@pytest.mark.parametrize(
    "delay,hard",
    [(DelayWindow(3, 6, True), True), (DelayWindow(3, 5, True), False),
     (DelayWindow(3, 6, False), False)],
)
def test_decision_delay_strict_boundary_and_coverage(delay, hard):
    emergency = replace(EMERGENCY, recovery_set_complete=False, delay=delay,
                        sustainable_flight_s=Bounds(None, 8))
    decision = evaluate(POLICY, replace(EVIDENCE, emergency=emergency))
    expected = (Reason(Level.HARD, Code.IMMEDIATE_LANDING_REQUIRED),) if hard else ()
    assert decision.reasons == expected


@pytest.mark.parametrize("landing", [ImmediateLanding(False, True), ImmediateLanding(True, False)])
def test_emergency_does_not_make_fw_or_no_pad_land_now_available(landing):
    evidence = replace(EVIDENCE, emergency=replace(EMERGENCY, immediate=landing))
    assert evaluate(POLICY, evidence).reasons == (
        Reason(Level.HARD, Code.IMMEDIATE_LANDING_REQUIRED),
        Reason(Level.AUDIT, Code.EMERGENCY_ACTION_UNAVAILABLE),
    )
    assert evaluate(POLICY, replace(evidence, action=Action.LAND_NOW)).reasons == (
        Reason(Level.KEEP, Code.EMERGENCY_ACTION_UNAVAILABLE),
    )


def test_immediate_landing_is_a_separate_candidate_and_can_touch_equal_bounds():
    resources = replace(RESOURCES, duration_s=Bounds(4, 6))
    evidence = replace(EVIDENCE, action=Action.LAND_NOW, resources=resources, emergency=EMERGENCY)
    assert evaluate(POLICY, evidence).passes
    for candidate in (replace(resources, duration_s=Bounds(4, 7)),
                      replace(resources, demand_wh=Bounds(16, 19))):
        decision = evaluate(POLICY, replace(evidence, resources=candidate))
        assert not decision.passes
        assert Reason(Level.KEEP, Code.EMERGENCY_SUCCESS_UNPROVEN) in decision.reasons


CONTACT = TerrainSlice(Bounds(98, 100), Bounds(100, 102), unavoidable=True)


@pytest.mark.parametrize(
    "slices,obstacle,terrain,reasons",
    [
        ((CONTACT,), Clearance.CLEAR, Clearance.COLLISION,
         (Reason(Level.HARD, Code.TERRAIN_COLLISION),)),
        ((replace(CONTACT, dem_m=Bounds(99, 103)),), Clearance.CLEAR, Clearance.UNKNOWN,
         (Reason(Level.RELAX, Code.TERRAIN_UNKNOWN),)),
        ((replace(CONTACT, unavoidable=False),), Clearance.CLEAR, Clearance.UNKNOWN,
         (Reason(Level.RELAX, Code.TERRAIN_UNKNOWN),)),
        ((CLEAR_SLICE, replace(CONTACT, authorized_terminal_contact=True)),
         Clearance.CLEAR, Clearance.CLEAR, ()),
        ((CONTACT, replace(CONTACT, authorized_terminal_contact=True)),
         Clearance.CLEAR, Clearance.COLLISION, (Reason(Level.HARD, Code.TERRAIN_COLLISION),)),
        ((replace(CONTACT, authorized_terminal_contact=True), CLEAR_SLICE),
         Clearance.CLEAR, Clearance.COLLISION, (Reason(Level.HARD, Code.TERRAIN_COLLISION),)),
        ((CLEAR_SLICE, CONTACT), Clearance.CLEAR, Clearance.COLLISION,
         (Reason(Level.HARD, Code.TERRAIN_COLLISION),)),
        ((replace(CONTACT, dem_m=Bounds(None, 102)), CONTACT), Clearance.CLEAR,
         Clearance.COLLISION, (Reason(Level.HARD, Code.TERRAIN_COLLISION),)),
        ((CLEAR_SLICE,), Clearance.UNKNOWN, Clearance.CLEAR,
         (Reason(Level.RELAX, Code.OBSTACLE_UNKNOWN),)),
        ((CLEAR_SLICE,), Clearance.COLLISION, Clearance.CLEAR,
         (Reason(Level.HARD, Code.OBSTACLE_COLLISION),)),
    ],
    ids=["touch-equality-outside-pad", "dem-overlap", "avoidable-section", "authorized-touchdown",
         "early-contact", "premature-contact-flag", "added-mandatory-slice", "independent-proof",
         "obstacle-box-only", "proved-entity-collision"],
)
def test_collision_and_authorized_terminal_contact(slices, obstacle, terrain, reasons):
    environment = replace(CLEAR_ENV, terrain_slices=slices, obstacle=obstacle)
    decision = evaluate(POLICY, replace(EVIDENCE, environment=environment))
    assert (decision.terrain, decision.obstacle, decision.reasons) == (terrain, obstacle, reasons)


def test_soft_agl_is_not_collision_and_cannot_mask_later_hard_reasons():
    environment = replace(CLEAR_ENV, check_soft_agl=True, soft_agl_margin_m=-10)
    evidence = replace(EVIDENCE, environment=environment)
    soft = Reason(Level.RELAX, Code.SOFT_AGL)
    decision = evaluate(POLICY, evidence)
    assert decision.terrain is Clearance.CLEAR and decision.reasons == (soft,)
    assert decision.passes
    resources = replace(RESOURCES, demand_wh=Bounds(23, 27), duration_s=Bounds(12, 14))
    decision = evaluate(POLICY, replace(evidence, resources=resources))
    assert decision.reasons == (
        Reason(Level.HARD, Code.ENERGY_UNREACHABLE),
        Reason(Level.HARD, Code.TIME_UNREACHABLE),
        soft,
    )
    assert not decision.passes


def test_reserve_shortfalls_are_reported_together_without_veto():
    resources = replace(RESOURCES, battery=Battery(30, 2, 40), demand_wh=Bounds(20, 26),
                        energy_reserve_wh=8, time_reserve_s=3)
    decision = evaluate(Policy(), replace(EVIDENCE, resources=resources))
    assert (decision.energy_reserve_slack_wh, decision.time_reserve_slack_s) == (-6, -3)
    assert decision.resources_reachable and decision.passes
    assert decision.reasons == (
        Reason(Level.RELAX, Code.ENERGY_RESERVE), Reason(Level.RELAX, Code.TIME_RESERVE),
    )


@pytest.mark.parametrize("action", list(Action))
def test_unknowns_require_bound_continue_and_explicit_policy_scope(action):
    evidence = replace(
        EVIDENCE, action=action,
        resources=replace(RESOURCES, demand_wh=Bounds(20, 24), hard_clock=None),
        environment=Environment(check_soft_agl=True),
    )
    got = evaluate(POLICY, evidence)
    level = Level.RELAX if action is Action.CONTINUE else Level.KEEP
    expected = {Reason(level, code) for code in GAPS}
    if action is Action.LAND_NOW:
        expected.add(Reason(Level.KEEP, Code.EMERGENCY_ACTION_UNAVAILABLE))
    assert set(got.reasons) == expected
    assert got.passes == (action is Action.CONTINUE)
    assert not got.resources_reachable
    assert not evaluate(Policy(), evidence).passes


@pytest.mark.parametrize(
    "field,code",
    [("proof_bound", Code.UNBOUND_PROOF), ("authorized", Code.AUTHORIZATION),
     ("control_verified", Code.CONTROL_INTERLOCK), ("action_valid", Code.ACTION_INTERLOCK),
     ("installed_continue", Code.CONTINUE_NOT_INSTALLED)],
)
def test_keep_prerequisites_cannot_be_relaxed(field, code):
    evidence = replace(EVIDENCE, environment=Environment(), **{field: False})
    assert evaluate(POLICY, evidence).reasons == (Reason(Level.KEEP, code),)


def test_types_are_frozen_and_policy_cannot_name_hard_or_keep_codes():
    with pytest.raises(FrozenInstanceError):
        EVIDENCE.action = Action.RETURN
    with pytest.raises(FrozenInstanceError):
        evaluate(POLICY, EVIDENCE).energy = Reachability.UNKNOWN
    with pytest.raises(ValueError, match="relaxable"):
        Policy({Code.AUTHORIZATION})
    with pytest.raises(TypeError, match="explicit Policy"):
        evaluate(None, EVIDENCE)
