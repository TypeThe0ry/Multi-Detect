"""Collector runner cursor for the scoped FW retask boundary tick (ASSUMED_SIM, not a PX4 readback)."""
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from multidetect.autonomy.serialization import canonical_sha256
from multidetect.sim_teacher.x1_retask import AirborneRouteSlot


@dataclass(frozen=True)
class Cmd:
    kind: str
    target: tuple = ()

    def to_dict(self):
        return {"kind": self.kind, "target": list(self.target)}


@dataclass(frozen=True)
class Step:
    primitive: str
    source_step_id: str
    command: Cmd | None = None


def steps():
    return (Step("vtol_takeoff", "t"), Step("fw_transition", "s0", Cmd("transition")),
            Step("fw_goto", "s1", Cmd("reposition", (1.0, 2.0))), Step("fw_goto", "s2", Cmd("reposition", (3.0, 4.0))),
            Step("back_transition", "s3", Cmd("transition", (0.0,))), Step("mc_return_to_home", "s4", Cmd("mc_reposition")),
            Step("vtol_land", "s5"))


def frame(index, revision=1):
    return SimpleNamespace(active_motion_index=index, revision=revision)


def slot_after(done):
    slot = AirborneRouteSlot()
    slot.install_nominal_fw(1, "a" * 64, steps())
    for index in range(done):
        assert slot.note_fw_step_done(index, steps()[index + 1].command)
    return slot


def test_binding_matches_ticket_preview_hash_after_in_order_completion():
    slot = slot_after(3)  # two FW legs: boundary index = legs + 1 = 3
    binding = slot.fw_cursor_readback(frame(3), 3)
    suffix = steps()[4:]
    from dataclasses import asdict
    assert binding["installed_suffix_sha256"] == canonical_sha256(
        {"compiled_plan_sha256": "a" * 64, "steps": [asdict(step) for step in suffix]})
    assert (binding["confirmed_step_index"], binding["confirmed_step_id"]) == (4, "s3")
    assert (binding["confirmed_terminal_step_id"], binding["confirmed_terminal_primitive"]) == ("s5", "vtol_land")


@pytest.mark.parametrize("done", [0, 1, 2])
def test_no_binding_when_an_earlier_motion_is_missing(done):
    assert slot_after(done).fw_cursor_readback(frame(3), 3) is None


def test_wrong_or_out_of_order_command_poisons_the_cursor():
    slot = AirborneRouteSlot()
    slot.install_nominal_fw(1, "a" * 64, steps())
    assert slot.note_fw_step_done(0, steps()[1].command)
    assert not slot.note_fw_step_done(1, Cmd("reposition", (9.0, 9.0)))
    assert slot.fw_cursor_status()["mismatch"]["index"] == 1
    assert slot.fw_cursor_readback(frame(2), 2) is None
    assert not slot.note_fw_step_done(2, steps()[3].command)  # gap: index 1 never completed


def test_revision_cursor_index_and_installed_retask_are_checked():
    slot = slot_after(3)
    assert slot.fw_cursor_readback(frame(3, revision=2), 3) is None
    assert slot.fw_cursor_readback(frame(2), 3) is None
    assert slot.fw_cursor_readback(frame(3), 0) is None
    slot._route = object()
    assert slot.fw_cursor_readback(frame(3), 3) is None


def test_no_cursor_unless_installed_and_double_install_refused():
    slot = AirborneRouteSlot()
    assert slot.fw_cursor_status() is None and slot.fw_cursor_readback(frame(3), 3) is None
    assert not slot.note_fw_step_done(0, Cmd("transition"))
    slot.install_nominal_fw(1, "a" * 64, steps())
    with pytest.raises(RuntimeError):
        slot.install_nominal_fw(1, "a" * 64, steps())
