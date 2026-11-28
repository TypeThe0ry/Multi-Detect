"""Regression coverage for the FW executor COMMAND_ACK-before-wait race.

The MAVLink reader thread can record a fast COMMAND_ACK after ``sender()``
returns but before ``wait_command_ack`` starts.  ``_send_spec`` must pass the
send timestamp so that ACK is not filtered out as stale, while an ACK recorded
before the send is still rejected.
"""

from __future__ import annotations

import time
from types import SimpleNamespace

from multidetect.autonomy.motion_intent import MotionCommand
from multidetect.sim_teacher.fw_executor import FixedWingVtolExecutor
from scripts.collect_sim_teacher_episodes import _ReaderAckLink


class _State(dict):
    def __init__(self) -> None:
        super().__init__()
        self.command_acks: dict[int, tuple[SimpleNamespace, int]] = {}
        self.received_monotonic_ns: dict[str, int] = {}


class _Reader:
    def __init__(self) -> None:
        self.state = _State()

    def raise_if_failed(self) -> None:
        return None


class _AckRecordingVehicle:
    def __init__(self, reader: _Reader, *, record_on_send: bool) -> None:
        self.reader = reader
        self.record_on_send = record_on_send
        self.ack_recorded_ns: int | None = None
        self.seen_after_ns: int | None = None
        self._link = _ReaderAckLink(
            SimpleNamespace(target_system=1, target_component=1), reader
        )
        self.mav = SimpleNamespace(
            target_system=1,
            target_component=1,
            command_long_send=self._send,
        )

    def _send(self, target_system, target_component, command, confirmation, *params) -> None:
        if not self.record_on_send:
            return
        # Simulate the reader thread caching the ACK between the send and the
        # executor entering its waiter.
        stamp = time.monotonic_ns()
        ack = SimpleNamespace(command=int(command), result=0)
        self.reader.state.command_acks[int(command)] = (ack, stamp)
        self.reader.state.received_monotonic_ns["COMMAND_ACK"] = stamp
        self.reader.state["COMMAND_ACK"] = ack
        self.ack_recorded_ns = stamp

    def wait_command_ack(self, command, timeout_s, after_ns=None):
        self.seen_after_ns = after_ns
        return self._link.wait_command_ack(command, timeout_s, after_ns=after_ns)


def _executor(vehicle: _AckRecordingVehicle) -> FixedWingVtolExecutor:
    return FixedWingVtolExecutor(
        vehicle,
        airframe="fixed_wing",
        command_timeout_s=0.05,
        geo_reference=lambda: ((47.0, 8.0, 500.0), (0.0, 0.0, 0.0)),
    )


def _reposition(executor: FixedWingVtolExecutor):
    return executor.execute_command(
        MotionCommand("reposition", target_ned=(100.0, 0.0, -30.0), speed_mps=15.0)
    )


def test_ack_recorded_after_send_but_before_waiter_is_accepted() -> None:
    reader = _Reader()
    vehicle = _AckRecordingVehicle(reader, record_on_send=True)

    result = _reposition(_executor(vehicle))

    assert vehicle.seen_after_ns is not None
    assert vehicle.ack_recorded_ns is not None
    assert vehicle.seen_after_ns <= vehicle.ack_recorded_ns
    assert result.status == "success"


def test_stale_ack_recorded_before_send_is_not_accepted() -> None:
    reader = _Reader()
    stale_ns = time.monotonic_ns() - 1_000_000
    stale = SimpleNamespace(command=192, result=0)
    reader.state.command_acks[192] = (stale, stale_ns)
    reader.state.received_monotonic_ns["COMMAND_ACK"] = stale_ns
    reader.state["COMMAND_ACK"] = stale
    vehicle = _AckRecordingVehicle(reader, record_on_send=False)

    result = _reposition(_executor(vehicle))

    assert vehicle.seen_after_ns is not None
    assert vehicle.seen_after_ns > stale_ns
    assert result.status == "failed"
