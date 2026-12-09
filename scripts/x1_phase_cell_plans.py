#!/usr/bin/env python3
"""Build unsigned Iowa phase-cell plans and replay the collector's offline gates."""

import argparse
from bisect import bisect_left
from dataclasses import asdict
from fractions import Fraction
from hashlib import file_digest, sha256
from itertools import pairwise
import json
import os
from math import ceil, floor, hypot, isfinite
from pathlib import Path
from tempfile import TemporaryDirectory

from multidetect.autonomy.mission_package import load_mission_package
from multidetect.autonomy.x1_visible_calibration import MAX_AGE_US, _CAPACITY, _wh_wire
from multidetect.sim_teacher import x1_mc_stress as stress
from multidetect.sim_teacher.x1_sitl_electrical_counter import (
    MAX_AGE_US as ESC_MAX_AGE_US, ElectricalCounter, EscSample,
)
from scripts import run_x1_autonomy_demo as demo
from scripts import x1_phase_cell_scope as pins
from scripts.collect_sim_teacher_episodes import _scenario_channels
from scripts.realworld import long_range_flight as long_range, x1_site_evidence
from scripts.x1_long57_transit_audit import PEER, read_attempt
from scripts.x1_phase_cell_collect import check_static_geometry
from scripts.x1_phase_cell_scenario import (
    ACK_TIMEOUT_S, AUTO_LOITER, CONFIRM_TIMEOUT_S, OFFBOARD, PREARM_ANCHOR_TIMEOUT_S, PRESTREAM_S, STREAM_PERIOD_S,
    StageFrame, reserve_rejection, rtl_runup_screen, stage_rejection,
)

AXES = ('radius_m', 'height_m', 'entry_speed_mps')
FOLLOWUP = 'needs_measurement_followup'
MODEL = 'longphase-model-REPORT.md §§ Proposed model and scope and Coverage matrix and measurements'
MC = 'src/multidetect/sim_teacher/x1_mc_stress.py'
TEMPLATE = 'pinned long57-template.json'
STAGING = 'scripts/x1_phase_cell_scenario.py'
TRACKING = 'evidence.json tracking witnesses (same-peer, same-boot controller setpoints)'
# Full-pack moving-cell radial acceptance covers 1 Hz HEARTBEAT AUTO.LOITER confirm latency plus margin
# (archived moving flights: median 1.013-1.044 s, pooled 1.025 s; PX4 rejected 10 Hz SET_MESSAGE_INTERVAL).
MOVING_RADIUS_TOLERANCE_LATENCY_S = Fraction('1.2')
# Cover any additional delay permitted by the collector's pre-arm readiness wait.
# Existing origin samples already include provider.prepare(); this margin covers the
# subsequent wait, whose full bound can affect a successful late-anchor plan.
PREARM_ORIGIN_MARGIN_S = PREARM_ANCHOR_TIMEOUT_S


def quoted_boot_origin(origin_boot_ms_values):
    """Bound the plan's origin quote for pre-arm readiness delay."""
    values = tuple(origin_boot_ms_values)
    if not values:
        raise ValueError('origin boot samples are required')
    return max(values) / 1000 + PREARM_ORIGIN_MARGIN_S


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


def fraction(value):
    return Fraction(str(value))


def rtl_witness(replay, handoff, direction, native):
    """Derive timing proxies, not ULog-bracketed phase or certified coverage."""
    contact = handoff['touchdown_certification']['touchdown_sample']['hrt_us']
    sent, = (row['sent_monotonic_ns'] for row in handoff['handoffs'] if row['action'] == 'return')
    before = first = last = None
    spans, truth = [], []
    with Path(replay['mavlink']).open('rb') as stream:
        for line, raw in enumerate(stream, 1):
            if b'"scenario_visible_truth_sample"' not in raw:
                continue
            row = json.loads(raw)
            if row['message_type'] != 'scenario_visible_truth_sample':
                continue
            t = row['hrt_us']
            if row['received_us'] * 1000 < sent:
                before = (line, t)
                continue
            if t > contact:
                break
            witness = (line, t)
            if truth and t <= truth[-1][0][1]:
                raise ValueError('RTL truth clock is not increasing')
            along, _ = project(row['vx'], row['vy'], direction)
            truth.append((witness, row))
            if -along >= stress.LEGACY_PROGRESS_MPS:
                first = first or witness
                last = witness
            elif first:
                spans.append((first, last, witness))
                first = last = None
    if before is None or not spans:
        raise ValueError('missing send or positive return progress witness')
    cruise, brake_lo, brake_hi = max(spans, key=lambda s: s[1][1] - s[0][1])
    terminal = next(w for w, r in truth if w[1] > brake_hi[1]
                    and hypot(r['x'], r['y']) <= native['NAV_ACC_RAD']
                    and r['vz'] >= native['MPC_LAND_SPEED']
                    and hypot(r['vx'], r['vy'], r['vz']) <= stress.LAND_ENTRY_SPEED_MPS)
    # Measure positive vertical excursion before descent relative to send.
    peak, bottom = max(((w, -r['z']) for w, r in truth if w[1] <= terminal[1]), key=lambda x: x[1]), truth[0]
    overshoot = outward(max(0, peak[1] + bottom[1]['z']))
    return dict(send_monotonic_ns=sent, pre_send_truth=before, first_post_send_truth=truth[0][0],
                cruise_first_truth=cruise, braking_truth_bracket=[brake_lo, brake_hi], terminal_first_truth=terminal,
                contact_hrt_us=contact, climb_excursion_m=overshoot, climb_excursion_peak_truth=peak[0],
                capture_proxy_s=(cruise[1] - before[1]) / 1e6,
                braking_proxy_s=(terminal[1] - brake_lo[1]) / 1e6,
                terminal_to_contact_s=(contact - terminal[1]) / 1e6,
                largest_truth_interval_us=max(b[0][1] - a[0][1] for a, b in pairwise(truth)))


def command_counter_estimates(path, staged_frames, *, expected_sha):
    """Replay the approved long-57 counter model, not an enrolled command frame."""
    manifest_path = pins.CONFIG / 'x1-sitl-electrical-counter-return-long-57.json'
    approved = pins.pinned.load_electrical_counter_bounds(manifest_path)
    if approved.review_sha256 is None:
        raise ValueError('long-57 counter replay requires the existing approved model')
    readings, requests = {}, None
    counter = ElectricalCounter()
    process = arm = host = previous = None
    digest = sha256()
    with path.open('rb') as stream:
        for line, raw in enumerate(stream, 1):
            digest.update(raw)
            if requests == []:
                continue
            burst = pins.strict_json_loads(raw, name='ESC raw burst')
            status, end = burst['vehicle_after'], burst['end_us']
            if (burst['vehicle_before'] != previous or not burst['process_boot_sha256']
                    or (process is not None and process != burst['process_boot_sha256'])
                    or type(end) is not int or end <= (host or 0)
                    or len(status) != 3 or any(type(v) is not int for v in status)
                    or (previous and status[0] < previous[0])):
                raise ValueError(f'ESC clock/epoch/anchor chain mismatch at line {line}')
            process = burst['process_boot_sha256']
            samples = tuple(EscSample(t, tuple(v)) for t, v in burst['samples'])
            same_arm = previous and previous[1:] == status[1:] and status[1] == 2
            if samples and (not same_arm or abs(status[0] - samples[-1].hrt_us) > ESC_MAX_AGE_US):
                raise ValueError(f'ESC samples outside the arm epoch at line {line}')
            if status[1] == 2 and requests is None:
                arm = status[2]
                # The requested 13.3 s replay is a reference window AFTER the recorded arm event.
                requests = sorted([(arm + 13_300_000, 'arm_plus_13_3s'), *staged_frames.items()])
            if same_arm and not samples:
                counter.mark_gap()
            if status[0] > 0:  # Ignore pre-boot zero-status rows; they are not a pre-arm anchor.
                counter.update(process, status, samples, end)
            while requests and samples and samples[-1].hrt_us >= requests[0][0]:
                frame, label = requests.pop(0)
                reading = counter.reading(frame, end)
                if reading is None:
                    raise ValueError(f'ESC replay unavailable at {frame} us (line {line})')
                readings[label] = dict(asdict(reading), boot_frame_us=frame, since_arm_us=frame-arm, burst_line=line,
                                       allowance_wh=outward(Fraction(reading.used_hj_upper, 36), 1000))
            previous, host = status, end
    if digest.hexdigest() != expected_sha or requests != []:
        raise ValueError('ESC replay digest mismatch or requested frame not reached')
    return dict(state='estimate_only', model_sha256=approved.sha256, model_review_sha256=approved.review_sha256,
                raw_process_boot_sha256=process, arm_hrt_us=arm, readings=readings,
                staged_frame_basis='replay at staged-ready and deadline boot proxies; outbound load only, no joined native send',
                equation='ceil_0.001Wh(ElectricalCounter.reading(frame).used_hj_upper / 36)')


def native_quote(cell, target, staging, native, phase):
    """Price a staged target, not a continuous grid bin or a signer certificate."""
    rtl = cell['action'] == 'return'
    radius_tol, height_tol, speed_tol = (fraction(staging[k]) for k in
                                        ('radius_tolerance_m', 'height_tolerance_m', 'speed_tolerance_mps'))
    # The report's minimum allowance equals the current signed position proof cap.
    pos_error = Fraction('20.5')
    datum = stress.HOME_DATUM_ERROR_M
    r_hi = fraction(target['radius_m']) + radius_tol + pos_error + datum
    z_err = max(height_tol, phase['height_error_m']) + datum
    h_low, h_hi = fraction(target['height_m']) - z_err, fraction(target['height_m']) + z_err
    # Targets and collector grid bounds already represent age-inflated 3D speed.
    # Only the nominal horizontal command needs the extra 2*max(host,HRT age).
    age_s = Fraction(MAX_AGE_US, 1_000_000)
    speed_hi = fraction(target['entry_speed_mps']) + speed_tol
    speed_hi = min(speed_hi, fraction(cell['entry_speed_mps'][-1]) if rtl else stress.LAND_ENTRY_SPEED_MPS)
    command_age_hi = abs(fraction(staging['command_speed_mps'])) + 2 * age_s
    path_speed = max(stress.CRUISE_MAX_SPEED_MPS, speed_hi, command_age_hi)
    witness = phase['rtl_witness']
    # Use the existing RTL sweep's entire vertical padding as the planning
    # allowance for overshoot; this does not prove its dwell time or containment.
    overshoot = max(fraction(witness['climb_excursion_m']), phase['rtl_vertical_padding_m']) if rtl else 0
    zenith = h_hi + overshoot
    rtl_clearance = h_low - (native['RTL_RETURN_ALT'] + datum)
    if rtl and rtl_clearance < 0:
        raise ValueError(f'{cell["cell_id"]}: no bound for the possible sustained RTL climb')
    # Planning allowance, not a proven maximum interval. In the phase audit,
    # each adjacent phase instead pays for every actual touching ESC interval.
    bracket = max(age_s, Fraction(witness['largest_truth_interval_us'], 1_000_000))
    boundary = bracket + 2 * Fraction(ESC_MAX_AGE_US, 1_000_000)
    mode = fraction(ACK_TIMEOUT_S) + fraction(CONFIRM_TIMEOUT_S)
    power = phase['power_w']
    parts = {}

    def add(name, seconds, watts, equation, *, shared_edges):
        billed = ceil(seconds + shared_edges * boundary)
        length = outward(billed * path_speed)
        parts[name] = dict(base_time_s=float(seconds), shared_edges=shared_edges, time_upper_s=billed,
                           power_w=watts, energy_w_s=billed * watts, length_upper_m=length, equation=equation)

    terminal = stress._landing_phases(zenith, native)
    if rtl:
        capture = age_s + mode + fraction(witness['capture_proxy_s'])
        # During the age window integrate the inflated speed and the pinned
        # horizontal acceleration allowance, crediting no inward velocity.
        drift_speed = max(speed_hi, command_age_hi)
        drift = min(path_speed * age_s, drift_speed * age_s + fraction(native['MPC_ACC_HOR_MAX']) * age_s**2 / 2)
        excursion = drift + (capture - age_s) * path_speed
        cruise_distance = r_hi + excursion  # No braking credit. No sustained climb in this scope.
        cruise = cruise_distance / stress.LEGACY_PROGRESS_MPS
        braking = max(fraction(CONFIRM_TIMEOUT_S), fraction(witness['braking_proxy_s']))
        add('capture', capture, max(power['hover'], power['climb']),
            'T=decision proof age + full ACK+mode windows + witnessed send-to-sustained projected progress; L=V*T',
            shared_edges=1)
        add('cruise', cruise, power['cruise'],
            'T=(R_hi+age-window drift+V*(T_capture-age))/legacy 4 m/s along-track floor, without braking credit; L=V*T', shared_edges=2)
        add('braking', braking, max(power['hover'], power['cruise']),
            'T=max(mode-confirm window used as planning allowance, witnessed progress-loss to in-pad descent); L=V*T',
            shared_edges=2)
    else:
        # LAND has no cruise or independent RTL braking. Charge the mode/entry
        # interval separately, even if guidance starts descending concurrently.
        capture = age_s + mode
        add('capture', capture, max(power['hover'], power['descent']),
            'T=decision-to-send proof age+ACK+mode windows; L=V*T; add even for hover', shared_edges=1)
    descent = max(terminal['descent'], phase['terminal_s'] - terminal['touchdown'],
                  ceil(fraction(witness['terminal_to_contact_s'])))
    add('descent', descent, power['descent'],
        'T=max(pinned landing calculation at H_hi including RTL overshoot, pinned terminal minus settle, witness terminal-to-contact); L=V*T',
        shared_edges=2)
    add('touchdown', terminal['touchdown'], power['touchdown'],
        'T=pinned contact/settle allowance; L=V*T', shared_edges=1)
    return dict(measurement_status=FOLLOWUP, target=target, phase_vector=parts,
                inputs=dict(radius_tolerance_m=float(radius_tol), position_error_m=float(pos_error), home_error_m=datum,
                            worst_case_radius_m=outward(r_hi),
                            land_eligible_radius_ceiling_m=None if rtl else phase['pad_radius_m'] - phase['pad_padding_m'],
                            height_error_plus_datum_m=float(z_err),
                            height_lower_m=float(h_low), terminal_height_upper_m=float(zenith),
                            landing_phase_seconds=terminal, rtl_overshoot_m=float(overshoot), age_s=float(age_s),
                            speed_tolerance_mps=float(speed_tol), nominal_capture_path_speed_upper_mps=stress.CRUISE_MAX_SPEED_MPS,
                            capture_drift_upper_m=outward(drift) if rtl else None,
                            capture_drift_accel_mps2=native['MPC_ACC_HOR_MAX'] if rtl else None,
                            speed_upper_mps=float(speed_hi), command_age_upper_mps=float(command_age_hi),
                            path_speed_upper_mps=float(path_speed), no_climb_guard_margin_m=float(rtl_clearance) if rtl else None,
                            vertical_target_m=native['RTL_RETURN_ALT'] if rtl else None,
                            progress_floor_mps=stress.LEGACY_PROGRESS_MPS if rtl else None,
                            capture_excursion_m=outward(excursion) if rtl else None,
                            cruise_chord_m=outward(cruise_distance) if rtl else None,
                            clock_bracket_s=float(bracket), touching_esc_interval_s=ESC_MAX_AGE_US / 1e6,
                            shared_boundary_charge_per_side_s=float(boundary)),
                totals=dict(time_upper_s=sum(p['time_upper_s'] for p in parts.values()),
                            length_upper_m=outward(sum(fraction(p['length_upper_m']) for p in parts.values())),
                            energy_upper_wh=outward(Fraction(sum(p['energy_w_s'] for p in parts.values()), 3600), 1000)),
                unverified=['post-mode capture and short-leg combined branch', 'effective no-climb and terminal overshoot',
                            'sustained progress and path speed', 'braking/terminal overlap and dwell',
                            'ESC phase peaks, boundary cadence and residual', 'LAND pad tracking and seek time'])


def make_plan(scope, cell, tracking_max, speed_rows, phase, boot_origin_s, fault_seen_s):
    target = {axis: cell[axis][len(cell[axis]) // 2] for axis in AXES}
    full_pack = scope['scenario_id'] in pins.FULL_PACK_SCENARIOS
    direct = scope['scenario_id'] in pins.DIRECT_RTL_SCENARIOS
    is_return = cell['action'] == 'return'
    native = scope['parameters']
    replay_speed = min(target['entry_speed_mps'], native['MPC_XY_CRUISE'])
    speed = scope.get('staging_command_speed_mps', replay_speed)
    speed_tol = outward(max(tracking_max['cruise_speed_error_mps'],
                             tracking_max['near_home_speed_error_mps']))
    base_radius_tol = outward(tracking_max['radial_tracking_m'] +
                              native['MPC_XY_VEL_MAX'] * STREAM_PERIOD_S)
    radius_tol = (outward(max(fraction(base_radius_tol),
                              abs(fraction(target['entry_speed_mps'])) * MOVING_RADIUS_TOLERANCE_LATENCY_S))
                  if full_pack and speed else base_radius_tol)
    if direct:
        # Tracking + one trigger tick + total pose-receipt-to-write latency.
        radius_tol = outward(fraction(base_radius_tol) + fraction(native['MPC_XY_VEL_MAX'])
                             * Fraction(scope['handover']['max_proof_age_ms'], 1000))
    height_tol = outward(tracking_max['vertical_tracking_m'])
    cross_tol = scope.get('staging_cross_track_m', outward(tracking_max['cross_track_m']))
    loiter = target['radius_m']
    runup = seconds = 0
    witnesses = []
    if speed:
        # Preserve the v3 approach geometry and deadline from the original replay threshold.
        for source in speed_rows:
            along, raw_speed, boot, line = next(row for row in source if row[1] >= replay_speed)
            first_along, _, first_boot, _ = source[0]
            witnesses.append(dict(distance_m=max(0, along - first_along), time_s=(boot - first_boot) / 1000,
                                  raw_speed_mps=raw_speed, velocity_line=line))
        runup = outward(max(row['distance_m'] for row in witnesses) + radius_tol)
        seconds = max(row['time_s'] for row in witnesses)
    start = max(0, loiter - runup) if is_return else runup
    # Cover ACK+mode timeout plus one stream interval at the pinned controller speed limit.
    runout = outward(native['MPC_XY_VEL_MAX'] * (ACK_TIMEOUT_S + CONFIRM_TIMEOUT_S + STREAM_PERIOD_S))
    if direct:
        # Keep post-write containment through both native readback windows,
        # starting at the outermost admissible entry. No pre-write mode wait.
        runout = outward(fraction(radius_tol) + fraction(native['MPC_XY_VEL_MAX'])
                         * fraction(ACK_TIMEOUT_S + CONFIRM_TIMEOUT_S))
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
    positioning_s = (max(0, start - phase['witness_radius_m']) / stress.LEGACY_PROGRESS_MPS)
    # Use boot duration as a planning quote for a longer wall-clock deadline.
    # The collector still has to verify the runtime relationship to the boot clock.
    deadline = ceil(fault_seen_s + positioning_s + seconds + PRESTREAM_S +
                    (ACK_TIMEOUT_S + CONFIRM_TIMEOUT_S) * (1 if direct else 2)
                    + (scope['handover']['max_proof_age_ms'] / 1000 if direct else 0))
    stage = dict(radius_tolerance_m=radius_tol, height_tolerance_m=height_tol, speed_tolerance_mps=speed_tol,
                 cross_track_m=cross_tol, start_along_m=start, loiter_along_m=loiter, limit_along_m=limit,
                 command_speed_mps=speed if is_return else -speed if speed else 0, stage_deadline_s=deadline)
    plan = dict(schema='x1.phase-cell-plan.v1', scenario_id=scope['scenario_id'],
                scope_sha256=scope['scope_sha256'], cell_id=cell['cell_id'], target=target, staging=stage)
    details = dict(mode_window_runout_m=runout if speed else 0, runup_m=runup, runup_witnesses=witnesses,
                   fault_earliest_boot_s=(scope['initial_battery']['staging_not_before_ms'] if 'initial_battery' in scope
                                          else scope['inherited_physical_inputs']['at_ms']) / 1000,
                   stage_deadline_boot_quote_s=boot_origin_s + deadline)
    if scope['scenario_id'] in pins.PREDICTION_GATE_SCENARIOS:
        prediction = pins.long200_prediction(scope, target, stage)
        plan['energy_prediction'] = prediction
        plan['energy_gate'] = pins.long200_plan_gate(scope, prediction['E_pred_wh'])
        stage.update(native_time_upper_s=prediction['native_time_upper_s'],
                     native_energy_upper_wh=prediction['E_pred_wh'])
    elif full_pack:
        quote = native_quote(cell, target, stage, native, phase)
        stage['native_time_upper_s'] = quote['totals']['time_upper_s']
        stage['native_energy_upper_wh'] = quote['totals']['energy_upper_wh']
        details['native_quote'] = quote
    else:
        # Preserve the signed legacy 57% measurement scope's original quote.
        height_hi = target['height_m'] + max(height_tol, phase['height_error_m']) + stress.HOME_DATUM_ERROR_M
        terminal = sum(stress._landing_phases(height_hi, native).values())
        terminal_s = max(terminal + (stress.CAPTURE_S if speed and not is_return else 0), phase['terminal_s'])
        transit_s = phase['transit_s'] if is_return else 0
        power = phase['power_w']
        terminal_w = max(power[key] for key in ('descent', 'touchdown', 'hover'))
        transit_w = max(power[key] for key in ('hover', 'climb', 'cruise')) if is_return else 0
        stage.update(native_time_upper_s=terminal_s + transit_s,
                     native_energy_upper_wh=outward(Fraction(terminal_s * terminal_w + transit_s * transit_w, 3600), 1000))
        details.update(pinned_terminal_time_s=terminal, terminal_height_upper_m=height_hi, terminal_time_s=terminal_s,
                       terminal_power_w=terminal_w, return_time_s=transit_s, return_power_w=transit_w)
    if direct:
        plan['handover'] = scope['handover']
        details['direct_rtl_geometry'] = dict(base_radius_tolerance_m=base_radius_tol,
            pose_to_write_budget_ms=scope['handover']['max_proof_age_ms'],
            survey_outer_along_m=outward(fraction(limit) + fraction(radius_tol)),
            runup=rtl_runup_screen(stage, target, native, direct=True))
    if scope['scenario_id'] in pins.EXPLORATORY_SPEED_SCENARIOS:
        plan['measurement_rationale'] = scope['measurement_rationale']
    if scope['scenario_id'] in pins.DIRECT_PREDICTION_SCENARIOS:
        # The prediction prices energy; retain the direct protocol's longer time quote if it dominates.
        quote = native_quote(cell, target, stage, native, phase)
        details['native_quote'] = quote
        plan['direct_native_time_upper_s'] = quote['totals']['time_upper_s']
        stage['native_time_upper_s'] = max(stage['native_time_upper_s'], plan['direct_native_time_upper_s'])
    return plan, details


def static_checks(scope, cell, plan, details, site, survey, package, profile, template, *, counter_estimate=None):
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
    full_pack = scope['scenario_id'] in pins.FULL_PACK_SCENARIOS
    direct = scope['scenario_id'] in pins.DIRECT_RTL_SCENARIOS
    pct = 100 if full_pack else scope['fault_floor_pct']
    frame = StageFrame(target['radius_m'], target['height_m'], stage['loiter_along_m'], 0,
                       stage['command_speed_mps'], target['entry_speed_mps'], OFFBOARD if direct else AUTO_LOITER,
                       True, True, True, pct)
    stage_check = 'nominal_stage_full_pack' if full_pack else 'nominal_stage_at_pinned_floor'
    verdict(stage_check, stage_rejection(frame, stage, cell, target, floor=scope.get('fault_floor_pct'),
                                         pad_radius=pad, direct=direct))
    budget = package.document['budget']
    voltage_ceiling_wh = _wh_wire(Fraction(pct, 100) * _CAPACITY, _CAPACITY)[0]
    reason = reserve_rejection(elapsed_s=details['fault_earliest_boot_s'], battery_lower_wh=voltage_ceiling_wh,
                               counter_used_wh=0, stage=stage, budget=budget, scope=scope)
    verdict('reserve_at_wire_ceiling_zero_counter_earliest_boot' if full_pack
            else 'reserve_at_57_pct_zero_counter_earliest_boot', reason)
    quote_reason = reserve_rejection(elapsed_s=details['stage_deadline_boot_quote_s'],
                                     battery_lower_wh=voltage_ceiling_wh, counter_used_wh=0,
                                     stage=stage, budget=budget, scope=scope)
    result = dict(cell_id=cell['cell_id'], status='statically_infeasible' if any(
        row['status'] == 'rejected' for row in checks.values()) else 'no_static_veto', checks=checks,
        reserve_energy_wh=budget['reserve_energy_wh'], reserve_time_s=budget['reserve_time_s'],
        mission_time_s=budget['time_s'], deadline_boot_quote_rejection=quote_reason,
        same_datum_pad_check='runtime same-frame truth and position residual required' if cell['action'] == 'land-now' else None,
        measurement_status=FOLLOWUP)
    if scope['scenario_id'] in pins.PREDICTION_GATE_SCENARIOS or direct:
        runup = rtl_runup_screen(stage, target, scope['parameters'], direct=direct)
        verdict('moving_rtl_runup', runup['reason'])
        if scope['scenario_id'] in pins.EXPLORATORY_SPEED_SCENARIOS:
            command_speed = fraction(stage['command_speed_mps'])
            cap = fraction(scope['parameters']['MPC_XY_VEL_MAX'])
            entry_upper = min(fraction(cell['entry_speed_mps'][-1]),
                              fraction(target['entry_speed_mps']) + fraction(stage['speed_tolerance_mps']))
            verdict('exploratory_xy_velocity_cap', None if max(command_speed, entry_upper) <= cap
                    else 'phase_cell_exploratory_xy_velocity_cap')
            result['xy_velocity_screen'] = dict(
                cap_mps=float(cap), command_mps=float(command_speed), gated_entry_upper_mps=float(entry_upper),
                command_to_cap_mps=float(cap - command_speed), gated_entry_to_cap_mps=float(cap - entry_upper))
        verdict('reserve_at_stage_deadline_boot_quote', quote_reason)
        result.update(status='statically_infeasible' if any(row['status'] == 'rejected' for row in checks.values())
                      else 'no_static_veto', runup=runup,
                      deadline_plus_native_and_reserve_s=round(details['stage_deadline_boot_quote_s']
                          + stage['native_time_upper_s'] + budget['reserve_time_s'], 3))
        del result['reserve_energy_wh']  # The inherited package reserve still applies to the separate launch sweep.
    if full_pack:
        required = pins.battery_sufficiency_required_wh(scope, budget, stage)
        if required is None:
            raise ValueError('phase_cell_battery_sufficiency_package_mismatch')
        counter_limit = fraction(voltage_ceiling_wh) - required

        def wire_screen(used, elapsed):
            return dict(counter_used_wh=used, elapsed_boot_s=elapsed,
                        headroom_wh=float(counter_limit - fraction(used)),
                        rejection=reserve_rejection(elapsed_s=elapsed, battery_lower_wh=voltage_ceiling_wh,
                                                    counter_used_wh=used, stage=stage, budget=budget, scope=scope))

        at_zero = wire_screen(0, details['fault_earliest_boot_s'])
        result.update(required_lower_bound_wh=float(required), counter_used_exclusive_limit_wh=float(counter_limit),
                      voltage_lower_bound_ceiling_wh=voltage_ceiling_wh,
                      voltage_ceiling_headroom_wh=at_zero['headroom_wh'], voltage_ceiling_rejection=at_zero['rejection'],
                      wire_screens=dict(zero_counter=at_zero,
                                        zero_counter_deadline=wire_screen(0, details['stage_deadline_boot_quote_s'])))
        if counter_estimate is not None:
            for label, key in details['counter_estimate_readings'].items():
                reading = counter_estimate['readings'][key]
                result['wire_screens'][label] = wire_screen(reading['allowance_wh'], reading['boot_frame_us'] / 1e6)
            result['estimated_staged_screen'] = 'fail' if any(result['wire_screens'][key]['rejection']
                for key in ('stage_ready', 'deadline')) else 'pass'
    else:
        available = fraction(min(budget['energy_wh'], voltage_ceiling_wh))
        max_counter = available - fraction(budget['reserve_energy_wh']) - fraction(stage['native_energy_upper_wh'])
        result.update(stock_floor_lower_wh=voltage_ceiling_wh, max_counter_used_wh=floor(max_counter * 1000) / 1000)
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
    'staging.radius_tolerance_m': (
        f'{TRACKING}, maximum absolute radial setpoint error plus MPC_XY_VEL_MAX × stream period, rounded up to cm; '
        'full-pack moving cells (command_speed_mps != 0) use max(this base, |entry_speed_mps| × 1.2 s) rounded up to cm '
        'for 1 Hz HEARTBEAT AUTO.LOITER mode-confirm latency'
    ),
    'staging.height_tolerance_m': f'{TRACKING}, maximum absolute local Z setpoint error, rounded up to cm',
    'staging.speed_tolerance_mps': f'{TRACKING}, maximum of cruise and near-HOME age-inflated speed residuals, rounded up to cm/s',
    'staging.cross_track_m': f'{TRACKING}, maximum absolute projected global cross-track error, rounded up to cm',
    'staging.start_along_m': f'{TRACKING}, first raw speed attainment at the commanded magnitude, then maximum observed runup plus radial tolerance. Subtract for RTL or approach HOME from positive along-track for LAND',
    'staging.loiter_along_m': f'{MODEL}, nominal radius on the surveyed centerline; no measured LOITER lead correction',
    'staging.limit_along_m': f'{STAGING}, pinned MPC_XY_VEL_MAX × (ACK timeout + mode timeout + stream period); moving LAND clipped using pad radius, datum allowance and terminal padding',
    'staging.command_speed_mps': f'scope MPC_XY_CRUISE clips target before age inflation; positive outbound RTL, negative inward LAND; {MC} legacy 5 m/s RTL and 2 m/s LAND guards',
    'staging.stage_deadline_s': f'{TRACKING}, max archived fault observation time plus runup time and any distance beyond the archived radius at {MC} legacy progress rate (quote only), plus prestream and two ACK/mode windows',
    'staging.native_time_upper_s': f'{MODEL}, full-pack: sum of outward-rounded phase times in native_quote; legacy: retain the {TEMPLATE} native legs and inflated landing floor',
    'staging.native_energy_upper_wh': f'{MODEL}, full-pack: ceil_0.001(sum of phase seconds × pinned phase watts / 3600); legacy: original unsplit leg maxima',
}


QUOTE_PROVENANCE = {
    'target': 'Pinned scope axes: median element or LAND singleton; not a continuous grid bin.',
    'radius': f'{MODEL}: R_hi=target radius + radial acceptance tolerance + EPS + independent HOME allowance. '
              'EPS=20.5 m from x1_visible_calibration.assumed_sim_distance_error (8+1+1+21*0.5); '
              'HOME=1 m from x1_mc_stress.HOME_DATUM_ERROR_M. LAND separately must pass the same-frame pad sweep.',
    'altitude': f'{MODEL}: target ± (max(height tolerance, 3 m) + HOME datum). RTL terminal upper height adds '
                'max(pinned RTL transit sweep vertical padding, rounded-up witness positive excursion); sustained climb not priced '
                'because h_low >= pinned RTL_RETURN_ALT + datum (confirm effective no-climb).',
    'speed': f'{STAGING}: entry grid and frame speed already include 2*max(host age, HRT age); '
             'clip target + speed tolerance to the grid upper edge or LAND gate. Inflate the nominal command separately '
             'by 2*MAX_AGE_US/1e6. V=max(these upper speeds, x1_mc_stress.CRUISE_MAX_SPEED_MPS).',
    'capture': 'Use the full ACK and mode watchdog windows plus the RTL send-to-first sustained inward-progress truth proxy '
               'and proof age. LAND uses the windows and age, without RTL reversal. RTL drift during proof age is '
               'min(V*age, max(inflated entry, inflated command)*age + MPC_ACC_HOR_MAX*age^2/2); remaining excursion V*(T-age).',
    'cruise': f'{MODEL}: (R_hi + capture excursion)/{MC} LEGACY_PROGRESS_MPS; no braking credit or sustained climb. '
              'Archived inward velocity projection supports this only on the observed path, not every cell.',
    'braking': 'Max of pinned mode confirmation duration used as a planning allowance and witness elapsed HRT from last '
               'sustained progress to first in-pad descent proxy; cruise still pays the entire chord.',
    'descent_touchdown': f'{MC} _landing_phases (pinned native rates/thresholds and settle), '
                         f'with {TEMPLATE} 85 s terminal floor and witnessed terminal-to-contact. '
                         'Power applies the pinned descent and touchdown floors to the full priced windows.',
    'boundary_overlap': 'Charge each adjacent phase the full proxy bracket max(provider proof age, maximum witness truth '
                        'cadence) plus two counter MAX_AGE_US allowances for ESC intervals touching its ends. '
                        'This is a planning proxy pending verified ULog and actual ESC brackets.',
    'path': 'Ceil each phase length V*rounded phase seconds to cm, then sum; length is diagnostic and not a sweep veto replacement.',
    'totals': 'Time rounds each widened phase up to a whole second; energy uses the exact integer W*s sum /3600 rounded '
              'up to 0.001 Wh. Watts: pinned _phase_power = ceil(max(profile*1.5, replay P95*1.1, replay peak)+100 W).',
    'witness': 'Certified long-57 RTL truth is joined to the single send by receive-monotonic time and durations use HRT. '
               'Use the longest contiguous inward projection >= legacy 4 m/s, then first local point inside NAV_ACC_RAD '
               'with descent >= MPC_LAND_SPEED and age-free 3D speed <= LAND_ENTRY_SPEED_MPS. Proxy only; not a new phase proof.',
    'reserve': 'Time uses absolute boot seconds + quoted native time + 120 s <= 1000 s. The native energy quote '
               'is informational and needs_measurement_followup. Replay at staged-ready and per-cell deadline '
               'boot proxies is separate from the 13.3 s arm-relative sensitivity point.',
}


def _previous_digests(previous_package):
    if previous_package is None:
        return None
    root = Path(previous_package)
    checksums = root / 'SHA256SUMS'
    entries = {}
    for line in checksums.read_text(encoding='utf-8').splitlines():
        if not line.strip():
            continue
        digest, name = line.split('  ', 1)
        entries[name] = digest
    entries['SHA256SUMS'] = pins.digest(checksums.read_bytes())
    scope_file = root / 'scope.json'
    if scope_file.is_file():
        entries['scope_sha256'] = document(scope_file)['scope_sha256']
    return entries


def review_request(scope, rows, sources, evidence_sha, *, previous_digests=None, new_digests=None):
    if scope['scenario_id'] == pins.LONG200_SCENARIO:
        lines = ['# Unsigned 200 m SITL phase-cell package', '', scope['measurement_energy_gate']['rationale'], '',
                 f'Canonical scope SHA-256 `{scope["scope_sha256"]}`',
                 f'Counter manifest SHA-256 `{sources["counter manifest"]["sha256"]}`',
                 f'Evidence SHA-256 `{evidence_sha}`', '',
                 '| Plan path | SHA-256 | Static result | E_pred (Wh) | Strict R (Wh) | Native time (s) |',
                 '|---|---|---|---:|---:|---:|']
        for plan, _, safety, digest in rows:
            lines.append(f'| `plans/{plan["cell_id"]}.json` | `{digest}` | {safety["status"]} | '
                         f'{plan["staging"]["native_energy_upper_wh"]} | {safety["required_lower_bound_wh"]} | '
                         f'{plan["staging"]["native_time_upper_s"]} |')
        return '\n'.join(lines) + '\n'
    full_pack = scope['scenario_id'] == pins.FULL_SCENARIO
    lines = ['# SITL phase-cell review request', '',
             'Independent compute-line review requested. Hold cells with a static veto. All plans carry '
             '`needs_measurement_followup` for attainment, timing, and phase power.', '',
             f'- Scope SHA-256 `{scope["scope_sha256"]}`', f'- Evidence SHA-256 `{evidence_sha}`', '',
             '| Plan | SHA-256 | Offline result | Rejection reasons |'
             + (' Zero counter (Wh) | Arm+13.3 s (Wh) | Staged ready (Wh) | Deadline (Wh) |' if full_pack else ''),
             '|---|---|---|---|' + ('---:|---:|---:|---:|' if full_pack else '')]
    if full_pack:
        required = rows[0][2]['required_lower_bound_wh']
        wait_ms = scope['initial_battery']['staging_not_before_ms']
        ready_screen = rows[0][2]['wire_screens']['stage_ready']
        lines[4:4] = [
            'Unsigned review request for `mc-return-longphase-full` (SITL-only / ASSUMED_SIM).', '',
            f'The fresh command-frame voltage lower bound `b[0]` minus the process-bound ESC counter upper bound '
            f'must be strictly greater than **{required:.3f} Wh** (50% of 95.04 Wh plus 19.536 Wh). '
            'The time gate still uses absolute boot seconds + quoted native time + 120 s <= 1000 s.', '',
            scope['measurement_energy_gate']['rationale'], '',
            f'Pinned staging wait `initial_battery.staging_not_before_ms = {wait_ms}` ({wait_ms / 1000:.1f} s after '
            'scenario origin, reduced from the inherited 40000 ms 57% battery-fault window because the full-pack scope '
            'has no battery-drop fault). Across the four archived PR #250 staging flights (`land-h83-moving`, '
            '`land-h85-hover`, `land-h85-moving`, `land-h86-hover`), OFFBOARD confirmed by 0.94–1.94 s, height '
            'permanently entered `±0.16 m` by 1.46–2.18 s (`at_start` by 1.46–2.28 s), cleared the initial sag '
            'inside `±0.10 m` by 2.02–4.90 s, and completed height-integral zero-crossing by 10.02–14.00 s, leaving '
            '6.0–10.0 s of settled hold margin before 20.0 s while saving 20 s of hover counter debit (~0.260–0.272 '
            'Wh/s live, 5.19–5.44 Wh) plus ~1.0–1.1 Wh of nominal voltage drop. At the archived transit ESC replay '
            f'(`{ready_screen["elapsed_boot_s"]:.3f} s` boot, `{ready_screen["counter_used_wh"]:.3f} Wh` debit), '
            f'static wire-ceiling headroom is **{ready_screen["headroom_wh"]:+.3f} Wh** across all 24 cells.', '',
            'Moving-cell radial acceptance (`command_speed_mps != 0`) uses '
            '`staging.radius_tolerance_m = max(base, |entry_speed_mps| × 1.2 s)` rounded up to cm '
            '(1.20 m at 1 m/s, 2.40 m at 2 m/s, 4.20 m at 3.5 m/s, 6.06 m at 5.05 m/s); hover cells keep '
            'the fixed `0.82 m` tracking tolerance and scope/counter/gates stay unchanged. PX4 rejected the 10 Hz '
            '`HEARTBEAT` `SET_MESSAGE_INTERVAL` request (`MAV_RESULT_FAILED = 4`, PR #253), leaving 1 Hz `HEARTBEAT` '
            'AUTO.LOITER confirmation (archived moving flights `land-h83-moving-20261206T152732Z`, '
            '`land-h85-moving-20261206T153515Z`, `land-h85-moving-20261206T162209Z`: per-flight median 1.013–1.044 s, '
            'pooled 1.025 s full-episode / 1.028 s staging, max gaps 4.402–5.095 s full-episode / 1.288 s staging; '
            'confirm latency 0.360–1.017 s heartbeat / 0.406–1.033 s confirm caused `radius_m_miss` at 0.83–0.92 m '
            'past 0.82 m).', '',
            f'- Counter manifest SHA-256 `{sources["counter manifest"]["sha256"]}` (review pending)',
            f'- Staging not-before `{wait_ms} ms` (`{wait_ms / 1000:.1f} s` after scenario origin)',
        ]
    for plan, _, safety, digest in rows:
        reasons = sorted({row['reason'] for row in safety['checks'].values() if row['status'] == 'rejected'})
        status = safety['status']
        if status == 'no_static_veto' and safety.get('estimated_staged_screen') == 'fail':
            status = 'staged_estimate_fail'
        row = f'| `{plan["cell_id"]}` | `{digest}` | {status} | {"; ".join(reasons)} |'
        if full_pack:
            for name in ('zero_counter', 'arm_plus_13_3s', 'stage_ready', 'deadline'):
                screen = safety['wire_screens'][name]
                row += f' {screen["headroom_wh"]:+.3f} ({screen["rejection"] or "pass"}) |'
        lines.append(row)
    battery_basis = ('The full-pack battery screen uses the 95.0 Wh maximum wire lower bound. '
                     'Each result subtracts the same 67.056 Wh requirement and the named counter debit. The replay estimates '
                     'are approach proxies. Dispatch requires fresh voltage and ESC evidence.' if full_pack else
                     'The reserve screen uses the modeled stock battery floor and zero counter consumption.')
    lines.extend(['', battery_basis, 'Actual dispatch requires the live PX4 boot clock, same-frame voltage '
                  'and process-bound consumption counter.'])
    if previous_digests and new_digests:
        lines.extend(['', '## Old vs new digests', '', '| Artifact | Old SHA-256 | New SHA-256 |', '|---|---|---|'])
        ordered = ['scope_sha256', 'scope.json', 'counter.json', 'evidence.json', 'safety.json']
        ordered.extend(sorted(k for k in new_digests if k.startswith('plans/')))
        for key in ordered:
            if key in new_digests:
                lines.append(f'| `{key}` | `{previous_digests.get(key, "none")}` | `{new_digests[key]}` |')
    lines.extend(['', '## Sources', '', '| Source | Path | SHA-256 |', '|---|---|---|'])
    for name, source in sorted(sources.items()):
        lines.append(f'| {name} | `{source["path"]}` | `{source["sha256"]}` |')
    lines.extend(['', '## Numeric provenance', '', '| Field | Derivation |', '|---|---|'])
    lines.extend(f'| `{name}` | {source} |' for name, source in PROVENANCE.items())
    if full_pack:
        lines.extend(f'| `{key}` | {value} |' for key, value in QUOTE_PROVENANCE.items())
        lines.extend(['| `required_lower_bound_wh` | Signed 50% floor on the 95.04 Wh pack plus 19.536 Wh reserve |',
                      '| `counter_used_exclusive_limit_wh` | 95.0 Wh wire ceiling minus the requirement |',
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
    full_pack = scenario_id in pins.FULL_PACK_SCENARIOS
    long200 = scenario_id in pins.PREDICTION_GATE_SCENARIOS
    direct = scenario_id in pins.DIRECT_RTL_SCENARIOS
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
                     'scripts/x1_closed_loop_mc.py', 'src/multidetect/autonomy/x1_visible_calibration.py',
                     'src/multidetect/sim_teacher/x1_sitl_electrical_counter.py'):
        sources[filename] = receipt(pins.ROOT / filename)
    if long200:
        if args.phase_power_archive is None:
            raise ValueError('200 m generation requires --phase-power-archive')
        archive = args.phase_power_archive
        sources['covered phase measurements'] = receipt(archive, pins.LONG200_SUMMARY_SHA256)
        if document(archive) != pins.long200_summary_rows():
            raise ValueError('phase_cell_prediction_archive_differs_from_pins')
        for cell, attempt, digest, _, _ in pins.LONG200_MEASUREMENTS:
            annotation = document(archive.with_name(f'{cell}.annot.json'))
            attempt_path = Path(annotation['attempt'])
            if attempt_path.name != attempt or annotation['flight_result_sha256'] != digest:
                raise ValueError(f'phase_cell_prediction_archive_attempt_mismatch:{cell}')
            sources[f'prediction witness {cell}'] = receipt(attempt_path / 'flight/result.json', digest)
    if full_pack:
        filename = 'scripts/x1_phase_cell_audit.py'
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
    if full_pack:
        phase.update(rtl_witness=rtl_witness(old, handoff, direction, scope['parameters']),
                     rtl_vertical_padding_m=transit_leg['padding_alt_m'], pad_radius_m=scope['pad']['radius_m'])
    # The pre-arm wait follows provider preparation and can shift the runtime
    # origin by up to its full timeout. Carry that same bound into each plan.
    boot_origin = quoted_boot_origin(row['timing']['origin_boot_ms'] for row in stats)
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
        model=dict(**phase, boot_origin_quote_s=boot_origin, prearm_origin_margin_s=PREARM_ORIGIN_MARGIN_S,
                   fault_seen_quote_s=fault_seen,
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
    candidates = [make_plan(scope, cell, tracking_max, speeds, phase, boot_origin, fault_seen)
                  for cell in scope['cells'] + scope['land_controls']]
    counter_estimate = None
    if direct:
        evidence['handover'] = scope['handover']
        evidence['provenance'] = {**PROVENANCE,
            'staging.radius_tolerance_m': 'round up replay radial tracking + 50 ms at MPC_XY_VEL_MAX, then add '
                                         '500 ms pose-receipt-to-write travel at MPC_XY_VEL_MAX and round up',
            'staging.loiter_along_m': 'legacy field name for the direct RTL trigger at nominal radius, with zero lead',
            'staging.limit_along_m': 'trigger + radial tolerance + MPC_XY_VEL_MAX times the native ACK and confirm windows',
            'staging.stage_deadline_s': 'legacy approach clock quote with one mode window removed and 500 ms for the direct write'}
        evidence['unresolved'][0] = 'OFFBOARD speed attainment, direct RTL admission, capture and runout at the proposed points'
    if scenario_id in pins.EXPLORATORY_SPEED_SCENARIOS:
        evidence['measurement_rationale'] = scope['measurement_rationale']
        evidence['provenance']['staging.command_speed_mps'] = 'exact signed exploratory OFFBOARD setpoint from scope'
    if long200:
        evidence['measurement_energy_gate'] = scope['measurement_energy_gate']
        evidence['prediction_policy'] = scope['prediction_policy']
        evidence['provenance'] = {**evidence['provenance'],
            'staging.native_time_upper_s': 'sum of the four path-time bounds in the plan energy_prediction',
            'staging.native_energy_upper_wh': 'E_pred with exact archived means and path times in the plan'}
    if scenario_id in pins.DIRECT_PREDICTION_SCENARIOS:
        evidence['provenance'].update({
            'staging.cross_track_m': 'unchanged v3b limit of 0.48 m, pinned in scope',
            'staging.native_time_upper_s': 'maximum of the measured-phase time estimate and the direct RTL native quote',
        })
    if full_pack and not long200:
        esc_receipt = sources['transit collection esc.jsonl']
        # Sample the outbound counter at both staged-entry clock quotes, in
        # addition to the requested short arm-relative reference. One reading
        # per unique boot timestamp keeps shared cell fixtures deterministic.
        staging_ready_s = boot_origin + scope['initial_battery']['staging_not_before_ms'] / 1000
        deadlines = {ceil(fraction(details['stage_deadline_boot_quote_s']) * 1_000_000)
                     for _, details in candidates}
        ready_us = ceil(fraction(staging_ready_s) * 1_000_000)
        for filename in ('x1-sitl-electrical-counter-return-long-57.json',
                         'x1-sitl-electrical-counter-return-long-57.validation.json'):
            sources[filename] = receipt(pins.CONFIG / filename)
        counter_estimate = command_counter_estimates(Path(esc_receipt['path']),
            {hrt: f'boot_{hrt}us' for hrt in deadlines | {ready_us}}, expected_sha=esc_receipt['sha256'])
        evidence['command_counter_estimate'] = counter_estimate
        required = pins.battery_sufficiency_required_wh(scope, package.document['budget'])
        if required is None:
            raise ValueError('phase_cell_battery_sufficiency_package_mismatch')
        evidence['measurement_energy_gate'] = {**scope['measurement_energy_gate'],
            'nominal_floor_pct': scope['initial_battery']['nominal_floor_pct'],
            'required_lower_bound_wh': float(required)}
        evidence['native_quote_provenance'] = QUOTE_PROVENANCE
        for _, details in candidates:
            end_us = ceil(fraction(details['stage_deadline_boot_quote_s']) * 1_000_000)
            details['counter_estimate_readings'] = dict(arm_plus_13_3s='arm_plus_13_3s',
                                                        stage_ready=f'boot_{ready_us}us', deadline=f'boot_{end_us}us')
            details['stage_ready_boot_quote_s'] = staging_ready_s
    candidate_rows = []
    for cell, (plan, details) in zip(scope['cells'] + scope['land_controls'], candidates, strict=True):
        safety = static_checks(scope, cell, plan, details, site, survey, package, profile, template,
                               counter_estimate=counter_estimate)
        if (long200 or direct) and safety['deadline_boot_quote_rejection'] == 'time_reserve':
            raise ValueError(f'{plan["cell_id"]}: {safety["deadline_plus_native_and_reserve_s"]} s > '
                             f'{safety["mission_time_s"]} s package budget')
        candidate_rows.append((plan, details, safety))
    evidence['derivations'] = {plan['cell_id']: details for plan, details, _ in candidate_rows}
    evidence_bytes = pins.manifest_bytes(evidence)
    evidence_sha = pins.digest(evidence_bytes)
    rows = []
    files = {'evidence.json': evidence_bytes}
    if full_pack:
        files.update({'scope.json': pins.manifest_bytes(scope),
                      'counter.json': pins.manifest_bytes(pins.generate_counter(scope))})
    for plan, details, safety in candidate_rows:
        plan['evidence_sha256'] = evidence_sha
        data = pins.manifest_bytes(plan)
        pins.plan_cell(plan, scope)
        digest = pins.digest(data)
        files[f'plans/{plan["cell_id"]}.json'] = data
        rows.append((plan, details, safety, digest))
    files['safety.json'] = pins.manifest_bytes([dict(safety, plan_sha256=digest) for _, _, safety, digest in rows])
    if not direct and not getattr(args, 'omit_review_request', False):
        previous_digests = _previous_digests(getattr(args, 'previous_package', None))
        new_digests = {'scope_sha256': scope['scope_sha256'],
                       **{name: pins.digest(data) for name, data in files.items()}}
        files['REVIEW_REQUEST.md'] = review_request(
            scope, rows, sources, evidence_sha,
            previous_digests=previous_digests, new_digests=new_digests,
        ).encode()
    files['SHA256SUMS'] = ''.join(f'{pins.digest(data)}  {name}\n' for name, data in sorted(files.items())).encode()
    return files


def main(argv=None):

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--scenario-id', choices=pins.SCOPE_PATHS, default=pins.SCENARIO)
    parser.add_argument('--model-report', required=True, type=Path)
    parser.add_argument('--witness-attempt', required=True, type=Path)
    parser.add_argument('--transit', required=True, type=Path, help='archived long57 transit audit JSON')
    parser.add_argument('--transit-attempt', type=Path, help='relocate the exact archived transit attempt')
    parser.add_argument('--phase-power-archive', type=Path, help='pinned covered phase summary for the 200 m scope')
    parser.add_argument('--survey', type=Path, help='defaults to the certified witness site bounds')
    parser.add_argument('--models-root', default=os.environ.get(x1_site_evidence.MODELS_ENV, ''))
    parser.add_argument('--rtf-model-root', default=os.environ.get('MULTIDETECT_RTF_MODEL_ROOT', ''))
    parser.add_argument('--previous-package', type=Path, help='optional prior unsigned package for old/new digest table')
    parser.add_argument('--omit-review-request', action='store_true', help='exclude the unsigned review request document')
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
    plan_count = sum(name.startswith('plans/') for name in files)
    print(f'{plan_count} unsigned plans: {args.output.resolve()}')


if __name__ == '__main__':
    main()
