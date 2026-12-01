from __future__ import annotations

import hashlib
import json
from copy import deepcopy

import pytest

from multidetect.sim_teacher.x1_detector_config import (
    DetectorClass,
    DetectorConfigError,
    load_detector_config,
)


@pytest.fixture
def vega_manifest(tmp_path):
    classes = [
        {"id": 0, "source_name": "vehicle", "canonical_label": "vehicle"},
        {"id": 1, "source_name": "survey_pylon", "canonical_label": "marker"},
    ]
    data = {"schema_version": 1, "model_id": "vega-fixture", "classes": classes}
    metadata = {}
    for fmt in ("pt", "onnx"):
        artifact = tmp_path / f"best.{fmt}"
        # Intentionally not loadable weights: this module only reads bytes for hashing.
        artifact.write_bytes(f"synthetic {fmt}".encode())
        metadata[fmt] = {"sha256": _sha(artifact.read_bytes()), "classes": deepcopy(classes)}
    data["artifact_metadata"] = metadata
    data["training"] = {
        "best_checkpoint": "best.pt",
        "best_checkpoint_sha256": metadata["pt"]["sha256"],
    }
    data["export"] = {
        "artifact_format": "onnx",
        "artifact_path": str(tmp_path / "best.onnx"),
        "artifact_sha256": metadata["onnx"]["sha256"],
    }
    return tmp_path / "detector.json", data


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _provider(_format, name):
    return name


def _unexpected_probe(*_args):
    pytest.fail("provider probe must not be called")


def _load(path, data, *, fmt="onnx", probe=_provider, provider="CPUExecutionProvider"):
    path.write_text(json.dumps(data), encoding="utf-8")
    return load_detector_config(path, artifact_format=fmt, provider=provider, probe_provider=probe)


def test_disabled_does_not_read_manifest_or_probe(monkeypatch):
    monkeypatch.setattr("pathlib.Path.read_bytes", _unexpected_probe)
    assert load_detector_config() is None
    assert load_detector_config(probe_provider=_unexpected_probe) is None


@pytest.mark.parametrize("fmt,provider", [("pt", "cpu"), ("onnx", "CPUExecutionProvider")])
def test_vega_layout_records_exact_artifact_and_provider(vega_manifest, fmt, provider):
    path, data = vega_manifest
    calls = []

    def probe(probe_format, name):
        calls.append((probe_format, name))
        return name

    config = _load(path, data, fmt=fmt, probe=probe, provider=provider)
    assert calls == [(fmt, provider)]
    assert config.artifact.path == path.parent / f"best.{fmt}"
    assert config.artifact.format == fmt
    assert config.artifact.sha256 == _sha(config.artifact.path.read_bytes())
    assert config.provider == provider
    assert config.model_id == "vega-fixture"
    assert config.classes == (
        DetectorClass("vehicle", "vehicle"),
        DetectorClass("survey_pylon", "marker"),
    )
    assert config.manifest_path == path
    assert config.manifest_sha256 == _sha(path.read_bytes())


@pytest.mark.parametrize("path_field", ["artifact_filename", "artifact", "model_path"])
def test_rollout_single_artifact_layout(tmp_path, path_field):
    file = tmp_path / "model.onnx"
    file.write_bytes(b"fixture")
    sha = _sha(b"fixture")
    data = {
        "schema_version": 1,
        "model_id": "single",
        path_field: file.name,
        "artifact_sha256": sha,
        "runtime_label_map": ["vehicle"],
        "artifact_metadata": {"onnx": {"sha256": sha, "classes": ["vehicle"]}},
        "provider": "CPUExecutionProvider",
    }
    config = _load(tmp_path / "manifest.json", data, fmt=None, provider=None)
    assert config.artifact.path == file
    assert config.provider == data["provider"]


def test_missing_manifest(tmp_path):
    path = tmp_path / "missing.json"
    with pytest.raises(DetectorConfigError, match=r"missing\.json.*manifest is missing"):
        load_detector_config(path)


@pytest.mark.parametrize("raw", [b"{", b"[]", b"\xff", b'{"k": 1, "k": 2}', b'{"k": NaN}'])
def test_corrupt_manifest(tmp_path, raw):
    path = tmp_path / "manifest.json"
    path.write_bytes(raw)
    with pytest.raises(DetectorConfigError, match="cannot read detector manifest"):
        load_detector_config(path, probe_provider=_unexpected_probe)


@pytest.mark.parametrize("field", ["classes", "runtime_label_map"])
def test_missing_class_evidence_does_not_fall_back(vega_manifest, field):
    path, data = vega_manifest
    if field == "classes":
        data.pop("runtime_label_map", None)
    else:
        data.pop("classes", None)
    data.pop(field, None)
    with pytest.raises(DetectorConfigError, match=rf"manifest\.{field}"):
        _load(path, data, probe=_unexpected_probe)


def test_shared_class_table_supports_vega_manifest_layout(vega_manifest):
    path, data = vega_manifest
    del data["artifact_metadata"]
    config = _load(path, data, fmt="onnx")
    assert len(config.classes) == 2
    assert config.artifact.format == "onnx"


def test_two_formats_require_explicit_choice(vega_manifest):
    path, data = vega_manifest
    with pytest.raises(DetectorConfigError, match="select artifact_format explicitly"):
        _load(path, data, fmt=None, probe=_unexpected_probe)


@pytest.mark.parametrize("fmt", ["pt", "onnx"])
@pytest.mark.parametrize("problem", ["missing", "corrupt", "empty"])
def test_rejects_invalid_artifact_even_if_not_selected(vega_manifest, fmt, problem):
    path, data = vega_manifest
    artifact = path.parent / f"best.{fmt}"
    if problem == "missing":
        artifact.unlink()
        message = f"cannot read {fmt.upper()} artifact"
    elif problem == "empty":
        artifact.write_bytes(b"")
        message = f"{fmt.upper()} artifact is empty"
    else:
        artifact.write_bytes(b"corrupt bytes")
        message = f"{fmt.upper()} artifact SHA-256 mismatch"
    with pytest.raises(DetectorConfigError, match=message):
        _load(path, data, fmt="onnx" if fmt == "pt" else "pt", probe=_unexpected_probe)


@pytest.mark.parametrize("fmt", ["pt", "onnx"])
@pytest.mark.parametrize("change", ["names", "ids", "count", "sha256"])
def test_pt_onnx_metadata_mismatch(vega_manifest, fmt, change):
    path, data = vega_manifest
    record = data["artifact_metadata"][fmt]
    if change == "names":
        record["classes"][0]["canonical_label"] = "different"
    elif change == "ids":
        record["classes"][1]["id"] = 0
    elif change == "count":
        record["classes"].pop()
    else:
        record["sha256"] = "0" * 64
    message = {
        "names": f"{fmt.upper()} class metadata differs",
        "ids": "id must equal its class index",
        "count": f"{fmt.upper()} class metadata differs",
        "sha256": rf"artifact_metadata\.{fmt}\.sha256 does not match",
    }[change]
    with pytest.raises(DetectorConfigError, match=message):
        _load(path, data, probe=_unexpected_probe)


@pytest.mark.parametrize(("section", "fmt"), [("training", "pt"), ("export", "onnx")])
def test_format_specific_class_metadata_mismatch(vega_manifest, section, fmt):
    path, data = vega_manifest
    data[section]["classes"] = [{"id": 0, "source_name": "different"}]
    with pytest.raises(DetectorConfigError, match=rf"{fmt.upper()} class metadata differs"):
        _load(path, data, probe=_unexpected_probe)


def test_provider_probe_failure_preserves_cause(vega_manifest):
    def unavailable(_fmt, _name):
        raise RuntimeError("device unavailable")

    path, data = vega_manifest
    with pytest.raises(
        DetectorConfigError, match="CUDAExecutionProvider.*device unavailable"
    ) as err:
        _load(path, data, provider="CUDAExecutionProvider", probe=unavailable)
    assert isinstance(err.value.__cause__, RuntimeError)


def test_provider_fallback_is_rejected(vega_manifest):
    path, data = vega_manifest
    with pytest.raises(
        DetectorConfigError, match="returned 'CPUExecutionProvider'; expected 'CUDA"
    ):
        _load(path, data, provider="CUDAExecutionProvider", probe=lambda *_: "CPUExecutionProvider")


def test_enabled_requires_explicit_provider_and_probe(vega_manifest):
    path, data = vega_manifest
    with pytest.raises(DetectorConfigError, match="provider must be a nonempty string"):
        _load(path, data, provider=None, probe=_unexpected_probe)
    with pytest.raises(DetectorConfigError, match="no probe supplied"):
        _load(path, data, probe=None)


def test_provider_conflict_is_rejected_before_probe(vega_manifest):
    path, data = vega_manifest
    data["provider"] = "CUDAExecutionProvider"
    with pytest.raises(DetectorConfigError, match="disagrees with manifest.provider"):
        _load(path, data, probe=_unexpected_probe)


def test_null_training_section_is_treated_as_absent(tmp_path):
    import json

    weights = tmp_path / "w.onnx"
    weights.write_bytes(b"onnx-bytes")
    import hashlib

    doc = {"schema_version": 1, "model_id": "m", "classes": ["person"], "training": None, "archive": None,
           "export": {"artifact_format": "onnx", "artifact_path": "w.onnx",
                      "artifact_sha256": hashlib.sha256(b"onnx-bytes").hexdigest()},
           "provider": "CPUExecutionProvider"}
    path = tmp_path / "m.json"
    path.write_text(json.dumps(doc))
    from multidetect.sim_teacher.x1_detector_config import load_detector_config

    config = load_detector_config(path, artifact_format="onnx", probe_provider=lambda _f, name: name)
    assert config.artifact.format == "onnx"
