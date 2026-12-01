"""Opt-in, read-only validation of X1 detector manifests for simulation."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, NoReturn

DetectorFormat = Literal["pt", "onnx"]


class DetectorConfigError(ValueError):
    """An explicitly requested detector could not be validated."""


@dataclass(frozen=True)
class DetectorClass:
    source_name: str
    canonical_label: str


@dataclass(frozen=True)
class DetectorArtifact:
    format: DetectorFormat
    path: Path
    sha256: str


@dataclass(frozen=True)
class DetectorConfig:
    manifest_path: Path
    manifest_sha256: str
    model_id: str
    classes: tuple[DetectorClass, ...]  # Indexed by the detector's output class ID.
    artifact: DetectorArtifact
    provider: str


# A caller-supplied, weight-free probe returns the confirmed provider name.
ProviderProbe = Callable[[DetectorFormat, str], str]


def load_detector_config(
    manifest_path: Path | None = None,
    *,
    artifact_format: DetectorFormat | None = None,
    provider: str | None = None,
    probe_provider: ProviderProbe | None = None,
) -> DetectorConfig | None:
    """Return None when disabled; never substitute default weights or providers.

    The trusted local manifest supplies class metadata at ``classes`` (or
    ``runtime_label_map``). Vega-style manifests share that class table between
    PT and ONNX; when ``artifact_metadata`` is present, each keyed ``pt`` or
    ``onnx`` record is additionally checked against it. This checks declared
    metadata, not embedded metadata or model usability.

    The provider is chosen explicitly by the caller or manifest and must be
    confirmed by a weight-free probe. That is not a record of an inference
    session; a future runtime must confirm its actual provider separately.
    """
    if manifest_path is None:
        return None

    try:
        path = manifest_path.absolute()
        if not path.is_file():
            raise DetectorConfigError("manifest is missing or is not a regular file")
        raw = path.read_bytes()
        doc = _object(
            json.loads(
                raw.decode("utf-8"), object_pairs_hook=_unique_keys, parse_constant=_constant
            ),
            "manifest",
        )
    except (OSError, ValueError, RecursionError) as exc:
        raise DetectorConfigError(f"cannot read detector manifest {manifest_path}: {exc}") from exc

    if type(doc.get("schema_version")) is not int or doc["schema_version"] != 1:
        raise DetectorConfigError("manifest.schema_version must be 1")
    model_id = _text(doc.get("model_id"), "manifest.model_id")
    classes = _manifest_classes(doc)

    # Current Vega manifests use one shared class table; validate any
    # format-specific table when a producer supplies it.
    for section, fmt in (("training", "pt"), ("export", "onnx")):
        record = doc.get(section)
        if isinstance(record, dict) and "classes" in record:
            if _classes(record["classes"], f"manifest.{section}.classes") != classes:
                raise DetectorConfigError(
                    f"{fmt.upper()} class metadata differs from manifest.classes"
                )

    artifacts = _artifacts(path.parent, doc)
    if artifact_format is None:
        if len(artifacts) != 1:
            raise DetectorConfigError(
                "select artifact_format explicitly when PT and ONNX are present"
            )
        artifact_format = next(iter(artifacts))
    if artifact_format not in artifacts:
        raise DetectorConfigError(f"manifest does not declare the {artifact_format!r} artifact")

    if "artifact_metadata" in doc:
        records = _object(doc["artifact_metadata"], "manifest.artifact_metadata")
        if records.keys() != artifacts.keys():
            raise DetectorConfigError(
                "artifact_metadata must contain exactly the declared PT/ONNX formats"
            )
        for fmt, artifact in artifacts.items():
            field = f"artifact_metadata.{fmt}"
            record = _object(records[fmt], field)
            if _digest(record.get("sha256"), f"{field}.sha256") != artifact.sha256:
                raise DetectorConfigError(
                    f"{field}.sha256 does not match the verified artifact SHA-256"
                )
            if _classes(record.get("classes"), f"{field}.classes") != classes:
                raise DetectorConfigError(
                    f"{fmt.upper()} class metadata differs from manifest.classes"
                )

    declared = _text(doc["provider"], "manifest.provider") if "provider" in doc else None
    requested = _text(provider if provider is not None else declared, "provider")
    if declared is not None and requested != declared:
        raise DetectorConfigError(
            f"provider {requested!r} disagrees with manifest.provider {declared!r}"
        )
    if probe_provider is None:
        raise DetectorConfigError(f"no probe supplied to verify provider {requested!r}")
    try:
        confirmed = probe_provider(artifact_format, requested)
    except Exception as exc:
        raise DetectorConfigError(f"provider {requested!r} probe failed: {exc}") from exc
    if confirmed != requested:
        raise DetectorConfigError(f"provider probe returned {confirmed!r}; expected {requested!r}")

    return DetectorConfig(
        path,
        hashlib.sha256(raw).hexdigest(),
        model_id,
        classes,
        artifacts[artifact_format],
        requested,
    )


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise DetectorConfigError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def _constant(value: str) -> NoReturn:
    raise DetectorConfigError(f"invalid JSON constant {value!r}")


def _object(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise DetectorConfigError(f"{field} must be an object")
    return value


def _text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value or value.strip() != value or "\0" in value:
        raise DetectorConfigError(f"{field} must be a nonempty string without padding or NULs")
    return value


def _digest(value: Any, field: str) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-fA-F]{64}", value) is None:
        raise DetectorConfigError(f"{field} must be a 64-digit SHA-256")
    return value.lower()


def _manifest_classes(doc: dict[str, Any]) -> tuple[DetectorClass, ...]:
    if "classes" not in doc and "runtime_label_map" not in doc:
        raise DetectorConfigError("manifest.classes or manifest.runtime_label_map is required")
    field = "classes" if "classes" in doc else "runtime_label_map"
    classes = _classes(doc.get(field), f"manifest.{field}")
    if field == "classes" and "runtime_label_map" in doc:
        if _classes(doc["runtime_label_map"], "manifest.runtime_label_map") != classes:
            raise DetectorConfigError("manifest.runtime_label_map disagrees with manifest.classes")
    return classes


def _classes(value: Any, field: str) -> tuple[DetectorClass, ...]:
    if not isinstance(value, list) or not value:
        raise DetectorConfigError(f"{field} must be a nonempty ordered class list")
    result = []
    for index, entry in enumerate(value):
        item = f"{field}[{index}]"
        if isinstance(entry, str):
            source = canonical = _text(entry, item)
        else:
            record = _object(entry, item)
            if type(record.get("id")) is not int or record["id"] != index:
                raise DetectorConfigError(f"{item}.id must equal its class index {index}")
            source = _text(record.get("source_name"), f"{item}.source_name")
            canonical = _text(record.get("canonical_label", source), f"{item}.canonical_label")
        result.append(DetectorClass(source, canonical))
    if len({entry.source_name for entry in result}) != len(result):
        raise DetectorConfigError(f"{field} contains duplicate source class names")
    return tuple(result)


def _artifacts(parent: Path, doc: dict[str, Any]) -> dict[DetectorFormat, DetectorArtifact]:
    artifacts: dict[DetectorFormat, DetectorArtifact] = {}
    if doc.get("training") is not None:  # Producers write an explicit null when there is no training record.
        train = _object(doc["training"], "manifest.training")
        if "best_checkpoint" in train or "best_checkpoint_sha256" in train:
            artifacts["pt"] = _artifact(
                parent, "pt", train.get("best_checkpoint"), train.get("best_checkpoint_sha256")
            )
    if doc.get("export") is not None:
        export = _object(doc["export"], "manifest.export")
        if export.get("artifact_format", "onnx") != "onnx":
            raise DetectorConfigError("export.artifact_format must be onnx")
        artifacts["onnx"] = _artifact(
            parent, "onnx", export.get("artifact_path"), export.get("artifact_sha256")
        )
    # Preserve the rollout's older single-artifact field names, without search fallback.
    legacy_paths = [key for key in ("artifact", "model_path", "artifact_filename") if key in doc]
    if legacy_paths or "artifact_sha256" in doc:
        if len(legacy_paths) != 1:
            raise DetectorConfigError("manifest must declare one unambiguous single-artifact path")
        key = legacy_paths[0]
        raw_path = _text(doc[key], key)
        fmt: DetectorFormat = "pt" if Path(raw_path).suffix.lower() == ".pt" else "onnx"
        if fmt in artifacts:
            raise DetectorConfigError(f"manifest declares multiple {fmt} artifacts")
        artifact_path = _legacy_artifact_path(parent, key, raw_path)
        artifacts[fmt] = _artifact(parent, fmt, artifact_path, doc.get("artifact_sha256"))
    if not artifacts:
        raise DetectorConfigError("manifest declares no PT or ONNX artifact")
    return artifacts


def _legacy_artifact_path(parent: Path, key: str, value: str) -> Path:
    path = Path(value)
    if key != "artifact_filename" or path.is_absolute():
        return path if path.is_absolute() else parent / path
    # Mirror the rollout's deterministic artifact_filename lookup locations.
    root = Path(__file__).resolve().parents[3]
    candidates = (
        parent / path,
        root / "artifacts" / "models" / parent.stem / path,
        root / "artifacts" / "models" / "coco-yolo26n-traditional" / path,
    )
    return next((candidate for candidate in candidates if candidate.is_file()), candidates[-1])


def _artifact(parent: Path, fmt: DetectorFormat, value: Any, sha256: Any) -> DetectorArtifact:
    value = _text(str(value) if isinstance(value, Path) else value, f"{fmt} artifact path")
    path = Path(value)
    if not path.is_absolute():
        path = parent / path
    expected = _digest(sha256, f"{fmt} artifact sha256")
    if path.suffix.lower() != f".{fmt}":
        raise DetectorConfigError(f"{fmt.upper()} artifact must have .{fmt} extension: {path}")
    try:
        path = path.resolve(strict=True)
        if not path.is_file():
            raise DetectorConfigError(f"{fmt.upper()} artifact is not a regular file: {path}")
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            if not (chunk := stream.read(1024 * 1024)):
                raise DetectorConfigError(f"{fmt.upper()} artifact is empty: {path}")
            digest.update(chunk)
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
    except DetectorConfigError:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        raise DetectorConfigError(f"cannot read {fmt.upper()} artifact {path}: {exc}") from exc
    if digest.hexdigest() != expected:
        raise DetectorConfigError(f"{fmt.upper()} artifact SHA-256 mismatch: {path}")
    return DetectorArtifact(fmt, path, expected)
