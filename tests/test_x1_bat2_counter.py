"""CPU replay of the opt-in MAVLink reader and frame evidence handoff."""

from types import SimpleNamespace

import pytest

from multidetect.sim_teacher.streams import MavlinkReader
from multidetect.sim_teacher.x1_bat2_counter import BAT2_ENV, BAT2_IMAGE, BAT2_SCOPE_ENV
from multidetect.sim_teacher.x1_live_clearance import LiveContinueEvidence
from multidetect.sim_teacher.x1_scenario import CollectorScenario

NS_PER_MS = 1_000_000
SCOPE = "a" * 64
CONTAINER = {"image_id": BAT2_IMAGE, "container_id": "b" * 64}
ENV = {BAT2_ENV: "1", BAT2_SCOPE_ENV: SCOPE}
EPOCH = [
    (100, "HEARTBEAT", {"base_mode": 29}),
    (101, "LOCAL_POSITION_NED", {"time_boot_ms": 401}),
    (110, "HEARTBEAT", {"base_mode": 157}),
    (111, "LOCAL_POSITION_NED", {"time_boot_ms": 411}),
]
BAT1 = {"id": 0, "current_consumed": 0, "energy_consumed": -1, "current_battery": -1,
        "battery_remaining": 58, "fault_bitmask": 0, "charge_state": 1}
BAT2 = {"id": 1, "current_consumed": 600, "energy_consumed": -1}


def _live():
    live = LiveContinueEvidence.__new__(LiveContinueEvidence)
    live._bat2_scope = SCOPE
    live.assumed_sim = {}
    live.budget = {"energy_wh": 95.04, "battery_capacity_wh": 95.04}
    live.battery_bounds = (16.2, 54, 0.1)
    live.consumption_high_water = {}
    return live


def _reader(events, counter):
    times = iter(ns * NS_PER_MS for ns, _, _ in events)
    rows = iter(dict(type=kind, _source_system=1, _source_component=1) | row
                for _, kind, row in events)

    def receive():
        row = next(rows, None)
        if row is None:
            reader._stop.set()
        return row

    connection = SimpleNamespace(recv_msg=receive)
    reader = MavlinkReader(connection, clock=times.__next__, bat2_counter=counter)
    reader._run()
    assert reader.error is None
    return reader.latest_control_state()


def _evidence(live, state, *, ms=120, boot=411):
    return live.bat2_counter_evidence(state=state, now_ns=ms * NS_PER_MS, boot_ms=boot)


@pytest.mark.parametrize("environ,container,scope", [
    ({}, CONTAINER, SCOPE),
    ({BAT2_ENV: "1"}, CONTAINER, SCOPE),
    ({BAT2_ENV: "0", BAT2_SCOPE_ENV: SCOPE}, CONTAINER, SCOPE),
    ({BAT2_ENV: "1", BAT2_SCOPE_ENV: "c" * 64}, CONTAINER, SCOPE),
    (ENV, {"image": BAT2_IMAGE, "container_id": "b" * 64}, SCOPE),
    (ENV, CONTAINER | {"image_id": "sha256:" + "f" * 64}, SCOPE),
    (ENV, CONTAINER | {"container_id": None}, SCOPE),
    (ENV, CONTAINER, None),
])
def test_requires_explicit_scope_and_inspected_electrical_image(environ, container, scope):
    live = _live()
    live._bat2_scope = scope
    assert live.start_bat2_counter(container, "episode-1", environ) is None
    state = _reader([*EPOCH, (112, "BATTERY_STATUS", BAT2)], None)
    assert _evidence(live, state) is None


def test_interleaved_ids_and_unchanged_executor_energy():
    live = _live()
    counter = live.start_bat2_counter(CONTAINER, "episode-1", ENV)
    state = _reader([*EPOCH, (112, "BATTERY_STATUS", BAT2),
                     (114, "BATTERY_STATUS", BAT1), (115, "BATTERY_STATUS", BAT2 | {"id": True}),
                     (116, "BATTERY_STATUS", BAT2 | {"_source_component": 42})], counter)
    evidence = _evidence(live, state)
    assert evidence.current_consumed_mah == 600
    assert evidence.used_wh_upper_at_packet == pytest.approx(10.0968)
    assert evidence.packet_received_ns == 112 * NS_PER_MS
    assert evidence.frame_received_ns == 120 * NS_PER_MS
    assert evidence.arm_received_ns == 110 * NS_PER_MS
    assert evidence.frame_boot_ms == evidence.preceding_pose_boot_ms == 411
    assert evidence.scope_sha256 == SCOPE
    assert evidence.container_id == "b" * 64
    assert evidence.episode_id == "episode-1"
    assert live.remaining_energy_wh(BAT2) is None
    assert live.remaining_energy_wh(BAT1) == pytest.approx(3.8016)
    assert live.consumption_high_water == {}


@pytest.mark.parametrize("events", [
    [*EPOCH, (112, "BATTERY_STATUS", BAT1)],
    [*EPOCH, (112, "BATTERY_STATUS", BAT2 | {"_source_system": 2})],
    [*EPOCH[1:], (112, "BATTERY_STATUS", BAT2)],
    [*EPOCH[:2], (105, "BATTERY_STATUS", BAT2), *EPOCH[2:]],
    [*EPOCH, (112, "BATTERY_STATUS", BAT2),
     (113, "BATTERY_STATUS", BAT2 | {"current_consumed": 599}),
     (114, "BATTERY_STATUS", BAT2 | {"current_consumed": 601})],
    [*EPOCH, (112, "BATTERY_STATUS", BAT2),
     (113, "BATTERY_STATUS", BAT2 | {"current_consumed": -1})],
    [*EPOCH, (112, "BATTERY_STATUS", BAT2), (113, "BATTERY_STATUS", {"id": 1})],
    [*EPOCH, (112, "BATTERY_STATUS", BAT2), (113, "LOCAL_POSITION_NED", {"time_boot_ms": 4}),
     (114, "BATTERY_STATUS", BAT2)],
    [*EPOCH, (112, "BATTERY_STATUS", BAT2), (113, "HEARTBEAT", {"base_mode": 29}),
     (114, "HEARTBEAT", {"base_mode": 157}), (115, "BATTERY_STATUS", BAT2)],
    [*EPOCH, (112, "BATTERY_STATUS", BAT2), (2000, "HEARTBEAT", {"base_mode": 157}),
     (2001, "LOCAL_POSITION_NED", {"time_boot_ms": 2300}), (2002, "BATTERY_STATUS", BAT2)],
])
def test_missing_counter_rollback_disarm_and_boot_abort_evidence(events):
    live = _live()
    state = _reader(events, live.start_bat2_counter(CONTAINER, "episode-1", ENV))
    assert state.bat2_counter is None
    assert _evidence(live, state) is None


@pytest.mark.parametrize("ms,boot", [(613, 411), (120, 912), (111, 411), (120, 410)])
def test_rejects_stale_or_future_packets_on_either_clock(ms, boot):
    live = _live()
    counter = live.start_bat2_counter(CONTAINER, "episode-1", ENV)
    state = _reader([*EPOCH, (112, "BATTERY_STATUS", BAT2)], counter)
    assert _evidence(live, state, ms=ms, boot=boot) is None


def test_repeated_charge_is_valid_and_old_episode_snapshot_cannot_join():
    live = _live()
    state = _reader([*EPOCH, (112, "BATTERY_STATUS", BAT2), (114, "BATTERY_STATUS", BAT2)],
                    live.start_bat2_counter(CONTAINER, "episode-1", ENV))
    assert _evidence(live, state).packet_received_ns == 114 * NS_PER_MS
    live.start_bat2_counter(CONTAINER, "episode-2", ENV)
    assert _evidence(live, state) is None


def test_motion_frame_records_separate_evidence_without_changing_budget():
    live = _live()
    live.budget["time_s"] = 120
    counter = live.start_bat2_counter(CONTAINER, "episode-1", ENV)
    state = _reader([*EPOCH, (112, "BATTERY_STATUS", BAT2), (114, "BATTERY_STATUS", BAT1)], counter)
    records = []
    scenario = SimpleNamespace(
        motion_evidence=live,
        _fresh_sample=lambda name, **kwargs: state.get(name),
        _motion_position=lambda row: None,
        worker=SimpleNamespace(timeline=None),
        motion_boot_high_water_ms=0,
        record=records.append,
    )
    result = CollectorScenario._motion_data(scenario, None, 411, state, now_ns=120 * NS_PER_MS)
    assert result[1] == pytest.approx(3.8016)
    assert len(records) == 1
    assert records[0]["message_type"] == "scenario_sitl_bat2_counter"
    assert records[0]["current_consumed_mah"] == 600
    assert records[0]["frame_received_ns"] == 120 * NS_PER_MS
