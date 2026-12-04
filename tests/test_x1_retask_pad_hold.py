"""The SITL-only pad hold idles on PX4's clock and never runs by default."""

from types import SimpleNamespace

import pytest

from scripts import collect_sim_teacher_episodes as collector


def test_hold_waits_for_the_px4_clock(monkeypatch):
    clock = iter(range(0, 100))
    stamps = {"now": 0}
    monkeypatch.setattr(collector, "_pose_sim_stamp_ns", lambda state: stamps["now"])

    def advance(_):
        stamps["now"] += 5_000_000_000
    monkeypatch.setattr(collector.time, "sleep", advance)
    events = []
    monkeypatch.setattr(collector, "_progress", lambda phase, **fields: events.append((phase, fields)))
    reader = SimpleNamespace(state=None, raise_if_failed=lambda: None)
    collector._hold_on_pad(reader, 12.0)
    assert stamps["now"] == 15_000_000_000 and events[0][0] == "pad_hold_complete"
    assert events[0][1]["pad_hold_s"] == 12.0 and next(clock) == 0


def test_hold_fails_closed_when_the_clock_stalls(monkeypatch):
    monkeypatch.setattr(collector, "_pose_sim_stamp_ns", lambda state: 7)
    monkeypatch.setattr(collector, "_sim_teacher_hard_wall_timeout_s", lambda: 0.05)
    monkeypatch.setattr(collector.time, "sleep", lambda _: None)
    reader = SimpleNamespace(state=None, raise_if_failed=lambda: None)
    with pytest.raises(RuntimeError, match="pad hold exceeded"):
        collector._hold_on_pad(reader, 5.0)
