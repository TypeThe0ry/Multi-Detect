#!/usr/bin/env python3
"""Offline hash check and optional online smoke test for an X1 Altair bundle.

Offline (default):
    python3 verify_bundle.py --bundle-dir /opt/x1-altair/bundle --offline

Online against an already running llama-server:
    python3 verify_bundle.py --bundle-dir . --online \
        --endpoint http://127.0.0.1:9934

Online while starting the bundled llama-server binary:
    python3 verify_bundle.py --bundle-dir . --online \
        --llama-server /opt/x1-altair/bin/llama-server

The smoke body is the unmodified ``smoke/request.json`` file.  A valid answer
must be one ``x1.contingency.decision.v1`` action object or one
``x1.contingency.tool.v1`` tool request and must arrive within the manifest
deadline (3000 ms by default).  This script never sends a flight command.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

MANIFEST_NAME = "manifest.json"
DECISION_SCHEMA = "x1.contingency.decision.v1"
TOOL_SCHEMA = "x1.contingency.tool.v1"
REQUIRED_DECISION_FIELDS = (
    "schema",
    "request_id",
    "event_id",
    "mission_id",
    "revision",
    "action",
    "params",
)
REQUIRED_TOOL_FIELDS = ("schema", "tool", "args", "request_id", "call_index")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _safe_relative(value: str) -> bool:
    path = Path(value)
    return not path.is_absolute() and ".." not in path.parts


def load_manifest(bundle_dir: Path) -> dict[str, Any]:
    manifest_path = bundle_dir / MANIFEST_NAME
    with manifest_path.open("r", encoding="utf-8") as handle:
        manifest = json.load(handle)
    if not isinstance(manifest, dict):
        raise ValueError("bundle manifest is not a JSON object")
    return manifest


def verify_offline(bundle_dir: Path) -> dict[str, Any]:
    result: dict[str, Any] = {
        "ok": False,
        "mode": "offline",
        "bundle_dir": str(bundle_dir),
        "files": [],
        "errors": [],
        "warnings": [],
    }
    manifest = load_manifest(bundle_dir)
    if manifest.get("schema") != "altair.orin-bundle-manifest.v1":
        result["errors"].append(
            f"unexpected bundle manifest schema: {manifest.get('schema')!r}"
        )
    entries = manifest.get("files")
    if not isinstance(entries, list) or not entries:
        result["errors"].append("manifest.files is missing or empty")
        entries = []
    for entry in entries:
        if not isinstance(entry, dict):
            result["errors"].append("manifest.files contains a non-object entry")
            continue
        relative = entry.get("path")
        if not isinstance(relative, str) or not _safe_relative(relative):
            result["errors"].append(f"unsafe or missing path: {relative!r}")
            continue
        path = bundle_dir / relative
        if not path.is_file():
            result["errors"].append(f"missing file: {relative}")
            continue
        size = path.stat().st_size
        expected_size = entry.get("bytes")
        if isinstance(expected_size, int) and size != expected_size:
            result["errors"].append(
                f"size mismatch: {relative} expected {expected_size} got {size}"
            )
        expected_sha = entry.get("sha256")
        actual_sha = sha256_file(path)
        file_result = {
            "path": relative,
            "bytes": size,
            "sha256": actual_sha,
            "expected_sha256": expected_sha,
        }
        if not isinstance(expected_sha, str) or actual_sha != expected_sha:
            result["errors"].append(
                f"sha256 mismatch: {relative} expected {expected_sha} got {actual_sha}"
            )
        result["files"].append(file_result)
    model = (manifest.get("model") or {}).get("files") or []
    roles = {entry.get("role") for entry in model if isinstance(entry, dict)}
    if not {"model", "mmproj"} <= roles:
        result["errors"].append("manifest.model.files must contain model and mmproj roles")
    contract = manifest.get("contract") or {}
    if contract.get("decision_schema") != DECISION_SCHEMA:
        result["errors"].append("manifest.contract.decision_schema is not the v1 contract")
    if contract.get("deadline_ms") != 3000:
        result["errors"].append("manifest.contract.deadline_ms is not 3000")
    result["ok"] = not result["errors"]
    return result


def _payload_json(payload: dict[str, Any]) -> tuple[Any, str | None]:
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return None, "response has no choices"
    message = choices[0].get("message") if isinstance(choices[0], dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str):
        return None, "response choice has no string content"
    try:
        return json.loads(content), None
    except json.JSONDecodeError as exc:
        return None, f"model content is not JSON: {exc}"


def validate_decision_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate a chat-completions response, not the request."""
    parsed, error = _payload_json(payload)
    if error:
        return {"ok": False, "kind": None, "errors": [error]}
    if not isinstance(parsed, dict):
        return {"ok": False, "kind": None, "errors": ["model content is not a JSON object"]}
    schema = parsed.get("schema")
    if schema == DECISION_SCHEMA:
        missing = [field for field in REQUIRED_DECISION_FIELDS if field not in parsed]
        if missing:
            return {
                "ok": False,
                "kind": "action",
                "errors": [f"decision missing fields: {', '.join(missing)}"],
            }
        if not isinstance(parsed.get("params"), dict):
            return {"ok": False, "kind": "action", "errors": ["decision params is not an object"]}
        return {"ok": True, "kind": "action", "errors": [], "decision": parsed}
    if schema == TOOL_SCHEMA:
        missing = [field for field in REQUIRED_TOOL_FIELDS if field not in parsed]
        if missing:
            return {
                "ok": False,
                "kind": "tool",
                "errors": [f"tool request missing fields: {', '.join(missing)}"],
            }
        if not isinstance(parsed.get("args"), dict):
            return {"ok": False, "kind": "tool", "errors": ["tool args is not an object"]}
        return {"ok": True, "kind": "tool", "errors": [], "tool": parsed}
    return {
        "ok": False,
        "kind": "unknown",
        "errors": [f"unexpected schema: {schema!r}"],
    }


def _chat_url(endpoint: str) -> str:
    endpoint = endpoint.rstrip("/")
    if endpoint.endswith("/v1/chat/completions"):
        return endpoint
    return endpoint + "/v1/chat/completions"


def post_smoke(
    endpoint: str, body_path: Path, timeout: float, deadline_ms: int
) -> dict[str, Any]:
    body = body_path.read_bytes()
    request = urllib.request.Request(
        _chat_url(endpoint),
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(1 << 20)
            status = response.status
        elapsed_ms = (time.perf_counter() - started) * 1000.0
    except urllib.error.HTTPError as exc:
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        detail = exc.read(4096).decode("utf-8", errors="replace")
        return {
            "ok": False,
            "elapsed_ms": elapsed_ms,
            "status": exc.code,
            "errors": [f"HTTP {exc.code}: {detail}"],
        }
    except Exception as exc:
        return {
            "ok": False,
            "elapsed_ms": (time.perf_counter() - started) * 1000.0,
            "status": None,
            "errors": [f"{type(exc).__name__}: {exc}"],
        }
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        return {
            "ok": False,
            "elapsed_ms": elapsed_ms,
            "status": status,
            "errors": [f"invalid response JSON: {exc}"],
        }
    validated = validate_decision_payload(payload)
    validated.update(
        {
            "elapsed_ms": elapsed_ms,
            "status": status,
            "within_deadline": elapsed_ms <= deadline_ms,
            "timings": payload.get("timings"),
        }
    )
    if not validated["within_deadline"]:
        validated["ok"] = False
        validated.setdefault("errors", []).append(
            f"smoke decision took {elapsed_ms:.0f} ms > {deadline_ms} ms"
        )
    return validated


def _wait_health(endpoint: str, timeout: float) -> dict[str, Any]:
    url = endpoint.rstrip("/") + "/health"
    deadline = time.monotonic() + timeout
    last_error = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                if response.status == 200:
                    return {"ok": True, "url": url}
        except Exception as exc:  # server still loading
            last_error = f"{type(exc).__name__}: {exc}"
        time.sleep(1)
    return {"ok": False, "url": url, "error": last_error or "health check timed out"}


def _launch_args(manifest: dict[str, Any], bundle_dir: Path, host: str, port: int) -> list[str]:
    model_files = (manifest.get("model") or {}).get("files") or []
    by_role = {
        entry["role"]: entry["path"]
        for entry in model_files
        if isinstance(entry, dict) and "role" in entry and "path" in entry
    }
    substitutions = {
        "{model}": str(bundle_dir / by_role["model"]),
        "{mmproj}": str(bundle_dir / by_role["mmproj"]),
        "{host}": host,
        "{port}": str(port),
    }
    template = (manifest.get("llama_server") or {}).get("launch_args")
    if not isinstance(template, list) or not template:
        raise ValueError("manifest.llama_server.launch_args is missing")
    args = []
    for value in template:
        text = str(value)
        for token, replacement in substitutions.items():
            text = text.replace(token, replacement)
        args.append(text)
    return args


def _start_server(
    manifest: dict[str, Any], bundle_dir: Path, binary: Path, host: str, port: int
) -> tuple[subprocess.Popen[bytes], Any, dict[str, Any]]:
    args = [str(binary), *_launch_args(manifest, bundle_dir, host, port)]
    log = tempfile.TemporaryFile()
    process = subprocess.Popen(
        args, cwd=binary.parent, stdout=log, stderr=subprocess.STDOUT
    )
    health = _wait_health(f"http://{host}:{port}", 300)
    return process, log, {"command": args, "health": health}


def _stop_server(process: subprocess.Popen[bytes], log: Any) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
    log.close()


def verify_online(
    bundle_dir: Path,
    *,
    endpoint: str = "http://127.0.0.1:9934",
    llama_server: Path | None = None,
    timeout: float = 60.0,
) -> dict[str, Any]:
    manifest = load_manifest(bundle_dir)
    contract = manifest.get("contract") or {}
    deadline_ms = int(contract.get("deadline_ms") or 3000)
    smoke = bundle_dir / str(manifest.get("smoke_request") or "smoke/request.json")
    result: dict[str, Any] = {
        "ok": False,
        "mode": "online",
        "bundle_dir": str(bundle_dir),
        "endpoint": endpoint,
        "smoke_request": str(smoke),
        "deadline_ms": deadline_ms,
        "errors": [],
    }
    if not smoke.is_file():
        result["errors"].append(f"smoke request not found: {smoke}")
        return result
    process = None
    log = None
    try:
        if llama_server is not None:
            binary = llama_server
            parsed = urllib.parse.urlparse(endpoint)
            host = parsed.hostname or "127.0.0.1"
            port = parsed.port or 9934
            process, log, launch = _start_server(manifest, bundle_dir, binary, host, port)
            result["launch"] = launch
            if not launch["health"]["ok"]:
                result["errors"].append(
                    f"llama-server did not become healthy: {launch['health']}"
                )
                return result
        result["smoke"] = post_smoke(endpoint, smoke, timeout, deadline_ms)
        result["ok"] = bool(result["smoke"].get("ok"))
        if not result["ok"]:
            result["errors"].extend(result["smoke"].get("errors") or ["smoke failed"])
        return result
    finally:
        if process is not None and log is not None:
            _stop_server(process, log)


def _resolve_binary(value: str | None) -> Path | None:
    if not value:
        return None
    path = Path(value)
    if path.is_file():
        return path
    found = shutil.which(value)
    return Path(found) if found else None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle-dir", type=Path, required=True)
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Verify hashes only (default when --online is absent)",
    )
    parser.add_argument("--online", action="store_true", help="Send the smoke decision request")
    parser.add_argument(
        "--endpoint",
        default="http://127.0.0.1:9934",
        help="Endpoint for --online; also the host/port used to start --llama-server",
    )
    parser.add_argument(
        "--llama-server",
        help="Start this bundled llama-server binary before the smoke request",
    )
    parser.add_argument("--timeout", type=float, default=60.0)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.online:
        binary = _resolve_binary(args.llama_server)
        if args.llama_server and binary is None:
            print(f"error: llama-server not found: {args.llama_server}", file=sys.stderr)
            return 2
        report = verify_online(
            args.bundle_dir,
            endpoint=args.endpoint,
            llama_server=binary,
            timeout=args.timeout,
        )
    else:
        report = verify_offline(args.bundle_dir)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
