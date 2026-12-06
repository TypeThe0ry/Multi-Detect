"""Binds GoalSession to a MissionSupervisor: observe state, apply the chosen move.

The driver never plans.  Retask and degrade candidates come from an injected
``replan`` callable (Altair plus the planner); the supervisor still validates the
candidate against the signed envelope, budget and reserves before switching.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from multidetect.autonomy.goal_session import (
    Blocker,
    GoalDecision,
    GoalMove,
    GoalObservation,
    GoalPhase,
    GoalSession,
)

Replan = Callable[[GoalMove, dict, GoalObservation], Any]


def observe(supervisor: Any, *, blocker: Blocker = Blocker.NONE, detail: str = "",
            goal_satisfied: bool = False, landed_home: bool = False) -> GoalObservation:
    """Build a GoalObservation from supervisor telemetry (margins may be unknown)."""
    estimate = getattr(supervisor, "energy_estimate", None) or {}
    remaining = getattr(supervisor, "_remaining_energy", None)
    need = estimate.get("return_energy_wh")
    reserve = float(estimate.get("reserve_energy_wh") or 0.0)
    energy_margin = None if remaining is None or need is None else remaining - need - reserve
    if blocker is Blocker.NONE and getattr(supervisor, "action", "continue") != "continue":
        if "energy" in str(getattr(supervisor, "reason", "")):
            blocker = Blocker.LOW_ENERGY
    return GoalObservation(
        plan_finished=bool(getattr(supervisor.executor, "done", False)) and not landed_home,
        goal_satisfied=goal_satisfied,
        blocker=blocker,
        energy_margin_wh=energy_margin,
        time_margin_s=estimate.get("action_margin_s"),
        landed_home=landed_home,
        detail=detail[:80],
    )


def apply(session: GoalSession, supervisor: Any, obs: GoalObservation,
          replan: Replan | None = None) -> GoalDecision:
    """Run one goal step and enact it; returns the decision for the host/log."""
    decision = session.step(obs)
    move = decision.move
    if move is GoalMove.RETURN and session.phase is GoalPhase.RETURNING:
        supervisor.report_envelope_violation(
            f"goal session: {decision.reason}", action="return_now"
        )
    elif move in (GoalMove.RETASK, GoalMove.DEGRADE) and replan is not None:
        candidate = replan(move, decision.params, obs)
        if candidate is None:
            session.log.append({"move": "retask_unavailable", "reason": "no candidate",
                                "forced": True, "phase": session.phase.value})
        else:
            supervisor.request_retask(candidate, mode="replace", planner=lambda: candidate)
    return decision
