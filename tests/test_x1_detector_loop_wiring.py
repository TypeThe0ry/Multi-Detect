import io
import json
import math
from hashlib import sha256
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
from PIL import Image

from multidetect.autonomy.x1_perception_tools import DetectorPrediction
from multidetect.sim_teacher.horizon_stabilization import BridgeHorizonTarget, HostHorizonLoop
from multidetect.sim_teacher.target_tracking import WorldTarget
from multidetect.sim_teacher.x1_detector_config import (
    DetectorArtifact,
    DetectorClass,
    DetectorConfig,
)
from multidetect.sim_teacher.x1_detector_loop import Capture, DetectorLoop
from multidetect.sim_teacher.x1_detector_tracker import TrackState

LEVEL = {"roll": 0.0, "pitch": 0.0, "yaw": 0.0}
CAPTURE_BODY = {**LEVEL, "yaw": 25.0}
ORIGIN = WorldTarget(40.0, -90.0, 100.0)
EAST = WorldTarget(40.0, -89.999, 100.0)
SOUTH = WorldTarget(39.999, -90.0, 100.0)
MARKER = DetectorPrediction(0, 0.95, (0.5, 0.375, 0.75, 0.625))
CONFIG = DetectorConfig(
    manifest_path=Path("fixture.json"),
    manifest_sha256="a" * 64,
    model_id="fixture-detector",
    classes=(DetectorClass("Marker", "marker"),),
    artifact=DetectorArtifact("onnx", Path("fixture.onnx"), "b" * 64),
    provider="CPUExecutionProvider",
)


def _wire(value):
    return json.dumps(value, separators=(",", ":")).encode()


class Rig:
    def __init__(self, *, provider=None, truth=EAST, mode="track"):
        self.ms = 10_000
        self.body = {**LEVEL, "yaw": -15.0}
        self.capture = None
        self.feedback = None
        self.hold_next = False
        self.frames, self.sent, self.tickets = [], [], []
        self.host_rows, self.detector_rows = [], []
        self.truth = truth
        self.bridge = BridgeHorizonTarget(
            LEVEL, mode=mode, yaw_mode="follow", track_targets=[truth]
        )
        self.detector = None
        kwargs = {}
        if provider is not None:

            def detect(frame):
                self.frames.append(frame)
                return provider(frame)

            self.detector = DetectorLoop(
                CONFIG,
                detect,
                lambda: self.capture,
                lambda: self.feedback,
                self.record_detector,
                clock=lambda: self.ms,
            )
            kwargs["detector_loop"] = self.detector
        self.host = HostHorizonLoop(
            self.bridge,
            lambda: (self.body, self.ms / 1000, self.vehicle_ms / 1000, ORIGIN),
            self.send,
            record=self.host_rows.append,
            clock=lambda: self.ms / 1000,
            **kwargs,
        )

    @property
    def vehicle_ms(self):
        return self.ms - 8_000

    def send(self, quaternion, flags):
        self.sent.append((quaternion, flags))
        ticket = SimpleNamespace(done=Event(), error=None, started_ns=None, started_vehicle_ms=None)
        self.tickets.append(ticket)
        if not self.hold_next:
            self.dispatch(ticket)
        self.hold_next = False
        return ticket

    def dispatch(self, ticket):
        ticket.started_ns = self.ms * 1_000_000
        ticket.started_vehicle_ms = self.vehicle_ms
        ticket.done.set()

    def record_detector(self, row, estimate):
        self.detector_rows.append((row, estimate))
        return (
            self.truth.reference()
        )  # A sink-only comparison value must never feed back into actuation.

    def step(self, delta_ms=20):
        self.ms += delta_ms
        self.host.step()

    def submit(self, *, age_ms=0, pose_skew_ms=-5, calibration=True):
        stamp_ns = 50_000_000_000 + self.ms * 1_000_000
        self.capture = Capture(
            sample=SimpleNamespace(
                width=8,
                height=8,
                rgb=b"\x03\x02\x01" * 64,
                sensor_stamp_ns=stamp_ns,
                received_monotonic_ns=(self.ms - age_ms) * 1_000_000,
                camera_info={"fx": 4.0, "fy": 4.0, "cx": 4.0, "cy": 4.0} if calibration else {},
                joint_state={
                    # Production shape: gazebo_sensor_stream._frame_joint_state.
                    "timestamp_ns": stamp_ns,
                    "source_timestamp_ns": stamp_ns + pose_skew_ms * 1_000_000,
                    "gimbal_joint_state": {
                        "timestamp_ns": stamp_ns,
                        "source": "gazebo_joint_state",
                        "fresh": True,
                        "position_rad": {**LEVEL, "yaw": math.radians(10.0)},
                    }
                },
            ),
            body_deg=CAPTURE_BODY,
        )
        self.host.step()

    def accept(self, delta_ms=20):
        # Synchronize the test with the real inference worker before the next Host tick.
        future, _ = self.detector.job
        future.result(timeout=5)
        self.step(delta_ms)

    def acquire(self):
        for _ in range(2):
            self.submit()
            self.accept()


def _assert_lock(rig):
    assert rig.bridge.last_result["mode"] == "lock"
    assert rig.bridge.last_result["target_ref"] is None
    assert rig.sent[-1] == ([1.0, 0.0, 0.0, 0.0], 44)


def test_detector_default_off_preserves_bridge_command_and_records_bytes():
    rig = Rig(mode="lock")
    rig.body = LEVEL
    rig.step(0)
    rig.step()
    rig.host.close()

    assert _wire(rig.sent) == b"[[[1.0,0.0,0.0,0.0],44],[[1.0,0.0,0.0,0.0],44]]"
    assert tuple(map(_wire, rig.host_rows)) == (
        b'{"message_type":"host_horizon_command","sequence":1,"source":"bridge",'
        b'"mode":"lock","yaw_mode":"follow","quaternion":[1.0,0.0,0.0,0.0],'
        b'"transport_flags":44,"desired_earth_deg":{"roll":0.0,"pitch":0.0,"yaw":0.0},'
        b'"target_ref":null,"time_s":10.0}',
        b'{"message_type":"host_horizon_dispatch","sequence":1,'
        b'"send_started_monotonic_ns":10000000000,"send_started_vehicle_ms":2000}',
    )


def test_real_bridge_quaternion_uses_frame_pose_and_is_independent_of_truth():
    truth_commands, detector_commands = [], []
    for truth in (EAST, SOUTH):
        baseline = Rig(truth=truth)
        baseline.step(0)
        assert baseline.bridge.last_result["target_ref"] == truth.reference()
        truth_commands.append(baseline.sent[-1])

        rig = Rig(provider=lambda _: [MARKER], truth=truth)
        try:
            rig.acquire()
            # Two candidate observations are required, and none of the initial ticks may use truth.
            assert [flags for _, flags in rig.sent] == [44, 44, 44, 92]
            q, flags = rig.sent[-1]
            assert rig.bridge.last_result["target_ref"]["kind"] == "detector_track"
            # Box center is one pixel right of the optical center at fx=4. Add capture
            # joint yaw (10 deg) and capture body yaw (25 deg), with a level camera.
            half_yaw = (math.radians(35.0) + math.atan(1 / 4)) / 2
            assert q == pytest.approx((math.cos(half_yaw), 0.0, 0.0, math.sin(half_yaw)), abs=1e-12)
            assert flags == baseline.sent[-1][1] == 92
            assert q != pytest.approx(baseline.sent[-1][0], abs=1e-3)
            detector_commands.append(_wire(rig.sent))
        finally:
            rig.host.close()
    assert truth_commands[0] != truth_commands[1]
    assert detector_commands[0] == detector_commands[1]


@pytest.mark.parametrize(
    "failure, detect_error, evidence",
    [
        ("provider", "detector_fault", "invalid"),
        ("calibration", "invalid_calibration", "invalid"),
        ("frame_age", "stale_frame", "stale"),
        ("pose_skew", None, "stale"),
        ("late_accept", None, "stale"),
        ("lost", None, "lost"),
    ],
)
def test_failure_or_lost_track_sends_lock_instead_of_truth(failure, detect_error, evidence):
    def provider(_):
        if not armed:
            return [MARKER]
        if failure == "provider":
            raise RuntimeError("fake inference fault")
        return [] if failure == "lost" else [MARKER]

    armed = False
    rig = Rig(provider=provider)
    try:
        rig.acquire()
        assert rig.bridge.last_result["mode"] == "track"
        armed = True
        if failure == "lost":
            # Miss beyond the coast window with a fresh frame and successful inference.
            rig.step(301)
            _assert_lock(rig)
        rig.submit(
            age_ms=501 if failure == "frame_age" else 0,
            pose_skew_ms=-101 if failure == "pose_skew" else -5,
            calibration=failure != "calibration",
        )
        rig.accept(501 if failure == "late_accept" else 20)
        _assert_lock(rig)
    finally:
        rig.host.close()
    row, estimate = rig.detector_rows[-1]
    assert row["detect"]["error"] == detect_error
    assert row["detect"]["ok"] is (detect_error is None)
    assert estimate.state is TrackState.LOST
    assert estimate.evidence == evidence
    assert row["command"]["mode"] == "lock"
    assert row["command"]["target_ref"] is None
    assert row["readback"] is None
    assert row["readback_status"] == "unavailable"
    assert len(rig.frames) == (2 if failure in {"calibration", "frame_age"} else 3)


def test_timeout_drops_late_provider_result_and_reverts_to_lock():
    entered, release, returned = Event(), Event(), Event()

    def provider(_):
        if len(rig.frames) == 3:
            entered.set()
            release.wait(timeout=5)
            returned.set()
        return [MARKER]

    rig = Rig(provider=provider)
    try:
        rig.acquire()
        rig.submit()
        assert entered.wait(timeout=5)
        rig.step()
        assert rig.bridge.last_result["mode"] == "track"
        rig.accept()
        assert not returned.is_set()
        _assert_lock(rig)
        release.set()
        assert returned.wait(timeout=5)
        rig.step()
        _assert_lock(rig)
    finally:
        release.set()
        rig.host.close()
    assert len(rig.frames) == len(rig.detector_rows) == 3
    row, estimate = rig.detector_rows[-1]
    assert row["detect"]["error"] == "tool_timeout"
    assert estimate.state is TrackState.LOST
    assert row["command"]["mode"] == "lock"


def test_trace_joins_png_detection_track_bridge_dispatch_and_post_dispatch_readback():
    rig = Rig(provider=lambda _: [MARKER])
    try:
        rig.submit()
        rig.accept()
        first = rig.tickets[-1]
        rig.feedback = {
            "received_monotonic_ns": first.started_ns + 1,
            "vehicle_ms": first.started_vehicle_ms + 1,
        }
        rig.submit()
        rig.hold_next = True
        rig.accept()
        assert len(rig.detector_rows) == 1
        assert rig.detector_rows[0][1].state is TrackState.REACQUIRING
        ticket = rig.tickets[-1]
        commanded = rig.bridge.last_result
        sequence = len(rig.sent)
        rig.step()
        assert len(rig.sent) == sequence
        assert len(rig.detector_rows) == 1

        rig.dispatch(ticket)
        actual = {
            "received_monotonic_ns": ticket.started_ns + 1,
            "vehicle_ms": ticket.started_vehicle_ms + 1,
            "actual_deg": {**LEVEL, "yaw": 47.0},
            "failure_flags": 0,
        }
        # Each clock must independently show the readback came after dispatch.
        rig.feedback = {**actual, "vehicle_ms": ticket.started_vehicle_ms}
        rig.step()
        assert len(rig.detector_rows) == 1
        rig.feedback = {**actual, "received_monotonic_ns": ticket.started_ns}
        rig.step()
        assert len(rig.detector_rows) == 1
        rig.feedback = actual
        rig.step()
        assert len(rig.detector_rows) == 2
    finally:
        rig.host.close()

    row, estimate = rig.detector_rows[-1]
    frame = rig.frames[-1]
    with Image.open(io.BytesIO(frame.image_bytes)) as image:
        assert (image.format, image.size, image.getpixel((0, 0))) == ("PNG", (8, 8), (1, 2, 3))
    assert row["message_type"] == "collector_x1_detector_frame"
    assert row["sim_stamp_ns"] == rig.capture.sample.sensor_stamp_ns
    assert row["frame_id"] == frame.frame_id == f"rgb-{row['sim_stamp_ns']}"
    assert row["frame_sha256"] == frame.frame_sha256 == sha256(frame.image_bytes).hexdigest()
    assert row["captured_ms"] == frame.captured_ms
    assert row["capture_calibration"] == {
        "width": 8,
        "height": 8,
        "fx": 4.0,
        "fy": 4.0,
        "cx": 4.0,
        "cy": 4.0,
        "distortion": (),
        "extrinsics": {},
    }
    assert row["capture_body_deg"] == CAPTURE_BODY
    assert row["capture_gimbal"]["captured_ms"] == frame.captured_ms - 5
    assert row["capture_gimbal"]["readback"]["actual_deg"] == pytest.approx({**LEVEL, "yaw": 10.0})
    assert row["detect"]["ok"] is True
    detected = row["detect"]["data"]
    assert detected["frame_id"] == row["frame_id"]
    assert detected["frame_sha256"] == row["frame_sha256"]
    assert detected["manifest_sha256"] == CONFIG.manifest_sha256
    assert detected["weights_sha256"] == CONFIG.artifact.sha256
    (detection,) = detected["detections"]
    assert detection["canonical_label"] == "marker"
    assert detection["bbox_xyxy_norm"] == list(MARKER.bbox_xyxy_norm)
    assert estimate.state is TrackState.LOCKED
    assert estimate.evidence == "observed"
    assert estimate.source_frame_id == frame.frame_id
    assert row["tracker"]["state"] == estimate.state
    assert row["tracker"]["evidence"] == estimate.evidence
    assert row["command"] == commanded
    assert row["command"]["target_ref"] == {
        "kind": "detector_track",
        "track_id": estimate.track_id,
        "frame_id": frame.frame_id,
        "frame_sha256": frame.frame_sha256,
    }
    assert row["command_sequence"] == sequence
    assert rig.sent[sequence - 1] == (commanded["quaternion"], commanded["transport_flags"])
    assert row["dispatch_monotonic_ns"] == ticket.started_ns
    assert row["dispatch_vehicle_ms"] == ticket.started_vehicle_ms
    assert row["readback"] == actual
    assert row["readback_status"] == "measured"
    assert frame.captured_ms <= detected["completed_ms"] <= row["decision_monotonic_ms"]
    assert row["decision_monotonic_ms"] * 1_000_000 < row["dispatch_monotonic_ns"]
    assert {
        "message_type": "host_horizon_dispatch",
        "sequence": sequence,
        "send_started_monotonic_ns": ticket.started_ns,
        "send_started_vehicle_ms": ticket.started_vehicle_ms,
    } in rig.host_rows


@pytest.mark.parametrize(
    ("opts", "expected"),
    [
        (["--detector-provider", "CUDAExecutionProvider"], "requires --detector-manifest"),
        (["--detector-manifest", "model.json"], "explicit fresh SITL output"),
        (["--gimbal-eval", "--detector-manifest", "model.json"], "explicit fresh SITL output"),
    ],
)
def test_cli_rejects_detector_outside_isolated_gimbal_eval(opts, expected, capsys):
    from scripts.realworld import long_range_flight

    with pytest.raises(SystemExit, match="2"):
        long_range_flight.main(["5", *opts])
    assert expected in capsys.readouterr().err


@pytest.mark.parametrize("provider", [None, "CUDAExecutionProvider"])
def test_cli_uses_pr1_for_onnx_before_any_collection(provider, monkeypatch, tmp_path):
    from multidetect.sim_teacher import x1_detector_config, x1_detector_onnx
    from scripts.realworld import long_range_flight

    manifest = tmp_path / "model.json"
    out = tmp_path / "isolated-output"
    calls = []

    def validate(path, **kwargs):
        calls.append((path, kwargs))
        raise x1_detector_config.DetectorConfigError("manifest rejected")

    monkeypatch.setattr(x1_detector_config, "load_detector_config", validate)
    with pytest.raises(SystemExit, match="2"):
        long_range_flight.main(
            [
                "5",
                str(tmp_path / "scenario.json"),
                str(out),
                "--plan-only",
                "--gimbal-eval",
                "--gimbal-bridge-stabilize",
                "--detector-manifest",
                str(manifest),
                *(["--detector-provider", provider] if provider else []),
            ]
        )
    assert calls == [
        (
            manifest,
            {
                "artifact_format": "onnx",
                "provider": provider or "CPUExecutionProvider",
                "probe_provider": x1_detector_onnx.probe_onnx_provider,
            },
        )
    ]
    assert not out.exists()


def test_collector_rejects_attachment_before_detector_model_loading(monkeypatch):
    from multidetect.sim_teacher import x1_detector_onnx
    from scripts import collect_sim_teacher_episodes

    def never_load(_):
        pytest.fail("model loaded for a caller-owned simulator")

    monkeypatch.setattr(x1_detector_onnx, "build_onnx_provider", never_load)
    with pytest.raises(ValueError, match="owned isolated X1"):
        collect_sim_teacher_episodes.run_episode(
            SimpleNamespace(attach_container="external-sim"),
            Path("truth.json"),
            0,
            detector_config=CONFIG,
        )


def test_opt_in_census_seals_expected_frame_set_even_without_feedback():
    rig = Rig(provider=lambda frame: ())
    recorded = []
    rig.detector.record_census = recorded.append
    try:
        rig.submit()
        rig.accept()
        assert not recorded
    finally:
        rig.host.close()
    rig.host.close()  # The transport shutdown hook can also close the loop.
    row, _ = rig.detector_rows[-1]
    assert row["readback_status"] == "unavailable"
    assert recorded == [{"message_type": "collector_x1_detector_census", "frames": [
        {key: row[key] for key in ("frame_id", "sim_stamp_ns", "captured_ms", "frame_sha256")}
    ]}]
