"""Offline phase-cell plan derivation and collector compatibility."""

from io import BytesIO
from types import SimpleNamespace

import pytest

from scripts import x1_phase_cell_plans as plans
from scripts import x1_phase_cell_scope as pins


@pytest.fixture
def inputs():
    scope = pins.checked_scope()
    phase = dict(transit_s=130, terminal_s=85, pad_padding_m=5, height_error_m=3,
                 power_w=dict(hover=1240, climb=1329, cruise=1240, descent=1249, touchdown=1249),
                 witness_radius_m=202)
    tracking = dict(cruise_speed_error_mps=.7, near_home_speed_error_mps=1.1, radial_tracking_m=.53,
                    vertical_tracking_m=.15, cross_track_m=.47)
    rows = [[(0, 0, 0, 1), (2, 2, 400, 2), (4, 3.5, 600, 3), (7, 5.1, 850, 4)]]
    return scope, tracking, rows, phase


def test_all_cells_are_deterministic_and_validate_with_collector(inputs, tmp_path):
    scope, *derivation = inputs
    evidence = tmp_path / 'evidence.json'
    evidence.write_bytes(pins.manifest_bytes(dict(provenance=plans.PROVENANCE)))
    before = pins.SCOPE_PATH.read_bytes(), pins.COUNTER_PATH.read_bytes()
    ids = set()
    for cell in scope['cells'] + scope['land_controls']:
        def derive():
            plan, _ = plans.make_plan(scope, cell, *derivation, 72.624, 44.66)
            plan['evidence_sha256'] = pins.digest(evidence.read_bytes())
            return plan

        plan = derive()
        data = pins.manifest_bytes(plan)
        assert pins.manifest_bytes(derive()) == data
        assert set(plans.PROVENANCE) == {f'{group}.{key}' for group in ('target', 'staging') for key in plan[group]}
        path = tmp_path / (cell['cell_id'] + '.json')
        path.write_bytes(data)
        review = pins.manifest_bytes(dict(schema='x1.phase-cell-plan-review.v1', basis=scope['basis'],
            scope=scope['scope'], decision='approved', scope_sha256=scope['scope_sha256'], plan_sha256=pins.digest(data)))
        # Exercise the exact live loader with a test-only input in memory.
        assert pins.check_plan(scope, path, SimpleNamespace(read_bytes=BytesIO(review).read), evidence) == (plan, cell)
        ids.add(plan['cell_id'])
    assert len(ids) == 24
    assert (pins.SCOPE_PATH.read_bytes(), pins.COUNTER_PATH.read_bytes()) == before


def test_static_veto_retains_geometry_and_energy_reasons(inputs, monkeypatch):
    scope, *derivation = inputs
    cell = scope['cells'][0]
    plan, details = plans.make_plan(scope, cell, *derivation, 72.624, 44.66)
    home_height = scope['inherited_physical_inputs']['home_ne_amsl_m'][2]
    site = SimpleNamespace(terrain=SimpleNamespace(sample_local=lambda *_: SimpleNamespace(elevation_m=home_height)))
    monkeypatch.setattr(plans.demo, 'verify_retask_home_survey', lambda *_: (1, 2, 3))

    def reject_geometry(*_, check):
        def rejection():
            raise ValueError('phase_cell_terrain_clearance_veto')
        check('transit_terrain_clearance', rejection)

    monkeypatch.setattr(plans, 'check_static_geometry', reject_geometry)
    budget = dict(energy_wh=97.68, reserve_energy_wh=19.536, time_s=1000, reserve_time_s=120)
    result = plans.static_checks(scope, cell, plan, details, site, {},
                                 SimpleNamespace(document=dict(budget=budget)), None, {})
    assert result['status'] == 'statically_infeasible'
    failures = {value['reason'] for value in result['checks'].values() if value['status'] == 'rejected'}
    assert failures == {'phase_cell_terrain_clearance_veto', 'energy_reserve'}
    assert result['stock_floor_lower_wh'] == 54.1
    assert result['measurement_status'] == plans.FOLLOWUP


def test_moving_land_uses_inward_pad_limited_runout(inputs):
    scope, *derivation = inputs
    moving = scope['land_controls'][-1]
    plan, details = plans.make_plan(scope, moving, *derivation, 72.624, 44.66)
    stage = plan['staging']
    assert stage['command_speed_mps'] == -2
    assert stage['start_along_m'] > stage['loiter_along_m'] == 0 > stage['limit_along_m']
    assert abs(stage['limit_along_m']) < scope['pad']['radius_m'] < details['mode_window_runout_m']
    assert plan['staging']['native_time_upper_s'] >= details['pinned_terminal_time_s']
    assert details['terminal_height_upper_m'] == 90


def test_full_pack_package_screen_and_runtime_voltage_ceiling(inputs, monkeypatch):
    legacy, *derivation = inputs
    scope = pins.checked_scope(scenario_id=pins.FULL_SCENARIO)
    home_height = scope['inherited_physical_inputs']['home_ne_amsl_m'][2]
    site = SimpleNamespace(terrain=SimpleNamespace(sample_local=lambda *_: SimpleNamespace(elevation_m=home_height)))
    monkeypatch.setattr(plans.demo, 'verify_retask_home_survey', lambda *_: (1, 2, 3))
    monkeypatch.setattr(plans, 'check_static_geometry', lambda *_, **__: None)
    package = SimpleNamespace(document=dict(budget=dict(energy_wh=97.68, reserve_energy_wh=19.536,
                                                        time_s=1000, reserve_time_s=120)))
    template = plans.document(pins.ROOT / pins.LEGACY.template)
    for cell in scope['cells'] + scope['land_controls']:
        plan, details = plans.make_plan(scope, cell, *derivation, 72.624, 44.66)
        old, _ = plans.make_plan(legacy, cell, *derivation, 72.624, 44.66)
        assert (plan['target'], plan['staging']) == (old['target'], old['staging'])
        result = plans.static_checks(scope, cell, plan, details, site, {}, package, None, template)
        rtl = cell['action'] == 'return'
        assert result['status'] == 'no_static_veto'
        assert result['deadline_boot_quote_rejection'] is None
        assert result['package_headroom_wh'] == (0.662 if rtl else 48.653)
        assert result['voltage_ceiling_headroom_wh'] == (-2.018 if rtl else 45.973)
        assert result['voltage_ceiling_rejection'] == ('energy_reserve' if rtl else None)
        assert result['measurement_status'] == plans.FOLLOWUP
