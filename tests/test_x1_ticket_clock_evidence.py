"""The executor's mission-first evidence audits its decision frame's clock against the ticket menu (returns no longer
refused with mf_time_unknown)."""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from multidetect.autonomy.x1_mission_first import (
    Action, Battery, Bounds, Clearance, Code, Environment, Evidence, HardClockStatus, Policy, Resources, evaluate,
)
from multidetect.autonomy.x1_visible_recovery import ClockPreview
from multidetect.sim_teacher import x1_live_clearance as live

MENU = frozenset({"return", "continue", "loiter:h1"})
ABSENT = ClockPreview(HardClockStatus.ABSENT_CERTIFIED, (), "certified_no_independent_deadline")


def evidence():
    resources = Resources(Bounds(31.4, 31.4), Bounds(89, 89), battery=Battery(54.1, 0.1, 95.04),
                          energy_reserve_wh=19.5)
    environment = Environment((), False, Clearance.UNKNOWN, False, False, None)
    return Evidence(Action.RETURN, resources, environment, proof_bound=True, control_verified=True, authorized=True,
                    action_valid=True)


def frame(with_proof=True):
    proof = SimpleNamespace(capture=SimpleNamespace(clock="audit", scope=SimpleNamespace(frame="stamp")),
                            clock_continuous=True)
    return SimpleNamespace(mission_first_inputs=SimpleNamespace(visible_proof=proof if with_proof else None))


def decision(action="return", request_id="r1", **params):
    return SimpleNamespace(action=action, request_id=request_id, params=params)


@pytest.fixture
def preview(monkeypatch):
    calls = []

    def fake(stamp, audit, menu, *, continuous, control_current):
        calls.append((stamp, audit, menu, continuous, control_current))
        return fake.result
    fake.result = ABSENT
    monkeypatch.setattr(live, "_preview_clock", fake)
    fake.calls = calls
    return fake


def test_certified_absent_clock_for_the_decision_frame_removes_time_unknown(preview):
    before = evaluate(Policy(frozenset()), evidence())
    after = evaluate(Policy(frozenset()), live.with_ticket_clock(evidence(), frame(), ("r1", MENU), decision()))
    assert any(r.code is Code.TIME_UNKNOWN for r in before.reasons)
    assert not any(r.code is Code.TIME_UNKNOWN for r in after.reasons)
    assert preview.calls == [("stamp", "audit", MENU, True, True)]


def test_other_request_unknown_audit_missing_proof_or_record_change_nothing(preview):
    base = evidence()
    assert live.with_ticket_clock(base, frame(), ("r2", MENU), decision()) is base
    assert live.with_ticket_clock(base, frame(False), ("r1", MENU), decision()) is base
    assert live.with_ticket_clock(base, frame(), None, decision()) is base
    assert live.with_ticket_clock(None, frame(), ("r1", MENU), decision()) is None
    preview.result = ClockPreview()
    assert live.with_ticket_clock(base, frame(), ("r1", MENU), decision()) is base


def test_present_deadline_is_applied_as_the_public_interval(preview):
    preview.result = ClockPreview(HardClockStatus.PRESENT, (120, 130), "verified_independent_touchdown_deadline")
    resources = live.with_ticket_clock(evidence(), frame(), ("r1", MENU), decision()).resources
    assert resources.hard_clock_status is HardClockStatus.PRESENT
    assert resources.hard_clock.deadline_s == Bounds(120, 130)


def test_action_outside_the_menu_or_with_its_own_clock_is_untouched(preview):
    base, record = evidence(), ("r1", MENU)
    assert live.with_ticket_clock(base, frame(), record, decision("return")) is not base
    assert live.with_ticket_clock(base, frame(), record, decision("land-now")) is base
    assert live.with_ticket_clock(base, frame(), record, decision("loiter", hold_ref="h2")) is base
    assert live.with_ticket_clock(base, frame(), record, decision("loiter", hold_ref="h1")) is not base
    own = replace(base, resources=replace(base.resources, hard_clock_status=HardClockStatus.UNKNOWN))
    assert live.with_ticket_clock(own, frame(), record, decision()) is own
