"""CPU-only checks for the optional evidence-follow-event-v2 CPU decision budget (SITL-only, default off)."""
import json
from contextlib import nullcontext
from dataclasses import replace
from io import BytesIO
from types import SimpleNamespace

import pytest

from multidetect.autonomy import x1_contingency_executor as executor
from multidetect.autonomy import x1_sitl_policy as scope
from multidetect.autonomy.x1_perception_tools import PerceptionSources, ToolProtocolError, ToolRunner
from multidetect.sim_teacher import x1_scenario_decision as backend
from scripts import run_x1_closed_loop_suite as suite
from test_x1_perception_tools import request

CASE = 'evidence-follow-event-v2'


def make_executor(*, enabled=True, sitl=True, wire=2, profile=scope.RETASK_EVENT_PROFILE_ID, fl17=False):
    mission = SimpleNamespace(plan_version=1)
    envelope = SimpleNamespace(_mission_first_policy=SimpleNamespace(profile_id=profile),
                               veto=lambda *_a, **_k: 'continue_unavailable')
    calls = []
    loop = executor.X1ContingencyExecutor(
        mission, SimpleNamespace(rtl=lambda: calls.append('rtl')), SimpleNamespace(mission_id='mission'),
        envelope, claim_native=lambda: calls.append('claim') or True,
        sitl_transport=sitl, session_wire_version=wire, retask_cpu_decision=enabled, fl17_cpu_decision=fl17)
    return loop, calls


def snapshot(event_type='target_found', opened_ms=1000):
    return dict(schema='x1.contingency.state.v1', mission_id='mission', revision=1, t_ms=opened_ms,
                latest_event_id=4, events=[dict(id=4, type=event_type, source='fault', t_ms=990)])


@pytest.mark.parametrize('sitl,wire,profile,fl17', [
    (False, 2, scope.RETASK_EVENT_PROFILE_ID, False),
    (True, 1, scope.RETASK_EVENT_PROFILE_ID, False),
    (True, 2, scope.MC_LONG_RETURN_PROFILE, False),
    (True, 2, scope.RETASK_EVENT_PROFILE_ID, True),
])
def test_rejects_budget_outside_retask_scope(monkeypatch, sitl, wire, profile, fl17):
    monkeypatch.setattr(scope, 'matches_package', lambda *_: True)
    with pytest.raises(ValueError):
        make_executor(sitl=sitl, wire=wire, profile=profile, fl17=fl17)
    monkeypatch.setattr(scope, 'matches_package', lambda *_: False)
    with pytest.raises(ValueError):
        make_executor()


@pytest.mark.parametrize('enabled,kind,event_type,deadline', [
    (True, 'event', 'target_found', 30990),
    (False, 'event', 'target_found', 3990),
    (True, 'event', 'battery_drop', 3990),
    (True, 'cadence', 'target_found', 4000),
])
def test_ticket_deadline_only_extends_target_found_event(monkeypatch, enabled, kind, event_type, deadline):
    monkeypatch.setattr(scope, 'matches_package', lambda *_: True)
    loop, _ = make_executor(enabled=enabled)
    assert loop.open_request(snapshot(event_type), run_id='test', ticket_kind=kind)['deadline_ms'] == deadline


@pytest.mark.parametrize('enabled,action,now,expected', [
    (True, 'retask', 11000, 'continue_unavailable'),
    (True, 'retask', 31991, 'decision_or_frame_stale'),
    (True, 'continue', 11000, 'decision_or_frame_stale'),
    (True, 'return', 11000, 'decision_or_frame_stale'),
    (False, 'retask', 11000, 'decision_or_frame_stale'),
])
def test_late_retask_still_reaches_live_floors(monkeypatch, enabled, action, now, expected):
    monkeypatch.setattr(scope, 'matches_package', lambda *_: True)
    loop, calls = make_executor(enabled=enabled)
    monkeypatch.setattr(loop, '_visible_veto', lambda *_: None)
    req = loop.open_request(snapshot(), run_id='test')
    loop._ticket = replace(loop._ticket, visible_request_json='{}')
    # Plan validation is covered elsewhere; only the ticket freshness window is under test here.
    monkeypatch.setattr(executor, 'decode_decision', lambda *_a, **_k: executor.Decision(
        action, req['request_id'], 4, 'mission', 1, 'a' * 64, {}, None))
    wire = '{}'
    frame = executor.RuntimeFrame(7, now - 1, 'mission', 1, 4, False, True, 'mc', 85, 5, True, {})
    assert loop.apply(wire, frame, now_ms=now).reason == expected
    assert calls == []


def test_http_timeout_tracks_remaining_budget(monkeypatch):
    monkeypatch.setattr(backend.time, 'monotonic_ns', lambda: 2_000_000_000)
    timeouts = []

    def urlopen(_req, *, timeout):
        timeouts.append(timeout)
        return nullcontext(BytesIO(json.dumps({'choices': [{'message': {'content': 'reply'}}]}).encode()))

    monkeypatch.setattr(backend, 'urlopen', urlopen)
    monkeypatch.setattr(backend, 'render_x1_request', lambda **_: SimpleNamespace(user_content='{}'))
    post = backend.llama_decisions(9993, 'survey', wire_version=2, retask_cpu_decision=True)
    assert post({**request(), 'wire_v': 2, 'deadline_ms': 30000}) == 'reply'
    assert timeouts == [27.75]
    with pytest.raises(TimeoutError, match='no HTTP budget'):
        post({**request(), 'wire_v': 2, 'deadline_ms': 2250})


def test_tool_runner_cap_and_exclusivity():
    with pytest.raises(ValueError):
        ToolRunner(PerceptionSources(), max_calls=3, total_ms=30000, retask_cpu_decision=True)
    with pytest.raises(ValueError):
        ToolRunner(PerceptionSources(), max_calls=2, total_ms=30000)
    with pytest.raises(ValueError):
        ToolRunner(PerceptionSources(), max_calls=1, total_ms=15000, fl17_cpu_decision=True, retask_cpu_decision=True)
    ToolRunner(PerceptionSources(), max_calls=2, total_ms=30000, retask_cpu_decision=True)
    clock = [1000]
    loop = ToolRunner(PerceptionSources(), max_calls=2, total_ms=30000, retask_cpu_decision=True,
                      clock_ms=lambda: clock[0])
    req = {**request(), 'deadline_ms': 4000}

    def respond(turn):
        clock[0] = 7000
        return 'late'

    with pytest.raises(ToolProtocolError, match='window_timeout'):
        loop.run(req, respond, 4000)


@pytest.mark.parametrize('args', [[], ['--wire-v2'], ['--wire-v2', '--case', 'corridor-dogleg'],
                                  ['--wire-v2', '--case', CASE, '--cuda-device', '0'],
                                  ['--wire-v2', '--case', CASE, '--fl17-cpu-decision']])
def test_suite_rejects_other_scopes(args):
    with pytest.raises(SystemExit, match='2'):
        suite.parse_args(['--list-cases', '--retask-cpu-decision', *args])


def test_suite_accepts_retask_cpu_only():
    args, cases = suite.parse_args(['--list-cases', '--wire-v2', '--case', CASE, '--retask-cpu-decision'])
    assert args.retask_cpu_decision and args.cuda_device is None and cases[0].tool_budget == 2
    args, _ = suite.parse_args(['--list-cases', '--wire-v2', '--case', CASE])
    assert not args.retask_cpu_decision
