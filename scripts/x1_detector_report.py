#!/usr/bin/env python3
"""Score recorded X1 detector frames and compare two closed-loop traces offline."""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path[:0] = [str(ROOT), str(ROOT / "src")]

from multidetect.model_manifest import sha256_file  # noqa: E402
from scripts.realworld import x1_gimbal_eval as gimbal  # noqa: E402
from scripts.realworld.horizon_report import finite_number, TRACK_MAX_DEG, TRACK_P95_DEG  # noqa: E402

FRAME = "collector_x1_detector_frame"
CENSUS = "collector_x1_detector_census"
KEYS = ("frame_id", "sim_stamp_ns", "captured_ms", "frame_sha256")
SOURCES = ("manifest_sha256", "weights_sha256", "provider", "provider_sha256", "model_id")
IDENTITY = ("seed", "scenario", "route", "environment", "policy", "inference", "code_version")
TOLERANCES = ("match_rate_drop", "longest_loss_increase_ms", "reacquisition_p95_increase_ms")


def sha(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def text(value):
    return isinstance(value, str) and bool(value.strip())


def frame_key(row):
    return tuple(row.get(field) for field in KEYS)


def valid_key(key):
    frame_id, stamp, capture, digest = key
    return (type(stamp) is int and stamp >= 0 and frame_id == f"rgb-{stamp}"
            and type(capture) is int and capture >= 0 and sha(digest))


def pixel(ray, camera):
    """Use the legacy evaluator's +X optical axis and half-open pixel bounds."""
    if not isinstance(ray, list) or len(ray) != 3 or not all(finite_number(x) for x in ray):
        return None, None
    if not math.isclose(math.hypot(*ray), 1, abs_tol=1e-6):
        return None, None
    visible = gimbal.in_view(ray, camera)
    if visible is not True:
        return visible, None
    fwd, right, down = ray
    return visible, [(camera["fx"] * right / fwd + camera["cx"]) / camera["width"],
                     (camera["fy"] * down / fwd + camera["cy"]) / camera["height"]]


def inspect_frame(line, row, expected, occurrences):
    issues = []
    key = frame_key(row)
    frame_id, stamp, captured, digest = key
    bound = valid_key(key)
    if not bound or type(row.get("step_index")) is not int:
        issues.append("invalid_frame_identity")
    if bound and occurrences[frame_id] > 1:
        issues.append("duplicate_frame")
    if bound and expected.get(frame_id) != key:
        issues.append("frame_census_mismatch")

    truth = gimbal.mapping(row.get("truth_comparison"))
    track = gimbal.mapping(row.get("tracker"))
    reply = gimbal.mapping(row.get("detect"))
    data = gimbal.mapping(reply.get("data"))
    command = gimbal.mapping(row.get("command"))
    readback = gimbal.mapping(row.get("readback"))
    truth_bearing = truth.get("reference_bearing_deg")
    truth_elevation = truth.get("reference_elevation_deg")
    source_stamp = truth.get("truth_source_sim_stamp_ns")
    visible, uv = pixel(truth.get("camera_ray_frd"), gimbal.mapping(row.get("capture_calibration")))
    if (not gimbal.mapping(truth.get("reference")) or visible is None
            or not all(finite_number(x) and -limit <= x <= limit for x, limit in
                       ((truth_bearing, 180), (truth_elevation, 90)))
            or truth.get("pair_status") not in ("paired", "reference_only")):
        issues.append("truth_unavailable")
    if (not bound or any(type(truth.get(k)) is not type(v) or truth.get(k) != v
                         for k, v in zip(KEYS[:3], key[:3], strict=True))
            or type(source_stamp) is not int or source_stamp < 0 or abs(source_stamp - stamp) > 100_000_000):
        issues.append("truth_timestamp_mismatch")

    decision = row.get("decision_monotonic_ms")
    if not bound or type(decision) is not int or decision < captured:
        issues.append("decision_timestamp_mismatch")
    completed, inference = data.get("completed_ms"), data.get("inference_ms")
    boxes = data.get("detections")
    matches = []
    if reply.get("ok") is True:
        if (not bound or any(type(data.get(k)) is not type(v) or data.get(k) != v
                             for k, v in zip((KEYS[0], KEYS[2], KEYS[3]), (frame_id, captured, digest), strict=True))
                or type(decision) is not int or type(completed) is not int or type(inference) is not int
                or not captured <= completed <= decision or not 0 <= inference <= completed - captured):
            issues.append("detect_timestamp_or_frame_mismatch")
        if data.get("truncated") is not False or data.get("status") != "ok" or not isinstance(boxes, list):
            issues.append("incomplete_detection_result")
        else:
            for index, entry in enumerate(boxes):
                box = gimbal.mapping(entry).get("bbox_xyxy_norm")
                if (not isinstance(box, list) or len(box) != 4
                        or not all(finite_number(v) and 0 <= v <= 1 for v in box)
                        or not (box[0] < box[2] and box[1] < box[3])):
                    issues.append("invalid_detection_box")
                    break
                if uv is not None and box[0] <= uv[0] <= box[2] and box[1] <= uv[1] <= box[3]:
                    matches.append(index)
    else:
        issues.append("detection_result_unavailable")

    observed = track.get("state") == "LOCKED" and track.get("evidence") == "observed"
    if (track.get("state") not in ("LOCKED", "COASTING", "LOST", "REACQUIRING")
            or (track.get("state") == "LOCKED") != (track.get("evidence") == "observed")):
        issues.append("invalid_tracker_status")
    error = None
    if observed:
        bearing, elevation = track.get("target_bearing_deg"), track.get("target_elevation_deg")
        if (not bound or type(decision) is not int or not 0 <= decision - captured <= 500
                or track.get("source_frame_id") != frame_id or type(track.get("captured_ms")) is not int
                or track["captured_ms"] != captured or track.get("age_ms") != decision - captured
                or truth.get("pair_status") != "paired"
                or type(track.get("track_id")) is not int or truth.get("track_id") != track["track_id"]
                or not all(finite_number(x) and -limit <= x <= limit
                           for x, limit in ((bearing, 180), (elevation, 90)))
                or not all(finite_number(x) for x in (truth_bearing, truth_elevation))):
            issues.append("tracker_pair_mismatch")
        else:
            error = {"bearing_error_deg": math.remainder(bearing - truth_bearing, 360),
                     "elevation_error_deg": elevation - truth_elevation}
            if any(not finite_number(truth.get(axis)) or not math.isclose(truth[axis], value, abs_tol=1e-9)
                   for axis, value in error.items()):
                issues.append("recorded_error_mismatch")
    elif truth.get("pair_status") == "paired":
        issues.append("tracker_pair_mismatch")

    dispatch, send_ms = row.get("dispatch_monotonic_ns"), row.get("dispatch_vehicle_ms")
    receive, recv_ms = readback.get("received_monotonic_ns"), readback.get("vehicle_ms")
    feedback_ok = (command.get("mode") in ("track", "lock") and row.get("readback_status") == "measured"
                   and bound and all(type(v) is int and v >= 0 for v in (dispatch, receive, send_ms, recv_ms))
                   and type(decision) is int and decision * 1_000_000 <= dispatch < receive and send_ms < recv_ms
                   and readback.get("failure_flags") == 0
                   and all(finite_number(gimbal.mapping(readback.get("actual_deg")).get(a))
                           for a in ("roll", "pitch", "yaw")))
    if not feedback_ok:
        issues.append("frame_feedback_unavailable")

    return {"line": line, **dict(zip(KEYS, key, strict=True)), "step_index": row.get("step_index"),
            "valid": not issues, "issues": issues, "truth_reference": truth.get("reference"),
            "truth_source_sim_stamp_ns": source_stamp, "truth_visible": visible, "truth_pixel_norm": uv,
            "matched_detection_indices": matches, "detections": boxes, "tracker": track,
            "fresh_locked": observed, "angular_error_deg": error, "inference_ms": inference,
            "capture_to_detect_ms": completed - captured if bound and type(completed) is int else None,
            "capture_to_dispatch_ms": (dispatch - captured * 1_000_000) / 1e6 if feedback_ok else None,
            "capture_to_readback_ms": (receive - captured * 1_000_000) / 1e6 if feedback_ok else None,
            "command": row.get("command"), "readback": row.get("readback")}


def metrics(frames):
    """Out-of-view or invalid frames censor open runs and split the sequence."""
    valid = [f for f in frames if f["valid"]]
    visible = [f for f in valid if f["truth_visible"]]
    loss_runs = []
    count = 0
    first = last = phase = None

    def close(recovered_at=None):
        duration = (last - first) / 1e6
        reacquisition = (recovered_at - first) / 1e6 if recovered_at is not None else None
        loss_runs.append({"step_index": phase, "start_sim_stamp_ns": first, "last_miss_sim_stamp_ns": last,
                          "missed_frames": count, "observed_duration_ms": duration,
                          "reacquired_sim_stamp_ns": recovered_at, "reacquisition_ms": reacquisition})

    for frame in frames:
        stamp, step = frame["sim_stamp_ns"], frame["step_index"]
        eligible = frame["valid"] and frame["truth_visible"]
        if count and (step != phase or not eligible or frame["matched_detection_indices"]):
            close(stamp if step == phase and eligible else None)
            count = 0
        if eligible and not frame["matched_detection_indices"]:
            if count == 0:
                first, phase = stamp, step
            count += 1
            last = stamp
    if count:
        close()

    hits = sum(bool(f["matched_detection_indices"]) for f in visible)
    errors = [f["angular_error_deg"] for f in visible if f["angular_error_deg"] is not None]
    reacquisitions = [r["reacquisition_ms"] for r in loss_runs if r["reacquisition_ms"] is not None]
    return {"valid_frames": len(valid), "visible_frames": len(visible), "matched_frames": hits,
            "match_rate": hits / len(visible) if visible else None,
            "missed_detections": len(visible) - hits, "loss_run_count": len(loss_runs),
            "reacquisitions": len(reacquisitions), "loss_runs": loss_runs,
            "longest_loss_frames": max((r["missed_frames"] for r in loss_runs), default=0),
            "longest_loss_ms": max((r["reacquisition_ms"] if r["reacquisition_ms"] is not None
                                    else r["observed_duration_ms"] for r in loss_runs), default=0),
            "reacquisition_ms": gimbal.stats(reacquisitions),
            "locked_fraction": sum(f["fresh_locked"] for f in valid) / len(valid) if valid else None,
            "detector_track_lock_rate": sum(f["fresh_locked"] for f in visible) / len(visible) if visible else None,
            **{k: gimbal.stats([abs(e[k]) for e in errors]) for k in ("bearing_error_deg", "elevation_error_deg")},
            **{k: gimbal.stats([f[k] for f in valid]) for k in ("inference_ms", "capture_to_detect_ms",
                                                              "capture_to_dispatch_ms", "capture_to_readback_ms")}}


def geometry(trace, metadata, hold_reasons, failures):
    directory = trace.parent
    native = gimbal.artifact(directory, "mavlink.jsonl")
    if not metadata or native is None or native.resolve() != trace.resolve():
        hold_reasons.append("native_episode_evidence_unavailable")
        return {}
    report, *_ = gimbal.evaluate_episode(directory.resolve(), {}, [], include_reachable=True)
    hold = gimbal.mapping(gimbal.mapping(report.get("track_diagnostics")).get("hold"))
    gate = gimbal.mapping(hold.get("lock_gate"))
    horizon = gimbal.mapping(report.get("horizon_acceptance"))
    overall = gimbal.mapping(hold.get("overall"))
    reachable = gimbal.mapping(overall.get("reachable_pointing_error_deg"))
    flight, ack = report["flight"], report["mavlink"]
    if (report["issues"] or report["truncated"] is not False
            or report["episode_status"] != "complete"
            or gimbal.mapping(hold.get("preaim_readiness")).get("passed") is False):
        hold_reasons.append("incomplete_native_episode_evidence")
    for phase in ("transient", "steady"):
        part = gimbal.mapping(hold.get(phase))
        for name in ("track_horizon_error_deg", "pointing_error_deg"):
            if not finite_number(gimbal.mapping(part.get(name)).get("p95")):
                hold_reasons.append(f"missing_{phase}_{name}")
    if not finite_number(gate.get("lock_rate")):
        hold_reasons.append("missing_lock_gate")
    elif gate.get("passed") is not True:
        failures.append("lock_gate")
    pointing_check = None
    if not reachable.get("count") or overall.get("unresolved_reachability_frames") != 0:
        hold_reasons.append("missing_pointing_error_evidence")
    else:
        pointing_check = reachable["p95"] <= TRACK_P95_DEG and reachable["max"] <= TRACK_MAX_DEG
        if not pointing_check:
            failures.append("pointing_error")
    if (not gimbal.mapping(horizon.get("feasible_error")).get("count") or horizon.get("missing_frames")
            or horizon.get("stale_frames") or any("coverage" in error for error in horizon.get("errors", []))):
        hold_reasons.append("missing_horizon_acceptance_evidence")
    elif horizon.get("passed") is not True:
        failures.append("horizon_acceptance")
    rtf = flight.get("rtf_window_median")
    if rtf is None:
        rtf = flight.get("rtf_delta_sim_over_delta_real")
    if (not finite_number(rtf) or type(flight.get("route_completed")) is not bool
            or any(not finite_number(flight.get(key)) for key in ("max_distance_from_spawn_m", "minimum_max_distance_m"))
            or ack.get("read_complete") is not True or not ack.get("raw_rows")
            or ack.get("unidentifiable_ack_rows") or ack.get("unknown_gimbal_result_rows")):
        hold_reasons.append("runtime_evidence_unavailable")
    elif (rtf < 0.90 or not flight["route_completed"] or ack["rejected_ack_rows_observed"] != 0
          or flight["max_distance_from_spawn_m"] < flight["minimum_max_distance_m"]):
        hold_reasons.append("runtime_requirements_not_met")
    return {"lock_gate": gate, "hold": hold, "pointing_error_limits_deg": [TRACK_P95_DEG, TRACK_MAX_DEG],
            "track_acceptance": {"passed": pointing_check, "reachable_pointing_error_deg": reachable},
            "horizon_acceptance": horizon, "flight": flight,
            "mavlink": ack, "issues": report["issues"]}


def source_provenance(frames, metadata, reasons):
    sources = gimbal.mapping(metadata.get("detector_tracking"))
    recorded = [row for _, row in frames]
    if not sources:
        sources = next((row["detector_provenance"] for row in recorded
                        if gimbal.mapping(row.get("detector_provenance"))), {})
    result = {key: sources.get(key) for key in SOURCES}
    if (not all(sha(result[k]) for k in ("manifest_sha256", "weights_sha256", "provider_sha256"))
            or not all(text(result[k]) for k in ("provider", "model_id"))):
        reasons.append("source_provenance_unavailable")
    for row in recorded:
        provenance = gimbal.mapping(row.get("detector_provenance"))
        data = gimbal.mapping(gimbal.mapping(row.get("detect")).get("data"))
        if ((provenance and any(provenance.get(k) != result[k] for k in SOURCES))
                or (data and any(data.get(k) != result[k] for k in SOURCES if k != "provider_sha256"))):
            reasons.append("source_provenance_mismatch")
            break
    return result


def index_census(census, reasons):
    if len(census) != 1 or not isinstance(census[0], list) or not census[0]:
        reasons.append("missing_or_duplicate_frame_census")
        return {}
    expected = {}
    previous = None
    for entry in census[0]:
        key = frame_key(gimbal.mapping(entry))
        if not valid_key(key) or key[0] in expected or (previous is not None and key[1] <= previous):
            reasons.append("invalid_frame_census")
            continue
        expected[key[0]] = key
        previous = key[1]
    return expected


def run_identity(path, trace_sha256, metadata, reasons):
    if path is None:
        reasons.append("run_identity_unavailable")
        return {}
    run = gimbal.optional_object(path, reasons)
    identity = {key: run.get(key) for key in IDENTITY}
    if (not run or trace_sha256 is None or run.get("trace_sha256") != trace_sha256
            or type(identity["seed"]) is not int or identity["seed"] < 0
            or any(not text(identity[key]) for key in IDENTITY[1:])
            or (metadata and (type(metadata.get("seed")) is not int or metadata["seed"] != identity["seed"]))):
        reasons.append("run_identity_invalid_or_unbound")
        return {}
    return identity


def verdict(reasons, failures):
    return "HOLD" if reasons else "FAIL" if failures else "PASS"


def evaluate_trace(trace, run_path=None):
    reasons, failures, frames, census = [], [], [], []
    trace_sha256 = None
    try:
        trace_sha256 = sha256_file(trace)
        for line, row in gimbal.jsonl(trace):
            if row.get("message_type") == FRAME:
                try:
                    json.dumps(row, allow_nan=False)
                except ValueError:
                    reasons.append(f"nonfinite_detector_row:{line}")
                    continue
                frames.append((line, row))
            elif row.get("message_type") == CENSUS:
                census.append(row.get("frames"))
    except gimbal.ARTIFACT_ERRORS as exc:
        reasons.append(f"trace_read_error: {exc}")
    metadata = gimbal.optional_object(gimbal.artifact(trace.parent, "episode.json"), reasons)
    expected = index_census(census, reasons)
    occurrences = Counter(row["frame_id"] for _, row in frames if text(row.get("frame_id")))
    scored = [inspect_frame(line, row, expected, occurrences) for line, row in frames]
    missing = [dict(zip(KEYS, key, strict=True)) for name, key in expected.items() if name not in occurrences]
    if missing:
        reasons.append("missing_frames")
    if not scored:
        reasons.append("no_detector_frames")
    scored.extend({**frame, "line": None, "step_index": None, "valid": False, "issues": ["missing_frame"]}
                  for frame in missing)
    # Feedback completion can reorder rows. Sensor time, not log line order or wall time, is canonical.
    scored.sort(key=lambda f: f["sim_stamp_ns"] if type(f["sim_stamp_ns"]) is int else -1)
    scoring = metrics(scored)
    if scoring["valid_frames"] != len(scored):
        reasons.append("invalid_frame_evidence")
    if not scoring["visible_frames"] or not scoring["bearing_error_deg"]["count"]:
        reasons.append("missing_visible_angular_pairs")
    provenance = source_provenance(frames, metadata, reasons)
    identity = run_identity(run_path, trace_sha256, metadata, reasons)
    acceptance = geometry(trace, metadata, reasons, failures)
    return {"schema_version": 1, "trace": str(trace.resolve()), "trace_sha256": trace_sha256,
            "status": verdict(reasons, failures), "valid": not reasons, "hold_reasons": reasons,
            "failed_checks": failures, "identity": identity, "provenance": provenance,
            "metrics": scoring, "geometry": acceptance, "frames": scored}


def compare_reports(a, b, protocol):
    reasons, failures = [], []
    for name, leg in (("a", a), ("b", b)):
        if not leg["valid"]:
            reasons.append(f"invalid_leg_{name}")
        elif leg["status"] != "PASS":
            failures.append(f"failed_leg_{name}")
    if not a["identity"] or a["identity"] != b["identity"]:
        reasons.append("run_identity_mismatch")
    identity_pin = gimbal.mapping(protocol.get("identity"))
    if not identity_pin or a["identity"] != identity_pin or b["identity"] != identity_pin:
        reasons.append("protocol_identity_mismatch")
    if any(a["provenance"].get(k) != b["provenance"].get(k) for k in ("provider", "provider_sha256")):
        reasons.append("provider_mismatch")
    for name, leg in (("a", a), ("b", b)):
        pin = gimbal.mapping(protocol.get(name))
        if any(not sha(pin.get(k)) or pin[k] != leg["provenance"].get(k)
               for k in ("manifest_sha256", "weights_sha256")):
            reasons.append(f"source_pin_mismatch_{name}")
    if a["provenance"].get("manifest_sha256") == b["provenance"].get("manifest_sha256"):
        reasons.append("same_detector_manifest")
    tolerance = gimbal.mapping(protocol.get("tolerances"))
    valid_tolerances = (set(tolerance) == set(TOLERANCES)
                        and all(finite_number(v) and v >= 0 for v in tolerance.values())
                        and tolerance["match_rate_drop"] <= 1)
    if not valid_tolerances:
        reasons.append("preregistered_tolerances_unavailable")

    def by_stamp(leg):
        return {(f["step_index"], f["sim_stamp_ns"], f["frame_id"]): f for f in leg["frames"] if f["valid"]}

    left, right = by_stamp(a), by_stamp(b)
    if left.keys() != right.keys():
        reasons.append("paired_frame_population_mismatch")
    pairs, paired_a, paired_b = [], [], []
    for key in sorted(left.keys() & right.keys(), key=lambda k: k[1]):
        fa, fb = left[key], right[key]
        if fa["truth_reference"] != fb["truth_reference"]:
            reasons.append(f"truth_reference_mismatch:{key[2]}")
            continue
        common_visible = fa["truth_visible"] and fb["truth_visible"]
        pairs.append({"step_index": key[0], "sim_stamp_ns": key[1], "frame_id": key[2],
                      "a_line": fa["line"], "b_line": fb["line"], "common_visible": common_visible})
        paired_a.append({**fa, "truth_visible": common_visible})
        paired_b.append({**fb, "truth_visible": common_visible})
    ma, mb = metrics(paired_a), metrics(paired_b)
    if not ma["visible_frames"]:
        reasons.append("no_common_visible_pairs")
    if not ma["bearing_error_deg"]["count"] or not mb["bearing_error_deg"]["count"]:
        reasons.append("missing_paired_angular_errors")
    deltas = {}

    def delta(name, va, vb, limit, *, increase_bad=True, no_sample_ok=False):
        if not finite_number(va) or not finite_number(vb):
            if not no_sample_ok:
                reasons.append(f"missing_comparison_metric:{name}")
            deltas[name] = None
            return
        difference = vb - va
        deltas[name] = difference
        if limit is not None and (difference if increase_bad else -difference) > limit + 1e-12:
            failures.append(f"regression:{name}")

    for name, limit_key in zip(("match_rate", "longest_loss_ms", "reacquisition_ms"), TOLERANCES, strict=True):
        va, vb = ma[name], mb[name]
        if name == "reacquisition_ms":
            va, vb = va["p95"], vb["p95"]
        delta(name, va, vb, tolerance[limit_key] if valid_tolerances else None,
              increase_bad=name != "match_rate", no_sample_ok=name == "reacquisition_ms"
              and (not mb["loss_run_count"] or not ma["loss_run_count"]))
    delta("longest_loss_frames", ma["longest_loss_frames"], mb["longest_loss_frames"], None)
    if any(run["reacquisition_ms"] is None for leg in (ma, mb) for run in leg["loss_runs"]):
        reasons.append("reacquisition_censored")
    for name in ("bearing_error_deg", "elevation_error_deg", "inference_ms", "capture_to_detect_ms",
                 "capture_to_dispatch_ms", "capture_to_readback_ms"):
        for statistic in ("p50", "p95", "max"):
            delta(f"{name}.{statistic}", ma[name][statistic], mb[name][statistic], None)
    delta("detector_track_lock_rate", ma["detector_track_lock_rate"], mb["detector_track_lock_rate"], None)
    delta("truth_visible_frames", a["metrics"]["visible_frames"], b["metrics"]["visible_frames"], None)
    ga, gb = a["geometry"], b["geometry"]
    delta("lock_gate", ga.get("lock_gate", {}).get("lock_rate"), gb.get("lock_gate", {}).get("lock_rate"),
          0, increase_bad=False)
    for phase in ("transient", "steady"):
        pa = gimbal.mapping(ga.get("hold", {}).get(phase))
        pb = gimbal.mapping(gb.get("hold", {}).get(phase))
        for metric in ("pointing_error_deg", "track_horizon_error_deg"):
            for statistic in ("p50", "p95", "max"):
                delta(f"{phase}.{metric}.{statistic}", gimbal.mapping(pa.get(metric)).get(statistic),
                      gimbal.mapping(pb.get(metric)).get(statistic), 0 if statistic != "p50" else None)
    for metric, section, field, statistics in (
        ("reachable_pointing_error", "track_acceptance", "reachable_pointing_error_deg", ("p95", "max")),
        ("feasible_horizon_error", "horizon_acceptance", "feasible_error", ("p95_deg", "max_deg")),
    ):
        for statistic in statistics:
            da = gimbal.mapping(ga.get(section, {}).get(field))
            db = gimbal.mapping(gb.get(section, {}).get(field))
            delta(f"{metric}.{statistic}", da.get(statistic), db.get(statistic), 0)
    return {"schema_version": 1, "status": verdict(reasons, failures), "valid": not reasons,
            "hold_reasons": reasons, "failed_checks": failures, "a": a, "b": b, "pairs": pairs,
            "paired_metrics": {"a": ma, "b": mb}, "delta_b_minus_a": deltas}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="action", required=True)
    report = subs.add_parser("report", help="report on one mavlink.jsonl[.gz] trace")
    report.add_argument("trace", type=Path)
    report.add_argument("--run", type=Path, help="trace-bound run identity JSON")
    compare = subs.add_parser("compare", help="compare baseline A to candidate B")
    compare.add_argument("a", type=Path)
    compare.add_argument("b", type=Path)
    compare.add_argument("--a-run", type=Path)
    compare.add_argument("--b-run", type=Path)
    compare.add_argument("--protocol", type=Path, help="predeclared identities, source SHAs and tolerances")
    for sub in (report, compare):
        sub.add_argument("--json-out", type=Path)
    args = parser.parse_args(argv)
    if args.action == "report":
        result = evaluate_trace(args.trace, args.run)
    else:
        issues = []
        protocol = gimbal.optional_object(args.protocol, issues)
        result = compare_reports(evaluate_trace(args.a, args.a_run), evaluate_trace(args.b, args.b_run), protocol)
        result["hold_reasons"].extend(issues)
    try:
        output = json.dumps(result, indent=2, allow_nan=False) + "\n"
        if args.json_out:
            args.json_out.write_text(output, encoding="utf-8")
        else:
            print(output, end="")
    except (ValueError, OSError) as exc:
        parser.exit(2, f"x1-detector-report: {exc}\n")
    return {"PASS": 0, "FAIL": 1, "HOLD": 2}[result["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
