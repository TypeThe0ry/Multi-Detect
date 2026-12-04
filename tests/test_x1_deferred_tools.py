"""Deferred tickets: slow-model tool turns (SITL-only, default off)."""
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_x1_perception_tools import call, request

from multidetect.autonomy import x1_perception_tools as tools
from multidetect.autonomy.x1_contingency_executor import DECISION_SCHEMA
from multidetect.autonomy.x1_perception_tools import (
    InjectedTargetReading,
    PerceptionSources,
    ToolProtocolError,
    ToolRunner,
)

READING = InjectedTargetReading(1000, 'trk', 'survey_marker', 5.0, -20.0, (41.0, -93.0, 300.0), 5.0, first_seen_ms=1000)


def run(monkeypatch, *, deferred, final, step_ms=3000):
    clock = {'now': 1100}
    monkeypatch.setattr(tools, 'decode_decision', lambda *_a, **_k: SimpleNamespace(action=final))
    sources = PerceptionSources(
        injected_target=lambda: replace(READING, captured_ms=clock['now'], bearing_deg=clock['now'] / 1000.0))
    runner = ToolRunner(sources, max_calls=2, total_ms=30000, retask_cpu_decision=True, clock_ms=lambda: clock['now'])
    req = request(deadline=60_000)

    def backend(turn):
        clock['now'] += step_ms  # a slow model: every turn takes 3 s
        n = turn['perception']['call_index']
        if n == 0:
            return call(turn, 'look')
        if n == 1:
            return call(turn, 'target_status')
        return json.dumps(dict(schema=DECISION_SCHEMA, request_id=turn['request_id'], event_id=turn['event_id'],
                               mission_id=turn['state']['mission_id'], revision=turn['state']['revision'],
                               action=final, params={}))

    return runner.run_window(req, backend, 60_000, deferred=deferred), clock


def test_slow_retask_reply_keeps_both_fault_results_fresh(monkeypatch):
    reply, clock = run(monkeypatch, deferred=True, final='retask')
    assert reply.observations_valid_through_ms is None
    assert {row['tool'] for row in reply.injected_results} == {'look', 'target_status'}
    assert all(row['ok'] and row['source'] == 'fault' for row in reply.injected_results)


@pytest.mark.parametrize('final', ['retask', 'return'])
def test_default_tickets_still_expire(monkeypatch, final):
    with pytest.raises(ToolProtocolError):
        run(monkeypatch, deferred=False, final=final)


def test_deferred_does_not_relax_other_actions(monkeypatch):
    with pytest.raises(ToolProtocolError, match='tool_result_expired'):
        run(monkeypatch, deferred=True, final='return')
