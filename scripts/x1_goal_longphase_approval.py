"""Replay PR 270's archived evidence and issue the December 7 goal adoption record."""

import argparse
from hashlib import sha256
from pathlib import Path

from multidetect.autonomy.serialization import canonical_json
from multidetect.autonomy.x1_sitl_policy import MC_LONG_RETURN_PROFILE
from multidetect.autonomy.x1_visible_recovery import MC_LONGPHASE_SPEED_MPS, MCRecoveryEnvelope
from multidetect.sim_teacher.x1_goal_longphase import (
    APPROVAL_SCHEMA, BASIS, LABEL, LIMITS, MAX_APPROVAL_BYTES, MODEL_SCHEMA,
    approval_content_sha256,
)
from scripts import x1_mc_long_envelope as replay

DECISION = {
    "date": "2026-12-07",
    "approved_by": "coordinator",
    "delegated_by": "TT",
    "scope": "SITL-only; still-air only",
    "reference": (
        "Decision (TT delegated to the coordinator; coordinator decided 12-07): ADOPT the long-distance MC return "
        "envelope (merged PR 270: scripts/x1_mc_long_envelope.py, MC_LONGPHASE_PROVENANCE and "
        "MCRecoveryEnvelope.longphase in src/multidetect/autonomy/x1_visible_recovery.py, the longphase branch of "
        "_mc_return_envelope_bound/_bound_path in src/multidetect/sim_teacher/x1_visible_paths.py; spec "
        "docs/altair/LONGPHASE_MODEL_SPEC.md) ONLY for the goal-mode SITL harness, so the real long-57 fault (~202 m "
        "from HOME) can yield a return row for the goal layer."
    ),
}


def make_approval(evidence):
    cells = evidence["cells"]
    approved_cells = [{"cell": cell, "compute_review_sha256": digest}
                      for cell, digest in sorted(replay.CELL_REVIEWS.items())]
    replay.require([{"cell": c["cell"], "compute_review_sha256": c["compute_review_sha256"]} for c in cells]
                   == approved_cells, "archive does not match the approved cell list")
    home = tuple(cells[0]["home_ne_amsl"])
    pins = cells[0]["pins"]
    replay.require(all(c["pins"] == pins and tuple(c["home_ne_amsl"]) == home for c in cells),
                   "archive HOME or physical pin mismatch")
    fit = dict(replay._fit(cells), entry_speed_mps=MC_LONGPHASE_SPEED_MPS,
               cruise_min_progress_mps=replay.PROGRESS_MPS, cruise_max_path_speed_mps=replay.PATH_SPEED_MPS)
    # _coverage rebinds each measured entry and only compares the frame with itself.
    unbound = MCRecoveryEnvelope(None, '0' * 64, home, home, wind_upper_mps=0, **fit)
    model = dict(schema=MODEL_SCHEMA, basis=BASIS, label=LABEL, profile_id=MC_LONG_RETURN_PROFILE,
                 home_ne_amsl=home, pins=pins, fit=fit, limits=LIMITS, approved_cells=approved_cells,
                 evidence=evidence, coverage=replay._coverage(unbound, cells),
                 margins=dict(power_multiplier=float(replay.POWER_MARGIN), time_multiplier=float(replay.TIME_MARGIN),
                              c1_entry_error_floor_m=replay.C1_ENTRY_ERROR_M, home_datum_error_m=1),
                 wind_declaration="The ten reviewed measurements and this adoption cover still air only (0 m/s).")
    return dict(schema=APPROVAL_SCHEMA, decision=DECISION,
                model_sha256=approval_content_sha256(model, DECISION), model=model)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        output = args.output.resolve()
        replay.require(not output.is_relative_to(replay.ROOT), "approval must be outside the product worktree")
        approval = make_approval(replay.collect_evidence(args.archive))
        data = (canonical_json(approval) + '\n').encode('utf-8')
        replay.require(len(data) <= MAX_APPROVAL_BYTES, "approval exceeds the harness read limit")
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open('xb') as stream:
            stream.write(data)
        replay.require(output.read_bytes() == data, "approval readback mismatch")
        print(f"{output}\nmodel_sha256={approval['model_sha256']}\nfile_sha256={sha256(data).hexdigest()}")
    except (OSError, KeyError, TypeError, ValueError) as exc:
        parser.exit(1, f"goal longphase approval refused: {exc}\n")


if __name__ == '__main__':
    main()
