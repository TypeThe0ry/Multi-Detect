#!/usr/bin/env python3
"""CPU-only arithmetic and historical BAT2 trace extraction for the new BAT1 case."""

import argparse
from bisect import bisect_left
from fractions import Fraction
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CASE_DIR = ROOT / "configs/simulation/x1-physical-battery"
AIRFRAME = ROOT / "simulation/px4/airframes-main-elec-bat1/4051_gz_delta_tailsitter_gimbal"


def load_case():
    case = json.loads((CASE_DIR / "case.json").read_text())
    profile = json.loads((CASE_DIR / case["profile"]).read_text())
    faults = json.loads((CASE_DIR / case["faults"]).read_text())
    if case["dispatch"] is not False or faults != {"schema": "x1.contingency.faults.v1", "faults": []}:
        raise ValueError("physical BAT1 replay requires an empty fault schedule and CPU-only dispatch")
    return case, profile


def soc_pct(capacity_mah, used_mah):
    if capacity_mah <= 0 or used_mah < 0:
        raise ValueError("invalid charge")
    return max(Fraction(0), 100 * (1 - Fraction(used_mah) / capacity_mah))


def trigger_reached(trigger, *, mode, armed, airborne, radius_m, height_m, speed_mps,
                    age_hrt_ms, age_host_ms, soc):
    height_lo, height_hi = trigger["height_above_home_m"]
    soc_lo, soc_hi = trigger["soc_pct"]
    return (mode == trigger["mode"] and armed is trigger["armed"] and airborne is trigger["airborne"]
            and 0 <= radius_m <= trigger["max_radius_m"] and height_lo <= height_m <= height_hi
            and 0 <= speed_mps <= trigger["max_speed_mps"] and soc_lo <= soc <= soc_hi
            and 0 <= age_hrt_ms <= trigger["max_sample_age_ms"]
            and 0 <= age_host_ms <= trigger["max_sample_age_ms"])


def replay_budget(profile, route_name, capacity_mah, used_mah, *, b_hi_wh=None):
    """Planning model. An omitted wire upper bound has unknown reachability."""
    battery, rtl = profile["battery"], profile["rtl"]
    route = profile["routes"][route_name]
    pct = soc_pct(capacity_mah, used_mah)
    # MAVLink roundf on nonnegative SOC rounds ties up. Use the raw fractional SOC for the trigger.
    wire_pct = int(pct + Fraction(1, 2))
    capacity_wh = Fraction(battery["legacy_capacity_basis_v"]) * capacity_mah / 1000
    cap = min(capacity_wh, Fraction(battery["mission_energy_budget_wh"]))
    from_soc = capacity_wh * max(0, wire_pct - battery["legacy_error_pct"]) / 100
    used_wh = (Fraction(used_mah) + 1) * Fraction(battery["projected_used_upper_v"]) / 1000
    execution_wh = max(0, min(cap - used_wh - Fraction(battery["counter_error_wh"]), from_soc))
    native_rtl = Fraction(sum(seconds * watts for seconds, watts in rtl["motion_legs_seconds_watts"]), 3600)
    native_required = native_rtl + Fraction(rtl["motion_reserve_wh"]) + Fraction(rtl["minimum_margin_wh"])
    continue_lo = Fraction(route["continue_lo_wh"])
    return {
        "soc_pct": pct, "mavlink_pct": wire_pct, "capacity_wh": capacity_wh,
        "remaining_nominal_wh": capacity_wh * pct / 100,
        "soc_execution_ceiling_wh": from_soc, "execution_wh": execution_wh,
        "native_rtl_wh": native_rtl, "native_required_wh": native_required,
        "native_margin_upper_wh": from_soc - native_required + Fraction(rtl["minimum_margin_wh"]),
        "wire_required_wh": Fraction(route["wire_rtl_hi_wh"]) + Fraction(rtl["wire_reserve_wh"])
        + Fraction(rtl["minimum_margin_wh"]),
        "continue_lo_wh": continue_lo,
        "original_unreachable": None if b_hi_wh is None else Fraction(b_hi_wh) < continue_lo,
    }


def read_shadow_trace(path):
    """Join historical BAT2 to nearest same-peer ATTITUDE by host receive time for pacing only."""
    attitudes, battery = [], []
    first_arm_host_ns = None
    with Path(path).open() as stream:
        for line_no, line in enumerate(stream, 1):
            row = json.loads(line)
            if (row.get("_source_system"), row.get("_source_component")) != (1, 1):
                continue
            kind, host_ns = row["message_type"], row["receive_monotonic_ns"]
            if kind == "ATTITUDE":
                attitudes.append((host_ns, row["time_boot_ms"]))
            elif kind == "BATTERY_STATUS" and row["id"] == 1 and row["current_consumed"] >= 0:
                battery.append((host_ns, line_no, row))
            elif kind == "HEARTBEAT" and first_arm_host_ns is None and row["base_mode"] & 128:
                first_arm_host_ns = host_ns
    if not attitudes or not battery or first_arm_host_ns is None:
        raise ValueError("missing attitude, BAT2 or arm marker")
    attitudes.sort()
    attitude_host = [ns for ns, _ in attitudes]

    def nearest(host_ns):
        idx = bisect_left(attitude_host, host_ns)
        lo, hi = max(0, idx - 1), min(len(attitudes), idx + 1)
        ns, boot_ms = min(attitudes[lo:hi], key=lambda pair: abs(pair[0] - host_ns))
        return boot_ms, abs(ns - host_ns) // 1_000_000

    samples = []
    for host_ns, line_no, row in battery:
        boot_ms, join_ms = nearest(host_ns)
        samples.append({"line": line_no, "boot_ms": boot_ms, "join_gap_ms": join_ms,
                        "mah": row["current_consumed"], "soc_pct": row["battery_remaining"],
                        "mv": row["voltages"][0], "centiamps": row["current_battery"]})
    return {"arm_boot_ms_approx": nearest(first_arm_host_ns)[0], "samples": samples}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trace", type=Path, help="archived MAVLink JSONL to summarize")
    args = parser.parse_args()
    case, profile = load_case()
    capacity = profile["battery"]["capacity_mah"]
    low, high = case["trigger"]["soc_pct"]
    report = {"id": case["id"], "dispatch": case["dispatch"], "routes": {}}
    for route in profile["routes"]:
        report["routes"][route] = {
            str(float(pct)): replay_budget(profile, route, capacity, capacity * (100 - pct) / 100)
            for pct in (Fraction(low), Fraction(low + high, 2), Fraction(high))
        }
    if args.trace:
        report["historical_shadow_trace"] = read_shadow_trace(args.trace)
    print(json.dumps(report, indent=2, default=float, allow_nan=False))


if __name__ == "__main__":
    main()
