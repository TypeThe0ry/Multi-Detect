from types import SimpleNamespace

from multidetect.autonomy import goal_driver
from multidetect.autonomy.goal_session import (
    GoalDecision,
    GoalMove,
    GoalPhase,
    GoalSession,
)


class FakeSup:
    def __init__(self):
        self.executor = SimpleNamespace(done=False)
        self.energy_estimate = {
            "return_energy_wh": 10.0, "reserve_energy_wh": 5.0, "action_margin_s": 90,
        }
        self._remaining_energy = 40.0
        self.action = "continue"
        self.reason = ""
        self.returned = []
        self.retasks = []

    def report_envelope_violation(self, reason, *, action):
        self.returned.append((reason, action))
        return action

    def request_retask(self, candidate, *, mode, planner):
        self.retasks.append(candidate)
        return True


def test_observe_margins():
    obs = goal_driver.observe(FakeSup())
    assert obs.energy_margin_wh == 25.0 and obs.time_margin_s == 90


def test_low_margin_forces_return_through_supervisor():
    sup = FakeSup()
    sup._remaining_energy = 12.0
    s = GoalSession(lambda o, s: GoalDecision(GoalMove.RETASK, "x"))
    d = goal_driver.apply(s, sup, goal_driver.observe(sup))
    assert d.move is GoalMove.RETURN and sup.returned[0][1] == "return_now"


def test_retask_uses_replan_candidate():
    sup = FakeSup()
    sup.executor.done = True
    s = GoalSession(lambda o, s: GoalDecision(GoalMove.RETASK, "x"))
    goal_driver.apply(s, sup, goal_driver.observe(sup), lambda m, p, o: "plan-B")
    assert sup.retasks == ["plan-B"] and s.phase is GoalPhase.ACTIVE


def test_no_candidate_is_logged_not_fatal():
    sup = FakeSup()
    sup.executor.done = True
    s = GoalSession(lambda o, s: GoalDecision(GoalMove.RETASK, "x"))
    goal_driver.apply(s, sup, goal_driver.observe(sup), lambda m, p, o: None)
    assert s.log[-1]["move"] == "retask_unavailable"


def test_host_finishes_only_after_landed_home():
    sup = FakeSup()
    sup.finished = []
    sup.finish = sup.finished.append
    sup.executor.done = True
    host = goal_driver.GoalHost(sup, GoalSession(lambda o, s: GoalDecision(GoalMove.RETURN, "x")))
    assert sup.goal_mode is True
    host.step(landed=True)  # not returning yet: landed flag ignored
    assert sup.finished == [] and host.session.phase is GoalPhase.RETURNING
    host.step(landed=True)
    assert sup.finished == ["goal_complete"]


def test_host_records_goal_state_for_ground_station():
    sup = FakeSup()
    sup.events = []
    sup._record = lambda kind, **kw: sup.events.append((kind, kw))
    host = goal_driver.GoalHost(sup, GoalSession(lambda o, s: GoalDecision(GoalMove.RETURN, "x")))
    host.step(landed=False)
    assert sup.events[0][0] == "goal_state" and sup.events[0][1]["phase"] == "active"
