# ruff: noqa: F811 -- pytest resolves imported fixtures by name.
"""Deferred retask wire-v2 audit binding and GPU-deferred vs CPU-deferred timing tests."""
import json
from copy import deepcopy
from dataclasses import replace
from time import monotonic_ns
from types import SimpleNamespace

import pytest
from test_x1_mission_first_assumed_sim import inputs  # noqa: F401
from test_x1_retask_event_v2 import event_boundary, retask_case  # noqa: F401
from test_x1_visible_calibration import c1  # noqa: F401
from test_x1_visible_recovery import ACTIONS, clock

from multidetect.autonomy import x1_sitl_policy as policy
from multidetect.autonomy.x1_contingency_executor import X1Envelope, decode_decision
from multidetect.autonomy.x1_mission import X1PlanError
from multidetect.autonomy.x1_mission_first import Bounds
from multidetect.autonomy.x1_perception_tools import PerceptionSources, ToolRunner
from multidetect.autonomy.x1_request_wire import VisibleTicketFacts, render_x1_request
from multidetect.autonomy.x1_retask_menu import AUTHORIZED_TASK, SURVEY_RECIPE_ID, recipe
from multidetect.sim_teacher.x1_scenario import (
    DEFERRED_OPEN_WITHIN_M, CollectorScenario, deferred_open_ready, deferred_open_timing,
)
from multidetect.sim_teacher.x1_scenario_decision import DecisionTick
from multidetect.sim_teacher.x1_scenario_observation import injected_target_reading, project_target_found
from multidetect.sim_teacher.x1_visible_retask import forecast_retask, preview_retask
from scripts.x1_mission_first_audit import passed, summarize_receipts, verify_receipts
from scripts.x1_wire_parity import parity_report, scoped_retask_chain

pytest.importorskip("tokenizers")

T0_SUFFIX = "d" * 64


def _with_frame_id(frame, frame_id):
    mfi = frame.mission_first_inputs
    vp = mfi.visible_proof
    cap = vp.capture
    stamp = replace(cap.scope.frame, frame_id=str(frame_id))
    scope = replace(cap.scope, frame=stamp)
    path = replace(cap.path, frame=stamp) if cap.path is not None else None
    clk = replace(cap.clock, frame=stamp) if cap.clock is not None else None
    cap = replace(cap, scope=scope, path=path, clock=clk)
    return replace(frame, frame_id=frame_id, mission_first_inputs=replace(mfi, visible_proof=replace(vp, capture=cap)))


def _build_event_deferred(event_boundary, *, mode="gpu", shrink_forecast=False, tamper=False,
                          fresh_dispatch=True, compact=False, prefetch=False):
    live, frame, _, finding, context = event_boundary
    proof = frame.mission_first_inputs.visible_proof
    proof = replace(
        proof,
        battery_proof=replace(proof.battery_proof, b=(92, 93)),
        capture=replace(
            proof.capture,
            clock=clock(proof.capture.scope, candidates=(*ACTIONS, "abort-transition", "gimbal-retarget")),
        ),
    )
    frame = _with_frame_id(
        replace(
            frame,
            mission_first_inputs=replace(
                frame.mission_first_inputs, visible_proof=proof, plan_remaining_s=Bounds(450, 450),
            ),
        ),
        9002,
    )
    slot = context["route_slot"]
    if mode == "orin-emu":
        collector = CollectorScenario((), clearance=None, motion_evidence=live)
        collector.retask = slot
        collector._fresh_retask_dispatch_frame = lambda _index, admitted, **_: (
            (admitted, context["custom_mode"]) if fresh_dispatch else None)
    clk = {"t": 9000}
    now = lambda: clk["t"]  # noqa: E731
    report = project_target_found(
        {
            "track_ref": finding.track_id,
            "class": finding.label,
            "bearing_deg": finding.bearing_deg,
            "elevation_deg": finding.elevation_deg,
            "position_estimate": {
                **dict(zip(("lat_deg", "lon_deg", "alt_amsl_m"), finding.position_wgs84_amsl, strict=True)),
                "error_bound_m": finding.error_bound_m,
            },
        },
        observed_ms=finding.captured_ms,
        now_ms=now(),
    )
    report = {**report, "first_seen_ms": finding.captured_ms}
    held = injected_target_reading(report)

    events, trace = [], []
    events.append(
        dict(
            message_type="scenario_observed",
            fault="target_found",
            source="fault",
            observed_value=report,
            receive_monotonic_ns=monotonic_ns(),
        )
    )

    def backend(turn):
        index = turn["perception"]["call_index"]
        rid = turn["request_id"]
        rendered = render_x1_request(task=AUTHORIZED_TASK, base_request=turn)
        trace.append(
            dict(
                kind="turn_sent",
                request_id=rid,
                call_index=index,
                request=turn,
                body_json=json.dumps({"messages": [{"role": "user", "content": rendered.user_content}]}),
            )
        )
        if compact:
            raw = ('{"t":"look"}', '{"t":"target_status"}', '{"a":"retask","p":"menu"}')[index]
            if prefetch:
                trace.append(dict(kind="turn_result", request_id=rid, call_index=index, model_output=raw))
            return raw
        if index < 2:
            return json.dumps(
                dict(
                    schema="x1.contingency.tool.v1",
                    tool=("look", "target_status")[index],
                    args={},
                    request_id=rid,
                    call_index=index,
                )
            )
        plan = recipe(SURVEY_RECIPE_ID)
        if tamper:
            plan["steps"][0]["params"]["radius_m"] = 57
        raw = json.dumps(
            dict(
                schema="x1.contingency.decision.v1",
                request_id=rid,
                event_id=turn["event_id"],
                mission_id=turn["state"]["mission_id"],
                revision=1,
                action="retask",
                params={"plan": plan},
            )
        )
        if prefetch:
            trace.append(dict(kind="turn_result", request_id=rid, call_index=index, model_output=raw))
        return raw

    backend.x1_wire_version = 2
    backend.x1_task = AUTHORIZED_TASK

    def visible_ticket(f, request):
        preview = live.preview_visible_ticket(
            f,
            request,
            **{k: context[k] for k in ("custom_mode", "lifecycle", "route_owner", "native_available", "plan_digest")},
        )
        if f.active_motion_index != len(live.corridor.legs) + 1:
            preview = replace(preview, installed_suffix_sha256=T0_SUFFIX)
        return preview

    def produce(f, request, reading, *, offered=None, decision=None, source_only=False):
        if source_only:
            assert slot.prepared is None and slot.end is None
            return offered.build_motion_proof(live, decision, f)
        candidate = preview_retask(live, f, request, reading, offered=offered, **context)
        if candidate is None or decision is None:
            return candidate
        if mode == "orin-emu":
            assert collector.deferred_gpu_boundary(f.active_motion_index)
            assert slot.prepared is None and slot.end is None
            assert trace[-1]["kind"] == "wire_v2_source" and trace[-1]["frame_id"] == f.frame_id
            collector._deferred_gpu_commit_check(
                f.active_motion_index, decision, f, candidate, expected_mode=(128, context["custom_mode"], 2))
        assert slot.stage_scoped(decision.plan, f.revision, candidate)
        return candidate.build_motion_proof(live, decision, f)

    def forecast(f, request, reading, preview):
        offer = forecast_retask(
            live,
            f,
            request,
            reading,
            preview,
            **{k: context[k] for k in ("task", "route_slot", "executor_supported", "lifecycle")},
        )
        if shrink_forecast and offer is not None:
            offer = replace(offer, path=replace(offer.path, j=(0.0, 1.0, 0, 1, offer.path.j[-1])))
        return offer

    mode_kwargs = (
        dict(retask_deferred_gpu=True, decision_device=mode)
        if mode in ("gpu", "orin-emu")
        else dict(retask_cpu_decision=True, retask_deferred=True)
    )
    runtime = DecisionTick(
        live.builder.package,
        live.builder.profile,
        backend,
        None,
        events.append,
        run_id="def",
        plan_digest=context["plan_digest"],
        now_ms=now,
        replace_remaining=slot.replace_remaining,
        mission_first_policy=live._visible_capability,
        mission_first_event=lambda event: events.append(event) is None,
        scoped_retask_task=AUTHORIZED_TASK,
        visible_wire=True,
        sitl_transport=True,
        audit=trace.append,
        tool_runner=ToolRunner(
            PerceptionSources(injected_target=lambda: held),
            clock_ms=now,
            retask_cpu_decision=True,
            retask_deferred=True,
            max_calls=2,
            total_ms=policy.RETASK_DEFERRED_DECISION_MS,
            host_prefetch_audit=trace.append if prefetch else None,
        ),
        **mode_kwargs,
    )
    if mode == "orin-emu":
        collector.decision = runtime
        collector.record = events.append
    return runtime, live, frame, report, visible_ticket, produce, forecast, slot, events, trace, clk


@pytest.mark.parametrize("prefetch", [False, True], ids=["model-tools", "host-prefetch"])
@pytest.mark.parametrize("compact", [False, True], ids=["full", "compact"])
@pytest.mark.parametrize("mode,fresh_dispatch", [("gpu", True), ("cpu", True), ("orin-emu", True),
                                                ("orin-emu", False)])
def test_deferred_boundary_install_parity_match_and_positive_chain(event_boundary, mode, fresh_dispatch, compact, prefetch):
    (
        runtime, live, frame, report, visible_ticket, produce, forecast, slot, events, trace, _clk,
    ) = _build_event_deferred(event_boundary, mode=mode, fresh_dispatch=fresh_dispatch, compact=compact, prefetch=prefetch)
    final_leg = len(live.corridor.legs)
    open_index = final_leg
    boundary_report = report
    if mode == "orin-emu":
        open_timing = deferred_open_timing(retask_deferred_gpu=True, decision_device=runtime.decision_device)
        open_index -= 1
        assert deferred_open_ready(live.corridor.legs, open_index, live.corridor.legs[open_index - 1].start_ne,
                                   open_timing=open_timing)
    t0 = _with_frame_id(replace(frame, active_motion_index=open_index, retask_boundary=True), 9001)
    if mode == "orin-emu":
        # Keep the first-seen identity, but bind the decision and dispatch check to a new boundary look.
        frame = replace(frame, t_ms=t0.t_ms + 44_000)
        boundary_report = {**report, "t_ms": frame.t_ms}
    try:
        runtime.tick(
            t0,
            events=(("target_found", "fault"),),
            observations=(("target", report["target_status"], "fault"),),
            step_boundary=True,
            perception=report,
            visible_retask=produce,
            visible_ticket=visible_ticket,
            visible_forecast=forecast,
            deferred_boundary=len(live.corridor.legs) + 1,
        )
        assert runtime.pending_deferred and runtime.future is not None
        # Deferred source audit waits for the boundary decision frame; request_opened is immediate.
        assert not [row for row in trace if row.get("kind") == "wire_v2_source"]
        assert [row for row in trace if row.get("kind") == "request_opened"]

        runtime.future.result(timeout=5)
        if mode == "orin-emu":
            # Crossing the final-leg start must not rebind, audit, or dispatch this early ticket.
            intermediate = replace(t0, active_motion_index=final_leg, t_ms=t0.t_ms + 22_000)
            _clk["t"] = intermediate.t_ms
            runtime.tick(intermediate, step_boundary=True, visible_retask=produce)
            assert runtime.pending_deferred and runtime.deferred_boundary == final_leg + 1
        else:
            intermediate = t0
        # Held mid-leg before boundary: no source audit or receipt yet.
        runtime.tick(intermediate, step_boundary=False, visible_retask=produce)
        assert runtime.pending is not None and not runtime.recent_receipts
        assert not [row for row in trace if row.get("kind") == "wire_v2_source"]

        # Decided and installed at the boundary frame.
        _clk["t"] = frame.t_ms
        runtime.tick(frame, step_boundary=True, perception=boundary_report, visible_retask=produce)
        receipt = runtime.recent_receipts[-1]
        source_rows = [row for row in trace if row.get("kind") == "wire_v2_source"]
        assert len(source_rows) == 1
        assert source_rows[0]["frame_id"] == frame.frame_id
        assert source_rows[0]["effective"] == ["retask", SURVEY_RECIPE_ID]
        assert source_rows[0]["reason"] == "envelope_passed"
        if not fresh_dispatch:
            assert (receipt["status"], receipt["reason"]) == ("rejected", "retask_entry_changed")
            assert slot.prepared is None and slot.end is None
            assert any(row.get("message_type") == "scenario_deferred_gpu_commit_blocked" for row in events)
            return
        assert receipt["status"] == "installed" and receipt["reason"] == "mission_plan_replaced"

        parity = parity_report(trace)
        assert parity["passed"] is True, parity
        row, = parity["rows"]
        assert row["status"] == "match"
        assert "live_veto" not in row
        assert row["builder"] == row["gate"] == row["executor"] == ["retask", SURVEY_RECIPE_ID]
        assert row["frame_id"] == frame.frame_id
        assert [r["call_index"] for r in trace if r["kind"] == "turn_sent"] == ([2] if prefetch else [0, 1, 2])
        if prefetch:
            durable, = (r for r in events if r.get("status") == "installed" and "message_type" not in r)
            logged, = (r for r in trace if r["kind"] == "receipt")
            verify_receipts([durable], [logged])
            assert passed(summarize_receipts(trace, case_id="evidence-follow-event-v2",
                                             policy_enabled=True, events=[durable]))
            with pytest.raises(ValueError, match="receipts disagree"):
                verify_receipts([durable], [{**logged, "host_prefetch_sha256": "0" * 64}])
            for field in ("result_sha256", "captured_ms", "started_ms", "tool"):
                bad = deepcopy(trace)
                host, = (r for r in bad if r["kind"] == "host_prefetch")
                host["reads"][0][field] = "tampered"
                assert not parity_report(bad)["passed"], field
            for kind in ("host_prefetch", "turn_result", "receipt"):
                assert not parity_report([r for r in trace if r["kind"] != kind])["passed"], kind

        route = slot.installed_at(len(live.corridor.legs) + 1)
        assert route is not None
        offer = runtime.installed_visible_retask
        assert offer is not None
        # Before readback, chain fails at install_and_readback.
        assert scoped_retask_chain(trace, events, parity)["missing_or_invalid"] == "install_and_readback"
        events.append(
            dict(
                message_type="scenario_visible_pr2d_installed_readback",
                basis="ASSUMED_SIM",
                request_key=offer.key,
                revision=route.revision,
                suffix_sha256=route.scoped_suffix_sha256,
                active_command=route.steps[0].command.to_dict(),
                terminal_home_ne_amsl=offer.terminal_home_ne_amsl,
                receive_monotonic_ns=monotonic_ns(),
            )
        )
        captured = json.loads(json.dumps(events))
        chain = scoped_retask_chain(trace, captured, parity)
        assert chain["confirmed_install"] is True, chain
        assert chain["plan_sha256"] == route.plan_sha256

        # Tampered readback digest is still rejected.
        captured[-1]["suffix_sha256"] = "f" * 64
        assert scoped_retask_chain(trace, captured, parity)["missing_or_invalid"] == "install_and_readback"
    finally:
        runtime.close()


@pytest.mark.parametrize(
    "case,expected_reason,expect_live_veto",
    [
        ("shrink_forecast", "retask_candidate_stale", True),
        ("no_fresh_look", "retask_candidate_stale", True),
        ("gimbal_not_ready", "retask_candidate_stale", True),
        ("binding_changed", "visible_v2_live_binding_changed", True),
        ("wrong_step", "event_step_changed", True),
        ("preempted", "deferred_preempted", True),
        ("timeout", "decision_timeout", True),
        ("envelope_veto", "boundary_envelope_veto", False),
    ],
)
@pytest.mark.parametrize("compact", [False, True], ids=["full", "compact"])
def test_deferred_boundary_vetoes_stay_vetoed_and_never_match(
    event_boundary, monkeypatch, case, expected_reason, expect_live_veto, compact
):
    (
        runtime, live, frame, report, visible_ticket, produce, forecast, slot, _events, trace, clk,
    ) = _build_event_deferred(event_boundary, mode="gpu", shrink_forecast=(case == "shrink_forecast"),
                              compact=compact)
    t0 = _with_frame_id(replace(frame, active_motion_index=len(live.corridor.legs), retask_boundary=True), 9001)
    try:
        runtime.tick(
            t0,
            events=(("target_found", "fault"),),
            observations=(("target", report["target_status"], "fault"),),
            step_boundary=True,
            perception=report,
            visible_retask=produce,
            visible_ticket=visible_ticket,
            visible_forecast=forecast,
            deferred_boundary=len(live.corridor.legs) + 1,
        )
        runtime.future.result(timeout=5)

        if case == "preempted":
            runtime.tick(
                t0,
                events=(("battery_drop", "mavlink"),),
                step_boundary=False,
                perception=report,
                visible_retask=produce,
            )
        elif case == "timeout":
            deadline = runtime.pending[0]["deadline_ms"]
            clk["t"] = deadline + 1
            runtime.tick(replace(t0, t_ms=deadline + 1), step_boundary=False, perception=report, visible_retask=produce)
        elif case == "wrong_step":
            runtime.tick(
                replace(frame, active_motion_index=len(live.corridor.legs) + 2),
                step_boundary=True,
                perception=report,
                visible_retask=produce,
            )
        elif case == "binding_changed":
            runtime.tick(
                replace(frame, installed_plan_sha256="b" * 64),
                step_boundary=True,
                perception=report,
                visible_retask=produce,
            )
        elif case == "no_fresh_look":
            runtime.tick(frame, step_boundary=True, perception=None, visible_retask=produce)
        elif case == "gimbal_not_ready":
            runtime.tick(
                replace(frame, retask_gimbal_ready=False),
                step_boundary=True,
                perception=report,
                visible_retask=produce,
            )
        elif case == "envelope_veto":
            monkeypatch.setattr(runtime.executor.envelope, "veto", lambda *_a, **_k: "boundary_envelope_veto")
            runtime.tick(frame, step_boundary=True, perception=report, visible_retask=produce)
        else:
            runtime.tick(frame, step_boundary=True, perception=report, visible_retask=produce)

        assert slot.installed_at(len(live.corridor.legs) + 1) is None
        assert runtime.recent_receipts[-1]["status"] == "rejected"
        assert runtime.recent_receipts[-1]["reason"] == expected_reason

        source_rows = [row for row in trace if row.get("kind") == "wire_v2_source" and row["request_id"] == "def:1"]
        assert len(source_rows) == 1
        assert source_rows[0]["effective"] is None

        parity = parity_report([row for row in trace if row.get("request_id") == "def:1"])
        assert parity["passed"] is False, parity
        row, = parity["rows"]
        assert row["status"] == "mismatch"
        assert row["executor"] is None
        if expect_live_veto:
            assert row["live_veto"] == expected_reason
            assert parity["live_vetoes"] == 1
        else:
            assert "live_veto" not in row
    finally:
        runtime.close()


def test_preview_visible_admission_rejects_explicit_frame_for_non_deferred(event_boundary):
    live, frame, _, _, context = event_boundary
    runtime = DecisionTick(
        live.builder.package,
        live.builder.profile,
        SimpleNamespace(x1_wire_version=2, x1_task=AUTHORIZED_TASK),
        None,
        lambda _: None,
        run_id="plain",
        plan_digest=context["plan_digest"],
        mission_first_policy=live._visible_capability,
        mission_first_event=lambda _: True,
        visible_wire=True,
        sitl_transport=True,
    )
    try:
        request = runtime.executor.open_request(
            dict(
                schema="x1.contingency.state.v1",
                mission_id=live.builder.package.mission_id,
                revision=1,
                t_ms=9000,
                latest_event_id=1,
                telemetry={},
                events=[dict(id=1, t_ms=9000)],
            ),
            run_id="plain",
            ticket_kind="cadence",
            remaining_plan_sha256="a" * 64,
        )
        rendered = render_x1_request(
            task=AUTHORIZED_TASK,
            base_request=request,
            wire=VisibleTicketFacts(b=(50, 55), c=(1, 10, 1, 12, 15), f=3, h=(), p=(32, 34), q=(1, 0)),
        )
        bound = replace(frame, t_ms=9000, event_id=request["event_id"])
        runtime.executor.bind_visible_request(rendered.user_content, bound)
        with pytest.raises(ValueError, match="deferred"):
            runtime.executor.preview_visible_admission(rendered.request, frame=replace(bound, active_motion_index=4))
    finally:
        runtime.close()


def _run_scenario_detection_probe(*, decision_device, step_index, step_boundary=True, vtol_state=4):
    """Exercise X1Scenario.tick()'s deferred detection_ready gate at step_index on a 3-leg corridor."""
    # 3 legs: 250 m, 200 m, 230 m -> at step 2 remaining=430 m (<= 460 m); at step 3 remaining=230 m (<= 460 m).
    legs = (
        SimpleNamespace(start_ne=(0.0, 0.0), end_ne=(-125.0, 216.5)),
        SimpleNamespace(start_ne=(-125.0, 216.5), end_ne=(-225.8, 43.8)),
        SimpleNamespace(start_ne=(-225.8, 43.8), end_ne=(0.0, 0.0)),
    )
    assert DEFERRED_OPEN_WITHIN_M == 460.0
    pos_by_step = {1: (0.0, 0.0, 399.0), 2: (-125.0, 216.5, 399.0), 3: (-225.8, 43.8, 399.0)}
    look_calls = []

    class _FakeTransport:
        last_look = {"reason": "ok"}

        def target_observation(self, _):
            return None

        def terrain_observation(self):
            return None

        def perception_report(self, now_ms, *, pose=None, sampled_ms=None):
            look_calls.append((step_index, pose, sampled_ms))
            return None

    now_ns = monotonic_ns()
    gpi = {"lat": 420138400, "lon": -937072400, "alt": 399000, "receive_monotonic_ns": now_ns - 10_000_000}
    att = {"roll": 0.0, "pitch": 0.0, "yaw": 1.0, "receive_monotonic_ns": now_ns - 10_000_000}
    ext = {"vtol_state": vtol_state, "landed_state": 2, "receive_monotonic_ns": now_ns - 10_000_000}
    hb = {"system_status": 4, "base_mode": 145, "custom_mode": 393216, "receive_monotonic_ns": now_ns - 10_000_000}
    sample_map = {"GLOBAL_POSITION_INT": gpi, "ATTITUDE": att, "EXTENDED_SYS_STATE": ext, "HEARTBEAT": hb}

    scenario = object.__new__(CollectorScenario)
    scenario.faults = (SimpleNamespace(kind="target_found"),)
    scenario.worker = SimpleNamespace(timeline=SimpleNamespace(origin=0), check=lambda: None)
    scenario.check = lambda: None
    scenario.clock = lambda: 100_000
    scenario.last_observed_boot_ms = None
    scenario.retask = SimpleNamespace(enter_tick=lambda _idx: None)
    state = SimpleNamespace(
        vehicle_time_boot_ms=100_000,
        messages=sample_map,
        received_monotonic_ns={k: now_ns - 10_000_000 for k in sample_map},
    )
    scenario.reader = SimpleNamespace(state=state, latest_control_state=lambda: state)
    scenario.gimbal = None
    scenario.wind_estimator = SimpleNamespace(update=lambda _samples, now_ns: None)
    scenario.last_heartbeat_ms = None
    scenario.transport = _FakeTransport()
    scenario.motion_evidence = SimpleNamespace(
        retask_bounds={"finding_error_m": 10.0},
        corridor=SimpleNamespace(legs=legs),
    )
    scenario.decision = SimpleNamespace(
        scoped_retask_task=AUTHORIZED_TASK,
        retask_deferred=True,
        retask_deferred_gpu=decision_device != "cpu",
        decision_device=decision_device,
    )
    scenario._observed_detection_ms = None
    scenario._deferred_look_reason = None
    scenario._deferred_first_seen = None
    scenario.record = lambda _row: None
    scenario._fresh_sample = lambda name, **_kw: sample_map.get(name)
    scenario._motion_position = lambda _row: pos_by_step[step_index]
    scenario._new_events = lambda *_a, **_k: []
    scenario._target_event_active = lambda _tl, _boot: True
    # Stop after the perception look check (no DecisionTick execution needed here).
    real_decision = scenario.decision

    def _run():
        scenario.decision = real_decision
        # Temporarily stub out decision execution past perception_report by raising a sentinel when
        # _continue_motion_context is reached.
        class _ReachedDecision(Exception):
            pass

        scenario._continue_motion_context = lambda *_a, **_k: (_ for _ in ()).throw(_ReachedDecision())
        try:
            scenario.tick(step_index, None, step_boundary=step_boundary)
        except _ReachedDecision:
            pass

    _run()
    return look_calls


@pytest.mark.parametrize("device,allowed_steps", [("gpu", {3}), ("orin-emu", {2, 3}), ("cpu", {2, 3})])
def test_deferred_opens_only_in_mode_specific_fw_boundary_window(device, allowed_steps):
    for step in (1, 2, 3):
        assert bool(_run_scenario_detection_probe(decision_device=device, step_index=step)) == (step in allowed_steps)
    assert not _run_scenario_detection_probe(decision_device=device, step_index=3, step_boundary=False)
    assert not _run_scenario_detection_probe(decision_device=device, step_index=3, vtol_state=3)


@pytest.mark.parametrize(("north_offset", "available_s", "sample_age_ms", "reason"), [
    (25.0, 394.0, 1500, None),
    (25.0, 393.999, 1200, "time_or_reserve_limit"),
    (32.0, 399.0, 1200, "missing_or_unbound_motion_proof"),
    (25.0, 399.0, 1501, "missing_or_unbound_motion_proof"),
])
def test_deferred_gpu_checks_current_dispatch_conditions_before_staging(
    event_boundary, monkeypatch, north_offset, available_s, sample_age_ms, reason
):
    """The admitted frame itself still passes both gates in all four cases."""
    live, admitted, request, finding, context = event_boundary
    admitted = replace(admitted, event_id=1)
    scenario = CollectorScenario((), clearance=None, motion_evidence=live)
    index = admitted.active_motion_index
    scenario.retask.enter_tick(index)
    offer = preview_retask(live, admitted, request, finding, **context)
    assert offer is not None
    package = live.builder.package
    decision = decode_decision(json.dumps(dict(
        schema="x1.contingency.decision.v1", request_id=request["request_id"], event_id=1,
        mission_id=admitted.mission_id, revision=1, action="retask",
        params={"plan": recipe(SURVEY_RECIPE_ID)},
    )), capabilities=frozenset(package.document["capabilities"]))
    assert offer.build_motion_proof(live, decision, admitted).required_time_s == 304.0
    mode = 128, context["custom_mode"], 2
    executor = SimpleNamespace(
        envelope=X1Envelope(live.builder.profile), package=package,
        mission=SimpleNamespace(check_airborne_plan=lambda *_: None),
    )
    scenario.decision = SimpleNamespace(executor=executor, retask_deferred_gpu=True,
                                        pending_deferred=True, deferred_boundary=index)
    trace = []
    scenario.record = trace.append
    north, east, z = admitted.position_ne_amsl
    point = live.check_entry(index, (north + north_offset, east, z),
                             dict(x=north + north_offset, y=east, z=z, vx=14, vy=0, vz=0))
    inputs = admitted.mission_first_inputs
    captured = inputs.visible_proof
    cap = captured.capture
    assert point is not None
    cap = replace(cap, scope=replace(cap.scope, position=replace(cap.scope.position, fix_ne_m=point[:2])),
                  path=replace(cap.path, point_ne_amsl=point))
    fresh = replace(admitted, position_ne_amsl=point, remaining_time_s=available_s,
                    t_ms=finding.captured_ms + sample_age_ms,
                    mission_first_inputs=replace(inputs, visible_proof=replace(captured, capture=cap)))
    monkeypatch.setattr(scenario, "_fresh_retask_dispatch_frame", lambda *_, **__: (fresh, mode[1]))

    if reason is None:
        scenario._deferred_gpu_commit_check(index, decision, admitted, offer, expected_mode=mode)
        assert not trace
    else:
        with pytest.raises(X1PlanError) as caught:
            scenario._deferred_gpu_commit_check(index, decision, admitted, offer, expected_mode=mode)
        assert caught.value.code == reason
        assert trace[-1]["reason"] == reason
        if north_offset > 28:
            assert trace[-1]["sweep_none"]["entered"] is False
    assert scenario.retask.prepared is None and scenario.retask.end is None


@pytest.mark.parametrize(("gpu", "deferred", "index", "expected"), [
    (True, True, 4, True), (True, True, 3, False),
    (False, True, 4, False), (True, False, 4, False),
])
def test_only_pending_gpu_boundary_reuses_observation_and_checks_commit(gpu, deferred, index, expected):
    scenario = SimpleNamespace(decision=SimpleNamespace(
        retask_deferred_gpu=gpu, pending_deferred=deferred, deferred_boundary=4,
    ))
    assert CollectorScenario.deferred_gpu_boundary(scenario, index) is expected
