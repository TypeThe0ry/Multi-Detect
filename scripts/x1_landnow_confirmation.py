"""Stage and record the opt-in, SITL-only low-pad confirmation case."""

import json
from argparse import ArgumentParser
from hashlib import file_digest, sha256
from pathlib import Path
from subprocess import Popen, TimeoutExpired
from time import monotonic_ns, sleep

from multidetect.autonomy.x1_request_wire import VisibleTicketFacts, recovery_values
from scripts import x1_propulsion_lowpad as lowpad

CASE = "mc-propulsion-loss-land-now-confirmation"
FILES = {
    "case": f"x1-{CASE}-case.json",
    "scope": f"x1-assumed-sim-bounds-iowa-{CASE}.json",
    "fault": f"x1-{CASE}-faults-v1.json",
    "companion": f"x1-{CASE}-evidence-v1.json",
}


def encode(document):
    return (json.dumps(document, indent=2, sort_keys=True) + "\n").encode()


def digest(data):
    return sha256(data).hexdigest()


def documents():
    parent = lowpad.verify_scope()
    dynamics = parent["dynamics"]
    common = {"case": CASE, "basis": "ASSUMED_SIM", "scope": "SITL-only"}
    fault = json.loads(lowpad.SCHEDULE.read_bytes())
    fault.update(
        common,
        schema="x1.sitl.lowpad-confirmation-fault.v1",
        parent_schedule_sha256=parent["schedule_sha256"],
        trigger="first_armed_airborne_mc_hold_at_pad_centre_with_qualified_sweep",
    )
    case = dict(
        common,
        schema="x1.sitl.lowpad-confirmation-case.v1",
        opt_in=True,
        wire_v=2,
        attempts=1,
        retries=0,
        expected=["land-now", 0],
        seed=parent["seed"],
        entry_enu_xy_m=parent["lowpad_world"]["pad_surface_enu_m"][:2],
        nominal_horizontal_velocity_enu_mps=[0, 0],
        nominal_contact_gap_m=dynamics["contact_gap_nominal_m"],
        max_contact_gap_m=dynamics["contact_gap_upper_m"],
        survey_radius_m=16,
        physical_pad_half_width_m=6,
        landing_adapter="PX4 AUTO.LAND at current XY",
        live_admission="pending_evidence",
    )
    scope = dict(
        common,
        schema="x1.sitl.lowpad-confirmation-scope.v1",
        parent_template_sha256=lowpad.TEMPLATE_SHA,
        parent=parent,
        case_sha256=digest(encode(case)),
        fault_sha256=digest(encode(fault)),
    )
    companion = dict(
        common,
        schema="x1.sitl.lowpad-confirmation-evidence.v1",
        scope_sha256=digest(encode(scope)),
        status="shadow",
        review_sha256=None,
        required=[
            "same_frame_battery",
            "physics_step_pack_power",
            "independent_hard_clock",
            "same_boot_contact",
            "independent_cutoff_sweep",
            "one_shot_land_delay_audit",
        ],
        raw_gz_topics={
            "cutoff": parent["gazebo_topics"]["scope"] + "/readback",
            "sim_clock": "/world/" + parent["lowpad_world"]["name"] + "/stats",
            "pack_power": parent["gazebo_topics"]["scope"] + "/pack_power_w",
        },
        raw_external=[
            "px4_hrt_host_pairing",
            "native_commands_ack_mode",
            "contact_topic",
            "pack_power_provenance",
            "hard_clock",
        ],
    )
    return dict(case=case, scope=scope, fault=fault, companion=companion)


def verify():
    docs = documents()
    for role, filename in FILES.items():
        if (lowpad.CONFIG / filename).read_bytes() != encode(docs[role]):
            raise ValueError(f"{role} bytes differ from the generated case")
    return docs


def cpu_facts(docs, *, h, remove=None):
    """CPU witness. Pack voltage/SOC and the delay audit are #158 fixture inputs."""
    scope = docs["scope"]["parent"]
    dynamics = scope["dynamics"]
    seconds = dynamics["immediate_seconds_upper_s"]
    battery = (54.1, 54.3)
    demand = dynamics["power_w"][1] * seconds / 3600
    n = tuple(recovery_values({"n": (0, 0, demand, 0, seconds, 143)}, quantizing=True)["n"])
    preview, key = lowpad.replay(
        scope, n=n, battery_wh=battery, wait_s=docs["fault"]["earliest_next_land_s"]
    )
    if key != ("land-now", 0) or preview.u is None:
        raise ValueError("parent propulsion producer did not issue the CPU witness")
    facts = {"b": battery, "f": 18, "h": h, "n": n, "u": preview.u}
    if remove is not None:
        del facts[remove]
    return VisibleTicketFacts(**facts)


def stage(base_world, output, docs):
    output.mkdir(parents=True, exist_ok=False)
    parent = docs["scope"]["parent"]
    world = output / "world.sdf"
    model = output / "model.sdf"
    result = {
        "case": CASE,
        "basis": "ASSUMED_SIM",
        "scope": "SITL-only",
        "sitl_runs": 0,
        "scope_sha256": digest(encode(docs["scope"])),
        "world_sha256": lowpad.stage_world(world, parent, base_world),
        "model_sha256": lowpad.stage_model(model, parent),
        "live_gate": lowpad.LIVE_GATE,
    }
    (output / "stage.json").write_bytes(encode(result))
    print(encode(result).decode(), end="")


def collect(output, docs, *, contact_topic, seconds):
    """Record one window on an operator-owned Gazebo transport partition."""
    topics = {**docs["companion"]["raw_gz_topics"], "contact": contact_topic}
    if len(set(topics.values())) != len(topics):
        raise ValueError("contact topic must be distinct")
    output.mkdir(parents=True, exist_ok=False)
    started = monotonic_ns()
    record = {
        "case": CASE,
        "basis": "ASSUMED_SIM",
        "scope": "SITL-only",
        "retries": 0,
        "scope_sha256": digest(encode(docs["scope"])),
        "topics": topics,
        "start_monotonic_ns": started,
        "status": "incomplete",
    }
    processes = {}
    try:
        for name, topic in topics.items():
            with (
                (output / f"{name}.pbtxt").open("xb") as stdout,
                (output / f"{name}.stderr").open("xb") as stderr,
            ):
                processes[name] = Popen(
                    ["stdbuf", "-oL", "gz", "topic", "-e", "-t", topic],
                    stdout=stdout,
                    stderr=stderr,
                )
        deadline = started + seconds * 1_000_000_000
        while monotonic_ns() < deadline:
            if any(child.poll() is not None for child in processes.values()):
                raise RuntimeError("Gazebo subscriber exited early")
            sleep(min(1, max(0, (deadline - monotonic_ns()) / 1_000_000_000)))
    finally:
        for child in processes.values():
            if child.poll() is None:
                child.terminate()
        for name, child in processes.items():
            try:
                child.wait(timeout=5)
            except TimeoutExpired:
                child.kill()
                child.wait()
            record.setdefault("subscriber_exit", {})[name] = child.returncode
        record["end_monotonic_ns"] = monotonic_ns()
        record["capture_bytes"] = {
            name: (output / f"{name}.pbtxt").stat().st_size
            for name in topics
            if (output / f"{name}.pbtxt").is_file()
        }
        (output / "capture.json").write_bytes(encode(record))
    if not all(record["capture_bytes"].get(name, 0) for name in topics):
        raise RuntimeError("missing raw Gazebo stream")
    record["status"] = "raw_gazebo_only"
    record["capture_sha256"] = {}
    for name in topics:
        with (output / f"{name}.pbtxt").open("rb") as stream:
            record["capture_sha256"][name] = file_digest(stream, "sha256").hexdigest()
    (output / "capture.json").write_bytes(encode(record))


def main():
    parser = ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    sub.add_parser("generate")
    sub.add_parser("verify")
    staging = sub.add_parser("stage")
    staging.add_argument("--base-world", type=Path, required=True)
    staging.add_argument("--output", type=Path, required=True)
    recording = sub.add_parser("collect")
    recording.add_argument("--output", type=Path, required=True)
    recording.add_argument("--contact-topic", required=True)
    recording.add_argument("--seconds", type=int, required=True)
    args = parser.parse_args()
    if args.mode == "generate":
        for role, document in documents().items():
            path = lowpad.CONFIG / FILES[role]
            raw = encode(document)
            if not path.exists():
                with path.open("xb") as stream:
                    stream.write(raw)
            elif path.read_bytes() != raw:
                raise ValueError(f"generated file collision: {path}")
    docs = verify()
    if args.mode == "stage":
        stage(args.base_world, args.output, docs)
    elif args.mode == "collect":
        if args.seconds <= 0 or not args.contact_topic.startswith("/"):
            parser.error("a positive duration and absolute contact topic are required")
        collect(args.output, docs, contact_topic=args.contact_topic, seconds=args.seconds)
    else:
        print(f"{CASE} {digest(encode(docs['scope']))}")


if __name__ == "__main__":
    main()
