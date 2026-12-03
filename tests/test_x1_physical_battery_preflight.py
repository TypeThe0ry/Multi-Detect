import importlib.util
from fractions import Fraction
import json
from pathlib import Path
import shlex
import subprocess

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/x1_physical_battery_preflight.py"
SPEC = importlib.util.spec_from_file_location("x1_physical_battery_preflight", SCRIPT)
preflight = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(preflight)
CASE, PROFILE = preflight.load_case()


@pytest.mark.parametrize("pct,charge,ceiling", [(57, 2838, "2.8512"), (58, 2772, "3.8016"), (60, 2640, "5.7024")])
@pytest.mark.parametrize("route,wire_need,continue_lo", [("inside", "50.6", "57.9"), ("short", "52.2", "57.3")])
def test_physical_charge_cannot_pass_legacy_execution(pct, charge, ceiling, route, wire_need, continue_lo):
    proof = preflight.replay_budget(PROFILE, route, 6600, charge)
    assert proof["soc_pct"] == pct
    assert proof["soc_execution_ceiling_wh"] == Fraction(ceiling)
    assert proof["native_required_wh"] == Fraction(4806265, 90000)
    assert proof["execution_wh"] == 0
    assert proof["wire_required_wh"] == Fraction(wire_need)
    assert proof["continue_lo_wh"] == Fraction(continue_lo)
    assert proof["original_unreachable"] is None
    assert preflight.replay_budget(PROFILE, route, 6600, charge, b_hi_wh=continue_lo)["original_unreachable"] is False
    assert preflight.replay_budget(PROFILE, route, 6600, charge, b_hi_wh="54.3")["original_unreachable"] is True


def test_small_pack_and_wire_soc_quantization():
    charge, capacity = 2198, 5250
    assert preflight.soc_pct(capacity, charge) == Fraction(6104, 105)
    proof = preflight.replay_budget(PROFILE, "inside", capacity, charge)
    assert proof["mavlink_pct"] == 58
    assert proof["remaining_nominal_wh"] == Fraction("43.9488")
    assert proof["soc_execution_ceiling_wh"] == Fraction("3.024")
    assert proof["remaining_nominal_wh"] < proof["native_required_wh"]
    assert preflight.soc_pct(capacity, capacity + 1) == 0
    with pytest.raises(ValueError):
        preflight.soc_pct(capacity, -1)


@pytest.mark.parametrize("changed", [
    {}, {"radius_m": 8.001}, {"height_m": 72.001}, {"speed_mps": 2.001}, {"soc": 56.999},
    {"soc": 60.001}, {"age_hrt_ms": 501}, {"age_host_ms": 501}, {"age_hrt_ms": -1},
    {"mode": "FW"}, {"armed": False}, {"airborne": False},
])
def test_trigger_is_bounded_and_cpu_only(changed):
    sample = dict(mode="MC", armed=True, airborne=True, radius_m=8, height_m=70,
                  speed_mps=2, soc=60, age_hrt_ms=500, age_host_ms=500)
    result = preflight.trigger_reached(CASE["trigger"], **(sample | changed))
    assert result is (not changed)
    assert CASE["dispatch"] is False


def test_airframe_matches_profile():
    subprocess.run(["sh", "-n", preflight.AIRFRAME], check=True)
    params = {}
    for line in preflight.AIRFRAME.read_text().splitlines():
        fields = shlex.split(line, comments=True)
        if fields[:2] == ["param", "set-default"]:
            params[fields[2]] = fields[3]
    assert {key: Fraction(params[key]) for key in PROFILE["px4"]["params"]} == {
        key: Fraction(value) for key, value in PROFILE["px4"]["params"].items()
    }
    assert all(not key.endswith("MIN_PCT") for key in params)


def test_trace_join_preserves_raw_bat2_counter_and_rejects_other_pack(tmp_path):
    def row(kind, stamp, **fields):
        return {"message_type": kind, "receive_monotonic_ns": stamp, "_source_system": 1,
                "_source_component": 1, **fields}

    rows = [row("ATTITUDE", 100_000_000, time_boot_ms=17000), row("HEARTBEAT", 101_000_000, base_mode=128),
            row("BATTERY_STATUS", 102_000_000, id=0, current_consumed=0),
            row("BATTERY_STATUS", 104_000_000, id=1, current_consumed=495, battery_remaining=45,
                voltages=[11160], current_battery=7575)]
    trace = tmp_path / "mavlink.jsonl"
    trace.write_text("\n".join(map(json.dumps, rows)))
    replay = preflight.read_shadow_trace(trace)
    assert replay["arm_boot_ms_approx"] == 17000
    assert replay["samples"] == [{"line": 4, "boot_ms": 17000, "join_gap_ms": 4, "mah": 495,
                                   "soc_pct": 45, "mv": 11160, "centiamps": 7575}]
    trace.write_text("\n".join(map(json.dumps, rows[:-1])))
    with pytest.raises(ValueError, match="missing attitude, BAT2 or arm marker"):
        preflight.read_shadow_trace(trace)



def test_cli_serializes_fractional_targets():
    result = subprocess.run(["python3", str(SCRIPT)], capture_output=True, text=True, check=True)
    replay = json.loads(result.stdout)
    assert replay["dispatch"] is False
    assert replay["routes"]["inside"]["58.5"]["soc_pct"] == 58.5
    assert replay["routes"]["inside"]["58.5"]["mavlink_pct"] == 59
