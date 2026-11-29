#!/usr/bin/env python3
"""Reproduce the 74 Wh -> 97.68 Wh proof-layer corridor impact.

The calculation calls the real ``multidetect.autonomy.x1_corridor_energy``
model with an in-memory ``battery_wh`` override.  No repository configuration
is read for the override and no file is modified; the point is to show what the
TT battery fact would change if it were adopted later.
"""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import replace

from multidetect.autonomy.x1_corridor_energy import default_constants, max_one_way_m

OLD_BATTERY_WH = 74.0
NEW_BATTERY_WH = 97.68
HEIGHTS_M = (50, 85, 110)
FW_LEG_POWERS_W = (344.0, 500.0)


def build_rows() -> list[dict[str, float]]:
    base = default_constants()
    rows: list[dict[str, float]] = []
    for power in FW_LEG_POWERS_W:
        for height in HEIGHTS_M:
            old = max_one_way_m(
                "proof", agl_m=float(height), fw_peak_power_w=power,
                constants=replace(base, battery_wh=OLD_BATTERY_WH))
            new = max_one_way_m(
                "proof", agl_m=float(height), fw_peak_power_w=power,
                constants=replace(base, battery_wh=NEW_BATTERY_WH))
            rows.append({
                "fw_leg_power_w": power,
                "height_m": float(height),
                "old_74wh_m": old,
                "new_9768wh_m": new,
                "delta_m": new - old,
                "ratio": new / old if old > 0 else math.inf,
            })
    return rows


def render(rows: list[dict[str, float]]) -> str:
    lines = [
        "# X1 proof-layer one-way limit: 74 Wh vs 97.68 Wh",
        "",
        "Pure analysis of the existing `x1_corridor_energy.max_one_way_m` proof layer.",
        "No configuration is changed; this is what the TT 4S 6600 mAh fact would do.",
        "",
        "| FW leg power W | H m | 74 Wh m | 97.68 Wh m | delta m | ratio |",
        "| ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in rows:
        lines.append(
            f"| {row['fw_leg_power_w']:.0f} | {row['height_m']:.0f} | "
            f"{row['old_74wh_m']:.0f} | {row['new_9768wh_m']:.0f} | "
            f"{row['delta_m']:+.0f} | {row['ratio']:.2f}x |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json-out", help="optional JSON output path")
    args = parser.parse_args(argv)
    rows = build_rows()
    print(render(rows), end="")
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as handle:
            json.dump({
                "basis": "ASSUMED_SIM",
                "old_battery_wh": OLD_BATTERY_WH,
                "new_battery_wh": NEW_BATTERY_WH,
                "heights_m": list(HEIGHTS_M),
                "fw_leg_powers_w": list(FW_LEG_POWERS_W),
                "rows": rows,
            }, handle, indent=2, sort_keys=True)
            handle.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
