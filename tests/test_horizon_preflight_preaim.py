"""Tests for preflight horizon-lock pre-aim, joint seeding, and stream warm-up."""

from __future__ import annotations

import math
from types import SimpleNamespace

import pytest

from multidetect.camera_mount import _mat_mul
from multidetect.sim_teacher.horizon_stabilization import (
    C11_LIMITS,
    BridgeHorizonTarget,
    HorizonStabilizer,
    c11_rotation_deg,
    horizon_error_deg,
    preflight_preaim_angles_deg,
    rotation_deg,
)
from multidetect.sim_teacher.primitives import ActionPrimitive
from multidetect.sim_teacher.target_tracking import WorldTarget
from scripts.collect_sim_teacher_episodes import (
    _HORIZON_GIMBAL_ATTITUDE_INTERVAL_US,
    _HORIZON_PREAIM_AXIS_TOLERANCE_DEG,
    _execute_managed_gimbal_action,
    _horizon_preflight_intervals,
    _horizon_preflight_readback,
)


def _quat_from_euler_zxy_world(body_deg, joint_deg):
    """Build world quaternion q matching GZGimbal (world = R_body * R_c11(joint))."""
    m = _mat_mul(rotation_deg(body_deg), c11_rotation_deg(joint_deg))
    trace = m[0] + m[4] + m[8]
    if trace > 0.0:
        s = math.sqrt(trace + 1.0) * 2.0
        return [0.25 * s, (m[7] - m[5]) / s, (m[2] - m[6]) / s, (m[3] - m[1]) / s]
    if m[0] > m[4] and m[0] > m[8]:
        s = math.sqrt(1.0 + m[0] - m[4] - m[8]) * 2.0
        return [(m[7] - m[5]) / s, 0.25 * s, (m[1] + m[3]) / s, (m[2] + m[6]) / s]
    if m[4] > m[8]:
        s = math.sqrt(1.0 + m[4] - m[0] - m[8]) * 2.0
        return [(m[2] - m[6]) / s, (m[1] + m[3]) / s, 0.25 * s, (m[5] + m[7]) / s]
    s = math.sqrt(1.0 + m[8] - m[0] - m[4]) * 2.0
    return [(m[3] - m[1]) / s, (m[2] + m[6]) / s, (m[5] + m[7]) / s, 0.25 * s]


def test_preflight_preaim_lock_follow_compensates_hover_pitch():
    target = {"roll": 0.0, "pitch": -56.0, "yaw": 0.0}
    body = {"roll": -0.24, "pitch": -0.41, "yaw": -32.7}
    prev = {"roll": 0.42, "pitch": -45.5, "yaw": 0.5}

    preaim = preflight_preaim_angles_deg(
        target,
        mode="lock",
        yaw_mode="follow",
        limits_deg=C11_LIMITS,
        body_deg=body,
        previous_joint_deg=prev,
    )
    assert preaim["pitch"] == pytest.approx(-55.59, abs=0.05)
    assert preaim["yaw"] == pytest.approx(0.0, abs=0.5)

    desired = rotation_deg({"roll": 0.0, "pitch": -56.0, "yaw": body["yaw"]})
    measured = _mat_mul(
        rotation_deg(body),
        c11_rotation_deg({"roll": 0.0, "pitch": preaim["pitch"], "yaw": preaim["yaw"]}),
    )
    assert horizon_error_deg(desired, measured) < 0.5


def test_preflight_preaim_clamps_tailsitter_pitch_to_euler_safe_range():
    target = {"roll": 0.0, "pitch": -45.0, "yaw": 0.0}
    # Vertical tailsitter hover: desired joint pitch is -135 deg, which exceeds
    # the PITCHYAW ZYX carrier's +/-90 deg pole and must clamp strictly inside (-90, 90).
    body = {"roll": 0.0, "pitch": 89.0, "yaw": 0.0}
    preaim = preflight_preaim_angles_deg(
        target, mode="lock", yaw_mode="follow", limits_deg=C11_LIMITS, body_deg=body
    )
    assert -89.0 <= preaim["pitch"] <= 45.0
    assert preaim["pitch"] == pytest.approx(-89.0)


def test_preflight_preaim_handles_follow_track_and_missing_body():
    target = {"roll": 0.0, "pitch": -56.0, "yaw": 10.0}
    follow = preflight_preaim_angles_deg(target, mode="follow", limits_deg=C11_LIMITS)
    assert follow == {"pitch": -56.0, "yaw": 10.0}

    no_body = preflight_preaim_angles_deg(target, mode="lock", limits_deg=C11_LIMITS, body_deg=None)
    assert no_body == {"pitch": -56.0, "yaw": 10.0}

    nan_body = preflight_preaim_angles_deg(
        target, mode="lock", limits_deg=C11_LIMITS, body_deg={"roll": math.nan, "pitch": 0.0, "yaw": 0.0}
    )
    assert nan_body == {"pitch": -56.0, "yaw": 10.0}

    origin = WorldTarget(51.9, 4.4, 100.0)
    ground = WorldTarget(51.901, 4.4, 0.0)
    track = preflight_preaim_angles_deg(
        target,
        mode="track",
        limits_deg=C11_LIMITS,
        body_deg={"roll": 0.0, "pitch": 0.0, "yaw": 0.0},
        position=origin,
        track_targets=(ground,),
    )
    assert -89.0 <= track["pitch"] < -20.0
    assert abs(track["yaw"]) < 5.0


def test_horizon_stabilizer_seed_initial_joint_avoids_startup_slew_yank():
    target = {"roll": 0.0, "pitch": -56.0, "yaw": 0.0}
    host = HorizonStabilizer(
        target,
        mode="lock",
        yaw_mode="follow",
        limits_deg=C11_LIMITS,
        initial_joint_deg={"roll": 0.0, "pitch": -55.8, "yaw": 0.2},
    )
    first = host.update({"roll": 0.0, "pitch": -0.2, "yaw": -45.0}, now_s=1.0, attitude_time_s=0.99)
    assert first["joint_deg"]["pitch"] == pytest.approx(-55.8, abs=0.05)
    second = host.update({"roll": 0.0, "pitch": -0.2, "yaw": -45.0}, now_s=1.02, attitude_time_s=1.01)
    assert not second["rate_limited"]
    assert not second["horizon_degraded"]
    assert second["joint_deg"]["pitch"] == pytest.approx(-55.8, abs=0.05)

    # Compare against unseeded default (starts at 0 deg and must slew 55.8 deg).
    unseeded = HorizonStabilizer(target, mode="lock", yaw_mode="follow", limits_deg=C11_LIMITS)
    u1 = unseeded.update({"roll": 0.0, "pitch": -0.2, "yaw": -45.0}, now_s=1.0, attitude_time_s=0.99)
    u2 = unseeded.update({"roll": 0.0, "pitch": -0.2, "yaw": -45.0}, now_s=1.02, attitude_time_s=1.01)
    assert u1["horizon_degraded"] and u2["rate_limited"] and u2["horizon_degraded"]

    bridge = BridgeHorizonTarget(target, mode="lock", yaw_mode="follow", limits_deg=C11_LIMITS)
    bridge.seed_initial_joint({"roll": 100.0, "pitch": -55.5, "yaw": -0.3})
    assert bridge.last_joint == {"roll": 45.0, "pitch": -55.5, "yaw": -0.3}
    # Non-finite input must not corrupt existing state.
    bridge.seed_initial_joint({"roll": 0.0, "pitch": math.nan, "yaw": 0.0})
    assert bridge.last_joint["pitch"] == pytest.approx(-55.5)


def test_managed_gimbal_action_axis_tolerance_waits_for_tight_pitch_while_allowing_yaw_bias():
    profile = SimpleNamespace(
        camera=SimpleNamespace(
            gimbal={
                "enabled": True,
                "simulation_readback": "gazebo_world_quaternion_body_joints",
                "angle_range_deg": C11_LIMITS,
            }
        )
    )
    body = {"roll": 0.0, "pitch": 0.0, "yaw": 0.0}
    att = {**body, "time_boot_ms": 1000}

    # Sequence of readbacks: first has pitch error 2.4 deg (must wait under 1.5 deg pitch tol),
    # second has pitch error 1.1 deg and yaw bias 1.6 deg (must pass under 4.0 deg yaw tol).
    samples = iter(
        [
            ({"roll": 0.2, "pitch": -53.6, "yaw": 1.6}, 100),
            ({"roll": 0.2, "pitch": -54.9, "yaw": 1.6}, 120),
        ]
    )

    class FakeSession:
        pending = None
        last_command_started_ns = None
        latest_attitude = None
        error = None
        phase = "idle"

        def command(self, *_args):
            self.last_command_started_ns = 100

        def poll(self):
            if self.last_command_started_ns is not None:
                joint, stamp_ns = next(samples)
                self.latest_attitude = (
                    {
                        "q": _quat_from_euler_zxy_world(body, joint),
                        "flags": 64,
                        "time_boot_ms": 1000,
                        "failure_flags": 0,
                    },
                    stamp_ns,
                )
            return "ready"

    reader = SimpleNamespace(state={"ATTITUDE": att}, attitude_at=lambda _ms: att)
    polls = []
    res = _execute_managed_gimbal_action(
        ActionPrimitive.gimbal(pitch_deg=-56.0, yaw_deg=0.0),
        session=FakeSession(),
        profile=profile,
        reader=reader,
        check=lambda: None,
        axis_tolerance_deg=_HORIZON_PREAIM_AXIS_TOLERANCE_DEG,
        sleep=lambda dt: polls.append(dt),
    )
    assert res.status == "success"
    assert len(polls) == 1  # Rejected first sample (pitch err 2.4 > 1.5), accepted second (1.1 <= 1.5, yaw 1.6 <= 4.0).
    assert res.ack["actual_deg"]["pitch"] == pytest.approx(-54.9, abs=0.05)


def test_horizon_preflight_intervals_include_20hz_gimbal_readback_and_bridge_status():
    mav = SimpleNamespace(
        MAVLINK_MSG_ID_ATTITUDE=30,
        MAVLINK_MSG_ID_EXTENDED_SYS_STATE=245,
        MAVLINK_MSG_ID_GIMBAL_DEVICE_ATTITUDE_STATUS=285,
        MAVLINK_MSG_ID_GLOBAL_POSITION_INT=33,
        MAVLINK_MSG_ID_NAMED_VALUE_FLOAT=251,
    )
    intervals = dict(_horizon_preflight_intervals(mav, include_global_position=True, bridge=True))
    assert intervals[30] == 20_000
    assert intervals[285] == _HORIZON_GIMBAL_ATTITUDE_INTERVAL_US == 50_000
    assert intervals[251] == 20_000
    assert intervals[33] == 20_000


def test_preflight_readback_passes_immediately_after_preaim_and_warm_bridge_status():
    target = {"roll": 0.0, "pitch": -56.0, "yaw": 0.0}
    body = {"roll": -0.25, "pitch": -0.35, "yaw": -33.0}
    preaim = preflight_preaim_angles_deg(
        target, mode="lock", yaw_mode="follow", limits_deg=C11_LIMITS, body_deg=body
    )
    # Physical gimbal settled within _HORIZON_PREAIM_AXIS_TOLERANCE_DEG (pitch err 1.1 deg, yaw bias 1.5 deg).
    settled_joint = {"roll": 0.2, "pitch": preaim["pitch"] + 1.1, "yaw": 1.5}
    stabilizer = BridgeHorizonTarget(
        target, mode="lock", yaw_mode="follow", limits_deg=C11_LIMITS, status_sender=(1, 1)
    )
    # Bridge status already warm from pre-acquisition SET_MESSAGE_INTERVAL.
    stabilizer.record_bridge_status(
        {
            "message_type": "NAMED_VALUE_FLOAT",
            "name": "c11_hdeg",
            "time_boot_ms": 60000,
            "value": 0.0,
            "_source_system": 1,
            "_source_component": 1,
        }
    )
    stabilizer.seed_initial_joint(settled_joint)
    command = stabilizer.update(body, now_s=10.0, attitude_time_s=9.99)
    pose = {
        "roll": math.radians(body["roll"]),
        "pitch": math.radians(body["pitch"]),
        "yaw": math.radians(body["yaw"]),
        "time_boot_ms": 60000,
    }
    status = {
        "q": _quat_from_euler_zxy_world(body, settled_joint),
        "flags": 64,
        "time_boot_ms": 59980,
        "failure_flags": 0,
    }
    reader = SimpleNamespace(
        state=SimpleNamespace(vehicle_time_boot_ms=60010, get={"ATTITUDE": pose}.get),
        attitude_at=lambda _ms: pose,
    )
    diagnostic = {}
    matched = _horizon_preflight_readback(
        stabilizer, reader, status, command, bridge=True, yaw_correction_deg=0.0, diagnostic=diagnostic
    )
    assert matched is not None
    assert matched["pose_error_deg"] <= 2.0
    assert diagnostic.get("reason") is None


def test_run_episode_binds_detector_loop_before_track_sample_rows() -> None:
    """The FW gimbal track-sample path reads detector_loop even when no detector config is given."""
    import ast
    from pathlib import Path

    tree = ast.parse(Path("scripts/collect_sim_teacher_episodes.py").read_text())
    run_episode = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "run_episode")
    first_assign = min(
        node.lineno for node in ast.walk(run_episode)
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "detector_loop" for t in node.targets)
    )
    first_use = min(
        node.lineno for node in ast.walk(run_episode)
        if isinstance(node, ast.Name) and node.id == "detector_loop" and isinstance(node.ctx, ast.Load)
    )
    assert first_assign < first_use
