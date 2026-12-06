"""Conservative return-need estimate for the goal layer when the executor has no return evidence.

Used only by --goal-mode and only when the executor's own recovery row (the ``r`` row shown to
the model) is absent.  Nothing here is verified: every result carries
``estimate_source = "goal_conservative_estimate"`` and ``basis = "ASSUMED"``.
Inputs are the executor profile's own power and rate parameters; the one number not in the
profile is the multicopter leg speed, which is the 8 m/s ``x1_plan`` already uses for its own
sortie time/energy estimate.
"""

from __future__ import annotations

import math
from typing import Any

ESTIMATE_SOURCE = "goal_conservative_estimate"
BASIS = "ASSUMED"
SAFETY_FACTOR = 1.5  # ASSUMED margin on a first-order estimate; not calibrated against flight data
MC_LEG_SPEED_MPS = 8.0  # x1_plan.mc_s uses (8.0 - wind_margin) for the multicopter legs


def conservative_return_estimate(profile: Any, *, distance_m: float, height_m: float,
                                 mode: str = "mc", safety_factor: float = SAFETY_FACTOR) -> dict:
    """Upper-bound energy/time to fly ``distance_m`` home and descend ``height_m``.

    ``mode`` "mc" uses hover power at the plan's MC leg speed; "fw" uses cruise power at the
    profile cruise airspeed plus one transition.  Both then descend at the profile's maximum
    descent rate with the profile descent power.  Wind uses the profile's own margin.
    """
    if not (math.isfinite(distance_m) and math.isfinite(height_m)) or distance_m < 0 or safety_factor < 1:
        raise ValueError("distance and height must be finite and non-negative; safety factor >= 1")
    e = profile.endurance
    wind = e.wind_margin_mps
    if mode == "fw":
        speed, power, extra_wh = profile.cruise_airspeed_mps - wind, e.cruise_power_w, e.transition_energy_wh
    else:
        speed, power, extra_wh = MC_LEG_SPEED_MPS - wind, e.hover_power_w, 0.0
    speed = max(1.0, speed)
    horizontal_s = distance_m / speed
    descent_s = max(0.0, height_m) / profile.max_descent_rate_mps
    energy = (power * horizontal_s + e.descent_power_w * descent_s) / 3600 + extra_wh
    return {
        "return_energy_wh": safety_factor * energy,
        "return_time_s": safety_factor * (horizontal_s + descent_s),
        "estimate_source": ESTIMATE_SOURCE, "basis": BASIS,
        "inputs": {"mode": mode, "distance_m": distance_m, "height_m": height_m, "speed_mps": speed,
                   "power_w": power, "descent_power_w": e.descent_power_w,
                   "max_descent_rate_mps": profile.max_descent_rate_mps, "safety_factor": safety_factor},
    }
