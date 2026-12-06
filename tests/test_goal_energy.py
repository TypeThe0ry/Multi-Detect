import math
from types import SimpleNamespace

import pytest

from multidetect.autonomy.goal_energy import (
    BASIS, ESTIMATE_SOURCE, MC_LEG_SPEED_MPS, SAFETY_FACTOR, conservative_return_estimate,
)


def profile():
    e = SimpleNamespace(wind_margin_mps=2.0, hover_power_w=360.0, cruise_power_w=400.0, descent_power_w=300.0,
                        transition_energy_wh=1.0, reserve_fraction=0.2, battery_wh=95.04)
    return SimpleNamespace(endurance=e, cruise_airspeed_mps=20.0, max_descent_rate_mps=3.0)


def test_mc_estimate_is_labelled_assumed_and_matches_hand_calculation():
    est = conservative_return_estimate(profile(), distance_m=600.0, height_m=60.0)
    speed = MC_LEG_SPEED_MPS - 2.0
    h_s, d_s = 600.0 / speed, 60.0 / 3.0
    want = SAFETY_FACTOR * (360.0 * h_s + 300.0 * d_s) / 3600
    assert est["return_energy_wh"] == pytest.approx(want)
    assert est["return_time_s"] == pytest.approx(SAFETY_FACTOR * (h_s + d_s))
    assert (est["estimate_source"], est["basis"]) == (ESTIMATE_SOURCE, BASIS) == ("goal_conservative_estimate", "ASSUMED")


def test_fw_mode_uses_cruise_power_and_a_transition():
    mc = conservative_return_estimate(profile(), distance_m=600.0, height_m=60.0, mode="mc")
    fw = conservative_return_estimate(profile(), distance_m=600.0, height_m=60.0, mode="fw")
    assert fw["inputs"]["power_w"] == 400.0 and fw["return_energy_wh"] != mc["return_energy_wh"]


def test_rejects_bad_inputs():
    with pytest.raises(ValueError):
        conservative_return_estimate(profile(), distance_m=math.nan, height_m=1.0)
    with pytest.raises(ValueError):
        conservative_return_estimate(profile(), distance_m=1.0, height_m=1.0, safety_factor=0.5)
