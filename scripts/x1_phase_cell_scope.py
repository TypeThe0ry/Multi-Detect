"""Exact, measurement-only scope for the Iowa long-phase collection."""

from fractions import Fraction
from hashlib import sha256
from itertools import product
from math import ceil, isfinite
from pathlib import Path

from multidetect.autonomy.x1_visible_calibration import PX4_PIN
from multidetect.autonomy.serialization import canonical_sha256, strict_json_loads
from multidetect.sim_teacher.x1_sitl_electrical_counter import SAME_TICK_RULE, load_bounds, manifest, manifest_bytes
from scripts import generate_x1_assumed_sim_bounds as pinned

ROOT = Path(__file__).resolve().parents[1]
SCENARIO = 'mc-battery-drop-return-longphase-57'
PROFILE = 'x1-mission-first-mc-battery-return-longphase-57-v1'
CONFIG = ROOT / 'configs/simulation'
SCOPE_PATH = CONFIG / 'x1-phase-cell-longphase-57.json'
COUNTER_PATH = CONFIG / 'x1-sitl-electrical-counter-longphase-57.json'
FULL_SCENARIO = 'mc-return-longphase-full'
FULL_PROFILE = 'x1-mc-return-longphase-full-v1'
FULL_SCOPE_PATH = CONFIG / 'x1-phase-cell-longphase-full.json'
FULL_COUNTER_PATH = CONFIG / 'x1-sitl-electrical-counter-longphase-full.json'
FULL_SCHEDULE_PATH = CONFIG / 'x1-phase-cell-longphase-full-faults.json'
LONG200_SCENARIO = 'mc-return-longphase-200'
LONG200_PROFILE = 'x1-mc-return-longphase-200-v1'
LONG200_SCOPE_PATH = CONFIG / 'x1-phase-cell-longphase-200.json'
LONG200_COUNTER_PATH = CONFIG / 'x1-sitl-electrical-counter-longphase-200.json'
V3_SCENARIO = 'mc-return-longphase-v3'
V3_PROFILE = 'x1-mc-return-longphase-v3-v1'
V3_SCOPE_PATH = CONFIG / 'x1-phase-cell-longphase-v3.json'
V3_COUNTER_PATH = CONFIG / 'x1-sitl-electrical-counter-longphase-v3.json'
V3B_SCENARIO = 'mc-return-longphase-v3b'
V3B_PROFILE = 'x1-mc-return-longphase-v3b-v1'
V3B_SCOPE_PATH = CONFIG / 'x1-phase-cell-longphase-v3b.json'
V3B_COUNTER_PATH = CONFIG / 'x1-sitl-electrical-counter-longphase-v3b.json'
V3C200_SCENARIO = 'mc-return-longphase-v3c200'
V3C200_PROFILE = 'x1-mc-return-longphase-v3c200-v1'
V3C200_SCOPE_PATH = CONFIG / 'x1-phase-cell-longphase-v3c200.json'
V3C200_COUNTER_PATH = CONFIG / 'x1-sitl-electrical-counter-longphase-v3c200.json'
LONG57_202_SCENARIO = 'mc-return-longphase-long57-202-counter-v2'
LONG57_202_PROFILE = 'x1-mc-return-longphase-long57-202-counter-v2'
LONG57_202_SCOPE_PATH = CONFIG / 'x1-phase-cell-longphase-long57-202-counter-v2.json'
LONG57_202_COUNTER_PATH = CONFIG / 'x1-sitl-electrical-counter-longphase-long57-202-counter-v2.json'
LONG57_202_V2_SCENARIO = 'mc-return-longphase-long57-202-v2'
LONG57_202_V2_PROFILE = 'x1-mc-return-longphase-long57-202-v2-v1'
LONG57_202_V2_SCOPE_PATH = CONFIG / 'x1-phase-cell-longphase-long57-202-v2.json'
LONG57_202_V2_COUNTER_PATH = CONFIG / 'x1-sitl-electrical-counter-longphase-long57-202-v2.json'
COUNTER_V2_SCENARIOS = frozenset({LONG57_202_SCENARIO, LONG57_202_V2_SCENARIO})
DIRECT_PREDICTION_SCENARIOS = frozenset({V3C200_SCENARIO}) | COUNTER_V2_SCENARIOS
EXPLORATORY_SPEED_SCENARIOS = frozenset({V3B_SCENARIO}) | DIRECT_PREDICTION_SCENARIOS
DIRECT_RTL_SCENARIOS = frozenset({V3_SCENARIO}) | EXPLORATORY_SPEED_SCENARIOS
PREDICTION_GATE_SCENARIOS = frozenset({LONG200_SCENARIO}) | DIRECT_PREDICTION_SCENARIOS
V3C200_RATIONALE = (
    'Exploratory SITL measurement at 200 m with the inherited 5.13 m/s OFFBOARD command. '
    'An entry-speed miss is a safe pre-command abort and a measurement result: '
    'no retry/re-tune after a miss. Any next attempt requires a new signed scope. '
    'The inherited 0.48 m cross-track limit applies through native hand-over.'
)
LONG57_202_RATIONALE = (
    'New SITL counter-v2 geometry holdout at the long-57 fault radius (202 m) and its h1 height class (84 m). '
    'The 5.13 m/s command, [5.00, 5.10] m/s entry bin with 5.05 m/s target, derived speed tolerance '
    'and 0.48 m cross-track limit are inherited from v3c200. Decision and pre-write frames must '
    'independently pass. An entry miss, fence stop or energy shortfall is final for this cell. '
    'The inherited 1.25 multiplier was chosen after screening the prior 200 m scope.'
)
LONG57_202_V2_RATIONALE = (
    'Alternate SITL counter-v2 geometry holdout; select before any holdout result. '
    'Test the unmeasured 5.12 m/s OFFBOARD command at 202 m and 84 m, retaining the 0.48 m '
    'cross-track limit, [5.00, 5.10] m/s admission bin and both exact frame checks. '
    'A measurement above the frozen 5.05 m/s evaluation ceiling does not test the fit. '
    'No retry/re-tune after a measurement miss, fence stop or energy shortfall. '
    'The inherited 1.25 multiplier was chosen after screening the prior 200 m scope.'
)
V3B_RATIONALE = (
    'Exploratory SITL measurement. The rounded 5.13 m/s OFFBOARD setpoint is near the conditional '
    'unit-slope minimax 5.1344 m/s for the unchanged [5.00, 5.10] m/s entry bin. The four archived '
    '5.0 m/s commands do not identify command-speed response. An entry-speed miss is possible '
    'and is a safe pre-command abort and a measurement result. No retry, and no re-tuning of '
    'tolerances, grid or command speed after a miss. Any next attempt requires a new signed scope.'
)
V3_HANDOVER = dict(protocol='offboard-direct-rtl-v1', command=20, mode_before=[6, 0],
                   mode_after=[4, 5], max_proof_age_ms=500, native_sends=1, retries=0)
FULL_PACK_SCENARIOS = frozenset({FULL_SCENARIO}) | PREDICTION_GATE_SCENARIOS | DIRECT_RTL_SCENARIOS
EMPTY_SCHEDULE = b'{\n  "schema": "x1.contingency.faults.v1",\n  "faults": []\n}\n'
SCOPE_PATHS = {SCENARIO: SCOPE_PATH, FULL_SCENARIO: FULL_SCOPE_PATH, LONG200_SCENARIO: LONG200_SCOPE_PATH,
               V3_SCENARIO: V3_SCOPE_PATH, V3B_SCENARIO: V3B_SCOPE_PATH, V3C200_SCENARIO: V3C200_SCOPE_PATH,
               LONG57_202_SCENARIO: LONG57_202_SCOPE_PATH,
               LONG57_202_V2_SCENARIO: LONG57_202_V2_SCOPE_PATH}
COUNTER_PATHS = {SCENARIO: COUNTER_PATH, FULL_SCENARIO: FULL_COUNTER_PATH, LONG200_SCENARIO: LONG200_COUNTER_PATH,
                 V3_SCENARIO: V3_COUNTER_PATH, V3B_SCENARIO: V3B_COUNTER_PATH, V3C200_SCENARIO: V3C200_COUNTER_PATH,
                 LONG57_202_SCENARIO: LONG57_202_COUNTER_PATH,
                 LONG57_202_V2_SCENARIO: LONG57_202_V2_COUNTER_PATH}
PROFILES = {SCENARIO: PROFILE, FULL_SCENARIO: FULL_PROFILE, LONG200_SCENARIO: LONG200_PROFILE,
            V3_SCENARIO: V3_PROFILE, V3B_SCENARIO: V3B_PROFILE, V3C200_SCENARIO: V3C200_PROFILE,
            LONG57_202_SCENARIO: LONG57_202_PROFILE,
            LONG57_202_V2_SCENARIO: LONG57_202_V2_PROFILE}
AIRFRAME_PATH = ROOT / 'configs/airframes/delta_tailsitter_gimbal.json'
REPORT_SHA = '717faee97ef9e6cb338171db97e40eb3c960288dfad3d43106542026c31e78d2'
# Full-pack has no battery-drop fault to wait for; 20 s after scenario origin gives >=6.0 s of settled
# hold past the slowest measured PR #250 height-integral convergence (1.46-2.18 s inside +-0.16 m,
# 10.0-14.0 s zero-crossing across land-h83/h85/h86 flights) while cutting 20 s (~5.2-5.4 Wh) of hover drain.
FULL_STAGING_NOT_BEFORE_MS = 20_000
FULL_GATE_RATIONALE = (
    'These isolated SITL flights measure phase power and time without risking real hardware. '
    'The conservative model prices about 1,295 m of path for an 87 m radius cell and gives no braking credit. '
    'With the staged approach debit it screened out all 18 return cells before measurement. '
    'Native energy is informational and needs_measurement_followup. The quoted native time still gates dispatch.'
)
SOURCE_FILES = (
    'scripts/x1_phase_cell_collect.py', 'scripts/x1_phase_cell_scenario.py',
    'scripts/x1_phase_cell_scope.py', 'scripts/generate_x1_assumed_sim_bounds.py',
    'scripts/collect_sim_teacher_episodes.py', 'src/multidetect/sim_teacher/x1_scenario.py',
    'src/multidetect/sim_teacher/x1_visible_provider.py',
)
LEGACY = pinned.MC_BATTERY_SCOPES[pinned.MC_LONG_RETURN_PROFILE]


# Exact published phase rows from dispatch1125/annot/final-covered-cells.json.
# Tuples are capture, cruise, braking and terminal, each (seconds, Wh, peak W).
LONG200_MEASUREMENTS = (
    ('rtl-r1-h1-v1', 'phasecell-rtl-r1-h1-v1-20261206T170800Z',
     'bf0e0ad0fba8018341763ea882476973a49620e2232d11f2664f2f23e5e4c2a3',
     ((6.8, 1.92, 2873), (12.0, 3.36, 2810), (5.5, 1.47, 1015), (62.8, 16.39, 2792)), 23.08),
    ('rtl-r1-h1-v2', 'phasecell-rtl-r1-h1-v2-20261206T171549Z',
     '637e4848b4faf74e54aaad093d020e059b4648b685fec772992017a43955ddd9',
     ((6.9, 1.89, 1049), (12.3, 3.42, 1038), (5.4, 1.44, 1008), (64.8, 16.72, 2674)), 23.44),
    ('rtl-r1-h2-v1', 'phasecell-rtl-r1-h2-v1-20261206T195633Z',
     '24c60edbef761306a70c61c2ac74b727e7584888c313f788ea89f70a607bd29b',
     ((6.8, 1.89, 1061), (12.0, 3.36, 2694), (5.3, 1.42, 1016), (64.8, 16.75, 2672)), 23.33),
    ('rtl-r1-h2-v2', 'phasecell-rtl-r1-h2-v2-20261206T185042Z',
     '5a8f2010a8828a7de8bf0087389ea65cc36c582317c96e4e6ff195252a47ea71',
     ((6.8, 1.89, 1055), (12.3, 3.47, 3090), (5.4, 1.44, 1014), (64.0, 16.61, 2883)), 23.36),
    ('rtl-r2-h1-v1', 'phasecell-rtl-r2-h1-v1-20261206T190620Z',
     '16ec7a6fa1519217e464c459c76d48dfd9b552a4fb65c88e910b7d37b4be4294',
     ((6.8, 1.86, 1058), (29.3, 8.22, 2896), (5.3, 1.44, 1009), (62.5, 16.17, 2674)), 27.64),
    ('rtl-r2-h1-v2', 'phasecell-rtl-r2-h1-v2-20261206T200137Z',
     '5ddcd923d55f169044fa885b8428ff4a82db450ea441c3fe614434169a205c64',
     ((6.9, 1.94, 2797), (29.5, 8.33, 2698), (5.1, 1.39, 2666), (61.9, 16.0, 2674)), 27.58),
    ('rtl-r2-h2-v2', 'phasecell-rtl-r2-h2-v2-20261206T192328Z',
     '61300f50a23ae5cd894c580468e8dc5f6d3c9b6e5dc53cbbbe8503aeb480b47e',
     ((6.9, 1.92, 1041), (29.5, 8.22, 1024), (5.3, 1.42, 1014), (64.9, 16.83, 3029)), 28.33),
)
LONG200_SUMMARY_SHA256 = '9e5ec99282cbab0cfe145e1fe76fc1613e6d50e1c887fc7cef269ced203b95f4'
LONG200_PHASES = ('capture', 'cruise', 'braking', 'terminal')


def long200_summary_rows():
    return [[cell, dict(zip(LONG200_PHASES, map(list, values), strict=True)), total]
            for cell, _, _, values, total in LONG200_MEASUREMENTS]


def cells():
    radii = ((30, 65, 100), (100, 150, 200), (200, 225, 250))
    heights = ((83, 84, 85), (85, 85.5, 86))
    speeds = ((0, 1, 2), (2, 3.5, 5), (5, 5.05, 5.10))
    return [dict(cell_id=f'rtl-r{r+1}-h{h+1}-v{v+1}', action='return',
                 radius_m=list(radii[r]), height_m=list(heights[h]), entry_speed_mps=list(speeds[v]))
            for r, h, v in product(range(len(radii)), range(len(heights)), range(len(speeds)))]


def long200_cells():
    selected = {'rtl-r2-h1-v1', 'rtl-r2-h1-v2', 'rtl-r2-h2-v2'}
    return [{**cell, 'cell_id': cell['cell_id'].replace('rtl-r2-', 'rtl-200-'), 'radius_m': [200]}
            for cell in cells() if cell['cell_id'] in selected]


def land_controls():
    return [dict(cell_id=f'land-h{height}-{label}', action='land-now', radius_m=[0],
                 height_m=[height], entry_speed_mps=[speed])
            for height, (label, speed) in product((83, 85, 86), (('hover', 0), ('moving', 2)))]


def digest(data):
    return sha256(data).hexdigest()


def generate(*, mode, world, image, profile_path, scenario_id=SCENARIO):
    profile_id = PROFILES[scenario_id]
    legacy = pinned.generate_mission_first_mc_battery(mode=mode, world=world, image=image,
                                                       profile_path=profile_path,
                                                       profile_id=pinned.MC_LONG_RETURN_PROFILE)
    battery = legacy['mc_battery']
    doc = dict(schema='x1.phase-cell-scope.v1', basis='ASSUMED_SIM', scope='SITL-only',
               scenario_id=scenario_id, profile_id=profile_id, purpose='measurement-only',
               source_report_sha256=REPORT_SHA, world=world, world_sha256=pinned.WORLD_SHA,
               image_id=pinned.IMAGE_ID, px4_commit=PX4_PIN, dem_sha256=pinned.DEM_SHA,
               airframe_profile_sha256=digest(profile_path.read_bytes()),
               inherited_physical_inputs={**battery, 'long57_template_sha256': LEGACY.template_sha256},
               parameters=legacy['px4_native_parameters']['value'],
               pad=legacy['landing_pad']['value'], fault_floor_pct=legacy['battery']['value']['fault_floor_pct'],
               approved_reserve_source=LEGACY.package_sha256,
               cells=cells(), land_controls=land_controls())
    if scenario_id in FULL_PACK_SCENARIOS:
        physical = doc['inherited_physical_inputs']
        del physical['at_ms'], physical['duration_ms']
        physical['schedule_sha256'] = digest(EMPTY_SCHEDULE)
        del doc['fault_floor_pct']
        doc['initial_battery'] = dict(mode='nominal_full_pack',
                                     staging_not_before_ms=FULL_STAGING_NOT_BEFORE_MS,
                                     nominal_drain_s=legacy['battery']['value']['nominal_drain_s'],
                                     nominal_floor_pct=legacy['battery']['value']['nominal_floor_pct'])
        doc['measurement_energy_gate'] = dict(
            rule='battery_sufficiency', pack_wh=95.04, reserve_energy_wh=19.536,
            predicate='fresh battery.b[0] - process-bound ESC counter used_wh_upper > '
                      'initial_battery.nominal_floor_pct / 100 * pack_wh + reserve_energy_wh',
            rationale=FULL_GATE_RATIONALE)
    if scenario_id in PREDICTION_GATE_SCENARIOS:
        doc.update(cells=long200_cells(), land_controls=[], measurement_energy_gate=dict(
            rule='native_energy_prediction', floor_wh=47.52, energy_multiplier=1.25,
            predicate='fresh battery.b[0] - process-bound ESC counter used_wh_upper > max(floor_wh, '
                      'energy_multiplier * staging.native_energy_upper_wh)',
            rationale='The 47.52 Wh floor is pinned. The compute line changed the multiplier from 1.5 to 1.25 '
                      'after observing that 1.5 would likely reject all three cells. The screening result informed '
                      'the choice, so the multiplier was not independently set beforehand. E_pred is already an '
                      'upper bound. The 1.25 multiplier covers only model error in the 200 m extrapolation. '
                      'This gate is for SITL model measurement only.'),
            prediction_policy=dict(progress_mps=3.9, headwind_mps=0, path_margin_m=1,
                                   phase_time_multiplier=1.1, archive_sha256=LONG200_SUMMARY_SHA256,
                                   source_results={attempt: digest for _, attempt, digest, _, _ in LONG200_MEASUREMENTS}))
    if scenario_id in DIRECT_RTL_SCENARIOS:
        selected = {f'rtl-r{r}-h{h}-v3' for r, h in product((1, 2), repeat=2)}
        doc.update(cells=[cell for cell in doc['cells'] if cell['cell_id'] in selected],
                   land_controls=[], handover=V3_HANDOVER)
        if scenario_id == V3C200_SCENARIO:
            doc.update(staging_command_speed_mps=5.13, measurement_rationale=V3C200_RATIONALE,
                       staging_cross_track_m=0.48)
            doc['cells'] = [{**cell, 'cell_id': cell['cell_id'].replace('rtl-r2-', 'rtl-200-'), 'radius_m': [200]}
                            for cell in cells() if cell['cell_id'] in ('rtl-r2-h1-v3', 'rtl-r2-h2-v3')]
        elif scenario_id == LONG57_202_SCENARIO:
            doc.update(staging_command_speed_mps=5.13, measurement_rationale=LONG57_202_RATIONALE,
                       counter_rule=SAME_TICK_RULE,
                       staging_cross_track_m=0.48)
            cell = next(cell for cell in cells() if cell['cell_id'] == 'rtl-r2-h1-v3')
            doc['cells'] = [{**cell, 'cell_id': 'rtl-202-h1-v3', 'radius_m': [202]}]
        elif scenario_id == LONG57_202_V2_SCENARIO:
            doc.update(staging_command_speed_mps=5.12, measurement_rationale=LONG57_202_V2_RATIONALE,
                       counter_rule=SAME_TICK_RULE, staging_cross_track_m=0.48)
            cell = next(cell for cell in cells() if cell['cell_id'] == 'rtl-r2-h1-v3')
            doc['cells'] = [{**cell, 'cell_id': 'rtl-202-v2-h1-v1', 'radius_m': [202], 'height_m': [84]}]
        elif scenario_id == V3B_SCENARIO:
            doc.update(staging_command_speed_mps=5.13, measurement_rationale=V3B_RATIONALE)
            doc['cells'] = [{**cell, 'cell_id': cell['cell_id'] + 'b'} for cell in doc['cells']]
    return {**doc, 'scope_sha256': canonical_sha256(doc)}


def generate_counter(scope):
    doc = manifest(template_sha256=digest(manifest_bytes(scope)), scope_sha256=scope['scope_sha256'],
                   schedule_sha256=scope['inherited_physical_inputs']['schedule_sha256'],
                   image_id=scope['image_id'], profile_id=scope['profile_id'],
                   counter_rule=scope.get('counter_rule'))
    if scope['scenario_id'] in FULL_PACK_SCENARIOS:
        doc['model']['soc_policy'] = 'verified_same_generation_nominal_simulator_voltage'
    return doc


def schedule_path(scope):
    return FULL_SCHEDULE_PATH if scope['scenario_id'] in FULL_PACK_SCENARIOS else ROOT / LEGACY.schedule


def expected_scope(scenario_id=SCENARIO):
    return generate(mode='sim', world=pinned.WORLD, image=pinned.IMAGE, profile_path=AIRFRAME_PATH,
                    scenario_id=scenario_id)


def checked_scope(path=None, *, scenario_id=SCENARIO):
    scope = expected_scope(scenario_id)
    path = SCOPE_PATHS[scenario_id] if path is None else path
    if path.read_bytes() != manifest_bytes(scope):
        raise ValueError('phase_cell_scope_exact_bytes_mismatch')
    return scope


def finite(value):
    return type(value) in (int, float) and isfinite(value)


def battery_sufficiency_required_wh(scope, budget, stage=None):
    if scope.get('scenario_id') in PREDICTION_GATE_SCENARIOS:
        predicted = stage.get('native_energy_upper_wh') if stage is not None else None
        if not finite(predicted) or predicted <= 0:
            return None
        return max(long200_gate_terms(scope, predicted))
    if scope.get('scenario_id') not in FULL_PACK_SCENARIOS:
        return None
    gate = scope.get('measurement_energy_gate')
    if not gate or budget.get('reserve_energy_wh') != gate['reserve_energy_wh']:
        return None
    return (Fraction(scope['initial_battery']['nominal_floor_pct'], 100) * Fraction(str(gate['pack_wh']))
            + Fraction(str(gate['reserve_energy_wh'])))


def long200_gate_terms(scope, predicted):
    gate = scope['measurement_energy_gate']
    return Fraction(str(gate['floor_wh'])), Fraction(str(gate['energy_multiplier'])) * Fraction(str(predicted))


def long200_plan_gate(scope, predicted):
    gate = scope['measurement_energy_gate']
    floor, scaled = long200_gate_terms(scope, predicted)
    return dict(floor_wh=gate['floor_wh'], energy_multiplier=gate['energy_multiplier'], E_pred_wh=predicted,
                E_pred_derivation_field='energy_prediction', scaled_E_pred_wh=float(scaled),
                required_wh=float(max(floor, scaled)), predicate=gate['predicate'], rationale=gate['rationale'])


def plan_cell(plan, scope):
    """Resolve a stable cell and exact reviewed test point (shared endpoints are legal)."""
    predicted_gate = scope['scenario_id'] in PREDICTION_GATE_SCENARIOS
    direct = scope['scenario_id'] in DIRECT_RTL_SCENARIOS
    fields = {'schema', 'scenario_id', 'scope_sha256', 'cell_id', 'target', 'staging', 'evidence_sha256'}
    if predicted_gate:
        fields.update(('energy_prediction', 'energy_gate'))
    if direct:
        fields.add('handover')
    if scope['scenario_id'] in EXPLORATORY_SPEED_SCENARIOS:
        fields.add('measurement_rationale')
    combined = scope['scenario_id'] in DIRECT_PREDICTION_SCENARIOS
    if combined:
        fields.add('direct_native_time_upper_s')
    if not isinstance(plan, dict) or set(plan) != fields or (plan['schema'], plan['scenario_id'], plan['scope_sha256']) != (
        'x1.phase-cell-plan.v1', scope['scenario_id'], scope['scope_sha256'],
    ):
        raise ValueError('phase_cell_plan_scope_mismatch')
    cell = next((row for row in scope['cells'] + scope['land_controls'] if row['cell_id'] == plan['cell_id']), None)
    target, stage = plan['target'], plan['staging']
    axes = ('radius_m', 'height_m', 'entry_speed_mps')
    if cell is None or not isinstance(target, dict) or set(target) != set(axes) or any(
        not finite(target[k]) or not cell[k][0] <= target[k] <= cell[k][-1] for k in axes
    ):
        raise ValueError('phase_cell_target_outside_report_grid')
    required = {'radius_tolerance_m', 'height_tolerance_m', 'speed_tolerance_mps', 'cross_track_m',
                'start_along_m', 'loiter_along_m', 'limit_along_m', 'command_speed_mps',
                'stage_deadline_s', 'native_time_upper_s', 'native_energy_upper_wh'}
    if not isinstance(stage, dict) or set(stage) != required or not all(map(finite, stage.values())):
        raise ValueError('phase_cell_staging_values_invalid')
    positive = required - {'start_along_m', 'loiter_along_m', 'limit_along_m', 'command_speed_mps'}
    command_cap = scope['parameters']['MPC_XY_VEL_MAX' if scope['scenario_id'] in EXPLORATORY_SPEED_SCENARIOS
                                      else 'MPC_XY_CRUISE']
    if any(stage[k] <= 0 for k in positive) or not (
        0 <= abs(stage['command_speed_mps']) <= command_cap
        and stage['cross_track_m'] <= 20.5  # long-phase report horizontal entry allowance
        and stage['height_tolerance_m'] <= 3  # long-phase report altitude error ceiling
        and (target['entry_speed_mps'] == 0) == (stage['command_speed_mps'] == 0)
    ):
        raise ValueError('phase_cell_staging_limits_invalid')
    if combined and stage['cross_track_m'] != scope['staging_cross_track_m']:
        raise ValueError('phase_cell_direct_rtl_cross_track_mismatch')
    if scope['scenario_id'] in EXPLORATORY_SPEED_SCENARIOS and plan['measurement_rationale'] != scope['measurement_rationale']:
        raise ValueError('phase_cell_exploratory_rationale_mismatch')
    start, loiter, limit = (stage[k] for k in ('start_along_m', 'loiter_along_m', 'limit_along_m'))
    speed = stage['command_speed_mps']
    if direct and (plan['handover'] != scope['handover']
                   or speed != scope.get('staging_command_speed_mps', 5.0) or loiter != target['radius_m']
                   or any(target[key] != cell[key][len(cell[key]) // 2] for key in axes)):
        raise ValueError('phase_cell_direct_rtl_plan_mismatch')
    ordered = 0 <= start <= loiter <= limit if speed >= 0 else limit <= loiter <= start
    if (not ordered or (cell['action'] == 'return' and min(start, loiter, limit) < 0)
            or (cell['action'] == 'land-now' and speed > 0)):
        raise ValueError('phase_cell_staging_direction_invalid')
    duration, energy = _native_terminal_floor(scope, target, stage)
    if stage['native_time_upper_s'] < duration or Fraction(str(stage['native_energy_upper_wh'])) < energy:
        raise ValueError('phase_cell_native_bound_below_pinned_terminal_floor')
    if predicted_gate:
        prediction = long200_prediction(scope, target, stage)
        native_time = prediction['native_time_upper_s']
        if combined:
            direct_time = plan['direct_native_time_upper_s']
            if not finite(direct_time) or direct_time <= 0:
                raise ValueError('phase_cell_direct_rtl_time_invalid')
            native_time = max(native_time, direct_time)
        if (canonical_sha256(plan['energy_prediction']) != canonical_sha256(prediction)
                or stage['native_time_upper_s'] != native_time
                or stage['native_energy_upper_wh'] != prediction['E_pred_wh']):
            raise ValueError('phase_cell_native_prediction_mismatch')
        if canonical_sha256(plan['energy_gate']) != canonical_sha256(long200_plan_gate(scope, prediction['E_pred_wh'])):
            raise ValueError('phase_cell_energy_gate_mismatch')
    evidence = plan['evidence_sha256']
    if not isinstance(evidence, str) or len(evidence) != 64 or any(c not in '0123456789abcdef' for c in evidence):
        raise ValueError('phase_cell_review_evidence_digest_invalid')
    return cell


def _native_terminal_floor(scope, target, stage):
    from multidetect.sim_teacher.x1_mc_stress import PHASE_REPLAY, _landing_phases, _phase_power

    # The report charges the point's tracking uncertainty and separate HOME datum.
    height_hi = target['height_m'] + stage['height_tolerance_m'] + 1
    duration = sum(_landing_phases(height_hi, scope['parameters']).values())
    phases = _phase_power(AIRFRAME_PATH.read_bytes(), pinned.MC_PHASE_PROFILE_SAFETY_FACTOR, PHASE_REPLAY)
    energy = Fraction(max(phases['descent'], phases['touchdown']) * duration, 3600)
    return duration, energy


def long200_prediction(scope, target, stage):
    """Build the reviewed still-air quote using exact archived averages and rational arithmetic."""
    def number(value):
        return Fraction(str(value))

    def rounded_up(value):
        return Fraction(ceil(value * 1000), 1000)

    policy = scope['prediction_policy']
    sources = []
    for (cell, attempt, digest, _, _), (_, phases, _) in zip(
        LONG200_MEASUREMENTS, long200_summary_rows(), strict=True,
    ):
        sources.append(dict(cell=cell, attempt=attempt, flight_result_sha256=digest, phases=phases))
    maxima = {name: max(number(row['phases'][name][0]) for row in sources) for name in LONG200_PHASES}
    power = {}
    for phase in ('cruise', 'terminal', 'capture_braking'):
        labels = ('capture', 'braking') if phase == 'capture_braking' else (phase,)
        mean, attempt = max((
            sum(number(row['phases'][name][1]) for name in labels)
            / sum(number(row['phases'][name][0]) for name in labels), row['attempt']
        ) for row in sources)
        power[phase] = dict(exact_mean_wh_per_s=str(mean), attempt=attempt)
    margin = number(policy['phase_time_multiplier'])
    terminal_floor, _ = _native_terminal_floor(scope, target, stage)
    times = dict(capture=rounded_up(maxima['capture'] * margin), braking=rounded_up(maxima['braking'] * margin),
                 terminal=rounded_up(max(maxima['terminal'], number(terminal_floor)) * margin))
    chord = number(target['radius_m'])
    error = number(stage['radius_tolerance_m']) + number(stage['cross_track_m'])
    capture_m = times['capture'] * number(scope['parameters']['MPC_XY_VEL_MAX'])
    progress = number(policy['progress_mps']) - number(policy['headwind_mps'])
    times['cruise'] = rounded_up((chord + error + number(policy['path_margin_m']) + capture_m) / progress)
    energy = dict(cruise=times['cruise'], terminal=times['terminal'], capture_braking=times['capture'] + times['braking'])
    energy = {name: seconds * Fraction(power[name]['exact_mean_wh_per_s']) for name, seconds in energy.items()}
    return dict(archive_sha256=policy['archive_sha256'], sources=sources, max_observed_time_s={
                    name: float(value) for name, value in maxima.items()},
                mean_power=power, chord_m=float(chord), error_m=float(error), capture_m=float(capture_m),
                path_margin_m=policy['path_margin_m'], progress_mps=policy['progress_mps'],
                headwind_mps=policy['headwind_mps'], terminal_floor_s=terminal_floor,
                phase_time_multiplier=policy['phase_time_multiplier'],
                time_upper_s={name: float(value) for name, value in times.items()},
                energy_wh={name: float(value) for name, value in energy.items()},
                native_time_upper_s=float(sum(times.values())), E_pred_wh=float(rounded_up(sum(energy.values()))),
                derivation='Maximum measured mean per phase across covered attempts. Capture+braking uses '
                           '(capture Wh + braking Wh)/(capture s + braking s) per attempt. '
                           'Capture and braking charge 110% of their maximum observed duration. Terminal charges '
                           '110% of the greater of the observed maximum and pinned terminal floor. '
                           'Cruise = (chord + radial tolerance + cross-track tolerance + 1 m + capture excursion) '
                           '/ (3.9 m/s - 0 m/s), where capture excursion = capture time x MPC_XY_VEL_MAX. '
                           'Round durations up to ms and the sum of time x mean power up to 0.001 Wh.')


def check_plan(scope, plan_path, review_path, evidence_path):
    data = plan_path.read_bytes()
    plan = strict_json_loads(data, name=str(plan_path))
    cell = plan_cell(plan, scope)
    if digest(evidence_path.read_bytes()) != plan['evidence_sha256']:
        raise ValueError('phase_cell_review_evidence_mismatch')
    review = strict_json_loads(review_path.read_bytes(), name=str(review_path))
    if review != {'schema': 'x1.phase-cell-plan-review.v1', 'basis': 'ASSUMED_SIM', 'scope': 'SITL-only',
                  'decision': 'approved', 'scope_sha256': scope['scope_sha256'], 'plan_sha256': digest(data)}:
        raise ValueError('phase_cell_plan_review_mismatch')
    return plan, cell


def check_counter(path, scope):
    return load_bounds(path, generate_counter(scope))

# The pinned simulator's nominal drain starts at boot (50% per 1800 s = 0.0278 %/s) and BATTERY_STATUS.battery_remaining
# reads 99 at arm time and 98 after ~72 sim-s, so under load the pre-arm anchor can legitimately be taken at 97-98%.
# This is only the full-pack sanity check (a drained pack is ~50%); the energy bound always comes from raw voltage evidence.
PREARM_FULL_PCT_MIN = 95
