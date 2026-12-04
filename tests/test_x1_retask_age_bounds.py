"""Pin the scoped retask finding age bounds: apply <= dispatch < target TTL, dispatch never silently widened."""
from multidetect.autonomy.x1_sitl_policy import RETASK_APPLY_MAX_AGE_MS, RETASK_DISPATCH_MAX_AGE_MS
from multidetect.sim_teacher.x1_scenario_observation import TARGET_FOUND_TTL_MS


def test_age_bound_ordering_and_pins():
    assert RETASK_APPLY_MAX_AGE_MS == 500
    assert RETASK_APPLY_MAX_AGE_MS <= RETASK_DISPATCH_MAX_AGE_MS <= 1500 < TARGET_FOUND_TTL_MS
