"""Offline verification of the separate Iowa 200 m model-measurement package."""

from fractions import Fraction
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import x1_phase_cell_audit as audit
from scripts import x1_phase_cell_collect as collect
from scripts import x1_phase_cell_plans as plans
from scripts import x1_phase_cell_scope as pins
from scripts.x1_phase_cell_scenario import reserve_rejection


ARCHIVE = Path('/data/scratch/cx/altair/dispatch1125')
OLD_PACKAGE = ARCHIVE / 'rad-tol'
BUDGET = dict(time_s=1000, reserve_time_s=120, energy_wh=97.68, reserve_energy_wh=19.536)


@pytest.mark.parametrize('scenario', sorted(pins.PREDICTION_GATE_SCENARIOS))
@pytest.mark.parametrize(('prediction', 'required'), [(30, '47.52'), (38.016, '47.52'), (40, '50')])
def test_long200_strict_energy_and_unchanged_time_limit(scenario, prediction, required):
    scope = pins.checked_scope(scenario_id=scenario)
    stage = dict(native_energy_upper_wh=prediction, native_time_upper_s=160)
    assert pins.battery_sufficiency_required_wh(scope, BUDGET, stage) == Fraction(required)
    at_equality = float(Fraction(required) + 20)
    args = dict(elapsed_s=720, battery_lower_wh=at_equality, counter_used_wh=20,
                stage=stage, budget=BUDGET, scope=scope)
    assert reserve_rejection(**args) == 'energy_reserve'
    assert reserve_rejection(**{**args, 'battery_lower_wh': at_equality - .001}) == 'energy_reserve'
    passing = {**args, 'battery_lower_wh': at_equality + .001}
    assert reserve_rejection(**passing) is None
    assert reserve_rejection(**{**passing, 'elapsed_s': 720.001}) == 'time_reserve'
    assert reserve_rejection(**{**passing, 'counter_used_wh': None}) == 'reserve_inputs_unverified'
    assert reserve_rejection(**{**passing, 'stage': {'native_time_upper_s': 160}}) == 'reserve_inputs_unverified'


def test_full_pack_67056_threshold_does_not_use_new_prediction():
    scope = pins.checked_scope(scenario_id=pins.FULL_SCENARIO)
    stage = dict(native_energy_upper_wh=120, native_time_upper_s=160)
    assert pins.battery_sufficiency_required_wh(scope, BUDGET, stage) == Fraction('67.056')
    args = dict(elapsed_s=720, battery_lower_wh=87.056, counter_used_wh=20, stage=stage,
                budget=BUDGET, scope=scope)
    assert reserve_rejection(**args) == 'energy_reserve'
    assert reserve_rejection(**{**args, 'battery_lower_wh': 87.057}) is None


def archived_package():
    if not OLD_PACKAGE.is_dir():
        pytest.skip('compute-line rad-tol archive unavailable')
    return OLD_PACKAGE / 'package'


def test_old_signed_package_and_all_reviews_are_byte_identical():
    package = archived_package()
    paths = sorted(p for folder in (package, OLD_PACKAGE / 'reviews') for p in folder.rglob('*') if p.is_file())
    ledger = ''.join(f'{pins.digest(path.read_bytes())}  {path.relative_to(OLD_PACKAGE).as_posix()}\n' for path in paths)
    assert len(paths) == 54
    assert pins.digest(ledger.encode()) == 'dbf31d776c5a5ac4e93696851121ecd5801b14de76b3a5f78ddbf14ce62ddabc'
    scope = pins.checked_scope(scenario_id=pins.FULL_SCENARIO)
    assert scope['scope_sha256'] == 'e569bf3c1f6bc74c135285464c647f096c1f68e1c5c3a74731f71d967cb63bf2'
    assert pins.FULL_SCOPE_PATH.read_bytes() == (package / 'scope.json').read_bytes()
    assert pins.FULL_COUNTER_PATH.read_bytes() == (package / 'counter.json').read_bytes()
    assert pins.check_counter(pins.FULL_COUNTER_PATH, scope).sha256 == (
        '30a5cbee13c9d281d9fd89dc95a74356120156a8f024ab72a6b0e9a5d5810114')
    for plan in (package / 'plans').glob('*.json'):
        pins.check_plan(scope, plan, OLD_PACKAGE / 'reviews' / (plan.stem + '.review.json'), package / 'evidence.json')


def test_long200_three_plans_replay_real_static_inputs_and_verify_bindings(tmp_path):
    old = plans.document(archived_package() / 'evidence.json')['sources']
    if not os.environ.get('MULTIDETECT_RTF_WORLD_ROOT'):
        pytest.skip('pinned Iowa world override unavailable')
    args = SimpleNamespace(scenario_id=pins.LONG200_SCENARIO, model_report=Path(old['phase report']['path']),
        witness_attempt=Path(old['certified witness flight']['path']).parents[1],
        transit=Path(old['transit audit']['path']), transit_attempt=None, survey=None, models_root='', rtf_model_root='',
        phase_power_archive=ARCHIVE / 'annot/final-covered-cells.json', omit_review_request=True)
    package = plans.generate(args)
    scope = pins.checked_scope(scenario_id=args.scenario_id)
    counter = pins.check_counter(pins.LONG200_COUNTER_PATH, scope)
    assert counter.review_sha256 is None
    assert package['scope.json'] == pins.LONG200_SCOPE_PATH.read_bytes()
    assert package['counter.json'] == pins.LONG200_COUNTER_PATH.read_bytes()
    assert counter.scope_sha256 == scope['scope_sha256']
    assert counter.template_sha256 == pins.digest(package['scope.json'])
    evidence = tmp_path / 'evidence.json'
    evidence.write_bytes(package['evidence.json'])
    rows = json.loads(package['safety.json'])
    assert [s['cell_id'] for s in rows] == ['rtl-200-h1-v1', 'rtl-200-h1-v2', 'rtl-200-h2-v2']
    assert len([name for name in package if name.startswith('plans/')]) == 3
    assert not any('review' in name.lower() or 'validation' in name.lower() for name in package)
    expected = dict(zip((row['cell_id'] for row in rows), (42.153, 42.370, 42.657), strict=True))
    for row in rows:
        assert row['status'] == 'no_static_veto'
        assert row['deadline_plus_native_and_reserve_s'] <= 1000
        assert row['deadline_boot_quote_rejection'] is None
        assert all(check['status'] == 'passed' for check in row['checks'].values())
        data = package[f'plans/{row["cell_id"]}.json']
        path = tmp_path / f'{row["cell_id"]}.json'
        path.write_bytes(data)
        review = dict(schema='x1.phase-cell-plan-review.v1', basis=scope['basis'], scope=scope['scope'],
                      decision='approved', scope_sha256=scope['scope_sha256'], plan_sha256=pins.digest(data))
        plan, _ = pins.check_plan(scope, path, SimpleNamespace(read_bytes=lambda: pins.manifest_bytes(review)), evidence)
        assert plan['target']['radius_m'] == 200
        assert plan['staging']['radius_tolerance_m'] == pytest.approx(max(.82, plan['target']['entry_speed_mps'] * 1.2))
        prediction, gate = plan['energy_prediction'], plan['energy_gate']
        assert prediction['progress_mps'] == 3.9
        assert prediction['E_pred_wh'] == expected[row['cell_id']]
        assert prediction['archive_sha256'] == pins.LONG200_SUMMARY_SHA256
        assert len(prediction['sources']) == 7
        assert gate['floor_wh'] == 47.52 and gate['energy_multiplier'] == 1.25
        assert gate['required_wh'] == row['required_lower_bound_wh'] == pytest.approx(1.25 * prediction['E_pred_wh'])
        assert 'would likely reject all three cells' in gate['rationale']
        assert 'only model error in the 200 m extrapolation' in gate['rationale']
        gate['energy_multiplier'] = 1.5
        with pytest.raises(ValueError, match='phase_cell_energy_gate_mismatch'):
            pins.plan_cell(plan, scope)
        gate['energy_multiplier'] = 1.25
        plan['energy_prediction']['E_pred_wh'] -= 1
        with pytest.raises(ValueError, match='phase_cell_native_prediction_mismatch'):
            pins.plan_cell(plan, scope)


@pytest.mark.parametrize(('used_hj', 'exceeded'), [(719, False), (720, False), (721, True)])
def test_prediction_replays_counter_and_compares_exactly(tmp_path, monkeypatch, used_hj, exceeded):
    esc = tmp_path / 'esc.jsonl'
    esc.write_text('test counter stream\n')
    result = dict(action='return', raw_logs={'esc': collect.artifact(esc, tmp_path)})
    bound = {'frame_id': '1'}
    plan = {'energy_prediction': {'E_pred_wh': 20}}

    def replay(contact, truth, *, action, sent_ns, esc_log, counter_meta):
        assert action == 'return' and sent_ns == 42 and esc_log['path'] == str(esc) and counter_meta is bound
        return dict(state='covered', energy_upper_hj=used_hj, billed_interval_hrt_us=[10, 20])

    monkeypatch.setattr(audit, 'audit_native_energy', replay)
    comparison = audit._prediction_reconciliation(tmp_path, result, [], {}, 42, bound, plan)
    assert comparison['prediction_exceeded'] is exceeded
    assert comparison['energy_prediction_observation']['energy_upper_hj'] == used_hj
    assert 'prediction_exceeded' not in result
    assert plan['energy_prediction']['E_pred_wh'] == 20


@pytest.mark.parametrize('exceeded', [False, True])
def test_finalize_persists_prediction_boolean(tmp_path, monkeypatch, exceeded):
    scope = pins.checked_scope(scenario_id=pins.LONG200_SCENARIO)
    (tmp_path / 'inputs').mkdir()
    episode = tmp_path / 'flight/episodes/test'
    episode.mkdir(parents=True)
    for path in (episode / 'mavlink.jsonl', tmp_path / 'truth.jsonl', tmp_path / 'esc.jsonl'):
        path.write_text('')
    monkeypatch.setattr(audit, 'certify_episode_contact', lambda *_: {'state': 'certified'})
    observation = dict(E_pred_wh=42.153, energy_upper_hj=1600 if exceeded else 1500)

    def verify(root, *, draft_result):
        assert root == tmp_path and draft_result['status'] == 'collected'
        return dict(prediction_exceeded=exceeded, energy_prediction_observation=observation), None

    monkeypatch.setattr(audit, '_verify_attempt', verify)
    path, _ = collect.finalize(tmp_path, scope, scope['cells'][0], {}, None)
    result = plans.document(path)
    assert result['status'] == 'collected'
    assert result['prediction_exceeded'] is exceeded
    assert result['energy_prediction_observation'] == observation
