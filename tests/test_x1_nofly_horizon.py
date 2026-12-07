import json
from threading import Event
from types import SimpleNamespace

import pytest

from multidetect.gimbal_controller import GimbalManagerSession, GimbalOwnershipLost
from multidetect.sim_teacher.horizon_stabilization import HostHorizonLoop
from multidetect.sim_teacher.x1_scenario import NoFlyFailsafe
from scripts.run_x1_autonomy_demo import finish_flight


def failsafe_trace(*, peer=(1, 1), fence_sent_ns=100, critical=5, hold=True, activation=True):
    witness = NoFlyFailsafe((1, 1))
    witness.fence_sent_ns = fence_sent_ns

    def observe(kind, ns, **fields):
        witness.observe(dict(message_type=kind, receive_monotonic_ns=ns, _source_system=peer[0],
                             _source_component=peer[1], **fields))

    observe("STATUSTEXT", 110, text="Geofence: approaching or outside geofence")
    if activation:
        observe("STATUSTEXT", 120, text="Failsafe activated: entering Hold for 5 seconds\t")
    if hold:
        observe("HEARTBEAT", 130, custom_mode=0x03040000, system_status=critical)
    observe("HEARTBEAT", 140, custom_mode=0x05040000, system_status=critical)
    return witness


def horizon_loop(stamp, witness, *, error=None):
    status = SimpleNamespace(get_srcSystem=lambda: 1, get_srcComponent=lambda: 1,
                             gimbal_device_id=1, primary_control_sysid=0, primary_control_compid=0)

    def check_reader():
        if error is not None:
            raise error

    reader = SimpleNamespace(
        state=SimpleNamespace(vehicle_time_boot_ms=0), raise_if_failed=check_reader,
        gimbal_events_cursor=lambda: 0,
        gimbal_events_since=lambda _: (1, [("GIMBAL_MANAGER_STATUS", status, stamp, 0)]),
    )
    link = SimpleNamespace(mav=SimpleNamespace(srcSystem=255, srcComponent=190),
                           target_system=1, target_component=1)

    def unexpected(*_):
        pytest.fail("The worker must stop before sampling or sending")

    session = GimbalManagerSession(link, reader, unexpected, clock_ns=lambda: 200)
    session.phase, session.owned = "ready", True
    records = []
    loop = HostHorizonLoop(None, unexpected, unexpected, session=session, record=records.append,
                           failsafe_before=witness.before)
    return loop, records


def run_once(loop):
    loop.start()
    loop.thread.join(timeout=1.0)
    try:
        assert not loop.thread.is_alive()
    finally:
        loop.close()


def test_loss_after_verified_failsafe_records_event_and_stops(tmp_path, capsys):
    loop, records = horizon_loop(141, failsafe_trace())
    run_once(loop)
    loop.check()
    assert loop.error is None and loop.stop_event.is_set() and loop.sent_count == 0
    assert loop.session.phase == "closed" and not loop.session.owned
    assert capsys.readouterr().err == ""
    event = loop.expected_after_failsafe
    assert records == [{"message_type": "host_horizon_expected_after_failsafe", **event}]
    assert records[0]["message_type"] == "host_horizon_expected_after_failsafe"
    assert event["breach_message_type"] == "STATUSTEXT"
    assert event["event"] == "expected_after_failsafe"
    assert event["hold_observed_monotonic_ns"] == 130
    assert event["failsafe_observed_monotonic_ns"] == 140
    assert event["ownership_lost_monotonic_ns"] == 141

    (tmp_path / "episode.json").write_text(json.dumps({
        "status": "complete", "horizon_stabilization": {"expected_after_failsafe": event},
    }), encoding="utf-8")
    record = {"flight": {}, "markers": [], "safety": {"observed": {}}}
    assert not finish_flight(tmp_path, (), record)  # The event cannot replace flight evidence.
    assert record["flight"]["expected_after_failsafe"] == event
    assert record["flight"]["episode_failure"] is None


@pytest.mark.parametrize("stamp", [139, 140], ids=["before-rtl", "same-stamp-as-rtl"])
def test_loss_is_not_expected_if_rtl_was_not_observed_strictly_before_it(stamp, capsys):
    # The worker sees the loss after the reader already latched RTL.
    loop, records = horizon_loop(stamp, failsafe_trace())
    run_once(loop)
    with pytest.raises(RuntimeError, match="host horizon stabilization failed") as exc:
        loop.check()
    assert isinstance(exc.value.__cause__, GimbalOwnershipLost)
    assert not records and loop.expected_after_failsafe is None
    assert "HORIZON_THREAD_ERROR" in capsys.readouterr().err


@pytest.mark.parametrize("trace", [None, {"fence_sent_ns": None}, {"peer": (1, 42)},
                                   {"critical": 4}, {"hold": False}, {"activation": False}],
                         ids=["no-failsafe", "no-fence", "wrong-peer", "ordinary-rtl", "no-hold", "no-activation"])
def test_loss_without_verified_failsafe_still_fails_closed(trace):
    witness = NoFlyFailsafe((1, 1)) if trace is None else failsafe_trace(**trace)
    loop, records = horizon_loop(141, witness)
    run_once(loop)
    with pytest.raises(RuntimeError, match="host horizon stabilization failed") as exc:
        loop.check()
    assert isinstance(exc.value.__cause__, GimbalOwnershipLost)
    assert not records


def test_different_error_after_failsafe_still_fails_closed(capsys):
    other_error = RuntimeError("gimbal manager ownership lost")  # Text alone is insufficient.
    loop, records = horizon_loop(141, failsafe_trace(), error=other_error)
    run_once(loop)
    with pytest.raises(RuntimeError, match="host horizon stabilization failed") as exc:
        loop.check()
    assert exc.value.__cause__ is other_error
    assert not records
    assert "HORIZON_THREAD_ERROR" in capsys.readouterr().err


def test_in_flight_transport_error_remains_visible_after_expected_loss():
    loop, records = horizon_loop(141, failsafe_trace())
    loop.ticket = SimpleNamespace(done=Event(), error=None)
    run_once(loop)
    loop.check()
    assert len(records) == 1
    loop.ticket.error = OSError("send failed")
    loop.ticket.done.set()
    with pytest.raises(RuntimeError, match="horizon transport failed") as exc:
        loop.check()
    assert exc.value.__cause__ is loop.ticket.error
