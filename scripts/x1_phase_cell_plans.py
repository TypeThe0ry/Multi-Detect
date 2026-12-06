#!/usr/bin/env python3
"""Build unsigned Iowa phase-cell plans and replay the collector's offline gates."""

import argparse
from bisect import bisect_left
from fractions import Fraction
from hashlib import file_digest
import json
import os
from math import ceil, floor, hypot, isfinite
from pathlib import Path
from tempfile import TemporaryDirectory

from multidetect.autonomy.mission_package import load_mission_package
from multidetect.autonomy.x1_visible_calibration import MAX_AGE_US, _CAPACITY, _wh_wire
from multidetect.sim_teacher import x1_mc_stress as stress
from scripts import run_x1_autonomy_demo as demo
from scripts import x1_phase_cell_scope as pins
from scripts.collect_sim_teacher_episodes import _scenario_channels
from scripts.realworld import long_range_flight as long_range, x1_site_evidence
from scripts.x1_long57_transit_audit import PEER, read_attempt
from scripts.x1_phase_cell_collect import check_static_geometry
from scripts.x1_phase_cell_scenario import (
    ACK_TIMEOUT_S, AUTO_LOITER, CONFIRM_TIMEOUT_S, PRESTREAM_S, STREAM_PERIOD_S,
    StageFrame, reserve_rejection, stage_rejection,
)

AXES = ('radius_m', 'height_m', 'entry_speed_mps')
FOLLOWUP = 'needs_measurement_followup'
MODEL = 'longphase-model-REPORT.md §§ Proposed model and scope and Coverage matrix and measurements'
MC = 'src/multidetect/sim_teacher/x1_mc_stress.py'
TEMPLATE = 'pinned long57-template.json'
STAGING = 'scripts/x1_phase_cell_scenario.py'
TRACKING = 'evidence.json tracking witnesses (same-peer, same-boot controller setpoints)'


def receipt(path, expected=None):
    with path.open('rb') as stream:
        digest = file_digest(stream, 'sha256').hexdigest()
        size = stream.tell()
    if expected is not None and digest != expected:
        raise ValueError(f'pinned input digest mismatch: {path}')
    return dict(path=str(path.resolve()), sha256=digest, bytes=size)


def document(path):
    return pins.strict_json_loads(path.read_bytes(), name=str(path))


def outward(value, scale=100):
    return ceil(value * scale) / scale


def project(north, east, direction):
    a, b = direction
    return north * a + east * b, -north * b + east * a


def tracking(replay, terrain, direction, cruise):
    """Use the outbound window from scenario clock start to the linked fault ticket."""
    path = Path(replay['mavlink'])
    timing, ticket = replay['timing'], replay['ticket']
    kinds = ('GLOBAL_POSITION_INT', 'LOCAL_POSITION_NED', 'POSITION_TARGET_LOCAL_NED')
    samples = {kind: {} for kind in kinds}
    home = None
    with path.open('rb') as stream:
        for line, raw in enumerate(stream, 1):
            if line > timing['ticket_line']:
                break
            if line < timing['clock_line'] and b'HOME_POSITION' not in raw:
                continue
            row = json.loads(raw)
            if (row.get('_source_system'), row.get('_source_component')) != PEER:
                continue
            kind = row['message_type']
            if kind == 'HOME_POSITION':
                home = dict(line=line, latitude_deg=row['latitude'] / 1e7,
                            longitude_deg=row['longitude'] / 1e7, amsl_m=row['altitude'] / 1000)
            elif kind in kinds and line >= timing['clock_line']:
                samples[kind][row['time_boot_ms']] = (line, row)

    maxima = {}
    speed_rows = []
    count = 0
    steady_count = 0

    def observe(name, value, lines):
        if name not in maxima or value > maxima[name]['value']:
            maxima[name] = dict(value=value, log_lines=lines)

    global_ticks = sorted(samples[kinds[0]])
    target_ticks = sorted(samples[kinds[2]])

    def nearest_boot(ticks, boot):
        i = bisect_left(ticks, boot)
        candidates = ticks[max(0, i - 1):i + 1]
        return min(candidates, key=lambda tick: abs(tick - boot))

    if not global_ticks or not target_ticks:
        raise ValueError(f'outbound archive is missing position or setpoints: {path}')
    for boot, (ln, local) in sorted(samples[kinds[1]].items()):
        global_tick = nearest_boot(global_ticks, boot)
        target_tick = nearest_boot(target_ticks, boot)
        skew_ms = max(abs(global_tick - boot), abs(target_tick - boot))
        if skew_ms > STREAM_PERIOD_S * 1000:
            continue
        gn, global_row = samples[kinds[0]][global_tick]
        sn, setpoint = samples[kinds[2]][target_tick]
        if (setpoint['coordinate_frame'] != 1 or setpoint['type_mask'] & 63
                or not all(isfinite(row[k]) for row in (local, setpoint)
                           for k in ('x', 'y', 'z', 'vx', 'vy', 'vz'))):
            continue
        age_us = max(abs(global_tick - boot) * 1000,
                     abs(global_row['receive_monotonic_ns'] - local['receive_monotonic_ns']) / 1000)
        if age_us > MAX_AGE_US:
            continue
        count += 1
        along, cross = project(*terrain.local_from_wgs84(global_row['lat'] / 1e7,
                                                         global_row['lon'] / 1e7), direction)
        speed = hypot(*(local[f'v{k}'] for k in 'xyz'))
        speed_upper = speed + 2 * age_us / 1e6
        horizontal_setpoint = hypot(setpoint['vx'], setpoint['vy'])
        lines = [gn, ln, sn]
        observe('cross_track_m', abs(cross), lines)
        observe('radial_tracking_m', abs(hypot(local['x'], local['y']) -
                                         hypot(setpoint['x'], setpoint['y'])), lines)
        observe('vertical_tracking_m', abs(local['z'] - setpoint['z']), lines)
        speed_rows.append((along, speed, boot, ln))
        if horizontal_setpoint >= cruise:
            steady_count += 1
            observe('cruise_speed_error_mps', abs(speed_upper - cruise), lines)
        if horizontal_setpoint <= stress.LAND_ENTRY_SPEED_MPS and abs(along) <= stress.HOME_DATUM_ERROR_M:
            observe('near_home_speed_error_mps', abs(speed_upper - horizontal_setpoint), lines)
    if home is None or steady_count == 0 or len(maxima) != 5:
        raise ValueError(f'outbound controller tracking join incomplete: {path} ({count=}, {steady_count=}, {maxima=})')
    return dict(ticket=ticket, timing=timing, home=home, maxima=maxima, pairs=count,
                cruise_pairs=steady_count, mavlink=receipt(path, replay['mavlink_sha256'])), speed_rows


def make_plan(scope, cell, tracking_max, speed_rows, phase, boot_origin_s, fault_seen_s):
    target = {axis: cell[axis][len(cell[axis]) // 2] for axis in AXES}
    is_return = cell['action'] == 'return'
    native = scope['parameters']
    speed = min(target['entry_speed_mps'], native['MPC_XY_CRUISE'])
    speed_tol = outward(max(tracking_max['cruise_speed_error_mps'],
                             tracking_max['near_home_speed_error_mps']))
    radius_tol = outward(tracking_max['radial_tracking_m'] +
                         native['MPC_XY_VEL_MAX'] * STREAM_PERIOD_S)
    height_tol = outward(tracking_max['vertical_tracking_m'])
    cross_tol = outward(tracking_max['cross_track_m'])
    loiter = target['radius_m']
    runup = seconds = 0
    witnesses = []
    if speed:
        # Use the first measured attainment of command-speed magnitude in each outbound replay.
        for source in speed_rows:
            along, raw_speed, boot, line = next(row for row in source if row[1] >= speed)
            first_along, _, first_boot, _ = source[0]
            witnesses.append(dict(distance_m=max(0, along - first_along), time_s=(boot - first_boot) / 1000,
                                  raw_speed_mps=raw_speed, velocity_line=line))
        runup = outward(max(row['distance_m'] for row in witnesses) + radius_tol)
        seconds = max(row['time_s'] for row in witnesses)
    start = max(0, loiter - runup) if is_return else runup
    # Cover ACK+mode timeout plus one stream interval at the pinned controller speed limit.
    runout = outward(native['MPC_XY_VEL_MAX'] * (ACK_TIMEOUT_S + CONFIRM_TIMEOUT_S + STREAM_PERIOD_S))
    if not speed:
        limit = loiter
    elif is_return:
        limit = loiter + runout
    else:
        # Clip the inward approach to the same-datum pad. If LOITER runs long the
        # collector's route gate aborts. Include the full xy acceptance box.
        pad_room = scope['pad']['radius_m'] - stress.HOME_DATUM_ERROR_M - phase['pad_padding_m']
        pad_limit = (pad_room**2 - cross_tol**2)**.5 - radius_tol
        limit = -min(runout, floor(pad_limit * 100) / 100)
    height_hi = target['height_m'] + max(height_tol, phase['height_error_m']) + stress.HOME_DATUM_ERROR_M
    terminal = sum(stress._landing_phases(height_hi, native).values())
    # The old surveyed native legs provide the conservative time quote when no
    # positive progress floor or ULog phase brackets are available for this cell.
    # Use the highest relevant phase floor over each unsplit leg.
    terminal_s = max(terminal + (stress.CAPTURE_S if speed and not is_return else 0), phase['terminal_s'])
    transit_s = phase['transit_s'] if is_return else 0
    terminal_w = max(phase['power_w'][key] for key in ('descent', 'touchdown', 'hover'))
    transit_w = max(phase['power_w'][key] for key in ('hover', 'climb', 'cruise'))
    native_energy = ceil(Fraction((terminal_s * terminal_w + transit_s * transit_w) * 1000, 3600)) / 1000
    positioning_s = (max(0, start - phase['witness_radius_m']) / stress.LEGACY_PROGRESS_MPS)
    # Use boot duration as a planning quote for a longer wall-clock deadline.
    # The collector still has to verify the runtime relationship to the boot clock.
    deadline = ceil(fault_seen_s + positioning_s + seconds + PRESTREAM_S +
                    2 * (ACK_TIMEOUT_S + CONFIRM_TIMEOUT_S))
    stage = dict(radius_tolerance_m=radius_tol, height_tolerance_m=height_tol, speed_tolerance_mps=speed_tol,
                 cross_track_m=cross_tol, start_along_m=start, loiter_along_m=loiter, limit_along_m=limit,
                 command_speed_mps=speed if is_return else -speed if speed else 0, stage_deadline_s=deadline,
                 native_time_upper_s=terminal_s + transit_s, native_energy_upper_wh=native_energy)
    plan = dict(schema='x1.phase-cell-plan.v1', scenario_id=scope['scenario_id'],
                scope_sha256=scope['scope_sha256'], cell_id=cell['cell_id'], target=target, staging=stage)
    details = dict(pinned_terminal_time_s=terminal, terminal_height_upper_m=height_hi, terminal_time_s=terminal_s,
                   terminal_power_w=terminal_w, return_time_s=transit_s, return_power_w=transit_w if is_return else 0,
                   mode_window_runout_m=runout if speed else 0, runup_m=runup, runup_witnesses=witnesses,
                   fault_earliest_boot_s=(scope['initial_battery']['staging_not_before_ms'] if 'initial_battery' in scope
                                          else scope['inherited_physical_inputs']['at_ms']) / 1000,
                   stage_deadline_boot_quote_s=boot_origin_s + deadline)
    return plan, details


def static_checks(scope, cell, plan, details, site, survey, package, profile, template):
    checks = {}

    def check(name, operation, *args, **kwargs):
        try:
            value = operation(*args, **kwargs)
        except ValueError as exc:
            checks[name] = dict(status='rejected', reason=str(exc))
            return None
        checks[name] = dict(status='passed', value=value)
        return value

    def verdict(name, reason):
        checks[name] = dict(status='rejected', reason=reason) if reason else dict(status='passed')

    home = scope['inherited_physical_inputs']['home_ne_amsl_m']
    check('home_pad_dem_obstacles', demo.verify_retask_home_survey, site.terrain, home[:2], template, survey)
    verdict('home_datum', None if site.terrain.sample_local(*home[:2]).elevation_m == home[2]
            else 'phase_cell_survey_home_mismatch')
    check_static_geometry(scope, plan, site, survey, package, profile, template, check=check)
    stage, target = plan['staging'], plan['target']
    pad = scope['pad']['radius_m']
    full_pack = scope['scenario_id'] == pins.FULL_SCENARIO
    pct = 100 if full_pack else scope['fault_floor_pct']
    frame = StageFrame(target['radius_m'], target['height_m'], stage['loiter_along_m'], 0,
                       stage['command_speed_mps'], target['entry_speed_mps'], AUTO_LOITER, True, True, True, pct)
    stage_check = 'nominal_stage_full_pack' if full_pack else 'nominal_stage_at_pinned_floor'
    verdict(stage_check, stage_rejection(frame, stage, cell, target, floor=scope.get('fault_floor_pct'), pad_radius=pad))
    budget = package.document['budget']
    voltage_ceiling_wh = _wh_wire(Fraction(pct, 100) * _CAPACITY, _CAPACITY)[0]
    # The full-package screen quotes the initial budget at zero spend. The
    # existing voltage model has a separate, lower ceiling at the wire.
    modeled_wh = budget['energy_wh'] if full_pack else voltage_ceiling_wh
    # Counter consumption is nonnegative. A rejection at zero is conclusive at
    # the modeled stock floor; a pass still requires a live counter and voltage.
    reason = reserve_rejection(elapsed_s=details['fault_earliest_boot_s'], battery_lower_wh=modeled_wh, counter_used_wh=0,
                               stage=stage, budget=budget)
    verdict('reserve_at_full_package_zero_counter_earliest_boot' if full_pack
            else 'reserve_at_57_pct_zero_counter_earliest_boot', reason)
    quote_reason = reserve_rejection(elapsed_s=details['stage_deadline_boot_quote_s'],
                                     battery_lower_wh=modeled_wh, counter_used_wh=0, stage=stage, budget=budget)
    available = Fraction(str(min(budget['energy_wh'], modeled_wh)))
    max_counter = available - Fraction(str(budget['reserve_energy_wh'])) - Fraction(str(stage['native_energy_upper_wh']))
    result = dict(cell_id=cell['cell_id'], status='statically_infeasible' if any(
        row['status'] == 'rejected' for row in checks.values()) else 'no_static_veto', checks=checks,
        max_counter_used_wh=floor(max_counter * 1000) / 1000,
        reserve_energy_wh=budget['reserve_energy_wh'], reserve_time_s=budget['reserve_time_s'],
        mission_time_s=budget['time_s'], deadline_boot_quote_rejection=quote_reason,
        same_datum_pad_check='runtime same-frame truth and position residual required' if cell['action'] == 'land-now' else None,
        measurement_status=FOLLOWUP)
    if full_pack:
        voltage_headroom = (Fraction(str(voltage_ceiling_wh)) - Fraction(str(budget['reserve_energy_wh']))
                            - Fraction(str(stage['native_energy_upper_wh'])))
        result.update(initial_package_wh=modeled_wh, package_headroom_wh=float(max_counter),
                      voltage_lower_bound_ceiling_wh=voltage_ceiling_wh,
                      voltage_ceiling_headroom_wh=float(voltage_headroom),
                      voltage_ceiling_rejection=reserve_rejection(elapsed_s=details['fault_earliest_boot_s'],
                          battery_lower_wh=voltage_ceiling_wh, counter_used_wh=0, stage=stage, budget=budget))
    else:
        result['stock_floor_lower_wh'] = modeled_wh
    if cell['action'] == 'land-now':
        result['pad_truth_radius_plus_residual_must_be_below_m'] = (
            pad - stress.HOME_DATUM_ERROR_M - template['native']['return']['3']['value']['legs'][1]['padding_ne_m'])
    if details['mode_window_runout_m'] and cell['action'] == 'land-now':
        result['moving_land_runout'] = dict(mode_window_m=details['mode_window_runout_m'],
                                            plan_limit_m=abs(stage['limit_along_m']),
                                            consequence='route_fence if the transition exceeds the clipped pad runout')
    return result


PROVENANCE = {
    **{f'target.{axis}': 'scope cells/land_controls, middle element (sole element for LAND)' for axis in AXES},
    'staging.radius_tolerance_m': f'{TRACKING}, maximum absolute radial setpoint error plus MPC_XY_VEL_MAX × stream period, rounded up to cm',
    'staging.height_tolerance_m': f'{TRACKING}, maximum absolute local Z setpoint error, rounded up to cm',
    'staging.speed_tolerance_mps': f'{TRACKING}, maximum of cruise and near-HOME age-inflated speed residuals, rounded up to cm/s',
    'staging.cross_track_m': f'{TRACKING}, maximum absolute projected global cross-track error, rounded up to cm',
    'staging.start_along_m': f'{TRACKING}, first raw speed attainment at the commanded magnitude, then maximum observed runup plus radial tolerance. Subtract for RTL or approach HOME from positive along-track for LAND',
    'staging.loiter_along_m': f'{MODEL}, nominal radius on the surveyed centerline; no measured LOITER lead correction',
    'staging.limit_along_m': f'{STAGING}, pinned MPC_XY_VEL_MAX × (ACK timeout + mode timeout + stream period); moving LAND clipped using pad radius, datum allowance and terminal padding',
    'staging.command_speed_mps': f'scope MPC_XY_CRUISE clips target before age inflation; positive outbound RTL, negative inward LAND; {MC} legacy 5 m/s RTL and 2 m/s LAND guards',
    'staging.stage_deadline_s': f'{TRACKING}, max archived fault observation time plus runup time and any distance beyond the archived radius at {MC} legacy progress rate (quote only), plus prestream and two ACK/mode windows',
    'staging.native_time_upper_s': f'{MODEL}, {TEMPLATE} native 130 s return and 85 s terminal quote, max with {MC} inflated landing calculation plus pinned moving-LAND capture allowance',
    'staging.native_energy_upper_wh': f'{MODEL}, sum of conservative quoted leg times × max applicable pinned phase wattage floors / 3600, rounded up to 0.001 Wh',
}


def review_request(scope, rows, sources, evidence_sha):
    full_pack = scope['scenario_id'] == pins.FULL_SCENARIO
    lines = ['# SITL phase-cell review request', '',
             'Independent compute-line review requested. Hold cells with a static veto. All plans carry '
             '`needs_measurement_followup` for attainment, timing, and phase power.', '',
             f'- Scope SHA-256 `{scope["scope_sha256"]}`', f'- Evidence SHA-256 `{evidence_sha}`', '',
             '| Plan | SHA-256 | Offline result | Rejection reasons |'
             + (' Package headroom (Wh) | Voltage ceiling headroom (Wh) |' if full_pack else ''),
             '|---|---|---|---|' + ('---:|---:|' if full_pack else '')]
    for plan, _, safety, digest in rows:
        reasons = [row['reason'] for row in safety['checks'].values() if row['status'] == 'rejected']
        row = f'| `{plan["cell_id"]}` | `{digest}` | {safety["status"]} | {"; ".join(reasons)} |'
        if full_pack:
            row += f' {safety["package_headroom_wh"]:.3f} | {safety["voltage_ceiling_headroom_wh"]:.3f} |'
        lines.append(row)
    battery_basis = ('The full-pack reserve screen uses the pinned 97.68 Wh package budget and zero counter '
                     'consumption. The voltage producer’s 95.0 Wh maximum wire lower bound is shown separately. '
                     'Stage depletion and counter consumption reduce the runtime headroom. The RTL cells are '
                     'blocked at runtime under this voltage model and quote.' if full_pack else
                     'The reserve screen uses the modeled stock battery floor and zero counter consumption.')
    lines.extend(['', battery_basis, 'Actual dispatch requires the live PX4 boot clock, same-frame voltage '
                  'and process-bound consumption counter.', '', '## Sources', '', '| Source | Path | SHA-256 |', '|---|---|---|'])
    for name, source in sorted(sources.items()):
        lines.append(f'| {name} | `{source["path"]}` | `{source["sha256"]}` |')
    lines.extend(['', '## Numeric provenance', '', '| Field | Derivation |', '|---|---|'])
    lines.extend(f'| `{name}` | {source} |' for name, source in PROVENANCE.items())
    if full_pack:
        lines.extend(['| `initial_package_wh` | Pinned mission package `budget.energy_wh`, zero consumption |',
                      '| `package_headroom_wh` | Collector formula at the package ceiling and zero counter use |',
                      '| `voltage_lower_bound_ceiling_wh` | 95.04 Wh voltage producer capacity rounded down to wire precision |',
                      '| `voltage_ceiling_headroom_wh` | Collector formula at the maximum voltage-derived lower bound and zero counter use |'])
    field_names = list(PROVENANCE)
    lines.extend(['', '| Cell | ' + ' | '.join(f'`{name.split(".")[1]}`' for name in field_names) + ' |',
                  '|---|' + '---|' * len(field_names)])
    for plan, _, _, _ in rows:
        values = [str(plan[group][field]) for group, field in (name.split('.') for name in field_names)]
        lines.append(f'| `{plan["cell_id"]}` | ' + ' | '.join(values) + ' |')
    lines.extend(['', '## Exact review JSON template', '',
                  'Replace `PLAN_SHA256` with the selected row’s SHA-256 after independent approval.', '', '```json',
                  pins.manifest_bytes(dict(schema='x1.phase-cell-plan-review.v1', basis='ASSUMED_SIM', scope='SITL-only',
                                           decision='approved', scope_sha256=scope['scope_sha256'],
                                           plan_sha256='PLAN_SHA256')).decode().rstrip(), '```', ''])
    return '\n'.join(lines)


def generate(args):
    scenario_id = getattr(args, 'scenario_id', pins.SCENARIO)
    scope = pins.checked_scope(scenario_id=scenario_id)
    full_pack = scenario_id == pins.FULL_SCENARIO
    physical = scope['inherited_physical_inputs']
    scenario = pins.ROOT / ('configs/scenarios/realworld/delta_tailsitter_gimbal_cam/'
                            f'{scope["world"]}.scenario.json')
    runtime, truth = _scenario_channels(scenario)
    site = demo.load_site(scope['world'].split('__', 1)[0], scenario)
    site_bounds = args.survey or args.witness_attempt / 'iowa.site-bounds.json'
    survey_receipt = x1_site_evidence._provenance_path(site_bounds)
    provenance = document(survey_receipt)
    survey = x1_site_evidence.verify_site_bounds(site_bounds, world_path=site.world_sdf,
        world_sha256=site.world_sha256, dem_sha256=site.terrain.source_sha256,
        models_root=args.models_root or provenance['models_root'], rtf_model_root=args.rtf_model_root)
    sources = {name: receipt(path, expected) for name, path, expected in (
        ('scope', pins.SCOPE_PATHS[scenario_id], None), ('counter manifest', pins.COUNTER_PATHS[scenario_id], pins.digest(pins.manifest_bytes(pins.generate_counter(scope)))), ('phase report', args.model_report, scope['source_report_sha256']),
        ('scenario', scenario, physical['scenario_sha256']), ('runtime', runtime, physical['runtime_sha256']),
        ('truth channel', truth, physical['truth_sha256']),
        ('site profile', long_range.sidecar_path(scenario), physical['site_profile_sha256']),
        ('world', site.world_sdf, scope['world_sha256']), ('DEM', site.dem_path, scope['dem_sha256']),
        ('package', pins.ROOT / pins.LEGACY.package, physical['package_sha256']),
        ('schedule', pins.schedule_path(scope), physical['schedule_sha256']),
        ('long57-template', pins.ROOT / pins.LEGACY.template, physical['long57_template_sha256']),
        ('airframe', pins.AIRFRAME_PATH, scope['airframe_profile_sha256']),
        ('survey', site_bounds, provenance['bounds_sha256']), ('survey receipt', survey_receipt, None),
        ('transit audit', args.transit, None), ('certified witness flight', args.witness_attempt / 'flight/result.json', None),
    )}
    for filename in (*pins.SOURCE_FILES, MC, 'scripts/x1_long57_transit_audit.py',
                     'scripts/x1_closed_loop_mc.py', 'src/multidetect/autonomy/x1_visible_calibration.py'):
        sources[filename] = receipt(pins.ROOT / filename)
    sources['plan generator'] = receipt(Path(__file__))
    for filename in ('suite.log', 'truth.jsonl', 'esc.jsonl'):
        path = args.transit.with_name(filename)
        if path.is_file():
            sources[f'transit collection {filename}'] = receipt(path)
    template = document(Path(sources['long57-template']['path']))
    package_doc = document(Path(sources['package']['path']))
    package_doc['task_text'] = 'Measure the reviewed Iowa SITL phase cell.'
    package = load_mission_package(package_doc, mode='sim')
    profile = demo.load_airframe_profile(pins.AIRFRAME_PATH)
    yard = package_doc['places']['poi:yard']
    direction = [part / hypot(*yard) for part in yard]
    old = read_attempt(args.witness_attempt)
    replay_meta, = document(args.transit)
    transit_attempt = args.transit_attempt or Path(replay_meta['attempt'])
    new = read_attempt(transit_attempt)
    if any(new[key] != replay_meta[key] for key in ('mavlink_sha256', 'ticket', 'timing')):
        raise ValueError('transit audit differs from replay of linked flight bytes')
    sources['transit witness flight'] = receipt(transit_attempt / 'flight/result.json')
    stats, speeds = [], []
    for label, replay in (('certified RTL witness', old), ('transit witness', new)):
        stat, speed_rows = tracking(replay, site.terrain, direction, scope['parameters']['MPC_XY_CRUISE'])
        sources[label + ' MAVLink'] = stat['mavlink']
        stats.append(stat)
        speeds.append(speed_rows)
    tracking_max = {key: max(stat['maxima'][key]['value'] for stat in stats) for key in stats[0]['maxima']}
    handoff = document(args.witness_attempt / 'flight/result.json')['flight']['native_handoff']
    contact = handoff['touchdown_certification']
    if handoff['action'] != 'return' or contact['state'] != 'certified':
        raise ValueError('long57 witness must contain certified RTL contact')
    transit_leg, terminal_leg = template['native']['return']['3']['value']['legs']
    phase = dict(transit_s=transit_leg['duration_s'], terminal_s=terminal_leg['duration_s'],
                 pad_padding_m=terminal_leg['padding_ne_m'], height_error_m=3,
                 power_w=stress._phase_power(pins.AIRFRAME_PATH.read_bytes(),
                     pins.pinned.MC_PHASE_PROFILE_SAFETY_FACTOR, stress.PHASE_REPLAY),
                 witness_radius_m=min(row['ticket']['radius_m'] for row in stats))
    boot_origin = max(row['timing']['origin_boot_ms'] for row in stats) / 1000
    fault_seen = max(row['timing']['observed_ms'] for row in stats) / 1000
    evidence = dict(schema='x1.phase-cell-plan-evidence.v1', basis=scope['basis'], scope=scope['scope'],
        scope_sha256=scope['scope_sha256'], sources=sources, provenance=PROVENANCE,
        tracking=dict(statistic='maximum absolute residual across finite NED telemetry/setpoints joined to nearest boot tick (within one stream period); '
                      'cruise subset setpoint XY speed >= MPC_XY_CRUISE; HOME subset within 1 m '
                      'along and setpoint XY speed <= LAND_ENTRY_SPEED_MPS; age = max absolute position/velocity boot and host skew',
                      maxima=tracking_max, witnesses=stats),
        geometry=dict(home_ne_amsl_m=physical['home_ne_amsl_m'], home_wgs84=site.source['mission_compile_runtime']['home_position'],
                      pad=scope['pad'], certified_contact=contact['conversion_constants'],
                      yard_ne_m=yard, route_unit_ne=direction, geofence=site.source['mission_compile_runtime']['safety_policy']),
        model=dict(**phase, boot_origin_quote_s=boot_origin, fault_seen_quote_s=fault_seen,
                   stage_clock=dict(prestream_s=PRESTREAM_S, stream_period_s=STREAM_PERIOD_S,
                                    ack_timeout_s=ACK_TIMEOUT_S, confirm_timeout_s=CONFIRM_TIMEOUT_S),
                   legacy_entry_speed_mps=stress.ENTRY_SPEED_MPS, land_entry_speed_mps=stress.LAND_ENTRY_SPEED_MPS,
                   home_datum_error_m=stress.HOME_DATUM_ERROR_M, entry_agl_max_m=stress.MAX_ENTRY_AGL_M,
                   **({'initial_battery': scope['initial_battery']} if full_pack else {'fault_floor_pct': scope['fault_floor_pct']}),
                   capacity_wh=float(_CAPACITY),
                   budget=package_doc['budget']),
        measurement_status=FOLLOWUP,
        unresolved=['OFFBOARD-to-LOITER attainment, speed retention and runout at the proposed points',
                    ('nominal same-frame voltage and nonnegative process-bound ESC consumption' if full_pack else
                     '57% same-frame voltage and nonnegative process-bound ESC consumption'),
                    'native phase boundaries, progress, braking, no-climb branch, descent and settle power',
                    'the archived 59% transit supplies tracking evidence and has no reviewed phase power bound'])
    candidate_rows = []
    for cell in scope['cells'] + scope['land_controls']:
        plan, details = make_plan(scope, cell, tracking_max, speeds, phase, boot_origin, fault_seen)
        safety = static_checks(scope, cell, plan, details, site, survey, package, profile, template)
        candidate_rows.append((plan, details, safety))
    evidence['derivations'] = {plan['cell_id']: details for plan, details, _ in candidate_rows}
    evidence_bytes = pins.manifest_bytes(evidence)
    evidence_sha = pins.digest(evidence_bytes)
    rows = []
    files = {'evidence.json': evidence_bytes}
    for plan, details, safety in candidate_rows:
        plan['evidence_sha256'] = evidence_sha
        data = pins.manifest_bytes(plan)
        pins.plan_cell(plan, scope)
        digest = pins.digest(data)
        files[f'plans/{plan["cell_id"]}.json'] = data
        rows.append((plan, details, safety, digest))
    files['safety.json'] = pins.manifest_bytes([dict(safety, plan_sha256=digest) for _, _, safety, digest in rows])
    files['REVIEW_REQUEST.md'] = review_request(scope, rows, sources, evidence_sha).encode()
    files['SHA256SUMS'] = ''.join(f'{pins.digest(data)}  {name}\n' for name, data in sorted(files.items())).encode()
    return files


def main(argv=None):

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--scenario-id', choices=pins.SCOPE_PATHS, default=pins.SCENARIO)
    parser.add_argument('--model-report', required=True, type=Path)
    parser.add_argument('--witness-attempt', required=True, type=Path)
    parser.add_argument('--transit', required=True, type=Path, help='archived long57 transit audit JSON')
    parser.add_argument('--transit-attempt', type=Path, help='relocate the exact archived transit attempt')
    parser.add_argument('--survey', type=Path, help='defaults to the certified witness site bounds')
    parser.add_argument('--models-root', default=os.environ.get(x1_site_evidence.MODELS_ENV, ''))
    parser.add_argument('--rtf-model-root', default=os.environ.get('MULTIDETECT_RTF_MODEL_ROOT', ''))
    parser.add_argument('--output', required=True, type=Path, help='fresh directory in an existing parent')
    args = parser.parse_args(argv)
    try:
        if args.output.exists():
            raise ValueError(f'output already exists: {args.output}')
        files = generate(args)
        with TemporaryDirectory(prefix='.phase-plans-', dir=args.output.parent) as tmp:
            staged = Path(tmp) / 'bundle'
            (staged / 'plans').mkdir(parents=True)
            for name, data in files.items():
                (staged / name).write_bytes(data)
            staged.rename(args.output)
    except (OSError, ValueError, KeyError, StopIteration) as exc:
        parser.exit(2, f'{parser.prog}: {exc}\n')
    print(f'{len(files) - 4} unsigned plans: {args.output.resolve()}')


if __name__ == '__main__':
    main()
