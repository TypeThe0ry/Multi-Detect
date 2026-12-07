"""Offline audit of one completed MC native action using the guarded ESC ledger."""

from hashlib import sha256
from itertools import pairwise
from math import ceil, inf, isfinite, nextafter
from pathlib import Path

from multidetect.autonomy.serialization import strict_json_loads
from multidetect.sim_teacher.x1_sitl_electrical_counter import (
    MAX_AGE_US,
    MAX_SPEED,
    SAME_TICK_RULE,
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
    billed = {}

    def interval(lo, hi, watts):
        if lo < end and start < hi:
            billed[lo, hi] = watts

    counter_rule = counter_meta.get("counter_rule")
    if counter_rule not in (None, SAME_TICK_RULE):
        return unknown("esc_counter_rule_unknown")
    frame_host = counter_meta.get("frame_received_us")
    frame_hrt = counter_meta.get("frame_hrt_us")
    if counter_rule == SAME_TICK_RULE and (
        type(frame_host) is not int or not 0 < frame_host <= contact["received_us"]
        or type(frame_hrt) is not int or not counter_source <= frame_hrt <= end
    ):
        return unknown("esc_counter_frame_clock_invalid")
    counter = ElectricalCounter(record_interval=interval, counter_rule=counter_rule)

    def matches_frame(replayed):
        return (
            replayed is not None
            and replayed.source_us == counter_source
            and replayed.arm_us == reading.get("arm_us")
            and replayed.sample_sha256 == reading.get("sample_sha256")
            and (counter_rule is None or replayed.host_us == reading.get("host_us"))
        )

    previous = last_host_us = None
    matched_counter_frame = False
    checked_versioned_frame = False
    digest = sha256()
    covered_hi = covered_host_us = None
    # Start with the prearm anchor and replay exactly the collector's billing
    # decisions. Do not difference rounded cumulative upper bounds.
    try:
        with Path(esc_log["path"]).open("rb") as handle:
            for line in handle:
                digest.update(line)
                burst = strict_json_loads(line, name="ESC raw burst")
                if covered_hi is not None:
                    # Stop billing after a known epoch transition or a well-formed later tick.
                    # Unknown shape before that transition could conceal an endpoint correction.
                    burst_boot = burst["process_boot_sha256"]
                    if not isinstance(burst_boot, str) or len(burst_boot) != 64:
                        return unknown("esc_log_invalid")
                    if burst_boot != process:
                        break
                    status = burst["vehicle_after"]
                    if len(status) != 3 or any(type(field) is not int for field in status):
                        return unknown("esc_vehicle_anchor_invalid")
                    if status[1:] != previous[1:]:
                        break
                if burst["process_boot_sha256"] != process:
                    return unknown("esc_process_epoch_mismatch")
                if burst["vehicle_before"] != previous:
                    return unknown("esc_vehicle_anchor_chain_broken")
                host_us = burst["end_us"]
                if type(host_us) is not int or host_us <= (last_host_us or 0):
                    return unknown("esc_receive_clock_invalid")
                if counter_rule == SAME_TICK_RULE and not checked_versioned_frame and host_us > frame_host:
                    # Evaluate after the last burst visible at the frame, before applying later corrections.
                    matched_counter_frame = matches_frame(counter.reading(frame_hrt, frame_host))
                    checked_versioned_frame = True
                status = burst["vehicle_after"]
                if (
                    len(status) != 3
                    or any(type(field) is not int for field in status)
                    or (previous is not None and status[0] < previous[0])
                ):
                    return unknown("esc_vehicle_anchor_invalid")
                raw = burst["samples"]
                if not isinstance(raw, list):
                    return unknown("esc_log_invalid")
                samples = tuple(EscSample(hrt, tuple(speeds)) for hrt, speeds in raw)
                # Validate the whole boundary burst before using any of its ticks to
                # rule out a further correction to the final billed interval.
                if covered_hi is not None and (
                    any(type(s.hrt_us) is not int or not covered_hi <= s.hrt_us < 2**32 * 1000
                        or len(s.speed_rad_s) != 4 or any(type(v) is not int or not 0 <= v <= MAX_SPEED
                                                         for v in s.speed_rad_s) for s in samples)
                    or any(a.hrt_us > b.hrt_us for a, b in pairwise(samples))
                ):
                    return unknown("esc_log_invalid")
                same_armed_epoch = (
                    previous is not None and previous[1:] == status[1:] and status[1] == 2
                )
                if samples and (
                    not same_armed_epoch or abs(status[0] - samples[-1].hrt_us) > MAX_AGE_US
                ):
                    return unknown("esc_sample_arm_epoch_unbound")
                if covered_hi is None and same_armed_epoch and not samples:
                    counter.mark_gap()
                if covered_hi is not None:
                    # Samples after this endpoint cannot contribute to the native action bill.
                    limit = next((i for i, s in enumerate(samples) if s.hrt_us > covered_hi), len(samples))
                    tail_ends = limit < len(samples)
                    samples = samples[:limit]
                else:
                    tail_ends = False
                counter.update(process, status, samples, host_us)
                if counter_rule is None and not matched_counter_frame and any(
                    s.hrt_us == counter_source for s in samples
                ):
                    matched_counter_frame = matches_frame(counter.reading(counter_source, host_us))
                previous, last_host_us = status, host_us
                if billed and (hi := next(reversed(billed))[1]) >= end:
                    # Keep checking for invalidation without making an exact repeat refresh the old tick.
                    if counter.reading(hi, covered_host_us or host_us) is None:
                        return unknown("esc_counter_epoch_invalid")
                    if counter_rule is None or tail_ends or any(s.hrt_us > hi for s in samples):
                        break
                    if covered_hi is None:
                        covered_hi, covered_host_us = hi, host_us
            if counter_rule == SAME_TICK_RULE and not checked_versioned_frame:
                matched_counter_frame = matches_frame(counter.reading(frame_hrt, frame_host))
            for line in handle:
                digest.update(line)
    except (KeyError, OSError, TypeError, ValueError, OverflowError):
        return unknown("esc_log_invalid")
    if digest.hexdigest() != esc_log["sha256"]:
        return unknown("esc_log_digest_mismatch")
    intervals = [(lo, hi, watts) for (lo, hi), watts in billed.items()]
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
