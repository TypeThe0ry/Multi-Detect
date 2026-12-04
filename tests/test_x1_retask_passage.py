"""Replay the recorded passage failure without PX4, and exercise the orbit exit gate."""

import json
import math
from pathlib import Path
from types import SimpleNamespace

import pytest

from multidetect.sim_teacher.executor import ExecutionResult
from multidetect.sim_teacher.streams import MavlinkState
from scripts import collect_sim_teacher_episodes as collector
from scripts.realworld import long_range_flight as flight


@pytest.fixture
def replay():
    data = json.loads((Path(__file__).parent / "fixtures/x1_retask_passage.json").read_text())
    state = MavlinkState(messages={
        "HOME_POSITION": data["home"],
        "HEARTBEAT": {"custom_mode": (4 << 16) | (3 << 24)},
        "EXTENDED_SYS_STATE": {"vtol_state": 4},
        "ATTITUDE": {"yaw": 0.0},
    }, received_monotonic_ns={"HEARTBEAT": 0})
    reader = SimpleNamespace(state=state, raise_if_failed=lambda: None)
    home = tuple(data["home"][key] for key in "xyz")
    command = flight.MotionCommand("reposition", mode="FW", target_ned=tuple(data["target_home_ned_m"]),
                                   fly_through_radius_m=25, metadata={"x1_retask_timeout_s": 40})
    return data, state, reader, home, command


def test_replay_rejects_recorded_home_crossing_and_carries_details(replay, monkeypatch):
    data, state, reader, home, command = replay
    events = []
    monkeypatch.setattr(collector, "_progress", lambda phase, **fields: events.append((phase, fields)))
    state.messages["HEARTBEAT"]["custom_mode"] = 6 << 16
    samples = iter(data["poses"][key] for key in ("163028", "172644", "172724"))

    def publish(_=None):
        state.messages["LOCAL_POSITION_NED"] = next(samples)

    publish()
    pose = collector._state_position(state)
    delta = tuple(h - p for h, p in zip(home[:2], pose[:2]))
    tangent = tuple(d / math.hypot(*delta) for d in delta)
    mission = flight.load_mission(flight.DEFAULT_SCENARIO)
    mission["terrain"] = None
    with pytest.raises(RuntimeError, match="missed the bounded Offboard waypoint passage") as caught:
        flight.wait_for_leg(command, reader, collector=collector, mission=mission, cruise_mps=15,
                            offboard_streamer=SimpleNamespace(raise_if_failed=lambda: None),
                            fw_pass_tangent=tangent, wall=lambda: 0.0, sleep=publish)

    phase, guard = events[-1]
    assert phase == "long_range_guard"
    for key, value in data["runner_guard"].items():
        assert guard[key] == (pytest.approx(value) if isinstance(value, float) else value)
    assert isinstance(caught.value, flight.OffboardWaypointPassageError)
    details = json.loads(json.dumps(caught.value.evidence))
    assert details["target_home_ned_m"] == data["target_home_ned_m"]
    assert details["tangent_ne"] == pytest.approx((-0.5091980357, -0.8606493830))
    assert details["previous_sample"] == {"sim_stamp_ns": 172644000000,
                                            "along_past_target_m": pytest.approx(-0.1145049748),
                                            "cross_track_m": pytest.approx(67.9631925439)}


@pytest.mark.parametrize("next_sample", ["aligned", "timeout", "guard", "mode_change"])
def test_orbit_exit_handoff_uses_aligned_pose_or_fails_closed(replay, monkeypatch, next_sample):
    data, state, reader, home, command = replay
    state.messages["LOCAL_POSITION_NED"] = data["poses"]["163028"]
    events = []

    class Executor:
        vehicle = object()
        telemetry_reader = reader
        _clock = staticmethod(lambda: 0.0)
        _geo_reference = staticmethod(lambda: (None, home))
        # Deliberately different from the sample that qualifies for exit.
        _position = staticmethod(lambda: (300.0, 0.0, -80.0))

        def execute(self, action):
            return ExecutionResult("success", 0.0)

    def publish(_):
        assert events == []  # No Offboard setpoint on the recorded, misaligned entry.
        # Constructed follow-up sample, not part of the recorded flight.
        state.messages["LOCAL_POSITION_NED"] = {
            "time_boot_ms": 204028 if next_sample == "timeout" else 181028,
            "x": home[0] + 75.0, "y": home[1] + 100.0, "z": home[2] - 80.0,
            "vx": -9.0, "vy": -12.0,
        }
        if next_sample == "mode_change":
            state.messages["HEARTBEAT"]["custom_mode"] = 6 << 16

    def guard(relative):
        return 29.0 if next_sample == "guard" and relative[0] >= 75.0 else 80.0

    def enter(_vehicle, mode_reader, _streamer, *, after_ns):
        assert isinstance(mode_reader, collector._X1RetaskDeadline)
        events.append("enter")
        state.messages["HEARTBEAT"]["custom_mode"] = 6 << 16
        state.received_monotonic_ns["HEARTBEAT"] = after_ns

    streamer = SimpleNamespace(set_path_target=lambda target, tangent: events.append((target, tangent)),
                               start=lambda: events.append("start"), stop=lambda: events.append("stop"),
                               raise_if_failed=lambda: None)
    wait = flight._wait_retask_orbit_exit
    monkeypatch.setattr(flight, "_wait_retask_orbit_exit",
                        lambda *args: wait(*args, wall=lambda: 0.0, sleep=publish))
    monkeypatch.setattr(collector, "_progress", lambda phase, **fields: events.append((phase, fields)))
    monkeypatch.setattr(collector, "FixedWingVtolExecutor", Executor)
    monkeypatch.setattr(collector, "SetpointStreamer", lambda _: streamer)
    monkeypatch.setattr(collector, "_wait_px4_mode", lambda *a, **kw: {"confirmed": True})
    monkeypatch.setattr(collector, "_wait_for_offboard", enter)
    mission = {"geometry": None, "x1_cruise_guard": guard, "corridor_lowering": object()}
    orbit = flight.MotionCommand("orbit", mode="FW", target_ned=(111.07, 107.68, -81.47),
                                 radius_m=56.0, duration_s=12.0, metadata=command.metadata)
    with flight.collector_overrides(collector, mission, x1_heading_deg=0.0):
        executor = collector.FixedWingVtolExecutor()
        executor.previous_fw_target = (-225.8, 43.76, -80.0)
        executor.execute(orbit)
        deadline = collector._X1RetaskDeadline(reader, 40)
        if next_sample == "timeout":
            with pytest.raises(collector._X1RetaskTimeout, match=r"orbit_exit_unaligned:best_projected_cross_m=\d"):
                executor.execute_retask_fw_path(command, deadline)
        elif next_sample == "guard":
            with pytest.raises(RuntimeError, match="DEM AGL envelope"):
                executor.execute_retask_fw_path(command, deadline)
        elif next_sample == "mode_change":
            with pytest.raises(RuntimeError, match="confirmed FW AUTO.LOITER"):
                executor.execute_retask_fw_path(command, deadline)
        else:
            result = executor.execute_retask_fw_path(command, deadline)
            assert result.ack["offboard_path"]["tangent_ne"] == pytest.approx((-0.6, -0.8))
            assert events[0][0] == "x1_retask_orbit_exit"
            assert events[0][1]["sim_stamp_ns"] == 181028000000
            assert events[1] == ((home[0], home[1], home[2] - 80), pytest.approx((-0.6, -0.8)))
            assert events[2:4] == ["start", "enter"]
            return
        assert events == []


def test_orbit_exit_wall_timeout_reports_unaligned_with_best_cross(replay, monkeypatch):
    data, state, reader, home, command = replay
    state.messages["LOCAL_POSITION_NED"] = data["poses"]["163028"]
    clock = iter(i * 0.001 for i in range(100_000))
    monkeypatch.setattr(collector, "_sim_teacher_hard_wall_timeout_s", lambda: 0.05)
    deadline = collector._X1RetaskDeadline(reader, 40)
    with flight.collector_overrides(collector, {"geometry": None, "x1_cruise_guard": lambda _r: 80.0,
                                                "corridor_lowering": object()}, x1_heading_deg=0.0):
        with pytest.raises(collector._X1RetaskTimeout, match=r"^orbit_exit_unaligned"):
            flight._wait_retask_orbit_exit(collector, deadline, {"x1_cruise_guard": lambda _r: 80.0},
                                           tuple(command.target_ned), home,
                                           wall=lambda: next(clock), sleep=lambda _s: None)
