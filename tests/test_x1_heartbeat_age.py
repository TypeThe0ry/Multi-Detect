"""The mode readback bound is relaxed only for the MC battery scope and the scoped FW retask tick."""
from types import SimpleNamespace

import pytest

from multidetect.sim_teacher.x1_live_clearance import MOTION_SAMPLE_MAX_AGE_MS
from multidetect.sim_teacher.x1_scenario import heartbeat_max_age_ms


@pytest.mark.parametrize("mc_battery,task,expected", [
    (True, None, 1500),
    (False, "task", 1500),
    (False, None, MOTION_SAMPLE_MAX_AGE_MS),
])
def test_heartbeat_age(mc_battery, task, expected):
    assert heartbeat_max_age_ms(SimpleNamespace(mc_battery=mc_battery), task) == expected


def test_default_motion_without_flag_keeps_standard_bound():
    assert heartbeat_max_age_ms(SimpleNamespace(), None) == MOTION_SAMPLE_MAX_AGE_MS
