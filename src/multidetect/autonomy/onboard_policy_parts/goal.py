"""Onboard goal mode: GoalHost on the MissionSupervisor with an Altair goal-turn decider.

Enabled only by a signed package carrying ``goal_mode.enabled: true`` (default off).  The supervisor then
stops finishing itself when the plan ends; the session keeps deciding (continue / wait / degrade / return) until the
vehicle is landed at home, and only then writes ``goal_complete``.  The deterministic parts stay in
GoalSession: energy/time margin returns, wait/degrade/idle budgets, and "a failed or invalid model turn returns".
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from multidetect.autonomy.goal_compact_decider import make_compact_goal_decider
from multidetect.autonomy.goal_driver import GoalHost
from multidetect.autonomy.goal_prompt import render_goal_observation
from multidetect.autonomy.goal_session import GoalConfig, GoalMove, GoalPhase, GoalSession
from multidetect.autonomy.onboard_policy_parts.planning_http import planning_http

DECISION_PERIOD_S = 1.0  # at most one model turn per second while the session is deciding


def goal_mode_enabled(package: Any) -> bool:
    return (getattr(package, "document", {}).get("goal_mode") or {}).get("enabled") is True


def make_goal_reply(policy: Any, *, load_http_json: Callable[[], Callable[..., Any]],
                    load_runner_type: Callable[[], Any], timeout_s: float = 10.0) -> Callable[..., str]:
    """``compact_reply`` callback over the policy's own Altair runner (same guarded HTTP as planning)."""

    def reply(obs, session, *, system_prompt, response_schema):
        runner = getattr(policy, "slow", None)
        if runner is None or not hasattr(runner, "port"):
            raise ConnectionRefusedError("goal model unavailable: no runner")
        user = render_goal_observation(obs, waits_used=session.waits, degrades_used=session.degrades,
                                       idle_rounds=session.idle, config=session.config)
        response = planning_http(
            runner, load_http_json(), f"http://127.0.0.1:{runner.port}/v1/chat/completions",
            {"model": "local", "temperature": 0, "max_tokens": 32,
             "messages": [{"role": "system", "content": system_prompt}, {"role": "user", "content": user}],
             "response_format": {"type": "json_schema",
                                 "json_schema": {"name": "goal_turn", "strict": True, "schema": response_schema}}},
            timeout=timeout_s, runner_type=load_runner_type())
        return response["choices"][0]["message"].get("content", "")

    return reply


class OnboardGoal:
    """Per-frame driver: one GoalHost step per frame, model turns rate-limited and wait-honouring."""

    def __init__(self, supervisor: Any, compact_reply: Callable[..., str], *, config: GoalConfig | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.supervisor = supervisor
        self.clock = clock
        config = config or GoalConfig()
        log = getattr(supervisor, "log", None)

        def audit(row: dict) -> None:
            if log is not None:
                kind = row.get("message_type", "goal_compact_turn")
                log.append(kind, clock(), **{k: v for k, v in row.items() if k != "message_type"})

        self.session = GoalSession(make_compact_goal_decider(compact_reply, config, audit), config)
        self.host = GoalHost(supervisor, self.session)  # sets supervisor.goal_mode = True
        self._next_at = 0.0
        self._summary_written = False

    def step(self, *, landed: bool):
        if self._summary_written:
            return None
        now = self.clock()
        returning = self.session.phase in (GoalPhase.RETURNING, GoalPhase.COMPLETE)
        if not returning and now < self._next_at:
            return None
        decision = self.host.step(landed=landed)
        if decision.move is GoalMove.WAIT:
            self._next_at = now + float(decision.params.get("wait_s", DECISION_PERIOD_S))
        else:
            self._next_at = now + DECISION_PERIOD_S
        if self.session.phase in (GoalPhase.COMPLETE, GoalPhase.ABORTED):
            self._summary_written = True
            log = getattr(self.supervisor, "log", None)
            if log is not None:
                log.append("goal_summary", now, status="goal_complete" if self.session.phase is GoalPhase.COMPLETE
                           else "goal_aborted", decisions=self.session.decisions, waits=self.session.waits,
                           degrades=self.session.degrades, idle=self.session.idle, moves=list(self.session.log))
        return decision


def attach_goal(policy: Any, supervisor: Any, package: Any, *, load_http_json: Callable[[], Callable[..., Any]],
                load_runner_type: Callable[[], Any]) -> OnboardGoal | None:
    """Return the goal driver for a goal-mode package, else None (default; nothing changes)."""
    if not goal_mode_enabled(package):
        return None
    reply = make_goal_reply(policy, load_http_json=load_http_json, load_runner_type=load_runner_type)
    return OnboardGoal(supervisor, reply)
