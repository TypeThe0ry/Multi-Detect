"""CPU-only checks for the optional long-57 decision clock and terminal edge."""
import json
from contextlib import nullcontext
from io import BytesIO
from types import SimpleNamespace

import pytest

from multidetect.autonomy import x1_contingency_executor as executor
from multidetect.autonomy import x1_sitl_policy as scope
from multidetect.autonomy.x1_contingency_replay import Fault
from multidetect.autonomy.x1_perception_tools import PerceptionSources, ToolProtocolError, ToolRunner
from multidetect.sim_teacher import x1_scenario_decision as backend
from multidetect.sim_teacher.x1_scenario import ScenarioTimeline
from scripts import run_x1_closed_loop_suite as suite
from test_x1_perception_tools import request


def make_executor(*, enabled=True, sitl=True, wire=2, profile=scope.MC_LONG_RETURN_PROFILE):
    # Stub the already-tested package matcher, not the admission or dispatch path.
    mission = SimpleNamespace(plan_version=1)
    capability = SimpleNamespace(profile_id=profile)
    envelope = SimpleNamespace(_mission_first_policy=capability,
                               veto=lambda *_args, **_kwargs: 'energy_or_reserve_limit')
    calls = []
    loop = executor.X1ContingencyExecutor(
        mission, SimpleNamespace(rtl=lambda: calls.append('rtl')), SimpleNamespace(mission_id='mission'),
        envelope, claim_native=lambda: calls.append('claim') or True,
        sitl_transport=sitl, session_wire_version=wire, fl17_cpu_decision=enabled)
    return loop, calls


def snapshot(event_type='battery_drop', source='mavlink', opened_ms=1000):
    return dict(schema='x1.contingency.state.v1', mission_id='mission', revision=1,
                t_ms=opened_ms, latest_event_id=4,
                events=[dict(id=4, type=event_type, source=source, t_ms=990)])


@pytest.mark.parametrize('enabled,sitl,wire,profile', [
    (True, False, 2, scope.MC_LONG_RETURN_PROFILE),
    (True, True, 1, scope.MC_LONG_RETURN_PROFILE),
    (True, True, 2, scope.MC_BATTERY_PROFILE_ID),
])
def test_rejects_relaxation_outside_verified_long57(monkeypatch, enabled, sitl, wire, profile):
    monkeypatch.setattr(scope, 'matches_package', lambda *_: True)
    with pytest.raises(ValueError, match='verified long-57 SITL scope'):
        make_executor(enabled=enabled, sitl=sitl, wire=wire, profile=profile)
    monkeypatch.setattr(scope, 'matches_package', lambda *_: False)
    with pytest.raises(ValueError, match='verified long-57 SITL scope'):
        make_executor()


@pytest.mark.parametrize('enabled,kind,event_type,source,deadline', [
    (True, 'event', 'battery_drop', 'mavlink', 15990),
    (False, 'event', 'battery_drop', 'mavlink', 3990),
    (True, 'event', 'battery_drop', 'fault', 3990),
    (True, 'event', 'link_loss', 'mavlink', 3990),
    (True, 'cadence', 'battery_drop', 'mavlink', 4000),
])
def test_ticket_deadline_and_original_event_freshness(monkeypatch, enabled, kind, event_type, source, deadline):
    monkeypatch.setattr(scope, 'matches_package', lambda *_: True)
    loop, _ = make_executor(enabled=enabled)
    assert loop.open_request(snapshot(event_type, source), run_id='test', ticket_kind=kind)['deadline_ms'] == deadline
    loop, _ = make_executor(enabled=enabled)
    with pytest.raises(ValueError, match='current event'):
        loop.open_request(snapshot(opened_ms=3991), run_id='test')


@pytest.mark.parametrize('action,now,frame_time,event_id,expected', [
    ('return', 11000, 10999, 4, 'energy_or_reserve_limit'),
    ('return', 11000, 10499, 4, 'decision_or_frame_stale'),
    ('return', 15991, 15990, 4, 'decision_or_frame_stale'),
    ('return', 11000, 10999, 5, 'superseded_mission_or_event'),
    ('continue', 11000, 10999, 4, 'decision_or_frame_stale'),
])
def test_late_return_still_passes_live_floors(monkeypatch, action, now, frame_time, event_id, expected):
    monkeypatch.setattr(scope, 'matches_package', lambda *_: True)
    loop, calls = make_executor()
    # Isolate clock behavior from the independently tested v2 renderer and selector.
    monkeypatch.setattr(loop, '_visible_veto', lambda *_: None)
    req = loop.open_request(snapshot(), run_id='test')
    from dataclasses import replace
    loop._ticket = replace(loop._ticket, visible_request_json='{}')
    wire = json.dumps(dict(schema=executor.DECISION_SCHEMA, request_id=req['request_id'], event_id=4,
                           mission_id='mission', revision=1, action=action, params={}))
    frame = executor.RuntimeFrame(7, frame_time, 'mission', 1, event_id, False, True, 'mc', 85, 5, True, {})
    assert loop.apply(wire, frame, now_ms=now).reason == expected
    assert calls == []
    assert loop.apply(wire, frame, now_ms=now).reason == 'unmatched_or_consumed_request'


def test_http_timeout_tracks_remaining_budget(monkeypatch):
    monkeypatch.setattr(backend.time, 'monotonic_ns', lambda: 2_000_000_000)
    timeouts, audit = [], []

    def urlopen(_req, *, timeout):
        timeouts.append(timeout)
        raw = json.dumps({'choices': [{'message': {'content': 'reply'}}]}).encode()
        return nullcontext(BytesIO(raw))

    monkeypatch.setattr(backend, 'urlopen', urlopen)
    assert backend.llama_decisions(9993, 'survey')(request()) == 'reply'
    # Only the wire version and fields needed by the transport are relevant to this check.
    monkeypatch.setattr(backend, 'render_x1_request', lambda **_: SimpleNamespace(user_content='{}'))
    post = backend.llama_decisions(9993, 'survey', wire_version=2, audit=audit.append, fl17_cpu_decision=True)
    assert post({**request(), 'wire_v': 2, 'deadline_ms': 15000}) == 'reply'
    assert timeouts == [2.5, 12.75]
    assert audit[0]['sent_monotonic_ns'] == 2_000_000_000
    assert audit[1]['http_timeout_s'] == 12.75
    with pytest.raises(TimeoutError, match='no HTTP budget'):
        post({**request(), 'wire_v': 2, 'deadline_ms': 2250})
    assert timeouts == [2.5, 12.75]


def test_extended_tool_window_stops_at_ticket_and_preserves_call_cap():
    with pytest.raises(ValueError):
        ToolRunner(PerceptionSources(), max_calls=2, total_ms=15000, fl17_cpu_decision=True)
    for enabled, deadline, expected in [(False, 15000, False), (True, 15000, True), (True, 4000, False)]:
        clock = [1000]
        loop = ToolRunner(PerceptionSources(), max_calls=1, total_ms=15000 if enabled else 2500,
                          fl17_cpu_decision=enabled, clock_ms=lambda: clock[0])
        req = {**request(), 'deadline_ms': deadline}

        def respond(turn):
            clock[0] = 7000
            return json.dumps(dict(schema=executor.DECISION_SCHEMA, request_id=turn['request_id'],
                                   event_id=turn['event_id'], mission_id=turn['state']['mission_id'],
                                   revision=turn['state']['revision'], action='return', params={}))

        if expected:
            assert json.loads(loop.run(req, respond, deadline))['action'] == 'return'
        else:
            with pytest.raises(ToolProtocolError, match='window_timeout'):
                loop.run(req, respond, deadline)


@pytest.mark.parametrize('terminal,started,other_edge,deferred,fail_restore,completed', [
    (True, True, False, True, False, True),
    (False, True, False, True, False, False),
    (True, False, False, True, False, False),
    (True, True, True, True, False, False),
    (True, True, False, False, False, False),
    (True, True, False, True, True, False),
])
def test_only_terminal_confirmed_owned_battery_off_edge_can_be_early(
    terminal, started, other_edge, deferred, fail_restore, completed,
):
    clock, rows = [0], []
    fault = Fault(6000, 906000, 'battery_drop', 'battery', {'pct': 57})
    faults = (fault, Fault(12000, 18000, 'link_loss', 'link', {})) if other_edge else (fault,)

    def restore(_):
        if fail_restore:
            raise RuntimeError('restore failed')
        return {'recovery': {'status': 'deferred_to_owned_boot_exit'}, 'parameters_restored': False}

    transport = SimpleNamespace(battery_cut_until_boot_exit=deferred, apply=lambda _: {}, restore=restore)
    timeline = ScenarioTimeline(faults, lambda: clock[0], transport, rows.append, origin_ms=0)
    if started:
        clock[0] = 6000
        timeline.tick()
    if completed:
        timeline.close(completed=True, terminal_native_return=terminal)
        assert rows[-1]['message_type'] == 'scenario_terminal_edge'
        assert rows[-1]['scheduled_offset_ms'] == 906000
        assert rows[-2]['applied']['parameters_restored'] is False
    else:
        with pytest.raises(RuntimeError, match='episode ended before all scheduled window edges'):
            timeline.close(completed=True, terminal_native_return=terminal)
        assert all(row['message_type'] != 'scenario_terminal_edge' for row in rows)


@pytest.mark.parametrize('args', [[], ['--wire-v2'], ['--wire-v2', '--case', 'corridor-dogleg'],
                                  ['--wire-v2', '--case', scope.MC_LONG_RETURN_CASE, '--cuda-device', '0']])
def test_suite_rejects_non_long57_cpu_opt_in(args):
    with pytest.raises(SystemExit, match="2"):
        suite.parse_args(['--list-cases', '--fl17-cpu-decision', *args])


def test_suite_accepts_long57_cpu_only():
    args, cases = suite.parse_args(['--list-cases', '--wire-v2', '--case', scope.MC_LONG_RETURN_CASE, '--fl17-cpu-decision'])
    assert args.fl17_cpu_decision and args.cuda_device is None and cases[0].tool_budget == 1
