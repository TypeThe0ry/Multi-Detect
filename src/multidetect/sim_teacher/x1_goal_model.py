"""SITL-only goal-layer model turn: one compact wait/degrade reply from Altair per goal decision.

``make_post_goal`` returns the ``post_goal(obs, session, *, system_prompt, response_schema)``
callback that ``CollectorScenario.attach_goal(compact_reply=...)`` expects.  The reply is the raw
assistant text; the strict decoder and GoalSession validation stay authoritative.  Under
``--decision-device orin-emu`` the turn is paced with the same throughput profile as executor turns.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from urllib.request import Request, urlopen


def goal_user_content(obs, session, context=None) -> str:
    """The exact goal observation text shared with FL19 training (``goal_prompt``)."""
    from multidetect.autonomy.goal_prompt import render_goal_observation

    battery_pct, source = context() if context is not None else (None, None)
    return render_goal_observation(obs, waits_used=session.waits, degrades_used=session.degrades,
                                   idle_rounds=session.idle,
                                   battery_pct=battery_pct, estimate_source=source, config=session.config)


def make_post_goal(port: int, *, orin_emu=None, record: Callable[[dict], None] | None = None, context=None,
                   timeout_s: float = 30.0, max_tokens: int = 32, opener=urlopen):
    latencies: list[dict] = []

    def post_goal(obs, session, *, system_prompt, response_schema):
        body = {"messages": [{"role": "system", "content": system_prompt},
                             {"role": "user", "content": goal_user_content(obs, session, context)}],
                "temperature": 0, "max_tokens": max_tokens,
                "response_format": {"type": "json_schema",
                                    "json_schema": {"name": "goal_turn", "strict": True, "schema": response_schema}}}
        req = Request(f"http://127.0.0.1:{port}/v1/chat/completions", json.dumps(body).encode(),
                      {"Content-Type": "application/json"})
        started = time.monotonic()
        pacing: dict = {}
        error = None
        wire = None
        try:
            if orin_emu is None:
                with opener(req, timeout=timeout_s) as response:
                    wire = json.loads(response.read(65_536))["choices"][0]["message"]["content"]
            else:
                from .x1_orin_emu import paced_completion

                wire = paced_completion(req, timeout_s=timeout_s, profile=orin_emu, audit=pacing)
        except Exception as exc:  # the caller's decider turns a failed turn into a forced RETURN
            error = f"{type(exc).__name__}: {exc}"[:200]
        latency_ms = (time.monotonic() - started) * 1000
        row = {"message_type": "goal_model_turn", "latency_ms": latency_ms, "error": error,
               "decision_device": "orin-emu" if orin_emu is not None else "gpu", **pacing,
               "receive_monotonic_ns": time.monotonic_ns()}
        latencies.append({"latency_ms": latency_ms, "error": error})
        if record is not None:
            record(row)
        if error is not None:
            raise TimeoutError(error)
        return wire

    post_goal.latencies = latencies
    return post_goal
