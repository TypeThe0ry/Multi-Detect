from contextlib import contextmanager
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path

import pytest

from scripts import run_x1_autonomy_demo as demo
from scripts.x1_touchdown_certification import (
    TRUTH_POSE_FIELDS,
    TRUTH_REFERENCE_FIELDS,
    TRUTH_RESET_FIELDS,
    certify_touchdown,
)
from test_x1_visible_provider import _truth_notification, inputs, scene  # noqa: F401


@pytest.fixture
def reference():
    rows = [json.loads(line) for line in
            (Path(__file__).parent / "fixtures" / "x1_touchdown_reference.jsonl").read_text().splitlines()]
    return ([row for row in rows if row["message_type"] == "scenario_visible_truth_sample"],
            [row for row in rows if row["message_type"] == "EXTENDED_SYS_STATE"])


def certify(truth, ess, **kwargs):
    return certify_touchdown(truth, ess, **{"pad_radius_m": 16.0, "home_amsl_m": 318.23, **kwargs})


def test_reference_certification(reference):
    truth, ess = reference
    result = certify(truth, ess)
    assert result["state"] == "certified"
    assert result["touchdown_hrt_us"] == 156_124_000
    assert result["truth_pose"]["x"] == 0.01993
    assert result["dist_m"] == pytest.approx(0.070, abs=0.001)
    assert result["e_frame_m"] == pytest.approx(0.00036)
    assert result["e_slip_m"] == pytest.approx(0.00844, abs=0.00001)
    assert result["e_total_m"] == pytest.approx(0.010, abs=0.0005)
    assert result["margin_m"] == pytest.approx(15.92, abs=0.01)
    assert result["sample_counts"]["qualifying_run"] >= 3
    assert result["sample_gaps"]["touchdown_alignment_max_us"] == 30_898
    assert result["sample_gaps"]["touchdown_segment_hrt_max_us"] <= 24_000
    # The fixture omits the cruise portion. That gap is outside the segment.
    assert result["sample_gaps"]["truth_hrt_max_us"] > 1_000_000
    for key in ("conversion_constants", "input"):
        assert len(result[f"{key}_sha256"]) == 64
        assert result[f"{key}_sha256"] == certify(truth, ess)[f"{key}_sha256"]
    edge = result["dist_m"] + result["e_total_m"]
    assert certify(truth, ess, pad_radius_m=edge)["state"] == "certified"
    assert certify(truth, ess, pad_radius_m=edge - 0.00001)["state"] == "failed"


def test_descent_cannot_qualify_even_if_landed_state_is_ground(reference):
    truth, ess = reference
    descent = [row for row in truth if 150_000_000 <= row["hrt_us"] <= 154_000_000]
    assert len(descent) > 3 and all(0.65 < row["vz"] < 0.75 for row in descent)
    # Make descent samples artificially near the ground and aligned with ESS.
    for row in descent:
        row["z"] = -0.5
    result = certify(descent, [{**row, "landed_state": 1} for row in ess])
    assert result["reason"] == "fewer_than_three_qualifying_samples"
    assert result["touchdown_sample"] is None


def off_pad(truth):
    for row in truth:
        if row["hrt_us"] >= 156_124_000:
            row.update(x=16.0, y=4.0)


def test_off_pad_contact_is_retained(reference):
    truth, ess = reference
    expected = certify(truth, ess)
    off_pad(truth)
    result = certify(truth, ess)
    assert result["state"] == "failed" and result["margin_m"] < 0
    assert result["touchdown_sample"]["x"] == 16.0
    assert result["input_sha256"] != expected["input_sha256"]


@pytest.mark.parametrize("reason", [
    "no_truth_rows", "mc_truth_insufficient_samples", "reset_counters_changed", "reference_constants_changed",
    "clock_not_shared", "touchdown_segment_gap", "fewer_than_three_qualifying_samples",
    "missing_or_invalid_pad_datum", "spawn_frame_unmeasured",
])
def test_unknown_reasons(reference, reason):
    truth, ess = reference
    overrides = {}
    if reason == "no_truth_rows":
        truth = []
    elif reason == "mc_truth_insufficient_samples":
        overrides["poller_gap"] = reason
    elif reason == "reset_counters_changed":
        truth[-1]["vz_reset_counter"] += 1
    elif reason == "reference_constants_changed":
        truth[-1]["ref_alt"] += 0.01
    elif reason == "clock_not_shared":
        for row in ess:
            row["receive_monotonic_ns"] += 10**12
    elif reason == "touchdown_segment_gap":
        # Leave the terminal qualifying run intact across this approach dropout.
        truth = [row for row in truth if not 153_900_000 < row["hrt_us"] < 155_100_000]
    elif reason == "fewer_than_three_qualifying_samples":
        truth = [row for row in truth if row["hrt_us"] < 156_160_000]
    elif reason == "missing_or_invalid_pad_datum":
        overrides["home_amsl_m"] = None
    elif reason == "spawn_frame_unmeasured":
        truth[0]["x"] = 0.2
    result = certify(truth, ess, **overrides)
    assert (result["state"], result["reason"], result["touchdown_sample"]) == ("unknown", reason, None)


def test_nearest_ess_and_truth_cadence(reference):
    truth, ess = reference
    # There are now at most two qualifying samples per 100 ms cadence run.
    truth = [row for row in truth if row["hrt_us"] <= 156_144_000 or row["hrt_us"] == 156_236_000]
    truth[-1]["hrt_us"] += 20_000
    assert certify(truth, ess)["reason"] == "fewer_than_three_qualifying_samples"
    ess[-1]["receive_monotonic_ns"] = 0
    assert certify(truth, ess)["reason"] == "clock_not_shared"


@pytest.fixture
def native_audit(tmp_path, monkeypatch):
    package = tmp_path / "package.json"
    bounds = tmp_path / "bounds.json"
    pad = {"radius_m": 16.0}
    package.write_text(json.dumps({"home": [0.0, 0.0], "x1_live_evidence": {"landing_pad": pad}}))
    bounds.write_text(json.dumps({"mc_battery": {"home_ne_amsl_m": [0.0, 0.0, 318.23]},
                                  "landing_pad": {"value": pad}}))
    evidence = {"package_path": str(package), "assumed_bounds_path": str(bounds),
                "assumed_bounds_sha256": sha256(bounds.read_bytes()).hexdigest()}
    monkeypatch.delenv("X1_TRUTH_RAW_LOG", raising=False)
    monkeypatch.delenv("X1_ESC_RAW_LOG", raising=False)
    return {"contingency_scenario": {"mission_first_profile": demo.MC_BATTERY_PROFILE_ID, "live_evidence": evidence}}


@pytest.mark.parametrize("action,status,method,case,state,inside,returned", [
    ("return", "confirmed", "native_return", "reference", "certified", True, True),
    ("return", "unconfirmed", "native_return", "reference", "certified", True, False),
    ("land", "confirmed", "native_land", "reference", "certified", True, False),
    ("return", "confirmed", "collector", "reference", "certified", True, False),
    ("return", "confirmed", "native_return", "off_pad", "failed", False, False),
    ("return", "confirmed", "native_return", "no_truth", "unknown", None, False),
    ("return", "confirmed", "native_return", "exited", "unknown", None, False),
    ("return", "confirmed", "native_return", "window", "certified", True, True),
    ("return", "confirmed", "native_return", "tampered_bounds", "unknown", None, False),
    ("return", "confirmed", "native_return", "pre_handoff_only", "unknown", None, False),
])
def test_native_outcome(reference, native_audit, action, status, method, case, state, inside, returned):
    truth, ess = reference
    superseded_ns = truth[3]["received_us"] * 1000
    if case == "off_pad":
        off_pad(truth)
    elif case == "no_truth":
        truth = []
    elif case == "tampered_bounds":
        evidence = native_audit["contingency_scenario"]["live_evidence"]
        Path(evidence["assumed_bounds_path"]).write_text("{}")
    elif case == "pre_handoff_only":
        superseded_ns = (truth[-1]["received_us"] + 100_000) * 1000
    mavlink = [{"message_type": "collector_route_superseded", "receive_monotonic_ns": superseded_ns},
               {"message_type": "scenario_native_handoff", "action": action, "status": status}, *truth, *ess]
    if case in {"exited", "window"}:
        mavlink.append({"message_type": "scenario_visible_truth_poll", "gap": "mc_truth_insufficient_samples",
                        "event": "exited" if case == "exited" else "stream_window"})
    landing = [{"message_type": "collector_landing_complete", "method": method}]
    result = demo._native_outcome(mavlink, landing, [(0, 0, 0), (1, 0, 0)], (), native_audit)
    assert result["touchdown_certification"]["state"] == state
    assert result["inside_home_pad"] is inside and result["return_home"] is returned
    assert result["home_contact"] == result["touchdown_certification"]["touchdown_sample"]
    if case == "exited":
        assert result["touchdown_certification"]["reason"] == "mc_truth_insufficient_samples"


def test_other_native_profile_keeps_existing_offset_rule(native_audit):
    native_audit["contingency_scenario"]["mission_first_profile"] = "not-mc-battery"
    mavlink = [{"message_type": "collector_route_superseded"},
               {"message_type": "scenario_native_handoff", "action": "return", "status": "unconfirmed"}]
    result = demo._native_outcome(mavlink, [], [(0, 0, 0), (1, 0, 0)], (), native_audit)
    assert result["return_home"] is True
    assert {"touchdown_certification", "home_contact", "inside_home_pad"}.isdisjoint(result)
    assert demo._native_outcome([], [], [], (), native_audit) is None


def test_optional_raw_log_provenance(tmp_path, monkeypatch):
    raw = tmp_path / "truth.jsonl"
    raw.write_bytes(b"truth fixture\n")
    monkeypatch.setenv("X1_TRUTH_RAW_LOG", str(raw))
    monkeypatch.setenv("X1_ESC_RAW_LOG", str(tmp_path / "unavailable.jsonl"))
    logs = demo._touchdown_raw_logs()
    assert logs["truth"] == {"path": str(raw), "sha256": sha256(raw.read_bytes()).hexdigest()}
    assert logs["esc"]["sha256"] is None


@pytest.mark.parametrize("recorder_fails,sample_count", [(False, 3), (True, 3), (False, 2)])
def test_truth_poller_records_compact_distinct_samples(scene, monkeypatch, recorder_fails, sample_count):
    _, _, provider, _, _ = scene
    seen, records = [], []

    def record(row):
        if row["message_type"] == "scenario_visible_truth_sample":
            seen.append(row)
            if recorder_fails:
                raise OSError("fixture recorder unavailable")
        records.append(row)

    clock_us = 10_000_000

    def lines():
        nonlocal clock_us
        yield b"X1-READY 100:10\n"
        for number, i in enumerate([0, 0, *range(1, sample_count)], 1):
            clock_us += 20_000
            yield from _truth_notification(95_536_000 + i * 20_000, 120.8 + i * 0.14, number)
        yield b"X1-DONE 0\n"
        provider.stop.set()

    @contextmanager
    def stream(_):
        yield BytesIO(), lines()

    monkeypatch.setattr("multidetect.sim_teacher.x1_visible_provider.time.monotonic_ns", lambda: clock_us * 1000)
    monkeypatch.delenv("X1_TRUTH_RAW_LOG", raising=False)
    monkeypatch.setattr(provider, "_truth_record", record)
    monkeypatch.setattr(provider, "_truth_stream", stream)
    provider._poll_truth("fake-docker", "fake-container")
    assert provider._truth_exception is None and len(provider._truth_samples) == sample_count
    assert [row["hrt_us"] for row in seen] == [95_536_000 + i * 20_000 for i in range(sample_count)]
    assert seen[1]["received_us"] == 10_060_000
    for row in seen:
        assert row["basis"] == "ASSUMED_SIM"
        assert set(row) == {"message_type", "basis", "hrt_us", "received_us",
                            *TRUTH_POSE_FIELDS, *TRUTH_REFERENCE_FIELDS, *TRUTH_RESET_FIELDS}
    assert bool(provider._truth_trace_error) is recorder_fails
    assert records[-1]["event"] == "exited"
    assert records[-1]["gap"] == (None if sample_count == 3 else "mc_truth_insufficient_samples")
