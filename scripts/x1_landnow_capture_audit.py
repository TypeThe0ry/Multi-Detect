"""Audit the low-pad cutoff budget from operator-captured Gazebo streams."""

from argparse import ArgumentParser
from hashlib import sha256
from math import isclose, isfinite
from pathlib import Path
import re

from multidetect.autonomy.serialization import strict_json_loads, strict_object
from scripts import x1_landnow_confirmation as confirmation


SCALAR = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"
POWER_ROW = re.compile(
    rf"header\s*\{{\s*stamp\s*\{{\s*(?:sec:\s*(?P<sec>\d+)\s*)?"
    rf"(?:nsec:\s*(?P<nsec>\d+)\s*)?\}}\s*\}}\s*data:\s*(?P<watts>{SCALAR})(?=\s|$)"
)
CUTOFF_ROW = re.compile(r'data:\s*("(?:[^"\\\r\n]|\\.)*")(?=\s|$)')
CUTOFF_FIELDS = frozenset({
    "sim_ns", "armed_sim_ns", "state", "energy_wh", "all_commands_cut", "pack_sample",
    "joint_rad_s", "base_pose_enu", "base_velocity_enu",
})


def _records(raw, pattern, stream_name):
    text = raw.decode("utf-8")
    end = 0
    for match in pattern.finditer(text):
        if text[end:match.start()].strip():
            raise ValueError(f"invalid {stream_name} message framing")
        end = match.end()
        yield match
    if not end or text[end:].strip():
        raise ValueError(f"empty or truncated {stream_name} stream")


def _power_samples(raw):
    samples = {}
    previous = -1
    for row in _records(raw, POWER_ROW, "pack_power"):
        sec, nsec = int(row["sec"] or 0), int(row["nsec"] or 0)
        watts = float(row["watts"])
        stamp = sec * 1_000_000_000 + nsec
        if sec > 86400 or nsec >= 1_000_000_000 or stamp <= previous or not isfinite(watts):
            raise ValueError("invalid, duplicate or out-of-order pack_power sample")
        samples[stamp] = watts
        previous = stamp
    return samples


def _cutoff_rows(raw):
    for match in _records(raw, CUTOFF_ROW, "cutoff"):
        payload = strict_json_loads(match[1], name="cutoff text payload")
        yield strict_object(strict_json_loads(payload, name="cutoff row"),
                            name="cutoff row", required=CUTOFF_FIELDS)


def _replay(raw_cutoff, raw_power, dynamics):
    step_ns = dynamics["physics_step_ns"]
    min_watts, max_watts = dynamics["power_w"]
    min_wh, max_wh = dynamics["energy_wh"]
    power = _power_samples(raw_power)
    arm_ns = previous_ns = depletion_ns = None
    wh = None
    matched_steps = 0
    for row in _cutoff_rows(raw_cutoff):
        sim_ns, armed_ns, state = (row[key] for key in ("sim_ns", "armed_sim_ns", "state"))
        observed_wh = row["energy_wh"]
        if (type(sim_ns) is not int or type(armed_ns) is not int or sim_ns < step_ns
                or type(state) is not int or type(observed_wh) not in (int, float)
                or not 0 <= observed_wh <= max_wh or type(row["all_commands_cut"]) is not bool):
            raise ValueError("invalid cutoff state fields")
        if arm_ns is None:
            if armed_ns != sim_ns or not min_wh <= observed_wh <= max_wh:
                raise ValueError("capture must begin at the qualifying arm edge")
            arm_ns, wh = sim_ns, observed_wh
        elif armed_ns != arm_ns or sim_ns != previous_ns + step_ns:
            raise ValueError("cutoff readback step gap or arm identity drift")
        previous_ns = sim_ns
        if depletion_ns is not None:
            if state != 2 or row["all_commands_cut"] is not True or observed_wh != 0:
                raise ValueError("cutoff did not stay depleted in the capture")
            continue
        stamp = sim_ns - step_ns
        watts = power.get(stamp)
        if watts is None or not min_watts <= watts <= max_watts:
            raise ValueError(f"missing or out-of-envelope source pack_power at {stamp} ns")
        pack = row["pack_sample"]
        if (type(pack) is not list or len(pack) != 2 or type(pack[0]) is not int
                or type(pack[1]) not in (int, float) or pack != [stamp, watts]):
            raise ValueError(f"source/consumed pack_power mismatch at {sim_ns} ns")
        matched_steps += 1
        if sim_ns != arm_ns:
            wh = max(0.0, wh - (step_ns / 1e9) * watts / 3600.0)
        expected_state = 2 if wh == 0 else 1
        if (state != expected_state or row["all_commands_cut"] != (expected_state == 2)
                or not isclose(wh, observed_wh, abs_tol=1e-9, rel_tol=0)):
            raise ValueError(f"cutoff budget state or debit mismatch at {sim_ns} ns")
        if state == 2:
            depletion_ns = sim_ns
    if depletion_ns is None:
        raise ValueError("capture ended before budget depletion")
    return {"step_ns": step_ns, "arm_sim_ns": arm_ns, "depleted_sim_ns": depletion_ns,
            "qualified_power_samples": matched_steps, "debited_steps": matched_steps - 1}


def audit_capture(directory: Path):
    docs = confirmation.verify()
    manifest_raw = (directory / "capture.json").read_bytes()
    manifest = strict_json_loads(manifest_raw, name="capture manifest")
    scope_sha = confirmation.digest(confirmation.encode(docs["scope"]))
    topics = docs["companion"]["raw_gz_topics"]
    roles = {*topics, "contact"}
    if (type(manifest) is not dict or manifest.get("case") != confirmation.CASE
            or manifest.get("status") != "raw_gazebo_only" or manifest.get("basis") != "ASSUMED_SIM"
            or manifest.get("scope") != "SITL-only" or manifest.get("scope_sha256") != scope_sha
            or type(manifest.get("retries")) is not int or manifest["retries"] != 0):
        raise ValueError("capture status, case or scope mismatch")
    advertised = manifest.get("topics")
    if (type(advertised) is not dict or advertised.keys() != roles
            or any(advertised[name] != topic for name, topic in topics.items())
            or not isinstance(advertised["contact"], str) or not advertised["contact"].startswith("/")
            or advertised["contact"] in topics.values()):
        raise ValueError("capture topics mismatch")
    files = {}
    hashes = manifest.get("capture_sha256")
    sizes = manifest.get("capture_bytes")
    if type(hashes) is not dict or type(sizes) is not dict or hashes.keys() != roles or sizes.keys() != roles:
        raise ValueError("capture manifest digest or size inventory mismatch")
    for role in sorted(roles):
        blob = (directory / f"{role}.pbtxt").read_bytes()
        if (not blob or type(sizes[role]) is not int or sizes[role] != len(blob)
                or hashes[role] != sha256(blob).hexdigest()):
            raise ValueError(f"raw {role} size or digest mismatch")
        files[role] = blob
    replay = _replay(files["cutoff"], files["pack_power"], docs["scope"]["parent"]["dynamics"])
    return {
        "schema": "x1.sitl.lowpad-capture-audit.v1", "case": confirmation.CASE,
        "basis": "ASSUMED_SIM", "scope": "SITL-only", "scope_sha256": scope_sha,
        "status": "raw_cutoff_replay_matched", "admission": "HOLD",
        "capture_sha256": hashes, "manifest_sha256": sha256(manifest_raw).hexdigest(),
        "pack_power_and_cutoff_replay": replay,
    }


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path, help="directory produced by x1_landnow_confirmation collect")
    args = parser.parse_args()
    try:
        report = audit_capture(args.capture)
    except (ValueError, OSError) as exc:
        parser.exit(2, f"low-pad capture audit: {exc}\n")
    print(confirmation.encode(report).decode(), end="")


if __name__ == "__main__":
    main()
