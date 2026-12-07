#!/usr/bin/env python3
"""Plan and execute one envelope-checked natural-language X1 mission in SITL."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import sys
import time
from contextlib import ExitStack
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from threading import Lock
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

from multidetect.autonomy.airframe_profile import load_airframe_profile  # noqa: E402
from multidetect.autonomy.contracts import GeoPoint  # noqa: E402
from multidetect.autonomy.mission_package import (  # noqa: E402
    MissionPackage, check_plan_against_package, effective_no_fly_radius, load_mission_package,
    require_unsigned_assumed_sim_corridor,
)
from multidetect.autonomy.mission_plan import PlanDecision  # noqa: E402
from multidetect.autonomy.mission_planner import compile_mission_plan, plan_json_schema  # noqa: E402
from multidetect.autonomy.serialization import canonical_sha256, strict_json_loads  # noqa: E402
from multidetect.autonomy.x1_mission import AGL_MIN_M, X1PlanError, build_x1_mission_steps  # noqa: E402
from multidetect.autonomy.x1_mission_first import Code, Policy  # noqa: E402
from multidetect.autonomy.x1_retask_menu import AUTHORIZED_TASK  # noqa: E402
from multidetect.autonomy.x1_sitl_policy import (  # noqa: E402
    MC_BATTERY_FAULT_PCT, MC_BATTERY_PROFILE_ID, SITLMissionFirstPolicy, _MISSION_FIRST_SEAL, matches_package,
)
from multidetect.autonomy.x1_perception_tools import (  # noqa: E402
    TOOL_SCHEMA, BatteryReading, GimbalReading, PerceptionSources, RouteReading, ToolRunner,
    soc_energy_interval,
)
from multidetect.autonomy.x1_plan import (  # noqa: E402
    X1_CAPABILITY, corridor_primitives_input, one_waypoint_primitives_input, x1_planner_context,
)
from multidetect.terrain_dem import LocalDemGrid, load_local_dem_grid  # noqa: E402
from multidetect.sim_teacher.x1_live_clearance import (  # noqa: E402
    MOTION_SAMPLE_MAX_AGE_MS, LiveContinueEvidence, clearance_scope,
)
from multidetect.sim_teacher.x1_live_evidence_builder import build_live_evidence  # noqa: E402
from multidetect.sim_teacher.x1_fw_native_rtl import FwRtlBounds  # noqa: E402
from multidetect.sim_teacher.x1_scenario import (  # noqa: E402
    SUPPORTED, CollectorScenario, deferred_open_timing, load_schedule, schedule_sha256, wind_server_config,
)
from multidetect.sim_teacher.x1_scenario_decision import (  # noqa: E402
    QUIET_CADENCE_FLIGHT_STATE_REASONS, DecisionTick, llama_decisions, recorded_decisions,
)
from multidetect.sim_teacher.x1_scenario_observation import injected_target_reading  # noqa: E402
from scripts import generate_x1_assumed_sim_bounds as assumptions  # noqa: E402
from scripts.realworld import long_range_flight as long_range  # noqa: E402
from scripts.realworld import x1_site_evidence  # noqa: E402

AIRFRAME = "delta_tailsitter_gimbal_cam"
IMAGE = "multidetect/px4-sitl-gazebo:gz-rendering-830-r1-gimbal-horizon4"
PROFILE = ROOT / "configs/airframes/delta_tailsitter_gimbal.json"
SLOTS = (5, 6, 7)


def read_object(path: Path) -> dict:
    value = strict_json_loads(path.read_text(encoding="utf-8"), name=str(path))
    if not isinstance(value, dict):
        raise ValueError(f"expected a JSON object: {path}")
    return value


def _finite(value, counter):
    """Non-finite telemetry (e.g. PX4 airspeed NaN after sensor invalidation) is recorded as null, and counted."""
    if isinstance(value, float) and not math.isfinite(value):
        counter[0] += 1
        return None
    if isinstance(value, dict):
        return {key: _finite(item, counter) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite(item, counter) for item in value]
    return value


def load_sim_package(document: dict, *, assumed: bool, max_distance_m: float | None = None):
    """Load a SIM mission package, accepting the ASSUMED_SIM marker only when the SIM-only suite asks for it."""
    return load_mission_package(document, mode="sim", allow_assumed_sim=assumed,
                                assumed_sim_max_distance_m=max_distance_m)


def load_sim_replay_package(document: dict):
    """Load a synthetic ASSUMED_SIM package for offline CPU replay and data generation (never a vehicle path)."""
    return load_mission_package(document, mode="sim", allow_assumed_sim=True)


ASSUMED_SIM_FLAG = "--assumed-sim-bounds"  # exported for the SIM-only suite driver; the literal stays in this file


def write_result(path: Path, value: dict) -> None:
    temp = path.with_suffix(".tmp")
    counter = [0]
    value = _finite(value, counter)
    if counter[0]:
        value["nonfinite_values_nulled"] = counter[0]
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    temp.replace(path)


@dataclass(frozen=True)
class Site:
    scenario: Path
    scenario_id: str
    world_sdf: Path
    dem_path: Path
    terrain: LocalDemGrid
    world_sha256: str
    home: GeoPoint
    source: dict


def load_site(world: str, scenario: Path) -> Site:
    from scripts import collect_sim_teacher_episodes as collector
    from multidetect.simulator.stack import parse_builtin_world_uri

    manifest = read_object(scenario)
    runtime_path, _ = collector._scenario_channels(scenario)
    runtime = collector._validate_runtime(runtime_path, AIRFRAME)
    scenario_id = manifest["scenario_id"]
    if (not re.fullmatch(r"rw_[a-z0-9_]+", world) or
            scenario_id.split("__", 1)[0] != world or runtime["scenario_id"] != scenario_id
            or runtime["vehicle"]["model"] != AIRFRAME):
        raise ValueError("scenario, runtime, world and X1 airframe must agree")
    world_sdf = collector.scenario_world_path(runtime_path)
    if world_sdf is None or not world_sdf.is_file():
        raise ValueError(f"scenario world SDF unavailable: {scenario_id}")
    parse_builtin_world_uri(runtime["world"]["world_asset"], repository_root=ROOT, scenario_id=scenario_id)
    source = read_object(long_range.sidecar_path(scenario))
    long_range._validate_profile(scenario, source, manifest, runtime, minimum_rtf=None)
    dem_path = long_range._dem_path(runtime).resolve()
    terrain = load_local_dem_grid(dem_path)
    if terrain.scenario_id != scenario_id:
        raise X1PlanError("SITE_DEM", "DEM belongs to a different scenario")
    home = GeoPoint.from_mapping(source["mission_compile_runtime"]["home_position"])
    with world_sdf.open("rb") as stream:
        world_sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
    return Site(scenario, scenario_id, world_sdf, dem_path, terrain, world_sha256, home, source)


def recorded_backend(path: Path):
    return lambda _prompt, _schema: path.read_text(encoding="utf-8")


def checkpoint_backend(args):
    from scripts.eval_slow_system import LlamaServerRunner

    def post(prompt, schema):
        runner = LlamaServerRunner(
            args.checkpoint, None, executable=args.llama_server, port=args.planner_port,
            max_new_tokens=768, device=args.planner_device, cache_ram_mib=0,
            startup_timeout_s=args.planner_timeout_s, log_dir=args.output / "planner-logs",
        )
        try:
            response = runner._http_json(
                f"http://127.0.0.1:{runner.port}/v1/chat/completions",
                {"model": "local", "temperature": 0, "max_tokens": 768,
                 "messages": [{"role": "user", "content": prompt}],
                 "response_format": {"type": "json_schema", "json_schema": {
                     "name": "mission_plan", "strict": True, "schema": schema}}},
                timeout=args.planner_timeout_s,
            )
            return response["choices"][0]["message"].get("content", "")
        finally:
            runner.close()

    return post


def compile_plan(package, post, record):
    from scripts.slow_system_runtime import trained_key_order_schema

    capabilities = frozenset(package.document["capabilities"])
    if X1_CAPABILITY not in capabilities:
        raise ValueError("mission package must enable airframe:x1")
    context = x1_planner_context(package)
    schema = trained_key_order_schema(plan_json_schema(
        capabilities=capabilities, include_decision_contract=True))
    backend_error = None

    def tracked_post(prompt, schema):
        nonlocal backend_error
        try:
            return post(prompt, schema)
        except Exception as exc:
            backend_error = exc
            raise

    plan, report = compile_mission_plan(
        tracked_post, package.document["task_text"], refs=tuple(package.refs), schema=schema,
        capabilities=capabilities, airframe=AIRFRAME, include_decision_contract=True, attempts=1,
        plan_checker=lambda candidate: check_plan_against_package(candidate, package, capabilities=capabilities),
        x1_context=context,
    )
    if report["raw"]:
        record["raw_planner_output"] = report["raw"]
        try:
            record["plan_json"] = strict_json_loads(report["raw"], name="X1 planner output")
        except ValueError:
            pass
    if backend_error is not None:
        cause = getattr(backend_error, "reason", backend_error)
        code = "PLANNER_TIMEOUT" if isinstance(cause, TimeoutError) else "PLANNER_ERROR"
        raise X1PlanError(code, str(backend_error)) from backend_error
    if isinstance(plan, PlanDecision):
        raise X1PlanError(f"PLANNER_{plan.decision.upper()}", f"{plan.reason_code}: {plan.reason}")
    if plan is None:
        findings = report.get("package_violations") or report.get("intent_violations") or []
        record["validator"]["findings"] = findings
        raise X1PlanError(findings[0]["code"] if findings else "INVALID_PLAN", report["error"])
    return plan, capabilities


# Keep the reviewed Iowa primitive source labels stable so existing motion
# bounds (including separately pinned FW RTL scopes) keep their meaning.
_STEP_LABELS = {"vtol_takeoff": "takeoff", "fw_transition": "fw", "fw_goto_waypoint": "w",
                "back_transition": "back", "return_home": "home"}


def canonical_mission_plan(plan):
    """Rename a validated graph without changing any step or edge semantics."""
    ids, counts = {}, {}
    for step in plan.steps:
        label = _STEP_LABELS.get(step.skill, step.skill)
        count = counts[label] = counts.get(label, 0) + 1
        ids[step.id] = label if count == 1 else f"{label}_{count}"

    def branch(step_id):
        return None if step_id is None else ids[step_id]

    return replace(plan, goal="X1 mission", steps=tuple(
        replace(step, id=ids[step.id], on_success=branch(step.on_success), on_fail=branch(step.on_fail))
        for step in plan.steps
    ))


def compiled_mission_digest(package, plan):
    return canonical_sha256({"package": package.document, "plan": asdict(plan)})


def prepare(package, plan, capabilities, site, *, output, slot, nominal_mc=False, mc_long_return=False, mc_short_return=False):
    """Bind the validated mission to the site's DEM and the collector's SIM inputs."""
    corridor = package.assumed_sim_corridor is not None and len(plan.steps) > 5
    if nominal_mc:
        from scripts.x1_closed_loop_mc import build_mc_steps

        context = package.document["x1_planning"]
        radius = context["max_distance_from_home_m"]
        view = replace(package, document={**package.document, "operating_area": {
            **package.document["operating_area"], **context["corridor"]}})
    elif corridor:
        context = package.document["x1_planning"]
        radius = context["max_distance_from_home_m"]
        view = replace(package, document={**package.document, "operating_area": {
            **package.document["operating_area"], **context["corridor"]}})
    else:
        view, adapted, radius = one_waypoint_primitives_input(plan, package, capabilities)
    profile = load_airframe_profile(PROFILE)
    home_ne = tuple(view.document["home"])
    if math.dist(home_ne, site.terrain.local_from_wgs84(site.home.latitude_deg, site.home.longitude_deg)) > 0.01:
        raise X1PlanError("SITE_HOME", "package home differs from the scenario home in the DEM frame")
    if view.document["x1_planning"]["world"] not in {site.scenario_id, site.scenario_id.split("__", 1)[0]}:
        raise X1PlanError("SITE_WORLD", "package world differs from the selected scenario")
    area = view.document["operating_area"]
    boundary = site.source["boundary"]
    site_policy = site.source["mission_compile_runtime"]["safety_policy"]
    center_ne = long_range.offset_ned(site.home, GeoPoint.from_mapping(site_policy["geofence_center"]))[:2]
    for axis, home in zip(("north", "east"), home_ne, strict=True):
        if (area[f"{axis}_min_m"] - home < boundary[f"{axis}_min_m"] or
                area[f"{axis}_max_m"] - home > boundary[f"{axis}_max_m"]):
            raise X1PlanError("SITE_FENCE", "package corridor exceeds the site boundary")
    if (radius > site_policy["maximum_mission_radius_m"] or
            radius + math.hypot(*center_ne) > site_policy["geofence_radius_m"]):
        raise X1PlanError("SITE_FENCE", "package radius exceeds the site geofence")
    if nominal_mc:
        steps = build_mc_steps(view, plan, site.terrain, profile, radius,
                               long_return=mc_long_return, short_return=mc_short_return)
    elif corridor:
        lowering = corridor_primitives_input(plan, view, capabilities, terrain=site.terrain,
                                             profile=profile, mission_radius_m=radius)
        steps = lowering.steps
    else:
        steps = build_x1_mission_steps(view, plan=adapted, terrain=site.terrain, profile=profile, mission_radius_m=radius)
    height = steps[0].takeoff_height_m
    if not site_policy["minimum_relative_altitude_m"] <= height <= site_policy["maximum_relative_altitude_m"]:
        raise X1PlanError("SITE_ALTITUDE", "planned altitude exceeds the site relative altitude limits")
    safety = {"corridor_dem_ne": view.document["x1_planning"]["corridor"], "home_dem_ne_m": home_ne,
              "radius_limit_m": radius, "cruise_agl_limits_m": [40.0, 120.0],
              "no_fly_circles_dem_ne": view.no_fly_zones, "budget": view.document["budget"],
              "transition_height_margin_m": height - profile.transition.minimum_height_m}
    source = {
        "boundary": {axis + end: area[axis + end] - home
                     for axis, home in zip(("north", "east"), home_ne, strict=True)
                     for end in ("_min_m", "_max_m")},
        "mission_compile_runtime": {"safety_policy": {**site_policy, "maximum_mission_radius_m": radius}},
        "capture_interval_sim_s": site.source["capture_interval_sim_s"],
        "max_wall_s": site.source.get("max_wall_s", 14400.0),
    }
    cruise = steps[1 if nominal_mc else 2].command
    observed_margins = {"sample_count": 0, "minimum_margins_m": {}}

    def observe_cruise(position):
        margins = cruise_margins(position, safety, site.terrain)
        observed_margins["sample_count"] += 1
        minima = observed_margins["minimum_margins_m"]
        for name, value in margins.items():
            if value is not None:
                minima[name] = min(minima.get(name, value), value)
        return cruise_guard(margins, safety)

    mission = {"airframe": AIRFRAME, "source": source, "targets": [cruise.target_ned],
               "geometry": SimpleNamespace(home=site.home, takeoff_altitude_m=height),
               "terrain": site.terrain, "x1_cruise_guard": observe_cruise, "observed_margins": observed_margins,
               "nominal_mc": nominal_mc}
    if corridor:
        mission["corridor_lowering"] = lowering
    with long_range._preview_slot(slot):
        (output / "flight").mkdir(parents=True, exist_ok=True)
        collector_plan = long_range.collection_plan(site.scenario, output / "flight", slot, mission)
    return replace(collector_plan, steps_per_episode=sum(step.command is not None for step in steps),
                   task_text=package.document["task_text"], image=IMAGE), steps, safety, mission


def cruise_margins(position, safety, terrain):
    n, e, down = position
    hn, he = safety["home_dem_ne_m"]
    area = safety["corridor_dem_ne"]
    point = hn + n, he + e
    agl = terrain.sample_local(hn, he).elevation_m - terrain.sample_local(*point).elevation_m - down
    return {
        "radius_m": safety["radius_limit_m"] - math.hypot(n, e),
        "corridor_m": min(point[0] - area["north_min_m"], area["north_max_m"] - point[0],
                          point[1] - area["east_min_m"], area["east_max_m"] - point[1]),
        "no_fly_m": min((math.dist(point, center) - effective_no_fly_radius(radius)
                         for center, radius in safety["no_fly_circles_dem_ne"]), default=None),
        "min_agl_m": agl - safety["cruise_agl_limits_m"][0],
        "max_agl_m": safety["cruise_agl_limits_m"][1] - agl,
    }


def cruise_guard(margins, safety):
    for name, margin in margins.items():
        if margin is not None and margin < 0:
            raise ValueError(f"X1 cruise exceeded {name}: margin {margin:.2f} m")
    return margins["min_agl_m"] + safety["cruise_agl_limits_m"][0]


class MissionPolicy:
    controls_vtol_transition = True

    def __init__(self, steps, pitch, *, nominal_mc=False):
        self.vtol_hover_mission = nominal_mc
        self.commands = iter(step.command for step in steps if step.command is not None)
        self.cruise_gimbal_target = {"pitch": pitch, "yaw": 0.0, "roll": 0.0}
        self.gimbal_mode = "lock"
        self.gimbal_yaw_mode = "follow"
        self.track_targets = ()

    def next_action(self):
        return next(self.commands)


def forward_clearance(steps, dem):
    commands = tuple(step.command for step in steps if step.command is not None)

    def clearance(index, message):
        if message is None:
            return None
        start = tuple(getattr(message, axis, None) for axis in "xyz")
        if not all(type(value) in (float, int) and math.isfinite(value) for value in start):
            return None
        target = next((command.target_ned for command in commands[index:] if command.target_ned is not None), None)
        if target is None:
            return None
        distance = math.dist(start[:2], target[:2])
        if distance < 1.0:
            return None
        fraction = min(1.0, 80.0 / distance)
        # Forward clearance estimate along the active connector. Keep the
        # physical DEM and the nominal X1 route guard on the pristine grid.
        try:
            return min(long_range._terrain_agl(dem, tuple(a + (b - a) * fraction * i / 8
                        for a, b in zip(start, target, strict=True))) for i in range(1, 9))
        except ValueError:
            return None

    return clearance


def verified_assumed_radius(path):
    """Require the generated long-range template before preflight can use its radius."""
    raw = read_object(path)
    if "mission_first" in raw:
        raise ValueError(CORRIDOR_BINDING_ERROR)
    radius = assumptions.envelope_max_distance(raw)
    if radius is not None:
        expected = assumptions.generate_long_range(mode="sim", world=assumptions.WORLD, image=IMAGE,
                                                   profile_path=PROFILE)
        if canonical_sha256(raw) != canonical_sha256(expected):
            raise ValueError("ASSUMED_SIM requires the exact Iowa long-range bounds template")
    return radius


CORRIDOR_BINDING_ERROR = "ASSUMED_SIM requires the exact Iowa corridor bounds template"
MC_BATTERY_BINDING_ERROR = "ASSUMED_SIM requires the exact Iowa mission-first MC battery scope"
MISSION_FIRST_FLAG = "--mission-first-profile"
def _corridor_template(raw, data, *, mode, world, image, mission_first_profile, retask_variant=None):
    enabled = mission_first_profile is not None
    retask_event = mission_first_profile == assumptions.RETASK_EVENT_PROFILE_ID
    if retask_variant is not None and not retask_event:
        raise ValueError("--retask-variant requires the evidence-follow-event-v2 profile")
    if enabled != ("mission_first" in raw) or (
        enabled and mission_first_profile not in (assumptions.MISSION_FIRST_PROFILE_ID,
                                                  assumptions.RETASK_EVENT_PROFILE_ID)
    ):
        raise ValueError("ASSUMED_SIM mission-first requires its named profile and exact template")
    radius = assumptions.envelope_max_distance(raw)
    bounds = assumptions.corridor_bounds(raw)
    if radius is None or bounds is None:
        raise ValueError(CORRIDOR_BINDING_ERROR)
    if enabled:
        assumptions.mission_first_policy_section(raw, profile_id=mission_first_profile)
        options = dict(mode=mode, world=world, image=image, profile_path=PROFILE)
        if retask_event:
            digest = assumptions.retask_event_pins(retask_variant).template_sha256
            expected = assumptions.generate_retask_event(**options, retask_variant=retask_variant)
        else:
            digest = assumptions.MISSION_FIRST_TEMPLATE_SHA256
            expected = assumptions.generate_mission_first(**options)
        if set(raw) != set(expected) or hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("ASSUMED_SIM mission-first full template SHA-256 mismatch")
    else:
        expected = assumptions.generate_corridor(mode=mode, world=world, image=image,
                                                 profile_path=PROFILE)
    if canonical_sha256(raw) != canonical_sha256(expected):
        raise ValueError(CORRIDOR_BINDING_ERROR)
    return radius, bounds


def verified_assumed_corridor(path, *, mission_first_profile=None, retask_variant=None):
    """Preflight the exact corridor template; never issue a policy here."""
    data = path.read_bytes()
    raw = strict_json_loads(data, name=str(path))
    if not isinstance(raw, dict):
        raise ValueError(f"expected a JSON object: {path}")
    return _corridor_template(raw, data, mode="sim", world=assumptions.WORLD, image=IMAGE,
                              mission_first_profile=mission_first_profile, retask_variant=retask_variant)


def _mc_battery_template(raw, data, *, mode, world, image, mission_first_profile):
    scope = assumptions.MC_BATTERY_SCOPES.get(mission_first_profile)
    if scope is None:
        raise ValueError(MC_BATTERY_BINDING_ERROR + ": named profile required")
    if not isinstance(raw, dict):
        raise ValueError(MC_BATTERY_BINDING_ERROR + ": expected a JSON object")
    assumptions.mission_first_policy_section(raw, profile_id=mission_first_profile)
    if hashlib.sha256(data).hexdigest() != scope.template_sha256:
        raise ValueError(MC_BATTERY_BINDING_ERROR + ": full template SHA-256 mismatch")
    phase_caps = raw.get("mc_phase_caps", {})
    factor = phase_caps.get("profile_safety_factor") if isinstance(phase_caps, dict) else None
    expected = assumptions.generate_mission_first_mc_battery(
        mode=mode, world=world, image=image, profile_path=PROFILE, profile_id=mission_first_profile,
        phase_safety_factor=factor,
    )
    if set(raw) != set(expected) or canonical_sha256(raw) != canonical_sha256(expected):
        raise ValueError(MC_BATTERY_BINDING_ERROR + ": template fields mismatch")


def verified_assumed_mc_battery(path, *, mission_first_profile):
    """Check the independent template without issuing a runtime capability."""
    data = path.read_bytes()
    raw = strict_json_loads(data, name=str(path))
    _mc_battery_template(raw, data, mode="sim", world=assumptions.WORLD, image=IMAGE,
                         mission_first_profile=mission_first_profile)


def _verify_mc_battery_inputs(site, collector_plan, faults, *, schedule_path,
                              mission_first_profile=MC_BATTERY_PROFILE_ID):
    """Verify inputs not represented by the canonical graph or motion digest."""
    from scripts import collect_sim_teacher_episodes as collector
    from scripts.run_simulator_docker import resolve_px4_profile

    scope = assumptions.MC_BATTERY_SCOPES[mission_first_profile]
    runtime, truth = collector._scenario_channels(site.scenario)
    expected_files = (
        (site.scenario, assumptions.MC_BATTERY_SCENARIO_SHA),
        (runtime, assumptions.MISSION_FIRST_RUNTIME_SHA256),
        (truth, assumptions.MC_BATTERY_TRUTH_SHA),
        (long_range.sidecar_path(site.scenario), assumptions.MC_BATTERY_SITE_SHA),
        (site.world_sdf, assumptions.WORLD_SHA), (site.dem_path, assumptions.DEM_SHA),
    )
    if (schedule_path is None or schedule_sha256(schedule_path) != scope.schedule_sha256
            or len(faults) != 1 or canonical_sha256(asdict(faults[0])) != canonical_sha256({
                "at_ms": scope.at_ms, "end_ms": scope.at_ms + scope.duration_ms, "kind": "battery_drop", "group": "battery",
                "values": {"pct": MC_BATTERY_FAULT_PCT[mission_first_profile]},
            })):
        raise ValueError(MC_BATTERY_BINDING_ERROR + ": fault schedule mismatch")
    if (type(collector_plan) is not collector.CollectionPlan
            or type(collector_plan.seed) is not int or collector_plan.seed != assumptions.MC_BATTERY_SEED
            or collector_plan.episodes != 1 or collector_plan.steps_per_episode != 2
            or resolve_px4_profile(collector_plan.px4_profile) != assumptions.MC_BATTERY_PX4_PROFILE
            or collector_plan.extra_sim_params or collector_plan.attach_container is not None
            or collector_plan.onboard_config is not None or collector_plan.sim_climb_timeout_injection
            or collector_plan.sim_pre_abort_descent_altitude_m is not None or collector_plan.wind_vehicle_overlay
            or any(schedule_sha256(p) != sha for p, sha in expected_files)
            or read_object(runtime)["seed"] != collector_plan.seed):
        raise ValueError(MC_BATTERY_BINDING_ERROR + ": SITL inputs, seed or parameter overrides mismatch")


def _verify_mission_first_transport(plan, site):
    """Require this runner's own Docker SITL collector and pinned runtime inputs."""
    from scripts import collect_sim_teacher_episodes as collector
    from scripts.realworld import x1_resume

    if (type(plan) is not collector.CollectionPlan or plan.attach_container is not None
            or plan.onboard_config is not None or plan.teacher != "explore"
            or plan.airframe != AIRFRAME or Path(plan.scenario) != site.scenario):
        raise ValueError("ASSUMED_SIM mission-first requires the owned Docker SITL transport")
    runtime, truth = collector._scenario_channels(site.scenario)
    runtime_sha = hashlib.sha256(runtime.read_bytes()).hexdigest()
    if (Path(plan.runtime) != runtime or Path(plan.truth) != truth
            or runtime_sha != assumptions.MISSION_FIRST_RUNTIME_SHA256):
        raise ValueError("ASSUMED_SIM mission-first SITL runtime or transport mismatch")
    image_id = x1_resume.image_check(plan.image)
    if image_id != assumptions.IMAGE_ID:
        raise ValueError("ASSUMED_SIM immutable SITL image mismatch")
    return image_id


def matches_assumed_corridor_plan(*, fault, scope, base_digest):
    return base_digest == assumptions.CORRIDOR_BASE_SHA and scope in assumptions.corridor_scopes_for(fault)


def verify_retask_home_survey(terrain, home, template, survey):
    """Check the new pad's circumscribed survey box in both pinned site sources."""
    from multidetect.autonomy.x1_motion_proof import _terrain_bounds
    from multidetect.sim_teacher.x1_live_clearance import _clearance

    north, east = home
    height = terrain.sample_local(north, east).elevation_m
    pad = template["landing_pad"]["value"]
    radius, elevation = pad["radius_m"], pad["elevation_error_m"]
    xy = (north - radius, north + radius, east - radius, east + radius)
    low, high = _terrain_bounds(terrain, xy)
    dem_error = template["dem_error_m"]["value"]
    clearance = _clearance((*xy, height - elevation, height + elevation),
                           survey["obstacle_coverage"], survey["obstacles"])
    if (low - dem_error < height - elevation or high + dem_error > height + elevation
            or clearance is None or clearance <= 0):
        raise ValueError(CORRIDOR_BINDING_ERROR + ": retask home survey does not cover proposed pad")
    return low, high, clearance


def matches_assumed_retask_event(*, faults, scope, base_digest, schedule_path, retask_variant=None):
    pins = assumptions.retask_event_pins(retask_variant)
    return (tuple(fault.kind for fault in faults) == ("target_found",)
            and scope == pins.motion_sha256
            and base_digest == assumptions.RETASK_EVENT_BASE_SHA256
            and schedule_path is not None
            and schedule_sha256(schedule_path) == pins.schedule_sha256)


def matches_assumed_mc_battery_plan(*, scope, base_digest, mission_first_profile=MC_BATTERY_PROFILE_ID):
    expected = assumptions.MC_BATTERY_SCOPES[mission_first_profile]
    return (scope, base_digest) == (expected.motion_sha256, expected.base_sha256)


def load_assumed_sim(
    path, *, package, site, collector_plan, faults, site_bounds, scope, base_digest,
    mission_first_profile=None, allow_assumed_sim=False, site_bounds_path=None,
    plan=None, steps=None, schedule_path=None, retask_variant=None,
):
    """Authorize the generated template only against a verified SITL run and its site inventory."""
    data = path.read_bytes()
    raw = strict_json_loads(data, name=str(path))
    if not isinstance(raw, dict):
        raise ValueError(f"expected a JSON object: {path}")
    enabled = mission_first_profile is not None
    mc_battery = mission_first_profile in MC_BATTERY_FAULT_PCT
    retask_event = mission_first_profile == assumptions.RETASK_EVENT_PROFILE_ID
    if retask_variant is not None and not retask_event:
        raise ValueError("--retask-variant requires the evidence-follow-event-v2 profile")
    if enabled != ("mission_first" in raw):
        raise ValueError("ASSUMED_SIM mission-first requires its named profile and exact template")
    corridor = "assumed_sim_corridor" in raw
    long_range = not corridor and "assumed_sim_envelope" in raw
    if enabled and not (corridor or mc_battery):
        raise ValueError(CORRIDOR_BINDING_ERROR)
    if mc_battery:
        _mc_battery_template(raw, data, mode=package.mode, world=site.scenario_id,
                             image=collector_plan.image, mission_first_profile=mission_first_profile)
        bounds = envelope = None
    elif corridor:
        envelope, bounds = _corridor_template(
            raw, data, mode=package.mode, world=site.scenario_id, image=collector_plan.image,
            mission_first_profile=mission_first_profile, retask_variant=retask_variant,
        )
    else:
        generate = assumptions.generate_long_range if long_range else assumptions.generate
        expected = generate(mode=package.mode, world=site.scenario_id,
                            image=collector_plan.image, profile_path=PROFILE)
    fault = faults[0].kind if len(faults) == 1 else None
    if mc_battery:
        binding_matches = matches_assumed_mc_battery_plan(
            scope=scope, base_digest=base_digest, mission_first_profile=mission_first_profile,
        )
    elif retask_event:
        binding_matches = matches_assumed_retask_event(
            faults=faults, scope=scope, base_digest=base_digest, schedule_path=schedule_path,
            retask_variant=retask_variant,
        )
    elif corridor:
        binding_matches = matches_assumed_corridor_plan(fault=fault, scope=scope, base_digest=base_digest)
    elif long_range:
        binding_matches = scope in assumptions.long_range_scopes_for(fault) and base_digest == assumptions.LONG_RANGE_BASE_SHA
        bounds = None
    else:
        binding_matches = scope in assumptions.scopes_for(fault) and base_digest == assumptions.BASE_SHA
        bounds = None
    if not corridor:
        envelope = raw["assumed_sim_envelope"]["max_distance_from_home_m"] if long_range else None
    if enabled:
        if not binding_matches or site.world_sha256 != assumptions.WORLD_SHA:
            raise ValueError(MC_BATTERY_BINDING_ERROR if mc_battery else CORRIDOR_BINDING_ERROR)
        if type(package) is not MissionPackage:
            raise ValueError("ASSUMED_SIM mission-first requires a validated SIM mission package")
        require_unsigned_assumed_sim_corridor(
            package.document, allow_assumed_sim, mode=package.mode,
        )
        if (package.assumed_sim_corridor != bounds
                or package.assumed_sim_max_distance_m != envelope
                or plan is None or not steps or (faults and not (mc_battery or retask_event)) or "x1_live_evidence" in package.document
                or compiled_mission_digest(package, plan) != base_digest
                or clearance_scope(steps, faults, profile_sha256=assumptions.PROFILE_SHA,
                                   world_sha256=site.world_sha256, image=collector_plan.image,
                                   wind_plugin_sha256=None) != scope):
            raise ValueError("ASSUMED_SIM mission-first route or motion scope mismatch")
        if mc_battery:
            _verify_mc_battery_inputs(site, collector_plan, faults, schedule_path=schedule_path,
                                      mission_first_profile=mission_first_profile)
            home = tuple(package.document["home"])
            if [*home, site.terrain.sample_local(*home).elevation_m] != raw["mc_battery"]["home_ne_amsl_m"]:
                raise ValueError(MC_BATTERY_BINDING_ERROR + ": home survey datum mismatch")
        if (site_bounds_path is None
                or not site_bounds_path.name.endswith(x1_site_evidence.BOUNDS_SUFFIX)):
            raise ValueError("ASSUMED_SIM mission-first needs verified .site-bounds.json geometry")
        site_bounds = _verified_site_bounds(site_bounds_path, site)
        if (not isinstance(site_bounds, dict) or site_bounds.get("scope_sha256") != scope
                or site_bounds.get("base_mission_sha256") != base_digest
                or site_bounds.get("dem_sha256") != site.terrain.source_sha256):
            raise ValueError("ASSUMED_SIM mission-first site bounds binding mismatch")
        if retask_event:
            verify_retask_home_survey(site.terrain, package.document["home"], raw, site_bounds)
    if (envelope is not None
            and package.document["x1_planning"]["max_distance_from_home_m"] != envelope):
        raise ValueError("ASSUMED_SIM long-range mission does not match its SITL envelope")
    template_error = (
        MC_BATTERY_BINDING_ERROR if mc_battery else CORRIDOR_BINDING_ERROR if corridor
        else "ASSUMED_SIM requires the exact Iowa route, fault schedule and verified site bounds")
    if ((not (corridor or mc_battery) and canonical_sha256(raw) != canonical_sha256(expected))
            or site.world_sha256 != assumptions.WORLD_SHA
            or site.terrain.source_sha256 != assumptions.DEM_SHA
            or not binding_matches
            or set(site_bounds or ()) != {"scope_sha256", "dem_sha256", "base_mission_sha256",
                                          "obstacle_coverage", "obstacles"}):
        raise ValueError(template_error)
    battery = raw["battery"]["value"]
    if battery["max_sample_age_ms"] != MOTION_SAMPLE_MAX_AGE_MS:
        raise ValueError("ASSUMED_SIM battery sample delay differs from the runtime gate")
    capacity = raw["battery_capacity_wh"]["value"]
    # PX4 native-mode parameters are set before arming and read back like the battery model.
    state = {"sha256": hashlib.sha256(data).hexdigest(), "image_id": assumptions.IMAGE_ID,
             "capacity_wh": capacity, "parameters": {"BAT1_CAPACITY": assumptions.SITL_BATTERY_CAPACITY_MAH,
                                                      "SIM_BAT_DRAIN": battery["nominal_drain_s"],
                                                      "SIM_BAT_MIN_PCT": battery["nominal_floor_pct"],
                                                      **raw["px4_native_parameters"]["value"]}}
    if fault == "target_found":
        state["airborne_retask"] = raw["airborne_retask"]["value"]
        state["pad_hold_s"] = raw.get("scope", {}).get("pad_hold_s", 0)
    if "battery_capacity_wh" in package.document["budget"]:
        raise ValueError("ASSUMED_SIM requires the base mission without a battery capacity override")
    document = {**package.document, "budget": {**package.document["budget"], "battery_capacity_wh": capacity}}
    assumed_bounds = {**site_bounds, "dem_error_m": raw["dem_error_m"]["value"],
                      "landing_pad": raw["landing_pad"]["value"],
                      "battery": {"max_voltage_v": battery["max_voltage_v"],
                                  "consumption_error_wh": battery["consumption_error_wh"],
                                  "soc_error_pct": battery["fault_soc_error_pct" if fault == "battery_drop"
                                                           else "nominal_soc_error_pct"]},
                      "suffixes": {key: entry["value"] for key, entry in raw["suffixes"].items()},
                      "native": {section: {key: entry["value"] for key, entry in entries.items()}
                                 for section, entries in raw["native"].items()}}
    loaded = load_mission_package(document, mode="sim", allow_assumed_sim=long_range or corridor,
                                  assumed_sim_max_distance_m=envelope, assumed_sim_corridor=bounds)
    if enabled:
        image_id = _verify_mission_first_transport(collector_plan, site)
        state["mission_first_policy"] = SITLMissionFirstPolicy(
            profile_id=mission_first_profile,
            policy=Policy(frozenset(Code(code) for code in raw["mission_first"]["continue_gaps"])),
            template_sha256=state["sha256"], base_mission_sha256=base_digest,
            scope_sha256=scope, site_bounds_sha256=canonical_sha256(site_bounds),
            world_sha256=site.world_sha256, dem_sha256=site.terrain.source_sha256,
            airframe_profile_sha256=assumptions.PROFILE_SHA, image_id=image_id,
            run_nonce=secrets.token_hex(32), _seal=_MISSION_FIRST_SEAL,
        )
    return loaded, assumed_bounds, state


def _verified_site_bounds(path, site):
    return x1_site_evidence.verify_site_bounds(
        path, world_path=site.world_sdf, world_sha256=site.world_sha256,
        dem_sha256=site.terrain.source_sha256,
        models_root=os.environ.get(x1_site_evidence.MODELS_ENV, "").strip(),
        rtf_model_root=os.environ.get("MULTIDETECT_RTF_MODEL_ROOT", "").strip(),
    )


def bounded_battery_reading(package, snapshot):
    """Derive the training-side bounded energy payload from the ticket snapshot.

    ``remaining_wh`` is the nominal SOC conversion. ``absolute_error_wh`` is a
    conservative additive bound: the SOC error in percentage points times the
    capacity, plus the consumption error already expressed in Wh. Subtract or
    add that bound for the lower or upper bound, respectively. Preserve the
    MAVLink capture time so ToolRunner can reject an expired observation.
    """
    telemetry = snapshot.get("telemetry")
    sample = telemetry.get("battery") if isinstance(telemetry, dict) else None
    if not isinstance(sample, dict) or sample.get("source") != "mavlink":
        return None
    pct, age, snapshot_ms = sample.get("pct"), sample.get("age_ms"), snapshot.get("t_ms")
    if (type(pct) is not int or not 0 <= pct <= 100
            or type(age) is not int or type(snapshot_ms) is not int or not 0 <= age <= snapshot_ms):
        return None
    document = package.document
    budget = document.get("budget")
    evidence = document.get("x1_live_evidence")
    battery = evidence.get("battery") if isinstance(evidence, dict) else None
    capacity = budget.get("battery_capacity_wh") if isinstance(budget, dict) else None
    if not isinstance(battery, dict):
        return None
    voltage = battery.get("max_voltage_v")
    soc_error = battery.get("soc_error_pct")
    consumption_error = battery.get("consumption_error_wh")
    if any(
        type(value) not in (int, float) or not math.isfinite(value) or value < 0
        for value in (capacity, voltage, soc_error, consumption_error)
    ) or capacity <= 0 or voltage <= 0:
        return None
    remaining_wh, absolute_error_wh = soc_energy_interval(pct, capacity, soc_error, consumption_error)
    stamp = snapshot_ms - age
    return BatteryReading(float(pct), stamp, remaining_wh, absolute_error_wh, stamp)


def demo_perception(package, profile, dem, steps, *, max_calls=3, fl17_cpu_decision=False, orin_emu_decision=False,
                    retask_cpu_decision=False, retask_deferred=False, retask_deferred_gpu=False,
                    host_prefetch_audit=None):
    """Publish readbacks and labelled SIM fixtures, never collector vehicle ports."""
    if retask_deferred_gpu and (retask_cpu_decision or retask_deferred or fl17_cpu_decision):
        raise ValueError("retask_deferred_gpu is mutually exclusive with CPU decision flags")
    from scripts.collect_sim_teacher_episodes import _gimbal_readback

    current = SimpleNamespace(route=None, gimbal=None, injected_target=None)
    home_ne = tuple(package.document["home"])
    home = dem.sample_local(*home_ne).elevation_m
    geometry = profile.camera.gimbal
    # Collector indices address the policy's command iterator, not lifecycle steps.
    route = tuple(step for step in steps if step.command is not None or step.primitive == "vtol_land")

    def publish(scenario, index, samples, hold, boot_ms, position_ok, perception=None):
        current.injected_target = injected_target_reading(perception)
        global_row = samples.get("GLOBAL_POSITION_INT")
        stamp = global_row.get("time_boot_ms") if global_row else None
        live_position = (position_ok is True and not scenario.native_active and type(stamp) is int
                         and type(boot_ms) is int and 0 < stamp <= boot_ms <= stamp + 1_000)
        try:
            point = scenario._motion_position(global_row) if live_position else None
        except ValueError:
            point = None
        installed = scenario.retask_remaining_at(index) if getattr(scenario, "retask_end", None) is not None else None
        active_route, active_index = (installed, 0) if installed is not None else (route, index)
        current.route = (RouteReading(global_row["receive_monotonic_ns"] // 1_000_000, active_route, active_index,
                                      (point[0] - home_ne[0], point[1] - home_ne[1], home - point[2]),
                                      (*home_ne, home), AGL_MIN_M)
                         if point is not None and 0 <= active_index < len(active_route) else None)
        current.gimbal = None
        sample = hold.session.latest_attitude if hold is not None else None
        if sample is None:
            return
        status, received_ns = sample
        stamp = status.get("time_boot_ms") if isinstance(status, dict) else getattr(status, "time_boot_ms", None)
        if (type(received_ns) is not int or type(boot_ms) is not int
                or type(stamp) is not int or not 0 < stamp <= boot_ms <= stamp + 1_000):
            return
        # Shared readback aligns vehicle pose to the gimbal device time. It does not poll or command.
        readback = _gimbal_readback(hold.reader, status, hold.target,
                                    yaw_correction_deg=hold.yaw_correction_deg,
                                    gazebo_body_joints=hold.gazebo_body_joints)
        current.gimbal = GimbalReading(received_ns // 1_000_000, readback, geometry.get("angle_range_deg"))

    tool_timing = {}
    if fl17_cpu_decision:
        from multidetect.autonomy.x1_sitl_policy import FL17_CPU_DECISION_MS

        tool_timing = {"total_ms": FL17_CPU_DECISION_MS, "fl17_cpu_decision": True}
    if orin_emu_decision:
        from multidetect.autonomy.x1_sitl_policy import ORIN_EMU_DECISION_MS

        tool_timing = {"total_ms": ORIN_EMU_DECISION_MS, "orin_emu_decision": True}
    if retask_cpu_decision or retask_deferred_gpu:
        from multidetect.autonomy.x1_sitl_policy import RETASK_CPU_DECISION_MS, RETASK_DEFERRED_DECISION_MS

        deferred = retask_deferred or retask_deferred_gpu
        tool_timing = {"total_ms": RETASK_DEFERRED_DECISION_MS if deferred else RETASK_CPU_DECISION_MS,
                       "retask_cpu_decision": True, **({"retask_deferred": True} if deferred else {})}
    return (ToolRunner(PerceptionSources(route=lambda: current.route, gimbal=lambda: current.gimbal,
                                         battery_from_snapshot=lambda state: bounded_battery_reading(package, state),
                                         dem=dem, profile=profile,
                                         injected_target=lambda: current.injected_target), max_calls=max_calls,
                       host_prefetch_audit=host_prefetch_audit, **tool_timing), publish)


def evidence_follow_backend(path, *, cadence=False):
    body = read_object(path)
    if set(body) != {"action", "params"} or body["action"] != "retask":
        raise ValueError("evidence-follow fixture must contain one retask")
    retask = recorded_decisions((body,))
    sent_retask = False

    def post(request):
        nonlocal sent_retask

        def continued():
            return recorded_decisions(({"action": "continue", "params": {}},))(request)

        state = request["state"]
        event_id = state["latest_event_id"] if cadence else request["event_id"]
        eligible = (not sent_retask and state["revision"] == 1
                    and (request.get("trigger") == "cadence") == cadence
                    and any(event["id"] == event_id and event["type"] == "target_found"
                            and event["source"] == "fault" for event in state["events"]))
        perception = request.get("perception", {})
        if not eligible or not perception:
            return continued()
        index = perception["call_index"]
        results = perception["results"]
        if any(not row["ok"] or row["source"] != "fault" for row in results):
            return continued()
        if index < 2:
            tool = ("look", "target_status")[index]
            if tool not in perception["tools"]:
                return continued()
            return json.dumps({"schema": TOOL_SCHEMA, "tool": tool, "args": {},
                               "request_id": request["request_id"], "call_index": index})
        look, target = results[0]["data"], results[1]["data"]
        if (look["captured_ms"] != target["captured_ms"] or look["track_id"] != target["track_id"]
                or not any(item["class"] == "survey_marker" for item in look["detections"])
                or target["visible"] is not True):
            return continued()
        sent_retask = True
        return retask(request)

    return post


def make_scenario(args, mission, steps, record):
    faults = mission.get("scenario_faults")
    cadence_s = getattr(args, "decision_cadence_s", 0)
    capability = (mission.get("assumed_sim") or {}).get("mission_first_policy")
    mc_battery = capability is not None and capability.profile_id in MC_BATTERY_FAULT_PCT
    fixture = getattr(args, "recorded_retask", None)
    retask_event = capability is not None and capability.profile_id == assumptions.RETASK_EVENT_PROFILE_ID
    if capability is not None and not (mc_battery or retask_event) and (
            not cadence_s or mission.get("nominal_mc") or (args.decision_port is None and fixture is None)):
        raise ValueError("mission-first requires a live corridor cadence decision backend")
    visible_wire = getattr(args, 'decision_wire_v2', False)
    session_wire_version = getattr(args, 'decision_session_wire_version', 1)
    if visible_wire and (capability is None or args.decision_port is None or fixture is not None
                         or session_wire_version != 2):
        raise ValueError('v2 requires the verified SITL policy and a v2 decision session')
    if mc_battery and (not visible_wire or cadence_s or not mission.get("nominal_mc") or not faults):
        raise ValueError(MC_BATTERY_BINDING_ERROR + ": event-only v2 MC decision backend required")
    if retask_event and (not visible_wire or cadence_s or mission.get("nominal_mc")
                         or tuple(f.kind for f in faults or ()) != ("target_found",)):
        raise ValueError(CORRIDOR_BINDING_ERROR + ": event-only v2 FW retask backend required")
    if not faults and not cadence_s:
        return None
    make_decision = motion_evidence = perception_tick = None
    if args.decision_port is not None or fixture is not None:
        audit_path = getattr(args, "decision_audit", None)
        audit_sink = None
        if audit_path is not None:
            lock = Lock()

            def audit_sink(row):
                with lock, audit_path.open("a", encoding="utf-8") as handle:
                    basis = getattr(args, "orin_emu_basis", None)
                    if basis is not None:
                        row = {**row, "orin_emu_basis": basis}
                    handle.write(json.dumps(row, allow_nan=False) + "\n")
        decision_sentence = getattr(args, "decision_sentence", None) or args.sentence
        fl17_cpu_decision = getattr(args, "fl17_cpu_decision", False)
        retask_cpu_decision = getattr(args, "retask_cpu_decision", False)
        retask_deferred = getattr(args, "retask_deferred", False)
        retask_deferred_gpu = getattr(args, "retask_deferred_gpu", False)
        if retask_deferred_gpu and (retask_cpu_decision or retask_deferred or fl17_cpu_decision):
            raise ValueError("--retask-deferred-gpu is mutually exclusive with CPU decision flags")
        orin_emu = getattr(args, "orin_emu", None)
        backend = (llama_decisions(args.decision_port, decision_sentence,
                                   **({} if orin_emu is None else {"orin_emu": orin_emu}),
                                   **({} if audit_sink is None else {"audit": audit_sink}),
                                   **({"wire_version": 2} if visible_wire else {}),
                                   **({"fl17_cpu_decision": True} if fl17_cpu_decision else {}),
                                   **({"retask_cpu_decision": True, "decision_device": "cpu"} if retask_cpu_decision else {}),
                                   **({"retask_deferred": True} if retask_deferred else {}),
                                   **({"retask_deferred_gpu": True} if retask_deferred_gpu else {}),
                                   **({"constrained_json": True} if getattr(args, "decision_constrained_json", False) else {}),
                                   **({"compact_output": True} if getattr(args, "decision_compact_output", False) else {}),
                                   **({"rq2t_prompt": args.rq2t_prompt} if hasattr(args, "rq2t_prompt") else {}))
                   if fixture is None
                   else evidence_follow_backend(fixture, cadence=bool(cadence_s)))
        profile = load_airframe_profile(PROFILE)
        package = mission["scenario_package"]
        if not mission.get("nominal_mc") or mc_battery:
            corridor_options = {"corridor": mission["corridor_lowering"]} if "corridor_lowering" in mission else {}
            scope = record["contingency_scenario"]["motion_scope_sha256"]
            assumed = mission.get("assumed_sim")
            if capability is not None:
                if (not matches_package(capability, package) or (not mc_battery and not corridor_options)
                        or hashlib.sha256(PROFILE.read_bytes()).hexdigest() != capability.airframe_profile_sha256
                        or capability.scope_sha256 != scope or capability.template_sha256 != assumed["sha256"]
                        or capability.dem_sha256 != mission["terrain"].source_sha256):
                    raise ValueError("mission-first motion evidence is not bound to this SITL route")
                corridor_options["mission_first_enabled"] = True
                if mc_battery:
                    corridor_options["mission_first_capability"] = capability
                provider = mission.get("visible_proof_provider")
                if visible_wire and provider is None and "visible_template_bytes" in mission:
                    from multidetect.sim_teacher.x1_visible_provider import SitlVisibleProvider

                    provider_options = {}
                    if fl17_cpu_decision:
                        from multidetect.sim_teacher.x1_sitl_electrical_counter import ENV

                        counter_path = os.environ.get(ENV)
                        if counter_path:
                            provider_options["electrical_bounds"] = assumptions.load_electrical_counter_bounds(
                                Path(counter_path), profile_id=capability.profile_id)
                    provider = SitlVisibleProvider(
                        capability, mission["visible_template_bytes"], PROFILE.read_bytes(),
                        terrain=mission["terrain"], revision=mission["scenario_revision"],
                        home=package.document["home"], pad=package.document["x1_live_evidence"]["landing_pad"],
                        truth_seed=(assumptions.MC_BATTERY_SEED if mc_battery else None),
                        truth_diagnostics=mc_battery,  # This provider is constructed only for wire v2.
                        **provider_options,
                    )
                if provider is not None:
                    corridor_options.update(visible_provider=provider,
                                            mission_first_capability=capability,
                                            visible_site_bounds=mission.get("visible_site_bounds"),
                                            visible_dynamics_sha256=mission.get("visible_dynamics_sha256"))
            motion_evidence = LiveContinueEvidence(package, profile, mission["terrain"], steps,
                                                   scope=scope, assumed_sim=assumed, **corridor_options)

        extra = {"decision_cadence_s": cadence_s, "audit": audit_sink,
                 "target_cadence_only": getattr(args, "target_cadence_only", False)}
        if fl17_cpu_decision:
            extra["fl17_cpu_decision"] = True
        if retask_cpu_decision:
            extra["retask_cpu_decision"] = True
            extra["decision_device"] = "cpu"
        if retask_deferred:
            extra["retask_deferred"] = True
        if retask_deferred_gpu:
            extra["retask_deferred_gpu"] = True
        if orin_emu is not None:
            extra["decision_device"] = backend.x1_decision_device
        if capability is not None:
            event_path = args.output / "mission-first-events.jsonl"
            with event_path.open("x", encoding="utf-8"):
                pass
            record["contingency_scenario"]["mission_first_events_path"] = str(event_path)

            def mission_first_event(row):
                line = json.dumps(row, allow_nan=False) + "\n"
                with event_path.open("a", encoding="utf-8") as handle:
                    if handle.write(line) != len(line):
                        raise OSError("incomplete mission-first audit write")
                    handle.flush()
                    os.fsync(handle.fileno())
                return True

            extra.update(mission_first_policy=capability, mission_first_event=mission_first_event)
            if visible_wire:
                # make_scenario is the pinned PX4 SITL collector, never a HIL/field entry.
                extra.update(visible_wire=True, sitl_transport=True)
            if retask_event:
                if motion_evidence is None or motion_evidence.visible_provider is None:
                    raise ValueError(CORRIDOR_BINDING_ERROR + ": retask visible provider required")
                extra["scoped_retask_task"] = decision_sentence
        if getattr(args, "perception_tools", False) or fixture is not None:
            tool_options = ({"max_calls": args.decision_tool_budget}
                            if getattr(args, "decision_tool_budget", None) is not None else {})
            if getattr(args, "decision_host_prefetch", False):
                if audit_sink is None or not retask_event or not visible_wire:
                    raise ValueError("host prefetch requires the scoped retask profile and decision audit")
                tool_options["host_prefetch_audit"] = audit_sink
            extra["tool_runner"], perception_tick = demo_perception(
                package, profile, mission["terrain"], steps,
                **({"fl17_cpu_decision": True} if fl17_cpu_decision else {}),
                **({"orin_emu_decision": True} if orin_emu is not None else {}),
                **({"retask_cpu_decision": True} if retask_cpu_decision else {}),
                **({"retask_deferred": True} if retask_deferred else {}),
                **({"retask_deferred_gpu": True} if retask_deferred_gpu else {}), **tool_options)
        if fixture is not None and cadence_s:
            extra["recorded_cadence_followup"] = True

        build_proof = motion_evidence.build_proof if motion_evidence is not None else None
        if capability is not None:
            def build_proof(decision, frame):
                return motion_evidence.build_mission_first_proof(decision, frame, capability)

        def make_decision(gimbal, emit, episode_id, peer, native=None, replace_remaining=None):
            return DecisionTick(package, profile, backend, gimbal, emit,
                                run_id=episode_id, plan_digest=record["compiled_mission_sha256"],
                                revision=mission["scenario_revision"], peer=peer,
                                build_proof=build_proof,
                                native_port=native,
                                replace_remaining=replace_remaining, **extra)

    scenario_type = CollectorScenario
    if capability is not None and capability.profile_id == assumptions.MC_INSIDE_RETURN_PROFILE:
        from multidetect.sim_teacher.x1_return_inside import ReturnInsideScenario

        scenario_type = ReturnInsideScenario
    fence_options = {}
    if any(f.kind == "no_fly" for f in (faults or ())):
        dem = mission["terrain"]
        home = mission["geometry"].home
        fence_options = {"fence_steps": steps,
                         "fence_home_ne": dem.local_from_wgs84(home.latitude_deg, home.longitude_deg)}
    built = scenario_type(faults, clearance=forward_clearance(steps, mission["terrain"]),
                          make_decision=make_decision, terrain=mission["terrain"],
                          motion_evidence=motion_evidence, cadence_steps=steps if cadence_s or mc_battery else (),
                          perception_tick=perception_tick, **fence_options)
    if getattr(args, "goal_mode", False):
        home = mission["geometry"].home
        from multidetect.autonomy import goal_scenarios as gs

        scenario_name = getattr(args, "goal_scenario", None)
        goal_options = {"longphase_approval": getattr(args, "goal_longphase_approval", None),
                        "weather_scenario": scenario_name == "weather"}
        home_ne = mission["terrain"].local_from_wgs84(home.latitude_deg, home.longitude_deg)
        if getattr(args, "goal_decider", "scripted") == "compact":
            from multidetect.sim_teacher.x1_goal_model import make_post_goal

            built.attach_goal(compact_reply=make_post_goal(args.decision_port, orin_emu=getattr(args, "orin_emu", None),
                                                           record=lambda row: built.record(row),
                                                           context=lambda: (built.battery_pct(), built._goal_state.get("return_source"))),
                              config=gs.COMPACT_CONFIGS[scenario_name], replan=gs.no_candidate, home_ne=home_ne,
                              **goal_options)
        else:
            built.attach_goal(gs.DECIDERS.get(scenario_name), config=gs.CONFIGS.get(scenario_name) or None,
                              replan=gs.no_candidate if scenario_name else None, home_ne=home_ne, **goal_options)
    return built


def _restore_env(name, previous):
    if previous is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = previous


def fly(args, collector_plan, steps, mission, record, *, mc_hover_observer=None):
    from scripts import collect_sim_teacher_episodes as collector
    from scripts.realworld import collection_guard, x1_gpu, x1_resume
    from scripts.realworld.x1_lock import LOCK, demo_flight_lock
    from scripts.sitl_lock import SITL_LOCK_HELD_ENV, SitlLock, sitl_lock_context
    from scripts.run_simulator_docker import X1_WIND_AIRSPEED_ENV

    if Path(sys.executable).resolve() != Path(long_range.SITL_PYTHON).resolve():
        raise ValueError(f"live SITL must use {long_range.SITL_PYTHON}")
    if os.environ.get(SITL_LOCK_HELD_ENV) == "1":
        raise ValueError("run the X1 demo outside an inherited SITL lock")
    with demo_flight_lock(LOCK):
        assumed = mission.get("assumed_sim")
        fw_rtl = (assumed or {}).get("fw_rtl")
        requested_image = fw_rtl.image_id if fw_rtl is not None else IMAGE
        if mc_hover_observer is not None:
            # The diagnostic must launch by immutable ID, not by mutable tag.
            requested_image = collector_plan.image
        image_id = x1_resume.image_check(requested_image)
        if mc_hover_observer is not None and image_id != requested_image:
            raise ValueError("MC hover probe image mismatch")
        if assumed is not None and image_id != (fw_rtl.image_id if fw_rtl is not None else assumed["image_id"]):
            raise ValueError("ASSUMED_SIM immutable SITL image mismatch")
        x1_resume.flight_gate((args.slot,))
        with sitl_lock_context(SitlLock(label="x1-autonomy-demo", slots=8, slot=args.slot, retry_s=20.0),
                               wait=False):
            selection = x1_gpu.select(args.output / "GPU-PREFLIGHT.json", skip_leased=True)
            gpu, uuid = selection["gpu_index"], selection["gpu_uuid"]
            lock_root = Path(os.environ.get("RTF_MATRIX_GPU_LOCK_ROOT") or x1_gpu.GPU_LOCK_ROOT)
            lock_root.mkdir(parents=True, exist_ok=True)
            with (lock_root / f"{uuid}.lock").open("ab") as lease:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                record["gpu_admission"] = collection_guard.x1_start(
                    args.output, gpu, collection_guard.environment_settings(), uuid)
                plan = replace(collector_plan, image=image_id, requested_image=requested_image,
                               gpu_render=True, gpu_device=str(gpu), gpu_devices=(str(gpu),))
                with ExitStack() as stack:
                    scenario = make_scenario(args, mission, steps, record)
                    # Only this invocation's explicit flag can opt an X1 episode in.
                    plugin = getattr(args, "wind_airspeed_plugin", None)
                    stack.callback(_restore_env, X1_WIND_AIRSPEED_ENV,
                                   os.environ.pop(X1_WIND_AIRSPEED_ENV, None))
                    if scenario is not None and any(f.kind == "wind_step" for f in scenario.faults):
                        env_key = "MULTIDETECT_RTF_SERVER_CONFIG"
                        previous = os.environ.get(env_key)
                        source = Path(previous) if previous else ROOT / "simulation/gazebo/server-wide-area.config"
                        modified_config = args.output / "x1-wind-server.config"
                        wind_server_config(source, modified_config, wind_relative_airspeed=plugin is not None)
                        os.environ[env_key] = str(modified_config)
                        stack.callback(_restore_env, env_key, previous)
                        if plugin is not None:
                            os.environ[X1_WIND_AIRSPEED_ENV] = str(plugin)
                    stack.enter_context(long_range.collector_overrides(
                        collector, mission, x1_heading_deg=steps[1].required_mc_heading_deg))
                    record["flight"]["status"] = "started"
                    write_result(args.output / "result.json", record)
                    return collector.run_episode(plan, Path(plan.truth), 0, land_after_route=True,
                                                 policy_override=MissionPolicy(steps, args.gimbal_pitch_deg,
                                                                               nominal_mc=mission.get("nominal_mc", False)),
                                                 **({"mc_hover_observer": mc_hover_observer}
                                                    if mc_hover_observer is not None else {}),
                                                 **({"x1_scenario": scenario} if scenario is not None else {}))



def _mc_visible_gaps(markers):
    """Report actual outbound facts, not potential fields or a static gap placeholder."""
    from multidetect.autonomy.x1_visible_evidence import select_v2

    ticket = next(((i, row["request"]) for i, row in reversed(list(enumerate(markers)))
                   if row.get("message_type") == "scenario_decision_request"
                   and row.get("request", {}).get("wire_v") == 2), None)
    if ticket is None:
        return {"reason": "no_same_frame_visible_ticket", "distance_error_m": None,
                "battery_interval_wh": None, "recovery_paths": None, "pad_contact": None}
    i, request = ticket
    if select_v2(request).key is not None:
        return None  # Flight/actuation checks still independently gate the report.
    facts = request["recovery"]
    state = request["state"]
    key = [request["request_id"], request["event_id"], state["mission_id"], state["revision"]]
    digest = request["remaining_plan_sha256"]
    before = markers[:i]
    # Diagnostics bind even when v2 suppresses the source plan digest.
    ticket_sha = canonical_sha256({k: v for k, v in request.items() if k != "scenario_observation"})
    diagnostics = next((row for row in reversed(before)
                        if row.get("message_type") == "scenario_decision_evidence_gaps"
                        and row.get("request_sha256") == ticket_sha), {})
    # PR2b binds the source key to the projected digest. Do not join on ID alone.
    path = next((row for row in reversed(before) if row.get("message_type") == "scenario_visible_pr2b"
                 and list((row.get("request_key") or ())[:4]) == key
                 and digest is not None and digest in
                 (row.get("native_route_sha256"), row.get("installed_suffix_sha256"))), {})
    source_key = list(path["request_key"]) if path else [*key, digest]
    pr2a = next((row for row in reversed(before) if row.get("message_type") == "scenario_visible_pr2a"
                 and list(row.get("request_key") or ()) == source_key
                 and (not path or (row.get("frame") or {}).get("frame_id") == path.get("frame_id"))), {})
    return {"reason": "oracle_abstained",
            "distance_error_m": diagnostics.get("distance_error_m", pr2a.get("distance_error_m")),
            "position_truth_status": diagnostics.get("position_truth_status", pr2a.get("position_truth_status")),
            "position_truth_sha256": diagnostics.get("position_truth_sha256", pr2a.get("position_truth_sha256")),
            "battery_interval_wh": facts.get("b"),
            "recovery_paths": {k: facts[k] for k in "cln" if k in facts} or None,
            "pad_contact": True if facts.get("n", [0])[-1] & 128 else None,
            "hard_clock": facts.get("h"), "uncontrolled_flight": facts.get("u"),
            "battery_reason": diagnostics.get("battery_reason", pr2a.get("battery_reason")),
            **({"omissions": diagnostics["omissions"], "producer_gaps": diagnostics["producer_gaps"]}
               if diagnostics else {}),
            **{key: diagnostics[key] for key in ("position_truth_poll", "mc_phase_inputs") if key in diagnostics}}


def _electrical_counter_summary(mavlink):
    name = "scenario_sitl_electrical_counter"
    periodic = []
    tickets = []
    for row in mavlink:
        if row.get("message_type") == name and row.get("basis") == "ASSUMED_SIM" and row.get("scope") == "SITL-only":
            periodic.append(row)
        elif row.get("message_type") == "scenario_decision_evidence_gaps":
            counter = row.get(name)
            frame_id = row.get("frame_id")
            if (counter and counter.get("basis") == "ASSUMED_SIM" and counter.get("scope") == "SITL-only"
                    and type(frame_id) is str and counter.get("frame_id") == frame_id and row.get("request_sha256")):
                tickets.append({**counter, "request_sha256": row["request_sha256"]})
    if not periodic and not tickets:
        return None

    def summarize(row):
        counter = row.get("counter") or {}
        frame, arm, uncovered = row.get("frame_hrt_us"), counter.get("arm_us"), counter.get("uncovered_us")
        covered_fraction = None
        if all(type(value) is int for value in (frame, arm, uncovered)) and 0 <= uncovered <= frame - arm and frame > arm:
            covered_fraction = (frame - arm - uncovered) / (frame - arm)
        return {**row, "coverage_fraction": covered_fraction}

    counts = {}
    for row in periodic:
        status = row["status"]
        counts[status] = counts.get(status, 0) + 1
    latest_bound = next((row for row in reversed(periodic) if row["status"] == "bound"), None)
    return {"basis": "ASSUMED_SIM", "scope": "SITL-only", "periodic_status_counts": counts,
            "latest_periodic_bound": summarize(latest_bound) if latest_bound is not None else None,
            "tickets": [summarize(row) for row in tickets]}


def finish_flight(episode, steps, record):
    from scripts.smoke_airframe_flight import _jsonl, _mav_value

    metadata = read_object(episode / "episode.json")
    expected = (metadata.get("horizon_stabilization") or {}).get("expected_after_failsafe")
    if expected is not None:
        record["flight"]["expected_after_failsafe"] = expected
    nominal_mc = record.get("nominal_mc", False)
    mavlink = _jsonl(episode / "mavlink.jsonl") or _jsonl(episode / "mavlink.jsonl.gz")
    scenario = record.get("contingency_scenario", {})
    if "contingency_scenario" in record and (electrical := _electrical_counter_summary(mavlink)) is not None:
        scenario["scenario_sitl_electrical_counter"] = electrical
    # Retain the outbound evidence even when the independent gate rejects the run.
    if "visible_evidence_gaps" in scenario:
        scenario["visible_evidence_gaps"] = _mc_visible_gaps(mavlink)
    event_path = scenario.get("mission_first_events_path")
    if scenario.get("mission_first_profile") is not None:
        from scripts.x1_mission_first_audit import passed as policy_passed
        from scripts.x1_mission_first_audit import summarize_receipts

        if event_path is None:
            raise ValueError("mission-first event log missing")
        with Path(event_path).open(encoding="utf-8") as handle:
            required_rows = list(map(strict_json_loads, handle))
        receipt_rows = [{**row, "kind": "receipt"} for row in mavlink
                        if row.get("message_type") == "scenario_decision_receipt"]
        profile_id = scenario["mission_first_profile"]
        mc_scope = assumptions.MC_BATTERY_SCOPES.get(profile_id)
        abstention_ids = None
        if mc_scope is not None and profile_id != MC_BATTERY_PROFILE_ID:
            from multidetect.autonomy.x1_visible_evidence import select_v2

            opened = {row["request"]["request_id"] for row in mavlink
                      if row.get("message_type") == "scenario_decision_request"
                      and row.get("request", {}).get("wire_v") == 2
                      and select_v2(row["request"]).key is None}
            abstention_ids = {row.get("request_id") for row in mavlink
                              if row.get("message_type") == "scenario_visible_pr3"
                              and "oracle" in row and row["oracle"] is None
                              and row.get("live_status") == "rejected"
                              and row.get("live_reason") == "visible_v2_candidate_mismatch"} & opened
        audit = summarize_receipts(
            receipt_rows, case_id=mc_scope.case_id if abstention_ids is not None else "corridor-dogleg",
            policy_enabled=True, events=required_rows, abstention_ids=abstention_ids,
        )
        scenario["mission_first_audit_result"] = audit
        if not policy_passed(audit):
            raise ValueError("mission-first event coverage or admission audit failed")
    rows = _jsonl(episode / "steps.jsonl")
    names = [step for step in steps if step.command is not None]
    replacements = [row for row in mavlink if row.get("message_type") == "scenario_plan_replaced"]
    prefix_rows = rows
    prefix_ok = True
    if replacements:
        index = replacements[0].get("step_index")
        prefix_rows = [row for row in rows if not row.get("labels", {}).get("x1_retask")]
        prefix_ok = (len(replacements) == 1 and type(index) is int and 0 <= index < len(names)
                     and len(prefix_rows) == index and prefix_rows == rows[:index])
    markers = [row for row in mavlink if row.get("message_type") in {
        "fixed_wing_takeoff_complete", "collector_landing_complete"}]
    observed = {}
    corridor_route = sum(step.primitive == "fw_goto_waypoint" for step in names) > 1
    corridor_waypoints = []
    for step, row in zip(names, prefix_rows):
        motion = row.get("labels", {}).get("motion")
        waited = row.get("ack", {}).get("motion_wait", {})
        expected = {"reposition": "arrived", "transition": "transitioned", "mc_reposition": "settled",
                    "mc_hold": "settled"}
        confirmed = (row.get("outcome", {}).get("status") == "success"
                     and motion == step.command.to_dict()
                     and waited.get("waited") == expected[step.command.kind]
                     and (step.primitive != "fw_goto_waypoint" or bool(waited.get("x1_passage"))))
        if nominal_mc:
            after = row.get("obs_after", {})
            altitude = (after.get("pose") or {}).get("alt_m")
            state = after.get("flight_state") or {}
            confirmed &= (state.get("vtol_state") == 3 and state.get("landed_state") == 2
                          and type(altitude) in (float, int) and math.isfinite(altitude)
                          and abs(altitude + step.command.target_ned[2]) <= 5)
        if corridor_route and step.primitive == "fw_goto_waypoint" and confirmed:
            corridor_waypoints.append(step.source_step_id)
        # A later passage must not overwrite an earlier failed passage.
        observed[step.primitive] = confirmed and (not corridor_route or observed.get(step.primitive, True))
        record["markers"].append({"primitive": step.primitive, "plan_step_id": step.source_step_id,
                                  "motion_wait": waited, "confirmed": confirmed})
    takeoff = any(r["message_type"] == "fixed_wing_takeoff_complete"
                  and (not nominal_mc or r.get("flight_state", {}).get("vtol_state") == 3) for r in markers)
    mc_only_confirmed = not nominal_mc or (metadata.get("vtol_hover_mission") is True and not any(
        str(row.get("message_type", "")).upper() == "EXTENDED_SYS_STATE" and _mav_value(row, "vtol_state") in {1, 2, 4}
        for row in mavlink))
    landed = any(r["message_type"] == "collector_landing_complete"
                 and r.get("flight_state", {}).get("landed_state") == 1
                 and r.get("flight_state", {}).get("vtol_state") == 3 for r in markers)
    positions = [tuple(_mav_value(row, axis) for axis in "xyz") for row in mavlink
                 if str(row.get("message_type", "")).upper() == "LOCAL_POSITION_NED"]
    positions = [p for p in positions if all(type(v) in (int, float) and math.isfinite(v) for v in p)]
    peak = max((math.dist(positions[0][:2], p[:2]) for p in positions), default=None)
    record["safety"]["observed"].update({
        "local_position_sample_count": len(positions), "max_horizontal_displacement_from_first_sample_m": peak,
    })
    record["markers"].extend(markers)
    if "contingency_scenario" in record:
        from collections import Counter

        scenario_rows = []
        quiet_rejected = Counter()
        summary_stamp_ns = None
        for row in mavlink:
            kind = str(row.get("message_type", ""))
            if not kind.startswith("scenario_"):
                continue
            if (event_path is None and kind == "scenario_decision_receipt" and row.get("trigger") == "cadence"
                    and row.get("action") == "continue" and row.get("status") == "rejected"
                    and row.get("reason") in QUIET_CADENCE_FLIGHT_STATE_REASONS):
                quiet_rejected[row["reason"]] += 1
                summary_stamp_ns = row.get("receive_monotonic_ns", summary_stamp_ns)
                continue
            if kind == "scenario_decision_cadence_summary":
                for reason, count in (row.get("by_reason") or {}).items():
                    if isinstance(reason, str) and type(count) is int and count > 0:
                        quiet_rejected[reason] += count
                summary_stamp_ns = row.get("receive_monotonic_ns", summary_stamp_ns)
                continue
            scenario_rows.append(row)
        if quiet_rejected:
            summary = {
                "message_type": "scenario_decision_cadence_summary",
                "quiet_continue_rejected_count": sum(quiet_rejected.values()),
                "by_reason": dict(quiet_rejected),
                "receive_monotonic_ns": summary_stamp_ns,
            }
            scenario_rows.append(summary)
            record["contingency_scenario"]["quiet_cadence_rejected_continue"] = {
                "count": summary["quiet_continue_rejected_count"],
                "by_reason": summary["by_reason"],
            }
        record["contingency_scenario"]["markers"] = scenario_rows
    native = _native_outcome(mavlink, markers, positions,
                             names[len(prefix_rows):] if not replacements else (), record)
    return_home = bool(observed.get("mc_return_to_home")) or bool(native and native["return_home"])
    waypoints = corridor_waypoints if corridor_route else [
        step.source_step_id for step in names
        if step.primitive in {"fw_goto_waypoint", "mc_goto_waypoint"} and observed.get(step.primitive)]
    record["flight"].update(episode=str(episode), takeoff=takeoff, waypoints_reached=waypoints,
                            return_home=return_home, landing=landed, steps=observed,
                            episode_status=metadata.get("status"), episode_failure=metadata.get("failure"))
    if takeoff and landed:
        stamps = {row["message_type"]: row.get("sim_time_s") for row in markers}
        start, end = (stamps.get(key) for key in ("fixed_wing_takeoff_complete", "collector_landing_complete"))
        if all(type(stamp) in (int, float) and math.isfinite(stamp) for stamp in (start, end)) and end >= start:
            record["flight"]["takeoff_complete_to_landing_sim_s"] = end - start
    if native is not None:
        record["flight"]["native_handoff"] = native
    goal_bound = next((row for row in reversed(mavlink) if row.get("message_type") == "goal_return_bound"), None)
    if goal_bound is not None:
        record["flight"]["longphase_return_bound"] = goal_bound
    goal_row = goal_acceptance_row(mavlink, positions, record)
    if goal_row is not None:
        record["flight"]["goal_acceptance"] = goal_row
    complete = (takeoff and landed and metadata.get("status") == "complete" and all(observed.values())
                and prefix_ok and mc_only_confirmed)
    if scenario.get("mission_first_profile") is not None:
        native_commands = [row for row in mavlink if row.get("message_type") == "scenario_native_command"]
        scenario["mission_first_observed_effects"] = {
            "native_sends": sum(row.get("sent_monotonic_ns") is not None for row in native_commands),
            "native_acks": sum(row.get("ack_result") is not None for row in native_commands),
            "native_readbacks_confirmed": sum(row.get("message_type") == "scenario_native_handoff"
                                              and row.get("status") == "confirmed" for row in mavlink),
            "plan_replacements": len(replacements), "mission_complete": complete,
            "return_home": return_home, "landed": landed,
        }
    if nominal_mc:
        record["flight"]["mc_only_confirmed"] = mc_only_confirmed
    if native is not None:
        # The admitted native action replaced the remaining compiled steps; PX4 flew them.
        return not replacements and complete and native["confirmed"] and native["landed_by_native"] and (
            native["action"] != "return" or native["return_home"])
    if replacements or record.get("contingency_scenario", {}).get("recorded_retask_sha256") is not None:
        from scripts.verify_x1_evidence_follow import verify_evidence_follow

        passed, evidence = verify_evidence_follow(mavlink, rows)
        record.setdefault("contingency_scenario", {})["evidence_follow"] = evidence
        record["flight"].update(return_home=passed, waypoints_reached=["approach"] if passed else [])
        return bool(passed and complete)
    return complete and len(rows) == len(names)


def _native_outcome(mavlink, markers, positions, superseded, record):
    """Summarize a native takeover. None when the route was never superseded."""
    supersessions = [row for row in mavlink if row.get("message_type") == "collector_route_superseded"]
    if not supersessions:
        return None
    handoffs = [row for row in mavlink if row.get("message_type") == "scenario_native_handoff"]
    last = handoffs[-1] if handoffs else {}
    landing = next((row for row in reversed(markers) if row["message_type"] == "collector_landing_complete"), {})
    pad_radius = None
    scenario = record.get("contingency_scenario", {})
    mc_battery = scenario.get("mission_first_profile") in MC_BATTERY_FAULT_PCT
    evidence = scenario.get("live_evidence", {})
    package_path = evidence.get("package_path")
    package = {}
    if package_path:
        try:
            package = read_object(Path(package_path))
        except (OSError, ValueError):
            if not mc_battery:
                raise
        pad = package.get("x1_live_evidence", {}).get("landing_pad") or {}
        pad_radius = pad.get("radius_m")
    offset = math.dist(positions[0][:2], positions[-1][:2]) if positions else None
    result = {"action": last.get("action"), "status": last.get("status"), "reason": last.get("reason"),
            "confirmed": last.get("status") == "confirmed",
            "landed_by_native": str(landing.get("method", "")).startswith("native_"),
            "landing_offset_from_first_sample_m": offset, "landing_pad_radius_m": pad_radius,
            "return_home": (last.get("action") == "return" and offset is not None
                            and type(pad_radius) in (int, float) and offset <= pad_radius),
            "superseded_steps": [step.primitive for step in superseded], "handoffs": handoffs}
    if mc_battery:
        from scripts.x1_touchdown_certification import certify_touchdown

        center, home_amsl = _mc_touchdown_datum(package, evidence)
        exited_gaps = [row["gap"] for row in mavlink if row.get("message_type") == "scenario_visible_truth_poll"
                       and row.get("event") == "exited" and row.get("gap")]
        poller_gap = ("mc_truth_insufficient_samples" if "mc_truth_insufficient_samples" in exited_gaps
                      else next(iter(exited_gaps), None))
        superseded_ns = supersessions[-1].get("receive_monotonic_ns")
        # Without the route boundary, an initial stationary pad sample could
        # be mistaken for contact after the native action.
        if not (type(superseded_ns) is int and superseded_ns > 0):
            poller_gap = poller_gap or "clock_not_shared"
        certification = certify_touchdown(
            (row for row in mavlink if row.get("message_type") == "scenario_visible_truth_sample"),
            (row for row in mavlink if row.get("message_type") == "EXTENDED_SYS_STATE"),
            pad_radius_m=pad_radius, home_amsl_m=home_amsl, pad_center_ne=center,
            poller_gap=poller_gap,
            not_before_received_us=superseded_ns // 1000 if type(superseded_ns) is int else None,
            raw_logs=_touchdown_raw_logs(),
        )
        state = certification["state"]
        result.update(touchdown_certification=certification, home_contact=certification["touchdown_sample"],
                      inside_home_pad={"certified": True, "failed": False, "unknown": None}[state],
                      return_home=(state == "certified" and result["action"] == "return"
                                   and result["confirmed"] and result["landed_by_native"]))
        if (scenario.get("mission_first_profile") == assumptions.MC_LONG_RETURN_PROFILE
                and result["confirmed"] and result["landed_by_native"]
                and certification["raw_logs"]["esc"]["path"]):
            from scripts.x1_mc_native_energy import audit_native_energy

            sent_ns = last.get("sent_monotonic_ns")
            counter_meta = next((row for row in reversed(mavlink)
                                 if row.get("message_type") == "scenario_sitl_electrical_counter"
                                 and row.get("status") == "bound" and type(sent_ns) is int
                                 and type(row.get("frame_received_us")) is int
                                 and row["frame_received_us"] * 1000 <= sent_ns), None)
            result["native_energy_audit"] = audit_native_energy(
                certification, [row for row in mavlink if row.get("message_type") == "scenario_visible_truth_sample"],
                action=result["action"], sent_ns=sent_ns, esc_log=certification["raw_logs"]["esc"],
                counter_meta=counter_meta,
            )
    summary = goal_summary_with_certification(mavlink, result.get("touchdown_certification"))
    if summary is not None:
        result["goal_summary"] = summary
    return result


GOAL_HOME_RADIUS_FALLBACK_M = 16.0


def orin_deadline_report(audit_path, standard_ms=3000):
    """orin-emu with the relaxed event deadline: how many model turns would also have fit the default 3 s.

    Uses the audited model-call latency of every ``turn_result`` row.  A turn that failed or was cut by the
    HTTP timeout counts as not within the standard deadline.
    """
    turns = []
    try:
        with Path(audit_path).open(encoding="utf-8") as handle:
            for line in handle:
                row = json.loads(line)
                if row.get("kind") == "turn_result":
                    ok = row.get("backend_error") is None and row.get("pacing_complete") is not False
                    turns.append((row.get("latency_ms"), ok))
    except (OSError, ValueError):
        return None
    within = sum(1 for latency, ok in turns if ok and type(latency) in (int, float) and latency <= standard_ms)
    from multidetect.autonomy.x1_sitl_policy import ORIN_EMU_DECISION_MS

    return {"orin_deadline_relaxed": True, "relaxed_event_deadline_ms": ORIN_EMU_DECISION_MS,
            "standard_deadline_ms": standard_ms, "turns": len(turns), "within_standard_deadline": within,
            "within_standard_ratio": (within / len(turns)) if turns else None,
            "max_latency_ms": max((latency for latency, _ in turns if type(latency) in (int, float)), default=None)}


def goal_acceptance_row(mavlink, positions, record):
    """--goal-mode verdict written after goal_summary: goal_complete after a confirmed landing, home proximity, who returned.

    landing_offset_m is the horizontal distance between the first and last LOCAL_POSITION_NED samples (the
    take-off pad to the PX4 touchdown position, the same quantity ``_native_outcome`` reports).  home_radius_m is
    the mission package's ``x1_live_evidence.landing_pad.radius_m``; without one, an ASSUMED 16 m fallback (labelled).
    """
    summary = next((r for r in reversed(mavlink) if r.get("message_type") == "goal_summary"), None)
    if summary is None:
        return None
    from multidetect.autonomy.goal_acceptance import evaluate_goal_flight

    # The Iowa goal cases' package has no landing_pad; 16 m is the landing_pad.radius_m the MC-battery Iowa package
    # uses for the same site and home.  It is an ASSUMED stand-in and is labelled as such in the row.
    radius, source = GOAL_HOME_RADIUS_FALLBACK_M, "ASSUMED fallback: 16 m, the Iowa MC-battery package landing_pad.radius_m (this package has none)"
    package_path = record.get("contingency_scenario", {}).get("live_evidence", {}).get("package_path")
    if package_path:
        try:
            pad = read_object(Path(package_path)).get("x1_live_evidence", {}).get("landing_pad") or {}
        except (OSError, ValueError):
            pad = {}
        if type(pad.get("radius_m")) in (int, float):
            radius, source = float(pad["radius_m"]), "mission package x1_live_evidence.landing_pad.radius_m"
    offset = math.dist(positions[0][:2], positions[-1][:2]) if positions else None
    return {"message_type": "goal_acceptance", **evaluate_goal_flight(
        summary, landing_offset_m=offset, home_radius_m=radius),
        "landing_offset_m": offset, "home_radius_m": radius, "home_radius_source": source,
        "landing_offset_source": "PX4 LOCAL_POSITION_NED, first sample to last sample"}


def goal_summary_with_certification(mavlink, certification):
    """--goal-mode report: goal_complete rests on PX4's landing, certification is reported beside it."""
    row = next((r for r in reversed(mavlink) if r.get("message_type") == "goal_summary"), None)
    if row is None:
        return None
    state = (certification or {}).get("state")
    return {**row, "touchdown_certified": {"certified": "certified", "failed": "false"}.get(state, "unknown")}


def _mc_touchdown_datum(package, evidence):
    """Recover the same pinned home audited before launch, in spawn-relative NED."""
    try:
        data = Path(evidence["assumed_bounds_path"]).read_bytes()
        if hashlib.sha256(data).hexdigest() != evidence["assumed_bounds_sha256"]:
            return None, None
        bounds = strict_json_loads(data, name="MC touchdown bounds")
        north, east, amsl = bounds["mc_battery"]["home_ne_amsl_m"]
        if package["x1_live_evidence"]["landing_pad"]["radius_m"] != bounds["landing_pad"]["value"]["radius_m"]:
            return None, None
        # Current MC profiles pin the home center to the SDF spawn/DEM origin.
        if package["home"] == [north, east] == [0.0, 0.0]:
            return (0.0, 0.0), amsl
    except (KeyError, OSError, TypeError, ValueError):
        pass
    return None, None


def _touchdown_raw_logs():
    """Record optional diagnostic provenance without using it to select contact."""
    logs = {}
    for kind, var in (("truth", "X1_TRUTH_RAW_LOG"), ("esc", "X1_ESC_RAW_LOG")):
        path = os.environ.get(var)
        sha256 = None
        if path:
            try:
                with Path(path).open("rb") as file:
                    sha256 = hashlib.file_digest(file, "sha256").hexdigest()
            except OSError:
                pass
        logs[kind] = {"path": path, "sha256": sha256}
    return logs


def run(args, *, post, launch=fly):
    args.output.mkdir(parents=True, exist_ok=False)
    started = time.monotonic()
    record = {"sentence": args.sentence, "world": args.world, "scenario": str(args.scenario),
              "plan_json": None, "mission_package_sha256": None, "validator": {"verdict": "pending"},
              "flight": {"status": "not_started", "takeoff": None, "waypoints_reached": [],
                         "return_home": None, "landing": None}, "safety": {}, "markers": []}
    result = args.output / "result.json"
    orin_emu = getattr(args, "orin_emu", None)
    if orin_emu is not None:
        from multidetect.autonomy.x1_sitl_policy import ORIN_EMU_DECISION_MS

        record.update(decision_device="orin-emu", **orin_emu.provenance(),
                      orin_deadline_relaxed=True, orin_event_deadline_ms=ORIN_EMU_DECISION_MS)
    if getattr(args, "orin_emu_basis", None) is not None:
        record.update(decision_device="orin-emu", orin_emu_basis=args.orin_emu_basis)
    try:
        faults = ()
        cadence_s = getattr(args, "decision_cadence_s", 0)
        scenario_path = getattr(args, "contingency_scenario", None)
        if scenario_path is not None:
            faults = load_schedule(scenario_path, args.inject_fault)
        if scenario_path is not None or cadence_s:
            record["contingency_scenario"] = {
                "path": str(scenario_path) if scenario_path is not None else None,
                "sha256": schedule_sha256(scenario_path) if scenario_path is not None else None,
                "clock": "PX4 LOCAL_POSITION_NED.time_boot_ms at first route tick",
                "faults": [asdict(fault) for fault in faults], "decision_port": args.decision_port,
            }
            if getattr(args, "fl17_cpu_decision", False):
                from multidetect.autonomy.x1_sitl_policy import FL17_CPU_DECISION_MS

                record["contingency_scenario"]["decision_timing"] = {
                    "basis": "ASSUMED_SIM", "mode": "fl17_cpu_decision", "event": "battery_drop",
                    "extended_action": "return", "ticket_and_tool_cap_ms": FL17_CPU_DECISION_MS,
                    "http_deadline_margin_ms": 250,
                }
            if getattr(args, "retask_cpu_decision", False):
                from multidetect.autonomy.x1_sitl_policy import RETASK_CPU_DECISION_MS

                record["contingency_scenario"]["decision_timing"] = {
                    "basis": "ASSUMED_SIM", "mode": "retask_cpu_decision", "decision_device": "cpu",
                    "event": "target_found", "extended_action": "retask",
                    "ticket_and_tool_cap_ms": RETASK_CPU_DECISION_MS,
                    "http_deadline_margin_ms": 250,
                }
                if getattr(args, "retask_deferred", False):
                    record["contingency_scenario"]["decision_timing"]["open_timing"] = deferred_open_timing(
                        retask_deferred_gpu=False, decision_device="cpu")
            elif getattr(args, "retask_deferred_gpu", False):
                from multidetect.autonomy.x1_sitl_policy import RETASK_DEFERRED_DECISION_MS

                device = "orin-emu" if orin_emu is not None else "gpu"
                record["contingency_scenario"]["decision_timing"] = {
                    "basis": "ASSUMED_SIM", "mode": "retask_deferred_gpu",
                    "decision_device": device,
                    "open_timing": deferred_open_timing(retask_deferred_gpu=True, decision_device=device),
                    "event": "target_found", "extended_action": "retask",
                    "ticket_and_tool_cap_ms": RETASK_DEFERRED_DECISION_MS,
                    "http_deadline_margin_ms": 250,
                }
            if cadence_s:
                record["contingency_scenario"]["decision_cadence_s"] = cadence_s
            if getattr(args, "perception_tools", False) or getattr(args, "recorded_retask", None) is not None:
                record["contingency_scenario"]["perception_tools"] = True
        plugin = getattr(args, "wind_airspeed_plugin", None)
        if plugin is not None:
            if not any(fault.kind == "wind_step" for fault in faults):
                raise ValueError("--wind-airspeed-plugin requires a selected wind_step fault")
            if not plugin.is_file():
                raise ValueError(f"--wind-airspeed-plugin is not a file: {plugin}")
            record["contingency_scenario"]["wind_airspeed_plugin"] = str(plugin)
        document = read_object(args.mission_package)
        if "plan" in document:
            raise X1PlanError("PRECOMPILED_PLAN", "demo input must not contain a precomputed plan")
        generate_evidence = getattr(args, "generate_live_evidence", False)
        assumed_path = getattr(args, "assumed_sim_bounds", None)
        fw_rtl_path = getattr(args, "fw_rtl_host_manifest", None)
        mission_first_profile = getattr(args, "mission_first_profile", None)
        retask_variant = getattr(args, "retask_variant", None)
        mc_battery = mission_first_profile in MC_BATTERY_FAULT_PCT
        retask_event = mission_first_profile == assumptions.RETASK_EVENT_PROFILE_ID
        if mission_first_profile is not None and (assumed_path is None or fw_rtl_path is not None):
            raise ValueError("mission-first requires its pinned ASSUMED_SIM template and image")
        if fw_rtl_path is not None and (
            assumed_path is None or tuple(f.kind for f in faults) not in {("wind_step",), ("target_found",)}
        ):
            raise ValueError("FW RTL host manifest requires a scoped ASSUMED_SIM wind_step or target_found scenario")
        envelope_max_distance = None
        corridor_options = {}
        if assumed_path is not None:
            if mc_battery:
                mc_scope = assumptions.MC_BATTERY_SCOPES[mission_first_profile]
                verified_assumed_mc_battery(assumed_path, mission_first_profile=mission_first_profile)
                if (not generate_evidence or cadence_s or plugin is not None
                        or not getattr(args, "decision_wire_v2", False)
                        or getattr(args, "decision_session_wire_version", 1) != 2
                        or args.decision_port is None
                        or not faults
                        or record["contingency_scenario"]["sha256"] != mc_scope.schedule_sha256
                        or schedule_sha256(args.mission_package) != mc_scope.package_sha256):
                    raise ValueError(MC_BATTERY_BINDING_ERROR + ": v2, package or schedule mismatch")
                require_unsigned_assumed_sim_corridor(document, True, mode="sim")
                record["contingency_scenario"].update(
                    basis="ASSUMED_SIM", mission_first_profile=mission_first_profile,
                    visible_evidence_gaps={
                        "reason": "no_same_frame_visible_ticket", "distance_error_m": None,
                        "battery_interval_wh": None, "recovery_paths": None, "pad_contact": None,
                    },
                )
            elif "assumed_sim_corridor" in read_object(assumed_path):
                envelope_max_distance, bounds = verified_assumed_corridor(
                    assumed_path, mission_first_profile=mission_first_profile, retask_variant=retask_variant,
                )
                corridor_options = {"assumed_sim_corridor": bounds}
            else:
                if mission_first_profile is not None:
                    raise ValueError(CORRIDOR_BINDING_ERROR)
                envelope_max_distance = verified_assumed_radius(assumed_path)
        if retask_event:
            retask_pins = assumptions.retask_event_pins(retask_variant)
            if (not generate_evidence or cadence_s or plugin is not None
                    or not getattr(args, "decision_wire_v2", False)
                    or getattr(args, "decision_session_wire_version", 1) != 2
                    or getattr(args, "nominal_mc", False) or args.decision_port is None
                    or not getattr(args, "perception_tools", False)
                    or getattr(args, "decision_tool_budget", None) != 2
                    or getattr(args, "decision_sentence", None) != AUTHORIZED_TASK
                    or tuple(f.kind for f in faults) != ("target_found",)
                    or record["contingency_scenario"]["sha256"] != retask_pins.schedule_sha256
                    or schedule_sha256(args.mission_package) != assumptions.RETASK_EVENT_PACKAGE_SHA256):
                raise ValueError(CORRIDOR_BINDING_ERROR + ": retask v2 task, package or schedule mismatch")
            record["contingency_scenario"].update(
                basis="ASSUMED_SIM", mission_first_profile=mission_first_profile,
                finding_source="fault_injection",
            )
            if retask_variant is not None:
                record["contingency_scenario"]["retask_variant"] = retask_variant
        if assumed_path is not None and not args.plan_only and (
                not generate_evidence or not getattr(args, "live_evidence_bounds", None)):
            raise ValueError("ASSUMED_SIM requires generation and verified site bounds")
        fixture = getattr(args, "recorded_retask", None)
        if fixture is not None:
            if assumed_path is None or tuple(f.kind for f in faults) != ("target_found",):
                raise ValueError("recorded retask requires the scoped ASSUMED_SIM target_found case")
            evidence_follow_backend(fixture)  # Validate the fixture before starting SITL.
        if assumed_path is not None and not args.plan_only and args.decision_port is None and fixture is None:
            raise ValueError("ASSUMED_SIM live runs require the Altair scenario decision backend")
        if generate_evidence and (not (faults or cadence_s) or "x1_live_evidence" in document):
            raise ValueError("--generate-live-evidence requires a decision scenario and a package without x1_live_evidence")
        package = load_mission_package({**document, "task_text": args.sentence}, mode="sim",
                                       allow_assumed_sim=assumed_path is not None,
                                       assumed_sim_max_distance_m=envelope_max_distance, **corridor_options)
        record["mission_package_sha256"] = canonical_sha256(package.document)
        nominal_mc = mc_battery or getattr(args, "nominal_mc", False)
        prepare_options = {}
        if nominal_mc:
            from scripts.x1_closed_loop_mc import compile_mc_plan

            if not mc_battery and (faults or assumed_path is not None or fixture is not None or not cadence_s):
                raise ValueError("nominal MC demo requires a cadence-only scenario")
            short_return = mission_first_profile in assumptions.MC_SHORT_RETURN_PROFILES
            plan, caps = compile_mc_plan(package, post, record, short_return=short_return)
            if short_return:
                prepare_options["mc_short_return"] = True
            record["nominal_mc"] = True
            prepare_options["nominal_mc"] = True
            if mission_first_profile == assumptions.MC_LONG_RETURN_PROFILE:
                prepare_options["mc_long_return"] = True
        else:
            plan, caps = compile_plan(package, post, record)
        # Intent and package checks above see the unmodified model response.
        # Everything downstream uses one canonical graph, including the
        # primitive source IDs and the decision audit's remaining-plan binding.
        plan = canonical_mission_plan(plan)
        record["canonical_plan"] = asdict(plan)
        site = load_site(args.world, args.scenario)
        collector_plan, steps, safety, mission = prepare(package, plan, caps, site, output=args.output,
                                                         slot=args.slot, **prepare_options)
        record["prepared"] = {"collector": asdict(collector_plan), "steps": [asdict(step) for step in steps],
                              "world_sdf": str(site.world_sdf), "world_sha256": site.world_sha256,
                              "dem_path": str(site.dem_path), "dem_sha256": site.terrain.source_sha256,
                              "slot": args.slot, "image": IMAGE}
        if faults or cadence_s:
            record["contingency_scenario"]["motion_scope_sha256"] = clearance_scope(
                steps, faults, profile_sha256=hashlib.sha256(PROFILE.read_bytes()).hexdigest(),
                world_sha256=site.world_sha256, image=IMAGE,
                wind_plugin_sha256=hashlib.sha256(plugin.read_bytes()).hexdigest() if plugin is not None else None,
            )
        if mc_battery:
            _verify_mc_battery_inputs(site, collector_plan, faults, schedule_path=scenario_path,
                                      mission_first_profile=mission_first_profile)
            if not matches_assumed_mc_battery_plan(
                scope=record["contingency_scenario"]["motion_scope_sha256"],
                base_digest=compiled_mission_digest(package, plan),
                mission_first_profile=mission_first_profile,
            ):
                raise ValueError(MC_BATTERY_BINDING_ERROR + ": compiled MC route mismatch")
        elif retask_event:
            if not matches_assumed_retask_event(
                faults=faults, scope=record["contingency_scenario"]["motion_scope_sha256"],
                base_digest=compiled_mission_digest(package, plan), schedule_path=scenario_path,
                retask_variant=retask_variant,
            ):
                raise ValueError(CORRIDOR_BINDING_ERROR + ": compiled retask dogleg mismatch")
        elif mission_first_profile is not None and (
            faults or not cadence_s or not generate_evidence
            or not matches_assumed_corridor_plan(
                fault=None, scope=record["contingency_scenario"]["motion_scope_sha256"],
                base_digest=compiled_mission_digest(package, plan),
            )
        ):
            raise ValueError("mission-first requires the pinned dogleg, live evidence and cadence")
        if generate_evidence:
            base_digest = compiled_mission_digest(package, plan)
            bounds_path = getattr(args, "live_evidence_bounds", None)
            bounds = None
            if bounds_path is not None and (mission_first_profile is None or args.plan_only):
                if bounds_path.name.endswith(x1_site_evidence.BOUNDS_SUFFIX):
                    bounds = _verified_site_bounds(bounds_path, site)
                else:
                    bounds = read_object(bounds_path)
            provenance = {}
            if assumed_path is not None and not args.plan_only:
                if not bounds_path.name.endswith(x1_site_evidence.BOUNDS_SUFFIX):
                    raise ValueError("ASSUMED_SIM requires verified .site-bounds.json geometry")
                package, bounds, assumed = load_assumed_sim(
                    assumed_path, package=package, site=site, collector_plan=collector_plan, faults=faults,
                    site_bounds=bounds, scope=record["contingency_scenario"]["motion_scope_sha256"],
                    base_digest=base_digest, mission_first_profile=mission_first_profile,
                    allow_assumed_sim=True, site_bounds_path=bounds_path, plan=plan, steps=steps,
                    schedule_path=scenario_path, retask_variant=retask_variant,
                )
                if fw_rtl_path is not None and mission.get("corridor_lowering") is not None:
                    try:
                        fw_raw = fw_rtl_path.read_bytes()
                        fw_rtl = FwRtlBounds.from_host_manifest(strict_json_loads(fw_raw, name=str(fw_rtl_path)))
                        validation = fw_rtl_path.with_suffix(".validation.json")
                        validation_raw = validation.read_bytes()
                        scope = record["contingency_scenario"]["motion_scope_sha256"]
                        if (not fw_rtl.valid_for(scope, load_airframe_profile(PROFILE), corridor=True)
                                or fw_rtl.image_id == assumed["image_id"]
                                or any(assumed["parameters"].get(k, v) != v for k, v in fw_rtl.params.items())
                                or not fw_rtl.reviewed_corridor(validation_raw, assumed_sha256=assumed["sha256"])):
                            raise ValueError("missing applicable reviewed corridor RTL v2 evidence")
                    except (OSError, ValueError) as exc:
                        record["contingency_scenario"]["fw_rtl_corridor_refusal"] = str(exc)
                    else:
                        assumed.update(fw_rtl=fw_rtl, fw_rtl_review=validation_raw)
                        record["contingency_scenario"]["fw_rtl_host_manifest"] = {
                            "sha256": hashlib.sha256(fw_raw).hexdigest(), "px4_commit": fw_rtl.px4_commit,
                            "path": str(fw_rtl_path.resolve()), "image_id": fw_rtl.image_id,
                            "validation_sha256": fw_rtl.validation_sha256, "validation_path": str(validation.resolve()),
                        }
                elif fw_rtl_path is not None:
                    fw_raw = fw_rtl_path.read_bytes()
                    fw_rtl = FwRtlBounds.from_host_manifest(strict_json_loads(fw_raw.decode("utf-8"), name=str(fw_rtl_path)))
                    scope = record["contingency_scenario"]["motion_scope_sha256"]
                    if (not fw_rtl.valid_for(scope, load_airframe_profile(PROFILE))
                            or fw_rtl.image_id == assumed["image_id"]
                            or any(assumed["parameters"].get(k, v) != v for k, v in fw_rtl.params.items())):
                        raise ValueError("FW RTL needs a separately reviewed image, matching scope, profile and native pins")
                    validation = fw_rtl_path.with_suffix(".validation.json")
                    validation_raw = validation.read_bytes()
                    if hashlib.sha256(validation_raw).hexdigest() != fw_rtl.validation_sha256:
                        raise ValueError("FW RTL validation record hash mismatch")
                    if not fw_rtl.matches_validation(strict_json_loads(validation_raw.decode("utf-8"), name=str(validation))):
                        raise ValueError("FW RTL validation record does not match the reviewed scope and airspeed pins")
                    assumed["fw_rtl"] = fw_rtl
                    record["contingency_scenario"]["fw_rtl_host_manifest"] = {
                        "sha256": hashlib.sha256(fw_raw).hexdigest(), "px4_commit": fw_rtl.px4_commit,
                        "path": str(fw_rtl_path.resolve()), "image_id": fw_rtl.image_id,
                        "validation_sha256": fw_rtl.validation_sha256, "validation_path": str(validation.resolve()),
                    }
                    # FW airspeed pins are already in assumed["parameters"]. Extra
                    # manifest-only parameters are measured, not changed. In
                    # particular do not alter the shared MC RTL return altitude.
                if assumed.get("pad_hold_s"):
                    collector_plan = replace(collector_plan, pad_hold_s=float(assumed["pad_hold_s"]))
                collector_plan = replace(collector_plan, extra_sim_params=(
                    *collector_plan.extra_sim_params,
                    *((key, str(value)) for key, value in assumed["parameters"].items()),
                ))
                if mc_battery:
                    collector_plan = replace(collector_plan, px4_profile=assumptions.MC_BATTERY_PX4_PROFILE)
                provenance = {"basis": assumptions.BASIS, "assumed_bounds_sha256": assumed["sha256"]}
                record["contingency_scenario"]["live_evidence"] = {
                    **provenance, "assumed_bounds_path": str(assumed_path),
                    "expected_image_id": (assumed["fw_rtl"].image_id if "fw_rtl" in assumed else assumed["image_id"]),
                    "battery_parameters": assumed["parameters"],
                }
                record["prepared"]["collector"] = asdict(collector_plan)
            evidence, missing = build_live_evidence(
                package, terrain=site.terrain,
                scope_sha256=record["contingency_scenario"]["motion_scope_sha256"],
                base_mission_sha256=base_digest,
                surveyed_bounds=bounds, corridor=mission.get("corridor_lowering"), mc_battery=mc_battery,
            )
            if assumed_path is not None and not args.plan_only and missing:
                raise ValueError(f"incomplete ASSUMED_SIM evidence: {', '.join(missing)}")
            evidence.update(provenance)
            package = load_mission_package({**package.document, "x1_live_evidence": evidence}, mode="sim",
                                           allow_assumed_sim=assumed_path is not None,
                                           assumed_sim_max_distance_m=envelope_max_distance, **corridor_options)
            if assumed_path is not None and not args.plan_only:
                mission["assumed_sim"] = assumed
                if mission_first_profile is not None:
                    capability = assumed["mission_first_policy"]
                    mission["visible_site_bounds"] = {k: bounds[k] for k in (
                        "scope_sha256", "dem_sha256", "base_mission_sha256", "obstacle_coverage", "obstacles")}
                    record["contingency_scenario"]["mission_first_profile"] = capability.profile_id
                    if getattr(args, "decision_wire_v2", False):
                        mission["visible_template_bytes"] = assumed_path.read_bytes()
            generated_path = args.output / "mission-package.json"
            write_result(generated_path, package.document)
            record["mission_package_sha256"] = canonical_sha256(package.document)
            record["contingency_scenario"].setdefault("live_evidence", {}).update({
                "package_path": str(generated_path), "base_mission_sha256": base_digest,
                "host_bounds_path": str(bounds_path) if bounds_path is not None else None,
                "present_fields": sorted(evidence), "missing_fields": missing,
            })
        record["safety"]["planned"] = safety
        record["validator"]["verdict"] = "accepted"
        record["markers"].append({"phase": "mission_prepared"})
        record["compiled_mission_sha256"] = compiled_mission_digest(package, plan)
        if args.plan_only:
            record["flight"]["status"] = "plan_only"
            return 0
        if fixture is not None:
            record["contingency_scenario"]["recorded_retask_sha256"] = hashlib.sha256(fixture.read_bytes()).hexdigest()
        if faults or cadence_s:
            mission.update(scenario_faults=faults, scenario_package=package, scenario_revision=plan.plan_version)
        record["safety"]["observed"] = mission["observed_margins"]
        try:
            episode = launch(args, collector_plan, steps, mission, record)
        except (ValueError, OSError, RuntimeError):
            episodes = list((args.output / "flight").rglob("episode.json"))
            if len(episodes) == 1:
                try:
                    finish_flight(episodes[0].parent, steps, record)
                except (ValueError, OSError, RuntimeError) as evidence_error:
                    record["flight"]["evidence_error"] = str(evidence_error)
            raise
        passed = finish_flight(episode, steps, record)
        if getattr(args, "orin_emu_basis", None) is not None:
            goal_summary = (record["flight"].get("native_handoff") or {}).get("goal_summary")
            if goal_summary is not None:
                goal_summary["orin_emu_basis"] = args.orin_emu_basis
        record["flight"]["status"] = "pass" if passed else "fail"
        if getattr(args, "orin_emu", None) is not None and getattr(args, "decision_audit", None) is not None:
            record["orin_decision_deadline"] = orin_deadline_report(args.decision_audit)
        acceptance = record["flight"].get("goal_acceptance")
        if acceptance is not None:
            with (args.output / "goal_acceptance.jsonl").open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(acceptance, ensure_ascii=False, allow_nan=False) + "\n")
        return 0 if passed else 1
    except (ValueError, OSError, RuntimeError, KeyError, TypeError) as exc:
        failure = {"code": getattr(exc, "code", type(exc).__name__), "reason": str(exc)}
        if isinstance(exc, long_range.OffboardWaypointPassageError):
            failure["passage_failure"] = exc.evidence
        if record["validator"]["verdict"] == "accepted":
            record["flight"].update(status="error", **failure)
        else:
            record["validator"].update(verdict="rejected", **failure)
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        record["elapsed_wall_s"] = round(time.monotonic() - started, 3)
        write_result(result, record)
        print(result)


def main(argv=None, *, shared_post=None, orin_emu=None, orin_emu_goal_case=None, rq2t_prompt=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sentence", required=True)
    parser.add_argument("--decision-sentence", metavar="TEXT",
                        help="contingency task text sent to Altair (default: --sentence)")
    parser.add_argument("--world", required=True, help="site name, e.g. rw_farm_iowa_w6km")
    parser.add_argument("--scenario", required=True, type=lambda p: Path(p).resolve())
    parser.add_argument("--contingency-scenario", type=Path, help="opt in to X1 fault schedule JSON")
    parser.add_argument("--inject-fault", action="append", choices=sorted(SUPPORTED), default=[],
                        help="select a SITL-supported fault from a mixed replay schedule (repeatable)")
    parser.add_argument("--wind-airspeed-plugin", type=lambda p: Path(p).resolve(), metavar="SO",
                        help="replace stock Gazebo AirSpeed for a selected wind_step (default: off)")
    parser.add_argument("--decision-port", type=int, metavar="PORT",
                        help="local onboard Altair llama-server port for live contingency requests")
    parser.add_argument('--decision-wire-v2', action='store_true', help='opt in to SITL-only recovery wire')
    parser.add_argument('--decision-session-wire-version', type=int, choices=(1, 2), default=1,
                        help='trusted capability of the checkpoint served by --decision-port (FL13: 1)')
    parser.add_argument("--fl17-cpu-decision", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--retask-cpu-decision", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--retask-deferred", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--retask-deferred-gpu", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--decision-compact-output", action="store_true", default=argparse.SUPPRESS,
                        help="Use the compact X1 model output profile (SITL).")
    parser.add_argument("--decision-constrained-json", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--decision-audit", type=Path, help="append exact decision turns and receipts to JSONL")
    parser.add_argument("--decision-host-prefetch", action="store_true",
                        help="SITL-only: fetch both scoped retask readings before the model turn")
    parser.add_argument("--decision-tool-budget", type=int, choices=range(4),
                        help="cap perception calls without extending the decision deadline")
    parser.add_argument("--decision-cadence-s", type=float, default=0, metavar="SECONDS",
                        help="steady-cruise interval in host seconds, halved outside cruise (0 disables)")
    parser.add_argument("--mission-package", required=True, type=Path, help="site references and constraints, without a plan")
    parser.add_argument("--generate-live-evidence", action="store_true",
                        help="attach scenario-bound SIM evidence and save the generated package (default: off)")
    parser.add_argument("--assumed-sim-bounds", type=Path, help="Iowa SIM-only assumption template")
    parser.add_argument(MISSION_FIRST_FLAG, choices=(assumptions.MISSION_FIRST_PROFILE_ID, assumptions.RETASK_EVENT_PROFILE_ID,
                                                     *assumptions.MC_BATTERY_SCOPES),
                        help="use the named mission-first SITL template (default: off)")
    parser.add_argument("--fw-rtl-host-manifest", type=Path,
                        help="opt in to separate reviewed FW RTL SITL image/bounds and sibling .validation.json")
    parser.add_argument("--live-evidence-bounds", type=Path, metavar="JSON",
                        help="local host-verified hard bounds for the compiled mission")
    parser.add_argument("--output", required=True, type=lambda p: Path(p).resolve(), help="fresh result directory")
    parser.add_argument("--recorded-retask", type=Path, help="recorded retask for the scoped SIM evidence-follow scenario")
    planner = parser.add_mutually_exclusive_group(required=True)
    planner.add_argument("--recorded-output", type=Path, help="recorded raw planner output (plan-only)")
    planner.add_argument("--checkpoint", type=Path, help="merged, text-only planner GGUF")
    parser.add_argument("--llama-server", type=Path)
    parser.add_argument("--planner-device", default="cpu")
    parser.add_argument("--planner-port", type=int, default=9957)
    parser.add_argument("--planner-timeout-s", type=float, default=180.0)
    parser.add_argument("--slot", type=int, choices=SLOTS, default=7)
    parser.add_argument("--gimbal-pitch-deg", type=float, default=-56.0)
    parser.add_argument("--perception-tools", action="store_true", help="opt in to Altair read-only decision tools")
    parser.add_argument("--target-cadence-only", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--nominal-mc", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--goal-mode", action="store_true",
                        help="observe the flight through GoalHost; goal_complete only after confirmed landing")
    parser.add_argument("--goal-longphase-approval", nargs=2, metavar=("PATH", "FILE_SHA256"),
                        help="with --goal-mode: external still-air long-phase approval and its trusted file SHA-256")
    parser.add_argument("--goal-scenario", choices=("weather", "occlusion", "nofly"),
                        help="with --goal-mode: scenario decider for acceptance flights (default: return only)")
    parser.add_argument("--goal-decider", choices=("scripted", "compact"), default="scripted",
                        help="with --goal-scenario: scripted deciders (default) or one compact Altair wait/degrade turn per goal decision")
    parser.add_argument("--plan-only", "--dry-run", action="store_true")
    parser.add_argument("--retask-variant", choices=assumptions.RETASK_EVENT_VARIANTS, metavar="NN",
                        help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if rq2t_prompt is not None:
        if orin_emu_goal_case is None or not getattr(args, "decision_compact_output", False):
            parser.error("RQ2T requires a suite-owned Orin goal case and compact decision output")
        args.rq2t_prompt = rq2t_prompt
    if orin_emu is not None:
        if (shared_post is None or args.decision_port is None or args.decision_port != args.planner_port
                or args.recorded_retask is not None):
            parser.error("orin-emu requires the suite-owned CUDA server")
        if orin_emu_goal_case is None:
            if args.assumed_sim_bounds is None or not args.retask_deferred_gpu:
                parser.error("orin-emu requires the suite-owned ASSUMED_SIM CUDA server")
        else:
            from multidetect.sim_teacher.x1_orin_emu import UNBOUND_GOAL_BASIS, UNBOUND_GOAL_CASES

            if (not getattr(args, "goal_mode", False) or orin_emu_goal_case not in UNBOUND_GOAL_CASES
                    or args.goal_scenario != UNBOUND_GOAL_CASES[orin_emu_goal_case]
                    or args.inject_fault != [orin_emu_goal_case] or args.contingency_scenario is None
                    or args.checkpoint is None or args.assumed_sim_bounds is not None
                    or args.mission_first_profile is not None or args.fw_rtl_host_manifest is not None
                    or args.decision_wire_v2 or args.decision_session_wire_version != 1
                    or args.retask_deferred_gpu or args.retask_cpu_decision or args.retask_deferred
                    or args.fl17_cpu_decision or args.retask_variant is not None):
                parser.error("orin-emu goal scenario requires unbound, suite-owned goal-mode admission")
            args.orin_emu_basis = UNBOUND_GOAL_BASIS
        args.orin_emu = orin_emu
    if args.retask_variant is not None and args.mission_first_profile != assumptions.RETASK_EVENT_PROFILE_ID:
        parser.error("--retask-variant requires the evidence-follow-event-v2 profile")
    if not math.isfinite(args.decision_cadence_s) or args.decision_cadence_s < 0:
        parser.error("--decision-cadence-s must be finite and nonnegative")
    if args.decision_port is None and args.recorded_retask is None:
        if args.perception_tools:
            parser.error("--perception-tools requires --decision-port")
        if args.decision_cadence_s:
            parser.error("--decision-cadence-s requires --decision-port")
    if args.goal_decider == "compact" and not args.goal_scenario:
        parser.error("--goal-decider compact requires --goal-scenario")
    if args.goal_scenario and not args.goal_mode:
        parser.error("--goal-scenario requires --goal-mode")
    if args.goal_longphase_approval and not args.goal_mode:
        parser.error("--goal-longphase-approval requires --goal-mode")
    if args.inject_fault and args.contingency_scenario is None:
        parser.error("--inject-fault requires --contingency-scenario")
    if args.decision_port is not None and not (args.contingency_scenario or args.decision_cadence_s):
        parser.error("--decision-port requires --contingency-scenario or --decision-cadence-s")
    if args.live_evidence_bounds is not None and not args.generate_live_evidence:
        parser.error("--live-evidence-bounds requires --generate-live-evidence")
    if args.retask_cpu_decision and not (
        shared_post is not None and args.decision_port is not None and args.decision_wire_v2 and args.decision_session_wire_version == 2
        and args.mission_first_profile == assumptions.RETASK_EVENT_PROFILE_ID
        and args.perception_tools and args.decision_tool_budget == 2
        and list(args.inject_fault) == ["target_found"] and args.decision_cadence_s == 0
        and not args.fl17_cpu_decision
    ):
        parser.error("--retask-cpu-decision requires the evidence-follow-event-v2 wire-v2 SITL suite")
    if args.retask_deferred and not args.retask_cpu_decision:
        parser.error("--retask-deferred requires --retask-cpu-decision")
    if args.retask_deferred_gpu and (
        args.retask_cpu_decision or args.retask_deferred or args.fl17_cpu_decision
        or not (
            shared_post is not None and args.decision_port is not None
            and args.decision_wire_v2 and args.decision_session_wire_version == 2
            and args.mission_first_profile == assumptions.RETASK_EVENT_PROFILE_ID
            and args.perception_tools and args.decision_tool_budget == 2
            and list(args.inject_fault) == ["target_found"] and args.decision_cadence_s == 0
            and args.recorded_retask is None
        )
    ):
        parser.error("--retask-deferred-gpu requires the evidence-follow-event-v2 wire-v2 SITL suite "
                     "(mutually exclusive with --retask-cpu-decision and --retask-deferred)")
    if args.fl17_cpu_decision and not (
        shared_post is not None and args.decision_port is not None
        and args.decision_wire_v2 and args.decision_session_wire_version == 2
        and args.mission_first_profile in assumptions.MC_RETURN_57_PROFILES
        and args.perception_tools and args.decision_tool_budget == 1
        and list(args.inject_fault) == ["battery_drop"] and args.decision_cadence_s == 0
        and args.recorded_retask is None
    ):
        parser.error("--fl17-cpu-decision requires a scoped 57% return wire-v2 SITL suite")
    if args.decision_port is not None and not 1 <= args.decision_port <= 65535:
        parser.error("--decision-port must be between 1 and 65535")
    if args.decision_audit is not None and (args.decision_port is None or args.decision_audit.exists()):
        parser.error("--decision-audit requires --decision-port and a fresh JSONL path")
    if args.decision_host_prefetch and not (
        not args.plan_only and args.decision_audit is not None and args.decision_port is not None
        and args.decision_wire_v2 and args.decision_session_wire_version == 2
        and args.assumed_sim_bounds is not None and args.mission_first_profile == assumptions.RETASK_EVENT_PROFILE_ID
        and args.perception_tools and args.decision_tool_budget == 2 and args.inject_fault == ["target_found"]
        and args.decision_cadence_s == 0 and args.recorded_retask is None
    ):
        parser.error("--decision-host-prefetch requires live evidence-follow-event-v2 wire-v2 SITL, "
                     "two perception calls and --decision-audit")
    if args.target_cadence_only and not (shared_post is not None and args.decision_cadence_s
                                         and args.inject_fault == ["target_found"]):
        parser.error("--target-cadence-only requires the suite's cadence and target_found case")
    if args.nominal_mc and shared_post is None:
        parser.error("--nominal-mc is scoped to the X1 closed-loop suite")
    if args.decision_tool_budget is not None and not args.perception_tools:
        parser.error("--decision-tool-budget requires --perception-tools")
    if args.decision_port is not None and args.decision_port == args.planner_port and shared_post is None:
        parser.error("the standalone decision backend needs a port separate from --planner-port")
    if args.recorded_retask is not None and (args.decision_port is not None or args.checkpoint is not None
                                             or args.recorded_output is None):
        parser.error("--recorded-retask requires --recorded-output and excludes a live Altair backend")
    if args.recorded_output and not args.plan_only and args.recorded_retask is None:
        parser.error("recorded output requires --plan-only or --dry-run")
    if args.checkpoint and not (args.checkpoint.is_file() and args.llama_server and args.llama_server.is_file()):
        parser.error("checkpoint backend requires a local --checkpoint and --llama-server executable")
    if (not math.isfinite(args.planner_timeout_s) or args.planner_timeout_s <= 0
            or not math.isfinite(args.gimbal_pitch_deg) or not -90 <= args.gimbal_pitch_deg <= 0):
        parser.error("expected a positive timeout and gimbal pitch between -90 and 0 degrees")
    post = (recorded_backend(args.recorded_output) if args.recorded_output
            else shared_post if shared_post is not None else checkpoint_backend(args))
    try:
        return run(args, post=post)
    except FileExistsError as exc:
        parser.error(f"output directory already exists: {exc.filename}")


if __name__ == "__main__":
    raise SystemExit(main())
