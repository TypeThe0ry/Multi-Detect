import pytest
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


def test_collector_scenario_goal_completes_only_after_landing():
    from types import SimpleNamespace

    from multidetect.sim_teacher.x1_scenario import CollectorScenario

    sc = CollectorScenario((), clearance=None)
    rows = []
    sc.record = rows.append
    sc.attach_goal()
    frame = SimpleNamespace(remaining_energy_wh=40.0)

    class Native:
        action = "return"
        history = [{"action": "return"}]
        def confirmed(self, *a): return True
        def landed(self): return self.l
        l = None

    sc._goal_step(frame)  # route still flying
    assert not [r for r in rows if r["message_type"] != "goal_obs"]
    sc.native = Native()
    sc.route_gate.claim("native_return")
    sc._goal_step(frame)  # returning, not landed
    assert not any(r["message_type"] == "goal_summary" for r in rows)
    sc.native.l = {"landed_state": 1}
    sc._goal_step(frame)
    sc._goal_step(frame)
    summaries = [r for r in rows if r["message_type"] == "goal_summary"]
    assert len(summaries) == 1 and summaries[0]["status"] == "goal_complete"
    assert summaries[0]["elapsed_s"] >= 0


class _Native:
    def __init__(self):
        self.history, self.claims, self.rtls, self.action, self.l = [], 0, 0, None, None

    def claim(self):
        self.claims += 1

    def rtl(self):
        from types import SimpleNamespace
        self.rtls += 1
        self.action = "return"
        self.history.append({"action": "return"})
        return SimpleNamespace(ok=True)

    def confirmed(self, *a):
        return self.rtls > 0

    def landed(self):
        return self.l


def _goal_scenario(monkeypatch, *, battery_event=True):
    from types import SimpleNamespace

    from multidetect.sim_teacher import x1_scenario as mod
    from multidetect.sim_teacher.x1_scenario import CollectorScenario

    t = [0.0]
    monkeypatch.setattr(mod.time, "monotonic", lambda: t[0])
    fault = SimpleNamespace(kind="battery_drop")
    sc = CollectorScenario((fault,), clearance=None)
    rows = []
    sc.record = rows.append
    sc.attach_goal()
    sc.native = _Native()
    sc.decision = SimpleNamespace(last_admission=(SimpleNamespace(
        status="rejected", action="land-now", reason="visible_v2_candidate_mismatch"), None, 0, ""))
    if battery_event:
        sc.processed_events.add(0)
    return sc, rows, t, SimpleNamespace(remaining_energy_wh=30.0)


def test_goal_backstop_returns_once_after_grace_and_logs_rejection(monkeypatch):
    sc, rows, t, frame = _goal_scenario(monkeypatch)
    sc._goal_step(frame)  # RETURN decided, executor sent nothing, inside grace
    assert sc.native.rtls == 0
    t[0] = 9.0
    sc._goal_step(frame)
    sc._goal_step(frame)
    assert sc.native.claims == 1 and sc.native.rtls == 1
    fallback = [r for r in rows if r["message_type"] == "goal_fallback_return"]
    assert len(fallback) == 1
    assert fallback[0]["executor_verdict"]["reason"] == "visible_v2_candidate_mismatch"
    assert not any(r["message_type"] == "goal_summary" for r in rows)  # not landed yet
    sc.native.l = {"landed_state": 1}
    sc._goal_step(frame)
    summary = [r for r in rows if r["message_type"] == "goal_summary"]
    assert len(summary) == 1 and summary[0]["status"] == "goal_complete" and summary[0]["fallback"] == "sent"


def test_goal_backstop_silent_when_executor_already_returned(monkeypatch):
    sc, rows, t, frame = _goal_scenario(monkeypatch)
    sc.native.history.append({"action": "return"})
    sc.native.action = "return"
    t[0] = 30.0
    sc._goal_step(frame)
    sc._goal_step(frame)
    assert sc.native.rtls == 0 and not any(r["message_type"] == "goal_fallback_return" for r in rows)


def test_goal_backstop_off_without_goal_mode_or_low_energy_event(monkeypatch):
    sc, rows, t, frame = _goal_scenario(monkeypatch, battery_event=False)
    t[0] = 60.0
    sc._goal_step(frame)
    assert sc.native.rtls == 0 and not [r for r in rows if r["message_type"] != "goal_obs"]
    from multidetect.sim_teacher.x1_scenario import CollectorScenario
    plain = CollectorScenario((), clearance=None)
    plain._goal_step(frame)  # goal is None: no-op
    assert plain.goal is None


def test_goal_summary_reports_touchdown_certification_beside_goal_complete():
    from scripts.run_x1_autonomy_demo import goal_summary_with_certification as merge

    rows = [{"message_type": "x"}, {"message_type": "goal_summary", "status": "goal_complete"}]
    assert merge(rows, {"state": "unknown"})["touchdown_certified"] == "unknown"
    assert merge(rows, {"state": "certified"})["touchdown_certified"] == "certified"
    assert merge(rows, {"state": "failed"})["touchdown_certified"] == "false"
    assert merge(rows, None)["status"] == "goal_complete"
    assert merge([{"message_type": "x"}], {"state": "certified"}) is None


def test_goal_obs_rows_carry_margin_from_recovery_rows_and_none_without(monkeypatch):
    from types import SimpleNamespace

    sc, rows, t, frame = _goal_scenario(monkeypatch, battery_event=False)
    frame = SimpleNamespace(remaining_energy_wh=60.0, remaining_time_s=500.0)
    sc._goal_step(frame)  # no recovery rows yet: margins are None, not invented
    first = [r for r in rows if r["message_type"] == "goal_obs"][0]
    assert first["energy_margin_wh"] is None and first["time_margin_s"] is None
    assert first["remaining_energy_wh"] == 60.0
    sc.decision.last_recovery = {"q": [19.6, 120], "r": [1, 20.0, 30.0, 100.0, 150.0, 5]}
    t[0] = 5.0
    sc._goal_step(frame)
    obs = [r for r in rows if r["message_type"] == "goal_obs"][-1]
    assert obs["energy_margin_wh"] == pytest.approx(60.0 - 30.0 - 19.6)
    assert obs["time_margin_s"] == pytest.approx(500.0 - 150.0 - 120)
    assert obs["return_energy_wh"] == 30.0 and obs["reserve_energy_wh"] == 19.6
