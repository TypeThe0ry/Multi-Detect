from __future__ import annotations

import hashlib
import importlib.util
import json
import tarfile
from pathlib import Path

import pytest

from scripts import build_orin_altair_bundle as builder

ROOT = Path(__file__).resolve().parents[1]
VERIFY_PATH = ROOT / "deploy/jetson/x1-altair/verify_bundle.py"
_SPEC = importlib.util.spec_from_file_location("x1_verify_bundle", VERIFY_PATH)
assert _SPEC is not None and _SPEC.loader is not None
verify = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(verify)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_source(tmp_path: Path) -> Path:
    source = tmp_path / "deliver"
    source.mkdir()
    model = source / "lfm3-omni-2b-Q5_K_M.gguf"
    mmproj = source / "mmproj-lfm3-omni-2b-Q8_0.gguf"
    model.write_bytes(b"fake model weights\n")
    mmproj.write_bytes(b"fake mmproj weights\n")
    provenance = source / "export-provenance.json"
    provenance.write_text(
        json.dumps({"tag": "57", "quantization": "Q5_K_M", "mmproj_quantization": "Q8_0"}),
        encoding="utf-8",
    )
    manifest = {
        "schema": "altair.deployment-manifest.v1",
        "package_name": "lfm3-v2x1fl11-s57",
        "created_utc": "2026-11-28T21:54:41Z",
        "root": ".",
        "files": [
            {
                "path": "export-provenance.json",
                "bytes": provenance.stat().st_size,
                "sha256": _sha(provenance.read_bytes()),
            },
            {
                "path": model.name,
                "bytes": model.stat().st_size,
                "sha256": _sha(model.read_bytes()),
            },
            {
                "path": mmproj.name,
                "bytes": mmproj.stat().st_size,
                "sha256": _sha(mmproj.read_bytes()),
            },
        ],
        "metadata": {"precision": "Q5_K_M", "base_profile_id": "lfm3-omni-2b"},
    }
    manifest_path = source / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    (source / "manifest.json.sha256").write_text(
        f"{_sha(manifest_path.read_bytes())}  manifest.json\n", encoding="utf-8"
    )
    hashes = [
        (provenance, "export-provenance.json"),
        (model, model.name),
        (manifest_path, "manifest.json"),
        (source / "manifest.json.sha256", "manifest.json.sha256"),
        (mmproj, mmproj.name),
    ]
    (source / "export.sha256").write_text(
        "".join(f"{_sha(path.read_bytes())}  ./{name}\n" for path, name in hashes),
        encoding="utf-8",
    )
    return source


def _manifest(bundle: Path) -> dict:
    return json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))


def test_build_bundle_copies_models_and_writes_manifest(tmp_path: Path) -> None:
    source = _make_source(tmp_path)

    manifest = builder.build_bundle(
        source,
        tmp_path / "bundle",
        created_utc="2026-11-29T00:00:00Z",
    )

    bundle = tmp_path / "bundle"
    assert manifest["schema"] == builder.BUNDLE_SCHEMA
    assert manifest["bundle_version"] == "lfm3-v2x1fl11-s57-orin-r1"
    assert manifest["model"]["name"] == "LFM3-Omni-2B"
    assert manifest["model"]["seed"] == 57
    assert manifest["contract"]["decision_schema"] == "x1.contingency.decision.v1"
    assert manifest["llama_server"]["launch_args"][:2] == ["--model", "{model}"]
    assert manifest["llama_server"]["cache_ram_mib"] == 0
    assert manifest["memory_budget"]["kv_cache"]["estimate"] is True
    paths = {entry["path"] for entry in manifest["files"]}
    assert "models/lfm3-omni-2b-Q5_K_M.gguf" in paths
    assert "models/mmproj-lfm3-omni-2b-Q8_0.gguf" in paths
    assert "source/manifest.json" in paths
    assert "systemd/x1-altair-llama.service" in paths
    assert "verify_bundle.py" in paths
    assert "bench_x1_decision_latency.py" in paths
    assert (bundle / "models/lfm3-omni-2b-Q5_K_M.gguf").read_bytes() == (
        b"fake model weights\n"
    )
    assert (bundle / "smoke/request.json").is_file()
    assert (bundle / "ROLLBACK.md").is_file()


def test_offline_verify_passes_then_detects_tampering(tmp_path: Path) -> None:
    source = _make_source(tmp_path)
    bundle = tmp_path / "bundle"
    builder.build_bundle(source, bundle, created_utc="2026-11-29T00:00:00Z")

    result = verify.verify_offline(bundle)
    assert result["ok"] is True
    assert not result["errors"]

    (bundle / "models/lfm3-omni-2b-Q5_K_M.gguf").write_bytes(b"tampered\n")
    result = verify.verify_offline(bundle)
    assert result["ok"] is False
    assert any("sha256 mismatch" in error for error in result["errors"])


def test_link_mode_uses_symlinks_and_archive_contains_content(tmp_path: Path) -> None:
    source = _make_source(tmp_path)
    bundle = tmp_path / "bundle"
    builder.build_bundle(
        source, bundle, model_mode="link", created_utc="2026-11-29T00:00:00Z"
    )

    model_link = bundle / "models/lfm3-omni-2b-Q5_K_M.gguf"
    assert model_link.is_symlink()
    result = verify.verify_offline(bundle)
    assert result["ok"] is True

    archive = tmp_path / "bundle.tar.gz"
    info = builder.write_archive(bundle, archive)
    assert info["bytes"] > 0
    with tarfile.open(archive, "r:gz") as tar:
        names = set(tar.getnames())
        member = tar.extractfile("bundle/models/lfm3-omni-2b-Q5_K_M.gguf")
        assert member is not None
        assert member.read() == b"fake model weights\n"
    assert "bundle/manifest.json" in names
    assert "bundle/verify_bundle.py" in names


def test_source_hash_failure_refuses_to_build(tmp_path: Path) -> None:
    source = _make_source(tmp_path)
    (source / "lfm3-omni-2b-Q5_K_M.gguf").write_bytes(b"changed after manifest\n")

    with pytest.raises(ValueError, match="source sha256 mismatch"):
        builder.build_bundle(source, tmp_path / "bundle")


def test_existing_non_empty_output_requires_overwrite(tmp_path: Path) -> None:
    source = _make_source(tmp_path)
    output = tmp_path / "bundle"
    output.mkdir()
    (output / "keep.txt").write_text("x", encoding="utf-8")

    with pytest.raises(FileExistsError, match="not empty"):
        builder.build_bundle(source, output)


def test_validate_decision_payload_accepts_action_and_tool() -> None:
    decision = {
        "schema": "x1.contingency.decision.v1",
        "request_id": "case:1",
        "event_id": 1,
        "mission_id": "x1-test",
        "revision": 1,
        "action": "continue",
        "params": {},
    }
    tool = {
        "schema": "x1.contingency.tool.v1",
        "tool": "gimbal_state",
        "args": {},
        "request_id": "case:1",
        "call_index": 0,
    }

    action_result = verify.validate_decision_payload(
        {"choices": [{"message": {"content": json.dumps(decision)}}]}
    )
    tool_result = verify.validate_decision_payload(
        {"choices": [{"message": {"content": json.dumps(tool)}}]}
    )

    assert action_result["ok"] is True
    assert action_result["kind"] == "action"
    assert tool_result["ok"] is True
    assert tool_result["kind"] == "tool"


def test_validate_decision_payload_rejects_unknown_schema() -> None:
    result = verify.validate_decision_payload(
        {"choices": [{"message": {"content": json.dumps({"schema": "nope"})}}]}
    )

    assert result["ok"] is False
    assert result["kind"] == "unknown"
