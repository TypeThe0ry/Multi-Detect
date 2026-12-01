"""Scoped CPU preflight for the X1 low-pad propulsion-cutoff scenario."""

from hashlib import sha256
import json
from pathlib import Path
import xml.etree.ElementTree as ET

from multidetect.autonomy.serialization import canonical_sha256, strict_json_loads
from multidetect.autonomy.x1_mission_first import Bounds
from multidetect.autonomy.x1_request_wire import VisibleTicketFacts, render_x1_request
from multidetect.autonomy.x1_visible_battery import battery_from_visible_wh
from multidetect.autonomy.x1_visible_calibration import PX4_PIN, FrameStamp, SitlIdentity
from multidetect.autonomy.x1_visible_evidence import select_v2
from multidetect.autonomy.x1_visible_flight import DELAY_FAMILIES, DelayClass
from multidetect.sim_teacher.x1_mc_propulsion import (
    CASE_ID, PROFILE_ID, DelayAudit, PropulsionSample, preview_propulsion_flight, propulsion_readback,
)

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "configs/simulation"
TEMPLATE = CONFIG / "x1-assumed-sim-bounds-iowa-mission-first-mc-propulsion-lowpad.json"
SCHEDULE = CONFIG / "x1-mc-propulsion-cutoff-lowpad-v1.json"
PAD = CONFIG / "x1-iowa-mc-propulsion-lowpad.sdf"
MODEL = ROOT / "simulation/gazebo/models/delta_tailsitter/model.sdf"
PLUGIN_DIR = ROOT / "simulation/gazebo/plugins/x1_propulsion_cutoff"
PLUGIN_SOURCES = ("CMakeLists.txt", "CutoffBudget.hh", "PackPowerStep.hh", "PropulsionCutoff.cc")
MOTOR_TOPIC = "/model/delta_tailsitter_gimbal_cam/command/motor_speed"
SCOPE_TOPIC = "/multidetect/x1/propulsion_lowpad"
LIVE_GATE = ("ASSUMED_SIM low-pad live admission unavailable: missing physics-step pack power, "
             "same-boot pad and cutoff sweep, and one-shot LAND delay audit")
WORLD_NAME = "x1_iowa_mc_propulsion_lowpad"
WORLD_SETTINGS = ("physics", "gravity", "spherical_coordinates")
TEMPLATE_SHA = "2b2c2ee4bca11e865c31ed23eaebdfcc0e48945c602107bf205e1792db49fa37"


def expected_template():
    from scripts import generate_x1_assumed_sim_bounds as assumptions

    return {
        "basis": "ASSUMED_SIM", "scope": "SITL-only", "profile": PROFILE_ID, "case": CASE_ID,
        "seed": 91000, "image_id": assumptions.IMAGE_ID, "px4_revision": PX4_PIN,
        "base_world_sha256": assumptions.WORLD_SHA,
        "lowpad_world": {"name": WORLD_NAME, "inherited_settings": list(WORLD_SETTINGS),
                         "pad_surface_enu_m": [0, 0, 0]},
        "schedule_sha256": sha256(SCHEDULE.read_bytes()).hexdigest(),
        "pad_sha256": sha256(PAD.read_bytes()).hexdigest(),
        "model_sha256": sha256(MODEL.read_bytes()).hexdigest(),
        "plugin_source_sha256": {name: sha256((PLUGIN_DIR / name).read_bytes()).hexdigest()
                                 for name in PLUGIN_SOURCES},
        "px4_native_parameters": {"value": {"MPC_XY_CRUISE": 5, "MPC_LAND_SPEED": 0.7,
                                             "MPC_LAND_ALT1": 10, "MPC_LAND_ALT3": 1,
                                             "MPC_LAND_CRWL": 0.3}},
        "gazebo_topics": {"input": MOTOR_TOPIC, "scope": SCOPE_TOPIC},
        "dynamics": {
            "energy_wh": [3.9, 4.0], "power_w": [900, 1300], "overhead_s": [0.25, 0.5],
            "contact_gap_nominal_m": 1.25, "contact_gap_upper_m": 1.5,
            "upward_speed_upper_mps": 0.3, "down_accel_lower_mps2": 4.0,
            "horizontal_speed_upper_mps": 2, "immediate_seconds_upper_s": 10, "physics_step_ns": 4_000_000,
        },
    }


def verify_scope(template=TEMPLATE, *, schedule=SCHEDULE, pad=PAD, seed=91000):
    raw = template.read_bytes()
    parsed = strict_json_loads(raw, name=str(template))
    if type(parsed) is not dict or canonical_sha256(parsed) != canonical_sha256(expected_template()):
        raise ValueError("propulsion template fields mismatch")
    if sha256(raw).hexdigest() != TEMPLATE_SHA:
        raise ValueError("propulsion template SHA-256 mismatch")
    if (type(seed) is not int or seed != parsed["seed"]
            or sha256(schedule.read_bytes()).hexdigest() != parsed["schedule_sha256"]
            or sha256(pad.read_bytes()).hexdigest() != parsed["pad_sha256"]):
        raise ValueError("propulsion seed, schedule or pad mismatch")
    return parsed


def stage_model(output, document):
    """Write the scoped asset. Stock motor plugins consume the gated ECM command."""
    source = MODEL.read_bytes()
    if sha256(source).hexdigest() != document["model_sha256"]:
        raise ValueError("propulsion source model bytes changed")
    tree = ET.ElementTree(ET.fromstring(source))
    model = tree.getroot().find("model")
    motors = [plugin for plugin in model.findall("plugin")
              if plugin.get("name") == "gz::sim::systems::MulticopterMotorModel"]
    if (len(motors) != 4 or {plugin.findtext("motorNumber") for plugin in motors} != {"0", "1", "2", "3"}
            or any(plugin.findtext("commandSubTopic") != "command/motor_speed" for plugin in motors)):
        raise ValueError("propulsion scope requires exactly the four original command routes")
    for plugin in motors:
        # Leave no direct stock motor subscription to the PX4 topic.
        plugin.find("commandSubTopic").text = "multidetect/propulsion_no_direct_motor_command"
    gate = ET.Element("plugin", name="multidetect::x1::PropulsionCutoff", filename="libx1_propulsion_cutoff.so")
    ET.SubElement(gate, "motorInput").text = document["gazebo_topics"]["input"]
    ET.SubElement(gate, "scopeTopic").text = document["gazebo_topics"]["scope"]
    model.insert(0, gate)
    with output.open("xb") as stream:
        tree.write(stream, encoding="utf-8", xml_declaration=True)
    return sha256(output.read_bytes()).hexdigest()


def stage_world(output, document, base_world, *, pad=PAD):
    """Stage the pinned pad alone while retaining Iowa's physics and datum."""
    source, pad_bytes = base_world.read_bytes(), pad.read_bytes()
    if sha256(source).hexdigest() != document["base_world_sha256"]:
        raise ValueError("low-pad base world SHA-256 mismatch")
    if sha256(pad_bytes).hexdigest() != document["pad_sha256"]:
        raise ValueError("low-pad collision model SHA-256 mismatch")
    original = ET.fromstring(source).find("world")
    pad_sdf = ET.fromstring(pad_bytes)
    root = ET.Element("sdf", version=pad_sdf.get("version"))
    world = ET.SubElement(root, "world", name=document["lowpad_world"]["name"])
    for name in document["lowpad_world"]["inherited_settings"]:
        elements = original.findall(name)
        if len(elements) != 1:
            raise ValueError(f"low-pad base world requires one {name} element")
        world.append(elements[0])
    ET.SubElement(world, "plugin", filename="gz-sim-physics-system", name="gz::sim::systems::Physics")
    ET.SubElement(world, "plugin", filename="gz-sim-contact-system", name="gz::sim::systems::Contact")
    ET.SubElement(world, "plugin", filename="gz-sim-user-commands-system", name="gz::sim::systems::UserCommands")
    world.append(pad_sdf.find("model"))
    with output.open("xb") as stream:
        ET.ElementTree(root).write(stream, encoding="utf-8", xml_declaration=True)
    return sha256(output.read_bytes()).hexdigest()


def replay_request():
    return {
        "schema": "x1.contingency.request.v1", "request_id": "cpu:1", "event_id": 1,
        "deadline_ms": 4000, "native_owner": None, "remaining_plan_sha256": "a" * 64,
        "actions": ["continue", "return", "land-now", "retask"], "hold_refs": [],
        "capabilities": ["airframe:x1"],
        "state": {"mission_id": "sample", "revision": 1, "t_ms": 1000,
                  "telemetry": {"vtol": {"age_ms": 20, "state": "mc"}}},
    }


def replay(vector, *, n=(0, 0, 3.7, 0, 10, 143), wait_s=18, battery_wh=(54.1, 54.3),
           change=lambda sample: sample):
    """The explicit CPU fixture uses synthetic same-frame readbacks from the design."""
    dynamics = vector["dynamics"]
    digest = canonical_sha256({"template_sha256": TEMPLATE_SHA, "dynamics": dynamics})
    suffix = "a" * 64
    identity = SitlIdentity("cpu-fixture", "cpu-fixture", vector["base_world_sha256"], vector["model_sha256"],
                            "c" * 64, "isolated-sitl", "cpu-fixture", "cpu-boot", 1, 1)
    frame = FrameStamp(identity, "cpu-pad", 1_000_000, 2_000_000, 0, "b" * 64, 1)
    audit = tuple(DelayAudit(DelayClass(family, False, wait_s, 0) if family == "later_land"
                             else DelayClass(family, True), canonical_sha256(["cpu-fixture", family]))
                  for family in sorted(DELAY_FAMILIES))
    # This row is a CPU fixture of the plugin's JSON schema, not Gazebo telemetry.
    motor_step = json.dumps({
        "sim_ns": 1_000_000_000, "state": 1, "armed_sim_ns": 1_000_000_000,
        "energy_wh": dynamics["energy_wh"][1], "all_commands_cut": False,
        "pack_sample": [996_000_000, 1100], "joint_rad_s": [70, -70, 70, -70],
        "base_pose_enu": [0, 0, 1.67, 1, 0, 0, 0], "base_velocity_enu": [0, 0, 0],
    }, separators=(",", ":"))
    sample = change(PropulsionSample(
        frame, frame.hrt_us, frame.received_us, frame.timebase, digest, suffix,
        1_000_000_000, motor_step, canonical_sha256(["cpu-fixture", "pad"]),
        (0, 1, 2, 3), True, True, Bounds(*dynamics["energy_wh"]), Bounds(*dynamics["power_w"]),
        Bounds(*dynamics["overhead_s"]), dynamics["contact_gap_upper_m"],
        dynamics["upward_speed_upper_mps"], dynamics["down_accel_lower_mps2"], audit,
    ))
    readback = propulsion_readback(frame, sample, dynamics_sha256=digest, envelope=dynamics)
    preview = preview_propulsion_flight(frame, readback, registered_dynamics=digest, installed_suffix=suffix,
                                        mode="mc", battery=battery_from_visible_wh(battery_wh, 95.04),
                                        n=n, l_rows=[])
    rendered = render_x1_request(task="Survey the low pad", base_request=replay_request(),
                                 wire=VisibleTicketFacts(b=battery_wh, f=34, h=(), n=n, u=preview.u))
    return preview, select_v2(rendered.request).key
