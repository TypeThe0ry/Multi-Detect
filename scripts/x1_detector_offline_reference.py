#!/usr/bin/env python3
"""Offline same-frame camera-ray backfill for detector traces recorded without capture_gimbal.

Traces written before the _tracking_frame sidecar-stamp fix carry reference bearing/elevation
(from simulator geometry: vehicle GPS + capture attitude + the planned world reference) but no
camera_ray_frd, because the gimbal pose was dropped at capture. The per-frame video manifest holds
the Gazebo joint state sampled for the very same sensor stamp, so the ray can be rebuilt from it.
Frames whose stamp is not in the manifest stay unavailable; detector output is never used as truth.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path[:0] = [str(ROOT), str(ROOT / "src")]

from multidetect.camera_mount import _mat_transpose, _mat_vec  # noqa: E402
from multidetect.sim_teacher.horizon_stabilization import c11_rotation_deg  # noqa: E402
from scripts import x1_detector_report as report  # noqa: E402


def manifest_actual_deg(entry):
    """Gimbal joint angles (deg) of a manifest row, or None unless fresh and same-stamp."""
    state = entry.get("gimbal_state") or {}
    joints = state.get("joint_position_rad") or {}
    stamp = entry.get("sensor_stamp_ns")
    if (state.get("source") != "gazebo_joint_state" or state.get("fresh") is not True
            or state.get("frame_timestamp_ns") != stamp or state.get("timestamp_ns") != stamp):
        return None
    try:
        actual = {axis: math.degrees(float(joints[axis])) for axis in ("roll", "pitch", "yaw")}
    except (KeyError, TypeError, ValueError):
        return None
    return actual if all(math.isfinite(v) for v in actual.values()) else None


def backfill(row, entry):
    """Return a copy of a detector frame row with camera_ray_frd rebuilt from manifest geometry."""
    row = json.loads(json.dumps(row))
    truth = row.get("truth_comparison")
    if (not isinstance(truth, dict) or "camera_ray_frd" in truth or entry is None
            or entry.get("sensor_stamp_ns") != row.get("sim_stamp_ns")):
        return row
    bearing, elevation = truth.get("reference_bearing_deg"), truth.get("reference_elevation_deg")
    actual = manifest_actual_deg(entry)
    if actual is None or not all(isinstance(v, (int, float)) and math.isfinite(v)
                                 for v in (bearing, elevation)):
        return row
    b, e = math.radians(bearing), math.radians(elevation)
    ned = (math.cos(e) * math.cos(b), math.cos(e) * math.sin(b), -math.sin(e))
    truth["camera_ray_frd"] = list(_mat_vec(_mat_transpose(c11_rotation_deg(actual)), ned))
    return row


def evaluate(episode):
    episode = Path(episode)
    manifest = {}
    for line in (episode / "video" / "manifest.jsonl").read_text().splitlines():
        entry = json.loads(line)
        manifest[entry["sensor_stamp_ns"]] = entry
    rows = []
    for line in (episode / "mavlink.jsonl").open():
        if line.startswith('{"message_type": "collector_x1_detector_frame"'):
            rows.append(json.loads(line))
    expected = {r["frame_id"]: report.frame_key(r) for r in rows}
    occurrences = Counter(r["frame_id"] for r in rows)
    result = {"frames": len(rows), "before": Counter(), "after": Counter(),
              "backfilled": 0, "truth_visible": 0, "detection_matched": 0}
    for index, original in enumerate(rows, 1):
        patched = backfill(original, manifest.get(original.get("sim_stamp_ns")))
        result["backfilled"] += "camera_ray_frd" in patched["truth_comparison"]
        for name, row in (("before", original), ("after", patched)):
            result[name].update(report.inspect_frame(index, row, expected, occurrences)["issues"])
        scored = report.inspect_frame(index, patched, expected, occurrences)
        result["truth_visible"] += scored["truth_visible"] is True
        result["detection_matched"] += bool(scored["matched_detection_indices"])
    result["before"], result["after"] = dict(result["before"]), dict(result["after"])
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("episodes", nargs="+", type=Path)
    for episode in parser.parse_args(argv).episodes:
        print(json.dumps({"episode": str(episode), **evaluate(episode)}, indent=1))


if __name__ == "__main__":
    main()
