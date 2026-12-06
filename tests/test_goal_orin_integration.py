from dataclasses import asdict
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from multidetect.autonomy import goal_scenarios
from multidetect.sim_teacher import x1_orin_emu as orin, x1_scenario_decision as decision
from scripts import run_x1_autonomy_demo as demo, run_x1_closed_loop_suite as suite
from scripts.realworld import x1_site_evidence


@pytest.mark.parametrize('fault,scenario', [('target_lost', 'occlusion'), ('wind_step', 'weather'), ('no_fly', 'nofly')])
@pytest.mark.parametrize('timeout', [False, True])
def test_suite_to_real_goal_demo_and_turn_audit(fault, scenario, timeout, tmp_path, monkeypatch):
    args, selected = suite.parse_args(['--list-cases', '--goal-mode', '--case', fault, '--decision-device', orin.DEVICE,
                                       '--cuda-device', '0'])
    args.checkpoint = tmp_path / orin.CHECKPOINT_NAME
    args.llama_server = tmp_path / 'llama-server'
    args.site_inventory = tmp_path / 'site-inventory.json'
    for path in (args.checkpoint, args.llama_server, args.site_inventory):
        path.write_text('{}')
    root = tmp_path / 'run'
    attempt = root / fault / 'attempt-01'
    attempt.mkdir(parents=True)
    profile = orin.Profile.load(args.orin_profile)
    suite.write_json(root / 'orin-emu.json', {
        'admission': 'passed', 'basis': orin.UNBOUND_GOAL_BASIS, 'profile': {'sha256': profile.sha256},
        'memory_checks': [{'pid': 42}], 'checkpoint': {'path': str(args.checkpoint)},
        **suite.orin_run_fields(profile, retask_deferred_gpu=False),
    })
    spec = {'case': asdict(selected[0]), 'slot': 6, 'attempt_dir': str(attempt), 'args': {
        key: str(value) if isinstance(value, Path) else value for key, value in vars(args).items()}}
    cap_checks = []
    calls = []
    monkeypatch.setattr(orin, 'verify_gpu_memory', lambda pid: cap_checks.append(pid) or {'pid': pid, 'passed': True})
    monkeypatch.setattr(x1_site_evidence, 'write_bounds', lambda path, *_: path.write_text('{}'))
    monkeypatch.setattr(demo, 'load_airframe_profile', lambda _: object())
    monkeypatch.setattr(demo, 'LiveContinueEvidence', lambda *_, **kw: SimpleNamespace(build_proof=None))
    monkeypatch.setattr(demo, 'forward_clearance', lambda *_: None)
    monkeypatch.setattr(demo, 'demo_perception', lambda *_, **kw: (None, None))
    monkeypatch.setattr(demo, 'DecisionTick', lambda _pkg, _profile, backend, *_, **kw: backend)
    monkeypatch.setattr(decision, 'render_x1_request', lambda **kw: SimpleNamespace(user_content='survey'))
    paced_requests = []
    real_pacer = orin.paced_completion

    def pace(req, **kwargs):
        assert kwargs['profile'] == profile
        paced_requests.append(kwargs['timeout_s'])
        reply = {'choices': [{'message': {'content': 'mock wire'}}],
                 'usage': {'prompt_tokens': 4, 'completion_tokens': 2},
                 'timings': {'prompt_n': 4, 'prompt_ms': 1, 'predicted_n': 2, 'predicted_ms': 1}}
        now = [10.0]

        def advance(seconds):
            now[0] += seconds

        if timeout:
            reply['usage']['prompt_tokens'] = reply['timings']['prompt_n'] = 50_000
        return real_pacer(req, **kwargs, clock=lambda: now[0], sleep=advance,
                          open_response=lambda *a, **k: io.BytesIO(json.dumps(reply).encode()))

    monkeypatch.setattr(orin, 'paced_completion', pace)

    def run_without_planner_or_flight(parsed, *, post):
        assert parsed.goal_mode and parsed.goal_scenario == scenario
        assert parsed.orin_emu_basis == orin.UNBOUND_GOAL_BASIS
        assert parsed.assumed_sim_bounds is None and parsed.mission_first_profile is None
        faults = demo.load_schedule(parsed.contingency_scenario, parsed.inject_fault)
        assert [f.kind for f in faults] == [fault]
        calls.append(parsed.plan_only)
        parsed.output.mkdir()
        (parsed.output / 'result.json').write_text('{}')
        if parsed.plan_only:
            return 0
        terrain = SimpleNamespace(local_from_wgs84=lambda *_: (0, 0))
        home = SimpleNamespace(latitude_deg=42, longitude_deg=-93)
        mission = {'scenario_faults': faults, 'scenario_package': object(), 'terrain': terrain,
                   'scenario_revision': 1, 'geometry': SimpleNamespace(home=home)}
        record = {'compiled_mission_sha256': 'a' * 64, 'contingency_scenario': {'motion_scope_sha256': 'b' * 64}}
        built = demo.make_scenario(parsed, mission, (), record)
        assert built.goal['session'].decider is goal_scenarios.DECIDERS[scenario]
        backend = built.make_decision(None, None, 'episode', None)
        if timeout:
            with pytest.raises(TimeoutError):
                backend({'request_id': 'fixture'})
        else:
            assert backend({'request_id': 'fixture'}) == 'mock wire'
        return 0

    monkeypatch.setattr(demo, 'run', run_without_planner_or_flight)
    assert suite.run_worker(json.loads(json.dumps(spec))) == 0
    assert calls == [True, False] and cap_checks == [42] and len(paced_requests) == 1
    rows = [json.loads(row) for row in (attempt / 'decisions.jsonl').read_text().splitlines()]
    assert [row['kind'] for row in rows] == ['turn_sent', 'turn_result']
    assert all(row['orin_emu_basis'] == orin.UNBOUND_GOAL_BASIS and row['decision_device'] == orin.DEVICE
               for row in rows)
    assert rows[-1]['pacing_complete'] is (not timeout)
    assert (rows[-1]['backend_error'] is not None) is timeout
    if not timeout:
        assert rows[-1]['n_prompt_tokens'] == 4 and rows[-1]['n_decode_tokens'] == 2
        assert rows[-1]['prefill_ms'] == pytest.approx(4 / 120 * 1000) and rows[-1]['decode_ms'] == pytest.approx(90.375)


@pytest.mark.parametrize('case', ['ramped-wind', 'long-range-wind', 'corridor-dogleg', suite.assumptions.RETASK_EVENT_CASE])
def test_goal_tip_rejects_non_allowlisted_orin_without_its_canonical_opt_in(case):
    with pytest.raises(SystemExit) as exc:
        suite.parse_args(['--list-cases', '--case', case, '--decision-device', orin.DEVICE,
                          '--cuda-device', '0'])
    assert exc.value.code == 2


@pytest.mark.parametrize('cuda', [[], ['--cuda-device', '0']])
def test_goal_tip_keeps_plain_modes(cuda):
    parsed, selected = suite.parse_args(['--list-cases', '--goal-mode', '--case', 'long-range-wind', *cuda])
    assert parsed.orin_profile is None and not hasattr(parsed, 'orin_emu_basis')
    assert selected[0].assumed


def test_goal_tip_keeps_existing_bounded_orin_path():
    args, cases = suite.parse_args(['--list-cases', '--goal-mode', '--case', 'long-range-wind',
                                   '--decision-device', orin.DEVICE, '--cuda-device', '0'])
    assert cases[0].assumed and args.orin_profile is not None
    assert not hasattr(args, 'orin_emu_basis')
    with pytest.raises(SystemExit):
        suite.parse_args(['--list-cases', '--goal-mode', '--case', 'long-range-wind', '--case', 'target_lost',
                          '--decision-device', orin.DEVICE, '--cuda-device', '0'])
