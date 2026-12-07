"""Onboard goal mode: signed package opt-in, GoalHost on the supervisor, compact Altair goal turns."""
import json
from types import SimpleNamespace

import pytest

from multidetect.autonomy.goal_session import GoalPhase
from multidetect.autonomy.onboard_policy_parts.goal import (
    OnboardGoal, attach_goal, goal_mode_enabled, make_goal_reply,
)


class FakeSup:
    def __init__(self):
        self.executor = SimpleNamespace(done=False)
        self.energy_estimate = {"return_energy_wh": 10.0, "reserve_energy_wh": 5.0, "action_margin_s": 600}
        self._remaining_energy = 100.0
        self.action, self.reason = "continue", ""
        self.returned, self.finished, self.rows = [], [], []
        self.log = SimpleNamespace(append=lambda kind, t, **f: self.rows.append((kind, f)))

    def report_envelope_violation(self, reason, *, action):
        self.returned.append((reason, action))
        return action

    def finish(self, status="stopped"):
        self.finished.append(status)


def _goal(replies):
    sup, now = FakeSup(), [0.0]
    calls = []

    def reply(obs, session, *, system_prompt, response_schema):
        calls.append(obs)
        item = replies.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    goal = OnboardGoal(sup, reply, clock=lambda: now[0])
    return goal, sup, now, calls


def test_goal_mode_is_off_unless_the_signed_package_enables_it():
    on = SimpleNamespace(document={"goal_mode": {"enabled": True}})
    assert goal_mode_enabled(on) and not goal_mode_enabled(SimpleNamespace(document={}))
    assert not goal_mode_enabled(SimpleNamespace(document={"goal_mode": {"enabled": False}}))
    loaders = dict(load_http_json=lambda: None, load_runner_type=lambda: object)
    assert attach_goal(object(), FakeSup(), SimpleNamespace(document={}), **loaders) is None
    sup = FakeSup()
    attached = attach_goal(object(), sup, on, **loaders)
    assert isinstance(attached, OnboardGoal) and sup.goal_mode is True


def test_running_plan_makes_no_model_call_and_a_finished_plan_asks_altair():
    goal, sup, now, calls = _goal(['{"a":"return"}'])
    goal.step(landed=False)
    assert calls == [] and sup.returned == []
    sup.executor.done = True
    now[0] = 2.0
    goal.step(landed=False)
    assert len(calls) == 1 and sup.returned and sup.returned[0][1] == "return_now"


def test_model_turns_are_rate_limited_and_waits_are_honoured():
    goal, sup, now, calls = _goal(['{"a":"wait","w":30}', '{"a":"return"}'])
    sup.executor.done = True
    goal.step(landed=False)
    assert len(calls) == 1 and goal.session.waits == 1
    for t in (1.0, 10.0, 29.0):
        now[0] = t
        goal.step(landed=False)
    assert len(calls) == 1  # still inside the 30 s wait
    now[0] = 31.0
    goal.step(landed=False)
    assert len(calls) == 2 and goal.session.phase is GoalPhase.RETURNING


def test_continue_forever_is_bounded_by_the_idle_budget_then_landing_completes_the_goal():
    goal, sup, now, calls = _goal(['{"a":"continue"}'] * 8)
    sup.executor.done = True
    for step in range(8):
        now[0] = 2.0 * step
        goal.step(landed=False)
        if goal.session.phase is GoalPhase.RETURNING:
            break
    assert goal.session.phase is GoalPhase.RETURNING and len(sup.returned) == 1
    assert "idle budget exhausted" in sup.returned[0][0]
    assert sup.finished == []  # not finished until landing is confirmed
    now[0] += 2.0
    goal.step(landed=True)
    assert sup.finished == ["goal_complete"]
    summary = [row for kind, row in sup.rows if kind == "goal_summary"]
    assert len(summary) == 1 and summary[0]["status"] == "goal_complete"
    assert goal.step(landed=True) is None  # once


@pytest.mark.parametrize("reply", ['{"a":"fly"}', "not json", ConnectionRefusedError("no runner")])
def test_a_bad_reply_or_failed_model_turn_returns_instead_of_stranding(reply):
    goal, sup, now, calls = _goal([reply])
    sup.executor.done = True
    goal.step(landed=False)
    assert goal.session.phase is GoalPhase.RETURNING and sup.returned


def test_goal_reply_uses_the_policy_runner_and_the_shared_observation_text():
    seen = {}

    def http(runner, legacy, url, body, *, timeout, runner_type):
        seen.update(url=url, body=body, timeout=timeout)
        return {"choices": [{"message": {"content": '{"a":"continue"}'}}]}

    import multidetect.autonomy.onboard_policy_parts.goal as mod

    mod_planning = mod.planning_http
    mod.planning_http = http
    try:
        policy = SimpleNamespace(slow=SimpleNamespace(port=9123))
        reply = make_goal_reply(policy, load_http_json=lambda: None, load_runner_type=lambda: object)
        goal, sup, now, calls = _goal([])
        out = reply(SimpleNamespace(plan_finished=True, goal_satisfied=False, blocker=SimpleNamespace(value="none"),
                                    detail="", energy_margin_wh=None, time_margin_s=None),
                    goal.session, system_prompt="sys", response_schema={"type": "object"})
        assert out == '{"a":"continue"}' and seen["url"].endswith(":9123/v1/chat/completions")
        user = seen["body"]["messages"][1]["content"]
        assert user.startswith("goal:\nplan_finished=true") and "idle_rounds=0/3" in user
        assert seen["body"]["response_format"]["json_schema"]["schema"] == {"type": "object"}
        with pytest.raises(ConnectionRefusedError):
            make_goal_reply(SimpleNamespace(slow=None), load_http_json=lambda: None,
                            load_runner_type=lambda: object)(None, None, system_prompt="", response_schema={})
    finally:
        mod.planning_http = mod_planning


def _example():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    return json.loads((root / "configs/onboard/mission-package-count-cones-example.json").read_text(encoding="utf-8"))


def test_policy_attaches_goal_only_for_a_goal_mode_package_and_steps_it_each_frame(tmp_path):
    from onboard_factories import make_policy

    from multidetect.autonomy.mission_package import load_mission_package

    policy = make_policy(work_dir=tmp_path, config={"mission": "operator_link"})
    plain = policy.admit_operator_package(load_mission_package(_example()))
    assert policy.goal is None and plain.goal_mode is False

    document = _example()
    document["goal_mode"] = {"enabled": True}
    supervisor = policy.admit_operator_package(load_mission_package(document))
    assert isinstance(policy.goal, OnboardGoal) and supervisor.goal_mode is True

    steps = []
    policy.goal.step = lambda *, landed: steps.append(landed)
    policy.supervisor.evaluate = lambda **kw: "return_now"  # take the supervised branch, which returns early
    policy.supervisor.next_action = lambda **kw: ("hold", {})
    policy._act_impl({"landed": True, "ground_events": [], "mission_estimates": {}}, pose_ned=(0.0, 0.0, -10.0),
                     yaw_deg=0.0)
    assert steps == [True]
