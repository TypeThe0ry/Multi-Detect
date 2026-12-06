from multidetect.autonomy.goal_session import (
    Blocker,
    GoalConfig,
    GoalDecision,
    GoalMove,
    GoalObservation,
    GoalPhase,
    GoalSession,
)


def sess(move=GoalMove.RETASK, **cfg):
    return GoalSession(lambda o, s: GoalDecision(move, "t"), GoalConfig(**cfg))


def test_runs_until_landed_home():
    s = sess()
    assert s.step(GoalObservation()).move is GoalMove.CONTINUE
    assert s.step(GoalObservation(goal_satisfied=True)).move is GoalMove.RETURN
    assert s.phase is GoalPhase.RETURNING
    s.step(GoalObservation(landed_home=True))
    assert s.phase is GoalPhase.COMPLETE


def test_finished_plan_unmet_goal_asks_decider_again():
    s = sess(GoalMove.RETASK)
    assert s.step(GoalObservation(plan_finished=True)).move is GoalMove.RETASK
    assert s.phase is GoalPhase.ACTIVE


def test_low_energy_forces_return_over_decider():
    s = sess(GoalMove.RETASK)
    d = s.step(GoalObservation(plan_finished=True, energy_margin_wh=-1.0))
    assert d.move is GoalMove.RETURN and s.log[-1]["forced"]


def test_wait_budget_then_return():
    s = sess(GoalMove.WAIT, max_waits=2)
    b = GoalObservation(plan_finished=True, blocker=Blocker.WEATHER)
    assert s.step(b).move is GoalMove.WAIT and s.phase is GoalPhase.WAITING
    assert s.step(b).move is GoalMove.WAIT
    assert s.step(b).move is GoalMove.RETURN and s.phase is GoalPhase.RETURNING


def test_decider_crash_returns_home():
    def boom(o, s):
        raise RuntimeError
    s = GoalSession(boom)
    assert s.step(GoalObservation(plan_finished=True)).move is GoalMove.RETURN


def test_decision_budget():
    s = sess(GoalMove.RETASK, max_decisions=2)
    b = GoalObservation(plan_finished=True)
    s.step(b)
    s.step(b)
    assert s.step(b).move is GoalMove.RETURN
