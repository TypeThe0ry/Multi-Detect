import json
from copy import deepcopy

import pytest

from scripts import x1_closed_loop_harvest as harvest_module
from scripts import x1_gate_trend, x1_model_gate
from scripts.x1_mission_first_audit import passed, summarize_receipts, verify_receipts


@pytest.fixture
def relaxed_receipt():
    policy = dict(policy_id="x1-mission-first-continue-gaps-v1", template_sha256="a" * 64, scope_sha256="b" * 64)
    reason = "energy_or_reserve_limit"
    return dict(kind="receipt", run_id="run-1", request_id="request-1", action="continue", phase="cruise",
                mission_first_policy=policy, mission_first_evaluated=True, status="continued", reason="no_new_command",
                policy_reason="accepted_under_mission_first", mission_first_audit={
                    **policy, "legacy_first_veto": reason, "blocking_reasons": [], "hard": False,
                    "eligible_relaxations": [reason], "candidate_relaxations": [],
                    "relaxed": [{"code": reason, "evidence_codes": ["mf_energy_unknown"]}],
                    "evaluation": {"reasons": [{"level": "relax", "code": "mf_energy_unknown"}]},
                })


def test_harvest_policy_line_never_calls_legacy_oracle(relaxed_receipt, monkeypatch):
    def unexpected(*_):
        pytest.fail("mission-first entered the legacy oracle")

    monkeypatch.setattr(harvest_module, "_oracle", unexpected)
    rows, metrics = harvest_module.harvest([relaxed_receipt], case_id="corridor-dogleg", attempt=1,
                                          mission_first=True, mission_first_events=[deepcopy(relaxed_receipt)])
    assert rows == [] and metrics["receipts"] == 1 and metrics["turns_sent"] == 0
    audit = metrics["policy_audit"]
    group = next(row for row in audit["groups"] if row["reason"] == "energy_or_reserve_limit")
    assert (group["eligible"], group["candidate"], group["admitted"], group["blocked"],
            group["evidence_missing"]) == (1, 1, 1, 0, 1)
    assert audit["matched"] == audit["relaxations"] == 1 and passed(audit)
    rows, unexpected_metrics = harvest_module.harvest([relaxed_receipt], case_id="corridor-dogleg", attempt=1)
    assert rows == [] and not passed(unexpected_metrics["policy_audit"])


@pytest.mark.parametrize("damage", ["missing", "duplicate", "different-action", "edited", "duplicate-reason",
                                    "missing-audit", "hard", "keep"])
def test_policy_gate_rejects_missing_duplicate_and_illegal_admissions(relaxed_receipt, damage):
    trace, events = [relaxed_receipt], [deepcopy(relaxed_receipt)]
    if damage == "missing":
        events.clear()
    elif damage == "duplicate":
        events.append(deepcopy(events[0]))
    elif damage == "different-action":
        other = dict(events[0], action="return")
        events.append(other)
        trace.append(other)
    elif damage == "edited":
        events[0]["phase"] = "transition"
    else:
        audit = relaxed_receipt["mission_first_audit"]
        if damage == "duplicate-reason":
            audit["relaxed"].append(audit["relaxed"][0])
        elif damage == "missing-audit":
            del relaxed_receipt["mission_first_audit"]
        elif damage == "hard":
            audit["hard"] = True
        else:
            audit["evaluation"]["reasons"].append({"level": "keep", "code": "mf_unbound_proof"})
        events[:] = deepcopy(trace)
    stats = summarize_receipts(trace, case_id="corridor-dogleg", policy_enabled=True, events=events)
    assert not passed(stats)
    if damage in {"hard", "keep"}:
        assert stats["illegal_admissions"] == 1
    else:
        assert stats["matched"] == 0 and stats["audit_errors"] > 0
    summary = {"cases": [{"case": {"id": "corridor-dogleg"}, "status": "pass", "attempts": [{"attempt": 1}]}],
               "policy_audit": [{"case_id": "corridor-dogleg", "attempt": 1, **stats}]}
    checks, _ = x1_model_gate.evaluate_policy(summary, enabled=True)
    assert not checks["audit_coverage"]
    checks, _ = x1_model_gate.evaluate_policy({**summary, "policy_audit": []}, enabled=True)
    assert not checks["dogleg_policy_samples"]


def test_dedupe_includes_run_identity(relaxed_receipt):
    other = dict(relaxed_receipt, run_id="run-2")
    stats = summarize_receipts([relaxed_receipt, other], case_id="corridor-dogleg", policy_enabled=True,
                               events=[deepcopy(relaxed_receipt), deepcopy(other)])
    assert stats["matched"] == stats["relaxations"] == 2 and passed(stats)


def test_blocked_candidate_is_not_counted_as_admission(relaxed_receipt):
    row = relaxed_receipt
    del row["policy_reason"]
    row.update(status="executor_failed", reason="dispatch_exception")
    audit = row["mission_first_audit"]
    audit.update(candidate_relaxations=audit["relaxed"], relaxed=[], blocking_reasons=["dispatch_exception"])
    stats = summarize_receipts([row], case_id="corridor-dogleg", policy_enabled=True, events=[deepcopy(row)])
    group = next(g for g in stats["groups"] if g["reason"] == "energy_or_reserve_limit")
    assert passed(stats) and stats["relaxations"] == 0
    assert (group["eligible"], group["candidate"], group["admitted"], group["blocked"]) == (1, 1, 0, 1)


def test_trend_reports_distinct_lines_and_hashes(tmp_path, relaxed_receipt):
    for label, enabled, trace in (("old", False, []), ("policy", True, [relaxed_receipt])):
        directory = tmp_path / label
        directory.mkdir()
        stats = summarize_receipts(trace, case_id="corridor-dogleg", policy_enabled=enabled,
                                   events=deepcopy(trace) if enabled else None)
        (directory / "gate.json").write_text(json.dumps({"label": label, "policy_line": stats["line"],
            "policy_audit": [{"case_id": "corridor-dogleg", "attempt": 1, **stats}]}), encoding="utf-8")
    text = x1_gate_trend.markdown(x1_gate_trend.load_gates([tmp_path / "old", tmp_path / "policy"]))
    legacy, policy = text.split("### legacy")[1].split("### mission-first")
    assert "| old | corridor-dogleg | 1 | 0 | 无放宽样本 | 0 | 0 |" in legacy
    assert "| policy | corridor-dogleg | 1 | 1 | 1/1 | 0 | 0 |" in policy
    assert f"| {'a' * 64} | {'b' * 64} | corridor-dogleg | continue | cruise | energy_or_reserve_limit |" in policy


def test_collector_metadata_does_not_change_receipt_identity(relaxed_receipt):
    collector = {**relaxed_receipt, "message_type": "scenario_decision_receipt",
                 "receive_monotonic_ns": 42, "receive_wall_time": 999}
    verify_receipts([relaxed_receipt], [collector])
