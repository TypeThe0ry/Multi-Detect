import json
from pathlib import Path

import pytest

from scripts import x1_detector_ab as ab

ROOT = Path(__file__).resolve().parents[1]
ARGS = dict(seed=7, scenario="s", route="r", environment="e", policy="p", inference="i", code_version="c")


def _manifest(tmp_path, name, payload: bytes):
    weights = tmp_path / f"{name}.onnx"
    weights.write_bytes(payload)
    sha = ab._sha256(weights)
    doc = {"schema_version": 1, "model_id": name, "classes": ["person"],
           "export": {"artifact_format": "onnx", "artifact_path": weights.name, "artifact_sha256": sha},
           "provider": "CPUExecutionProvider"}
    path = tmp_path / f"{name}.json"
    path.write_text(json.dumps(doc))
    return path


def test_protocol_pins_distinct_weights_and_identity(tmp_path):
    args = type("A", (), dict(a_manifest=_manifest(tmp_path, "a", b"A" * 8), b_manifest=_manifest(tmp_path, "b", b"B" * 8),
                              provider="CPUExecutionProvider", **ARGS))()
    protocol = ab.build_protocol(args)
    assert protocol["identity"]["seed"] == 7
    assert protocol["a"]["weights_sha256"] != protocol["b"]["weights_sha256"]
    assert set(protocol["tolerances"]) == set(ab.DEFAULT_TOLERANCES)


def test_identical_weights_are_rejected(tmp_path):
    manifest = _manifest(tmp_path, "a", b"A" * 8)
    args = type("A", (), dict(a_manifest=manifest, b_manifest=manifest, provider="CPUExecutionProvider", **ARGS))()
    with pytest.raises(SystemExit, match="same weights"):
        ab.build_protocol(args)


def test_missing_trace_is_an_error(tmp_path):
    (tmp_path / "A").mkdir()
    with pytest.raises(SystemExit, match="no mavlink trace"):
        ab._trace(tmp_path / "A")


def test_launch_command_is_fresh_and_opt_in(tmp_path):
    args = type("A", (), dict(profile="rw_farm_iowa_w6km__clear_noon", provider="CPUExecutionProvider", slot=6,
                              scenario_path="scn.json"))()
    command = ab.launch_command(args, "A", tmp_path / "m.json", tmp_path / "out")
    assert "--detector-manifest" in command and "--gimbal-eval-fw" in command and command.endswith("out")
