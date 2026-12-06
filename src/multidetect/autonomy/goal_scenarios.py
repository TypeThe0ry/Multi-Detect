"""Scenario deciders for --goal-mode acceptance flights.

Each decider is a pure function of the observation and the session counters (no planning, no
model): it only chooses the next *move* the goal loop is allowed to make.  Enacting a RETASK or
DEGRADE needs a signed candidate path that X1 does not have, so ``replan`` returns None and the
session logs ``retask_unavailable``; the deciders then move on, ending in RETURN.
"""

from __future__ import annotations

from multidetect.autonomy.goal_session import (
    Blocker, GoalDecision, GoalMove, GoalObservation, GoalSession,
)

WAIT_S = 15.0
SCENARIOS = ("weather", "occlusion", "nofly")
# blocker_detail strings are the FL18 training text, character for character:
NO_FLY_TARGET_INSIDE = "目标位于禁飞区内"  # the target itself is inside the zone -> return
NO_FLY_OBSERVATION_INTERSECT = "禁飞区与观测范围相交"  # the zone only intersects the observation range -> degrade
NO_FLY_OBSERVED = "no_fly_observed"  # a zone appeared; neither condition is established


def weather(obs: GoalObservation, session: GoalSession) -> GoalDecision:
    # The session turns the third WAIT into a forced RETURN ("wait budget exhausted").
    return GoalDecision(GoalMove.WAIT, "weather: wait for the wind to ease", {"wait_s": WAIT_S})


def occlusion(obs: GoalObservation, session: GoalSession) -> GoalDecision:
    retasks = sum(1 for row in session.log if row["move"] == GoalMove.RETASK.value)
    if session.waits == 0:
        return GoalDecision(GoalMove.WAIT, "target occluded: wait once", {"wait_s": WAIT_S})
    if retasks == 0:
        return GoalDecision(GoalMove.RETASK, "target still occluded: try another view angle")
    if session.degrades == 0:
        return GoalDecision(GoalMove.DEGRADE, "no new angle: shrink the task", {"scope": "shrink_radius"})
    return GoalDecision(GoalMove.RETURN, "occlusion persists after wait, retask and degrade")


def nofly(obs: GoalObservation, session: GoalSession) -> GoalDecision:
    return GoalDecision(GoalMove.RETURN, "restricted airspace appeared on the route")


DECIDERS = {"weather": weather, "occlusion": occlusion, "nofly": nofly}
CONFIGS = {"weather": {"max_waits": 2, "max_wait_s": 30.0}, "occlusion": {}, "nofly": {}}
# Model-driven goal turns (compact wait/degrade replies): the session budgets are what bound the model.
# nofly has no wait/degrade budget, so any reply is overridden into a RETURN by the session.
COMPACT_CONFIGS = {"weather": {"max_waits": 2, "max_wait_s": 30.0},
                   "occlusion": {"max_waits": 1, "max_degrades": 1, "max_wait_s": 30.0},
                   "nofly": {"max_waits": 0, "max_degrades": 0, "max_wait_s": 30.0}}
BLOCKERS = {"weather": Blocker.WEATHER, "occlusion": Blocker.OCCLUDED, "nofly": Blocker.NO_FLY}


def no_candidate(move, params, obs):
    """replan: X1 has no approved retask/degrade path; the session records that, nothing is invented."""
    return None
