from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from scripts import bench_x1_decision_latency as bench


def _body(request_id: str, task: str = "Fly the yard") -> str:
    request = {
        "schema": "x1.contingency.request.v1",
        "request_id": request_id,
        "event_id": 1,
        "deadline_ms": 4000,
        "actions": ["continue", "return"],
        "state": {"mission_id": "x1-test", "revision": 1},
    }
    return json.dumps(
        {
            "model": "local",
            "temperature": 0,
            "max_tokens": 512,
            "messages": [
                {"role": "system", "content": "Return one decision object."},
                {"role": "user", "content": json.dumps({"task": task, "request": request})},
            ],
        }
    )


def _decision(request_id: str, action: str) -> str:
    return json.dumps(
        {
            "schema": "x1.contingency.decision.v1",
            "request_id": request_id,
            "event_id": 1,
            "mission_id": "x1-test",
            "revision": 1,
            "action": action,
            "params": {},
        }
    )


def _tool(request_id: str) -> str:
    return json.dumps(
        {
            "schema": "x1.contingency.tool.v1",
            "tool": "gimbal_state",
            "args": {},
            "request_id": request_id,
            "call_index": 0,
        }
    )


def _write_archive(path: Path) -> None:
    action_body = _body("case:1")
    tool_body = _body("case:2")
    followup_body = _body("case:2", task="After gimbal_state")
    rows = [
        {
            "kind": "turn_sent",
            "request_id": "case:1",
            "call_index": 0,
            "body_json": action_body,
            "request": {"trigger": "cadence"},
        },
        {
            "kind": "turn_result",
            "request_id": "case:1",
            "call_index": 0,
            "latency_ms": 120,
            "model_output": _decision("case:1", "continue"),
        },
        {
            "kind": "turn_sent",
            "request_id": "case:2",
            "call_index": 0,
            "body_json": tool_body,
            "request": {"trigger": "event"},
        },
        {
            "kind": "turn_result",
            "request_id": "case:2",
            "call_index": 0,
            "latency_ms": 130,
            "model_output": _tool("case:2"),
        },
        {
            "kind": "turn_sent",
            "request_id": "case:2",
            "call_index": 1,
            "body_json": followup_body,
            "request": {"trigger": "event"},
        },
        {
            "kind": "turn_result",
            "request_id": "case:2",
            "call_index": 1,
            "backend_error": {"type": "TimeoutError", "message": "slow"},
            "model_output": None,
        },
        {"kind": "turn_sent", "request_id": "case:3", "call_index": 0, "request": {}},
    ]
    path.write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8"
    )


def test_load_requests_keeps_exact_body_bytes_and_classifies_turns(tmp_path: Path) -> None:
    archive = tmp_path / "decisions.jsonl"
    _write_archive(archive)

    requests, warnings = bench.load_requests([archive])

    assert [request["request_id"] for request in requests] == ["case:1", "case:2", "case:2"]
    assert [request["round_kind"] for request in requests] == ["action", "tool", "error"]
    assert [request["recorded_action"] for request in requests] == ["continue", None, None]
    assert requests[0]["body_bytes"] == requests[0]["body_json"].encode("utf-8")
    assert requests[0]["body_sha256"] == hashlib.sha256(
        requests[0]["body_bytes"]
    ).hexdigest()
    assert any("no body_json" in warning for warning in warnings)


def test_expand_inputs_accepts_directory_and_glob(tmp_path: Path) -> None:
    nested = tmp_path / "live" / "case" / "attempt-01"
    nested.mkdir(parents=True)
    archive = nested / "decisions.jsonl"
    archive.write_text("", encoding="utf-8")

    assert bench.expand_inputs([str(tmp_path)]) == [archive.resolve()]
    assert bench.expand_inputs([str(tmp_path / "**" / "decisions.jsonl")]) == [archive.resolve()]


def test_summarize_uses_nearest_rank_and_deadline_ratio() -> None:
    samples = [
        {"ok": True, "latency_s": 0.1, "ttft_s": 0.02, "generated_tokens": 10},
        {"ok": True, "latency_s": 0.2, "ttft_s": 0.03, "generated_tokens": 20},
        {"ok": True, "latency_s": 3.5, "ttft_s": 0.40, "generated_tokens": 30},
        {"ok": False, "latency_s": 0.05, "error": "boom"},
    ]

    summary = bench.summarize(samples, deadline_ms=3000)

    assert summary["attempted"] == 4
    assert summary["ok_count"] == 3
    assert summary["error_count"] == 1
    assert summary["latency_ms"]["p50"] == pytest.approx(200.0)
    assert summary["latency_ms"]["p95"] == pytest.approx(3500.0)
    assert summary["latency_ms"]["max"] == pytest.approx(3500.0)
    assert summary["ttft_ms"]["p50"] == pytest.approx(30.0)
    assert summary["generated_tokens"]["total"] == 60
    assert summary["over_deadline_count"] == 1
    assert summary["over_deadline_ratio"] == pytest.approx(1 / 3)


def test_grouping_by_round_kind_and_action() -> None:
    samples = [
        {"ok": True, "latency_s": 0.1, "round_kind": "action", "recorded_action": "continue"},
        {"ok": True, "latency_s": 0.2, "round_kind": "action", "recorded_action": "continue"},
        {"ok": True, "latency_s": 0.3, "round_kind": "tool", "recorded_action": None},
    ]

    by_round = bench._group_samples(samples, "round_kind")
    by_action = bench._group_samples(samples, "recorded_action")

    assert by_round["action"]["ok_count"] == 2
    assert by_round["tool"]["ok_count"] == 1
    assert by_action["continue"]["ok_count"] == 2
    assert by_action["none"]["ok_count"] == 1


def test_post_request_sends_original_bytes_and_reads_timings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[bytes] = []

    class _Response:
        status = 200

        def read(self, _size: int) -> bytes:
            return json.dumps(
                {
                    "choices": [{"message": {"content": "{}"}}],
                    "timings": {"prompt_ms": 123.4, "predicted_ms": 50.0, "predicted_n": 7},
                }
            ).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    def _urlopen(request, timeout):
        assert timeout == 5.0
        captured.append(request.data)
        return _Response()

    monkeypatch.setattr(bench.urllib.request, "urlopen", _urlopen)
    body = _body("case:1").encode("utf-8")

    result = bench.post_request("http://127.0.0.1:9934", body, 5.0)

    assert captured == [body]
    assert result["ok"] is True
    assert result["ttft_s"] == pytest.approx(0.1234)
    assert result["generated_tokens"] == 7
    assert result["latency_s"] >= 0


def test_run_benchmark_reports_groups_and_warmup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = tmp_path / "decisions.jsonl"
    _write_archive(archive)
    requests, _ = bench.load_requests([archive])
    calls: list[bytes] = []

    def _fake_post(endpoint: str, body: bytes, timeout: float):
        calls.append(body)
        return {
            "ok": True,
            "status": 200,
            "latency_s": 0.25,
            "ttft_s": 0.05,
            "generated_tokens": 4,
            "content": "{}",
        }

    monkeypatch.setattr(bench, "post_request", _fake_post)
    report = bench.run_benchmark(requests, "http://127.0.0.1:9934", warmup=1, limit=2)

    assert len(calls) == 3
    assert report["measured_count"] == 2
    assert report["summary"]["ok_count"] == 2
    assert report["groups"]["round_kind"]["action"]["ok_count"] == 1
    assert report["groups"]["round_kind"]["tool"]["ok_count"] == 1
    assert report["groups"]["recorded_action"]["continue"]["ok_count"] == 1
    assert report["groups"]["call_index"]["0"]["ok_count"] == 2


def test_write_markdown_includes_deadline_table(tmp_path: Path) -> None:
    report = {
        "generated_at_utc": "2026-11-29T00:00:00Z",
        "chat_url": "http://127.0.0.1:9934/v1/chat/completions",
        "source_files": ["a/decisions.jsonl"],
        "measured_count": 1,
        "request_count": 1,
        "warmup": 0,
        "concurrency": 1,
        "deadline_ms": 3000,
        "summary": bench.summarize(
            [
                {
                    "ok": True,
                    "latency_s": 0.2,
                    "ttft_s": 0.05,
                    "generated_tokens": 5,
                }
            ]
        ),
        "groups": {
            "round_kind": {"action": bench.summarize([])},
            "recorded_action": {"continue": bench.summarize([])},
            "call_index": {"0": bench.summarize([])},
        },
        "notes": ["original bytes"],
        "warmup_errors": [],
    }
    path = tmp_path / "report.md"

    bench.write_markdown(report, path)

    text = path.read_text(encoding="utf-8")
    assert "X1 Altair decision latency replay" in text
    assert "By tool turn / action turn" in text
    assert "Over 3000 ms" in text
