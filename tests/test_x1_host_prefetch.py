"""Offline replay of captured retask request bytes with the real tool runner and renderer."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from multidetect.autonomy.x1_perception_tools import InjectedTargetReading, PerceptionSources, ToolRunner
from multidetect.autonomy.x1_request_wire import parse_x1_request
from multidetect.sim_teacher import x1_orin_emu, x1_scenario_decision as decision
from scripts import run_x1_autonomy_demo as demo, run_x1_closed_loop_suite as suite


@pytest.fixture
def recorded():
    # Exact body_json from attempt-01 at retask-live-20261206T112514Z, in outbound order.
    path = Path(__file__).parent / 'fixtures/x1_host_prefetch_recorded_bodies.jsonl'
    bodies = path.read_bytes().splitlines()
    prompts = [parse_x1_request(json.loads(body)['messages'][1]['content']) for body in bodies]
    return bodies, prompts


def _reading(look, status):
    return InjectedTargetReading(
        look['captured_ms'], look['track_id'], look['detections'][0]['class'],
        look['detections'][0]['bearing_deg'], look['detections'][0]['elevation_deg'],
        tuple(status['position_wgs84_amsl']), status['error_bound_m'],
    )


@pytest.mark.parametrize('device', ['cpu', 'gpu', 'orin-emu'])
@pytest.mark.parametrize('prefetch', [False, True])
def test_recorded_http_bodies_match_byte_for_byte(recorded, monkeypatch, device, prefetch):
    bodies, prompts = recorded
    base = prompts[0]['request']
    base.pop('perception')
    first, = prompts[1]['request']['perception']['results']
    look, status = prompts[2]['request']['perception']['results']
    times = [item['data']['captured_ms'] + item['age_ms'] for item in (first, look)]
    clock = times[1] if prefetch else base['state']['t_ms']
    audit, actual, reads = [], [], []

    class Clock:
        @staticmethod
        def monotonic_ns():
            return clock * 1_000_000

    def observe():
        sample = first if clock == times[0] else look
        reads.append(sample['tool'])
        return _reading(sample['data'], status['data'])

    def respond(request):
        nonlocal clock
        actual.append(request.data)
        turn = parse_x1_request(json.loads(request.data)['messages'][1]['content'])['request']
        index = turn['perception']['call_index']
        if index < 2:
            clock = times[index]
            return json.dumps(dict(schema='x1.contingency.tool.v1', request_id=turn['request_id'],
                                   call_index=index, tool=('look', 'target_status')[index], args={}))
        return json.dumps(dict(schema='x1.contingency.decision.v1', request_id=turn['request_id'],
                               event_id=turn['event_id'], mission_id=turn['state']['mission_id'],
                               revision=turn['state']['revision'], action='retask',
                               params={'plan': turn['retask_menu']['plan']}))

    class Response:
        def __init__(self, request):
            self.wire = respond(request)

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self, _):
            return json.dumps({'choices': [{'message': {'content': self.wire}}]}).encode()

    def no_direct_http(*_, **__):
        pytest.fail('Orin mode must use the paced path')

    monkeypatch.setattr(decision, 'time', Clock())
    if device == 'orin-emu':
        monkeypatch.setattr(x1_orin_emu, 'paced_completion', lambda request, **_: respond(request))
        monkeypatch.setattr(decision, 'urlopen', no_direct_http)
    else:
        monkeypatch.setattr(decision, 'urlopen', lambda request, **_: Response(request))
    options = dict(retask_cpu_decision=True, retask_deferred=True) if device == 'cpu' else dict(retask_deferred_gpu=True)
    if device == 'orin-emu':
        options['orin_emu'] = type('OrinStub', (), {'provenance': lambda self: {}})()
    runner = ToolRunner(PerceptionSources(injected_target=observe), max_calls=2, total_ms=90_000,
                        retask_cpu_decision=True, retask_deferred=True, clock_ms=lambda: clock,
                        host_prefetch_audit=audit.append if prefetch else None)
    backend = decision.llama_decisions(1, prompts[0]['task'], audit=audit.append, wire_version=2, **options)
    reply = runner.run_window(base, backend, base['deadline_ms'], deferred=True)
    # Use the original IDs, capture timestamps and ages, so normalization is unnecessary.
    assert actual == (bodies[2:] if prefetch else bodies)
    assert [row['kind'] for row in audit] == (
        ['host_prefetch', 'turn_sent', 'turn_result'] if prefetch else ['turn_sent', 'turn_result'] * 3
    )
    assert len(reads) == (2 if prefetch else 5)  # original deferred path re-reads three samples
    assert bool(reply.host_prefetch_sha256) == prefetch
    assert reply.injected_results == (look, status)


@pytest.mark.parametrize('missing', ['r', 'retask_menu', 'both'])
def test_no_prefetch_without_both_offer_fields(recorded, missing):
    _, prompts = recorded
    request = prompts[0]['request']
    request.pop('perception')
    if missing in ('r', 'both'):
        request['recovery'].pop('r')
    if missing in ('retask_menu', 'both'):
        request.pop('retask_menu')
    audit, actual = [], []

    def reply(turn):
        actual.append(turn)
        return json.dumps(dict(schema='x1.contingency.decision.v1', request_id=turn['request_id'],
                               event_id=turn['event_id'], mission_id=turn['state']['mission_id'],
                               revision=turn['state']['revision'], action='continue', params={}))

    runner = ToolRunner(max_calls=2, clock_ms=lambda: request['state']['t_ms'], host_prefetch_audit=audit.append)
    assert runner.run_window(request, reply, request['deadline_ms']).host_prefetch_sha256 is None
    assert [turn['perception']['call_index'] for turn in actual] == [0]
    assert audit == []


@pytest.mark.parametrize('args', [[], ['--cuda-device', '0'],
                                 ['--cuda-device', '0', '--retask-deferred-gpu', '--decision-device', 'orin-emu']])
def test_suite_switch_validation(args):
    requested = ['--list-cases', '--decision-host-prefetch', '--wire-v2', '--case', 'evidence-follow-event-v2']
    parsed, _ = suite.parse_args([*requested, *args])
    assert parsed.decision_host_prefetch
    with pytest.raises(SystemExit):
        suite.parse_args([*requested, *args, '--plan-only'])
    with pytest.raises(SystemExit):
        suite.parse_args(['--list-cases', '--decision-host-prefetch', '--wire-v2', '--case', 'corridor-dogleg'])


def test_demo_switch_requires_audited_live_scoped_wire_v2(tmp_path, monkeypatch, capsys):
    model, server = (tmp_path / name for name in ('model.gguf', 'llama-server'))
    model.touch()
    server.touch()
    from multidetect.autonomy.x1_sitl_policy import RETASK_EVENT_PROFILE_ID

    args = [
        '--world', 'rw_farm_iowa_w6km__clear_noon', '--scenario', 'case.json', '--sentence', 'go',
        '--mission-package', 'package.json', '--output', str(tmp_path / 'out'),
        '--checkpoint', str(model), '--llama-server', str(server), '--decision-port', '9958',
        '--contingency-scenario', 'faults.json', '--inject-fault', 'target_found', '--decision-wire-v2',
        '--decision-session-wire-version', '2', '--assumed-sim-bounds', 'sim.json',
        '--mission-first-profile', RETASK_EVENT_PROFILE_ID, '--perception-tools', '--decision-tool-budget', '2',
        '--decision-host-prefetch',
    ]
    dispatch = SimpleNamespace(config=None)

    def capture(config, **_):
        dispatch.config = config
        return 0

    monkeypatch.setattr(demo, 'run', capture)
    with pytest.raises(SystemExit):
        demo.main(args, shared_post=object())
    assert '--decision-host-prefetch requires' in capsys.readouterr().err
    assert demo.main([*args, '--decision-audit', str(tmp_path / 'decisions.jsonl')], shared_post=object()) == 0
    assert dispatch.config.decision_host_prefetch
