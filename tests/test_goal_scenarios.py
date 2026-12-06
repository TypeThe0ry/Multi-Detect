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
