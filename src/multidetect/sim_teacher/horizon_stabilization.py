"""C11 stabilization targets and frame measurements (NED/FRD, degrees, pitch up).

The bridge decodes a ZYX quaternion as three joint angles, while the physical
chain is ZXY. Send a *ZYX encoding of solved joint numbers*, not the desired
camera quaternion. This compatibility controller must not run with a corrected
bridge or a hardware gimbal that implements stabilization flags itself.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections import deque
from collections.abc import Mapping
from enum import Enum

from multidetect.camera_mount import _mat_mul, _mat_transpose, rpy_rotation
from multidetect.gimbal_controller import GimbalOwnershipLost
from .target_tracking import (
    WorldTarget, ingress_slew_joint, pointing_error_deg, solve_track_target, track_horizon_error_deg,
    unit, world_offset_ned, world_target_direction,
)

AXES = ("roll", "pitch", "yaw")
C11_LIMITS = {"roll": (-45.0, 45.0), "pitch": (-135.0, 45.0), "yaw": (-360.0, 360.0)}
LOG = logging.getLogger(__name__)
BRIDGE_STABILIZE_ENV = "MULTIDETECT_GIMBAL_BRIDGE_STABILIZE"
BRIDGE_STABILIZE_LABEL = "org.multidetect.gimbal-bridge-stabilize"
# SITL-only opt-in for the gimbal20 image: the PX4 gz bridge executes host-mode
# setpoints every 20 ms instead of 200 ms; host stabilization stays host-owned.
HOST_POSE_20MS_ENV = "MULTIDETECT_GIMBAL_HOST_POSE_20MS"
READBACK_DIAGNOSTICS_ENV = "MULTIDETECT_X1_GIMBAL_READBACK_DIAGNOSTICS"
READBACK_FAILURE_MESSAGE = "host_horizon_readback_failure"


class ReadbackFailure(str, Enum):
    PACKET_MISSING = "packet_missing"
    PACKET_INVALID = "packet_invalid"
    READBACK_STALE = "readback_stale"
    POSE_PAIRING_FAILED = "pose_pairing_failed"
    ERROR_OVER_LIMIT = "error_over_limit"
    COMMAND_UNSETTLED = "command_unsettled"
    BRIDGE_STATUS_MISSING = "bridge_status_missing"


def wrap_deg(value):
    return (value + 180.0) % 360.0 - 180.0


def rotation_deg(angles):
    return rpy_rotation(**{axis + "_rad": math.radians(angles[axis]) for axis in AXES})


_IDENTITY = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)
BRIDGE_PREVIEW_S = 0.20
BRIDGE_MAX_PREVIEW_RAD = math.radians(12.0)


def preview_body_rotation(body_rotation, omega_body_rad_s, preview_s, max_rad=BRIDGE_MAX_PREVIEW_RAD):
    """Right-integrate FRD body rates on SO(3), including near vertical pitch."""
    speed = math.hypot(*omega_body_rad_s)
    if not math.isfinite(speed) or speed <= 1e-6 or preview_s <= 0:
        return body_rotation
    angle = min(speed * preview_s, max_rad)
    x, y, z = (value / speed for value in omega_body_rad_s)
    c, s = math.cos(angle), math.sin(angle)
    one_minus_c = 1.0 - c
    return _mat_mul(body_rotation, (
        c+x*x*one_minus_c, x*y*one_minus_c-z*s, x*z*one_minus_c+y*s,
        y*x*one_minus_c+z*s, c+y*y*one_minus_c, y*z*one_minus_c-x*s,
        z*x*one_minus_c-y*s, z*y*one_minus_c+x*s, c+z*z*one_minus_c,
    ))


def c11_rotation_deg(angles):
    result = rotation_deg(dict.fromkeys(AXES, 0.0))
    for axis in ("yaw", "roll", "pitch"):
        result = _mat_mul(result, rotation_deg({a: angles[a] if a == axis else 0.0 for a in AXES}))
    return result


def earth_angles_deg(rotation):
    return dict(
        zip(
            AXES,
            map(
                math.degrees,
                (
                    math.atan2(rotation[7], rotation[8]),
                    math.atan2(-rotation[6], math.hypot(rotation[0], rotation[3])),
                    math.atan2(rotation[3], rotation[0]),
                ),
            ),
            strict=True,
        )
    )


def horizon_error_deg(desired_rotation, measured_rotation):
    desired, measured = map(earth_angles_deg, (desired_rotation, measured_rotation))
    return max(abs(wrap_deg(measured[a] - desired[a])) for a in ("roll", "pitch"))


def _continuous(value, previous):
    return value + 360.0 * round((previous - value) / 360.0)


def _zxy_branches(relative, previous):
    roll = math.asin(max(-1.0, min(1.0, relative[7])))
    singular = abs(math.cos(roll)) < 1e-7
    if singular:
        yaw = math.radians(previous["yaw"])
        residual = _mat_mul(
            _mat_transpose(c11_rotation_deg({
                "roll": math.degrees(roll), "pitch": 0.0, "yaw": previous["yaw"],
            })), relative,
        )
        pitch = math.atan2(residual[2], residual[0])
    else:
        yaw = math.atan2(-relative[1], relative[4])
        pitch = math.atan2(-relative[6], relative[8])
    principal = dict(zip(AXES, map(math.degrees, (roll, pitch, yaw)), strict=True))
    other = {"roll": 180.0 - principal["roll"],
             "pitch": principal["pitch"] + 180.0, "yaw": principal["yaw"] + 180.0}
    return (principal, other), singular


def solve_joint_target(relative, previous, limits):
    """Select ZXY branch *after* stops, avoiding a clipped Euler branch flip.

    At joint roll +/-90 the two exact solutions exchange. Although neither
    roll is mechanically reachable on C11, their clipped pitch/yaw need not be
    equivalent. Prefer bounded rotation error when reachable, and continuity
    when unreachable. Rate limiting never changes static feasibility.
    """
    branches, singular = _zxy_branches(relative, previous)
    candidates = []
    feasible = False
    for branch in branches:
        continuous = {a: _continuous(branch[a], previous[a]) for a in AXES}
        bounded = {a: min(limits[a][1], max(limits[a][0], continuous[a])) for a in AXES}
        # Test existence independently of the previous winding/cable stop.
        feasible |= all(any(limits[a][0] - 1e-7 <= branch[a] + 360*k <= limits[a][1] + 1e-7
                            for k in range(-2, 3)) for a in AXES)
        rotation = c11_rotation_deg(bounded)
        distance = sum((x-y)**2 for x, y in zip(rotation, relative, strict=True))
        travel = sum((bounded[a] - previous[a])**2 for a in AXES)
        candidates.append((distance, travel, continuous, bounded))
    if not feasible:
        # Both exact branches are beyond a stop: preserve the outer-axis
        # branch through the unreachable roll +/-90 region. A greedy nearest
        # rotation would swap pitch/yaw by 180 for a tiny residual improvement.
        chosen = min(candidates, key=lambda c: c[1])
        return chosen[2], chosen[3], feasible, singular
    best_distance = min(c[0] for c in candidates)
    # A tiny matrix tolerance prevents numerical noise at the singular crossing
    # from forcing a 180-degree pitch/yaw excursion.
    chosen = min((c for c in candidates if c[0] <= best_distance + 1e-10), key=lambda c: c[1])
    return chosen[2], chosen[3], feasible, singular


def _horizon_joint_target(body_rotation, desired, previous, limits):
    """Solve the exact horizon over all headings for the C11 principal branch.

    For earth yaw offset h, each entry of B^T Rz(h) D is A cos(h) + B sin(h)
    + C. The roll stops and pitch/yaw angle rays therefore partition the circle
    into intervals of constant feasibility. C11's roll stops exclude the second
    ZXY branch and the singularity. Test the endpoints too (tangent solutions).
    """
    if not -90 < limits["roll"][0] <= limits["roll"][1] < 90:
        return None, None, None

    def entry(row, col):
        bx, by, bz = body_rotation[row::3]
        dx, dy, dz = desired[col::3]
        return (bx * dx + by * dy, by * dx - bx * dy, bz * dz)

    roll_sin = entry(2, 1)
    pitch_sin = tuple(-v for v in entry(2, 0))
    pitch_cos = entry(2, 2)
    yaw_sin = tuple(-v for v in entry(0, 1))
    yaw_cos = entry(1, 1)
    entries = (roll_sin, pitch_sin, pitch_cos, yaw_sin, yaw_cos)

    def yaw_offsets(coefficients, value):
        a, b, c = coefficients
        amplitude = math.hypot(a, b)
        if amplitude < 1e-14 or abs(value - c) > amplitude + 1e-13:
            return ()
        phase = math.atan2(b, a)
        delta = math.acos(max(-1.0, min(1.0, (value - c) / amplitude)))
        return ((phase + delta) % math.tau, (phase - delta) % math.tau)

    cuts = {0.0, math.tau}
    for bound in limits["roll"]:
        cuts.update(yaw_offsets(roll_sin, math.sin(math.radians(bound))))
    for axis, sine, cosine in (("pitch", pitch_sin, pitch_cos), ("yaw", yaw_sin, yaw_cos)):
        # Include the wrap of the nearest winding as a minimization boundary.
        for bound in (*limits[axis], previous[axis] + 180):
            angle = math.radians(bound)
            coefficients = tuple(x * math.cos(angle) - y * math.sin(angle)
                                 for x, y in zip(sine, cosine, strict=True))
            cuts.update(yaw_offsets(coefficients, 0.0))
    cuts = sorted(cuts)

    def candidate(heading):
        cos_h, sin_h = math.cos(heading), math.sin(heading)
        sr, sp, cp, sy, cy = (a * cos_h + b * sin_h + c for a, b, c in entries)
        roll = math.degrees(math.asin(max(-1.0, min(1.0, sr))))
        pitch, yaw = map(math.degrees, (math.atan2(sp, cp), math.atan2(sy, cy)))
        joints = {}
        for axis, principal in zip(AXES, (roll, pitch, yaw), strict=True):
            low, high = limits[axis]
            first = math.ceil((low - principal - 1e-8) / 360)
            last = math.floor((high - principal + 1e-8) / 360)
            if first > last:
                return math.inf, None
            winding = min(last, max(first, round((previous[axis] - principal) / 360)))
            joints[axis] = min(high, max(low, principal + 360 * winding))
        return sum((joints[a] - previous[a]) ** 2 for a in AXES), joints

    best = min(map(candidate, cuts), key=lambda item: item[0])
    for low, high in zip(cuts, cuts[1:]):
        middle = candidate((low + high) / 2)
        if middle[1] is None:
            continue
        # Refine the nearest solution in each feasible interval. Include the
        # endpoints above so an active joint stop remains a possible optimum.
        best = min(best, middle, key=lambda item: item[0])
        ratio = (math.sqrt(5) - 1) / 2
        left, right = high - ratio * (high - low), low + ratio * (high - low)
        left_fit, right_fit = candidate(left), candidate(right)
        for _ in range(18):
            if left_fit[0] <= right_fit[0]:
                high, right, right_fit = right, left, left_fit
                left = high - ratio * (high - low)
                left_fit = candidate(left)
            else:
                low, left, left_fit = left, right, right_fit
                right = low + ratio * (high - low)
                right_fit = candidate(right)
        best = min(best, left_fit, right_fit, key=lambda item: item[0])

    joints = best[1]
    if joints is not None:
        measured = _mat_mul(body_rotation, c11_rotation_deg(joints))
        if horizon_error_deg(desired, measured) < 1e-6:
            return joints, True, "joint_limits_and_fk_witness"
        return None, None, None
    # The feasibility is constant between consecutive stop intersections and
    # every intersection was also tested. No heading admits an exact solution.
    return None, False, "no_joint_solution_on_heading_intervals"


def _solve_pose(body_rotation, desired, previous, limits):
    relative = _mat_mul(_mat_transpose(body_rotation), desired)
    target, _, exact, singular = solve_joint_target(relative, previous, limits)
    # Same physical stops when the bridge does not narrow the range.
    mechanical = exact if limits == C11_LIMITS else solve_joint_target(
        relative, previous, C11_LIMITS
    )[2]
    if exact:
        witness, possible, proof = None, True, "full_target_joint_solution"
    else:
        witness, possible, proof = _horizon_joint_target(body_rotation, desired, previous, limits)
    return (witness if witness is not None else target), {
        "target_pose_feasible": exact and mechanical,
        "mechanical_feasible": mechanical,
        "command_feasible": exact,
        "horizon_feasible": possible,
        "horizon_witness_joint_deg": witness,
        "horizon_feasibility_evidence": proof,
        "zxy_singular": singular,
    }


def _closest_level_pitch(body_rotation, desired, previous, limits):
    """Keep earth roll level at the pitch stop if exact tilt is impossible.

    For level earth roll and camera pitch alpha, the body down vector equals
    Rz(yaw) [sin(beta), -sin(roll)*cos(beta), cos(roll)*cos(beta)],
    where beta = joint_pitch - alpha. At the pitch stop, aim for the
    attainable alpha instead of falling back to exact-yaw Euler clipping.
    """
    angles = earth_angles_deg(desired)
    if abs(angles["roll"]) > 1e-7:
        return None
    x, y, z = body_rotation[6:9]
    zero_roll = min(limits["roll"][1], max(limits["roll"][0], 0.0))
    candidates = []
    for roll in (previous["roll"], zero_roll):
        r = math.radians(roll)
        if math.cos(r) < abs(z) - 1e-12 or math.cos(r) <= 0:
            continue
        beta = math.acos(max(-1.0, min(1.0, z / math.cos(r))))
        for b in (beta, -beta):
            requested_pitch = _continuous(angles["pitch"] + math.degrees(b), previous["pitch"])
            pitch = min(limits["pitch"][1], max(limits["pitch"][0], requested_pitch))
            if math.hypot(x, y) < 1e-12:
                yaw = previous["yaw"]
            else:
                yaw = _continuous(
                    math.degrees(math.atan2(y, x) - math.atan2(-math.sin(r) * math.cos(b), math.sin(b))),
                    previous["yaw"],
                )
            yaw = min(limits["yaw"][1], max(limits["yaw"][0], yaw))
            joint = {"roll": roll, "pitch": pitch, "yaw": yaw}
            measured = _mat_mul(body_rotation, c11_rotation_deg(joint))
            error = horizon_error_deg(desired, measured)
            travel = sum((joint[a] - previous[a]) ** 2 for a in AXES)
            candidates.append((error, travel, joint))
    if not candidates:
        return None
    best_error = min(c[0] for c in candidates)
    return min((c for c in candidates if c[0] <= best_error + 1e-6), key=lambda c: c[1])[2]


def _saturation(joints, effective):
    def saturated(limits):
        return [a for a in AXES if joints is not None and
                min(abs(joints[a] - v) for v in limits[a]) <= 0.05]

    physical = saturated(C11_LIMITS)
    return {
        "feasibility_definition": "target_pose_includes_yaw; horizon_allows_yaw_relaxation",
        "saturated_axes": physical,
        "saturated": bool(physical),
        "command_saturated_axes": saturated(effective),
        "limits_deg": {a: list(effective[a]) for a in AXES},
    }


def frame_feasibility(body, desired, joints=None, *, limits=None):
    """Static reachability; frame feedback and rate limits are separate."""
    previous = joints if joints is not None else dict.fromkeys(AXES, 0.0)
    effective = C11_LIMITS if limits is None else limits
    _, geometry = _solve_pose(rotation_deg(body), desired, previous, effective)
    return {**geometry, **_saturation(joints, effective)}


def _yaw_error_deg(desired, measured):
    return abs(wrap_deg(earth_angles_deg(measured)["yaw"] - earth_angles_deg(desired)["yaw"]))


def joint_command_quaternion(joints):
    """ZYX carrier; bridge Eulerf(q) must recover the joint numbers.

    Eulerf cannot carry pitch outside [-90, 90]. Reject rather than silently
    execute an equivalent orientation with different physical joint angles.
    """
    if not all(math.isfinite(joints[a]) for a in AXES):
        raise ValueError("nonfinite joint command")
    if not -90.0 < joints["pitch"] < 90.0:
        raise ValueError("bridge ZYX carrier pitch is singular or unrepresentable")
    if not -180.0 < joints["yaw"] < 180.0:
        raise ValueError("bridge ZYX carrier cannot retain yaw winding")
    return _attitude_quaternion(joints)


def _attitude_quaternion(angles):
    r, p, y = (math.radians(angles[a]) / 2 for a in AXES)
    cr, cp, cy, sr, sp, sy = (
        math.cos(r),
        math.cos(p),
        math.cos(y),
        math.sin(r),
        math.sin(p),
        math.sin(y),
    )
    return [
        cr * cp * cy + sr * sp * sy,
        sr * cp * cy - cr * sp * sy,
        cr * sp * cy + sr * cp * sy,
        cr * cp * sy - sr * sp * cy,
    ]


class HorizonStabilizer:
    source = "host"
    # Feed-forward preview (s) for the host horizon solve; 0 keeps the solve on the measured attitude.
    host_preview_s = 0.0

    def __init__(
        self,
        target_deg=None,
        *,
        mode="lock",
        yaw_mode="follow",
        track_targets=(),
        limits_deg=None,
        max_rate_deg_s=180.0,
        max_age_s=0.2,
        initial_joint_deg=None,
    ):
        if mode not in {"lock", "follow", "track"} or yaw_mode not in {"lock", "follow"}:
            raise ValueError("mode must be lock, follow or track; yaw_mode must be lock or follow")
        self.target_deg = dict(target_deg or {"roll": 0.0, "pitch": -45.0, "yaw": 0.0})
        self.mode, self.yaw_mode = mode, yaw_mode
        self.track_targets = tuple(track_targets)
        if any(not isinstance(target, WorldTarget) for target in self.track_targets):
            raise ValueError("track_targets must contain WorldTarget points")
        self.limits_deg = dict(C11_LIMITS if limits_deg is None else limits_deg)
        self.rates = (
            {a: float(max_rate_deg_s[a]) for a in AXES}
            if isinstance(max_rate_deg_s, Mapping)
            else dict.fromkeys(AXES, float(max_rate_deg_s))
        )
        if (
            not all(math.isfinite(self.target_deg[a]) for a in AXES)
            or not math.isfinite(max_age_s)
            or max_age_s <= 0
            or any(not math.isfinite(v) or v <= 0 for v in self.rates.values())
            or any(
                len(self.limits_deg[a]) != 2
                or not all(map(math.isfinite, self.limits_deg[a]))
                or self.limits_deg[a][0] >= self.limits_deg[a][1]
                for a in AXES
            )
        ):
            raise ValueError("invalid target, limits, rate or freshness budget")
        self.max_age_s = max_age_s
        self.last_joint = {
            a: min(self.limits_deg[a][1], max(self.limits_deg[a][0], 0.0)) for a in AXES
        }
        if initial_joint_deg is not None:
            self.seed_initial_joint(initial_joint_deg)
        self.last_time = None
        self.last_result = None
        self._warned = ()
        self._heading = None
        self._command_history = deque(maxlen=512)
        self._command_history_lock = threading.Lock()

    def seed_initial_joint(self, joint_deg):
        """Seed joint continuity state from a verified physical readback before starting."""
        if not isinstance(joint_deg, Mapping):
            return
        values = {}
        for axis in AXES:
            raw = joint_deg.get(axis)
            if raw is None:
                return
            try:
                angle = float(raw)
            except (TypeError, ValueError):
                return
            if not math.isfinite(angle):
                return
            low, high = self.limits_deg[axis]
            values[axis] = min(high, max(low, angle))
        self.last_joint = values

    def desired_rotation(self, body_deg, *, heading=None, mode=None):
        if (mode or self.mode) == "follow":
            return _mat_mul(rotation_deg(body_deg), c11_rotation_deg(self.target_deg))
        desired = dict(self.target_deg)
        if self.yaw_mode == "follow":
            # ATTITUDE yaw provides heading even at tailsitter pitch +/-90.
            desired["yaw"] += body_deg["yaw"] if heading is None else heading
        return rotation_deg(desired)

    def set_mode(self, mode):
        """Switch without resetting joint winding, slew state or queued history."""
        if mode not in {"lock", "follow", "track"}:
            raise ValueError("unknown gimbal mode")
        self.mode = mode

    def select_track_target(self, target):
        """Select one route target without changing mode, history or winding."""
        self.track_targets = (target,)

    def update(self, body_deg, *, now_s, attitude_time_s, position=None,
               track_direction_ned=None, target_ref=None, body_rotation_for_solve=None, body_rates_rad_s=None):
        reasons = []
        valid = (
            body_deg is not None
            and all(a in body_deg and math.isfinite(body_deg[a]) for a in AXES)
            and math.isfinite(now_s)
            and attitude_time_s is not None
            and math.isfinite(attitude_time_s)
            and 0 <= now_s - attitude_time_s <= self.max_age_s
        )
        dt = (
            0.0 if self.last_time is None else min(self.max_age_s, max(0.0, now_s - self.last_time))
        )
        if self.last_time is not None and now_s < self.last_time:
            valid = False
            reasons.append("clock_regression")
        if valid:
            heading = body_deg["yaw"]
            if abs(math.cos(math.radians(body_deg["pitch"]))) < 1e-3 and self._heading is not None:
                heading = self._heading
            self._heading = heading
        direction = None
        if self.mode == "track" and valid:
            try:
                if track_direction_ned is not None:
                    direction = unit(track_direction_ned)
                    target_ref = target_ref or {"kind": "direction_ned", "vector": list(direction)}
                elif position is not None and self.track_targets:
                    active = min(self.track_targets, key=lambda t: math.hypot(*world_offset_ned(position, t)))
                    direction = world_target_direction(position, active)
                    target_ref = active.reference()
            except (ValueError, TypeError):
                direction = None
            if direction is None:
                valid = False
                reasons.append("track_target_or_position_missing_hold_last")
        desired = self.desired_rotation(body_deg, heading=self._heading) if valid else None
        target = dict(self.last_joint)
        geometry = {"target_pose_feasible": None, "horizon_feasible": None}
        if self.mode == "track":
            geometry = {"target_reachable": None, "horizon_feasible_given_target": None,
                        "target_ref": target_ref, "target_direction_ned": direction}
        yaw_degraded = False
        bounded_horizon_target = False
        body_rotation = rotation_deg(body_deg) if valid else None
        solve_rotation = body_rotation_for_solve if body_rotation_for_solve is not None else body_rotation
        if (valid and body_rotation_for_solve is None and self.host_preview_s > 0 and body_rates_rad_s is not None
                and len(body_rates_rad_s) == 3 and all(math.isfinite(v) for v in body_rates_rad_s)):
            solve_rotation = preview_body_rotation(body_rotation, tuple(body_rates_rad_s), self.host_preview_s)
            if self.mode == "lock" and self.yaw_mode == "follow":
                # The follow heading must be the previewed one too, or the yaw joint holds the stale heading.
                ahead = earth_angles_deg(solve_rotation)
                if abs(math.cos(math.radians(ahead["pitch"]))) >= 1e-3:
                    desired = self.desired_rotation(body_deg, heading=ahead["yaw"])
        if not valid:
            reasons.append("attitude_stale_or_invalid_hold_last")
        elif self.mode == "track":
            target, desired, track_geometry = solve_track_target(
                body_rotation, direction, self.last_joint, self.limits_deg
            )
            geometry.update(track_geometry)
            bounded_horizon_target = True
            if not geometry["target_reachable"]:
                reasons.append("target_unreachable_nearest_pointing")
        elif self.mode == "follow":
            target = dict(self.target_deg)
            _, geometry = _solve_pose(body_rotation, desired, self.last_joint, self.limits_deg)
        else:
            target, geometry = _solve_pose(solve_rotation, desired, self.last_joint, self.limits_deg)
            yaw_degraded = geometry["horizon_witness_joint_deg"] is not None
            if yaw_degraded:
                reasons.append("horizon_first_yaw")
                bounded_horizon_target = True
            elif geometry["horizon_feasible"] is not True:
                reasons.append("horizon_unreachable" if geometry["horizon_feasible"] is False
                               else "horizon_feasibility_unknown")
                projected = _closest_level_pitch(
                    solve_rotation, desired, self.last_joint, self.limits_deg
                )
                if projected is not None:
                    target = projected
                    bounded_horizon_target = True
            if geometry["zxy_singular"]:
                reasons.append("zxy_singular")
        rate_limited = False
        for axis in AXES:
            low, high = self.limits_deg[axis]
            # The horizon solver already chose the closest legal winding.
            # For full yaw lock, preserve the nearest winding at a cable stop.
            continuous = target[axis] if bounded_horizon_target else _continuous(
                target[axis], self.last_joint[axis]
            )
            bounded = min(high, max(low, continuous))
            if abs(bounded - continuous) > 1e-8:
                reasons.append(axis + "_limit")
            previous = self.last_joint[axis]
            step = self.rates[axis] * dt
            value = min(previous + step, max(previous - step, bounded))
            if abs(value - bounded) > 1e-8:
                reasons.append(axis + "_rate_limit")
                rate_limited = True
            assert low - 1e-8 <= value <= high + 1e-8
            assert abs(value - previous) <= step + 1e-8, f"C11 {axis} joint discontinuity"
            self.last_joint[axis] = value
        self.last_time = now_s
        measured = _mat_mul(body_rotation, c11_rotation_deg(self.last_joint)) if valid else None
        # With feed-forward the joints aim at the previewed attitude on purpose: classify the solve against that
        # rotation, while horizon_error_deg in the frame annotation keeps using the actual measured body.
        solved = (_mat_mul(solve_rotation, c11_rotation_deg(self.last_joint))
                  if valid and solve_rotation is not body_rotation else measured)
        track_error = track_horizon_error_deg(measured) if measured is not None and self.mode == "track" else None
        result = {
            "mode": self.mode,
            "yaw_mode": self.yaw_mode,
            "joint_deg": dict(self.last_joint),
            "desired_earth_deg": earth_angles_deg(desired) if desired else None,
            "degraded": bool(reasons),
            "horizon_degraded": (not valid or (track_error is not None and track_error > 1e-6)
                                 if self.mode == "track" else not valid or horizon_error_deg(desired, solved) > 1e-6),
            "yaw_degraded": yaw_degraded,
            "yaw_error_deg": _yaw_error_deg(desired, solved) if valid else None,
            "rate_limited": rate_limited,
            "reasons": reasons,
            "time_s": now_s,
            "attitude_age_s": now_s - attitude_time_s if valid else None,
            **geometry,
            **_saturation(self.last_joint if valid else None, self.limits_deg),
        }
        if self.mode == "track":
            result.update(pointing_error_deg=pointing_error_deg(direction, measured) if valid else None,
                          horizon_error_deg=track_error)
        warnings = tuple(r for r in reasons if "rate_limit" not in r and r != "horizon_first_yaw")
        if warnings and warnings != self._warned:
            LOG.warning("C11 horizon stabilization: %s", ", ".join(warnings))
        self._warned = warnings
        self.last_result = result
        return result

    def record_command(self, result, source_time_s):
        """Associate a queued host command with the PX4 clock at sampling."""
        if source_time_s is not None and math.isfinite(source_time_s):
            with self._command_history_lock:
                if self._command_history:
                    # PX4 streams can deliver older messages out of order.
                    # This history belongs to a single episode and boot clock.
                    source_time_s = max(source_time_s, self._command_history[-1][0])
                self._command_history.append((source_time_s, result))

    def _command_at(self, frame_stamp_ns):
        if frame_stamp_ns is None:
            return None, None
        frame_time_s = frame_stamp_ns / 1e9
        with self._command_history_lock:
            for stamp, result in reversed(self._command_history):
                age = frame_time_s - stamp
                if 0 <= age <= self.max_age_s:
                    return result, age * 1000
                if age > self.max_age_s:
                    break
        return None, None

    def frame_horizon_degraded(self, frame_stamp_ns, command):
        return None if command is None else command.get("horizon_degraded")

    def annotate(self, observation):
        """Frame-aligned measured FK only; never substitute a command for feedback."""
        state = observation.get("gimbal_state")
        if not isinstance(state, dict):
            return
        body = {a: observation["attitude"][a + "_deg"] for a in AXES}
        frame_command, command_age_ms = self._command_at(observation.get("frame_sensor_stamp_ns"))
        mode = frame_command["mode"] if frame_command is not None else self.mode
        if mode == "track":
            self._annotate_track(observation, body, state, frame_command, command_age_ms)
            return
        heading = None
        if (mode == "lock" and self.yaw_mode == "follow"
                and abs(math.cos(math.radians(body["pitch"]))) < 1e-3
                and frame_command is not None and frame_command["desired_earth_deg"] is not None):
            heading = frame_command["desired_earth_deg"]["yaw"] - self.target_deg["yaw"]
        desired = self.desired_rotation(body, heading=heading, mode=mode)
        camera = observation.get("camera_pose")
        fresh = (
            camera is not None
            and state.get("fresh") is True
            and state.get("source") == "gazebo_joint_state"
            and isinstance(camera.get("age_ms"), (float, int))
            and 0 <= camera["age_ms"] <= self.max_age_s * 1000
        )
        measured = camera.get("optical_to_world") if fresh else None
        feasibility = frame_feasibility(
            body, desired,
            {a: math.degrees(state["joint_position_rad"][a]) for a in AXES}
            if state.get("joint_position_rad") else None,
            limits=self.limits_deg,
        )
        frame_reasons = (["measurement_stale_or_missing"] if not fresh else [])
        if not feasibility["target_pose_feasible"]:
            frame_reasons.append("target_pose_unreachable")
        frame_reasons.extend(a + "_saturated" for a in feasibility["saturated_axes"])
        yaw_degraded = (mode == "lock" and feasibility["target_pose_feasible"] is False
                        and feasibility["horizon_feasible"] is True)
        state["stabilization"] = {
            "source": self.source,
            "mode": mode,
            "yaw_mode": self.yaw_mode,
            "desired_earth_deg": earth_angles_deg(desired),
            "measured_earth_deg": earth_angles_deg(measured) if measured else None,
            "horizon_error_deg": horizon_error_deg(desired, measured) if measured else None,
            "control": self.last_result,
            "control_alignment": "latest_host_snapshot_not_frame_aligned",
            "frame_control_age_ms": command_age_ms,
            "frame_control_alignment": "latest_queued_host_command_on_px4_clock_at_or_before_frame",
            "horizon_degraded": (
                True if not fresh or feasibility["horizon_feasible"] is not True
                else self.frame_horizon_degraded(observation.get("frame_sensor_stamp_ns"), frame_command)
            ),
            "yaw_degraded": yaw_degraded,
            "yaw_error_deg": _yaw_error_deg(desired, measured) if measured is not None else None,
            "measurement_source": state.get("source"),
            "measurement_fresh": fresh,
            **feasibility,
            "frame_geometric_degraded": bool(frame_reasons),
            "frame_geometric_reasons": frame_reasons,
        }

    def _annotate_track(self, observation, body, state, command, command_age_ms):
        """Use the selected target at the frame time and measured optical centre."""
        camera = observation.get("camera_pose")
        fresh = (camera is not None and state.get("fresh") is True
                 and state.get("source") == "gazebo_joint_state"
                 and isinstance(camera.get("age_ms"), (float, int))
                 and 0 <= camera["age_ms"] <= self.max_age_s * 1000)
        measured = camera.get("optical_to_world") if fresh else None
        ref = command.get("target_ref") if command is not None else None
        direction = None
        geometry = {"target_reachable": None, "horizon_feasible_given_target": None}
        desired = None
        reasons = []
        try:
            if ref is not None and ref.get("kind") == "world_point":
                pose = observation["pose"]
                # alt_m in old observations is relative altitude: never use it.
                position_skew = pose.get("global_position_skew_ms", 0.)
                if position_skew is None or not 0 <= abs(position_skew) <= self.max_age_s * 1000:
                    raise ValueError("frame global position missing or stale")
                origin = WorldTarget(pose["lat_deg"], pose["lon_deg"], pose["alt_amsl_m"])
                target = WorldTarget(ref["lat_deg"], ref["lon_deg"], ref["alt_m"])
                offset = tuple(c-p for c, p in zip(camera["center_ned"], pose["local_ned_m"], strict=True)) if fresh else (0., 0., 0.)
                direction = world_target_direction(origin, target, camera_offset_ned=offset)
            elif ref is not None and ref.get("kind") == "direction_ned":
                direction = unit(ref["vector"])
            if direction is not None:
                joints = {a: math.degrees(state["joint_position_rad"][a]) for a in AXES}
                _, desired, geometry = solve_track_target(rotation_deg(body), direction, joints, self.limits_deg)
        except (KeyError, TypeError, ValueError):
            direction = None
        if not fresh:
            reasons.append("measurement_stale_or_missing")
        if command is None or direction is None:
            reasons.append("frame_track_reference_missing")
        if geometry["target_reachable"] is False:
            reasons.append("target_unreachable")
        state["stabilization"] = {
            "source": self.source,
            "mode": "track", "yaw_mode": self.yaw_mode, "target_ref": ref,
            "pointing_error_deg": pointing_error_deg(direction, measured) if direction is not None and measured is not None else None,
            "horizon_error_deg": track_horizon_error_deg(measured) if measured is not None else None,
            "desired_earth_deg": earth_angles_deg(desired) if desired else None,
            "measured_earth_deg": earth_angles_deg(measured) if measured is not None else None,
            "measurement_source": state.get("source"), "measurement_fresh": fresh,
            "control": self.last_result, "control_alignment": "latest_host_snapshot_not_frame_aligned",
            "frame_control_age_ms": command_age_ms,
            "frame_control_alignment": "latest_queued_host_command_on_px4_clock_at_or_before_frame",
            **geometry, **_saturation({a: math.degrees(state["joint_position_rad"][a]) for a in AXES}
                                     if state.get("joint_position_rad") else None, self.limits_deg),
            "frame_geometric_degraded": bool(reasons), "frame_geometric_reasons": reasons,
        }


class BridgeHorizonTarget(HorizonStabilizer):
    """Send poses on the C11 bridge contract; track sends a bounded pointing pose."""

    source = "bridge"

    def __init__(self, *args, status_sender=None, track_preview_s=0.0,
                 track_preview_max_rad=BRIDGE_MAX_PREVIEW_RAD, **kwargs):
        super().__init__(*args, **kwargs)
        self.status_sender = status_sender
        if not (math.isfinite(track_preview_max_rad) and 0.0 < track_preview_max_rad <= math.radians(90.0)):
            raise ValueError("track_preview_max_rad must be within (0, 90 deg]")
        self.track_preview_max_rad = float(track_preview_max_rad)
        if not (math.isfinite(track_preview_s) and 0.0 <= track_preview_s <= 1.0):
            raise ValueError("track_preview_s must be within [0, 1] seconds")
        self.track_preview_s = float(track_preview_s)
        self._bridge_history = deque(maxlen=512)

    @property
    def track_targets(self):
        return self._track_selection[0]

    @track_targets.setter
    def track_targets(self, targets):
        self._track_selection = (targets, None, False)

    def select_track_target(self, target, *, pass_midpoint=None, fw_ingress_slew=False):
        """Grant a slew-aware pose choice only for this explicitly selected FW ingress point."""
        if pass_midpoint is not None and pass_midpoint.old_target != target:
            raise ValueError("pass midpoint must belong to the selected old target")
        # Publish the scoring target and its control together to the bridge thread.
        self._track_selection = ((target,), pass_midpoint, fw_ingress_slew is True and pass_midpoint is None)

    def set_mode(self, mode):
        super().set_mode(mode)
        if mode != "track" and self._track_selection[2]:
            targets, midpoint, _ = self._track_selection
            self._track_selection = (targets, midpoint, False)

    def record_bridge_status(self, row):
        if (row.get("message_type") != "NAMED_VALUE_FLOAT" or row.get("name") != "c11_hdeg"
                or (row.get("_source_system"), row.get("_source_component")) != self.status_sender):
            return
        stamp = row.get("time_boot_ms")
        value = row.get("value")
        if not isinstance(stamp, int) or stamp < 0 or value not in (0., 1.):
            return
        with self._command_history_lock:
            if not self._bridge_history or stamp > self._bridge_history[-1][0]:
                self._bridge_history.append((stamp, bool(value)))

    def frame_horizon_degraded(self, frame_stamp_ns, command):
        status = self.bridge_status_at(frame_stamp_ns)
        return status[1] if status is not None else None

    def bridge_status_at(self, frame_stamp_ns):
        if frame_stamp_ns is None:
            return None
        frame_ms = frame_stamp_ns / 1e6
        with self._command_history_lock:
            for stamp, degraded in reversed(self._bridge_history):
                if 0 <= frame_ms - stamp <= self.max_age_s * 1000:
                    return stamp, degraded
                if frame_ms - stamp > self.max_age_s * 1000:
                    break
        return None

    @property
    def transport_flags(self):
        return self._transport_flags(self.mode)

    def _track_pose(self, body, direction, rates, now_s, *, fw_ingress_slew=False):
        # Solve in the anticipated body frame, but encode joints in the *current*
        # body frame: the earth-yaw bridge applies B^T, without its own preview.
        # Leading a pose *after* solving can push it back through a joint stop.
        solve_body = body
        if (self.track_preview_s > 0 and rates is not None and len(rates) == 3
                and all(math.isfinite(v) for v in rates)):
            solve_body = preview_body_rotation(body, rates, self.track_preview_s,
                                               self.track_preview_max_rad)

        dt = 0.0 if self.last_time is None else min(self.max_age_s, now_s - self.last_time)
        # GZGimbal caps each joint at pi rad/s. A slower host limit still wins.
        steps = ({a: min(180.0, self.rates[a]) * dt for a in AXES}
                 if fw_ingress_slew and dt > 0 else None)

        def solve(attitude):
            joint, level, geometry = solve_track_target(attitude, direction, self.last_joint, self.limits_deg)
            if steps is not None and geometry["target_reachable"]:
                joint = ingress_slew_joint(attitude, direction, self.last_joint, self.limits_deg, joint, steps)
            command = _mat_mul(body, c11_rotation_deg(joint))
            angles = earth_angles_deg(command)
            if math.hypot(command[0], command[3]) < 1e-10:
                # At an earth pitch pole only the combined yaw/roll is observable.
                angles.update(roll=0., yaw=math.degrees(math.atan2(-command[1], command[4])))
            return joint, level, angles

        joint, level, angles = solve(solve_body)
        if solve_body is not body and abs(angles["pitch"]) >= 85.0:
            joint, level, angles = solve(body)  # existing near-vertical preview guard

        # The bridge slews to the endpoint. Slewing the transmitted pose too would
        # lose exact feasible pointing. Only advance the host's winding reference.
        for axis in AXES:
            previous = self.last_joint[axis]
            step = self.rates[axis] * dt
            self.last_joint[axis] = min(previous + step, max(previous - step, joint[axis]))
        self.last_time = now_s
        return level, angles

    def _transport_flags(self, mode):
        # PX4's pinned manager uses legacy YAW_LOCK internally, then adds
        # explicit device frame bits. Both references agree on the wire.
        if mode == "follow":
            return 32
        return 4 | 8 | (16 | 64 if mode == "track" or self.yaw_mode == "lock" else 32)

    def update(self, body_deg, *, now_s, attitude_time_s, position=None,
               track_direction_ned=None, target_ref=None, body_rates_rad_s=None, mode_override=None):
        if (body_deg is None or not all(math.isfinite(body_deg.get(a, math.nan)) for a in AXES)
                or attitude_time_s is None or not 0 <= now_s - attitude_time_s <= self.max_age_s):
            return None
        if abs(math.cos(math.radians(body_deg["pitch"]))) >= 1e-3:
            self._heading = body_deg["yaw"]
        heading = self._heading if self._heading is not None else 0.0
        # One mode snapshot keeps target, flags and queued frame evidence consistent
        # when the collector switches modes on the action thread.
        mode = self.mode if mode_override is None else mode_override
        track_targets, midpoint, ingress = self._track_selection
        if mode == "track":
            if self.last_time is not None and now_s < self.last_time:
                return None
            try:
                if track_direction_ned is not None:
                    direction = unit(track_direction_ned)
                    target_ref = target_ref or {"kind": "direction_ned", "vector": list(direction)}
                elif position is not None and track_targets:
                    active = min(track_targets, key=lambda t: math.hypot(*world_offset_ned(position, t)))
                    direction = midpoint.direction_at(position) if midpoint is not None else None
                    if direction is None:
                        direction = world_target_direction(position, active)
                    target_ref = active.reference()
                else:
                    return None
                desired, angles = self._track_pose(rotation_deg(body_deg), direction, body_rates_rad_s, now_s,
                                                   fw_ingress_slew=ingress and track_direction_ned is None)
            except (ValueError, TypeError):
                return None
        else:
            desired = self.desired_rotation(body_deg, heading=heading, mode=mode)
            # Follow encodes the C11 relative pose itself, not a ZYX joint carrier.
            angles = earth_angles_deg(c11_rotation_deg(self.target_deg)) if mode == "follow" else self.target_deg
        result = {
            "source": self.source, "mode": mode, "yaw_mode": self.yaw_mode,
            "quaternion": _attitude_quaternion(angles),
            "transport_flags": self._transport_flags(mode),
            "desired_earth_deg": earth_angles_deg(desired), "target_ref": target_ref, "time_s": now_s,
        }
        self.last_result = result
        return result


def preflight_preaim_angles_deg(
    target_deg,
    *,
    mode="lock",
    yaw_mode="follow",
    limits_deg=None,
    body_deg=None,
    previous_joint_deg=None,
    position=None,
    track_targets=(),
):
    """Compute a continuous, reachable PITCHYAW pre-aim pose for manager acquisition.

    Avoids slewing away to (0, 0) before horizon lock starts while keeping
    pitch/yaw strictly inside the Euler-safe PITCHYAW carrier range and C11 stops.
    """
    effective = dict(C11_LIMITS if limits_deg is None else limits_deg)
    previous = {
        a: min(effective[a][1], max(effective[a][0], 0.0)) for a in AXES
    }
    if isinstance(previous_joint_deg, Mapping):
        for axis in AXES:
            raw = previous_joint_deg.get(axis)
            try:
                value = float(raw) if raw is not None else math.nan
            except (TypeError, ValueError):
                value = math.nan
            if math.isfinite(value):
                low, high = effective[axis]
                previous[axis] = min(high, max(low, value))

    def clamp_pitchyaw(pitch_val, yaw_val):
        p_low, p_high = effective["pitch"]
        y_low, y_high = effective["yaw"]
        safe_p_low, safe_p_high = max(p_low, -89.0), min(p_high, 89.0)
        safe_y_low, safe_y_high = max(y_low, -179.9), min(y_high, 179.9)
        if not math.isfinite(pitch_val):
            pitch_val = 0.0
        if not math.isfinite(yaw_val):
            yaw_val = 0.0
        yaw_wrapped = wrap_deg(yaw_val)
        if safe_p_low <= safe_p_high:
            pitch_out = min(safe_p_high, max(safe_p_low, pitch_val))
        else:
            pitch_out = min(p_high, max(p_low, pitch_val))
        if safe_y_low <= safe_y_high:
            yaw_out = min(safe_y_high, max(safe_y_low, yaw_wrapped))
        else:
            yaw_out = min(y_high, max(y_low, yaw_wrapped))
        return {"pitch": float(pitch_out), "yaw": float(yaw_out)}

    fallback_pitch = float(target_deg.get("pitch", 0.0)) if isinstance(target_deg, Mapping) else 0.0
    fallback_yaw = float(target_deg.get("yaw", 0.0)) if isinstance(target_deg, Mapping) else 0.0
    body_valid = (
        isinstance(body_deg, Mapping)
        and all(
            axis in body_deg
            and isinstance(body_deg[axis], (int, float))
            and math.isfinite(float(body_deg[axis]))
            for axis in AXES
        )
    )

    if mode == "follow":
        return clamp_pitchyaw(fallback_pitch, fallback_yaw)

    if mode == "track":
        if body_valid and position is not None and track_targets:
            try:
                active = min(
                    track_targets,
                    key=lambda t: math.hypot(*world_offset_ned(position, t)),
                )
                direction = world_target_direction(position, active)
                solved, _, _ = solve_track_target(
                    rotation_deg({a: float(body_deg[a]) for a in AXES}),
                    direction,
                    previous,
                    effective,
                )
                return clamp_pitchyaw(solved["pitch"], solved["yaw"])
            except (TypeError, ValueError):
                pass
        return clamp_pitchyaw(fallback_pitch, fallback_yaw)

    # mode == "lock"
    if not body_valid or not isinstance(target_deg, Mapping):
        return clamp_pitchyaw(fallback_pitch, fallback_yaw)
    body = {a: float(body_deg[a]) for a in AXES}
    desired_angles = {a: float(target_deg.get(a, 0.0)) for a in AXES}
    if not all(math.isfinite(v) for v in desired_angles.values()):
        return clamp_pitchyaw(0.0, 0.0)
    if yaw_mode == "follow":
        desired_angles["yaw"] += body["yaw"]
    body_rot = rotation_deg(body)
    desired_rot = rotation_deg(desired_angles)
    solved, geometry = _solve_pose(body_rot, desired_rot, previous, effective)
    if geometry["horizon_witness_joint_deg"] is None and geometry["horizon_feasible"] is not True:
        projected = _closest_level_pitch(body_rot, desired_rot, previous, effective)
        if projected is not None:
            solved = projected
    return clamp_pitchyaw(solved["pitch"], solved["yaw"])


def bridge_pose_readback(stabilizer, result, readback, *, diagnostic=None):
    """Require fresh measured pose before flight; compare by forward kinematics."""
    actual = readback.get("actual_deg")
    body = readback.get("vehicle_attitude_deg")
    if actual is None or body is None:
        if diagnostic is not None:
            diagnostic.setdefault("reason", ReadbackFailure.POSE_PAIRING_FAILED if body is None
                                  else ReadbackFailure.PACKET_INVALID)
        return None
    measured = _mat_mul(rotation_deg(body), c11_rotation_deg(actual))
    mode = result["mode"]
    if mode == "track":
        desired = rotation_deg(result["desired_earth_deg"])
    else:
        desired = stabilizer.desired_rotation(body, heading=stabilizer._heading, mode=mode)
    if mode == "lock" and stabilizer.yaw_mode == "follow":
        error = horizon_error_deg(desired, measured)
    else:
        trace = sum(a * b for a, b in zip(desired, measured, strict=True))
        error = math.degrees(math.acos(max(-1., min(1., (trace - 1.) / 2.))))
    if error > 2.0:
        if diagnostic is not None:
            diagnostic.update(reason=ReadbackFailure.ERROR_OVER_LIMIT, pose_error_deg=error)
        return None
    return {**readback, "comparison_frame": "earth_NED", "joint_readback_deg": actual,
            "actual_deg": earth_angles_deg(measured), "target_deg": earth_angles_deg(desired),
            "error_deg": None, "pose_error_deg": error}


class HostHorizonLoop:
    """Independent 50 Hz worker: video reads and blocking flight waits cannot stall it.

    Send callbacks must return the existing I/O gate ticket. At most one send
    may be outstanding; a blocked transport never accumulates stale commands.
    Session polling belongs to this worker while active.
    """

    def __init__(
        self, stabilizer, sample, send, *, session=None, record=None, clock=time.monotonic,
        detector_loop=None, readback_diagnostics=False, failsafe_before=None,
    ):
        self.stabilizer, self.sample, self.send = stabilizer, sample, send
        self.detector_loop = detector_loop
        self.session, self.clock, self.record = session, clock, record
        self.failsafe_before = failsafe_before
        self.expected_after_failsafe = None
        self.stop_event = threading.Event()
        self.thread = None
        self.error = None
        self.sent_count = 0
        self.ticket = None
        self._dispatch_sequence = None
        self._pending_lock = False
        # First confirmed bridge send in the current uninterrupted lock run.
        self.lock_dispatch = None
        self.readback_diagnostics = readback_diagnostics
        self.wake_delay_ms = None
        self.sample_failure = None

    def record_readback_failure(self, stage, diagnostic):
        if self.record is None:
            return
        try:
            self.record({"message_type": READBACK_FAILURE_MESSAGE, "stage": stage,
                         "source": self.stabilizer.source, **diagnostic})
        except OSError:
            # Diagnostic I/O must not become a transport or arming failure.
            LOG.debug("Could not record horizon readback diagnostic", exc_info=True)

    def step(self):
        if self.session is not None:
            try:
                self.session.poll()
            except GimbalOwnershipLost as exc:
                stamp = exc.receive_monotonic_ns
                failsafe = self.failsafe_before(stamp) if self.failsafe_before is not None else None
                if failsafe is None:
                    raise
                self._check_transport()
                event = {**failsafe, "event": "expected_after_failsafe", "reason": str(exc),
                         "ownership_lost_monotonic_ns": stamp}
                self.session.close()
                self.session.owned = False
                if self.record is not None:
                    self.record({"message_type": "host_horizon_expected_after_failsafe", **event})
                self.expected_after_failsafe = event
                self.stop_event.set()
                return
            if not self.session.owned:
                raise RuntimeError("horizon stabilization lost gimbal manager ownership")
        if self.ticket is not None:
            if not self.ticket.done.is_set():
                return
            self._check_transport()
            started_ns = getattr(self.ticket, "started_ns", None)
            started_vehicle_ms = getattr(self.ticket, "started_vehicle_ms", None)
            if not self._pending_lock:
                self.lock_dispatch = None
            elif (self.lock_dispatch is None and started_ns is not None
                  and started_vehicle_ms is not None):
                self.lock_dispatch = (self._dispatch_sequence, started_vehicle_ms)
            if self.record is not None and started_ns is not None and self._dispatch_sequence is not None:
                self.record({
                    "message_type": "host_horizon_dispatch", "sequence": self._dispatch_sequence,
                    "send_started_monotonic_ns": started_ns,
                    "send_started_vehicle_ms": started_vehicle_ms,
                })
            self._dispatch_sequence = None
        body, timestamp, *source = self.sample()
        kwargs = {"position": source[1]} if len(source) > 1 else {}
        if len(source) > 2 and source[2] is not None:
            kwargs["body_rates_rad_s"] = source[2]
        if self.detector_loop is not None:
            mode, direction, target_ref = self.detector_loop.selection(self.stabilizer.mode)
            # The legacy world-position input is deliberately absent in this path.
            kwargs.update(position=None, mode_override=mode, track_direction_ned=direction,
                          target_ref=target_ref)
        result = self.stabilizer.update(body, now_s=self.clock(), attitude_time_s=timestamp, **kwargs)
        if result is None:
            if self.detector_loop is not None:
                self.detector_loop.command(None, None, None)
            return
        if self.stabilizer.source == "bridge":
            self.ticket = self.send(result["quaternion"], result["transport_flags"])
        else:
            self.ticket = self.send(joint_command_quaternion(result["joint_deg"]))
        if source:
            self.stabilizer.record_command(result, source[0])
        self.sent_count += 1
        if self.detector_loop is not None:
            self.detector_loop.command(result, self.ticket, self.sent_count)
        self._dispatch_sequence = self.sent_count
        self._pending_lock = self.stabilizer.source == "bridge" and result.get("mode") == "lock"
        if self.record is not None and self.sent_count % 10 == 1:
            self.record({
                "message_type": "host_horizon_command",
                "sequence": self.sent_count,
                **result,
            })

    def start(self):
        def run():
            due = None
            while not self.stop_event.is_set():
                started = self.clock()
                if self.readback_diagnostics:
                    self.wake_delay_ms = None if due is None else max(0., (started - due) * 1000)
                try:
                    self.step()
                except Exception as exc:
                    self.error = exc
                    # The collector only re-raises "host horizon stabilization failed"; keep the cause.
                    import sys
                    import traceback

                    print("HORIZON_THREAD_ERROR " + repr(exc) + "\n" + traceback.format_exc(), file=sys.stderr, flush=True)
                    return
                finally:
                    if self.sample_failure is not None:
                        self.record_readback_failure("host_sample", self.sample_failure)
                        self.sample_failure = None
                now = self.clock()
                wait = max(0, 0.02 - (now - started))
                if self.readback_diagnostics:
                    due = now + wait
                self.stop_event.wait(wait)

        self.thread = threading.Thread(target=run, name="c11-horizon", daemon=False)
        self.thread.start()
        return self

    def _check_transport(self):
        if self.ticket is not None and self.ticket.done.is_set() and self.ticket.error is not None:
            raise RuntimeError("horizon transport failed") from self.ticket.error

    def check(self):
        if self.error is not None:
            raise RuntimeError("host horizon stabilization failed") from self.error
        if self.expected_after_failsafe is not None:
            self._check_transport()

    def close(self):
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join()
        if self.detector_loop is not None:
            self.detector_loop.close()
