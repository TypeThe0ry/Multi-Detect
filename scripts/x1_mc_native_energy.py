"""Offline audit of one completed MC native action using the guarded ESC ledger."""

from hashlib import sha256
from itertools import pairwise
from math import ceil, inf, isfinite, nextafter
from pathlib import Path

from multidetect.autonomy.serialization import strict_json_loads
from multidetect.sim_teacher.x1_sitl_electrical_counter import (
    MAX_AGE_US,
    ElectricalCounter,
    EscSample,
)


RTL_PHASES = ("capture", "cruise", "braking", "terminal")
RTL_CLIMB_PHASES = ("capture", "climb", *RTL_PHASES[1:])


def _energy_hj(intervals):
    integral = 0.0
    for start, end, power in intervals:
        integral = nextafter(integral + power * (end - start), inf)
    return ceil(nextafter(integral / 100_000_000, inf))


def _audit_rtl_phases(intervals, start, end, boundaries):
    """Bill both sides of each uncertain PX4 phase transition in full."""
    if (
        not isinstance(boundaries, dict)
        or not boundaries.keys() in (
            set(RTL_PHASES[1:]), set(RTL_CLIMB_PHASES[1:]),
        )
    ):
        return {"state": "unknown", "reason": "rtl_phase_boundaries_missing"}
    phases = RTL_CLIMB_PHASES if "climb" in boundaries else RTL_PHASES
    edges = [(start, start)]
    for name in phases[1:]:
        edge = boundaries[name]
        if (
            not isinstance(edge, (tuple, list)) or len(edge) != 2
            or any(type(t) is not int for t in edge)
            or not edges[-1][1] < edge[0] <= edge[1] < end
        ):
            return {"state": "unknown", "reason": "rtl_phase_boundary_clock_invalid"}
        edges.append(tuple(edge))
    edges.append((end, end))
    measurements = {}
    for name, ((lo, _), (_, hi)) in zip(phases, pairwise(edges), strict=True):
        billed = [row for row in intervals if row[0] < hi and lo < row[1]]
        billed_lo, billed_hi = billed[0][0], billed[-1][1]
        measurements[name] = {
            "window_hrt_us": [lo, hi],
            "billed_interval_hrt_us": [billed_lo, billed_hi],
            "duration_upper_us": billed_hi - billed_lo,
            "interval_count": len(billed),
            "peak_pack_power_upper_w": ceil(max(row[2] for row in billed)),
            "energy_upper_hj": _energy_hj(billed),
        }
    return {"state": "observed_path_only", "measurements": measurements}


def audit_native_energy(
    certification, truth_rows, *, action, sent_ns, esc_log, counter_meta, rtl_boundaries=None,
):
    """Bill whole native command-to-contact intervals with the existing counter model.

    RTL includes capture and translation. AUTO.LAND measures the local descent.
    These are bounds for the observed path only and are never fed to wire v2.
    """
    result = {
        "basis": "ASSUMED_SIM",
        "scope": "SITL-only",
        "state": "unknown",
        "action": action,
        "touchdown_input_sha256": certification.get("input_sha256"),
        "esc_log": esc_log,
    }

    def unknown(reason):
        return {**result, "reason": reason}

    if certification.get("state") != "certified":
        return unknown("touchdown_not_certified")
    if type(sent_ns) is not int or sent_ns <= 0 or action not in {"return", "land-now"}:
        return unknown("native_command_clock_missing")
    contact = certification["touchdown_sample"]
    before = next(
        (row for row in reversed(truth_rows) if row["received_us"] * 1000 < sent_ns), None
    )
    if (
        before is None
        or not before["hrt_us"] < contact["hrt_us"]
        or not sent_ns <= contact["received_us"] * 1000
        or sent_ns - before["received_us"] * 1000 > MAX_AGE_US * 1000
    ):
        return unknown("truth_does_not_bracket_native_command")
    process = before.get("process_boot_sha256")
    if not process or process != contact.get("process_boot_sha256"):
        return unknown("truth_process_epoch_unbound")
    if not counter_meta or not counter_meta.get("bounds_sha256") or not esc_log.get("sha256"):
        return unknown("counter_manifest_or_raw_log_missing")
    reading = counter_meta.get("counter") or {}
    if reading.get("process_boot_sha256") != process:
        return unknown("counter_frame_process_epoch_mismatch")
    voltage = counter_meta.get("raw_voltage_v")
    voltage_source = counter_meta.get("raw_voltage_source_us")
    if (
        type(voltage) not in (int, float)
        or not isfinite(voltage)
        or voltage <= 0
        or type(voltage_source) is not int
        or voltage_source <= 0
    ):
        return unknown("same_frame_voltage_unbound")
    counter_source = reading.get("source_us")
    if type(counter_source) is not int or not 0 < counter_source <= contact["hrt_us"]:
        return unknown("counter_frame_source_clock_unbound")
    result.update(
        {key: counter_meta.get(key) for key in ("bounds_sha256", "review_sha256")},
        process_boot_sha256=process,
        sent_monotonic_ns=sent_ns,
        raw_voltage_v=voltage,
        raw_voltage_source_us=voltage_source,
        frame_id=counter_meta.get("frame_id"),
        parameter_sha256=counter_meta.get("parameter_sha256"),
        counter_sample_sha256=reading.get("sample_sha256"),
    )
    start, end = before["hrt_us"], contact["hrt_us"]
    intervals = []

    def interval(lo, hi, watts):
        if lo < end and start < hi:
            intervals.append((lo, hi, watts))

    counter = ElectricalCounter(record_interval=interval)
    previous = last_host_us = None
    matched_counter_frame = False
    digest = sha256()
    # Start with the prearm anchor and replay exactly the collector's billing
    # decisions. Do not difference rounded cumulative upper bounds.
    try:
        with Path(esc_log["path"]).open("rb") as handle:
            for line in handle:
                digest.update(line)
                burst = strict_json_loads(line, name="ESC raw burst")
                if burst["process_boot_sha256"] != process:
                    return unknown("esc_process_epoch_mismatch")
                if burst["vehicle_before"] != previous:
                    return unknown("esc_vehicle_anchor_chain_broken")
                host_us = burst["end_us"]
                if type(host_us) is not int or host_us <= (last_host_us or 0):
                    return unknown("esc_receive_clock_invalid")
                status = burst["vehicle_after"]
                if (
                    len(status) != 3
                    or any(type(field) is not int for field in status)
                    or (previous is not None and status[0] < previous[0])
                ):
                    return unknown("esc_vehicle_anchor_invalid")
                samples = tuple(EscSample(hrt, tuple(speeds)) for hrt, speeds in burst["samples"])
                same_armed_epoch = (
                    previous is not None and previous[1:] == status[1:] and status[1] == 2
                )
                if samples and (
                    not same_armed_epoch or abs(status[0] - samples[-1].hrt_us) > MAX_AGE_US
                ):
                    return unknown("esc_sample_arm_epoch_unbound")
                if same_armed_epoch and not samples:
                    counter.mark_gap()
                counter.update(process, status, samples, host_us)
                if not matched_counter_frame and any(s.hrt_us == counter_source for s in samples):
                    replayed = counter.reading(counter_source, host_us)
                    matched_counter_frame = (
                        replayed is not None
                        and replayed.source_us == counter_source
                        and replayed.arm_us == reading.get("arm_us")
                        and replayed.sample_sha256 == reading.get("sample_sha256")
                    )
                previous, last_host_us = status, host_us
                if intervals and intervals[-1][1] >= end:
                    # Check validity before any later disarm. Read and hash the
                    # rest of the log without including its load in the audit.
                    if counter.reading(intervals[-1][1], host_us) is None:
                        return unknown("esc_counter_epoch_invalid")
                    for line in handle:
                        digest.update(line)
                    break
    except (KeyError, OSError, TypeError, ValueError, OverflowError):
        return unknown("esc_log_invalid")
    if digest.hexdigest() != esc_log["sha256"]:
        return unknown("esc_log_digest_mismatch")
    # Require an actual ESC endpoint at or beyond contact and a pre-command
    # interval start. Do not extrapolate through the terminal boundary.
    if (
        not intervals
        or intervals[0][0] > start
        or intervals[-1][1] < end
        or any(a[1] != b[0] for a, b in pairwise(intervals))
    ):
        return unknown("esc_intervals_do_not_cover_native_action")
    if not matched_counter_frame:
        return unknown("esc_replay_does_not_match_counter_frame")
    lo, hi = intervals[0][0], intervals[-1][1]
    if rtl_boundaries is not None and action == "return":
        result["rtl_phases"] = _audit_rtl_phases(intervals, start, end, rtl_boundaries)
    return {
        **result,
        "state": "covered",
        "truth_interval_hrt_us": [start, end],
        "billed_interval_hrt_us": [lo, hi],
        "duration_upper_us": hi - lo,
        "interval_count": len(intervals),
        "peak_pack_power_upper_w": ceil(max(row[2] for row in intervals)),
        "energy_upper_hj": _energy_hj(intervals),
    }
