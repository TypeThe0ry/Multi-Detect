"""The scoped retask admission is covered evidence for the mission-first receipt audit; nothing else is."""

import pytest

from scripts import x1_mission_first_audit as audit

POLICY = {"policy_id": "x1-mission-first-evidence-follow-event-v2",
          "template_sha256": "a" * 64, "scope_sha256": "b" * 64}


def receipt(**changes):
    row = {"kind": "receipt", "request_id": "r:1", "event_id": 1, "status": "installed",
           "reason": "mission_plan_replaced", "action": "retask", "retask_admission": {"key": ["retask", 1]},
           "mission_first_policy": POLICY, "mission_first_evaluated": False}
    return {**row, **changes}


@pytest.fixture(autouse=True)
def bound_events(monkeypatch):
    monkeypatch.setattr(audit, "verify_receipts", lambda events, receipts: None)


def summarize(*rows):
    return audit.summarize_receipts(list(rows), case_id="corridor-dogleg", policy_enabled=True, events=[])


def test_installed_retask_is_covered_without_a_relaxation_audit():
    stats = summarize(receipt())
    assert stats["verified_retasks"] == 1 and stats["audit_errors"] == 0 and audit.passed(stats)


@pytest.mark.parametrize("changes", [
    {"status": "rejected"}, {"reason": "other"}, {"retask_admission": {"key": ["retask", 2]}},
    {"retask_admission": None}, {"action": "continue"},
])
def test_other_unevaluated_receipts_stay_uncovered(changes):
    stats = summarize(receipt(**changes))
    assert "verified_retasks" not in stats and stats["audit_errors"] == 1 and not audit.passed(stats)
