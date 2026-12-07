"""Explicit still-air return bounds for the goal SITL preview."""

from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from math import inf, nextafter
from pathlib import Path

from multidetect.autonomy.serialization import canonical_sha256, strict_json_loads
from multidetect.autonomy.x1_sitl_policy import MC_LONG_RETURN_PROFILE
from multidetect.autonomy.x1_visible_battery import _scalar
from multidetect.autonomy.x1_visible_calibration import BASIS, _digest
from multidetect.autonomy.x1_visible_recovery import (
    JMask, MCLongPhaseBinding, MCRecoveryEnvelope, MC_LONGPHASE_DISTANCE_M, MC_LONGPHASE_HEIGHT_M,
    MC_LONGPHASE_PROVENANCE, MC_LONGPHASE_SPEED_MPS, mc_longphase_entry_in_domain,
    mc_longphase_frame_evidence_sha256,
)

LABEL = "observed-path upper bound, SITL-only, still-air only"
APPROVAL_SCHEMA = "x1.goal-mc-longphase-approval.v1"
MODEL_SCHEMA = "x1.goal-mc-longphase-model.v1"
LIMITS = {"chord_m": MC_LONGPHASE_DISTANCE_M, "height_m": list(MC_LONGPHASE_HEIGHT_M),
          "speed_mps": MC_LONGPHASE_SPEED_MPS, "wind_mps": 0}
ENTRY_GAPS = frozenset(("return", reason) for reason in (
    "mc_phase_envelope_does_not_cover_entry", "mc_phase_envelope_missing", "mc_position_truth_missing",
))
MAX_APPROVAL_BYTES = 256 * 1024
# The goal harness itself is deliberately not an evidence-verifier input: pinning
# it would invalidate an approval for unrelated harness maintenance edits.
VERIFIER_SOURCE_PATHS = (
    "scripts/x1_mc_long_envelope.py", "scripts/x1_mc_native_energy.py",
    "scripts/x1_phase_cell_audit.py", "scripts/x1_touchdown_certification.py",
    "scripts/x1_phase_cell_scope.py", "scripts/x1_phase_cell_collect.py",
    "src/multidetect/sim_teacher/x1_sitl_electrical_counter.py",
    "src/multidetect/autonomy/x1_visible_recovery.py",
    "src/multidetect/sim_teacher/x1_visible_paths.py",
)


def approval_content_sha256(model, decision):
    """Bind the human decision to the model pin without changing the model payload."""
    return canonical_sha256({"decision": decision, "model": model})


def current_verifier_source_sha256():
    root = Path(__file__).resolve().parents[3]
    return {name: sha256((root / name).read_bytes()).hexdigest() for name in VERIFIER_SOURCE_PATHS}


def _valid_decision(decision):
    if not isinstance(decision, dict):
        return False
    if any(not isinstance(decision.get(key), str) or not decision[key].strip()
           for key in ("approved_by", "date", "reference")):
        return False
    scope = decision.get("scope")
    return (isinstance(scope, str) and "sitl-only" in scope.casefold()
            and "still-air" in scope.casefold())


def _model_evidence_matches(model):
    # Import the verifier helpers only during approval load, not at module import.
    from scripts import x1_mc_long_envelope as replay

    evidence = model["evidence"]
    cells = evidence["cells"]
    if not isinstance(cells, list) or len(cells) != 10 or len(replay.CELL_REVIEWS) != 10:
        return False
    expected_cells = [{"cell": cell, "compute_review_sha256": digest}
                      for cell, digest in sorted(replay.CELL_REVIEWS.items())]
    if model["approved_cells"] != expected_cells:
        return False
    observed_cells = sorted(
        ({"cell": cell["cell"], "compute_review_sha256": cell["compute_review_sha256"]} for cell in cells),
        key=lambda item: item["cell"],
    )
    if observed_cells != expected_cells:
        return False
    if evidence["verifier_source_sha256"] != current_verifier_source_sha256():
        return False

    home = tuple(model["home_ne_amsl"])
    pins = model["pins"]
    if any(tuple(cell["home_ne_amsl"]) != home or cell["pins"] != pins for cell in cells):
        return False
    fit = dict(replay._fit(cells), entry_speed_mps=MC_LONGPHASE_SPEED_MPS,
               cruise_min_progress_mps=replay.PROGRESS_MPS,
               cruise_max_path_speed_mps=replay.PATH_SPEED_MPS)
    if model["fit"] != fit:
        return False
    unbound = MCRecoveryEnvelope(None, "0" * 64, home, home, wind_upper_mps=0, **fit)
    return model["coverage"] == replay._coverage(unbound, cells)


@dataclass(frozen=True)
class GoalLongPhase:
    model_sha256: str
    home: tuple
    pins: dict
    fit: dict

    @classmethod
    def load(cls, path, expected_file_sha256):
        """Read once at goal setup. Missing, changed or malformed approvals abstain."""
        if path is None or not _digest(expected_file_sha256):
            return None
        try:
            with Path(path).open("rb") as stream:
                data = stream.read(MAX_APPROVAL_BYTES + 1)
            if len(data) > MAX_APPROVAL_BYTES or sha256(data).hexdigest() != expected_file_sha256:
                return None
            approval = strict_json_loads(data, name="goal longphase approval")
            if (not isinstance(approval, dict)
                    or set(approval) != {"schema", "decision", "model_sha256", "model"}
                    or approval["schema"] != APPROVAL_SCHEMA):
                return None
            decision, model = approval["decision"], approval["model"]
            model_pin = approval["model_sha256"]
            if (not _valid_decision(decision)
                    or not isinstance(model, dict)
                    or model["schema"] != MODEL_SCHEMA or model["basis"] != BASIS or model["label"] != LABEL
                    or model["profile_id"] != MC_LONG_RETURN_PROFILE or model["limits"] != LIMITS
                    or approval_content_sha256(model, decision) != model_pin
                    or not _model_evidence_matches(model)):
                return None
            return cls(model_pin, tuple(model["home_ne_amsl"]), model["pins"], model["fit"])
        except Exception:
            # Approval input is untrusted. Any malformed evidence or verifier failure abstains.
            return None

    def bind(self, captured):
        """Derive the expected certificate from the approved fit and trusted live readback."""
        if captured is None:
            return None
        scope, path = captured.capture.scope, captured.capture.path
        manifest = captured.capture.position_truth_manifest
        if (path is None or path.frame != scope.frame or scope.wind_upper_mps != 0
                or scope.position_truth is None or manifest is None
                or scope.frame.fault_generation != 1
                or path.native_home_ne_amsl != self.home or not scope.verified()):
            return None
        cap, identity = scope.capability, scope.frame.identity
        if (cap.profile_id != MC_LONG_RETURN_PROFILE or identity.transport != "isolated-sitl"
                or (identity.image_id, identity.px4_revision, identity.world_sha256,
                    cap.dem_sha256, cap.airframe_profile_sha256) != tuple(self.pins[k] for k in (
                        "image_id", "px4_commit", "world_sha256", "dem_sha256", "airframe_profile_sha256"))):
            return None
        try:
            truth = scope.position_truth
            if (manifest["schema"] != "x1-position-truth/v2" or manifest["path_sha256"] != path.source_sha256
                    or truth.observation != scope.position or not _digest(truth.truth_source_sha256)
                    or canonical_sha256(manifest) != truth.truth_source_sha256):
                return None
            # Join the observed vertical residual to this decision frame. Use the same
            # 3 m/s vertical transport allowance as the provider, plus one GNSS mm.
            delta_us = abs(scope.frame.hrt_us - truth.truth_source_us)
            vertical = nextafter(abs(path.point_ne_amsl[2] - manifest["truth_ne_amsl"][2])
                                 + 3 * delta_us / 1_000_000 + 0.001, inf)
            if not (0 <= vertical <= min(path.altitude_error_m, self.fit["altitude_error_m"])):
                return None
            path = replace(path, altitude_error_m=vertical, position_truth_sha256=truth.truth_source_sha256)
            if not mc_longphase_entry_in_domain(path.point_ne_amsl, self.home, _scalar(vertical),
                                                _scalar(path.ground_speed_upper_mps), 0):
                return None
            binding = MCLongPhaseBinding(mc_longphase_frame_evidence_sha256(self.model_sha256, path, self.home),
                                         path.position_truth_sha256, self.model_sha256)
            fields = dict(self.fit, entry_ne_amsl=path.point_ne_amsl, home_ne_amsl=self.home, wind_upper_mps=0,
                          basis=BASIS, provenance=MC_LONGPHASE_PROVENANCE, capture_radius_m=None)
            expected = canonical_sha256(dict(fields, frame=asdict(path.frame), longphase=asdict(binding)))
            envelope = MCRecoveryEnvelope(**fields, frame=path.frame, longphase=binding, certification_sha256=expected)
        except (IndexError, KeyError, TypeError, ValueError):
            return None
        path = replace(path, mc_recovery=envelope, mc_longphase_certification_sha256=expected,
                       mc_longphase_model_sha256=self.model_sha256)
        return replace(captured, capture=replace(captured.capture, path=path))

    def preview_row(self, baseline, preview, frame, *, on_error=None):
        if baseline is None or ENTRY_GAPS.isdisjoint(baseline.gaps):
            return None
        inputs = frame.mission_first_inputs
        capture = self.bind(inputs.visible_proof)
        if capture is None:
            return None
        try:
            candidate = preview(replace(frame, mission_first_inputs=replace(inputs, visible_proof=capture)),
                                goal_only=True)
        except Exception as exc:
            if on_error is not None:
                on_error(exc)
            return None
        expected = capture.capture.path.mc_longphase_certification_sha256
        if candidate is None:
            return None
        for path in candidate.paths:
            if path.action == "return" and path.bounds_sha256 == expected and path.j[1] is not None:
                # This row supplies demand to the goal layer. It grants no dispatch authority.
                return {"return_row": [0, *path.j[:-1], int(path.j[-1] & ~JMask.ACTION_EXECUTABLE)],
                        "label": LABEL, "basis": BASIS, "model_sha256": self.model_sha256,
                        "certification_sha256": expected, "frame_id": frame.frame_id}
        return None
