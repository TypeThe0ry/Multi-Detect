import hashlib
import io
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
from urllib.request import Request

import pytest

from multidetect.sim_teacher import x1_orin_emu as orin
from multidetect.sim_teacher import x1_scenario_decision as decision
from scripts import run_x1_closed_loop_suite as suite


USAGE = {"prompt_tokens": 20, "completion_tokens": 10, "prompt_tokens_details": {"cached_tokens": 15}}
TIMINGS = {"prompt_n": 5, "prompt_ms": 100, "predicted_n": 10, "predicted_ms": 200}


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
def test_pacing_uses_final_server_counts_for_both_formats(stream, profile):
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
    assert audit["prefill_ms"] >= 20_000 / profile.prefill_tokens_per_s - 1e-9
    assert audit["decode_ms"] >= 10_000 / profile.decode_tokens_per_s - 1e-9
    assert audit["total_ms"] >= audit["prefill_ms"] + audit["decode_ms"]
    assert audit["orin_profile_sha256"] == profile.sha256


def test_no_delay_when_upstream_is_slower(profile):
    phases = orin.pace_plan(USAGE, {**TIMINGS, "prompt_ms": 1000, "predicted_ms": 1000}, profile)
    assert all(phase[-1] == 0 for phase in phases.values())


@pytest.mark.parametrize("usage,timing", [(None, TIMINGS), (USAGE, None),
    ({**USAGE, "completion_tokens": 11}, TIMINGS), (USAGE, {**TIMINGS, "prompt_ms": float("nan")})])
def test_bad_counts_or_timing_are_not_estimated(profile, usage, timing):
    with pytest.raises(ValueError):
        orin.pace_plan(usage, timing, profile)


def test_pacing_timeout_records_partial_latency_and_hides_reply(profile):
    clock, audit = Clock(), {}
    req = Request("http://127.0.0.1:1/v1/chat/completions", b"{}")
    raw = json.dumps({"choices": [{"message": {"content": "decision"}}],
                      "usage": USAGE, "timings": TIMINGS}).encode()
    with pytest.raises(TimeoutError, match="existing HTTP deadline"):
        orin.paced_completion(req, timeout_s=.25, profile=profile, audit=audit,
                              clock=clock, sleep=clock.sleep, open_response=lambda *a, **kw: io.BytesIO(raw))
    assert audit["pacing_complete"] is False
    assert audit["total_ms"] == pytest.approx(250)
    assert audit["n_prompt_tokens"] == 20 and audit["decode_added_delay_ms"] == 0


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
    assert profile.sha256 == hashlib.sha256(suite.ORIN_PROFILE.read_bytes()).hexdigest()
    cfg["decode"].update(tokens_per_s=23, source="bench receipt", status="measured")
    path = tmp_path / "measured.json"
    path.write_text(json.dumps(cfg))
    assert orin.Profile.load(path).decode_tokens_per_s == 23
    cfg["prefill"]["source"] = ""
    path.write_text(json.dumps(cfg))
    with pytest.raises(ValueError, match="source"):
        orin.Profile.load(path)


def suite_argv():
    mode = ["--goal-mode"] if '--goal-mode' in Path(suite.__file__).read_text() else ["--retask-deferred-gpu"]
    return ["--list-cases", "--wire-v2", "--case", suite.RETASK_EVENT_CASE if hasattr(suite, "RETASK_EVENT_CASE")
            else suite.assumptions.RETASK_EVENT_CASE, *mode]


def test_cli_opt_in_preserves_existing_controls():
    baseline = ["--list-cases", "--wire-v2", "--case", suite.assumptions.RETASK_EVENT_CASE]
    assert suite.parse_args(baseline)[0].llama_server == suite.LLAMA
    gpu = [*suite_argv(), "--cuda-device", "0"]
    assert suite.parse_args(gpu)[0].orin_profile is None
    selected, _ = suite.parse_args([*gpu, "--decision-device", "orin-emu"])
    assert selected.orin_profile == suite.ORIN_PROFILE
    assert selected.llama_server == suite.ORIN_LLAMA


@pytest.mark.parametrize("args", [
    ["--decision-device", "orin-emu"],
    ["--decision-device", "orin-emu", "--cuda-device", "0"],
    ["--orin-profile", "/tmp/custom-orin.json"],
    ["--retask-cpu-decision", "--decision-device", "orin-emu", "--cuda-device", "0"],
])
def test_cli_rejects_incomplete_or_conflicting_modes(args):
    baseline = ["--list-cases", "--wire-v2", "--case", suite.assumptions.RETASK_EVENT_CASE]
    with pytest.raises(SystemExit) as exc:
        suite.parse_args([*baseline, *args])
    assert exc.value.code == 2


def test_launch_fails_closed_and_records_actual_model_hash(tmp_path, monkeypatch, profile):
    path = tmp_path / orin.CHECKPOINT_NAME
    path.write_bytes(b"GGUF model")
    path.with_name(orin.MMPROJ_NAME).write_bytes(b"GGUF projector")
    args = SimpleNamespace(port=1, checkpoint=path, llama_server=Path("/unused/llama-server"),
                           cuda_device=0, orin_profile=profile.path, startup_timeout_s=1)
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
    assert receipt["admission"] == "failed_closed" and receipt["memory_checks"][0]["stage"] == "after_model_load"
    assert receipt["checkpoint"]["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert receipt["checkpoint"]["bytes"] == path.stat().st_size
    assert receipt["profile"]["sha256"] == profile.sha256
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
    assert rows[-1]["kind"] == "turn_result" and rows[-1]["total_ms"] == 150
    assert rows[-1]["n_prompt_tokens"] == rows[-1]["n_decode_tokens"] == 2
    with pytest.raises(ValueError, match="requires a GPU"):
        decision.llama_decisions(1, "survey", orin_emu=profile, retask_cpu_decision=True)
