"""Opt-in X1 onboard decision ingress. Only Altair selects the requested action."""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Mapping, Sequence
from copy import copy
from dataclasses import asdict, dataclass, replace
from typing import Literal

from .airframe_profile import AirframeProfile
from .mission_package import CorridorBounds, MissionPackage, check_plan_against_package
from .mission_plan import MissionPlan, validate_mission_plan
from .x1_mission import X1PlanError
from .serialization import canonical_sha256, require_sha256, strict_json_loads
from .x1_contingency_state import STATE_SCHEMA, require_token

TicketKind = Literal["event", "cadence"]

REQUEST_SCHEMA = "x1.contingency.request.v1"
DECISION_SCHEMA = "x1.contingency.decision.v1"
MAX_DECISION_BYTES = 6144
MAX_DECISION_AGE_MS = 3000
# Cadence replies keep the v1 positive event_id field without inventing a state event.
CADENCE_EVENT_ID_BASE = 2**52
MAX_FRAME_AGE_MS = 500
# Numeric agreement of the corridor standoff gate, not a tracking allowance.
_RETASK_HOME_TOL_M = 0.01
_FIELDS = {
    "continue": set(), "retask": {"plan"}, "loiter": {"hold_ref"},
    "return": set(), "land-now": set(), "abort-transition": set(),
    "gimbal-retarget": {"pitch_deg", "yaw_deg"},
}
_STEADY = {"mc", "fw"}
_TRANSITION = {"front_transition", "back_transition"}
_NATIVE = {"loiter", "return", "land-now", "abort-transition"}


def _number(value: object, lower: float, upper: float = math.inf) -> bool:
    return type(value) in (float, int) and lower <= value <= upper and abs(value) <= 1e12


def _audit_values(value):
    """Keep corrupt numeric evidence visible as null in strict JSON."""
    if isinstance(value, dict):
        return {key: _audit_values(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_audit_values(item) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


@dataclass(frozen=True, slots=True)
class Decision:
    action: str
    request_id: str
    event_id: int
    mission_id: str
    revision: int
    digest: str
    params: Mapping
    plan: MissionPlan | None = None


def decode_decision(payload: str | bytes, *, capabilities: frozenset[str] = frozenset()) -> Decision:
    wire = payload.encode("utf-8") if isinstance(payload, str) else payload
    if not isinstance(wire, bytes) or len(wire) > MAX_DECISION_BYTES:
        raise ValueError("invalid decision size")
    obj = strict_json_loads(wire, name="Altair X1 decision")
    if not isinstance(obj, dict) or set(obj) != {"schema", "request_id", "event_id", "mission_id", "revision", "action", "params"}:
        raise ValueError("invalid decision keys")
    if obj["schema"] != DECISION_SCHEMA or type(obj["revision"]) is not int or not 1 <= obj["revision"] <= 2**31 - 1:
        raise ValueError("invalid decision schema or revision")
    if type(obj["event_id"]) is not int or not 1 <= obj["event_id"] <= 2**53 - 1:
        raise ValueError("invalid event id")
    action, params = obj["action"], obj["params"]
    if not isinstance(action, str) or action not in _FIELDS or not isinstance(params, dict) or set(params) != _FIELDS[action]:
        raise ValueError("unknown action or invalid params")
    request_id, mission_id = require_token(obj["request_id"]), require_token(obj["mission_id"])
    plan = None
    if action == "retask":
        if not isinstance(params["plan"], dict):
            raise ValueError("retask requires an embedded MissionPlan object")
        plan = validate_mission_plan(params["plan"], capabilities=capabilities)
    if action == "loiter":
        require_token(params["hold_ref"])
    if action == "gimbal-retarget" and not all(_number(angle, -360, 360) for angle in params.values()):
        raise ValueError("invalid gimbal angle")
    return Decision(action, request_id, obj["event_id"], mission_id, obj["revision"], canonical_sha256(obj), params, plan)


@dataclass(frozen=True, slots=True)
class HoldSite:
    # A host-defined hold option already authorized by the original mission area.
    # MC uses only a named current-position hold; FW uses a prebound WGS84 orbit.
    mode: str
    lat_deg: float | None = None
    lon_deg: float | None = None
    alt_amsl_m: float | None = None
    radius_m: float | None = None
    tangential_speed_mps: float | None = None


@dataclass(frozen=True, slots=True)
class RuntimeFrame:
    """Trusted vehicle/evidence tick, not the model's rounded telemetry JSON."""

    frame_id: int
    t_ms: int
    mission_id: str
    revision: int
    event_id: int
    px4_failsafe: bool | None
    armed_in_air: bool | None
    vtol_state: str | None
    agl_m: float | None
    airspeed_mps: float | None
    position_ok: bool | None
    hold_sites: Mapping[str, HoldSite]
    # Only true if the pinned transport/airframe has admitted front-abort to MC.
    front_abort_enabled: bool = False
    gimbal_available: bool = False
    position_ne_amsl: tuple[float, float, float] | None = None
    active_motion_index: int | None = None
    terrain_conflict: bool | None = None
    # Same-tick lower bounds, accounting for consumption and mission deadlines.
    remaining_energy_wh: float | None = None
    remaining_time_s: float | None = None
    retask_boundary: bool | None = None
    retask_finding_ne: tuple[float, float] | None = None
    retask_finding_error_m: float | None = None
    retask_gimbal_ready: bool = False
    installed_plan_sha256: str | None = None
    native_hold_active: bool = False


@dataclass(frozen=True, slots=True)
class MotionProof:
    """Estimates from trusted route/clearance analysis of the exact candidate.

    Extents cover the current connector, all admitted branches up to their next
    revalidation boundary, turns/swept volume, plus native-mode trajectory and
    terminal corridor where applicable. Do not use planner claims as evidence.
    """

    frame_id: int
    decision_digest: str
    geofence_clear: bool
    obstacle_margin_m: float | None
    terrain_margin_m: float | None
    required_energy_wh: float | None
    available_energy_wh: float | None
    min_airspeed_mps: float | None
    max_airspeed_mps: float | None
    max_bank_deg: float | None
    max_climb_mps: float | None
    max_descent_mps: float | None
    max_acceleration_mps2: float | None
    max_angular_rate_dps: float | None
    required_time_s: float | None
    available_time_s: float | None
    # Clearance margins above exclude authorized terminal terrain contact.
    landing_site_clear: bool = False
    # Minimum predicted AGL over any transition in the certified trajectory.
    min_transition_agl_m: float | None = None
    basis: str | None = None
    plan_revision: int | None = None
    plan_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class CommandReceipt:
    """A native port's COMMAND_ACK outcome for exactly the command it was asked to send."""

    ok: bool
    ack_result: int | None


@dataclass(frozen=True, slots=True)
class Admission:
    status: str
    reason: str
    action: str | None = None


@dataclass(frozen=True, slots=True)
class MissionFirstAdmission(Admission):
    policy_reason: str = "accepted_under_mission_first"


class X1Envelope:
    """Reject-only admission. No clamping, substitutes, or contingency rules."""

    def __init__(self, profile: AirframeProfile, *, mission_first_policy=None):
        if (profile.id, profile.px4_autostart, profile.category, profile.subtype) != (
            "delta_tailsitter_gimbal", 4051, "vtol", "tailsitter"
        ) or profile.transition is None:
            raise ValueError("expected the X1 gimbal tailsitter profile")
        self.profile = profile
        self._mission_first_policy = mission_first_policy

    def veto(self, d: Decision, frame: RuntimeFrame, proof: MotionProof | None, package: MissionPackage,
             *, executor_config=None,
             check_airborne_plan: Callable[[MissionPlan, RuntimeFrame], str | None] | None = None,
             mission_first_audit: Callable[[dict], None] | None = None) -> str | None:
        options = dict(executor_config=executor_config, check_airborne_plan=check_airborne_plan)
        capability = self._mission_first_policy
        if capability is not None and d.action != "gimbal-retarget":
            from .x1_mission_first import Evidence
            from .x1_motion_proof import LiveMotionProof
            from .x1_sitl_policy import matches_package

            if (type(proof) is LiveMotionProof and getattr(proof, "policy_capability", None) is capability
                    and type(getattr(proof, "mission_first", None)) is Evidence
                    and matches_package(capability, package)):
                reason, audit = self._mission_first_veto(d, frame, proof, package, **options)
                if mission_first_audit is not None:
                    mission_first_audit(audit)
                return reason
        return self._legacy_veto(d, frame, proof, package, **options)

    def _legacy_veto(self, d, frame, proof, package, *, executor_config=None, check_airborne_plan=None,
                     soft_codes=None):
        action, p, mode = d.action, self.profile, frame.vtol_state
        if frame.px4_failsafe is not False or frame.armed_in_air is not True:
            return "px4_owns_or_flight_state_unknown"
        if action == "gimbal-retarget":
            gimbal = p.camera.gimbal
            limits = gimbal.get("angle_range_deg", {})
            if frame.gimbal_available is not True or gimbal.get("enabled") is not True:
                return "gimbal_unavailable"
            if not isinstance(mode, str) or mode not in _STEADY:
                return "gimbal_transition_interlock"
            if not all(axis in limits and len(limits[axis]) == 2 and _number(angle, *limits[axis])
                       for axis, angle in (("pitch", d.params["pitch_deg"]), ("yaw", d.params["yaw_deg"]), ("roll", 0.0))):
                return "gimbal_angle_limit"
            return None
        if not isinstance(mode, str) or mode not in _STEADY | _TRANSITION or frame.position_ok is not True:
            return "flight_mode_or_position_unverified"
        if action not in {"continue", "abort-transition"} and mode not in _STEADY:
            return "transition_interlock"
        if action == "abort-transition":
            if mode != "front_transition" or frame.front_abort_enabled is not True:
                return "transition_abort_not_admitted"
            if not _number(frame.agl_m, p.transition.minimum_height_m):
                return "transition_agl_limit"
        if action == "land-now" and (mode != "mc" or "vtol" not in p.landing.methods):
            return "land_now_requires_mc"
        if mode == "fw" and not _number(frame.airspeed_mps, p.min_airspeed_mps, p.max_airspeed_mps):
            if soft_codes is None:
                return "current_fw_airspeed_limit"
            soft_codes.append("current_fw_airspeed_limit")
        if action == "loiter":
            hold = frame.hold_sites.get(d.params["hold_ref"])
            if hold is None or hold.mode != mode:
                return "unknown_hold_site_for_mode"
            if mode == "fw":
                if not (_number(hold.lat_deg, -90, 90) and _number(hold.lon_deg, -180, 180)
                        and _number(hold.alt_amsl_m, -500, 10_000)
                        and _number(hold.tangential_speed_mps, 0.1, p.max_airspeed_mps)):
                    return "invalid_orbit_geometry"
                min_turn = hold.tangential_speed_mps**2 / (9.80665 * math.tan(math.radians(p.max_bank_deg)))
                if not _number(hold.radius_m, max(min_turn, p.loiter_radius_m())):
                    return "orbit_radius_limit"
            elif any(v is not None for v in (hold.lat_deg, hold.lon_deg, hold.alt_amsl_m, hold.radius_m, hold.tangential_speed_mps)):
                return "mc_hold_must_be_in_place"
        if action == "retask":
            if frame.retask_boundary is False:
                return "retask_requires_step_boundary"
            if package.document["oversight_steps"]:
                return "retask_oversight_not_supported"
            try:
                package.validate_plan(d.plan)
                if check_airborne_plan is not None:
                    if package.assumed_sim_corridor is not None and frame.vtol_state == "fw":
                        reason = X1AirbornePlanAdapter._corridor_fw_return_reason(d.plan, frame, package)
                        if reason is not None:
                            return reason
                    reason = check_airborne_plan(d.plan, frame)
                    if reason is not None:
                        return reason
                elif "x1_planning" in package.document or "airframe:x1" in package.document.get("capabilities", ()):
                    return "x1_airborne_plan_adapter_required"
                elif check_plan_against_package(d.plan, package, executor_config=executor_config):
                    return "mission_package_envelope"
            except ValueError:
                return "invalid_mission_plan_for_package"
        if proof is None or proof.frame_id != frame.frame_id or proof.decision_digest != d.digest:
            return "missing_or_unbound_motion_proof"
        if action == "continue" and (frame.installed_plan_sha256 is not None
                                     or proof.plan_sha256 is not None or proof.plan_revision is not None):
            if (frame.installed_plan_sha256 is None or proof.plan_sha256 != frame.installed_plan_sha256
                    or proof.plan_revision != frame.revision or d.revision != frame.revision):
                return "missing_or_unbound_motion_proof"
        evidence_basis = package.document.get("x1_live_evidence", {}).get("basis")
        if proof.basis != evidence_basis or (proof.basis is not None and (
            proof.basis != "ASSUMED_SIM" or package.mode != "sim"
        )):
            return "motion_proof_basis_mismatch"
        if (action == "retask" and frame.retask_boundary is True and proof.geofence_clear is not True
                and proof.required_energy_wh is not None):
            return "retask_geofence"
        if (proof.geofence_clear is not True or not _number(proof.obstacle_margin_m, 0)
                or not _number(proof.terrain_margin_m, 0)):
            if soft_codes is None:
                return "unverified_clearance"
            soft_codes.append("unverified_clearance")
        transition_required = mode in _TRANSITION or (mode == "fw" and action in {"retask", "return"})
        if (transition_required or proof.min_transition_agl_m is not None) and not _number(
            proof.min_transition_agl_m, p.transition.minimum_height_m
        ):
            if soft_codes is None:
                return "predicted_transition_agl_limit"
            soft_codes.append("predicted_transition_agl_limit")
        needs_landing = action in {"return", "land-now", "retask"} or (
            action == "continue" and frame.installed_plan_sha256 is not None)
        if needs_landing and proof.landing_site_clear is not True:
            if soft_codes is None:
                return "landing_site_unverified"
            soft_codes.append("landing_site_unverified")
        # An immediate local landing may spend the energy reserve. Powering a
        # return trip must leave it intact, even if that trip ends in landing.
        budget = package.document["budget"]
        reserve = (0.0 if action == "land-now" else
                   max(budget["reserve_energy_wh"], p.endurance.reserve_fraction * p.endurance.battery_wh))
        time_reserve = 0.0 if action in {"return", "land-now"} else budget["reserve_time_s"]
        if not (_number(proof.required_energy_wh, 0) and _number(proof.available_energy_wh, 0)
                and min(proof.available_energy_wh, budget["energy_wh"], p.endurance.battery_wh)
                >= proof.required_energy_wh + reserve):
            if soft_codes is None:
                return "energy_or_reserve_limit"
            soft_codes.append("energy_or_reserve_limit")
        if not (_number(proof.required_time_s, 0) and _number(proof.available_time_s, 0)
                and min(proof.available_time_s, budget["time_s"]) >= proof.required_time_s + time_reserve):
            if soft_codes is None:
                return "time_or_reserve_limit"
            soft_codes.append("time_or_reserve_limit")
        if mode == "fw" or proof.min_airspeed_mps is not None or proof.max_airspeed_mps is not None:
            if not (_number(proof.min_airspeed_mps, p.min_airspeed_mps, p.max_airspeed_mps)
                    and _number(proof.max_airspeed_mps, proof.min_airspeed_mps, p.max_airspeed_mps)):
                return "predicted_fw_airspeed_limit"
        for value, limit in (
            (proof.max_bank_deg, p.max_bank_deg), (proof.max_climb_mps, p.max_climb_rate_mps),
            (proof.max_descent_mps, p.max_descent_rate_mps), (proof.max_acceleration_mps2, p.limits.max_acceleration_mps2),
            (proof.max_angular_rate_dps, p.limits.max_angular_rate_dps),
        ):
            if not _number(value, 0, limit):
                return "predicted_dynamics_limit"
        return None


    def _mission_first_veto(self, d, frame, proof, package, **options):
        from . import x1_mission_first as mf
        from .x1_sitl_policy import airspeed_window

        capability = self._mission_first_policy
        evidence = proof.mission_first
        candidate = proof.mission_first_motion or proof
        if any(getattr(proof, name) != getattr(candidate, name) for name in (
            "frame_id", "decision_digest", "basis", "plan_sha256", "plan_revision",
        )):
            candidate = proof
        soft = []
        keep = self._legacy_veto(d, frame, candidate, package, soft_codes=soft, **options)
        first = (self._legacy_veto(d, frame, proof, package, **options) if candidate is not proof
                 else soft[0] if soft else keep)
        # These early gates establish identity, authority and control. Physical
        # limits on a bound proof are checked independently of soft short circuits.
        late_keep = {None, "retask_geofence", "predicted_fw_airspeed_limit", "predicted_dynamics_limit"}
        bindings_ok = (keep in late_keep and d.mission_id == frame.mission_id == package.mission_id
                       and d.revision == frame.revision and d.event_id == frame.event_id
                       and isinstance(evidence.action, mf.Action) and evidence.action.value == d.action)
        installed = (d.action == "continue" and evidence.installed_continue is True
                     and type(frame.active_motion_index) is int)
        decision = mf.evaluate(capability.policy, replace(
            evidence, control_verified=bindings_ok, authorized=bindings_ok,
            action_valid=bindings_ok, installed_continue=installed,
        ))
        resource_codes = {
            "energy_or_reserve_limit": {mf.Code.ENERGY_UNKNOWN, mf.Code.ENERGY_RESERVE},
            "time_or_reserve_limit": {mf.Code.TIME_UNKNOWN, mf.Code.TIME_RESERVE, mf.Code.PLAN_LATE},
            "unverified_clearance": {mf.Code.TERRAIN_UNKNOWN, mf.Code.OBSTACLE_UNKNOWN, mf.Code.SOFT_AGL,
                                     mf.Code.LANDING_SURVEY_UNKNOWN},
            "predicted_transition_agl_limit": {mf.Code.SOFT_AGL, mf.Code.TERRAIN_UNKNOWN,
                                                mf.Code.LANDING_SURVEY_UNKNOWN},
            "landing_site_unverified": {mf.Code.LANDING_SURVEY_UNKNOWN},
        }
        hard_codes = {
            mf.Code.ENERGY_UNREACHABLE: "energy_or_reserve_limit",
            mf.Code.TIME_UNREACHABLE: "time_or_reserve_limit",
            mf.Code.IMMEDIATE_LANDING_REQUIRED: "energy_or_reserve_limit",
            mf.Code.TERRAIN_COLLISION: "unverified_clearance",
            mf.Code.OBSTACLE_COLLISION: "unverified_clearance",
        }
        hard = [hard_codes[r.code] for r in decision.reasons if r.level is mf.Level.HARD]
        relaxed, blocked = [], []
        for code in soft:
            if code == "current_fw_airspeed_limit":
                lower, upper, sources = airspeed_window(self.profile)
                velocity = frame.airspeed_mps
                if not _number(velocity, 0):
                    blocked.append(code)
                elif bindings_ok and evidence.proof_bound is True and (velocity <= lower or velocity > upper):
                    hard.append(code)
                elif installed and decision.passes:
                    relaxed.append({"code": code, "evidence_codes": ["mf_airspeed_soft_window"],
                                    "observed_mps": velocity, "window_mps": [lower, upper],
                                    "nominal_mps": [self.profile.min_airspeed_mps, self.profile.max_airspeed_mps],
                                    "bound_sources": sources})
                else:
                    blocked.append(code)
                continue
            if code == "unverified_clearance" and candidate.geofence_clear is not True:
                blocked.append(code)
                continue
            matches = [r.code.value for r in decision.reasons if r.code in resource_codes[code]
                       and (r.level is mf.Level.RELAX or
                            (r.level is mf.Level.AUDIT and r.code in {
                                mf.Code.PLAN_LATE, mf.Code.ENERGY_RESERVE, mf.Code.TIME_RESERVE}))]
            # Legacy reserve gates include the package cap. A bounded poll may
            # show a nominal package-time or reserve deficit even with zero
            # reserve slack in the separate physical hard-clock domain.
            if installed and decision.passes and matches:
                relaxed.append({"code": code, "evidence_codes": matches})
            else:
                blocked.append(code)
        if keep is not None:
            blocked.append(keep)
        if not decision.passes and not hard and not blocked:
            blocked.append(next(r.code.value for r in decision.reasons if r.level is mf.Level.KEEP))
        # Preserve the first old rejection when it still blocks. A bound HARD
        # always wins, even when the legacy path stopped at a soft failure.
        if first in blocked:
            blocked.remove(first)
            blocked.insert(0, first)
        reason = (hard or blocked or [None])[0]
        audit = {"policy_id": capability.profile_id, "template_sha256": capability.template_sha256,
                 "scope_sha256": capability.scope_sha256, "frame_id": frame.frame_id, "frame_t_ms": frame.t_ms,
                 "mission_id": d.mission_id, "revision": d.revision, "decision_sha256": d.digest,
                 "legacy_first_veto": first, "blocking_reasons": list(dict.fromkeys(hard + blocked)),
                 "hard": bool(hard), "eligible_relaxations": list(dict.fromkeys(soft)),
                 "relaxed": relaxed if reason is None else [],
                 "candidate_relaxations": relaxed if reason is not None else [],
                 "evaluation": asdict(decision), "resources": asdict(evidence.resources),
                 "environment": asdict(evidence.environment), "active_motion_index": frame.active_motion_index,
                 "proof_basis": candidate.basis, "legacy_motion": asdict(proof),
                 "package_budget": dict(package.document["budget"]),
                 "transition_minimum_agl_m": self.profile.transition.minimum_height_m}
        return reason, _audit_values(audit)


class X1AirbornePlanAdapter:
    """Bridge a validated airborne suffix to the X1 primitive runner's plan slot.

    The runner owns lowering and replacing the remaining primitives. A false
    return must leave its active plan untouched. Both calls run on its serial
    control tick. The motion proof must cover the runner's exact lowering.
    """

    def __init__(self, plan_version: int, *, replace_remaining: Callable[[MissionPlan, int], bool]):
        self.plan_version = plan_version
        self.replace_remaining = replace_remaining

    @staticmethod
    def _corridor_fw_return_reason(plan: MissionPlan, frame: RuntimeFrame,
                                   package: MissionPackage) -> str | None:
        """Bind the position at back-transition, including a suffix with no work."""
        corridor: CorridorBounds | None = package.assumed_sim_corridor
        if corridor is None:
            return None
        work = plan.steps[:-2]
        home = tuple(package.document["home"])
        error = 0.0
        if not work:
            endpoint = frame.position_ne_amsl[:2] if frame.position_ne_amsl is not None else None
        else:
            last = work[-1]
            if last.skill == "x1_search_leg":
                route = package.refs.get(last.params.get("route_ref"))
                endpoint = route[-1] if route else None
            else:
                ref = last.params.get("target_ref")
                if last.skill == "fw_goto_waypoint" and ref == "home":
                    return None
                if ref == "finding:1":
                    endpoint = frame.retask_finding_ne
                    error = frame.retask_finding_error_m
                else:
                    endpoint = home if ref == "home" else package.refs.get(ref)
        if (isinstance(endpoint, (tuple, list)) and len(endpoint) == 2
                and all(type(value) in (int, float) and math.isfinite(value) for value in endpoint)
                and _number(error, 0) and math.isfinite(error)
                and math.dist(endpoint, home) + error <= corridor.standoff_m + _RETASK_HOME_TOL_M):
            return None
        return "invalid_fw_retask_suffix"

    @staticmethod
    def check_airborne_plan(plan: MissionPlan, frame: RuntimeFrame, *,
                            package: MissionPackage | None = None) -> str | None:
        steps = plan.steps
        skills = [step.skill for step in steps]
        # No ground lifecycle primitive may re-arm or take off in flight.
        if frame.vtol_state == "fw":
            work = {"fw_goto_waypoint", "loiter_observe", "gimbal_stare_at", "find_object_then_return", "x1_search_leg"}
            if not (2 <= len(steps) <= 6 and skills[-2:] == ["back_transition", "return_home"]
                    and set(skills[:-2]) <= work):
                return "invalid_fw_retask_suffix"
            if package is not None:
                reason = X1AirbornePlanAdapter._corridor_fw_return_reason(plan, frame, package)
                if reason is not None:
                    return reason
        elif frame.vtol_state == "mc":
            if not (1 <= len(skills) <= 6 and skills[-1] == "return_home"
                    and set(skills[:-1]) <= {"x1_mc_reposition"}):
                return "invalid_mc_retask_suffix"
        else:
            return "transition_interlock"
        terminal = steps[-1]
        if terminal.params or terminal.on_success is not None or terminal.on_fail is not None:
            return "invalid_retask_terminal"
        for step, successor in zip(steps, steps[1:]):
            # Keep the graph schema valid. The runtime reports off-nominal
            # failures to Altair before traversing a declared failure edge.
            if step.on_success != successor.id or step.on_fail != terminal.id:
                return "invalid_retask_edges"
        return None

    def apply_onboard_replan(self, plan: MissionPlan, *, expected_version: int) -> None:
        if self.plan_version != expected_version or self.replace_remaining(plan, expected_version) is not True:
            raise ValueError("X1 runner declined airborne replacement")
        self.plan_version += 1


@dataclass(frozen=True, slots=True)
class _Ticket:
    request_id: str
    revision: int
    t_ms: int
    event_id: int
    deadline_ms: int
    standard_deadline_ms: int
    hold_refs: tuple[str, ...]
    visible_request_json: str | None = None
    source_frame: RuntimeFrame | None = None
    deferred: bool = False
    boundary_index: int | None = None


class X1ContingencyExecutor:
    """Use on the serialized control tick, never directly on the model worker.

    The caller must not send mission motion while ``native_owner`` is set.
    Native ownership is not released implicitly, even on a timeout or NACK.
    Re-entry requires a separate verified handoff/re-admission by the runtime.
    """

    def __init__(self, mission, vehicle, package: MissionPackage, envelope: X1Envelope, *,
                 claim_native: Callable[[], bool],
                 capabilities: frozenset[str] = frozenset(),
                 sitl_transport: bool = False, session_wire_version: int = 1,
                 fl17_cpu_decision: bool = False, retask_cpu_decision: bool = False,
                 retask_deferred: bool = False, orin_emu_decision: bool = False):
        from .x1_sitl_policy import MC_RETURN_57_PROFILES, RETASK_EVENT_PROFILE_ID, matches_package

        if orin_emu_decision and (fl17_cpu_decision or retask_cpu_decision):
            raise ValueError("the orin-emu event deadline is SITL-only and excludes the CPU decision budgets")
        self.visible_wire_enabled = (
            sitl_transport is True and type(session_wire_version) is int and session_wire_version == 2
            and matches_package(getattr(envelope, '_mission_first_policy', None), package)
        )
        if fl17_cpu_decision and (not self.visible_wire_enabled
                or envelope._mission_first_policy.profile_id not in MC_RETURN_57_PROFILES):
            raise ValueError("FL17 CPU decision budget requires the verified long-57 SITL scope or short-57 SITL scope")
        if retask_cpu_decision and (fl17_cpu_decision or not self.visible_wire_enabled
                                    or envelope._mission_first_policy.profile_id != RETASK_EVENT_PROFILE_ID):
            raise ValueError("retask CPU decision budget requires the verified evidence-follow-event-v2 SITL scope")
        if retask_deferred and not retask_cpu_decision:
            raise ValueError("deferred retask tickets require the retask CPU decision budget")
        self.retask_deferred = retask_deferred
        self.orin_emu_decision = orin_emu_decision
        self.fl17_cpu_decision = fl17_cpu_decision
        self.retask_cpu_decision = retask_cpu_decision
        self.mission = mission
        self.vehicle = vehicle
        self.package = package  # Original operator-admitted package (never from the model).
        self.envelope = envelope
        self.claim_native = claim_native
        self.capabilities = capabilities
        self._seq = 0
        self._last_event_id = 0
        self._ticket: _Ticket | None = None
        self._native_owner: str | None = None
        self.last_policy_audit: dict | None = None
        self.last_visible_audit: dict | None = None

    @property
    def native_owner(self) -> str | None:
        return self._native_owner

    def open_request(self, snapshot: Mapping, *, run_id: str, hold_refs: Sequence[str] = (),
                     remaining_plan_sha256: str | None = None, mission_progress: Mapping | None = None,
                     ticket_kind: TicketKind | None = None, deferred: bool = False,
                     boundary_index: int | None = None) -> dict:
        """Issue a single-use ticket. Omitted kind preserves the legacy progress inference."""
        if ticket_kind is None:
            ticket_kind = "event" if mission_progress is None else "cadence"
        elif ticket_kind not in ("event", "cadence"):
            raise ValueError("ticket_kind must be event or cadence")
        if deferred and (not self.retask_deferred or ticket_kind != "event" or self._ticket is not None
                         or type(boundary_index) is not int or boundary_index < 1):
            raise ValueError("deferred retask ticket needs the deferred profile, an event and no open ticket")
        require_token(run_id)
        if len(run_id) > 24:
            raise ValueError("run_id exceeds 24 characters")
        if (snapshot["schema"] != STATE_SCHEMA or snapshot["mission_id"] != self.package.mission_id
                or snapshot["revision"] != self.mission.plan_version):
            raise ValueError("snapshot does not identify active mission")
        if isinstance(hold_refs, (str, bytes)) or len(hold_refs) > 8:
            raise ValueError("expected at most 8 hold references")
        holds = [require_token(ref) for ref in hold_refs]
        t_ms = snapshot["t_ms"]
        if ticket_kind == "event":
            event_id = snapshot["latest_event_id"]
            event = next((item for item in snapshot["events"] if item["id"] == event_id), None)
            if (type(t_ms) is not int or type(event_id) is not int
                    or not self._last_event_id < event_id < CADENCE_EVENT_ID_BASE
                    or event is None or type(event["t_ms"]) is not int
                    or not 0 <= event["t_ms"] <= t_ms <= event["t_ms"] + MAX_DECISION_AGE_MS):
                raise ValueError("request requires a current event on the monotonic clock")
            deadline = event["t_ms"] + MAX_DECISION_AGE_MS
        else:
            event_id = CADENCE_EVENT_ID_BASE + self._seq + 1
            if type(t_ms) is not int or t_ms < 0 or event_id >= 2**53:
                raise ValueError("invalid cadence clock or sequence")
            deadline = t_ms + MAX_DECISION_AGE_MS
        standard_deadline = deadline
        if (self.fl17_cpu_decision and ticket_kind == "event" and event["type"] == "battery_drop"
                and event["source"] == "mavlink"):
            from .x1_sitl_policy import FL17_CPU_DECISION_MS

            deadline = event["t_ms"] + FL17_CPU_DECISION_MS
        elif self.orin_emu_decision and ticket_kind == "event":
            from .x1_sitl_policy import ORIN_EMU_DECISION_MS

            # Every action is judged against the same relaxed deadline, not only return (SITL-only, orin-emu).
            deadline = standard_deadline = event["t_ms"] + ORIN_EMU_DECISION_MS
        elif (self.retask_cpu_decision and ticket_kind == "event" and event["type"] == "target_found"):
            from .x1_sitl_policy import RETASK_CPU_DECISION_MS, RETASK_DEFERRED_DECISION_MS

            deadline = event["t_ms"] + (RETASK_DEFERRED_DECISION_MS if deferred else RETASK_CPU_DECISION_MS)
        if remaining_plan_sha256 is not None:
            remaining_plan_sha256 = require_sha256(remaining_plan_sha256, "remaining_plan_sha256")
        progress = None if mission_progress is None else dict(mission_progress)
        self._seq += 1
        ticket = _Ticket(require_token(f"{run_id}:{self._seq}"), snapshot["revision"], t_ms, event_id,
                         deadline, standard_deadline, tuple(holds), deferred=deferred,
                         boundary_index=boundary_index if deferred else None)
        self._ticket = ticket
        request = {"schema": REQUEST_SCHEMA, "request_id": ticket.request_id, "event_id": ticket.event_id,
                   "deadline_ms": ticket.deadline_ms,
                   "native_owner": self.native_owner, "hold_refs": holds, "state": snapshot,
                   "remaining_plan_sha256": remaining_plan_sha256, "actions": sorted(_FIELDS),
                   "capabilities": sorted(self.capabilities)}
        if ticket_kind == "event":
            self._last_event_id = ticket.event_id
        else:
            request["trigger"] = "cadence"
        if progress is not None:
            request["mission_progress"] = progress
        return request

    def bind_visible_request(self, request_json: str, frame: RuntimeFrame) -> None:
        """Bind the exact rendered request to the open single-use SITL ticket."""
        from .x1_request_wire import parse_x1_request
        from .x1_visible_evidence import project_v2

        ticket = self._ticket
        if not self.visible_wire_enabled or ticket is None or ticket.visible_request_json is not None:
            raise ValueError('no eligible unbound X1 v2 ticket')
        request = parse_x1_request(request_json)['request']
        if (request['request_id'], request['event_id'], request['state']['mission_id'],
            request['state']['revision']) != (ticket.request_id, ticket.event_id, frame.mission_id,
                                               ticket.revision) or frame.revision != ticket.revision:
            raise ValueError('visible X1 request does not match ticket')
        project_v2(request)  # Invalid inputs never reach the backend.
        self._ticket = replace(ticket, visible_request_json=request_json, source_frame=frame)

    def _visible_veto(self, ticket, d, frame, visible_turn):
        from .x1_request_wire import parse_x1_request
        from .x1_visible_evidence import select_v2, submitted_v2_key, visible_turn_matches

        request = parse_x1_request(ticket.visible_request_json)['request']
        if visible_turn is not None:
            if not visible_turn_matches(request, visible_turn):
                return 'visible_v2_turn_changed'
            request = visible_turn
        result = select_v2(request)
        submitted = submitted_v2_key(request, result, d.action, d.params)
        self.last_visible_audit = {
            'request_sha256': canonical_sha256({'request': request, 'wire': 2, 'selector': 'v2/1'}),
            'oracle': result.key, 'submitted': submitted,
            'candidates': [{'key': key, 'reasons': [r.code.value for r in checked.reasons]}
                           for key, checked in result.diagnoses.items()],
            'blocking_reasons': {a: [r.code.value for r in rows]
                                 for a, rows in result.selection.blocking_reasons.items()},
        }
        if submitted is None or submitted != result.key:
            return 'visible_v2_candidate_mismatch'
        source = ticket.source_frame
        # A deferred retask is only ever decided at the next serial boundary of the same FW leg.
        deferred = ticket.deferred and d.action == 'retask'
        if deferred and (type(source.active_motion_index) is not int
                         or not source.active_motion_index < ticket.boundary_index
                         or frame.active_motion_index != ticket.boundary_index
                         or frame.retask_boundary is not True):
            return 'visible_v2_live_binding_changed'
        if ((frame.active_motion_index != source.active_motion_index and not deferred)
                or frame.installed_plan_sha256 != source.installed_plan_sha256
                or frame.vtol_state != source.vtol_state
                or frame.native_hold_active != source.native_hold_active
                or self.native_owner != request['native_owner']):
            return 'visible_v2_live_binding_changed'
        return None

    def preview_visible_admission(self, request, *, build_proof=None, frame=None, now_ms=None):
        """Audit the bound source frame (or deferred decision frame) without consuming the ticket or claiming its writer."""
        from .x1_visible_evidence import select_v2, visible_selection_audit

        ticket = self._ticket
        if not self.visible_wire_enabled or ticket is None or ticket.source_frame is None:
            raise ValueError('visible preview requires a bound v2 ticket')
        if frame is not None and not ticket.deferred:
            raise ValueError('explicit preview frame is only supported for deferred tickets')
        eval_frame = ticket.source_frame if frame is None else frame
        eval_now_ms = eval_frame.t_ms if now_ms is None else now_ms
        selection = select_v2(request)
        result = visible_selection_audit(selection)
        result.update(frame_id=eval_frame.frame_id, effective=None, reason='oracle_abstained')
        if selection.key is None:
            return result
        action, _ = selection.key
        params = {'plan': request['retask_menu']['plan']} if action == 'retask' else {}
        wire = json.dumps(dict(schema=DECISION_SCHEMA, request_id=ticket.request_id,
                               event_id=ticket.event_id, mission_id=request['state']['mission_id'],
                               revision=ticket.revision, action=action, params=params))
        shadow = copy(self)
        admission = shadow._apply(wire, eval_frame, now_ms=eval_now_ms,
                                  build_proof=build_proof, visible_turn=request, preview=True)
        result.update(effective=list(selection.key) if admission.status == 'eligible' else None,
                      reason=admission.reason)
        return result

    def discard_request(self, request_id: str) -> None:
        if self._ticket is not None and self._ticket.request_id == request_id:
            self._ticket = None

    def apply(self, wire: str | bytes, frame: RuntimeFrame, *, now_ms: int,
              proof: MotionProof | None = None,
              build_proof: Callable[[Decision, RuntimeFrame], MotionProof] | None = None,
              visible_turn: Mapping | None = None) -> Admission:
        """Authorize and dispatch one exact action. Rejections send no command."""
        return self._apply(wire, frame, now_ms=now_ms, proof=proof, build_proof=build_proof,
                           visible_turn=visible_turn)

    def _apply(self, wire, frame, *, now_ms, proof=None, build_proof=None, visible_turn=None, preview=False):
        self.last_policy_audit = None
        self.last_visible_audit = None
        try:
            d = decode_decision(wire, capabilities=self.capabilities)
        except (ValueError, RecursionError):
            return Admission("rejected", "invalid_decision")
        ticket = self._ticket
        if ticket is None or ticket.request_id != d.request_id:
            return Admission("rejected", "unmatched_or_consumed_request", d.action)
        self._ticket = None  # Matching response is single-use, including a veto.
        if (d.mission_id != self.package.mission_id or frame.mission_id != d.mission_id
                or d.revision != ticket.revision or frame.revision != d.revision
                or self.mission.plan_version != d.revision or d.event_id != ticket.event_id
                or frame.event_id != ticket.event_id):
            return Admission("rejected", "superseded_mission_or_event", d.action)
        if (type(now_ms) is not int or type(frame.t_ms) is not int
                or not ticket.t_ms <= now_ms <= (
                    ticket.deadline_ms
                    if (d.action == "return" and not self.retask_cpu_decision)
                    or (d.action == "retask" and self.retask_cpu_decision) else ticket.standard_deadline_ms)
                or not ticket.t_ms <= frame.t_ms <= now_ms or now_ms - frame.t_ms > MAX_FRAME_AGE_MS):
            return Admission("rejected", "decision_or_frame_stale", d.action)
        if d.action == "loiter" and d.params["hold_ref"] not in ticket.hold_refs:
            return Admission("rejected", "hold_ref_not_offered", d.action)
        if self.native_owner is not None and d.action in {"continue", "retask"}:
            return Admission("rejected", "native_handoff_required", d.action)
        try:
            if self.visible_wire_enabled:
                if ticket.visible_request_json is None:
                    return Admission('rejected', 'visible_v2_ticket_unbound', d.action)
                reason = self._visible_veto(ticket, d, frame, visible_turn)
                if reason is not None:
                    return Admission('rejected', reason, d.action)
            if proof is None and build_proof is not None and d.action != "gimbal-retarget":
                proof = build_proof(d, frame)
            reason = self.envelope.veto(
                d, frame, proof, self.package, executor_config=getattr(self.mission, "config", None),
                check_airborne_plan=getattr(self.mission, "check_airborne_plan", None),
                **({"mission_first_audit": self._record_policy_audit}
                   if getattr(self.envelope, "_mission_first_policy", None) is not None else {}),
            )
        except X1PlanError as exc:
            return Admission("rejected", exc.code, d.action)
        except (ValueError, RuntimeError, OSError):
            return Admission("rejected", "proof_or_envelope_error", d.action)
        if reason is not None:
            return Admission("rejected", reason, d.action)
        if preview:
            return Admission('eligible', 'envelope_passed', d.action)
        try:
            if d.action in _NATIVE:
                # Take away the ordinary writer before racing an active PX4 mode.
                # This is an interlock, not permission to send another action.
                if self.native_owner is None and self.claim_native() is not True:
                    return Admission("rejected", "native_handoff_not_available", d.action)
                self._native_owner = d.action
            admission = self._dispatch(d, frame)
            if (admission.status == "continued" and self.last_policy_audit is not None
                    and self.last_policy_audit["relaxed"]):
                return MissionFirstAdmission(admission.status, admission.reason, admission.action)
            return admission
        except (ValueError, OSError, RuntimeError):
            if self.last_policy_audit is not None:
                self.last_policy_audit["candidate_relaxations"] = self.last_policy_audit["relaxed"]
                self.last_policy_audit["relaxed"] = []
                self.last_policy_audit["blocking_reasons"].append("dispatch_exception")
            return Admission("transport_uncertain" if d.action in _NATIVE | {"gimbal-retarget"} else "executor_failed",
                             "dispatch_exception", d.action)

    def _record_policy_audit(self, audit):
        self.last_policy_audit = audit

    def _dispatch(self, d: Decision, frame: RuntimeFrame) -> Admission:
        action = d.action
        if action == "continue":
            return Admission("continued", "no_new_command", action)
        if action == "retask":
            if frame.retask_boundary is True:
                try:
                    self.mission.apply_onboard_replan(d.plan, expected_version=d.revision)
                except ValueError:
                    return Admission("rejected", "retask_replacement_unavailable", action)
            else:
                self.mission.apply_onboard_replan(d.plan, expected_version=d.revision)
            return Admission("installed", "mission_plan_replaced", action)
        result = None
        if action == "return":
            result = self.vehicle.rtl()
        elif action == "land-now":
            result = self.vehicle.land()
        elif action == "loiter":
            hold = frame.hold_sites[d.params["hold_ref"]]
            if hold.mode == "mc":
                result = self.vehicle.set_mode("HOLD")
            else:
                return self._receipt(action, self.vehicle.loiter_at((hold.lat_deg, hold.lon_deg), hold.radius_m,
                    hold.alt_amsl_m, speed=hold.tangential_speed_mps))
        elif action == "abort-transition":
            return self._receipt(action, self.vehicle.vtol_transition("mc"))
        elif action == "gimbal-retarget":
            return self._receipt(action, self.vehicle.gimbal_control(**d.params))
        # A port that reports its COMMAND_ACK gets the same receipt mapping as
        # loiter_at(). A send-only port can only claim that the command left.
        if isinstance(result, CommandReceipt):
            return self._receipt(action, result)
        return Admission("sent_unconfirmed", "readback_required", action)

    @staticmethod
    def _receipt(action, result) -> Admission:
        if result.ok:
            return Admission("accepted_unconfirmed", "readback_required", action)
        # ACK/result code may report a rejection, but no command is retried or substituted.
        status = "transport_denied" if result.ack_result in {1, 2, 3, 4, 6} else "transport_uncertain"
        return Admission(status, "no_positive_acceptance", action)
