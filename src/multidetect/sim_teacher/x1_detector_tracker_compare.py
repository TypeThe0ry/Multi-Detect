"""Offline-only angular comparison sink; no dependency back into tracking."""

from __future__ import annotations

from collections.abc import Callable
from math import isfinite, remainder

from .x1_detector_tracker import TrackEstimate, TrackState


def compare(
    estimate: TrackEstimate,
    *,
    frame_id: str,
    captured_ms: int,
    reference_bearing_deg: float,
    reference_elevation_deg: float,
    record: Callable[[dict[str, str | int | float | None]], None],
) -> None:
    """Record a paired observed estimate and offline reference in the same FRD frame."""
    if (
        estimate.state is not TrackState.LOCKED or estimate.evidence != "observed"
        or estimate.source_frame_id != frame_id or estimate.captured_ms != captured_ms
        or estimate.target_bearing_deg is None or estimate.target_elevation_deg is None
        or not (isfinite(reference_bearing_deg) and isfinite(reference_elevation_deg))
    ):
        return
    record({
        "frame_id": frame_id,
        "captured_ms": captured_ms,
        "track_id": estimate.track_id,
        "bearing_error_deg": remainder(estimate.target_bearing_deg - reference_bearing_deg, 360),
        "elevation_error_deg": estimate.target_elevation_deg - reference_elevation_deg,
    })
