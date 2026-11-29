"""Pure X1 detector-to-direction tracking. No control, I/O, or implicit clock.

Supply the successful PR2 detect result's ``data`` with the camera calibration
and measured C11 pose bound to that exact frame. Times share a monotonic clock.
Outputs are body-FRD bearings/elevations (degrees, right/up positive), not
C11 joint commands, world points, or claims of reachability. The optical axes
are the X1 C11 zero-pose axes (forward/right/down); images must be rectified.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Literal

from multidetect.camera_mount import _mat_mul, _mat_vec, rpy_rotation
from multidetect.onboard_runtime.camera import CameraCalibration

if TYPE_CHECKING:
    from multidetect.autonomy.x1_perception_tools import GimbalReading


class TrackState(str, Enum):
    LOCKED = "LOCKED"
    COASTING = "COASTING"
    LOST = "LOST"
    REACQUIRING = "REACQUIRING"


@dataclass(frozen=True, slots=True)
class TrackerSettings:
    target_labels: frozenset[str]
    min_confidence: float = 0.5
    max_frame_age_ms: int = 500
    max_pose_skew_ms: int = 100
    coast_ms: int = 300
    retain_identity_ms: int = 1_500
    association_deg: float = 8.0
    ambiguity_deg: float = 1.0

    def __post_init__(self) -> None:
        if isinstance(self.target_labels, str) or not self.target_labels or not all(
            isinstance(label, str) and label.strip() for label in self.target_labels
        ):
            raise ValueError("at least one canonical target label is required")
        object.__setattr__(self, "target_labels", frozenset(self.target_labels))
        for value in (
            self.max_frame_age_ms, self.max_pose_skew_ms, self.coast_ms, self.retain_identity_ms
        ):
            if not _is_timestamp(value):
                raise ValueError("time limits must be nonnegative integer milliseconds")
        if not 0 <= self.coast_ms <= self.max_frame_age_ms or not (
            self.coast_ms <= self.retain_identity_ms
        ):
            raise ValueError("coast must not exceed freshness or identity retention")
        _number(self.min_confidence, 0, 1)
        _number(self.ambiguity_deg, 0, _number(self.association_deg, 0, 180))
        if self.association_deg == 0:
            raise ValueError("association gate must be positive")


@dataclass(frozen=True, slots=True)
class TrackingFrame:
    frame_id: str
    captured_ms: int
    frame_sha256: str
    calibration: CameraCalibration
    gimbal: GimbalReading | None


def calibration_from_fov(
    width: int, height: int, horizontal_fov_deg: float, vertical_fov_deg: float
) -> CameraCalibration:
    """Centered rectified pinhole intrinsics for a known horizontal/vertical FOV."""
    if not all(0 < _number(fov, 0, 180) < 180 for fov in (horizontal_fov_deg, vertical_fov_deg)):
        raise ValueError("FOV must be strictly between 0 and 180 degrees")
    cx, cy = width / 2, height / 2
    return CameraCalibration(
        width, height, cx / math.tan(math.radians(horizontal_fov_deg / 2)),
        cy / math.tan(math.radians(vertical_fov_deg / 2)), cx, cy,
    )


@dataclass(frozen=True, slots=True)
class TrackEstimate:
    state: TrackState
    evidence: Literal["observed", "predicted", "lost", "ambiguous", "stale", "invalid", "candidate"]
    track_id: int | None = None
    target_bearing_deg: float | None = None
    target_elevation_deg: float | None = None
    captured_ms: int | None = None
    age_ms: int | None = None
    confidence: float | None = None
    source_frame_id: str | None = None


@dataclass(frozen=True, slots=True)
class _Observation:
    frame_id: str
    captured_ms: int
    label: str
    confidence: float
    ray: tuple[float, float, float]


def _is_timestamp(value: object) -> bool:
    return type(value) is int and value >= 0


def _number(value: object, lo: float, hi: float) -> float:
    if type(value) not in (int, float) or not lo <= value <= hi:
        raise ValueError("expected a finite number in range")
    return float(value)


def _rotation(pose: GimbalReading) -> tuple[float, ...]:
    data = pose.readback
    if (
        data.get("comparison_frame") != "body_FRD_C11_ZXY"
        or type(data.get("failure_flags")) is not int
        or data["failure_flags"] != 0
        or "readback_error" in data
        or not isinstance(angles := data.get("actual_deg"), Mapping)
    ):
        raise ValueError("verified body-joint readback required")
    pitch, roll, yaw = (
        math.radians(_number(angles.get(axis), -360, 360)) for axis in ("pitch", "roll", "yaw")
    )
    # Physical joint chain Rz(yaw) Rx(roll) Ry(pitch), positive-up pitch.
    return _mat_mul(
        rpy_rotation(roll_rad=roll, pitch_rad=0, yaw_rad=yaw),
        rpy_rotation(roll_rad=0, pitch_rad=pitch, yaw_rad=0),
    )


def _angle(a: _Observation, b: _Observation) -> float:
    # Equivalent to acos(dot) for unit vectors, but stable for near-identical rays.
    return math.degrees(2 * math.asin(min(1.0, math.dist(a.ray, b.ray) / 2)))


class DetectorTracker:
    """One track per camera stream, associated by nearest body-FRD ray.

    Within the identity-retention window, require the same canonical label and
    an unambiguous angular match, regardless of other candidates' confidence.
    Initial acquisition or recovery after the coast window needs two recent
    matching frames. A longer loss clears identity; the next lock gets a new ID.
    Short, ordinary misses produce a zero-order hold. Ambiguous or rejected
    frames suppress angles (including on ticks) until another confirmed match.
    """

    def __init__(self, settings: TrackerSettings) -> None:
        self._settings = settings
        self._last_now: int | None = None
        self._last_frame: tuple[int, str] | None = None
        self._anchor: _Observation | None = None
        self._pending: _Observation | None = None
        self._track_id = 0
        self._suppressed = False

    def _advance(self, now_ms: int) -> bool:
        if not _is_timestamp(now_ms) or (self._last_now is not None and now_ms < self._last_now):
            return False
        self._last_now = now_ms
        cfg = self._settings
        if self._anchor and now_ms - self._anchor.captured_ms > cfg.retain_identity_ms:
            self._anchor = None
        if self._pending and now_ms - self._pending.captured_ms > cfg.max_frame_age_ms:
            self._pending = None
        return True

    def _estimate(self, state, evidence, now_ms, obs=None) -> TrackEstimate:
        bearing = elevation = None
        if obs is not None and evidence in {"observed", "predicted"}:
            forward, right, down = obs.ray
            horizontal = math.hypot(forward, right)
            bearing = math.degrees(math.atan2(right, forward)) if horizontal > 1e-12 else None
            elevation = math.degrees(math.atan2(-down, horizontal))
        return TrackEstimate(
            state, evidence, self._track_id if self._anchor else None, bearing, elevation,
            obs.captured_ms if obs else None, now_ms - obs.captured_ms if obs else None,
            obs.confidence if obs else None, obs.frame_id if obs else None,
        )

    def _reject(self, evidence) -> TrackEstimate:
        self._suppressed = True
        self._pending = None
        return self._estimate(TrackState.LOST, evidence, self._last_now)

    def _can_coast(self, now_ms: int) -> bool:
        return (
            self._anchor is not None
            and now_ms - self._anchor.captured_ms <= self._settings.coast_ms
        )

    def _miss(self, now_ms: int, *, ambiguous: bool = False) -> TrackEstimate:
        self._pending = None
        self._suppressed |= ambiguous
        if self._can_coast(now_ms) and not self._suppressed:
            return self._estimate(TrackState.COASTING, "predicted", now_ms, self._anchor)
        state = TrackState.COASTING if ambiguous and self._can_coast(now_ms) else TrackState.LOST
        return self._estimate(state, "ambiguous" if ambiguous else "lost", now_ms)

    def tick(self, *, now_ms: int) -> TrackEstimate:
        """Advance time with no new result; never refresh the underlying observation."""
        if not self._advance(now_ms):
            return self._reject("stale")
        if self._pending:
            return self._estimate(TrackState.REACQUIRING, "candidate", now_ms, self._pending)
        return self._miss(now_ms)

    def update(
        self, data: Mapping[str, object], frame: TrackingFrame, *, now_ms: int
    ) -> TrackEstimate:
        """Ingest a single PR2 data payload against its independent capture snapshot."""
        if not self._advance(now_ms):
            return self._reject("stale")
        cfg = self._settings
        stamp, completed = data.get("captured_ms"), data.get("completed_ms")
        if not _is_timestamp(stamp) or not _is_timestamp(completed):
            return self._reject("invalid")
        if not stamp <= completed <= now_ms:
            return self._reject("stale")
        if (
            data.get("status") != "ok" or stamp != frame.captured_ms
            or not _is_timestamp(frame.captured_ms)
            or not frame.frame_id or data.get("frame_id") != frame.frame_id
            or not frame.frame_sha256 or data.get("frame_sha256") != frame.frame_sha256
            or type(data.get("truncated")) is not bool
        ):
            return self._reject("invalid")
        if self._last_frame and (
            stamp <= self._last_frame[0] or frame.frame_id == self._last_frame[1]
        ):
            return self._reject("stale")
        # An independently bound newer capture supersedes older results even
        # if its readback/detections ultimately cannot be used.
        self._last_frame = (stamp, frame.frame_id)
        pose = frame.gimbal
        if pose is None:
            return self._reject("invalid")
        if (
            now_ms - stamp > cfg.max_frame_age_ms
            or not _is_timestamp(pose.captured_ms)
            or pose.captured_ms > now_ms
            or abs(pose.captured_ms - stamp) > cfg.max_pose_skew_ms
        ):
            return self._reject("stale")
        try:
            candidates = self._observations(data.get("detections"), frame, pose)
        except (TypeError, ValueError, OverflowError):
            return self._reject("invalid")
        if data["truncated"]:
            return self._miss(now_ms, ambiguous=True)

        anchor, pending = self._anchor, self._pending
        reference = anchor or pending
        if reference is not None:
            distances = (
                (_angle(reference, obs), obs) for obs in candidates if obs.label == reference.label
            )
            matches = sorted(
                (item for item in distances if item[0] <= cfg.association_deg),
                key=lambda item: item[0],
            )
            ambiguous = len(matches) > 1 and matches[1][0] - matches[0][0] <= cfg.ambiguity_deg
            chosen = matches[0][1] if matches else None
        else:
            ambiguous = len(candidates) > 1
            chosen = candidates[0] if candidates else None
        if ambiguous or chosen is None:
            return self._miss(now_ms, ambiguous=ambiguous)

        confirms_pending = (
            pending is not None and chosen.label == pending.label
            and _angle(pending, chosen) <= cfg.association_deg
        )
        if not self._can_coast(now_ms) and not confirms_pending:
            self._pending = chosen
            return self._estimate(TrackState.REACQUIRING, "candidate", now_ms, chosen)
        if anchor is None:
            self._track_id += 1
        self._anchor, self._pending, self._suppressed = chosen, None, False
        return self._estimate(TrackState.LOCKED, "observed", now_ms, chosen)

    def _observations(
        self, rows: object, frame: TrackingFrame, pose: GimbalReading
    ) -> list[_Observation]:
        cal = frame.calibration
        if any(cal.distortion):
            raise ValueError("rectified camera required")
        rotation = _rotation(pose)
        if not isinstance(rows, (list, tuple)) or len(rows) > 1_024:
            raise ValueError("expected PR2 detection rows")
        candidates = []
        for row in rows:
            if not isinstance(row, Mapping) or not isinstance(
                label := row.get("canonical_label"), str
            ):
                raise ValueError("expected canonical label")
            confidence = _number(row.get("confidence"), 0, 1)
            box = row.get("bbox_xyxy_norm")
            if not isinstance(box, (list, tuple)) or len(box) != 4:
                raise ValueError("expected normalized XYXY box")
            x1, y1, x2, y2 = (_number(value, 0, 1) for value in box)
            if x1 >= x2 or y1 >= y2:
                raise ValueError("degenerate detection box")
            if (
                label not in self._settings.target_labels
                or confidence < self._settings.min_confidence
            ):
                continue
            right = ((x1 + x2) * cal.width / 2 - cal.cx) / cal.fx
            down = ((y1 + y2) * cal.height / 2 - cal.cy) / cal.fy
            norm = math.hypot(1, right, down)
            if not math.isfinite(norm):
                raise ValueError("invalid camera ray")
            ray = _mat_vec(rotation, (1 / norm, right / norm, down / norm))
            candidates.append(
                _Observation(frame.frame_id, frame.captured_ms, label, confidence, ray)
            )
        return candidates
