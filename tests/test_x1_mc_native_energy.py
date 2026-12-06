import json
from hashlib import sha256
from pathlib import Path

import pytest

from scripts import generate_x1_assumed_sim_bounds as assumptions
from scripts.x1_mc_native_energy import audit_native_energy


def test_long57_counter_companion_is_bound_to_its_independent_review():
    path = Path("configs/simulation/x1-sitl-electrical-counter-return-long-57.json")
    bounds = assumptions.load_electrical_counter_bounds(path)
    assert bounds.sha256 == sha256(path.read_bytes()).hexdigest()
    approval = path.with_suffix(".validation.json")
    assert approval.is_file()
    assert bounds.review_sha256 is not None  # exact-byte approval record from the independent reviewer
    assert json.loads(approval.read_text())["bounds_sha256"] == bounds.sha256
    with pytest.raises(ValueError, match="differ from the generated"):
        assumptions.load_electrical_counter_bounds(
            path, profile_id=assumptions.MC_SHORT_RETURN_PROFILE
        )


@pytest.mark.parametrize(
    "change, expected",
    [
        (None, None),
        ("rtl_phases", None),
        ("rtl_climb_phases", None),
        ("rtl_overlapping_brackets", None),
        ("no_voltage", "same_frame_voltage_unbound"),
        ("no_contact", "touchdown_not_certified"),
        ("wrong_truth_boot", "truth_process_epoch_unbound"),
        ("wrong_counter_boot", "counter_frame_process_epoch_mismatch"),
        ("other_esc_boot", "esc_process_epoch_mismatch"),
        ("broken_chain", "esc_vehicle_anchor_chain_broken"),
        ("missing_tail", "esc_intervals_do_not_cover_native_action"),
        ("different_digest", "esc_log_digest_mismatch"),
        ("no_prearm", "esc_intervals_do_not_cover_native_action"),
        ("wrong_trace", "esc_replay_does_not_match_counter_frame"),
    ],
)
def test_native_energy_audit_bills_observed_intervals_or_keeps_unknown(tmp_path, change, expected):
    boot = "b" * 64
    approach = {"received_us": 106_000, "hrt_us": 46_000, "process_boot_sha256": boot}
    contact = {"received_us": 150_000, "hrt_us": 90_000, "process_boot_sha256": boot}
    calibration = {"state": "certified", "touchdown_sample": contact, "input_sha256": "c" * 64}
    meta = {
        "bounds_sha256": "a" * 64,
        "review_sha256": None,
        "raw_voltage_v": 15.4,
        "raw_voltage_source_us": 44_000,
        "counter": {
            "process_boot_sha256": boot,
            "arm_us": 20_000,
            "source_us": 30_000,
            "sample_sha256": sha256(b"30000:(550, 550, 550, 550)\n").hexdigest(),
        },
    }
    status = [[10_000, 1, 0], [25_000, 2, 20_000], [50_000, 2, 20_000], [100_000, 2, 20_000]]
    samples = [
        [],
        [],
        [[i, [550] * 4] for i in (30_000, 50_000)],
        [[i, [550] * 4] for i in (70_000, 90_000)],
    ]
    bursts = [
        dict(
            process_boot_sha256=boot,
            end_us=vehicle[0] + 60_000,
            vehicle_before=status[i - 1] if i else None,
            vehicle_after=vehicle,
            samples=batch,
        )
        for i, (vehicle, batch) in enumerate(zip(status, samples, strict=True))
    ]
    if change == "no_voltage":
        meta.pop("raw_voltage_v")
    elif change == "no_contact":
        calibration["state"] = "unknown"
    elif change == "wrong_truth_boot":
        contact["process_boot_sha256"] = "0" * 64
    elif change == "wrong_counter_boot":
        meta["counter"]["process_boot_sha256"] = "0" * 64
    elif change == "other_esc_boot":
        bursts[-1]["process_boot_sha256"] = "0" * 64
    elif change == "broken_chain":
        bursts[-1]["vehicle_before"] = bursts[0]["vehicle_after"]
    elif change == "missing_tail":
        bursts[-1]["samples"].pop()
    elif change == "no_prearm":
        bursts = bursts[1:]
        bursts[0]["vehicle_before"] = None
    elif change == "wrong_trace":
        meta["counter"]["sample_sha256"] = "0" * 64
    path = tmp_path / "esc.jsonl"
    path.write_text("".join(json.dumps(burst) + "\n" for burst in bursts))
    log = {
        "path": str(path),
        "sha256": "0" * 64
        if change == "different_digest"
        else sha256(path.read_bytes()).hexdigest(),
    }
    boundaries = None
    if change and change.startswith("rtl_"):
        boundaries = {"cruise": [49_000, 51_000], "braking": [61_000, 62_000],
                      "terminal": [69_000, 71_000]}
        if change == "rtl_climb_phases":
            boundaries["climb"] = [47_000, 48_000]
        elif change == "rtl_overlapping_brackets":
            boundaries["braking"] = [50_000, 52_000]
    out = audit_native_energy(
        calibration,
        [approach, contact],
        action="return" if boundaries else "land-now",
        sent_ns=107_000_000,
        esc_log=log,
        counter_meta=meta,
        rtl_boundaries=boundaries,
    )
    if expected:
        assert out["state"] == "unknown" and out["reason"] == expected
        assert not {"energy_upper_hj", "peak_pack_power_upper_w", "duration_upper_us"} & out.keys()
    else:
        assert out["state"] == "covered" and out["review_sha256"] is None
        assert out["truth_interval_hrt_us"] == [46_000, 90_000]
        assert out["billed_interval_hrt_us"] == [30_000, 90_000]
        assert out["duration_upper_us"] == 60_000 and out["interval_count"] == 3
        assert out["peak_pack_power_upper_w"] > 0 and out["energy_upper_hj"] > 0

        if boundaries is None:
            assert "rtl_phases" not in out
        elif change == "rtl_overlapping_brackets":
            assert out["rtl_phases"] == {"state": "unknown", "reason": "rtl_phase_boundary_clock_invalid"}
        else:
            phases = out["rtl_phases"]
            assert phases["state"] == "observed_path_only"
            metrics = phases["measurements"]
            assert ("climb" in metrics) == (change == "rtl_climb_phases")
            assert metrics["cruise"]["window_hrt_us"] == [49_000, 62_000]
            assert metrics["cruise"]["billed_interval_hrt_us"] == [30_000, 70_000]
            assert metrics["braking"]["billed_interval_hrt_us"] == [50_000, 90_000]
            assert metrics["terminal"]["billed_interval_hrt_us"] == [50_000, 90_000]
            assert sum(m["energy_upper_hj"] for m in metrics.values()) >= out["energy_upper_hj"]
