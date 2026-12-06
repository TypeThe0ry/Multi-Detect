"""Goal-layer hand-off types and the opt-in compact goal prompt."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from .serialization import canonical_json


@dataclass(frozen=True, slots=True)
class GoalAction:
    kind: Literal["continue", "return", "wait", "degrade"]
    params: dict[str, int | str]


@dataclass(frozen=True, slots=True)
class GoalActionLimits:
    # These limits govern wait and degrade. Continue and return are always available.
    # Defaults mirror goal_session.GoalConfig on the goal-sitl line.
    max_wait_s: int = 120
    degrade_scopes: tuple[str, ...] = ("shrink_radius", "shorter_dwell", "skip_leg")


BARE_GOAL_ACTIONS = ("continue", "return")
DEFAULT_GOAL_LIMITS = GoalActionLimits()


def compact_goal_prompt(limits: GoalActionLimits = DEFAULT_GOAL_LIMITS) -> str:
    """System text for the goal-only callback and its training examples."""
    actions = [canonical_json({"a": action}) for action in BARE_GOAL_ACTIONS]
    if limits.max_wait_s >= 1:
        actions.append(f'{{"a":"wait","w":N}} with integer seconds 1 through {limits.max_wait_s}')
    if limits.degrade_scopes:
        scopes = ", ".join(canonical_json(scope) for scope in limits.degrade_scopes)
        actions.append(f'{{"a":"degrade","s":S}} with S one of {scopes}')
    return ("You are the Altair goal planner. Return exactly one compact JSON object. "
            "Goal actions: " + " or ".join(actions) + ". Omit all other keys. Retask belongs to the X1 executor round.")
