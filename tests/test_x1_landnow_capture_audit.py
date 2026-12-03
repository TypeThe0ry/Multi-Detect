"""CPU-only fixtures for the low-pad post-collection audit."""

import json

import pytest

from scripts import x1_landnow_capture_audit as audit
from scripts import x1_landnow_confirmation as case


def _cpu_rows():
    step = 4_000_000
    wh = 3.9
    rows = []
    power = []
    for index in range(4000):
        before = 1_000_000_000 + index * step
        second, nsec = divmod(before, 1_000_000_000)
        watts = 1200 if index % 2 else 1175
        power.append(f"header {{ stamp {{ sec: {second} nsec: {nsec} }} }}\ndata: {watts}\n")
        if index:
            wh = max(0, wh - 0.004 * watts / 3600)
        rows.append(dict(sim_ns=before + step, armed_sim_ns=1_004_000_000, state=1 if wh else 2,
                         energy_wh=wh, all_commands_cut=not wh, pack_sample=[before, watts],
                         joint_rad_s=[70, -70, 70, -70], base_pose_enu=[0, 0, 1.67, 1, 0, 0, 0],
                         base_velocity_enu=[0, 0, 0]))
        if not wh:
            break
    return rows, power


def _write_capture(path, rows, power):
    docs = case.verify()
    data = {
        "cutoff": "\n".join(f"data: {json.dumps(json.dumps(row))}" for row in rows),
        "pack_power": "".join(power),
        "contact": "CPU fixture only\n",
        "sim_clock": "CPU fixture only\n",
    }
    for role, raw in data.items():
        (path / f"{role}.pbtxt").write_bytes(raw.encode())
    manifest = {
        "case": case.CASE, "basis": "ASSUMED_SIM", "scope": "SITL-only", "retries": 0,
        "scope_sha256": case.digest(case.encode(docs["scope"])), "status": "raw_gazebo_only",
        "topics": dict(docs["companion"]["raw_gz_topics"], contact="/fixture/contact"),
        "capture_sha256": {role: case.digest(raw.encode()) for role, raw in data.items()},
        "capture_bytes": {role: len(raw.encode()) for role, raw in data.items()},
    }
    (path / "capture.json").write_bytes(case.encode(manifest))


def test_matches_complete_4ms_replay_without_signing(tmp_path):
    rows, power = _cpu_rows()
    power[0] = power[0].replace(" nsec: 0", "")  # proto3 default value omitted
    _write_capture(tmp_path, rows, power)
    result = audit.audit_capture(tmp_path)
    assert result["admission"] == "HOLD"
    assert result["pack_power_and_cutoff_replay"] == {
        "step_ns": 4_000_000, "arm_sim_ns": rows[0]["sim_ns"], "depleted_sim_ns": rows[-1]["sim_ns"],
        "qualified_power_samples": len(rows), "debited_steps": len(rows) - 1,
    }


@pytest.mark.parametrize(("change", "error"), [
    ("missed_power", "missing or out-of-envelope"),
    ("stale_consumed", "source/consumed"),
    ("wrong_power", "source/consumed"),
    ("duplicate_power", "duplicate or out-of-order"),
    ("out_of_range_power", "missing or out-of-envelope"),
    ("invalid_state", "state or debit"),
    ("wrong_debit", "state or debit"),
    ("gap", "step gap or arm identity drift"),
    ("changed_arm", "step gap or arm identity drift"),
    ("late_start", "qualifying arm edge"),
    ("short_window", "ended before budget depletion"),
    ("truncated_power", "stream"),
    ("tampered_contact", "raw contact size or digest mismatch"),
    ("tampered_manifest", "capture status, case or scope mismatch"),
])
def test_fail_closed(tmp_path, change, error):
    rows, power = _cpu_rows()
    if change == "missed_power":
        del power[1]
    elif change == "stale_consumed":
        rows[1]["pack_sample"] = rows[0]["pack_sample"]
    elif change == "wrong_power":
        power[1] = power[1].replace("1200", "1210")
    elif change == "duplicate_power":
        power.insert(2, power[1])
    elif change == "out_of_range_power":
        power[1] = power[1].replace("1200", "1301")
    elif change == "invalid_state":
        rows[1].update(state=3, all_commands_cut=True)
    elif change == "wrong_debit":
        rows[1]["energy_wh"] -= 0.0001
    elif change == "gap":
        del rows[1]
    elif change == "changed_arm":
        rows[1]["armed_sim_ns"] += 4_000_000
    elif change == "late_start":
        del rows[0]
    elif change == "short_window":
        rows.pop()
    elif change == "truncated_power":
        power.append("header { stamp {")
    _write_capture(tmp_path, rows, power)
    if change == "tampered_contact":
        (tmp_path / "contact.pbtxt").write_text("changed")
    elif change == "tampered_manifest":
        path = tmp_path / "capture.json"
        path.write_text(path.read_text().replace("raw_gazebo_only", "incomplete"))
    with pytest.raises(ValueError, match=error):
        audit.audit_capture(tmp_path)
