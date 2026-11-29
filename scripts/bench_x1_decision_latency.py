#!/usr/bin/env python3
"""Replay recorded X1 Altair decision requests and measure llama-server latency.

The input is a gate/closed-loop ``decisions.jsonl`` archive.  Only the original
``turn_sent.body_json`` bytes are POSTed; the script never rebuilds, augments or
otherwise modifies a request body.  Successful responses are grouped by tool
turn vs. action turn, by recorded action, and by tool call index.

TTFT is taken from llama-server's ``timings.prompt_ms`` (non-streaming response:
prefill plus first-token scheduling), total latency is the wall-clock HTTP call.
A response slower than the 3000 ms contingency deadline is counted, not hidden.
"""

from __future__ import annotations

import argparse
import glob
import hashlib
import json
import math
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEADLINE_MS = 3000
DECISION_SCHEMA = "x1.contingency.decision.v1"
TOOL_SCHEMA = "x1.contingency.tool.v1"
DEFAULT_ENDPOINT = "http://127.0.0.1:9934"
CONTRACT = "altair.x1-decision-latency-benchmark.v1"


def expand_inputs(inputs: Iterable[str]) -> list[Path]:
    """Expand files, globs and directories (recursively finding decisions.jsonl)."""
    paths: list[Path] = []
    for raw in inputs:
        if any(character in raw for character in "*?["):
            matches = sorted(Path(path) for path in glob.glob(raw, recursive=True))
            paths.extend(path for path in matches if path.is_file())
            continue
        path = Path(raw)
        if path.is_dir():
            paths.extend(sorted(path.rglob("decisions.jsonl")))
        elif path.is_file():
            paths.append(path)
        else:
            raise FileNotFoundError(f"decision archive not found: {raw}")
    unique: dict[str, Path] = {}
    for path in paths:
        resolved = path.resolve()
        unique.setdefault(str(resolved), resolved)
    if not unique:
        raise FileNotFoundError("no decisions.jsonl files matched")
    return [unique[key] for key in sorted(unique)]


def _result_index(rows: list[dict[str, Any]]) -> dict[tuple[Any, Any], dict[str, Any]]:
    results: dict[tuple[Any, Any], dict[str, Any]] = {}
    for row in rows:
        if row.get("kind") != "turn_result":
            continue
        key = (row.get("request_id"), row.get("call_index", 0))
        results[key] = row
    return results


def _classify_result(result: dict[str, Any] | None) -> tuple[str, str | None, str | None]:
    """Return (round kind, recorded action, recorded error)."""
    if result is None:
        return "unknown", None, None
    if result.get("backend_error"):
        error = result["backend_error"]
        if isinstance(error, dict):
            return "error", None, f"{error.get('type')}: {error.get('message')}"
        return "error", None, str(error)
    output = result.get("model_output")
    if not isinstance(output, str) or not output.strip():
        return "unknown", None, "turn_result without model_output"
    try:
        parsed = json.loads(output)
    except json.JSONDecodeError as exc:
        return "error", None, f"invalid JSON: {exc}"
    if not isinstance(parsed, dict):
        return "error", None, "model output is not a JSON object"
    schema = parsed.get("schema")
    if schema == TOOL_SCHEMA:
        return "tool", None, None
    if schema == DECISION_SCHEMA:
        action = parsed.get("action")
        return "action", action if isinstance(action, str) else None, None
    return "error", None, f"unexpected schema: {schema!r}"


def load_requests(paths: Iterable[Path]) -> tuple[list[dict[str, Any]], list[str]]:
    """Load original request bodies plus recorded-turn metadata from JSONL files."""
    requests: list[dict[str, Any]] = []
    warnings: list[str] = []
    for path in paths:
        try:
            lines = path.read_text(encoding="utf-8-sig").splitlines()
        except OSError as exc:
            warnings.append(f"{path}: could not read: {exc}")
            continue
        rows: list[dict[str, Any]] = []
        for line_number, line in enumerate(lines, start=1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                warnings.append(f"{path}:{line_number}: invalid JSON: {exc}")
                continue
            if isinstance(row, dict):
                rows.append({**row, "_line_number": line_number})
            else:
                warnings.append(f"{path}:{line_number}: line is not a JSON object")
        results = _result_index(rows)
        for row in rows:
            if row.get("kind") != "turn_sent":
                continue
            line_number = row.get("_line_number")
            body_json = row.get("body_json")
            if not isinstance(body_json, str) or not body_json.strip():
                warnings.append(
                    f"{path}: turn_sent {row.get('request_id')!r} has no body_json; skipped"
                )
                continue
            request_id = row.get("request_id")
            call_index = row.get("call_index", 0)
            round_kind, action, error = _classify_result(results.get((request_id, call_index)))
            body_bytes = body_json.encode("utf-8")
            request = row.get("request") if isinstance(row.get("request"), dict) else {}
            requests.append(
                {
                    "source": str(path),
                    "line": line_number,
                    "request_id": request_id,
                    "call_index": call_index,
                    "body_json": body_json,
                    "body_bytes": body_bytes,
                    "body_sha256": hashlib.sha256(body_bytes).hexdigest(),
                    "round_kind": round_kind,
                    "recorded_action": action,
                    "recorded_error": error,
                    "recorded_latency_ms": (
                        results.get((request_id, call_index)) or {}
                    ).get("latency_ms"),
                    "request_trigger": request.get("trigger"),
                    "request_event_id": request.get("event_id"),
                }
            )
    return requests, warnings


def _chat_url(endpoint: str) -> str:
    endpoint = endpoint.rstrip("/")
    if endpoint.endswith("/v1/chat/completions"):
        return endpoint
    return endpoint + "/v1/chat/completions"


def post_request(endpoint: str, body_bytes: bytes, timeout: float) -> dict[str, Any]:
    """POST the exact request bytes and return latency/token measurements."""
    url = _chat_url(endpoint)
    request = urllib.request.Request(
        url, data=body_bytes, headers={"Content-Type": "application/json"}, method="POST"
    )
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(1 << 20)
            status = response.status
        latency_s = time.perf_counter() - started
    except urllib.error.HTTPError as exc:
        latency_s = time.perf_counter() - started
        detail = exc.read(4096).decode("utf-8", errors="replace")
        return {
            "ok": False,
            "status": exc.code,
            "latency_s": latency_s,
            "error": f"HTTP {exc.code}: {detail}",
        }
    except Exception as exc:  # transport, timeout, DNS, connection reset
        return {
            "ok": False,
            "status": None,
            "latency_s": time.perf_counter() - started,
            "error": f"{type(exc).__name__}: {exc}",
        }
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        return {
            "ok": False,
            "status": status,
            "latency_s": latency_s,
            "error": f"invalid JSON response: {exc}",
        }
    timings = payload.get("timings") or {}
    prompt_ms = timings.get("prompt_ms")
    predicted_ms = timings.get("predicted_ms")
    predicted_n = timings.get("predicted_n")
    content = None
    try:
        content = payload["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        pass
    return {
        "ok": True,
        "status": status,
        "latency_s": latency_s,
        "ttft_s": (prompt_ms / 1000.0) if isinstance(prompt_ms, (int, float)) else None,
        "predicted_ms": predicted_ms if isinstance(predicted_ms, (int, float)) else None,
        "generated_tokens": predicted_n if isinstance(predicted_n, int) else None,
        "content": content,
    }


def _percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(fraction * len(ordered)))
    return ordered[min(rank, len(ordered)) - 1]


def _stats(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"count": 0, "min": None, "mean": None, "p50": None, "p95": None, "max": None}
    return {
        "count": len(values),
        "min": min(values),
        "mean": sum(values) / len(values),
        "p50": _percentile(values, 0.50),
        "p95": _percentile(values, 0.95),
        "max": max(values),
    }


def summarize(samples: list[dict[str, Any]], deadline_ms: int = DEADLINE_MS) -> dict[str, Any]:
    """Summarise measured samples; failed calls remain visible as errors."""
    successful = [sample for sample in samples if sample.get("ok")]
    latencies = [sample["latency_s"] for sample in successful]
    ttfts = [sample["ttft_s"] for sample in successful if sample.get("ttft_s") is not None]
    tokens = [
        sample["generated_tokens"]
        for sample in successful
        if isinstance(sample.get("generated_tokens"), int)
    ]
    over = [value for value in latencies if value * 1000.0 > deadline_ms]
    return {
        "attempted": len(samples),
        "ok_count": len(successful),
        "error_count": len(samples) - len(successful),
        "deadline_ms": deadline_ms,
        "over_deadline_count": len(over),
        "over_deadline_ratio": (len(over) / len(successful)) if successful else None,
        "latency_ms": {
            key: (value * 1000.0 if value is not None else None)
            for key, value in _stats(latencies).items()
        },
        "ttft_ms": {
            key: (value * 1000.0 if value is not None else None)
            for key, value in _stats(ttfts).items()
        },
        "generated_tokens": {
            **_stats([float(value) for value in tokens]),
            "total": sum(tokens),
        },
    }


def _group_samples(samples: list[dict[str, Any]], key: str) -> dict[str, Any]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for sample in samples:
        value = sample.get(key)
        label = str(value) if value is not None else "none"
        grouped[label].append(sample)
    return {label: summarize(grouped[label]) for label in sorted(grouped)}


def run_benchmark(
    requests: list[dict[str, Any]],
    endpoint: str,
    *,
    limit: int = 0,
    warmup: int = 0,
    timeout: float = 60.0,
) -> dict[str, Any]:
    if warmup < 0:
        raise ValueError("warmup must be non-negative")
    if limit < 0:
        raise ValueError("limit must be non-negative")
    if not requests:
        raise ValueError("no turn_sent requests with body_json were found")
    warmup_errors: list[str] = []
    warmup_samples: list[dict[str, Any]] = []
    for index in range(warmup):
        source = requests[index % len(requests)]
        result = post_request(endpoint, source["body_bytes"], timeout)
        warmup_samples.append(
            {
                "request_id": source["request_id"],
                "call_index": source["call_index"],
                **result,
            }
        )
        if not result["ok"]:
            warmup_errors.append(
                f"warmup {source['request_id']} call {source['call_index']}: {result['error']}"
            )
    selected = requests[:limit] if limit else list(requests)
    samples: list[dict[str, Any]] = []
    for source in selected:
        result = post_request(endpoint, source["body_bytes"], timeout)
        sample = {
            "source": source["source"],
            "line": source["line"],
            "request_id": source["request_id"],
            "call_index": source["call_index"],
            "round_kind": source["round_kind"],
            "recorded_action": source["recorded_action"],
            "recorded_latency_ms": source["recorded_latency_ms"],
            "request_trigger": source["request_trigger"],
            "body_sha256": source["body_sha256"],
            **result,
        }
        samples.append(sample)
    groups = {
        "round_kind": _group_samples(samples, "round_kind"),
        "recorded_action": _group_samples(samples, "recorded_action"),
        "call_index": _group_samples(samples, "call_index"),
        "trigger": _group_samples(samples, "request_trigger"),
    }
    return {
        "contract": CONTRACT,
        "generated_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "endpoint": endpoint,
        "chat_url": _chat_url(endpoint),
        "deadline_ms": DEADLINE_MS,
        "concurrency": 1,
        "warmup": warmup,
        "limit": limit,
        "request_count": len(requests),
        "measured_count": len(selected),
        "source_files": sorted({source["source"] for source in requests}),
        "sources": [
            {
                "source": source["source"],
                "request_id": source["request_id"],
                "call_index": source["call_index"],
                "round_kind": source["round_kind"],
                "recorded_action": source["recorded_action"],
                "body_sha256": source["body_sha256"],
            }
            for source in requests
        ],
        "warmup_samples": warmup_samples,
        "warmup_errors": warmup_errors,
        "summary": summarize(samples),
        "groups": groups,
        "samples": samples,
        "notes": [
            "Request bodies are the original turn_sent.body_json bytes; no field is rewritten.",
            "TTFT uses llama-server timings.prompt_ms for a non-streaming request.",
            "Total latency is the full HTTP wall-clock call and includes queueing.",
            "The 3000 ms contingency deadline is a software ceiling, not a physical guarantee.",
        ],
    }


def _ms(value: Any) -> str:
    return "—" if value is None else f"{value:.1f}"


def write_markdown(report: dict[str, Any], path: Path) -> None:
    summary = report["summary"]
    lines = [
        "# X1 Altair decision latency replay",
        "",
        f"- Generated (UTC): {report['generated_at_utc']}",
        f"- Endpoint: `{report['chat_url']}`",
        f"- Source files: {len(report['source_files'])}",
        f"- Requests: {report['measured_count']} measured / {report['request_count']} loaded"
        f" (warmup={report['warmup']}, concurrency={report['concurrency']})",
        f"- Deadline: {report['deadline_ms']} ms",
        "",
        "## Overall",
        "",
        "| Metric | P50 | P95 | Max | Mean |",
        "|---|---:|---:|---:|---:|",
        f"| Total latency (ms) | {_ms(summary['latency_ms']['p50'])} "
        f"| {_ms(summary['latency_ms']['p95'])} | {_ms(summary['latency_ms']['max'])} "
        f"| {_ms(summary['latency_ms']['mean'])} |",
        f"| TTFT / prompt (ms) | {_ms(summary['ttft_ms']['p50'])} "
        f"| {_ms(summary['ttft_ms']['p95'])} | {_ms(summary['ttft_ms']['max'])} "
        f"| {_ms(summary['ttft_ms']['mean'])} |",
        f"| Generated tokens | {_ms(summary['generated_tokens']['p50'])} "
        f"| {_ms(summary['generated_tokens']['p95'])} | {_ms(summary['generated_tokens']['max'])} "
        f"| {_ms(summary['generated_tokens']['mean'])} |",
        "",
        f"- OK: {summary['ok_count']} / {summary['attempted']}; errors: {summary['error_count']}",
        f"- Over {report['deadline_ms']} ms: {summary['over_deadline_count']}"
        f" ({_ratio(summary['over_deadline_ratio'])})",
        "",
        "## By tool turn / action turn",
        "",
        "| Group | n | OK | P50 ms | P95 ms | Max ms | >3 s |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for label, group in report["groups"]["round_kind"].items():
        lines.append(_group_row(label, group))
    lines.extend(
        [
            "",
            "## By recorded action",
            "",
            "| Action | n | OK | P50 ms | P95 ms | Max ms | >3 s |",
            "|---|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for label, group in report["groups"]["recorded_action"].items():
        lines.append(_group_row(label, group))
    lines.extend(
        [
            "",
            "## By tool call index",
            "",
            "| call_index | n | OK | P50 ms | P95 ms | Max ms | >3 s |",
            "|---|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for label, group in report["groups"]["call_index"].items():
        lines.append(_group_row(label, group))
    lines.extend(["", "## Notes", ""])
    lines.extend(f"- {note}" for note in report["notes"])
    if report["warmup_errors"]:
        lines.extend(["", "Warmup errors:"])
        lines.extend(f"- {error}" for error in report["warmup_errors"])
    lines.append("")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8", newline="\n")


def _ratio(value: float | None) -> str:
    return "—" if value is None else f"{value * 100.0:.1f}%"


def _group_row(label: str, group: dict[str, Any]) -> str:
    return (
        f"| {label} | {group['attempted']} | {group['ok_count']} "
        f"| {_ms(group['latency_ms']['p50'])} | {_ms(group['latency_ms']['p95'])} "
        f"| {_ms(group['latency_ms']['max'])} | {_ratio(group['over_deadline_ratio'])} |"
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "inputs",
        nargs="+",
        help="decisions.jsonl path(s), directories, or glob patterns",
    )
    parser.add_argument(
        "--endpoint",
        default=DEFAULT_ENDPOINT,
        help=f"llama-server base URL or /v1/chat/completions URL (default: {DEFAULT_ENDPOINT})",
    )
    parser.add_argument("--limit", type=int, default=0, help="Measured request limit; 0 = all")
    parser.add_argument("--warmup", type=int, default=1, help="Warmup requests, excluded")
    parser.add_argument(
        "--concurrency", type=int, choices=(1,), default=1, help="Only serial replay is supported"
    )
    parser.add_argument(
        "--timeout", type=float, default=60.0, help="Per-request timeout in seconds"
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=ROOT / ".tmp/x1-decision-latency.json",
        help="JSON report path",
    )
    parser.add_argument("--markdown", type=Path, help="Markdown report path; defaults beside JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        paths = expand_inputs(args.inputs)
        requests, warnings = load_requests(paths)
        report = run_benchmark(
            requests,
            args.endpoint,
            limit=args.limit,
            warmup=args.warmup,
            timeout=args.timeout,
        )
    except (FileNotFoundError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    report["warnings"] = warnings
    output = args.output
    markdown = args.markdown or output.with_suffix(".md")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    write_markdown(report, markdown)
    summary = report["summary"]
    print(
        json.dumps(
            {
                "status": "measured" if summary["ok_count"] else "failed",
                "measured": report["measured_count"],
                "ok": summary["ok_count"],
                "errors": summary["error_count"],
                "p50_ms": summary["latency_ms"]["p50"],
                "p95_ms": summary["latency_ms"]["p95"],
                "over_deadline_ratio": summary["over_deadline_ratio"],
                "json": str(output),
                "markdown": str(markdown),
            },
            indent=2,
        )
    )
    return 0 if summary["ok_count"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
