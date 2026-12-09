from dataclasses import asdict, replace
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
from types import ModuleType, SimpleNamespace
from urllib.request import Request

import pytest

from multidetect.sim_teacher import x1_orin_emu as orin
from multidetect.sim_teacher import x1_scenario_decision as decision
from scripts import run_x1_closed_loop_suite as suite


USAGE = {"prompt_tokens": 20, "completion_tokens": 10, "prompt_tokens_details": {"cached_tokens": 15}}
TIMINGS = {"prompt_n": 5, "prompt_ms": 10, "predicted_n": 10, "predicted_ms": 200}


class Clock:
    now = 10.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def profile():
    return orin.Profile.load(suite.ORIN_PROFILE)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("charge,charged", [("computed", 5), ("full", 20)])
def test_pacing_uses_final_server_counts_for_both_formats(stream, charge, charged, profile):
    profile = orin.Profile.load(profile.path, prefill_charge=charge)
    clock, audit = Clock(), {}
    req = Request("http://127.0.0.1:1/v1/chat/completions", json.dumps({"stream": stream}).encode())
    if stream:
        frames = [
            {"choices": [{"delta": {"content": "dec"}}]},
            {"choices": [{"delta": {"content": "ision"}}]},
            {"choices": [], "usage": USAGE, "timings": TIMINGS},
        ]
        raw = b"".join(b"data: " + json.dumps(row).encode() + b"\n\n" for row in frames) + b"data: [DONE]\n\n"
    else:
        raw = json.dumps({"choices": [{"message": {"content": "decision"}}],
                          "usage": USAGE, "timings": TIMINGS}).encode()

    def response(request, *, timeout):
        if stream:
            assert json.loads(request.data)["stream_options"]["include_usage"] is True
        clock.sleep(.35)
        return io.BytesIO(raw)

    assert orin.paced_completion(req, timeout_s=3, profile=profile, audit=audit,
                                 clock=clock, sleep=clock.sleep, open_response=response) == "decision"
    assert audit["n_prompt_tokens"] == 20 and audit["n_prefill_computed_tokens"] == 5
    assert audit["n_decode_tokens"] == 10 and audit["pacing_complete"] is True
    assert audit["n_prefill_charged_tokens"] == charged
    assert audit["prefill_requested_delay_ms"] == pytest.approx(charged * 1000 / profile.prefill_tokens_per_s - 10)
    assert audit["prefill_ms"] == pytest.approx(charged * 1000 / profile.prefill_tokens_per_s)
    assert audit["prefill_actual_tokens_per_s"] == pytest.approx(profile.prefill_tokens_per_s)
    assert audit["prefill_charge"] == charge
    assert audit["prefix_cache_assumption"] == orin.PREFIX_CACHE_ASSUMPTION
    assert audit["decode_ms"] >= 10_000 / profile.decode_tokens_per_s - 1e-9
    assert audit["total_ms"] >= audit["prefill_ms"] + audit["decode_ms"]
    assert audit["orin_profile_sha256"] == profile.sha256


@pytest.mark.parametrize("charge", orin.PREFILL_CHARGES)
def test_no_delay_when_upstream_is_slower(profile, charge):
    profile = replace(profile, prefill_charge=charge)
    phases = orin.pace_plan(USAGE, {**TIMINGS, "prompt_ms": 1000, "predicted_ms": 1000}, profile)
    assert all(phase[-1] == 0 for phase in phases.values())


@pytest.mark.parametrize("evaluated", [0, 20])
def test_computed_zero_or_cache_miss_does_not_infer_a_cache_hit(profile, evaluated):
    # A reported prompt_n of 0 is not trusted: llama.cpp always evaluates >= 1 token, so bill the full prompt.
    prefill = orin.pace_plan(USAGE, {**TIMINGS, "prompt_n": evaluated}, profile)["prefill"]
    charged = evaluated if evaluated >= 1 else 20
    assert prefill[:3] == (20, evaluated, charged)
    assert prefill[-1] == pytest.approx(max(0, charged / profile.prefill_tokens_per_s - .01))


@pytest.mark.parametrize("usage,timing", [(None, TIMINGS), (USAGE, None),
    ({**USAGE, "completion_tokens": 11}, TIMINGS), (USAGE, {**TIMINGS, "prompt_ms": float("nan")}),
    (USAGE, {**TIMINGS, "prompt_n": 21}), (USAGE, {k: v for k, v in TIMINGS.items() if k != "prompt_n"})])
def test_bad_counts_or_timing_are_not_estimated(profile, usage, timing):
    with pytest.raises(ValueError):
        orin.pace_plan(usage, timing, profile)


def test_pacing_timeout_records_partial_latency_and_hides_reply(profile):
    clock, audit = Clock(), {}
    req = Request("http://127.0.0.1:1/v1/chat/completions", b"{}")
    raw = json.dumps({"choices": [{"message": {"content": "decision"}}],
                      "usage": USAGE, "timings": TIMINGS}).encode()
    with pytest.raises(TimeoutError, match="existing HTTP deadline"):
        orin.paced_completion(req, timeout_s=.1, profile=profile, audit=audit,
                              clock=clock, sleep=clock.sleep, open_response=lambda *a, **kw: io.BytesIO(raw))
    assert audit["pacing_complete"] is False
    assert audit["upstream_output"] == "decision"  # audit only; the decision path still gets the timeout, not the reply
    assert audit["total_ms"] == pytest.approx(100)
    assert audit["n_prompt_tokens"] == 20
    assert audit["prefill_charge"] == "computed" and audit["n_prefill_charged_tokens"] == 5


@pytest.mark.parametrize("stdout,stderr,rc,verdict", [
    ("GPU-1, 42, 3336\n", "", 0, True),
    ("GPU-1, 42, 3337\n", "", 0, False),
    ("GPU-1, 43, 1500\n", "", 0, False),
    ("GPU-1, 42, [N/A]\n", "", 0, False),
    ("GPU-1, 42, 1500\nGPU-2, 42, 1500\n", "", 0, False),
    ("GPU-1, 42, 0\n", "", 0, False),
    ("GPU-1, 42, 1500\n", "driver error", 1, False),
    ("", "", 0, False),
    ("malformed", "", 0, False),
])
def test_memory_check_fails_closed(stdout, stderr, rc, verdict):
    result = orin.verify_gpu_memory(42, run=lambda *a, **kw: subprocess.CompletedProcess(a, rc, stdout, stderr))
    assert result["passed"] is verdict
    assert ("error" in result) is not verdict


@pytest.mark.parametrize("failure", [FileNotFoundError(), subprocess.TimeoutExpired("nvidia-smi", 5)])
def test_missing_or_timed_out_smi_fails_closed(failure):
    def run(*args, **kwargs):
        raise failure

    assert not orin.verify_gpu_memory(42, run=run)["passed"]


def test_profile_provenance_and_custom_rates(tmp_path, profile):
    cfg = json.loads(suite.ORIN_PROFILE.read_bytes())
    assert cfg["prefill"]["status"] == "to_be_calibrated_on_device"
    assert cfg["decode"]["formula"] and cfg["decode"]["q4_k_m_projected_file_bytes"] < cfg["decode"]["q5_k_m_file_bytes"]
    assert profile.source_sha256 == profile.sha256 == hashlib.sha256(suite.ORIN_PROFILE.read_bytes()).hexdigest()
    assert profile.prefill_charge == cfg["prefill_charge"] == "computed"
    assert cfg["prefix_cache_assumption"] == orin.PREFIX_CACHE_ASSUMPTION
    full = orin.Profile.load(profile.path, prefill_charge="full")
    assert full.prefill_charge == "full" and full.sha256 != profile.sha256
    assert full.source_sha256 == profile.sha256
    assert orin.Profile.load(profile.path, prefill_charge="computed") == profile
    cfg["decode"].update(tokens_per_s=23, source="bench receipt", status="measured")
    path = tmp_path / "measured.json"
    path.write_text(json.dumps(cfg))
    assert orin.Profile.load(path).decode_tokens_per_s == 23
    cfg["prefill_charge"] = "full"
    path.write_text(json.dumps(cfg))
    custom = orin.Profile.load(path)
    assert custom.prefill_charge == "full" and custom.sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
    cfg["prefill"]["source"] = ""
    path.write_text(json.dumps(cfg))
    with pytest.raises(ValueError, match="source"):
        orin.Profile.load(path)


@pytest.mark.parametrize("field,value", [("prefill_charge", "estimated"), ("prefill_charge", None),
                                          ("prefix_cache_assumption", "confirmed")])
def test_invalid_profile_provenance_is_rejected(tmp_path, field, value):
    cfg = json.loads(suite.ORIN_PROFILE.read_bytes())
    path = tmp_path / "invalid.json"
    path.write_text(json.dumps({**cfg, field: value}))
    with pytest.raises(SystemExit) as exc:
        suite.parse_args([*suite_argv(), "--cuda-device", "0", "--decision-device", "orin-emu",
                          "--orin-profile", str(path)])
    assert exc.value.code == 2
    with pytest.raises(ValueError, match=field):
        orin.Profile.load(path)


def suite_argv():
    return ["--list-cases", "--wire-v2", "--case", suite.assumptions.RETASK_EVENT_CASE, "--retask-deferred-gpu"]


def test_cli_opt_in_preserves_existing_controls():
    baseline = ["--list-cases", "--wire-v2", "--case", suite.assumptions.RETASK_EVENT_CASE]
    assert suite.parse_args(baseline)[0].llama_server == suite.LLAMA
    gpu = [*suite_argv(), "--cuda-device", "0"]
    assert suite.parse_args(gpu)[0].orin_profile is None
    selected, _ = suite.parse_args([*gpu, "--decision-device", "orin-emu"])
    assert selected.orin_profile == suite.ORIN_PROFILE and selected.prefill_charge == "computed"
    assert selected.llama_server == suite.ORIN_LLAMA
    for charge in orin.PREFILL_CHARGES:
        selected, _ = suite.parse_args([*gpu, "--decision-device", "orin-emu", "--prefill-charge", charge])
        assert selected.prefill_charge == charge
    with pytest.raises(SystemExit) as exc:
        suite.parse_args([*gpu, "--decision-device", "orin-emu", "--prefill-charge", "estimated"])
    assert exc.value.code == 2
    with pytest.raises(SystemExit) as exc:
        suite.parse_args([*gpu, "--prefill-charge", "full"])
    assert exc.value.code == 2


@pytest.mark.parametrize("args", [
    ["--decision-device", "orin-emu"],
    ["--decision-device", "orin-emu", "--cuda-device", "0"],
    ["--orin-profile", "/tmp/custom-orin.json"],
    ["--prefill-charge", "full"],
    ["--retask-cpu-decision", "--decision-device", "orin-emu", "--cuda-device", "0"],
])
def test_cli_rejects_incomplete_or_conflicting_modes(args):
    baseline = ["--list-cases", "--wire-v2", "--case", suite.assumptions.RETASK_EVENT_CASE]
    with pytest.raises(SystemExit) as exc:
        suite.parse_args([*baseline, *args])
    assert exc.value.code == 2


@pytest.mark.parametrize("basis", [None, orin.UNBOUND_GOAL_BASIS])
def test_launch_fails_closed_and_records_actual_model_hash(tmp_path, monkeypatch, profile, basis):
    path = tmp_path / orin.CHECKPOINT_NAME
    path.write_bytes(b"GGUF model")
    path.with_name(orin.MMPROJ_NAME).write_bytes(b"GGUF projector")
    args = SimpleNamespace(port=1, checkpoint=path, llama_server=Path("/unused/llama-server"),
                           cuda_device=0, orin_profile=profile.path, startup_timeout_s=1, orin_emu_basis=basis,
                           prefill_charge="full" if basis is None else None, retask_deferred_gpu=basis is None)
    process = SimpleNamespace(pid=42, poll=lambda: None)
    monkeypatch.setattr(suite.socket, "socket", lambda: _FakeSocket())
    monkeypatch.setattr(suite.subprocess, "Popen", lambda *a, **kw: process)
    monkeypatch.setattr(suite, "local_json", lambda *a, **kw: {"status": "ok"})
    monkeypatch.setattr(orin, "verify_gpu_memory", lambda pid: {"pid": pid, "passed": False, "error": "unavailable"})
    stopped = []
    monkeypatch.setattr(suite, "terminate_owned", lambda proc: stopped.append(proc) or -15)
    with pytest.raises(RuntimeError, match="after_model_load"):
        with suite.Server(args, tmp_path):
            pytest.fail("a failed memory check must never admit a worker")
    receipt = json.loads((tmp_path / "orin-emu.json").read_bytes())
    assert receipt["basis"] == (basis or "ASSUMED_SIM") and receipt.get("orin_emu_basis") == basis
    assert receipt["admission"] == "failed_closed" and receipt["memory_checks"][0]["stage"] == "after_model_load"
    assert receipt["checkpoint"]["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert receipt["checkpoint"]["bytes"] == path.stat().st_size
    effective = orin.Profile.load(profile.path, prefill_charge=args.prefill_charge)
    assert receipt["profile"]["sha256"] == effective.sha256
    assert receipt["profile"]["source_sha256"] == profile.sha256
    assert receipt["prefill_charge"] == effective.prefill_charge
    assert receipt["prefix_cache_assumption"] == orin.PREFIX_CACHE_ASSUMPTION
    assert receipt["open_timing"] == ("remaining_route_window" if basis is None else None)
    summary = suite.summarize(tmp_path, [], [], "over cap", orin_emu_basis=basis)
    assert summary["decision_device"] == orin.DEVICE
    for key, value in effective.provenance().items():
        assert summary[key] == receipt[key] == value
        assert f"{key}: {value}" in (tmp_path / "summary.md").read_text()
    assert summary["open_timing"] == receipt["open_timing"]
    assert stopped == [process]


class _FakeSocket:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def bind(self, addr):
        pass

    def setsockopt(self, *args):
        pass


def test_backend_records_orin_device_and_timing_without_affecting_control(monkeypatch, profile):
    rows = []
    monkeypatch.setattr(decision, "render_x1_request", lambda **kwargs: SimpleNamespace(user_content="survey"))
    raw = json.dumps({"choices": [{"message": {"content": "answer"}}]}).encode()
    monkeypatch.setattr(decision, "urlopen", lambda *a, **k: io.BytesIO(raw))
    monkeypatch.setattr(orin, "paced_completion", lambda *a, audit, **k: audit.update(
        prefill_ms=50, decode_ms=100, total_ms=150, n_prompt_tokens=2, n_decode_tokens=2) or "paced")
    assert decision.llama_decisions(1, "survey", audit=rows.append)({"request_id": "control"}) == "answer"
    assert "prefill_ms" not in rows[-1] and "decision_device" not in rows[-1]
    assert decision.llama_decisions(1, "survey", audit=rows.append, orin_emu=profile)({"request_id": "orin"}) == "paced"
    assert rows[-2]["decision_device"] == rows[-1]["decision_device"] == "orin-emu"
    for row in rows[-2:]:
        for key, value in profile.provenance().items():
            assert row[key] == value
    assert rows[-1]["kind"] == "turn_result" and rows[-1]["total_ms"] == 150
    assert rows[-1]["n_prompt_tokens"] == rows[-1]["n_decode_tokens"] == 2
    with pytest.raises(ValueError, match="requires a GPU"):
        decision.llama_decisions(1, "survey", orin_emu=profile, retask_cpu_decision=True)


def test_rq2t_changes_only_model_messages_and_expands_against_original_ticket(monkeypatch, profile):
    observed, audit = [], []
    request = {"request_id": "original", "event_id": 2, "actions": ["return"],
               "state": {"mission_id": "mission", "revision": 7}}

    def compact_user(user):
        assert user == {"task": "survey", "request": request}
        return '{"request":{"actions":["return"]}}'

    def complete(http, **_):
        observed.append(json.loads(http.data))
        return '{"a":"return"}'

    monkeypatch.setattr(orin, "paced_completion", complete)
    common = dict(audit=audit.append, orin_emu=profile, compact_output=True, constrained_json=True)
    post = decision.llama_decisions(1, "survey", **common)
    compact_post = decision.llama_decisions(1, "survey", **common, rq2t_prompt=("static", compact_user))
    assert post(request) == compact_post(request) == '{"a":"return"}'
    assert observed[1]["messages"] == [
        {"role": "system", "content": "static"},
        {"role": "user", "content": '{"request":{"actions":["return"]}}'},
    ]
    assert {k: v for k, v in observed[0].items() if k != "messages"} == {
        k: v for k, v in observed[1].items() if k != "messages"}
    assert audit[2]["request"] == request and audit[2]["request_format"] == "rq2t"
    assert audit[1]["expanded_decision"] == audit[3]["expanded_decision"] == {
        "schema": "x1.contingency.decision.v1", "request_id": "original", "event_id": 2,
        "mission_id": "mission", "revision": 7, "action": "return", "params": {},
    }


def test_deferred_orin_failure_audits_charge_and_open_timing_on_both_turn_rows(monkeypatch, profile):
    rows = []
    full = orin.Profile.load(profile.path, prefill_charge="full")
    monkeypatch.setattr(decision, "render_x1_request", lambda **kwargs: SimpleNamespace(user_content="survey"))
    monkeypatch.setattr(decision.time, "monotonic_ns", lambda: 1_000_000_000)

    def fails(*args, **kwargs):
        raise TimeoutError("fixture timeout")

    monkeypatch.setattr(orin, "paced_completion", fails)
    post = decision.llama_decisions(1, "survey", audit=rows.append, orin_emu=full, retask_deferred_gpu=True)
    with pytest.raises(TimeoutError, match="fixture timeout"):
        post({"request_id": "orin", "deadline_ms": 2000})
    assert [row["kind"] for row in rows] == ["turn_sent", "turn_result"]
    for row in rows:
        assert row["open_timing"] == "remaining_route_window"
        for key, value in full.provenance().items():
            assert row[key] == value
    assert rows[-1]["backend_error"]["type"] == "TimeoutError" and rows[-1]["model_output"] is None


GOAL_ORIN = ["--goal-mode", "--decision-device", "orin-emu", "--cuda-device", "0"]
GOAL_SCENARIOS = [("target_lost", "occlusion"), ("wind_step", "weather"), ("no_fly", "nofly")]


def test_goal_orin_cli_scopes_rq2t_and_passes_shared_package_to_worker(tmp_path):
    package = tmp_path / "rq1"
    package.mkdir()
    for name in suite.RQ2T_FILES:
        (package / name).touch()
    cli = ["--list-cases", "--case", "target_lost", *GOAL_ORIN, "--decision-rq2t-prep", str(tmp_path)]
    with pytest.raises(SystemExit) as exc:
        suite.parse_args(cli)
    assert exc.value.code == 2
    args, _ = suite.parse_args([*cli, "--decision-compact-output"])
    args.output = tmp_path / "flight"
    assert suite.process_environment(args)["PYTHONPATH"].split(suite.os.pathsep)[-1] == str(tmp_path)
    with pytest.raises(SystemExit) as exc:
        suite.parse_args([*cli, "--decision-compact-output", "--plan-only"])
    assert exc.value.code == 2


@pytest.mark.parametrize("fault,scenario", GOAL_SCENARIOS)
def test_goal_orin_cli_admits_only_selected_unbound_case(fault, scenario):
    args, cases = suite.parse_args(["--list-cases", "--case", fault, *GOAL_ORIN])
    assert args.orin_profile == suite.ORIN_PROFILE
    assert args.orin_emu_basis == "simulated_throttle_estimated_rates_not_assumed_sim_bound"
    assert [(case.id, case.fault, case.assumed, case.assumed_bounds) for case in cases] == [
        (fault, fault, False, None)]
    assert Path(cases[0].schedule).name == f"x1-goal-{scenario}-faults-v1.json"


@pytest.mark.parametrize("argv", [
    ["--case", "target_lost", *GOAL_ORIN[1:]],
    ["--case", "target_lost", "--goal-mode", "--cuda-device", "0"],
    ["--case", "target_lost", *GOAL_ORIN[:-2]],
    ["--case", "target_lost", *GOAL_ORIN, "--wire-v2"],
    ["--case", "target_lost", *GOAL_ORIN, "--mission-first"],
    ["--case", "target_lost", *GOAL_ORIN, "--retask-cpu-decision"],
    ["--case", "target_lost", "--case", "no_fly", *GOAL_ORIN],
    ["--case", "ramped-wind", *GOAL_ORIN],
    ["--case", "ramped-wind", *GOAL_ORIN[1:]],
    ["--case", "corridor-dogleg", "--wire-v2", *GOAL_ORIN[1:]],
    ["--case", suite.assumptions.RETASK_EVENT_CASE, "--wire-v2", *GOAL_ORIN[1:]],
    GOAL_ORIN,
])
# goal-sitl branch: --goal-mode on bound ASSUMED cases (long-range-wind, evidence-follow) is the branch's own goal-mode path,
# kept by tests/test_goal_orin_integration.py::test_goal_tip_keeps_*; main's rejection of those two argvs does not apply here.
def test_goal_orin_cli_rejects_unscoped_and_bound_modes(argv):
    with pytest.raises(SystemExit) as exc:
        suite.parse_args(["--list-cases", *argv])
    assert exc.value.code == 2


def test_empty_allowlist_retires_relaxed_admission(monkeypatch):
    monkeypatch.setattr(orin, "UNBOUND_GOAL_CASES", {})
    with pytest.raises(SystemExit) as exc:
        suite.parse_args(["--list-cases", "--case", "target_lost", *GOAL_ORIN])
    assert exc.value.code == 2


@pytest.mark.parametrize("fault,scenario", GOAL_SCENARIOS)
@pytest.mark.parametrize("cap_status", ["pass", "over", "missing", "wrong_scope", "wrong_charge", "rq2t"])
def test_goal_orin_worker_uses_goal_flags_and_fails_closed(profile, tmp_path, monkeypatch, fault, scenario, cap_status):
    from scripts import run_x1_autonomy_demo as demo
    from scripts.realworld import x1_site_evidence

    args, cases = suite.parse_args(["--list-cases", "--case", fault, *GOAL_ORIN])
    args.checkpoint = tmp_path / orin.CHECKPOINT_NAME
    suiteroot = tmp_path / "run"
    attempt = suiteroot / fault / "attempt-01"
    attempt.mkdir(parents=True)
    inventory = tmp_path / "inventory.json"
    inventory.write_text('{}')
    args.site_inventory = inventory
    codec = None
    if cap_status == "rq2t":
        args.decision_rq2t_prep = tmp_path
        args.decision_compact_output = True
        package = tmp_path / "rq1"
        package.mkdir()
        for name in suite.RQ2T_FILES:
            (package / name).touch()
        codec = ModuleType("rq1")
        codec.compact_req_v2t = SimpleNamespace(__file__=package / "compact_req_v2t.py",
                                               RQ2T_SYSTEM="static", compact_user=json.dumps)
        monkeypatch.setitem(sys.modules, "rq1", codec)
    spec = {"case": asdict(cases[0]), "slot": 6, "attempt_dir": str(attempt), "args": {
        key: str(value) if isinstance(value, Path) else value for key, value in vars(args).items()}}
    spec = json.loads(json.dumps(spec))  # worker.json serializes tuple fields as lists
    receipt = {"admission": "passed", "profile": {"sha256": profile.sha256},
               "basis": "ASSUMED_SIM" if cap_status == "wrong_scope" else orin.UNBOUND_GOAL_BASIS,
               "checkpoint": {"path": str(args.checkpoint)}, "memory_checks": [{"pid": 42}],
               **suite.orin_run_fields(profile, retask_deferred_gpu=False)}
    if cap_status == "wrong_charge":
        receipt["prefill_charge"] = "full"  # Reject even when the admitted profile hash is present.
    suite.write_json(suiteroot / "orin-emu.json", receipt)
    calls = []

    def fake_demo(argv, *, shared_post, orin_emu, orin_emu_goal_case, rq2t_prompt=None):
        assert orin_emu == profile and orin_emu_goal_case == fault
        if codec is not None:
            assert rq2t_prompt == ("static", json.dumps) and "--decision-compact-output" in argv
        else:
            assert rq2t_prompt is None
        assert argv[argv.index("--goal-scenario") + 1] == scenario
        assert argv[argv.index("--inject-fault") + 1] == fault
        assert "--goal-mode" in argv and "--assumed-sim-bounds" not in argv
        assert "--decision-wire-v2" not in argv and "--retask-deferred-gpu" not in argv
        if fault == "wind_step":
            assert "--wind-airspeed-plugin" in argv
        calls.append(argv)
        output = Path(argv[argv.index("--output") + 1])
        output.mkdir()
        (output / "result.json").write_text('{}')
        return 0

    monkeypatch.setattr(demo, "main", fake_demo)
    monkeypatch.setattr(x1_site_evidence, "write_bounds", lambda *_: None)
    memory = {"pid": 42, "passed": cap_status in ("pass", "rq2t"), "error": cap_status}
    monkeypatch.setattr(orin, "verify_gpu_memory", lambda pid: memory if pid == 42 else pytest.fail("wrong PID"))
    if cap_status in ("wrong_scope", "wrong_charge"):
        with pytest.raises(ValueError, match="admitted server and profile"):
            suite.run_worker(spec)
        assert not calls
        return
    if memory["passed"]:
        assert suite.run_worker(spec) == 0
        assert len(calls) == 2 and "--decision-audit" in calls[-1]
    else:
        with pytest.raises(RuntimeError, match="failed after planner"):
            suite.run_worker(spec)
        assert len(calls) == 1 and "--plan-only" in calls[0]
    after_planner = suite.read_json(attempt / "orin-emu-after-planner.json")
    assert after_planner["passed"] is memory["passed"]
    assert after_planner["orin_emu_basis"] == orin.UNBOUND_GOAL_BASIS
    assert after_planner["prefill_charge"] == "computed"
    assert after_planner["prefix_cache_assumption"] == orin.PREFIX_CACHE_ASSUMPTION
    if codec is not None:
        encoder = suite.read_json(attempt / "rq2t-encoder.json")
        assert encoder["path"] == str(package)
        assert encoder["system_sha256"] == hashlib.sha256(b"static").hexdigest()
        assert encoder["source_sha256"] == {name: hashlib.sha256(b"").hexdigest() for name in suite.RQ2T_FILES}


def test_goal_orin_bound_worker_cannot_use_unbound_receipt(tmp_path):
    args, cases = suite.parse_args(["--list-cases", "--case", "target_lost", *GOAL_ORIN])
    for bounds in (dict(assumed=True), dict(assumed_bounds="bounds.json")):
        spec = {"case": {**asdict(cases[0]), **bounds}, "args": vars(args), "attempt_dir": str(tmp_path)}
        with pytest.raises(ValueError, match="explicit unbound Orin admission"):
            suite.run_worker(spec)


def test_goal_orin_error_summary_keeps_label(tmp_path):
    summary = suite.summarize(tmp_path, [], [], "over cap", orin_emu_basis=orin.UNBOUND_GOAL_BASIS)
    assert summary["decision_device"] == orin.DEVICE and summary["error"] == "over cap"
    assert suite.read_json(tmp_path / "summary.json")["orin_emu_basis"] == orin.UNBOUND_GOAL_BASIS
    assert orin.UNBOUND_GOAL_BASIS in (tmp_path / "summary.md").read_text()
