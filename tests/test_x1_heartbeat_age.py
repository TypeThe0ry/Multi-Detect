"""The mode readback bound is relaxed only for the MC battery scope and the scoped FW retask boundary tick."""
from types import SimpleNamespace

import pytest

from multidetect.sim_teacher.x1_live_clearance import MOTION_SAMPLE_MAX_AGE_MS
from multidetect.sim_teacher.x1_scenario import heartbeat_max_age_ms


@pytest.mark.parametrize("mc_battery,task,boundary,expected", [
    (True, None, False, 1500),
    (True, None, None, 1500),
    (False, "task", True, 1500),
    (False, "task", False, MOTION_SAMPLE_MAX_AGE_MS),
    (False, "task", None, MOTION_SAMPLE_MAX_AGE_MS),
    (False, None, True, MOTION_SAMPLE_MAX_AGE_MS),
    (False, None, False, MOTION_SAMPLE_MAX_AGE_MS),
])
def test_heartbeat_age(mc_battery, task, boundary, expected):
    assert heartbeat_max_age_ms(SimpleNamespace(mc_battery=mc_battery), task, boundary) == expected


def test_default_motion_without_flag_keeps_standard_bound():
    assert heartbeat_max_age_ms(SimpleNamespace(), None) == MOTION_SAMPLE_MAX_AGE_MS
    assert heartbeat_max_age_ms(SimpleNamespace(), "task") == MOTION_SAMPLE_MAX_AGE_MS


def test_retask_still_air_wind_estimate_bound_is_small_and_below_profile_margin():
    import json
    from pathlib import Path

    from multidetect.autonomy.x1_sitl_policy import RETASK_STILL_AIR_WIND_ESTIMATE_MPS

    margin = json.loads(Path("configs/airframes/delta_tailsitter_gimbal.json").read_text())["endurance"]["wind_margin_mps"]
    assert 0.2 < RETASK_STILL_AIR_WIND_ESTIMATE_MPS <= 0.5 < margin
def test_home_record_heartbeat_bound_covers_one_hz_heartbeat():
    from multidetect.sim_teacher.x1_scenario import HOME_RECORD_HEARTBEAT_MAX_AGE_MS

    assert 1000 < HOME_RECORD_HEARTBEAT_MAX_AGE_MS <= 1500
