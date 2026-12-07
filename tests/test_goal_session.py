from multidetect.autonomy.goal_session import (
    Blocker,
    GoalConfig,
    GoalDecision,
    GoalMove,
    GoalObservation,
    GoalPhase,
    GoalSession,
)

PARAMS = {GoalMove.WAIT: {"wait_s": 30}, GoalMove.DEGRADE: {"scope": "skip_leg"}}


def sess(move=GoalMove.RETASK, **cfg):
    return GoalSession(
        lambda o, s: GoalDecision(move, "t", PARAMS.get(move, {})), GoalConfig(**cfg)
    )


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


def test_time_margin_forces_return():
    s = sess(GoalMove.RETASK)
    assert s.step(GoalObservation(plan_finished=True, time_margin_s=0)).move is GoalMove.RETURN


def test_invalid_params_return_home():
    s = GoalSession(lambda o, s: GoalDecision(GoalMove.WAIT, "t", {"wait_s": 999}))
    assert s.step(GoalObservation(plan_finished=True)).move is GoalMove.RETURN
    s = GoalSession(lambda o, s: GoalDecision(GoalMove.DEGRADE, "t", {"scope": "x"}))
    assert s.step(GoalObservation(plan_finished=True)).move is GoalMove.RETURN


def test_running_plan_ticks_do_not_spend_decision_budget():
    from multidetect.autonomy.goal_session import (
        GoalConfig,
        GoalDecision,
        GoalMove,
        GoalObservation,
        GoalSession,
    )

    s = GoalSession(
        lambda o, x: GoalDecision(GoalMove.WAIT, "w", {"wait_s": 1}), GoalConfig(max_decisions=3)
    )
    for _ in range(1000):
        assert s.step(GoalObservation()).move is GoalMove.CONTINUE
    assert s.decisions == 0 and len(s.log) == 1
    assert s.step(GoalObservation(plan_finished=True)).move is GoalMove.WAIT


def test_returning_ticks_log_once_then_landed():
    from multidetect.autonomy.goal_session import (
        Blocker,
        GoalDecision,
        GoalMove,
        GoalObservation,
        GoalPhase,
        GoalSession,
    )

    s = GoalSession(lambda o, x: GoalDecision(GoalMove.RETURN, "r"))
    s.step(GoalObservation(blocker=Blocker.LOW_ENERGY))
    for _ in range(50):
        s.step(GoalObservation())
    s.step(GoalObservation(landed_home=True))
    assert s.phase is GoalPhase.COMPLETE
    assert [r["reason"] for r in s.log] == ["energy/time margin exhausted", "returning", "landed"]


def test_idle_continue_on_finished_plan_is_bounded():
    s = GoalSession(lambda o, s: GoalDecision(GoalMove.CONTINUE, "t"), GoalConfig(max_idle=2))
    b = GoalObservation(plan_finished=True)
    assert s.step(b).move is GoalMove.CONTINUE
    assert s.step(b).move is GoalMove.CONTINUE
    assert s.step(b).move is GoalMove.RETURN and s.phase is GoalPhase.RETURNING


def test_continue_under_a_standing_blocker_is_bounded():
    s = GoalSession(lambda o, s: GoalDecision(GoalMove.CONTINUE, "t"), GoalConfig(max_idle=2))
    b = GoalObservation(plan_finished=False, blocker=Blocker.OCCLUDED)
    assert s.step(b).move is GoalMove.CONTINUE
    assert s.step(b).move is GoalMove.CONTINUE
    assert s.step(b).move is GoalMove.RETURN
