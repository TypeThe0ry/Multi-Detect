"""Runtime-only capability shared by the verified SITL issuer and executor."""

from dataclasses import InitVar, astuple, dataclass
from types import MappingProxyType
from weakref import WeakValueDictionary

from . import x1_mission_first as mf

_MISSION_FIRST_SEAL = object()
_ISSUED = WeakValueDictionary()
RETASK_EVENT_PROFILE_ID = "x1-mission-first-evidence-follow-event-v2"
RETASK_EVENT_WATCHDOG_MARGIN_S = 330

MC_BATTERY_PROFILE_ID = "x1-mission-first-mc-battery-v1"
FL17_CPU_DECISION_MS = 15_000
# SITL-only, --decision-device orin-emu: an event ticket may take up to this long at the estimated Orin Nano rates
# (measured 8.2-10.4 s for one ~950-1020 token event turn).  The default 3 s MAX_DECISION_AGE_MS is unchanged.
ORIN_EMU_DECISION_MS = 12_000
# SITL-only: CPU llama needs up to three serial turns (two tool calls + final) for the target_found retask ticket.
RETASK_CPU_DECISION_MS = 30_000
# SITL-only: a deferred retask ticket stays open from its opening tick to the retask boundary (up to ~46 s of flight).
RETASK_DEFERRED_DECISION_MS = 90_000
# Age of the scoped retask finding reading when the offer is applied (install).
RETASK_APPLY_MAX_AGE_MS = 500
# SITL-only: age of the same reading at first dispatch. It spans the install (<= RETASK_APPLY_MAX_AGE_MS) plus the
# ~0.35-0.55 s pre-step observation frame wait. Only sound because the finding is a static survey marker whose
# error bound is not grown with age; every vehicle-dependent quantity is recomputed from the fresh fix.
RETASK_DISPATCH_MAX_AGE_MS = 1500
# SITL-only: the world wind is verified zero, but the EKF wind estimate the corridor check compares against is
# never exactly zero (about 0.2 m/s observed). The retask scope accepts estimates up to this value; it is only the
# live-estimate conflict threshold and the wind_ok gate. Route formulas keep using the profile wind margin and the
# live estimate plus wind sigma, so no formula number changes.
RETASK_STILL_AIR_WIND_ESTIMATE_MPS = 0.5
MC_LONG_RETURN_CASE = "mc-battery-drop-return-long-57"
MC_LONG_RETURN_PROFILE = "x1-mission-first-mc-battery-return-long-v1"
MC_SHORT_RETURN_CASE = "mc-battery-drop-return-short-57"
MC_SHORT_RETURN_PROFILE = "x1-mission-first-mc-battery-return-short-v1"
MC_SHORT_RETURN_EARLY_CASE = "mc-battery-drop-return-short-57-early"
MC_SHORT_RETURN_EARLY_PROFILE = "x1-mission-first-mc-battery-return-short-early-v1"
MC_INSIDE_RETURN_CASE = "mc-battery-drop-return-inside-57"
MC_INSIDE_RETURN_PROFILE = "x1-mission-first-mc-battery-return-inside-v1"
MC_SHORT_RETURN_PROFILES = frozenset((MC_SHORT_RETURN_PROFILE, MC_SHORT_RETURN_EARLY_PROFILE,
                                     MC_INSIDE_RETURN_PROFILE))
MC_RETURN_57_CASES = (MC_LONG_RETURN_CASE, MC_SHORT_RETURN_CASE, MC_SHORT_RETURN_EARLY_CASE,
                      MC_INSIDE_RETURN_CASE)
MC_RETURN_57_PROFILES = MC_SHORT_RETURN_PROFILES | {MC_LONG_RETURN_PROFILE}
MC_SHORT_RETURN_ALTITUDE_AGL_M = 70.0
MC_SHORT_RETURN_TRANSIT_AMSL_M = 388.23
# The historical case/profile identifiers remain stable across floor changes.
_MC_BATTERY_VARIANTS = (("return-40", 76), ("low-10", 10), ("low-20", 20),
                        ("return-40-near", 76), ("return-40-far", 76))
MC_BATTERY_CASE_PROFILES = MappingProxyType({
    "mc-battery-drop": MC_BATTERY_PROFILE_ID,
    MC_LONG_RETURN_CASE: MC_LONG_RETURN_PROFILE,
    MC_SHORT_RETURN_CASE: MC_SHORT_RETURN_PROFILE,
    MC_SHORT_RETURN_EARLY_CASE: MC_SHORT_RETURN_EARLY_PROFILE,
    MC_INSIDE_RETURN_CASE: MC_INSIDE_RETURN_PROFILE,
    **{f"mc-battery-drop-{name}": f"x1-mission-first-mc-battery-{name}-v1"
       for name, _ in _MC_BATTERY_VARIANTS},
})
MC_BATTERY_FAULT_PCT = MappingProxyType({
    MC_BATTERY_PROFILE_ID: 17,
    MC_LONG_RETURN_PROFILE: 57,
    MC_SHORT_RETURN_PROFILE: 57,
    MC_SHORT_RETURN_EARLY_PROFILE: 57,
    MC_INSIDE_RETURN_PROFILE: 57,
    **{MC_BATTERY_CASE_PROFILES[f"mc-battery-drop-{name}"]: pct
       for name, pct in _MC_BATTERY_VARIANTS},
})


@dataclass(frozen=True)
class SITLMissionFirstPolicy:
    """One verified run's policy, never a MissionPackage or wire field."""

    profile_id: str
    policy: mf.Policy
    template_sha256: str
    base_mission_sha256: str
    scope_sha256: str
    site_bounds_sha256: str
    world_sha256: str
    dem_sha256: str
    airframe_profile_sha256: str
    image_id: str
    run_nonce: str
    _seal: InitVar[object | None] = None

    def __post_init__(self, _seal):
        if type(self) is not SITLMissionFirstPolicy or _seal is not _MISSION_FIRST_SEAL:
            raise ValueError("mission-first policy must be issued by the verified SITL loader")
        _ISSUED[id(self)] = self
        object.__setattr__(self, "_issued_fields", astuple(self))


def is_issued(capability):
    return (type(capability) is SITLMissionFirstPolicy
            and _ISSUED.get(id(capability)) is capability
            and astuple(capability) == capability._issued_fields)


def matches_package(capability, package):
    if (not is_issued(capability) or package.mode != "sim"
            or any(key in package.document for key in ("signature", "signature_alg", "key_id"))):
        return False
    if capability.profile_id in MC_BATTERY_FAULT_PCT:
        if package.assumed_sim_corridor is not None or package.assumed_sim_max_distance_m is not None:
            return False
    elif package.assumed_sim_corridor is None:
        return False
    evidence = package.document.get("x1_live_evidence", {})
    return (evidence.get("basis"), evidence.get("assumed_bounds_sha256"),
            evidence.get("scope_sha256"), evidence.get("dem_sha256")) == (
                "ASSUMED_SIM", capability.template_sha256, capability.scope_sha256, capability.dem_sha256)


# The approved SITL-only fallback widens each nominal edge by at most 20%.
# AirframeProfile currently exposes stall speed but no independent structural maximum.
_AIRSPEED_FALLBACK_FRACTION = 0.20


def airspeed_window(profile):
    stall = getattr(profile, "stall_airspeed_mps", None)
    structural = getattr(profile, "max_structural_airspeed_mps", None)
    lower = stall if stall is not None else profile.min_airspeed_mps * (1 - _AIRSPEED_FALLBACK_FRACTION)
    upper = structural if structural is not None else profile.max_airspeed_mps * (1 + _AIRSPEED_FALLBACK_FRACTION)
    return lower, upper, (
        "airframe_profile.stall_airspeed_mps" if stall is not None else "nominal_min_minus_20pct",
        "airframe_profile.max_structural_airspeed_mps" if structural is not None else "nominal_max_plus_20pct",
    )
