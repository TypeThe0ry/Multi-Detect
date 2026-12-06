#!/usr/bin/env python3
"""Measure the long-57 departure and first battery ticket from recorded SITL data."""

import argparse
from bisect import bisect_right
from hashlib import sha256
import json
from math import hypot, isfinite
from pathlib import Path

from multidetect.autonomy.x1_sitl_policy import MC_LONG_RETURN_CASE, MC_LONG_RETURN_PROFILE
from multidetect.autonomy.x1_visible_calibration import MAX_AGE_US
from multidetect.sim_teacher.x1_mc_stress import ENTRY_SPEED_MPS, LAND_ENTRY_SPEED_MPS
from multidetect.terrain_dem import load_local_dem_grid

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / 'configs/simulation/x1-assumed-sim-bounds-iowa-mission-first-mc-battery-return-long.json'
DEM = ROOT / 'simulation/terrain/rw_farm_iowa_w6km__clear_noon.dem.json'
PEER = (1, 1)  # Pinned collector PX4 peer.


def _only(rows, description):
    if len(rows) != 1:
        raise ValueError(f'expected one {description}, found {len(rows)}')
    return rows[0]


def _measure(global_row, local_row, hrt_us, received_us, origin, terrain, home, limits):
    line, position = global_row
    north, east = terrain.local_from_wgs84(position['lat'] / 1e7, position['lon'] / 1e7)
    radius = hypot(north - home[0], east - home[1])
    height = position['alt'] / 1000 - home[2]
    radius_min, radius_max = limits['entry_radius_m']
    height_min, height_max = limits['entry_height_above_home_m']
    speed = upper = age = local_line = None
    if local_row is not None:
        local_line, local = local_row
        velocity = [local[f'v{axis}'] for axis in 'xyz']
        if all(isfinite(v) for v in velocity):
            speed = hypot(*velocity)
            boot_age = hrt_us - 1000 * local['time_boot_ms']
            host_age = received_us - local['receive_monotonic_ns'] // 1000
            if 0 <= boot_age <= MAX_AGE_US and 0 <= host_age <= MAX_AGE_US:
                age = max(boot_age, host_age)
                # Mirrors SitlVisibleProvider._position, including vertical velocity.
                upper = speed + 2.0 * age / 1e6
    return {
        'position_line': line, 'velocity_line': local_line,
        'position_offset_ms': position['time_boot_ms'] - origin,
        'radius_m': radius, 'height_m': height, 'raw_speed_mps': speed,
        'local_age_us': age, 'speed_upper_mps': upper,
        'radius_in_band': radius_min <= radius <= radius_max,
        'height_in_band': height_min <= height <= height_max,
        'return_speed_ok': upper is not None and upper <= ENTRY_SPEED_MPS,
        'descent_speed_ok': upper is not None and upper <= LAND_ENTRY_SPEED_MPS,
    }


def read_attempt(attempt, template_path=TEMPLATE, terrain_path=DEM):
    if attempt.parent.name != MC_LONG_RETURN_CASE:
        raise ValueError('expected an original long-57 case attempt directory')
    template_bytes = template_path.read_bytes()
    template = json.loads(template_bytes)
    template_digest = sha256(template_bytes).hexdigest()
    terrain = load_local_dem_grid(terrain_path)
    binding = template['scope']
    scope = template['mc_battery']
    home = scope['home_ne_amsl_m']
    limits = template['mc_continue_speed']['value']
    flight = json.loads((attempt / 'flight/result.json').read_bytes())
    scenario = flight['contingency_scenario']
    prepared = flight['prepared']
    if (scenario['mission_first_profile'] != MC_LONG_RETURN_PROFILE
            or scenario['sha256'] != scope['schedule_sha256']
            or scenario['motion_scope_sha256'] != binding['scenarios'][MC_LONG_RETURN_CASE]
            or prepared['dem_sha256'] != terrain.source_sha256
            or terrain.source_sha256 != binding['dem_sha256']
            or prepared['world_sha256'] != binding['world_sha256']
            or prepared['collector']['seed'] != scope['seed']
            or scenario['live_evidence']['expected_image_id'] != binding['image_id']
            or scenario['live_evidence']['base_mission_sha256'] != binding['base_mission_sha256']
            or scenario['live_evidence']['assumed_bounds_sha256'] != template_digest):
        raise ValueError('flight bindings differ from the pinned long-57 scope')

    path = _only(list(attempt.glob('flight/flight/episodes/*/mavlink.jsonl')), 'episode MAVLink log')
    groups = {kind: [] for kind in (
        'GLOBAL_POSITION_INT', 'LOCAL_POSITION_NED', 'scenario_clock_started', 'scenario_injected',
        'scenario_observed', 'scenario_visible_pr2a', 'scenario_visible_pr2b',
    )}
    digest = sha256()
    with path.open('rb') as stream:
        for line, raw in enumerate(stream, 1):
            digest.update(raw)
            row = json.loads(raw)
            kind = row['message_type']
            if kind not in groups:
                continue
            if kind in ('GLOBAL_POSITION_INT', 'LOCAL_POSITION_NED') and (
                row.get('_source_system'), row.get('_source_component')
            ) != PEER:
                continue
            if kind in ('scenario_injected', 'scenario_observed') and row.get('fault') != 'battery_drop':
                continue
            groups[kind].append((line, row))

    start_line, start = _only(groups['scenario_clock_started'], 'scenario clock origin')
    inject_line, injected = _only(groups['scenario_injected'], 'battery injection')
    event_line, event = (_only(groups['scenario_observed'], 'battery observation')
                         if groups['scenario_observed'] else (None, None))
    origin = start['origin_boot_ms']
    at = injected['scheduled_offset_ms']
    injected_ms = injected['observed_boot_ms'] - origin
    observed_ms = event['observed_boot_ms'] - origin if event else None
    if (at != scope['at_ms'] or injected['origin_boot_ms'] != origin
            or injected['values']['pct'] != template['battery']['value']['fault_floor_pct']
            or not 0 <= at <= injected_ms or not start_line < inject_line
            or (event is not None and (observed_ms < injected_ms or event_line <= inject_line))):
        raise ValueError('battery markers do not match the pinned clock and schedule')

    local_rows = sorted(groups['LOCAL_POSITION_NED'], key=lambda item: item[1]['receive_monotonic_ns'])
    local_times = [row['receive_monotonic_ns'] for _, row in local_rows]

    def local_at(received_ns):
        index = bisect_right(local_times, received_ns)
        return local_rows[index - 1] if index else None

    transit = []
    for item in groups['GLOBAL_POSITION_INT']:
        line, position = item
        if not (start_line < line < inject_line and 0 <= position['time_boot_ms'] - origin < injected_ms):
            continue
        rx = position['receive_monotonic_ns']
        sample = _measure(item, local_at(rx), position['time_boot_ms'] * 1000, rx // 1000,
                          origin, terrain, home, limits)
        transit.append(sample)
    if not transit:
        raise ValueError('no departure positions recorded before battery injection')

    tickets = [item for item in groups['scenario_visible_pr2a']
               if event_line is not None and item[0] > event_line and item[1]['frame']['fault_generation'] == 1]
    actual = ticket_line = None
    preview = {}
    if tickets:
        ticket_line, ticket = tickets[0]
        frame = ticket['frame']
        received_us = frame['received_us']
        identity = frame['identity']
        if (ticket['template_sha256'] != template_digest or ticket['dem_sha256'] != terrain.source_sha256
                or ticket['profile_sha256'] != binding['profile_sha256']
                or ticket['scope_sha256'] != scenario['motion_scope_sha256']
                or identity['image_id'] != binding['image_id'] or identity['transport'] != 'isolated-sitl'
                or identity['world_sha256'] != binding['world_sha256']
                or (identity['sysid'], identity['compid']) != PEER or frame['timebase'] != 'px4_hrt'):
            raise ValueError('ticket scope, DEM, peer or clock does not match the recording')
        position = _only([
            item for item in groups['GLOBAL_POSITION_INT'] if item[0] < ticket_line
            and item[1]['time_boot_ms'] * 1000 == ticket['position_source_us']
            and item[1]['receive_monotonic_ns'] // 1000 <= received_us
        ], 'ticket position')
        actual = _measure(position, local_at(received_us * 1000 + 999), frame['hrt_us'], received_us,
                          origin, terrain, home, limits)
        pr2b = [(line, row['recovery_preview']) for line, row in groups['scenario_visible_pr2b']
                if line > ticket_line and row.get('frame_id') == frame['frame_id']
                and row.get('request_key') == ticket['request_key']]
        if pr2b:
            line, recovery = _only(pr2b, 'PR2b preview for the first battery ticket')
            preview = {'line': line, 'home': recovery.get('l'), 'land_now': recovery.get('n')}
    phase = (scenario.get('visible_evidence_gaps') or {}).get('mc_phase_inputs')
    return {
        'attempt': str(attempt.resolve()), 'mavlink': str(path.resolve()), 'mavlink_sha256': digest.hexdigest(),
        'template_sha256': template_digest, 'schedule_sha256': scope['schedule_sha256'],
        'dem_sha256': terrain.source_sha256, 'limits': {
            'radius_m': limits['entry_radius_m'], 'height_m': limits['entry_height_above_home_m'],
            'return_speed_mps': ENTRY_SPEED_MPS, 'descent_speed_mps': LAND_ENTRY_SPEED_MPS,
        },
        'timing': {
            'origin_boot_ms': origin, 'scheduled_ms': at, 'injected_ms': injected_ms,
            'observed_ms': observed_ms, 'observed_pct': event['observed_value'] if event else None,
            'ticket_source_delay_ms': actual['position_offset_ms'] - at if actual else None,
            'clock_line': start_line, 'injected_line': inject_line, 'observed_line': event_line,
            'ticket_line': ticket_line,
        },
        'ticket': actual, 'recovery_preview': preview, 'recorded_mc_phase_inputs': phase,
        'transit_at_position_receive': transit,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('attempt', nargs='+', type=Path)
    args = parser.parse_args(argv)
    try:
        results = [read_attempt(attempt) for attempt in args.attempt]
        print(json.dumps(results, indent=2, allow_nan=False))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(2, f'{parser.prog}: {exc}\n')


if __name__ == '__main__':
    main()
