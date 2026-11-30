"""Scoped X1 MC stress assumptions for wire-v2 SITL evidence."""

from dataclasses import asdict
from fractions import Fraction
from math import ceil, hypot, isfinite

from multidetect.autonomy.serialization import canonical_sha256, strict_json_loads
from multidetect.autonomy.x1_mission_first import Quality
from multidetect.autonomy.x1_sitl_policy import MC_BATTERY_FAULT_PCT
from multidetect.autonomy.x1_visible_calibration import _digest, position_truth_residual
from multidetect.autonomy.x1_visible_flight import FlightPreview
from multidetect.autonomy.x1_visible_recovery import (
    MCImmediateDescentEnvelope,
    MCRecoveryEnvelope,
    quantize,
)

from .x1_native_handoff import AUTO_LOITER

PROVENANCE = "ASSUMED_SIM_STRESS_CAP"
STATS_SHA256 = "f1592cf12bef6f453252ad4ecaf80f8201c6054fac2fc817d201fe25e5f4c13f"
# Maximum motor demand, rounded upward (not P95), and sample count from the
# pessimistic-demand reference replay in RESULT-motor-assumed.json.
PHASE_STATS = (("hover", 1139.928, 14053), ("climb", 1228.954, 21318), ("descent", 1148.843, 32634))
AVIONICS_W = 100
MARGIN = Fraction(5, 4)
CAP_W = 1700
RADIUS_M = 344
CAPTURE_S = 5
CAPTURE_M = 25
STILL_AIR_PROGRESS_MPS = 4
CRUISE_MAX_SPEED_MPS = 7
TOUCHDOWN_S = 85
TOUCHDOWN_MAX_SPEED_MPS = 2
ENTRY_SPEED_MPS = 5
LAND_ENTRY_SPEED_MPS = 2
# Independent deliberately low load for the sustainable-time *upper* bound.
# Only part of the scoped virtual energy-to-cutoff model, not a ULog result.
CONTROLLED_POWER_MIN_W = 300


def _power_ok(stats):
    if tuple(sorted(row[0] for row in stats)) != ("climb", "descent", "hover"):
        return False
    return all(
        type(n) is int
        and n > 0
        and type(w) in (int, float)
        and isfinite(w)
        and w > 0
        and ceil(MARGIN * (Fraction(str(w)) + AVIONICS_W) / 100) * 100 <= CAP_W
        for _, w, n in stats
    )


def sign_mc_stress(
    scope, path, *, home, dem_sha256, native, guards, truth_altitude_m, seed, stats=PHASE_STATS
):
    """Return independent RTL / AUTO.LAND assumptions bound to this entry."""
    cap, frame = scope.capability, scope.frame
    obs, truth = scope.position, scope.position_truth
    if (
        cap.profile_id not in MC_BATTERY_FAULT_PCT
        or not scope.verified()
        or seed != 91000
        or dem_sha256 != cap.dem_sha256
        or scope.wind_upper_mps != 0
        or path.frame != frame
        or truth is None
        or obs != truth.observation
        or obs is None
        or obs.fix_ne_m != path.point_ne_amsl[:2]
        or (obs.source_us, obs.received_us, obs.timebase)
        != (path.source_us, path.received_us, path.timebase)
        or path.position_truth_sha256 != truth.truth_source_sha256
        or not _digest(path.source_sha256)
        or dict(path.native_parameters) != native
        or native.get("MPC_XY_CRUISE") != 5
        or native.get("RTL_TYPE") != 0
        or native.get("RTL_LAND_DELAY") != 0
        or path.px4_mode != AUTO_LOITER
        or not _power_ok(stats)
    ):
        return None, None, None
    template = strict_json_loads(scope.template_bytes, name="MC stress template")
    parameters = scope.parameters
    if (
        native != template["px4_native_parameters"]["value"]
        or tuple(template["mc_battery"]["home_ne_amsl_m"]) != home
        or canonical_sha256(
            {**guards, "SIM_BAT_DRAIN": parameters.drain_s, "SIM_BAT_MIN_PCT": parameters.floor_pct}
        )
        != frame.parameter_sha256
        or (residual := position_truth_residual(truth)) is None
        or residual > obs.fix_and_sync_bound_m
    ):
        return None, None, None
    entry = path.point_ne_amsl
    # Allow the same 20.5 m maximum entry error admitted by PR150.
    entry_error = 20.5
    if (
        not all(
            isfinite(v)
            for v in (
                *home,
                *entry,
                truth_altitude_m,
                path.altitude_error_m,
                path.ground_speed_upper_mps,
            )
        )
        or not 0 <= path.altitude_error_m <= 3
        or abs(entry[2] - truth_altitude_m) > path.altitude_error_m
        or not 0 <= path.ground_speed_upper_mps <= ENTRY_SPEED_MPS
        or hypot(entry[0] - home[0], entry[1] - home[1]) + entry_error > RADIUS_M
        or not 0 < entry[2] - path.altitude_error_m - home[2]
        or entry[2] + path.altitude_error_m - home[2] > 90
    ):
        return None, None, None
    common = manifest = {
        "provenance": PROVENANCE,
        "frame": asdict(frame),
        "scope_sha256": cap.scope_sha256,
        "template_sha256": cap.template_sha256,
        "profile_sha256": cap.airframe_profile_sha256,
        "site_bounds_sha256": cap.site_bounds_sha256,
        "dem_sha256": dem_sha256,
        "native_readback": native,
        "parameter_readback": guards,
        "battery_readback": asdict(scope.parameters),
        "wind_upper_mps": scope.wind_upper_mps,
        "radius_m": RADIUS_M,
        "seed": seed,
        "estimate_path_sha256": path.source_sha256,
        "truth_sha256": path.position_truth_sha256,
        "entry": entry,
        "home": home,
        "truth_altitude_m": truth_altitude_m,
        "entry_error_m": entry_error,
        "entry_altitude_error_m": path.altitude_error_m,
        "entry_speed_upper_mps": path.ground_speed_upper_mps,
        "stats_sha256": STATS_SHA256,
        "phase_stats": stats,
        "max_avionics_w": AVIONICS_W,
        "margin": float(MARGIN),
        "cap_w": CAP_W,
    }
    rtl = descent = None
    if (
        "return" in path.verified_native_actions
        and path.native_home_ne_amsl == home
        # This model has bounded capture but no separate prolonged RTL climb.
        and entry[2] - path.altitude_error_m >= home[2] + native["RTL_RETURN_ALT"] + 1
    ):
        rtl_manifest = dict(
            manifest,
            action="return",
            phases={
                "capture": [CAPTURE_S, ENTRY_SPEED_MPS, CAPTURE_M],
                "cruise": [STILL_AIR_PROGRESS_MPS, CRUISE_MAX_SPEED_MPS],
                "touchdown": [TOUCHDOWN_S, TOUCHDOWN_MAX_SPEED_MPS],
            },
        )
        rtl = MCRecoveryEnvelope(
            frame,
            canonical_sha256(rtl_manifest),
            entry,
            home,
            entry_error,
            path.altitude_error_m,
            ENTRY_SPEED_MPS,
            0,
            CAPTURE_S,
            ENTRY_SPEED_MPS,
            STILL_AIR_PROGRESS_MPS,
            CRUISE_MAX_SPEED_MPS,
            TOUCHDOWN_S,
            TOUCHDOWN_MAX_SPEED_MPS,
            CAP_W,
            CAP_W,
            CAP_W,
            provenance=PROVENANCE,
            capture_radius_m=CAPTURE_M,
        )
        manifest = dict(manifest, rtl=rtl_manifest["phases"], rtl_sha256=rtl.certification_sha256)
    if (
        "land-now" in path.verified_native_actions
        and path.ground_speed_upper_mps <= LAND_ENTRY_SPEED_MPS
    ):
        # The native sweep independently checks the site, pad disk and clearance.
        land_phases = {"entry": LAND_ENTRY_SPEED_MPS, "full_sweep_seconds": TOUCHDOWN_S}
        descent_manifest = {**common, "action": "land-now", "phases": land_phases}
        descent = MCImmediateDescentEnvelope(
            frame,
            canonical_sha256(descent_manifest),
            entry,
            CAP_W,
            provenance=PROVENANCE,
            max_seconds=TOUCHDOWN_S,
        )
        manifest = dict(manifest, land_now=land_phases, land_now_sha256=descent.source_sha256)
    return rtl, descent, manifest if rtl is not None or descent is not None else None


def cutoff_preview(capture, proof, *, mode):
    """ASSUMED_SIM virtual cutoff, emitting only the non-emergency tag 0."""
    manifest, raw = capture.mc_stress_manifest, capture.raw_battery
    b = proof.b
    if (
        mode != "mc"
        or manifest is None
        or raw is None
        or b is None
        or proof.quality is not Quality.VERIFIED
    ):
        return FlightPreview("no_registered_propulsion_cutoff_or_loss_envelope")
    params = capture.scope.parameters
    emergency = manifest["parameter_readback"].get("BAT_EMERGEN_THR")
    if emergency != 0.05:
        return FlightPreview("mc_virtual_cutoff_threshold_unproven")
    cutoff_soc = max(Fraction(str(emergency)), Fraction(params.floor_pct) / 100)
    # Use minimum pack voltage for earliest modeled exhaustion at a fixed Wh
    # reading. Same energy normalization as the existing battery proof.
    cutoff_wh = Fraction("95.04") * cutoff_soc
    lo, hi = (max(Fraction(0), Fraction(str(w)) - cutoff_wh) for w in b)
    span = quantize(3600 * lo / CAP_W, 3600 * hi / CONTROLLED_POWER_MIN_W)
    if span is None or span[0] == 0:
        return FlightPreview("mc_virtual_cutoff_positive_window_unproven")
    contract = dict(
        basis="ASSUMED_SIM",
        model="MC_VIRTUAL_CUTOFF",
        scope=manifest,
        cutoff_soc=str(cutoff_soc),
        min_w=CONTROLLED_POWER_MIN_W,
        max_w=CAP_W,
    )
    return FlightPreview(
        "mc_assumed_sim_virtual_cutoff",
        (0, *span),
        source_sha256=canonical_sha256([contract, asdict(raw), b]),
        dynamics_sha256=canonical_sha256(contract),
        source_us=raw.source_us,
        received_us=raw.received_us,
    )
