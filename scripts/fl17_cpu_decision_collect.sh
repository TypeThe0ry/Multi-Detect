#!/usr/bin/env bash
set -euo pipefail
umask 077

source_tree=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
suite="$source_tree/scripts/run_x1_closed_loop_suite.sh"
python_bin=/data/projects/Multi-Detect-env/Multi-Detect/.venv-vlm/bin/python
checkpoint=/data/scratch/cx/altair/deliver/x1fl13-s57/lfm3-omni-2b-Q5_K_M.gguf
llama=/data/scratch/llama-b11998/build-cuda/bin/llama-server
world=/data/scratch/cx-wc-sampling/.tmp/x1-iowa-world
inventory=/data/scratch/cx-wc-sampling/.tmp/iowa-native-handoff.9E8AZ39D/bounds/iowa-obstacle-inventory.json
historical_plan=/data/projects/Multi-Detect-env/mdwt/x1-mf-live2/.tmp/x1-l57a/mc-battery-drop-return-long-57/attempt-01/preflight/result.json
case_id=${FL17_CASE:-mc-battery-drop-return-long-57}
case "$case_id" in
    mc-battery-drop-return-long-57) ;;
    mc-battery-drop-return-short-57)
        historical_plan=${FL17_SHORT_PLAN:?set FL17_SHORT_PLAN to the short-57 plan-only result.json}
        export FL17_ELECTRICAL_BOUNDS=${FL17_ELECTRICAL_BOUNDS:-$source_tree/configs/simulation/x1-sitl-electrical-counter-return-short-57.json}
        ;;
    mc-battery-drop-return-short-57-early)
        historical_plan=${FL17_SHORT_EARLY_PLAN:?set FL17_SHORT_EARLY_PLAN to the early plan-only result.json}
        export FL17_ELECTRICAL_BOUNDS=${FL17_ELECTRICAL_BOUNDS:-$source_tree/configs/simulation/x1-sitl-electrical-counter-return-short-57-early.json}
        ;;
    mc-battery-drop-return-inside-57)
        historical_plan=${FL17_INSIDE_PLAN:?set FL17_INSIDE_PLAN to the inside-57 plan-only result.json}
        export FL17_ELECTRICAL_BOUNDS=${FL17_ELECTRICAL_BOUNDS:-$source_tree/configs/simulation/x1-sitl-electrical-counter-return-inside-57.json}
        ;;
    *) echo 'FL17_CASE must be a scoped 57% return case' >&2; exit 2 ;;
esac
slot=${FL17_SLOT:-7}
port=${FL17_PORT:-9993}
mode=${1:---check}
[[ $# -le 1 && ( $mode == --check || $mode == --run ) ]] || { echo 'usage: fl17_cpu_decision_collect.sh [--check|--run]' >&2; exit 2; }
[[ $slot =~ ^[5-7]$ ]] || { echo 'FL17_SLOT must be 5, 6, or 7' >&2; exit 2; }
export PYTHONDONTWRITEBYTECODE=1
export PYTHONPATH="$source_tree/src:$source_tree"
export X1_START_GIB=60 X1_STOP_GIB=60
cd "$source_tree"
# The suite requires a new directory below its own .tmp. --check never creates it.
output="$source_tree/.tmp/fl17-return-$(date -u +%Y%m%dT%H%M%SZ)-$$"
args=(--wire-v2 --fl17-cpu-decision --case "$case_id" --slot "$slot" --port "$port"
      --checkpoint "$checkpoint" --llama-server "$llama" --world-root "$world"
      --site-inventory "$inventory" --retries 0 --output "$output")
"$python_bin" - "$historical_plan" "$inventory" "${args[@]}" <<'PY'
import json
import shutil
import sys
from pathlib import Path

from scripts.realworld.x1_site_evidence import bind_plan
from scripts.run_x1_closed_loop_suite import parse_args

free = shutil.disk_usage('/data').free
if free <= 60 * 2**30:
    raise SystemExit(f'/data free {free / 2**30:.2f} GiB; requires >60 GiB')
parsed, cases = parse_args(sys.argv[3:])
plan, inventory = (json.loads(Path(p).read_bytes()) for p in sys.argv[1:3])
binding = bind_plan(plan, inventory)
import os
from scripts import generate_x1_assumed_sim_bounds as assumptions
from scripts.run_x1_autonomy_demo import verified_assumed_mc_battery
from multidetect.sim_teacher.x1_sitl_electrical_counter import ENV

profile = assumptions.MC_BATTERY_CASE_PROFILES[cases[0].id]
if profile in assumptions.MC_SHORT_RETURN_PROFILES:
    scope = assumptions.MC_BATTERY_SCOPES[profile]
    verified_assumed_mc_battery(Path(scope.template), mission_first_profile=profile)
    if (plan["contingency_scenario"].get("mission_first_profile") != profile
            or binding["scope_sha256"] != scope.motion_sha256
            or binding["base_mission_sha256"] != scope.base_sha256
            or (profile in (assumptions.MC_SHORT_RETURN_EARLY_PROFILE, assumptions.MC_INSIDE_RETURN_PROFILE)
                and plan["contingency_scenario"].get("sha256") != scope.schedule_sha256)):
        raise SystemExit("short return preflight plan does not match the pinned scope")
if counter_path := os.environ.get(ENV):
    counter = assumptions.load_electrical_counter_bounds(Path(counter_path), profile_id=profile)
    if profile in assumptions.MC_SHORT_RETURN_PROFILES and counter.review_sha256 is not None:
        raise SystemExit("short return collection requires a shadow companion")
    print(f'electrical_counter={"reviewed" if counter.review_sha256 else "shadow"} sha256={counter.sha256}')
print(f'preflight=pass case={cases[0].id} slot={parsed.slots[0]} wire={parsed.decision_session_wire_version} '
      f'retries={parsed.retries} planner=cpu timing={parsed.fl17_cpu_decision} data_free_gib={free / 2**30:.2f} inventory_bind=pass')
PY
if [[ $mode == --check ]]; then
    exit 0
fi

# The worker inherits the flight flock and acquires the canonical GPU UUID lease itself.
exec 9>>/run/lock/md-x1-resume.lock
flock -n -x 9 || { echo 'X1 flight lock busy' >&2; exit 75; }
export MULTIDETECT_X1_FLIGHT_LOCK_FD=9
scratch=$(mktemp -d "$source_tree/.tmp/fl17-gpu.XXXXXXXX")
trap 'rm -f -- "$scratch/preflight.json"; rmdir -- "$scratch"' EXIT
selection=$("$python_bin" - "$scratch/preflight.json" <<'PY'
from pathlib import Path
import sys
from scripts.realworld import x1_gpu

allowed = x1_gpu.allowed_gpus()
indices = tuple(i for i in x1_gpu.ORDER if allowed is None or i in allowed)
idle = []
for i in indices:
    try:
        _, _, _, shared, reasons = x1_gpu.live_gpu(i)
    except (OSError, ValueError, RuntimeError):
        continue
    if not shared and not reasons:
        idle.append(i)
selection = x1_gpu.select(Path(sys.argv[1]), indices=idle, skip_leased=True)
if selection['gpu_shared_processes']:
    raise SystemExit('GPU became shared during selection')
print(selection['gpu_index'], selection['gpu_uuid'])
PY
)
read -r gpu uuid <<< "$selection"
export MULTIDETECT_SIM_ALLOW_GPUS="$gpu"
printf 'slot=%s gpu=%s uuid=%s output=%s\n' "$slot" "$gpu" "$uuid" "$output"
# No --cuda-device: llama-server runs on CPU and the only GPU lease is for SITL.
"$suite" "${args[@]}"
