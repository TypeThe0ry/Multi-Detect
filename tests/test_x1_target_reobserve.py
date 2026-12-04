import math

import pytest

from multidetect.sim_teacher.x1_target_reobserve import reobserve

DET = {"track_ref": "t1", "class": "survey_marker", "bearing_deg": 0.0, "elevation_deg": 0.0,
       "position_estimate": {"lat_deg": 41.0027, "lon_deg": -93.0, "alt_amsl_m": 300.0, "error_bound_m": 5.0}}
M_PER_DEG = math.radians(1) * 6_378_137.0


def test_target_ahead_below_has_zero_bearing_negative_elevation():
    out = reobserve(DET, vehicle_wgs84_amsl=(41.0, -93.0, 400.0), attitude_rpy_rad=(0, 0, 0))
    assert out["bearing_deg"] == pytest.approx(0, abs=1e-6)
    assert out["elevation_deg"] == pytest.approx(-math.degrees(math.atan2(100, 0.0027 * M_PER_DEG)), abs=1e-3)
    assert out["position_estimate"] == DET["position_estimate"] and out["track_ref"] == "t1"


def test_bearing_follows_yaw_and_identity_is_unchanged():
    out = reobserve(DET, vehicle_wgs84_amsl=(41.0, -93.0, 400.0), attitude_rpy_rad=(0, 0, math.radians(-30)))
    assert out["bearing_deg"] == pytest.approx(30, abs=1e-3)  # yawed left, target appears to the right
    assert out["class"] == DET["class"] and DET["bearing_deg"] == 0.0  # input is not mutated


def test_gimbal_reach_is_any_attitude_while_the_target_is_below_the_horizon():
    # Target behind the aircraft but below it: still reachable by the gimbal.
    out = reobserve(DET, vehicle_wgs84_amsl=(41.0, -93.0, 400.0), attitude_rpy_rad=(0, 0, math.pi))
    assert abs(abs(out["bearing_deg"]) - 180) < 1e-3 and out["elevation_deg"] < 0
    # Nose-up transition pose: the body-frame elevation may be positive, the target is still below the horizon.
    assert reobserve(DET, vehicle_wgs84_amsl=(41.0, -93.0, 400.0), attitude_rpy_rad=(0, -math.pi / 2, 0)) is not None
    # An aircraft lower than the target cannot look down at it.
    assert reobserve(DET, vehicle_wgs84_amsl=(41.0, -93.0, 290.0), attitude_rpy_rad=(0, 0, 0)) is None


def test_degenerate_is_rejected():
    assert reobserve(DET, vehicle_wgs84_amsl=(41.0027, -93.0, 300.0), attitude_rpy_rad=(0, 0, 0)) is None
    assert reobserve(DET, vehicle_wgs84_amsl=(math.nan, -93.0, 400.0), attitude_rpy_rad=(0, 0, 0)) is None


def test_beyond_range_is_no_look():
    far = {**DET, "position_estimate": {**DET["position_estimate"], "lat_deg": 41.0090}}  # ~1 km
    assert reobserve(far, vehicle_wgs84_amsl=(41.0, -93.0, 400.0), attitude_rpy_rad=(0, 0, 0)) is None
    assert reobserve(far, vehicle_wgs84_amsl=(41.0, -93.0, 400.0), attitude_rpy_rad=(0, 0, 0), max_range_m=2000) is not None
