"""Offline touchdown audit for the pinned X1 MC battery SITL datum."""
from bisect import bisect_left
import hashlib
import json
import math

TRUTH_POSE_FIELDS = ("x", "y", "z", "vx", "vy", "vz")
TRUTH_REFERENCE_FIELDS = ("ref_alt", "ref_lat", "ref_lon")
TRUTH_RESET_FIELDS = ("xy_reset_counter", "z_reset_counter", "vxy_reset_counter", "vz_reset_counter")
_SAMPLE_PERIOD_US = 100_000
_ALIGNMENT_US = 300_000
_MISSING_US = 1_000_000
# The reference recompute measures slip and missing data over the terminal
# descent as well as contact. Bound that interval relative to the contact.
_APPROACH_US = 7_000_000
_AFTER_CONTACT_US = 1_000_000
_E_QUANT_M = 0.001
_MAX_FRAME_ERROR_M = 0.1


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode()).hexdigest()


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def _clock(value):
    return type(value) is int and value > 0


def _max_gap(stamps):
    return max((current - previous for previous, current in zip(stamps, stamps[1:])), default=None)


def certify_touchdown(truth_rows, ext_sys_state_rows, *, pad_radius_m, home_amsl_m,
                      pad_center_ne=(0.0, 0.0), poller_gap=None, not_before_received_us=None,
                      raw_logs=None):
    """Audit rows from one episode on its shared host monotonic receive clock.

    `pad_center_ne` is relative to the configured SITL spawn, in truth NED.
    The first truth sample must measure the stationary spawn within the frame
    tolerance. ESS is joined bidirectionally by nearest receive time (earlier
    wins a tie). HRT supplies truth sample ordering and cadence only.
    """
    truth, ess = tuple(truth_rows), tuple(ext_sys_state_rows)
    constants = {"pad_radius_m": pad_radius_m, "home_amsl_m": home_amsl_m,
                 "pad_center_ne_m": pad_center_ne, "ref_alt_m": None, "ref_lat_deg": None,
                 "ref_lon_deg": None, "z_pad_m": None, "spawn_ne_m": (0.0, 0.0)}
    counts = {"truth": len(truth), "ext_sys_state": len(ess), "touchdown_segment": 0,
              "qualifying_run": 0}
    gaps = {"truth_hrt_max_us": None, "touchdown_segment_hrt_max_us": None,
            "touchdown_alignment_max_us": None}
    result = {"state": "unknown", "basis": "ASSUMED_SIM", "scope": "SITL-only",
              "touchdown_hrt_us": None, "touchdown_sample": None, "truth_pose": None,
              "conversion_constants": constants, "conversion_constants_sha256": None,
              "e_quant_m": _E_QUANT_M, "e_frame_m": None, "e_slip_m": None, "e_total_m": None,
              "dist_m": None, "margin_m": None, "sample_counts": counts, "sample_gaps": gaps,
              "frame_measurement": None, "touchdown_segment_hrt_us": None, "vh_max_m_s": None,
              "input_sha256": None, "raw_logs": raw_logs}

    def finish(reason, state="unknown"):
        result.update(state=state, reason=reason)
        try:
            result["conversion_constants_sha256"] = _digest(constants)
        except (TypeError, ValueError):
            pass
        return result

    try:
        result["input_sha256"] = _digest({"truth_rows": truth, "ext_sys_state_rows": ess,
                                          "pad_radius_m": pad_radius_m, "home_amsl_m": home_amsl_m,
                                          "pad_center_ne": pad_center_ne, "poller_gap": poller_gap,
                                          "not_before_received_us": not_before_received_us})
    except (TypeError, ValueError):
        return finish("invalid_input")
    if poller_gap is not None:
        return finish(poller_gap)
    if not truth:
        return finish("no_truth_rows")
    if (not _finite(pad_radius_m) or pad_radius_m <= 0 or not _finite(home_amsl_m)
            or not isinstance(pad_center_ne, (tuple, list)) or len(pad_center_ne) != 2
            or not all(map(_finite, pad_center_ne))):
        return finish("missing_or_invalid_pad_datum")
    if any(row.get("basis") != "ASSUMED_SIM"
           or not all(_finite(row.get(key)) for key in (*TRUTH_POSE_FIELDS, *TRUTH_REFERENCE_FIELDS))
           or not all(type(row.get(key)) is int and 0 <= row[key] <= 255 for key in TRUTH_RESET_FIELDS)
           for row in truth):
        return finish("invalid_truth_fields")
    if any(any(row[key] != truth[0][key] for key in TRUTH_RESET_FIELDS) for row in truth):
        return finish("reset_counters_changed")
    if any(any(row[key] != truth[0][key] for key in TRUTH_REFERENCE_FIELDS) for row in truth):
        return finish("reference_constants_changed")

    first = truth[0]
    z_pad = -(first["ref_alt"] - home_amsl_m)
    constants.update(ref_alt_m=first["ref_alt"], ref_lat_deg=first["ref_lat"],
                     ref_lon_deg=first["ref_lon"], z_pad_m=z_pad)
    hrt = [row.get("hrt_us") for row in truth]
    received = [row.get("received_us") for row in truth]
    ess_ns = [row.get("receive_monotonic_ns") for row in ess]
    if (not ess or not all(map(_clock, (*hrt, *received, *ess_ns)))
            or (not_before_received_us is not None and not _clock(not_before_received_us))
            or any(a >= b for a, b in zip(hrt, hrt[1:]))
            or any(a > b for a, b in zip(received, received[1:]))
            or any(a > b for a, b in zip(ess_ns, ess_ns[1:]))):
        return finish("clock_not_shared")
    gaps["truth_hrt_max_us"] = _max_gap(hrt)
    ess_us = [stamp // 1000 for stamp in ess_ns]
    # Restrict the match to the final ON_GROUND run to exclude the preflight pad.
    last_not_ground = max((i for i, row in enumerate(ess)
                           if type(row.get("landed_state")) is not int or row["landed_state"] != 1), default=-1)
    run = []
    touchdown = None
    aligned = False
    for index, row in enumerate(truth):
        stamp = received[index]
        if not_before_received_us is not None and stamp < not_before_received_us:
            continue
        i = bisect_left(ess_us, stamp)
        nearest = min((j for j in (i - 1, i) if 0 <= j < len(ess_us)),
                      key=lambda j: (abs(ess_us[j] - stamp), j))
        skew = abs(ess_us[nearest] - stamp)
        aligned |= skew <= _ALIGNMENT_US
        if skew > _ALIGNMENT_US or nearest <= last_not_ground or row["z"] < z_pad - 0.3 or abs(row["vz"]) > 0.5:
            run.clear()
            continue
        if run and hrt[index] - hrt[run[-1][0]] > _SAMPLE_PERIOD_US:
            run.clear()
        run.append((index, skew))
        counts["qualifying_run"] = max(counts["qualifying_run"], len(run))
        if len(run) == 3 and touchdown is None:
            touchdown = run[:]
    if not aligned:
        return finish("clock_not_shared")

    anchor = hrt[touchdown[0][0]] if touchdown else hrt[-1]
    start, end = anchor - _APPROACH_US, anchor + _AFTER_CONTACT_US
    lo = bisect_left(hrt, start)
    hi = bisect_left(hrt, end + 1)
    segment = truth[lo:hi]
    counts["touchdown_segment"] = len(segment)
    result["touchdown_segment_hrt_us"] = [hrt[lo], hrt[hi - 1]]
    # Include gaps crossing an interval boundary if they overlap the segment.
    boundary_lo = lo - 1 if lo and start < hrt[lo] else lo
    boundary_hi = hi + 1 if hi < len(hrt) and hrt[hi - 1] < end else hi
    max_gap = gaps["touchdown_segment_hrt_max_us"] = _max_gap(hrt[boundary_lo:boundary_hi])
    if max_gap is not None and max_gap >= _MISSING_US:
        return finish("touchdown_segment_gap")
    if touchdown is None:
        return finish("fewer_than_three_qualifying_samples")

    frame_error = math.dist((first["x"], first["y"], first["z"]), (0.0, 0.0, z_pad))
    result["frame_measurement"] = {"hrt_us": hrt[0], "ned_m": [first[k] for k in ("x", "y", "z")],
                                   "residual_m": frame_error}
    if (frame_error > _MAX_FRAME_ERROR_M or math.hypot(first["vx"], first["vy"], first["vz"]) > 0.01
            or (not_before_received_us is not None and received[0] >= not_before_received_us)):
        return finish("spawn_frame_unmeasured")

    contact = truth[touchdown[0][0]]
    vh_max = max(math.hypot(row["vx"], row["vy"]) for row in segment)
    e_slip = vh_max * (_SAMPLE_PERIOD_US / 1_000_000)
    e_total = _E_QUANT_M + frame_error + e_slip
    dist = math.dist((contact["x"], contact["y"]), pad_center_ne)
    margin = pad_radius_m - (dist + e_total)
    gaps["touchdown_alignment_max_us"] = max(skew for _, skew in touchdown)
    result.update(touchdown_hrt_us=contact["hrt_us"], touchdown_sample=dict(contact),
                  truth_pose={key: contact[key] for key in TRUTH_POSE_FIELDS}, vh_max_m_s=vh_max,
                  e_frame_m=frame_error, e_slip_m=e_slip, e_total_m=e_total, dist_m=dist, margin_m=margin)
    return (finish("within_pad_error_bound", "certified") if margin >= 0
            else finish("exceeds_pad_error_bound", "failed"))
