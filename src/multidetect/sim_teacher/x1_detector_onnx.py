"""Adapt the rollout ONNX detectors to the X1 per-frame detector interface."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Literal

from multidetect.autonomy.x1_perception_tools import (
    DetectorFrame,
    DetectorPrediction,
    DetectorProvider,
)
from multidetect.model_manifest import sha256_file
from multidetect.vision import (
    OnnxNx6Config,
    OnnxNx6Detector,
    OnnxOutputContractError,
    OnnxRawYoloConfig,
    OnnxRawYoloDetector,
)

from .x1_detector_config import DetectorConfig, DetectorConfigError, DetectorFormat

_CPU = "CPUExecutionProvider"
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def onnx_provider_sha256(config: DetectorConfig) -> str | None:
    """Fingerprint the installed ORT native binaries and selected provider name."""
    from onnxruntime.capi import onnxruntime_pybind11_state

    extension = Path(onnxruntime_pybind11_state.__file__)
    try:
        files = {extension, *(p for p in extension.parent.iterdir()
                              if p.name.startswith(("libonnxruntime", "onnxruntime_providers")) and p.is_file())}
        entries = [(p.name, sha256_file(p)) for p in sorted(files)]
    except OSError:
        return None
    return hashlib.sha256(json.dumps([config.provider, entries], separators=(",", ":")).encode()).hexdigest()


def probe_onnx_provider(format: DetectorFormat, requested: str) -> str:
    """Check ORT provider availability without loading artifacts or creating a session."""
    _require_provider(format, requested)
    return requested


def _require_provider(format: DetectorFormat, requested: str) -> Any:
    if format != "onnx":
        raise DetectorConfigError("the X1 ONNX provider requires an ONNX artifact")
    try:
        import onnxruntime as ort
    except ImportError as exc:
        raise DetectorConfigError("the X1 ONNX provider requires ONNX Runtime") from exc

    available = ort.get_available_providers()
    if requested not in available:
        raise DetectorConfigError(
            f"ONNX Runtime provider {requested!r} is unavailable (available: {available!r})"
        )
    return ort


def _output_format(config: DetectorConfig) -> Literal["raw", "nx6"]:
    # PR1 retains the manifest digest, but not the output layout. Read the same manifest.
    try:
        raw = config.manifest_path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != config.manifest_sha256:
            raise DetectorConfigError("detector manifest changed after validation")
        manifest = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise DetectorConfigError(f"cannot read detector manifest {config.manifest_path}") from exc

    # Match rollout_policy_v2_sim.py, including its default for older manifests.
    output_format = manifest.get("export", {}).get("format", "raw")
    if output_format not in ("raw", "nx6"):
        raise DetectorConfigError(f"export.format must be raw or nx6, got {output_format!r}")
    return output_format


def _open_session(ort: Any, config: DetectorConfig) -> Any:
    provider = config.provider
    try:
        options = ort.SessionOptions()
        if provider != _CPU:
            options.add_session_config_entry("session.disable_cpu_ep_fallback", "1")
        # Bind the actual loaded model to the verified manifest, even if the file changed.
        model = config.artifact.path.read_bytes()
        if hashlib.sha256(model).hexdigest() != config.artifact.sha256:
            raise DetectorConfigError("ONNX weights changed after manifest validation")
        session = ort.InferenceSession(
            model,
            sess_options=options,
            providers=[provider],
            enable_fallback=False,
        )
        # Older bindings may ignore the constructor flag. Disable retries before any run.
        session.disable_fallback()
        active = tuple(session.get_providers())
    except Exception as exc:
        raise DetectorConfigError(f"cannot initialize ONNX provider {provider!r}: {exc}") from exc

    # ORT may register an implicit CPU EP even with CPU graph assignment disabled.
    expected = {(provider,)}
    if provider != _CPU:
        expected.add((provider, _CPU))
    if active not in expected:
        raise DetectorConfigError(f"ONNX session requested {provider!r} but activated {active!r}")
    return session


def build_onnx_provider(config: DetectorConfig) -> DetectorProvider:
    """Load the configured detector without warmup and return its PR2 callable."""
    ort = _require_provider(config.artifact.format, config.provider)
    output_format = _output_format(config)
    try:
        import cv2
        import numpy as np
    except ImportError as exc:
        raise DetectorConfigError("the X1 ONNX provider requires OpenCV and NumPy") from exc

    class_names = tuple(item.source_name for item in config.classes)
    common = dict(
        model_path=config.artifact.path,
        class_names=class_names,
        providers=(config.provider,),
        model_version=config.model_id,
    )
    session = _open_session(ort, config)
    if output_format == "nx6":
        detector = OnnxNx6Detector(OnnxNx6Config(**common), session=session)
    else:
        detector = OnnxRawYoloDetector(OnnxRawYoloConfig(**common), session=session)

    def predict(frame: DetectorFrame) -> tuple[DetectorPrediction, ...]:
        if not frame.image_bytes.startswith(_PNG_SIGNATURE):
            raise ValueError("X1 detector frame must contain PNG bytes")
        # imdecode returns BGR, which the detector wrappers convert to RGB for ONNX.
        encoded = np.frombuffer(frame.image_bytes, dtype=np.uint8)
        image = cv2.imdecode(encoded, cv2.IMREAD_COLOR)
        if image is None:
            raise ValueError("could not decode X1 detector PNG frame")

        height, width = image.shape[:2]
        predictions = []
        # infer_nx6 keeps the numeric class ID and maps boxes to source pixels.
        for x1, y1, x2, y2, confidence, class_value in detector.infer_nx6(image):
            if not class_value.is_integer() or not 0 <= class_value < len(class_names):
                raise OnnxOutputContractError(f"invalid X1 detector class ID {class_value!r}")
            if not 0.0 <= confidence <= 1.0:
                raise OnnxOutputContractError(f"invalid X1 detector confidence {confidence!r}")
            predictions.append(
                DetectorPrediction(
                    class_id=int(class_value),
                    confidence=confidence,
                    bbox_xyxy_norm=(x1 / width, y1 / height, x2 / width, y2 / height),
                )
            )
        return tuple(predictions)

    return predict
