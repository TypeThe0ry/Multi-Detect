"""Goal-layer hand-off types and the opt-in compact goal prompt."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from .serialization import canonical_json


@dataclass(frozen=True, slots=True)
class GoalAction:
    kind: Literal["wait", "degrade"]
    params: dict[str, int | str]


@dataclass(frozen=True, slots=True)
class GoalActionLimits:
    # Defaults mirror goal_session.GoalConfig on the goal-sitl line.
    max_wait_s: int = 120
    degrade_scopes: tuple[str, ...] = ("shrink_radius", "shorter_dwell", "skip_leg")


DEFAULT_GOAL_LIMITS = GoalActionLimits()


def compact_goal_prompt(limits: GoalActionLimits = DEFAULT_GOAL_LIMITS) -> str:
    """System text for the goal-only callback and its training examples."""
    actions = []
    if limits.max_wait_s >= 1:
        actions.append(f'{{"a":"wait","w":N}} with integer seconds 1 through {limits.max_wait_s}')
    if limits.degrade_scopes:
        scopes = ", ".join(canonical_json(scope) for scope in limits.degrade_scopes)
        actions.append(f'{{"a":"degrade","s":S}} with S one of {scopes}')
    if not actions:
        raise ValueError("compact_no_offered_turn")
    return ("You are the Altair goal planner. Return exactly one compact JSON object. "
            "Goal actions: " + " or ".join(actions) + ". Omit all other keys.")
