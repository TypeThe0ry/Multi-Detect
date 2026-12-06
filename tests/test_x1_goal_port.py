from multidetect.autonomy.goal_driver import GoalHost
from multidetect.autonomy.goal_session import (
    Blocker, GoalDecision, GoalMove, GoalPhase, GoalSession,
)
from multidetect.autonomy.x1_goal_port import X1GoalPort


def make(snap, **kw):
    state = dict(snap)
    calls = []
    port = X1GoalPort(lambda: state, start_native_return=calls.append, **kw)
    return port, state, calls


def host(port, move=GoalMove.RETURN):
    s = GoalSession(lambda o, s: GoalDecision(move, "t"))
    return GoalHost(port, s, classify=port.classify), s


def test_low_margin_forces_one_native_return_then_completes_on_landing():
    port, state, calls = make({"remaining_energy_wh": 10, "return_energy_wh": 8, "reserve_energy_wh": 1, "route_done": False})
    h, s = host(port)
    port.refresh(); assert h.step(landed=False).move is GoalMove.CONTINUE
    state.update(remaining_energy_wh=8.5)
    port.refresh(); h.step(landed=False)
    assert s.phase is GoalPhase.RETURNING and len(calls) == 1
    h.step(landed=False); assert calls and port.finished is None
    state["landed"] = True
    port.refresh(); h.step(landed=port.landed())
    assert port.finished == "goal_complete"


def test_finished_route_does_not_finish_before_landing():
    port, state, _ = make({"remaining_energy_wh": 50, "return_energy_wh": 5, "route_done": True})
    h, s = host(port, GoalMove.RETURN)
    port.refresh(); h.step(landed=False)
    assert port.finished is None and port.goal_mode


def test_unknown_blocker_is_none_and_retask_rejected_without_stage():
    port, state, _ = make({"blocker": "bogus"})
    assert port.classify()[0] is Blocker.NONE
    assert port.request_retask(object()) is False
