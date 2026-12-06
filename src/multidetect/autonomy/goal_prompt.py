"""Exact user-message text for the goal-layer model turn (FL19 training and live use share it).

One line per field, fixed order, fixed number formatting.  Training rows must be
built with ``render_goal_observation`` so the model sees the same bytes in flight.
The goal callback offers four actions (retask stays on the X1 executor round via
its retask_menu, so goal and executor turns do not compete for the same action).
"""

from __future__ import annotations

from multidetect.autonomy.goal_session import GoalConfig, GoalObservation

GOAL_ACTIONS = ("continue", "wait", "degrade", "return")


def _num(value: float | None, digits: int = 1) -> str:
    return "null" if value is None else f"{value:.{digits}f}"


def render_goal_observation(
    obs: GoalObservation,
    *,
    waits_used: int,
    degrades_used: int,
    idle_rounds: int = 0,
    battery_pct: float | None = None,
    estimate_source: str | None = None,
    config: GoalConfig | None = None,
) -> str:
    cfg = config or GoalConfig()
    scopes = ",".join(cfg.degrade_scopes)
    lines = [
        "goal:",
        f"plan_finished={str(obs.plan_finished).lower()}",
        f"goal_satisfied={str(obs.goal_satisfied).lower()}",
        f"blocker={obs.blocker.value}",
        f"blocker_detail={obs.detail[:80]}",
        f"energy_margin_wh={_num(obs.energy_margin_wh)}",
        f"time_margin_s={_num(obs.time_margin_s, 0)}",
        f"battery_pct={_num(battery_pct, 0)}",
        f"margin_source={estimate_source or 'none'}",
        f"waits_used={waits_used}/{cfg.max_waits}",
        f"degrades_used={degrades_used}/{cfg.max_degrades}",
        f"idle_rounds={idle_rounds}/{cfg.max_idle}",
        f"max_wait_s={int(cfg.max_wait_s)}",
        f"degrade_scopes={scopes}",
        f"actions={','.join(GOAL_ACTIONS)}",
    ]
    return "\n".join(lines)
