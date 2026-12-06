"""Tests for deterministic offline X1 phase-cell phase-window annotation."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import struct

import pytest

from scripts import x1_longphase_audit
from scripts import x1_phase_cell_audit as audit
from scripts import x1_phase_cell_collect as collect
from scripts import x1_phase_cell_phase_windows as annotator
from scripts import x1_phase_cell_scope as scope_api
from scripts.analyze_px4_ulog import HEADER_SIZE, MAGIC
from tests.test_x1_phase_cell import synthetic_attempt, write_json, write_rows


PINNED_PARAMS = {
    "RTL_TYPE": 0,
    "RTL_CONE_ANG": 0,
    "RTL_LAND_DELAY": 0,
    "RTL_DESCEND_ALT": 73,
    "RTL_RETURN_ALT": 73,
    "MPC_XY_CRUISE": 5.0,
    "MPC_Z_V_AUTO_DN": 1.5,
    "MPC_LAND_SPEED": 0.7,
    "MPC_LAND_ALT1": 10.0,
    "MPC_LAND_ALT3": 1.0,
    "MPC_LAND_CRWL": 0.3,
    "NAV_ACC_RAD": 2.0,
}


def _make_sample(hrt_us: int, *, x: float, y: float, z: float, vx: float, vy: float, vz: float) -> dict:
    return {
        "hrt_us": hrt_us,
        "x": x,
        "y": y,
        "z": z,
        "vx": vx,
        "vy": vy,
        "vz": vz,
    }


def _synthetic_rtl_truth(
    *,
    start_hrt_us: int = 10_000_000,
    dt_us: int = 20_000,
    with_climb: bool = False,
    start_agl_m: float = 84.0,
    z_pad_m: float = -0.4,
    max_cruise_speed: float = 4.9,
    cruise_dip_outside_capture: bool = False,
    noise_spikes: bool = False,
    omit_braking: bool = False,
    omit_terminal: bool = False,
) -> tuple[list[dict], int, int]:
    """Generate a synthetic RTL truth trajectory moving along +N toward HOME (0,0)."""
    samples: list[dict] = []
    t = start_hrt_us
    x = 65.0
    agl = start_agl_m

    def push(vx: float, vz: float) -> None:
        nonlocal t, x, agl
        z = z_pad_m - agl
        samples.append(_make_sample(t, x=x, y=0.0, z=z, vx=vx, vy=0.0, vz=vz))
        dt_s = dt_us / 1_000_000.0
        x = max(0.0, x + vx * dt_s)
        agl = max(0.0, agl - vz * dt_s)
        t += dt_us

    # Capture: brief outward drift then ramp-up toward HOME (negative vx = toward HOME)
    for i in range(25):
        vx = 1.0 - 0.1 * i if i < 15 else -(i - 14) * 0.35
        if noise_spikes and i == 8:
            vx = -4.8  # 1-sample noise spike during capture (should be rejected by sustain=3)
        vz = 0.0
        if noise_spikes and i == 5:
            vz = -1.2  # 1-sample upward spike
        push(vx, vz)

    # Optional climb phase before cruise
    if with_climb:
        for _ in range(120):
            push(-0.2, -1.5)  # vz=-1.5 -> vz_up=+1.5 m/s, climbs ~3.6 m

    # Accelerate cleanly into cruise
    for spd in (3.2, 3.6, 3.9, 4.1, 4.4, 4.7):
        push(-spd, 0.0)

    # Cruise toward HOME
    step = 0
    while x > 10.0 and step < 1500:
        spd = max_cruise_speed
        if cruise_dip_outside_capture and 40.0 <= x <= 48.0:
            spd = 3.5  # Dip below 4.0 while r > CAPTURE_M (25 m) -> must NOT trigger braking
        if noise_spikes and step == 100 and x < 20.0:
            spd = 3.5  # 1-sample dip inside 25 m -> rejected by sustain=3
        push(-spd, 0.0)
        step += 1

    # Braking inside r < 25 m
    if not omit_braking:
        for spd in (4.5, 4.1, 3.8, 3.3, 2.7, 2.0, 1.3, 0.7, 0.3, 0.1, 0.1, 0.1):
            vz = 0.0
            if noise_spikes and spd == 0.7:
                vz = 0.6  # 1-sample descent spike -> rejected by sustain=3
            push(-spd, vz)
    else:
        for _ in range(10):
            push(-max_cruise_speed, 0.0)

    # Terminal descent across 1.5 / 0.7 / 0.3 m/s bins
    if omit_braking:
        for _ in range(20):
            push(-max_cruise_speed, 0.0)
    elif not omit_terminal:
        push(0.0, 0.15)
        push(0.0, 0.25)
        while agl > 10.0:
            push(0.0, 1.5)
        while agl > 1.0:
            push(0.0, 0.7)
        while agl > 0.02:
            push(0.0, 0.3)
        push(0.0, 0.0)
    else:
        for _ in range(20):
            push(0.0, 0.05)

    end_hrt_us = samples[-1]["hrt_us"]
    return samples, start_hrt_us, end_hrt_us


def _build_synthetic_ulog(
    timestamps: list[int],
    *,
    dropout_at_index: int | None = None,
    dropout_ms: int = 1200,
    omit_topic: str | None = None,
) -> bytes:
    def record(kind: bytes, payload: bytes) -> bytes:
        return struct.pack("<Hc", len(payload), kind) + payload

    raw = bytearray(MAGIC.ljust(HEADER_SIZE, b"\x00"))
    topics = [name for name in sorted(audit.ULOG_TOPICS) if name != omit_topic]
    for index, topic in enumerate(topics):
        raw.extend(record(b"F", f"{topic}:uint64_t timestamp;".encode()))
        raw.extend(record(b"A", struct.pack("<BH", 0, index) + topic.encode()))
    for ti, ts in enumerate(timestamps):
        if dropout_at_index is not None and ti == dropout_at_index:
            raw.extend(record(b"O", struct.pack("<H", dropout_ms)))
        for index in range(len(topics)):
            raw.extend(record(b"D", struct.pack("<HQ", index, ts)))
    if dropout_at_index == len(timestamps):
        raw.extend(record(b"O", struct.pack("<H", dropout_ms)))
    return bytes(raw)


def _synthetic_rtl_archive(
    root: Path,
    *,
    include_ulog: bool = True,
    ulog_dropout: str | None = None,
    land_control: bool = False,
) -> tuple[Path | None, list[int]]:
    """Build a verified synthetic phase-cell archive with a realistic RTL (or LAND) truth profile."""
    scope, cell, landing = synthetic_attempt(root)
    mavlink_path = root / "flight/episodes/episode-0000-cpu/mavlink.jsonl"
    mav_rows = [json.loads(line) for line in mavlink_path.read_text().splitlines()]
    raw_truth = [json.loads(line) for line in (root / "truth.jsonl").read_text().splitlines()]

    # Patch truth samples between native send (45.05s) and contact (52.00s) to have realistic RTL motion.
    # Keep stationary pre-arm (hrt < 3s) and contact (hrt >= 52s) untouched for touchdown certification.
    send_hrt = 45_000_000
    contact_hrt = 52_000_000
    in_window = [i for i, row in enumerate(raw_truth) if send_hrt <= row["row"]["timestamp"] < contact_hrt]
    n_win = len(in_window)
    assert n_win >= 100

    # Index truth samples in mavlink by (received_us, hrt_us)
    mav_truth_by_key = {
        (row["received_us"], row["hrt_us"]): row
        for row in mav_rows
        if row.get("message_type") == "scenario_visible_truth_sample"
    }

    z_pad = 0.0
    truth_hrts: list[int] = []
    for pos, idx in enumerate(in_window):
        entry = raw_truth[idx]
        hrt = entry["row"]["timestamp"]
        truth_hrts.append(hrt)
        if land_control:
            # Pure vertical descent at HOME
            frac = pos / max(1, n_win - 1)
            agl = max(0.35, 84.0 * (1.0 - frac))
            x, y, z, vx, vy, vz = 0.0, 0.0, z_pad - agl, 0.0, 0.0, 1.5 if agl > 10 else 0.7
        else:
            # 0..19: capture (accelerates toward HOME)
            # 20..59: cruise at 4.8 m/s from r=65 -> r=15
            # 60..79: braking from r=14 -> r=1.0, speed 3.8 -> 0.1
            # 80..end: terminal descent at r=1.0, vz=1.5 -> 0.7 -> 0.3
            if pos < 20:
                x = 65.0 - 0.1 * pos
                vx = -0.15 * pos  # 0 -> -2.85 m/s
                agl = 84.0
                vz = 0.0
            elif pos < 60:
                frac = (pos - 20) / 40.0
                x = 62.0 - 47.0 * frac  # 62 -> 15 m
                vx = -4.8
                agl = 84.0
                vz = 0.0
            elif pos < 80:
                frac = (pos - 60) / 20.0
                x = 14.0 * (1.0 - frac) + 1.0  # 15 -> 1.0 m
                vx = -(3.5 * (1.0 - frac) + 0.1)
                agl = 84.0
                vz = 0.0
            else:
                frac = (pos - 80) / max(1, n_win - 80)
                x = 0.5
                vx = 0.0
                agl = max(0.35, 84.0 * (1.0 - frac))
                vz = 1.5 if agl > 10.0 else (0.7 if agl > 1.0 else 0.3)
            y, z, vy = 0.0, z_pad - agl, 0.0
        for target in (entry["row"], mav_truth_by_key[(entry["received_us"], hrt)]):
            target.update(x=x, y=y, z=z, vx=vx, vy=vy, vz=vz)

    if land_control:
        # Update plan/cell/decision/command/handoff/landing to land-h83-hover
        land_cell = next(c for c in scope["land_controls"] if c["cell_id"] == "land-h83-hover")
        inputs = root / "inputs"
        plan = json.loads((inputs / "plan.json").read_bytes())
        plan["cell_id"] = "land-h83-hover"
        plan["target"] = {"radius_m": 0, "height_m": 83, "entry_speed_mps": 0}
        plan["staging"].update(
            start_along_m=0, loiter_along_m=0, limit_along_m=0, command_speed_mps=0,
            radius_tolerance_m=2, height_tolerance_m=1, speed_tolerance_mps=0.5,
        )
        plan_path = write_json(inputs / "plan.json", plan)
        write_json(
            inputs / "plan-review.json",
            dict(
                schema="x1.phase-cell-plan-review.v1",
                basis="ASSUMED_SIM",
                scope="SITL-only",
                decision="approved",
                scope_sha256=scope["scope_sha256"],
                plan_sha256=scope_api.digest(plan_path.read_bytes()),
            ),
        )
        for row in mav_rows:
            mt = row.get("message_type")
            if mt == "phase_cell_decision":
                row["cell_id"] = "land-h83-hover"
                row["action"] = "land-now"
                row["frame"].update(
                    radius_m=0.0, height_m=83.0, along_m=0.0, cross_m=0.0,
                    along_velocity_mps=0.0, speed_upper_mps=0.0,
                )
            elif mt == "scenario_native_command":
                row.update(action="land-now", command=176, params=[1, 4, 6, 0, 0, 0, 0], expected_mode=[4, 6])
            elif mt == "scenario_native_handoff":
                row.update(action="land-now", command=176, expected_mode=[4, 6])
        cell = land_cell
        landing = dict(status="landed", method="native_land-now", landed_state=1, vtol_state=3)

    write_rows(root / "truth.jsonl", raw_truth)
    write_rows(mavlink_path, mav_rows)

    ulog_path: Path | None = None
    if include_ulog:
        ulog_path = root / "flight/episodes/episode-0000-cpu/flight.ulg"
        all_ts = [1_000_000, 2_000_000, *truth_hrts, contact_hrt]
        dropout_index = {None: None, "outside": 1, "inside": all_ts.index(contact_hrt)}[ulog_dropout]
        ulog_bytes = _build_synthetic_ulog(
            all_ts,
            dropout_at_index=dropout_index,
            dropout_ms=850,
        )
        ulog_path.write_bytes(ulog_bytes)

    _, result = collect.finalize(root, scope, cell, landing, None)
    assert result["status"] == "collected", result["reason"]
    return ulog_path, truth_hrts


# --- Pure Rule Engine & Edge-Case Tests ---


def test_derive_rtl_brackets_nominal_no_climb_and_determinism():
    samples, start, end = _synthetic_rtl_truth(with_climb=False)
    r1 = annotator.derive_rtl_phase_brackets(
        samples,
        start_hrt_us=start,
        end_hrt_us=end,
        home_ne_m=(0.0, 0.0),
        z_pad_m=-0.4,
        parameters=PINNED_PARAMS,
        pad_radius_m=16.0,
    )
    r2 = annotator.derive_rtl_phase_brackets(
        samples,
        start_hrt_us=start,
        end_hrt_us=end,
        home_ne_m=(0.0, 0.0),
        z_pad_m=-0.4,
        parameters=PINNED_PARAMS,
        pad_radius_m=16.0,
    )
    assert r1 == r2
    assert scope_api.manifest_bytes(r1) == scope_api.manifest_bytes(r2)
    assert r1["ok"] is True
    b = r1["boundaries_hrt_us"]
    assert list(b.keys()) == ["cruise", "braking", "terminal"]
    assert "climb" not in b
    assert start < b["cruise"][0] < b["cruise"][1] < b["braking"][0] < b["braking"][1] < b["terminal"][0] < b["terminal"][1] < end
    # Verify consecutive truth samples and strict predicate crossing
    for label in ("cruise", "braking", "terminal"):
        tr = r1["transitions"][label]
        assert tr["before"]["index"] + 1 == tr["after"]["index"]
        assert tr["bracket_hrt_us"] == [tr["before"]["hrt_us"], tr["after"]["hrt_us"]]
    assert r1["transitions"]["cruise"]["before"]["v_toward_home_mps"] < 4.0
    assert r1["transitions"]["cruise"]["after"]["v_toward_home_mps"] >= 4.0
    assert r1["transitions"]["braking"]["before"]["v_toward_home_mps"] >= 4.0
    assert r1["transitions"]["braking"]["after"]["v_toward_home_mps"] < 4.0
    assert r1["transitions"]["braking"]["after"]["r_home_m"] < 25.0
    assert r1["transitions"]["terminal"]["before"]["vz_down_mps"] < 0.3
    assert r1["transitions"]["terminal"]["after"]["vz_down_mps"] >= 0.3
    assert r1["transitions"]["terminal"]["after"]["r_home_m"] <= 16.0
    # Verify terminal descent speed bins
    bins = r1["terminal_descent_bins"]["bins"]
    assert bins["fast_above_alt1"]["sample_count"] > 0
    assert bins["slow_alt3_to_alt1"]["sample_count"] > 0
    assert bins["crawl_at_or_below_alt3"]["sample_count"] > 0
    assert math.isclose(bins["fast_above_alt1"]["vz_down_mps"]["median"], 1.5, abs_tol=0.05)
    assert math.isclose(bins["slow_alt3_to_alt1"]["vz_down_mps"]["median"], 0.7, abs_tol=0.05)


def test_derive_rtl_brackets_detects_optional_climb_phase():
    samples, start, end = _synthetic_rtl_truth(with_climb=True, start_agl_m=40.0)
    res = annotator.derive_rtl_phase_brackets(
        samples,
        start_hrt_us=start,
        end_hrt_us=end,
        home_ne_m=(0.0, 0.0),
        z_pad_m=-0.4,
        parameters=PINNED_PARAMS,
        pad_radius_m=16.0,
    )
    assert res["ok"] is True
    b = res["boundaries_hrt_us"]
    assert list(b.keys()) == ["climb", "cruise", "braking", "terminal"]
    assert start < b["climb"][0] < b["climb"][1] < b["cruise"][0] < b["cruise"][1] < b["braking"][0] < b["braking"][1] < b["terminal"][0] < b["terminal"][1] < end
    assert res["transitions"]["climb"]["before"]["vz_up_mps"] < 0.5
    assert res["transitions"]["climb"]["after"]["vz_up_mps"] >= 0.5


def test_derive_rtl_brackets_rejects_noise_spikes_and_far_cruise_dip():
    samples, start, end = _synthetic_rtl_truth(
        cruise_dip_outside_capture=True,
        noise_spikes=True,
    )
    res = annotator.derive_rtl_phase_brackets(
        samples,
        start_hrt_us=start,
        end_hrt_us=end,
        home_ne_m=(0.0, 0.0),
        z_pad_m=-0.4,
        parameters=PINNED_PARAMS,
        pad_radius_m=16.0,
    )
    assert res["ok"] is True
    assert "climb" not in res["boundaries_hrt_us"]
    # Braking must happen inside CAPTURE_M (25 m), not at the 40-48 m dip
    assert res["transitions"]["braking"]["after"]["r_home_m"] < 25.0
    assert res["transitions"]["terminal"]["after"]["vz_down_mps"] >= 0.3


def test_derive_rtl_brackets_fails_closed_on_edge_cases():
    # Short-leg cruise elision (never reaches 4.0 m/s)
    samples, start, end = _synthetic_rtl_truth(max_cruise_speed=3.5)
    # Also cap acceleration ramp below 4.0
    for s in samples:
        if s["vx"] < -3.5:
            s["vx"] = -3.5
    res = annotator.derive_rtl_phase_brackets(
        samples, start_hrt_us=start, end_hrt_us=end,
        home_ne_m=(0.0, 0.0), z_pad_m=-0.4, parameters=PINNED_PARAMS, pad_radius_m=16.0,
    )
    assert res["ok"] is False and res["reason"] == "cruise_floor_not_reached"
    assert res["boundaries_hrt_us"] is None

    # Already cruising at start_hrt_us
    s_fast, st, en = _synthetic_rtl_truth()
    s_fast[0]["vx"] = -4.5
    res_fast = annotator.derive_rtl_phase_brackets(
        s_fast, start_hrt_us=st, end_hrt_us=en,
        home_ne_m=(0.0, 0.0), z_pad_m=-0.4, parameters=PINNED_PARAMS, pad_radius_m=16.0,
    )
    assert res_fast["ok"] is False and res_fast["reason"] == "capture_to_cruise_transition_not_observed"

    # Missing braking transition
    s_nobrake, st, en = _synthetic_rtl_truth(omit_braking=True)
    res_nb = annotator.derive_rtl_phase_brackets(
        s_nobrake, start_hrt_us=st, end_hrt_us=en,
        home_ne_m=(0.0, 0.0), z_pad_m=-0.4, parameters=PINNED_PARAMS, pad_radius_m=16.0,
    )
    assert res_nb["ok"] is False and res_nb["reason"] == "braking_transition_not_found"

    # Missing terminal descent transition
    s_noterm, st, en = _synthetic_rtl_truth(omit_terminal=True)
    res_nt = annotator.derive_rtl_phase_brackets(
        s_noterm, start_hrt_us=st, end_hrt_us=en,
        home_ne_m=(0.0, 0.0), z_pad_m=-0.4, parameters=PINNED_PARAMS, pad_radius_m=16.0,
    )
    assert res_nt["ok"] is False and res_nt["reason"] == "terminal_descent_transition_not_found"

    # Non-finite truth value
    s_nan, st, en = _synthetic_rtl_truth()
    s_nan[10]["vx"] = float("nan")
    res_nan = annotator.derive_rtl_phase_brackets(
        s_nan, start_hrt_us=st, end_hrt_us=en,
        home_ne_m=(0.0, 0.0), z_pad_m=-0.4, parameters=PINNED_PARAMS, pad_radius_m=16.0,
    )
    assert res_nan["ok"] is False and res_nan["reason"] == "truth_sample_non_finite"


# --- Archive Integration, Audit Schema Compatibility, and Review Sheet Tests ---


def test_threshold_comparisons_preserve_truth_precision():
    row = _make_sample(40, x=50.0, y=0.0, z=-84.0, vx=-3.9999999, vy=0.0, vz=0.2999999)
    sample = annotator._sample_kinematics(row, index=2, start_hrt_us=0, home_ne_m=(0.0, 0.0), z_pad_m=0.0)
    assert sample["v_toward_home_mps"] < 4.0
    assert sample["vz_down_mps"] < 0.3


def test_annotator_schema_compatibility_determinism_and_review_sheet(tmp_path):
    if "MULTIDETECT_RTF_WORLD_ROOT" not in os.environ:
        pytest.skip("MULTIDETECT_RTF_WORLD_ROOT is not set")
    attempt = tmp_path / "attempt-rtl"
    attempt.mkdir()
    ulog, _ = _synthetic_rtl_archive(attempt, include_ulog=True)
    assert ulog is not None

    out1 = tmp_path / "out1"
    out2 = tmp_path / "out2"
    for out in (out1, out2):
        rc = annotator.main([
            str(attempt),
            "--output-windows", str(out / "phase-windows.proposed.json"),
            "--output-review", str(out / "review-sheet.md"),
            "--output-json", str(out / "proposal.json"),
        ])
        assert rc == 0

    # Byte-for-byte determinism across runs
    for fname in ("phase-windows.proposed.json", "review-sheet.md", "proposal.json"):
        assert (out1 / fname).read_bytes() == (out2 / fname).read_bytes()

    # Archived attempt was NOT mutated
    assert not (attempt / "phase-windows.json").exists()

    # Exact audit schema in phase-windows.proposed.json
    win_path = out1 / "phase-windows.proposed.json"
    windows = json.loads(win_path.read_bytes())
    assert set(windows.keys()) == {"mavlink_sha256", "ulog_sha256", "boundaries_hrt_us"}
    assert set(windows["boundaries_hrt_us"].keys()) == {"cruise", "braking", "terminal"}

    # Proposal labels & coverage stay unknown
    proposal = json.loads((out1 / "proposal.json").read_bytes())
    assert proposal["annotator"] == "automatic, review pending"
    assert proposal["status"] == "proposed_unreviewed"
    assert proposal["coverage"] == "unknown"
    assert proposal["reason"] == "phase_windows_review_pending"
    assert proposal["audit"]["coverage"] == "unknown"
    # Synthetic attempt uses an unsigned counter, so counter_review_pending precedes rtl_phase_boundaries_missing.
    assert proposal["audit"]["reason"] == "counter_review_pending"
    assert proposal["ulog_check"]["audit_ulog_ready"] is True
    assert proposal["proposed_unreviewed_energy"]["status"] == "proposed, unreviewed"
    assert proposal["proposed_unreviewed_energy"]["coverage"] == "unknown"
    assert set(proposal["proposed_unreviewed_energy"]["phases"].keys()) == {
        "capture", "cruise", "braking", "terminal"
    }

    # Verify exact schema compatibility with x1_phase_cell_audit.audit_attempt
    replayed = audit.audit_attempt(attempt, phase_windows=win_path, ulog=ulog)
    assert replayed["energy"]["rtl_phases"]["state"] == "observed_path_only"
    assert replayed["coverage"] == "unknown" and replayed["reason"] == "counter_review_pending"

    # Verify review sheet content
    sheet = (out1 / "review-sheet.md").read_text(encoding="utf-8")
    assert "`automatic, review pending`" in sheet
    assert "## Proposed Phase Transition Brackets (Unreviewed)" in sheet
    assert "`after+1`" in sheet and "`after+2`" in sheet
    assert "NED velocity (m/s)" in sheet
    assert "## Proposed, Unreviewed RTL Energy & Time Split (NOT COVERAGE)" in sheet
    assert "## Terminal Descent Speed-Bin Breakdown (1.5 / 0.7 / 0.3 m/s)" in sheet
    assert windows["mavlink_sha256"] in sheet
    assert windows["ulog_sha256"] in sheet

    # Refuse writing inside the archived attempt directory
    with pytest.raises(SystemExit) as exc:
        annotator.main([str(attempt), "--output-windows", str(attempt / "phase-windows.json")])
    assert exc.value.code == 2


def test_annotator_reports_ulog_dropout_blocker_without_relaxing_audit(tmp_path):
    if "MULTIDETECT_RTF_WORLD_ROOT" not in os.environ:
        pytest.skip("MULTIDETECT_RTF_WORLD_ROOT is not set")
    attempt = tmp_path / "attempt-dropout"
    attempt.mkdir()
    ulog, _ = _synthetic_rtl_archive(attempt, ulog_dropout="inside")
    assert ulog is not None

    proposal = annotator.annotate_attempt(attempt)
    assert proposal["annotator"] == "automatic, review pending"
    assert proposal["coverage"] == "unknown"
    assert proposal["ulog_check"]["audit_ulog_ready"] is False
    assert len(proposal["ulog_check"]["dropouts"]) == 1
    assert "phase_cell_ulog_evidence_incomplete" in proposal["ulog_check"]["audit_blocker"]

    win_path = tmp_path / "proposed.json"
    win_path.write_bytes(scope_api.manifest_bytes(proposal["phase_windows"]))
    with pytest.raises(ValueError, match="phase_cell_ulog_evidence_incomplete"):
        audit.audit_attempt(attempt, phase_windows=win_path, ulog=ulog)


def test_outside_dropout_is_listed_in_audit_and_unreviewed_replay(tmp_path, capsys):
    attempt = tmp_path / "attempt"
    attempt.mkdir()
    ulog, _ = _synthetic_rtl_archive(attempt, ulog_dropout="outside")
    proposal = annotator.annotate_attempt(attempt)
    assert proposal["ulog_check"]["audit_ulog_ready"]
    assert proposal["coverage"] == "unknown"
    args = ["--phase-cell", str(attempt), "--ulog", str(ulog)]
    x1_longphase_audit.main(args)
    checked = json.loads(capsys.readouterr().out)["attempts"][0]
    assert checked["coverage"] == "unknown"
    dropout, = checked["ulog_dropouts"]
    assert dropout == {
        "byte_offset": dropout["byte_offset"],
        "bracket_hrt_us": [1_000_000, 2_000_000],
        "duration_ms": 850,
        "outside_evidence_window": True,
    }
    assert checked["ulog_dropouts"] == proposal["ulog_check"]["dropouts"]
    win_path = tmp_path / "proposed.json"
    win_path.write_bytes(scope_api.manifest_bytes(proposal["phase_windows"]))
    x1_longphase_audit.main([*args, "--phase-windows", str(win_path), "--phase-windows-unreviewed"])
    replay = json.loads(capsys.readouterr().out)["attempts"][0]
    assert replay["coverage"] == "unknown"
    assert replay["reason"] == "phase_windows_review_pending"
    assert replay["phase_annotation_review"] == "automatic, review pending"
    assert replay["energy"]["rtl_phases"] == {"state": "observed_path_only"}
    assert replay["ulog_dropouts"] == checked["ulog_dropouts"]


@pytest.mark.parametrize(("timestamps", "dropout_index", "duration_ms"), [
    ([11_000_000, 12_000_000], 1, 0),      # Inside.
    ([9_000_000, 11_000_000], 1, 0),       # Bracket crosses the start.
    ([8_000_000, 9_000_000], 1, 1001),     # Only the duration overlaps.
    ([8_000_000, 9_000_000], 1, 1000),     # Duration touches the start.
    ([20_000_000, 21_000_000], 1, 0),      # Touches the end.
    ([1_000_000, 2_000_000], 0, 0),        # Missing predecessor.
    ([1_000_000, 2_000_000], 2, 0),        # Missing successor.
    ([2_000_000, 1_000_000], 1, 0),        # Neighbors are out of HRT order.
])
def test_unsafe_dropout_brackets_rejected(tmp_path, timestamps, dropout_index, duration_ms):
    ulog = tmp_path / "flight.ulg"
    ulog.write_bytes(_build_synthetic_ulog(timestamps, dropout_at_index=dropout_index, dropout_ms=duration_ms))
    result = {"ulogs": [collect.artifact(ulog, tmp_path)]}
    with pytest.raises(ValueError, match="phase_cell_ulog_evidence_incomplete.*dropout message"):
        audit._phase_annotations(tmp_path, result, "unused", ulog, None, evidence_window=(10_000_000, 20_000_000))


def test_non_dropout_warning_rejected_even_with_safe_dropout(tmp_path):
    ulog = tmp_path / "flight.ulg"
    data = _build_synthetic_ulog([21_000_000, 22_000_000], dropout_at_index=1)
    ulog.write_bytes(data + struct.pack("<Hc", 2, b"O") + b"\0")  # Truncated record.
    result = {"ulogs": [collect.artifact(ulog, tmp_path)]}
    with pytest.raises(ValueError, match="phase_cell_ulog_evidence_incomplete.*truncated message"):
        audit._phase_annotations(tmp_path, result, "unused", ulog, None, evidence_window=(10_000_000, 20_000_000))


def test_annotator_handles_missing_ulog_without_inventing_sha(tmp_path):
    if "MULTIDETECT_RTF_WORLD_ROOT" not in os.environ:
        pytest.skip("MULTIDETECT_RTF_WORLD_ROOT is not set")
    attempt = tmp_path / "attempt-no-ulog"
    attempt.mkdir()
    ulog, _ = _synthetic_rtl_archive(attempt, include_ulog=False)
    assert ulog is None

    proposal = annotator.annotate_attempt(attempt)
    assert proposal["annotator"] == "automatic, review pending"
    assert proposal["coverage"] == "unknown"
    assert proposal["phase_windows"]["ulog_sha256"] is None
    assert proposal["ulog_check"]["audit_ulog_ready"] is False
    assert proposal["ulog_check"]["audit_blocker"] == "single_ulog_unavailable"
    windows_path = tmp_path / "unbound.json"
    review_path = tmp_path / "unbound.review.md"
    with pytest.raises(SystemExit) as exc:
        annotator.main([str(attempt), "--output-windows", str(windows_path), "--output-review", str(review_path)])
    assert exc.value.code == 2
    assert not windows_path.exists()
    assert "single_ulog_unavailable" in review_path.read_text(encoding="utf-8")


def test_annotator_handles_land_control_without_brackets(tmp_path):
    if "MULTIDETECT_RTF_WORLD_ROOT" not in os.environ:
        pytest.skip("MULTIDETECT_RTF_WORLD_ROOT is not set")
    attempt = tmp_path / "attempt-land"
    attempt.mkdir()
    _synthetic_rtl_archive(attempt, include_ulog=True, land_control=True)

    proposal = annotator.annotate_attempt(attempt)
    assert proposal["annotator"] == "automatic, review pending"
    assert proposal["action"] == "land-now"
    assert proposal["status"] == "not_applicable_land_control"
    assert proposal["phase_windows"] is None
    assert proposal["transitions"] == {}
    assert proposal["terminal_descent_bins"] is not None
    sheet = annotator.render_review_sheet(proposal)
    assert "AUTO.LAND" in sheet and "require no RTL phase transition brackets" in sheet

    # CLI refuses to write --output-windows for a LAND control
    with pytest.raises(SystemExit) as exc:
        annotator.main([str(attempt), "--output-windows", str(tmp_path / "land.json")])
    assert exc.value.code == 2
