# ruff: noqa: F811 -- pytest resolves these fixture imports by name.
"""Tests for optional --retask-deferred-gpu mode (SITL-only, ASSUMED_SIM) and CPU-mode parity."""
from contextlib import nullcontext
from dataclasses import asdict, replace
from io import BytesIO
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest
from test_x1_deferred_tick import T0_SUFFIX
from test_x1_perception_tools import request as make_tool_request
from test_x1_retask_visible import boundary  # noqa: F401
from test_x1_visible_calibration import c1, inputs  # noqa: F401
from test_x1_visible_recovery import ACTIONS, clock

from multidetect.autonomy import x1_sitl_policy as policy
from multidetect.autonomy.x1_perception_tools import PerceptionSources, ToolRunner
from multidetect.autonomy.x1_retask_menu import AUTHORIZED_TASK, recipe
from multidetect.sim_teacher import x1_scenario_decision as backend
from multidetect.sim_teacher.x1_scenario_decision import DecisionTick
from multidetect.sim_teacher.x1_scenario_observation import injected_target_reading, project_target_found
from multidetect.sim_teacher.x1_visible_retask import forecast_retask, preview_retask
from scripts import run_x1_autonomy_demo as demo
from scripts import run_x1_closed_loop_suite as suite
from scripts.x1_mission_first_audit import verify_receipts

CASE = "evidence-follow-event-v2"


@pytest.mark.parametrize("extra_args", [
    [],
    ["--wire-v2"],
    ["--wire-v2", "--case", CASE],
    ["--wire-v2", "--case", "corridor-dogleg", "--cuda-device", "0"],
    ["--wire-v2", "--case", "mc-battery-drop", "--cuda-device", "0"],
    ["--case", CASE, "--cuda-device", "0"],
    ["--decision-wire-v2", "--case", CASE, "--cuda-device", "0"],
    ["--wire-v2", "--case", CASE, "--cuda-device", "-1"],
    ["--wire-v2", "--case", CASE, "--cuda-device", "0", "--retask-cpu-decision"],
    ["--wire-v2", "--case", CASE, "--cuda-device", "0", "--retask-deferred"],
    ["--wire-v2", "--case", CASE, "--cuda-device", "0", "--retask-cpu-decision", "--retask-deferred"],
    ["--wire-v2", "--case", CASE, "--retask-cpu-decision"],
    ["--wire-v2", "--case", CASE, "--retask-deferred"],
    ["--wire-v2", "--case", CASE, "--cuda-device", "0", "--fl17-cpu-decision"],
])
def test_suite_rejects_invalid_retask_deferred_gpu_args(extra_args):
    with pytest.raises(SystemExit, match="2"):
        suite.parse_args(["--list-cases", "--retask-deferred-gpu", *extra_args])


def test_suite_accepts_retask_deferred_gpu_and_preserves_cpu_mode():
    gpu_args, gpu_cases = suite.parse_args([
        "--list-cases", "--wire-v2", "--case", CASE, "--cuda-device", "0", "--retask-deferred-gpu",
    ])
    assert gpu_args.retask_deferred_gpu is True
    assert gpu_args.retask_cpu_decision is False
    assert gpu_args.retask_deferred is False
    assert gpu_args.wire_v2 is True and gpu_args.decision_wire_v2 is True
    assert gpu_args.cuda_device == 0
    assert [c.id for c in gpu_cases] == [CASE] and gpu_cases[0].tool_budget == 2

    # Explicit --decision-wire-v2 alongside --wire-v2 and --retask-variant also accepted.
    variant_args, _ = suite.parse_args([
        "--list-cases", "--wire-v2", "--decision-wire-v2", "--case", CASE,
        "--cuda-device", "1", "--retask-deferred-gpu", "--retask-variant", "01",
    ])
    assert variant_args.retask_deferred_gpu is True and variant_args.cuda_device == 1

    # CPU mode validation and parsed args remain unchanged.
    cpu_args, cpu_cases = suite.parse_args([
        "--list-cases", "--wire-v2", "--case", CASE, "--retask-cpu-decision", "--retask-deferred",
    ])
    assert cpu_args.retask_cpu_decision is True and cpu_args.retask_deferred is True
    assert cpu_args.retask_deferred_gpu is False and cpu_args.cuda_device is None
    assert [c.id for c in cpu_cases] == [CASE]

    # --retask-deferred alone still requires --retask-cpu-decision.
    with pytest.raises(SystemExit, match="2"):
        suite.parse_args(["--list-cases", "--wire-v2", "--case", CASE, "--retask-deferred"])
    with pytest.raises(SystemExit, match="2"):
        suite.parse_args(["--list-cases", "--wire-v2", "--case", CASE, "--retask-cpu-decision", "--cuda-device", "0"])


def _retask_worker_spec(tmp_path, **arg_overrides):
    case, = suite.select_cases([CASE])
    base_args = {
        "port": 9957,
        "planner_timeout_s": 3,
        "checkpoint": "fake.gguf",
        "llama_server": "fake-llama",
        "mission_package": "unused.json",
        "plan_only": True,
        "mission_first": True,
        "decision_wire_v2": True,
        "decision_session_wire_version": 2,
        "cuda_device": None,
        "retask_cpu_decision": False,
        "retask_deferred": False,
        "retask_deferred_gpu": False,
    }
    base_args.update(arg_overrides)
    return {"case": asdict(case), "slot": 7, "attempt_dir": str(tmp_path), "args": base_args}


def test_suite_worker_forwards_retask_deferred_gpu_and_preserves_cpu_forwarding(tmp_path, monkeypatch):
    pins = demo.assumptions.retask_event_pins(None)

    def run_spec(subdir, **overrides):
        work = tmp_path / subdir
        work.mkdir()
        captured = []

        def fake_demo(argv, *, shared_post):
            captured.append(argv)
            output = Path(argv[argv.index("--output") + 1])
            output.mkdir()
            suite.write_json(output / "result.json", {"contingency_scenario": {
                "live_evidence": {"base_mission_sha256": demo.assumptions.RETASK_EVENT_BASE_SHA256},
                "motion_scope_sha256": pins.motion_sha256,
            }})
            return 0

        monkeypatch.setattr(demo, "main", fake_demo)
        assert suite.run_worker(_retask_worker_spec(work, **overrides)) == 0
        assert len(captured) == 1
        return captured[0]

    gpu_argv = run_spec("gpu", cuda_device=0, retask_deferred_gpu=True)
    assert "--retask-deferred-gpu" in gpu_argv
    assert "--decision-wire-v2" in gpu_argv
    assert gpu_argv[gpu_argv.index("--decision-session-wire-version") + 1] == "2"
    assert "--retask-cpu-decision" not in gpu_argv
    assert "--retask-deferred" not in gpu_argv

    cpu_deferred_argv = run_spec("cpu_deferred", cuda_device=None, retask_cpu_decision=True, retask_deferred=True)
    assert "--retask-cpu-decision" in cpu_deferred_argv
    assert "--retask-deferred" in cpu_deferred_argv
    assert "--retask-deferred-gpu" not in cpu_deferred_argv

    cpu_only_argv = run_spec("cpu_only", cuda_device=None, retask_cpu_decision=True, retask_deferred=False)
    assert "--retask-cpu-decision" in cpu_only_argv
    assert "--retask-deferred" not in cpu_only_argv
    assert "--retask-deferred-gpu" not in cpu_only_argv


@pytest.mark.parametrize("overrides", [
    dict(retask_deferred_gpu=True, cuda_device=None),
    dict(retask_deferred_gpu=True, cuda_device=-1),
    dict(retask_deferred_gpu=True, cuda_device=0, decision_wire_v2=False),
    dict(retask_deferred_gpu=True, cuda_device=0, retask_cpu_decision=True),
    dict(retask_deferred_gpu=True, cuda_device=0, retask_deferred=True),
    dict(retask_deferred_gpu=True, cuda_device=0, fl17_cpu_decision=True),
    dict(retask_deferred=True, retask_cpu_decision=False),
    dict(retask_cpu_decision=True, retask_deferred_gpu=True, cuda_device=None),
])
def test_suite_worker_rejects_invalid_gpu_or_conflicting_specs(tmp_path, overrides):
    spec = _retask_worker_spec(tmp_path, **overrides)
    with pytest.raises(ValueError):
        suite.run_worker(spec)


def _demo_base_argv(tmp_path):
    ckpt = tmp_path / "model.gguf"
    ckpt.write_bytes(b"gguf")
    srv = tmp_path / "llama-server"
    srv.write_text("#!/bin/sh\n")
    srv.chmod(0o700)
    return [
        "--world", suite.WORLD.split("__")[0],
        "--scenario", str(suite.ROOT / suite.SCENARIO),
        "--sentence", AUTHORIZED_TASK,
        "--mission-package", str(suite.ROOT / demo.assumptions.RETASK_EVENT_PACKAGE),
        "--checkpoint", str(ckpt),
        "--llama-server", str(srv),
        "--planner-port", "9957",
        "--decision-port", "9957",
        "--decision-wire-v2",
        "--decision-session-wire-version", "2",
        "--mission-first-profile", policy.RETASK_EVENT_PROFILE_ID,
        "--contingency-scenario", str(suite.ROOT / demo.assumptions.RETASK_EVENT_SCHEDULE),
        "--inject-fault", "target_found",
        "--decision-cadence-s", "0",
        "--perception-tools",
        "--decision-tool-budget", "2",
        "--plan-only",
        "--output", str(tmp_path / "out"),
    ]


@pytest.mark.parametrize("mutator,shared", [
    (lambda a: a + ["--retask-deferred-gpu"], False),
    (lambda a: [x for x in a if x != "--decision-wire-v2"] + ["--retask-deferred-gpu"], True),
    (lambda a: a + ["--retask-deferred-gpu", "--retask-cpu-decision"], True),
    (lambda a: a + ["--retask-deferred-gpu", "--retask-deferred"], True),
    (lambda a: a + ["--retask-deferred-gpu", "--fl17-cpu-decision"], True),
    (lambda a: [x if x != "2" else "1" for x in a] + ["--retask-deferred-gpu"], True),
    (lambda a: a + ["--retask-deferred"], True),
])
def test_demo_main_rejects_invalid_retask_deferred_gpu_cli(tmp_path, mutator, shared):
    argv = mutator(_demo_base_argv(tmp_path))
    with pytest.raises(SystemExit, match="2"):
        demo.main(argv, shared_post=(lambda *_a, **_k: "{}") if shared else None)


def test_demo_main_accepts_retask_deferred_gpu_and_cpu_modes(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(demo, "run", lambda args, post: seen.append((args, post)) or 0)
    post = lambda *_a, **_k: "{}"  # noqa: E731

    assert demo.main(_demo_base_argv(tmp_path) + ["--retask-deferred-gpu"], shared_post=post) == 0
    gpu_args = seen[-1][0]
    assert gpu_args.retask_deferred_gpu is True
    assert gpu_args.retask_cpu_decision is False and gpu_args.retask_deferred is False

    assert demo.main(_demo_base_argv(tmp_path) + ["--retask-cpu-decision", "--retask-deferred"], shared_post=post) == 0
    cpu_args = seen[-1][0]
    assert cpu_args.retask_cpu_decision is True and cpu_args.retask_deferred is True
    assert cpu_args.retask_deferred_gpu is False


def test_llama_decisions_gpu_budget_latency_and_cpu_parity(monkeypatch):
    ticks = iter([
        2_000_000_000,  # timeout calculation
        2_000_000_000,  # sent_monotonic_ns
        2_000_000_000,  # started_ns
        2_125_000_000,  # finished_ns -> 125.0 ms
        2_000_000_000,  # cpu timeout calculation
        2_000_000_000,  # cpu sent_monotonic_ns
        2_000_000_000,  # cpu started_ns
        2_950_000_000,  # cpu finished_ns -> 950.0 ms
    ])
    monkeypatch.setattr(backend.time, "monotonic_ns", lambda: next(ticks))
    monkeypatch.setattr(backend, "render_x1_request", lambda **_: SimpleNamespace(user_content="{}"))

    captured_bodies, timeouts = [], []

    def fake_urlopen(req, *, timeout):
        captured_bodies.append(req.data)
        timeouts.append(timeout)
        return nullcontext(BytesIO(json.dumps({"choices": [{"message": {"content": "reply"}}]}).encode()))

    monkeypatch.setattr(backend, "urlopen", fake_urlopen)

    gpu_audit, cpu_audit = [], []
    gpu_post = backend.llama_decisions(9993, "survey", wire_version=2, audit=gpu_audit.append,
                                       retask_deferred_gpu=True)
    cpu_post = backend.llama_decisions(9993, "survey", wire_version=2, audit=cpu_audit.append,
                                       retask_cpu_decision=True, retask_deferred=True, decision_device="cpu")

    req = {**make_tool_request(), "wire_v": 2, "deadline_ms": 92_000}
    assert gpu_post(req) == "reply"
    assert cpu_post(req) == "reply"

    # Identical outbound HTTP body (including max_tokens=1024) and deferred timeout budget (90 s cap).
    assert captured_bodies[0] == captured_bodies[1]
    assert json.loads(captured_bodies[0])["max_tokens"] == 1024
    assert timeouts == [89.75, 89.75]

    # Audit records carry decision_device and model latency_ms.
    assert gpu_audit[0]["kind"] == "turn_sent" and gpu_audit[0]["decision_device"] == "gpu"
    assert gpu_audit[1]["kind"] == "turn_result" and gpu_audit[1]["decision_device"] == "gpu"
    assert gpu_audit[1]["latency_ms"] == pytest.approx(125.0)
    assert gpu_audit[1]["http_timeout_s"] == 89.75

    assert cpu_audit[0]["kind"] == "turn_sent" and cpu_audit[0]["decision_device"] == "cpu"
    assert cpu_audit[1]["kind"] == "turn_result" and cpu_audit[1]["decision_device"] == "cpu"
    assert cpu_audit[1]["latency_ms"] == pytest.approx(950.0)

    # Legacy CPU call without decision_device stays unchanged (no decision_device field added).
    monkeypatch.setattr(backend.time, "monotonic_ns", lambda: 2_000_000_000)
    legacy_audit = []
    legacy_post = backend.llama_decisions(9993, "survey", wire_version=2, audit=legacy_audit.append,
                                          retask_cpu_decision=True, retask_deferred=True)
    assert legacy_post(req) == "reply"
    assert "decision_device" not in legacy_audit[0] and "decision_device" not in legacy_audit[1]

    # Mutually exclusive flags rejected.
    with pytest.raises(ValueError):
        backend.llama_decisions(9993, "survey", wire_version=2, retask_cpu_decision=True, retask_deferred_gpu=True)
    with pytest.raises(ValueError):
        backend.llama_decisions(9993, "survey", wire_version=2, retask_deferred=True, retask_deferred_gpu=True)
    with pytest.raises(ValueError):
        backend.llama_decisions(9993, "survey", wire_version=2, retask_deferred_gpu=True, decision_device="cpu")


def test_demo_perception_deferred_gpu_uses_deferred_budget():
    from multidetect.autonomy.airframe_profile import load_airframe_profile
    from multidetect.autonomy.mission_package import load_mission_package
    from multidetect.terrain_dem import load_local_dem_grid

    document = json.loads((suite.ROOT / demo.assumptions.RETASK_EVENT_PACKAGE).read_text(encoding="utf-8"))
    document["task_text"] = AUTHORIZED_TASK
    radius, bounds = demo.verified_assumed_corridor(
        suite.ROOT / demo.assumptions.RETASK_EVENT_BOUNDS,
        mission_first_profile=policy.RETASK_EVENT_PROFILE_ID,
    )
    package = load_mission_package(
        document, mode="sim", allow_assumed_sim=True,
        assumed_sim_max_distance_m=radius, assumed_sim_corridor=bounds,
    )
    profile = load_airframe_profile(demo.PROFILE)
    dem = load_local_dem_grid(suite.ROOT / "simulation/terrain" / f"{suite.WORLD}.dem.json")

    gpu_runner, _ = demo.demo_perception(package, profile, dem, (), max_calls=2, retask_deferred_gpu=True)
    cpu_runner, _ = demo.demo_perception(package, profile, dem, (), max_calls=2,
                                         retask_cpu_decision=True, retask_deferred=True)
    assert gpu_runner._total_ms == cpu_runner._total_ms == policy.RETASK_DEFERRED_DECISION_MS
    assert gpu_runner._max_calls == cpu_runner._max_calls == 2

    with pytest.raises(ValueError):
        demo.demo_perception(package, profile, dem, (), max_calls=2,
                             retask_cpu_decision=True, retask_deferred_gpu=True)


def test_demo_run_records_decision_timing_device_for_gpu_and_cpu(tmp_path, monkeypatch):
    from multidetect.terrain_dem import load_local_dem_grid

    case, = suite.select_cases([CASE])
    post = demo.recorded_backend(suite.RETASK_EVENT_LAUNCH_PLAN)
    scenario_path = suite.ROOT / suite.SCENARIO
    source = demo.read_object(demo.long_range.sidecar_path(scenario_path))
    home = demo.GeoPoint.from_mapping(source["mission_compile_runtime"]["home_position"])
    dem_path = suite.ROOT / "simulation/terrain" / f"{suite.WORLD}.dem.json"
    terrain = load_local_dem_grid(dem_path)
    world_sdf = tmp_path / f"{suite.WORLD}.sdf"
    world_sdf.write_text("<sdf/>", encoding="utf-8")
    monkeypatch.setattr(demo, "load_site", lambda _world, scenario: demo.Site(
        scenario=scenario,
        scenario_id=suite.WORLD,
        world_sdf=world_sdf,
        dem_path=dem_path,
        terrain=terrain,
        world_sha256=demo.assumptions.WORLD_SHA,
        home=home,
        source=source,
    ))
    template = tmp_path / "mission-first-bounds.json"
    doc = demo.assumptions.generate_retask_event(
        mode="sim", world=demo.assumptions.WORLD, image=demo.assumptions.IMAGE, profile_path=demo.PROFILE,
    )
    template.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def run_plan_only(name, extra_flags):
        out = tmp_path / name
        argv = [
            "--world", suite.SITE,
            "--scenario", str(suite.ROOT / suite.SCENARIO),
            "--sentence", case.mission_sentence,
            "--decision-sentence", case.sentence,
            "--mission-package", str(suite.ROOT / case.mission_package),
            "--checkpoint", str(template),  # unused under shared_post, validated as existing file
            "--llama-server", str(tmp_path / "srv"),
            "--planner-port", "9957",
            "--decision-port", "9957",
            "--decision-wire-v2",
            "--decision-session-wire-version", "2",
            "--mission-first-profile", policy.RETASK_EVENT_PROFILE_ID,
            demo.ASSUMED_SIM_FLAG, str(template),
            "--generate-live-evidence",
            "--contingency-scenario", str(suite.ROOT / case.schedule),
            "--inject-fault", "target_found",
            "--decision-cadence-s", "0",
            "--perception-tools",
            "--decision-tool-budget", "2",
            "--plan-only",
            "--output", str(out),
            *extra_flags,
        ]
        assert demo.main(argv, shared_post=post) == 0
        return json.loads((out / "result.json").read_text(encoding="utf-8"))

    srv = tmp_path / "srv"
    srv.write_text("#!/bin/sh\n")
    srv.chmod(0o700)

    gpu_result = run_plan_only("gpu_plan", ["--retask-deferred-gpu"])
    gpu_timing = gpu_result["contingency_scenario"]["decision_timing"]
    assert gpu_timing["mode"] == "retask_deferred_gpu"
    assert gpu_timing["decision_device"] == "gpu"
    assert gpu_timing["ticket_and_tool_cap_ms"] == policy.RETASK_DEFERRED_DECISION_MS

    cpu_result = run_plan_only("cpu_plan", ["--retask-cpu-decision", "--retask-deferred"])
    cpu_timing = cpu_result["contingency_scenario"]["decision_timing"]
    assert cpu_timing["mode"] == "retask_cpu_decision"
    assert cpu_timing["decision_device"] == "cpu"
    assert cpu_timing["ticket_and_tool_cap_ms"] == policy.RETASK_CPU_DECISION_MS


def _build_deferred_tick(boundary, monkeypatch, *, mode, tamper=False):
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

    turn_latencies = [42.0, 45.0, 118.0] if mode == "gpu" else [6000.0, 6000.0, 14000.0]
    latencies_by_req: dict[str, list[float]] = {}

    def model_backend(req):
        idx = req["perception"]["call_index"]
        latencies_by_req.setdefault(req["request_id"], []).append(turn_latencies[idx])
        if idx < 2:
            return json.dumps(dict(schema="x1.contingency.tool.v1", tool=("look", "target_status")[idx], args={},
                                   request_id=req["request_id"], call_index=idx))
        plan = recipe()
        if tamper:
            plan["steps"][0]["params"]["radius_m"] = 57
        return json.dumps(dict(schema="x1.contingency.decision.v1", request_id=req["request_id"],
                               event_id=req["event_id"], mission_id=req["state"]["mission_id"],
                               revision=req["state"]["revision"], action="retask", params={"plan": plan}))

    model_backend.x1_wire_version = 2
    model_backend.x1_task = AUTHORIZED_TASK
    model_backend.x1_pop_turn_latencies_ms = lambda rid: list(latencies_by_req.pop(rid, ()))

    def visible_ticket(f, req):
        preview = live.preview_visible_ticket(f, req, **{
            k: context[k] for k in ("custom_mode", "lifecycle", "route_owner", "native_available", "plan_digest")})
        if f.active_motion_index != 4:
            preview = replace(preview, installed_suffix_sha256=T0_SUFFIX)
        return preview

    def produce(f, req, r, *, offered=None, decision=None, source_only=False):
        if source_only:
            assert slot.prepared is None and slot.end is None
            return offered.build_motion_proof(live, decision, f)
        offer = preview_retask(live, f, req, r, offered=offered, **context)
        if decision is None or offer is None:
            return offer
        assert slot.stage_scoped(decision.plan, f.revision, offer)
        return offer.build_motion_proof(live, decision, f)

    def forecast(f, req, r, preview):
        return forecast_retask(live, f, req, r, preview,
                               **{k: context[k] for k in ("task", "route_slot", "executor_supported", "lifecycle")})

    mf_events, audit_rows, markers = [], [], []
    if mode == "gpu":
        mode_kwargs = dict(retask_deferred_gpu=True)
    elif mode == "cpu_device":
        mode_kwargs = dict(retask_cpu_decision=True, retask_deferred=True, decision_device="cpu")
    else:
        mode_kwargs = dict(retask_cpu_decision=True, retask_deferred=True)

    runtime = DecisionTick(
        live.builder.package, live.builder.profile, model_backend, None, markers.append, run_id="r",
        plan_digest=context["plan_digest"], now_ms=now, replace_remaining=slot.replace_remaining,
        mission_first_policy=live._visible_capability, mission_first_event=lambda row: mf_events.append(row) or True,
        audit=audit_rows.append, scoped_retask_task=AUTHORIZED_TASK, visible_wire=True, sitl_transport=True,
        tool_runner=ToolRunner(PerceptionSources(injected_target=lambda: held), clock_ms=now,
                               retask_cpu_decision=True, retask_deferred=True, max_calls=2,
                               total_ms=policy.RETASK_DEFERRED_DECISION_MS),
        **mode_kwargs,
    )
    return runtime, live, frame, report, visible_ticket, produce, forecast, slot, mf_events, audit_rows, markers


@pytest.mark.parametrize("mode,expected_device,expected_model_ms", [
    ("gpu", "gpu", 205.0),
    ("cpu_device", "cpu", 26000.0),
    ("cpu_legacy", None, None),
])
def test_deferred_tick_opens_holds_installs_and_audits_device(boundary, monkeypatch, mode, expected_device,
                                                              expected_model_ms):
    (runtime, live, frame, report, visible_ticket, produce, forecast,
     slot, mf_events, audit_rows, markers) = _build_deferred_tick(boundary, monkeypatch, mode=mode)
    t0 = replace(frame, active_motion_index=len(live.corridor.legs), retask_boundary=True)
    try:
        runtime.tick(t0, events=(("target_found", "fault"),),
                     observations=(("target", report["target_status"], "fault"),), step_boundary=True,
                     perception=report, visible_retask=produce, visible_ticket=visible_ticket,
                     visible_forecast=forecast, deferred_boundary=len(live.corridor.legs) + 1)
        assert runtime.pending_deferred and runtime.pending_retask is not None
        opened_request = runtime.pending[0]
        assert opened_request["deadline_ms"] == opened_request["state"]["events"][-1]["t_ms"] + policy.RETASK_DEFERRED_DECISION_MS
        runtime.future.result(timeout=5)
        # Held mid-leg before boundary.
        runtime.tick(t0, step_boundary=False, perception=report, visible_retask=produce)
        assert runtime.pending is not None and not runtime.recent_receipts
        # Installed at the boundary tick.
        runtime.tick(frame, step_boundary=True, perception=report, visible_retask=produce)
        assert runtime.recent_receipts[-1]["reason"] == "mission_plan_replaced"
        assert slot.installed_at(4) is not None

        receipts = [row for row in audit_rows if row.get("kind") == "receipt"]
        marker_receipts = [row for row in markers if row.get("message_type") == "scenario_decision_receipt"]
        verify_receipts(mf_events, receipts)
        verify_receipts(mf_events, marker_receipts)
        assert len(mf_events) == 1
        if expected_device is None:
            assert "decision_device" not in mf_events[0]
            assert "model_latency_ms" not in mf_events[0]
        else:
            assert mf_events[0]["decision_device"] == expected_device
            assert receipts[0]["decision_device"] == expected_device
            assert mf_events[0]["model_latency_ms"] == pytest.approx(expected_model_ms)
            assert receipts[0]["model_latency_ms"] == pytest.approx(expected_model_ms)
    finally:
        runtime.close()


def test_deferred_tick_gpu_rejects_tampered_plan_like_cpu(boundary, monkeypatch):
    (runtime, live, frame, report, visible_ticket, produce, forecast,
     slot, *_rest) = _build_deferred_tick(boundary, monkeypatch, mode="gpu", tamper=True)
    t0 = replace(frame, active_motion_index=len(live.corridor.legs), retask_boundary=True)
    try:
        runtime.tick(t0, events=(("target_found", "fault"),),
                     observations=(("target", report["target_status"], "fault"),), step_boundary=True,
                     perception=report, visible_retask=produce, visible_ticket=visible_ticket,
                     visible_forecast=forecast, deferred_boundary=len(live.corridor.legs) + 1)
        runtime.future.result(timeout=5)
        runtime.tick(frame, step_boundary=True, perception=report, visible_retask=produce)
        assert runtime.recent_receipts[-1]["reason"] == "visible_v2_candidate_mismatch"
        assert slot.installed_at(4) is None
    finally:
        runtime.close()


def test_suite_summary_and_case_record_split_by_decision_device_and_model_latency(tmp_path):
    from test_run_x1_closed_loop_suite import FAKE_RUNNER, decision_trace, fixture_flight

    case = suite.select_cases(["quiet-cadence"])[0]
    env = {**os.environ, "TMPDIR": str(tmp_path)}

    for label, cuda_device, deferred_gpu, turn_ms, expected_device in (
        ("gpu", 0, True, 88.5, "gpu"),
        ("cpu", None, False, 6120.0, "cpu"),
    ):
        root = tmp_path / label
        root.mkdir()
        trace = decision_trace()
        trace[2]["latency_ms"] = turn_ms
        trace[2]["decision_device"] = expected_device
        rows = "".join(json.dumps(row) + "\n" for row in trace)
        args = SimpleNamespace(case_budget_s=5, retries=0, slots=(7,), retry_interval_s=0.01,
                               plan_only=False, cuda_device=cuda_device, retask_deferred_gpu=deferred_gpu)
        record, failures = suite.run_case(
            case, args, root, env,
            command_factory=lambda spec, r=rows: [
                sys.executable, "-c", FAKE_RUNNER, str(spec), "once", json.dumps(fixture_flight()), r,
            ],
        )
        assert record["decision_device"] == expected_device
        assert record["attempts"][0]["decision_device"] == expected_device
        assert record["attempts"][0]["model_latency_ms"] == {
            "turns": [turn_ms], "count": 1, "total_ms": turn_ms, "max_ms": turn_ms,
        }
        summary = suite.summarize(root, [record], failures)
        assert summary["decision_device"] == expected_device
        assert summary["model_latency_ms"] == {
            "count": 1, "total_ms": turn_ms, "max_ms": turn_ms, "turns": [turn_ms],
        }
