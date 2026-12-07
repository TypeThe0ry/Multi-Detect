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

    def rtl(self, accept_active=False):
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


def _goal_with_profile(monkeypatch):
    from types import SimpleNamespace

    sc, rows, t, _ = _goal_scenario(monkeypatch, battery_event=False)
    e = SimpleNamespace(wind_margin_mps=2.0, hover_power_w=360.0, cruise_power_w=400.0, descent_power_w=300.0,
                        transition_energy_wh=1.0, reserve_fraction=0.2, battery_wh=95.04)
    profile = SimpleNamespace(endurance=e, cruise_airspeed_mps=20.0, max_descent_rate_mps=3.0)
    sc.decision.executor = SimpleNamespace(
        envelope=SimpleNamespace(profile=profile),
        package=SimpleNamespace(document={"budget": {"reserve_energy_wh": 10.0, "reserve_time_s": 60.0}}))
    sc.goal_home_ne = (0.0, 0.0)
    frame = SimpleNamespace(remaining_energy_wh=50.0, remaining_time_s=900.0, position_ne_amsl=(300.0, 400.0, 400.0),
                            agl_m=60.0, vtol_state="mc")
    return sc, rows, t, frame


def test_goal_margin_uses_labelled_conservative_estimate_without_recovery_row(monkeypatch):
    sc, rows, t, frame = _goal_with_profile(monkeypatch)
    sc._goal_step(frame)
    obs = [r for r in rows if r["message_type"] == "goal_obs"][-1]
    assert obs["return_energy_source"] == "goal_conservative_estimate" and obs["return_energy_basis"] == "ASSUMED"
    assert obs["reserve_energy_wh"] == pytest.approx(max(10.0, 0.2 * 95.04))  # the executor's own reserve rule
    assert obs["energy_margin_wh"] == pytest.approx(50.0 - obs["return_energy_wh"] - obs["reserve_energy_wh"])
    assert obs["remaining_energy_wh"] == 50.0 and "SOC lower bound" in obs["battery_lower_source"]
    assert obs["time_margin_s"] is not None


def test_goal_prefers_executor_recovery_row_and_names_it(monkeypatch):
    sc, rows, t, frame = _goal_with_profile(monkeypatch)
    sc.decision.last_recovery = {"q": [19.6, 120], "r": [1, 20.0, 12.5, 100.0, 140.0, 5]}
    t[0] = 5.0
    sc._goal_step(frame)
    obs = [r for r in rows if r["message_type"] == "goal_obs"][-1]
    assert obs["return_energy_source"] == "executor_recovery_row"
    assert obs["return_energy_wh"] == 12.5 and obs["reserve_energy_wh"] == 19.6
    assert obs["energy_margin_wh"] == pytest.approx(50.0 - 12.5 - 19.6)


def test_goal_margin_stays_none_without_remaining_energy_or_profile(monkeypatch):
    from types import SimpleNamespace

    sc, rows, t, _ = _goal_scenario(monkeypatch, battery_event=False)
    sc._goal_step(SimpleNamespace(remaining_energy_wh=None, remaining_time_s=None))
    obs = [r for r in rows if r["message_type"] == "goal_obs"][-1]
    assert obs["energy_margin_wh"] is None and obs["return_energy_source"] is None


def test_goal_summary_reports_decision_latency_and_preemption(monkeypatch):
    from types import SimpleNamespace

    sc, rows, t, frame = _goal_scenario(monkeypatch)
    sc.decision.reply_latencies_ms = [650.0, 9000.0]
    sc.decision.future = SimpleNamespace(done=lambda: False)  # a reply still pending when the fallback fires
    sc._goal_step(frame)
    t[0] = 9.0
    sc._goal_step(frame)
    sc.native.l = {"landed_state": 1}
    sc._goal_step(frame)
    summary = [r for r in rows if r["message_type"] == "goal_summary"][0]
    d = summary["decision_latency"]
    assert d["count"] == 2 and d["max_ms"] == 9000.0 and d["replies_slower_than_grace"] == 1
    assert d["preempted_pending_decision"] is True and d["fallback_preempted_count"] == 1
    assert d["fallback_grace_s"] == 8.0
    fb = [r for r in rows if r["message_type"] == "goal_fallback_return"][0]
    assert fb["decision_pending_at_fallback"] is True


def test_goal_before_landing_sends_the_native_return_once_when_the_route_ended(monkeypatch):
    sc, rows, t, frame = _goal_scenario(monkeypatch)  # battery_drop observed: the session is RETURNING after one step
    sc._goal_step(frame)
    assert sc.goal["session"].phase.value == "returning" and sc.native.rtls == 0  # still inside the grace period
    sc.goal_before_landing()
    assert sc.native.rtls == 1 and sc.native.claims == 1
    sc.goal_before_landing()  # idempotent: the first call put a return in the native history
    assert sc.native.rtls == 1 and sc.native.claims == 1
    fb = [r for r in rows if r["message_type"] == "goal_fallback_return"]
    assert len(fb) == 1 and fb[0]["route_ended"] is True


def test_goal_before_landing_is_a_noop_without_goal_mode_or_while_active(monkeypatch):
    from multidetect.sim_teacher.x1_scenario import CollectorScenario

    assert CollectorScenario((), clearance=None).goal_before_landing() is False
    sc, rows, t, frame = _goal_scenario(monkeypatch, battery_event=False)
    sc._goal_step(frame)
    assert sc.goal["session"].phase.value == "active" and sc.goal_before_landing() is False
    assert sc.native.rtls == 0


def test_goal_after_landing_writes_the_summary_for_a_plan_that_landed_by_itself(monkeypatch):
    sc, rows, t, frame = _goal_scenario(monkeypatch, battery_event=False)
    sc._goal_step(frame)
    assert not any(r["message_type"] == "goal_summary" for r in rows)
    assert sc.goal_after_landing({"status": "timeout"}) is False
    assert sc.goal_after_landing({"status": "landed"}) is True
    assert sc.goal_after_landing({"status": "landed"}) is False  # once
    summary = [r for r in rows if r["message_type"] == "goal_summary"]
    assert len(summary) == 1 and summary[0]["status"] == "goal_complete" and summary[0]["completion"] == "plan_landed"
    assert summary[0]["log"][-1]["reason"] == "plan finished and landed"


def test_goal_after_landing_is_a_noop_without_goal_mode():
    from multidetect.sim_teacher.x1_scenario import CollectorScenario

    assert CollectorScenario((), clearance=None).goal_after_landing({"status": "landed"}) is False


def test_goal_acceptance_row_follows_goal_summary_with_home_and_origin(tmp_path):
    import json

    from scripts.run_x1_autonomy_demo import goal_acceptance_row

    summary = {"message_type": "goal_summary", "status": "goal_complete", "phase": "complete", "fallback": "sent",
               "decision_latency": {"fallback_preempted_count": 0},
               "log": [{"move": "return", "reason": "idle budget exhausted", "forced": True, "phase": "returning"}]}
    package = tmp_path / "package.json"
    package.write_text(json.dumps({"x1_live_evidence": {"landing_pad": {"radius_m": 16.0}}}))
    record = {"contingency_scenario": {"live_evidence": {"package_path": str(package)}}}
    rows = [{"message_type": "x"}, summary]
    row = goal_acceptance_row(rows, [(0.0, 0.0, 0.0), (3.0, 4.0, 0.0)], record)
    assert row["message_type"] == "goal_acceptance" and row["verdict"] == "pass"
    assert row["home_proximity"] == "verified" and row["return_origin"] == "budget_backstop"
    assert row["landing_offset_m"] == 5.0 and row["home_radius_m"] == 16.0
    assert "landing_pad.radius_m" in row["home_radius_source"]
    far = goal_acceptance_row(rows, [(0.0, 0.0, 0.0), (30.0, 40.0, 0.0)], record)
    assert far["verdict"] == "fail" and far["home_proximity"] == "outside_radius"
    no_pad = goal_acceptance_row(rows, [(0.0, 0.0, 0.0), (3.0, 4.0, 0.0)], {})
    assert no_pad["verdict"] == "pass" and no_pad["home_radius_m"] == 16.0
    assert no_pad["home_radius_source"].startswith("ASSUMED fallback")  # never presented as the package's value
    assert goal_acceptance_row(rows, [], {})["home_proximity"] == "unverified"
    assert goal_acceptance_row([{"message_type": "x"}], [], record) is None
