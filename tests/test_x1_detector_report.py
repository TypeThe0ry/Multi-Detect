import gzip
import json
from copy import deepcopy

import pytest

from scripts import x1_detector_report as detector
from scripts.realworld import x1_gimbal_eval as gimbal

CAMERA = {"fx": 100, "fy": 100, "cx": 50, "cy": 40, "width": 100, "height": 80}
AXES = dict.fromkeys(("roll", "pitch", "yaw"), 0)
ROTATION = [1, 0, 0, 0, 1, 0, 0, 0, 1]
REFERENCE = {"kind": "direction_ned", "vector": [1, 0, 0]}
RUN = {"seed": 42, "scenario": "flat", "route": "route-01", "environment": "cpu-fixture",
       "policy": "route-only", "inference": "onnx-fp32", "code_version": "fixture"}
SEC = 10**9


def write(path, *rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(row) + "\n" for row in rows)
    if path.suffix == ".gz":
        with gzip.open(path, "wt", encoding="utf-8") as stream:
            stream.write(text)
    else:
        path.write_text(text, encoding="utf-8")
    return path


def frame(index, source, *, hit=True, bearing_error=2, elevation_error=-3):
    stamp, captured = SEC + 100_000_000 * index, 1000 + 10 * index
    name = f"rgb-{stamp}"
    truth = {"reference": REFERENCE, "frame_id": name, "sim_stamp_ns": stamp, "captured_ms": captured,
             "truth_source_sim_stamp_ns": stamp, "reference_bearing_deg": 179,
             "reference_elevation_deg": 5, "camera_ray_frd": [1, 0, 0], "pair_status": "reference_only"}
    tracker = {"state": "COASTING", "evidence": "predicted"}
    boxes = []
    if hit:
        truth.update(bearing_error_deg=bearing_error, elevation_error_deg=elevation_error,
                     track_id=1, pair_status="paired")
        tracker = {"state": "LOCKED", "evidence": "observed", "track_id": 1, "source_frame_id": name,
                   "captured_ms": captured, "age_ms": 6, "target_bearing_deg": (179 + bearing_error + 180) % 360 - 180,
                   "target_elevation_deg": 5 + elevation_error}
        boxes = [{"bbox_xyxy_norm": [.4, .4, .6, .6], "canonical_label": "target", "confidence": .9}]
    digest = source["weights_sha256"]  # Different image bytes across detectors are allowed.
    return {"message_type": detector.FRAME, "frame_id": name, "sim_stamp_ns": stamp, "captured_ms": captured,
            "frame_sha256": digest, "step_index": 24, "decision_monotonic_ms": captured + 6,
            "capture_calibration": CAMERA, "truth_comparison": truth, "tracker": tracker,
            "detector_provenance": source, "detect": {"ok": True, "data": {
                **source, "frame_id": name, "captured_ms": captured, "frame_sha256": digest,
                "status": "ok", "truncated": False, "detections": boxes,
                "completed_ms": captured + 6, "inference_ms": 3 + index}},
            "command": {"mode": "track" if hit else "lock"}, "readback_status": "measured",
            "dispatch_monotonic_ns": (captured + 8) * 10**6, "dispatch_vehicle_ms": captured,
            "readback": {"received_monotonic_ns": (captured + 12) * 10**6, "vehicle_ms": captured + 1,
                         "actual_deg": AXES, "failure_flags": 0}}


def episode(tmp_path, leg="a", *, misses=(1, 2), mutate=None, yaw=0, route=True):
    root = tmp_path / leg
    ep = root / "flight/episodes/native"
    source = {"manifest_sha256": leg * 64, "weights_sha256": ("1" if leg == "a" else "2") * 64,
              "provider": "CPUExecutionProvider", "provider_sha256": "3" * 64, "model_id": leg}
    write(ep / "episode.json", {"seed": 42, "status": "complete", "detector_tracking": source,
                                "simulator_container": {"container_id": leg},
                                "horizon_stabilization": {"eval_track_step": 24}})
    write(root / "batch-result.json", {"container_id": leg, "valid_round": True, "route_completed": route,
                                      "max_distance_from_spawn_m": 4200, "minimum_max_distance_m": 4000,
                                      "rtf_window_median": .99})
    write(ep / "video/manifest.jsonl", {"gimbal_state": {"fresh": True, "stabilization": {
        "mode": "lock", "measurement_fresh": True, "horizon_feasible": True, "horizon_degraded": False,
        "yaw_degraded": False, "horizon_error_deg": 1}}})
    frames = [frame(i, source, hit=i not in misses, bearing_error=(2, 2, 2, 4)[i],
                    elevation_error=(-3, -3, -3, 1)[i]) for i in range(4)]
    census = {"message_type": detector.CENSUS,
              "frames": [{key: row[key] for key in detector.KEYS} for row in frames]}
    if mutate:
        mutate(frames, census)
    from multidetect.camera_mount import rpy_rotation

    rotation = rpy_rotation(roll_rad=0, pitch_rad=0, yaw_rad=yaw)
    samples = [{"message_type": gimbal.TRACK_SAMPLE, "step_index": 24, "sim_stamp_ns": seconds * SEC,
                "attitude_skew_ms": 0, "sim_skew_ms": 0, "camera_info": CAMERA,
                "gimbal_state": {"source": "gazebo_joint_state", "fresh": True},
                "camera_pose": {"age_ms": 0, "optical_to_world": rotation},
                "attitude": {f"{key}_deg": value for key, value in AXES.items()}}
               for seconds in (10, 32)]
    trace = write(ep / "mavlink.jsonl.gz", *reversed(frames), census, *samples,
                  {"message_type": gimbal.TRACK_MODE, "step_index": 24, "sim_stamp_ns": 9 * SEC,
                   "mode": "track", "target_ref": REFERENCE, "marker_monotonic_ns": 10 * SEC},
                  {"message_type": gimbal.TRACK_STEADY, "step_index": 24, "sim_stamp_ns": 30 * SEC,
                   "marker_monotonic_ns": 30 * SEC},
                  {"message_type": gimbal.TRACK_END, "step_index": 24, "sim_stamp_ns": 50 * SEC,
                   "marker_monotonic_ns": 50 * SEC},
                  {"message_type": "COMMAND_ACK", "command": 1000, "result": 0})
    run_path = write(root / "run.json", {**RUN, "trace_sha256": detector.sha256_file(trace)})
    return trace, run_path, source


def protocol(a, b):
    return {"identity": RUN, "a": a, "b": b, "tolerances": dict.fromkeys(detector.TOLERANCES, 0)}


def test_truth_wrapped_angles_interpolated_stats_loss_and_clocks(tmp_path):
    trace, run, source = episode(tmp_path)
    report = detector.evaluate_trace(trace, run)
    assert report["status"] == "PASS", report
    assert report["provenance"] == source
    assert report["frames"][0]["angular_error_deg"] == {"bearing_error_deg": 2, "elevation_error_deg": -3}
    assert report["frames"][1]["truth_visible"] and not report["frames"][1]["fresh_locked"]
    assert report["frames"][1]["angular_error_deg"] is None
    metrics = report["metrics"]
    assert metrics["bearing_error_deg"] == {"count": 2, "p50": 3, "p95": 3.9, "max": 4}
    assert metrics["elevation_error_deg"] == {"count": 2, "p50": 2, "p95": 2.9, "max": 3}
    assert metrics["inference_ms"] == {"count": 4, "p50": 4.5, "p95": 5.85, "max": 6}
    assert metrics["capture_to_dispatch_ms"]["p95"] == 8
    assert metrics["capture_to_readback_ms"]["p95"] == 12
    assert metrics["match_rate"] == metrics["detector_track_lock_rate"] == metrics["locked_fraction"] == .5
    assert metrics["missed_detections"] == 2 and metrics["reacquisitions"] == 1
    assert metrics["longest_loss_frames"] == 2 and metrics["longest_loss_ms"] == 200
    assert metrics["reacquisition_ms"]["p95"] == 200
    assert report["geometry"]["lock_gate"] == {"threshold": .9, "lock_rate": 1., "passed": True}


@pytest.mark.parametrize(("mutate", "issue"), [
    (lambda rows, _: rows.pop(), "missing_frame"),
    (lambda rows, _: rows[0]["truth_comparison"].update(sim_stamp_ns=9), "truth_timestamp_mismatch"),
    (lambda rows, _: rows[0]["truth_comparison"].update(truth_source_sim_stamp_ns=9), "truth_timestamp_mismatch"),
    (lambda rows, _: rows[0]["detect"]["data"].update(captured_ms=0), "detect_timestamp_or_frame_mismatch"),
    (lambda rows, _: rows[0].pop("truth_comparison"), "truth_unavailable"),
    (lambda rows, _: rows.append(deepcopy(rows[0])), "duplicate_frame"),
    (lambda rows, _: rows[0].update(decision_monotonic_ms=None), "decision_timestamp_mismatch"),
    (lambda rows, _: rows[0]["readback"].update(vehicle_ms=1000), "frame_feedback_unavailable"),
])
def test_invalid_injections_stay_hold(tmp_path, mutate, issue):
    trace, run, _ = episode(tmp_path, mutate=mutate)
    output = tmp_path / "report.json"
    assert detector.main(["report", str(trace), "--run", str(run), "--json-out", str(output)]) == 2
    result = json.loads(output.read_text())
    assert result["status"] == "HOLD" and not result["valid"]
    offenders = [f for f in result["frames"] if issue in f["issues"]]
    assert len(offenders) == (2 if issue == "duplicate_frame" else 1)
    assert all(not f["valid"] for f in offenders)


def test_compare_vectors_and_exit_codes(tmp_path):
    a, arun, asrc = episode(tmp_path)
    b, brun, bsrc = episode(tmp_path, "b", misses=(2,))
    args = ["compare", str(a), str(b), "--a-run", str(arun), "--b-run", str(brun)]
    output = tmp_path / "compare.json"
    proto = write(tmp_path / "protocol.json", protocol(asrc, bsrc))
    assert detector.main([*args, "--protocol", str(proto), "--json-out", str(output)]) == 0
    passed = json.loads(output.read_text())
    assert len(passed["pairs"]) == 4
    assert passed["delta_b_minus_a"]["match_rate"] == .25
    assert passed["delta_b_minus_a"]["reacquisition_ms"] == -100
    result_a = detector.evaluate_trace(a, arun)
    result_b = detector.evaluate_trace(*episode(tmp_path, "b", misses=(1, 2), yaw=.03)[:2])
    fail = detector.compare_reports(result_a, result_b, protocol(asrc, bsrc))
    assert fail["status"] == "FAIL"
    assert "regression:steady.pointing_error_deg.p95" in fail["failed_checks"]
    assert not fail["hold_reasons"]
    result_b = detector.evaluate_trace(*episode(tmp_path, "b", misses=())[:2])
    assert detector.compare_reports(result_a, result_b, protocol(asrc, bsrc))["status"] == "PASS"
    assert detector.compare_reports(result_b, result_a, protocol(bsrc, asrc))["status"] == "FAIL"
    assert detector.compare_reports(result_a, result_b, {})["status"] == "HOLD"
    result_b["identity"] = {**RUN, "seed": 43}
    mismatched = detector.compare_reports(result_a, result_b, protocol(asrc, bsrc))
    assert "run_identity_mismatch" in mismatched["hold_reasons"]
    assert mismatched["status"] == "HOLD"


def test_legacy_missing_census_holds_and_reports_rows(tmp_path):
    trace, _, _ = episode(tmp_path)
    old_trace = tmp_path / "export.jsonl"
    write(old_trace, *[row for _, row in gimbal.jsonl(trace) if row["message_type"] == detector.FRAME])
    report = detector.evaluate_trace(old_trace)
    assert len(report["frames"]) == 4
    assert report["status"] == "HOLD"
    assert "missing_or_duplicate_frame_census" in report["hold_reasons"]


def test_compare_different_complete_populations_and_bad_runtime_hold(tmp_path):
    a, arun, asrc = episode(tmp_path)

    def distinct_population(frames, census):
        frames.pop(1)
        census["frames"].pop(1)

    b, brun, bsrc = episode(tmp_path, "b", mutate=distinct_population)
    left, right = detector.evaluate_trace(a, arun), detector.evaluate_trace(b, brun)
    assert left["status"] == right["status"] == "PASS"
    result = detector.compare_reports(left, right, protocol(asrc, bsrc))
    assert result["status"] == "HOLD" and len(result["pairs"]) == 3
    assert "paired_frame_population_mismatch" in result["hold_reasons"]
    b, brun, _ = episode(tmp_path, "b", route=False)
    result = detector.evaluate_trace(b, brun)
    assert result["status"] == "HOLD" and "runtime_requirements_not_met" in result["hold_reasons"]
