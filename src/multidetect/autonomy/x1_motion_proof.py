"""Reject-only X1 motion proof over a trusted, bounded execution trajectory."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, fields, replace
from fractions import Fraction
from typing import TYPE_CHECKING

from multidetect.terrain_dem import LocalDemGrid

from .airframe_profile import AirframeProfile
from .mission_package import MissionPackage, effective_no_fly_radius
from .x1_contingency_executor import Decision, MotionProof, RuntimeFrame, X1AirbornePlanAdapter
from .x1_corridor import CORRIDOR_TUBE_HALF_WIDTH_M, X1CorridorLowering, slice_leg
from .x1_mission_first import (
    Action, Battery, Bounds, Clearance, Emergency, Environment, Evidence, HardClock,
    Quality, Resources, TerrainSlice, _rounded,
)
from .x1_mission import (
    AGL_MAX_M, AGL_MIN_M, FW_PASS_CROSS_M, FW_PASS_MAX_STEP_M, FW_PASS_OUTWARD_M,
    POSITION_MARGIN_M, X1MissionStep, X1PlanError, _terrain_bounds,
)

if TYPE_CHECKING:
    from .x1_visible_calibration import VisibleFrameProof

Point = tuple[float, float, float]  # DEM-local north/east and metres AMSL, never PX4 NED.
Box = tuple[float, float, float, float, float, float]  # N min/max, E min/max, AMSL min/max.
_PHASES = frozenset({"mc", "fw", "transition", "landing"})
_ANCHOR_TOL_M = 0.01  # Numeric agreement of lowered endpoints, not a tracking allowance.


@dataclass(frozen=True, slots=True)
class MotionInputs:
    """Same-frame host resource observations; never inferred from the old veto fields."""

    battery: Battery | None = None
    hard_clock: HardClock | None = None
    plan_remaining_s: Bounds | None = None
    quality: Quality = Quality.VERIFIED
    visible_proof: VisibleFrameProof | None = None


@dataclass(frozen=True, slots=True)
class MissionFirstFrame(RuntimeFrame):
    mission_first_inputs: MotionInputs | None = None


@dataclass(frozen=True, slots=True)
class SweepEvidence:
    """Optional certificates from the trusted producer of this exact sweep.

    Bounds concern the complete candidate, not one segment or the reservation.
    Obstacle collision requires unavoidable occupied space, not box overlap.
    Emergency evidence must cover the alternatives, including glide and recovery.
    """

    demand_wh: Bounds | None = None
    duration_s: Bounds | None = None
    obstacle_collision_proven: bool = False
    emergency: Emergency | None = None


class LiveMotionProof(MotionProof):
    """Opt-in proof with an in-memory sidecar excluded from dataclass serialization."""

    __slots__ = ("mission_first", "policy_capability", "mission_first_motion")
    mission_first: Evidence | None

    @classmethod
    def with_evidence(cls, proof: MotionProof, evidence: Evidence | None, *, capability=None, motion=None):
        result = cls(**{field.name: getattr(proof, field.name) for field in fields(MotionProof)})
        object.__setattr__(result, "mission_first", evidence)
        object.__setattr__(result, "policy_capability", capability)
        object.__setattr__(result, "mission_first_motion", motion)
        return result

    def with_legacy_fields(self, **changes):
        return self.with_evidence(replace(self, **changes), self.mission_first,
                                  capability=self.policy_capability, motion=self.mission_first_motion)


@dataclass(frozen=True, slots=True)
class SweptLeg:
    """Certified tracking extent around a segment, including any entry and exit transients.

    The box is deliberately conservative. Split long or diagonal legs when
    their box would cover unrelated terrain or violate a corner of the fence.
    Duration is an upper bound through this leg, not a nominal ETA.
    """

    phase: str
    start: Point
    end: Point
    padding_ne_m: float
    padding_alt_m: float
    duration_s: float
    peak_power_w: float
    # True only for the final slice of a command. Interior slice ends are not
    # command anchors and must not be compared as route waypoints.
    command_end: bool = True

    def box(self) -> Box:
        n, e, z = zip(self.start, self.end, strict=True)
        h, v = self.padding_ne_m, self.padding_alt_m
        return min(n) - h, max(n) + h, min(e) - h, max(e) + h, min(z) - v, max(z) + v


@dataclass(frozen=True, slots=True)
class LandingPad:
    """Surveyed touchdown disk with a hard terrain-elevation error/relief bound.

    The host vouches that the whole disk is landable, not just its centre.
    """

    point: Point
    radius_m: float
    elevation_error_m: float


@dataclass(frozen=True, slots=True)
class ExecutionSweep:
    """Host-only evidence from the exact runner/native lowering for this tick.

    Includes every branch through landing or an enforced revalidation point.
    For this slice only a single path (no divergent motion branch) is supported.
    The producer must bound actual motion (incl. wind and tracking dynamics),
    not copy the airframe's admission limits or planner's requested setpoints.
    """

    frame_id: int
    decision_digest: str
    legs: tuple[SweptLeg, ...]
    max_bank_deg: float | None
    max_climb_mps: float | None
    max_descent_mps: float | None
    max_acceleration_mps2: float | None
    max_angular_rate_dps: float | None
    min_airspeed_mps: float | None = None
    max_airspeed_mps: float | None = None
    landing_pad: LandingPad | None = None
    # Native Hold/orbit otherwise has no upper bound on residence time.
    hold_revalidation_enforced: bool = False
    # On an off-nominal FW work edge, no second path may execute under this proof.
    failure_revalidation_enforced: bool = False
    mission_first: SweepEvidence | None = None


def _number(value, minimum=-100_000.0, maximum=1e6):
    return type(value) in (int, float) and minimum <= value <= maximum


def _nonnegative(value):
    return value if _number(value, 0.0) else None


def _point(value):
    return isinstance(value, tuple) and len(value) == 3 and all(_number(x) for x in value)


def _same(a, b):
    return math.dist(a, b) <= _ANCHOR_TOL_M


def _phase_groups(legs):
    groups = []
    for leg in legs:
        if not groups or groups[-1][0].phase != leg.phase:
            groups.append([])
        groups[-1].append(leg)
    return groups


def _corners(box):
    return tuple((n, e) for n in box[:2] for e in box[2:4])


def _corridor_box_samples(box):
    """Corners, edge midpoints and centre of a box (corridor mode only; stricter than corners)."""
    n0, n1, e0, e1, *_ = box
    n_mid, e_mid = (n0 + n1) / 2.0, (e0 + e1) / 2.0
    return (*_corners(box), (n_mid, e0), (n_mid, e1), (n0, e_mid), (n1, e_mid), (n_mid, e_mid))


def _box_distance(box, point):
    n0, n1, e0, e1, *_ = box
    n, e = point
    return math.hypot(max(n0 - n, 0, n - n1), max(e0 - e, 0, e - e1))


def _segment_distance(start, end, point):
    """Distance from a 2-D point to a closed segment (same as x1_plan's helper)."""
    dn, de = end[0] - start[0], end[1] - start[1]
    length2 = dn * dn + de * de
    t = 0.0 if not length2 else min(1.0, max(0.0, ((point[0] - start[0]) * dn
                                                  + (point[1] - start[1]) * de) / length2))
    return math.dist(point, (start[0] + t * dn, start[1] + t * de))


class X1MotionProofBuilder:
    """Bind the original lowering, DEM and obstacle coverage before flight."""

    def __init__(self, package: MissionPackage, profile: AirframeProfile, terrain: LocalDemGrid,
                 steps: tuple[X1MissionStep, ...], *, mission_radius_m: float,
                 terrain_error_m: float | None = None,
                 obstacle_clearance: Callable[[Box], float | None] | None = None,
                 execution_sweep: Callable[[Decision, RuntimeFrame], ExecutionSweep | None] | None = None,
                 corridor: X1CorridorLowering | None = None, mc_battery: bool = False):
        self.package, self.profile, self.terrain = package, profile, terrain
        self.terrain_error_m, self.obstacle_clearance = terrain_error_m, obstacle_clearance
        self.execution_sweep = execution_sweep
        self._corridor = corridor
        self._mc_battery = mc_battery
        if mc_battery:
            if (corridor is not None or package.mode != "sim" or not _number(mission_radius_m, 0.001, 100_000)
                    or tuple(s.primitive for s in steps) != (
                        "vtol_takeoff", "mc_goto_waypoint", "mc_return_to_home", "vtol_land")
                    or any(s.command is None or s.command.kind != "mc_reposition" or s.command.mode != "MC"
                           for s in steps[1:3])):
                raise ValueError("expected the admitted X1 MC out-and-back lowering")
            self.home_ne = tuple(package.document["home"])
            self.home_z = terrain.sample_local(*self.home_ne).elevation_m
            n, e, down = steps[1].command.target_ned
            if steps[2].command.target_ned != (0.0, 0.0, down) or not math.hypot(n, e) > 0:
                raise ValueError("expected a common MC transit height and a home terminal")
            self.home_arrival = (*self.home_ne, self.home_z - down)
        elif corridor is None:
            if tuple(s.primitive for s in steps) != (
                "vtol_takeoff", "fw_transition", "fw_goto_waypoint", "back_transition", "mc_return_to_home", "vtol_land"
            ) or not _number(mission_radius_m, 0.001, 100_000):
                raise ValueError("expected the admitted X1 one-waypoint lowering and radius")
            self.home_ne = tuple(package.document["home"])
            self.home_z = terrain.sample_local(*self.home_ne).elevation_m
            outbound, inbound = steps[2].command, steps[4].command
            n, e, down = outbound.target_ned
            if inbound.target_ned != (0.0, 0.0, down) or not math.hypot(n, e) > 0:
                raise ValueError("expected a common cruise height and a home terminal")
            length = math.hypot(n, e)
            self.outbound = self.home_ne[0] + n, self.home_ne[1] + e, self.home_z - down
            self.home_arrival = (*self.home_ne, self.home_z - down)
            self.tangent = n / length, e / length
            self.runout_end = length + FW_PASS_MAX_STEP_M + POSITION_MARGIN_M + profile.transition.timeout_s * (
                profile.max_airspeed_mps + profile.endurance.wind_margin_mps
            )
        else:
            if not _number(mission_radius_m, 0.001, 100_000):
                raise ValueError("expected the admitted X1 corridor lowering and radius")
            self.home_ne = tuple(package.document["home"])
            self.home_z = terrain.sample_local(*self.home_ne).elevation_m
            self._validate_corridor_route(steps, corridor)
        self.area = dict(package.document["operating_area"])
        context = package.document.get("x1_planning")
        self.corridor = dict(context["corridor"]) if context else self.area
        self.radius = min(mission_radius_m, context["max_distance_from_home_m"]) if context else mission_radius_m
        self.zones = package.no_fly_zones
        # Corridor native RTL is gated by a precomputed direct-to-home chord
        # from every FW slice start. Missing terrain/obstacle evidence leaves
        # the table empty so no return is ever offered.
        self._rtl_clearance = self._precompute_corridor_rtl_clear() if corridor is not None else {}

    def _validate_corridor_route(self, steps, corridor):
        """Bind the proof to the exact corridor lowering; any mismatch is fatal."""
        bounds = self.package.assumed_sim_corridor
        if not isinstance(corridor, X1CorridorLowering) or bounds is None or self.package.mode != "sim":
            raise ValueError("corridor proof requires the assumed SIM corridor package")
        legs = corridor.legs
        n = len(legs)
        if tuple(s.primitive for s in steps) != corridor.pattern or len(steps) != n + 5:
            raise ValueError("steps do not match the corridor lowering pattern")
        if not 2 <= n <= bounds.max_fw_legs:
            raise ValueError("corridor leg count outside max_fw_legs")
        if sum(1 for s in steps if s.primitive == "fw_goto_waypoint") != n:
            raise ValueError("corridor pattern and leg count disagree")
        expected_runout = FW_PASS_MAX_STEP_M + POSITION_MARGIN_M + self.profile.transition.timeout_s * (
            self.profile.max_airspeed_mps + self.profile.endurance.wind_margin_mps)
        if not _number(corridor.runout_m, 0.0) \
                or abs(corridor.runout_m - expected_runout) > _ANCHOR_TOL_M:
            raise ValueError("corridor runout differs from the profile back-transition bound")
        if type(corridor.max_sweep_legs) is not int or not 0 < corridor.max_sweep_legs <= bounds.max_sweep_legs:
            raise ValueError("invalid corridor sweep cap")
        if bool(corridor.standoff_gate_enabled) != bool(bounds.standoff_gate_enabled):
            raise ValueError("standoff gate setting differs from the package corridor")
        downs = []
        for index, leg in enumerate(legs):
            if leg.index != index + 1 or not _point(leg.start_amsl) or not _point(leg.end_amsl) \
                    or abs(leg.tube_half_width_m - CORRIDOR_TUBE_HALF_WIDTH_M) > _ANCHOR_TOL_M \
                    or not _number(leg.vertex_turn_deg, 0.0):
                raise ValueError("invalid corridor leg geometry")
            if index and not _same(legs[index - 1].end_amsl, leg.start_amsl):
                raise ValueError("corridor legs are not head-to-tail")
            command = steps[2 + index].command
            if command is None or not _point(command.target_ned):
                raise ValueError("corridor FW command is missing its target")
            n_offset, e_offset, down = command.target_ned
            target = (self.home_ne[0] + n_offset, self.home_ne[1] + e_offset, self.home_z - down)
            if not _same(target, leg.end_amsl):
                raise ValueError("corridor FW target does not match the lowered vertex")
            downs.append(down)
        if any(abs(down - downs[0]) > _ANCHOR_TOL_M for down in downs):
            raise ValueError("corridor FW commands do not share one cruise height")
        recovery = steps[3 + n].command
        if recovery is None or not _point(recovery.target_ned) \
                or not _same(recovery.target_ned, (0.0, 0.0, downs[0])):
            raise ValueError("corridor MC return is not the home terminal at cruise height")
        last_fw = steps[1 + n].command
        gate_marked = last_fw is not None and bool(last_fw.metadata.get("corridor_gate"))
        if bounds.standoff_gate_enabled:
            if not gate_marked or not (isinstance(corridor.gate_ne, tuple) and len(corridor.gate_ne) == 2
                                       and all(_number(value) for value in corridor.gate_ne)):
                raise ValueError("corridor gate is not bound to the final FW command")
            if not _same((*corridor.gate_ne, legs[-1].cruise_msl), legs[-1].end_amsl):
                raise ValueError("corridor gate does not match the final FW vertex")
            if abs(math.dist(corridor.gate_ne, self.home_ne) - bounds.standoff_m) > _ANCHOR_TOL_M:
                raise ValueError("corridor gate is not at the template standoff distance")
        elif gate_marked or corridor.gate_ne is not None:
            raise ValueError("standoff gate is present but disabled in the corridor template")

    def __call__(self, decision: Decision, frame: RuntimeFrame) -> MotionProof:
        sweep = self.execution_sweep(decision, frame) if self.execution_sweep is not None else None
        return self.build(decision, frame, sweep)

    def _in_original_corridor(self, boxes):
        tn, te = self.tangent
        for box in boxes:
            for n, e in _corners(box):
                n, e = n - self.home_ne[0], e - self.home_ne[1]
                if not (-POSITION_MARGIN_M <= n * tn + e * te <= self.runout_end
                        and abs(-n * te + e * tn) <= FW_PASS_OUTWARD_M + POSITION_MARGIN_M):
                    return False
        return True

    def _corridor_turn_pad_m(self):
        bounds = self.package.assumed_sim_corridor
        r_min = math.ceil(
            self.profile.max_airspeed_mps ** 2
            / (9.80665 * math.tan(math.radians(self.profile.max_bank_deg))))
        wind_drift = (self.profile.endurance.wind_margin_mps * math.pi * r_min
                      / self.profile.cruise_airspeed_mps)
        return 2.0 * r_min + FW_PASS_CROSS_M + bounds.fw_tracking_m + wind_drift

    def _corridor_segments(self):
        """Leg tubes plus the final back-transition overshoot; never the raw AABB."""
        corridor = self._corridor
        segments = [(leg.start_ne, leg.end_ne, leg.tube_half_width_m) for leg in corridor.legs]
        last = corridor.legs[-1]
        if corridor.gate_ne is not None:
            distance = math.dist(corridor.gate_ne, self.home_ne)
            if distance > 0:
                ux = (self.home_ne[0] - corridor.gate_ne[0]) / distance
                uy = (self.home_ne[1] - corridor.gate_ne[1]) / distance
            else:
                ux = uy = 0.0
            length = max(distance, corridor.runout_m)
            end = (corridor.gate_ne[0] + ux * length, corridor.gate_ne[1] + uy * length)
        else:
            length = math.dist(last.start_ne, last.end_ne)
            if length > 0:
                ux = (last.end_ne[0] - last.start_ne[0]) / length
                uy = (last.end_ne[1] - last.start_ne[1]) / length
            else:
                ux = uy = 0.0
            end = (last.end_ne[0] + ux * corridor.runout_m,
                   last.end_ne[1] + uy * corridor.runout_m)
        segments.append((last.end_ne, end, last.tube_half_width_m))
        turn_pad = self._corridor_turn_pad_m()
        pads = [(leg.start_ne, turn_pad) for leg in corridor.legs[1:] if leg.vertex_turn_deg > 1e-6]
        return segments, pads

    @staticmethod
    def _in_box(box, point):
        return (box[0] <= point[0] <= box[1] and box[2] <= point[1] <= box[3]
                and box[4] <= point[2] <= box[5])

    def _chord_leg_clear(self, leg, box):
        """Fence/terrain/obstacle-only clearance for one native RTL chord slice."""
        if not self._fence_clear(leg, box):
            return False
        if not _number(self.terrain_error_m, 0.0):
            return False
        try:
            low, high = _terrain_bounds(self.terrain, box[:4])
        except (ValueError, OSError, RuntimeError):
            return False
        error = self.terrain_error_m
        agl = box[4] - high - error
        if agl < AGL_MIN_M or AGL_MAX_M - (box[5] - low + error) < 0:
            return False
        if self.obstacle_clearance is None:
            return False
        try:
            margin = self.obstacle_clearance(box)
        except (ValueError, OSError, RuntimeError):
            return False
        return _number(margin, 0.0)

    def _disk_clear(self, centre, radius, low, high):
        """Check the whole disk, including its interior and vertical band."""
        if not (_number(radius, 0.001) and _point((*centre[:2], low)) and _number(high, low)):
            return False
        leg = SweptLeg("fw", (*centre[:2], low), (*centre[:2], high), radius, 0.0, 0.0, 0.0)
        return self._chord_leg_clear(leg, leg.box())

    def _precompute_corridor_rtl_clear(self):
        """Cover every admitted fix in each slice's box with a widened chord."""
        if not _number(self.terrain_error_m, 0.0) or self.obstacle_clearance is None:
            return {}
        tracking = self.package.assumed_sim_corridor.fw_tracking_m
        return {index: tuple((item.box(), self._corridor_chord_clear(item.start, item.box(), tracking))
                             for item in group)
                for index, group in enumerate(self._corridor.leg_slices, start=1)}

    def _corridor_chord_clear(self, start, entry, tracking):
        bounds, corridor = self.package.assumed_sim_corridor, self._corridor
        home = (*self.home_ne, corridor.cruise_msl)
        # For a common home endpoint the displacement of any admissible chord
        # from the nominal chord decreases towards home.
        north, east, alt = start
        horizontal = tracking + max(
            abs(entry[0] - north), abs(entry[1] - north), abs(entry[2] - east), abs(entry[3] - east))
        vertical = max(abs(entry[4] - alt), abs(entry[5] - alt))
        try:
            pieces = slice_leg(start, home, 0.0, 0.0, 1.0, bounds.fw_leg_peak_power_w,
                               bounds.slice_m, max_slices=corridor.max_sweep_legs)
        except X1PlanError:
            return False
        chord = (SweptLeg("fw", piece.start, piece.end, horizontal, vertical, 0.0, 0.0)
                 for piece in pieces)
        return all(self._chord_leg_clear(leg, leg.box()) for leg in chord)

    def corridor_rtl_clear(self, index, point, *, hold_exit=None):
        """Check this leg's slice verdicts or its separately proved Hold entry."""
        if self._corridor is None or type(index) is not int or not _point(point):
            return False
        matches = [ok for box, ok in self._rtl_clearance.get(index, ()) if self._in_box(box, point)]
        if matches:
            return all(matches)
        return hold_exit is not None and self._in_box(hold_exit, point)

    def corridor_hold_exit(self, bound, index, *, min_return_alt_m, tracking_m):
        """Prove a per-leg entry box for all departures from a tracked Hold orbit."""
        radius = bound.site.radius_m + tracking_m
        north, east, alt = bound.centre
        low, high = alt - bound.padding_alt_m, alt + bound.padding_alt_m
        if low < min_return_alt_m or not self._disk_clear((north, east), radius, low, high):
            return None
        if not self.corridor_rtl_clear(index, bound.centre):
            return None
        orbit = (north - radius, north + radius, east - radius, east + radius, low, high)
        if not (self._in_box(bound.entry, orbit[::2]) and self._in_box(bound.entry, orbit[1::2])):
            return None
        if any(not ok and all(lo <= hi2 and lo2 <= hi for lo, hi, lo2, hi2 in
                              zip(box[::2], box[1::2], orbit[::2], orbit[1::2], strict=True))
               for box, ok in self._rtl_clearance.get(index, ())):
            return None
        return orbit if self._corridor_chord_clear(bound.centre, orbit, tracking_m) else None

    @property
    def corridor_min_cruise_rel_home_m(self):
        return None if self._corridor is None else self._corridor.cruise_msl - self.home_z

    def corridor_rtl_ready(self, *, return_alt_m, descend_alt_m, loiter_radius_m, pad):
        """Require a surveyed home orbit and a return that needs no initial climb."""
        min_cruise = self.corridor_min_cruise_rel_home_m
        if (min_cruise is None or not _number(return_alt_m, 0.0, min_cruise)
                or pad is None or not _number(loiter_radius_m, 0.001, pad.radius_m)):
            return False
        top = self._corridor.cruise_msl
        low = min(top, self.home_z + descend_alt_m)
        return self._disk_clear(self.home_ne, loiter_radius_m, low, top)

    def _in_corridor_union(self, boxes):
        """Every box corner must lie in the union of leg tubes and vertex turn pads."""
        segments, pads = self._corridor_segments()
        for box in boxes:
            # Corners alone can miss a concave union, so edge midpoints and the centre must pass too.
            for n, e in _corridor_box_samples(box):
                if any(math.dist((n, e), centre) <= pad for centre, pad in pads):
                    continue
                if min(_segment_distance(start, end, (n, e)) - width
                       for start, end, width in segments) > 1e-9:
                    return False
        return True

    def _position_in_leg(self, point, index):
        corridor = self._corridor
        leg = corridor.legs[index - 1]
        if _segment_distance(leg.start_ne, leg.end_ne, point[:2]) <= leg.tube_half_width_m + 1e-9:
            return True
        # A continue just after a vertex is still in the turn pad but may be
        # outside the new leg's straight tube. The same circular pad that the
        # corridor union already uses at this vertex also admits the leg that
        # starts there. Only legs after the first have a previous vertex; the
        # sweep is still rebuilt and checked slice by slice from the live fix.
        return (index > 1 and leg.vertex_turn_deg > 1e-6
                and math.dist(point[:2], leg.start_ne) <= self._corridor_turn_pad_m() + 1e-9)

    def _route_matches_corridor(self, d, frame, sweep, boxes, *, native_fw_rtl=False):
        """Match a continue, Hold or native-RTL sweep against the corridor lowering."""
        corridor = self._corridor
        n = len(corridor.legs)
        groups = _phase_groups(sweep.legs)
        phases = tuple(group[0].phase for group in groups)
        first, last = sweep.legs[0].start, sweep.legs[-1].end
        if type(frame.active_motion_index) is not int:
            return False
        mc_terminal = (frame.active_motion_index, frame.vtol_state) == (n + 2, "mc")
        if d.action == "land-now":
            return (mc_terminal and phases == ("landing",)
                    and all(_same(first[:2], leg.end[:2]) for leg in sweep.legs))
        if d.action == "loiter" and mc_terminal:
            return self._hold_matches(d, frame, sweep, phases, boxes[-1])
        if not _same(last, (*self.home_ne, self.home_z)):
            return False
        if d.action == "return" and mc_terminal:
            return (phases == ("mc", "landing") and self._in_corridor_union(boxes)
                    and all(_same(leg.start[:2], self.home_ne) and _same(leg.end[:2], self.home_ne)
                            for leg in groups[-1]))
        if native_fw_rtl:
            return self._corridor_native_rtl_matches(d, frame, sweep, groups, phases)
        if d.action == "loiter":
            return self._hold_matches_corridor(d, frame, sweep, groups, phases, boxes)
        if d.action != "continue" or type(frame.active_motion_index) is not int:
            return False
        index, mode = frame.active_motion_index, frame.vtol_state
        if 1 <= index <= n:
            if mode != "fw" or sweep.failure_revalidation_enforced is not True:
                return False
            if not self._position_in_leg(frame.position_ne_amsl, index):
                return False
            prefix = ("fw", "transition")
        elif index == n + 1:
            if mode != "fw":
                return False
            prefix = ("transition",)
        elif index == n + 2:
            if mode != "mc":
                return False
            prefix = ()
        else:
            return False
        if not self._in_corridor_union(boxes) or phases != (*prefix, "mc", "landing"):
            return False
        if not all(_same(leg.start[:2], self.home_ne) and _same(leg.end[:2], self.home_ne)
                   for leg in groups[-1]):
            return False
        if 1 <= index <= n:
            fw = groups[0]
            if not _same(fw[-1].end, corridor.legs[-1].end_amsl):
                return False
            anchors = [leg.end for leg in fw if leg.command_end is True]
            expected = [leg.end_amsl for leg in corridor.legs[index - 1:]]
            if len(anchors) != len(expected) or any(
                    not _same(anchor, target) for anchor, target in zip(anchors, expected, strict=True)):
                return False
        return True

    def _route_matches(self, d, frame, sweep, boxes, *, native_fw_rtl=False):
        if self._corridor is not None:
            return self._route_matches_corridor(d, frame, sweep, boxes, native_fw_rtl=native_fw_rtl)
        groups = _phase_groups(sweep.legs)
        phases = tuple(group[0].phase for group in groups)
        first, last = sweep.legs[0].start, sweep.legs[-1].end
        if self._mc_battery:
            if frame.vtol_state != "mc" or frame.active_motion_index not in (0, 1) or native_fw_rtl:
                return False
            if d.action == "land-now":
                return phases == ("landing",) and all(_same(first[:2], x.end[:2]) for x in sweep.legs)
            return (d.action == "return" and phases == ("mc", "landing")
                    and _same(last, (*self.home_ne, self.home_z))
                    and _same(groups[-1][0].start, self.home_arrival)
                    and all(_same(x.start[:2], self.home_ne) and _same(x.end[:2], self.home_ne)
                            for x in groups[-1]))
        if native_fw_rtl:
            # Direct native RTL uses the mission package corridor (checked by
            # _fence_clear), not the narrow compiled straight-line connector.
            return (d.action == "return" and frame.vtol_state == "fw" and frame.native_hold_active is True
                    and phases == ("fw", "transition", "mc", "landing")
                    and _same(last, (*self.home_ne, self.home_z))
                    and all(_same(x.start[:2], self.home_ne) and _same(x.end[:2], self.home_ne)
                            for x in groups[-1]))
        if d.action == "loiter":
            return self._hold_matches(d, frame, sweep, phases, boxes[-1])

        if d.action == "land-now":
            return (frame.vtol_state == "mc" and phases == ("landing",)
                    and all(_same(first[:2], x.end[:2]) for x in sweep.legs))

        if d.action not in {"continue", "return", "retask"} or not _same(last, (*self.home_ne, self.home_z)):
            return False
        mode = frame.vtol_state
        prefix = ()
        if d.action == "continue":
            if not self._in_original_corridor(boxes):
                return False
            # Indices are of command-bearing steps in the admitted lowering.
            stage = (frame.active_motion_index, mode)
            if stage == (1, "fw"):
                if sweep.failure_revalidation_enforced is not True or phases[:1] != ("fw",):
                    return False
                prefix = "fw", "transition"
                n, e = first[0] - self.outbound[0], first[1] - self.outbound[1]
                passed = n * self.tangent[0] + e * self.tangent[1] >= 0
                if not passed and not _same(groups[0][-1].end, self.outbound):
                    return False
            elif stage == (2, "fw"):
                prefix = ("transition",)
            elif stage != (3, "mc"):
                return False
        elif d.action == "return":
            if mode not in {"fw", "mc"} or not self._in_original_corridor(boxes):
                return False
            prefix = ("transition",) if mode == "fw" else ()
        else:
            if d.plan is None or X1AirbornePlanAdapter.check_airborne_plan(d.plan, frame) is not None:
                return False
            self.package.validate_plan(d.plan)
            if mode == "fw":
                work = d.plan.steps[:-2]
                prefix = ("transition",)
                if work:
                    if (len(work) != 1 or work[0].skill != "fw_goto_waypoint" or phases[:1] != ("fw",)
                            or sweep.failure_revalidation_enforced is not True):
                        return False
                    params = work[0].params
                    if params["target_ref"] not in self.package.document["places"]:
                        return False
                    target = self.package.refs[params["target_ref"]]
                    altitude = self.terrain.sample_local(*target).elevation_m + params["altitude_agl_m"]
                    if not _same(groups[0][-1].end, (*target, altitude)):
                        return False
                    prefix = "fw", "transition"
        if phases != (*prefix, "mc", "landing"):
            return False
        if d.action == "return" and not _same(groups[-1][0].start, self.home_arrival):
            return False
        # Require an explicit home arrival before beginning the vertical landing.
        return all(_same(leg.start[:2], self.home_ne) and _same(leg.end[:2], self.home_ne) for leg in groups[-1])

    def _corridor_native_rtl_matches(self, d, frame, sweep, groups, phases):
        """Direct native RTL only: fence-checked chord, then home descent/landing."""
        if (d.action != "return" or frame.vtol_state != "fw"
                or frame.native_hold_active is not True
                or not 1 <= frame.active_motion_index <= len(self._corridor.legs)
                or phases != ("fw", "transition", "mc", "landing")):
            return False
        fw = groups[0]
        if not _same(fw[-1].end[:2], self.home_ne):
            return False
        return all(_same(leg.start[:2], self.home_ne) and _same(leg.end[:2], self.home_ne)
                   for leg in groups[-1])

    def _hold_matches_corridor(self, d, frame, sweep, groups, phases, boxes):
        """First legs are the Hold disk, then the native return through landing."""
        hold = frame.hold_sites.get(d.params.get("hold_ref"))
        if (not hold or hold.mode != "fw" or frame.vtol_state != "fw"
                or not 1 <= frame.active_motion_index <= len(self._corridor.legs)
                or len(groups[0]) < 2 or sweep.hold_revalidation_enforced is not True
                or phases != ("fw", "transition", "mc", "landing")):
            return False
        if not _number(hold.radius_m, 0.001) or not all(
                _number(value) for value in (hold.lat_deg, hold.lon_deg, hold.alt_amsl_m)):
            return False
        centre = self.terrain.local_from_wgs84(hold.lat_deg, hold.lon_deg)
        first, radius = sweep.legs[0], hold.radius_m
        if not (_same(first.end, (*centre, hold.alt_amsl_m))
                and first.padding_ne_m >= radius):
            return False
        n0, n1, e0, e1, z0, z1 = boxes[0]
        if not (n0 <= centre[0] - radius and centre[0] + radius <= n1
                and e0 <= centre[1] - radius and centre[1] + radius <= e1
                and z0 <= hold.alt_amsl_m <= z1):
            return False
        if not _same(groups[0][-1].end[:2], self.home_ne):
            return False
        return all(_same(leg.start[:2], self.home_ne) and _same(leg.end[:2], self.home_ne)
                   for leg in groups[-1])

    def _hold_matches(self, d, frame, sweep, phases, orbit_box):
        hold = frame.hold_sites.get(d.params["hold_ref"])
        if not hold or hold.mode != frame.vtol_state or sweep.hold_revalidation_enforced is not True:
            return False
        first, last = sweep.legs[0].start, sweep.legs[-1].end
        if frame.vtol_state == "mc":
            return phases == ("mc",) and all(_same(first, x.end) for x in sweep.legs)
        if phases != ("fw",) or not _number(hold.radius_m, 0.001) or not all(
            _number(value) for value in (hold.lat_deg, hold.lon_deg, hold.alt_amsl_m)
        ):
            return False
        n, e = self.terrain.local_from_wgs84(hold.lat_deg, hold.lon_deg)
        r = hold.radius_m
        n0, n1, e0, e1, z0, z1 = orbit_box
        # A centre within anchoring tolerance does not imply that the disk fits.
        # Keep the explicit padding requirement as well as all four disk extents.
        return (_same(last, (n, e, hold.alt_amsl_m)) and sweep.legs[-1].padding_ne_m >= r
                and n0 <= n - r and n + r <= n1 and e0 <= e - r and e + r <= e1
                and z0 <= hold.alt_amsl_m <= z1)

    def _fence_clear(self, leg, box):
        if any(not (area["north_min_m"] <= n <= area["north_max_m"]
                    and area["east_min_m"] <= e <= area["east_max_m"])
               for n, e in _corners(box) for area in (self.area, self.corridor)):
            return False
        if any(math.dist(corner, self.home_ne) > self.radius for corner in _corners(box)):
            return False
        if any(_box_distance(box, centre) <= effective_no_fly_radius(radius) for centre, radius in self.zones):
            return False
        # Terminal contact is the only exception to the package altitude floor.
        return (box[5] - self.home_z <= self.area["max_altitude_m"]
                and (leg.phase == "landing" or box[4] - self.home_z >= self.area["min_altitude_m"]))

    def _pad_contains_contact(self, leg, box, pad, final_end, dem_low, dem_high, *, contact_radius_m=None):
        return (isinstance(pad, LandingPad) and _point(pad.point) and _number(pad.radius_m, 0.001)
                and _number(pad.elevation_error_m, self.terrain_error_m) and _same(final_end, pad.point)
                and (all(math.dist(corner, pad.point[:2]) <= pad.radius_m for corner in _corners(box))
                     if contact_radius_m is None else 0 <= contact_radius_m <= pad.radius_m)
                and pad.point[2] - pad.elevation_error_m <= dem_low
                and dem_high <= pad.point[2] + pad.elevation_error_m
                and leg.start[2] >= leg.end[2]
                and box[4] >= pad.point[2] - pad.elevation_error_m)

    def _terrain_clearance(self, legs, boxes, pad, *, all_airborne=False):
        margins, transition_agl = [], []
        landed = False
        for index, (leg, box) in enumerate(zip(legs, boxes, strict=True)):
            low, high = _terrain_bounds(self.terrain, box[:4])
            error = self.terrain_error_m
            agl = box[4] - high - error
            if leg.phase == "landing":
                # Check the entire touchdown footprint. The surveyed disk is
                # the only volume in which contact with the surface is allowed.
                if not self._pad_contains_contact(leg, box, pad, legs[-1].end, low - error, high + error):
                    return None, None, False
                if index < len(legs) - 1:
                    if agl <= 0:  # Only the last segment may enter the surveyed contact region.
                        return None, None, False
                    margins.append(agl)
                elif leg.start[2] <= leg.end[2] or leg.start[2] - leg.padding_alt_m <= high + error:
                    return None, None, False
                else:
                    landed = True
                continue
            margins.append(agl)
            if all_airborne or leg.phase in {"fw", "transition"}:
                margins.extend((agl - AGL_MIN_M, AGL_MAX_M - (box[5] - low + error)))
            if leg.phase == "transition":
                transition_agl.append(agl)
        return min(margins, default=0.0), min(transition_agl, default=None), landed

    def _mission_terrain(self, legs, boxes, pad, conflict, turn_count, *, all_airborne, contact_radius_m):
        slices, soft_margins = [], []
        complete, landing = True, False
        error = self.terrain_error_m
        invalid = conflict is True or (error is not None and not _number(error, 0.0))
        dem_available = not invalid and error is not None
        check_agl = any(leg.phase in {"fw", "transition"} or
                        (all_airborne and leg.phase != "landing") for leg in legs)
        for i, (leg, box) in enumerate(zip(legs, boxes, strict=True)):
            altitude = Bounds(box[4], box[5])
            section = TerrainSlice(altitude, Bounds(None, None), unavoidable=i >= turn_count)
            if dem_available:
                try:
                    lo, hi = _terrain_bounds(self.terrain, box[:4])
                    if not (_number(lo) and _number(hi) and lo <= hi):
                        raise ValueError("invalid DEM interval")
                except X1PlanError as exc:
                    invalid |= exc.code != "DEM_COVERAGE"
                except (ValueError, OSError, RuntimeError):
                    invalid = True
                else:
                    dem = Bounds(_rounded(Fraction(lo) - Fraction(error), -math.inf),
                                 _rounded(Fraction(hi) + Fraction(error), math.inf))
                    if leg.phase != "landing" and (all_airborne or leg.phase in {"fw", "transition"}):
                        soft_margins.append(min(box[4] - dem.upper - AGL_MIN_M,
                                                AGL_MAX_M - (box[5] - dem.lower)))
                    if leg.phase == "landing" and i == len(legs) - 1:
                        # The entire terminal footprint must be surveyed and its
                        # entry must be in the air. Earlier slices never get the exception.
                        landing = (self._pad_contains_contact(leg, box, pad, leg.end, dem.lower, dem.upper,
                                                          contact_radius_m=contact_radius_m)
                                   and leg.start[2] > leg.end[2]
                                   and leg.start[2] - leg.padding_alt_m > dem.upper)
                    section = TerrainSlice(altitude, dem, i >= turn_count, landing)
            complete &= section.dem_m.lower is not None
            slices.append(section)
        # A known negative margin is useful even when another section is missing.
        soft_margin = min(soft_margins, default=None)
        if not complete and (soft_margin is None or soft_margin >= 0):
            soft_margin = None
        return slices, complete, invalid, landing, check_agl, soft_margin

    def _mission_evidence(self, decision, frame, sweep, legs, hazard_legs, hazard_boxes,
                          *, all_airborne, installed_continue, margins, bad_obstacles, contact_radius_m):
        inputs = frame.mission_first_inputs
        certificate = sweep.mission_first if isinstance(sweep.mission_first, SweepEvidence) else SweepEvidence()
        invalid = (bad_obstacles or inputs.quality is Quality.INVALID
                   or sweep.mission_first is not None and not isinstance(sweep.mission_first, SweepEvidence)
                   or type(certificate.obstacle_collision_proven) is not bool)
        slices, complete, bad_dem, landed, check_agl, agl = self._mission_terrain(
            hazard_legs, hazard_boxes, sweep.landing_pad, frame.terrain_conflict,
            len(hazard_legs) - len(legs), all_airborne=all_airborne, contact_radius_m=contact_radius_m)
        obstacle = Clearance.UNKNOWN
        if certificate.obstacle_collision_proven is True:
            obstacle = Clearance.COLLISION
        elif margins is not None:
            invalid |= any(margin is not None and not _number(margin) for margin in margins)
            if all(_number(margin, 0.0) for margin in margins):
                obstacle = Clearance.CLEAR
        # Peak powers and pessimistic durations provide upper bounds only. A
        # residence or revalidation horizon alone does not bound touchdown cost.
        energy_upper = time_upper = None
        if legs[-1].phase == "landing":
            energy_upper = _rounded(self._required_energy(legs, exact=True), math.inf)
            time_upper = _rounded(sum(Fraction(leg.duration_s) for leg in legs), math.inf)

        def bounds(supplied, upper):
            nonlocal invalid
            if supplied is None:
                return Bounds(0.0 if upper is not None else None, upper)
            if not isinstance(supplied, Bounds):
                invalid = True
                return Bounds(0.0 if upper is not None else None, upper)
            # The legacy estimate does not replace an explicit interval.
            return supplied

        budget = self.package.document["budget"]
        action = Action(decision.action)
        resources = Resources(bounds(certificate.demand_wh, energy_upper),
                              bounds(certificate.duration_s, time_upper),
                              battery=inputs.battery, hard_clock=inputs.hard_clock,
                              energy_reserve_wh=(0.0 if action is Action.LAND_NOW else max(
                                  budget["reserve_energy_wh"], self.profile.endurance.reserve_fraction
                                  * self.profile.endurance.battery_wh)),
                              time_reserve_s=0.0 if action in {Action.RETURN, Action.LAND_NOW} else budget["reserve_time_s"],
                              plan_remaining_s=inputs.plan_remaining_s)
        emergency = certificate.emergency
        if emergency is not None and not isinstance(emergency, Emergency):
            invalid, emergency = True, None
        environment = Environment(tuple(slices), complete, obstacle, landed, check_agl, agl)
        return Evidence(action, resources, environment, proof_bound=True,
                        installed_continue=(action is Action.CONTINUE and
                                            (installed_continue or frame.installed_plan_sha256 is None)),
                        emergency=emergency, quality=Quality.INVALID if invalid or bad_dem else Quality.VERIFIED)

    def _required_energy(self, legs, *, exact=False):
        power = self.profile.endurance
        required_wh = Fraction(0) if exact else 0.0

        def cost(watts, seconds):
            return Fraction(watts) * Fraction(seconds) / 3600 if exact else watts * seconds / 3600

        for group in _phase_groups(legs):
            phase = group[0].phase
            if phase == "transition":
                required_wh += max(Fraction(power.transition_energy_wh) if exact else power.transition_energy_wh, sum(
                    cost(max(x.peak_power_w, power.climb_power_w), x.duration_s) for x in group
                ))
            else:
                watt = (max(power.cruise_power_w, power.loiter_power_w) if phase == "fw"
                        else max(power.climb_power_w, power.hover_power_w, power.descent_power_w))
                required_wh += sum(cost(max(x.peak_power_w, watt), x.duration_s) for x in group)
        return Fraction(required_wh) if exact else required_wh

    def build(self, decision: Decision, frame: RuntimeFrame, sweep: ExecutionSweep | None,
              *, retask_anchors=None, installed_continue=False, native_fw_rtl=False,
              preview_terminal=False, preview_turn_error_m=0.0, preview_contact_radius_m=None,
              preview_mc_targets=None) -> MotionProof:
        closed = MotionProof(
            frame.frame_id, decision.digest, geofence_clear=False, obstacle_margin_m=None,
            terrain_margin_m=None, required_energy_wh=None, available_energy_wh=None,
            min_airspeed_mps=None, max_airspeed_mps=None, max_bank_deg=None, max_climb_mps=None,
            max_descent_mps=None, max_acceleration_mps2=None, max_angular_rate_dps=None,
            required_time_s=None, available_time_s=None,
        )
        collect = isinstance(frame, MissionFirstFrame) and frame.mission_first_inputs is not None
        if collect:
            closed = LiveMotionProof.with_evidence(closed, None)
        if (not isinstance(sweep, ExecutionSweep) or type(frame.frame_id) is not int or type(sweep.frame_id) is not int
                or sweep.frame_id != frame.frame_id or sweep.decision_digest != decision.digest
                or frame.position_ok is not True or frame.px4_failsafe is not False or frame.armed_in_air is not True
                or frame.mission_id != self.package.mission_id or decision.mission_id != frame.mission_id
                or decision.revision != frame.revision or decision.event_id != frame.event_id
                or not _point(frame.position_ne_amsl) or not isinstance(sweep.legs, tuple)
                or not 1 <= len(sweep.legs) <= (
                    128 if self._corridor is None else self._corridor.max_sweep_legs)):
            return closed
        legs = sweep.legs
        if preview_contact_radius_m is not None and (
                not self._mc_battery or decision.action != "land-now" or len(legs) != 1
                or not _number(preview_contact_radius_m, 0.0)):
            return closed
        if (not all(isinstance(x, SweptLeg) and isinstance(x.phase, str) and x.phase in _PHASES
                    and _point(x.start) and _point(x.end)
                    and _number(x.padding_ne_m, 0.0, 100_000) and _number(x.padding_alt_m, 0.0)
                    and _number(x.duration_s, 0.001) and _number(x.peak_power_w, 0.001) for x in legs)
                or not _same(frame.position_ne_amsl, legs[0].start)
                or any(a.end != b.start for a, b in zip(legs, legs[1:]))
                or any(v is not None and _nonnegative(v) is None
                       for v in (sweep.min_airspeed_mps, sweep.max_airspeed_mps))):
            return closed
        try:
            boxes = tuple(leg.box() for leg in legs)
            if installed_continue:
                phases = tuple(group[0].phase for group in _phase_groups(legs))
                legal = {"fw": {("fw", "transition", "mc", "landing"), ("transition", "mc", "landing")},
                         "back_transition": {("transition", "mc", "landing")},
                         "mc": {("mc", "landing"), ("landing",)}}
                if decision.action != "continue" or phases not in legal.get(frame.vtol_state, ()):
                    return closed
            elif preview_mc_targets is not None:
                home = (*self.home_ne, self.home_z)
                if (not self._mc_battery or decision.action != "continue" or frame.vtol_state != "mc"
                        or frame.active_motion_index not in (0, 1) or sweep.landing_pad is None
                        or tuple(leg.end for leg in legs[:-1]) != preview_mc_targets
                        or tuple(leg.phase for leg in legs) != ("mc",) * (2 - frame.active_motion_index) + ("landing",)
                        or legs[-1].start[:2] != self.home_ne or legs[-1].end != home):
                    return closed
            elif preview_terminal:
                home = (*self.home_ne, self.home_z)
                if (decision.action != "continue" or frame.vtol_state != "mc" or len(legs) != 1
                        or legs[0].phase != "landing" or legs[0].end != home or sweep.landing_pad is None):
                    return closed
            elif retask_anchors is None:
                if not self._route_matches(decision, frame, sweep, boxes, native_fw_rtl=native_fw_rtl):
                    return closed
            elif decision.action != "retask" or frame.retask_boundary is not True:
                return closed
            anchors = legs if self._corridor is None else tuple(
                leg for leg in legs if leg.command_end is True)
            if (installed_continue or retask_anchors is not None) and (
                sweep.failure_revalidation_enforced is not True
                or tuple((leg.phase, leg.end) for leg in anchors) != retask_anchors
                or legs[-1].phase != "landing" or legs[-1].end != (*self.home_ne, self.home_z)
                or legs[-1].start[:2] != self.home_ne
            ):
                return closed
            if (self._corridor is not None and retask_anchors is None
                    and decision.action == "continue" and not preview_terminal):
                turn_pad = self._corridor_turn_pad_m() + preview_turn_error_m
                fw_padding_alt = max((leg.padding_alt_m for leg in legs if leg.phase == "fw"), default=0.0)
                turns = tuple(SweptLeg("fw", leg.start_amsl, leg.start_amsl, turn_pad,
                                       fw_padding_alt, 0.0, 0.0)
                              for leg in self._corridor.legs[frame.active_motion_index - 1:]
                              if leg.vertex_turn_deg > 1e-6)
                # The circumscribed boxes bound the full turn disks for hazard
                # checks. They do not alter circular corridor membership or ETA.
                hazard_legs = turns + legs
                hazard_boxes = tuple(turn.box() for turn in turns) + boxes
            else:
                hazard_legs, hazard_boxes = legs, boxes
            fence = all(self._fence_clear(leg, box) for leg, box in zip(hazard_legs, hazard_boxes, strict=True))
        except (ValueError, OSError, RuntimeError):
            return closed
        all_airborne = (retask_anchors is not None or native_fw_rtl
                        or (self._corridor is not None and decision.action == "loiter" and frame.vtol_state == "fw"))
        margins = None
        legacy_failed = bad_obstacles = False
        checking_obstacles = False
        try:
            terrain, transition, obstacle, landed = None, None, None, False
            if _number(self.terrain_error_m, 0.0) and frame.terrain_conflict is not True:
                terrain, transition, landed = self._terrain_clearance(
                    hazard_legs, hazard_boxes, sweep.landing_pad,
                    all_airborne=all_airborne)
            if self.obstacle_clearance is not None:
                checking_obstacles = True
                margins = tuple(self.obstacle_clearance(box) for box in hazard_boxes)
                if all(_number(margin) for margin in margins):
                    obstacle = min(margins)
        except (ValueError, OSError, RuntimeError):
            if not collect:
                return closed
            legacy_failed, bad_obstacles = True, checking_obstacles
        if collect and legacy_failed and not bad_obstacles and self.obstacle_clearance is not None:
            # Legacy terrain may short-circuit before the independent obstacle scan.
            try:
                margins = tuple(self.obstacle_clearance(box) for box in hazard_boxes)
            except (ValueError, OSError, RuntimeError):
                bad_obstacles = True
        sidecar = None
        if collect:
            sidecar = self._mission_evidence(
                decision, frame, sweep, legs, hazard_legs, hazard_boxes,
                all_airborne=all_airborne, installed_continue=installed_continue,
                margins=margins, bad_obstacles=bad_obstacles, contact_radius_m=preview_contact_radius_m)

        proof = replace(
            closed, geofence_clear=fence, obstacle_margin_m=obstacle, terrain_margin_m=terrain,
            required_energy_wh=self._required_energy(legs),
            available_energy_wh=_nonnegative(frame.remaining_energy_wh),
            min_airspeed_mps=_nonnegative(sweep.min_airspeed_mps), max_airspeed_mps=_nonnegative(sweep.max_airspeed_mps),
            max_bank_deg=_nonnegative(sweep.max_bank_deg), max_climb_mps=_nonnegative(sweep.max_climb_mps),
            max_descent_mps=_nonnegative(sweep.max_descent_mps),
            max_acceleration_mps2=_nonnegative(sweep.max_acceleration_mps2),
            max_angular_rate_dps=_nonnegative(sweep.max_angular_rate_dps), required_time_s=sum(x.duration_s for x in legs),
            available_time_s=_nonnegative(frame.remaining_time_s),
            landing_site_clear=landed, min_transition_agl_m=transition,
        )
        if legacy_failed:
            return LiveMotionProof.with_evidence(closed, sidecar, motion=proof)
        return LiveMotionProof.with_evidence(proof, sidecar) if collect else proof
