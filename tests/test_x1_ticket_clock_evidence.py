"""The executor's mission-first evidence reuses the same-frame ticket clock audit (return no longer mf_time_unknown)."""

from fractions import Fraction

from multidetect.autonomy.x1_mission_first import (
    Action, Battery, Bounds, Clearance, Code, Environment, Evidence, HardClockStatus, Policy, Quality, Resources, evaluate,
)
from multidetect.autonomy.x1_visible_recovery import ClockPreview
from multidetect.sim_teacher.x1_live_clearance import with_ticket_clock


MENU = frozenset({'return', 'continue', 'loiter:h1'})


def evidence():
    resources = Resources(Bounds(31.4, 31.4), Bounds(89, 89), battery=Battery(54.1, 0.1, 95.04),
                          energy_reserve_wh=19.5)
    environment = Environment((), False, Clearance.UNKNOWN, False, False, None)
    return Evidence(Action.RETURN, resources, environment, proof_bound=True, control_verified=True, authorized=True,
                    action_valid=True)


def test_certified_absent_clock_for_the_same_frame_removes_time_unknown():
    absent = ClockPreview(HardClockStatus.ABSENT_CERTIFIED, (), "certified_no_independent_deadline")
    before = evaluate(Policy(frozenset()), evidence())
    after = evaluate(Policy(frozenset()), with_ticket_clock(evidence(), 77, ("77", absent, MENU)))
    assert any(r.code is Code.TIME_UNKNOWN for r in before.reasons)
    assert not any(r.code is Code.TIME_UNKNOWN for r in after.reasons)


def test_other_frames_and_unknown_audits_change_nothing():
    base = evidence()
    absent = ClockPreview(HardClockStatus.ABSENT_CERTIFIED, (), "certified_no_independent_deadline")
    assert with_ticket_clock(base, 78, ("77", absent, MENU)) is base
    assert with_ticket_clock(base, 77, ("77", ClockPreview(), MENU)) is base
    assert with_ticket_clock(base, 77, None) is base
    assert with_ticket_clock(None, 77, ("77", absent, MENU)) is None


def test_present_deadline_is_applied_as_the_public_interval():
    present = ClockPreview(HardClockStatus.PRESENT, (120, 130), "verified_independent_touchdown_deadline")
    resources = with_ticket_clock(evidence(), 5, ("5", present, MENU)).resources
    assert resources.hard_clock_status is HardClockStatus.PRESENT
    assert resources.hard_clock is not None and resources.hard_clock.deadline_s == Bounds(120, 130)


def test_action_outside_the_audited_menu_or_with_its_own_clock_is_untouched():
    from dataclasses import replace
    from types import SimpleNamespace
    absent = ClockPreview(HardClockStatus.ABSENT_CERTIFIED, (), "certified_no_independent_deadline")
    base = evidence()
    record = ("9", absent, MENU)
    assert with_ticket_clock(base, 9, record, SimpleNamespace(action="return", params={})) is not base
    assert with_ticket_clock(base, 9, record, SimpleNamespace(action="land-now", params={})) is base
    assert with_ticket_clock(base, 9, record, SimpleNamespace(action="loiter", params={"hold_ref": "h2"})) is base
    assert with_ticket_clock(base, 9, record, SimpleNamespace(action="loiter", params={"hold_ref": "h1"})) is not base
    own = replace(base, resources=replace(base.resources, hard_clock_status=HardClockStatus.UNKNOWN))
    assert with_ticket_clock(own, 9, record, SimpleNamespace(action="return", params={})) is own
