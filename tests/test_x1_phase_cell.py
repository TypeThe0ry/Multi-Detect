"""Offline contracts for the isolated phase-cell collector and exact archive replay."""

from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, replace
import fcntl
import json
from math import ceil, exp, hypot
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from multidetect.autonomy.serialization import canonical_sha256
from multidetect.autonomy.x1_request_wire import VisibleTicketFacts, render_x1_request
from multidetect.autonomy.x1_visible_calibration import (
    BatteryReadback, FrameStamp, RawBatterySample, SitlBatteryProducer, SitlIdentity,
)
from scripts import x1_longphase_audit, x1_phase_cell_audit as audit, x1_phase_cell_collect as collect
from scripts import x1_phase_cell_scope as scope_api
from scripts import x1_phase_cell_scenario as scenario_api
from scripts.x1_phase_cell_scenario import PhaseAbort, PhaseCellScenario, StageFrame, reserve_rejection, stage_rejection


def write_json(path, doc):
    path.write_bytes(scope_api.manifest_bytes(doc))
    return path


def write_rows(path, rows):
    path.write_text(''.join(json.dumps(row) + '\n' for row in rows))


def put_plan(inputs, scope, *, code='rtl-r1-h1-v1', native_energy_wh=30):
    evidence = inputs / 'plan-evidence'
    evidence.write_text('synthetic unit-test evidence\n')
    target = dict(radius_m=65, height_m=84, entry_speed_mps=1)
    stage = dict(radius_tolerance_m=2, height_tolerance_m=1, speed_tolerance_mps=0.25,
                 cross_track_m=5, start_along_m=60, loiter_along_m=64, limit_along_m=70,
                 command_speed_mps=1, stage_deadline_s=90, native_time_upper_s=100,
                 native_energy_upper_wh=native_energy_wh)
    plan = dict(schema='x1.phase-cell-plan.v1', scenario_id=scope['scenario_id'], scope_sha256=scope['scope_sha256'],
                cell_id=code, target=target, staging=stage, evidence_sha256=scope_api.digest(evidence.read_bytes()))
    path = write_json(inputs / 'plan.json', plan)
    review = write_json(inputs / 'plan-review.json', dict(schema='x1.phase-cell-plan-review.v1', basis='ASSUMED_SIM',
                        scope='SITL-only', decision='approved', scope_sha256=scope['scope_sha256'],
                        plan_sha256=scope_api.digest(path.read_bytes())))
    return scope_api.check_plan(scope, path, review, evidence)


def test_exact_scope_and_counter_legacy_pins():
    scope = scope_api.checked_scope()
    assert scope['scope_sha256'] == canonical_sha256({k: v for k, v in scope.items() if k != 'scope_sha256'})
    assert [row['cell_id'] for row in scope['cells']] == [
        f'rtl-r{r}-h{h}-v{v}' for r in (1, 2, 3) for h in (1, 2) for v in (1, 2, 3)
    ]
    assert len(scope['land_controls']) == 6 and {row['action'] for row in scope['land_controls']} == {'land-now'}
    kwargs = dict(mode='sim', world=scope_api.pinned.WORLD, image=scope_api.pinned.IMAGE,
                  profile_path=scope_api.AIRFRAME_PATH)
    for profile, pins in scope_api.pinned.MC_BATTERY_SCOPES.items():
        template = (scope_api.ROOT / pins.template).read_bytes()
        assert scope_api.digest(template) == pins.template_sha256, profile
    pinned = scope_api.pinned
    for variant in (None, *pinned.RETASK_EVENT_VARIANTS):
        pins = pinned.retask_event_pins(variant)
        assert scope_api.digest((scope_api.ROOT / pins.bounds).read_bytes()) == pins.template_sha256
    shadow = scope_api.check_counter(scope_api.COUNTER_PATH, scope)
    # The compute line's approval record for the exact manifest bytes is now present.
    assert shadow.review_sha256 is not None and shadow.scope_sha256 == scope['scope_sha256']
    assert shadow.template_sha256 == scope_api.digest(scope_api.SCOPE_PATH.read_bytes())


def test_phase_cell_cli_requires_both_opt_ins(tmp_path, monkeypatch, capsys):
    from scripts.realworld import x1_gpu

    monkeypatch.setattr(x1_gpu, 'select', lambda *a, **kw: pytest.fail('offline CLI attempted GPU selection'))
    assert collect.main(['--list-cells']) == 0
    assert len(json.loads(capsys.readouterr().out)['cells']) == 18
    assert collect.main(['--list-cells', '--scenario-id', scope_api.FULL_SCENARIO]) == 0
    full = json.loads(capsys.readouterr().out)
    assert full['scenario_id'] == scope_api.FULL_SCENARIO and len(full['land_controls']) == 6
    complete = ['--cell-id', 'rtl-r1-h1-v1', '--slot', '0']
    for arg in ['plan', 'review', 'evidence', 'output', 'world-root', 'site-bounds']:
        complete += ['--' + arg, str(tmp_path / arg)]
    monkeypatch.setattr(collect, '_launch', lambda *_: pytest.fail('invalid CLI would reach SITL'))
    for extra in [[], ['--enable-sitl-phase-cell'], ['--scenario-id', scope_api.SCENARIO],
                  ['--scenario-id', scope_api.FULL_SCENARIO],
                  ['--enable-sitl-phase-cell', '--scenario-id', 'mc-battery-drop-return-long-57']]:
        with pytest.raises(SystemExit) as error:
            collect.main([*complete, *extra])
        assert error.value.code == 2
    with pytest.raises(ValueError, match='explicit_scenario_opt_in'):
        PhaseCellScenario(scenario_id=scope_api.SCENARIO, opt_in=False, scope=scope_api.checked_scope(),
                          plan=None, cell=None, provider=None, site=None, package=None, faults=())


GOOD_FRAME = StageFrame(65, 84, 65, 0, 0.9, 1, (4, 3), True, True, True, 57)


@pytest.mark.parametrize('change,reason', [
    ({}, None), ({'speed_upper_mps': 0.2}, 'loiter_transition_removed_target_speed'),
    ({'along_velocity_mps': -1}, 'loiter_transition_removed_target_speed'),
    ({'mode': (6, 0)}, 'airborne_mc_or_auto_loiter_unconfirmed'),
    ({'control_ok': False}, 'airborne_mc_or_auto_loiter_unconfirmed'),
    ({'cross_m': 6}, 'route_fence'), ({'corridor_ok': False}, 'route_fence'),
    ({'geofence_ok': False}, 'geofence'), ({'battery_pct': 56}, 'battery_floor'),
    ({'radius_m': 69}, 'radius_m_miss'), ({'height_m': 87}, 'height_m_miss'),
])
def test_post_loiter_gate(tmp_path, change, reason):
    scope = scope_api.checked_scope()
    plan, cell = put_plan(tmp_path, scope)
    assert stage_rejection(replace(GOOD_FRAME, **change), plan['staging'], cell, plan['target'],
                           floor=57, pad_radius=scope['pad']['radius_m']) == reason


def _stage_hover_model(monkeypatch, *, height_offset=0.384, horizontal_offset=(-0.015, 0.09),
                       position_skew_ms=0, command_height_error=0, initial_ne=(0.003, -0.014)):
    """Synchronous one-pole position controller; no transport, GPU or wall-clock sleep."""
    driver = object.__new__(PhaseCellScenario)
    now = 0.0
    pose = [*initial_ne, -82.976]
    setpoint = pose[:]
    mode = scenario_api.AUTO_LOITER
    rows, native_writes = [], []

    def sleep(period):
        nonlocal now
        now += period
        if mode == scenario_api.OFFBOARD:
            for axis, target in enumerate(setpoint):
                pose[axis] += 0.2 * (target - pose[axis])

    def set_mode(_system, _component, _cmd, _confirm, _base, main, sub, *_params):
        nonlocal mode
        mode = main, sub
        if mode == scenario_api.AUTO_LOITER:
            pose[2] -= command_height_error
        sleep(0.001)

    def set_position(_ms, _system, _component, _frame, _mask, x, y, z, *_rest):
        setpoint[:] = x, y, z

    def monotonic_ns():
        return int(now * 1e9)

    def sample(name, *_args, **_kwargs):
        boot_ms = driver.clock()
        n, e = (x + offset for x, offset in zip(pose, horizontal_offset))
        table = dict(LOCAL_POSITION_NED=dict(x=pose[0], y=pose[1], z=pose[2], vx=0, vy=0, vz=0,
                                            time_boot_ms=boot_ms, receive_monotonic_ns=monotonic_ns()),
                     GLOBAL_POSITION_INT=dict(lat=n * 1e7, lon=e * 1e7,
                                              alt=round((318.23 - pose[2] + height_offset) * 1000),
                                              time_boot_ms=boot_ms + position_skew_ms),
                     HOME_POSITION=dict(x=0.003, y=-0.014, z=0.024),
                     HEARTBEAT=dict(base_mode=128, custom_mode=mode[0] << 16 | mode[1] << 24),
                     EXTENDED_SYS_STATE=dict(vtol_state=3, landed_state=2),
                     BATTERY_STATUS=dict(id=0, fault_bitmask=0, battery_remaining=57))
        return table.get(name)

    monkeypatch.setattr(scenario_api, 'time', SimpleNamespace(monotonic=lambda: now,
                                                             monotonic_ns=monotonic_ns, sleep=sleep))
    driver.clock = lambda: 10_000 + int(now * 1000)
    driver.reader = SimpleNamespace(raise_if_failed=lambda: None, latest_control_state=lambda: SimpleNamespace(
        received_monotonic_ns={'HEARTBEAT': monotonic_ns()}))
    driver._fresh_sample = sample
    driver.check = lambda: None
    driver.direction = (0.8, 0.6)
    driver.target_peer = (1, 1)
    driver.record = rows.append
    driver.route = SimpleNamespace(mav=SimpleNamespace(command_long_send=set_mode,
                                                      set_position_target_local_ned_send=set_position))
    driver.connection = SimpleNamespace(mav=SimpleNamespace(command_long_send=lambda *args: native_writes.append(args)))
    driver.route_gate = SimpleNamespace(owner='native', claim=lambda owner: setattr(driver.route_gate, 'owner', owner))
    driver.dispatched = driver.crossing = driver.full_pack = False
    driver.abort_reason = None
    driver.scope = dict(fault_floor_pct=57, pad=dict(radius_m=15))
    driver.stage = dict(start_along_m=0, loiter_along_m=0, limit_along_m=0, command_speed_mps=0,
                        height_tolerance_m=0.16, radius_tolerance_m=0.82, cross_track_m=0.48,
                        speed_tolerance_mps=1.11, stage_deadline_s=72)
    driver.plan = dict(target=dict(height_m=83, radius_m=0, entry_speed_mps=0), staging=driver.stage)
    driver.cell = dict(action='land-now', height_m=[83], radius_m=[0], entry_speed_mps=[0])
    driver.faults = [SimpleNamespace(at_ms=0, end_ms=100_000)]
    driver.start_fault = lambda _origin: None
    driver.provider = SimpleNamespace(_home=lambda *_: True, home=(0, 0, 318.23), generation=1,
                                      parameters=SimpleNamespace(generation=1, parameter_sha256='synthetic'))
    driver.package = SimpleNamespace(document={'x1_planning': dict(max_distance_from_home_m=1250, corridor={
        f'{axis}_{end}_m': value for axis in ('north', 'east') for end, value in (('min', -10), ('max', 10))})})
    driver.site = SimpleNamespace(terrain=SimpleNamespace(local_from_wgs84=lambda lat, lon: (lat, lon)),
                                  source={'mission_compile_runtime': {'safety_policy': dict(
                                      geofence_center=dict(latitude_deg=0, longitude_deg=0), geofence_radius_m=250,
                                      maximum_relative_altitude_m=145)}})

    def at_command(_origin):
        driver.dispatch_frame_ns = monotonic_ns()
        driver.send_native(1, 1, 176, 0, 1, 4, 6, 0, 0, 0, 0)

    # A blocking ack wait consumes its timeout on the fake clock, like the real transport does.
    driver.native = SimpleNamespace(wait_ack=lambda _command, timeout=0, **_kwargs: (sleep(timeout), {'result': 0})[1])
    driver.dispatch = at_command  # Keep the real write-time gate; omit unrelated reserve evidence here.
    return driver, rows, native_writes


def test_staging_converges_in_gate_datum(monkeypatch):
    driver, rows, sent = _stage_hover_model(monkeypatch)
    original_stage = dict(driver.stage)
    driver.start()
    assert len(sent) == 1
    assert driver.stage == original_stage
    writes = [row for row in rows if row['message_type'] == 'phase_cell_stage_setpoint']
    assert writes and all(abs(row['height_offset_m'] - 0.384) <= 0.0005 for row in writes)
    assert writes[0]['position_ned_m'] == pytest.approx((0.015, -0.09, -82.616), abs=0.0005)
    feedforward_last = tuple(
        p - c for p, c in zip(writes[-1]['position_ned_m'], writes[-1]['integral_correction_ned_m'])
    )
    assert feedforward_last == pytest.approx((0.015, -0.09, -82.616), abs=0.0005)
    assert writes[-1]['integral_bound_m'] == scenario_api.STAGING_INTEGRAL_BOUND_M
    assert abs(writes[-1]['integral_height_z_m']) < 0.01
    assert len({row['local_boot_ms'] for row in writes}) > 1
    assert writes[-1]['offset_bound_m'] == 1
    loiter = next(row for row in rows if row.get('mode') == list(scenario_api.AUTO_LOITER))['frame']
    assert abs(loiter['height_m'] - 83) <= 0.16
    assert hypot(loiter['along_m'], loiter['cross_m']) == pytest.approx(loiter['radius_m'])
    assert loiter['radius_m'] < 0.06


@pytest.mark.parametrize(('kwargs', 'reason'), [
    ({'height_offset': 1.01}, 'staging_datum_offset_exceeds_bound'),
    ({'height_offset': -1.01}, 'staging_datum_offset_exceeds_bound'),
    ({'horizontal_offset': (0.7, 0.8), 'initial_ne': (-0.7, -0.8)}, 'staging_datum_offset_exceeds_bound'),
    ({'position_skew_ms': 51}, 'staging_datum_position_skew'),
])
def test_staging_rejects_unbounded_correction(monkeypatch, kwargs, reason):
    driver, rows, sent = _stage_hover_model(monkeypatch, **kwargs)
    with pytest.raises(PhaseAbort, match=reason):
        driver.start()
    assert not sent
    assert [row['message_type'] for row in rows] == [
        'scenario_clock_started', 'phase_cell_heartbeat_interval_request', 'phase_cell_stage_datum_rejected', 'phase_cell_abort',
    ]
    assert rows[-2]['reason'] == rows[-1]['reason'] == reason


def test_staging_correction_does_not_relax_native_entry_gate(monkeypatch):
    driver, rows, sent = _stage_hover_model(monkeypatch, command_height_error=0.34)
    with pytest.raises(PhaseAbort, match='height_m_miss'):
        driver.start()
    assert any(row['message_type'] == 'phase_cell_stage_setpoint' for row in rows)
    assert not sent and not driver.dispatched


@pytest.mark.parametrize('speed', [-2, 5])
def test_staging_crossing_uses_signed_velocity_and_corrected_z(monkeypatch, speed):
    driver, rows, _ = _stage_hover_model(monkeypatch)
    _, datum = driver.read_staging_frame()
    sends = []
    driver.route.mav.set_position_target_local_ned_send = lambda *args: sends.append(args)
    driver.send_setpoint(datum, 0, speed)
    (_, _, _, coordinate_frame, mask, _, _, z, vx, vy, vz, *_) = sends[0]
    assert coordinate_frame == 1
    assert mask & 63 == (1 | 2 | 32)  # Ignore XY position and VZ, not Z or XY velocity.
    assert (z, vx, vy, vz) == pytest.approx((-82.616, speed * 0.8, speed * 0.6, 0))
    assert rows[-1]['command_speed_mps'] == speed


def _stage_hover_with_stream_ages(monkeypatch, *, age_ms_at, stage_deadline_s=72):
    """Wrap _stage_hover_model with per-stream receive timestamps and real bound checks."""
    driver, rows, sent = _stage_hover_model(monkeypatch)
    driver.stage['stage_deadline_s'] = stage_deadline_s
    base_sample = driver._fresh_sample
    bounds = dict(scenario_api.CONTROL_STREAM_BOUNDS_MS)
    call_count = {'send_native': 0}

    def state_now():
        now_ns = scenario_api.time.monotonic_ns()
        now_s = scenario_api.time.monotonic()
        received = {}
        for name in bounds:
            age_ms = age_ms_at(name, now_s, call_count['send_native'])
            if age_ms is not None:
                received[name] = now_ns - int(round(age_ms * 1_000_000))
        return SimpleNamespace(received_monotonic_ns=received)

    def fresh_sample(name, max_age_ms=1500, *, state=None, now_ns=None):
        if state is None:
            state = state_now()
        if now_ns is None:
            now_ns = scenario_api.time.monotonic_ns()
        received = state.received_monotonic_ns.get(name)
        if received is None or not 0 <= now_ns - received <= max_age_ms * 1_000_000:
            return None
        row = base_sample(name)
        if row is None:
            return None
        return {**row, 'receive_monotonic_ns': received}

    driver.reader = SimpleNamespace(raise_if_failed=lambda: None, latest_control_state=state_now)
    driver._fresh_sample = fresh_sample
    orig_dispatch = driver.dispatch

    def tracked_dispatch(origin):
        call_count['send_native'] += 1
        return orig_dispatch(origin)

    driver.dispatch = tracked_dispatch
    return driver, rows, sent


def test_staging_survives_transient_stale_stream_and_records_ages(monkeypatch):
    def age_ms_at(name, now_s, _in_native):
        # Transient 0.25 s HEARTBEAT overrun (1550 ms vs 1500 ms bound) mid-staging.
        if name == 'HEARTBEAT' and 1.2 <= now_s < 1.45:
            return 1550.0
        return {'LOCAL_POSITION_NED': 20.0, 'GLOBAL_POSITION_INT': 22.0, 'HOME_POSITION': 400.0,
                'HEARTBEAT': 300.0, 'EXTENDED_SYS_STATE': 110.0, 'BATTERY_STATUS': 105.0}[name]

    driver, rows, sent = _stage_hover_with_stream_ages(monkeypatch, age_ms_at=age_ms_at)
    driver.start()
    assert len(sent) == 1
    expected_streams = {name for name, _ in scenario_api.CONTROL_STREAM_BOUNDS_MS}
    stale_rows = [row for row in rows if row['message_type'] == 'phase_cell_stage_stale']
    assert len(stale_rows) >= 4
    assert all(row['stale_stream'] == 'HEARTBEAT' and row['stale_bound_ms'] == 1500
               and row['stale_age_ms'] == pytest.approx(1550.0, abs=0.1)
               and row['stale_budget_s'] == scenario_api.STAGING_STALE_BUDGET_S
               and set(row['stream_ages_ms']) == expected_streams for row in stale_rows)
    setpoints = [row for row in rows if row['message_type'] == 'phase_cell_stage_setpoint']
    held = [row for row in setpoints if row.get('stale_hold')]
    # Setpoints keep streaming while an OFFBOARD-phase read is stale (the confirm phase of the AUTO.LOITER hand-over
    # needs none), so every held setpoint matches a stale mark but not every stale mark needs a setpoint.
    assert held and len(held) <= len(stale_rows)
    assert all(set(row['stream_ages_ms']) == expected_streams for row in setpoints)
    for kind in ('phase_cell_stage_mode_send', 'phase_cell_stage_mode_confirmed', 'phase_cell_native_write'):
        marked = [row for row in rows if row['message_type'] == kind]
        assert marked and all(set(row['stream_ages_ms']) == expected_streams for row in marked)
    write, = (row for row in rows if row['message_type'] == 'phase_cell_native_write')
    for name, bound in scenario_api.CONTROL_STREAM_BOUNDS_MS:
        assert 0 <= write['stream_ages_ms'][name] <= bound


@pytest.mark.parametrize(('stream', 'stale_age_ms', 'bound_ms'), [
    ('HEARTBEAT', 1650.0, 1500),
    ('BATTERY_STATUS', 550.0, 500.0),
])
def test_staging_aborts_when_staleness_exceeds_budget(monkeypatch, stream, stale_age_ms, bound_ms):
    def age_ms_at(name, now_s, _in_native):
        if name == stream and now_s >= 1.2:
            return stale_age_ms
        return 25.0

    driver, rows, sent = _stage_hover_with_stream_ages(monkeypatch, age_ms_at=age_ms_at)
    with pytest.raises(PhaseAbort, match=f'^stale_control_frame:{stream}$'):
        driver.start()
    assert not sent and not driver.dispatched
    abort, = (row for row in rows if row['message_type'] == 'phase_cell_abort')
    assert abort['reason'] == f'stale_control_frame:{stream}'
    assert abort['stale_stream'] == stream
    assert abort['stale_age_ms'] == pytest.approx(stale_age_ms, abs=0.1)
    assert abort['stale_bound_ms'] == bound_ms
    assert abort['stale_duration_s'] >= scenario_api.STAGING_STALE_BUDGET_S
    assert abort['stale_budget_s'] == scenario_api.STAGING_STALE_BUDGET_S
    assert set(abort['stream_ages_ms']) == {name for name, _ in scenario_api.CONTROL_STREAM_BOUNDS_MS}
    assert any(row['message_type'] == 'phase_cell_stage_stale' for row in rows)


def test_staging_aborts_with_stale_stream_at_staging_deadline(monkeypatch):
    def age_ms_at(name, now_s, _in_native):
        # Go stale 0.4 s before the 2.0 s staging deadline (below STAGING_STALE_BUDGET_S).
        if name == 'HOME_POSITION' and now_s >= 1.6:
            return 3200.0
        return 25.0

    driver, rows, sent = _stage_hover_with_stream_ages(monkeypatch, age_ms_at=age_ms_at, stage_deadline_s=2.0)
    # Prevent early convergence so the loop reaches the staging deadline while stale.
    driver.stage['height_tolerance_m'] = 1e-6
    with pytest.raises(PhaseAbort, match=r'^stale_control_frame:HOME_POSITION$'):
        driver.start()
    assert not sent and not driver.dispatched
    abort, = (row for row in rows if row['message_type'] == 'phase_cell_abort')
    assert abort['stale_stream'] == 'HOME_POSITION'
    assert abort['stale_age_ms'] == pytest.approx(3200.0, abs=0.1)
    assert abort['stale_bound_ms'] == 3000
    assert abort['staging_deadline_reached'] is True
    assert abort['stale_duration_s'] < scenario_api.STAGING_STALE_BUDGET_S


@pytest.mark.parametrize(('stream', 'stale_age_ms', 'bound_ms'), [
    ('BATTERY_STATUS', 501.0, 500.0),
    ('HEARTBEAT', 1501.0, 1500),
    ('HOME_POSITION', 3001.0, 3000),
])
def test_native_command_frame_remains_strict_single_shot_fail_closed(monkeypatch, stream, stale_age_ms, bound_ms):
    def age_ms_at(name, _now_s, in_native):
        if in_native and name == stream:
            return stale_age_ms
        return 20.0

    driver, rows, sent = _stage_hover_with_stream_ages(monkeypatch, age_ms_at=age_ms_at)
    with pytest.raises(PhaseAbort, match=f'^stale_control_frame:{stream}$'):
        driver.start()
    assert not sent and not driver.dispatched
    # No transient retry occurred at the native command write.
    assert not any(row['message_type'] == 'phase_cell_stage_stale' for row in rows)
    assert not any(row['message_type'] == 'phase_cell_native_write' for row in rows)
    abort, = (row for row in rows if row['message_type'] == 'phase_cell_abort')
    assert abort['stale_stream'] == stream
    assert abort['stale_age_ms'] == pytest.approx(stale_age_ms, abs=0.1)
    assert abort['stale_bound_ms'] == bound_ms
    assert set(abort['stream_ages_ms']) == {name for name, _ in scenario_api.CONTROL_STREAM_BOUNDS_MS}


def test_staging_survives_transient_stale_during_loiter_confirmation(monkeypatch):
    loiter_checks = {'n': 0}
    base_driver, rows, sent = _stage_hover_with_stream_ages(
        monkeypatch,
        age_ms_at=lambda name, _now_s, _in_native: (
            1560.0 if name == 'HEARTBEAT' and 1 <= loiter_checks['n'] <= 3 else 20.0
        ),
    )
    orig_stage_mode = base_driver.stage_mode

    def wrapped_stage_mode(mode, previous, *, hold=None, datum=None):
        if mode == scenario_api.AUTO_LOITER:
            orig_read = base_driver._read_control_frame

            def counted_read(**kw):
                loiter_checks['n'] += 1
                return orig_read(**kw)

            monkeypatch.setattr(base_driver, '_read_control_frame', counted_read)
        return orig_stage_mode(mode, previous, hold=hold, datum=datum)

    monkeypatch.setattr(base_driver, 'stage_mode', wrapped_stage_mode)
    base_driver.start()
    assert len(sent) == 1
    stale_loiter = [row for row in rows if row['message_type'] == 'phase_cell_stage_stale'
                    and row['phase'] == 'stage_mode_confirm']
    assert len(stale_loiter) == 3
    assert all(row['stale_stream'] == 'HEARTBEAT' for row in stale_loiter)


def test_dispatch_final_entry_check_remains_strict_single_shot_fail_closed(monkeypatch):
    driver, rows, sent = _stage_hover_with_stream_ages(
        monkeypatch,
        age_ms_at=lambda name, _now_s, _in_native: 510.0 if name == 'LOCAL_POSITION_NED' else 20.0,
    )
    driver.route_gate = SimpleNamespace(owner=None, claim=lambda owner: setattr(driver.route_gate, 'owner', owner))
    driver.dispatch = PhaseCellScenario.dispatch.__get__(driver, PhaseCellScenario)
    with pytest.raises(PhaseAbort, match=r'^stale_control_frame:LOCAL_POSITION_NED$'):
        driver.dispatch(10_000)
    assert not sent and not driver.dispatched
    assert not any(row['message_type'] == 'phase_cell_stage_stale' for row in rows)
    abort, = (row for row in rows if row['message_type'] == 'phase_cell_abort')
    assert abort['stale_stream'] == 'LOCAL_POSITION_NED'
    assert abort['stale_age_ms'] == pytest.approx(510.0, abs=0.1)
    assert abort['stale_bound_ms'] == 500.0


def test_control_stream_bounds_unchanged():
    assert dict(scenario_api.CONTROL_STREAM_BOUNDS_MS) == {
        'LOCAL_POSITION_NED': 500.0,
        'GLOBAL_POSITION_INT': 500.0,
        'HOME_POSITION': 3000,
        'HEARTBEAT': 1500,
        'EXTENDED_SYS_STATE': 1500,
        'BATTERY_STATUS': 500.0,
    }


def test_reserves_are_independent_and_shadow_only_debits(tmp_path):
    plan, _ = put_plan(tmp_path, scope_api.checked_scope())
    budget = dict(time_s=1000, reserve_time_s=120, energy_wh=97.68, reserve_energy_wh=19.536)
    kwargs = dict(stage=plan['staging'], budget=budget, elapsed_s=780, counter_used_wh=1, battery_lower_wh=51)
    assert reserve_rejection(**kwargs) is None
    assert reserve_rejection(**{**kwargs, 'elapsed_s': 781}) == 'time_reserve'
    assert reserve_rejection(**{**kwargs, 'counter_used_wh': 2}) == 'energy_reserve'
    assert reserve_rejection(**{**kwargs, 'counter_used_wh': -5}) == 'reserve_inputs_unverified'


def test_battery_sufficiency_is_exclusive_to_full_pack_and_keeps_quoted_time():
    scope = scope_api.checked_scope(scenario_id=scope_api.FULL_SCENARIO)
    legacy = scope_api.checked_scope()
    kwargs = dict(stage=dict(native_energy_upper_wh=78.269, native_time_upper_s=225),
                  budget=dict(energy_wh=97.68, reserve_energy_wh=19.536, time_s=1000, reserve_time_s=120),
                  elapsed_s=655, counter_used_wh=20, battery_lower_wh=87.057)
    assert reserve_rejection(**kwargs, scope=scope) is None
    for lower in (87.056, 87.055):
        assert reserve_rejection(**{**kwargs, 'battery_lower_wh': lower}, scope=scope) == 'energy_reserve'
    assert reserve_rejection(**{**kwargs, 'elapsed_s': 655.001}, scope=scope) == 'time_reserve'
    assert reserve_rejection(**{**kwargs, 'counter_used_wh': None}, scope=scope) == 'reserve_inputs_unverified'
    assert 'measurement_energy_gate' not in legacy
    for other in (legacy, {**scope, 'scenario_id': scope_api.SCENARIO}, {**scope, 'scenario_id': 'other'}):
        assert reserve_rejection(**kwargs, scope=other) == 'energy_reserve'


@pytest.mark.parametrize(('mode', 'age_ns', 'expected'), [
    ((4, 3), 1, None), ((6, 0), 1, 'entry_mode_or_fault_generation_changed'),
    ((4, 3), 501_000_000, 'entry_proof_stale_at_dispatch'),
])
def test_one_shot_transport_gate(tmp_path, mode, age_ns, expected):
    driver = object.__new__(PhaseCellScenario)
    sent, rows = [], []
    driver.route_gate = SimpleNamespace(owner='native', claim=lambda _: None)
    driver.dispatched = False
    driver.full_pack = False
    driver.dispatch_frame_ns = 1_000_000_000
    driver.scope = scope_api.checked_scope()
    driver.plan, driver.cell = put_plan(tmp_path, driver.scope)
    driver.stage = driver.plan['staging']
    driver.provider = SimpleNamespace(parameters=SimpleNamespace(generation=1))
    driver.read_frame = lambda **_: (replace(GOOD_FRAME, mode=mode), None, driver.dispatch_frame_ns + age_ns, None, None)
    driver.record = rows.append
    driver.connection = SimpleNamespace(mav=SimpleNamespace(command_long_send=lambda *args: sent.append(args)))
    command = (1, 1, 20, 0, *([0] * 7))
    if expected:
        with pytest.raises(PhaseAbort, match=expected):
            driver.send_native(*command)
        assert rows[0]['reason'] == expected and sent == []
    else:
        driver.send_native(*command)
        with pytest.raises(PhaseAbort, match='route_ownership_unavailable'):
            driver.send_native(*command)
        assert sent == [command]


def synthetic_attempt(root, *, full=False):
    scenario_id = scope_api.FULL_SCENARIO if full else scope_api.SCENARIO
    scope = scope_api.checked_scope(scenario_id=scenario_id)
    inputs = root / 'inputs'
    inputs.mkdir()
    episode = root / 'flight/episodes/episode-0000-cpu'
    episode.mkdir(parents=True)
    plan, cell = put_plan(inputs, scope, native_energy_wh=78.269 if full else 30)
    (inputs / 'scope.json').write_bytes(scope_api.SCOPE_PATHS[scenario_id].read_bytes())
    (inputs / 'counter.json').write_bytes(scope_api.COUNTER_PATHS[scenario_id].read_bytes())
    # Use the real pinned bytes for inputs, never have the verifier skip a pin.
    if 'MULTIDETECT_RTF_WORLD_ROOT' not in os.environ:
        pytest.skip('MULTIDETECT_RTF_WORLD_ROOT is not set')
    world = Path(os.environ['MULTIDETECT_RTF_WORLD_ROOT']) / (scope['world'] + '.sdf')
    base = scope_api.ROOT
    config = base / 'configs/scenarios/realworld/delta_tailsitter_gimbal_cam'
    stem = config / scope['world']
    from scripts.collect_sim_teacher_episodes import _scenario_channels
    from scripts.realworld.long_range_flight import sidecar_path

    scenario = stem.with_suffix('.scenario.json')
    runtime, truth_channel = _scenario_channels(scenario)
    legacy = scope_api.LEGACY
    for name, path in {'scenario.json': scenario, 'runtime.json': runtime, 'truth.json': truth_channel,
                       'site.json': sidecar_path(scenario), 'world.sdf': world,
                       'dem.json': base / 'simulation/terrain' / (scope['world'] + '.dem.json'),
                       'package.json': base / legacy.package, 'schedule.json': scope_api.schedule_path(scope),
                       'long57-template.json': base / legacy.template, 'airframe.json': scope_api.AIRFRAME_PATH}.items():
        (inputs / name).write_bytes(path.read_bytes())
    survey = write_json(inputs / 'iowa.site-bounds.json', {'dem_sha256': scope['dem_sha256']})
    write_json(inputs / 'iowa.provenance.json', dict(world_sha256=scope['world_sha256'], dem_sha256=scope['dem_sha256'],
                                                    bounds_sha256=scope_api.digest(survey.read_bytes())))
    write_json(inputs / 'source.json', dict(revision='1' * 40, files=dict.fromkeys(scope_api.SOURCE_FILES, '2' * 64)))
    container_id, px4_boot, parameter = 'c' * 64, '1:12345', 'a' * 64
    epoch = f'{container_id}/{px4_boot}'
    container_boot = f'{container_id}/2026-12-06T00:00:00Z'
    boot = scope_api.digest(epoch.encode())
    offset = 100_000_000
    contact_us, settle_us = 52_000_000, 57_000_000
    hrt_frame = 45_020_000
    frame_id = str((hrt_frame + offset) * 1000)
    send_ns = int(frame_id) + 1_000_000
    hrt_pre, arm = 100_000, 3_000_000
    rows, raw_truth = [], []

    def event(kind, **data):
        rows.append(dict(message_type=kind, **data))

    event('collector_container_started', container='synthetic', container_id=container_id,
          image=scope['image_id'], requested_image=scope['image_id'])
    event('scenario_visible_provider', basis='ASSUMED_SIM', status='bound', parameter_sha256=parameter,
          image_id=scope['image_id'], world_sha256=scope['world_sha256'],
          model_sha256='a' * 64, bridge_sha256='b' * 64)
    event('scenario_visible_truth_poll', event='started', thread=dict(container_id=container_id))
    event('scenario_visible_truth_poll', event='stream_window', thread=dict(container_id=container_id),
          boot=px4_boot)
    for i, hrt in enumerate(range(hrt_pre, settle_us + 1, 50_000), 1):
        ground = hrt < arm or hrt >= contact_us
        pose = dict(ref_alt=318.23, ref_lat=42.0, ref_lon=-93.0, x=0.0, y=0.0,
                    z=0.0 if ground else -0.31, vx=0.0, vy=0.0, vz=0.0,
                    xy_reset_counter=0, z_reset_counter=0, vxy_reset_counter=0, vz_reset_counter=0)
        raw_truth.append(dict(received_us=hrt + offset, notification=i, row=dict(timestamp=hrt, **pose)))
        event('scenario_visible_truth_sample', basis='ASSUMED_SIM', hrt_us=hrt, received_us=hrt + offset,
              process_boot_sha256=boot, **pose)
        event('EXTENDED_SYS_STATE', _source_system=1, _source_component=1, landed_state=1 if ground else 2,
              vtol_state=3, receive_monotonic_ns=(hrt + offset) * 1000)
    write_rows(root / 'truth.jsonl', raw_truth)
    bursts, before = [], None
    for hrt in [hrt_pre, arm, *range(arm + 20_000, settle_us + 1, 20_000)]:
        status = [hrt, 1, 0] if hrt == hrt_pre else [hrt, 2, arm]
        bursts.append(dict(process_boot_sha256=boot, end_us=offset + hrt, vehicle_before=before,
                           vehicle_after=status, samples=[] if hrt <= arm else [[hrt, [550] * 4]]))
        before = status
    write_rows(root / 'esc.jsonl', bursts)
    from multidetect.sim_teacher.x1_sitl_electrical_counter import ElectricalCounter, EscSample
    counter = ElectricalCounter()
    for burst in bursts:
        counter.update(epoch, burst['vehicle_after'], [EscSample(t, tuple(s)) for t, s in burst['samples']], burst['end_us'])
        if burst['vehicle_after'][0] == hrt_frame:
            break
    reading = counter.reading(hrt_frame, hrt_frame + offset)
    assert reading is not None
    init = {}
    frame = GOOD_FRAME
    b = (55, 56)
    generation = int(not full)
    if full:
        parameters = BatteryReadback(0, parameter, 1800, 50, 6600, 4, 3.6, 4.05, True, True, True)
        identity = SitlIdentity(scope['image_id'], scope['px4_commit'], scope['world_sha256'], 'a' * 64,
                                'b' * 64, 'isolated-sitl', 'synthetic', container_boot, 1, 1)
        sample = RawBatterySample(identity, hrt_frame, hrt_frame + offset, hrt_frame, 0, 'px4_hrt',
                                  0, parameter, 0, container_boot + '/episode-arm', 16.15, 0.002, 0,
                                  hrt_frame, 0, 1, 0, True, False, True)
        stamp = FrameStamp(identity, frame_id, hrt_frame, hrt_frame + offset, 0, parameter, 0)
        b = SitlBatteryProducer(identity, container_boot + '/episode-arm').produce(stamp, parameters, sample).b
        init = dict(battery_readback=asdict(parameters), generation=0, initial_battery_pct=100,
                    battery_wire_ns=(hrt_pre + offset) * 1000)
        frame = replace(GOOD_FRAME, battery_pct=97)
    event('phase_cell_prearm', parameters=scope['parameters'], peer=[1, 1], scope_sha256=scope['scope_sha256'],
          px4_revision=scope['px4_commit'], boot_sha256=boot,
          identity_boot_sha256=scope_api.digest(container_boot.encode()), truth_hrt_us=hrt_pre,
          receive_monotonic_ns=(hrt_pre + offset + 10_000) * 1000, **init)
    if not full:
        event('scenario_injected', scheduled_offset_ms=40000, observed_boot_ms=41000, origin_boot_ms=1000,
              applied={'floor_pct': 57, 'drain_s': 1})
        event('phase_cell_fault_observed', generation=1, battery_pct=57, parameter_sha256=parameter)
    event('phase_cell_stage_mode_confirmed', mode=[4, 3], heartbeat_ns=int(frame_id) - 1)
    event('phase_cell_decision', frame=asdict(frame), frame_id=frame_id, cell_id=plan['cell_id'],
          allowed=True, reason=None, action='return', origin_boot_ms=1000, elapsed_s=hrt_frame / 1e6,
          battery_lower_wh=b[0], counter_used_wh=reading.used_wh_upper)
    request = render_x1_request(task='CPU synthetic', base_request={'request_id': frame_id},
                               wire=VisibleTicketFacts(b=b, q=(19.536, 120)))
    event('phase_cell_wire_v2', frame_id=frame_id, request=dict(request.request), gaps={'l': ['measurement_only']})
    event('collector_route_superseded', owner='native', phase='phase_cell', receive_monotonic_ns=int(frame_id) + 1)
    if full:
        event('phase_cell_precommand_reserve', frame_id=str(send_ns), frame=asdict(frame),
              frame_hrt_us=hrt_frame, parameter_sha256=parameter, generation=0, battery=asdict(sample),
              battery_wh=b, counter=asdict(reading), elapsed_s=hrt_frame / 1e6,
              allowed=True, reason=None, receive_monotonic_ns=send_ns)
    event('scenario_native_command', sent_monotonic_ns=send_ns, ack_result=0, mode_before=[4, 3],
          action='return', command=20, params=[0] * 7, expected_mode=[4, 5], ack_monotonic_ns=send_ns + 1)
    event('scenario_native_handoff', status='confirmed', action='return', command=20, expected_mode=[4, 5],
          sent_monotonic_ns=send_ns, ack_monotonic_ns=send_ns + 1, receive_monotonic_ns=send_ns + 2)
    event('phase_cell_settle', start_boot_ms=contact_us // 1000, end_boot_ms=settle_us // 1000,
          start_ns=(offset + contact_us) * 1000, end_ns=(offset + settle_us) * 1000)
    prearm_counter = scope_api.check_counter(scope_api.COUNTER_PATHS[scenario_id], scope)
    event('scenario_sitl_electrical_counter', status='bound', basis='ASSUMED_SIM', scope='SITL-only', applies=False,
          frame_id=frame_id, bounds_sha256=prearm_counter.sha256, review_sha256=None, generation=generation,
          parameter_sha256=parameter, frame_received_us=hrt_frame + offset, frame_hrt_us=hrt_frame,
          raw_voltage_v=sample.voltage_v if full else 15.4, raw_voltage_source_us=hrt_frame, counter=asdict(reading))
    write_rows(episode / 'mavlink.jsonl', rows)
    landing = dict(status='landed', method='native_return', landed_state=1, vtol_state=3)
    return scope, cell, landing


@pytest.mark.parametrize('full', [False, True])
def test_synthetic_collection_round_trips_to_cli(tmp_path, capsys, full):
    scope, cell, landing = synthetic_attempt(tmp_path, full=full)
    _, result = collect.finalize(tmp_path, scope, cell, landing, None)
    assert result['status'] == 'collected', result['reason']
    assert result['contact']['state'] == 'certified'
    x1_longphase_audit.main([str(tmp_path), '--phase-cell'])
    out, = json.loads(capsys.readouterr().out)['attempts']
    assert out['energy']['state'] == 'unknown', out['energy']
    assert not any(key.endswith(('_hj', '_wh')) or key == 'peak_pack_power_upper_w' for key in out['energy'])
    assert out['coverage'] == 'unknown' and out['reason'] == 'counter_review_pending'
    assert 'rtl_phases' not in out['energy']
    with (tmp_path / 'truth.jsonl').open('a') as stream:
        stream.write('{}\n')
    with pytest.raises(ValueError, match='artifact_binding_mismatch:truth.jsonl'):
        audit.audit_attempt(tmp_path)


@pytest.mark.parametrize(('tamper', 'clause'), [
    ('below_floor', 'reserve_rejection'),
    ('stale_voltage', 'battery_unavailable'),
    ('missing_counter', 'counter_missing'),
])
def test_offline_rederives_battery_sufficiency_at_command_write(tmp_path, tamper, clause):
    scope, cell, landing = synthetic_attempt(tmp_path, full=True)
    mavlink, = tmp_path.glob('flight/episodes/*/mavlink.jsonl')
    rows = [json.loads(line) for line in mavlink.read_text().splitlines()]
    last, = (row for row in rows if row['message_type'] == 'phase_cell_precommand_reserve')
    if tamper == 'below_floor':
        last['counter']['used_hj_upper'] = ceil((last['battery_wh'][0] - 67.056) * 36)
    elif tamper == 'stale_voltage':
        last['battery']['source_us'] -= 501_000
    else:
        del last['counter']
    assert last['allowed'] is True
    write_rows(mavlink, rows)
    _, result = collect.finalize(tmp_path, scope, cell, landing, None)
    assert result['status'] == 'aborted'
    assert result['reason'] == f'archive_verification_failed:phase_cell_precommand_reserve_unproven:{clause}'


def test_reviewed_hrt_brackets_require_real_archived_ulog_endpoints(tmp_path, capsys):
    import struct
    from scripts.analyze_px4_ulog import HEADER_SIZE, MAGIC

    scope, cell, landing = synthetic_attempt(tmp_path)
    boundaries = {'cruise': [46_000_000, 46_020_000], 'braking': [48_000_000, 48_020_000],
                  'terminal': [50_000_000, 50_020_000]}

    def record(kind, payload):
        return struct.pack('<Hc', len(payload), kind) + payload

    raw = bytearray(MAGIC.ljust(HEADER_SIZE, b'\x00'))
    for index, topic in enumerate(sorted(audit.ULOG_TOPICS)):
        raw.extend(record(b'F', f'{topic}:uint64_t timestamp;'.encode()))
        raw.extend(record(b'A', struct.pack('<BH', 0, index) + topic.encode()))
        for timestamp in (t for edge in boundaries.values() for t in edge):
            raw.extend(record(b'D', struct.pack('<HQ', index, timestamp)))
    ulog = tmp_path / 'flight/episodes/episode-0000-cpu/flight.ulg'
    ulog.write_bytes(raw)
    _, result = collect.finalize(tmp_path, scope, cell, landing, None)
    assert result['status'] == 'collected', result['reason']
    observations = write_json(tmp_path / 'observations.json', boundaries)
    x1_longphase_audit.main([str(tmp_path), '--phase-cell', '--ulog', str(ulog),
                            '--record-phase-observations', str(observations)])
    out, = json.loads(capsys.readouterr().out)['attempts']
    assert (tmp_path / 'phase-windows.json').is_file()
    assert out['energy']['rtl_phases']['state'] == 'observed_path_only'
    assert out['coverage'] == 'unknown' and out['reason'] == 'counter_review_pending'
    windows_path = tmp_path / 'phase-windows.json'
    windows = json.loads(windows_path.read_bytes())
    windows['boundaries_hrt_us']['cruise'][0] += 1
    write_json(windows_path, windows)
    with pytest.raises(ValueError, match='annotation_needs_ulog_hrt_bracket:cruise'):
        audit.audit_attempt(tmp_path, phase_windows=windows_path, ulog=ulog)


def test_offline_prepare_preserves_owned_iowa_configuration(tmp_path, monkeypatch):
    if 'MULTIDETECT_RTF_WORLD_ROOT' not in os.environ:
        pytest.skip('MULTIDETECT_RTF_WORLD_ROOT is not set')
    from scripts import run_x1_autonomy_demo as demo
    from scripts.realworld import x1_gpu

    monkeypatch.setattr(x1_gpu, 'select', lambda *a, **kw: pytest.fail('offline prepare attempted GPU selection'))
    scope = scope_api.checked_scope()
    monkeypatch.setattr(demo, '_verified_site_bounds', lambda *_: {
        'dem_sha256': scope['dem_sha256'], 'obstacle_coverage': [-1200, 1200, -1200, 1200, 200, 500],
        'obstacles': [],
    })
    inputs = tmp_path / 'inputs'
    inputs.mkdir()
    plan, cell = put_plan(inputs, scope)
    bounds = write_json(inputs / 'iowa.site-bounds.json', {})
    receipt = write_json(inputs / 'iowa.provenance.json', {})
    args = SimpleNamespace(slot=7, scenario_id=scope_api.SCENARIO, enable_sitl_phase_cell=True)
    counter = scope_api.check_counter(scope_api.COUNTER_PATH, scope)
    cfg, mission, policy, scenario = collect._prepare_live(args, tmp_path, scope, plan, cell, counter, bounds, receipt)
    assert cfg.attach_container is None and cfg.steps_per_episode == 0
    assert (cfg.image, cfg.px4_profile, cfg.seed, cfg.takeoff_altitude_m) == (scope['image_id'], 'pinned', 91000, 84)
    assert cfg.keep_px4_ulog and not cfg.compress_mavlink
    assert mission['targets'] == [] and policy.vtol_hover_mission
    assert scenario.faults[0].at_ms == scope['inherited_physical_inputs']['at_ms']


@pytest.mark.parametrize('blocked', [None, 'gpu', 'lease', 'admission'])
def test_live_collector_binds_owned_gpu_iowa_configuration_and_admission(tmp_path, monkeypatch, blocked):
    world_root = os.environ.get('MULTIDETECT_RTF_WORLD_ROOT')
    if world_root is None:
        pytest.skip('MULTIDETECT_RTF_WORLD_ROOT is not set')
    from scripts import collect_sim_teacher_episodes as runner, run_x1_autonomy_demo as demo, sitl_lock
    from scripts.realworld import collection_guard, long_range_flight, x1_gpu, x1_lock, x1_resume

    scope = scope_api.checked_scope(scenario_id=scope_api.FULL_SCENARIO)
    image = scope['image_id']
    lock_root = tmp_path / 'gpu-locks'
    lock_root.mkdir()
    monkeypatch.setenv('RTF_MATRIX_GPU_LOCK_ROOT', str(lock_root))
    monkeypatch.setenv('MULTIDETECT_SIM_ALLOW_GPUS', '1')
    monkeypatch.setenv('MULTIDETECT_SIM_LISTEN_HOST', '127.0.0.1')
    monkeypatch.delenv(sitl_lock.SITL_LOCK_HELD_ENV, raising=False)
    monkeypatch.setattr(long_range_flight, 'SITL_PYTHON', sys.executable)
    monkeypatch.setattr(demo, '_verified_site_bounds', lambda *_: {
        'dem_sha256': scope['dem_sha256'], 'obstacle_coverage': [-1200, 1200, -1200, 1200, 200, 500],
        'obstacles': [],
    })
    inputs = tmp_path / 'inputs'
    inputs.mkdir()
    (tmp_path / 'flight').mkdir()
    plan, cell = put_plan(inputs, scope)
    bounds = write_json(inputs / 'iowa.site-bounds.json', {})
    receipt = write_json(inputs / 'iowa.provenance.json', {})
    args = SimpleNamespace(slot=7, scenario_id=scope['scenario_id'], enable_sitl_phase_cell=True,
                           world_root=Path(world_root))
    counter = scope_api.check_counter(scope_api.FULL_COUNTER_PATH, scope)
    selection = {'gpu_index': 1, 'gpu_uuid': 'GPU-test'}
    events = []

    @contextmanager
    def demo_lock(path):
        assert path == x1_lock.LOCK
        events.append('demo_lock')
        yield

    class SlotLock:
        def __init__(self, *, label, slots, slot, retry_s):
            assert (label, slots, slot, retry_s) == (args.scenario_id, 8, 7, 20.0)
            self.slot = slot

        def acquire(self, *, wait):
            assert wait is False
            events.append('slot_lock')

        def release(self):
            events.append('release')

    def image_check(requested):
        assert requested == image
        events.append('image')
        return image

    def flight_gate(slots):
        assert slots == (7,)
        events.append('gate')

    def select(status, *, skip_leased):
        assert status == tmp_path / 'GPU-PREFLIGHT.json' and skip_leased is True
        assert os.environ[sitl_lock.SITL_LOCK_HELD_ENV] == '1'
        events.append('select')
        write_json(status, {'state': 'WAITING'} if blocked == 'gpu' else {'state': 'READY', **selection})
        if blocked == 'gpu':
            raise x1_gpu.GPUUnavailable('mock GPU unavailable')
        return selection

    def assert_lease_held():
        with (lock_root / 'GPU-test.lock').open('ab') as contender, pytest.raises(BlockingIOError):
            fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)

    admission = {'start_load': 1.0, 'waited_s': 0, **selection}

    def admit(output, gpu, config, uuid):
        assert (output, gpu, config, uuid) == (tmp_path, 1, collection_guard.environment_settings(), 'GPU-test')
        assert_lease_held()
        events.append('admit')
        write_json(output / 'GPU-STATUS.json', {'state': 'WAITING'} if blocked == 'admission' else admission)
        if blocked == 'admission':
            raise collection_guard.GateTimeout('mock admission declined')
        return admission

    def run_episode(cfg, truth, index, *, land_after_route, policy_override, x1_scenario):
        events.append('episode')
        assert_lease_held()
        assert json.loads((tmp_path / 'GPU-ADMISSION.json').read_bytes()) == admission
        assert (cfg.gpu_render, cfg.gpu_device, cfg.gpu_devices) == (True, '1', ('1',))
        assert (cfg.image, cfg.requested_image, cfg.attach_container, cfg.steps_per_episode) == (image, image, None, 0)
        assert (truth, index, land_after_route) == (Path(cfg.truth), 0, True)
        assert cfg.keep_px4_ulog and not cfg.compress_mavlink and policy_override.vtol_hover_mission
        assert x1_scenario.faults == ()
        assert os.environ['X1_TRUTH_RAW_LOG'] == str(tmp_path / 'truth.jsonl')
        assert os.environ['X1_ESC_RAW_LOG'] == str(tmp_path / 'esc.jsonl')
        command = runner.docker_command(cfg)
        assert command[command.index('--gpus') + 1] == 'device=1'
        assert {'NVIDIA_VISIBLE_DEVICES=1', 'EGL_PLATFORM=surfaceless',
                'NVIDIA_DRIVER_CAPABILITIES=graphics,utility,compute', 'LIBGL_ALWAYS_SOFTWARE=0'} <= set(command)
        raise RuntimeError('mock episode failed')

    monkeypatch.setattr(x1_lock, 'demo_flight_lock', demo_lock)
    monkeypatch.setattr(x1_resume, 'image_check', image_check)
    monkeypatch.setattr(x1_resume, 'flight_gate', flight_gate)
    monkeypatch.setattr(sitl_lock, 'SitlLock', SlotLock)
    monkeypatch.setattr(x1_gpu, 'select', select)
    monkeypatch.setattr(collection_guard, 'x1_start', admit)
    monkeypatch.setattr(runner, 'run_episode', run_episode)
    error, match = {None: (RuntimeError, 'mock episode failed'),
                    'gpu': (x1_gpu.GPUUnavailable, 'mock GPU unavailable'),
                    'lease': (BlockingIOError, None),
                    'admission': (collection_guard.GateTimeout, 'mock admission declined')}[blocked]
    with (lock_root / 'GPU-test.lock').open('ab') as contender:
        if blocked == 'lease':
            fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(error, match=match) as failure:
            collect._launch(args, tmp_path, scope, plan, cell, counter, bounds, receipt)
        # On every path the collector released any acquired GPU lease.
        fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
    expected = ['demo_lock', 'image', 'gate', 'slot_lock', 'select']
    evidence = {'GPU-PREFLIGHT.json'}
    if blocked in (None, 'admission'):
        expected.append('admit')
        evidence.add('GPU-STATUS.json')
    if blocked is None:
        expected.append('episode')
        evidence.add('GPU-ADMISSION.json')
    assert events == [*expected, 'release']
    assert sitl_lock.SITL_LOCK_HELD_ENV not in os.environ
    _, result = collect.finalize(tmp_path, scope, cell, None, str(failure.value))
    assert result['status'] == 'aborted' and result['retries'] == 0
    assert result['gpu_evidence'] == {name: collect.artifact(tmp_path / name, tmp_path) for name in evidence}


def test_exact_full_pack_scope_counter_and_legacy_bytes():
    assert scope_api.digest(scope_api.SCOPE_PATH.read_bytes()) == '360f03f16fb78c123dba03de38e9150e8d1c8912318abaf36c7366f45f41c55e'
    legacy = scope_api.checked_scope()
    scope = scope_api.checked_scope(scenario_id=scope_api.FULL_SCENARIO)
    assert scope['scope_sha256'] == canonical_sha256({k: v for k, v in scope.items() if k != 'scope_sha256'})
    for key in ('parameters', 'pad', 'cells', 'land_controls', 'world_sha256', 'dem_sha256', 'image_id',
                'approved_reserve_source', 'airframe_profile_sha256'):
        assert scope[key] == legacy[key]
    physical = scope['inherited_physical_inputs']
    assert physical['seed'] == legacy['inherited_physical_inputs']['seed']
    assert scope_api.schedule_path(scope).read_bytes() == scope_api.EMPTY_SCHEDULE
    assert scope_api.digest(scope_api.EMPTY_SCHEDULE) == physical['schedule_sha256']
    assert scope['initial_battery']['staging_not_before_ms'] == scope_api.FULL_STAGING_NOT_BEFORE_MS == 20_000
    assert legacy['inherited_physical_inputs']['at_ms'] == 40_000
    counter = scope_api.check_counter(scope_api.FULL_COUNTER_PATH, scope)
    assert counter.scope_sha256 == scope['scope_sha256']
    assert counter.template_sha256 == scope_api.digest(scope_api.FULL_SCOPE_PATH.read_bytes())
    assert counter.review_sha256 is not None  # compute line approval record for the exact manifest bytes (30a5cbee...)
    assert scope_api.FULL_COUNTER_PATH.with_suffix(".validation.json").exists()
    with pytest.raises(ValueError, match='differ from the generated'):
        scope_api.check_counter(scope_api.COUNTER_PATH, scope)
    with pytest.raises(ValueError, match='explicit_scenario_opt_in'):
        PhaseCellScenario(scenario_id=scope_api.SCENARIO, opt_in=True, scope=scope,
                          plan=None, cell=None, provider=None, site=None, package=None, faults=())
    with pytest.raises(ValueError, match='requires_empty_fault_schedule'):
        PhaseCellScenario(scenario_id=scope_api.FULL_SCENARIO, opt_in=True, scope=scope,
                          plan=None, cell=None, provider=None, site=None, package=None, faults=(object(),))


@pytest.mark.parametrize(('counter_wh', 'voltage_age_us', 'reason'), [
    (27.943, 0, None), (27.944, 0, 'energy_reserve'), (27.945, 0, 'energy_reserve'),
    (0, 501_000, 'sample_not_fresh'), (None, 0, 'same_frame_counter_unbound'),
])
def test_full_pack_send_battery_sufficiency_fails_closed(tmp_path, monkeypatch, counter_wh, voltage_age_us, reason):
    from time import monotonic_ns

    scope = scope_api.checked_scope(scenario_id=scope_api.FULL_SCENARIO)
    plan, cell = put_plan(tmp_path, scope, native_energy_wh=78.269)
    sent, rows = [], []

    @dataclass
    class SyntheticCounter:
        used_wh_upper: float

    provider = object.__new__(scenario_api.MeasurementReadbacks)
    provider.fault_pct, provider.peer, provider.reset_state = None, (1, 1), None
    provider.lock = nullcontext()
    provider.parameters = BatteryReadback(0, 'a' * 64, 1800, 50, 6600, 4, 3.6, 4.05, True, True, True)
    provider.identity = SitlIdentity(scope['image_id'], scope['px4_commit'], scope['world_sha256'], 'a' * 64,
                                    'b' * 64, 'isolated-sitl', 'synthetic', 'cpu-fixture', 1, 1)
    epoch = provider.identity.boot + '/episode-arm'
    provider.producer = SitlBatteryProducer(provider.identity, epoch)
    monkeypatch.setattr(scenario_api, '_mav', lambda *_, **__: (dict(time_boot_ms=45_000, time_usec=45_000_000), None))

    def raw_voltage(_state, _now, stamp, _hb):
        source = stamp.hrt_us - voltage_age_us
        return RawBatterySample(provider.identity, source, stamp.received_us - voltage_age_us, source, 0, 'px4_hrt',
                                0, 'a' * 64, 0, epoch, 16.202, .002, 0, source, 0, 1, 0, True, False, True)

    provider._battery = raw_voltage
    position = SimpleNamespace(fix_and_sync_bound_m=1)
    path = SimpleNamespace(ground_speed_upper_mps=1, verified_native_actions={'return'},
                           native_home_ne_amsl=(0, 0, 318.23), altitude_error_m=1)
    provider._position = lambda *_: (position, path, [])
    provider.mc_bounds_readback = lambda *_: (SimpleNamespace(residual_m=0), None)
    provider._electrical = SimpleNamespace(reading=lambda *_: None if counter_wh is None else SyntheticCounter(counter_wh))
    package = SimpleNamespace(document=dict(places={'poi:yard': (1000, 650)}, budget=dict(
        energy_wh=97.68, reserve_energy_wh=19.536, time_s=1000, reserve_time_s=120)))
    driver = PhaseCellScenario(scenario_id=scope_api.FULL_SCENARIO, opt_in=True, scope=scope,
                               plan=plan, cell=cell, provider=provider, site=None, package=package, faults=())
    driver.route_gate.claim('native')
    driver.dispatch_frame_ns = monotonic_ns()
    driver.dispatch_origin_ms = 1000
    driver.read_frame = lambda **_: (replace(GOOD_FRAME, battery_pct=100), None, monotonic_ns(), None, None)
    driver.clock = lambda: 45_000
    driver.record = rows.append
    driver.connection = SimpleNamespace(mav=SimpleNamespace(command_long_send=lambda *args: sent.append(args)))
    command = (1, 1, 20, 0, *([0] * 7))
    if reason is None:
        driver.send_native(*command)
        with pytest.raises(PhaseAbort, match='route_ownership_unavailable'):
            driver.send_native(*command)
        assert sent == [command] and driver.dispatched
        assert rows[0]['battery_wh'] == (95.0, 95.1)
    else:
        with pytest.raises(PhaseAbort, match=reason):
            driver.send_native(*command)
        assert not sent and driver.dispatched is False
    assert rows[0]['allowed'] is (reason is None) and rows[0]['reason'] == reason


def _dispatch_retry_driver(monkeypatch, *, command_speed_mps=0, attempt_delays_ms=(10.0,),
                           send_native_delay_ms=0.0, staging_deadline_s=None):
    """Build a deterministic fake-clock driver exercising real PhaseCellScenario.dispatch()."""
    driver = object.__new__(PhaseCellScenario)
    clock_ns = [1_000_000_000_000]
    rows, sent = [], []
    claim_calls = {'native': 0}
    evidence_calls = {'n': 0}

    def monotonic_ns():
        return clock_ns[0]

    def monotonic():
        return clock_ns[0] / 1e9

    def advance_ms(delta_ms):
        clock_ns[0] += int(round(delta_ms * 1_000_000))

    monkeypatch.setattr(scenario_api, 'time', SimpleNamespace(
        monotonic=monotonic, monotonic_ns=monotonic_ns, sleep=lambda s: advance_ms(s * 1000.0),
    ))

    is_moving = command_speed_mps != 0
    action = 'return' if is_moving else 'land-now'
    cell_id = 'rtl-r1-h1-v1' if is_moving else 'land-h83-hover'
    target_speed = abs(command_speed_mps)
    target = dict(radius_m=65 if is_moving else 0, height_m=84 if is_moving else 83,
                  entry_speed_mps=target_speed)
    driver.stage = dict(
        radius_tolerance_m=2.0, height_tolerance_m=1.0, speed_tolerance_mps=0.5,
        cross_track_m=5.0, start_along_m=60 if is_moving else 0,
        loiter_along_m=64 if is_moving else 0, limit_along_m=70 if is_moving else 0,
        command_speed_mps=command_speed_mps, stage_deadline_s=72,
        native_time_upper_s=100, native_energy_upper_wh=30,
    )
    driver.plan = dict(target=target, staging=driver.stage)
    driver.cell = dict(cell_id=cell_id, action=action,
                       radius_m=[30, 65, 100] if is_moving else [0],
                       height_m=[83, 84, 85] if is_moving else [83],
                       entry_speed_mps=[0, 1, 2] if is_moving else [0])
    driver.scope = dict(fault_floor_pct=57, pad=dict(radius_m=15))
    driver.package = SimpleNamespace(document=dict(
        budget=dict(time_s=1000, reserve_time_s=120, energy_wh=97.68, reserve_energy_wh=19.536),
    ))
    driver.full_pack = False
    driver.dispatched = False
    driver.crossing = False
    driver.abort_reason = None
    driver.dispatch_frame_ns = None
    driver.dispatch_origin_ms = None
    driver._staging_deadline = (monotonic() + staging_deadline_s) if staging_deadline_s is not None else None
    driver._dispatch_timings = None
    driver._dispatch_supersede_ns = None
    driver._dispatch_attempt = None
    driver.target_peer = (1, 1)
    driver.clock = lambda: 45_000
    driver.record = rows.append
    driver.connection = SimpleNamespace(mav=SimpleNamespace(command_long_send=lambda *args: sent.append(args)))

    class Gate:
        owner = None

        def claim(self, owner):
            if owner == 'native':
                claim_calls['native'] += 1
            if self.owner is None:
                self.owner = owner
            return True

    driver.route_gate = Gate()
    driver.reader = SimpleNamespace(
        raise_if_failed=lambda: None,
        latest_control_state=lambda: SimpleNamespace(received_monotonic_ns={
            name: monotonic_ns() - 5_000_000 for name, _ in scenario_api.CONTROL_STREAM_BOUNDS_MS
        }),
    )

    frame_template = StageFrame(
        radius_m=target['radius_m'], height_m=target['height_m'],
        along_m=target['radius_m'], cross_m=0.0,
        along_velocity_mps=float(command_speed_mps),
        speed_upper_mps=float(target_speed),
        mode=scenario_api.AUTO_LOITER, control_ok=True, corridor_ok=True, geofence_ok=True,
        battery_pct=57,
    )

    def read_frame(*, require_floor=False, allow_ground=False, abort_on_stale=True):
        advance_ms(0.5)
        now = monotonic_ns()
        state = driver.reader.latest_control_state()
        driver._last_stream_ages_ms = {name: 5.0 for name, _ in scenario_api.CONTROL_STREAM_BOUNDS_MS}
        driver._last_stream_ages_ns = now
        return frame_template, state, now, (float(target['radius_m']), 0.0, 401.23), (None, None)

    @dataclass
    class SyntheticCounter:
        used_wh_upper: float = 1.0
        used_hj_upper: int = 36

    def evidence(_state, now_ns, _point):
        idx = evidence_calls['n']
        evidence_calls['n'] += 1
        delay = attempt_delays_ms[min(idx, len(attempt_delays_ms) - 1)]
        advance_ms(delay)
        stamp = SimpleNamespace(
            frame_id=str(now_ns), received_us=now_ns // 1000, hrt_us=45_000_000,
            parameter_sha256='a' * 64, fault_generation=1,
        )
        path = SimpleNamespace(
            ground_speed_upper_mps=frame_template.speed_upper_mps,
            verified_native_actions={action},
        )
        truth = SimpleNamespace(truth_ne_amsl=(0.0, 0.0, 401.23), residual_m=0.05)
        raw = SimpleNamespace(voltage_v=15.4, source_us=45_000_000)
        battery = SimpleNamespace(b=(55.0, 56.0))
        return (stamp, path, truth, raw, battery, SyntheticCounter()), None

    driver.read_frame = read_frame
    driver.provider = SimpleNamespace(
        parameters=SimpleNamespace(generation=1, parameter_sha256='a' * 64),
        electrical_bounds=SimpleNamespace(sha256='b' * 64, review_sha256='c' * 64),
        evidence=evidence,
    )

    def fake_render(*, task, base_request, wire):
        advance_ms(0.25)
        return SimpleNamespace(
            request={'wire_v': 2, 'request_id': base_request['request_id'],
                     'recovery': {'b': list(wire.b), 'q': list(wire.q)}},
            user_content='{}',
        )

    monkeypatch.setattr(scenario_api, 'render_x1_request', fake_render)

    def do_native():
        advance_ms(send_native_delay_ms)
        driver.send_native(1, 1, 20 if action == 'return' else 176, 0, 1, 4, 6, 0, 0, 0, 0)
        return SimpleNamespace(ack_result=0)

    driver.native = SimpleNamespace(
        claim=lambda: driver.route_gate.claim('native'),
        rtl=do_native,
        land=do_native,
    )
    return driver, rows, sent, claim_calls, evidence_calls, advance_ms


@pytest.mark.parametrize(('pack_by_checkpoint', 'margins', 'reason'), [
    ((75, 74), (2.30875, 1.30875), None),
    ((75, 72.69125), (2.30875, 0), 'energy_reserve'),
    ((72, 75), (-.69125,), 'energy_reserve'),
    ((75, None), (2.30875, None), 'same_frame_counter_unbound'),
])
def test_long200_collects_every_gate_frame(tmp_path, monkeypatch, pack_by_checkpoint, margins, reason):
    driver, rows, sent, _, _, _ = _dispatch_retry_driver(monkeypatch, command_speed_mps=1)
    driver.scope = scope_api.checked_scope(scenario_id=scope_api.LONG200_SCENARIO)
    driver.full_pack = True
    driver.stage['native_energy_upper_wh'] = 42.153
    driver.provider.parameters.generation = 0
    fake_evidence = driver.provider.evidence
    packs = iter(pack_by_checkpoint)

    @dataclass
    class RawVoltage:
        voltage_v: float
        source_us: int

    def evidence(*args):
        (stamp, path, truth, raw, _, counter), _ = fake_evidence(*args)
        pack = next(packs)
        if pack is None:
            return None, 'same_frame_counter_unbound'
        stamp.fault_generation = 0
        return (stamp, path, truth, RawVoltage(raw.voltage_v, raw.source_us),
                SimpleNamespace(b=(pack, pack + .1)), replace(counter, used_wh_upper=20, used_hj_upper=720)), None

    driver.provider.evidence = evidence
    if reason:
        with pytest.raises(PhaseAbort, match=reason):
            driver.dispatch(10_000)
    else:
        driver.dispatch(10_000)
    assert len(sent) == (reason is None)
    gates = [row for row in rows if 'energy_gate' in row]
    assert [row['message_type'] for row in gates] == [
        'phase_cell_staged_reserve', 'phase_cell_precommand_reserve',
    ][:len(margins)]
    assert len(gates) == len(margins)
    for row, pack, margin in zip(gates, pack_by_checkpoint[:len(margins)], margins, strict=True):
        assert row['energy_gate'] == dict(battery_lower_wh=pack, counter_used_upper_wh=20 if pack else None,
            required_wh=52.69125, remaining_wh=pack - 20 if pack else None, margin_wh=margin)
        assert row['allowed'] is (margin is not None and margin > 0)
    assert gates[-1]['reason'] == reason

    episode = tmp_path / 'flight/episodes/test'
    episode.mkdir(parents=True)
    (tmp_path / 'inputs').mkdir()
    write_rows(episode / 'mavlink.jsonl', rows)
    for name in ('esc', 'truth'):
        (tmp_path / f'{name}.jsonl').touch()
    monkeypatch.setattr(audit, 'certify_episode_contact', lambda *_: {'state': 'certified'})
    monkeypatch.setattr(audit, '_verify_attempt', lambda *_, **__: (
        dict(prediction_exceeded=False, energy_prediction_observation={}), None))
    result_path, result = collect.finalize(tmp_path, driver.scope, driver.cell, {}, reason)
    assert json.loads(result_path.read_bytes()) == result
    assert result['status'] == ('collected' if reason is None else 'aborted')
    assert result['energy_gate_frames'] == [
        dict(row['energy_gate'], checkpoint=row['message_type'], frame_id=row['frame_id'],
             frame_hrt_us=row.get('frame_hrt_us'), allowed=row['allowed'], reason=row['reason'])
        for row in gates
    ]


def test_dispatch_pre_supersede_stale_retries_hover_and_succeeds(monkeypatch):
    driver, rows, sent, claim_calls, evidence_calls, _ = _dispatch_retry_driver(
        monkeypatch, command_speed_mps=0, attempt_delays_ms=(550.0, 520.0, 12.0),
    )
    driver.dispatch(10_000)
    assert driver.dispatched is True
    assert len(sent) == 1
    assert evidence_calls['n'] == 3
    assert claim_calls['native'] == 1
    retries = [row for row in rows if row['message_type'] == 'phase_cell_dispatch_retry']
    assert len(retries) == 2
    assert [row['attempt'] for row in retries] == [1, 2]
    assert all(
        row['reason'] == 'entry_proof_stale_at_dispatch' and row['stationary'] is True
        and row['elapsed_ms'] > 500.0 and row['budget_ms'] == 500.0
        and {'frame_ms', 'evidence_ms', 'reserve_ms', 'wire_ms', 'elapsed_to_decision_ms'} <= set(row['stage_timings_ms'])
        for row in retries
    )
    # Single-shot audit markers emitted only once for the winning attempt.
    decisions = [row for row in rows if row['message_type'] == 'phase_cell_decision']
    wires = [row for row in rows if row['message_type'] == 'phase_cell_wire_v2']
    superseded = [row for row in rows if row['message_type'] == 'collector_route_superseded']
    writes = [row for row in rows if row['message_type'] == 'phase_cell_native_write']
    counters = [row for row in rows if row['message_type'] == 'scenario_sitl_electrical_counter']
    assert len(decisions) == len(wires) == len(superseded) == len(writes) == len(counters) == 1
    assert not any(row['message_type'] == 'phase_cell_abort' for row in rows)
    assert decisions[0]['attempt'] == superseded[0]['attempt'] == writes[0]['attempt'] == 3
    assert counters[0]['frame_id'] == decisions[0]['frame_id'] == wires[0]['frame_id']
    assert int(decisions[0]['frame_id']) > int(retries[-1]['frame_id']) > int(retries[0]['frame_id'])
    write_timings = writes[0]['stage_timings_ms']
    assert {'frame_ms', 'evidence_ms', 'reserve_ms', 'wire_ms', 'decision_ms', 'supersede_ms',
            'write_ms', 'total_ms'} <= set(write_timings)
    assert write_timings['evidence_ms'] == pytest.approx(12.0, abs=0.1)
    assert write_timings['total_ms'] < 500.0


def test_dispatch_hover_exhausts_retries_and_aborts_stale(monkeypatch):
    driver, rows, sent, claim_calls, evidence_calls, _ = _dispatch_retry_driver(
        monkeypatch, command_speed_mps=0, attempt_delays_ms=(550.0,),
    )
    with pytest.raises(PhaseAbort, match=r'^entry_proof_stale_at_dispatch$'):
        driver.dispatch(10_000)
    assert not sent and driver.dispatched is False
    assert evidence_calls['n'] == scenario_api.DISPATCH_MAX_ATTEMPTS
    assert claim_calls['native'] == 0
    assert not any(row['message_type'] == 'collector_route_superseded' for row in rows)
    retries = [row for row in rows if row['message_type'] == 'phase_cell_dispatch_retry']
    assert len(retries) == scenario_api.DISPATCH_MAX_ATTEMPTS - 1
    assert [row['attempt'] for row in retries] == list(range(1, scenario_api.DISPATCH_MAX_ATTEMPTS))
    abort, = (row for row in rows if row['message_type'] == 'phase_cell_abort')
    assert abort['reason'] == 'entry_proof_stale_at_dispatch'
    assert abort['attempt'] == scenario_api.DISPATCH_MAX_ATTEMPTS
    assert abort['max_attempts'] == scenario_api.DISPATCH_MAX_ATTEMPTS
    assert abort['stationary'] is True
    assert {'frame_ms', 'evidence_ms', 'reserve_ms', 'wire_ms', 'decision_ms'} <= set(abort['stage_timings_ms'])


def test_dispatch_hover_stops_retrying_at_staging_deadline(monkeypatch):
    driver, rows, sent, claim_calls, evidence_calls, _ = _dispatch_retry_driver(
        monkeypatch, command_speed_mps=0, attempt_delays_ms=(550.0, 10.0), staging_deadline_s=0.4,
    )
    with pytest.raises(PhaseAbort, match=r'^entry_proof_stale_at_dispatch$'):
        driver.dispatch(10_000)
    assert not sent and driver.dispatched is False
    assert evidence_calls['n'] == 1
    assert claim_calls['native'] == 0
    assert not any(row['message_type'] == 'phase_cell_dispatch_retry' for row in rows)
    abort, = (row for row in rows if row['message_type'] == 'phase_cell_abort')
    assert abort['staging_deadline_reached'] is True


@pytest.mark.parametrize('speed', [1.0, -2.0])
def test_dispatch_moving_cell_does_not_retry_on_stale(monkeypatch, speed):
    driver, rows, sent, claim_calls, evidence_calls, _ = _dispatch_retry_driver(
        monkeypatch, command_speed_mps=speed, attempt_delays_ms=(550.0, 10.0),
    )
    with pytest.raises(PhaseAbort, match=r'^entry_proof_stale_at_dispatch$'):
        driver.dispatch(10_000)
    assert not sent and driver.dispatched is False
    assert evidence_calls['n'] == 1
    assert claim_calls['native'] == 0
    assert not any(row['message_type'] == 'phase_cell_dispatch_retry' for row in rows)
    assert not any(row['message_type'] == 'collector_route_superseded' for row in rows)
    abort, = (row for row in rows if row['message_type'] == 'phase_cell_abort')
    assert abort['reason'] == 'entry_proof_stale_at_dispatch'
    assert abort['attempt'] == 1 and abort['max_attempts'] == 1 and abort['stationary'] is False
    assert {'frame_ms', 'evidence_ms', 'reserve_ms', 'wire_ms', 'decision_ms'} <= set(abort['stage_timings_ms'])


def test_dispatch_strict_final_send_native_check_unchanged_after_supersede(monkeypatch):
    # Pre-supersede decision succeeds quickly on attempt 1, then a stall happens before send_native().
    # The final send_native() check remains strictly single-shot fail-closed (no retry after supersede).
    driver, rows, sent, claim_calls, evidence_calls, _ = _dispatch_retry_driver(
        monkeypatch, command_speed_mps=0, attempt_delays_ms=(10.0,), send_native_delay_ms=510.0,
    )
    with pytest.raises(PhaseAbort, match=r'^entry_proof_stale_at_dispatch$'):
        driver.dispatch(10_000)
    assert not sent and driver.dispatched is False
    assert evidence_calls['n'] == 1
    assert claim_calls['native'] == 1
    assert len([row for row in rows if row['message_type'] == 'collector_route_superseded']) == 1
    assert not any(row['message_type'] == 'phase_cell_dispatch_retry' for row in rows)
    abort, = (row for row in rows if row['message_type'] == 'phase_cell_abort')
    assert abort['reason'] == 'entry_proof_stale_at_dispatch'


def test_dispatch_warms_wire_v2_before_taking_proof_frame(monkeypatch):
    driver, rows, sent, _, _, advance_ms = _dispatch_retry_driver(
        monkeypatch, command_speed_mps=0, attempt_delays_ms=(5.0,),
    )
    warm_calls = []

    def slow_warm():
        warm_calls.append(scenario_api.time.monotonic_ns())
        advance_ms(650.0)  # Simulate cold 18 MB tokenizer load outside proof window.

    driver._warm_wire_v2 = slow_warm
    driver.dispatch(10_000)
    assert len(warm_calls) == 1
    assert driver.dispatched is True and len(sent) == 1
    assert not any(row['message_type'] == 'phase_cell_dispatch_retry' for row in rows)
    write, = (row for row in rows if row['message_type'] == 'phase_cell_native_write')
    assert write['stage_timings_ms']['total_ms'] < 20.0
    assert int(write['frame_id']) > warm_calls[0]


def test_audit_accepts_collected_attempt_with_dispatch_retries_and_stage_timings(tmp_path):
    scope, cell, landing = synthetic_attempt(tmp_path, full=True)
    mavlink, = tmp_path.glob('flight/episodes/*/mavlink.jsonl')
    rows = [json.loads(line) for line in mavlink.read_text().splitlines()]
    decision, = (row for row in rows if row['message_type'] == 'phase_cell_decision')
    superseded, = (row for row in rows if row['message_type'] == 'collector_route_superseded')
    frame_ns = int(decision['frame_id'])
    timings = {'frame_ms': 0.2, 'evidence_ms': 1.1, 'reserve_ms': 0.1, 'wire_ms': 0.4,
               'elapsed_to_decision_ms': 1.8, 'decision_ms': 0.1, 'supersede_ms': 0.02,
               'elapsed_to_supersede_ms': 1.92}
    decision.update(attempt=2, max_attempts=5, stage_timings_ms=timings)
    superseded.update(attempt=2, stage_timings_ms=timings)
    retry_row = dict(
        message_type='phase_cell_dispatch_retry', attempt=1, max_attempts=5,
        frame_id=str(frame_ns - 600_000_000), cell_id=cell['cell_id'], action=cell['action'],
        stationary=True, reason='entry_proof_stale_at_dispatch', elapsed_ms=540.0, budget_ms=500.0,
        stage_timings_ms={'frame_ms': 0.2, 'evidence_ms': 539.1, 'reserve_ms': 0.1,
                          'wire_ms': 0.4, 'elapsed_to_decision_ms': 540.0},
    )
    rows.insert(rows.index(decision), retry_row)
    write_rows(mavlink, rows)
    _, result = collect.finalize(tmp_path, scope, cell, landing, None)
    assert result['status'] == 'collected', result['reason']


def _stage_closed_loop_model(
    monkeypatch,
    *,
    tau_z=1.0,
    tau_xy=1.0,
    tau_v=0.4,
    z_sag_fn=lambda t: 0.25 + (0.05 / 30.0) * t,
    along_sag_m=0.0,
    cross_sag_m=0.0,
    height_offset=0.428,
    horizontal_offset=(-0.005, 0.015),
    target_height_m=83.0,
    initial_height_err_m=-0.25,
    start_along_m=1.48,
    loiter_along_m=0.0,
    limit_along_m=-9.16,
    command_speed_mps=-2.0,
    stage_deadline_s=76.0,
    staging_not_before_ms=40_000,
    height_tolerance_m=0.16,
    radius_tolerance_m=0.82,
    cross_track_m=0.48,
    speed_tolerance_mps=1.11,
    command_height_error=0.0,
    stale_window_s=None,
):
    """Synchronous first-order-lag + drifting-sag closed-loop plant matching observed PX4 SITL staging."""
    driver = object.__new__(PhaseCellScenario)
    a, b = 0.8, 0.6
    now = 0.0
    offboard_start_s = None
    init_n = a * start_along_m - horizontal_offset[0]
    init_e = b * start_along_m - horizontal_offset[1]
    init_z = height_offset - (target_height_m + initial_height_err_m)
    pose = [init_n, init_e, init_z]
    vel = [0.0, 0.0, 0.0]
    sp_pos = pose[:]
    sp_vel = [0.0, 0.0, 0.0]
    sp_mask = (8 | 16 | 32) | (64 | 128 | 256 | 2048)
    mode = scenario_api.AUTO_LOITER
    rows, native_writes, sent_targets, height_trace = [], [], [], []

    def sleep(period):
        nonlocal now, offboard_start_s
        step_dt = max(0.0, float(period))
        now += step_dt
        if mode == scenario_api.OFFBOARD and step_dt > 0.0:
            if offboard_start_s is None:
                offboard_start_s = now
            t_off = max(0.0, now - offboard_start_s)
            z_sag = float(z_sag_fn(t_off))
            az = 1.0 - exp(-step_dt / tau_z)
            # Positive z_sag makes local_z less negative -> lower altitude (sag below setpoint).
            prev_z = pose[2]
            pose[2] += az * ((sp_pos[2] + z_sag) - pose[2])
            vel[2] = (pose[2] - prev_z) / step_dt
            if sp_mask & 1:  # XY velocity control (crossing)
                av = 1.0 - exp(-step_dt / tau_v)
                vel[0] += av * (sp_vel[0] - vel[0])
                vel[1] += av * (sp_vel[1] - vel[1])
                pose[0] += vel[0] * step_dt
                pose[1] += vel[1] * step_dt
            else:  # XY position hold
                axy = 1.0 - exp(-step_dt / tau_xy)
                sag_n = a * along_sag_m - b * cross_sag_m
                sag_e = b * along_sag_m + a * cross_sag_m
                prev_n, prev_e = pose[0], pose[1]
                pose[0] += axy * ((sp_pos[0] + sag_n) - pose[0])
                pose[1] += axy * ((sp_pos[1] + sag_e) - pose[1])
                vel[0] = (pose[0] - prev_n) / step_dt
                vel[1] = (pose[1] - prev_e) / step_dt
            height_trace.append((t_off, height_offset - pose[2]))

    def set_mode(_system, _component, _cmd, _confirm, _base, main, sub, *_params):
        nonlocal mode, offboard_start_s
        mode = main, sub
        if mode == scenario_api.OFFBOARD and offboard_start_s is None:
            offboard_start_s = now
        if mode == scenario_api.AUTO_LOITER:
            pose[2] -= command_height_error
        sleep(0.001)

    def set_position(_ms, _system, _component, _frame, mask, x, y, z, vx, vy, vz, *_rest):
        nonlocal sp_mask
        sp_mask = mask
        sp_pos[:] = x, y, z
        sp_vel[:] = vx, vy, vz
        sent_targets.append((now, mode, mask, (x, y, z), (vx, vy, vz)))

    def monotonic_ns():
        return int(round(now * 1e9))

    def sample(name, *_args, **_kwargs):
        if stale_window_s is not None and stale_window_s[0] <= now < stale_window_s[1] and name == 'HEARTBEAT':
            return None
        boot_ms = driver.clock()
        n = pose[0] + horizontal_offset[0]
        e = pose[1] + horizontal_offset[1]
        table = dict(
            LOCAL_POSITION_NED=dict(
                x=pose[0], y=pose[1], z=pose[2], vx=vel[0], vy=vel[1], vz=vel[2],
                time_boot_ms=boot_ms, receive_monotonic_ns=monotonic_ns(),
            ),
            GLOBAL_POSITION_INT=dict(
                lat=n * 1e7, lon=e * 1e7,
                alt=round((318.23 - pose[2] + height_offset) * 1000),
                time_boot_ms=boot_ms,
            ),
            HOME_POSITION=dict(x=0.003, y=-0.014, z=0.024),
            HEARTBEAT=dict(base_mode=128, custom_mode=mode[0] << 16 | mode[1] << 24),
            EXTENDED_SYS_STATE=dict(vtol_state=3, landed_state=2),
            BATTERY_STATUS=dict(id=0, fault_bitmask=0, battery_remaining=57),
        )
        return table.get(name)

    monkeypatch.setattr(scenario_api, 'time', SimpleNamespace(
        monotonic=lambda: now, monotonic_ns=monotonic_ns, sleep=sleep,
    ))
    driver.clock = lambda: 10_000 + int(round(now * 1000))
    driver.reader = SimpleNamespace(
        raise_if_failed=lambda: None,
        latest_control_state=lambda: SimpleNamespace(
            received_monotonic_ns={
                name: monotonic_ns() - (2_000_000_000 if (stale_window_s and stale_window_s[0] <= now < stale_window_s[1]
                                                          and name == 'HEARTBEAT') else 10_000_000)
                for name, _ in scenario_api.CONTROL_STREAM_BOUNDS_MS
            },
        ),
    )
    driver._fresh_sample = sample
    driver.check = lambda: None
    driver.direction = (a, b)
    driver.target_peer = (1, 1)
    driver.record = rows.append
    driver.route = SimpleNamespace(mav=SimpleNamespace(
        command_long_send=set_mode,
        set_position_target_local_ned_send=set_position,
    ))
    driver.connection = SimpleNamespace(mav=SimpleNamespace(command_long_send=lambda *args: native_writes.append(args)))
    driver.route_gate = SimpleNamespace(owner='native', claim=lambda owner: setattr(driver.route_gate, 'owner', owner))
    driver.dispatched = driver.crossing = driver.full_pack = False
    driver.abort_reason = None
    is_moving = command_speed_mps != 0
    target_speed = abs(command_speed_mps)
    target_radius = abs(loiter_along_m)
    action = 'return' if target_radius >= 15.0 else 'land-now'
    driver.scope = dict(fault_floor_pct=57, pad=dict(radius_m=15))
    driver.stage = dict(
        start_along_m=start_along_m,
        loiter_along_m=loiter_along_m,
        limit_along_m=limit_along_m,
        command_speed_mps=command_speed_mps,
        height_tolerance_m=height_tolerance_m,
        radius_tolerance_m=radius_tolerance_m,
        cross_track_m=cross_track_m,
        speed_tolerance_mps=speed_tolerance_mps,
        stage_deadline_s=stage_deadline_s,
    )
    driver.plan = dict(
        target=dict(height_m=target_height_m, radius_m=target_radius, entry_speed_mps=target_speed),
        staging=driver.stage,
    )
    driver.cell = dict(
        action=action,
        height_m=[target_height_m],
        radius_m=[target_radius] if target_radius == 0 else [0, target_radius, target_radius + 50],
        entry_speed_mps=[target_speed] if not is_moving else [0, target_speed, target_speed + 2],
    )
    driver.faults = [SimpleNamespace(at_ms=staging_not_before_ms, end_ms=int((stage_deadline_s + 50) * 1000))]
    driver.start_fault = lambda _origin: None
    driver.provider = SimpleNamespace(
        _home=lambda *_: True, home=(0, 0, 318.23), generation=1,
        parameters=SimpleNamespace(generation=1, parameter_sha256='synthetic'),
    )
    driver.package = SimpleNamespace(document={'x1_planning': dict(
        max_distance_from_home_m=1250,
        corridor={f'{axis}_{end}_m': value for axis in ('north', 'east') for end, value in (('min', -500), ('max', 500))},
    )})
    driver.site = SimpleNamespace(
        terrain=SimpleNamespace(local_from_wgs84=lambda lat, lon: (lat, lon)),
        source={'mission_compile_runtime': {'safety_policy': dict(
            geofence_center=dict(latitude_deg=0, longitude_deg=0),
            geofence_radius_m=500,
            maximum_relative_altitude_m=145,
        )}},
    )

    def at_command(_origin):
        driver.dispatch_frame_ns = monotonic_ns()
        driver.send_native(1, 1, 176, 0, 1, 4, 6, 0, 0, 0, 0)

    driver.native = SimpleNamespace(wait_ack=lambda _command, timeout=0, **_kwargs: (sleep(timeout), {'result': 0})[1])
    driver.dispatch = at_command
    return driver, rows, native_writes, sent_targets, height_trace


@pytest.mark.parametrize('tau_z', [0.5, 1.0, 1.5])
def test_staging_integral_converges_observed_plant_lag_sag_and_drift(monkeypatch, tau_z):
    # Observed land-h83-moving plant: first-order lag + 0.25 m sag drifting 0.05 m per 30 s.
    driver, rows, sent, sent_targets, height_trace = _stage_closed_loop_model(
        monkeypatch,
        tau_z=tau_z,
        z_sag_fn=lambda t: 0.25 + (0.05 / 30.0) * t,
        initial_height_err_m=-0.25,
        start_along_m=1.48,
        loiter_along_m=0.0,
        limit_along_m=-9.16,
        command_speed_mps=-2.0,
        stage_deadline_s=76.0,
        staging_not_before_ms=40_000,
    )
    driver.start()
    assert len(sent) == 1 and driver.dispatched is True
    # Must enter +-0.16 m tolerance within 10 s, never overshoot +0.16 m, and stay inside through 40 s + crossing.
    errs = [(t, h - 83.0) for t, h in height_trace]
    first_in = next(t for t, e in errs if abs(e) <= 0.16)
    assert first_in <= 10.0
    after_in = [e for t, e in errs if t >= first_in]
    assert all(abs(e) <= 0.16 for e in after_in)
    assert max(e for _, e in errs) < 0.05  # No overshoot anywhere near +0.16 m tolerance.
    # By 10 s the error has converged well below tolerance and stays tightly tracked under drift.
    after_10 = [abs(e) for t, e in errs if t >= 10.0]
    assert after_10 and max(after_10) < 0.05
    loiter = next(row for row in rows if row.get('message_type') == 'phase_cell_stage_mode_confirmed'
                  and row.get('mode') == list(scenario_api.AUTO_LOITER))['frame']
    assert abs(loiter['height_m'] - 83.0) <= 0.16
    assert abs(loiter['radius_m'] - 0.0) <= 0.82
    # Correction must never be sent after AUTO.LOITER mode command.
    loiter_send_idx = next(
        i for i, r in enumerate(rows)
        if r.get('message_type') == 'phase_cell_stage_mode_send' and r.get('requested') == list(scenario_api.AUTO_LOITER)
    )
    assert not any(r.get('message_type') == 'phase_cell_stage_setpoint' for r in rows[loiter_send_idx:])
    assert all(mode != scenario_api.AUTO_LOITER or t <= 1.05 for t, mode, *_ in sent_targets)


@pytest.mark.parametrize(('z_sag_m', 'drift_mps', 'along_sag_m', 'cross_sag_m'), [
    (0.0, 0.0, 0.0, 0.0),
    (0.25, 0.05 / 30.0, 0.0, 0.0),
    (0.25, 0.05 / 30.0, -0.30, 0.15),
])
def test_staging_integral_hover_cells_converge(monkeypatch, z_sag_m, drift_mps, along_sag_m, cross_sag_m):
    driver, rows, sent, _, height_trace = _stage_closed_loop_model(
        monkeypatch,
        tau_z=1.0,
        z_sag_fn=lambda t: z_sag_m + drift_mps * t,
        along_sag_m=along_sag_m,
        cross_sag_m=cross_sag_m,
        initial_height_err_m=-z_sag_m,
        start_along_m=0.0,
        loiter_along_m=0.0,
        limit_along_m=0.0,
        command_speed_mps=0.0,
        stage_deadline_s=72.0,
        staging_not_before_ms=15_000,
    )
    driver.start()
    assert len(sent) == 1 and driver.dispatched is True
    loiter = next(row for row in rows if row.get('message_type') == 'phase_cell_stage_mode_confirmed'
                  and row.get('mode') == list(scenario_api.AUTO_LOITER))['frame']
    assert abs(loiter['height_m'] - 83.0) <= 0.16
    assert abs(loiter['along_m'] - 0.0) <= 0.82
    assert abs(loiter['cross_m']) <= 0.48
    if z_sag_m > 0:
        assert max(abs(h - 83.0) for t, h in height_trace if t >= 10.0) < 0.05


def test_staging_integral_moving_crossing_keeps_height_integral_during_xy_velocity(monkeypatch):
    # This synthetic plant hands over instantly, so disable the loiter hand-over lead (tested separately).
    monkeypatch.setattr(scenario_api, 'LOITER_HANDOVER_LEAD_S', 0.0)
    # Long 30 m crossing at +3 m/s (~10 s): sag steps from 0.25 m to 0.45 m DURING crossing.
    driver, rows, sent, sent_targets, _ = _stage_closed_loop_model(
        monkeypatch,
        tau_z=1.0,
        z_sag_fn=lambda t: 0.25 if t < 18.0 else 0.45,
        along_sag_m=-0.20,
        cross_sag_m=0.10,
        initial_height_err_m=-0.25,
        start_along_m=0.0,
        loiter_along_m=30.0,
        limit_along_m=60.0,
        command_speed_mps=3.0,
        stage_deadline_s=76.0,
        staging_not_before_ms=15_000,
    )
    driver.start()
    assert len(sent) == 1 and driver.dispatched is True
    crossing_sp = [r for r in rows if r.get('message_type') == 'phase_cell_stage_setpoint' and r['command_speed_mps'] == 3.0]
    assert len(crossing_sp) > 20
    # Horizontal integral is zeroed during crossing while height integral continues tracking the sag step.
    assert all(r['integral_along_m'] == 0.0 and r['integral_cross_m'] == 0.0 for r in crossing_sp)
    assert all(r['integral_correction_ned_m'][:2] == (0.0, 0.0) for r in crossing_sp)
    assert crossing_sp[0]['integral_height_z_m'] < -0.15
    assert crossing_sp[-1]['integral_height_z_m'] < crossing_sp[0]['integral_height_z_m'] - 0.10
    crossing_targets = [t for t in sent_targets if t[4][0] != 0.0 or t[4][1] != 0.0]
    assert crossing_targets and all((mask & 63) == (1 | 2 | 32) for _, _, mask, _, _ in crossing_targets)
    loiter = next(row for row in rows if row.get('message_type') == 'phase_cell_stage_mode_confirmed'
                  and row.get('mode') == list(scenario_api.AUTO_LOITER))['frame']
    assert abs(loiter['height_m'] - 83.0) <= 0.16


def test_staging_integral_anti_windup_clamp_and_recovery(monkeypatch):
    driver, rows, _ = _stage_hover_model(monkeypatch)
    now = [0.0]
    monkeypatch.setattr(scenario_api, 'time', SimpleNamespace(
        monotonic=lambda: now[0], monotonic_ns=lambda: int(now[0] * 1e9), sleep=lambda s: now.__setitem__(0, now[0] + s),
    ))
    driver._staging_integral = scenario_api.StagingIntegralState()
    bound = scenario_api.STAGING_INTEGRAL_BOUND_M

    # Persistent large downward sag (-2.5 m) and horizontal error (-0.8 m along, +0.4 m cross) -> must clamp at 1.0 m.
    frame_low = StageFrame(0.9, 80.5, -0.8, 0.4, 0.0, 0.0, scenario_api.OFFBOARD, True, True, True, 57)
    for _ in range(200):  # 10 s at 20 Hz
        state = driver._update_staging_integral(frame_low, target_along_m=0.0, target_height_m=83.0, command_speed_mps=0)
        assert abs(state.height_z_m) <= bound + 1e-12
        assert hypot(state.along_m, state.cross_m) <= bound + 1e-12
        now[0] += 0.05
    assert state.height_z_m == pytest.approx(-bound)
    assert hypot(state.along_m, state.cross_m) == pytest.approx(bound)
    assert state.clamped is True

    # Anti-windup check: reversing error immediately unwinds on the very next cycle without lag/deadtime.
    frame_high = StageFrame(0.5, 85.0, 0.5, -0.3, 0.0, 0.0, scenario_api.OFFBOARD, True, True, True, 57)
    state = driver._update_staging_integral(frame_high, target_along_m=0.0, target_height_m=83.0, command_speed_mps=0)
    assert state.height_z_m > -bound
    assert hypot(state.along_m, state.cross_m) < bound

    # Opposite saturation (+bound) also clamps cleanly.
    for _ in range(300):
        now[0] += 0.05
        state = driver._update_staging_integral(frame_high, target_along_m=0.0, target_height_m=83.0, command_speed_mps=0)
        assert abs(state.height_z_m) <= bound + 1e-12
    assert state.height_z_m == pytest.approx(bound)
    assert state.clamped is True


def test_staging_integral_resets_on_mode_and_speed_changes_and_records_markers(monkeypatch):
    driver, rows, sent, _, _ = _stage_closed_loop_model(
        monkeypatch,
        tau_z=1.0,
        z_sag_fn=lambda _t: 0.25,
        along_sag_m=-0.25,
        cross_sag_m=0.10,
        initial_height_err_m=-0.25,
        start_along_m=1.48,
        loiter_along_m=0.0,
        limit_along_m=-9.16,
        command_speed_mps=-2.0,
        stage_deadline_s=76.0,
        staging_not_before_ms=12_000,
        stale_window_s=(6.0, 6.3),
    )
    driver.start()
    assert len(sent) == 1

    # 1. Every setpoint marker records integral fields and position_ned_m == feedforward + integral_correction_ned_m.
    setpoints = [r for r in rows if r.get('message_type') == 'phase_cell_stage_setpoint']
    assert setpoints
    required = {
        'integral_height_z_m', 'integral_height_m', 'integral_along_m', 'integral_cross_m',
        'integral_correction_ned_m', 'integral_bound_m', 'integral_ki_per_s', 'integral_dt_s', 'integral_clamped',
    }
    a, b = driver.direction
    for sp in setpoints:
        assert required <= set(sp)
        assert sp['integral_height_m'] == pytest.approx(-sp['integral_height_z_m'])
        assert abs(sp['integral_height_z_m']) <= scenario_api.STAGING_INTEGRAL_BOUND_M + 1e-12
        assert hypot(sp['integral_along_m'], sp['integral_cross_m']) <= scenario_api.STAGING_INTEGRAL_BOUND_M + 1e-12
        ff_z = sp['height_offset_m'] - driver.plan['target']['height_m']
        assert sp['position_ned_m'][2] == pytest.approx(ff_z + sp['integral_correction_ned_m'][2])
        if sp['command_speed_mps'] == 0:
            ff_n = a * driver.stage['start_along_m'] - sp['north_offset_m']
            ff_e = b * driver.stage['start_along_m'] - sp['east_offset_m']
            assert sp['position_ned_m'][0] == pytest.approx(ff_n + sp['integral_correction_ned_m'][0])
            assert sp['position_ned_m'][1] == pytest.approx(ff_e + sp['integral_correction_ned_m'][1])

    # 2. Stale hold pauses integration (integral_dt_s == 0.0) without jumping on recovery.
    held = [sp for sp in setpoints if sp.get('stale_hold')]
    assert held and all(sp['integral_dt_s'] == 0.0 for sp in held)

    # 3. Reset markers emitted on OFFBOARD mode entry, speed change (0 -> -2), and AUTO_LOITER mode exit.
    resets = [r for r in rows if r.get('message_type') == 'phase_cell_stage_integral_reset']
    reasons = [r['reason'] for r in resets]
    assert any(r['axes'] == 'all' and r['target_mode'] == list(scenario_api.OFFBOARD) for r in resets), reasons
    speed_reset, = [r for r in resets if r['reason'] == 'speed_change:0->-2.0']
    assert speed_reset['axes'] == 'horizontal'
    assert speed_reset['after']['along_m'] == 0.0 and speed_reset['after']['cross_m'] == 0.0
    assert speed_reset['before']['height_z_m'] == pytest.approx(speed_reset['after']['height_z_m'])
    assert speed_reset['after']['height_z_m'] < -0.15
    loiter_reset, = [r for r in resets if r['axes'] == 'all' and r['target_mode'] == list(scenario_api.AUTO_LOITER)]
    assert loiter_reset['before']['height_z_m'] < -0.15
    assert loiter_reset['after'] == {'height_z_m': 0.0, 'along_m': 0.0, 'cross_m': 0.0}

    # 4. Mode markers record zeroed integral_state at AUTO.LOITER hand-off.
    loiter_confirmed = next(r for r in rows if r.get('message_type') == 'phase_cell_stage_mode_confirmed'
                            and r.get('mode') == list(scenario_api.AUTO_LOITER))
    assert loiter_confirmed['integral_state']['height_z_m'] == 0.0
    assert loiter_confirmed['integral_state']['along_m'] == 0.0
    assert loiter_confirmed['integral_state']['cross_m'] == 0.0
    assert driver._integral_state().height_z_m == 0.0


def test_staging_integral_resets_when_offboard_mode_lost(monkeypatch):
    driver, rows, _ = _stage_hover_model(monkeypatch)
    now = [0.0]
    monkeypatch.setattr(scenario_api, 'time', SimpleNamespace(
        monotonic=lambda: now[0], monotonic_ns=lambda: int(now[0] * 1e9), sleep=lambda s: now.__setitem__(0, now[0] + s),
    ))
    driver._staging_integral = scenario_api.StagingIntegralState()
    f_off = StageFrame(0.0, 82.5, 0.0, 0.0, 0.0, 0.0, scenario_api.OFFBOARD, True, True, True, 57)
    driver._update_staging_integral(f_off, target_along_m=0.0, target_height_m=83.0, command_speed_mps=0)
    now[0] += 0.2
    state = driver._update_staging_integral(f_off, target_along_m=0.0, target_height_m=83.0, command_speed_mps=0)
    assert state.height_z_m < 0.0
    # Mode changes away from OFFBOARD -> all axes reset to 0.0.
    now[0] += 0.05
    f_loiter = replace(f_off, mode=scenario_api.AUTO_LOITER)
    state = driver._update_staging_integral(f_loiter, target_along_m=0.0, target_height_m=83.0, command_speed_mps=0)
    assert (state.height_z_m, state.along_m, state.cross_m) == (0.0, 0.0, 0.0)
    assert rows[-1]['message_type'] == 'phase_cell_stage_integral_reset'
    assert rows[-1]['axes'] == 'all'


def test_staging_without_integral_reproduces_land_h83_moving_deadline_abort(monkeypatch):
    # Control test: disabling the integral gain on the observed 0.25 m drifting-sag plant reproduces
    # the exact staging_deadline failure seen in land-h83-moving.
    monkeypatch.setattr(scenario_api, 'STAGING_INTEGRAL_KI_PER_S', 0.0)
    driver, rows, sent, _, _ = _stage_closed_loop_model(
        monkeypatch,
        tau_z=1.0,
        z_sag_fn=lambda t: 0.25 + (0.05 / 30.0) * t,
        initial_height_err_m=-0.25,
        start_along_m=1.48,
        loiter_along_m=0.0,
        limit_along_m=-9.16,
        command_speed_mps=-2.0,
        stage_deadline_s=76.0,
        staging_not_before_ms=40_000,
    )
    with pytest.raises(PhaseAbort, match=r'^staging_deadline$'):
        driver.start()
    assert not sent and driver.dispatched is False
    assert rows[-1]['message_type'] == 'phase_cell_abort' and rows[-1]['reason'] == 'staging_deadline'


def test_audit_accepts_collected_attempt_with_staging_integral_markers(tmp_path):
    scope, cell, landing = synthetic_attempt(tmp_path, full=True)
    mavlink, = tmp_path.glob('flight/episodes/*/mavlink.jsonl')
    rows = [json.loads(line) for line in mavlink.read_text().splitlines()]
    loiter, = (row for row in rows if row.get('message_type') == 'phase_cell_stage_mode_confirmed')
    loiter['integral_state'] = dict(
        height_z_m=0.0, height_m=0.0, along_m=0.0, cross_m=0.0,
        bound_m=scenario_api.STAGING_INTEGRAL_BOUND_M, ki_per_s=scenario_api.STAGING_INTEGRAL_KI_PER_S,
        clamped=False, resets=2, last_reset_reason='mode_change:[6, 0]->[4, 3]',
    )
    sp_row = dict(
        message_type='phase_cell_stage_setpoint',
        position_ned_m=[0.0, 0.0, -82.82],
        command_speed_mps=-2.0,
        height_offset_m=0.428,
        north_offset_m=0.0,
        east_offset_m=0.0,
        integral_height_z_m=-0.248,
        integral_height_m=0.248,
        integral_along_m=0.0,
        integral_cross_m=0.0,
        integral_correction_ned_m=[0.0, 0.0, -0.248],
        integral_bound_m=scenario_api.STAGING_INTEGRAL_BOUND_M,
        integral_ki_per_s=scenario_api.STAGING_INTEGRAL_KI_PER_S,
        integral_dt_s=0.05,
        integral_clamped=False,
    )
    reset_row = dict(
        message_type='phase_cell_stage_integral_reset',
        reason='mode_change:[6, 0]->[4, 3]',
        axes='all',
        before={'height_z_m': -0.248, 'along_m': 0.0, 'cross_m': 0.0},
        after={'height_z_m': 0.0, 'along_m': 0.0, 'cross_m': 0.0},
        target_mode=[4, 3],
        previous_mode=[6, 0],
        command_speed_mps=None,
        resets=2,
    )
    idx = rows.index(loiter)
    rows.insert(idx, reset_row)
    rows.insert(idx, sp_row)
    write_rows(mavlink, rows)
    _, result = collect.finalize(tmp_path, scope, cell, landing, None)
    assert result['status'] == 'collected', result['reason']


@pytest.mark.parametrize('speed', [-2.0, 2.0, 5.05])
def test_loiter_trigger_leads_by_the_handover_latency(speed):
    # The trigger fires |speed| * LOITER_HANDOVER_LEAD_S before the plan's trigger point in the direction of motion.
    lead = abs(speed) * scenario_api.LOITER_HANDOVER_LEAD_S
    trigger = 10.0
    def crossed(along):
        return along + lead >= trigger if speed > 0 else along - lead <= trigger
    if speed > 0:
        assert not crossed(trigger - lead - 0.01) and crossed(trigger - lead)
    else:
        assert not crossed(trigger + lead + 0.01) and crossed(trigger + lead)
    assert scenario_api.LOITER_HANDOVER_LEAD_S == 0.4


def test_full_pack_staging_not_before_ms_enforced_by_scenario_and_audit(tmp_path, monkeypatch):
    scope = scope_api.checked_scope(scenario_id=scope_api.FULL_SCENARIO)
    wait_ms = scope['initial_battery']['staging_not_before_ms']
    assert wait_ms == 20_000

    # 1. Scenario staging honors the pinned full-pack staging_not_before_ms (20000 ms),
    # holding through 19999 ms and dispatching once elapsed >= 20000 ms.
    dispatched_at = []
    driver, rows, *_ = _stage_closed_loop_model(
        monkeypatch,
        z_sag_fn=lambda _t: 0.0,
        initial_height_err_m=0.0,
        start_along_m=0.0,
        loiter_along_m=0.0,
        limit_along_m=0.0,
        command_speed_mps=0.0,
        stage_deadline_s=72.0,
        staging_not_before_ms=wait_ms,
    )
    driver.full_pack = True
    driver.scope = scope
    driver.faults = ()
    # Drive boot clock explicitly: origin=1000, stay at 19999 ms elapsed, then cross 20000 ms.
    ticks = iter([1000, 1000 + wait_ms - 1, 1000 + wait_ms])
    last_tick = [1000]

    def clock():
        last_tick[0] = next(ticks, 1000 + wait_ms)
        return last_tick[0]

    driver.clock = clock

    def fake_dispatch(origin):
        dispatched_at.append((origin, last_tick[0]))
        driver.dispatched = True

    driver.dispatch = fake_dispatch
    driver.start()
    assert driver.dispatched is True
    assert dispatched_at == [(1000, 1000 + wait_ms)]
    # At least one staging setpoint was sent while elapsed == 19999 ms before dispatch.
    assert any(r.get('message_type') == 'phase_cell_stage_setpoint' for r in rows)

    # 2. Offline audit enforces elapsed_s * 1000 >= origin_boot_ms + staging_not_before_ms.
    scope_a, cell_a, landing_a = synthetic_attempt(tmp_path, full=True)
    mavlink, = tmp_path.glob('flight/episodes/*/mavlink.jsonl')
    orig_rows = [json.loads(line) for line in mavlink.read_text().splitlines()]
    for row in orig_rows:
        if row.get('message_type') == 'phase_cell_decision':
            row['origin_boot_ms'] = 25_000
            row['elapsed_s'] = 45.0  # exactly 20000 ms after origin_boot_ms
        elif row.get('message_type') == 'phase_cell_precommand_reserve':
            row['elapsed_s'] = 45.0
    write_rows(mavlink, orig_rows)
    _, result_ok = collect.finalize(tmp_path, scope_a, cell_a, landing_a, None)
    assert result_ok['status'] == 'collected', result_ok['reason']

    for row in orig_rows:
        if row.get('message_type') == 'phase_cell_decision':
            row['origin_boot_ms'] = 25_001  # elapsed_s*1000 - origin_boot_ms = 19999 ms < 20000 ms
    write_rows(mavlink, orig_rows)
    _, result_early = collect.finalize(tmp_path, scope_a, cell_a, landing_a, None)
    assert result_early['status'] == 'aborted'
    assert result_early['reason'] == 'archive_verification_failed:phase_cell_nominal_full_pack_unproven'


def _full_pack_moving_rtl_model(monkeypatch, *, start=63.56):
    driver, rows, *_ = _stage_closed_loop_model(
        monkeypatch, start_along_m=start, loiter_along_m=65.0, limit_along_m=136.78,
        command_speed_mps=1, initial_height_err_m=0, z_sag_fn=lambda _: 0,
        radius_tolerance_m=1.2, stage_deadline_s=20,
    )
    driver.full_pack = True
    driver.scope = dict(initial_battery=dict(nominal_floor_pct=75, staging_not_before_ms=0),
                        parameters=dict(MPC_ACC_HOR=3.0, MPC_ACC_HOR_MAX=5.0,
                                        MPC_JERK_AUTO=4.0, MPC_XY_VEL_MAX=5.5))
    driver.faults = ()
    return driver, rows


def test_full_pack_rtl_crosses_only_after_contiguous_settle(monkeypatch):
    driver, rows = _full_pack_moving_rtl_model(monkeypatch)
    now_ms = 0
    modes, setpoints, dispatched = [], [], []

    def sleep(s):
        nonlocal now_ms
        now_ms += round(s * 1000)

    monkeypatch.setattr(scenario_api, 'time', SimpleNamespace(
        monotonic=lambda: now_ms / 1000, monotonic_ns=lambda: now_ms * 1_000_000, sleep=sleep,
    ))
    driver.clock = lambda: now_ms
    driver.route.mav.command_long_send = lambda *_: None
    driver.stage_mode = lambda mode, *_args, **_kw: modes.append(mode)
    driver.dispatch = lambda origin: dispatched.append(origin)
    driver.send_setpoint = lambda _datum, _along, speed, **_kw: setpoints.append((now_ms, speed))
    driver._handle_staging_stale = lambda **_kw: None
    driver._update_staging_integral = lambda *_a, **_kw: None

    def frame(**_kw):
        if 2400 <= now_ms < 2450:
            return None, None  # Break the prior dwell even though the next pose is fresh.
        along = driver.stage['start_along_m'] if not driver.crossing else 64.7
        va = 4.0 if now_ms < 1600 else 0.1  # A high-speed pass within the position window.
        vc = 0.4 if 1600 <= now_ms < 1800 else 0.1
        if 2450 <= now_ms < 2600:
            along += 1.0  # Inside the signed position window, but too late to start the run-up.
        pose_ms = 2700 if 2700 <= now_ms < 2950 else now_ms  # Repeated pose then a 250 ms gap.
        return (StageFrame(along, 83, along, 0, va, va, scenario_api.OFFBOARD,
                           True, True, True, 98, cross_velocity_mps=vc), {'local_boot_ms': pose_ms})

    driver._read_staging_frame = frame
    driver.start()
    settled, = [r for r in rows if r['message_type'] == 'phase_cell_stage_settled']
    assert (settled['first_boot_ms'], settled['boot_ms'], settled['dwell_ms']) == (2600, 3600, 1000)
    assert next(t for t, speed in setpoints if speed) == 3600
    assert modes == [scenario_api.OFFBOARD, scenario_api.AUTO_LOITER] and dispatched == [0]
    trigger, = [r for r in rows if r['message_type'] == 'phase_cell_loiter_trigger']
    assert trigger['lead_m'] == pytest.approx(0.4) and trigger['command_margin_mps'] == 0


@pytest.mark.parametrize('along,cross,crossing,swept,ok', [
    (18, 0.62, False, 10.0, True),  # Swept approach, archived worst case.
    (18, 1.61, False, 10.0, False),
    (18, 1.01, False, 1.0, False),  # Constrained by a smaller preflight sweep.
    (18, 0.62, False, None, False),  # No authorization: signed threshold.
    (63.56, 0.62, False, 10.0, False),  # Same reading at the start of the entry band.
    (63, 0.62, True, 10.0, False),  # Starts early inside position window; still strict.
])
def test_rtl_transit_cross_track_only_before_entry(monkeypatch, along, cross, crossing, swept, ok):
    driver, rows = _full_pack_moving_rtl_model(monkeypatch)
    driver._swept_transit_cross_track_m, driver.crossing = swept, crossing
    original = driver._fresh_sample
    a, b = driver.direction

    def sample(name, *_args, **_kw):
        value = original(name, *_args, **_kw)
        if name == 'GLOBAL_POSITION_INT':
            return dict(value, lat=(a * along - b * cross) * 1e7, lon=(b * along + a * cross) * 1e7)
        if name == 'BATTERY_STATUS':
            return dict(value, battery_remaining=98)
        return value

    driver._fresh_sample = sample
    if ok:
        frame, *_ = driver._read_control_frame()
        assert frame.cross_m == pytest.approx(cross)
        assert stage_rejection(frame, driver.stage, driver.cell, driver.plan['target'], floor=None,
                               pad_radius=15) == 'route_fence'  # The command gate never uses the transit allowance.
    else:
        with pytest.raises(PhaseAbort, match='^route_fence$'):
            driver._read_control_frame()
        assert rows[-1]['package_corridor_ok'] and not rows[-1]['beyond']


def test_rtl_runup_rejects_before_any_staging_command(monkeypatch):
    driver, rows = _full_pack_moving_rtl_model(monkeypatch, start=64.95)
    writes = []
    driver.route.mav.command_long_send = lambda *a: writes.append(a)
    with pytest.raises(PhaseAbort, match='^staging_runup_infeasible$'):
        driver.start()
    assert not writes
    screen, abort = rows
    assert screen['reason'] == abort['runup']['reason'] == 'hard_acceleration_distance'
    assert screen['runup_m'] == pytest.approx(0.05)
    assert screen['hard_min_m'] == pytest.approx(0.1)
    assert screen['nominal_min_m'] == pytest.approx(1 / 6)
    assert screen['nominal_latest_start_m'] == pytest.approx(65 - 0.4 - 1 / 6)


def test_rtl_settle_clock_discontinuity_resets_dwell():
    settle = scenario_api.RtlStartSettle()
    for ms in (0, 250, 500, 500, 500, 751, 1000, 100, 350, 600, 850):
        assert not settle.update(ms, True)
    assert settle.update(1100, True)


def test_collector_stage_check_uses_plan_specific_radius_tolerance():
    scope = scope_api.checked_scope(scenario_id=scope_api.FULL_SCENARIO)
    pad_radius = scope['pad']['radius_m']
    hover_cell = next(c for c in scope['land_controls'] if c['cell_id'] == 'land-h85-hover')
    moving_land = next(c for c in scope['land_controls'] if c['cell_id'] == 'land-h85-moving')
    rtl_v3 = next(c for c in scope['cells'] if c['cell_id'] == 'rtl-r1-h1-v3')

    # Hover cell stays on fixed 0.82 m tolerance: 0.82 passes, 0.83 misses.
    hover_stage = dict(radius_tolerance_m=0.82, height_tolerance_m=0.16, speed_tolerance_mps=1.11,
                       cross_track_m=0.48, start_along_m=0, loiter_along_m=0, limit_along_m=0,
                       command_speed_mps=0, stage_deadline_s=72, native_time_upper_s=105,
                       native_energy_upper_wh=36.43)
    hover_target = dict(radius_m=0, height_m=85, entry_speed_mps=0)
    hover_frame = StageFrame(0.82, 85.0, -0.82, 0.0, 0.0, 0.05, (4, 3), True, True, True, 95)
    assert stage_rejection(hover_frame, hover_stage, hover_cell, hover_target,
                           floor=None, pad_radius=pad_radius) is None
    assert stage_rejection(replace(hover_frame, radius_m=0.83), hover_stage, hover_cell, hover_target,
                           floor=None, pad_radius=pad_radius) == 'radius_m_miss'

    # Moving LAND cell (2 m/s) uses plan radius_tolerance_m = 2.4 m: archived 0.92 m and 2.40 m pass, 2.41 m misses.
    land_stage = dict(hover_stage, radius_tolerance_m=2.4, start_along_m=3.06, limit_along_m=-7.58,
                      command_speed_mps=-2, stage_deadline_s=76)
    land_target = dict(radius_m=0, height_m=85, entry_speed_mps=2)
    land_frame = StageFrame(0.92, 84.99, -0.92, 0.08, -1.56, 1.59, (4, 3), True, True, True, 95)
    assert stage_rejection(land_frame, land_stage, moving_land, land_target,
                           floor=None, pad_radius=pad_radius) is None
    assert stage_rejection(replace(land_frame, radius_m=2.40), land_stage, moving_land, land_target,
                           floor=None, pad_radius=pad_radius) is None
    assert stage_rejection(replace(land_frame, radius_m=2.41), land_stage, moving_land, land_target,
                           floor=None, pad_radius=pad_radius) == 'radius_m_miss'

    # Moving RTL v3 cell (5.05 m/s) uses plan radius_tolerance_m = 6.06 m: 65 + 6.05 passes, 65 + 6.07 misses.
    rtl_stage = dict(hover_stage, radius_tolerance_m=6.06, start_along_m=0, loiter_along_m=65,
                     limit_along_m=136.78, command_speed_mps=5.0, stage_deadline_s=91,
                     native_time_upper_s=186, native_energy_upper_wh=64.836)
    rtl_target = dict(radius_m=65, height_m=84, entry_speed_mps=5.05)
    rtl_frame = StageFrame(71.05, 84.0, 71.05, 0.0, 5.0, 5.05, (4, 3), True, True, True, 95)
    assert stage_rejection(rtl_frame, rtl_stage, rtl_v3, rtl_target,
                           floor=None, pad_radius=pad_radius) is None
    assert stage_rejection(replace(rtl_frame, radius_m=71.07), rtl_stage, rtl_v3, rtl_target,
                           floor=None, pad_radius=pad_radius) == 'radius_m_miss'


@pytest.mark.parametrize(('case', 'expected_clause'), [
    ('allowed', 'allowed'),
    ('reason', 'reason'),
    ('generation', 'generation'),
    ('parameter_sha', 'parameter_sha'),
    ('timestamp_before_sent', 'timestamp_order'),
    ('timestamp_after_ack', 'timestamp_order'),
    ('frame_age', 'frame_age'),
    ('identity', 'identity'),
    ('identity_boot_no_sep', 'identity_boot'),
    ('identity_boot_wrong_container', 'identity_boot'),
    ('identity_boot_wrong_prearm_digest', 'identity_boot'),
    ('identity_boot_missing_started', 'identity_boot'),
    ('identity_boot_wrong_provider', 'identity_boot'),
    ('identity_boot_missing_window', 'identity_boot'),
    ('identity_boot_multi_px4_boot', 'identity_boot'),
    ('identity_boot_wrong_px4_boot', 'identity_boot'),
    ('identity_boot_wrong_poll_container', 'identity_boot'),
    ('counter_missing', 'counter_missing'),
    ('counter_boot_sha', 'counter_boot_sha'),
    ('counter_arm_us', 'counter_arm_us'),
    ('counter_hrt_age', 'counter_hrt_age'),
    ('counter_host_age', 'counter_host_age'),
    ('counter_monotonic', 'counter_monotonic'),
    ('battery_unavailable', 'battery_unavailable'),
    ('battery_wh_mismatch', 'battery_wh_mismatch'),
    ('elapsed_monotonic', 'elapsed_monotonic'),
    ('battery_floor', 'battery_floor'),
    ('stage_rejection', 'stage_rejection'),
    ('reserve_rejection', 'reserve_rejection'),
])
def test_precommand_reserve_every_named_clause(tmp_path, case, expected_clause):
    from multidetect.sim_teacher.x1_sitl_electrical_counter import MAX_AGE_US

    scope, cell, landing = synthetic_attempt(tmp_path, full=True)
    mavlink, = tmp_path.glob('flight/episodes/*/mavlink.jsonl')
    rows = [json.loads(line) for line in mavlink.read_text().splitlines()]
    last, = (row for row in rows if row['message_type'] == 'phase_cell_precommand_reserve')
    command, = (row for row in rows if row['message_type'] == 'scenario_native_command')
    handoff, = (row for row in rows if row['message_type'] == 'scenario_native_handoff')
    prearm, = (row for row in rows if row['message_type'] == 'phase_cell_prearm')
    decision, = (row for row in rows if row['message_type'] == 'phase_cell_decision')
    provider, = (row for row in rows if row['message_type'] == 'scenario_visible_provider')

    if case == 'allowed':
        last['allowed'] = False
    elif case == 'reason':
        last['reason'] = 'forced'
    elif case == 'generation':
        last['generation'] = 1
    elif case == 'parameter_sha':
        last['parameter_sha256'] = '0' * 64
    elif case == 'timestamp_before_sent':
        last['frame_id'] = str(command['sent_monotonic_ns'] - 1)
    elif case == 'timestamp_after_ack':
        last['receive_monotonic_ns'] = command['ack_monotonic_ns'] + 1
    elif case == 'frame_age':
        over = int(last['frame_id']) + MAX_AGE_US * 1000 + 1
        last['receive_monotonic_ns'] = over
        command['ack_monotonic_ns'] = over + 1
        handoff['ack_monotonic_ns'] = over + 1
        handoff['receive_monotonic_ns'] = over + 2
    elif case == 'identity':
        last['battery']['identity']['world_sha256'] = '0' * 64
    elif case == 'identity_boot_no_sep':
        last['battery']['identity']['boot'] = 'no-slash-boot'
        last['battery']['arm_epoch'] = 'no-slash-boot/episode-arm'
    elif case == 'identity_boot_wrong_container':
        other_boot = 'd' * 64 + '/2026-12-06T00:00:00Z'
        last['battery']['identity']['boot'] = other_boot
        last['battery']['arm_epoch'] = other_boot + '/episode-arm'
    elif case == 'identity_boot_wrong_prearm_digest':
        prearm['identity_boot_sha256'] = '0' * 64
    elif case == 'identity_boot_missing_started':
        rows = [row for row in rows if row.get('message_type') != 'collector_container_started']
    elif case == 'identity_boot_wrong_provider':
        provider['bridge_sha256'] = '0' * 64
    elif case == 'identity_boot_missing_window':
        rows = [row for row in rows if not (
            row.get('message_type') == 'scenario_visible_truth_poll' and row.get('event') == 'stream_window'
        )]
    elif case == 'identity_boot_multi_px4_boot':
        rows.append(dict(message_type='scenario_visible_truth_poll', event='stream_window',
                         thread=dict(container_id='c' * 64), boot='2:99999'))
    elif case == 'identity_boot_wrong_px4_boot':
        for row in rows:
            if row.get('message_type') == 'scenario_visible_truth_poll' and row.get('event') == 'stream_window':
                row['boot'] = '9:99999'
    elif case == 'identity_boot_wrong_poll_container':
        for row in rows:
            if row.get('message_type') == 'scenario_visible_truth_poll' and row.get('event') == 'started':
                row['thread']['container_id'] = 'd' * 64
    elif case == 'counter_missing':
        del last['counter']
    elif case == 'counter_boot_sha':
        last['counter']['process_boot_sha256'] = '0' * 64
    elif case == 'counter_arm_us':
        last['counter']['arm_us'] += 1
    elif case == 'counter_hrt_age':
        last['counter']['source_us'] = last['frame_hrt_us'] - MAX_AGE_US - 1
    elif case == 'counter_host_age':
        last['counter']['host_us'] = int(last['frame_id']) // 1000 - MAX_AGE_US - 1
    elif case == 'counter_monotonic':
        last['counter']['used_hj_upper'] -= 1
    elif case == 'battery_unavailable':
        last['battery']['source_us'] -= MAX_AGE_US + 1
    elif case == 'battery_wh_mismatch':
        last['battery_wh'][0] = round(last['battery_wh'][0] + 0.1, 1)
    elif case == 'elapsed_monotonic':
        last['elapsed_s'] = decision['elapsed_s'] - 0.001
    elif case == 'battery_floor':
        last['frame']['battery_pct'] = scope['initial_battery']['nominal_floor_pct'] - 1
    elif case == 'stage_rejection':
        last['frame']['mode'] = [6, 0]
    elif case == 'reserve_rejection':
        last['counter']['used_hj_upper'] = ceil((last['battery_wh'][0] - 67.056) * 36)
    else:
        raise AssertionError(case)

    write_rows(mavlink, rows)
    _, result = collect.finalize(tmp_path, scope, cell, landing, None)
    assert result['status'] == 'aborted'
    assert result['reason'] == f'archive_verification_failed:phase_cell_precommand_reserve_unproven:{expected_clause}'


def test_precommand_reserve_accepts_archived_flight_without_prearm_identity_boot_sha256(tmp_path):
    """Archives recorded before prearm emitted identity_boot_sha256 still verify via container+process boot chain."""
    scope, cell, landing = synthetic_attempt(tmp_path, full=True)
    mavlink, = tmp_path.glob('flight/episodes/*/mavlink.jsonl')
    rows = [json.loads(line) for line in mavlink.read_text().splitlines()]
    prearm, = (row for row in rows if row['message_type'] == 'phase_cell_prearm')
    del prearm['identity_boot_sha256']
    write_rows(mavlink, rows)
    _, result = collect.finalize(tmp_path, scope, cell, landing, None)
    assert result['status'] == 'collected', result['reason']

    # Removing the container-to-process-boot cryptographic link must still fail closed.
    rows = [row for row in rows if not (
        row.get('message_type') == 'scenario_visible_truth_poll' and row.get('event') == 'stream_window'
    )]
    write_rows(mavlink, rows)
    _, rejected = collect.finalize(tmp_path, scope, cell, landing, None)
    assert rejected['status'] == 'aborted'
    assert rejected['reason'] == 'archive_verification_failed:phase_cell_precommand_reserve_unproven:identity_boot'


def test_dispatch_retries_a_stale_control_frame_for_stationary_cells_only():
    # Source-level contract: the stale-tolerant read is used only before the last attempt of a stationary cell, and
    # send_native keeps the strict single-shot read_frame (abort_on_stale default True).
    import inspect
    src = inspect.getsource(scenario_api.PhaseCellScenario.dispatch)
    assert 'abort_on_stale=False' in src and 'is_stationary and attempt < max_attempts' in src
    assert 'abort_on_stale' not in inspect.getsource(scenario_api.PhaseCellScenario.send_native)


@pytest.mark.parametrize('scenario_id', sorted(scope_api.DIRECT_RTL_SCENARIOS))
def test_v3_direct_rtl_start_has_no_loiter(monkeypatch, scenario_id):
    driver, _ = _full_pack_moving_rtl_model(monkeypatch, start=55)
    scope = scope_api.checked_scope(scenario_id=scenario_id)
    driver.scope.update(scenario_id=scenario_id)
    driver.cell = scope['cells'][0]
    command_speed = scope.get('staging_command_speed_mps', 5.0)
    driver.stage['command_speed_mps'] = command_speed
    driver.plan['target']['entry_speed_mps'] = 5.05
    now_ms = 0
    observed = []

    def sleep(seconds):
        nonlocal now_ms
        now_ms += round(seconds * 1000)

    monkeypatch.setattr(scenario_api, 'time', SimpleNamespace(
        monotonic=lambda: now_ms / 1000, monotonic_ns=lambda: now_ms * 1_000_000, sleep=sleep,
    ))
    driver.clock = lambda: now_ms
    driver.route.mav.command_long_send = lambda *_: pytest.fail('unexpected staging command')
    driver.stage_mode = lambda mode, *_a, **_kw: observed.append(mode)
    driver.dispatch = lambda origin: observed.append(('dispatch', origin, driver._direct_last_setpoint_ns))
    driver.send_setpoint = lambda _datum, _along, speed, **_kw: observed.append(('setpoint', speed))
    driver._update_staging_integral = lambda *_a, **_kw: None

    def frame(**_kw):
        # 64 m would have passed the old 2 m lead. The direct path waits for 65 m.
        along, speed = ((55, 0) if not driver.crossing else (64 if now_ms < 2200 else 65, 5.05))
        return (StageFrame(along, driver.plan['target']['height_m'], along, 0, speed, speed,
                           scenario_api.OFFBOARD, True, True, True, 98, 0), {'local_boot_ms': now_ms})

    driver._read_staging_frame = frame
    driver.start()
    assert [event for event in observed if event in (scenario_api.OFFBOARD, scenario_api.AUTO_LOITER)] == [scenario_api.OFFBOARD]
    assert observed[-2:] == [('setpoint', command_speed), ('dispatch', 0, 2_200_000_000)]


@pytest.mark.parametrize(('mutation', 'rejection'), [
    (None, None),
    ('entry_speed', 'entry_speed_mps_miss'),
    ('decision_height', 'height_m_miss'),
    ('prewrite_height', 'height_m_miss'),
    ('frame_mode', 'entry_mode_or_fault_generation_changed'),
    ('late_mode', 'entry_mode_or_fault_generation_changed'),
    ('proof_age', 'entry_proof_stale_at_dispatch'),
    ('pose_age', 'entry_proof_stale_at_dispatch'),
    ('energy_edge', 'energy_reserve'),
    ('ack_denied', 'native_ack_not_accepted'),
])
@pytest.mark.parametrize('scenario_id', sorted(scope_api.DIRECT_RTL_SCENARIOS))
def test_v3_direct_rtl_write_and_confirm(monkeypatch, mutation, rejection, scenario_id):
    from scripts.x1_phase_cell_audit import _direct_handover_ns
    from multidetect.sim_teacher.x1_native_handoff import AUTO_RTL

    driver_scope = scope_api.checked_scope(scenario_id=scenario_id)
    command_speed = driver_scope.get('staging_command_speed_mps', 5.0)
    driver, rows, sent, claim_calls, _, advance_ms = _dispatch_retry_driver(monkeypatch, command_speed_mps=command_speed)
    driver.scope = driver_scope
    driver.full_pack = True
    driver.cell = driver.scope['cells'][0]
    driver.plan['target']['entry_speed_mps'] = 5.05
    b4 = scenario_id == scope_api.LONG57_202_V2_SCENARIO
    if b4:
        assert driver.cell['height_m'] == [84]
        driver.plan['target'].update(radius_m=202, height_m=84)
        driver.stage.update(radius_tolerance_m=3.57, height_tolerance_m=.16, speed_tolerance_mps=1.11,
                            cross_track_m=.48, start_along_m=123.05, loiter_along_m=202, limit_along_m=277.07)
    driver.provider.parameters.generation = 0
    base_evidence = driver.provider.evidence
    base_read = driver.read_frame
    time_ns = scenario_api.time.monotonic_ns
    driver._direct_last_setpoint_ns = time_ns()
    heartbeat = [scenario_api.OFFBOARD, time_ns()]
    driver.provider.wait_for_fresh_uorb = lambda: pytest.fail('direct RTL waited while crossing')

    @dataclass
    class RawVoltage:
        voltage_v: float
        source_us: int

    def evidence(*args):
        stamp, path, truth, raw, _, counter = base_evidence(*args)[0]
        budget = driver.package.document['budget']
        required = scope_api.battery_sufficiency_required_wh(driver_scope, budget, driver.stage)
        pack = float(required + 1) if mutation == 'energy_edge' else 95.0
        path.ground_speed_upper_mps = 5.05
        stamp.fault_generation = 0
        return (stamp, path, truth, RawVoltage(raw.voltage_v, raw.source_us),
                SimpleNamespace(b=(pack, pack + .1)), counter), None

    def read_frame(**kwargs):
        frame, state, now, point, samples = base_read(**kwargs)
        precommand = driver.route_gate.owner == 'native'
        if precommand and mutation == 'pose_age':
            state.received_monotonic_ns['GLOBAL_POSITION_INT'] = now - 499_000_000
        mode = scenario_api.AUTO_LOITER if precommand and mutation == 'frame_mode' else scenario_api.OFFBOARD
        speed_upper = 4.99 if mutation == 'entry_speed' else 5.05
        height_fail = mutation == ('prewrite_height' if precommand else 'decision_height')
        if b4:
            # A singleton is the reviewed point, not a zero-width measured band.
            radius, height = 202, 84.17 if height_fail else 84.15
        else:
            radius = frame.radius_m
            height = driver.plan['target']['height_m'] + (2 if height_fail else 0)
        return (replace(frame, radius_m=radius, along_m=radius, height_m=height, mode=mode,
                        battery_pct=98, speed_upper_mps=speed_upper), state, now, point, samples)

    def peer_state():
        mode, ns = heartbeat
        row = dict(custom_mode=mode[0] << 16 | mode[1] << 24, base_mode=128,
                   _source_system=1, _source_component=1, receive_monotonic_ns=ns)
        return SimpleNamespace(get=lambda name: row if name == 'HEARTBEAT' else None,
                               received_monotonic_ns={'HEARTBEAT': ns})

    def fresh_heartbeat(name):
        if mutation == 'late_mode':
            heartbeat[:] = scenario_api.AUTO_LOITER, time_ns()
        return peer_state().get(name)

    def wait_ack(command, _timeout, *, after_ns):
        assert command == 20 and len(sent) == 1 and after_ns <= time_ns()
        advance_ms(5)
        return {'result': 2 if mutation == 'ack_denied' else 0}

    def send_native(*args):
        if mutation == 'proof_age':
            advance_ms(510)
        return driver.send_native(*args)

    driver.provider.evidence = evidence
    driver.read_frame = read_frame
    driver._fresh_sample = fresh_heartbeat
    driver.mark('phase_cell_stage_mode_confirmed', mode=list(scenario_api.OFFBOARD), heartbeat_ns=heartbeat[1])
    driver.native = scenario_api.NativeHandoffPort(
        SimpleNamespace(mav=SimpleNamespace(command_long_send=send_native)),
        SimpleNamespace(latest_control_state=peer_state), driver.route_gate, rows.append,
        wait_ack=wait_ack, peer=(1, 1), monotonic_ns=time_ns,
    )
    driver.native.audit_wire_v2 = True
    if rejection:
        with pytest.raises(PhaseAbort, match=rejection):
            driver.dispatch(10_000)
        assert len(sent) == (mutation == 'ack_denied')
        assert not any(row['message_type'] == 'phase_cell_dispatch_retry' for row in rows)
        if mutation in ('decision_height', 'prewrite_height'):
            decision, = [row for row in rows if row['message_type'] == 'phase_cell_decision']
            assert decision['allowed'] is (mutation == 'prewrite_height')
            prewrite = [row for row in rows if row['message_type'] == 'phase_cell_precommand_reserve']
            # The raw-frame geometry veto precedes the pre-write reserve receipt.
            assert not prewrite
            assert claim_calls['native'] == (mutation == 'prewrite_height')
            abort, = [row for row in rows if row['message_type'] == 'phase_cell_abort']
            assert abort['reason'] == 'height_m_miss' and not abort['dispatched']
        return

    driver.dispatch(10_000)
    command, = [row for row in rows if row['message_type'] == 'scenario_native_command']
    assert command['mode_before'] == [6, 0] and command['expected_mode'] == [4, 5]
    assert sent == [(1, 1, 20, 0, *([0] * 7))] and claim_calls['native'] == 1
    assert driver.native.poll() == 'pending'
    heartbeat[:] = AUTO_RTL, command['ack_monotonic_ns']  # Simultaneous is not a fresh readback.
    assert driver.native.poll() == 'pending'
    advance_ms(10)
    heartbeat[:] = AUTO_RTL, time_ns()
    assert driver.native.poll() == 'confirmed'
    with pytest.raises(PhaseAbort, match='route_ownership_unavailable'):
        driver.native.rtl()
    assert len(sent) == 1
    handoff, = [row for row in rows if row['message_type'] == 'scenario_native_handoff']
    decision, = [row for row in rows if row['message_type'] == 'phase_cell_decision']
    precommand, = [row for row in rows if row['message_type'] == 'phase_cell_precommand_reserve']
    if scenario_id == scope_api.V3C200_SCENARIO:
        gates = [row['energy_gate'] for row in rows if 'energy_gate' in row]
        assert gates == [dict(battery_lower_wh=95.0, counter_used_upper_wh=1.0,
            required_wh=47.52, remaining_wh=94.0, margin_wh=46.48)] * 2
    times = (int(decision['frame_id']), int(precommand['frame_id']), driver.scope['handover'])
    assert _direct_handover_ns(rows, command, handoff, *times) <= times[0]
    loiter = dict(message_type='phase_cell_stage_mode_send', requested=[4, 3])
    with pytest.raises(ValueError, match='phase_cell_direct_rtl_handover_unproven'):
        _direct_handover_ns(rows + [loiter], command, handoff, *times)


def test_prearm_anchor_wait_covers_observed_truth_start_latency():
    # G12: first truth arrived 61.6-101.0 s after episode creation while prepare() may start 33 s after creation.
    from scripts import x1_phase_cell_scenario as scenario
    assert scenario.PREARM_ANCHOR_WAIT_S >= 101.0 - 33.0
    assert scenario.PREARM_ANCHOR_WAIT_S > scenario.CONFIRM_TIMEOUT_S
    source = Path(scenario.__file__).read_text()
    assert source.count('max(CONFIRM_TIMEOUT_S, PREARM_ANCHOR_WAIT_S)') == 1
    # The post-command confirmation windows keep their own bound.
    assert source.count('time.monotonic() + CONFIRM_TIMEOUT_S') >= 2
