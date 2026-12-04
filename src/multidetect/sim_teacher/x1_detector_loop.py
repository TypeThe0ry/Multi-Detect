"""SITL-only adapter from frame-bound detect results to the C11 pose bridge."""

from __future__ import annotations

import io
import math
import time
from concurrent.futures import Future
from dataclasses import asdict, dataclass
from hashlib import sha256
from threading import Thread

from multidetect.autonomy.x1_perception_tools import (
    DetectorFrame,
    GimbalReading,
    ToolRunner,
)
from multidetect.camera_mount import _mat_vec
from multidetect.onboard_runtime.camera import CameraCalibration

from .horizon_stabilization import rotation_deg
from .x1_detector_tracker import (
    DetectorTracker,
    TrackerSettings,
    TrackEstimate,
    TrackingFrame,
    TrackState,
)

FRAME_AGE_MS = 500
DETECT_TIMEOUT_MS = 150
FEEDBACK_WAIT_NS = 500_000_000


def monotonic_ms():
    return time.monotonic_ns() // 1_000_000


@dataclass(frozen=True, slots=True)
class Capture:
    sample: object
    body_deg: dict | None


def _frame(sample):
    from PIL import Image

    width, height = sample.width, sample.height
    image = Image.frombytes("RGB", (width, height), sample.rgb, "raw", "BGR")
    encoded = io.BytesIO()
    image.save(encoded, format="PNG", compress_level=0)
    return DetectorFrame(
        f"rgb-{sample.sensor_stamp_ns}",
        sample.received_monotonic_ns // 1_000_000,
        encoded.getvalue(),
    )


def _tracking_frame(frame, sample):
    info = sample.camera_info
    calibration = CameraCalibration(
        sample.width, sample.height, *(float(info[key]) for key in ("fx", "fy", "cx", "cy"))
    )
    pose = None
    sidecar = sample.joint_state or {}
    joint = sidecar.get("gimbal_joint_state") or {}
    # The sensor stream stamps the joint sample once on the sidecar (gazebo_sensor_stream
    # _frame_joint_state); the nested gimbal block only carries the frame stamp.
    source_ns = sidecar.get("source_timestamp_ns")
    if type(source_ns) is not int:
        source_ns = joint.get("source_timestamp_ns")
    if (
        joint.get("source") == "gazebo_joint_state"
        and joint.get("fresh") is True
        and type(source_ns) is int
    ):
        # Translate skew between sim samples, keeping PR3 on a single monotonic timeline.
        angles = joint.get("position_rad", {})
        if all(
            type(angles.get(a)) in (float, int) and math.isfinite(angles[a])
            for a in ("roll", "pitch", "yaw")
        ):
            pose = GimbalReading(
                frame.captured_ms + round((source_ns - sample.sensor_stamp_ns) / 1e6),
                {
                    "comparison_frame": "body_FRD_C11_ZXY",
                    "failure_flags": 0,
                    "actual_deg": {
                        axis: math.degrees(angles[axis]) for axis in ("roll", "pitch", "yaw")
                    },
                },
                None,
            )
    return TrackingFrame(frame.frame_id, frame.captured_ms, frame.frame_sha256, calibration, pose)


class DetectorLoop:
    """The host loop never waits for RGB encoding or inference. Late results are discarded."""

    def __init__(self, config, provider, capture, readback, record, *,
                 record_census=None, clock=monotonic_ms):
        self.clock = clock
        self.record_census = record_census
        self.census = []
        self.capture, self.readback, self.record = capture, readback, record
        self.settings = TrackerSettings(
            frozenset(c.canonical_label for c in config.classes), max_frame_age_ms=FRAME_AGE_MS
        )
        self.tracker = DetectorTracker(self.settings)
        self.runner = ToolRunner(
            clock_ms=clock,
            max_age_ms=FRAME_AGE_MS,
            per_call_ms=DETECT_TIMEOUT_MS,
            detector_config=config,
            detector_provider=provider,
        )
        self.active = False
        self.last_stamp = -1
        self.job = None
        self.direction = self.reference = None
        self.valid_through_ms = -1
        self.row = None
        self.feedback_pending = []

    def _infer(self, sample):
        frame = _frame(sample)
        try:
            bound = _tracking_frame(frame, sample)
        except (TypeError, ValueError, KeyError):
            return frame, None, {"ok": False, "error": "invalid_calibration"}
        return (
            frame,
            bound,
            self.runner.detect_once(
                frame,
                deadline_ms=self.clock() + DETECT_TIMEOUT_MS,
            ),
        )

    def _accept(self, capture, outcome, now):
        frame, bound, reply = outcome
        sample = capture.sample
        frame_id = frame.frame_id if frame else f"rgb-{sample.sensor_stamp_ns}"
        frame_sha = frame.frame_sha256 if frame else sha256(sample.rgb).hexdigest()
        captured_ms = sample.received_monotonic_ns // 1_000_000
        # Comparison inputs are absent here, including the recorder's reference target.
        if reply["ok"] and capture.body_deg is not None:
            estimate = self.tracker.update(reply["data"], bound, now_ms=now)
        else:
            self.tracker = DetectorTracker(self.settings)
            estimate = TrackEstimate(
                TrackState.LOST, "stale" if reply["error"] == "stale_frame" else "invalid"
            )
        if (
            estimate.evidence == "observed"
            and estimate.state is TrackState.LOCKED
            and estimate.target_bearing_deg is not None
            and estimate.target_elevation_deg is not None
        ):
            yaw, pitch = map(
                math.radians, (estimate.target_bearing_deg, estimate.target_elevation_deg)
            )
            direction_frd = (
                math.cos(pitch) * math.cos(yaw),
                math.cos(pitch) * math.sin(yaw),
                -math.sin(pitch),
            )
            self.direction = _mat_vec(rotation_deg(capture.body_deg), direction_frd)
            self.reference = {
                "kind": "detector_track",
                "track_id": estimate.track_id,
                "frame_id": frame.frame_id,
                "frame_sha256": frame.frame_sha256,
            }
            self.valid_through_ms = frame.captured_ms + self.settings.coast_ms
        elif estimate.evidence != "predicted" or self.direction is None:
            self.direction = self.reference = None
        self.row = (
            {
                "message_type": "collector_x1_detector_frame",
                "frame_id": frame_id,
                "frame_sha256": frame_sha,
                "frame_encoding": "png" if frame else "bgr24",
                "sim_stamp_ns": sample.sensor_stamp_ns,
                "captured_ms": captured_ms,
                "decision_monotonic_ms": now,
                "detect": reply,
                "tracker": asdict(estimate),
                "capture_calibration": asdict(bound.calibration) if bound else None,
                "capture_gimbal": asdict(bound.gimbal) if bound and bound.gimbal else None,
                "capture_body_deg": capture.body_deg,
            },
            estimate,
        )

    def selection(self, mode):
        now = self.clock()
        self._flush_feedback(now * 1_000_000)
        if mode != "track":
            if self.active:
                self.tracker = DetectorTracker(self.settings)
                self.direction = self.reference = None
                if self.job is not None:
                    future, _ = self.job
                    self.job = future, None  # A result from the last tracking phase cannot actuate.
            self.active = False
            return None, None, None
        self.active = True
        if self.job is not None and self.job[0].done():
            future, capture = self.job
            self.job = None
            if capture is not None:
                try:
                    outcome = future.result()
                except Exception:
                    outcome = None, None, {"ok": False, "error": "frame_processing_failed"}
                self._accept(capture, outcome, self.clock())
        if self.job is None:
            capture = self.capture()
            if capture is not None and capture.sample.sensor_stamp_ns > self.last_stamp:
                self.last_stamp = capture.sample.sensor_stamp_ns
                future = Future()
                self.job = future, capture

                def infer():
                    try:
                        future.set_result(self._infer(capture.sample))
                    except Exception as exc:
                        future.set_exception(exc)

                Thread(target=infer, name="x1-sitl-detect", daemon=True).start()
        if self.direction is None or self.clock() > self.valid_through_ms:
            self.direction = self.reference = None
            return "lock", None, None
        return "track", self.direction, self.reference

    def command(self, result, ticket, sequence):
        if self.row is not None:
            row, estimate = self.row
            self.row = None
            if self.record_census is not None:
                self.census.append({key: row[key] for key in
                                    ("frame_id", "sim_stamp_ns", "captured_ms", "frame_sha256")})
            row["command"] = result
            row["command_sequence"] = sequence
            self.feedback_pending.append((row, estimate, ticket, self.clock() * 1_000_000))

    def _flush_feedback(self, now_ns, *, final=False):
        if not self.feedback_pending:
            return
        feedback = self.readback()
        outstanding = []
        for row, estimate, ticket, queued_ns in self.feedback_pending:
            started_ns = getattr(ticket, "started_ns", None)
            sent_vehicle_ms = getattr(ticket, "started_vehicle_ms", None)
            actual = (
                feedback
                if feedback
                and ticket is not None
                and ticket.done.is_set()
                and ticket.error is None
                and started_ns is not None
                and feedback["received_monotonic_ns"] > started_ns
                and sent_vehicle_ms is not None
                and feedback["vehicle_ms"] > sent_vehicle_ms
                else None
            )
            if (
                ticket is not None
                and actual is None
                and not final
                and now_ns - queued_ns < FEEDBACK_WAIT_NS
            ):
                outstanding.append((row, estimate, ticket, queued_ns))
                continue
            row.update(
                dispatch_monotonic_ns=started_ns,
                dispatch_vehicle_ms=sent_vehicle_ms,
                readback=actual,
                readback_status=("measured" if actual else "unavailable"),
            )
            # This one-way sink runs after command selection and transport.
            self.record(row, estimate)
        self.feedback_pending = outstanding

    def close(self):
        self._flush_feedback(self.clock() * 1_000_000, final=True)
        if self.record_census is not None:
            self.record_census({"message_type": "collector_x1_detector_census", "frames": self.census})
            self.record_census = None
