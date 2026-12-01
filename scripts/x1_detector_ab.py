#!/usr/bin/env python3
"""Controlled A/B regression driver for the X1 detector-in-the-loop gimbal evaluation.

``plan`` validates both detector manifests with the PR1 validator, writes the pre-declared
``ab-protocol.json`` (shared identity, per-leg manifest/weights SHA-256, tolerances) and prints the
two launch commands plus the ``finish`` command. ``finish`` binds each leg's trace SHA into a
``run.json``, then runs ``x1_detector_report.py compare`` and exits with its verdict code
(0 PASS, 1 FAIL, 2 HOLD). It never launches a simulator; the SITL legs are run by the operator.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shlex
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

from multidetect.sim_teacher.x1_detector_config import (  # noqa: E402
    DetectorConfigError, load_detector_config,
)

IDENTITY = ("seed", "scenario", "route", "environment", "policy", "inference", "code_version")
DEFAULT_TOLERANCES = {"match_rate_drop": 0.05, "longest_loss_increase_ms": 500, "reacquisition_p95_increase_ms": 500}
REPORT = ROOT / "scripts" / "x1_detector_report.py"
TRACES = ("mavlink.jsonl.gz", "mavlink.jsonl")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _leg(manifest: Path, provider: str) -> dict:
    try:
        config = load_detector_config(manifest, artifact_format="onnx", provider=provider,
                                      probe_provider=lambda _fmt, name: name)
    except DetectorConfigError as exc:
        raise SystemExit(f"invalid detector manifest {manifest}: {exc}") from exc
    return {"manifest_sha256": config.manifest_sha256, "weights_sha256": config.artifact.sha256,
            "model_id": config.model_id}


def build_protocol(args) -> dict:
    a, b = _leg(args.a_manifest, args.provider), _leg(args.b_manifest, args.provider)
    if a["weights_sha256"] == b["weights_sha256"]:
        raise SystemExit("A and B share the same weights: the comparison could not detect a difference")
    identity = {key: getattr(args, key) for key in IDENTITY}
    return {"identity": identity, "a": a, "b": b, "tolerances": dict(DEFAULT_TOLERANCES)}


def launch_command(args, leg: str, manifest: Path, out: Path) -> str:
    argv = ["python", "scripts/realworld/long_range_flight.py", "--profile", args.profile,
            "--airframe", "delta_tailsitter_gimbal_cam", "--gimbal-mode", "lock", "--gimbal-bridge-stabilize",
            "--gimbal-eval", "--gimbal-eval-fw", "--detector-manifest", str(manifest),
            "--detector-provider", args.provider, str(args.slot), args.scenario_path, str(out)]
    return shlex.join(argv)


def cmd_plan(args) -> int:
    protocol = build_protocol(args)
    base = args.out_base
    if base.exists():
        raise SystemExit(f"{base} already exists; the A/B runs need fresh output directories")
    base.mkdir(parents=True)
    protocol_path = base / "ab-protocol.json"
    protocol_path.write_text(json.dumps(protocol, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    a_out, b_out = base / "A", base / "B"
    print(f"protocol: {protocol_path}")
    print("leg A:", launch_command(args, "A", args.a_manifest, a_out))
    print("leg B:", launch_command(args, "B", args.b_manifest, b_out))
    print("finish:", shlex.join(["python", "scripts/x1_detector_ab.py", "finish", "--base", str(base)]))
    return 0


def _trace(directory: Path) -> Path:
    for episode in sorted(directory.rglob("episode.json")):
        for name in TRACES:
            candidate = episode.parent / name
            if candidate.is_file():
                return candidate
    raise SystemExit(f"no mavlink trace found under {directory}")


def cmd_finish(args) -> int:
    base = args.base
    protocol_path = base / "ab-protocol.json"
    protocol = json.loads(protocol_path.read_text(encoding="utf-8"))
    runs = {}
    for leg in ("A", "B"):
        trace = _trace(base / leg)
        run = {**protocol["identity"], "trace_sha256": _sha256(trace)}
        run_path = base / f"{leg}-run.json"
        run_path.write_text(json.dumps(run, indent=2) + "\n", encoding="utf-8")
        runs[leg] = (trace, run_path)
    command = [sys.executable, str(REPORT), "compare", str(runs["A"][0]), str(runs["B"][0]),
               "--a-run", str(runs["A"][1]), "--b-run", str(runs["B"][1]), "--protocol", str(protocol_path),
               "--json-out", str(base / "ab-report.json")]
    return subprocess.run(command, check=False).returncode


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)
    plan = subs.add_parser("plan", help="validate manifests, write the protocol, print launch commands")
    plan.add_argument("--a-manifest", type=Path, required=True)
    plan.add_argument("--b-manifest", type=Path, required=True)
    plan.add_argument("--out-base", type=Path, required=True)
    plan.add_argument("--provider", choices=("CPUExecutionProvider", "CUDAExecutionProvider"),
                      default="CPUExecutionProvider")
    plan.add_argument("--profile", default="rw_farm_iowa_w6km__clear_noon")
    plan.add_argument("--slot", type=int, choices=(5, 6, 7), default=6)
    plan.add_argument("--scenario-path", required=True)
    for key in IDENTITY:
        plan.add_argument(f"--{key.replace('_', '-')}", dest=key, type=int if key == "seed" else str,
                          required=True)
    plan.set_defaults(func=cmd_plan)
    finish = subs.add_parser("finish", help="bind trace SHAs and run the paired comparison")
    finish.add_argument("--base", type=Path, required=True)
    finish.set_defaults(func=cmd_finish)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
