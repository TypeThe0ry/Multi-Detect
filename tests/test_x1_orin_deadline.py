"""orin-emu relaxes the event deadline (SITL-only); the default 3 s and the 2.5 s HTTP timeout stay as they are."""
import json
from types import SimpleNamespace

import pytest
from test_x1_contingency import PROFILE, mission_and_executor, Vehicle
from test_x1_fl17_cpu_decision import executor, request

from multidetect.autonomy.airframe_profile import load_airframe_profile
from multidetect.autonomy.x1_contingency_executor import MAX_DECISION_AGE_MS, X1ContingencyExecutor, X1Envelope
from multidetect.autonomy.x1_sitl_policy import ORIN_EMU_DECISION_MS
from multidetect.sim_teacher import x1_orin_emu as orin
from multidetect.sim_teacher import x1_scenario_decision as decision


def _executor(**kw):
    pkg, mission = mission_and_executor()
    return X1ContingencyExecutor(mission, Vehicle(), pkg, X1Envelope(load_airframe_profile(PROFILE)),
                                 claim_native=lambda: True, **kw)


def _request(ctl, event_t=900):
    snapshot = {"schema": "x1.contingency.state.v1", "mission_id": "x1-demo", "revision": 1, "t_ms": 1000,
                "latest_event_id": 4, "telemetry": {}, "events": [{"id": 4, "t_ms": event_t}]}
    return ctl.open_request(snapshot, run_id="t", hold_refs=())


def test_default_deadline_is_unchanged_and_orin_emu_relaxes_only_event_tickets():
    assert MAX_DECISION_AGE_MS == 3000 and ORIN_EMU_DECISION_MS == 12_000
    assert _request(_executor())["deadline_ms"] == 900 + 3000
    assert _request(_executor(orin_emu_decision=True))["deadline_ms"] == 900 + ORIN_EMU_DECISION_MS


def test_orin_emu_deadline_applies_to_every_action_not_only_return():
    ctl = _executor(orin_emu_decision=True)
    _request(ctl)
    ticket = ctl._ticket
    assert ticket.deadline_ms == ticket.standard_deadline_ms == 900 + ORIN_EMU_DECISION_MS
    default = _executor()
    _request(default)
    assert default._ticket.deadline_ms == default._ticket.standard_deadline_ms == 3900


def test_orin_emu_deadline_excludes_the_cpu_decision_budgets():
    with pytest.raises(ValueError, match="orin-emu"):
        _executor(orin_emu_decision=True, fl17_cpu_decision=True)


def test_orin_emu_http_timeout_follows_the_ticket_and_default_stays_2_5_s(monkeypatch):
    profile = orin.Profile.load("configs/simulation/orin-emu-throughput-v1.json")
    seen = []

    def paced(req, **kw):
        seen.append(kw["timeout_s"])
        return "{}"

    monkeypatch.setattr(orin, "paced_completion", paced)
    monkeypatch.setattr(decision, "render_x1_request", lambda **kw: SimpleNamespace(user_content="u"))
    import time

    now_ms = time.monotonic_ns() // 1_000_000
    backend = decision.llama_decisions(1, "task", orin_emu=profile)
    backend({"request_id": "r", "event_id": 1, "deadline_ms": now_ms + ORIN_EMU_DECISION_MS})
    assert 11.0 < seen[0] <= ORIN_EMU_DECISION_MS / 1000 - 0.25 + 0.01

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n):
            return json.dumps({"choices": [{"message": {"content": "{}"}}]}).encode()

    opened = []
    monkeypatch.setattr(decision, "urlopen", lambda req, timeout: opened.append(timeout) or _Resp())
    plain = decision.llama_decisions(1, "task")
    plain({"request_id": "r", "event_id": 1, "deadline_ms": now_ms + 3000})
    assert opened == [2.5]


def test_deadline_report_counts_turns_that_would_also_fit_3_s(tmp_path):
    from scripts.run_x1_autonomy_demo import orin_deadline_report

    audit = tmp_path / "decisions.jsonl"
    rows = [{"kind": "turn_sent"}, {"kind": "turn_result", "latency_ms": 2200.0, "backend_error": None},
            {"kind": "turn_result", "latency_ms": 9400.0, "backend_error": None},
            {"kind": "turn_result", "latency_ms": 2500.0, "backend_error": {"type": "TimeoutError"}}]
    audit.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    report = orin_deadline_report(audit)
    assert report["turns"] == 3 and report["within_standard_deadline"] == 1
    assert report["within_standard_ratio"] == pytest.approx(1 / 3)
    assert report["max_latency_ms"] == 9400.0 and report["orin_deadline_relaxed"] is True
    assert orin_deadline_report(tmp_path / "missing.jsonl") is None


def test_orin_emu_tool_window_is_extended_only_with_the_orin_flag():
    from multidetect.autonomy.x1_perception_tools import PerceptionSources, ToolProtocolError, ToolRunner

    with pytest.raises(ValueError):
        ToolRunner(PerceptionSources(), max_calls=1, total_ms=ORIN_EMU_DECISION_MS)  # default window stays <= 3 s
    with pytest.raises(ValueError):
        ToolRunner(PerceptionSources(), max_calls=1, total_ms=ORIN_EMU_DECISION_MS, orin_emu_decision=True,
                   fl17_cpu_decision=True)

    def run(enabled):
        clock = [1000]
        loop = ToolRunner(PerceptionSources(), max_calls=1, total_ms=ORIN_EMU_DECISION_MS if enabled else 2500,
                          orin_emu_decision=enabled, clock_ms=lambda: clock[0])
        req = {**request(), "deadline_ms": 13_000}

        def respond(turn):
            clock[0] = 10_500  # 9.5 s of paced Orin decode
            return json.dumps(dict(schema=executor.DECISION_SCHEMA, request_id=turn["request_id"],
                                   event_id=turn["event_id"], mission_id=turn["state"]["mission_id"],
                                   revision=turn["state"]["revision"], action="return", params={}))

        return loop.run(req, respond, 13_000)

    assert json.loads(run(True))["action"] == "return"
    with pytest.raises(ToolProtocolError, match="window_timeout"):
        run(False)
