"""Offline contracts for the isolated phase-cell collector and exact archive replay."""

from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, replace
import fcntl
import json
from math import ceil, hypot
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
    assert writes[-1]['position_ned_m'] == pytest.approx((0.015, -0.09, -82.616), abs=0.0005)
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
        'scenario_clock_started', 'phase_cell_stage_datum_rejected', 'phase_cell_abort',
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
    epoch, parameter = 'synthetic-container/123:456', 'a' * 64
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
                                'b' * 64, 'isolated-sitl', 'synthetic', epoch, 1, 1)
        sample = RawBatterySample(identity, hrt_frame, hrt_frame + offset, hrt_frame, 0, 'px4_hrt',
                                  0, parameter, 0, epoch + '/episode-arm', 16.15, 0.002, 0,
                                  hrt_frame, 0, 1, 0, True, False, True)
        stamp = FrameStamp(identity, frame_id, hrt_frame, hrt_frame + offset, 0, parameter, 0)
        b = SitlBatteryProducer(identity, epoch + '/episode-arm').produce(stamp, parameters, sample).b
        init = dict(battery_readback=asdict(parameters), generation=0, initial_battery_pct=100,
                    battery_wire_ns=(hrt_pre + offset) * 1000)
        frame = replace(GOOD_FRAME, battery_pct=97)
    event('phase_cell_prearm', parameters=scope['parameters'], peer=[1, 1], scope_sha256=scope['scope_sha256'],
          px4_revision=scope['px4_commit'], boot_sha256=boot, truth_hrt_us=hrt_pre,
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


@pytest.mark.parametrize('tamper', ['below_floor', 'stale_voltage', 'missing_counter'])
def test_offline_rederives_battery_sufficiency_at_command_write(tmp_path, tamper):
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
    assert result['reason'] == 'archive_verification_failed:phase_cell_precommand_reserve_unproven'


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
    counter = scope_api.check_counter(scope_api.FULL_COUNTER_PATH, scope)
    assert counter.scope_sha256 == scope['scope_sha256']
    assert counter.template_sha256 == scope_api.digest(scope_api.FULL_SCOPE_PATH.read_bytes())
    assert counter.review_sha256 is not None  # compute line approval record for the exact manifest bytes (4fc2a28f...)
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
