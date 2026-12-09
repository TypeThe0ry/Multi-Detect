"""Offline phase-cell plan derivation and collector compatibility."""

from fractions import Fraction
from io import BytesIO
from math import ceil
from pathlib import Path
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


@pytest.mark.parametrize(('scenario', 'expected_count'), [
    (pins.SCENARIO, 24), (pins.FULL_SCENARIO, 24), (pins.LONG200_SCENARIO, 3), (pins.V3_SCENARIO, 4), (pins.V3B_SCENARIO, 4),
    (pins.V3C200_SCENARIO, 2), (pins.LONG57_202_V2_SCENARIO, 1),
])
def test_all_cells_are_deterministic_and_validate_with_collector(inputs, tmp_path, scenario, expected_count):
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
    assert len(ids) == expected_count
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
        if plan['staging']['command_speed_mps'] == 0:
            assert {k: v for k, v in plan['staging'].items() if not k.startswith('native_')} == {
                k: v for k, v in old['staging'].items() if not k.startswith('native_')}
        else:
            # Moving full-pack cells widen radius_tolerance_m (and derived start/limit/deadline) while keeping other staging fields identical.
            unchanged = ('height_tolerance_m', 'speed_tolerance_mps', 'cross_track_m',
                         'loiter_along_m', 'command_speed_mps')
            assert {k: plan['staging'][k] for k in unchanged} == {k: old['staging'][k] for k in unchanged}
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


def test_plan_boot_origin_quote_carries_prearm_margin():
    assert plans.PREARM_ORIGIN_MARGIN_S == plans.PREARM_ANCHOR_TIMEOUT_S == 90.0
    assert plans.quoted_boot_origin([72_624, 70_000]) == 162.624
    with pytest.raises(ValueError, match='origin boot samples are required'):
        plans.quoted_boot_origin([])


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
        if plan['staging']['command_speed_mps'] == 0:
            assert plan['staging']['stage_deadline_s'] == old_plan['staging']['stage_deadline_s']
        else:
            assert plan['staging']['stage_deadline_s'] <= old_plan['staging']['stage_deadline_s']
        assert plan['staging']['stage_deadline_s'] > details['fault_earliest_boot_s']
        assert details['stage_deadline_boot_quote_s'] + plan['staging']['native_time_upper_s'] + 120 <= 1000


def test_full_pack_moving_radius_tolerance_formula_and_hover_byte_identical(inputs, monkeypatch):
    legacy, tracking, rows, phase = inputs
    # Use the archived tracking residual that produces the exact 0.82 m fixed base tolerance.
    archived_tracking = {**tracking, 'radial_tracking_m': 0.5360077918752317}
    full = pins.checked_scope(scenario_id=pins.FULL_SCENARIO)
    expected_by_speed = {0: 0.82, 1: 1.2, 2: 2.4, 3.5: 4.2, 5.05: 6.06}
    hover_cells = []
    windows_by_radius = {}
    for cell in full['cells'] + full['land_controls']:
        plan, details = plans.make_plan(full, cell, archived_tracking, rows, phase, 72.624, 44.66)
        old_plan, old_details = plans.make_plan(legacy, cell, archived_tracking, rows, phase, 72.624, 44.66)
        entry_speed = plan['target']['entry_speed_mps']
        expected_tol = expected_by_speed[entry_speed]
        assert plan['staging']['radius_tolerance_m'] == expected_tol
        assert old_plan['staging']['radius_tolerance_m'] == 0.82
        assert details['native_quote']['inputs']['radius_tolerance_m'] == expected_tol
        assert details['native_quote']['inputs']['worst_case_radius_m'] == pytest.approx(
            plan['target']['radius_m'] + 20.5 + 1 + expected_tol
        )
        if plan['staging']['command_speed_mps'] == 0:
            hover_cells.append(cell['cell_id'])
            # Compare against a forced-0.82 full-pack derivation: hover plans and derivations must be byte-identical.
            monkeypatch.setattr(plans, 'MOVING_RADIUS_TOLERANCE_LATENCY_S', Fraction(0))
            fixed_plan, fixed_details = plans.make_plan(full, cell, archived_tracking, rows, phase, 72.624, 44.66)
            monkeypatch.undo()
            assert pins.manifest_bytes(plan) == pins.manifest_bytes(fixed_plan)
            assert pins.manifest_bytes(details) == pins.manifest_bytes(fixed_details)
            assert {k: v for k, v in plan['staging'].items() if not k.startswith('native_')} == {
                k: v for k, v in old_plan['staging'].items() if not k.startswith('native_')}
        else:
            # Moving LAND keeps the beyond route-fence box strictly inside the same-datum pad sweep room.
            if cell['action'] == 'land-now':
                lo = min(plan['staging']['start_along_m'], plan['staging']['limit_along_m'], 0)
                beyond_lo = lo - plan['staging']['radius_tolerance_m']
                pad_room = full['pad']['radius_m'] - 1 - phase['pad_padding_m']
                assert (beyond_lo**2 + plan['staging']['cross_track_m']**2) ** 0.5 <= pad_room
                assert abs(0 - plan['staging']['start_along_m']) > plan['staging']['radius_tolerance_m']
        r = plan['target']['radius_m']
        lo_win, hi_win = max(0.0, r - expected_tol), r + expected_tol
        if len(cell['radius_m']) > 1:
            assert cell['radius_m'][0] <= lo_win <= hi_win <= cell['radius_m'][-1]
        prev = windows_by_radius.get(r)
        windows_by_radius[r] = (min(lo_win, prev[0]), max(hi_win, prev[1])) if prev else (lo_win, hi_win)
    assert hover_cells == ['land-h83-hover', 'land-h85-hover', 'land-h86-hover']
    # Verify zero overlap across radial bins (0, 65, 150, 225 m).
    ordered = sorted(windows_by_radius.items())
    for (_, (_, hi_a)), (_, (lo_b, _)) in zip(ordered, ordered[1:]):
        assert hi_a < lo_b
    # Verify max(base, |entry_speed| * 1.2) clamps at base when |entry_speed| * 1.2 < base.
    slow_cell = dict(full['cells'][0], entry_speed_mps=[0, 0.5, 1])
    slow_plan, _ = plans.make_plan(full, slow_cell, archived_tracking, rows, phase, 72.624, 44.66)
    assert slow_plan['staging']['radius_tolerance_m'] == 0.82


def test_full_pack_recomputed_static_safety_accepts_all_moving_tolerances(inputs, monkeypatch):
    _, tracking, rows, phase = inputs
    archived_tracking = {**tracking, 'radial_tracking_m': 0.5360077918752317}
    scope = pins.checked_scope(scenario_id=pins.FULL_SCENARIO)
    home_height = scope['inherited_physical_inputs']['home_ne_amsl_m'][2]
    site = SimpleNamespace(terrain=SimpleNamespace(sample_local=lambda *_: SimpleNamespace(elevation_m=home_height)))
    monkeypatch.setattr(plans.demo, 'verify_retask_home_survey', lambda *_: (1, 2, 3))
    monkeypatch.setattr(plans, 'check_static_geometry', lambda *_, **__: None)
    package = SimpleNamespace(document=dict(budget=dict(energy_wh=97.68, reserve_energy_wh=19.536,
                                                        time_s=1000, reserve_time_s=120)))
    template = plans.document(pins.ROOT / pins.LEGACY.template)
    for cell in scope['cells'] + scope['land_controls']:
        plan, details = plans.make_plan(scope, cell, archived_tracking, rows, phase, 72.624, 44.66)
        result = plans.static_checks(scope, cell, plan, details, site, {}, package, None, template)
        assert result['status'] == 'no_static_veto'
        assert result['checks']['nominal_stage_full_pack']['status'] == 'passed'
        assert result['checks']['reserve_at_wire_ceiling_zero_counter_earliest_boot']['status'] == 'passed'


def test_v3b_pins_only_exploratory_speed_and_preserves_v3_staging(inputs):
    _, *derivation = inputs
    previous = pins.checked_scope(scenario_id=pins.V3_SCENARIO)
    scope = pins.checked_scope(scenario_id=pins.V3B_SCENARIO)
    for key in ('parameters', 'measurement_energy_gate', 'handover', 'initial_battery'):
        assert previous[key] == scope[key]
    for old_cell, cell in zip(previous['cells'], scope['cells'], strict=True):
        assert {**old_cell, 'cell_id': old_cell['cell_id'] + 'b'} == cell
        old_plan, _ = plans.make_plan(previous, old_cell, *derivation, 72.624, 44.66)
        plan, details = plans.make_plan(scope, cell, *derivation, 72.624, 44.66)
        plan['evidence_sha256'] = '0' * 64
        assert plan['measurement_rationale'] == scope['measurement_rationale']
        assert plan['staging']['command_speed_mps'] == scope['staging_command_speed_mps'] == 5.13
        assert old_plan['staging']['command_speed_mps'] == 5.0
        assert plan['target'] == old_plan['target']
        for key in plan['staging'].keys() - {'command_speed_mps', 'native_time_upper_s', 'native_energy_upper_wh'}:
            assert plan['staging'][key] == old_plan['staging'][key]
        assert details['direct_rtl_geometry']['runup']['reason'] is None
        bad_stage = {**plan['staging'], 'command_speed_mps': 5.14}
        with pytest.raises(ValueError, match='phase_cell_direct_rtl_plan_mismatch'):
            pins.plan_cell({**plan, 'staging': bad_stage}, scope)


def test_v3c200_pins_geometry_and_rederives_prediction(inputs):
    _, tracking, rows, phase = inputs
    scope = pins.checked_scope(scenario_id=pins.V3C200_SCENARIO)
    assert pins.PREARM_FULL_PCT_MIN == 95
    assert scope['land_controls'] == []
    assert [cell['cell_id'] for cell in scope['cells']] == ['rtl-200-h1-v3', 'rtl-200-h2-v3']
    for cell, height in zip(scope['cells'], (84, 85.5), strict=True):
        plan, details = plans.make_plan(scope, cell, tracking, rows, phase, 72.624, 44.66)
        plan['evidence_sha256'] = '1' * 64
        stage = plan['staging']
        prediction = plan['energy_prediction']
        assert plan['target'] == dict(radius_m=200, height_m=height, entry_speed_mps=5.05)
        assert cell['entry_speed_mps'] == [5, 5.05, 5.1]
        assert plan['handover'] == dict(protocol='offboard-direct-rtl-v1', command=20,
            mode_before=[6, 0], mode_after=[4, 5], max_proof_age_ms=500, native_sends=1, retries=0)
        assert 'no retry/re-tune after a miss' in scope['measurement_rationale'] == plan['measurement_rationale']
        assert stage['command_speed_mps'] == 5.13 and stage['cross_track_m'] == 0.48
        runout = stage['radius_tolerance_m'] + 5.5 * 13
        assert stage['limit_along_m'] == pytest.approx(200 + runout)
        assert details['direct_rtl_geometry']['survey_outer_along_m'] == pytest.approx(
            stage['limit_along_m'] + stage['radius_tolerance_m'])
        assert details['runup_witnesses'] and details['direct_rtl_geometry']['runup']['lead_s'] == 0
        assert prediction == pins.long200_prediction(scope, plan['target'], stage)
        assert prediction['progress_mps'] == 3.9 and len(prediction['sources']) == 7
        assert stage['native_time_upper_s'] == max(prediction['native_time_upper_s'],
            details['native_quote']['totals']['time_upper_s'])
        assert plan['energy_gate']['required_wh'] == pytest.approx(1.25 * prediction['E_pred_wh'])
        assert pins.plan_cell(plan, scope) == cell
        for field, value, error in (
            ('staging', {**stage, 'command_speed_mps': 5.0}, 'phase_cell_direct_rtl_plan_mismatch'),
            ('staging', {**stage, 'cross_track_m': 0.485}, 'phase_cell_direct_rtl_cross_track_mismatch'),
            ('handover', {**plan['handover'], 'retries': 1}, 'phase_cell_direct_rtl_plan_mismatch'),
            ('energy_prediction', {**prediction, 'progress_mps': 4}, 'phase_cell_native_prediction_mismatch'),
            ('energy_gate', {**plan['energy_gate'], 'energy_multiplier': 1.5}, 'phase_cell_energy_gate_mismatch'),
        ):
            with pytest.raises(ValueError, match=error):
                pins.plan_cell({**plan, field: value}, scope)


def test_counter_v2_binds_source_and_retains_v1_manifests(tmp_path):
    from multidetect.sim_teacher import x1_sitl_electrical_counter as counter

    for scenario, path in pins.COUNTER_PATHS.items():
        scope = pins.checked_scope(scenario_id=scenario)
        expected = pins.generate_counter(scope)
        assert path.read_bytes() == pins.manifest_bytes(expected)
        bound = pins.check_counter(path, scope)
        if scenario not in pins.COUNTER_V2_SCENARIOS:
            assert expected['schema'] == counter.SCHEMA
            assert bound.counter_rule is None
            continue
        assert expected['schema'] == counter.SCHEMA_V2
        assert expected['producer_source_sha256'] == pins.digest(Path(counter.__file__).read_bytes())
        assert bound.counter_rule == counter.SAME_TICK_RULE and bound.review_sha256 is None
        changed = tmp_path / 'counter.json'
        changed.write_bytes(pins.manifest_bytes({**expected, 'producer_source_sha256': '0' * 64}))
        with pytest.raises(ValueError, match='differ from the generated'):
            pins.check_counter(changed, scope)


def test_b4_counter_review_binding_and_measurement_readback(tmp_path):
    from multidetect.sim_teacher import x1_sitl_electrical_counter as counter
    from scripts import x1_phase_cell_scenario as scenario

    scenario_id = pins.LONG57_202_V2_SCENARIO
    scope = pins.checked_scope(scenario_id=scenario_id)
    assert scope['counter_rule'] == counter.SAME_TICK_RULE
    assert scope['staging_cross_track_m'] == .48
    assert scope['staging_command_speed_mps'] == 5.12
    assert scope['cells'] == [dict(cell_id='rtl-202-v2-h1-v1', action='return', radius_m=[202],
                                  height_m=[84], entry_speed_mps=[5, 5.05, 5.1])]
    counter_path = pins.COUNTER_PATHS[scenario_id]
    bounds = pins.check_counter(counter_path, scope)
    assert bounds.review_sha256 is None
    assert bounds.template_sha256 == pins.digest(pins.SCOPE_PATHS[scenario_id].read_bytes())
    assert bounds.scope_sha256 == scope['scope_sha256']

    # Loader contract only: review bytes exist only in memory during the test.
    def with_review(bounds_sha256):
        data = pins.manifest_bytes(dict(schema=counter.REVIEW_SCHEMA_V2, basis='ASSUMED_SIM',
            scope='SITL-only', decision='approved', bounds_sha256=bounds_sha256))
        return SimpleNamespace(read_bytes=counter_path.read_bytes,
                               with_suffix=lambda _: SimpleNamespace(read_bytes=lambda: data)), data

    prior_sha = pins.digest(pins.COUNTER_PATHS[pins.LONG57_202_SCENARIO].read_bytes())
    mismatched, _ = with_review(prior_sha)
    with pytest.raises(ValueError, match='does not approve the generated manifest digest'):
        counter.load_bounds(mismatched, pins.generate_counter(scope))
    matched, review_bytes = with_review(bounds.sha256)
    bound = counter.load_bounds(matched, pins.generate_counter(scope))
    assert bound.review_sha256 == pins.digest(review_bytes)
    terrain = SimpleNamespace(sample_local=lambda *_: SimpleNamespace(elevation_m=318.23))
    readback = scenario.MeasurementReadbacks(scope, (pins.ROOT / pins.LEGACY.template).read_bytes(),
                                             pins.AIRFRAME_PATH.read_bytes(), bound, terrain, 'offline-fixture')
    assert readback.electrical_bounds is bound
    assert readback._electrical._counter_rule == counter.SAME_TICK_RULE


def test_b4_unsigned_collection_stops_before_launch(tmp_path, monkeypatch):
    from scripts import x1_phase_cell_collect as collect

    monkeypatch.setattr(collect, '_launch', lambda *_: pytest.fail('unsigned scope reached launch'))
    _, result = collect.collect(SimpleNamespace(output=tmp_path / 'attempt', enable_sitl_phase_cell=True,
        scenario_id=pins.LONG57_202_V2_SCENARIO, cell_id='rtl-202-v2-h1-v1', counter=None))
    assert result['status'] == 'aborted'
    assert result['reason'] == 'ValueError: phase_cell_prediction_counter_review_required'
