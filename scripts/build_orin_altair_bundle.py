#!/usr/bin/env python3
"""Build a self-contained X1 Altair Orin deployment bundle.

The source is an Altair delivery directory containing ``manifest.json``,
``export-provenance.json``, ``export.sha256`` and the two GGUF files.  The
builder verifies the source hashes, stages the model (copy or symlink), copies
the systemd/env/verify templates, writes a bundle manifest and optionally packs
everything into ``tar.gz`` or ``tar.zst``.

No file in the bundle carries a flight-command, MAVLink or actuator interface.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEPLOY_DIR = ROOT / "deploy/jetson/x1-altair"
DEFAULT_SOURCE = Path("/data/scratch/cx/altair/deliver/x1fl11-s57")
DEFAULT_OUTPUT = ROOT / ".tmp/x1-orin-bundle/x1fl11-s57"
BUNDLE_SCHEMA = "altair.orin-bundle-manifest.v1"
SOURCE_SCHEMA = "altair.deployment-manifest.v1"
DECISION_SCHEMA = "x1.contingency.decision.v1"
TOOL_SCHEMA = "x1.contingency.tool.v1"
DEADLINE_MS = 3000
MAX_DECISION_BYTES = 6144
TARGET_BUDGET_BYTES = 3_500_000_000

SYSTEM_PROMPT = (
    "You are the onboard Altair planner. Return one x1.contingency.decision.v1 JSON object "
    "with schema, request_id, event_id, mission_id, revision, action and params. Echo the "
    "current IDs from the request and state (event_id comes from the request, not "
    "latest_event_id). Actions: continue/return/land-now/abort-transition with empty params, "
    "loiter with hold_ref, retask with plan, gimbal-retarget with pitch_deg and yaw_deg. "
    "Select only a defensible action given the observations and available evidence."
)

SMOKE_REQUEST = {
    "schema": "x1.contingency.request.v1",
    "request_id": "bundle-smoke:1",
    "event_id": 1,
    "deadline_ms": DEADLINE_MS,
    "remaining_plan_sha256": None,
    "native_owner": None,
    "hold_refs": [],
    "capabilities": ["airframe:x1", "gimbal_control"],
    "actions": [
        "abort-transition",
        "continue",
        "gimbal-retarget",
        "land-now",
        "loiter",
        "retask",
        "return",
    ],
    "state": {
        "schema": "x1.contingency.state.v1",
        "vehicle": "delta_tailsitter_gimbal_cam",
        "mission_id": "bundle-smoke",
        "revision": 1,
        "t_ms": 0,
        "latest_event_id": 1,
        "telemetry": {},
        "host_leg": None,
        "events": [
            {
                "id": 1,
                "type": "link_loss",
                "t_ms": 0,
                "source": "bundle_smoke",
                "severity": "warning",
                "confidence": 1.0,
            }
        ],
    },
}

LAUNCH_ARGS = [
    "--model",
    "{model}",
    "--mmproj",
    "{mmproj}",
    "--host",
    "{host}",
    "--port",
    "{port}",
    "-ngl",
    "all",
    "-c",
    "8192",
    "-np",
    "1",
    "--no-webui",
    "--cache-ram",
    "0",
]

BUILD_COMMAND = (
    "cmake -S . -B build -DGGML_CUDA=ON -DCMAKE_CUDA_ARCHITECTURES=87 "
    "-DCMAKE_BUILD_TYPE=Release && cmake --build build --config Release -j\"$(nproc)\""
)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _parse_export_sha256(path: Path) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        digest, name = parts
        hashes[name.lstrip("*").removeprefix("./")] = digest.casefold()
    return hashes


def verify_source(source: Path, *, verify_export_sha256: bool = True) -> dict[str, Any]:
    """Verify the delivery manifest (and optional export.sha256) before staging."""
    manifest_path = source / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"source manifest not found: {manifest_path}")
    manifest = _read_json(manifest_path)
    if manifest.get("schema") != SOURCE_SCHEMA:
        raise ValueError(f"unexpected source manifest schema: {manifest.get('schema')!r}")
    errors: list[str] = []
    cache: dict[Path, str] = {}

    def digest(path: Path) -> str:
        if path not in cache:
            cache[path] = sha256_file(path)
        return cache[path]

    entries = manifest.get("files")
    if not isinstance(entries, list) or not entries:
        raise ValueError("source manifest.files is missing or empty")
    for entry in entries:
        if not isinstance(entry, dict):
            errors.append("source manifest.files contains a non-object")
            continue
        relative = entry.get("path")
        if (
            not isinstance(relative, str)
            or Path(relative).is_absolute()
            or ".." in Path(relative).parts
        ):
            errors.append(f"unsafe source path: {relative!r}")
            continue
        path = source / relative
        if not path.is_file():
            errors.append(f"missing source file: {relative}")
            continue
        expected_bytes = entry.get("bytes")
        if isinstance(expected_bytes, int) and path.stat().st_size != expected_bytes:
            errors.append(f"source size mismatch: {relative}")
        expected_sha = entry.get("sha256")
        if not isinstance(expected_sha, str) or digest(path) != expected_sha.casefold():
            errors.append(f"source sha256 mismatch: {relative}")
        source_manifest_path = source / "manifest.json.sha256"
        if source_manifest_path.is_file():
            recorded = source_manifest_path.read_text(encoding="utf-8").split()
            if recorded and digest(manifest_path) != recorded[0].casefold():
                errors.append("manifest.json does not match manifest.json.sha256")
    if verify_export_sha256:
        export_path = source / "export.sha256"
        if export_path.is_file():
            for relative, expected in _parse_export_sha256(export_path).items():
                path = source / relative
                if not path.is_file():
                    errors.append(f"export.sha256 names a missing file: {relative}")
                    continue
                if digest(path) != expected:
                    errors.append(f"export.sha256 mismatch: {relative}")
        else:
            errors.append("export.sha256 is missing")
    if errors:
        raise ValueError("source verification failed:\n" + "\n".join(errors))
    return manifest


def _model_files(
    source_manifest: dict[str, Any], source: Path
) -> tuple[dict[str, Any], dict[str, Any]]:
    models: list[dict[str, Any]] = []
    mmprojs: list[dict[str, Any]] = []
    for entry in source_manifest.get("files") or []:
        path = Path(str(entry.get("path", "")))
        name = path.name.casefold()
        record = {
            "path": str(path),
            "source": str(source / path),
            "bytes": int(entry.get("bytes", (source / path).stat().st_size)),
            "sha256": str(entry.get("sha256", "")).casefold(),
        }
        if name.endswith(".gguf") and "mmproj" in name:
            mmprojs.append(record)
        elif name.endswith(".gguf"):
            models.append(record)
    if len(models) != 1 or len(mmprojs) != 1:
        raise ValueError(
            f"expected exactly one model GGUF and one mmproj GGUF, got {len(models)}/{len(mmprojs)}"
        )
    return models[0], mmprojs[0]


def _kv_estimate() -> dict[str, Any]:
    # LFM3-Omni-2B text_config: 24 layers = 6 full_attention + 5 sliding_attention
    # (window 256) + 13 conv layers.  KV exists only for attention layers:
    # 4 KV heads * head_dim 128 * f16 (2 bytes) * {K,V}.
    full_layers = 6
    sliding_layers = 5
    sliding_window = 256
    context = 8192
    kv_heads = 4
    head_dim = 128
    bytes_per_token_layer = kv_heads * head_dim * 2 * 2
    full_bytes = full_layers * context * bytes_per_token_layer
    sliding_bytes = sliding_layers * sliding_window * bytes_per_token_layer
    full_swa_bytes = sliding_layers * context * bytes_per_token_layer
    return {
        "estimate": True,
        "basis": (
            "config.json text_config: 6 full_attention + 5 sliding_attention "
            f"(window {sliding_window}) layers, {kv_heads} KV heads, head_dim {head_dim}, "
            "f16 K/V; compute buffers and graph allocations excluded."
        ),
        "context": context,
        "full_attention_layers": full_layers,
        "sliding_attention_layers": sliding_layers,
        "sliding_window": sliding_window,
        "bytes_per_token_layer": bytes_per_token_layer,
        "kv_cache_bytes": full_bytes + sliding_bytes,
        "upper_bound_if_swa_uses_full_context_bytes": full_bytes + full_swa_bytes,
    }


def _smoke_body() -> bytes:
    body = {
        "model": "local",
        "temperature": 0,
        "max_tokens": 512,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "task": "Bundle smoke test: link loss while returning home.",
                        "request": SMOKE_REQUEST,
                    },
                    separators=(",", ":"),
                ),
            },
        ],
    }
    return (json.dumps(body, separators=(",", ":")) + "\n").encode("utf-8")


def _copy_or_link(source: Path, destination: Path, mode: str) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists() or destination.is_symlink():
        destination.unlink()
    if mode == "link":
        os.symlink(source.resolve(), destination)
    else:
        shutil.copy2(source, destination)


def _file_entries(bundle_dir: Path) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for path in sorted(bundle_dir.rglob("*")):
        if (
            not path.is_file()
            or path == bundle_dir / "manifest.json"
            or "__pycache__" in path.parts
            or path.suffix == ".pyc"
        ):
            continue
        relative = path.relative_to(bundle_dir).as_posix()
        entry = {
            "path": relative,
            "bytes": path.stat().st_size,
            "sha256": sha256_file(path),
        }
        if path.is_symlink():
            entry["symlink"] = os.readlink(path)
        entries.append(entry)
    return entries


def _write_rollback(bundle_dir: Path, manifest: dict[str, Any]) -> None:
    lines = [
        f"# {manifest['bundle_version']} rollback",
        "",
        "This bundle adds no flight-command interface.  Roll back only the model",
        "service, never the aircraft's PX4/native safety configuration.",
        "",
        "## Keep the previous bundle",
        "",
        "Before installing, move the current model directory aside:",
        "",
        "```bash",
        "sudo systemctl stop x1-altair-llama.service",
        "sudo mv /opt/x1-altair/models /opt/x1-altair/models.previous-$(date -u +%Y%m%dT%H%M%SZ)",
        "```",
        "",
        "## Reinstall this bundle",
        "",
        "```bash",
        "sudo install -d -o x1altair -g x1altair -m 0755 /opt/x1-altair/models",
        "sudo install -o x1altair -g x1altair -m 0644 models/*.gguf /opt/x1-altair/models/",
        "sudo systemctl daemon-reload",
        "sudo systemctl restart x1-altair-llama.service",
        "python3 verify_bundle.py --bundle-dir . --offline",
        "python3 verify_bundle.py --bundle-dir . --online \\",
        "  --llama-server /opt/x1-altair/bin/llama-server",
        "```",
        "",
        "## Roll back to the previous model",
        "",
        "```bash",
        "sudo systemctl stop x1-altair-llama.service",
        "sudo mv /opt/x1-altair/models /opt/x1-altair/models.failed-$(date -u +%Y%m%dT%H%M%SZ)",
        "sudo mv /opt/x1-altair/models.previous-* /opt/x1-altair/models",
        "sudo systemctl start x1-altair-llama.service",
        "```",
        "",
        "Then verify `/health` and the recorded decision latency again.  A bundle",
        "must never be accepted on the basis of workstation proxy numbers alone.",
        "",
        f"- Bundle version: `{manifest['bundle_version']}`",
        f"- Model: `{manifest['model']['name']}` seed `{manifest['model']['seed']}`",
        f"- Contract: `{manifest['contract']['decision_schema']}` / "
        f"`{manifest['contract']['tool_schema']}`",
        "",
    ]
    (bundle_dir / "ROLLBACK.md").write_text("\n".join(lines), encoding="utf-8", newline="\n")


def build_bundle(
    source: Path,
    output: Path,
    *,
    model_mode: str = "copy",
    model_name: str = "LFM3-Omni-2B",
    seed: int | None = None,
    bundle_version: str | None = None,
    llama_build: str = "b11998",
    created_utc: str | None = None,
    overwrite: bool = False,
    verify_export_sha256: bool = True,
) -> dict[str, Any]:
    if model_mode not in {"copy", "link"}:
        raise ValueError("model_mode must be copy or link")
    source = source.resolve()
    source_manifest = verify_source(source, verify_export_sha256=verify_export_sha256)
    model_entry, mmproj_entry = _model_files(source_manifest, source)
    provenance_path = source / "export-provenance.json"
    provenance = _read_json(provenance_path)
    if seed is None:
        tag = str(provenance.get("tag", ""))
        seed = int(tag) if tag.isdigit() else 0
    package_name = str(source_manifest.get("package_name") or source.name)
    version = bundle_version or f"{package_name}-orin-r1"
    created = created_utc or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    if output.exists():
        if not output.is_dir():
            raise FileExistsError(f"output exists and is not a directory: {output}")
        if any(output.iterdir()) and not overwrite:
            raise FileExistsError(f"output directory is not empty (use --overwrite): {output}")
        if overwrite:
            shutil.rmtree(output)
    output.mkdir(parents=True, exist_ok=True)

    for record in (model_entry, mmproj_entry):
        destination = output / "models" / Path(record["path"]).name
        _copy_or_link(source / record["path"], destination, model_mode)
        if sha256_file(destination) != record["sha256"]:
            raise ValueError(f"staged model hash mismatch: {destination}")

    shutil.copytree(
        DEPLOY_DIR,
        output / "systemd",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    for name in ("x1-altair-healthcheck",):
        path = output / "systemd" / name
        if path.exists():
            path.chmod(0o755)
    shutil.copy2(DEPLOY_DIR / "verify_bundle.py", output / "verify_bundle.py")
    (output / "verify_bundle.py").chmod(0o755)
    bench_script = ROOT / "scripts/bench_x1_decision_latency.py"
    if bench_script.is_file():
        shutil.copy2(bench_script, output / "bench_x1_decision_latency.py")
        (output / "bench_x1_decision_latency.py").chmod(0o755)

    source_dir = output / "source"
    source_dir.mkdir()
    for name in (
        "manifest.json",
        "manifest.json.sha256",
        "export-provenance.json",
        "export.sha256",
    ):
        path = source / name
        if path.is_file():
            shutil.copy2(path, source_dir / name)

    smoke_dir = output / "smoke"
    smoke_dir.mkdir()
    smoke_path = smoke_dir / "request.json"
    smoke_path.write_bytes(_smoke_body())

    kv = _kv_estimate()
    resident = model_entry["bytes"] + mmproj_entry["bytes"]
    manifest: dict[str, Any] = {
        "schema": BUNDLE_SCHEMA,
        "bundle_version": version,
        "created_utc": created,
        "contract": {
            "version": "v1",
            "decision_schema": DECISION_SCHEMA,
            "tool_schema": TOOL_SCHEMA,
            "deadline_ms": DEADLINE_MS,
            "max_decision_bytes": MAX_DECISION_BYTES,
            "temperature": 0,
            "max_tokens": 512,
            "tool_round_window_ms": 2500,
            "tool_call_timeout_ms": 150,
            "max_tool_calls": 3,
        },
        "model": {
            "name": model_name,
            "seed": seed,
            "quantization": str(
                (source_manifest.get("metadata") or {}).get("precision")
                or (source_manifest.get("metadata") or {}).get("quantization_type")
                or "Q5_K_M"
            ),
            "mmproj_quantization": str(provenance.get("mmproj_quantization") or "Q8_0"),
            "source_package": package_name,
            "source_export_provenance_sha256": sha256_file(provenance_path),
            "source_export_sha256": (
                sha256_file(source / "export.sha256")
                if (source / "export.sha256").is_file()
                else None
            ),
            "source_manifest_sha256": sha256_file(source / "manifest.json"),
            "files": [
                {
                    "role": "model",
                    "path": f"models/{Path(model_entry['path']).name}",
                    "bytes": model_entry["bytes"],
                    "sha256": model_entry["sha256"],
                    "source": model_entry["source"],
                },
                {
                    "role": "mmproj",
                    "path": f"models/{Path(mmproj_entry['path']).name}",
                    "bytes": mmproj_entry["bytes"],
                    "sha256": mmproj_entry["sha256"],
                    "source": mmproj_entry["source"],
                },
            ],
            "model_mode": model_mode,
        },
        "llama_server": {
            "build": llama_build,
            "build_command": BUILD_COMMAND,
            "cuda_architectures": "87",
            "launch_args": LAUNCH_ARGS,
            "context": 8192,
            "parallel": 1,
            "ngl": "all",
            "no_webui": True,
            "cache_ram_mib": 0,
            "host_bind": "127.0.0.1",
        },
        "systemd": {
            "unit": "systemd/x1-altair-llama.service",
            "env_example": "systemd/runtime.env.example",
            "drop_in": "systemd/multi-detect-x1-altair.conf",
            "healthcheck": "systemd/x1-altair-healthcheck",
            "install_notes": "systemd/README.md",
        },
        "install": {
            "service_user": "x1altair",
            "model_dir": "/opt/x1-altair/models",
            "bin_dir": "/opt/x1-altair/bin",
            "env_file": "/etc/x1-altair/runtime.env",
            "model_mode": "0644",
            "env_mode": "0640 root:x1altair",
        },
        "memory_budget": {
            "target_budget_bytes": TARGET_BUDGET_BYTES,
            "resident_weights_bytes": resident,
            "kv_cache": kv,
            "estimated_weights_plus_kv_bytes": (
                resident + kv["upper_bound_if_swa_uses_full_context_bytes"]
            ),
            "measured": False,
            "note": (
                "Planning estimate only. Unified memory also holds the OS, camera buffers, "
                "compute/graph buffers and transient prefill; reserve at least 1.0 GiB and "
                "measure peak on the target before field use."
            ),
        },
        "smoke_request": "smoke/request.json",
        "verify_script": "verify_bundle.py",
        "bench_script": "bench_x1_decision_latency.py",
        "rollback": "ROLLBACK.md",
        "files": [],
    }
    _write_rollback(output, manifest)
    manifest["files"] = _file_entries(output)
    (output / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return manifest


def write_archive(bundle_dir: Path, archive: Path) -> dict[str, Any]:
    archive.parent.mkdir(parents=True, exist_ok=True)
    suffix = archive.suffix.lower()
    if suffix == ".zst":
        with tempfile.NamedTemporaryFile(suffix=".tar", delete=False) as handle:
            temporary = Path(handle.name)
        try:
            with tarfile.open(temporary, "w") as tar:
                tar.dereference = True
                tar.add(bundle_dir, arcname=bundle_dir.name)
            command = ["zstd", "--force", "-19", "-T0", "-o", str(archive), str(temporary)]
            subprocess.run(command, check=True)
        finally:
            temporary.unlink(missing_ok=True)
    elif suffix in {".gz", ".tgz"} or archive.name.endswith(".tar.gz"):
        with tarfile.open(archive, "w:gz") as tar:
            tar.dereference = True
            tar.add(bundle_dir, arcname=bundle_dir.name)
    else:
        raise ValueError("archive must end with .tar.gz, .tgz or .tar.zst")
    return {
        "archive": str(archive),
        "bytes": archive.stat().st_size,
        "sha256": sha256_file(archive),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument(
        "--model-mode",
        choices=("copy", "link"),
        default="copy",
        help="Stage GGUF by copy or symlink",
    )
    parser.add_argument("--model-name", default="LFM3-Omni-2B")
    parser.add_argument("--seed", type=int, help="Training seed; defaults to the provenance tag")
    parser.add_argument("--bundle-version", help="Defaults to <package>-orin-r1")
    parser.add_argument("--llama-build", default="b11998")
    parser.add_argument("--created-utc", help="Override the bundle timestamp (tests/repro)")
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument(
        "--archive", type=Path, help="Optional .tar.gz/.tgz/.tar.zst output"
    )
    parser.add_argument(
        "--no-verify-export-sha256",
        action="store_true",
        help="Skip the optional export.sha256 cross-check",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        manifest = build_bundle(
            args.source,
            args.output,
            model_mode=args.model_mode,
            model_name=args.model_name,
            seed=args.seed,
            bundle_version=args.bundle_version,
            llama_build=args.llama_build,
            created_utc=args.created_utc,
            overwrite=args.overwrite,
            verify_export_sha256=not args.no_verify_export_sha256,
        )
        result: dict[str, Any] = {
            "ok": True,
            "bundle_dir": str(args.output),
            "bundle_version": manifest["bundle_version"],
            "files": len(manifest["files"]),
            "resident_weights_bytes": manifest["memory_budget"]["resident_weights_bytes"],
        }
        if args.archive:
            result["archive"] = write_archive(args.output, args.archive)
    except (FileNotFoundError, FileExistsError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
