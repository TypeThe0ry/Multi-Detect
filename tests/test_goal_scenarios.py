from types import SimpleNamespace

import pytest

from multidetect.autonomy import goal_scenarios as gs
from multidetect.autonomy.goal_session import (
    Blocker, GoalConfig, GoalMove, GoalObservation, GoalPhase, GoalSession,
)


def run(name, blocker, steps=12):
    s = GoalSession(gs.DECIDERS[name], GoalConfig(**gs.CONFIGS[name]))
    moves = []
    for _ in range(steps):
        moves.append(s.step(GoalObservation(blocker=blocker)).move)
        if s.phase is GoalPhase.RETURNING:
            break
    return s, moves


def test_weather_waits_twice_then_forced_return():
    s, moves = run("weather", Blocker.WEATHER)
    assert moves == [GoalMove.WAIT, GoalMove.WAIT, GoalMove.RETURN]
    assert s.log[-1]["reason"] == "wait budget exhausted" and s.log[-1]["forced"]


def test_occlusion_wait_then_retask_then_degrade_then_return():
    s, moves = run("occlusion", Blocker.OCCLUDED)
    assert moves == [GoalMove.WAIT, GoalMove.RETASK, GoalMove.DEGRADE, GoalMove.RETURN]


def test_nofly_returns_immediately():
    s, moves = run("nofly", Blocker.NO_FLY)
    assert moves == [GoalMove.RETURN] and s.phase is GoalPhase.RETURNING


def test_no_candidate_replan_is_none():
    assert gs.no_candidate(GoalMove.RETASK, {}, GoalObservation()) is None


def _scenario(monkeypatch, name, kind, window_ms):
    from multidetect.sim_teacher import x1_scenario as mod
    from multidetect.sim_teacher.x1_scenario import CollectorScenario

    t = [0.0]
    monkeypatch.setattr(mod.time, "monotonic", lambda: t[0])
    sc = CollectorScenario((SimpleNamespace(kind=kind, end_ms=window_ms),), clearance=None)
    rows = []
    sc.record = rows.append
    boot = [10_000]
    sc.clock = lambda: boot[0]
    sc.worker = SimpleNamespace(timeline=SimpleNamespace(origin=0))
    sc.attach_goal(gs.DECIDERS[name], config=gs.CONFIGS[name] or None, replan=gs.no_candidate)
    sc.native = None
    sc.processed_events.add(0)
    return sc, rows, t, boot


def test_wait_is_honoured_for_wait_s_and_blocker_comes_only_from_observed_window(monkeypatch):
    sc, rows, t, boot = _scenario(monkeypatch, "weather", "wind_step", 100_000)
    frame = SimpleNamespace(remaining_energy_wh=None)
    sc._goal_step(frame)
    assert [r["message_type"] for r in rows if r["message_type"] == "goal_wait"] == ["goal_wait"]
    n_obs = len([r for r in rows if r["message_type"] == "goal_obs"])
    t[0] = 10.0  # inside the 15 s wait: no new decision, no new waits consumed
    sc._goal_step(frame)
    assert sc.goal["session"].waits == 1
    assert len([r for r in rows if r["message_type"] == "goal_obs"]) == n_obs
    t[0] = 16.0
    sc._goal_step(frame)
    assert sc.goal["session"].waits == 2


def test_blocker_clears_when_the_fault_window_ends(monkeypatch):
    sc, rows, t, boot = _scenario(monkeypatch, "occlusion", "target_lost", 50_000)
    frame = SimpleNamespace(remaining_energy_wh=None)
    sc._goal_step(frame)
    assert sc._goal_state["blocker"] == "occluded"
    boot[0] = 60_000  # window over: target visible again
    t[0] = 16.0
    sc._goal_step(frame)
    assert sc._goal_state["blocker"] == "none"
    assert sc.goal["session"].phase is GoalPhase.ACTIVE


def _compact_scenario(monkeypatch, name, kind, replies):
    from multidetect.sim_teacher import x1_scenario as mod
    from multidetect.sim_teacher.x1_goal_model import make_post_goal
    from multidetect.sim_teacher.x1_scenario import CollectorScenario

    t = [0.0]
    monkeypatch.setattr(mod.time, "monotonic", lambda: t[0])
    sc = CollectorScenario((SimpleNamespace(kind=kind, end_ms=10**9),), clearance=None)
    rows = []
    sc.record = rows.append
    sc.clock = lambda: 10_000
    sc.worker = SimpleNamespace(timeline=SimpleNamespace(origin=0))
    seen = []
    post = make_post_goal(1, record=rows.append, opener=lambda req, timeout: _Reply(replies.pop(0), seen, req))
    sc.attach_goal(compact_reply=post, config=gs.COMPACT_CONFIGS[name], replan=gs.no_candidate)
    sc.native = None
    sc.processed_events.add(0)
    return sc, rows, t, seen


class _Reply:
    def __init__(self, content, seen, req):
        import json as _json
        self.body = _json.dumps({"choices": [{"message": {"content": content}}]}).encode()
        seen.append(_json.loads(req.data))

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, n):
        return self.body


def test_compact_weather_model_waits_then_budget_forces_return(monkeypatch):
    sc, rows, t, seen = _compact_scenario(monkeypatch, "weather", "wind_step", ['{"a":"wait","w":10}'] * 3)
    frame = SimpleNamespace(remaining_energy_wh=None)
    for now in (0.0, 11.0, 22.0):
        t[0] = now
        sc._goal_step(frame)
    session = sc.goal["session"]
    assert session.waits == 2 and session.phase is GoalPhase.RETURNING
    assert session.log[-1]["reason"] == "wait budget exhausted"
    turns = [r for r in rows if r["message_type"] == "goal_compact_turn"]
    assert len(turns) == 3 and all(r["goal_action"]["kind"] == "wait" for r in turns)
    assert "Altair goal planner" in seen[0]["messages"][0]["content"]
    user = seen[0]["messages"][1]["content"]
    assert user.startswith("goal:\nplan_finished=false") and "blocker=weather" in user and "waits_used=0/2" in user and "idle_rounds=0/3" in user
    assert seen[0]["response_format"]["json_schema"]["schema"]


@pytest.mark.parametrize(("kind", "phase"), [
    ("continue", GoalPhase.ACTIVE), ("return", GoalPhase.RETURNING),
])
def test_compact_bare_reply_reaches_goal_session(monkeypatch, kind, phase):
    raw = f' {{"a":"{kind}"}} '
    sc, rows, _, seen = _compact_scenario(monkeypatch, "occlusion", "target_lost", [raw])
    sc.goal["host"].replan = lambda *_: pytest.fail("bare goal action must not replan")
    sc._goal_step(SimpleNamespace(remaining_energy_wh=None))
    session = sc.goal["session"]
    assert session.phase is phase
    assert session.log[-1] == {"move": kind, "reason": "compact goal reply", "forced": False, "phase": phase.value}
    assert session.waits == session.degrades == 0
    assert len(seen) == 1
    assert [row for row in rows if row["message_type"] == "goal_compact_turn"] == [{
        "message_type": "goal_compact_turn", "output_format": "compact",
        "model_output": raw, "goal_action": {"kind": kind, "params": {}},
    }]
    assert bool(sc.goal["port"].returns) is (phase is GoalPhase.RETURNING)


@pytest.mark.parametrize("raw", ['{"a":"retask","p":"menu"}', '{"t":"look"}', '{"a":"fly"}'])
def test_compact_bad_reply_returns_instead_of_stranding(monkeypatch, raw):
    sc, rows, _, _ = _compact_scenario(monkeypatch, "occlusion", "target_lost", [raw])
    sc.goal["host"].replan = lambda *_: pytest.fail("rejected goal reply must not replan")
    sc._goal_step(SimpleNamespace(remaining_energy_wh=None))
    session = sc.goal["session"]
    assert session.phase is GoalPhase.RETURNING
    assert session.log[-1]["reason"] == "compact goal reply unusable: compact_goal_action_not_allowed"
    assert [row for row in rows if row["message_type"] == "goal_compact_turn"] == [{
        "message_type": "goal_compact_turn", "output_format": "compact",
        "model_output": raw, "compact_rejection": "compact_goal_action_not_allowed",
    }]


def test_compact_nofly_has_no_wait_budget_so_any_reply_becomes_return(monkeypatch):
    sc, rows, t, seen = _compact_scenario(monkeypatch, "nofly", "no_fly", ['{"a":"wait","w":5}'])
    sc._goal_step(SimpleNamespace(remaining_energy_wh=None))
    assert sc.goal["session"].phase is GoalPhase.RETURNING
    assert sc.goal["session"].log[-1]["forced"]


def test_nofly_detail_names_a_target_inside_the_zone(monkeypatch):
    from types import SimpleNamespace as NS

    sc, rows, t, boot = _scenario(monkeypatch, "nofly", "no_fly", 100_000)
    sc.fence_home_ne = (10.0, 20.0)
    cmd = NS(kind="reposition", target_ned=(300.0, 0.0, -85.0))
    sc.fence_steps = (NS(command=cmd),)
    sc.fence_centre_ne = ((310.0, 20.0), 35.0)  # covers the destination at (310, 20)
    assert sc._goal_active_blocker() == ("no_fly", gs.NO_FLY_TARGET_INSIDE)
    sc.fence_centre_ne = ((600.0, 20.0), 35.0)
    assert sc._goal_active_blocker() == ("no_fly", gs.NO_FLY_OBSERVED)
    sc.goal_observation_radius_m = 65.0
    sc.fence_centre_ne = ((370.0, 20.0), 35.0)  # 60 m from the destination: outside the zone, inside zone + range
    assert sc._goal_active_blocker() == ("no_fly", gs.NO_FLY_OBSERVATION_INTERSECT)
    sc.fence_centre_ne = ((600.0, 20.0), 35.0)
    assert sc._goal_active_blocker() == ("no_fly", gs.NO_FLY_OBSERVED)
    sc.goal_observation_radius_m = None  # default 65 m applies; 60 m from the destination is inside zone + range
    sc.fence_centre_ne = ((370.0, 20.0), 35.0)
    assert sc._goal_observation_range() == (65.0, "default_65")
    assert sc._goal_active_blocker() == ("no_fly", gs.NO_FLY_OBSERVATION_INTERSECT)
    sc.decision = NS(last_retask_observe_radius_m=20.0)
    # the retask menu gives its own radius: 60 m > 35 + 20
    assert sc._goal_observation_range() == (20.0, "retask_menu")
    assert sc._goal_active_blocker() == ("no_fly", gs.NO_FLY_OBSERVED)
    sc.goal_observation_radius_m = 80.0
    assert sc._goal_observation_range() == (80.0, "explicit")
    sc.fence_centre_ne = None
    assert sc._goal_active_blocker() == ("no_fly", gs.NO_FLY_OBSERVED)


def test_nofly_detail_strings_are_the_fl18_text_exactly():
    assert gs.NO_FLY_TARGET_INSIDE == "目标位于禁飞区内"
    assert gs.NO_FLY_OBSERVATION_INTERSECT == "禁飞区与观测范围相交"


def test_compact_decider_audits_through_a_record_bound_after_attach(monkeypatch):
    from multidetect.sim_teacher.x1_scenario import CollectorScenario

    sc = CollectorScenario((), clearance=None)
    assert not hasattr(sc, "record")  # attach_goal runs before bind() in the demo
    sc.attach_goal(compact_reply=lambda obs, session, **kw: '{"a":"continue"}', config={"max_wait_s": 30.0})
    rows = []
    sc.record = rows.append  # bind() sets it later
    from multidetect.autonomy.goal_session import GoalObservation, GoalSession

    decision = sc.goal["session"].decider(GoalObservation(plan_finished=True), sc.goal["session"])
    assert decision.move.value == "continue"
    assert [r["message_type"] for r in rows] == ["goal_compact_turn"]
