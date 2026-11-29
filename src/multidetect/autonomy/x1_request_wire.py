"""Shared X1 model request rendering for live turns and training rows."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from .serialization import AutonomyContractError


@dataclass(frozen=True)
class RenderedX1Request:
    request: Mapping[str, Any]
    user_content: str


def negotiate_x1_wire_version(request: Mapping[str, Any]) -> Literal[1, 2]:
    """Validate the envelope's version marker and recovery presence only."""
    if "wire_v" not in request:
        if "recovery" in request:
            raise AutonomyContractError("recovery requires wire_v=2")
        return 1
    version = request["wire_v"]
    if type(version) is not int or version != 2:
        raise AutonomyContractError(f"unsupported X1 wire_v: {version!r}")
    if "recovery" not in request:
        raise AutonomyContractError("wire_v=2 requires recovery")
    return 2


def render_x1_request(
    *,
    task: str,
    base_request: Mapping[str, Any],
    wire: object | None = None,
    perception: Mapping[str, Any] | None = None,
    style: Literal["live", "canonical"] = "live",
) -> RenderedX1Request:
    """Render the legacy message or dispatch to the reserved extended encoder."""
    version = negotiate_x1_wire_version(base_request)
    request = dict(base_request)
    if perception is not None:
        if "perception" in request:
            raise AutonomyContractError("perception was supplied twice")
        request["perception"] = dict(perception)
    if wire is None and version == 2 and "retask_menu" in request:
        # PR2d only: other v2 layouts remain reserved. The menu is from the
        # scoped runner's frozen ticket, never from the model or a tool reply.
        from .x1_retask_menu import valid_extension

        if not valid_extension(request):
            raise AutonomyContractError("invalid X1 scoped retask menu")
        version = 1  # Same JSON encoders; the v2 marker remains in the request.
    if wire is not None or version == 2:
        # Freeze the live and training layouts together before encoding any v2 fields.
        raise NotImplementedError("X1 wire_v=2 encoding awaits the live and training layout freeze")
    if style == "canonical":
        # The historical training-row encoding (sorted keys, compact). It differs from the
        # live encoding below; both are preserved byte-for-byte until the layouts are frozen.
        from .serialization import canonical_json

        return RenderedX1Request(request, canonical_json({"task": task, "request": request}))
    if style != "live":
        raise ValueError("style must be live or canonical")
    # Match llama_decisions' historical JSON defaults, including insertion order.
    return RenderedX1Request(request, json.dumps({"task": task, "request": request}))
