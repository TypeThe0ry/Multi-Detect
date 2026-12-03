"""CPU checks of exact-time joins and lossless optional segmentation transport."""

import io
import struct
import sys
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from multidetect.sim_teacher.streams import SensorStreamReader
from scripts.gazebo_segmentation_wire import (
    build_segmentation_wire_record,
    normalize_labels_map,
    read_segmentation_wire_frame,
)
from scripts.gazebo_depth_wire import ROTOR_VELOCITY_SLOWDOWN

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from scripts.sim_teacher_frame_server import (  # noqa: E402
    ODOMETRY_VELOCITY_BOUND_ERROR,
    Candidate,
    ExactSegmentationPairer,
    LatestCandidate,
    OdometrySamplePolicy,
    _frame_joint_state,
    _joint_sample_from_message,
    encode_candidate,
)


def _candidate(stamp=100):
    return Candidate(
        stamp, 2, 1, b"\x01\x02\x03\x04\x05\x06", stamp,
        {"stamp_ns": stamp, "latitude_deg": 1.0, "longitude_deg": 2.0, "altitude_m": 3.0},
        {"stamp_ns": stamp, "position_east_m": 0, "position_north_m": 0,
         "position_up_m": 3, "orientation_x": 0, "orientation_y": 0,
         "orientation_z": 0, "orientation_w": 1, "velocity_forward_mps": 0,
         "velocity_left_mps": 0, "velocity_up_mps": 0,
         "attitude_covariance_enu_rad2": (1.0, 0, 0, 0, 1.0, 0, 0, 0, 1.0)},
        stamp, struct.pack("<ff", 1, 2), 2, 1,
    )


def _contract():
    return {"source_topic": "/depth", "calibration_id": "depth-v1",
            "calibration_sha256": "a" * 64, "registration_mode": "registered_to_rgb",
            "coordinate_space": "rgb_pixel_aligned", "distance_semantics": "optical_axis_z_m",
            "minimum_depth_m": 0.1, "maximum_depth_m": 100, "fx_px": 1,
            "fy_px": 1, "cx_px": 1, "cy_px": 0.5}


@pytest.mark.parametrize("seg_first", [True, False])
def test_join_requires_exact_stamp_and_handles_both_callback_orders(seg_first):
    latest = LatestCandidate()
    pairer = ExactSegmentationPairer(latest, maximum_samples=2)
    candidate = _candidate()
    pairer.put_seg(99, 2, 1, bytes(6), "/seg")
    assert latest.latest is None
    if seg_first:
        pairer.put_seg(100, 2, 1, bytes([255, 1, 42, 2, 0, 43]), "/seg")
        pairer.put_rgb(candidate)
    else:
        pairer.put_rgb(candidate)
        assert latest.latest is None
        pairer.put_seg(100, 2, 1, bytes([255, 1, 42, 2, 0, 43]), "/seg")
    assert latest.latest.segmentation == bytes([255, 1, 42, 2, 0, 43])
    for stamp in range(101, 120):
        pairer.put_rgb(_candidate(stamp))
    assert len(pairer.rgb) == 2
    pairer.put_seg(99, 2, 1, bytes(6), "/seg")
    assert latest.latest.stamp_ns == 100


def test_one_odometry_velocity_spike_is_dropped_then_stream_recovers() -> None:
    policy = OdometrySamplePolicy(max_consecutive_rejections=3)

    assert policy.reject(ValueError(ODOMETRY_VELOCITY_BOUND_ERROR)) == "drop"
    assert policy.velocity_rejections == 1
    policy.accepted()
    assert policy.consecutive_rejections == 0
    assert policy.reject(ValueError(ODOMETRY_VELOCITY_BOUND_ERROR)) == "drop"
    assert policy.velocity_rejections == 2


def test_persistent_odometry_velocity_spikes_fail_closed() -> None:
    policy = OdometrySamplePolicy(max_consecutive_rejections=3)

    assert policy.reject(ValueError(ODOMETRY_VELOCITY_BOUND_ERROR)) == "drop"
    assert policy.reject(ValueError(ODOMETRY_VELOCITY_BOUND_ERROR)) == "drop"
    assert policy.reject(ValueError(ODOMETRY_VELOCITY_BOUND_ERROR)) == "fail"
    assert policy.velocity_rejections == 3
    assert policy.max_observed_consecutive_rejections == 3


def test_raw_labels_map_strips_padding_without_channel_swap():
    message = SimpleNamespace(width=2, height=1, step=8, pixel_format_type=3,
                              data=bytes([255, 1, 42, 2, 0, 43, 99, 99]))
    assert normalize_labels_map(message) == bytes([255, 1, 42, 2, 0, 43])
    message.pixel_format_type = 8
    with pytest.raises(ValueError, match="RGB_INT8"):
        normalize_labels_map(message)


def test_optional_companion_roundtrip_and_identical_nearest_resize():
    labels = bytes([255, 1, 42, 2, 0, 43])
    candidate = replace(_candidate(), segmentation=labels, segmentation_topic="/seg")
    record = encode_candidate(candidate, 0, _contract(), (1, 1), (1, 1), "FLOAT32_M")
    reader = SensorStreamReader(io.BytesIO(record), depth_binding=_contract(),
                                segmentation_topic="/seg", max_frames=1).start()
    sample = reader.wait_first_frame(2)
    assert sample.rgb == bytes([1, 2, 3])
    np.testing.assert_array_equal(sample.segmentation, [[[255, 1, 42]]])
    assert sample.segmentation_info["source_stamp_ns"] == sample.sensor_stamp_ns
    reader.stop()
    # Disabled mode still parses exactly the existing RGB/depth record.
    record = encode_candidate(_candidate(), 0, _contract(), (2, 1), (2, 1), "FLOAT32_M")
    reader = SensorStreamReader(io.BytesIO(record), depth_binding=_contract(), max_frames=1).start()
    sample = reader.wait_first_frame(2)
    assert sample.segmentation is None
    assert sample.joint_state is None
    reader.stop()


def test_gazebo_joint_state_is_bound_to_rgb_stamp_and_roundtrips():
    joints = []
    values = {
        "rotor_0_joint": (0.1, 11.0),
        "rotor_1_joint": (0.2, -12.0),
        "rotor_2_joint": (0.3, 13.0),
        "rotor_3_joint": (0.4, -14.0),
        "cgo3_camera_joint": (-0.5, 0.6),
        "cgo3_vertical_arm_joint": (0.7, -0.8),
        "cgo3_horizontal_arm_joint": (0.9, 1.0),
    }
    for name, (position, velocity) in values.items():
        joints.append(
            SimpleNamespace(
                name=name,
                axis1=SimpleNamespace(position=position, velocity=velocity),
            )
        )
    message = SimpleNamespace(
        header=SimpleNamespace(stamp=SimpleNamespace(sec=0, nsec=95)),
        joint=joints,
    )
    state = _frame_joint_state(_joint_sample_from_message(message), 100)
    assert state is not None
    assert state["timestamp_ns"] == 100
    assert state["source_timestamp_ns"] == 95
    assert state["source_skew_ns"] == 5
    assert state["gimbal_joint_state"]["position_rad"] == {
        "pitch": -0.5,
        "yaw": 0.7,
        "roll": 0.9,
    }
    assert state["propeller_joint_state"]["angles_rad"] == [0.1, 0.2, 0.3, 0.4]
    assert state["propeller_joint_state"]["spin_rad_s"] == [11.0, -12.0, 13.0, -14.0]
    assert state["propeller_joint_state"]["velocity_slowdown"] == ROTOR_VELOCITY_SLOWDOWN
    physical_spin = (
        state["propeller_joint_state"]["spin_rad_s"][0]
        * state["propeller_joint_state"]["velocity_slowdown"]
    )
    assert physical_spin == 110.0

    record = encode_candidate(
        replace(_candidate(), joint_state=state), 0, _contract(), (2, 1), (2, 1), "FLOAT32_M"
    )
    reader = SensorStreamReader(io.BytesIO(record), depth_binding=_contract(), max_frames=1).start()
    sample = reader.wait_first_frame(2)
    assert sample.joint_state == state
    reader.stop()

    invalid_propellers = dict(state["propeller_joint_state"])
    invalid_propellers["angles_rad"] = [float("nan"), 0.2, 0.3, 0.4]
    invalid_state = {**state, "propeller_joint_state": invalid_propellers}
    with pytest.raises(ValueError, match="finite"):
        encode_candidate(
            replace(_candidate(), joint_state=invalid_state),
            1,
            _contract(),
            (2, 1),
            (2, 1),
            "FLOAT32_M",
        )

    invalid_propellers = dict(state["propeller_joint_state"])
    invalid_propellers["velocity_slowdown"] = ROTOR_VELOCITY_SLOWDOWN / 2
    invalid_state = {**state, "propeller_joint_state": invalid_propellers}
    with pytest.raises(ValueError, match="velocity_slowdown"):
        encode_candidate(
            replace(_candidate(), joint_state=invalid_state),
            1,
            _contract(),
            (2, 1),
            (2, 1),
            "FLOAT32_M",
        )


def test_joint_state_omits_incomplete_or_stale_actuator_samples():
    sample = {
        "stamp_ns": 100,
        "joints": {"rotor_0_joint": {"position_rad": 0.0, "velocity_rad_s": 0.0}},
    }
    assert _frame_joint_state(sample, 100 + 100_000_001) is None
    assert _frame_joint_state(sample, 100) is None


def test_c11_complete_frame_requires_all_gimbal_and_rotor_joints():
    joints = {
        "rotor_0_joint": {"position_rad": 0.1, "velocity_rad_s": 11.0},
        "rotor_1_joint": {"position_rad": 0.2, "velocity_rad_s": -12.0},
        "rotor_2_joint": {"position_rad": 0.3, "velocity_rad_s": 13.0},
        "rotor_3_joint": {"position_rad": 0.4, "velocity_rad_s": -14.0},
        "c11_yaw_joint": {"position_rad": 0.5, "velocity_rad_s": 0.6},
        "c11_roll_joint": {"position_rad": 0.7, "velocity_rad_s": -0.8},
        "c11_pitch_joint": {"position_rad": 0.9, "velocity_rad_s": 1.0},
    }
    sample = {"stamp_ns": 95, "joints": joints}
    state = _frame_joint_state(sample, 100, require_complete=True)
    assert state is not None
    assert state["gimbal_joint_state"]["position_rad"] == {
        "yaw": 0.5,
        "roll": 0.7,
        "pitch": 0.9,
    }
    assert state["propeller_joint_state"]["angles_rad"] == [0.1, 0.2, 0.3, 0.4]

    missing_rotor = {**joints}
    del missing_rotor["rotor_3_joint"]
    assert _frame_joint_state(
        {"stamp_ns": 95, "joints": missing_rotor}, 100, require_complete=True
    ) is None

    missing_axis = {**joints}
    del missing_axis["c11_roll_joint"]
    assert _frame_joint_state(
        {"stamp_ns": 95, "joints": missing_axis}, 100, require_complete=True
    ) is None

    assert _frame_joint_state(sample, 100 + 100_000_001, require_complete=True) is None


def test_companion_rejects_stale_missing_corrupt_or_wrong_rgb():
    metadata = {"encoding": "PANOPTIC_RGB8", "width": 1, "height": 1,
                "sequence": 0, "rgb_sensor_stamp_ns": 100, "source_stamp_ns": 100,
                "rgb_record_sha256": "a" * 64, "source_topic": "/seg"}
    arguments = {"sequence": 0, "stamp_ns": 100, "rgb_sha256": "a" * 64,
                 "width": 1, "height": 1, "source_topic": "/seg"}
    with pytest.raises(ValueError, match="exact RGB"):
        build_segmentation_wire_record({**metadata, "source_stamp_ns": 99}, bytes(3))
    record = build_segmentation_wire_record(metadata, bytes([255, 1, 42]))
    for raw, changes in [(b"", {}), (record[:-1] + b"x", {}),
                         (record, {"stamp_ns": 101}), (record, {"rgb_sha256": "b" * 64})]:
        with pytest.raises(ValueError):
            read_segmentation_wire_frame(io.BytesIO(raw), **{**arguments, **changes})


def test_collector_overlay_and_channel_are_opt_in(tmp_path, monkeypatch):
    import json

    from scripts import collect_sim_teacher_episodes as collector

    runtime = tmp_path / "runtime.json"
    runtime.write_text(json.dumps({"sensors": [{"kind": "rgb_camera"}]}))
    plan = collector.CollectionPlan("scenario", str(runtime), "truth", "explore", 1, 1, 0, "out")
    monkeypatch.setattr(collector, "build_docker_simulator_plan",
                        lambda *args, **kwargs: SimpleNamespace(command=["docker", "run", "image"]))
    environment = SimpleNamespace(name="episode")
    assert not any("model-overlays" in item for item in collector.docker_command(plan))
    assert "--segmentation" not in collector._camera_stream_command(plan, environment)
    enabled = replace(plan, segmentation=True)
    command = collector.docker_command(enabled)
    assert command[command.index("--mount") + 1].endswith(
        "target=/opt/multidetect-gazebo-models/x500_mono_cam,readonly"
    )
    assert "model-overlays" in command[command.index("--mount") + 1]
    assert "--segmentation" in collector._camera_stream_command(enabled, environment)
    command = collector._camera_stream_command(
        replace(enabled, airframe="x500_gimbal"), environment
    )
    assert command[command.index("--segmentation-topic") + 1] == (
        "/multidetect/teacher/segmentation/labels_map"
    )
    assert collector._has_registered_depth_camera("x500_gimbal")
    assert "--depth-contract-json" in command
    assert not collector._has_registered_depth_camera("x500_mono_cam")


@pytest.mark.parametrize(
    "airframe,smoke,override,request_timeout,first_frame_timeout",
    [
        ("x500_mono_cam", False, None, 17.0, 45.0),
        ("delta_tailsitter_gimbal_cam", False, None, 17.0, 45.0),
        ("delta_tailsitter", True, None, 122.0, 122.0),
        ("delta_tailsitter_gimbal_cam", False, "180", 17.0, 180.0),
        ("delta_tailsitter", True, "180", 122.0, 180.0),
    ],
)
def test_collector_first_frame_budget_does_not_use_steady_state_timeout(
    tmp_path, monkeypatch, airframe, smoke, override, request_timeout, first_frame_timeout
):
    import json
    from scripts import collect_sim_teacher_episodes as collector

    runtime = tmp_path / "runtime.json"
    runtime.write_text(json.dumps({"sensors": [{"kind": "rgb_camera"}]}))
    plan = collector.CollectionPlan("scenario", str(runtime), "truth", "explore", 1, 1, 0, "out")
    if override is None:
        monkeypatch.delenv("MULTIDETECT_SIM_FIRST_FRAME_WAIT_S", raising=False)
    else:
        monkeypatch.setenv("MULTIDETECT_SIM_FIRST_FRAME_WAIT_S", override)
    command = collector._camera_stream_command(
        replace(plan, airframe=airframe, smoke_flight=smoke), SimpleNamespace(name="episode")
    )
    assert float(command[command.index("--request-timeout-s") + 1]) == request_timeout
    assert float(command[command.index("--first-frame-timeout-s") + 1]) == first_frame_timeout


def test_gimbal_segmentation_overlay_targets_image_model_root(tmp_path):
    from scripts.collect_sim_teacher_episodes import CollectionPlan, docker_command
    from scripts.run_simulator_docker import CONTAINER_IMAGE_MODEL_ROOT

    root = Path(__file__).resolve().parents[1]
    scenario = root / "configs/scenarios/generated-v2/gen_v2_w0038.scenario.json"
    runtime = scenario.parent / "gen_v2_w0038.runtime_input.json"
    truth = scenario.parent / "gen_v2_w0038.truth.json"
    plan = CollectionPlan(
        str(scenario),
        str(runtime),
        str(truth),
        "expert_search",
        1,
        1,
        0,
        str(tmp_path),
        airframe="x500_gimbal",
        segmentation=True,
    )

    command = docker_command(plan, name="gimbal-overlay-test")
    mounts = [command[index + 1] for index, token in enumerate(command) if token == "--mount"]
    overlay = next(mount for mount in mounts if "x500_gimbal_seg" in mount)

    assert "target=/opt/px4-gazebo/share/gz/models/x500_gimbal,readonly" in overlay
    assert "target=/opt/multidetect-gazebo-models/x500_gimbal,readonly" not in overlay
    gimbal_camera = next(
        mount
        for mount in mounts
        if "target=/opt/px4-gazebo/share/gz/models/gimbal/model.sdf,readonly" in mount
    )
    assert "x500_gimbal_seg/gimbal/model.sdf" in gimbal_camera
    environment = {
        command[index + 1].split("=", 1)[0]: command[index + 1].split("=", 1)[1]
        for index, token in enumerate(command)
        if token == "--env"
    }
    assert environment["PX4_GZ_MODELS"] == CONTAINER_IMAGE_MODEL_ROOT
    assert CONTAINER_IMAGE_MODEL_ROOT in environment["GZ_SIM_RESOURCE_PATH"].split(":")
    startup = command[-1]
    assert f"export PX4_GZ_MODELS={CONTAINER_IMAGE_MODEL_ROOT};" in startup
    assert "model://gimbal" in (
        root / "simulation/gazebo/model-overlays/x500_gimbal_seg/model.sdf"
    ).read_text(encoding="utf-8")


def test_x500_overlays_publish_actual_rotor_and_gimbal_joints():
    root = Path(__file__).resolve().parents[1]
    fixed = ET.parse(root / "simulation/gazebo/model-overlays/x500_mono_cam_seg/model.sdf")
    gimbal = ET.parse(root / "simulation/gazebo/model-overlays/x500_gimbal_seg/model.sdf")

    def joint_publisher(document):
        plugins = [
            plugin
            for plugin in document.findall(".//plugin")
            if plugin.get("name") == "gz::sim::systems::JointStatePublisher"
        ]
        assert len(plugins) == 1
        assert plugins[0].get("filename") == "gz-sim-joint-state-publisher-system"
        assert plugins[0].find("topic") is None
        assert float(plugins[0].findtext("update_rate")) == 100.0
        return {element.text for element in plugins[0].findall("joint_name")}

    rotors = {f"rotor_{index}_joint" for index in range(4)}
    assert joint_publisher(fixed) == rotors
    assert joint_publisher(gimbal) == rotors | {
        "cgo3_camera_joint",
        "cgo3_vertical_arm_joint",
        "cgo3_horizontal_arm_joint",
    }


@pytest.fixture
def native_x1_plan(tmp_path, monkeypatch):
    import json

    from scripts import collect_sim_teacher_episodes as collector

    runtime = tmp_path / "runtime.json"
    runtime.write_text(json.dumps({"sensors": [{"kind": "rgb_camera"}]}), encoding="utf-8")
    monkeypatch.setattr(collector, "_takeoff_altitude_for_plan", lambda plan: (60.0, "fixture"))
    return collector.CollectionPlan(
        "scenario", str(runtime), "truth", "explore", 1, 1, 1, str(tmp_path),
        airframe="delta_tailsitter_gimbal_cam", gpu_render=False,
    )


def test_x1_native_preset_only_changes_rgb_contract(native_x1_plan):
    import json

    from scripts import collect_sim_teacher_episodes as collector

    default = native_x1_plan
    native = replace(default, camera_resolution="1280x960")
    assert "camera_resolution" not in default.to_mapping(include_docker_command=False)
    assert native.to_mapping(include_docker_command=False)["camera_resolution"] == "1280x960"
    assert replace(native, seed=2).rgb_size == (1280, 960)
    env = SimpleNamespace(name="fixture")
    baseline_cmd = collector._camera_stream_command(default, env)
    native_cmd = collector._camera_stream_command(native, env)
    assert "--require-native-rgb" not in baseline_cmd
    assert "--require-native-rgb" in native_cmd
    native_cmd.remove("--require-native-rgb")
    size_index = native_cmd.index("--rgb-size") + 1
    assert (baseline_cmd[size_index], native_cmd[size_index]) == ("640x480", "1280x960")
    native_cmd[size_index] = baseline_cmd[size_index]
    assert native_cmd == baseline_cmd
    source = json.loads(native_cmd[native_cmd.index("--expected-camera-calibration-json") + 1])
    assert (source["width_px"], source["height_px"]) == (1280, 960)

    baseline_info, native_info = map(collector._camera_info_for, (default, native))
    assert baseline_info.keys() == native_info.keys() == {"width", "height", "fx", "fy", "cx", "cy"}
    for key in native_info:
        assert native_info[key] == 2 * baseline_info[key]
    for key in ("fx", "fy", "cx", "cy"):
        assert native_info[key] == source[f"{key}_px"]

    with pytest.raises(ValueError, match="requires the X1"):
        replace(default, airframe="x500_mono_cam", camera_resolution="1280x960")
    with pytest.raises(ValueError, match="conflicts"):
        replace(default, rgb_size=(800, 600), camera_resolution="1280x960")


def test_x1_native_and_legacy_encoded_bytes(native_x1_plan):
    import hashlib

    from scripts.gazebo_depth_wire import read_depth_wire_frame
    from scripts.gazebo_sensor_stream import WIRE_HEADER_BYTES, read_wire_frame

    width, height = 1280, 960
    candidate = replace(
        _candidate(), width=width, height=height,
        bgr=bytes(range(256)) * (width * height * 3 // 256),
        depth_width=width, depth_height=height, depth=struct.pack("<f", 1.25) * (width * height),
    )
    default = native_x1_plan
    native = replace(default, camera_resolution="1280x960")
    baseline_record, native_record = (
        encode_candidate(candidate, 0, _contract(), plan.rgb_size, plan.depth_size, plan.depth_encoding)
        for plan in (default, native)
    )
    assert hashlib.sha256(baseline_record).hexdigest() == (
        "e2ffd774fa156427a64c7ab390080022c939ee573c8984f884e62ee0c2d1c231"
    )
    assert native_record[:8] == b"MDGZSIM3"
    wire = io.BytesIO(native_record)
    header, payload = read_wire_frame(wire)
    assert (header.width, header.height, header.stride) == (width, height, width * 3)
    assert header.payload_bytes == len(payload) == 3_686_400
    assert payload == candidate.bgr
    assert header.sensor_stamp_ns == candidate.stamp_ns
    assert wire.tell() == WIRE_HEADER_BYTES + len(payload)
    assert native_record[wire.tell():][:8] == b"MDGZDEP1"
    depth_contract = _contract()
    for record in (baseline_record, native_record):
        wire = io.BytesIO(record)
        rgb_header, _ = read_wire_frame(wire)
        depth = read_depth_wire_frame(
            wire, expected_sequence=rgb_header.sequence,
            expected_rgb_sensor_stamp_ns=rgb_header.sensor_stamp_ns,
            expected_rgb_record_sha256=rgb_header.sha256.hex(),
            expected_source_topic=depth_contract["source_topic"],
            expected_calibration_id=depth_contract["calibration_id"],
            expected_calibration_sha256=depth_contract["calibration_sha256"],
        )
        assert (depth.width, depth.height, depth.stride_bytes, depth.encoding) == (320, 240, 640, "UINT16_MM")
        assert depth.payload == struct.pack("<H", 1250) * (320 * 240)
        assert wire.read() == b""
    assert len(native_record) == 3_840_939


def test_native_frame_server_rejects_mismatched_source_calibration(monkeypatch, capsys):
    import json

    from scripts.sim_teacher_frame_server import main

    calibration = {
        "width_px": 640, "height_px": 480, "fx_px": 270.0, "fy_px": 270.0,
        "cx_px": 320.0, "cy_px": 240.0, "distortion": [0.0] * 5,
    }
    monkeypatch.setattr(sys, "argv", [
        "frame-server", "--rgb-size", "1280x960", "--require-native-rgb",
        "--expected-camera-calibration-json", json.dumps(calibration), "--depth-contract-json", "{}",
    ])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
    assert "requires --rgb-size to match the source camera calibration" in capsys.readouterr().err



def test_x1_native_input_letterboxes_and_maps_boxes_to_source_pixels():
    pytest.importorskip("cv2")
    from multidetect.vision import OnnxNx6Config, OnnxNx6Detector

    class Session:
        def get_inputs(self):
            return [SimpleNamespace(name="images", shape=[1, 3, 640, 640])]

        def get_providers(self):
            return ["CPUExecutionProvider"]

        def run(self, outputs, feeds):
            image = feeds["images"]
            assert image.shape == (1, 3, 640, 640)
            np.testing.assert_allclose(image[0, :, 0, 0], [114 / 255] * 3)
            np.testing.assert_allclose(image[0, :, 80, 0], [1.0, 0.0, 0.0])
            return [np.asarray([[64, 128, 320, 320, 0.9, 0]], dtype=np.float32)]

    model = OnnxNx6Detector(
        OnnxNx6Config(model_path=Path("fixture.onnx"), class_names=("car",)), session=Session()
    )
    image = np.zeros((960, 1280, 3), dtype=np.uint8)
    image[..., 2] = 255
    (box,) = model.infer_nx6(image)
    assert box == pytest.approx((128, 96, 640, 480, 0.9, 0))
