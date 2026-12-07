"""Goal-layer decider that asks the model for one compact reply (continue/return/wait/degrade).

Shared by the SITL scenario and the onboard assembly.  The callback ``compact_reply(obs, session, *,
system_prompt, response_schema)`` returns the model's raw text; the strict decoder and GoalSession's own
validation stay authoritative.  A reply that cannot be decoded, or a model turn that failed, becomes RETURN:
a failed goal turn must never leave the vehicle waiting.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from multidetect.autonomy.goal_session import GoalConfig, GoalDecision, GoalMove
from multidetect.autonomy.x1_compact_turn import CompactTurnError, compact_json_schema, decode_compact_goal_turn
from multidetect.autonomy.x1_goal_action import GoalActionLimits, compact_goal_prompt


def make_compact_goal_decider(compact_reply: Callable[..., Any], config: GoalConfig,
                              audit: Callable[[dict], None]):
    limits = GoalActionLimits(max_wait_s=int(config.max_wait_s), degrade_scopes=tuple(config.degrade_scopes))
    prompt, schema = compact_goal_prompt(limits), compact_json_schema({}, goal_mode=True, goal_limits=limits)

    def decide(obs, session):
        try:
            raw = compact_reply(obs, session, system_prompt=prompt, response_schema=schema)
            action = decode_compact_goal_turn(raw, goal_limits=limits, audit=audit)
        except (CompactTurnError, TimeoutError, OSError) as exc:
            return GoalDecision(GoalMove.RETURN, f"compact goal reply unusable: {exc}"[:80])
        return GoalDecision(GoalMove(action.kind), "compact goal reply", dict(action.params))

    decide.compact_reply = compact_reply
    return decide
