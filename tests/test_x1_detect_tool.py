import json
import time
from hashlib import sha256
from threading import Event

import pytest
from test_x1_perception_tools import action, call, request

from multidetect.autonomy.x1_perception_tools import (
    TOOL_SCHEMA,
    BatteryReading,
    DetectorFrame,
    DetectorPrediction,
    PerceptionSources,
    ToolProtocolError,
    ToolRunner,
)
from multidetect.sim_teacher.x1_detector_config import load_detector_config

LEGACY_TOOLS = [
    "look",
    "target_status",
    "gimbal_state",
    "terrain_ahead",
    "route_status",
    "battery_status",
]


@pytest.fixture
def config(tmp_path):
    artifact = b"fixture metadata only; no inference weights"
    (tmp_path / "detector.onnx").write_bytes(artifact)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "model_id": "fixture-detector",
                "classes": [
                    {"id": 0, "source_name": "Marker", "canonical_label": "marker"},
                    {"id": 1, "source_name": "RoofTile", "canonical_label": "roof"},
                ],
                "artifact": "detector.onnx",
                "artifact_sha256": sha256(artifact).hexdigest(),
            }
        ),
        encoding="utf-8",
    )
    return load_detector_config(
        manifest, provider="CPUExecutionProvider", probe_provider=lambda fmt, name: name
    )


@pytest.fixture
def frame():
    return DetectorFrame("camera:42", 9_950, b"camera image 42")


def runner(config, frame, provider, *, clock=lambda: 10_000, **limits):
    return ToolRunner(
        PerceptionSources(detector_frame=lambda: frame),
        clock_ms=clock,
        detector_config=config,
        detector_provider=provider,
        **limits,
    )


def result_for(tool_runner, *, deadline=12_000):
    def backend(turn):
        p = turn["perception"]
        if p["call_index"] == 0:
            assert p["tools"] == [*LEGACY_TOOLS, "detect"]
            return call(turn, "detect")
        assert len(p["results"]) == 1
        rows.extend(p["results"])
        return action(turn)

    rows = []
    req = request(deadline)
    assert tool_runner.run(req, backend, deadline) == action(req)
    return rows[0]


def test_default_off_preserves_legacy_turn_and_rejects_detect():
    def should_not_run(*_):
        pytest.fail("disabled detector was accessed")

    sources = PerceptionSources(
        battery=lambda: BatteryReading(50, 9_950, 20, 3, 9_950),
        detector_frame=should_not_run,
    )
    reference, actual = [], []

    def backend(record, turn):
        record.append(json.dumps(turn).encode())
        p = turn["perception"]
        assert p["tools"] == LEGACY_TOOLS
        if p["call_index"] == 0:
            return call(turn, "battery_status")
        assert p["results"][0]["data"]["percent"] == 50
        return action(turn).encode()

    base = ToolRunner(sources, clock_ms=lambda: 10_000)
    disabled = ToolRunner(sources, detector_provider=should_not_run, clock_ms=lambda: 10_000)
    req = request()
    assert (
        base.run(req, lambda t: backend(reference, t), 12_000)
        == disabled.run(req, lambda t: backend(actual, t), 12_000)
        == action(req).encode()
    )
    assert reference == actual
    with pytest.raises(ToolProtocolError, match="^invalid_tool_call$"):
        disabled.run(req, lambda t: call(t, "detect"), 12_000)


@pytest.mark.parametrize(
    ("tool", "overrides", "error"),
    [
        ("detector_reset", {}, "invalid_tool_call"),
        ("detect", {"frame_id": "foreign"}, "invalid_tool_call"),
        ("detect", {"args": {"confidence": 0.3}}, "invalid_tool_call"),
        ("detect", {"request_id": "wrong:ticket"}, "unmatched_tool_call"),
    ],
)
def test_rejects_unknown_tool_fields_and_wrong_ticket(config, frame, tool, overrides, error):
    reads = []
    tool_runner = runner(config, frame, lambda snap: reads.append(snap) or [])
    with pytest.raises(ToolProtocolError, match=f"^{error}$"):
        tool_runner.run(request(), lambda t: call(t, tool, **overrides), 12_000)
    assert reads == []


def test_duplicate_request_id_and_index_does_not_repeat_inference(config, frame):
    reads, replies = [], []

    def backend(turn):
        if not replies:
            replies.append(call(turn, "detect"))
        return replies[0]

    with pytest.raises(ToolProtocolError, match="^unmatched_tool_call$"):
        runner(config, frame, lambda snap: reads.append(snap) or []).run(request(), backend, 12_000)
    assert reads == [frame]


def test_mixed_tools_share_three_call_budget_even_if_legacy_limit_is_higher(config, frame):
    reads = []
    tool_runner = runner(config, frame, lambda snap: reads.append(snap) or [], max_calls=8)

    def backend(turn):
        p = turn["perception"]
        index = p["call_index"]
        assert index == len(p["results"])
        assert p["calls_remaining"] == 3 - index
        assert p["tools"] == ([*LEGACY_TOOLS, "detect"] if index < 3 else [])
        assert [r["tool"] for r in p["results"]] == ["detect", "battery_status", "detect"][:index]
        return call(turn, "battery_status" if index == 1 else "detect")

    with pytest.raises(ToolProtocolError, match="^call_budget_exhausted$"):
        tool_runner.run(request(), backend, 12_000)
    assert reads == [frame, frame]


def test_parses_multiple_predictions_from_one_immutable_frame(config, frame):
    now, current_frame, observed = [10_000], [frame], []

    def provider(snapshot):
        observed.append(snapshot)
        current_frame[0] = DetectorFrame("camera:43", 10_003, b"new camera image")
        now[0] = 10_025
        return [
            DetectorPrediction(1, 0.83, (0.1, 0.2, 0.4, 0.5)),
            DetectorPrediction(0, 0.69, (0.5, 0.0, 1.0, 0.3)),
        ]

    tool_runner = ToolRunner(
        PerceptionSources(detector_frame=lambda: current_frame[0]),
        clock_ms=lambda: now[0],
        detector_config=config,
        detector_provider=provider,
    )
    assert result_for(tool_runner) == {
        "schema": TOOL_SCHEMA,
        "tool": "detect",
        "ok": True,
        "source": "rgb_detector",
        "age_ms": 75,
        "error": None,
        "data": {
            "frame_id": "camera:42",
            "captured_ms": 9_950,
            "completed_ms": 10_025,
            "frame_sha256": sha256(frame.image_bytes).hexdigest(),
            "age_ms": 75,
            "model_id": config.model_id,
            "manifest_sha256": config.manifest_sha256,
            "format": "onnx",
            "provider": "CPUExecutionProvider",
            "weights_sha256": config.artifact.sha256,
            "truncated": False,
            "inference_ms": 25,
            "status": "ok",
            "detections": [
                {
                    "class_id": 1,
                    "class_name": "RoofTile",
                    "canonical_label": "roof",
                    "confidence": 0.83,
                    "bbox_xyxy_norm": [0.1, 0.2, 0.4, 0.5],
                },
                {
                    "class_id": 0,
                    "class_name": "Marker",
                    "canonical_label": "marker",
                    "confidence": 0.69,
                    "bbox_xyxy_norm": [0.5, 0, 1, 0.3],
                },
            ],
        },
    }
    assert len(observed) == 1 and observed[0] is frame


def test_empty_detections_are_success_only_when_provider_succeeds(config, frame):
    row = result_for(runner(config, frame, lambda _: []))
    assert row["ok"] and row["data"]["detections"] == []


def test_detection_result_is_bounded_and_marks_truncation(config, frame):
    row = result_for(
        runner(config, frame, lambda _: [DetectorPrediction(0, 0.9, (0, 0, 1, 1))] * 13)
    )
    assert row["ok"] and row["data"]["truncated"] and len(row["data"]["detections"]) == 12


def test_missing_frame_returns_error_without_inference(config):
    reads = []
    row = result_for(runner(config, None, lambda snap: reads.append(snap) or []))
    assert (row["ok"], row["data"], row["error"], reads) == (False, None, "frame_unavailable", [])


@pytest.mark.parametrize("offset", [-51, 1])
def test_old_or_future_frame_rejected_before_inference(config, offset):
    frame = DetectorFrame("camera:42", 10_000 + offset, b"outside frame age limit")
    reads = []
    row = result_for(runner(config, frame, lambda snap: reads.append(snap) or [], max_age_ms=50))
    assert row["ok"] is False and row["data"] is None and reads == []
    assert row["error"] == ("stale_frame" if offset < 0 else "future_observation")


def test_frame_expires_during_inference(config, frame):
    now = [10_000]

    def provider(_):
        now[0] += 51
        return [DetectorPrediction(0, 0.9, (0, 0, 1, 1))]

    row = result_for(runner(config, frame, provider, clock=lambda: now[0], max_age_ms=100))
    assert (row["ok"], row["data"], row["error"]) == (False, None, "stale_frame")


def test_result_expires_in_later_turns_without_rewriting_its_frame_time(config, frame):
    now = [10_000]

    def backend(turn):
        p = turn["perception"]
        if p["call_index"] == 0:
            return call(turn, "detect")
        row = p["results"][0]
        if p["call_index"] == 1:
            assert row["ok"] and row["data"]["captured_ms"] == 9_950
            now[0] += 51
            return call(turn, "battery_status")
        assert (row["ok"], row["data"], row["error"], row["age_ms"]) == (
            False,
            None,
            "stale_frame",
            101,
        )
        return action(turn)

    tool_runner = runner(config, frame, lambda _: [], clock=lambda: now[0], max_age_ms=100)
    assert tool_runner.run(request(), backend, 12_000) == action(request())


def test_previously_delivered_detection_expires_before_final_action(config, frame):
    now = [10_000]

    def backend(turn):
        if not turn["perception"]["results"]:
            return call(turn, "detect")
        assert turn["perception"]["results"][0]["ok"]
        now[0] += 51
        return action(turn)

    with pytest.raises(ToolProtocolError, match="^tool_result_expired$"):
        runner(config, frame, lambda _: [], clock=lambda: now[0], max_age_ms=100).run(
            request(), backend, 12_000
        )


def test_detector_exception_and_missing_provider_are_sanitized(config, frame):
    def provider(_):
        raise RuntimeError("private detector details")

    for candidate in (provider, None):
        row = result_for(runner(config, frame, candidate))
        assert (row["ok"], row["data"], row["error"]) == (False, None, "detector_fault")
        assert "private" not in json.dumps(row)


@pytest.mark.parametrize(
    "bad",
    [
        None,
        DetectorPrediction(2, 0.9, (0, 0, 1, 1)),
        DetectorPrediction(0, float("nan"), (0, 0, 1, 1)),
        DetectorPrediction(0, 0.9, (0, 0, 0, 1)),
        DetectorPrediction(0, 0.9, (0, 0, 1.1, 1)),
    ],
)
def test_bad_prediction_fails_closed_including_beyond_truncation(config, frame, bad):
    good = DetectorPrediction(0, 0.9, (0, 0, 1, 1))
    tool_runner = runner(config, frame, lambda _: [good] * 12 + [bad])
    row = result_for(tool_runner)
    assert (row["ok"], row["data"], row["error"]) == (False, None, "detector_fault")


@pytest.mark.timing
def test_timeout_returns_error_and_does_not_start_second_provider(config):
    entered, release = Event(), Event()

    def now():
        return time.monotonic_ns() // 1_000_000

    frame = DetectorFrame("camera:42", now(), b"camera image")
    reads = []

    def provider(snap):
        reads.append(snap)
        entered.set()
        release.wait(2)
        return [DetectorPrediction(0, 0.9, (0, 0, 1, 1))]

    def backend(turn):
        p = turn["perception"]
        index = p["call_index"]
        if index:
            assert entered.is_set()
            assert [(r["ok"], r["data"], r["error"]) for r in p["results"]] == [
                (False, None, "tool_timeout"),
                (False, None, "tool_busy"),
            ][:index]
        return call(turn, "detect") if index < 2 else action(turn)

    req = request(now() + 1_000)
    tool_runner = runner(config, frame, provider, clock=now, per_call_ms=40)
    try:
        assert tool_runner.run(req, backend, req["deadline_ms"]) == action(req)
        assert reads == [frame]
    finally:
        release.set()
