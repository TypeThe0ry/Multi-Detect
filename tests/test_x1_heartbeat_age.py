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
