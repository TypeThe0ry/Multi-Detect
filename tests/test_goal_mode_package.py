import copy

import pytest
from test_mission_supervisor import document

from multidetect.autonomy.mission_package import load_mission_package


def test_goal_mode_is_optional_and_validated():
    base = document()
    assert "goal_mode" not in load_mission_package(copy.deepcopy(base)).document
    on = {**copy.deepcopy(base), "goal_mode": {"enabled": True}}
    assert load_mission_package(on).document["goal_mode"] == {"enabled": True}
    for bad in ({"enabled": "yes"}, {}, {"enabled": True, "x": 1}, True):
        with pytest.raises(ValueError):
            load_mission_package({**copy.deepcopy(base), "goal_mode": bad})
