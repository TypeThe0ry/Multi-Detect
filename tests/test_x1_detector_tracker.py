import ast
import math
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest
from multidetect.autonomy.x1_perception_tools import GimbalReading

from multidetect.onboard_runtime.camera import CameraCalibration
from multidetect.sim_teacher import x1_detector_tracker as tracking
from multidetect.sim_teacher.x1_detector_tracker import (
    DetectorTracker,
    TrackerSettings,
    TrackingFrame,
    TrackState,
    calibration_from_fov,
)
from multidetect.sim_teacher.x1_detector_tracker_compare import compare

CAL = calibration_from_fov(800, 600, 90, 60)


def detection(x=0.5, y=0.5, *, label="marker", confidence=0.8):
    return {
        "canonical_label": label,
        "confidence": confidence,
        "bbox_xyxy_norm": [x - 0.02, y - 0.02, x + 0.02, y + 0.02],
    }


def frame_at(t, *, cal=CAL, pitch=0, yaw=0, roll=0):
    frame_id = f"cam:{t}"
    return TrackingFrame(
        frame_id, t, sha256(frame_id.encode()).hexdigest(), cal,
        GimbalReading(t, {
            "comparison_frame": "body_FRD_C11_ZXY",
            "failure_flags": 0,
            "actual_deg": {"pitch": pitch, "yaw": yaw, "roll": roll},
            "target_deg": {"pitch": 80, "yaw": 80, "roll": 0},
        }, None),
    )


def result(frame, *rows, **overrides):
    return {
        "frame_id": frame.frame_id,
        "captured_ms": frame.captured_ms,
        "completed_ms": frame.captured_ms + 5,
        "frame_sha256": frame.frame_sha256,
        "status": "ok",
        "truncated": False,
        "detections": list(rows),
        **overrides,
    }


def send(tracker, t, *rows, now=None, **pose):
    frame = frame_at(t, **pose)
    return tracker.update(result(frame, *rows), frame, now_ms=t + 5 if now is None else now)


@pytest.fixture
def tracker():
    return DetectorTracker(TrackerSettings(frozenset({"marker", "vehicle"})))


def lock(tracker, **pose):
    assert send(tracker, 1_000, detection(), **pose).state is TrackState.REACQUIRING
    locked = send(tracker, 1_050, detection(), **pose)
    assert locked.state is TrackState.LOCKED
    return locked


def no_angles(estimate):
    assert estimate.target_bearing_deg is None
    assert estimate.target_elevation_deg is None


def test_projection_uses_rectified_pinhole_and_positive_right_up(tracker):
    cal = CameraCalibration(1000, 800, 500, 400, 430, 355)
    det = detection(0.60, 0.25)
    no_angles(send(tracker, 1_000, det, cal=cal))
    estimate = send(tracker, 1_050, det, cal=cal)
    assert estimate.target_bearing_deg == pytest.approx(math.degrees(math.atan2(0.34, 1)))
    assert estimate.target_elevation_deg == pytest.approx(
        math.degrees(math.atan2(0.3875, math.hypot(1, 0.34)))
    )
    assert (CAL.fx, CAL.fy) == pytest.approx((400, 300 / math.tan(math.pi / 6)))
    assert (estimate.source_frame_id, estimate.captured_ms, estimate.age_ms) == (
        "cam:1050", 1050, 5,
    )
    assert estimate.confidence == 0.8


def test_c11_rotation_uses_actual_pose_and_zxy_joint_order(tracker):
    # ZYX would leave yaw=30 and elevation=20. In ZXY, roll rotates the pitch
    # contribution into both bearing and elevation before applying yaw.
    estimate = lock(tracker, yaw=30, roll=30, pitch=20)
    pitch = math.radians(20)
    assert estimate.target_bearing_deg == pytest.approx(
        30 + math.degrees(math.atan2(math.sin(pitch) / 2, math.cos(pitch)))
    )
    assert estimate.target_elevation_deg == pytest.approx(
        math.degrees(math.asin(math.sqrt(3) / 2 * math.sin(pitch)))
    )


def test_body_ray_association_survives_gimbal_motion_and_reordered_boxes(tracker):
    locked = lock(tracker)
    # When camera yaws left, its original target moves right in the image.
    shifted_x = (1 + math.tan(math.radians(20))) / 2
    distractor = detection(confidence=0.99)
    matched = send(tracker, 1_100, distractor, detection(shifted_x), yaw=-20)
    assert matched.state is TrackState.LOCKED
    assert matched.track_id == locked.track_id
    assert matched.confidence == 0.8
    assert matched.target_bearing_deg == pytest.approx(0, abs=1e-10)
    matched = send(tracker, 1_150, detection(shifted_x), distractor, yaw=-20)
    assert matched.track_id == locked.track_id
    assert matched.target_bearing_deg == pytest.approx(0, abs=1e-10)


def test_filter_canonical_label_confidence_and_same_identity_label(tracker):
    low = detection(confidence=0.49)
    other = detection(label="non-target", confidence=1)
    assert send(tracker, 1_000, low, other).state is TrackState.LOST
    assert send(tracker, 1_010, low, other).state is TrackState.LOST
    locked = send(tracker, 1_030, detection(confidence=0.5), other)
    assert locked.state is TrackState.REACQUIRING
    locked = send(tracker, 1_040, detection(confidence=0.5), other)
    assert locked.state is TrackState.LOCKED
    coast = send(tracker, 1_050, low, detection(label="vehicle", confidence=1))
    assert coast.state is TrackState.COASTING
    assert coast.track_id == locked.track_id
    assert coast.source_frame_id == locked.source_frame_id
    assert coast.confidence == 0.5


def test_ambiguity_and_truncation_do_not_emit_or_switch(tracker):
    ambiguous = send(tracker, 900, detection(0.48), detection(0.52, confidence=1))
    assert (ambiguous.state, ambiguous.evidence) == (TrackState.LOST, "ambiguous")
    no_angles(ambiguous)
    locked = lock(tracker)
    ambiguous = send(tracker, 1_100, detection(0.48), detection(0.52, confidence=1))
    assert (ambiguous.state, ambiguous.evidence) == (TrackState.COASTING, "ambiguous")
    assert ambiguous.track_id == locked.track_id
    no_angles(ambiguous)
    no_angles(tracker.tick(now_ms=1_110))
    frame = frame_at(1_120)
    truncated = tracker.update(result(frame, detection(), truncated=True), frame, now_ms=1_125)
    assert truncated.evidence == "ambiguous"
    no_angles(truncated)
    assert send(tracker, 1_150, detection()).track_id == locked.track_id


def test_coast_expires_and_reacquisition_requires_two_matches(tracker):
    locked = lock(tracker)
    coast = send(tracker, 1_100)
    assert (coast.state, coast.evidence) == (TrackState.COASTING, "predicted")
    assert coast.target_bearing_deg == locked.target_bearing_deg
    assert coast.age_ms == 55
    assert tracker.tick(now_ms=1_350).state is TrackState.COASTING
    lost = tracker.tick(now_ms=1_351)
    assert (lost.state, lost.evidence) == (TrackState.LOST, "lost")
    no_angles(lost)
    # A high-confidence but remote distractor cannot steal the retained ID.
    assert send(tracker, 1_400, detection(0.8, confidence=1)).state is TrackState.LOST
    pending = send(tracker, 1_450, detection(0.51))
    assert pending.state is TrackState.REACQUIRING
    no_angles(pending)
    assert tracker.tick(now_ms=1_460).state is TrackState.REACQUIRING
    reacquired = send(tracker, 1_500, detection(0.52), detection(0.8, confidence=1))
    assert reacquired.state is TrackState.LOCKED
    assert reacquired.track_id == locked.track_id
    assert reacquired.source_frame_id == "cam:1500"
    # A long loss releases the previous identity; a new lock gets a new ID.
    assert tracker.tick(now_ms=3_001).track_id is None
    assert send(tracker, 3_050, detection(0.8)).state is TrackState.REACQUIRING
    assert send(tracker, 3_100, detection(0.8)).track_id == locked.track_id + 1


def test_late_and_duplicate_frames_cannot_mutate_the_association_anchor(tracker):
    locked = lock(tracker)
    late = send(tracker, 1_025, detection(0.9), now=1_080)
    assert (late.state, late.evidence) == (TrackState.LOST, "stale")
    no_angles(late)
    no_angles(tracker.tick(now_ms=1_081))
    assert send(tracker, 1_050, detection(0.9), now=1_090).evidence == "stale"
    matched = send(tracker, 1_100, detection(0.9, confidence=1), detection(0.51))
    assert matched.track_id == locked.track_id
    assert matched.target_bearing_deg == pytest.approx(math.degrees(math.atan(0.02)))


def test_stale_frame_boundary_and_future_completion(tracker):
    assert send(tracker, 1_000, detection(), now=1_500).state is TrackState.REACQUIRING
    expired = send(tracker, 1_050, detection(), now=1_551)
    assert expired.evidence == "stale"
    no_angles(expired)
    assert send(tracker, 1_025, detection(), now=1_552).evidence == "stale"
    frame = frame_at(1_100)
    payload = result(frame, detection(), completed_ms=1_601)
    assert tracker.update(payload, frame, now_ms=1_600).evidence == "stale"
    assert tracker.tick(now_ms=1_599).evidence == "stale"


@pytest.mark.parametrize("override", [
    {"frame_id": "different-frame"}, {"frame_sha256": "different-image"},
    {"captured_ms": 999}, {"completed_ms": 999}, {"status": "detector_fault"},
    {"detections": [{"canonical_label": "marker", "confidence": float("nan")}]},
    {"detections": [{**detection(), "bbox_xyxy_norm": [0.5, 0.2, 0.5, 0.6]}]},
])
def test_invalid_binding_or_payload_never_emits_angles(tracker, override):
    frame = frame_at(1_000)
    estimate = tracker.update(result(frame, detection(), **override), frame, now_ms=1_010)
    assert estimate.state is TrackState.LOST
    assert estimate.evidence in {"invalid", "stale"}
    no_angles(estimate)


@pytest.mark.parametrize("kind", ["unaligned", "future", "horizon", "fault", "distorted"])
def test_invalid_capture_pose_or_calibration_is_rejected(tracker, kind):
    frame = frame_at(1_000)
    readback = dict(frame.gimbal.readback)
    pose_ms = frame.gimbal.captured_ms
    cal = frame.calibration
    if kind == "unaligned":
        pose_ms -= 101
    elif kind == "future":
        pose_ms += 11
    elif kind == "horizon":
        readback["comparison_frame"] = "horizon_roll_pitch_vehicle_yaw_ZYX"
    elif kind == "fault":
        readback["failure_flags"] = 1
    else:
        cal = replace(cal, distortion=(0.1,))
    frame = replace(frame, gimbal=GimbalReading(pose_ms, readback, None), calibration=cal)
    estimate = tracker.update(result(frame, detection()), frame, now_ms=1_010)
    assert estimate.evidence == ("stale" if kind in {"unaligned", "future"} else "invalid")
    no_angles(estimate)


def test_missing_gimbal_readback_does_not_coast_or_fall_back_to_command(tracker):
    lock(tracker)
    frame = replace(frame_at(1_100), gimbal=None)
    estimate = tracker.update(result(frame, detection()), frame, now_ms=1_105)
    assert (estimate.state, estimate.evidence) == (TrackState.LOST, "invalid")
    no_angles(estimate)
    no_angles(tracker.tick(now_ms=1_106))


def test_estimator_imports_only_sensor_and_geometry_types():
    tree = ast.parse(Path(tracking.__file__).read_text(encoding="utf-8"))
    allowed = {
        "__future__": {"annotations"}, "math": {"math"}, "collections.abc": {"Mapping"},
        "dataclasses": {"dataclass"}, "enum": {"Enum"}, "typing": {"TYPE_CHECKING", "Literal"},
        "multidetect.camera_mount": {"_mat_mul", "_mat_vec", "rpy_rotation"},
        "multidetect.onboard_runtime.camera": {"CameraCalibration"},
        "multidetect.autonomy.x1_perception_tools": {"GimbalReading"},
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert all(alias.name in {"math"} for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            assert {alias.name for alias in node.names} <= allowed[node.module]
        elif isinstance(node, ast.Attribute):
            assert node.attr != "track_targets"


def test_compare_writes_only_paired_observed_estimates_and_returns_none(tracker):
    locked = lock(tracker, yaw=179, pitch=15)
    records = []
    args = dict(
        frame_id="cam:1050", captured_ms=1_050, reference_bearing_deg=-179,
        reference_elevation_deg=12, record=records.append,
    )
    assert compare(locked, **args) is None
    assert records == [{
        "frame_id": "cam:1050", "captured_ms": 1_050, "track_id": locked.track_id,
        "bearing_error_deg": pytest.approx(-2), "elevation_error_deg": pytest.approx(3),
    }]
    assert compare(locked, **{**args, "frame_id": "wrong"}) is None
    assert compare(tracker.tick(now_ms=1_080), **args) is None
    assert len(records) == 1
