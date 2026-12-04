#!/usr/bin/env python3
"""Validate the sealed evidence-follow-event-v2 launch graph and Iowa assets on CPU."""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path

from scripts import run_x1_closed_loop_suite as suite
from scripts import run_x1_autonomy_demo as demo
from scripts.realworld import x1_site_evidence
from scripts.run_simulator_docker import PX4_AIRFRAME_SET_ENV, px4_airframe_set, resolve_px4_profile


def preflight(args, case):
    """Run only the recorded launch compiler and the live loader's site check."""
    if case.id != suite.assumptions.RETASK_EVENT_CASE or not args.plan_only:
        raise ValueError("requires --plan-only --wire-v2 --case evidence-follow-event-v2")
    profile = resolve_px4_profile()
    if profile != "pinned" or os.environ.get(PX4_AIRFRAME_SET_ENV, "").strip():
        raise ValueError("evidence-follow-event-v2 uses the pinned PX4 profile and airframe set")
    assumptions = suite.assumptions
    retask_variant = getattr(args, "retask_variant", None)
    pins = assumptions.retask_event_pins(retask_variant)

    # Match the suite's world/model resolution without starting its Server or a collector.
    args.output.mkdir(parents=True, exist_ok=False)
    staged_world = args.output / "world"
    staged_world.mkdir(parents=True, exist_ok=False)
    world_name = f"{suite.WORLD}.sdf"
    shutil.copyfile(args.world_root / world_name, staged_world / world_name)
    os.environ["MULTIDETECT_RTF_WORLD_ROOT"] = str(staged_world)
    os.environ[x1_site_evidence.MODELS_ENV] = str(args.models_root)
    os.environ.pop("MULTIDETECT_RTF_MODEL_ROOT", None)
    worker_args = {key: str(value) if isinstance(value, Path) else value for key, value in vars(args).items()}
    spec = {"case": asdict(case), "args": worker_args, "slot": args.slots[0], "attempt_dir": args.output}
    rc = suite.run_worker(spec)
    if rc != 0:
        raise ValueError(f"recorded launch compiler exited {rc}; see {args.output / 'preflight/result.json'}")

    plan_path = args.output / "preflight/result.json"
    plan = suite.read_json(plan_path)
    site = demo.load_site(suite.SITE, suite.ROOT / suite.SCENARIO)
    bounds_path = args.output / "iowa.site-bounds.json"
    x1_site_evidence.write_bounds(bounds_path, plan, demo.read_object(args.site_inventory))
    bounds = demo._verified_site_bounds(bounds_path, site)
    if plan["prepared"]["collector"]["image"] != assumptions.IMAGE:
        raise ValueError("collector image differs from the retask pin")
    if (site.world_sha256, bounds["dem_sha256"], bounds["base_mission_sha256"], bounds["scope_sha256"]) != (
        assumptions.WORLD_SHA, assumptions.DEM_SHA, assumptions.RETASK_EVENT_BASE_SHA256,
        pins.motion_sha256,
    ):
        raise ValueError("world, DEM, compiled mission or motion scope differs from the retask pin")
    template = args.output / "mission-first-bounds.json"
    demo.verified_assumed_corridor(template, mission_first_profile=assumptions.RETASK_EVENT_PROFILE_ID,
                                  retask_variant=retask_variant)
    report = {
        "basis": "ASSUMED_SIM", "case": case.id, "status": "cpu_preflight_pass",
        "plan_result": str(plan_path), "site_bounds": str(bounds_path),
        "site_bounds_sha256": sha256(bounds_path.read_bytes()).hexdigest(),
        "template_sha256": sha256(template.read_bytes()).hexdigest(),
        "motion_scope_sha256": bounds["scope_sha256"],
        "base_mission_sha256": bounds["base_mission_sha256"],
        "expected_image": assumptions.IMAGE, "expected_image_id": assumptions.IMAGE_ID,
        "airframe_set": px4_airframe_set(profile), "runtime_evidence": "unobserved",
    }
    if retask_variant is not None:
        report.update(retask_variant=retask_variant, schedule_sha256=pins.schedule_sha256)
    return report


def main(argv=None):
    args, cases = suite.parse_args(argv)
    if args.list_cases:
        raise SystemExit("this entry point requires --plan-only; use the suite to list cases")
    try:
        if len(cases) != 1:
            raise ValueError("requires exactly one evidence-follow-event-v2 case")
        report = preflight(args, cases[0])
    except (KeyError, OSError, ValueError, RuntimeError) as exc:
        print(json.dumps({"basis": "ASSUMED_SIM", "status": "HOLD", "reason": str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
