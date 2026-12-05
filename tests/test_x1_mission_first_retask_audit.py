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


def evaluated_return(**changes):
    audit = {"policy_id": POLICY["policy_id"], "template_sha256": POLICY["template_sha256"],
             "scope_sha256": POLICY["scope_sha256"], "relaxed": [], "candidate_relaxations": [],
             "blocking_reasons": ["mf_authorization_required"], "eligible_relaxations": ["mf_energy_reserve"],
             "hard": False, "legacy_first_veto": None, "evaluation": {"reasons": [{"code": "mf_authorization_required"}]}}
    row = {"kind": "receipt", "request_id": "r:2", "event_id": 1, "status": "accepted_unconfirmed",
           "reason": "readback_required", "action": "return", "mission_first_policy": POLICY,
           "mission_first_evaluated": True, "mission_first_audit": audit}
    return {**row, **changes}


def summarize_mc(*rows, abstentions=frozenset()):
    return audit.summarize_receipts(list(rows), case_id="mc-battery-drop-return-inside-57", policy_enabled=True,
                                    events=[], abstention_ids=set(abstentions))


def test_evaluated_return_ticket_covers_a_return_case_audit():
    stats = summarize_mc(evaluated_return())
    assert stats["evaluated"] == 1 and stats["verified_abstentions"] == 0
    assert audit._covered(stats)


def test_unevaluated_unverified_ticket_stays_uncovered_in_a_return_case():
    row = {"kind": "receipt", "request_id": "r:3", "event_id": 1, "status": "rejected", "reason": "other",
           "action": "continue", "mission_first_policy": POLICY, "mission_first_evaluated": False}
    stats = summarize_mc(row)
    assert not audit._covered(stats)
    assert not audit._covered(summarize_mc(evaluated_return(), row))  # one ticket accounted for is not enough


def test_audit_coverage_is_accounting_not_proof_of_admission():
    # A fully evaluated but rejected ticket is accounted for; whether a return was admitted is judged by the suite's
    # positive-chain checks (executor effect, receipt status), not by the audit's coverage rule.
    stats = summarize_mc(evaluated_return(status="rejected", reason="mf_authorization_required"))
    assert audit._covered(stats) and stats["illegal_admissions"] == 0
