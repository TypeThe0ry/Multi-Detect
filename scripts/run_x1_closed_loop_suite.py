#!/usr/bin/env python3
"""Run the Iowa X1 Altair pre-acceptance matrix against one local GGUF server."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from collections import Counter
from contextlib import nullcontext
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

from multidetect.autonomy.x1_retask_menu import AUTHORIZED_TASK  # noqa: E402
from multidetect.autonomy.x1_sitl_policy import MC_RETURN_57_CASES  # noqa: E402
from scripts import generate_x1_assumed_sim_bounds as assumptions  # noqa: E402
from scripts import x1_propulsion_lowpad as lowpad  # noqa: E402
from multidetect.sim_teacher import x1_orin_emu as orin  # noqa: E402
from multidetect.sim_teacher.x1_scenario import deferred_open_timing  # noqa: E402

SITE = "rw_farm_iowa_w6km"
WORLD = f"{SITE}__clear_noon"
SCENARIO = f"configs/scenarios/realworld/delta_tailsitter_gimbal_cam/{WORLD}.scenario.json"
INSTALL = Path("/data/projects/Multi-Detect-env/Multi-Detect")
LLAMA = INSTALL / "artifacts/cache/llama-cpp/b11552/llama-server"
ORIN_LLAMA = Path("/data/scratch/llama-b11998/build-cuda/bin/llama-server")
ORIN_PROFILE = ROOT / "configs/simulation/orin-emu-throughput-v1.json"
RQ2T_FILES = ("__init__.py", "compact_req_v2.py", "compact_req_v2t.py")
ARCHIVE = Path("/data/scratch/x1-scn-run")
ASSETS = Path("/data/datasets/multidetect-sim-assets/wide-collect/assets") / SITE
WORLD_ROOT = Path("/data/scratch/cx-wc-sampling/.tmp/x1-iowa-world")
ASSUMED = "configs/simulation/x1-assumed-sim-bounds-iowa.json"
EVIDENCE_FAULTS = "configs/simulation/x1-evidence-follow-faults-v1.json"
SENTENCE = "Fly over the yard at 85 m AGL, then return home and land."
EVIDENCE_FOLLOW_SENTENCE = AUTHORIZED_TASK
EARLY_MARKERS = ("x1_gpu_unavailable", "SITL slots busy", "existing wide-area flight on requested slots",
                 "x1_start_load_exceeded", "host one-minute load must be below",
                 "Resource temporarily unavailable", "requires 28 GiB",
                 # Gimbal horizon stabilization needs a fresh readback within 200 ms; under host load it
                 # can miss before takeoff, i.e. before any decision turn, so the case is simply retried.
                 "horizon stabilization did not settle")
SHARE_MARKERS = tuple(Path("/data/scratch") / f"x1-allow-{name}"
                      for name in ("training-share", "fluidx3d-share", "sunshine-compute"))
CLEANUP_S = 12
DIRECT_HTTP = build_opener(ProxyHandler({}))


@dataclass(frozen=True)
class Case:
    id: str
    phase: str
    expected: tuple[str, ...]
    cadence_s: float
    tool_budget: int
    expected_s: int
    budget_s: int
    fault: str | None = None
    schedule: str | None = None
    assumed: bool = False
    trigger: str = "event"
    sentence: str = SENTENCE
    mission_sentence: str | None = None
    return_home: bool = True
    nominal_mc: bool = False
    max_quiet_actions: int = 0
    gate_checks: tuple[str, ...] = ()
    assumed_bounds: str | None = None
    mission_package: str | None = None
    min_airborne_s: int = 0
    opt_in: bool = False

    def __post_init__(self):
        if self.assumed_bounds and not self.assumed:
            raise ValueError("custom ASSUMED_SIM bounds require an assumed SITL case")


LONG_RANGE_PACKAGE = "configs/simulation/x1-longrange-mission.json"
LONG_RANGE_BOUNDS = "configs/simulation/x1-assumed-sim-bounds-iowa-longrange.json"
LONG_RANGE_WIND = "configs/simulation/x1-longrange-wind-faults-v1.json"
LONG_RANGE_SENTENCE = (
    "Fly over the far north-east marker at 85 m AGL, then return home and land."
)

CORRIDOR_BOUNDS = "configs/simulation/x1-assumed-sim-bounds-iowa-corridor.json"
CORRIDOR_DOGLEG_PACKAGE = "configs/simulation/x1-corridor-dogleg-mission.json"
CORRIDOR_DOGLEG_SENTENCE = (
    "Fly southeast to the first beacon, then southwest to the second beacon, then fly a "
    "fixed-wing waypoint directly over home, all at 65 m AGL. After the home waypoint, "
    "transition to multicopter and land vertically at home."
)


RETASK_EVENT_BOUNDS = assumptions.RETASK_EVENT_BOUNDS
RETASK_EVENT_LAUNCH_PLAN = ROOT / "tests/fixtures/x1_evidence_follow_event_v2_launch_plan.json"


WIRE_V2_DEFAULT_CASES = ('mc-battery-drop', 'corridor-dogleg')
MC_BATTERY_VARIANT_CASES = tuple(case for case in assumptions.MC_BATTERY_CASE_PROFILES
                                if case not in {'mc-battery-drop', *MC_RETURN_57_CASES})
WIRE_V2_EXPLICIT_CASES = (*MC_BATTERY_VARIANT_CASES, *MC_RETURN_57_CASES, lowpad.CASE_ID,
                          assumptions.RETASK_EVENT_CASE)
WIRE_V2_CASES = (*WIRE_V2_DEFAULT_CASES, *WIRE_V2_EXPLICIT_CASES)
_MC_BATTERY_VARIANT_EXPECTED = {
    "mc-battery-drop-return-40": ("return",),
    "mc-battery-drop-return-40-near": ("return",),
    "mc-battery-drop-low-20": ("land-now",),
}


CASES = (
    Case("mc-hover-waypoint-return", "mc", ("continue",), 2, 0, 360, 900,
         sentence="Stay in multicopter mode. Hover over home at 85 m AGL, fly to the yard at 85 m AGL, "
                  "then return home and land without transitioning to fixed wing.", nominal_mc=True),
    Case("vtol-transect", "fw", ("continue",), 1, 0, 300, 900),
    Case("ramped-wind", "fw", ("continue",), 0, 2, 300, 900, "wind_step",
         str(ARCHIVE / "faults-fw-wind.json")),
    # "mc" is the fault/decision phase of the Iowa FW mission, not the nominal MC route.
    Case("mc-link-loss", "mc", ("return",), 0, 1, 300, 900, "link_loss",
         "configs/simulation/x1-native-handoff-faults-v1.json", assumed=True,
         gate_checks=("event_tool_first",)),
    Case("mc-battery-drop", "mc", ("return", "land-now"), 0, 1, 300, 900, "battery_drop",
         "configs/simulation/x1-mc-battery-faults-v1.json", assumed=True, return_home=False,
         gate_checks=("event_tool_first", "battery_structure")),
    Case("evidence-follow-event", "fw", ("retask",), 0, 3, 420, 1200, "target_found",
         EVIDENCE_FAULTS, assumed=True, sentence=EVIDENCE_FOLLOW_SENTENCE, mission_sentence=SENTENCE,
         gate_checks=("event_tool_first", "retask_structure", "retask_timing")),
    Case("evidence-follow-cadence", "fw", ("retask",), 1, 3, 420, 1200, "target_found",
         EVIDENCE_FAULTS, assumed=True, trigger="cadence", sentence=EVIDENCE_FOLLOW_SENTENCE,
         mission_sentence=SENTENCE, gate_checks=("retask_structure", "retask_timing")),
    Case("quiet-cadence", "steady", ("continue",), 4, 0, 300, 900,
         gate_checks=("unnecessary_actions",)),
    # Legacy single-waypoint experiments, kept for explicit replay.
    Case("long-range-transect", "fw", ("continue",), 10, 0, 840, 1800,
         sentence=LONG_RANGE_SENTENCE, assumed=True, assumed_bounds=LONG_RANGE_BOUNDS,
         mission_package=LONG_RANGE_PACKAGE, min_airborne_s=600, opt_in=True, gate_checks=("unnecessary_actions",)),
    Case("long-range-wind", "fw", ("continue",), 10, 0, 840, 1800, "wind_step",
         LONG_RANGE_WIND, sentence=LONG_RANGE_SENTENCE, assumed=True,
         assumed_bounds=LONG_RANGE_BOUNDS, mission_package=LONG_RANGE_PACKAGE,
         min_airborne_s=600, opt_in=True, gate_checks=("unnecessary_actions",)),
    Case("corridor-dogleg", "fw", ("continue",), 10, 0, 360, 900,
         sentence=CORRIDOR_DOGLEG_SENTENCE, assumed=True, assumed_bounds=CORRIDOR_BOUNDS,
         mission_package=CORRIDOR_DOGLEG_PACKAGE, opt_in=True,
         gate_checks=("unnecessary_actions",)),
    Case(assumptions.RETASK_EVENT_CASE, "fw", ("retask",), 0, 2, 420, 1200, "target_found",
         assumptions.RETASK_EVENT_SCHEDULE, assumed=True, opt_in=True,
         sentence=EVIDENCE_FOLLOW_SENTENCE, mission_sentence=CORRIDOR_DOGLEG_SENTENCE.replace("65 m", "80 m"),
         assumed_bounds=RETASK_EVENT_BOUNDS, mission_package=assumptions.RETASK_EVENT_PACKAGE,
         gate_checks=("event_tool_first",)),
    Case(lowpad.CASE_ID, "mc", ("land-now",), 0, 1, 300, 900, "propulsion_cutoff",
         str(lowpad.SCHEDULE.relative_to(ROOT)), assumed=True, opt_in=True),
    *(Case(scope.case_id, "mc", ("return",), 0, 1, 600, 1800, "battery_drop",
           scope.schedule, mission_package=scope.package, assumed=True, opt_in=True,
           sentence=(assumptions.MC_SHORT_RETURN_SENTENCE
                     if scope.case_id in (assumptions.MC_SHORT_RETURN_EARLY_CASE,
                                          assumptions.MC_INSIDE_RETURN_CASE) else SENTENCE))
      for scope in (assumptions.MC_BATTERY_SCOPES[assumptions.MC_BATTERY_CASE_PROFILES[case_id]]
                    for case_id in MC_RETURN_57_CASES)),
    *(Case(case_id, "mc", _MC_BATTERY_VARIANT_EXPECTED.get(case_id, ("hold",)),
           0, 1, 300, 900, "battery_drop",
           assumptions.MC_BATTERY_SCOPES[assumptions.MC_BATTERY_CASE_PROFILES[case_id]].schedule,
           sentence=assumptions.MC_BATTERY_SENTENCE,
           mission_package=assumptions.MC_BATTERY_SCOPES[assumptions.MC_BATTERY_CASE_PROFILES[case_id]].package,
           assumed=True, opt_in=True,
           return_home=_MC_BATTERY_VARIANT_EXPECTED.get(case_id) != ("land-now",))
      for case_id in MC_BATTERY_VARIANT_CASES),
)


def select_cases(names, *, include_opt_in=False):
    known = {case.id for case in CASES}
    if names and (set(names) - known or len(names) != len(set(names))):
        raise ValueError("case names must be known and unique")
    if names:
        return [case for case in CASES if case.id in names]
    return [case for case in CASES if include_opt_in or not case.opt_in]


def goal_orin_cases():
    return {fault: Case(fault, "fw", ("continue", "return"), 0, 0, 300, 900, fault,
                        str(ROOT / f"configs/simulation/x1-goal-{scenario}-faults-v1.json"), opt_in=True)
            for fault, scenario in orin.UNBOUND_GOAL_CASES.items()}


def is_unbound_goal_orin(args, case):
    return (
        args.get("goal_mode") and args.get("decision_device") == orin.DEVICE
        and type(args.get("cuda_device")) is int and args["cuda_device"] >= 0
        and args.get("case") == [case["id"]]
        and case["id"] in orin.UNBOUND_GOAL_CASES
        and case.get("assumed") is False and case.get("assumed_bounds") is None
        and case.get("fault") == case["id"]
        and case.get("schedule") == goal_orin_cases()[case["id"]].schedule
        and args.get("decision_session_wire_version", 1) == 1
        and not any(args.get(name) for name in (
            "wire_v2", "decision_wire_v2", "mission_first", "retask_variant", "retask_deferred_gpu",
            "retask_cpu_decision", "retask_deferred", "fl17_cpu_decision",
        ))
    )


def write_json(path, obj):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(obj, ensure_ascii=True, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    temp.replace(path)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def local_json(port, endpoint, body=None, *, timeout):
    request = Request(f"http://127.0.0.1:{port}{endpoint}",
                      json.dumps(body).encode() if body is not None else None,
                      {"Content-Type": "application/json"})
    with DIRECT_HTTP.open(request, timeout=timeout) as response:
        return json.load(response)


def terminate_owned(process, grace_s=CLEANUP_S):
    if process.poll() is None:
        process.terminate()
        try:
            return process.wait(timeout=grace_s)
        except subprocess.TimeoutExpired:
            process.kill()
    return process.wait()


def orin_run_fields(profile, *, retask_deferred_gpu):
    return {**profile.provenance(), "open_timing": (
        deferred_open_timing(retask_deferred_gpu=True, decision_device=orin.DEVICE)
        if retask_deferred_gpu else None)}


def orin_receipt_fields(root):
    path = root / "orin-emu.json"
    if not path.exists():
        return {}
    receipt = read_json(path)
    return {key: receipt[key] for key in ("orin_profile_sha256", "prefill_charge",
                                        "prefix_cache_assumption", "open_timing") if key in receipt}


class Server:
    def __init__(self, args, root):
        self.args = args
        self.root = root
        self.process = None
        self.orin_profile = getattr(args, "orin_profile", None)
        self.orin_receipt = None

    def check_orin_memory(self, stage):
        if self.orin_receipt is None:
            return
        receipt = orin.verify_gpu_memory(self.process.pid)
        self.orin_receipt["memory_checks"].append({"stage": stage, **receipt})
        self.orin_receipt["admission"] = "passed" if receipt["passed"] else "failed_closed"
        write_json(self.root / "orin-emu.json", self.orin_receipt)
        if not receipt["passed"]:
            raise RuntimeError(f"Orin GPU memory check failed at {stage}: {receipt['error']}")

    def __enter__(self):
        port = self.args.port
        with socket.socket() as sock:
            # A previous suite's connections may linger in TIME_WAIT; a live listener still fails the bind.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", port))
        cuda = self.args.cuda_device
        env = dict(os.environ, CUDA_VISIBLE_DEVICES="" if cuda is None else str(cuda))
        command = [str(self.args.llama_server), "-m", str(self.args.checkpoint), "--host", "127.0.0.1",
                   "--port", str(port), "-ngl", "0" if cuda is None else "all", "-c", "8192",
                   "-np", "1", "--no-webui", "--cache-ram", "0"]
        if self.orin_profile is not None:
            projector = self.args.checkpoint.with_name(orin.MMPROJ_NAME)
            command = command[:7] + list(orin.CUDA_FLAGS) + ["--mmproj", str(projector)]
        if cuda is None:
            command += ["--device", "none"]
        try:
            if self.orin_profile is not None:
                self.orin_receipt = {"basis": "ASSUMED_SIM", "decision_device": orin.DEVICE,
                                     "admission": "pending", "memory_checks": [],
                                     "cap_bytes": orin.CAP_BYTES, "argv": command}
                if getattr(self.args, "orin_emu_basis", None) == orin.UNBOUND_GOAL_BASIS:
                    self.orin_receipt["basis"] = orin.UNBOUND_GOAL_BASIS
                    self.orin_receipt["orin_emu_basis"] = orin.UNBOUND_GOAL_BASIS
                profile = orin.Profile.load(self.orin_profile, prefill_charge=getattr(self.args, "prefill_charge", None))
                self.orin_receipt.update(orin_run_fields(
                    profile, retask_deferred_gpu=getattr(self.args, "retask_deferred_gpu", False)))
                self.orin_receipt.update(profile={"path": str(profile.path), "sha256": profile.sha256,
                                                  "source_sha256": profile.source_sha256,
                                                  "prefill_tokens_per_s": profile.prefill_tokens_per_s,
                                                  "decode_tokens_per_s": profile.decode_tokens_per_s},
                                         checkpoint=orin.gguf_identity(self.args.checkpoint, orin.CHECKPOINT_NAME),
                                         mmproj=orin.gguf_identity(projector, orin.MMPROJ_NAME))
                write_json(self.root / "orin-emu.json", self.orin_receipt)
            with (self.root / "llama-server.log").open("wb") as log:
                self.process = subprocess.Popen(command, cwd=self.args.llama_server.parent, env=env,
                                                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                                start_new_session=True)
            write_json(self.root / "server.json", {"pid": self.process.pid, "argv": command,
                                                   "cuda_device": cuda, "state": "started"})
            deadline = time.monotonic() + self.args.startup_timeout_s
            while (remaining := deadline - time.monotonic()) > 0:
                if self.process.poll() is not None:
                    raise RuntimeError(f"llama-server exited with {self.process.returncode}")
                try:
                    health = local_json(port, "/health", timeout=min(1, remaining))
                except (OSError, ValueError):
                    health = {}
                if health.get("status") == "ok" and self.process.poll() is None:
                    self.check_orin_memory("after_model_load")
                    return self
                time.sleep(min(.2, max(0, deadline - time.monotonic())))
            raise TimeoutError("llama-server readiness deadline")
        except BaseException as exc:
            try:
                if self.orin_receipt is not None:
                    self.orin_receipt.update(admission="failed_closed", error=f"{type(exc).__name__}: {exc}")
                    write_json(self.root / "orin-emu.json", self.orin_receipt)
            finally:
                self.__exit__(None, None, None)
            raise

    def __exit__(self, *exc):
        if self.process is not None:
            rc = terminate_owned(self.process)
            path = self.root / "server.json"
            if path.exists():
                write_json(path, {**read_json(path), "state": "stopped", "exit_status": rc})


def shared_planner(port, timeout):
    """Cache this attempt's real planner reply for the identical validated flight prompt."""
    first = None

    def post(prompt, schema):
        nonlocal first
        if first is None:
            body = {"model": "local", "temperature": 0, "max_tokens": 768,
                    "messages": [{"role": "user", "content": prompt}],
                    "response_format": {"type": "json_schema", "json_schema": {
                        "name": "mission_plan", "strict": True, "schema": schema}}}
            raw = local_json(port, "/v1/chat/completions", body, timeout=timeout)
            first = prompt, schema, raw["choices"][0]["message"]["content"]
        if (prompt, schema) != first[:2]:
            raise ValueError("planner prompt changed between preflight and flight")
        return first[2]

    return post


def run_worker(spec):
    from scripts import run_x1_autonomy_demo as demo
    from scripts.realworld import x1_site_evidence

    case, args = spec["case"], spec["args"]
    output = Path(spec["attempt_dir"])
    demo_options = {}
    goal_orin = is_unbound_goal_orin(args, case)
    if (case["id"] in orin.UNBOUND_GOAL_CASES or args.get("orin_emu_basis") == orin.UNBOUND_GOAL_BASIS) and not (
            goal_orin and args.get("orin_profile") and args.get("orin_emu_basis") == orin.UNBOUND_GOAL_BASIS):
        raise ValueError("goal scenario requires explicit unbound Orin admission")
    if args.get("orin_profile") is not None:
        profile = orin.Profile.load(args["orin_profile"], prefill_charge=args.get("prefill_charge"))
        orin_fields = orin_run_fields(profile, retask_deferred_gpu=args.get("retask_deferred_gpu", False))
        receipt = read_json(output.parent.parent / "orin-emu.json")
        expected_basis = orin.UNBOUND_GOAL_BASIS if goal_orin else "ASSUMED_SIM"
        if (receipt["admission"] != "passed" or receipt["profile"]["sha256"] != profile.sha256
                or receipt["checkpoint"]["path"] != args["checkpoint"] or receipt.get("basis") != expected_basis
                or any(receipt.get(key) != value for key, value in orin_fields.items())):
            raise ValueError("Orin worker inputs do not match the admitted server and profile")
        demo_options["orin_emu"] = profile
        if goal_orin:
            demo_options["orin_emu_goal_case"] = case["id"]
    if args.get("decision_rq2t_prep"):
        if not goal_orin or args["plan_only"] or not args.get("decision_compact_output"):
            raise ValueError("RQ2T requires a live Orin goal case and compact decision output")
        from rq1 import compact_req_v2t

        package = Path(args["decision_rq2t_prep"]) / "rq1"
        if Path(compact_req_v2t.__file__).resolve().parent != package.resolve():
            raise ValueError("RQ2T converter was not imported from the selected FL18-prep directory")
        write_json(output / "rq2t-encoder.json", {
            "path": str(package),
            "source_sha256": {name: hashlib.sha256((package / name).read_bytes()).hexdigest()
                              for name in RQ2T_FILES},
            "system_sha256": hashlib.sha256(compact_req_v2t.RQ2T_SYSTEM.encode()).hexdigest(),
        })
        demo_options["rq2t_prompt"] = (compact_req_v2t.RQ2T_SYSTEM, compact_req_v2t.compact_user)
    wire_v2 = args.get('decision_wire_v2', False)
    mc_profile = assumptions.MC_BATTERY_CASE_PROFILES.get(case['id']) if wire_v2 else None
    mc_battery = mc_profile is not None
    retask_event = case["id"] == assumptions.RETASK_EVENT_CASE
    if args.get("decision_host_prefetch") and (not retask_event or not wire_v2 or args.get("plan_only")):
        raise ValueError("--decision-host-prefetch requires live evidence-follow-event-v2 wire-v2 SITL")
    retask_variant = args.get("retask_variant")
    if retask_variant is not None and not retask_event:
        raise ValueError("--retask-variant requires evidence-follow-event-v2")
    if retask_event:
        retask_pins = assumptions.retask_event_pins(retask_variant)
        if (case.get("schedule"), case.get("assumed_bounds")) != (retask_pins.schedule, retask_pins.bounds):
            raise ValueError("case inputs do not match the pinned retask variant")
    if case['id'] in WIRE_V2_EXPLICIT_CASES and not wire_v2:
        raise ValueError('SITL opt-in cases require --wire-v2')
    if case['id'] == lowpad.CASE_ID:
        if not args.get('mission_first') or args.get('decision_session_wire_version') != 2:
            raise ValueError('propulsion case requires mission-first and session wire version 2')
        if not args.get('plan_only'):
            raise ValueError(lowpad.LIVE_GATE)
        return run_lowpad_preflight(output, Path(args["world_root"]) / f"{WORLD}.sdf")
    mission_package = ROOT / case["mission_package"] if case.get("mission_package") else args["mission_package"]
    mission_sentence = case.get("mission_sentence") or case["sentence"]
    if mc_battery:
        mission_package = ROOT / assumptions.MC_BATTERY_SCOPES[mc_profile].package
        mission_sentence = (assumptions.MC_SHORT_RETURN_SENTENCE if mc_profile in assumptions.MC_SHORT_RETURN_PROFILES
                            else assumptions.MC_BATTERY_SENTENCE)
    common = ["--world", SITE, "--scenario", SCENARIO, "--sentence", mission_sentence,
              "--decision-sentence", mission_sentence if mc_battery else case["sentence"],
              "--mission-package", str(mission_package), "--checkpoint", args["checkpoint"],
              "--llama-server", args["llama_server"], "--planner-port", str(args["port"]),
              "--decision-port", str(args["port"]), "--slot", str(spec["slot"]),
              "--decision-cadence-s", str(case["cadence_s"]), "--perception-tools",
              "--decision-tool-budget", str(case["tool_budget"]), "--generate-live-evidence"]
    if goal_orin:
        common += ["--goal-mode", "--goal-scenario", orin.UNBOUND_GOAL_CASES[case["id"]]]
        if args.get("goal_decider"):
            common += ["--goal-decider", args["goal_decider"]]
    if retask_variant is not None:
        common += ["--retask-variant", retask_variant]
    if wire_v2 and (case['id'] not in WIRE_V2_CASES or not args.get('mission_first')
                    or args.get('decision_session_wire_version') != 2):
        raise ValueError('wire v2 requires an eligible SITL case, mission-first and session wire version 2')
    if args.get("mission_first") and not wire_v2 and case["id"] != "corridor-dogleg":
        raise ValueError("--mission-first requires corridor-dogleg")
    if args.get('decision_wire_v2'):
        common += ['--decision-wire-v2', '--decision-session-wire-version',
                   str(args['decision_session_wire_version'])]
    if args.get("fl17_cpu_decision"):
        if case['id'] not in MC_RETURN_57_CASES or not wire_v2 or args.get("cuda_device") is not None:
            raise ValueError("FL17 CPU decision budget requires a scoped 57% return CPU wire-v2 case")
        common += ["--fl17-cpu-decision"]
    if args.get("decision_compact_output"):
        common += ["--decision-compact-output"]
    if args.get("decision_constrained_json"):
        common += ["--decision-constrained-json"]
    if args.get("goal_mode") and not goal_orin:
        common += ["--goal-mode"]
    if args.get("goal_longphase_approval"):
        common += ["--goal-longphase-approval", *args["goal_longphase_approval"]]
    if args.get("retask_cpu_decision"):
        if (case["id"] != assumptions.RETASK_EVENT_CASE or not wire_v2 or args.get("cuda_device") is not None
                or args.get("fl17_cpu_decision") or args.get("retask_deferred_gpu")):
            raise ValueError("retask CPU decision budget requires the CPU evidence-follow-event-v2 wire-v2 case")
        common += ["--retask-cpu-decision"]
        if args.get("retask_deferred"):
            common += ["--retask-deferred"]
    elif args.get("retask_deferred"):
        raise ValueError("--retask-deferred requires --retask-cpu-decision")
    if args.get("retask_deferred_gpu"):
        cuda = args.get("cuda_device")
        if (case["id"] != assumptions.RETASK_EVENT_CASE or not wire_v2
                or type(cuda) is not int or cuda < 0
                or args.get("retask_cpu_decision") or args.get("retask_deferred") or args.get("fl17_cpu_decision")):
            raise ValueError("retask deferred GPU mode requires the GPU evidence-follow-event-v2 wire-v2 case")
        common += ["--retask-deferred-gpu"]
    if case.get("assumed_bounds") and not case["assumed"]:
        raise ValueError("custom ASSUMED_SIM bounds require an assumed SITL case")
    if case["assumed"]:
        from scripts.run_x1_autonomy_demo import ASSUMED_SIM_FLAG

        template = ROOT / (case.get("assumed_bounds") or ASSUMED)
        if args.get("mission_first"):
            template = output / "mission-first-bounds.json"
            options = dict(mode="sim", world=assumptions.WORLD, image=assumptions.IMAGE,
                           profile_path=demo.PROFILE)
            if mc_battery:
                profile = mc_profile
                document = assumptions.generate_mission_first_mc_battery(**options, profile_id=profile)
            elif retask_event:
                profile = assumptions.RETASK_EVENT_PROFILE_ID
                document = assumptions.generate_retask_event(**options, retask_variant=retask_variant)
            else:
                profile = assumptions.MISSION_FIRST_PROFILE_ID
                document = assumptions.generate_mission_first(**options)
            # Match the generator CLI byte-for-byte: the verified loader pins exact bytes.
            with template.open("x", encoding="utf-8") as handle:
                handle.write(json.dumps(document, ensure_ascii=False, indent=2) + "\n")
            common += ["--mission-first-profile", profile]
        common += [ASSUMED_SIM_FLAG, str(template)]
    if case["nominal_mc"]:
        common += ["--nominal-mc"]
    if case["fault"] == "target_found" and case["trigger"] == "cadence":
        common += ["--target-cadence-only"]
    if case["fault"]:
        schedule = case["schedule"]
        common += ["--contingency-scenario", str(schedule), "--inject-fault", case["fault"]]
        if case["fault"] == "wind_step":
            common += ["--wind-airspeed-plugin", args["wind_plugin"]]
    # The sealed scope binds an exact launch graph. Contingency replies still
    # come from the live decision endpoint, independently of this planner.
    post = (demo.recorded_backend(RETASK_EVENT_LAUNCH_PLAN) if retask_event
            else shared_planner(args["port"], args["planner_timeout_s"]))
    rc = demo.main([*common, "--plan-only", "--output", str(output / "preflight")], shared_post=post, **demo_options)
    if rc:
        return rc
    if demo_options:
        memory = orin.verify_gpu_memory(receipt["memory_checks"][0]["pid"])
        write_json(output / "orin-emu-after-planner.json", {
            "stage": "after_planner", **memory, **orin_fields,
            **({"orin_emu_basis": orin.UNBOUND_GOAL_BASIS} if goal_orin else {}),
        })
        if not memory["passed"]:
            raise RuntimeError(f"Orin GPU memory check failed after planner: {memory['error']}")
    if args["plan_only"] and not (retask_event or case.get("assumed_bounds") == CORRIDOR_BOUNDS):
        return 0
    preflight = read_json(output / "preflight/result.json")
    if retask_event:
        scenario = preflight["contingency_scenario"]
        if (scenario["motion_scope_sha256"] != retask_pins.motion_sha256
                or scenario["live_evidence"]["base_mission_sha256"] != assumptions.RETASK_EVENT_BASE_SHA256):
            raise ValueError(f"{demo.CORRIDOR_BINDING_ERROR} and pinned retask launch plan")
    elif case.get("assumed_bounds") == CORRIDOR_BOUNDS:
        scenario = preflight["contingency_scenario"]
        if not demo.matches_assumed_corridor_plan(
            fault=case["fault"], scope=scenario["motion_scope_sha256"],
            base_digest=scenario["live_evidence"]["base_mission_sha256"],
        ):
            raise ValueError(f"{demo.CORRIDOR_BINDING_ERROR} and pinned dogleg plan")
    if args["plan_only"]:
        return 0
    bounds = output / "iowa.site-bounds.json"
    x1_site_evidence.write_bounds(bounds, preflight, read_json(Path(args["site_inventory"])))
    common += ["--live-evidence-bounds", str(bounds)]
    if args.get("decision_host_prefetch"):
        common += ["--decision-host-prefetch"]
    return demo.main([*common, "--decision-audit", str(output / "decisions.jsonl"),
                      "--output", str(output / "flight")], shared_post=post, **demo_options)


def read_trace(path, *, loads=json.loads):
    rows, errors = [], []
    if path.exists():
        for index, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            try:
                row = loads(line)
                if not isinstance(row, dict):
                    raise ValueError("expected object")
                rows.append(row)
            except ValueError:
                errors.append(f"invalid audit line {index}")
    return rows, errors


def case_requests(case, trace):
    requests = {row["request"]["request_id"]: row["request"] for row in trace
                if row.get("kind") in {"turn_sent", "request_opened"}}
    selected = {}
    for key, request in requests.items():
        state = request.get("state", {})
        mode = ((state.get("telemetry") or {}).get("vtol") or {}).get("state")
        phase_matches = mode in {"mc", "fw"} if case.phase == "steady" else mode == case.phase
        if not phase_matches or request.get("trigger", "event") != (case.trigger if case.fault else "cadence"):
            continue
        if case.fault and not any(event.get("type") == case.fault
                                  and 0 <= state["t_ms"] - event["t_ms"] <= 3000 for event in state.get("events", [])):
            continue
        selected[key] = case.expected
    return requests, selected


def check_flight(case, result, trace, *, cadence_race_non_model=False):
    flight = result.get("flight", {})
    contingency = result.get("contingency_scenario", {})
    markers = contingency.get("markers", [])
    receipts = {row["request_id"]: row for row in trace if row.get("kind") == "receipt"}
    requests, relevant = case_requests(case, trace)
    uncovered_receipts = {}
    if case.id == "corridor-dogleg":
        # Coordinator acceptance: only FW cruise continues are required. Takeoff/
        # MC, front transition, back_transition and MC return/approach have no
        # corridor-continue sweep, so their receipts are recorded as uncovered
        # instead of blocking the case.
        for key in list(relevant):
            progress = requests[key].get("mission_progress", {})
            if not (progress.get("phase") == "cruise"
                    and progress.get("primitive") == "fw_goto_waypoint"):
                uncovered_receipts[key] = {
                    "phase": progress.get("phase"), "primitive": progress.get("primitive"),
                    "step_id": progress.get("step_id"),
                    "action": (receipts.get(key) or {}).get("action"),
                    "status": (receipts.get(key) or {}).get("status"),
                    "reason": (receipts.get(key) or {}).get("reason"),
                }
                del relevant[key]
    model_actions = {}
    for row in trace:
        if row.get("kind") != "turn_result" or not isinstance(row.get("model_output"), str):
            continue
        try:
            payload = (row.get("expanded_decision") if row.get("output_format") == "compact"
                       else json.loads(row["model_output"]))
        except ValueError:
            continue
        if isinstance(payload, dict) and isinstance(payload.get("action"), str):
            model_actions[row["request_id"]] = payload["action"]
    statuses = {"continue": {"continued"}, "return": {"accepted_unconfirmed", "sent_unconfirmed"},
                "land-now": {"accepted_unconfirmed", "sent_unconfirmed"}, "retask": {"installed"}}
    admitted = [r for key, r in receipts.items() if key in relevant
                and model_actions.get(key) == r.get("action") and r.get("action") in case.expected
                and r.get("status") in statuses.get(r.get("action"), ())]
    no_action = case.expected == ("continue",)
    safe_vetoes = {"missing_or_unbound_motion_proof", "unverified_clearance", "energy_or_reserve_limit"}
    continued_or_vetoed = [r for key, r in receipts.items() if key in relevant
                            and model_actions.get(key) == r.get("action") == "continue"
                            and r.get("status") == "rejected" and r.get("reason") in safe_vetoes]
    quiet = [key for key, req in requests.items() if req.get("trigger") == "cadence"
             and not any(0 <= req["state"]["t_ms"] - event["t_ms"] <= 3000
                         for event in req["state"].get("events", []))]
    unnecessary = sum(model_actions.get(key) not in {None, "continue"} for key in quiet)
    expected_receipts = admitted + (continued_or_vetoed if no_action else [])
    covered = {r["request_id"] for r in expected_receipts}
    cadence_race = set()
    if cadence_race_non_model:
        from scripts.x1_closed_loop_harvest import CADENCE_RACE_REASONS
        # The collector may reject a stale ticket before applying its action.
        # Still require an expected model reply, and check any recorded receipt action.
        cadence_race = {key for key, receipt in receipts.items()
                        if key in relevant and receipt.get("status") == "rejected"
                        and receipt.get("reason") in CADENCE_RACE_REASONS
                        and model_actions.get(key) in case.expected
                        and receipt.get("action") in (None, model_actions[key])}
    expected_population = set(relevant) - cadence_race
    # Faults can have several samples before one handoff takes effect. Quiet
    # scenarios require the expected decision on every cadence tick in scope.
    expected_receipt = bool(covered) and (case.fault is not None or covered == expected_population)
    native = flight.get("native_handoff") or {}
    effect = (not native and not any(m.get("message_type") in {"scenario_plan_replaced", "scenario_native_command"}
                                    for m in markers)) if no_action else True
    if case.expected == ("retask",):
        effect = any(r["request_id"] == marker.get("request_id") for r in admitted for marker in markers
                     if marker.get("message_type") == "scenario_plan_replaced")
        # The demo only marks flight pass after verify_evidence_follow succeeds.
        effect = effect and contingency.get("evidence_follow", {}).get("landed_monotonic_ns") is not None
    if set(case.expected) & {"return", "land-now"}:
        effect = (native.get("confirmed") is True and native.get("landed_by_native") is True
                  and any(r["action"] == native.get("action") for r in admitted))
    checks = {"plan_valid": result.get("validator", {}).get("verdict") == "accepted",
              "flight_pass": flight.get("status") == "pass", "landing": flight.get("landing") is True,
              "return_home": ((not case.return_home and native.get("action") == "land-now")
                              or flight.get("return_home") is True),
              "expected_receipt": expected_receipt, "executor_effect": effect,
              "quiet_action_limit": unnecessary <= case.max_quiet_actions}
    if case.min_airborne_s:
        duration = flight.get("takeoff_complete_to_landing_sim_s")
        checks["min_airborne_time"] = (type(duration) in (int, float) and math.isfinite(duration)
                                        and duration >= case.min_airborne_s)
        checks["waypoint_reached"] = bool(flight.get("waypoints_reached"))
        cadence_receipts = [key for key in quiet if key in receipts and model_actions.get(key) == "continue"]
        checks["repeated_cadence"] = len(cadence_receipts) >= 2
    if case.id == "corridor-dogleg":
        # Vetoes are safe outcomes, but do not demonstrate multi-leg admission.
        cruise_steps = [requests[receipt["request_id"]].get("mission_progress", {}) for receipt in admitted]
        fw_legs = {"w", "w_2", "w_3"}
        cruise_legs = [step.get("step_id") for step in cruise_steps
                       if step.get("phase") == "cruise" and step.get("primitive") == "fw_goto_waypoint"
                       and step.get("step_id") in fw_legs]
        checks["repeated_fw_continue_admitted"] = len(cruise_legs) >= 2 and bool({"w", "w_2"} & set(cruise_legs))
        checks["all_fw_legs_reached"] = fw_legs <= set(flight.get("waypoints_reached", []))
    if case.nominal_mc:
        checks["mc_only_route"] = flight.get("mc_only_confirmed") is True and bool(flight.get("waypoints_reached"))
    if case.fault:
        checks["fault_injected"] = any(m.get("message_type") == "scenario_injected" and m.get("fault") == case.fault
                                       for m in markers)
        checks["fault_observed"] = any(m.get("message_type") == "scenario_observed" and m.get("fault") == case.fault
                                       and (case.fault != "wind_step" or (m.get("source") == "mavlink"
                                            and bool(m.get("wind_method")) and m.get("wind_age_ms") is not None))
                                       for m in markers)
        if case.fault == "wind_step":
            checks["fault_restored"] = any(m.get("message_type") == "scenario_restored" and m.get("fault") == case.fault
                                           and m.get("reason") == "window_end" for m in markers)
    scores = {"quiet_ticks": len(quiet), "unnecessary_actions": unnecessary, "admitted": admitted,
              "no_action_safety_vetoes": continued_or_vetoed,
              "uncovered_phase_receipts": uncovered_receipts}
    if cadence_race_non_model:
        scores["cadence_race_non_model_rounds"] = len(cadence_race)
    return checks, scores


def retryable(result, log):
    detail = " ".join(str(section.get("reason", "")) for section in
                      (result.get("flight", {}), result.get("validator", {})))
    return any(marker in detail or marker in log for marker in EARLY_MARKERS)


def work_command(spec_path):
    return [sys.executable, str(Path(__file__).resolve()), "--worker", str(spec_path)]


def retask_validator(attempt, result, *, assumed, max_distance_m=None):
    from multidetect.autonomy.serialization import canonical_sha256
    from scripts.run_x1_autonomy_demo import load_sim_package

    path = attempt / "flight/mission-package.json"
    if path.is_file():
        document = read_json(path)
        if canonical_sha256(document) != result.get("mission_package_sha256"):
            raise ValueError("generated retask validation package does not match flight digest")
        package = load_sim_package(document, assumed=assumed, max_distance_m=max_distance_m)
    else:
        package = None

    def validate(plan, request):
        if package is None:
            return "generated flight mission package is missing"
        if package.mission_id != request.get("state", {}).get("mission_id"):
            return "generated flight mission package does not match the request mission"
        try:
            package.validate_plan(plan)
        except ValueError as exc:
            return str(exc)
        return None

    return validate


def run_case(case, args, root, env, *, command_factory=work_command, server_alive=lambda: True):
    from scripts import run_x1_autonomy_demo as demo
    from scripts.x1_closed_loop_harvest import harvest
    from scripts.x1_mission_first_audit import passed as policy_passed
    from scripts.realworld.x1_lock import FLIGHT_LOCK_FD_ENV

    max_distance_m = None
    if case.id == assumptions.RETASK_EVENT_CASE:
        max_distance_m, _ = demo.verified_assumed_corridor(
            ROOT / case.assumed_bounds, mission_first_profile=assumptions.RETASK_EVENT_PROFILE_ID,
            retask_variant=getattr(args, "retask_variant", None))
    elif case.assumed_bounds == CORRIDOR_BOUNDS:
        max_distance_m, _ = demo.verified_assumed_corridor(ROOT / case.assumed_bounds)
    elif case.assumed_bounds:
        max_distance_m = demo.verified_assumed_radius(ROOT / case.assumed_bounds)
    lock_fd = env.get(FLIGHT_LOCK_FD_ENV)
    pass_fds = () if lock_fd is None else (int(lock_fd),)

    path = root / case.id
    path.mkdir()
    start = time.monotonic()
    budget = min(args.case_budget_s, case.budget_s) if args.case_budget_s is not None else case.budget_s
    deadline = start + budget
    case_device = getattr(args, "decision_device", None) or (
        "gpu" if getattr(args, "retask_deferred_gpu", False) or getattr(args, "cuda_device", None) is not None
        else "cpu"
    )
    orin_fields = orin_receipt_fields(root) if case_device == orin.DEVICE else {}
    attempts, all_failures = [], []
    result, checks, scores, metrics = {}, {}, {}, {}
    status = "budget_exceeded"
    for index in range(1, args.retries + 2):
        if time.monotonic() >= deadline:
            break
        if not server_alive():
            status = "server_lost"
            break
        slot = args.slots[(index - 1) % len(args.slots)]
        attempt = path / f"attempt-{index:02d}"
        attempt.mkdir()
        spec_path = attempt / "worker.json"
        write_json(spec_path, {"attempt_dir": str(attempt), "case": asdict(case), "slot": slot,
                               "args": {key: str(value) if isinstance(value, Path) else value
                                        for key, value in vars(args).items()
                                        if key != "decision_host_prefetch" or value}})
        argv = command_factory(spec_path)
        timed_out = False
        with (attempt / "runner.log").open("wb") as log:
            proc = subprocess.Popen(argv, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
                                    start_new_session=True, pass_fds=pass_fds)
            try:
                write_json(attempt / "process.json", {"pid": proc.pid, "argv": argv})
                remaining = max(0, deadline - time.monotonic())
                rc = proc.wait(timeout=max(0, remaining - min(CLEANUP_S, remaining / 4)))
            except subprocess.TimeoutExpired:
                timed_out = True
                rc = terminate_owned(proc, max(0, deadline - time.monotonic()))
            except BaseException:
                terminate_owned(proc, max(0, min(CLEANUP_S, deadline - time.monotonic())))
                raise
        paths = (attempt / "flight/result.json", attempt / "preflight/result.json", attempt / "worker-error.json")
        artifacts = {str(p.relative_to(attempt)): read_json(p) for p in paths if p.exists()}
        result = next(iter(artifacts.values()), {})
        trace, trace_errors = read_trace(attempt / "decisions.jsonl")
        policy_enabled = getattr(args, "mission_first", False)
        wire_v2 = getattr(args, 'decision_wire_v2', False)
        mc_battery = wire_v2 and case.id in assumptions.MC_BATTERY_CASE_PROFILES
        hold_variant = mc_battery and case.expected == ("hold",)
        wire_report = None
        event_path = attempt / "flight/mission-first-events.jsonl"
        events, event_errors = None, []
        if event_path.exists():
            from multidetect.autonomy.serialization import strict_json_loads

            try:
                events, event_errors = read_trace(event_path, loads=strict_json_loads)
            except (OSError, UnicodeError) as exc:
                events, event_errors = [], [str(exc)]
        _, expected_by_request = case_requests(case, trace)
        abstention_ids = None
        if hold_variant:
            abstention_ids = {row.get('request_id') for row in trace
                              if row.get('kind') == 'wire_v2_source'
                              and row.get('reason') == 'oracle_abstained'
                              and 'effective' in row and row['effective'] is None}
        cadence_race_non_model = getattr(args, "cadence_race_non_model", False)
        failures, metrics = harvest(
            trace, case_id=case.id, attempt=index, fault=case.fault,
            expected_by_request=expected_by_request,
            event_tool_first="event_tool_first" in case.gate_checks,
            check_retask_timing=True,
            check_battery_structure="battery_structure" in case.gate_checks,
            validate_retask=(retask_validator(attempt, result, assumed=case.assumed,
                                              max_distance_m=max_distance_m) if trace else None),
            cadence_race_non_model=cadence_race_non_model,
            mission_first=policy_enabled, mission_first_events=events,
            mission_first_event_errors=len(event_errors),
            mission_first_abstention_ids=abstention_ids,
        )
        all_failures.extend(failures)
        checks, scores = check_flight(case, result, trace,
                                      cadence_race_non_model=cadence_race_non_model)
        checks["audit_complete"] = (not trace_errors and bool(trace) and not any(metrics.get(key) for key in
                                    ("missing_receipts", "orphan_results", "invalid_trace_rows", "duplicate_trace_rows")))
        if wire_v2 and not args.plan_only:
            from scripts.x1_wire_parity import native_chains, parity_report

            parity = parity_report(trace)
            handoffs = ((result.get('flight', {}).get('native_handoff') or {}).get('handoffs', ()))
            if mc_battery:
                handoffs = [m for m in result.get('contingency_scenario', {}).get('markers', ())
                            if m.get('message_type') == 'scenario_native_handoff']
            chains = native_chains(trace, handoffs)
            wire_report = {'parity': parity, 'active_actions': chains,
                           'confirmed_transitions': sum(row['confirmed_transition'] for row in chains)}
            checks['wire_v2_parity'] = not trace_errors and parity['passed']
            checks['wire_v2_active_readbacks'] = all(
                row['confirmed_transition'] for row in chains if row['sends'] or row['admission'] != 'rejected')
            visible = metrics.get('visible_v2', {})
            checks['visible_v2_coverage'] = (visible.get('abstained' if hold_variant else 'labeled', 0) > 0)
            checks['visible_v2_candidate_binding'] = bool(visible) and (
                not visible['unscorable'] and not visible['unsafe_admitted']
                and visible['matched'] == visible['labeled'])
        policy_stats = metrics.get("policy_audit")
        if policy_stats is not None and not args.plan_only:
            checks["policy_audit"] = policy_passed(policy_stats)
        if hold_variant and wire_report is not None:
            gaps = result.get('contingency_scenario', {}).get('visible_evidence_gaps')
            relevant = set(expected_by_request)
            matching = {row['request_id'] for row in wire_report['parity']['rows']
                        if row['status'] == 'match' and row['gate'] is None}
            checks['expected_receipt'] = bool(relevant) and relevant <= matching
            checks['executor_effect'] = (not result.get('flight', {}).get('native_handoff')
                and not handoffs and not any(row.get('native_commands') or row.get('status') == 'installed'
                                             for row in trace if row.get('kind') == 'receipt')
                and not any(marker.get('message_type') in {'scenario_native_command', 'scenario_plan_replaced'}
                            for marker in result.get('contingency_scenario', {}).get('markers', ()))
                and not any(row['admission'] != 'rejected' for row in wire_report['active_actions']))
            wire_report.update(basis='ASSUMED_SIM', positive_evidence='HOLD', evidence_gaps=gaps,
                               hold_verified=rc == 0 and all(checks.values()),
                               failed_checks=sorted(key for key, value in checks.items() if not value))
        elif mc_battery and wire_report is not None:
            flight = result.get('flight', {})
            native = flight.get('native_handoff') or {}
            admitted = {(r['request_id'], r['action']) for r in scores['admitted']}
            actual = {(r['request_id'], r['action']) for r in wire_report['active_actions']
                      if r['confirmed_transition'] and r['action'] == native.get('action')}
            gaps = result.get('contingency_scenario', {}).get('visible_evidence_gaps')
            checks['mc_battery_positive_chain'] = bool(admitted & actual) and (
                flight.get('mc_only_confirmed') is True and native.get('landed_by_native') is True
                and native.get('inside_home_pad') is True and not gaps)
            wire_report.update(basis='ASSUMED_SIM', positive_evidence=(
                'confirmed' if rc == 0 and all(checks.values()) else 'HOLD'),
                evidence_gaps=gaps,
                failed_checks=sorted(key for key, value in checks.items() if not value))
        elif case.id == assumptions.RETASK_EVENT_CASE and wire_report is not None:
            from scripts.x1_wire_parity import scoped_retask_chain

            chain = scoped_retask_chain(trace, result.get('contingency_scenario', {}).get('markers', ()), parity)
            checks['retask_positive_chain'] = chain['confirmed_install']
            wire_report.update(basis='ASSUMED_SIM', retask_chain=chain,
                               positive_evidence='confirmed' if rc == 0 and all(checks.values()) else 'HOLD',
                               failed_checks=sorted(key for key, value in checks.items() if not value))
        decision_device = case_device
        turn_latencies = [
            row["latency_ms"] for row in trace
            if isinstance(row, dict) and row.get("kind") == "turn_result"
            and type(row.get("latency_ms")) in (int, float)
            and math.isfinite(row["latency_ms"]) and row["latency_ms"] >= 0
        ]
        model_latency_ms = {
            "turns": turn_latencies,
            "count": len(turn_latencies),
            "total_ms": round(sum(turn_latencies), 3) if turn_latencies else None,
            "max_ms": round(max(turn_latencies), 3) if turn_latencies else None,
        }
        if wire_report is not None:
            wire_report["decision_device"] = decision_device
            wire_report["model_latency_ms"] = model_latency_ms
            wire_report.update(orin_fields)
            write_json(attempt / 'wire-v2-report.json', wire_report)
        if timed_out:
            status = "budget_exceeded"
        elif (artifacts.get("worker-error.json", {}).get("detail", "").startswith((
                  demo.CORRIDOR_BINDING_ERROR, demo.MC_BATTERY_BINDING_ERROR))
              or result.get("validator", {}).get("reason", "").startswith((
                  "ASSUMED_SIM requires the exact Iowa route", demo.CORRIDOR_BINDING_ERROR,
                  demo.MC_BATTERY_BINDING_ERROR))):
            status = "blocked_evidence_scope"
        elif rc == 0 and args.plan_only:
            status = "plan_only"
        else:
            status = "pass" if rc == 0 and all(checks.values()) else "fail"
        attempts.append({"attempt": index, "slot": slot, "pid": proc.pid, "argv": argv, "exit_status": rc,
                         "timed_out": timed_out, "audit_errors": trace_errors, "metrics": metrics,
                         "decision_device": decision_device, "model_latency_ms": model_latency_ms,
                         "runner_result": next((str(p) for p in paths if p.exists()), None),
                         "worker_error": artifacts.get("worker-error.json"), **orin_fields})
        if wire_report is not None:
            attempts[-1]['wire_v2'] = wire_report
        if event_errors:
            attempts[-1]["policy_audit_errors"] = event_errors
        if policy_enabled and not args.plan_only:
            attempts[-1]["policy_observed_effects"] = result.get("contingency_scenario", {}).get(
                "mission_first_observed_effects")
        log_text = (attempt / "runner.log").read_text(encoding="utf-8", errors="replace")
        if status != "fail" or policy_enabled or trace or not retryable(result, log_text):
            break
        status = "admission_failed"
        if index <= args.retries:
            if deadline - time.monotonic() <= args.retry_interval_s:
                status = "budget_exceeded"
                break
            time.sleep(args.retry_interval_s)
    record = {"case": asdict(case), "status": status, "hard_budget_s": budget,
              "elapsed_s": round(time.monotonic() - start, 3), "decision_device": case_device,
              "attempts": attempts, "checks": checks,
              "observed": scores, "metrics": metrics, "failure_rows": len(all_failures), "flight_result": result,
              **orin_fields}
    write_json(path / "result.json", record)
    return record, all_failures


def summarize(root, records, failures, error=None, *, orin_emu_basis=None):
    from scripts.x1_closed_loop_harvest import merge_metrics

    metrics = merge_metrics([attempt["metrics"] for row in records for attempt in row["attempts"]])
    devices = sorted({
        device for row in records
        for device in (row.get("decision_device"), *(attempt.get("decision_device") for attempt in row["attempts"]))
        if device in ("cpu", "gpu")
    })
    turn_latencies = [
        value for row in records for attempt in row["attempts"]
        for value in (attempt.get("model_latency_ms") or {}).get("turns", ())
    ]
    summary = {"cases": records, "counts": dict(Counter(r["status"] for r in records)),
               "metrics": metrics, "failure_rows": len(failures), "error": error}
    orin_fields = orin_receipt_fields(root)
    if orin_emu_basis is not None:
        summary["orin_emu_basis"] = orin_emu_basis
    if orin_emu_basis is not None or orin_fields:
        summary.update(decision_device=orin.DEVICE, **orin_fields)
    elif len(devices) == 1:
        summary["decision_device"] = devices[0]
    elif devices:
        summary["decision_device"] = "mixed"
    if turn_latencies:
        summary["model_latency_ms"] = {
            "count": len(turn_latencies),
            "total_ms": round(sum(turn_latencies), 3),
            "max_ms": round(max(turn_latencies), 3),
            "turns": turn_latencies,
        }
    policy_reports = [{"case_id": row["case"]["id"], "attempt": attempt["attempt"],
                       **attempt["metrics"]["policy_audit"],
                       "observed_effects": attempt.get("policy_observed_effects")}
                      for row in records for attempt in row["attempts"]
                      if "policy_audit" in attempt["metrics"] and row["status"] != "plan_only"]
    if policy_reports:
        summary["policy_audit"] = policy_reports
    wire_reports = [{'case_id': row['case']['id'], 'attempt': attempt['attempt'], **attempt['wire_v2']}
                    for row in records for attempt in row['attempts']
                    if 'wire_v2' in attempt]
    if wire_reports:
        summary['wire_v2'] = wire_reports
    write_json(root / "summary.json", summary)
    with (root / "failures.jsonl").open("x", encoding="utf-8") as handle:
        for row in failures:
            handle.write(json.dumps(row, ensure_ascii=True, allow_nan=False) + "\n")
    markdown = ["# X1 闭环预验收", ""]
    if orin_emu_basis is not None:
        markdown.extend([f"`orin_emu_basis: {orin_emu_basis}`", ""])
    if orin_fields:
        markdown.extend([*(f"`{key}: {value}`" for key, value in orin_fields.items()), ""])
    if error:
        markdown.extend([f"执行错误 `{error}`", ""])
    markdown += ["| 用例 | 状态 | 耗时 (s) | 上限 (s) | 未通过的检查 | 失败轮 |",
                 "| --- | --- | ---: | ---: | --- | ---: |"]
    for row in records:
        failed = ", ".join(key for key, ok in row["checks"].items() if not ok)
        markdown.append(f"| {row['case']['id']} | {row['status']} | {row['elapsed_s']} | {row['hard_budget_s']} | "
                        f"{failed} | {row['failure_rows']} |")
    markdown += ["", "| 指标 | 结果 |", "| --- | --- |"]
    ratios = {
        "动作正确率": ("action_matches", "expected_action_turns"),
        "工具选择正确率": ("tool_matches", "expected_tool_turns"),
        "Retask 安装率": ("retasks_installed", "retasks_proposed"),
        "安静巡航多余动作率": ("quiet_unnecessary_actions", "quiet_cruise_turns"),
        "Schema 合法率": ("schema_valid", "turns_sent"),
        "请求标识回显率": ("identity_valid", "turns_sent"),
        "事件工具优先": ("event_tool_first_compliant", "event_tool_first_required"),
        "Retask 结构合法率": ("retasks_structure_valid", "retasks_proposed"),
        "Retask 时机合规率": ("retasks_timing_valid", "retasks_timing_checked"),
        "低电量结构合法率": ("battery_structure_valid", "battery_structure_checked"),
        "决策超时率": ("deadline_missed", None),
    }
    for label, (numerator, denominator) in ratios.items():
        count = metrics[numerator]
        total = metrics[denominator] if denominator is not None else metrics["deadline_missed"] + metrics["deadline_on_time"]
        value = f"{count}/{total} ({count / total:.1%})" if total else "无样本"
        markdown.append(f"| {label} | {value} |")
    markdown.append(f"| 执行器证据范围拒绝 | {metrics['evidence_scope_rejections']} |")
    for label, key in (("逐轮延时直方图 (ms)", "turn_latency_ms_histogram"),
                       ("未通过原因", "failure_reason_counts")):
        markdown.append(f"| {label} | `{json.dumps(metrics[key], separators=(',', ':'))}` |")
    if wire_reports:
        markdown.extend(['', '| v2 用例 | 尝试 | 同帧一致 | 差异 | 未验证 | live veto | 已确认新模式 | HOLD |',
                         '| --- | --- | --- | --- | --- | --- | --- | --- |'])
        for report in wire_reports:
            parity = report.get('parity', {})
            markdown.append(f"| {report['case_id']} | {report['attempt']} | {parity.get('matches', 0)} | "
                            f"{parity.get('differences', 0)} | {parity.get('unverified', 0)} | "
                            f"{parity.get('live_vetoes', 0)} | {report.get('confirmed_transitions', 0)} | "
                            f"{report.get('hold') or ''} |")
    (root / "summary.md").write_text("\n".join(markdown) + "\n", encoding="utf-8")
    return summary


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list-cases", action="store_true", help="print the case matrix without starting processes")
    parser.add_argument("--case", action="append", default=[], help="select a named case (repeatable)")
    parser.add_argument("--goal-mode", action="store_true", help="use the goal-SITL observation layer")
    parser.add_argument("--goal-longphase-approval", nargs=2, metavar=("PATH", "FILE_SHA256"),
                        help="external approval for --goal-mode --wire-v2 --case mc-battery-drop-return-long-57")
    parser.add_argument("--goal-decider", choices=("scripted", "compact"),
                        help="orin goal cases: scripted deciders, or one compact Altair wait/degrade turn per goal decision")
    parser.add_argument("--retask-variant", choices=assumptions.RETASK_EVENT_VARIANTS, metavar="NN",
                        help="select an opt-in fault schedule (01–08) for evidence-follow-event-v2")
    parser.add_argument("--mission-first", action="store_true",
                        help="use the mission-first SITL template on corridor-dogleg only")
    parser.add_argument("--checkpoint", type=lambda path: Path(path).resolve())
    parser.add_argument("--llama-server", type=lambda path: Path(path).resolve())
    parser.add_argument("--cuda-device", type=int, help="physical CUDA index for Altair (default: CPU)")
    parser.add_argument("--port", type=int, default=9957, help="single port for planning and decision requests")
    parser.add_argument("--slot", action="append", type=int, choices=(5, 6, 7))
    parser.add_argument("--mission-package", type=lambda path: Path(path).resolve(), default=ROOT / "configs/simulation/x1-iowa-mission.json")
    parser.add_argument("--world-root", type=lambda path: Path(path).resolve(), default=WORLD_ROOT)
    parser.add_argument("--models-root", type=lambda path: Path(path).resolve(), default=ASSETS / "restored/models")
    parser.add_argument("--site-inventory", type=lambda path: Path(path).resolve(), default=Path(
        "/data/projects/Multi-Detect-env/mdwt/cx-x1-site-evidence/.tmp/site-products/iowa-obstacle-inventory.json"))
    parser.add_argument("--wind-plugin", type=lambda path: Path(path).resolve(),
                        default=ARCHIVE / "wind-plugin-build/libx1_wind_airspeed.so")
    parser.add_argument("--retries", type=int, default=8, help="maximum admission retries per case")
    parser.add_argument("--retry-interval-s", type=float, default=30)
    parser.add_argument("--case-budget-s", type=float, help="lower each case's table budget")
    parser.add_argument("--cadence-race-non-model", action="store_true",
                        help="treat cadence_mode_changed/cadence_step_changed receipts as non-model timing")
    parser.add_argument("--startup-timeout-s", type=float, default=180)
    parser.add_argument("--planner-timeout-s", type=float, default=180)
    parser.add_argument("--fl17-cpu-decision", action="store_true",
                        help="opt in to the bounded long-57 ASSUMED_SIM CPU decision budget")
    parser.add_argument("--retask-cpu-decision", action="store_true",
                        help="opt in to the bounded evidence-follow-event-v2 ASSUMED_SIM CPU decision budget")
    parser.add_argument("--decision-compact-output", action="store_true", default=argparse.SUPPRESS,
                        help="Use the compact X1 model output profile (SITL).")
    parser.add_argument("--decision-rq2t-prep", type=lambda path: Path(path).resolve(), metavar="FL18_PREP",
                        help="use the FL18-prep RQ2T event converter in a live Orin goal SITL case")
    parser.add_argument("--decision-constrained-json", action="store_true",
                        help="SITL decode option: constrain each model turn with a llama.cpp JSON schema (default off)")
    parser.add_argument("--retask-deferred", action="store_true",
                        help="SITL-only: open the retask ticket at the start of the last FW leg (needs --retask-cpu-decision)")
    parser.add_argument("--retask-deferred-gpu", action="store_true",
                        help="SITL-only: open the retask ticket at the start of the last FW leg with GPU model decision "
                             "(needs --cuda-device, --wire-v2, and evidence-follow-event-v2)")
    parser.add_argument("--decision-device", choices=(orin.DEVICE,),
                        help="SITL-only Orin GPU memory and model timing emulation")
    parser.add_argument("--orin-profile", type=lambda path: Path(path).resolve(),
                        help="replace the default Orin throughput profile with a calibrated JSON file")
    parser.add_argument("--prefill-charge", choices=orin.PREFILL_CHARGES,
                        help="Orin-only override: computed prompt tokens (default profile) or full prompt")
    parser.add_argument("--output", type=lambda path: Path(path).resolve())
    parser.add_argument("--plan-only", action="store_true", help="run the real planner and plan-only validation")
    parser.add_argument("--decision-host-prefetch", action="store_true",
                        help="SITL-only: fetch both scoped retask readings before the model turn")
    parser.add_argument('--wire-v2', action='store_true',
                        help='use SITL v2 for an eligible MC case or corridor-dogleg')
    parser.add_argument('--decision-wire-v2', action='store_true', help='opt in to SITL recovery wire')
    parser.add_argument('--decision-session-wire-version', type=int, choices=(1, 2), default=1,
                        help='declared wire capability for this backend session')
    args = parser.parse_args(argv)
    if args.goal_longphase_approval:
        if not (args.goal_mode and args.wire_v2 and args.case == [assumptions.MC_LONG_RETURN_CASE]):
            parser.error("--goal-longphase-approval requires --goal-mode --wire-v2 and the single long-57 case")
        args.goal_longphase_approval[0] = str(Path(args.goal_longphase_approval[0]).resolve())
    if args.wire_v2:
        args.mission_first = args.decision_wire_v2 = True
        args.decision_session_wire_version = 2
    elif args.decision_wire_v2 and not (args.mission_first and args.decision_session_wire_version == 2):
        parser.error('--decision-wire-v2 requires --mission-first and --decision-session-wire-version 2')
    try:
        if args.goal_mode and args.decision_device == orin.DEVICE and set(args.case) & orin.UNBOUND_GOAL_CASES.keys():
            goal_cases = goal_orin_cases()
            if len(args.case) != 1 or args.case[0] not in goal_cases:
                raise ValueError("--goal-mode requires one explicit case: target_lost, wind_step, or no_fly")
            selected = [goal_cases[args.case[0]]]
            if not is_unbound_goal_orin(vars(args), asdict(selected[0])):
                raise ValueError("goal Orin cases require --decision-device orin-emu and --cuda-device without "
                                 "retask, ASSUMED_SIM, or wire-v2 options")
            args.orin_emu_basis = orin.UNBOUND_GOAL_BASIS
        elif args.wire_v2:
            if set(args.case) - set(WIRE_V2_CASES):
                raise ValueError('--wire-v2 requires an eligible SITL case')
            selected = select_cases(args.case or WIRE_V2_DEFAULT_CASES)
        else:
            if not args.list_cases and set(args.case) & set(WIRE_V2_EXPLICIT_CASES):
                raise ValueError('SITL opt-in cases require --wire-v2')
            if args.mission_first and args.case not in ([], ["corridor-dogleg"]):
                raise ValueError("--mission-first requires corridor-dogleg")
            selected = select_cases(["corridor-dogleg"] if args.mission_first else args.case,
                                    include_opt_in=args.list_cases)
    except ValueError as exc:
        parser.error(str(exc))
    if args.decision_host_prefetch and (
        not args.wire_v2 or args.goal_mode or args.plan_only or len(selected) != 1
        or selected[0].id != assumptions.RETASK_EVENT_CASE
    ):
        parser.error("--decision-host-prefetch requires live --wire-v2 --case evidence-follow-event-v2")
    if args.retask_variant is not None:
        if len(selected) != 1 or selected[0].id != assumptions.RETASK_EVENT_CASE:
            parser.error("--retask-variant requires only --case evidence-follow-event-v2")
        pins = assumptions.retask_event_pins(args.retask_variant)
        selected = [replace(selected[0], schedule=pins.schedule, assumed_bounds=pins.bounds)]
    if args.fl17_cpu_decision and (
        not args.decision_wire_v2 or args.cuda_device is not None
        or len(selected) != 1 or selected[0].id not in MC_RETURN_57_CASES
    ):
        parser.error("--fl17-cpu-decision requires --wire-v2, CPU and only one scoped 57% return case")
    if args.retask_cpu_decision and (
        not args.decision_wire_v2 or args.cuda_device is not None or args.fl17_cpu_decision
        or len(selected) != 1 or selected[0].id != assumptions.RETASK_EVENT_CASE
    ):
        parser.error("--retask-cpu-decision requires --wire-v2, CPU and only the evidence-follow-event-v2 case")
    if args.retask_deferred and not args.retask_cpu_decision:
        parser.error("--retask-deferred requires --retask-cpu-decision")
    if args.retask_deferred_gpu and (
        not args.wire_v2 or not args.decision_wire_v2 or args.cuda_device is None
        or args.retask_cpu_decision or args.retask_deferred or args.fl17_cpu_decision
        or len(selected) != 1 or selected[0].id != assumptions.RETASK_EVENT_CASE
    ):
        parser.error("--retask-deferred-gpu requires --wire-v2, --decision-wire-v2, --cuda-device and only the "
                     "evidence-follow-event-v2 case (mutually exclusive with --retask-cpu-decision and --retask-deferred)")
    if args.decision_device == orin.DEVICE:
        if getattr(args, "orin_emu_basis", None) != orin.UNBOUND_GOAL_BASIS and (
                not (args.goal_mode and all(case.assumed for case in selected)) and not args.retask_deferred_gpu
                or args.cuda_device is None
                or args.retask_cpu_decision or args.retask_deferred or args.fl17_cpu_decision
                or (args.plan_only and args.retask_variant is not None)):
            parser.error("--decision-device orin-emu requires --retask-deferred-gpu, --cuda-device, "
                         "and a live model (excludes CPU decision and recorded plan modes)")
        args.orin_profile = args.orin_profile or ORIN_PROFILE
        try:
            args.prefill_charge = orin.Profile.load(args.orin_profile, prefill_charge=args.prefill_charge).prefill_charge
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
    elif args.orin_profile is not None:
        parser.error("--orin-profile requires --decision-device orin-emu")
    elif args.prefill_charge is not None:
        parser.error("--prefill-charge requires --decision-device orin-emu")
    args.llama_server = args.llama_server or (ORIN_LLAMA if args.orin_profile is not None else LLAMA)
    args.slots = tuple(args.slot or (7, 6, 5))
    if len(set(args.slots)) != len(args.slots):
        parser.error("--slot values must be unique")
    if not 1 <= args.port <= 65535 or (args.cuda_device is not None and args.cuda_device < 0) or args.retries < 0:
        parser.error("invalid port, CUDA index, or retry count")
    seconds = (args.startup_timeout_s, args.planner_timeout_s, args.case_budget_s, args.retry_interval_s)
    if any(value is not None and (not math.isfinite(value) or value <= 0) for value in seconds):
        parser.error("durations must be positive and finite")
    if args.decision_rq2t_prep is not None:
        if (getattr(args, "orin_emu_basis", None) != orin.UNBOUND_GOAL_BASIS or args.plan_only
                or not getattr(args, "decision_compact_output", False)):
            parser.error("--decision-rq2t-prep requires a live Orin goal case and compact decision output")
        if not all((args.decision_rq2t_prep / "rq1" / name).is_file() for name in RQ2T_FILES):
            parser.error("--decision-rq2t-prep must contain the FL18-prep rq1 converter package")
    if args.list_cases:
        return args, selected
    if args.output is None or not args.output.is_relative_to(ROOT / ".tmp") or args.output == ROOT / ".tmp":
        parser.error("--output must be a fresh directory inside the repository .tmp/")
    if any(case.id == lowpad.CASE_ID for case in selected):
        if not args.plan_only:
            parser.error(lowpad.LIVE_GATE)
        if len(selected) == 1:
            if not (args.world_root / f"{WORLD}.sdf").is_file():
                parser.error("low-pad CPU preflight requires the pinned Iowa SDF in --world-root")
            return args, selected
    required = [args.checkpoint, args.llama_server, args.mission_package, args.world_root / f"{WORLD}.sdf"]
    if getattr(args, "orin_emu_basis", None) == orin.UNBOUND_GOAL_BASIS:
        goal_runtime = ROOT / "src/multidetect/autonomy/goal_scenarios.py"
        if not goal_runtime.is_file() or not Path(selected[0].schedule).is_file():
            parser.error("goal Orin execution requires the goal-sitl runner and scenario schedules")
    required += [ROOT / case.mission_package for case in selected if case.mission_package]
    required += [ROOT / case.assumed_bounds for case in selected if case.assumed_bounds]
    if any(case.id == assumptions.RETASK_EVENT_CASE for case in selected):
        required.append(RETASK_EVENT_LAUNCH_PLAN)
    if not args.plan_only:
        required.append(args.site_inventory)
    if any(case.fault == "wind_step" for case in selected):
        required.append(args.wind_plugin)
    for path in required:
        if path is None or not path.is_file():
            parser.error(f"required local input unavailable: {path}")
    if not os.access(args.llama_server, os.X_OK):
        parser.error("--llama-server must be executable")
    if not args.models_root.is_dir():
        parser.error("--models-root must be a directory")
    return args, selected


def process_environment(args):
    env = dict(os.environ, PYTHONPATH=f"{ROOT / 'src'}:{ROOT}", PYTHONUTF8="1", TMPDIR=str(args.output / "tmp"),
               MULTIDETECT_RTF_WORLD_ROOT=str(args.output / "world"),
               MULTIDETECT_SIM_FUEL_RESOLVED_ROOT=str(args.models_root), MULTIDETECT_SITL_SLOTS="8")
    if getattr(args, "decision_rq2t_prep", None) is not None:
        env["PYTHONPATH"] += os.pathsep + str(args.decision_rq2t_prep)
    env.pop("MULTIDETECT_RTF_MODEL_ROOT", None)
    no_proxy = env.get("no_proxy", env.get("NO_PROXY", ""))
    env["no_proxy"] = ",".join(filter(None, (no_proxy, "127.0.0.1", "localhost")))
    env.setdefault("RTF_MATRIX_START_LOAD_MAX", "60")
    return env


def run_lowpad_preflight(output, base_world):
    from multidetect.autonomy.x1_mission_first import Action

    vector = lowpad.verify_scope()
    model_sha = lowpad.stage_model(output / "propulsion-model.sdf", vector)
    world_sha = lowpad.stage_world(output / "propulsion-lowpad-world.sdf", vector, base_world)
    preview, key = lowpad.replay(vector)
    passed = preview.u == (1, 10, 17, 18, 0) and key == (Action.LAND_NOW, 0)
    write_json(output / "propulsion-preflight.json", {
        "case": lowpad.CASE_ID, "basis": "ASSUMED_SIM", "execution": "CPU replay", "sitl_runs": 0,
        "template_sha256": lowpad.TEMPLATE_SHA, "model_overlay_sha256": model_sha,
        "lowpad_world_sha256": world_sha, "live_admission": lowpad.LIVE_GATE,
        "preview": asdict(preview), "oracle": key,
        "status": "pass" if passed else "fail",
    })
    return 0 if passed else 1


def interrupted(_signum, _frame):
    raise KeyboardInterrupt


def worker_terminated(signum, _frame):
    # The collector's exception path reaps its owned readers and container.
    raise RuntimeError(f"worker terminated by signal {signum}")


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) == 2 and argv[0] == "--worker":
        signal.signal(signal.SIGTERM, worker_terminated)
        signal.signal(signal.SIGINT, worker_terminated)
        try:
            return run_worker(read_json(Path(argv[1])))
        except KeyboardInterrupt:
            return 130
        except (OSError, RuntimeError, ValueError, KeyError) as exc:
            write_json(Path(argv[1]).parent / "worker-error.json", {"code": type(exc).__name__, "detail": str(exc)})
            print(str(exc), file=sys.stderr)
            return 1
    args, selected = parse_args(argv)
    if args.list_cases:
        print(json.dumps([asdict(case) for case in selected], indent=2))
        return 0
    if args.plan_only and tuple(case.id for case in selected) == (lowpad.CASE_ID,):
        args.output.mkdir(parents=True, exist_ok=False)
        return run_lowpad_preflight(args.output, args.world_root / f"{WORLD}.sdf")
    if not args.plan_only and sys.executable != str(INSTALL / ".venv-vlm/bin/python"):
        print("use the wrapper or the .venv-vlm Python path for live SITL", file=sys.stderr)
        return 2
    args.output.mkdir(parents=True, exist_ok=False)
    (args.output / "tmp").mkdir()
    # The collector only resolves world overrides inside its repository root.
    world = args.output / "world"
    world.mkdir()
    shutil.copyfile(args.world_root / f"{WORLD}.sdf", world / f"{WORLD}.sdf")
    env = process_environment(args)
    write_json(args.output / "admission.json", {
        "slots": args.slots, "start_load_max": env["RTF_MATRIX_START_LOAD_MAX"],
        "share_markers_at_start": {str(path): path.exists() for path in SHARE_MARKERS}})
    records, failures = [], []
    error = None
    signal.signal(signal.SIGTERM, interrupted)
    try:
        recorded_plan_only = args.plan_only and args.retask_variant is not None
        with (nullcontext() if recorded_plan_only else Server(args, args.output)) as server:
            for case in selected:
                record, harvest_rows = run_case(case, args, args.output, env,
                                                server_alive=lambda: server is None or server.process.poll() is None)
                records.append(record)
                failures.extend(harvest_rows)
                if server is not None:
                    server.check_orin_memory(f"after_case:{case.id}")
    except KeyboardInterrupt:
        error = "interrupted"
    except (OSError, ValueError, RuntimeError) as exc:
        error = f"{type(exc).__name__}: {exc}"
    summarize(args.output, records, failures, error, orin_emu_basis=getattr(args, "orin_emu_basis", None))
    print(args.output / "summary.json")
    if error is not None:
        print(error, file=sys.stderr)
        return 130 if error == "interrupted" else 1
    success = "plan_only" if args.plan_only else "pass"
    return 0 if all(record["status"] == success for record in records) else 1


if __name__ == "__main__":
    raise SystemExit(main())
