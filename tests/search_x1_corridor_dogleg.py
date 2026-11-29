#!/usr/bin/env python3
"""Evaluate Iowa doglegs through the existing static and FW continue proof paths."""
from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import math
from multiprocessing import Pool
from pathlib import Path

from multidetect.autonomy.mission_package import check_plan_against_package, load_mission_package
from multidetect.autonomy.mission_plan import validate_mission_plan
from multidetect.autonomy.motion_intent import resolve_airframe_profile
from multidetect.autonomy.x1_contingency_executor import Decision, RuntimeFrame, X1Envelope
from multidetect.autonomy.x1_corridor import build_x1_corridor_steps
from multidetect.autonomy.x1_corridor_energy import (
    default_constants,
    proof_layer_available_wh,
    proof_layer_reserve_wh,
)
from multidetect.autonomy.x1_mission import X1_PROFILE_ID, X1PlanError
from multidetect.autonomy.x1_motion_proof import SweptLeg, _corners
from multidetect.sim_teacher.x1_live_clearance import LiveContinueEvidence
from multidetect.terrain_dem import load_local_dem_grid
from scripts.run_x1_autonomy_demo import verified_assumed_corridor

ROOT = Path(__file__).resolve().parents[1]
MISSION = ROOT / "configs/simulation/x1-corridor-dogleg-mission.json"
TEMPLATE = ROOT / "configs/simulation/x1-assumed-sim-bounds-iowa-corridor.json"
DEM = ROOT / "simulation/terrain/rw_farm_iowa_w6km__clear_noon.dem.json"
HEIGHTS = (60, 65, 70, 75, 80, 85, 90)
FRACTIONS = (0, 0.25, 0.5, 0.75, 0.99)
FIRST, SECOND = "poi:first-beacon", "poi:second-beacon"


def dogleg(d1, d2, d3, bearing, side):
    if not abs(d1 - d2) < d3 < d1 + d2:
        return None
    a = math.acos((d1**2 + d2**2 - d3**2) / (2 * d1 * d2))
    b = math.acos((d2**2 + d3**2 - d1**2) / (2 * d2 * d3))
    if not all(30 <= 180 - math.degrees(angle) <= 120 for angle in (a, b)):
        return None
    angle = math.radians(bearing)
    first = d1 * math.cos(angle), d1 * math.sin(angle)
    heading = angle + math.pi + side * a
    second = first[0] + d2 * math.cos(heading), first[1] + d2 * math.sin(heading)
    return first, second


def cases(smoke=False):
    # Include both handednesses. Densify the shortest feasible triangles.
    coarse = itertools.product((250, 300, 350), (200, 250, 300), (225, 275, 325),
                               range(0, 360, 30), (-1, 1))
    fine = itertools.product((250,), (200,), (230, 235, 240), range(0, 360, 15), (-1, 1))
    geometries = []
    for dimensions in itertools.chain(coarse, fine):
        if points := dogleg(*dimensions):
            geometries.append((points, dimensions))
    if smoke:
        geometries = [(dogleg(250, 200, 230, 120, -1), (250, 200, 230, 120, -1))]
    for agl, (points, dimensions) in itertools.product((65,) if smoke else HEIGHTS, geometries):
        yield {"group": "grid", "agl": agl, "p1": points[0], "p2": points[1],
               "dimensions": dimensions}
    for agl in (47, 65, 70, 75, 80, 85, 90):
        yield {"group": "old-route", "agl": agl, "p1": (300, 0), "p2": (555, 190)}
    yield {"group": "short-K", "agl": 75, "p1": (60, 0), "p2": (30, 52)}
    yield {"group": "long-control", "agl": 90, "p1": (630, 0), "p2": (710, 420)}
    yield {"group": "fence-control", "agl": 90, "p1": (250, 0), "p2": (310, 651)}


def read(path):
    return json.loads(path.read_bytes())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Search:
    def __init__(self, historical_package):
        self.document = read(MISSION)
        self.template = read(TEMPLATE)
        self.terrain = load_local_dem_grid(DEM)
        self.profile = resolve_airframe_profile(X1_PROFILE_ID)
        self.envelope = X1Envelope(self.profile)
        self.constants = default_constants()
        self.radius, self.corridor_bounds = verified_assumed_corridor(TEMPLATE)
        self.fw_power = self.corridor_bounds.fw_leg_peak_power_w
        self.scope = self.template["scope"]["scenarios"]["nominal"]
        self.capacity = self.template["battery_capacity_wh"]["value"]
        self.template_sha = sha(TEMPLATE)
        old = read(historical_package)["x1_live_evidence"]
        if old["dem_sha256"] != self.terrain.source_sha256:
            raise ValueError("historical inventory does not match the Iowa DEM")
        battery = self.template["battery"]["value"]
        self.live_evidence = {
            "basis": "ASSUMED_SIM",
            "assumed_bounds_sha256": self.template_sha,
            "scope_sha256": self.scope,
            "dem_sha256": self.terrain.source_sha256,
            "dem_error_m": self.template["dem_error_m"]["value"],
            "obstacle_coverage": old["obstacle_coverage"],
            "obstacles": old["obstacles"],
            "landing_pad": self.template["landing_pad"]["value"],
            "battery": {"max_voltage_v": battery["max_voltage_v"],
                        "soc_error_pct": battery["nominal_soc_error_pct"],
                        "consumption_error_wh": battery["consumption_error_wh"]},
            "suffixes": {key: item["value"] for key, item in self.template["suffixes"].items()},
        }
        if self.fw_power != 500.0 or self.document["zones"]:
            raise ValueError("expected the original Iowa search assumptions")

    def evaluate(self, row):
        p1, p2, agl = row["p1"], row["p2"], row["agl"]
        home = self.document["home"]
        lengths = [math.dist(home, p1), math.dist(p1, p2), math.dist(p2, home)]
        document = {**self.document, "places": {FIRST: list(p1), SECOND: list(p2)},
                    "x1_live_evidence": self.live_evidence,
                    "task_text": "Fly the two beacons and the home waypoint, then land.",
                    "budget": {**self.document["budget"], "battery_capacity_wh": self.capacity}}
        package = load_mission_package(document, mode="sim", allow_assumed_sim=True,
                                       assumed_sim_max_distance_m=self.radius,
                                       assumed_sim_corridor=self.corridor_bounds)
        path = [
            ("takeoff", "vtol_takeoff", {"altitude_agl_m": agl}), ("front", "fw_transition", {}),
            ("first", "fw_goto_waypoint", {"target_ref": FIRST, "altitude_agl_m": agl}),
            ("second", "fw_goto_waypoint", {"target_ref": SECOND, "altitude_agl_m": agl}),
            ("over_home", "fw_goto_waypoint", {"target_ref": "home", "altitude_agl_m": agl}),
            ("back", "back_transition", {}), ("home", "return_home", {}),
        ]
        caps = frozenset(document["capabilities"])
        plan = validate_mission_plan({"plan_version": 1, "goal": "Iowa corridor search",
                                      "report": ["status"], "steps": [
            {"id": step, "skill": skill, "params": params,
             "on_success": path[i + 1][0] if step != "home" else None,
             "on_fail": "home" if step != "home" else None}
            for i, (step, skill, params) in enumerate(path)
        ]}, capabilities=caps)
        result = {**row, "lengths_m": lengths, "total_fw_m": sum(lengths),
                  "static": check_plan_against_package(plan, package, capabilities=caps),
                  "lower_error": None, "accepted": None, "total": 0, "ratio": None,
                  "min_terrain_m": None, "min_obstacle_m": None, "min_fence_m": None,
                  "min_transition_agl_m": None, "energy_margin_wh": None, "time_margin_s": None}
        if result["static"]:
            return result
        try:
            lowered = build_x1_corridor_steps(package, plan=plan, terrain=self.terrain,
                                              profile=self.profile, mission_radius_m=self.radius)
        except X1PlanError as exc:
            return {**result, "lower_error": {"code": exc.code, "message": str(exc)}}
        assert lowered.runout_m == 505.0 and lowered.gate_ne is None
        evidence = LiveContinueEvidence(
            package, self.profile, self.terrain, lowered.steps, scope=self.scope,
            assumed_sim={"sha256": self.template_sha, "capacity_wh": self.capacity},
            corridor=lowered,
        )
        entries = self.entries(package, evidence, lowered)
        accepted = sum(entry["veto"] is None for entry in entries)
        return {**result, "entries": entries, "accepted": accepted, "total": len(entries),
                "ratio": accepted / len(entries), "runout_ne_amsl": evidence._corridor_runout_end(),
                "cruise_amsl_m": lowered.cruise_msl,
                **{key: min((entry[key] for entry in entries if entry[key] is not None), default=None)
                   for key in ("min_terrain_m", "min_obstacle_m", "min_fence_m",
                               "min_transition_agl_m", "energy_margin_wh", "time_margin_s")}}

    def entries(self, package, evidence, lowered):
        constants = self.constants
        budget = package.document["budget"]
        available = proof_layer_available_wh(agl_m=lowered.height_m,
                                             battery_wh=self.capacity, constants=constants)
        reserve = proof_layer_reserve_wh(package_reserve_wh=budget["reserve_energy_wh"],
                                         constants=constants)
        elapsed = lowered.height_m / constants.max_climb_rate_mps + constants.transition_timeout_s
        spent_wh = 0.0
        entries = []
        for index, leg in enumerate(lowered.legs, 1):
            seconds = leg.duration_bound_s
            wh = seconds * max(self.fw_power, leg.peak_power_w) / 3600
            for fraction in FRACTIONS:
                point = tuple(a + fraction * (b - a) for a, b in zip(leg.start_amsl, leg.end_amsl,
                                                                   strict=True))
                entries.append(self.probe(package, evidence, index, fraction, point, reserve,
                                          available - spent_wh - fraction * wh,
                                          budget["time_s"] - elapsed - fraction * seconds))
            elapsed += seconds
            spent_wh += wh
        entries.append(self.probe(package, evidence, len(lowered.legs) + 1, 0,
                                  lowered.legs[-1].end_amsl, reserve, available - spent_wh,
                                  budget["time_s"] - elapsed))
        return entries

    def probe(self, package, evidence, index, fraction, point, reserve, energy, seconds):
        budget = package.document["budget"]
        height = evidence.corridor.height_m
        heading = evidence.corridor.legs[min(index, len(evidence.corridor.legs)) - 1].heading_deg
        angle = math.radians(heading)
        local = dict(x=point[0], y=point[1], z=-height, vx=15 * math.cos(angle),
                     vy=15 * math.sin(angle), vz=0)
        entered = evidence.check_entry(index, point, local)
        decision = Decision("continue", "cpu", 1, package.mission_id, 1, "d" * 64, {})
        frame = RuntimeFrame(1, 1000, package.mission_id, 1, 1, False, True, "fw", height,
                             15, True, {}, position_ne_amsl=entered, active_motion_index=index,
                             remaining_energy_wh=energy, remaining_time_s=seconds)
        proof = evidence.build_proof(decision, frame)
        sweep = evidence._corridor_continue_sweep(decision, frame, index, entered)
        veto = self.envelope.veto(decision, frame, proof, package)
        return {"index": index, "fraction": fraction, "point_ne_amsl": point,
                "entered": entered is not None, "veto": veto,
                "min_terrain_m": proof.terrain_margin_m, "min_obstacle_m": proof.obstacle_margin_m,
                "min_transition_agl_m": proof.min_transition_agl_m,
                "min_fence_m": fence_margin(evidence.builder, sweep, index) if sweep else None,
                "required_wh": proof.required_energy_wh, "available_wh": proof.available_energy_wh,
                "energy_margin_wh": (min(proof.available_energy_wh, budget["energy_wh"], self.capacity)
                                     - proof.required_energy_wh - reserve
                                     if proof.required_energy_wh is not None else None),
                "required_s": proof.required_time_s, "available_s": proof.available_time_s,
                "time_margin_s": (min(proof.available_time_s, budget["time_s"])
                                  - proof.required_time_s - budget["reserve_time_s"]
                                  if proof.required_time_s is not None else None)}


def fence_margin(builder, sweep, index):
    """Measure signed clearance to the same faces used by the Iowa proof."""
    zpad = max((leg.padding_alt_m for leg in sweep.legs if leg.phase == "fw"), default=0)
    turns = tuple(SweptLeg("fw", leg.start_amsl, leg.start_amsl, builder._corridor_turn_pad_m(),
                           zpad, 0, 0)
                  for leg in builder._corridor.legs[index - 1:] if leg.vertex_turn_deg > 1e-6)
    margins = []
    for leg in turns + sweep.legs:
        box = leg.box()
        for n, e in _corners(box):
            margins.append(builder.radius - math.dist((n, e), builder.home_ne))
            for area in (builder.area, builder.corridor):
                margins.extend((n - area["north_min_m"], area["north_max_m"] - n,
                                e - area["east_min_m"], area["east_max_m"] - e))
        margins.append(builder.area["max_altitude_m"] - (box[5] - builder.home_z))
        if leg.phase != "landing":
            margins.append(box[4] - builder.home_z - builder.area["min_altitude_m"])
    return min(margins)


_search = None


def init_worker(package):
    global _search
    _search = Search(package)


def evaluate(row):
    return _search.evaluate(row)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--historical-package", type=Path, required=True,
                        help="PR #102 run4 flight/mission-package.json with the Iowa inventory")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args()
    grid = list(cases(args.smoke))
    print(f"Evaluating {len(grid)} rows", flush=True)
    with Pool(args.workers, initializer=init_worker, initargs=(args.historical_package,)) as pool:
        results = []
        for result in pool.imap(evaluate, grid, chunksize=4):
            results.append(result)
            if len(results) % 250 == 0:
                print(f"{len(results)}/{len(grid)}", flush=True)
    ranked = sorted((row for row in results if row["group"] == "grid" and row["ratio"] == 1),
                    key=lambda row: (-row["energy_margin_wh"], -row["min_terrain_m"],
                                     row["agl"], row["dimensions"]))
    metadata = {"schema": 1, "fractions": FRACTIONS, "fw_airspeed_mps": 15,
                "input_sha256": {name: sha(path) for name, path in (
                    ("mission", MISSION), ("template", TEMPLATE), ("dem", DEM),
                    ("historical_package", args.historical_package), ("script", Path(__file__)))},
                "top_three": ranked[:3], "rows": results}
    with args.output.open("x", encoding="utf-8") as out:
        json.dump(metadata, out, allow_nan=False, separators=(",", ":"))
        out.write("\n")
    print(f"{len(ranked)} grid rows with 100% admission. Wrote {args.output.resolve()}")


if __name__ == "__main__":
    main()
