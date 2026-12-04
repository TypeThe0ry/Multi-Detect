# ruff: noqa: F811 -- pytest resolves these fixture imports by name.
"""Deferred retask forecast vs the real boundary candidate (CPU vectors)."""
from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_x1_retask_visible import boundary  # noqa: F401
from test_x1_visible_calibration import c1, inputs  # noqa: F401

from multidetect.sim_teacher.x1_visible_retask import (
    candidate_within_forecast,
    forecast_retask,
    preview_retask,
)


def prepare(boundary):
    live, frame, request, reading, context = boundary
    reading = replace(reading, first_seen_ms=reading.captured_ms)
    candidate = preview_retask(live, frame, request, reading, **context)
    assert candidate is not None
    t0 = replace(frame, active_motion_index=len(live.corridor.legs), retask_boundary=False)
    preview = SimpleNamespace(installed_suffix_sha256="c" * 64, clock=SimpleNamespace(h=candidate.h))
    ctx = {k: context[k] for k in ("task", "route_slot", "executor_supported", "lifecycle")}
    return live, t0, request, reading, preview, ctx, candidate


def test_forecast_bounds_the_real_candidate(boundary):
    live, t0, request, reading, preview, ctx, candidate = prepare(boundary)
    forecast = forecast_retask(live, t0, request, reading, preview, **ctx)
    assert forecast is not None
    assert forecast.boundary == candidate.boundary and forecast.steps == () and forecast.sweep is None
    assert forecast.path.j[1] >= candidate.path.j[1] and forecast.path.j[3] >= candidate.path.j[3]
    # The fixture's pack is near the candidate's need; a fuller pack makes the looser forecast reachable too.
    assert replace(forecast, b=(90.0, 95.0)).resources_reachable()
    assert forecast.wire()["retask_menu"] == candidate.wire()["retask_menu"]
    assert candidate_within_forecast(candidate, forecast)


@pytest.mark.parametrize("change", [
    dict(path_j=(0.0, 1.0, 0, 304, 15)),   # forecast cheaper than the candidate in energy
    dict(path_j=(0.0, 99999.0, 0, 3, 15)),  # forecast shorter than the candidate in time
    dict(reading=True),                     # a different target
])
def test_candidate_above_forecast_or_other_finding_is_refused(boundary, change):
    live, t0, request, reading, preview, ctx, candidate = prepare(boundary)
    forecast = forecast_retask(live, t0, request, reading, preview, **ctx)
    if "path_j" in change:
        forecast = replace(forecast, path=replace(forecast.path, j=change["path_j"]))
    else:
        forecast = replace(forecast, reading=replace(forecast.reading, error_bound_m=forecast.reading.error_bound_m + 1))
    assert not candidate_within_forecast(candidate, forecast)


def test_forecast_needs_an_fw_leg_and_a_deferred_reading(boundary):
    live, t0, request, reading, preview, ctx, _ = prepare(boundary)
    legs = len(live.corridor.legs)
    # Any FW leg up to the last may open the ticket; the offer is always for the boundary after the last leg.
    early = forecast_retask(live, replace(t0, active_motion_index=legs - 1), request, reading, preview, **ctx)
    assert early is not None and early.boundary == legs + 1
    for index in (0, legs + 1):
        assert forecast_retask(live, replace(t0, active_motion_index=index), request, reading, preview, **ctx) is None
    assert forecast_retask(live, replace(t0, retask_boundary=True), request, reading, preview, **ctx) is None
    assert forecast_retask(live, t0, request, replace(reading, first_seen_ms=None), preview, **ctx) is None
    assert forecast_retask(live, t0, request, reading, None, **ctx) is None
