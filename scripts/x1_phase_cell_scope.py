"""Exact, measurement-only scope for the Iowa long-phase collection."""

from fractions import Fraction
from hashlib import sha256
from itertools import product
from math import isfinite
from pathlib import Path

from multidetect.autonomy.x1_visible_calibration import PX4_PIN
from multidetect.autonomy.serialization import canonical_sha256, strict_json_loads
from multidetect.sim_teacher.x1_sitl_electrical_counter import load_bounds, manifest, manifest_bytes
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
EMPTY_SCHEDULE = b'{\n  "schema": "x1.contingency.faults.v1",\n  "faults": []\n}\n'
SCOPE_PATHS = {SCENARIO: SCOPE_PATH, FULL_SCENARIO: FULL_SCOPE_PATH}
COUNTER_PATHS = {SCENARIO: COUNTER_PATH, FULL_SCENARIO: FULL_COUNTER_PATH}
PROFILES = {SCENARIO: PROFILE, FULL_SCENARIO: FULL_PROFILE}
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


def cells():
    radii = ((30, 65, 100), (100, 150, 200), (200, 225, 250))
    heights = ((83, 84, 85), (85, 85.5, 86))
    speeds = ((0, 1, 2), (2, 3.5, 5), (5, 5.05, 5.10))
    return [dict(cell_id=f'rtl-r{r+1}-h{h+1}-v{v+1}', action='return',
                 radius_m=list(radii[r]), height_m=list(heights[h]), entry_speed_mps=list(speeds[v]))
            for r, h, v in product(range(len(radii)), range(len(heights)), range(len(speeds)))]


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
    if scenario_id == FULL_SCENARIO:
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
    return {**doc, 'scope_sha256': canonical_sha256(doc)}


def generate_counter(scope):
    doc = manifest(template_sha256=digest(manifest_bytes(scope)), scope_sha256=scope['scope_sha256'],
                   schedule_sha256=scope['inherited_physical_inputs']['schedule_sha256'],
                   image_id=scope['image_id'], profile_id=scope['profile_id'])
    if scope['scenario_id'] == FULL_SCENARIO:
        doc['model']['soc_policy'] = 'verified_same_generation_nominal_simulator_voltage'
    return doc


def schedule_path(scope):
    return FULL_SCHEDULE_PATH if scope['scenario_id'] == FULL_SCENARIO else ROOT / LEGACY.schedule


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


def battery_sufficiency_required_wh(scope, budget):
    if scope.get('scenario_id') != FULL_SCENARIO:
        return None
    gate = scope.get('measurement_energy_gate')
    if not gate or budget.get('reserve_energy_wh') != gate['reserve_energy_wh']:
        return None
    return (Fraction(scope['initial_battery']['nominal_floor_pct'], 100) * Fraction(str(gate['pack_wh']))
            + Fraction(str(gate['reserve_energy_wh'])))


def plan_cell(plan, scope):
    """Resolve a stable cell and exact reviewed test point (shared endpoints are legal)."""
    if not isinstance(plan, dict) or set(plan) != {
        'schema', 'scenario_id', 'scope_sha256', 'cell_id', 'target', 'staging', 'evidence_sha256',
    } or (plan['schema'], plan['scenario_id'], plan['scope_sha256']) != (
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
    if any(stage[k] <= 0 for k in positive) or not (
        0 <= abs(stage['command_speed_mps']) <= scope['parameters']['MPC_XY_CRUISE']
        and stage['cross_track_m'] <= 20.5  # long-phase report horizontal entry allowance
        and stage['height_tolerance_m'] <= 3  # long-phase report altitude error ceiling
        and (target['entry_speed_mps'] == 0) == (stage['command_speed_mps'] == 0)
    ):
        raise ValueError('phase_cell_staging_limits_invalid')
    start, loiter, limit = (stage[k] for k in ('start_along_m', 'loiter_along_m', 'limit_along_m'))
    speed = stage['command_speed_mps']
    ordered = 0 <= start <= loiter <= limit if speed >= 0 else limit <= loiter <= start
    if (not ordered or (cell['action'] == 'return' and min(start, loiter, limit) < 0)
            or (cell['action'] == 'land-now' and speed > 0)):
        raise ValueError('phase_cell_staging_direction_invalid')
    duration, energy = _native_terminal_floor(scope, target, stage)
    if stage['native_time_upper_s'] < duration or Fraction(str(stage['native_energy_upper_wh'])) < energy:
        raise ValueError('phase_cell_native_bound_below_pinned_terminal_floor')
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
