from hashlib import sha256
import json

import pytest

from scripts import x1_long57_transit_audit as audit


@pytest.fixture
def attempt(tmp_path):
    template_bytes = audit.TEMPLATE.read_bytes()
    template = json.loads(template_bytes)
    binding = template['scope']
    pins = template['mc_battery']
    attempt = tmp_path / audit.MC_LONG_RETURN_CASE / 'attempt-01'
    episode_dir = attempt / 'flight/flight/episodes/episode-0000'
    episode_dir.mkdir(parents=True)
    scenario = {
        'mission_first_profile': audit.MC_LONG_RETURN_PROFILE, 'sha256': pins['schedule_sha256'],
        'motion_scope_sha256': binding['scenarios'][audit.MC_LONG_RETURN_CASE],
        'live_evidence': {
            'base_mission_sha256': binding['base_mission_sha256'], 'expected_image_id': binding['image_id'],
            'assumed_bounds_sha256': sha256(template_bytes).hexdigest(),
        },
    }
    result = {
        'contingency_scenario': scenario,
        'prepared': {'world_sha256': binding['world_sha256'], 'dem_sha256': binding['dem_sha256'],
                     'collector': {'seed': pins['seed']}},
    }
    origin = 100_000
    at = pins['at_ms']
    inject = origin + at + 600
    observed = inject + 4000
    peer = {'_source_system': 1, '_source_component': 1}
    frame = {
        'identity': {'image_id': binding['image_id'], 'world_sha256': binding['world_sha256'],
                     'transport': 'isolated-sitl', 'sysid': 1, 'compid': 1},
        'frame_id': 'fault-frame', 'fault_generation': 1, 'timebase': 'px4_hrt',
        'hrt_us': observed * 1000, 'received_us': observed * 1000,
    }
    rows = [
        dict(message_type='scenario_clock_started', origin_boot_ms=origin),
        dict(message_type='LOCAL_POSITION_NED', time_boot_ms=origin + 7980, vx=3, vy=0, vz=4, **peer),
        dict(message_type='GLOBAL_POSITION_INT', time_boot_ms=origin + 8000,
             lat=420152251, lon=-937100000, alt=402230, **peer),
        dict(message_type='scenario_injected', fault='battery_drop', origin_boot_ms=origin,
             scheduled_offset_ms=at, observed_boot_ms=inject, values={'pct': 57}),
        dict(message_type='scenario_observed', fault='battery_drop', observed_boot_ms=observed, observed_value=59),
        dict(message_type='LOCAL_POSITION_NED', time_boot_ms=observed - 1, vx=1, vy=0, vz=0, **peer),
        dict(message_type='GLOBAL_POSITION_INT', time_boot_ms=observed,
             lat=420168200, lon=-937100000, alt=402230, **peer),
        dict(message_type='scenario_visible_pr2a', position_source_us=observed * 1000, frame=frame,
             request_key=['r'], profile_sha256=binding['profile_sha256'], dem_sha256=binding['dem_sha256'],
             scope_sha256=scenario['motion_scope_sha256'], template_sha256=scenario['live_evidence']['assumed_bounds_sha256']),
        dict(message_type='scenario_visible_pr2b', frame_id='fault-frame', request_key=['r'],
             recovery_preview={'h': []}),
    ]
    for row in rows:
        if 'time_boot_ms' in row:
            row['receive_monotonic_ns'] = row['time_boot_ms'] * 1_000_000
    return attempt, result, episode_dir / 'mavlink.jsonl', rows


def write_attempt(attempt, result, mavlink, rows):
    (attempt / 'flight/result.json').write_text(json.dumps(result))
    mavlink.write_text(''.join(json.dumps(row) + '\n' for row in rows))


def test_transit_and_ticket_use_distinct_clocks_and_three_axis_speed(attempt, capsys):
    write_attempt(*attempt)
    audit.main([str(attempt[0])])
    (report,) = json.loads(capsys.readouterr().out)
    assert report['mavlink_sha256'] == sha256(attempt[2].read_bytes()).hexdigest()
    (transit,) = report['transit_at_position_receive']
    assert transit['position_line'] == 3 and transit['velocity_line'] == 2
    assert transit['radius_in_band'] and transit['height_in_band']
    assert transit['speed_upper_mps'] == pytest.approx(5.04)
    assert not transit['return_speed_ok'] and not transit['descent_speed_ok']
    assert report['timing']['ticket_source_delay_ms'] == 4600
    assert report['ticket']['descent_speed_ok'] and not report['ticket']['radius_in_band']
    assert report['recovery_preview'] == {'line': 9, 'home': None, 'land_now': None}


def test_preserves_transit_when_fault_observation_is_absent_and_velocity_is_stale(attempt):
    directory, result, mavlink, rows = attempt
    rows[1]['receive_monotonic_ns'] -= (audit.MAX_AGE_US + 1) * 1000
    write_attempt(directory, result, mavlink, rows[:4])
    report = audit.read_attempt(directory)
    (sample,) = report['transit_at_position_receive']
    assert sample['raw_speed_mps'] == 5 and sample['speed_upper_mps'] is None
    assert not sample['return_speed_ok'] and not sample['descent_speed_ok']
    assert report['timing']['observed_ms'] is None and report['ticket'] is None


def test_refuses_different_schedule(attempt):
    attempt[1]['contingency_scenario']['sha256'] = '0' * 64
    write_attempt(*attempt)
    with pytest.raises(ValueError, match='pinned long-57 scope'):
        audit.read_attempt(attempt[0])
