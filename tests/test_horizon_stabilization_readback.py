import gzip
import json
import math
from types import SimpleNamespace

import pytest

from multidetect.sim_teacher.horizon_stabilization import (
    BridgeHorizonTarget,
    HorizonStabilizer,
    HostHorizonLoop,
    ReadbackFailure,
)
from scripts.collect_sim_teacher_episodes import (
    _horizon_preflight_readback,
    _host_horizon_sample_failure,
)
from scripts.x1_gimbal_readback_replay import main

ZERO = {axis: 0.0 for axis in ("roll", "pitch", "yaw")}
POSE = {**ZERO, "time_boot_ms": 1010}


@pytest.mark.parametrize(
    "bridge, case, reason",
    [
        (False, "missing", ReadbackFailure.PACKET_MISSING),
        (False, "invalid", ReadbackFailure.PACKET_INVALID),
        (False, "late", ReadbackFailure.READBACK_STALE),
        (False, "future", ReadbackFailure.READBACK_STALE),
        (False, "unpaired", ReadbackFailure.POSE_PAIRING_FAILED),
        (False, "bad_pose", ReadbackFailure.POSE_PAIRING_FAILED),
        (False, "error", ReadbackFailure.ERROR_OVER_LIMIT),
        (False, "unsettled", ReadbackFailure.COMMAND_UNSETTLED),
        (True, "unpaired", ReadbackFailure.POSE_PAIRING_FAILED),
        (True, "body_without_pose", ReadbackFailure.POSE_PAIRING_FAILED),
        (True, "invalid", ReadbackFailure.PACKET_INVALID),
        (True, "error", ReadbackFailure.ERROR_OVER_LIMIT),
        (True, "bridge_status_missing", ReadbackFailure.BRIDGE_STATUS_MISSING),
        (False, "pass_199ms", None),
        (False, "pass_200ms", None),
        (False, "pass_2deg", None),
        (True, "pass_200ms", None),
    ],
)
def test_preflight_reason_and_acceptance_parity(bridge, case, reason):
    stamp = {"future": 1201, "late": 999, "pass_199ms": 1001}.get(case, 1000)
    angle = {"error": 3.0, "pass_2deg": 2.0}.get(case, 0.0)
    half = math.radians(angle) / 2
    # Pitch error is visible to both the host joint comparison and bridge FK.
    status = {"q": [math.cos(half), 0, math.sin(half), 0],
              "flags": 32 if case == "body_without_pose" else 64,
              "time_boot_ms": stamp, "failure_flags": int(case == "invalid")}
    if case == "missing":
        status = None
    pose = (None if case in ("unpaired", "body_without_pose") else
            {**POSE, "roll": math.nan} if case == "bad_pose" else POSE)
    requested = []

    def attitude_at(device_ms):
        requested.append(device_ms)
        return pose

    state = SimpleNamespace(vehicle_time_boot_ms=1200, get={"ATTITUDE": pose}.get)
    reader = SimpleNamespace(state=state, attitude_at=attitude_at)
    stabilizer = (BridgeHorizonTarget if bridge else HorizonStabilizer)(ZERO)
    if bridge and case != "bridge_status_missing":
        # Both Boolean bridge degradation values are admitted by the existing freshness check.
        stabilizer._bridge_history.append((1199, True))
    command = {"mode": "lock", "joint_deg": ZERO, "horizon_degraded": case == "unsettled"}
    kwargs = {"bridge": bridge, "yaw_correction_deg": 0.0}
    off = _horizon_preflight_readback(stabilizer, reader, status, command, **kwargs)
    diagnostic = {}
    on = _horizon_preflight_readback(stabilizer, reader, status, command,
                                    **kwargs, diagnostic=diagnostic)
    assert json.dumps(off) == json.dumps(on)
    if reason is None:
        assert on is not None and "reason" not in on
        assert requested == [stamp, stamp]  # No additional cache read with diagnostics on.
        return
    assert off is on is None
    assert diagnostic["reason"] == reason
    assert diagnostic["vehicle_boot_ms"] == 1200
    if case != "missing":
        assert diagnostic["readback_age_ms"] == 1200 - stamp
    if case == "error":
        error = diagnostic["pose_error_deg"] if bridge else diagnostic["joint_error_deg"]["pitch"]
        assert error == pytest.approx(3)
        assert diagnostic["pose_skew_ms"] == 10


@pytest.mark.parametrize(
    "feedback, feedback_age, attitude_age, reason",
    [
        (None, None, 0.1, ReadbackFailure.PACKET_MISSING),
        ({"failure_flags": 1}, 1, 0.1, ReadbackFailure.PACKET_INVALID),
        ({}, 500_000_001, 0.1, ReadbackFailure.READBACK_STALE),
        ({}, 1, 0.201, ReadbackFailure.READBACK_STALE),
        ({}, 500_000_000, 0.2, None),
    ],
)
def test_host_sampling_reason(feedback, feedback_age, attitude_age, reason):
    assert _host_horizon_sample_failure(POSE, ZERO, 100, 1000, 1100, attitude_age,
                                       feedback, 100 if feedback is not None else None,
                                       feedback_age, .2) == reason


def test_host_diagnostic_does_not_turn_logging_error_into_flight_error():
    def bad_sink(_):
        raise OSError("trace unavailable")

    loop = HostHorizonLoop(HorizonStabilizer(ZERO), None, None, record=bad_sink)
    loop.record_readback_failure("preflight", {"reason": ReadbackFailure.PACKET_MISSING})
    loop.check()


def test_host_wake_delay_reads_monotonic_difference(monkeypatch):
    import threading

    # Two iterations in the same thread: a 35 ms wake for a 20 ms deadline.
    ticks = iter((1.0, 1.005, 1.035, 1.040))
    records = []
    loop = HostHorizonLoop(HorizonStabilizer(ZERO), None, None, clock=lambda: next(ticks),
                           record=records.append, readback_diagnostics=True)
    waits = []

    def wait(delay):
        waits.append(delay)
        if len(waits) == 2:
            loop.stop_event.set()

    def step():
        loop.sample_failure = {"reason": ReadbackFailure.PACKET_MISSING,
                               "thread_wake_delay_ms": loop.wake_delay_ms}

    monkeypatch.setattr(loop.stop_event, "wait", wait)
    monkeypatch.setattr(loop, "step", step)
    monkeypatch.setattr(threading, "Thread", lambda *, target, **_: SimpleNamespace(start=target))
    loop.start()
    assert waits == pytest.approx([.015, .015])
    assert records[0]["thread_wake_delay_ms"] is None
    assert records[1]["thread_wake_delay_ms"] == pytest.approx(15.0)
    assert all(row["stage"] == "host_sample" for row in records)


def test_replay_keeps_poll_pressure_legacy_and_receipt_separate(tmp_path, capsys):
    traced = tmp_path / "traced"
    legacy = tmp_path / "legacy"
    traced.mkdir()
    legacy.mkdir()
    (traced / "episode.json").write_text(json.dumps({
        "horizon_stabilization": {"source": "host", "readback_diagnostics": True},
        "failure": "host horizon stabilization did not settle",
    }))
    with gzip.open(traced / "mavlink.jsonl.gz", "wt") as stream:
        for check in (2_000_000_000, 12_000_000_000):
            stream.write(json.dumps({"message_type": "host_horizon_readback_failure",
                                     "stage": "preflight", "reason": "readback_stale",
                                     "check_monotonic_ns": check,
                                     "receive_monotonic_ns": 30_000_000_000}) + "\n")
    (traced / "host_pressure.jsonl").write_text(
        '{"monotonic_ns":1000000000,"loadavg":"15.00 16.00 17.00 1/2 3"}\n'
        '{"monotonic_ns":13000000000,"loadavg":"80.00 16.00 17.00 1/2 3"}\n')
    (legacy / "episode.json").write_text(json.dumps({
        "episode_id": "old-episode", "horizon_stabilization": {"source": "host"},
        "failure": "host horizon stabilization did not settle",
    }))
    (legacy / "host_pressure.jsonl").write_text(
        '{"monotonic_ns":1000000000,"loadavg":"20.00 0 0","px4_sim_time_boot_ms":1}\n'
        '{"monotonic_ns":2000000000,"loadavg":"90.00 0 0"}\n')
    (tmp_path / "results.jsonl").write_text(
        '{"accepted":false,"voided_reason":"x1_start_load_exceeded","start_load":65}\n'
        '{"accepted":false,"attempt_id":"job/attempt-1","start_load":31}\n')
    attempt = tmp_path / "jobs" / "job" / "attempt-1"
    attempt.mkdir(parents=True)
    (attempt / "matrix.stdout.log").write_text(
        "RuntimeError: horizon stabilization did not settle\n")
    assert main([str(tmp_path), str(traced)]) == 0
    stdout, stderr = capsys.readouterr()
    assert stderr == ""
    assert "| preflight | host | readback_stale | host_pressure_prior | 2 | 1 | 15.00 |" in stdout
    assert ("| legacy_timeout | host | unknown | last_boot_stamped_host_pressure |"
            " 1 | 1 | 20.00 |") in stdout
    assert ("| receipt | unknown | x1_start_load_exceeded | attempt_start | 1 | 1 | 65.00 |"
            in stdout)
    assert ("| receipt | unknown | legacy_timeout_unknown | attempt_start | 1 | 1 | 31.00 |"
            in stdout)
