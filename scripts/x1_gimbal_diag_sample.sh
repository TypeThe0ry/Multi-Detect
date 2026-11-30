#!/usr/bin/env bash
set -euo pipefail

repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
python=${X1_DIAG_PYTHON:-/data/projects/Multi-Detect-env/Multi-Detect/.venv/bin/python}
export PYTHONDONTWRITEBYTECODE=1
exec "$python" - "$repo" "$@" <<'PY'
import argparse
import gzip
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

GIB = 1024**3
SOURCE_REV = "c7585d21b067896bc288a167c73e0df4fbb157b9"  # Includes PR #142.
MIN_FREE_MIB = 10500
CONDITIONS = ("rw_farm_iowa__clear_noon", "rw_port_rotterdam__clear_noon")
LEASE_ROOT = "/data/scratch/multidetect-rtf-gpu-locks"

# Matrix invokes this through TOOLS_PYTHON, after taking its usual UUID lease.
STRICT_GATE = '''\
import subprocess
import sys
from pathlib import Path
from scripts.realworld import collection_guard, x1_gpu

original = x1_gpu.shareable
x1_gpu.shareable = lambda kind, name: kind == "G" and original(kind, name)

gpu = sys.argv[sys.argv.index("--gpu") + 1]
free = subprocess.check_output(
    ["nvidia-smi", "-i", gpu, "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
    text=True, timeout=5,
).strip()
if not free.isdecimal() or int(free) < MIN_FREE_MIB:
    detail = f"GPU{gpu}: requires {MIN_FREE_MIB} MiB free under lease, found {free!r}"
    out = Path(sys.argv[sys.argv.index("--out") + 1])
    collection_guard.write_status(out / "guard.json", {"voided_reason": x1_gpu.UNAVAILABLE, "detail": detail})
    print(detail, file=sys.stderr)
    raise SystemExit(75)
raise SystemExit(collection_guard.main(sys.argv[2:]))
'''


def check_disk():
    free = shutil.disk_usage("/data").free
    if free <= 60 * GIB:
        raise ValueError(f"/data requires >60 GiB free, found {free / GIB:.2f} GiB")


def materialize(repo, ref, destination):
    revision = subprocess.check_output(
        ["git", "-C", repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"], text=True,
    ).strip()
    subprocess.run(["git", "clone", "--quiet", "--shared", "--no-checkout", "--", repo, destination], check=True)
    subprocess.run(
        ["git", "-C", destination, "-c", "core.hooksPath=/dev/null", "checkout", "--quiet", "--detach", revision],
        check=True, env={**os.environ, "GIT_LFS_SKIP_SMUDGE": "1"},
    )
    return revision


def tools_wrapper(root, tools_python):
    wrapper = root / "tools-python"
    python = shlex.quote(tools_python)
    gate = shlex.quote(f"MIN_FREE_MIB = {MIN_FREE_MIB}\n{STRICT_GATE}")
    wrapper.write_text(
        '#!/usr/bin/env bash\n'
        'if [[ ${1:-} == scripts/realworld/collection_guard.py && ${2:-} == gate ]]; then\n'
        f'  exec {python} -c {gate} "$@"\n'
        'fi\n'
        f'exec {python} "$@"\n', encoding="utf-8",
    )
    wrapper.chmod(0o700)
    return str(wrapper)


def episode_coverage(path):
    # A zero-reject replay is meaningful only if the collector recorded the opt-in.
    found = set()
    for meta in sorted(path.rglob("episode.json*")):
        if meta.name not in {"episode.json", "episode.json.gz"} or meta.parent in found:
            continue
        opener = gzip.open if meta.suffix == ".gz" else open
        try:
            with opener(meta, "rt", encoding="utf-8") as stream:
                enabled = (json.load(stream).get("horizon_stabilization") or {}).get("readback_diagnostics")
            if enabled is True and any((meta.parent / name).is_file() for name in ("mavlink.jsonl", "mavlink.jsonl.gz")):
                found.add(meta.parent)
        except (OSError, ValueError, AttributeError) as exc:
            print(f"metadata {meta}: {exc}", file=sys.stderr)
    return len(found)


def sample(args, gpu, root, source, revision):
    sys.path[:0] = [str(source), str(source / "src")]
    from scripts.realworld import x1_collect_next as collect
    from scripts.realworld import x1_gpu
    from scripts.realworld.x1_lock import LOCK, flight_lock

    batch, resume = collect.batch, collect.resume
    image = args.image or batch.read_object(resume.MANIFEST)["image"]
    image_id = "sha256:" + "0" * 64 if args.plan else resume.image_check(image)
    spec = batch.read_object(collect.MANIFEST)
    iowa = batch.read_object(resume.MANIFEST)
    if not args.plan:
        check_disk()
        resume.matrix_environment()
        temp = root / "tmp"
        temp.mkdir()
        os.environ.update({
            collect.READBACK_DIAGNOSTICS_ENV: "1",
            "READBACK_DIAGNOSTICS": "1",
            "RTF_MATRIX_HOST_DISK_MIN_GIB": "60",
            "RTF_MATRIX_GPU_LOCK_ROOT": LEASE_ROOT,
            "TOOLS_PYTHON": tools_wrapper(root, resume.TOOLS_PYTHON),
            "TMPDIR": str(temp),
        })
        original = x1_gpu.shareable
        x1_gpu.shareable = lambda kind, name: kind == "G" and original(kind, name)

    # Plan both sites before starting any flight. The output and staging paths are private.
    plans = []
    for number, label in enumerate(CONDITIONS * 3, 1):
        output = root / f"{number:02d}-{label}"
        config = {"gimbal_eval": True, "fw_legs": True, "only": [label], "tag": f"{root.name}-{number:02d}"}
        [(_, plan, assets)] = list(collect.eval_plans(spec, iowa, image_id, config))
        plan.update(output_root=str(output), gpu=gpu, slots=[args.slot], max_retries=0, share_gpu=False)
        [job] = plan["jobs"]
        job["slot"] = args.slot
        print(f"{number}/6 {label} GPU{gpu} slot {args.slot} {output}", flush=True)
        plans.append((output, plan, assets))
    print(f"source={revision} image={image} diagnostics={collect.READBACK_DIAGNOSTICS_ENV}=1", flush=True)
    if args.plan:
        return 0

    print(f"output={root} image_id={image_id}", flush=True)
    rows = []
    started_roots = []
    gpu_uuid = None
    stopped = False

    def stop_after_current(_signum, _frame):
        nonlocal stopped
        stopped = True

    signal.signal(signal.SIGINT, stop_after_current)
    signal.signal(signal.SIGTERM, stop_after_current)
    try:
        for output, plan, assets in plans:
            if stopped:
                break
            output.mkdir()
            started_roots.append(output)
            check_disk()
            # Exclusive, no waiting or yield request. Both eval lanes and resume honor this lock.
            with flight_lock(LOCK, wait=0) as lock:
                resume.flight_gate((args.slot,))
                selection = x1_gpu.select(output / "GPU-STATUS.json", indices=(gpu,),
                                          expected_uuid=gpu_uuid, skip_leased=True)
                gpu_uuid = selection["gpu_uuid"]
                [job] = plan["jobs"]
                attempt = output / "jobs" / job["job_id"] / "attempt-1"
                attempt.mkdir(parents=True)
                batch.atomic_text(output / "manifest.json", batch.dump(plan) + "\n")
                staged = []
                try:
                    for source_file, folder, sha256 in assets:
                        staged.append(resume.stage_asset(source_file, folder, sha256))
                    record = batch.run_attempt(attempt, job, plan, resume.MATRIX, lock.fileno(),
                                               {**selection, "start_load": os.getloadavg()[0]})
                    # No batch queue retry or batch-level deletion of rejected episodes.
                    batch.atomic_text(output / "results.jsonl", batch.dump(record) + "\n")
                finally:
                    for path in staged:
                        path.unlink(missing_ok=True)
                guard_path = attempt / "guard.json"
                guard = batch.read_object(guard_path) if guard_path.is_file() else {}
                launched = type(guard.get("flight_returncode")) is int
                coverage = episode_coverage(output)
                rows.append({"directory": str(output), "launched": launched, "accepted": record["accepted"],
                             "diagnostic_episodes": coverage, "voided_reason": record.get("voided_reason"),
                             "errors": record.get("errors", [])})
                print(f"{output.name}: launched={launched} accepted={record['accepted']} diagnostic_episodes={coverage}",
                      flush=True)
                if not launched or record.get("voided_reason") in {
                    "host_disk_below_floor", "host_disk_probe_failed", "x1_gpu_unavailable", "x1_start_load_exceeded",
                }:
                    break
    finally:
        (root / "sample-status.json").write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
        with (root / "readback-replay.md").open("w", encoding="utf-8") as out:
            replay = subprocess.run([sys.executable, str(source / "scripts/x1_gimbal_readback_replay.py"),
                                     *map(str, started_roots or [root])], stdout=out, check=False)
        print(f"replay={root / 'readback-replay.md'} status={root / 'sample-status.json'}", flush=True)
    complete = len(rows) == 6 and all(row["launched"] and row["diagnostic_episodes"] for row in rows)
    return 0 if complete and replay.returncode == 0 else 1


def main():
    repo = Path(sys.argv[1])
    parser = argparse.ArgumentParser(description="Six X1 FW gimbal readback samples (Iowa / Rotterdam)")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan", action="store_true", help="validate the six local plans without Docker or SITL")
    mode.add_argument("--run", action="store_true", help="run six serial single attempts, then replay")
    parser.add_argument("--slot", type=int, required=True, choices=(5, 6, 7))
    parser.add_argument("--output-base", type=Path, default=Path("/data/scratch/x1-gimbal-diag"))
    parser.add_argument("--source-ref", default=SOURCE_REV, help="local Git revision containing PR #142")
    parser.add_argument("--image", help="local bridge-capable image override (default: X1 resume manifest)")
    args = parser.parse_args(sys.argv[2:])
    raw_gpu = os.environ.get("MULTIDETECT_SIM_ALLOW_GPUS", "").strip()
    if not re.fullmatch(r"[0-3]", raw_gpu):
        parser.error("MULTIDETECT_SIM_ALLOW_GPUS must name exactly one GPU index (0–3)")
    gpu = int(raw_gpu)
    if args.plan:
        with tempfile.TemporaryDirectory(prefix="x1-diag-plan-") as temp:
            root = Path(temp).resolve()
            source = root / "source"
            return sample(args, gpu, root, source, materialize(repo, args.source_ref, source))
    check_disk()
    base = args.output_base.resolve()
    base.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="x1-gimbal-diag-", dir=base))
    print(f"output={root}", flush=True)
    source = root / "source"
    return sample(args, gpu, root, source, materialize(repo, args.source_ref, source))


try:
    sys.exit(main())
except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
    sys.exit(f"x1-gimbal-diag-sample: {exc}")
PY
