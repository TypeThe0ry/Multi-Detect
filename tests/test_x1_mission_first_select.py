from dataclasses import replace

import pytest

from multidetect.autonomy import x1_mission_first as mf

CONTINUE, RETASK, RETURN, LAND, HOLD = (
    mf.Action.CONTINUE, mf.Action.RETASK, mf.Action.RETURN, mf.Action.LAND_NOW, mf.Action.HOLD,
)
POLICY = mf.Policy()
BATTERY = mf.Battery(16.1568, 1.2004, 95.04)  # Synthetic Iowa 17% narrow bound.
CLEAR = mf.Environment(
    (mf.TerrainSlice(mf.Bounds(108, 110), mf.Bounds(100, 102), unavoidable=True),),
    terrain_complete=True, obstacle=mf.Clearance.CLEAR, landing_survey_verified=True,
)
FLIGHT = mf.Evidence(
    CONTINUE,
    mf.Resources(mf.Bounds(11, 14), mf.Bounds(9, 10), BATTERY,
                 mf.HardClock(mf.Bounds(100, 100), mf.Bounds(140, 140))),
    CLEAR, proof_bound=True, control_verified=True, authorized=True,
    action_valid=True, installed_continue=True,
)
SURVEYED_LANDING = mf.Emergency(mf.Bounds(6, 8), immediate=mf.ImmediateLanding(True, True))
PROVEN_CRASH = replace(
    SURVEYED_LANDING, uncontrolled_contact_proven=True, recovery_set_complete=True,
    alternatives=(mf.RecoveryCandidate(mf.Bounds(9, 10), mf.Bounds(18, 22), True),),
)
LANDING = replace(
    FLIGHT, action=LAND, emergency=SURVEYED_LANDING,
    resources=replace(FLIGHT.resources, demand_wh=mf.Bounds(10, 13), duration_s=mf.Bounds(4, 5)),
)
IMMEDIATE = mf.Reason(mf.Level.HARD, mf.Code.IMMEDIATE_LANDING_REQUIRED)
UNAVAILABLE = mf.Reason(mf.Level.KEEP, mf.Code.EMERGENCY_ACTION_UNAVAILABLE)


def demand(low, high, *, emergency=None):
    return replace(FLIGHT, resources=replace(FLIGHT.resources, demand_wh=mf.Bounds(low, high)),
                   emergency=emergency)


def test_default_preference_and_explicit_order():
    assert mf.DEFAULT_PREFERENCE == (RETASK, CONTINUE, RETURN, LAND)
    candidates = {RETURN: replace(FLIGHT, action=RETURN), CONTINUE: FLIGHT,
                  RETASK: replace(FLIGHT, action=RETASK)}
    result = mf.select_action(POLICY, candidates)
    assert result.action is RETASK
    assert result.decision == mf.evaluate(POLICY, candidates[RETASK])
    assert result.blocking_reasons == {RETASK: (), CONTINUE: (), RETURN: ()}
    assert mf.select_action(POLICY, candidates, preference=(CONTINUE, RETASK)).action is CONTINUE


@pytest.mark.parametrize(
    "ongoing,landing,expected,energy,continue_reasons",
    [
        # Compute design §6 B smoke vectors, with §2.2 B1/B3/B4 bounds.
        (replace(FLIGHT, resources=replace(FLIGHT.resources, energy_reserve_wh=8)),
         LANDING, CONTINUE, mf.Reachability.PROVEN_REACHABLE, ()),
        (demand(14, 17), LANDING, CONTINUE, mf.Reachability.UNKNOWN, ()),
        (demand(18, 21, emergency=PROVEN_CRASH), replace(LANDING, emergency=PROVEN_CRASH),
         LAND, mf.Reachability.PROVEN_UNREACHABLE,
         (mf.Reason(mf.Level.HARD, mf.Code.ENERGY_UNREACHABLE), IMMEDIATE)),
    ],
    ids=["golden-B1-task-reachable-below-reserve", "golden-B1-B4-overlap-zero-command",
         "golden-B3-synthetic-proven-crash"],
)
def test_compute_section_6b_golden_vectors(ongoing, landing, expected, energy, continue_reasons):
    assert mf.evaluate(POLICY, landing).passes  # Feasible to land is not proof of need.
    evaluated = mf.evaluate(POLICY, ongoing)
    assert evaluated.energy is energy
    result = mf.select_action(POLICY, {LAND: landing, CONTINUE: ongoing})
    assert result.action is expected and not result.emergency_unavailable
    assert result.blocking_reasons[CONTINUE] == continue_reasons
    assert result.decision == (evaluated if expected is CONTINUE else mf.evaluate(POLICY, landing))
    if energy is mf.Reachability.UNKNOWN:
        assert not result.decision.passes
        assert result.decision.reasons == (mf.Reason(mf.Level.KEEP, mf.Code.ENERGY_UNKNOWN),)


@pytest.mark.parametrize("immediate", [None, mf.ImmediateLanding(False, True),
                                      mf.ImmediateLanding(True, False)])
def test_proven_crash_inapplicable_landing_cannot_fall_through(immediate):
    emergency = replace(PROVEN_CRASH, immediate=immediate)
    result = mf.select_action(POLICY, {
        CONTINUE: demand(18, 21, emergency=emergency),
        RETASK: replace(FLIGHT, action=RETASK),
        LAND: replace(LANDING, emergency=emergency),
    })
    assert result.action is result.decision is None
    assert result.emergency_unavailable
    assert result.blocking_reasons[LAND] == (UNAVAILABLE,)
    assert IMMEDIATE in result.blocking_reasons[CONTINUE]
    assert result.blocking_reasons[RETASK] == (IMMEDIATE,)


def test_proven_crash_also_reports_missing_or_blocked_landing():
    ongoing = demand(18, 21, emergency=PROVEN_CRASH)
    missing = mf.select_action(POLICY, {CONTINUE: ongoing})
    assert missing.action is None and missing.emergency_unavailable
    assert missing.blocking_reasons[LAND] == (UNAVAILABLE,)
    late = replace(LANDING, resources=replace(LANDING.resources, duration_s=mf.Bounds(5, 7)))
    blocked = mf.select_action(POLICY, {CONTINUE: ongoing, LAND: late})
    assert blocked.action is None and blocked.emergency_unavailable
    assert blocked.blocking_reasons[LAND] == (
        mf.Reason(mf.Level.KEEP, mf.Code.EMERGENCY_SUCCESS_UNPROVEN), UNAVAILABLE,
    )


def test_proven_crash_beats_passing_preferred_retask_even_if_landing_is_not_preferred():
    result = mf.select_action(POLICY, {
        CONTINUE: demand(18, 21, emergency=PROVEN_CRASH),
        RETASK: replace(FLIGHT, action=RETASK), LAND: LANDING,
    }, preference=(RETASK, CONTINUE))
    assert result.action is LAND
    assert result.blocking_reasons[RETASK] == (IMMEDIATE,)


@pytest.mark.parametrize("quality", [mf.Quality.MISSING, mf.Quality.INVALID],
                         ids=["missing", "stale-or-corrupt"])
def test_whole_evidence_gap_preserves_installed_continue_unless_hard(quality):
    partial = replace(FLIGHT, quality=quality, environment=mf.Environment(),
                      resources=replace(FLIGHT.resources, battery=None, hard_clock=None))
    passing_retask = replace(FLIGHT, action=RETASK)
    assert not mf.evaluate(POLICY, partial).passes
    assert mf.select_action(POLICY, {CONTINUE: partial, RETASK: passing_retask}).action is CONTINUE

    collided = replace(partial, environment=replace(CLEAR, obstacle=mf.Clearance.COLLISION))
    result = mf.select_action(POLICY, {CONTINUE: collided, RETASK: passing_retask})
    assert result.action is RETASK
    assert result.blocking_reasons[CONTINUE] == (mf.Reason(mf.Level.HARD, mf.Code.OBSTACLE_COLLISION),)


def test_unknown_energy_without_battery_is_not_an_emergency():
    missing_battery = replace(FLIGHT, resources=replace(FLIGHT.resources, battery=None))
    assert mf.select_action(POLICY, {CONTINUE: missing_battery, LAND: LANDING}).action is CONTINUE


def test_degraded_continue_does_not_bypass_install_or_control():
    invalid = replace(FLIGHT, quality=mf.Quality.INVALID, installed_continue=False,
                      control_verified=False)
    result = mf.select_action(POLICY, {CONTINUE: invalid})
    assert result.action is None
    assert result.blocking_reasons[CONTINUE] == (
        mf.Reason(mf.Level.KEEP, mf.Code.CONTROL_INTERLOCK),
        mf.Reason(mf.Level.KEEP, mf.Code.CONTINUE_NOT_INSTALLED),
    )


def test_hard_and_unauthorized_retask_are_skipped():
    unavailable = replace(FLIGHT, action=RETASK, authorized=False)
    hard = replace(demand(18, 21), action=RETASK)
    for retask, reason in (
        (unavailable, mf.Reason(mf.Level.KEEP, mf.Code.AUTHORIZATION)),
        (hard, mf.Reason(mf.Level.HARD, mf.Code.ENERGY_UNREACHABLE)),
    ):
        result = mf.select_action(POLICY, {RETASK: retask, CONTINUE: FLIGHT})
        assert result.action is CONTINUE
        assert result.blocking_reasons[RETASK] == (reason,)


def test_return_wins_before_landing_after_task_proven_unreachable():
    ongoing = demand(18, 21)
    recovery = replace(demand(8, 10), action=RETURN)
    assert mf.evaluate(POLICY, LANDING).passes
    result = mf.select_action(POLICY, {LAND: LANDING, CONTINUE: ongoing, RETURN: recovery})
    assert result.action is RETURN
    assert result.decision == mf.evaluate(POLICY, recovery)
    assert result.blocking_reasons[CONTINUE] == (mf.Reason(mf.Level.HARD, mf.Code.ENERGY_UNREACHABLE),)


def test_landing_without_continue_requires_its_own_proof_of_need():
    result = mf.select_action(POLICY, {LAND: LANDING})
    assert result.action is None and not result.emergency_unavailable
    assert result.blocking_reasons[LAND] == (
        mf.Reason(mf.Level.KEEP, mf.Code.IMMEDIATE_LANDING_REQUIREMENT_UNPROVEN),
    )
    emergency = replace(LANDING, emergency=PROVEN_CRASH)
    assert mf.select_action(POLICY, {LAND: emergency}).action is LAND


def test_no_candidates_and_all_candidates_blocked_with_complete_diagnostics():
    empty = mf.select_action(POLICY, {})
    assert empty.action is empty.decision is None
    assert empty.blocking_reasons == {} and not empty.emergency_unavailable

    result = mf.select_action(POLICY, {
        RETASK: replace(FLIGHT, action=RETASK, quality=mf.Quality.MISSING),
        CONTINUE: demand(18, 21),
        RETURN: FLIGHT,  # Misbound evidence is not a RETURN.
        HOLD: replace(FLIGHT, action=HOLD),
    })
    assert result.action is result.decision is None
    assert not result.emergency_unavailable
    assert result.blocking_reasons == {
        CONTINUE: (mf.Reason(mf.Level.HARD, mf.Code.ENERGY_UNREACHABLE),),
        RETASK: (mf.Reason(mf.Level.KEEP, mf.Code.MISSING_EVIDENCE),),
        RETURN: (mf.Reason(mf.Level.KEEP, mf.Code.ACTION_INTERLOCK),),
        HOLD: (mf.Reason(mf.Level.KEEP, mf.Code.ACTION_NOT_PREFERRED),),
    }


def test_deterministic_selection_and_diagnostic_order():
    candidates = {RETASK: replace(FLIGHT, action=RETASK, authorized=False),
                  CONTINUE: demand(14, 17), LAND: LANDING}
    result = mf.select_action(POLICY, candidates)
    assert result == mf.select_action(POLICY, candidates)
    reversed_result = mf.select_action(POLICY, dict(reversed(tuple(candidates.items()))))
    assert result == reversed_result
    assert tuple(result.blocking_reasons) == tuple(reversed_result.blocking_reasons)
    with pytest.raises(TypeError):
        result.blocking_reasons[LAND] = ()
