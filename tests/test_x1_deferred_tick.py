# ruff: noqa: F811 -- pytest resolves these fixture imports by name.
"""Deferred retask ticket through DecisionTick: forecast at the final leg's start, candidate at the boundary."""
import json
from dataclasses import replace

import pytest
from test_x1_retask_visible import boundary  # noqa: F401
from test_x1_visible_calibration import c1, inputs  # noqa: F401
from test_x1_visible_recovery import ACTIONS, clock

from multidetect.autonomy import x1_sitl_policy as policy
from multidetect.autonomy.x1_perception_tools import PerceptionSources, ToolRunner
from multidetect.autonomy.x1_retask_menu import AUTHORIZED_TASK, recipe
from multidetect.sim_teacher.x1_scenario_decision import DecisionTick
from multidetect.sim_teacher.x1_scenario_observation import injected_target_reading, project_target_found
from multidetect.sim_teacher.x1_visible_retask import forecast_retask, preview_retask


T0_SUFFIX = "d" * 64


def build(boundary, monkeypatch, *, tamper=False):
    live, frame, _, reading, context = boundary
    monkeypatch.setattr(policy, "RETASK_EVENT_PROFILE_ID", live._visible_capability.profile_id)
    monkeypatch.setattr(policy, "matches_package", lambda *_: True)
    captured = replace(frame.mission_first_inputs.visible_proof,
                       battery_proof=replace(frame.mission_first_inputs.visible_proof.battery_proof, b=(92, 93)))
    capture = replace(captured.capture, clock=clock(captured.capture.scope,
                                                    candidates=(*ACTIONS, "abort-transition", "gimbal-retarget")))
    frame = replace(frame, mission_first_inputs=replace(frame.mission_first_inputs,
                                                        visible_proof=replace(captured, capture=capture)))
    slot = context["route_slot"]
    clk = {"t": 9000}
    now = lambda: clk["t"]  # noqa: E731
    report = project_target_found(
        {"track_ref": reading.track_id, "class": reading.label, "bearing_deg": reading.bearing_deg,
         "elevation_deg": reading.elevation_deg,
         "position_estimate": dict(zip(("lat_deg", "lon_deg", "alt_amsl_m"), reading.position_wgs84_amsl, strict=True),
                                   error_bound_m=reading.error_bound_m)},
        observed_ms=reading.captured_ms, now_ms=now())
    report = {**report, "first_seen_ms": reading.captured_ms}
    held = injected_target_reading(report)
    assert held.first_seen_ms == reading.captured_ms
    requests = []

    def backend(request):
        idx = request["perception"]["call_index"]
        requests.append(request)
        if idx < 2:
            return json.dumps(dict(schema="x1.contingency.tool.v1", tool=("look", "target_status")[idx], args={},
                                   request_id=request["request_id"], call_index=idx))
        plan = recipe()
        if tamper:
            plan["steps"][0]["params"]["radius_m"] = 57
        return json.dumps(dict(schema="x1.contingency.decision.v1", request_id=request["request_id"],
                               event_id=request["event_id"], mission_id=request["state"]["mission_id"],
                               revision=request["state"]["revision"], action="retask", params={"plan": plan}))

    backend.x1_wire_version = 2
    backend.x1_task = AUTHORIZED_TASK

    def visible_ticket(f, request):
        preview = live.preview_visible_ticket(f, request, **{
            k: context[k] for k in ("custom_mode", "lifecycle", "route_owner", "native_available", "plan_digest")})
        if f.active_motion_index != 4:
            # The fixture's route readback is the boundary's. A leg-start readback would confirm its own suffix;
            # stand that digest in here (the real T0 readback is exercised in SITL).
            preview = replace(preview, installed_suffix_sha256=T0_SUFFIX)
        return preview

    def produce(f, request, r, *, offered=None, decision=None, source_only=False):
        offer = preview_retask(live, f, request, r, offered=offered, **context)
        if decision is None or offer is None:
            return offer
        assert slot.stage_scoped(decision.plan, f.revision, offer)
        return offer.build_motion_proof(live, decision, f)

    def forecast(f, request, r, preview):
        return forecast_retask(live, f, request, r, preview,
                               **{k: context[k] for k in ("task", "route_slot", "executor_supported", "lifecycle")})

    runtime = DecisionTick(
        live.builder.package, live.builder.profile, backend, None, [].append, run_id="r",
        plan_digest=context["plan_digest"], now_ms=now, replace_remaining=slot.replace_remaining,
        mission_first_policy=live._visible_capability, mission_first_event=lambda _: True,
        scoped_retask_task=AUTHORIZED_TASK, visible_wire=True, sitl_transport=True,
        retask_cpu_decision=True, retask_deferred=True,
        tool_runner=ToolRunner(PerceptionSources(injected_target=lambda: held), clock_ms=now,
                               retask_cpu_decision=True, max_calls=2, total_ms=policy.RETASK_CPU_DECISION_MS))
    runtime.clk = clk
    return runtime, live, frame, report, visible_ticket, produce, forecast, requests, slot


def test_deferred_ticket_forecast_then_boundary_candidate(boundary, monkeypatch):
    runtime, live, frame, report, visible_ticket, produce, forecast, requests, slot = build(boundary, monkeypatch)
    t0 = replace(frame, active_motion_index=len(live.corridor.legs), retask_boundary=True)
    try:
        runtime.tick(t0, events=(("target_found", "fault"),),
                     observations=(("target", report["target_status"], "fault"),), step_boundary=True,
                     perception=report, visible_retask=produce, visible_ticket=visible_ticket,
                     visible_forecast=forecast,
                     deferred_boundary=len(live.corridor.legs) + 1)
        assert runtime.pending_deferred and runtime.pending_retask is not None
        runtime.future.result(timeout=5)
        assert runtime.pending_retask.steps == () and "retask_menu" in requests[0]
        # Mid-leg the held retask reply is not applied.
        runtime.tick(t0, step_boundary=False, perception=report, visible_retask=produce)
        assert runtime.pending is not None and not runtime.recent_receipts
        runtime.tick(frame, step_boundary=True, perception=report, visible_retask=produce)
        assert runtime.recent_receipts[-1]["reason"] == "mission_plan_replaced"
        assert not runtime.pending_deferred and slot.installed_at(4) is not None
    finally:
        runtime.close()


def run_deferred(boundary, monkeypatch, *, tamper=False, shrink_forecast=False, boundary_frame=None,
                 new_event=False):
    runtime, live, frame, report, visible_ticket, produce, forecast, requests, slot = build(
        boundary, monkeypatch, tamper=tamper)
    t0 = replace(frame, active_motion_index=len(live.corridor.legs), retask_boundary=True)

    def maybe_small(f, request, r, preview):
        offer = forecast(f, request, r, preview)
        if shrink_forecast and offer is not None:
            offer = replace(offer, path=replace(offer.path, j=(0.0, 1.0, 0, 1, offer.path.j[-1])))
        return offer

    try:
        runtime.tick(t0, events=(("target_found", "fault"),),
                     observations=(("target", report["target_status"], "fault"),), step_boundary=True,
                     perception=report, visible_retask=produce, visible_ticket=visible_ticket,
                     visible_forecast=maybe_small,
                     deferred_boundary=len(live.corridor.legs) + 1)
        runtime.future.result(timeout=5)
        if new_event:
            runtime.tick(t0, events=(("battery_drop", "mavlink"),), step_boundary=False, perception=report,
                         visible_retask=produce)
            return runtime.recent_receipts[-1]["reason"] if runtime.recent_receipts else None
        runtime.tick(boundary_frame(frame) if boundary_frame else frame, step_boundary=True, perception=report,
                     visible_retask=produce)
        return runtime.recent_receipts[-1]["reason"] if runtime.recent_receipts else None
    finally:
        runtime.close()


@pytest.mark.parametrize("kwargs,expected", [
    (dict(tamper=True), "visible_v2_candidate_mismatch"),
    (dict(shrink_forecast=True), "retask_candidate_stale"),
    (dict(boundary_frame=lambda f: replace(f, active_motion_index=5)), "event_step_changed"),
    (dict(new_event=True), "deferred_preempted"),
])
def test_deferred_refusals(boundary, monkeypatch, kwargs, expected):
    assert run_deferred(boundary, monkeypatch, **kwargs) == expected


def test_boundary_uses_its_own_fresh_look_not_the_leg_start_reading(boundary, monkeypatch):
    runtime, live, frame, report, visible_ticket, produce, forecast, requests, slot = build(boundary, monkeypatch)
    t0 = replace(frame, active_motion_index=len(live.corridor.legs), retask_boundary=True)
    try:
        runtime.tick(t0, events=(("target_found", "fault"),),
                     observations=(("target", report["target_status"], "fault"),), step_boundary=True,
                     perception=report, visible_retask=produce, visible_ticket=visible_ticket,
                     visible_forecast=forecast,
                     deferred_boundary=len(live.corridor.legs) + 1)
        runtime.future.result(timeout=5)
        # Three seconds later: the leg-start look is far older than the 500 ms apply gate, the boundary look is not.
        runtime.clk["t"] = 12000
        look = project_target_found(
            {"track_ref": report["detection"]["track_ref"], "class": report["detection"]["class"],
             "bearing_deg": -7.0, "elevation_deg": -25.0, "position_estimate": report["detection"]["position_estimate"]},
            observed_ms=11800, now_ms=12000)
        look = {**look, "first_seen_ms": report["first_seen_ms"]}
        late = replace(frame, t_ms=12000)
        runtime.tick(late, step_boundary=True, perception=look, visible_retask=produce)
        assert runtime.recent_receipts[-1]["reason"] == "mission_plan_replaced"
        assert slot.installed_at(4) is not None
    finally:
        runtime.close()


def test_boundary_without_a_fresh_look_does_not_retask(boundary, monkeypatch):
    runtime, live, frame, report, visible_ticket, produce, forecast, requests, slot = build(boundary, monkeypatch)
    t0 = replace(frame, active_motion_index=len(live.corridor.legs), retask_boundary=True)
    try:
        runtime.tick(t0, events=(("target_found", "fault"),),
                     observations=(("target", report["target_status"], "fault"),), step_boundary=True,
                     perception=report, visible_retask=produce, visible_ticket=visible_ticket,
                     visible_forecast=forecast,
                     deferred_boundary=len(live.corridor.legs) + 1)
        runtime.future.result(timeout=5)
        runtime.clk["t"] = 12000
        runtime.tick(replace(frame, t_ms=12000), step_boundary=True, perception=None, visible_retask=produce)
        assert runtime.recent_receipts[-1]["reason"] == "retask_candidate_stale"
        assert slot.installed_at(4) is None
    finally:
        runtime.close()


def test_ticket_opened_two_legs_early_waits_through_the_intermediate_boundary(boundary, monkeypatch):
    runtime, live, frame, report, visible_ticket, produce, forecast, requests, slot = build(boundary, monkeypatch)
    legs = len(live.corridor.legs)
    early = replace(frame, active_motion_index=legs - 1, retask_boundary=True)
    try:
        runtime.tick(early, events=(("target_found", "fault"),),
                     observations=(("target", report["target_status"], "fault"),), step_boundary=True,
                     perception=report, visible_retask=produce, visible_ticket=visible_ticket,
                     visible_forecast=forecast, deferred_boundary=legs + 1)
        assert runtime.pending_deferred and runtime.deferred_boundary == legs + 1
        runtime.future.result(timeout=5)
        # The leg boundary before the retask boundary is not the place to decide.
        runtime.tick(replace(frame, active_motion_index=legs, retask_boundary=False), step_boundary=True,
                     perception=report, visible_retask=produce)
        assert runtime.pending is not None and not runtime.recent_receipts
        runtime.tick(frame, step_boundary=True, perception=report, visible_retask=produce)
        assert runtime.recent_receipts[-1]["reason"] == "mission_plan_replaced"
    finally:
        runtime.close()


def test_deferred_ticket_waits_for_a_verified_suffix_readback(boundary, monkeypatch):
    runtime, live, frame, report, visible_ticket, produce, forecast, requests, slot = build(boundary, monkeypatch)
    t0 = replace(frame, active_motion_index=len(live.corridor.legs), retask_boundary=True)
    capture = t0.mission_first_inputs.visible_proof.capture
    unverified = replace(t0, mission_first_inputs=replace(
        t0.mission_first_inputs, visible_proof=replace(t0.mission_first_inputs.visible_proof, capture=replace(
            capture, path=replace(capture.path, suffix_envelope_verified=False)))))
    kwargs = dict(events=(("target_found", "fault"),), observations=(("target", report["target_status"], "fault"),),
                  step_boundary=True, perception=report, visible_retask=produce, visible_ticket=visible_ticket,
                  visible_forecast=forecast, deferred_boundary=len(live.corridor.legs) + 1)
    try:
        runtime.tick(unverified, **kwargs)
        assert runtime.future is None and runtime.pending is None  # the event is still due, not spent
        runtime.tick(replace(t0), **{**kwargs, "events": ()})
        assert runtime.pending_deferred and runtime.future is not None
    finally:
        runtime.close()


def test_constrained_json_schema_orders_keys_and_names_tools():
    from multidetect.sim_teacher.x1_scenario_decision import constrained_json_schema

    schema = constrained_json_schema(("look", "target_status"))
    tool, decision = schema["anyOf"]
    assert list(tool["properties"]) == sorted(tool["properties"]) and tool["properties"]["tool"]["enum"] == [
        "look", "target_status"]
    assert list(decision["properties"]) == sorted(decision["properties"])
    assert "retask" in decision["properties"]["action"]["enum"]
    assert constrained_json_schema(())["required"][0] == "action"  # no tools offered: a decision only


def test_constrained_schema_pins_the_offered_plan_for_retask_only():
    from multidetect.sim_teacher.x1_scenario_decision import constrained_json_schema

    plan = {"goal": "g", "steps": []}
    branches = constrained_json_schema((), plan)["anyOf"]
    retask, others = branches
    assert retask["properties"]["action"] == {"const": "retask"}
    assert retask["properties"]["params"]["properties"]["plan"] == {"const": plan}
    assert "retask" not in others["properties"]["action"]["enum"]
    assert len(constrained_json_schema(("look",), plan)["anyOf"]) == 3
