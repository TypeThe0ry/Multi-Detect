#!/usr/bin/env python3
"""Read-only PX4/Gazebo truth discovery; --launch runs the scoped X1 MC hover."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import struct
import subprocess
import sys
import tempfile
import time
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path, PurePosixPath
from threading import Event, Thread
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))
    sys.path.insert(0, str(ROOT / "src"))

from multidetect.autonomy.x1_visible_calibration import PX4_PIN  # noqa: E402
from multidetect.sim_teacher.x1_position_truth import (  # noqa: E402
    IMAGE_ID, MAX_AGE_US, SIM_UNFLAGGED, TOPIC, LiveTruthSample, fields_valid, parse_listener,
    sim_publisher_status,
)
from scripts.analyze_px4_ulog import HEADER_SIZE, MAGIC  # noqa: E402

PX4 = "/opt/px4-gazebo/bin/px4"
LOG_DIR = "/opt/px4-gazebo/log"
HOVER_SIM_S = 30
_ABSENT = re.compile(
    r"never published|(?:unknown|invalid|no such) topic|not advertised|"
    r"topic\s+[^\n]*(?:not found|did not match any known topics)",
    re.I,
)
_TOPIC = re.compile(r"[a-z][a-z0-9_]*")
_CID = re.compile(r"[0-9a-f]{64}")
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def run_command(argv, *, timeout=5):
    begin = time.monotonic_ns()
    try:
        p = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        code, stdout, stderr, error = p.returncode, p.stdout, p.stderr, None
    except (OSError, subprocess.TimeoutExpired) as exc:
        code, error = None, f"{type(exc).__name__}: {exc}"
        stdout, stderr = getattr(exc, "stdout", None) or "", getattr(exc, "stderr", None) or ""
        stdout, stderr = (
            x.decode("utf-8", "replace") if isinstance(x, bytes) else x for x in (stdout, stderr)
        )
    return {
        "argv": list(argv),
        "exit": code,
        "stdout": stdout,
        "stderr": stderr,
        "error": error,
        "host_begin_monotonic_ns": begin,
        "host_end_monotonic_ns": time.monotonic_ns(),
    }


def _missing(reason, **fields):
    return dict(status="not_available", reason=reason, **fields)


def listener_summary(commands, *, pinned_sitl=False):
    samples = []
    finite_rows = []
    live_rows = []
    for cmd in commands:
        text = cmd["stdout"]
        sample = {
            "command": cmd,
            "raw_stdout_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "valid": False,
            "publisher_observed": False,
            "nan": False,
            "non_finite": False,
        }
        try:
            if _ABSENT.search(text + "\n" + cmd["stderr"]):
                raise ValueError("topic_not_published")
            if cmd["exit"] != 0:
                raise ValueError("listener_command_failed")
            row = parse_listener(text)
            sample.update(row, publisher_observed=True)
            sample["nan"] = any(type(v) is float and math.isnan(v) for v in row.values())
            sample["non_finite"] = any(
                type(v) is float and not math.isfinite(v) for v in row.values()
            )
            sample["valid"] = fields_valid(row) and (
                not pinned_sitl or not any(row.get(k) is False for k in ("v_xy_valid", "v_z_valid"))
            )
            if sample["valid"]:
                sample["reason"] = None
            elif any(row.get(k) is False for k in ("xy_valid", "z_valid", "xy_global", "z_global", "v_xy_valid", "v_z_valid")):
                sample["reason"] = "position_or_global_validity_flag_false"
            else:
                sample["reason"] = "invalid_or_missing_fields"
            if sample["valid"]:
                finite_rows.append(row)
            if pinned_sitl:
                try:
                    reading = LiveTruthSample.read(text, cmd["host_begin_monotonic_ns"] // 1000,
                                                   cmd["host_end_monotonic_ns"] // 1000, ())
                    live_rows.append(reading)
                except (ValueError, TypeError, KeyError) as exc:
                    sample["sim_reason"] = ("mc_truth_stale" if str(exc) == "mc_truth_stale"
                                            else "mc_truth_invalid_fields")
            for k, v in row.items():
                if type(v) is float and not math.isfinite(v):
                    sample[k] = None  # Strict JSON; raw output and NaN flags remain available.
        except ValueError as exc:
            sample["reason"] = str(exc)
        sample["status"] = "ok" if sample["valid"] else "not_available"
        samples.append(sample)

    def deltas(key):
        values = [s[key] for s in samples if key in s]
        return [b - a for a, b in zip(values, values[1:], strict=False)]

    dt, dp = deltas("timestamp_sample"), deltas("timestamp")
    backwards = any(d < 0 for d in dt + dp) if dt or dp else None
    stalled = any(d == 0 for d in dt + dp) if dt or dp else None
    refs = {
        (
            r["ref_lat"],
            r["ref_lon"],
            r["ref_alt"],
            r["ref_timestamp"],
            r["xy_reset_counter"],
            r["z_reset_counter"],
        )
        for r in finite_rows
    }
    publisher_status = sim_reason = None
    if pinned_sitl and samples and len(finite_rows) < len(samples):
        if len(live_rows) != len(samples):
            sim_reason = next((s["sim_reason"] for s in samples if "sim_reason" in s),
                              "mc_truth_invalid_fields")
        elif len(live_rows) < 2:
            sim_reason = "mc_truth_insufficient_samples"
        else:
            for old, new in zip(live_rows, live_rows[1:], strict=False):
                if (not 0 <= new.host_begin_us - old.host_end_us <= MAX_AGE_US
                        or not 0 < new.host_end_us - old.host_end_us <= MAX_AGE_US):
                    sim_reason = "mc_truth_stale"
                    break
                _, sim_reason = sim_publisher_status(old.row, new.row)
                if sim_reason:
                    break
            if sim_reason is None:
                publisher_status = SIM_UNFLAGGED
                finite_rows = [reading.row for reading in live_rows]
                for sample in samples:
                    sample.update(valid=True, status="ok", reason=None, publisher_status=publisher_status)
                refs = {(r["ref_lat"], r["ref_lon"], r["ref_alt"], r["ref_timestamp"],
                         r["xy_reset_counter"], r["z_reset_counter"]) for r in finite_rows}
    position_static = (
        None if len(finite_rows) < 2 else len({(r["x"], r["y"], r["z"]) for r in finite_rows}) == 1
    )
    reason = (
        "no_samples"
        if not samples
        else "topic_not_published"
        if all(s["reason"] == "topic_not_published" for s in samples)
        else "invalid_samples"
        if len(finite_rows) != len(samples)
        else "insufficient_samples"
        if len(finite_rows) < 2
        else "timestamp_backwards"
        if backwards
        else "timestamp_stalled"
        if stalled
        else "reference_or_reset_changed"
        if len(refs) != 1
        else None
    )
    return dict(
        status="ok" if reason is None else "not_available",
        reason=reason,
        valid=reason is None,
        publisher_status=publisher_status,
        sim_reason=sim_reason,
        timebase="px4_hrt",
        instance=0,
        backwards=backwards,
        stalled=stalled,
        publisher_observed=any(s["publisher_observed"] for s in samples),
        nan=any(s["nan"] for s in samples),
        non_finite=any(s["non_finite"] for s in samples),
        reference_or_reset_changed=len(refs) > 1 if len(finite_rows) > 1 else None,
        position_static=position_static,
        # This is cadence of observed distinct HRT samples, not the publisher rate.
        observed_sample_hz=len(dt) * 1e6 / sum(dt) if dt and all(d > 0 for d in dt) else None,
        **{
            k: samples[-1].get(k) if samples else None
            for k in (
                "timestamp",
                "timestamp_sample",
                "ref_timestamp",
                "ref_lat",
                "ref_lon",
                "ref_alt",
                "xy_valid",
                "z_valid",
                "v_xy_valid",
                "v_z_valid",
                "xy_global",
                "z_global",
            )
        },
        samples=samples,
    )


def parse_uorb(text):
    """Parse rows after the uORB table header; ignore prompts and free text."""
    topics = {}
    rate_idx = None
    in_table = False
    for line in _ANSI.sub("", text).splitlines():
        tokens = line.lower().split()
        if tokens[:2] == ["topic", "name"] and "inst" in tokens:
            in_table = True
            rate_idx = tokens.index("rate") - 1 if "rate" in tokens else None
        elif in_table and len(tokens) >= 2 and _TOPIC.fullmatch(tokens[0]) and tokens[1].isdigit():
            name, instance = tokens[:2]
            rate = None
            if (
                rate_idx is not None
                and len(tokens) > rate_idx
                and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", tokens[rate_idx])
            ):
                rate = float(tokens[rate_idx])
            topics[name, int(instance)] = dict(topic=name, instance=int(instance), rate_hz=rate)
    return list(topics.values()) if in_table else None


def _topic_result(cmd, parser, predicate):
    if cmd["exit"] != 0 or (topics := parser(cmd["stdout"])) is None:
        return _missing("topic_list_unavailable", command=cmd, topics=[])
    return dict(status="ok", command=cmd, topics=topics, **predicate(topics))


def _gz_topics(text):
    return sorted(
        {line for line in map(str.strip, text.splitlines()) if re.fullmatch(r"/[\w/.-]+", line)}
    )


def _gazebo_fallback(topics):
    pose = [s for s in topics if re.search(r"/(?:dynamic_pose|pose)(?:/|$)", s)]
    clock = [s for s in topics if s.rsplit("/", 1)[-1] == "clock"]
    return dict(
        pose_topics=pose,
        clock_topics=clock,
        fallback_status="topic_candidates_only" if pose and clock else "not_available",
    )


def ulog_topics(path):
    """List ADD_LOGGED_MSG subscriptions and topics with actual DATA records.

    FORMAT definitions alone are not logged topics. A growing active log can
    have a partial last record; expose that explicitly rather than hiding it.
    """
    subscriptions = set()
    data = set()
    ids = {}
    truncated = False
    with Path(path).open("rb") as stream:
        header = stream.read(HEADER_SIZE)
        if len(header) != HEADER_SIZE or not header.startswith(MAGIC):
            raise ValueError("invalid ULog header")
        while head := stream.read(3):
            if len(head) != 3:
                truncated = True
                break
            size, kind = struct.unpack("<Hc", head)
            payload = stream.read(size)
            if len(payload) != size:
                truncated = True
                break
            if kind == b"B":
                if size < 40 or any(payload[8:16]):
                    raise ValueError(
                        "unsupported ULog incompatibility flags (including appended data)"
                    )
            elif kind == b"A" and size > 3:
                instance, ident = struct.unpack_from("<BH", payload)
                name = payload[3:].decode("ascii")
                if _TOPIC.fullmatch(name):
                    ids[ident] = name, instance
                    subscriptions.add((name, instance))
            elif kind == b"R" and size == 2:
                ids.pop(struct.unpack("<H", payload)[0], None)
            elif kind == b"D" and size > 2:
                ident = struct.unpack_from("<H", payload)[0]
                if ident in ids:
                    data.add(ids[ident])
    groundtruth = any(t == TOPIC for t, _ in data)
    return dict(
        status="ok",
        file=str(path),
        truncated_tail=truncated,
        groundtruth_status="ok" if groundtruth else "not_available",
        subscriptions=[dict(topic=t, instance=i) for t, i in sorted(subscriptions)],
        topics=sorted({t for t, _ in data}),
        groundtruth_logged=groundtruth,
    )


def read_ulog(path):
    try:
        return ulog_topics(path)
    except (OSError, ValueError) as exc:
        return _missing("ulog_read_failed", file=str(path), error=str(exc))


def _active_ulog(docker, cid, exec_, run):
    listing = exec_("find", LOG_DIR, "-type", "f", "-name", "*.ulg", "-printf", "%T@ %p\n")
    logs = []
    if listing["exit"] == 0:
        for line in listing["stdout"].splitlines():
            stamp, sep, path = line.partition(" ")
            if (
                sep
                and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", stamp)
                and path.startswith(LOG_DIR + "/")
                and ".." not in PurePosixPath(path).parts
                and path.endswith(".ulg")
            ):
                logs.append((float(stamp), path))
    if not logs:
        return _missing(
            "no_ulog_found" if listing["exit"] == 0 else "ulog_list_failed", listing=listing
        )
    _, remote = max(logs)
    with tempfile.TemporaryDirectory(prefix="x1-truth-ulog-") as directory:
        local = Path(directory) / "active.ulg"
        copy = run([docker, "cp", f"{cid}:{remote}", str(local)], timeout=25)
        result = read_ulog(local) if copy["exit"] == 0 else _missing("ulog_copy_failed")
    return {
        **result,
        "file": remote,
        "source": "latest_modified_active_container_log",
        "listing": listing,
        "copy": copy,
    }


def _container(cmd):
    if cmd["exit"] == 0:
        try:
            (row,) = json.loads(cmd["stdout"])
            cid, state = row["Id"], row["State"]
            if _CID.fullmatch(cid) and state["Running"] is True and state["StartedAt"]:
                return dict(container_id=cid, started_at=state["StartedAt"], image_id=row["Image"])
        except (KeyError, TypeError, ValueError):
            pass
    return None


def _px4_pid(cmd):
    if cmd["exit"] != 0:
        return None
    pids = []
    for line in cmd["stdout"].splitlines():
        fields = line.split(None, 2)
        if len(fields) >= 2 and fields[0].isdigit() and fields[1].rsplit("/", 1)[-1] == "px4":
            pids.append(int(fields[0]))
    return pids[0] if len(pids) == 1 else None


def probe(
    container,
    *,
    docker="docker",
    samples=5,
    interval=0.25,
    run=run_command,
    stop=None,
    acquire_ulog=True,
    local_ulog=None,
):
    stop = stop if stop is not None else Event()

    def inspect(target):
        return run([docker, "container", "inspect", "--", target])

    start = inspect(container)
    identity = _container(start)
    expected = dict(image_id=IMAGE_ID, px4_revision=PX4_PIN)
    report = dict(
        schema="x1-truth-probe/v1", expected=expected, identity=identity, inspect_start=start
    )

    def unavailable(reason):
        return {
            **report,
            **_missing(reason, valid=False),
            **{
                k: report.get(k, _missing("not_probed"))
                for k in ("listener", "uorb_top", "uorb_topics", "gazebo", "ulog")
            },
        }

    if identity is None:
        return unavailable("container_not_running_or_inspect_failed")
    if identity["image_id"] != IMAGE_ID:
        return unavailable("image_mismatch")
    cid = identity["container_id"]

    def exec_(*argv, timeout=5):
        return run([docker, "exec", cid, *argv], timeout=timeout)

    ver = exec_(PX4 + "-ver", "all")
    revisions = re.findall(r"(?m)^\s*PX4 git-hash:\s*([0-9a-f]{40})\s*$", ver["stdout"])
    identity["px4_revision"] = revisions[0] if len(revisions) == 1 and ver["exit"] == 0 else None
    report["revision_command"] = ver
    if identity["px4_revision"] != PX4_PIN:
        return unavailable("px4_revision_mismatch_or_unavailable")

    def process():
        return run([docker, "top", cid, "-eo", "pid,comm"])

    report["process_start"] = process()
    identity["px4_host_pid"] = _px4_pid(report["process_start"])
    if identity["px4_host_pid"] is None:
        return unavailable("px4_boot_identity_unavailable")
    listener = []
    for i in range(samples):
        if stop.is_set():
            break
        listener.append(exec_(PX4 + "-listener", TOPIC, "-i", "0", "-n", "1"))
        if i + 1 < samples and stop.wait(interval):
            break
    report["listener"] = listener_summary(listener, pinned_sitl=True)
    top = exec_(PX4 + "-uorb", "top", "-a", "-1", timeout=15)
    status = exec_(PX4 + "-uorb", "status")

    def uorb_inventory(rows):
        gt = next((r for r in rows if r["topic"] == TOPIC and r["instance"] == 0), None)
        return dict(groundtruth_status="ok" if gt else "not_available", groundtruth_instance0=gt)

    report["uorb_top"] = _topic_result(top, parse_uorb, uorb_inventory)
    report["uorb_topics"] = _topic_result(status, parse_uorb, uorb_inventory)
    report["gazebo"] = _topic_result(exec_("gz", "topic", "-l"), _gz_topics, _gazebo_fallback)
    report["ulog"] = (
        read_ulog(local_ulog)
        if local_ulog
        else _active_ulog(docker, cid, exec_, run)
        if acquire_ulog
        else _missing("deferred_until_collector_lands")
    )
    report["process_end"], report["inspect_end"] = process(), inspect(cid)
    if (
        _container(report["inspect_end"])
        != {k: identity[k] for k in ("container_id", "started_at", "image_id")}
        or _px4_pid(report["process_end"]) != identity["px4_host_pid"]
    ):
        report["listener"].update(_missing("container_or_px4_boot_changed", valid=False, publisher_status=None))
        return unavailable("container_or_px4_boot_changed")
    truth = report["listener"]
    return {**report, "status": truth["status"], "reason": truth["reason"], "valid": truth["valid"]}


def observe_hover(
    container_id,
    read_clock,
    *,
    docker,
    samples,
    interval,
    timeout,
    probe_fn=probe,
    monotonic=time.monotonic,
    sleep=time.sleep,
):
    """Hold the already-settled guided MC pose, measuring duration in SIM time."""
    stop = Event()
    report = {}

    def sample():
        try:
            report.update(
                probe_fn(
                    container_id,
                    docker=docker,
                    samples=samples,
                    interval=interval,
                    stop=stop,
                    acquire_ulog=False,
                )
            )
        except Exception as exc:
            report.update(_missing("probe_failed", valid=False, error=str(exc)))

    worker = Thread(target=sample, name="x1-truth-probe")
    start = last = None
    error = None
    try:
        start = last = read_clock()
        if type(start) is not int or start <= 0:
            raise ValueError("missing PX4 SIM hover clock")
        deadline = monotonic() + timeout
        worker.start()
        while last - start < HOVER_SIM_S * 10**9:
            if monotonic() >= deadline:
                raise TimeoutError("30 SIM second hover deadline expired")
            sleep(0.05)
            stamp = read_clock()
            if type(stamp) is not int or stamp < last:
                raise ValueError("PX4 SIM hover clock missing or backwards")
            last = stamp
    except Exception as exc:
        # A failed probe must not prevent the collector's normal in-place landing.
        error = f"{type(exc).__name__}: {exc}"
    finally:
        stop.set()
        if worker.ident is not None:
            worker.join()  # Commands have bounded deadlines; no reader survives container teardown.
    if error:
        report.update(_missing("hover_not_confirmed", valid=False, hover_error=error))
    report["hover"] = dict(
        requested_sim_s=HOVER_SIM_S,
        confirmed=error is None,
        elapsed_sim_s=(last - start) / 1e9 if type(start) is int and type(last) is int else None,
    )
    return report


def launch(args):
    from multidetect.autonomy.x1_mission import X1MissionStep
    from scripts import run_x1_autonomy_demo as demo

    site = demo.load_site(args.world, args.scenario)
    limits = site.source["mission_compile_runtime"]["safety_policy"]
    height = max(40.0, limits["minimum_relative_altitude_m"])
    if height > limits["maximum_relative_altitude_m"]:
        raise ValueError("X1 site does not allow the probe hover altitude")
    flight_root = args.flight_dir.resolve()
    flight_root.mkdir(parents=True, exist_ok=False)
    mission = dict(
        airframe=demo.AIRFRAME,
        source=site.source,
        targets=[],
        terrain=site.terrain,
        nominal_mc=True,
        geometry=SimpleNamespace(home=site.home, takeoff_altitude_m=height),
    )
    plan = replace(
        demo.long_range.collection_plan(site.scenario, flight_root, args.slot, mission),
        steps_per_episode=0,
        image=IMAGE_ID,
        vtol_hover_mission=True,
        task_text="X1 truth probe: takeoff, 30 SIM second MC hover, land in place",
    )
    steps = (
        X1MissionStep("vtol_takeoff", "truth-probe-takeoff", takeoff_height_m=height),
        X1MissionStep("vtol_land", "truth-probe-land"),
    )
    demo_args = SimpleNamespace(slot=args.slot, output=flight_root, gimbal_pitch_deg=-56.0)
    record = {"flight": {"status": "not_started"}}

    def observer(cid, clock):
        return observe_hover(
            cid,
            clock,
            docker=args.docker,
            samples=args.samples,
            interval=args.interval,
            timeout=args.hover_wall_timeout,
        )

    with redirect_stdout(sys.stderr):
        episode = demo.fly(demo_args, plan, steps, mission, record, mc_hover_observer=observer)
    metadata = json.loads((episode / "episode.json").read_text(encoding="utf-8"))
    report = metadata.get("mc_hover_probe") or _missing("hover_probe_not_reached", valid=False)
    report.update(
        schema="x1-truth-probe/v1", episode=str(episode), episode_status=metadata.get("status")
    )
    files = sorted((episode / "container-evidence" / "px4-ulog").rglob("*.ulg"))
    logs = [read_ulog(p) for p in files] if not args.ulog else [read_ulog(args.ulog)]
    report["ulog"] = (
        dict(status="ok", logs=logs)
        if any(row["status"] == "ok" for row in logs)
        else _missing("no_readable_retained_ulog", logs=logs)
    )
    if metadata.get("status") != "complete":
        report.update(
            _missing("episode_not_complete", valid=False, episode_failure=metadata.get("failure"))
        )
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--container", help="name or ID of one already running pinned PX4 container")
    mode.add_argument(
        "--launch", action="store_true", help="reuse X1 demo for 30 simulated seconds of MC hover"
    )
    parser.add_argument(
        "--docker", default="docker", help="Docker client for read-only probe commands"
    )
    parser.add_argument("--samples", type=int, default=None)
    parser.add_argument(
        "--interval", type=float, default=None, help="wall-clock polling interval in seconds"
    )
    parser.add_argument(
        "--ulog",
        type=Path,
        help="probe this host ULog instead of copying the latest container ULog",
    )
    parser.add_argument("--world", help="X1 demo site for --launch")
    parser.add_argument("--scenario", type=Path, help="X1 demo scenario manifest for --launch")
    parser.add_argument(
        "--flight-dir", type=Path, help="fresh X1 demo output directory for --launch"
    )
    parser.add_argument("--slot", type=int, choices=(5, 6, 7), default=7)
    parser.add_argument("--hover-wall-timeout", type=float, default=300.0)
    parser.add_argument("--output", type=Path, help="also write JSON to a fresh file")
    args = parser.parse_args(argv)
    args.samples = args.samples if args.samples is not None else 20 if args.launch else 5
    args.interval = args.interval if args.interval is not None else 1.5 if args.launch else 0.25
    if (
        not 2 <= args.samples <= 100
        or not math.isfinite(args.interval)
        or not 0 <= args.interval <= 30
        or not math.isfinite(args.hover_wall_timeout)
        or args.hover_wall_timeout <= 0
    ):
        parser.error("need 2..100 samples, interval 0..30 s, and a positive hover wall timeout")
    if args.launch and not all((args.world, args.scenario, args.flight_dir)):
        parser.error("--launch requires --world, --scenario and --flight-dir")
    if args.output and args.output.exists():
        parser.error("--output must be a fresh file")
    try:
        report = (
            launch(args)
            if args.launch
            else probe(
                args.container,
                docker=args.docker,
                samples=args.samples,
                interval=args.interval,
                local_ulog=args.ulog,
            )
        )
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        report = _missing(
            "launch_or_probe_error",
            schema="x1-truth-probe/v1",
            valid=False,
            error=f"{type(exc).__name__}: {exc}",
        )
    payload = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    if args.output:
        with args.output.open("x", encoding="utf-8") as stream:
            stream.write(payload)
    print(payload, end="")
    return 0 if report["valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
