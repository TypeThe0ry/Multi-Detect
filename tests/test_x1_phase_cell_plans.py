"""Offline phase-cell plan derivation and collector compatibility."""

from fractions import Fraction
from io import BytesIO
from math import ceil
from types import SimpleNamespace

import pytest

from scripts import x1_phase_cell_plans as plans
from scripts import x1_phase_cell_scope as pins


@pytest.fixture
def inputs():
    scope = pins.checked_scope()
    phase = dict(transit_s=130, terminal_s=85, pad_padding_m=5, height_error_m=3,
                 power_w=dict(hover=1240, climb=1329, cruise=1240, descent=1249, touchdown=1249),
                 witness_radius_m=202, rtl_vertical_padding_m=12, pad_radius_m=16,
                 rtl_witness=dict(climb_excursion_m=.64, largest_truth_interval_us=36000,
                                  capture_proxy_s=6.392, braking_proxy_s=5.536, terminal_to_contact_s=65.156))
    tracking = dict(cruise_speed_error_mps=.7, near_home_speed_error_mps=1.1, radial_tracking_m=.53,
                    vertical_tracking_m=.15, cross_track_m=.47)
    rows = [[(0, 0, 0, 1), (2, 2, 400, 2), (4, 3.5, 600, 3), (7, 5.1, 850, 4)]]
    return scope, tracking, rows, phase


@pytest.mark.parametrize('scenario', tuple(pins.SCOPE_PATHS))
def test_all_cells_are_deterministic_and_validate_with_collector(inputs, tmp_path, scenario):
    _, *derivation = inputs
    scope = pins.checked_scope(scenario_id=scenario)
    evidence = tmp_path / 'evidence.json'
    evidence.write_bytes(pins.manifest_bytes(dict(provenance=plans.PROVENANCE)))
    paths = (*pins.SCOPE_PATHS.values(), *pins.COUNTER_PATHS.values(), pins.FULL_SCHEDULE_PATH)
    before = tuple(path.read_bytes() for path in paths)
    ids = set()
    for cell in scope['cells'] + scope['land_controls']:
        def derive():
            plan, details = plans.make_plan(scope, cell, *derivation, 72.624, 44.66)
            evidence.write_bytes(pins.manifest_bytes(dict(provenance=plans.PROVENANCE, derivations=details)))
            plan['evidence_sha256'] = pins.digest(evidence.read_bytes())
            return plan, details

        plan, details = derive()
        data = pins.manifest_bytes(plan)
        assert pins.manifest_bytes(derive()) == pins.manifest_bytes((plan, details))
        assert set(plans.PROVENANCE) == {f'{group}.{key}' for group in ('target', 'staging') for key in plan[group]}
        path = tmp_path / (cell['cell_id'] + '.json')
        path.write_bytes(data)
        review = pins.manifest_bytes(dict(schema='x1.phase-cell-plan-review.v1', basis=scope['basis'],
            scope=scope['scope'], decision='approved', scope_sha256=scope['scope_sha256'], plan_sha256=pins.digest(data)))
        # Exercise the exact live loader with a test-only input in memory.
        assert pins.check_plan(scope, path, SimpleNamespace(read_bytes=BytesIO(review).read), evidence) == (plan, cell)
        ids.add(plan['cell_id'])
    assert len(ids) == 24
    assert tuple(path.read_bytes() for path in paths) == before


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


def test_full_pack_sufficiency_screen_and_runtime_voltage_ceiling(inputs, monkeypatch):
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
        assert plan['target'] == old['target']
        assert {k: v for k, v in plan['staging'].items() if not k.startswith('native_')} == {
            k: v for k, v in old['staging'].items() if not k.startswith('native_')}
        details['counter_estimate_readings'] = dict(arm_plus_13_3s='reference', stage_ready='ready', deadline='deadline')
        readings = dict(reference=dict(allowance_wh=3.139, boot_frame_us=26616000),
                        ready=dict(allowance_wh=26.223, boot_frame_us=112624000),
                        deadline=dict(allowance_wh=37., boot_frame_us=153624000))
        result = plans.static_checks(scope, cell, plan, details, site, {}, package, None, template,
                                     counter_estimate=dict(readings=readings))
        assert result['status'] == 'no_static_veto'
        assert result['required_lower_bound_wh'] == 67.056
        assert result['counter_used_exclusive_limit_wh'] == 27.944
        assert result['voltage_ceiling_rejection'] is None
        assert result['estimated_staged_screen'] == 'fail'
        assert result['measurement_status'] == plans.FOLLOWUP
        screens = result['wire_screens']
        assert screens['zero_counter_deadline']['rejection'] is None
        assert screens['stage_ready']['rejection'] is None
        assert screens['deadline']['rejection'] == 'energy_reserve'
        assert screens['deadline']['headroom_wh'] == pytest.approx(95 - 67.056 - 37)


def test_full_pack_quote_provenance_and_radius_monotonicity(inputs):
    _, *derivation = inputs
    scope = pins.checked_scope(scenario_id=pins.FULL_SCENARIO)
    groups = {}
    for cell in scope['cells'] + scope['land_controls']:
        plan, details = plans.make_plan(scope, cell, *derivation, 72.624, 44.66)
        quote = details['native_quote']
        assert quote['measurement_status'] == plans.FOLLOWUP and quote['unverified']
        assert quote['target'] == plan['target']
        rtl = cell['action'] == 'return'
        vector = quote['phase_vector']
        expected = {'capture', 'descent', 'touchdown'} | ({'cruise', 'braking'} if rtl else set())
        assert set(vector) == expected
        assert set(plans.QUOTE_PROVENANCE) == {'target', 'radius', 'altitude', 'speed', 'capture', 'cruise',
            'braking', 'descent_touchdown', 'boundary_overlap', 'path', 'totals', 'witness', 'reserve'}
        q = quote['inputs']
        assert q['worst_case_radius_m'] == pytest.approx(plan['target']['radius_m'] + 20.5 + 1 + q['radius_tolerance_m'])
        assert q['height_lower_m'] == plan['target']['height_m'] - 4
        assert sum(p['shared_edges'] for p in vector.values()) == 2 * (len(vector) - 1)
        for p in vector.values():
            assert p['equation']
            assert p['time_upper_s'] >= p['base_time_s'] + p['shared_edges'] * q['shared_boundary_charge_per_side_s']
            assert p['length_upper_m'] >= p['time_upper_s'] * q['path_speed_upper_mps']
            assert p['energy_w_s'] == p['time_upper_s'] * p['power_w']
        sec = sum(p['time_upper_s'] for p in vector.values())
        energy = ceil(Fraction(sum(p['energy_w_s'] for p in vector.values()) * 1000, 3600)) / 1000
        assert quote['totals'] == dict(time_upper_s=sec, energy_upper_wh=energy,
                                       length_upper_m=sum(p['length_upper_m'] for p in vector.values()))
        assert (sec, energy) == (plan['staging']['native_time_upper_s'], plan['staging']['native_energy_upper_wh'])
        target = plan['target']
        if rtl:
            groups.setdefault((target['height_m'], target['entry_speed_mps']), []).append((target['radius_m'], sec, energy))
    for group in groups.values():
        for a, b in zip(sorted(group), sorted(group)[1:]):
            assert a[0] < b[0] and a[1] <= b[1] and a[2] <= b[2]


def test_full_scope_and_counter_pin_battery_sufficiency():
    scope = pins.checked_scope(scenario_id=pins.FULL_SCENARIO)
    legacy = pins.checked_scope()
    assert scope['initial_battery']['staging_not_before_ms'] == pins.FULL_STAGING_NOT_BEFORE_MS == 20_000
    assert legacy['inherited_physical_inputs']['at_ms'] == 40_000
    assert scope['scope_sha256'] == 'e569bf3c1f6bc74c135285464c647f096c1f68e1c5c3a74731f71d967cb63bf2'
    assert pins.digest(pins.FULL_SCOPE_PATH.read_bytes()) == '55aeef07e885260e51a7db173c9eb58696636cced9a6b5a6e95f0601aff723d8'
    counter = pins.check_counter(pins.FULL_COUNTER_PATH, scope)
    assert counter.sha256 == '30a5cbee13c9d281d9fd89dc95a74356120156a8f024ab72a6b0e9a5d5810114'
    assert counter.review_sha256 is not None  # compute line approval record for the exact manifest bytes
    assert pins.FULL_COUNTER_PATH.with_suffix(".validation.json").exists()
    assert pins.digest(pins.FULL_SCHEDULE_PATH.read_bytes()) == '6bfb093ba742925d2b56a9ab0eb3fb976fd436ebf58c4e1b5b5fff691fd23625'


def test_full_pack_staging_timing_propagates_to_plans_and_time_gate(inputs):
    legacy, *derivation = inputs
    scope = pins.checked_scope(scenario_id=pins.FULL_SCENARIO)
    for cell in scope['cells'] + scope['land_controls']:
        plan, details = plans.make_plan(scope, cell, *derivation, 72.624, 44.66)
        old_plan, old_details = plans.make_plan(legacy, cell, *derivation, 72.624, 44.66)
        assert details['fault_earliest_boot_s'] == 20.0
        assert old_details['fault_earliest_boot_s'] == 40.0
        assert plan['staging']['stage_deadline_s'] == old_plan['staging']['stage_deadline_s']
        assert plan['staging']['stage_deadline_s'] > details['fault_earliest_boot_s']
        assert details['stage_deadline_boot_quote_s'] + plan['staging']['native_time_upper_s'] + 120 <= 1000
