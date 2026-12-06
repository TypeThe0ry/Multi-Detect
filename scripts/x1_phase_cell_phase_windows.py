"""Deterministic offline phase-window annotator for archived X1 phase-cell attempts.

Produces proposed, unreviewed HRT phase transition brackets from process-bound
simulator truth samples using explicit pinned-parameter rules, together with a
human-readable Markdown review sheet for independent compute-line verification.

This module never modifies the archived attempt, never relaxes any audit check,
and always labels its output ``annotator: automatic, review pending`` with
``coverage: unknown`` until the compute line approves and records the brackets.
"""

from __future__ import annotations

import argparse
from hashlib import sha256
import json
from math import hypot, isfinite
from pathlib import Path
from statistics import median
import struct
import sys
from typing import Any

from multidetect.autonomy.serialization import strict_json_loads
from multidetect.sim_teacher.x1_mc_stress import (
    CAPTURE_M,
    HOME_DATUM_ERROR_M,
    LAND_ENTRY_SPEED_MPS,
    LEGACY_PROGRESS_MPS,
    _landing_phases,
)
from scripts import x1_phase_cell_audit as phase_audit
from scripts import x1_phase_cell_scope as scope_api
from scripts.analyze_px4_ulog import HEADER_SIZE, MAGIC, _field_parts, _type_info
from scripts.x1_mc_native_energy import audit_native_energy

ANNOTATOR_LABEL = "automatic, review pending"
PROPOSAL_SCHEMA = "x1.phase-cell-phase-windows-proposal.v1"
SUSTAIN_SAMPLES = 3
CLIMB_VZ_MIN_MPS = 0.5
CLIMB_MIN_GAIN_M = 2.0


def _digest_file(path: Path) -> str:
    h = sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _finite(*values: Any) -> bool:
    return all(type(v) in (int, float) and isfinite(v) for v in values)


def _sample_kinematics(
    sample: dict[str, Any],
    *,
    index: int,
    start_hrt_us: int,
    home_ne_m: tuple[float, float],
    z_pad_m: float,
) -> dict[str, Any]:
    x = float(sample["x"])
    y = float(sample["y"])
    z = float(sample["z"])
    vx = float(sample["vx"])
    vy = float(sample["vy"])
    vz = float(sample["vz"])
    dx = x - home_ne_m[0]
    dy = y - home_ne_m[1]
    r_home_m = hypot(dx, dy)
    v_xy_mps = hypot(vx, vy)
    v_toward_home_mps = -(dx * vx + dy * vy) / r_home_m if r_home_m > 1e-9 else 0.0
    agl_m = -(z - z_pad_m)
    hrt_us = int(sample["hrt_us"])
    return {
        "index": index,
        "hrt_us": hrt_us,
        "elapsed_s": round((hrt_us - start_hrt_us) / 1_000_000.0, 6),
        "x": x,
        "y": y,
        "z": z,
        "vx": vx,
        "vy": vy,
        "vz": vz,
        "r_home_m": r_home_m,
        "agl_m": agl_m,
        "v_xy_mps": v_xy_mps,
        "v_toward_home_mps": v_toward_home_mps,
        "vz_down_mps": vz,
        "vz_up_mps": -vz,
    }


def _find_sustained_transition(
    kinematics: list[dict[str, Any]],
    start_idx: int,
    end_idx: int,
    predicate,
    *,
    sustain: int = SUSTAIN_SAMPLES,
) -> int | None:
    """Return the first index k in [start_idx, end_idx - sustain] where
    predicate transitions from False at k-1 to True for `sustain` consecutive
    samples [k .. k + sustain - 1]."""
    if start_idx < 1 or sustain < 1 or start_idx > end_idx - sustain:
        return None
    for k in range(start_idx, end_idx - sustain + 1):
        if predicate(kinematics[k - 1]):
            continue
        if all(predicate(kinematics[j]) for j in range(k, k + sustain)):
            return k
    return None


def compute_rule_parameters(parameters: dict[str, Any], *, pad_radius_m: float) -> dict[str, Any]:
    """Derive explicit threshold constants from pinned PX4 and scope parameters."""
    mpc_xy_cruise = float(parameters["MPC_XY_CRUISE"])
    cruise_floor = min(float(LEGACY_PROGRESS_MPS), 0.8 * mpc_xy_cruise)
    return {
        "mpc_xy_cruise_mps": mpc_xy_cruise,
        "legacy_progress_mps": float(LEGACY_PROGRESS_MPS),
        "cruise_floor_mps": cruise_floor,
        "braking_radius_m": float(CAPTURE_M),
        "braking_speed_threshold_mps": cruise_floor,
        "nav_acc_rad_m": float(parameters["NAV_ACC_RAD"]),
        "pad_radius_m": float(pad_radius_m),
        "terminal_radius_m": float(pad_radius_m),
        "terminal_vxy_max_mps": float(LAND_ENTRY_SPEED_MPS),
        "terminal_vz_min_mps": float(parameters["MPC_LAND_CRWL"]),
        "rtl_return_alt_m": float(parameters["RTL_RETURN_ALT"]),
        "mpc_z_v_auto_dn_mps": float(parameters["MPC_Z_V_AUTO_DN"]),
        "mpc_land_speed_mps": float(parameters["MPC_LAND_SPEED"]),
        "mpc_land_crwl_mps": float(parameters["MPC_LAND_CRWL"]),
        "mpc_land_alt1_m": float(parameters["MPC_LAND_ALT1"]),
        "mpc_land_alt3_m": float(parameters["MPC_LAND_ALT3"]),
        "climb_vz_min_mps": CLIMB_VZ_MIN_MPS,
        "climb_min_gain_m": CLIMB_MIN_GAIN_M,
        "sustain_samples": SUSTAIN_SAMPLES,
    }


def analyze_terminal_descent_bins(
    kinematics: list[dict[str, Any]],
    parameters: dict[str, Any],
) -> dict[str, Any]:
    """Summarize observed terminal descent across the pinned 1.5 / 0.7 / 0.3 m/s altitude bins."""
    alt1 = float(parameters["MPC_LAND_ALT1"])
    alt3 = float(parameters["MPC_LAND_ALT3"])
    specs = (
        ("fast_above_alt1", f"agl_m > {alt1:g}", float(parameters["MPC_Z_V_AUTO_DN"]),
         lambda s: s["agl_m"] > alt1),
        ("slow_alt3_to_alt1", f"{alt3:g} < agl_m <= {alt1:g}", float(parameters["MPC_LAND_SPEED"]),
         lambda s: alt3 < s["agl_m"] <= alt1),
        ("crawl_at_or_below_alt3", f"agl_m <= {alt3:g}", float(parameters["MPC_LAND_CRWL"]),
         lambda s: s["agl_m"] <= alt3),
    )
    bins: dict[str, Any] = {}
    for name, condition, nominal_rate, pred in specs:
        selected = [s for s in kinematics if pred(s)]
        if not selected:
            bins[name] = {
                "condition": condition,
                "nominal_rate_mps": nominal_rate,
                "sample_count": 0,
                "window_hrt_us": None,
                "duration_s": 0.0,
                "agl_range_m": None,
                "vz_down_mps": None,
            }
            continue
        vzs = [s["vz_down_mps"] for s in selected]
        agls = [s["agl_m"] for s in selected]
        t0, t1 = selected[0]["hrt_us"], selected[-1]["hrt_us"]
        bins[name] = {
            "condition": condition,
            "nominal_rate_mps": nominal_rate,
            "sample_count": len(selected),
            "window_hrt_us": [t0, t1],
            "duration_s": round((t1 - t0) / 1_000_000.0, 6),
            "agl_range_m": [round(min(agls), 4), round(max(agls), 4)],
            "vz_down_mps": {
                "min": round(min(vzs), 4),
                "median": round(float(median(vzs)), 4),
                "max": round(max(vzs), 4),
            },
        }
    model_upper = None
    if kinematics:
        entry_agl_hi = round(kinematics[0]["agl_m"] + HOME_DATUM_ERROR_M, 6)
        if entry_agl_hi > 0:
            landing = _landing_phases(entry_agl_hi, parameters)
            model_upper = {
                "entry_agl_m": round(kinematics[0]["agl_m"], 4),
                "entry_agl_plus_home_datum_m": round(entry_agl_hi, 4),
                "descent_s": landing["descent"],
                "touchdown_settle_s": landing["touchdown"],
                "total_s": sum(landing.values()),
            }
    return {"bins": bins, "pinned_landing_model": model_upper}


def derive_rtl_phase_brackets(
    truth_samples: list[dict[str, Any]],
    *,
    start_hrt_us: int,
    end_hrt_us: int,
    home_ne_m: tuple[float, float],
    z_pad_m: float,
    parameters: dict[str, Any],
    pad_radius_m: float,
) -> dict[str, Any]:
    """Deterministically derive RTL phase transition brackets from truth samples.

    Each returned boundary is a pair of consecutive truth HRT timestamps
    ``[last_HRT_before_transition_us, first_HRT_at_or_after_transition_us]``
    strictly ordered inside ``(start_hrt_us, end_hrt_us)``.
    """
    rules = compute_rule_parameters(parameters, pad_radius_m=pad_radius_m)

    def fail(reason: str, **extra: Any) -> dict[str, Any]:
        return {
            "ok": False,
            "reason": reason,
            "rules": rules,
            "boundaries_hrt_us": None,
            "transitions": {},
            "terminal_descent_bins": None,
            **extra,
        }

    if type(start_hrt_us) is not int or type(end_hrt_us) is not int or not 0 < start_hrt_us < end_hrt_us:
        return fail("invalid_native_hrt_window")

    seg_raw = [
        row for row in truth_samples
        if type(row.get("hrt_us")) is int and start_hrt_us <= row["hrt_us"] <= end_hrt_us
    ]
    if len(seg_raw) < 6:
        return fail("insufficient_truth_samples_in_native_window", sample_count=len(seg_raw))
    if seg_raw[0]["hrt_us"] != start_hrt_us or seg_raw[-1]["hrt_us"] != end_hrt_us:
        return fail("truth_samples_do_not_match_native_endpoints")
    for idx, row in enumerate(seg_raw):
        if idx > 0 and row["hrt_us"] <= seg_raw[idx - 1]["hrt_us"]:
            return fail("truth_hrt_not_strictly_increasing", bad_index=idx)
        if not _finite(*(row.get(k) for k in ("x", "y", "z", "vx", "vy", "vz"))):
            return fail("truth_sample_non_finite", bad_index=idx)

    kin = [
        _sample_kinematics(
            row,
            index=i,
            start_hrt_us=start_hrt_us,
            home_ne_m=home_ne_m,
            z_pad_m=z_pad_m,
        )
        for i, row in enumerate(seg_raw)
    ]
    n = len(kin)
    before_touchdown = n - 1  # Exclusive index for sustain checks.

    cruise_floor = rules["cruise_floor_mps"]
    braking_radius = rules["braking_radius_m"]
    braking_speed = rules["braking_speed_threshold_mps"]
    terminal_radius = rules["terminal_radius_m"]
    terminal_vxy_max = rules["terminal_vxy_max_mps"]
    terminal_vz_min = rules["terminal_vz_min_mps"]
    sustain = rules["sustain_samples"]

    cruise_pred = lambda s: s["v_toward_home_mps"] >= cruise_floor
    climb_pred = lambda s: s["vz_up_mps"] >= CLIMB_VZ_MIN_MPS
    braking_pred = lambda s: s["r_home_m"] < braking_radius and s["v_toward_home_mps"] < braking_speed
    terminal_pred = (
        lambda s: s["r_home_m"] <= terminal_radius
        and s["v_xy_mps"] <= terminal_vxy_max
        and s["vz_down_mps"] >= terminal_vz_min
    )

    # 1. Capture (or Climb) -> Cruise
    if cruise_pred(kin[0]):
        return fail("capture_to_cruise_transition_not_observed",
                    detail="along-route speed already meets cruise floor at native send")
    k_cruise = _find_sustained_transition(kin, 2, before_touchdown, cruise_pred, sustain=sustain)
    if k_cruise is None:
        return fail("cruise_floor_not_reached",
                    max_v_toward_home_mps=round(max(s["v_toward_home_mps"] for s in kin), 6))

    # 2. Optional Capture -> Climb (only if sustained climb with net altitude gain occurs before cruise)
    k_climb: int | None = None
    climb_candidate = _find_sustained_transition(kin, 2, k_cruise, climb_pred, sustain=sustain)
    if climb_candidate is not None:
        gain = max(s["agl_m"] for s in kin[climb_candidate:k_cruise]) - kin[climb_candidate - 1]["agl_m"]
        if gain >= CLIMB_MIN_GAIN_M:
            k_climb = climb_candidate

    # 3. Cruise -> Braking (must start strictly after cruise[1])
    k_brake = _find_sustained_transition(
        kin, k_cruise + 2, before_touchdown, braking_pred, sustain=sustain
    )
    if k_brake is None:
        return fail("braking_transition_not_found")

    # 4. Braking -> Terminal descent (must start strictly after braking[1] and end strictly before touchdown)
    k_term = _find_sustained_transition(
        kin, k_brake + 2, before_touchdown, terminal_pred, sustain=sustain
    )
    if k_term is None:
        return fail("terminal_descent_transition_not_found")

    rule_descriptions = {
        "climb": (
            f"capture -> climb: first sustained (>={sustain} consecutive samples) upward rate "
            f"vz_up >= {CLIMB_VZ_MIN_MPS:g} m/s before cruise with net altitude gain >= {CLIMB_MIN_GAIN_M:g} m. "
            f"Pinned RTL_RETURN_ALT={rules['rtl_return_alt_m']:g} m is review context."
        ),
        "cruise": (
            f"{'climb' if k_climb is not None else 'capture'} -> cruise: first sustained "
            f"(>={sustain} consecutive samples) along-route progress toward HOME "
            f"v_toward_home >= {cruise_floor:g} m/s "
            f"(min(LEGACY_PROGRESS_MPS={LEGACY_PROGRESS_MPS:g}, 0.8*MPC_XY_CRUISE={0.8 * rules['mpc_xy_cruise_mps']:g}))"
        ),
        "braking": (
            f"cruise -> braking: first sustained (>={sustain} consecutive samples) decay below "
            f"v_toward_home < {braking_speed:g} m/s while r_home < CAPTURE_M={braking_radius:g} m"
        ),
        "terminal": (
            f"braking -> terminal: first sustained (>={sustain} consecutive samples) vertical descent onset "
            f"vz_down >= MPC_LAND_CRWL={terminal_vz_min:g} m/s with horizontal distance "
            f"r_home <= pad_radius={terminal_radius:g} m (NAV_ACC_RAD={rules['nav_acc_rad_m']:g} m) "
            f"and horizontal speed v_xy <= LAND_ENTRY_SPEED_MPS={terminal_vxy_max:g} m/s"
        ),
    }

    selected: list[tuple[str, int]] = []
    if k_climb is not None:
        selected.append(("climb", k_climb))
    selected.extend((("cruise", k_cruise), ("braking", k_brake), ("terminal", k_term)))

    boundaries: dict[str, list[int]] = {}
    transitions: dict[str, dict[str, Any]] = {}
    prev_hi = start_hrt_us
    for label, idx in selected:
        before = kin[idx - 1]
        after = kin[idx]
        lo, hi = before["hrt_us"], after["hrt_us"]
        if not (prev_hi < lo < hi < end_hrt_us):
            return fail(f"non_monotonic_bracket:{label}", prev_hi=prev_hi, bracket=[lo, hi], end=end_hrt_us)
        boundaries[label] = [lo, hi]
        transitions[label] = {
            "rule": rule_descriptions[label],
            "bracket_hrt_us": [lo, hi],
            "dt_us": hi - lo,
            "consecutive_truth_samples": True,
            "before": before,
            "after": after,
            "sustain_followup": kin[idx + 1:idx + sustain],
        }
        prev_hi = hi

    terminal_bins = analyze_terminal_descent_bins(kin[k_term:], parameters)
    return {
        "ok": True,
        "reason": None,
        "rules": rules,
        "sample_count": n,
        "boundaries_hrt_us": boundaries,
        "transitions": transitions,
        "terminal_descent_bins": terminal_bins,
    }


def _inspect_ulog(
    ulog_path: Path,
    *,
    required_endpoints: set[int] | None = None,
    native_window_hrt_us: tuple[int, int] | None = None,
) -> dict[str, Any]:
    """Inspect a PX4 ULog with the exact topic/warning/timestamp semantics of
    ``x1_phase_cell_audit._phase_annotations`` without decoding unused fields."""
    raw = ulog_path.read_bytes()
    ulog_sha = scope_api.digest(raw)
    if len(raw) < HEADER_SIZE or raw[:7] != MAGIC:
        return {
            "path": str(ulog_path),
            "sha256": ulog_sha,
            "bytes": len(raw),
            "parse_error": "not a ULog file (bad magic or truncated header)",
            "missing_topics": sorted(phase_audit.ULOG_TOPICS),
            "warnings": [],
            "dropouts": [],
            "dropouts_in_native_window": [],
            "dropouts_outside_native_window": [],
            "topic_row_counts": {},
            "endpoints_in_phase_topics": {},
            "audit_ulog_ready": False,
            "audit_blocker": "not a ULog file (bad magic or truncated header)",
        }

    # Compute exact byte offset & struct format for the `timestamp` field of each topic.
    format_defs: dict[str, list[tuple[str, str]]] = {}
    ts_specs: dict[str, tuple[int, str, int] | None] = {}

    def _compute_ts_spec(fields: list[tuple[str, str]]) -> tuple[int, str, int] | None:
        pos = 0
        for type_name, name in fields:
            code, count, fmt = _type_info(type_name)
            size = struct.calcsize(fmt) * count
            if name == "timestamp" and count == 1 and code in "bBhHiIqQ":
                return (pos, fmt, size)
            pos += size
        return None

    ids: dict[int, str] = {}
    row_counts: dict[str, int] = {name: 0 for name in phase_audit.ULOG_TOPICS}
    warnings: list[str] = []
    dropouts: list[dict[str, Any]] = []
    endpoint_topics: dict[int, set[str]] = {t: set() for t in (required_endpoints or set())}
    last_gt_ts: int | None = None

    offset = HEADER_SIZE
    raw_len = len(raw)
    while offset + 3 <= raw_len:
        size = struct.unpack_from("<H", raw, offset)[0]
        kind = chr(raw[offset + 2])
        payload_start = offset + 3
        payload_end = payload_start + size
        if payload_end > raw_len:
            warnings.append(f"truncated message {kind!r} at offset {offset}")
            break
        payload = raw[payload_start:payload_end]
        rec_offset = offset
        offset = payload_end
        try:
            if kind == "F":
                text = payload.decode("utf-8", "replace")
                type_name, _, field_text = text.partition(":")
                fields = [_field_parts(item) for item in field_text.split(";")]
                fields = [(t, n) for t, n in fields if t and n]
                key = type_name.strip()
                format_defs[key] = fields
                ts_specs[key] = _compute_ts_spec(fields)
            elif kind == "A":
                if len(payload) < 3:
                    continue
                _, msg_id = struct.unpack_from("<BH", payload)
                text = payload[3:].decode("utf-8", "replace")
                name, separator, field_text = text.partition(":")
                name = name.strip()
                if separator:
                    fields = [_field_parts(item) for item in field_text.split(";")]
                    fields = [(t, n) for t, n in fields if t and n]
                    format_defs[name] = fields
                    ts_specs[name] = _compute_ts_spec(fields)
                ids[msg_id] = name
            elif kind == "D":
                if len(payload) < 2:
                    continue
                msg_id = struct.unpack_from("<H", payload)[0]
                name = ids.get(msg_id)
                if name in phase_audit.ULOG_TOPICS:
                    row_counts[name] += 1
                    spec = ts_specs.get(name)
                    if spec is not None and 2 + spec[0] + spec[2] <= len(payload):
                        ts = struct.unpack_from(spec[1], payload, 2 + spec[0])[0]
                        if name == "vehicle_local_position_groundtruth":
                            last_gt_ts = ts
                        if name in phase_audit.PHASE_EVIDENCE_TOPICS and ts in endpoint_topics:
                            endpoint_topics[ts].add(name)
            elif kind == "O":
                duration_ms = struct.unpack_from("<H", payload)[0]
                warnings.append(f"dropout message at {rec_offset}: {duration_ms} ms")
                dropouts.append({
                    "byte_offset": rec_offset,
                    "duration_ms": duration_ms,
                    "last_groundtruth_hrt_us": last_gt_ts,
                })
        except (struct.error, UnicodeError, ValueError) as exc:
            warnings.append(f"could not decode {kind!r} at offset {offset}: {exc}")

    missing_topics = sorted(name for name, count in row_counts.items() if count == 0)
    in_native = []
    outside_native = []
    if native_window_hrt_us is not None:
        lo, hi = native_window_hrt_us
        for d in dropouts:
            ts = d["last_groundtruth_hrt_us"]
            if ts is not None and lo <= ts <= hi:
                in_native.append(d)
            else:
                outside_native.append(d)
    else:
        outside_native = list(dropouts)

    missing_endpoints = sorted(t for t, topics in endpoint_topics.items() if not topics)
    audit_blocker = None
    if missing_topics or warnings:
        audit_blocker = (
            f"phase_cell_ulog_evidence_incomplete: missing={missing_topics}, warnings={warnings}"
        )
    elif missing_endpoints:
        audit_blocker = f"phase_cell_annotation_needs_ulog_hrt_bracket: missing_endpoints={missing_endpoints}"

    return {
        "path": str(ulog_path),
        "sha256": ulog_sha,
        "bytes": len(raw),
        "parse_error": None,
        "missing_topics": missing_topics,
        "warnings": warnings,
        "dropouts": dropouts,
        "dropouts_in_native_window": in_native,
        "dropouts_outside_native_window": outside_native,
        "topic_row_counts": {k: row_counts[k] for k in sorted(row_counts)},
        "endpoints_in_phase_topics": {str(t): sorted(v) for t, v in sorted(endpoint_topics.items())},
        "missing_endpoints": missing_endpoints,
        "audit_ulog_ready": audit_blocker is None,
        "audit_blocker": audit_blocker,
    }


def annotate_attempt(attempt: Path, *, esc_override: Path | None = None) -> dict[str, Any]:
    """Run deterministic offline phase-window annotation + unmodified audit on one attempt.

    Never writes into ``attempt``. Keeps ``coverage: "unknown"`` for RTL proposals.
    """
    root = attempt.resolve()
    trace, evidence = phase_audit.verify_attempt(root)
    audit_result = phase_audit.audit_attempt(root, esc_override=esc_override)

    base: dict[str, Any] = {
        "schema": PROPOSAL_SCHEMA,
        "basis": "ASSUMED_SIM",
        "scope": "SITL-only",
        "annotator": ANNOTATOR_LABEL,
        "attempt": str(root),
        "cell_id": trace["cell_id"],
        "action": trace["action"],
        "scope_sha256": trace["scope_sha256"],
        "flight_result_sha256": trace["flight_result_sha256"],
        "audit": audit_result,
    }

    if evidence is None:
        return {
            **base,
            "status": "blocked",
            "coverage": "unknown",
            "reason": trace.get("reason") or "phase_cell_not_collected",
            "phase_windows": None,
            "ulog_check": None,
            "transitions": {},
            "terminal_descent_bins": None,
            "proposed_unreviewed_energy": None,
        }

    result, _, truth, contact, counter = evidence
    scope = strict_json_loads((root / "inputs/scope.json").read_bytes(), name="scope.json")
    parameters = scope["parameters"]
    pad_radius_m = scope["pad"]["radius_m"]
    home_ne_m = tuple(contact["conversion_constants"]["pad_center_ne_m"])
    z_pad_m = float(contact["conversion_constants"]["z_pad_m"])
    sent_ns = trace["native_send_ns"]
    before_cmd = next((row for row in reversed(truth) if row["received_us"] * 1000 < sent_ns), None)
    td_sample = contact["touchdown_sample"]
    start_hrt_us = before_cmd["hrt_us"] if before_cmd is not None else None
    end_hrt_us = td_sample["hrt_us"]

    ulogs = result.get("ulogs") or []
    ulog_entry = ulogs[0] if len(ulogs) == 1 else None
    ulog_path = (root / ulog_entry["path"]) if ulog_entry is not None else None

    base.update(
        scenario_id=result["scenario_id"],
        mavlink_sha256=trace["mavlink_sha256"],
        raw_truth_sha256=result["raw_logs"]["truth"]["sha256"],
        raw_esc_sha256=result["raw_logs"]["esc"]["sha256"],
        counter_review_sha256=trace.get("counter_review_sha256"),
        native_window_hrt_us=[start_hrt_us, end_hrt_us] if start_hrt_us is not None else None,
        phase_windows_result_status=(result.get("phase_windows") or {}).get("status"),
    )

    if result["action"] != "return":
        # LAND control needs no RTL phase brackets.
        ulog_check = (
            _inspect_ulog(
                ulog_path,
                native_window_hrt_us=(start_hrt_us, end_hrt_us) if start_hrt_us is not None else None,
            )
            if ulog_path is not None and ulog_path.is_file()
            else {
                "ulog_count": len(ulogs),
                "audit_ulog_ready": False,
                "audit_blocker": "single_ulog_unavailable",
            }
        )
        ulog_check["ulog_count"] = len(ulogs)
        seg = [
            _sample_kinematics(
                row, index=i, start_hrt_us=start_hrt_us, home_ne_m=home_ne_m, z_pad_m=z_pad_m
            )
            for i, row in enumerate(
                r for r in truth if start_hrt_us is not None and start_hrt_us <= r["hrt_us"] <= end_hrt_us
            )
        ]
        return {
            **base,
            "status": "not_applicable_land_control",
            "coverage": audit_result["coverage"],
            "reason": audit_result["reason"],
            "phase_windows": None,
            "ulog_check": ulog_check,
            "transitions": {},
            "terminal_descent_bins": analyze_terminal_descent_bins(seg, parameters) if seg else None,
            "proposed_unreviewed_energy": None,
        }

    # RTL attempt: derive phase brackets deterministically from truth.
    derived = derive_rtl_phase_brackets(
        truth,
        start_hrt_us=start_hrt_us,
        end_hrt_us=end_hrt_us,
        home_ne_m=home_ne_m,
        z_pad_m=z_pad_m,
        parameters=parameters,
        pad_radius_m=pad_radius_m,
    )

    required_endpoints: set[int] = set()
    if derived["ok"]:
        for pair in derived["boundaries_hrt_us"].values():
            required_endpoints.update(pair)

    if ulog_path is not None and ulog_path.is_file():
        ulog_check = _inspect_ulog(
            ulog_path,
            required_endpoints=required_endpoints,
            native_window_hrt_us=(start_hrt_us, end_hrt_us) if start_hrt_us is not None else None,
        )
        ulog_check["ulog_count"] = len(ulogs)
        ulog_sha = ulog_check["sha256"]
    else:
        ulog_check = {
            "ulog_count": len(ulogs),
            "path": None,
            "sha256": None,
            "missing_topics": sorted(phase_audit.ULOG_TOPICS),
            "warnings": [],
            "dropouts": [],
            "dropouts_in_native_window": [],
            "dropouts_outside_native_window": [],
            "endpoints_in_phase_topics": {},
            "missing_endpoints": sorted(required_endpoints),
            "audit_ulog_ready": False,
            "audit_blocker": "single_ulog_unavailable",
        }
        ulog_sha = None

    if not derived["ok"]:
        return {
            **base,
            "status": "blocked",
            "coverage": "unknown",
            "reason": derived["reason"],
            "rules": derived["rules"],
            "phase_windows": None,
            "ulog_check": ulog_check,
            "transitions": {},
            "terminal_descent_bins": None,
            "proposed_unreviewed_energy": None,
        }

    # Annotate per-transition ULog endpoint presence for the reviewer.
    ep_map = ulog_check.get("endpoints_in_phase_topics") or {}
    transitions = {}
    for label, entry in derived["transitions"].items():
        lo, hi = entry["bracket_hrt_us"]
        transitions[label] = {
            **entry,
            "ulog_endpoints_present": [bool(ep_map.get(str(lo))), bool(ep_map.get(str(hi)))],
            "ulog_endpoint_topics": [ep_map.get(str(lo), []), ep_map.get(str(hi), [])],
        }

    phase_windows = {
        "mavlink_sha256": trace["mavlink_sha256"],
        "ulog_sha256": ulog_sha,
        "boundaries_hrt_us": derived["boundaries_hrt_us"],
    }

    # Compute diagnostic proposed, unreviewed energy split (NEVER grants coverage).
    esc = result["raw_logs"]["esc"]
    esc_path = esc_override.resolve() if esc_override is not None else root / esc["path"]
    raw_energy = audit_native_energy(
        contact,
        truth,
        action=result["action"],
        sent_ns=sent_ns,
        esc_log={**esc, "path": str(esc_path)},
        counter_meta=counter,
        rtl_boundaries=derived["boundaries_hrt_us"],
    )
    proposed_energy: dict[str, Any] = {
        "status": "proposed, unreviewed",
        "annotator": ANNOTATOR_LABEL,
        "coverage": "unknown",
        "native_energy_state": raw_energy.get("state"),
        "native_energy_reason": raw_energy.get("reason"),
    }
    if raw_energy.get("state") == "covered":
        proposed_energy.update(
            truth_interval_hrt_us=raw_energy["truth_interval_hrt_us"],
            billed_interval_hrt_us=raw_energy["billed_interval_hrt_us"],
            duration_upper_us=raw_energy["duration_upper_us"],
            duration_s=round(raw_energy["duration_upper_us"] / 1_000_000.0, 6),
            interval_count=raw_energy["interval_count"],
            peak_pack_power_upper_w=raw_energy["peak_pack_power_upper_w"],
            energy_upper_hj=raw_energy["energy_upper_hj"],
            energy_upper_wh=round(raw_energy["energy_upper_hj"] / 36.0, 6),
        )
        rtl_phases = raw_energy.get("rtl_phases") or {}
        if rtl_phases.get("state") == "observed_path_only":
            phases_out = {}
            for pname, pm in rtl_phases["measurements"].items():
                phases_out[pname] = {
                    **pm,
                    "duration_s": round(pm["duration_upper_us"] / 1_000_000.0, 6),
                    "energy_upper_wh": round(pm["energy_upper_hj"] / 36.0, 6),
                }
            proposed_energy["phases"] = phases_out
            proposed_energy["phase_energy_sum_hj"] = sum(
                m["energy_upper_hj"] for m in phases_out.values()
            )
        else:
            proposed_energy["phases"] = None
            proposed_energy["phases_reason"] = rtl_phases.get("reason")

    return {
        **base,
        "status": "proposed_unreviewed",
        "coverage": "unknown",
        "reason": "phase_windows_review_pending",
        "rules": derived["rules"],
        "truth_sample_count": derived["sample_count"],
        "phase_windows": phase_windows,
        "ulog_check": ulog_check,
        "transitions": transitions,
        "terminal_descent_bins": derived["terminal_descent_bins"],
        "proposed_unreviewed_energy": proposed_energy,
    }


def render_review_sheet(proposal: dict[str, Any]) -> str:
    """Render a deterministic, human-readable Markdown review sheet."""
    lines: list[str] = []
    lines.append(f"# X1 Phase-Cell Phase-Window Review Sheet (`{proposal['cell_id']}`)")
    lines.append("")
    lines.append(f"- **annotator**: `{proposal['annotator']}`")
    lines.append(f"- **basis / scope**: `{proposal['basis']}` / `{proposal['scope']}`")
    lines.append(f"- **proposal status**: `{proposal['status']}`")
    lines.append(f"- **proposal coverage**: `{proposal['coverage']}` (reason: `{proposal['reason']}`)")
    audit = proposal["audit"]
    lines.append(f"- **audit coverage (unmodified `x1_phase_cell_audit`)**: `{audit['coverage']}` (reason: `{audit.get('reason')}`)")
    lines.append("")

    lines.append("## Attempt & Artifact Digests")
    lines.append("")
    lines.append("| Field | Value |")
    lines.append("| --- | --- |")
    for label, key in (
        ("Attempt", "attempt"),
        ("Scenario ID", "scenario_id"),
        ("Cell ID", "cell_id"),
        ("Action", "action"),
        ("Scope SHA-256", "scope_sha256"),
        ("Flight Result SHA-256", "flight_result_sha256"),
        ("MAVLink SHA-256", "mavlink_sha256"),
        ("Raw Truth SHA-256", "raw_truth_sha256"),
        ("Raw ESC SHA-256", "raw_esc_sha256"),
        ("Counter Review SHA-256", "counter_review_sha256"),
        ("Native Window HRT (us)", "native_window_hrt_us"),
    ):
        val = proposal.get(key)
        lines.append(f"| {label} | `{val}` |")
    lines.append("")

    ulog = proposal.get("ulog_check") or {}
    lines.append("## ULog Binding & Audit Readiness")
    lines.append("")
    lines.append(f"- **Archived ULog count**: `{ulog.get('ulog_count', 0)}` (`result.phase_windows.status = {proposal.get('phase_windows_result_status')}`)")
    lines.append(f"- **ULog path**: `{ulog.get('path')}`")
    lines.append(f"- **ULog SHA-256**: `{ulog.get('sha256')}`")
    lines.append(f"- **Missing required ULog topics**: `{ulog.get('missing_topics')}`")
    lines.append(f"- **ULog parser warnings count**: `{len(ulog.get('warnings') or [])}`")
    lines.append(f"- **Dropouts inside native window**: `{len(ulog.get('dropouts_in_native_window') or [])}`")
    lines.append(f"- **Dropouts outside native window**: `{len(ulog.get('dropouts_outside_native_window') or [])}`")
    lines.append(f"- **Audit `_phase_annotations` ready**: `{ulog.get('audit_ulog_ready')}`")
    if ulog.get("audit_blocker"):
        lines.append(f"- **Audit blocker**: `{ulog['audit_blocker']}`")
    if ulog.get("dropouts"):
        lines.append("")
        lines.append("| Byte Offset | Dropout (ms) | Preceding Groundtruth Record HRT (us) | Preceding Record vs Native Start (s) |")
        lines.append("| ---: | ---: | ---: | ---: |")
        start_hrt = (proposal.get("native_window_hrt_us") or [None])[0]
        for d in ulog["dropouts"]:
            ts = d["last_groundtruth_hrt_us"]
            rel = f"{(ts - start_hrt) / 1e6:+.3f}" if ts is not None and start_hrt is not None else "n/a"
            lines.append(f"| {d['byte_offset']} | {d['duration_ms']} | {ts} | {rel} |")
    lines.append("")

    if proposal["action"] != "return":
        lines.append("## LAND Control Summary")
        lines.append("")
        lines.append("`AUTO.LAND` controls require no RTL phase transition brackets.")
        energy = audit.get("energy") or {}
        if audit.get("coverage") == "observed_path_only" and energy.get("state") == "covered":
            lines.append("")
            lines.append("| Metric | Value |")
            lines.append("| --- | ---: |")
            lines.append(f"| Duration upper (s) | {energy['duration_upper_us'] / 1e6:.6f} |")
            lines.append(f"| Peak pack power upper (W) | {energy['peak_pack_power_upper_w']} |")
            lines.append(f"| Energy upper (hJ) | {energy['energy_upper_hj']} |")
            lines.append(f"| Energy upper (Wh) | {energy['energy_upper_hj'] / 36.0:.6f} |")
            lines.append(f"| Billed intervals | {energy['interval_count']} |")
        lines.append("")
    elif proposal["status"] == "proposed_unreviewed":
        lines.append("## Documented Pinned-Parameter Rules")
        lines.append("")
        rules = proposal["rules"]
        lines.append("| Parameter | Value |")
        lines.append("| --- | ---: |")
        for k, v in rules.items():
            lines.append(f"| `{k}` | `{v}` |")
        lines.append("")
        lines.append("Thresholds are evaluated on unrounded truth kinematics. The projected HOME speed is the velocity dot product with the horizontal unit vector toward HOME. The cruise floor, sustain filter, and separate climb test are annotation rules. Review them against the pinned PX4 branch and setpoints.")
        lines.append("")

        lines.append("## Proposed Phase Transition Brackets (Unreviewed)")
        lines.append("")
        for label, tr in proposal["transitions"].items():
            lo, hi = tr["bracket_hrt_us"]
            lines.append(f"### `{label}`: `[{lo}, {hi}]` (width `{tr['dt_us'] / 1000.0:.3f} ms`)")
            lines.append("")
            lines.append(f"- **Rule**: {tr['rule']}")
            lines.append(f"- **Consecutive truth samples**: `{tr['consecutive_truth_samples']}`")
            lines.append(f"- **ULog `PHASE_EVIDENCE_TOPICS` match**: `{tr['ulog_endpoints_present']}` (`{tr['ulog_endpoint_topics']}`)")
            lines.append("")
            lines.append("| Sample | Index | HRT (us) | r_home (m) | AGL (m) | v_xy (m/s) | v_toward_home (m/s) | vz_down (m/s) | NED position (m) | NED velocity (m/s) |")
            lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- |")
            samples = [("before", tr["before"]), ("after", tr["after"])]
            samples.extend((f"after+{i}", s) for i, s in enumerate(tr["sustain_followup"], 1))
            for side, s in samples:
                position = (s["x"], s["y"], s["z"])
                velocity = (s["vx"], s["vy"], s["vz"])
                lines.append(
                    f"| `{side}` | {s['index']} | {s['hrt_us']} | {s['r_home_m']} | {s['agl_m']} | "
                    f"{s['v_xy_mps']} | {s['v_toward_home_mps']} | {s['vz_down_mps']} | `{position}` | `{velocity}` |"
                )
            lines.append("")

        pe = proposal.get("proposed_unreviewed_energy") or {}
        lines.append("## Proposed, Unreviewed RTL Energy & Time Split (NOT COVERAGE)")
        lines.append("")
        lines.append(f"> **WARNING**: `annotator: {ANNOTATOR_LABEL}`. Coverage remains `unknown` until the compute line independently verifies the brackets and ULog completeness.")
        lines.append("")
        if pe.get("phases"):
            lines.append("| Phase | Window HRT (us) | Billed HRT (us) | Duration (s) | Peak Power (W) | Energy (hJ) | Energy (Wh) | Intervals |")
            lines.append("| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |")
            for pname, pm in pe["phases"].items():
                lines.append(
                    f"| `{pname}` | `{pm['window_hrt_us']}` | `{pm['billed_interval_hrt_us']}` | "
                    f"{pm['duration_s']:.3f} | {pm['peak_pack_power_upper_w']} | "
                    f"{pm['energy_upper_hj']} | {pm['energy_upper_wh']:.3f} | {pm['interval_count']} |"
                )
            lines.append(
                f"| **Total (whole native action)** | `{pe['truth_interval_hrt_us']}` | `{pe['billed_interval_hrt_us']}` | "
                f"**{pe['duration_s']:.3f}** | **{pe['peak_pack_power_upper_w']}** | "
                f"**{pe['energy_upper_hj']}** | **{pe['energy_upper_wh']:.3f}** | **{pe['interval_count']}** |"
            )
            lines.append("")
            lines.append(
                f"- Sum of per-phase `energy_upper_hj` (double-billed across shared transition brackets): "
                f"`{pe['phase_energy_sum_hj']} hJ` vs whole-action `{pe['energy_upper_hj']} hJ`."
            )
            lines.append("")
    else:
        lines.append("## Annotation Blocked")
        lines.append("")
        lines.append(f"Bracket derivation failed closed with reason: `{proposal['reason']}`.")
        lines.append("")

    tbins = proposal.get("terminal_descent_bins")
    if tbins:
        lines.append("## Terminal Descent Speed-Bin Breakdown (1.5 / 0.7 / 0.3 m/s)")
        lines.append("")
        lines.append("| Bin | Condition | Nominal Rate (m/s) | Samples | Duration (s) | AGL Range (m) | vz_down min/med/max (m/s) |")
        lines.append("| --- | --- | ---: | ---: | ---: | --- | --- |")
        for bname, b in tbins["bins"].items():
            vz = b["vz_down_mps"]
            vz_str = f"{vz['min']:.3f} / {vz['median']:.3f} / {vz['max']:.3f}" if vz else "n/a"
            agl_str = f"{b['agl_range_m'][0]:.2f}..{b['agl_range_m'][1]:.2f}" if b["agl_range_m"] else "n/a"
            lines.append(
                f"| `{bname}` | `{b['condition']}` | {b['nominal_rate_mps']:.1f} | "
                f"{b['sample_count']} | {b['duration_s']:.3f} | {agl_str} | {vz_str} |"
            )
        model = tbins.get("pinned_landing_model")
        if model:
            lines.append("")
            lines.append(
                f"- Pinned `_landing_phases({model['entry_agl_plus_home_datum_m']:.2f} m)` upper bound: "
                f"`descent={model['descent_s']} s`, `touchdown_settle={model['touchdown_settle_s']} s`, "
                f"`total={model['total_s']} s`."
            )
        lines.append("")

    lines.append("## Compute-Line Review Gate")
    lines.append("")
    lines.append("- This sheet was generated automatically (`annotator: automatic, review pending`).")
    lines.append("- Do **not** copy proposed brackets into `<attempt>/phase-windows.json` or invoke `--record-phase-observations` until an independent compute-line reviewer verifies every transition bracket against the ULog and resolves any ULog blocker.")
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("attempt", type=Path, help="Archived phase-cell attempt directory (read-only)")
    parser.add_argument(
        "--output-windows",
        type=Path,
        help="Write exact audit-schema phase-windows JSON (mavlink_sha256, ulog_sha256, boundaries_hrt_us) outside the attempt",
    )
    parser.add_argument(
        "--output-review",
        type=Path,
        help="Write human-readable Markdown review sheet",
    )
    parser.add_argument(
        "--output-json",
        type=Path,
        help="Write full annotator proposal JSON (with annotator: automatic, review pending)",
    )
    parser.add_argument(
        "--esc-override",
        type=Path,
        help="Relocated copy of the attempt's hash-bound ESC log",
    )
    args = parser.parse_args(argv)
    attempt_root = args.attempt.resolve()
    for out_path in (args.output_windows, args.output_review, args.output_json):
        if out_path is not None:
            resolved = out_path.resolve()
            if resolved == attempt_root / "phase-windows.json" or attempt_root in resolved.parents:
                parser.error(
                    f"refusing to write unreviewed annotator output inside archived attempt directory: {out_path}"
                )
    try:
        proposal = annotate_attempt(args.attempt, esc_override=args.esc_override)
        review_md = render_review_sheet(proposal)
        if args.output_review is not None:
            args.output_review.parent.mkdir(parents=True, exist_ok=True)
            args.output_review.write_text(review_md, encoding="utf-8")
        if args.output_json is not None:
            args.output_json.parent.mkdir(parents=True, exist_ok=True)
            args.output_json.write_bytes(scope_api.manifest_bytes(proposal))
        else:
            sys.stdout.write(json.dumps(proposal, indent=2, allow_nan=False) + "\n")
        if args.output_windows is not None:
            windows = proposal["phase_windows"]
            if windows is None or windows["ulog_sha256"] is None:
                reason = "single_ulog_unavailable" if windows is not None else proposal["reason"]
                raise ValueError(f"cannot write phase-windows JSON: status={proposal['status']}, reason={reason}")
            args.output_windows.parent.mkdir(parents=True, exist_ok=True)
            args.output_windows.write_bytes(scope_api.manifest_bytes(windows))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(2, f"{parser.prog}: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
