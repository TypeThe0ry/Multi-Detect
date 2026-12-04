"""Host-mode gimbal feed-forward preview (opt-in): default byte-identical, bounded, host-mode only."""
from __future__ import annotations

import math

import pytest

from multidetect.sim_teacher.horizon_stabilization import HorizonStabilizer, preview_body_rotation, rotation_deg
from scripts import collect_sim_teacher_episodes as collector

X1 = "delta_tailsitter_gimbal_cam"
BODY = {"roll": 20.0, "pitch": -70.0, "yaw": 30.0}


def _plan(tmp_path, **kwargs):
    fields = {"airframe": X1, "gimbal_mode": "lock", **kwargs}
    return collector.CollectionPlan("scenario.json", "runtime.json", "truth.json", "hover", 1, 1, 0,
                                    str(tmp_path), image="sha256:" + "8" * 64, min_free_gb=0, **fields)


def _update(preview_s, rates):
    stabilizer = HorizonStabilizer({"roll": 0.0, "pitch": -56.0, "yaw": 0.0}, mode="lock", max_rate_deg_s=100000.0)
    stabilizer.host_preview_s = preview_s
    stabilizer.update(BODY, now_s=9.9, attitude_time_s=9.89)
    return stabilizer.update(BODY, now_s=10.0, attitude_time_s=9.99, body_rates_rad_s=rates)


def test_default_preview_is_inert_even_with_rates():
    assert _update(0.0, (0.5, 0.0, 0.0))["joint_deg"] == _update(0.0, None)["joint_deg"]


def test_preview_changes_the_solve_only_when_enabled_with_rates():
    base = _update(0.0, (0.6, 0.1, 0.0))["joint_deg"]
    ahead = _update(0.15, (0.6, 0.1, 0.0))["joint_deg"]
    assert ahead != base
    assert _update(0.15, None)["joint_deg"] == base
    assert _update(0.15, (math.nan, 0.0, 0.0))["joint_deg"] == base
    assert _update(0.15, (0.6, 0.1))["joint_deg"] == base


def test_preview_rotation_is_bounded():
    rotation = rotation_deg(BODY)
    assert preview_body_rotation(rotation, (50.0, 0.0, 0.0), 0.5) == preview_body_rotation(
        rotation, (50.0, 0.0, 0.0), 10.0)


@pytest.mark.parametrize("kwargs", [{"gimbal_host_preview_s": -0.1}, {"gimbal_host_preview_s": 0.6},
                                    {"gimbal_host_preview_s": 0.1, "gimbal_bridge_stabilize": True},
                                    {"gimbal_host_preview_s": 0.1, "gimbal_mode": None},
                                    {"gimbal_host_preview_s": 0.1, "gimbal_mode": "follow"}])
def test_plan_rejects_invalid_preview(tmp_path, kwargs):
    with pytest.raises(ValueError):
        _plan(tmp_path, **kwargs)


def test_default_plan_mapping_has_no_preview_key(tmp_path, monkeypatch):
    plan = _plan(tmp_path)
    monkeypatch.setattr(collector, "_takeoff_altitude_for_plan", lambda plan: (10.0, "test"))
    monkeypatch.setattr(collector, "build_docker_simulator_plan",
                        lambda *_a, **_k: type("S", (), {"command": ("docker",)})())
    assert "gimbal_host_preview_s" not in plan.to_mapping(include_docker_command=False)
    assert _plan(tmp_path, gimbal_host_preview_s=0.15).gimbal_host_preview_s == 0.15


def test_preview_does_not_make_the_solve_look_degraded():
    for preview in (0.0, 0.15):
        result = _update(preview, (0.05, 0.02, 0.01))
        assert result["horizon_degraded"] is False, preview
        assert result["degraded"] is False, preview


def test_yaw_follow_heading_is_previewed():
    body = {"roll": 0.0, "pitch": -10.0, "yaw": 30.0}

    def yaw(preview_s):
        stabilizer = HorizonStabilizer({"roll": 0.0, "pitch": -56.0, "yaw": 0.0}, mode="lock", yaw_mode="follow",
                                       max_rate_deg_s=100000.0)
        stabilizer.host_preview_s = preview_s
        stabilizer.update(body, now_s=9.9, attitude_time_s=9.89)
        return stabilizer.update(body, now_s=10.0, attitude_time_s=9.99,
                                 body_rates_rad_s=(0.0, 0.0, 0.5))["desired_earth_deg"]["yaw"]

    assert yaw(0.0) == pytest.approx(30.0, abs=1e-6)
    assert yaw(0.15) == pytest.approx(30.0 + math.degrees(0.5 * 0.15), abs=0.6)
