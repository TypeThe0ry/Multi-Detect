"""CPU-only adoption checks through the sealed long-57 collector and ticket preview."""

import json
import math
import os
from copy import copy, deepcopy
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_x1_mc_long_envelope import entry, measured  # noqa: F401
from test_x1_mission_first_mc_battery import inputs  # noqa: F401
from test_x1_truth_probe import flight_sample
from test_x1_visible_provider import scene, snapshot  # noqa: F401

from multidetect.autonomy.serialization import canonical_json
from multidetect.autonomy.x1_sitl_policy import MC_LONG_RETURN_PROFILE
from multidetect.sim_teacher.x1_goal_longphase import (
    LABEL, GoalLongPhase, approval_content_sha256, current_verifier_source_sha256,
)
from multidetect.sim_teacher.x1_position_truth import live_listener_batch
from multidetect.sim_teacher.x1_visible_paths import _mc_return_envelope_bound
from scripts.x1_goal_longphase_approval import make_approval, replay


@pytest.fixture
def long57(scene):
    scenario, live, provider, loop, _ = scene
    provider._mc_bounds_readback = None
    original_producer = copy(provider.producer)
    altitude = live.builder.home_arrival[2]
    options = dict(fault=True, voltage=14.4 + 1.8 * provider.fault_pct / 100, edits={
        'GLOBAL_POSITION_INT': {'lat': 420168125, 'lon': -937098039, 'alt': round(altitude * 1000),
                                'relative_alt': round(altitude * 1000) - 318641},
        'LOCAL_POSITION_NED': {'vx': 3.3},
    })
    frame, *_ = snapshot(scene, **options)
    position = frame.mission_first_inputs.visible_proof.capture.scope.position
    params = provider.parameters
    binding = (provider.identity, params.generation, params.parameter_sha256, params.generation)
    text = '\n'.join(flight_sample(position.source_us + i * 20_000, position.fix_ne_m[0] + i * 0.066,
                                   y=position.fix_ne_m[1], z=318.23 - altitude - 0.206, vx=3.3)
                     .replace('#1', f'#{i + 3}') for i in range(-2, 2))
    provider._truth_samples = live_listener_batch(text, position.received_us - 100_000,
                                                 position.received_us, binding, px4_pid='100', count=4)
    provider.producer = original_producer
    provider._battery_samples.clear()
    live._visible_clock_stamp = live._visible_battery_producer = None
    frame, *_ = snapshot(scene, **options)
    scenario.decision = loop
    request = loop.executor.open_request(
        dict(schema='x1.contingency.state.v1', mission_id=loop.mission_id, revision=1, t_ms=frame.t_ms,
             latest_event_id=1, telemetry={'vtol': {'state': 'mc', 'age_ms': 8}}, events=[dict(id=1, t_ms=frame.t_ms)]),
        run_id='cpu', remaining_plan_sha256=loop.plan_digest,
    )

    def preview(snapshot, **options):
        return live.preview_visible_ticket(snapshot, request, custom_mode=0x03040000, lifecycle=None,
                                           route_owner=None, native_available=True, plan_digest=loop.plan_digest,
                                           **options)

    assert math.dist(provider.home[:2], frame.position_ne_amsl[:2]) == pytest.approx(202, abs=0.1)
    return scenario, live, provider, frame, preview


@pytest.fixture
def synthetic_approval(measured, tmp_path):
    cells = deepcopy(measured['cells'])
    home = (0, 0, 318.23)
    pins = dict(image_id='synthetic-image', px4_commit='a' * 40, world_sha256='b' * 64,
                dem_sha256='c' * 64, airframe_profile_sha256='d' * 64)
    for cell in cells:
        cell.update(home_ne_amsl=home, compute_review_sha256=replay.CELL_REVIEWS[cell['cell']],
                    pins=dict(pins))
    evidence = {'cells': cells, 'verifier_source_sha256': current_verifier_source_sha256()}
    approval = make_approval(evidence)
    path = tmp_path / 'synthetic-approval.json'
    path.write_text(canonical_json(approval), encoding='utf-8')
    return path, sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def approval(long57, measured, tmp_path):
    archived = os.environ.get('X1_GOAL_LONGPHASE_TEST_APPROVAL')
    if archived:
        path = Path(archived)
    else:
        _, _, provider, _, _ = long57
        cap, identity = provider.cap, provider.identity
        cells = deepcopy(measured['cells'])
        for cell in cells:
            cell.update(home_ne_amsl=provider.home, compute_review_sha256=replay.CELL_REVIEWS[cell['cell']],
                        pins=dict(image_id=identity.image_id, px4_commit=identity.px4_revision,
                                  world_sha256=identity.world_sha256, dem_sha256=cap.dem_sha256,
                                  airframe_profile_sha256=cap.airframe_profile_sha256))
        evidence = {'cells': cells, 'verifier_source_sha256': current_verifier_source_sha256()}
        path = tmp_path / 'approval.json'
        path.write_text(canonical_json(make_approval(evidence)), encoding='utf-8')
    return path, sha256(path.read_bytes()).hexdigest()


def _write_resigned_approval(path, document):
    document['model_sha256'] = approval_content_sha256(document['model'], document['decision'])
    data = canonical_json(document).encode('utf-8')
    path.write_bytes(data)
    return sha256(data).hexdigest()


def test_load_rejects_consistent_but_tampered_fit_with_matching_file_sha(synthetic_approval, tmp_path):
    source, _ = synthetic_approval
    document = json.loads(source.read_bytes())
    document['model']['fit']['cruise_power_w'] += 1
    path = tmp_path / 'resigned-fit.json'
    file_pin = _write_resigned_approval(path, document)
    assert GoalLongPhase.load(path, file_pin) is None


@pytest.mark.parametrize('tamper', ['approved_cells', 'evidence_cell_review', 'cell_count', 'coverage',
                                    'verifier_source_sha256'])
def test_load_rejects_evidence_mismatches(synthetic_approval, tmp_path, tamper):
    source, _ = synthetic_approval
    document = json.loads(source.read_bytes())
    model = document['model']
    if tamper == 'approved_cells':
        model['approved_cells'][0]['compute_review_sha256'] = '0' * 64
    elif tamper == 'evidence_cell_review':
        model['evidence']['cells'][0]['compute_review_sha256'] = '0' * 64
    elif tamper == 'cell_count':
        model['evidence']['cells'].pop()
    elif tamper == 'coverage':
        coverage = next(iter(model['coverage'].values()))
        coverage['bound_wh'] += 1
    else:
        model['evidence']['verifier_source_sha256']['scripts/x1_mc_long_envelope.py'] = '0' * 64
    path = tmp_path / f'{tamper}.json'
    file_pin = _write_resigned_approval(path, document)
    assert GoalLongPhase.load(path, file_pin) is None


@pytest.mark.parametrize('tamper', ['approved_by', 'date', 'reference', 'sitl_label', 'still_air_label'])
def test_load_requires_complete_decision_record(synthetic_approval, tmp_path, tamper):
    source, _ = synthetic_approval
    document = json.loads(source.read_bytes())
    decision = document['decision']
    if tamper == 'approved_by':
        decision.pop('approved_by')
    elif tamper == 'date':
        decision['date'] = '  '
    elif tamper == 'reference':
        decision['reference'] = ''
    elif tamper == 'sitl_label':
        decision['scope'] = 'still-air only'
    else:
        decision['scope'] = 'SITL-only'
    path = tmp_path / f'decision-{tamper}.json'
    file_pin = _write_resigned_approval(path, document)
    assert GoalLongPhase.load(path, file_pin) is None


def test_decision_text_is_bound_to_model_sha_and_stale_pin_is_refused(synthetic_approval, tmp_path):
    source, _ = synthetic_approval
    document = json.loads(source.read_bytes())
    original_sha = document['model_sha256']
    document['decision']['reference'] += ' amended'
    assert approval_content_sha256(document['model'], document['decision']) != original_sha
    path = tmp_path / 'decision-amended.json'
    data = canonical_json(document).encode('utf-8')
    path.write_bytes(data)
    assert GoalLongPhase.load(path, sha256(data).hexdigest()) is None


@pytest.mark.parametrize('inputs', [MC_LONG_RETURN_PROFILE], indirect=True)
@pytest.mark.parametrize('case', ['approved', 'absent', 'wrong_file_pin', 'wrong_model_pin', 'tampered', 'non_goal',
                                 'wind_step', 'weather', 'wind_evidence', 'scope_wind', 'fast', 'distance', 'height'])
def test_goal_longphase(long57, approval, tmp_path, monkeypatch, case):
    scenario, live, _, frame, preview = long57
    rows = []
    scenario.record = rows.append
    path, file_pin = approval
    if case == 'absent':
        path = tmp_path / 'missing.json'
    elif case == 'wrong_file_pin':
        file_pin = 'f' * 64
    elif case in {'tampered', 'wrong_model_pin'}:
        document = json.loads(path.read_bytes())
        if case == 'tampered':
            document['decision']['approved_by'] = 'other'
        else:
            document['model_sha256'] = 'f' * 64
        path = tmp_path / 'changed.json'
        data = canonical_json(document).encode()
        path.write_bytes(data)
        if case == 'wrong_model_pin':
            file_pin = sha256(data).hexdigest()

    open_file = Path.open
    opens = []

    def record_open(self, *args, **kwargs):
        if self == path:
            opens.append(self)
        return open_file(self, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', record_open)
    if case == 'wind_step':
        scenario.faults = (*scenario.faults, SimpleNamespace(kind='wind_step'))
    if case != 'non_goal':
        scenario.attach_goal(longphase_approval=(path, file_pin), weather_scenario=case == 'weather')
    if case == 'wind_evidence':
        scenario._goal_longphase_wind(SimpleNamespace(ned_mps=(0, 0, 0)),
                                     SimpleNamespace(ned_mps=(0, 0, 0.01)))
        scenario._goal_longphase_wind(None)
    before = frame.mission_first_inputs.visible_proof
    capture = before.capture
    if case == 'scope_wind':
        capture = replace(capture, scope=replace(capture.scope, wind_upper_mps=0.01))
    elif case == 'fast':
        capture = replace(capture, path=replace(capture.path, ground_speed_upper_mps=5.039633))
    elif case in {'distance', 'height'}:
        # Exercise domain checks on the real bound inputs without moving the native
        # sweep outside its preexisting control or geometry prerequisites.
        position = frame.position_ne_amsl
        position = (209, position[1], position[2]) if case == 'distance' else (*position[:2], 404.73)
        assert scenario.goal['longphase'].bind(replace(before, capture=replace(
            capture, path=replace(capture.path, point_ne_amsl=position)))) is None
        capture = replace(capture, path=replace(capture.path, point_ne_amsl=position),
                          scope=replace(capture.scope, position=replace(capture.scope.position, fix_ne_m=position[:2])))
        frame = replace(frame, position_ne_amsl=position)
    frame = replace(frame, mission_first_inputs=replace(frame.mission_first_inputs,
                    visible_proof=replace(before, capture=capture)))

    baseline = preview(frame)
    assert baseline is not None
    clock = live._ticket_clock
    assert scenario._goal_longphase_preview(frame, preview) == baseline
    assert all(row[4] is None for row in baseline.recovery().get('l', []))
    assert live._ticket_clock == clock
    assert before.capture.path.mc_longphase_certification_sha256 is None
    assert len(opens) == (0 if case in {'non_goal', 'wind_step', 'weather'} else 1)
    need = scenario._goal_return_need(frame)
    if case == 'approved':
        mark, = rows
        assert mark['label'] == LABEL and mark['basis'] == 'ASSUMED_SIM'
        if os.environ.get('X1_GOAL_LONGPHASE_TEST_APPROVAL'):
            assert mark['return_row'][2] == 48.0
        else:
            assert 47 <= mark['return_row'][2] <= 49
        assert mark['return_row'][4] > 150 and not (mark['return_row'][-1] & 8)
        assert need['return_energy_wh'] == mark['return_row'][2]
        assert scenario._goal_longphase_summary()['longphase_return_bound']['label'] == LABEL
        assert scenario._goal_return_need(replace(frame, frame_id=frame.frame_id + 1))['source'] != 'goal_longphase_return_row'
        admitted = scenario.goal['longphase'].bind(before).capture
        readback, scope = admitted.path, admitted.scope
        envelope = readback.mc_recovery
        assert _mc_return_envelope_bound(readback, envelope, scope)
        for bad in (replace(readback, frame=replace(readback.frame, frame_id='stale')),
                    replace(readback, point_ne_amsl=(0, 0, 0)),
                    replace(readback, ground_speed_upper_mps=3.4),
                    replace(readback, position_truth_sha256='f' * 64),
                    replace(readback, mc_longphase_model_sha256=None),
                    replace(readback, mc_longphase_model_sha256='f' * 64),
                    replace(readback, mc_longphase_certification_sha256=None)):
            assert not _mc_return_envelope_bound(bad, envelope, scope)
        for bad in (replace(envelope, certification_sha256=None), replace(envelope, provenance='other')):
            assert not _mc_return_envelope_bound(readback, bad, scope)
        forged = replace(envelope, cruise_power_w=750)
        forged = replace(forged, certification_sha256=forged.longphase_digest())
        assert not _mc_return_envelope_bound(readback, forged, scope)
        print(json.dumps({'entry_ne_amsl': frame.position_ne_amsl, 'baseline_gaps': baseline.gaps, 'goal': mark}))
    else:
        assert not rows and need['source'] != 'goal_longphase_return_row'
        print(json.dumps({'case': case, 'baseline_gaps': baseline.gaps, 'goal_return_bound': None}))


def test_goal_preview_exception_keeps_baseline_ticket_and_logs_fallback(monkeypatch):
    from multidetect.sim_teacher.x1_scenario import CollectorScenario

    @dataclass(frozen=True)
    class Inputs:
        visible_proof: object

    @dataclass(frozen=True)
    class Frame:
        mission_first_inputs: Inputs
        frame_id: int = 42

    class Baseline:
        gaps = {('return', 'mc_phase_envelope_missing')}

    bound = SimpleNamespace(capture=SimpleNamespace(path=SimpleNamespace(
        mc_longphase_certification_sha256='e' * 64)))
    monkeypatch.setattr(GoalLongPhase, 'bind', lambda self, captured: bound)
    goal = GoalLongPhase('f' * 64, (), {}, {})
    scenario = object.__new__(CollectorScenario)
    records = []
    scenario.goal = {'longphase': goal}
    scenario.record = records.append
    frame = Frame(Inputs(visible_proof=object()))
    baseline = Baseline()

    def raising_preview(snapshot, **options):
        if options.get('goal_only'):
            raise RuntimeError('goal-only preview stub failed')
        return baseline

    assert scenario._goal_longphase_preview(frame, raising_preview) is baseline
    assert len(records) == 1
    assert records[0]['message_type'] == 'goal_longphase_preview_fallback'
    assert records[0]['label'] == 'goal_longphase_preview_failed'
    assert records[0]['reason'] == 'RuntimeError: goal-only preview stub failed'
    assert records[0]['baseline_retained'] is True
    assert 'longphase_row' not in scenario.goal


def test_suite_approval_requires_opt_in(tmp_path):
    from scripts import run_x1_closed_loop_suite as suite

    approval = ['--goal-longphase-approval', str(tmp_path / 'missing.json'), 'a' * 64]
    long57 = ['--list-cases', '--wire-v2', '--case', 'mc-battery-drop-return-long-57']
    with pytest.raises(SystemExit) as rejected:
        suite.parse_args([*long57, *approval])
    assert rejected.value.code == 2
    args, cases = suite.parse_args([*long57, '--goal-mode', *approval])
    assert cases[0].id == 'mc-battery-drop-return-long-57'
    assert args.goal_longphase_approval == approval[1:]
