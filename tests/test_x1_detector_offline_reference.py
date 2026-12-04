import json
import math
from types import SimpleNamespace

import pytest

from multidetect.camera_mount import _mat_transpose, _mat_vec
from multidetect.sim_teacher.horizon_stabilization import c11_rotation_deg
from multidetect.sim_teacher.x1_detector_loop import _tracking_frame
from scripts import x1_detector_offline_reference as offline
from scripts import x1_detector_report as detector

STAMP = 102_800_000_000
JOINTS = {"roll": -0.05, "pitch": 0.48, "yaw": 0.001}


def sample(sidecar):
    return SimpleNamespace(width=1280, height=960, joint_state=sidecar, sensor_stamp_ns=STAMP,
                           camera_info={"fx": 540.0, "fy": 540.0, "cx": 640.0, "cy": 480.0})


def production_sidecar(source_ns=STAMP - 4_000_000):
    # Shape of gazebo_sensor_stream._frame_joint_state: the source stamp sits on the sidecar only.
    return {"timestamp_ns": STAMP, "source_timestamp_ns": source_ns, "source_skew_ns": STAMP - source_ns,
            "gimbal_joint_state": {"timestamp_ns": STAMP, "position_rad": dict(JOINTS),
                                   "velocity_rad_s": dict.fromkeys(JOINTS, 0.0),
                                   "source": "gazebo_joint_state", "fresh": True},
            "propeller_joint_state": None}


FRAME = SimpleNamespace(frame_id=f"rgb-{STAMP}", captured_ms=5000, frame_sha256="0" * 64)


def test_tracking_frame_keeps_gimbal_pose_from_production_sidecar():
    pose = _tracking_frame(FRAME, sample(production_sidecar())).gimbal
    assert pose is not None
    assert pose.captured_ms == 5000 - 4
    assert pose.readback["actual_deg"] == pytest.approx({a: math.degrees(v) for a, v in JOINTS.items()})


@pytest.mark.parametrize("mutate", [
    lambda s: s.pop("source_timestamp_ns"),
    lambda s: s["gimbal_joint_state"].update(fresh=False),
    lambda s: s["gimbal_joint_state"].update(source="other"),
])
def test_tracking_frame_still_rejects_unstamped_or_stale_pose(mutate):
    sidecar = production_sidecar()
    mutate(sidecar)
    assert _tracking_frame(FRAME, sample(sidecar)).gimbal is None


def manifest_entry(stamp=STAMP, **overrides):
    state = {"source": "gazebo_joint_state", "fresh": True, "timestamp_ns": stamp,
             "frame_timestamp_ns": stamp, "joint_position_rad": dict(JOINTS)}
    state.update(overrides)
    return {"sensor_stamp_ns": stamp, "gimbal_state": state}


def row(bearing=84.0, elevation=-53.8):
    return {"frame_id": f"rgb-{STAMP}", "sim_stamp_ns": STAMP,
            "truth_comparison": {"reference_bearing_deg": bearing, "reference_elevation_deg": elevation,
                                 "pair_status": "reference_only"}}


def test_backfill_ray_equals_live_formula_and_is_unit():
    patched = offline.backfill(row(), manifest_entry())
    ray = patched["truth_comparison"]["camera_ray_frd"]
    b, e = math.radians(84.0), math.radians(-53.8)
    body = (math.cos(e) * math.cos(b), math.cos(e) * math.sin(b), -math.sin(e))
    actual = {a: math.degrees(v) for a, v in JOINTS.items()}
    assert ray == pytest.approx(_mat_vec(_mat_transpose(c11_rotation_deg(actual)), body))
    assert math.hypot(*ray) == pytest.approx(1.0)
    assert "camera_ray_frd" not in row()["truth_comparison"]


@pytest.mark.parametrize("entry", [
    None,
    manifest_entry(stamp=STAMP + 1),
    manifest_entry(fresh=False),
    manifest_entry(frame_timestamp_ns=STAMP - 1),
    manifest_entry(joint_position_rad={"roll": 0.0}),
])
def test_backfill_refuses_without_same_stamp_fresh_joint_state(entry):
    assert "camera_ray_frd" not in offline.backfill(row(), entry)["truth_comparison"]


def test_backfill_never_invents_reference_angles():
    unavailable = row()
    del unavailable["truth_comparison"]["reference_bearing_deg"]
    assert "camera_ray_frd" not in offline.backfill(unavailable, manifest_entry())["truth_comparison"]


def test_inspect_frame_truth_check_unchanged_and_satisfied_by_backfill():
    base = row()
    base.update(step_index=0, captured_ms=5000, frame_sha256="a" * 64,
                capture_calibration={"width": 1280, "height": 960, "fx": 540.0, "fy": 540.0,
                                     "cx": 640.0, "cy": 480.0})
    base["truth_comparison"].update(reference={"kind": "world_point"}, frame_id=base["frame_id"],
                                    sim_stamp_ns=STAMP, captured_ms=5000, truth_source_sim_stamp_ns=STAMP)
    key = detector.frame_key(base)
    occurrences = {base["frame_id"]: 1}
    before = detector.inspect_frame(1, json.loads(json.dumps(base)), {base["frame_id"]: key}, occurrences)
    assert "truth_unavailable" in before["issues"]
    after = detector.inspect_frame(1, offline.backfill(base, manifest_entry()), {base["frame_id"]: key}, occurrences)
    assert "truth_unavailable" not in after["issues"]
    assert after["truth_visible"] is False  # this reference lies behind the optical axis
