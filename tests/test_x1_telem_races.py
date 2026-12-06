# ruff: noqa: F401, F811 -- pytest resolves imported fixtures by name.
"""Regression tests for shared telemetry freshness races (Races A, B, C) and real staleness vetoes."""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from io import BytesIO
from types import SimpleNamespace

import pytest

from multidetect.autonomy.x1_mission_first import Quality
from multidetect.autonomy.x1_sitl_policy import RETASK_EVENT_PROFILE_ID
from multidetect.autonomy.x1_visible_calibration import MAX_AGE_US, PX4_PIN, SitlIdentity
from multidetect.sim_teacher import x1_visible_provider as adapter
from multidetect.sim_teacher.streams import MavlinkReader, MavlinkState
from multidetect.sim_teacher.target_tracking import WorldTarget
from multidetect.sim_teacher.x1_scenario import heartbeat_max_age_ms
from scripts import collect_sim_teacher_episodes as collector
from test_x1_mission_first_assumed_sim import inputs
from test_x1_retask_event_v2 import retask_case
from test_x1_visible_calibration import c1


def _run_reader(messages, *, clock_ns=None):
    queue = list(messages)
    clocks = iter(clock_ns) if clock_ns is not None else iter(range(1_000_000_000, 2_000_000_000, 1_000_000))

    def recv_msg():
        if queue:
            return queue.pop(0)
        reader._stop.set()
        return None

    reader = MavlinkReader(SimpleNamespace(recv_msg=recv_msg), clock=lambda: next(clocks))
    reader._run()
    assert reader.error is None
    return reader


@pytest.mark.parametrize(
    "older_name, gpi_boot_ms, older_boot_ms",
    [
        # T034153Z step 4: SCALED_PRESSURE arrived -64 ms older right after GLOBAL_POSITION_INT.
        ("SCALED_PRESSURE", 140_044, 139_980),
        # T040427Z step 4: ATTITUDE_TARGET arrived -4 ms older right after GLOBAL_POSITION_INT.
        ("ATTITUDE_TARGET", 132_548, 132_544),
    ],
)
def test_race_a1_older_unrelated_messages_do_not_regress_vehicle_boot_clock(
    older_name, gpi_boot_ms, older_boot_ms
):
    reader = _run_reader(
        [
            {
                "type": "GLOBAL_POSITION_INT",
                "lat": 420_000_000,
                "lon": -930_000_000,
                "alt": 400_000,
                "relative_alt": 85_000,
                "time_boot_ms": gpi_boot_ms,
            },
            {"type": older_name, "time_boot_ms": older_boot_ms},
        ],
        clock_ns=[10_000_000_000, 10_007_000_000],
    )
    state = reader.latest_control_state()
    assert state.vehicle_time_boot_ms == gpi_boot_ms
    # Raw diagnostic stamp still records the older packet for debugging.
    assert reader.last_message_vehicle_ms == older_boot_ms
    assert collector._fresh_track_position(state, now_ns=10_014_000_000) == WorldTarget(42, -93, 400)


def test_race_a1_real_position_staleness_still_vetoed():
    # (1) Vehicle clock advances > 200 ms past GLOBAL_POSITION_INT while position stops updating.
    reader = _run_reader(
        [
            {
                "type": "GLOBAL_POSITION_INT",
                "lat": 420_000_000,
                "lon": -930_000_000,
                "alt": 400_000,
                "relative_alt": 85_000,
                "time_boot_ms": 140_044,
            },
            {"type": "ATTITUDE", "time_boot_ms": 140_245},
        ],
        clock_ns=[10_000_000_000, 10_050_000_000],
    )
    state = reader.latest_control_state()
    assert state.vehicle_time_boot_ms == 140_245
    assert collector._fresh_track_position(state, now_ns=10_060_000_000) is None

    # (2) Link dead / paused: host clock advances > 200 ms with no new messages.
    paused = _run_reader(
        [
            {
                "type": "GLOBAL_POSITION_INT",
                "lat": 420_000_000,
                "lon": -930_000_000,
                "alt": 400_000,
                "relative_alt": 85_000,
                "time_boot_ms": 140_044,
            },
        ],
        clock_ns=[10_000_000_000],
    ).latest_control_state()
    assert collector._fresh_track_position(paused, now_ns=10_201_000_000) is None

    # (3) _fresh_track_position itself still rejects a regressed clock if constructed directly.
    paused.vehicle_time_boot_ms = 140_000
    assert collector._fresh_track_position(paused, now_ns=10_010_000_000) is None


@pytest.fixture
def retask_provider(retask_case, monkeypatch):
    (package, _, _, capture, terrain, calibration), kwargs = retask_case
    cap = calibration["mission_first_policy"]
    assert cap.profile_id == RETASK_EVENT_PROFILE_ID
    provider = adapter.SitlVisibleProvider(
        cap,
        capture.template_bytes,
        capture.profile_bytes,
        terrain=terrain,
        revision=1,
        home=capture.home_ne_m if hasattr(capture, "home_ne_m") else (0.0, 0.0),
        pad={"elevation_error_m": 1.0},
    )
    identity = SitlIdentity(
        cap.image_id,
        PX4_PIN,
        cap.world_sha256,
        "d" * 64,
        adapter._PX4_SHA,
        "isolated-sitl",
        cap.run_nonce,
        "owned-boot",
        1,
        1,
    )
    monkeypatch.setattr(adapter, "_inspect", lambda *_: (identity, identity.model_sha256))
    monkeypatch.setattr(
        adapter,
        "Thread",
        lambda **_: SimpleNamespace(start=lambda: None, join=lambda **_: None, is_alive=lambda: False),
    )
    params = {
        **adapter._BATTERY_PINS,
        **provider.native,
        "COM_LOW_BAT_ACT": 2,
        "BAT_LOW_THR": 0.2,
        "BAT_CRIT_THR": 0.1,
        "BAT_EMERGEN_THR": 0.05,
        "SIM_BAT_DRAIN": 1800,
        "SIM_BAT_MIN_PCT": 50,
    }
    provider.prepare(
        docker="docker",
        container="container",
        world="world.sdf",
        peer=(1, 1),
        command=None,
        get_param=params.__getitem__,
        record=lambda _: None,
        still_air=True,
        watchdog=lambda *_: True,
        watchdog_margin_s=120,
    )
    yield provider, params
    provider.close()


def _retask_state(
    provider,
    *,
    boot_ms=97_544,
    now_ns=320_970_632_616_029,
    gps_offset_ms=0,
    gps_age_ms=8,
    global_offset_ms=0,
    local_offset_ms=0,
    hb_age_ms=512,
    reset_age_ms=20,
    voltage=16.128,
    battery_age_ms=80,
    battery_wire_offset_ms=-80,
    seed_uorb=True,
):
    hrt = boot_ms * 1000
    home_row = dict(latitude=420150000, longitude=-937100000, altitude=318641)
    alt = 399_634
    rows = {
        "GPS_RAW_INT": dict(fix_type=3, time_usec=(boot_ms + gps_offset_ms) * 1000),
        "GLOBAL_POSITION_INT": dict(
            lat=420151045,
            lon=-937100000,
            alt=alt,
            relative_alt=alt - home_row["altitude"],
            time_boot_ms=boot_ms + global_offset_ms,
        ),
        "LOCAL_POSITION_NED": dict(
            x=10.0,
            y=0.0,
            z=-81.0,
            vx=16.0,
            vy=-2.5,
            vz=0.0,
            time_boot_ms=boot_ms + local_offset_ms,
        ),
        "HOME_POSITION": home_row,
        "HEARTBEAT": dict(custom_mode=393216, base_mode=145, system_status=4),
        "EXTENDED_SYS_STATE": dict(vtol_state=4, landed_state=2),
        "BATTERY_STATUS": dict(
            id=0,
            current_battery=-1,
            current_consumed=0,
            energy_consumed=-1,
            voltages=[round(voltage * 1000)] + [65535] * 9,
            charge_state=1,
            fault_bitmask=0,
            battery_remaining=97,
        ),
    }
    rows = {k: {**v, "_source_system": 1, "_source_component": 1} for k, v in rows.items()}
    received_ns = {
        "GPS_RAW_INT": now_ns - int(gps_age_ms * 1_000_000),
        "GLOBAL_POSITION_INT": now_ns - 18_000_000,
        "LOCAL_POSITION_NED": now_ns - 18_000_000,
        "HOME_POSITION": now_ns - 2_265_000_000,
        "HEARTBEAT": now_ns - int(hb_age_ms * 1_000_000),
        "EXTENDED_SYS_STATE": now_ns - 79_000_000,
        "BATTERY_STATUS": now_ns - int(battery_age_ms * 1_000_000),
    }
    state = MavlinkState(
        messages=rows,
        received_monotonic_ns=received_ns,
        vehicle_time_boot_ms=boot_ms,
        received_vehicle_ms={
            **{name: boot_ms for name in rows},
            "BATTERY_STATUS": boot_ms + battery_wire_offset_ms,
        },
    )
    if seed_uorb:
        provider.reset_state = (
            hrt - 12_000,
            now_ns - int(reset_age_ms * 1_000_000),
            (0,) * 4,
            hrt - 2_000_000,
        )
        provider._battery_samples.clear()
        provider._store_battery(
            provider.parameters, hrt - 40_000, now_ns - 60_000_000, now_ns - 50_000_000, voltage
        )
        provider._store_battery(
            provider.parameters, hrt - 20_000, now_ns - 40_000_000, now_ns - 30_000_000, voltage
        )
    return state, now_ns, boot_ms


@pytest.mark.parametrize(
    "gps_offset_ms, gps_age_ms, local_offset_ms, expect_ok, expected_gap",
    [
        # T041557Z step 2: GPS_RAW_INT leads GLOBAL_POSITION_INT / LOCAL_POSITION_NED by +4 ms.
        (4, 8, 0, True, None),
        # Corrupt/future GPS lead beyond MAX_AGE_US (500 ms) is still vetoed.
        (501, 8, 0, False, "gps_outside_frame_age"),
        # Genuinely stale GPS on PX4 HRT clock (> 500 ms old) is still vetoed.
        (-501, 8, 0, False, "gps_outside_frame_age"),
        # Genuinely stale GPS on host monotonic clock (link paused/dead > 500 ms) is still vetoed.
        (0, 501, 0, False, "fresh_peer_3d_gps_missing"),
        # GPS +4 ms ahead while LOCAL_POSITION_NED is -497 ms behind (total skew 501 ms > 500 ms) is still vetoed.
        (4, 8, -497, False, "position_source_skew_exceeded"),
    ],
)
def test_race_a2_gps_lead_admitted_and_overshoot_or_stale_vetoed_retask(
    retask_provider, gps_offset_ms, gps_age_ms, local_offset_ms, expect_ok, expected_gap
):
    provider, _ = retask_provider
    state, now_ns, boot_ms = _retask_state(
        provider,
        gps_offset_ms=gps_offset_ms,
        gps_age_ms=gps_age_ms,
        local_offset_ms=local_offset_ms,
    )
    capture, _ = provider(state=state, now_ns=now_ns, boot_ms=boot_ms, point=(10.0, 0.0, 399.6), index=2)
    if expect_ok:
        assert capture.scope.frame.hrt_us == (boot_ms + gps_offset_ms) * 1000
        assert capture.scope.position is not None
        assert capture.path is not None
        assert capture.gaps == ()
    else:
        assert capture.scope.position is None
        assert capture.path is None
        assert ("position", expected_gap) in capture.gaps


def test_race_a2_gps_lead_also_covered_in_mc_scope(retask_provider, monkeypatch):
    provider, _ = retask_provider
    # Verify advances_frame_to_global + GPS lead also works when mc_battery=True.
    monkeypatch.setattr(provider, "mc_battery", True)
    state, now_ns, boot_ms = _retask_state(
        provider, gps_offset_ms=4, gps_age_ms=8, local_offset_ms=0
    )
    capture, _ = provider(
        state=state, now_ns=now_ns, boot_ms=boot_ms, point=(10.0, 0.0, 399.6), index=0
    )
    assert capture.scope.frame.hrt_us == (boot_ms + 4) * 1000
    assert capture.scope.position is not None
    assert capture.path is not None


def test_race_b_t044438_heartbeat_1131ms_admitted_while_stale_hb_or_reset_vetoed(retask_provider):
    provider, _ = retask_provider
    # Exact T044438Z step 4 HEARTBEAT age (1131.12 ms) is within the existing 1500 ms bound:
    # with a fresh reset counter, path and clock both bind cleanly.
    assert heartbeat_max_age_ms(SimpleNamespace(mc_battery=False), "task", True) == 1500
    state, now_ns, boot_ms = _retask_state(
        provider,
        boot_ms=148_056,
        gps_offset_ms=-180,
        gps_age_ms=188.06,
        hb_age_ms=1131.12,
        reset_age_ms=25,
    )
    ok_capture, _ = provider(state=state, now_ns=now_ns, boot_ms=boot_ms, point=(10.0, 0.0, 399.6), index=4)
    assert ok_capture.path is not None
    assert ok_capture.clock is not None
    assert ok_capture.gaps == ()

    # Reproducing T044438Z step 4's actual failure: stale uORB reset_state (> 500 ms) drops capture.path.
    stale_reset_state, now_ns, boot_ms = _retask_state(
        provider,
        boot_ms=148_056,
        gps_offset_ms=-180,
        gps_age_ms=188.06,
        hb_age_ms=1131.12,
        reset_age_ms=501,
    )
    stale_reset_capture, _ = provider(
        state=stale_reset_state, now_ns=now_ns, boot_ms=boot_ms, point=(10.0, 0.0, 399.6), index=4
    )
    assert stale_reset_capture.path is None
    assert ("position", "reset_counter_outside_frame_age") in stale_reset_capture.gaps

    # Genuinely stale HEARTBEAT (> 1500 ms, e.g. link dead/paused) is still vetoed.
    stale_hb_state, now_ns, boot_ms = _retask_state(
        provider,
        boot_ms=148_056,
        gps_offset_ms=-180,
        gps_age_ms=188.06,
        hb_age_ms=1501,
        reset_age_ms=25,
    )
    stale_hb_capture, _ = provider(
        state=stale_hb_state, now_ns=now_ns, boot_ms=boot_ms, point=(10.0, 0.0, 399.6), index=4
    )
    assert stale_hb_capture.path is None
    assert stale_hb_capture.clock is None
    assert ("paths", "mode_readback_missing") in stale_hb_capture.gaps
    assert ("h", "heartbeat_unavailable") in stale_hb_capture.gaps


def test_race_c_persistent_uorb_stream_populates_samples_and_fences_boot(retask_provider, monkeypatch):
    provider, _ = retask_provider
    provider._battery_samples.clear()
    provider.reset_state = None
    clock_ns = 500_000_000_000
    monkeypatch.setattr(adapter.time, "monotonic_ns", lambda: clock_ns)
    control = BytesIO()

    def uorb_lines():
        nonlocal clock_ns
        # Cycle 1: first battery sample (unconfirmed) + reset sample.
        yield b"X1-UORB-READY 100:10\n"
        clock_ns += 5_000_000
        yield b"TOPIC: battery_status\n"
        yield b"    timestamp: 95600000\n"
        yield b"    voltage_v: 16.128\n"
        yield b"    connected: True\n"
        yield b"    current_a: -1.0\n"
        yield b"X1-UORB-DONE 0 100:10\n"
        yield b"X1-UORB-READY 100:10\n"
        clock_ns += 5_000_000
        yield b"TOPIC: vehicle_local_position\n"
        yield b"    timestamp: 95605000\n"
        yield b"    xy_reset_counter: 0\n"
        yield b"    z_reset_counter: 0\n"
        yield b"    vxy_reset_counter: 0\n"
        yield b"    vz_reset_counter: 0\n"
        yield b"X1-UORB-DONE 0 100:10\n"

        # Cycle 2: second battery sample (confirms generation!) + reset sample.
        yield b"X1-UORB-READY 100:10\n"
        clock_ns += 5_000_000
        yield b"TOPIC: battery_status\n"
        yield b"    timestamp: 95800000\n"
        yield b"    voltage_v: 16.128\n"
        yield b"    connected: True\n"
        yield b"    current_a: -1.0\n"
        yield b"X1-UORB-DONE 0 100:10\n"
        assert len(provider._battery_samples) == 2
        assert provider._battery_samples[-1][4] is True  # generation confirmed
        assert provider.reset_state is not None and provider.reset_state[0] == 95_605_000

        # Cycle 2 reset read observes PX4 boot change -> must clear cached samples and stop.
        yield b"X1-UORB-READY 100:10\n"
        yield b"X1-PX4-BOOT-CHANGED\n"

    @contextmanager
    def fake_stream(argv):
        assert argv[:6] == ["fake-docker", "exec", "-i", "fake-container", "/bin/sh", "-c"]
        assert argv[-2:] == [adapter._PX4, adapter._PX4 + "-listener"]
        yield control, uorb_lines()

    monkeypatch.setattr(provider, "_truth_stream", fake_stream)
    monkeypatch.setattr(provider, "_wait_poll_cycle", lambda _seen: None)
    provider._poll(None, docker="fake-docker", container_id="fake-container")
    assert control.getvalue() == (
        b"battery_status\nvehicle_local_position\nbattery_status\nvehicle_local_position\n"
    )
    assert len(provider._battery_samples) == 0
    assert provider.reset_state is None


def test_race_c_wait_for_fresh_uorb_recovers_stale_cache_deterministically(retask_provider):
    provider, _ = retask_provider
    # Seed stale (> 500 ms) battery and reset samples like step 2 under heavy host load.
    start_ns = time.monotonic_ns()
    boot_ms = 95_888
    stale_ns = start_ns - 650_000_000
    provider._battery_samples.clear()
    provider._store_battery(
        provider.parameters, (boot_ms - 500) * 1000, stale_ns - 20_000_000, stale_ns - 10_000_000, 16.128
    )
    provider._store_battery(
        provider.parameters, (boot_ms - 300) * 1000, stale_ns, stale_ns + 5_000_000, 16.128
    )
    provider.reset_state = (
        (boot_ms - 300) * 1000,
        stale_ns,
        (0, 0, 0, 0),
        (boot_ms - 2_000) * 1000,
    )

    # Background poller delivers the next real uORB publication ~35 ms after being woken.
    release = threading.Event()
    calls = {"battery_status": 0, "vehicle_local_position": 0}

    def delayed_command(_exe, topic, *_args):
        calls[topic] += 1
        release.wait(0.2)
        if topic == "battery_status":
            return (
                f"TOPIC: battery_status\n"
                f"    timestamp: {(boot_ms - 20) * 1000}\n"
                f"    voltage_v: 16.128\n"
                f"    connected: True\n"
                f"    current_a: -1.0\n"
            )
        return (
            f"TOPIC: vehicle_local_position\n"
            f"    timestamp: {(boot_ms - 10) * 1000}\n"
            f"    xy_reset_counter: 0\n"
            f"    z_reset_counter: 0\n"
            f"    vxy_reset_counter: 0\n"
            f"    vz_reset_counter: 0\n"
        )

    provider.thread = threading.Thread(target=provider._poll, args=(delayed_command,), daemon=True)
    provider.thread.start()
    try:
        timer = threading.Timer(0.035, release.set)
        timer.start()
        try:
            assert provider.wait_for_fresh_uorb(timeout_s=0.35) is True
        finally:
            timer.cancel()
        now_ns = time.monotonic_ns()
        assert provider._battery_samples[-1][0] == (boot_ms - 20) * 1000
        assert provider.reset_state is not None and provider.reset_state[0] == (boot_ms - 10) * 1000
        state, _, _ = _retask_state(
            provider, boot_ms=boot_ms, now_ns=now_ns, voltage=16.128, seed_uorb=False
        )
        # Re-run wait_for_fresh_uorb fast path: already fresh, returns immediately with 0 wait.
        t0 = time.monotonic()
        assert provider.wait_for_fresh_uorb(timeout_s=0.35) is True
        assert time.monotonic() - t0 < 0.02
        capture, producer = provider(
            state=state, now_ns=now_ns, boot_ms=boot_ms, point=(10.0, 0.0, 399.6), index=2
        )
        proof = producer.produce(capture.scope.frame, capture.scope.parameters, capture.raw_battery)
        assert capture.raw_battery is not None
        assert capture.raw_battery.source_us == (boot_ms - 20) * 1000
        assert proof.quality is Quality.VERIFIED
        assert proof.b is not None
        assert capture.path is not None
        assert capture.gaps == ()
    finally:
        provider.close()


def test_race_c_wait_for_fresh_uorb_still_vetoes_when_px4_paused_or_dead(retask_provider):
    provider, _ = retask_provider
    # Seed stale (> 500 ms) battery and reset samples.
    start_ns = time.monotonic_ns()
    boot_ms = 95_888
    stale_ns = start_ns - 650_000_000
    stale_hrt = (boot_ms - 300) * 1000
    provider._battery_samples.clear()
    provider._store_battery(
        provider.parameters, (boot_ms - 500) * 1000, stale_ns - 20_000_000, stale_ns - 10_000_000, 16.128
    )
    provider._store_battery(
        provider.parameters, stale_hrt, stale_ns, stale_ns + 5_000_000, 16.128
    )
    provider.reset_state = (
        stale_hrt,
        stale_ns,
        (0, 0, 0, 0),
        (boot_ms - 2_000) * 1000,
    )

    # Paused PX4 keeps returning the exact same old uORB timestamp forever (no new publication).
    def paused_command(_exe, topic, *_args):
        if topic == "battery_status":
            return (
                f"TOPIC: battery_status\n"
                f"    timestamp: {stale_hrt}\n"
                f"    voltage_v: 16.128\n"
                f"    connected: True\n"
                f"    current_a: -1.0\n"
            )
        return (
            f"TOPIC: vehicle_local_position\n"
            f"    timestamp: {stale_hrt}\n"
            f"    xy_reset_counter: 0\n"
            f"    z_reset_counter: 0\n"
            f"    vxy_reset_counter: 0\n"
            f"    vz_reset_counter: 0\n"
        )

    provider.thread = threading.Thread(target=provider._poll, args=(paused_command,), daemon=True)
    provider.thread.start()
    try:
        # Must time out cleanly without accepting the repeated stale publication as fresh.
        assert provider.wait_for_fresh_uorb(timeout_s=0.08) is False
        now_ns = time.monotonic_ns()
        state, _, _ = _retask_state(
            provider, boot_ms=boot_ms, now_ns=now_ns, voltage=16.128, seed_uorb=False
        )
        capture, producer = provider(
            state=state, now_ns=now_ns, boot_ms=boot_ms, point=(10.0, 0.0, 399.6), index=2
        )
        proof = producer.produce(capture.scope.frame, capture.scope.parameters, capture.raw_battery)
        assert capture.raw_battery is None
        assert proof.quality is Quality.MISSING
        assert proof.reason == "no_raw_voltage"
        assert capture.path is None
        assert ("position", "reset_counter_outside_frame_age") in capture.gaps
    finally:
        provider.close()


@pytest.mark.parametrize("prior_age_ms, expect_ok", [(120, True), (501, False)])
def test_race_c_fw_retask_prior_battery_wire_packet_handles_cross_stream_lead(
    retask_provider, prior_age_ms, expect_ok
):
    provider, _ = retask_provider
    state, now_ns, boot_ms = _retask_state(provider, boot_ms=95_888, battery_wire_offset_ms=8)
    latest = state.get("BATTERY_STATUS")
    prior = dict(latest)
    latest_ns = state.received_monotonic_ns["BATTERY_STATUS"]
    prior_ns = now_ns - prior_age_ms * 1_000_000
    state.battery_history = (
        (prior, prior_ns, boot_ms - prior_age_ms),
        (latest, latest_ns, boot_ms + 8),
    )
    capture, producer = provider(
        state=state, now_ns=now_ns, boot_ms=boot_ms, point=(10.0, 0.0, 399.6), index=2
    )
    proof = producer.produce(capture.scope.frame, capture.scope.parameters, capture.raw_battery)
    if expect_ok:
        assert capture.raw_battery is not None
        assert proof.quality is Quality.VERIFIED
        assert proof.b is not None
    else:
        assert capture.raw_battery is None
        assert proof.reason == "no_raw_voltage"


def test_race_c_uorb_poll_exec_shell_syntax_valid():
    import subprocess

    result = subprocess.run(
        ["/bin/sh", "-n"],
        input=adapter._UORB_POLL_EXEC,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_race_c_scenario_tick_waits_for_fresh_uorb_only_on_step_boundary():
    from multidetect.sim_teacher.x1_scenario import CollectorScenario

    waits = []
    scenario = object.__new__(CollectorScenario)
    scenario.check = lambda: None
    scenario.retask = SimpleNamespace(enter_tick=lambda _index: None)
    scenario.worker = SimpleNamespace(timeline=SimpleNamespace(origin=1))
    scenario.cadence_steps = ()
    scenario.decision = None
    scenario.last_observed_boot_ms = 100
    scenario.clock = lambda: 100
    scenario.motion_evidence = SimpleNamespace(
        visible_provider=SimpleNamespace(wait_for_fresh_uorb=lambda: waits.append(True))
    )

    scenario.tick(2, None, step_boundary=False)
    assert waits == []
    scenario.tick(2, None, step_boundary=True)
    assert waits == [True]

