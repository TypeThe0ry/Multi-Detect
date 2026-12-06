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


class GoalHost:
    """Opt-in wrapper: a finished plan does not end the mission until landed home.

    Sets ``supervisor.goal_mode`` so the supervisor stops self-finishing, then on
    each call checks the goal state.  ``landed`` is read from telemetry by the
    caller.  The summary is written once the session reaches COMPLETE/ABORTED.
    """

    def __init__(self, supervisor: Any, session: GoalSession, replan: Replan | None = None,
                 classify: Callable[[Any], tuple[Blocker, str]] | None = None) -> None:
        self.supervisor = supervisor
        self.session = session
        self.replan = replan
        self.classify = classify or (lambda sup: (Blocker.NONE, ""))
        self.last_obs: GoalObservation | None = None
        supervisor.goal_mode = True

    def step(self, *, landed: bool, goal_satisfied: bool = False) -> GoalDecision:
        sup = self.supervisor
        blocker, detail = self.classify(sup)
        landed_home = bool(landed) and self.session.phase is GoalPhase.RETURNING
        obs = observe(sup, blocker=blocker, detail=detail,
                      goal_satisfied=goal_satisfied, landed_home=landed_home)
        self.last_obs = obs
        decision = apply(self.session, sup, obs, self.replan)
        record = getattr(sup, "_record", None)
        if callable(record):  # downlink to the ground station (Polaris goal panel)
            record("goal_state", phase=self.session.phase.value, move=decision.move.value,
                   reason_zh=decision.reason, blocker=blocker.value)
        if self.session.phase in (GoalPhase.COMPLETE, GoalPhase.ABORTED):
            done = self.session.phase is GoalPhase.COMPLETE
            sup.finish("goal_complete" if done else "goal_aborted")
        return decision
