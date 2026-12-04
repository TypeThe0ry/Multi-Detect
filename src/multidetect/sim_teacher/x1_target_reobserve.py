"""SITL-only re-observation of the one injected, stationary target (deferred retask tickets).

ASSUMED_SIM, source=fault. The injected detection fixes the target's identity, position estimate and error
bound. A later look at the same stationary target must see body-frame angles that follow the aircraft, so
they are recomputed here from the current fix and attitude. The re-observation fails (None) unless the
recomputed line of sight is inside the camera cone; it never stamps a time on its own authority.
"""

from __future__ import annotations

import math
from collections.abc import Mapping

_EARTH_RADIUS_M = 6_378_137.0
# The camera is on a gimbal (gimbal_control), not fixed on the nose, and a tailsitter's body axes swing through 90 degrees
# in the transition. The gimbal reaches a stationary target that is at least this far below the local horizontal,
# whatever the airframe attitude. The real pointing envelope must come from the calibrated gimbal.
MIN_DEPRESSION_DEG = 5.0
# A small marker is not resolved from kilometres away; a look beyond this range is no look.
MAX_RANGE_M = 500.0


def _body_frd(north, east, down, roll, pitch, yaw):
    """NED vector -> body FRD (aerospace 3-2-1 attitude: yaw, pitch, roll)."""
    cy, sy, cp, sp, cr, sr = (math.cos(yaw), math.sin(yaw), math.cos(pitch), math.sin(pitch),
                              math.cos(roll), math.sin(roll))
    x = cp * cy * north + cp * sy * east - sp * down
    y = (sr * sp * cy - cr * sy) * north + (sr * sp * sy + cr * cy) * east + sr * cp * down
    z = (cr * sp * cy + sr * sy) * north + (cr * sp * sy - sr * cy) * east + cr * cp * down
    return x, y, z


def look(detection: Mapping, *, vehicle_wgs84_amsl, attitude_rpy_rad, min_depression_deg=MIN_DEPRESSION_DEG,
         max_range_m=MAX_RANGE_M):
    """(re-observed detection or None, audit facts). The facts say why a look failed."""
    lat, lon, alt = vehicle_wgs84_amsl
    target = detection["position_estimate"]
    if not all(math.isfinite(v) for v in (lat, lon, alt, *attitude_rpy_rad)):
        return None, {"reason": "pose_not_finite"}
    north = math.radians(target["lat_deg"] - lat) * _EARTH_RADIUS_M
    east = math.radians(target["lon_deg"] - lon) * _EARTH_RADIUS_M * math.cos(math.radians((lat + target["lat_deg"]) / 2))
    down = alt - target["alt_amsl_m"]
    x, y, z = _body_frd(north, east, down, *attitude_rpy_rad)
    horizontal = math.hypot(x, y)
    norm = math.hypot(horizontal, z)
    off_axis = math.degrees(math.acos(max(-1.0, min(1.0, x / norm)))) if norm else 180.0
    facts = {"range_m": round(norm, 1), "off_axis_deg": round(off_axis, 1)}
    if norm < 1.0 or norm > max_range_m:
        return None, {**facts, "reason": "out_of_range"}
    elevation = math.degrees(math.atan2(-z, horizontal))
    depression = math.degrees(math.atan2(down, math.hypot(north, east)))
    facts["elevation_deg"] = round(elevation, 1)
    facts["depression_deg"] = round(depression, 1)
    if depression < min_depression_deg:
        return None, {**facts, "reason": "not_below_horizon"}
    return {**detection, "bearing_deg": math.degrees(math.atan2(y, x)),
            "elevation_deg": elevation,
            "position_estimate": dict(target)}, {**facts, "reason": "ok"}


def reobserve(detection: Mapping, **kwargs):
    """Return a copy of ``detection`` with bearing/elevation for the current pose, or None.

    Position estimate, error bound, class and track are copied bit for bit.
    """
    return look(detection, **kwargs)[0]
