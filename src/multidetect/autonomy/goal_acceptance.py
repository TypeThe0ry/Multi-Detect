"""Acceptance verdict for a goal-mode flight (the suite's flight_pass is not written for it).

A goal flight passes when the session completed after a confirmed landing.  Whether
the *model* chose to return is reported separately (``return_origin``) so a flight
saved by a code backstop is never counted as model capability.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

BACKSTOP_REASONS = {
    "energy/time margin exhausted": "energy_backstop",
    "idle budget exhausted": "budget_backstop",
    "decision budget exhausted": "budget_backstop",
    "wait budget exhausted": "budget_backstop",
    "degrade budget exhausted": "budget_backstop",
    "invalid wait_s": "invalid_model_output",
    "invalid degrade scope": "invalid_model_output",
}


def return_origin(summary: Mapping[str, Any]) -> str:
    """Who decided the return: model, energy_backstop, budget_backstop, executor or none."""
    for row in summary.get("log") or []:
        if row.get("move") != "return":
            continue
        reason = str(row.get("reason", ""))
        if reason in BACKSTOP_REASONS:
            return BACKSTOP_REASONS[reason]
        if reason.startswith("decider failed"):
            return "invalid_model_output"
        if not row.get("forced"):
            return "model"
        return "goal_rule"  # goal satisfied or another forced rule
    return "none"


def evaluate_goal_flight(
    summary: Mapping[str, Any] | None,
    *,
    landing_offset_m: float | None = None,
    home_radius_m: float | None = None,
) -> dict[str, Any]:
    reasons: list[str] = []
    if not summary:
        return {"verdict": "fail", "reasons": ["no goal_summary"], "return_origin": "none"}
    if summary.get("status") != "goal_complete" or summary.get("phase") != "complete":
        reasons.append(f"session not complete: {summary.get('status')}/{summary.get('phase')}")
    if (summary.get("decision_latency") or {}).get("fallback_preempted_count", 0):
        reasons.append("backstop preempted a pending decision")
    home = "unverified"
    if landing_offset_m is not None and home_radius_m is not None:
        home = "verified" if landing_offset_m <= home_radius_m else "outside_radius"
        if home == "outside_radius":
            reasons.append(f"landed {landing_offset_m:.1f} m from home (> {home_radius_m:.1f} m)")
    verdict = "fail" if reasons else ("pass" if home == "verified" else "pass_home_unverified")
    return {
        "verdict": verdict,
        "reasons": reasons,
        "home_proximity": home,
        "return_origin": return_origin(summary),
        "touchdown_certified": summary.get("touchdown_certified"),
        "completion": summary.get("completion", "goal_return"),
    }
