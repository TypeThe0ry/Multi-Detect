"""Scoped X1 MC stress assumptions for wire-v2 SITL evidence."""

from dataclasses import asdict
from fractions import Fraction
from math import ceil, hypot, isfinite

from multidetect.autonomy.serialization import canonical_sha256, strict_json_loads
from multidetect.autonomy.x1_mission_first import Quality
from multidetect.autonomy.x1_visible_battery import _scalar
from multidetect.autonomy.x1_sitl_policy import (
    MC_BATTERY_FAULT_PCT, MC_BATTERY_PROFILE_ID, MC_LONG_RETURN_PROFILE, MC_RETURN_57_PROFILES,
)
from multidetect.autonomy.x1_visible_calibration import _digest, chord_upper_m, position_truth_residual
from multidetect.autonomy.x1_visible_flight import FlightPreview
from multidetect.autonomy.x1_visible_recovery import (
    MCImmediateDescentEnvelope,
    MCRecoveryEnvelope,
    quantize,
)

from .x1_native_handoff import AUTO_LOITER

LEGACY_PROVENANCE = "ASSUMED_SIM_STRESS_CAP"
PROVENANCE = "ASSUMED_SIM_PHASE_CAPS"
STATS_SHA256 = "f1592cf12bef6f453252ad4ecaf80f8201c6054fac2fc817d201fe25e5f4c13f"
# Maximum motor demand, rounded upward (not P95), and sample count from the
# pessimistic-demand reference replay in RESULT-motor-assumed.json.
PHASE_STATS = (("hover", 1139.928, 14053), ("climb", 1228.954, 21318), ("descent", 1148.843, 32634))
AVIONICS_W = 100
MARGIN = Fraction(5, 4)
LEGACY_CAP_W = 1700
RADIUS_M = 344
CAPTURE_S = 5
CAPTURE_M = 25
LEGACY_PROGRESS_MPS = 4
CRUISE_MAX_SPEED_MPS = 7
LEGACY_TOUCHDOWN_S = 85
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
        and ceil(MARGIN * (Fraction(str(w)) + AVIONICS_W) / 100) * 100 <= LEGACY_CAP_W
        for _, w, n in stats
    )



# Pessimistic demand reference at 20 mΩ, not the rejected 60 mΩ solve.
# Each tuple is (profile field, replay phase, P95 W, peak W, sample count).
# The archived classifier has no dedicated MC translation or touchdown class.
PHASE_REPLAY = {
    "hover": ("hover_power_w", "mc_hover", 935.8514814846549, 1139.9274051372383, 14053),
    "climb": ("climb_power_w", "mc_climb", 870.4105976187994, 1228.9538541951092, 21318),
    "cruise": ("cruise_power_w", "mc_hover", 935.8514814846549, 1139.9274051372383, 14053),
    "descent": ("descent_power_w", "mc_descent", 866.2596732869137, 1148.8424118563166, 32634),
    "touchdown": ("hover_power_w", "mc_descent", 866.2596732869137, 1148.8424118563166, 32634),
}
P95_MARGIN = Fraction(11, 10)
TOUCHDOWN_SETTLE_S = 5
MAX_ENTRY_AGL_M = 90
HOME_DATUM_ERROR_M = 1


def _phase_power(profile_bytes, factor, replay):
    if (type(factor) not in (int, float) or not 1 <= factor <= 3
            or replay != PHASE_REPLAY):
        return None
    try:
        endurance = strict_json_loads(profile_bytes, name="MC phase profile")["endurance"]
        caps = {}
        for phase, (field, _, p95, peak, _) in replay.items():
            watts = endurance[field]
            if type(watts) not in (int, float) or not isfinite(watts) or watts <= 0:
                return None
            caps[phase] = ceil(max(Fraction(str(watts)) * Fraction(str(factor)),
                                   Fraction(str(p95)) * P95_MARGIN, Fraction(str(peak))) + AVIONICS_W)
        return caps
    except (TypeError, ValueError, KeyError, OverflowError):
        return None


def _landing_phases(entry_agl_hi, native):
    # Only the still-air controller model admits these descent rates. Use the
    # slower rate across the full blend region, and charge crawl even if no
    # range reading is available to trigger it. Include contact/settle time.
    height = Fraction(str(entry_agl_hi))
    slow_height = min(height, Fraction(str(native["MPC_LAND_ALT1"])))
    crawl_height = min(slow_height, Fraction(str(native["MPC_LAND_ALT3"])))
    descent = (height - slow_height) / Fraction(str(native["MPC_Z_V_AUTO_DN"]))
    descent += (slow_height - crawl_height) / Fraction(str(native["MPC_LAND_SPEED"]))
    descent += crawl_height / Fraction(str(native["MPC_LAND_CRWL"]))
    return {"descent": ceil(descent), "touchdown": TOUCHDOWN_SETTLE_S}


def sign_mc_stress(
    scope, path, *, home, dem_sha256, native, guards, truth_altitude_m, seed, stats=PHASE_STATS,
    phase_replay=None, diagnostics=None,
):
    """Return independent RTL / AUTO.LAND assumptions bound to this entry."""
    cap, frame = scope.capability, scope.frame
    obs, truth = scope.position, scope.position_truth
    # Keep the archived/default 17% scope on its original envelope.
    legacy = cap.profile_id == MC_BATTERY_PROFILE_ID
    def rejected(stage, checks):
        failures = [name for name, passed in checks if not passed]
        if diagnostics is not None and failures:
            diagnostics[stage] = failures
        return bool(failures)

    if rejected("scope_rejections", (
        ("mc_battery_profile_unregistered", cap.profile_id in MC_BATTERY_FAULT_PCT),
        ("verified_sitl_readback_missing", scope.verified()),
        ("seed_mismatch", seed == 91000),
        ("dem_binding_mismatch", dem_sha256 == cap.dem_sha256),
        ("still_air_unverified", type(scope.wind_upper_mps) in (int, float) and scope.wind_upper_mps == 0),
        ("same_frame_path_missing", path.frame == frame),
        ("same_frame_truth_missing", obs is not None and truth is not None and obs == truth.observation),
        ("estimate_path_position_mismatch", obs is not None and obs.fix_ne_m == path.point_ne_amsl[:2]),
        ("estimate_path_clock_mismatch", obs is not None and (obs.source_us, obs.received_us, obs.timebase)
         == (path.source_us, path.received_us, path.timebase)),
        ("path_truth_digest_mismatch", truth is not None
         and path.position_truth_sha256 == truth.truth_source_sha256),
        ("path_digest_missing", _digest(path.source_sha256)),
        ("effective_native_parameters_mismatch", dict(path.native_parameters) == native),
        ("native_rtl_parameters_unsupported",
         native.get("MPC_XY_CRUISE") == 5 and native.get("RTL_TYPE") == 0 and native.get("RTL_LAND_DELAY") == 0),
        ("auto_loiter_unverified", path.px4_mode == AUTO_LOITER),
        ("legacy_power_stats_invalid", not legacy or _power_ok(stats)),
    )):
        return None, None, None
    template = strict_json_loads(scope.template_bytes, name="MC stress template")
    parameters = scope.parameters
    residual = position_truth_residual(truth)
    if rejected("binding_rejections", (
        ("native_template_mismatch", native == template["px4_native_parameters"]["value"]),
        ("home_template_datum_mismatch", tuple(template["mc_battery"]["home_ne_amsl_m"]) == home),
        ("parameter_digest_mismatch", canonical_sha256(
            {**guards, "SIM_BAT_DRAIN": parameters.drain_s, "SIM_BAT_MIN_PCT": parameters.floor_pct}
        ) == frame.parameter_sha256),
        ("truth_residual_outside_bound", residual is not None and residual <= obs.fix_and_sync_bound_m),
    )):
        return None, None, None
    entry = path.point_ne_amsl
    # This stress-cap assumption is confined to the fixed PR2a envelope
    # admitted by PR150.
    entry_error = 20.5
    if rejected("entry_rejections", (("entry_measurement_non_finite", all(isfinite(v) for v in (
        *home, *entry, truth_altitude_m, path.altitude_error_m, path.ground_speed_upper_mps,
    ))),)):
        return None, None, None
    altitude_error = path.altitude_error_m
    height = entry[2] - home[2]
    nominal_radius = hypot(entry[0] - home[0], entry[1] - home[1])
    radius = nominal_radius + entry_error
    if diagnostics is not None:
        diagnostics["entry"] = {"ground_speed_upper_mps": path.ground_speed_upper_mps,
                                "ground_speed_limit_mps": ENTRY_SPEED_MPS,
                                "land_now_ground_speed_limit_mps": LAND_ENTRY_SPEED_MPS,
                                "radius_upper_m": radius, "radius_limit_m": RADIUS_M,
                                "altitude_error_m": altitude_error, "altitude_error_limit_m": 3,
                                "truth_vertical_error_m": abs(entry[2] - truth_altitude_m),
                                "agl_lower_m": height - altitude_error, "agl_upper_m": height + altitude_error,
                                "agl_limit_m": MAX_ENTRY_AGL_M}
        if cap.profile_id == MC_LONG_RETURN_PROFILE:
            limits = template["mc_continue_speed"]["value"]
            diagnostics["entry"].update(
                nominal_radius_m=nominal_radius, required_nominal_radius_m=limits["entry_radius_m"],
                nominal_height_above_home_m=height,
                required_nominal_height_above_home_m=limits["entry_height_above_home_m"],
            )
    if rejected("entry_rejections", (
        ("altitude_error_bound_exceeded", 0 <= altitude_error <= 3),
        ("truth_vertical_error_exceeded", abs(entry[2] - truth_altitude_m) <= altitude_error),
        ("entry_speed_exceeded", 0 <= path.ground_speed_upper_mps <= ENTRY_SPEED_MPS),
        ("entry_radius_exceeded", radius <= RADIUS_M),
        ("positive_entry_agl_unverified", 0 < entry[2] - altitude_error - home[2]),
        # Keep the exact arithmetic used for admission.
        ("entry_agl_exceeded", entry[2] + altitude_error - home[2] <= MAX_ENTRY_AGL_M),
    )):
        return None, None, None
    if cap.profile_id in MC_RETURN_57_PROFILES:
        limits = template["mc_continue_speed"]["value"]
        radius_min, radius_max = limits["entry_radius_m"]
        height_min, height_max = limits["entry_height_above_home_m"]
        if diagnostics is not None:
            diagnostics["entry"].update(
                nominal_radius_m=nominal_radius, required_nominal_radius_m=[radius_min, radius_max],
                nominal_height_above_home_m=height,
                required_nominal_height_above_home_m=[height_min, height_max],
            )
        if rejected("long_return_rejections", (
            ("fault_generation_or_floor_mismatch",
             frame.fault_generation == 1 and parameters.floor_pct == MC_BATTERY_FAULT_PCT[cap.profile_id]),
            ("entry_outside_near_home_band", radius_min <= nominal_radius <= radius_max),
            ("entry_outside_transit_height_band", height_min <= height <= height_max),
        )):
            return None, None, None
    progress = LEGACY_PROGRESS_MPS if legacy else native["MPC_XY_CRUISE"]
    provenance = LEGACY_PROVENANCE if legacy else PROVENANCE
    if legacy:
        capture_w = cruise_w = terminal_w = LEGACY_CAP_W
        terminal_s = LEGACY_TOUCHDOWN_S
        power_manifest = {"phase_stats": stats, "max_avionics_w": AVIONICS_W,
                          "margin": float(MARGIN), "cap_w": LEGACY_CAP_W}
    else:
        config = template.get("mc_phase_caps", {})
        if rejected("phase_rejections", (
            ("phase_cap_config_missing_or_invalid",
             isinstance(config, dict) and set(config) == {"profile_safety_factor"}),
            *((f"native_descent_parameter:{key}", native.get(key) == value) for key, value in {
                "MPC_Z_V_AUTO_DN": 1.5, "MPC_LAND_SPEED": 0.7, "MPC_LAND_ALT1": 10.0,
                "MPC_LAND_ALT3": 1.0, "MPC_LAND_CRWL": 0.3,
            }.items()),
        )):
            return None, None, None
        factor = config["profile_safety_factor"]
        replay = PHASE_REPLAY if phase_replay is None else phase_replay
        caps = _phase_power(scope.profile_bytes, factor, replay)
        if rejected("phase_rejections", (("phase_replay_or_profile_power_invalid", caps is not None),)):
            return None, None, None
        # HOME_POSITION is admitted with up to 1 m vertical datum error.
        entry_agl_hi = entry[2] + path.altitude_error_m - home[2] + HOME_DATUM_ERROR_M
        if diagnostics is not None:
            diagnostics["entry"]["agl_plus_home_datum_upper_m"] = entry_agl_hi
        if rejected("phase_rejections", (("entry_agl_including_home_datum_exceeded",
                                          entry_agl_hi <= MAX_ENTRY_AGL_M),)):
            return None, None, None
        landing = _landing_phases(entry_agl_hi, native)
        terminal_s = sum(landing.values())
        # RTL has one terminal slot. Round its time-weighted cap upward so
        # the energy still covers each independently budgeted terminal phase.
        terminal_w = ceil(Fraction(sum(caps[p] * t for p, t in landing.items()), terminal_s))
        capture_w = max(caps["hover"], caps["climb"])
        cruise_w = caps["cruise"]
        power_manifest = {
            "profile_safety_factor": factor, "p95_safety_factor": float(P95_MARGIN),
            "phase_replay": replay, "phase_caps_w": caps, "max_avionics_w": AVIONICS_W,
            "entry_agl_upper_m": entry_agl_hi, "terminal_phase_seconds": landing,
            "terminal_equivalent_cap_w": terminal_w, "cap_w": max(caps.values()),
        }
        if diagnostics is not None:
            diagnostics["land_now_phase_caps_w"] = {phase: caps[phase] for phase in landing}
    common = manifest = {
        "provenance": provenance,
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
        **power_manifest,
    }
    rtl = descent = None
    if not rejected("return_rejections", (
        ("native_return_readback_missing", "return" in path.verified_native_actions),
        ("fresh_native_home_missing_or_mismatched", path.native_home_ne_amsl == home),
        # This model has bounded capture but no separate prolonged RTL climb.
        ("native_rtl_entry_below_return_altitude",
         "return" not in path.verified_native_actions or path.native_home_ne_amsl != home
         or entry[2] - path.altitude_error_m >= home[2] + native["RTL_RETURN_ALT"] + 1),
    )):
        rtl_manifest = dict(
            manifest,
            action="return",
            phases={
                "capture": [CAPTURE_S, ENTRY_SPEED_MPS, CAPTURE_M],
                "cruise": [progress, CRUISE_MAX_SPEED_MPS],
                "touchdown": [terminal_s, TOUCHDOWN_MAX_SPEED_MPS],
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
            0 if legacy else scope.wind_upper_mps,
            CAPTURE_S,
            ENTRY_SPEED_MPS,
            progress,
            CRUISE_MAX_SPEED_MPS,
            terminal_s,
            TOUCHDOWN_MAX_SPEED_MPS,
            capture_w,
            cruise_w,
            terminal_w,
            provenance=provenance,
            capture_radius_m=CAPTURE_M,
        )
        manifest = dict(manifest, rtl=rtl_manifest["phases"], rtl_sha256=rtl.certification_sha256)
    if not rejected("land_now_rejections", (
        ("native_land_now_readback_missing", "land-now" in path.verified_native_actions),
        ("land_now_entry_speed_exceeded", path.ground_speed_upper_mps <= LAND_ENTRY_SPEED_MPS),
    )):
        # The native sweep independently checks the site, pad disk and clearance.
        land_phases = {"entry": LAND_ENTRY_SPEED_MPS, "full_sweep_seconds": terminal_s}
        descent_manifest = {**common, "action": "land-now", "phases": land_phases}
        descent = MCImmediateDescentEnvelope(
            frame,
            canonical_sha256(descent_manifest),
            entry,
            LEGACY_CAP_W if legacy else max(caps["descent"], caps["touchdown"]),
            provenance=provenance,
            max_seconds=terminal_s,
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
    max_w = manifest.get("cap_w")
    if type(max_w) is not int or max_w <= 0:
        return FlightPreview("mc_virtual_cutoff_power_unproven")
    span = quantize(3600 * lo / max_w, 3600 * hi / CONTROLLED_POWER_MIN_W)
    if span is None or span[0] == 0:
        return FlightPreview("mc_virtual_cutoff_positive_window_unproven")
    contract = dict(
        basis="ASSUMED_SIM",
        model="MC_VIRTUAL_CUTOFF",
        scope=manifest,
        cutoff_soc=str(cutoff_soc),
        min_w=CONTROLLED_POWER_MIN_W,
        max_w=max_w,
    )
    return FlightPreview(
        "mc_assumed_sim_virtual_cutoff",
        (0, *span),
        source_sha256=canonical_sha256([contract, asdict(raw), b]),
        dynamics_sha256=canonical_sha256(contract),
        source_us=raw.source_us,
        received_us=raw.received_us,
    )


# Recomputed from the median replay behind STATS_SHA256. Use the sample minimum
# rounded down. P5 would exclude the lowest tail and is not a lower bound.
# Translation has no separate replay class. Applying this hover minimum to MC
# forward motion is an explicit still-air SITL assumption, as is the reuse of
# the PR152 phase envelopes for capture, cruise, settling and touchdown.
MC_CONTINUE_FLOOR_W = 532
MC_CONTINUE_FLOOR_SOURCE = {
    "basis": "ASSUMED_SIM",
    "stats_sha256": STATS_SHA256,
    "floor_replay_sha256": "951d70b54e5c1190c90b6f0cb0ca6f9d2e6e2be980793d9a42c0e21ae31bc70b",
    "replay": "split_replay.median.result.phases.mc_hover.bus_power_w",
    "n": 14053,
    "p5_w": 715.3607199550596,
    "min_w": 532.9408176571767,
    "min_hover_w": MC_CONTINUE_FLOOR_W,
    "min_cruise_w": MC_CONTINUE_FLOOR_W,
    "cruise_source": "ASSUMED_SIM still-air hover proxy",
}


def mc_continue_resources(entry, waypoints, *, error, vmax, envelope):
    """Bound mandatory chords and budget capture, translation and touchdown."""
    try:
        if not waypoints or vmax <= 0 or error < 0:
            return None
        capture, capture_m, progress, touchdown, capture_w, cruise_w, touchdown_w = map(_scalar, (
            envelope.capture_seconds, envelope.capture_radius_m, envelope.cruise_min_progress_mps,
            envelope.touchdown_seconds, envelope.capture_power_w, envelope.cruise_power_w,
            envelope.touchdown_power_w,
        ))
        if not (capture > 0 and capture_m > 0 and 0 < progress <= vmax and touchdown > 0
                and min(capture_w, cruise_w) >= MC_CONTINUE_FLOOR_W and touchdown_w > 0):
            return None
        # Bound estimate/arrival mismatch at each waypoint. NAV_ACC_RAD=2 m
        # also covers the collector's 1.5 m settled-position gate.
        acceptance = error + 2
        lower = Fraction(0)
        phases = []
        for i, (start, end) in enumerate(zip((entry, *waypoints), waypoints)):
            upper_chord = chord_upper_m(tuple(map(_scalar, start[:2])), tuple(map(_scalar, end[:2])))
            uncertainty = (error if i == 0 else acceptance) + acceptance
            lower += max(0, upper_chord - Fraction(1, 1000) - uncertainty)
            # Charge a full capture at each end and its possible extra chord.
            cruise = ceil((upper_chord + uncertainty + 2 * capture_m) / progress)
            phases.append((ceil(2 * capture), cruise))
        seconds_lo = lower / vmax
        wh_lo = seconds_lo * MC_CONTINUE_FLOOR_W / 3600
        seconds_hi = sum(sum(p) for p in phases) + ceil(touchdown)
        wh_hi = (sum(c * capture_w + t * cruise_w for c, t in phases) + ceil(touchdown) * touchdown_w) / 3600
        time = quantize(seconds_lo, seconds_hi)
        energy = quantize(wh_lo, wh_hi, scale=10, max_units=9999)
        if time is None or energy is None or energy[0] <= 0:
            return None
        return (*energy, *time), phases
    except (ValueError, TypeError, ZeroDivisionError, OverflowError):
        return None
