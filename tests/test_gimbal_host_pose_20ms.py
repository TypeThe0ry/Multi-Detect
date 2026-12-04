"""SITL-only 20 ms host-pose gimbal bridge opt-in (gimbal20 image): default off, plan-gated."""
from __future__ import annotations

from dataclasses import replace
import hashlib
import json
from pathlib import Path
import re
from types import SimpleNamespace

import pytest

from scripts import collect_sim_teacher_episodes as collector

ROOT = Path(__file__).resolve().parents[1]
PATCH = ROOT / "simulation/px4/patches/gz-gimbal-host-pose-20ms-after-horizon.patch"
BUILD = ROOT / "scripts/build_px4_fwrtl_gimbal20_image.sh"
X1 = "delta_tailsitter_gimbal_cam"
CONTAINER_ID = "a" * 64
IMAGE = "sha256:" + "8" * 64
ENV = "MULTIDETECT_GIMBAL_HOST_POSE_20MS"


@pytest.fixture(autouse=True)
def plain_environment(monkeypatch):
    for name in ("MD_SIM_CONTAINER_MEMORY_GB", "MD_SIM_SERVER_RSS_SOFT_LIMIT_GB", "MD_GIMBAL_INVOCATION"):
        monkeypatch.delenv(name, raising=False)


def _plan(tmp_path, **kwargs):
    fields = {"airframe": X1, "gimbal_mode": "lock", **kwargs}
    return collector.CollectionPlan(
        "scenario.json", "runtime.json", "truth.json", "hover", 1, 1, 0,
        str(tmp_path), image=IMAGE, min_free_gb=0, **fields,
    )


def _fake_stack(monkeypatch):
    command = ("docker", "run", "-d", "--name", "owned", "image")
    monkeypatch.setattr(collector, "build_docker_simulator_plan",
                        lambda *_args, **_kwargs: SimpleNamespace(command=command))


def test_env_name_is_shared_with_the_patch():
    assert collector.HOST_POSE_20MS_ENV == ENV
    assert f'std::getenv("{ENV}")' in PATCH.read_text()


def test_default_plan_has_no_env_and_unchanged_mapping_keys(tmp_path, monkeypatch):
    _fake_stack(monkeypatch)
    plan = _plan(tmp_path)
    assert plan.gimbal_host_pose_20ms is False
    assert not any(ENV in item for item in collector.docker_command(plan))
    monkeypatch.setattr(collector, "_takeoff_altitude_for_plan", lambda plan: (10.0, "test"))
    assert "gimbal_host_pose_20ms" not in plan.to_mapping(include_docker_command=False)


def test_opt_in_adds_env_once_before_image(tmp_path, monkeypatch):
    _fake_stack(monkeypatch)
    plan = _plan(tmp_path, gimbal_host_pose_20ms=True)
    command = collector.docker_command(plan)
    assert command.count(f"{ENV}=1") == 1
    at = command.index(f"{ENV}=1")
    assert command[at - 1] == "--env" and at < command.index("image")
    assert f"{collector.BRIDGE_STABILIZE_ENV}=1" not in command
    monkeypatch.setattr(collector, "_takeoff_altitude_for_plan", lambda plan: (10.0, "test"))
    assert plan.to_mapping(include_docker_command=False)["gimbal_host_pose_20ms"] is True


@pytest.mark.parametrize("fields", [
    {"gimbal_bridge_stabilize": True},
    {"gimbal_mode": None},
    {"airframe": "x500_mono_cam"},
    {"attach_container": "viewer"},
])
def test_opt_in_requires_x1_host_mode_in_launched_container(tmp_path, fields):
    with pytest.raises(ValueError, match="gimbal_host_pose_20ms"):
        _plan(tmp_path, gimbal_host_pose_20ms=True, **fields)


def test_cli_flag_defaults_off_and_parses():
    parser = collector.build_parser()
    base = ["--teacher", "hover", "--episodes", "1", "--steps-per-episode", "1"]
    assert parser.parse_args(base).gimbal_host_pose_20ms is False
    assert parser.parse_args([*base, "--gimbal-host-pose-20ms"]).gimbal_host_pose_20ms is True


def _inspect_stub(monkeypatch, env):
    details = {"Id": CONTAINER_ID, "Image": IMAGE, "State": {"Running": True},
               "Config": {"Env": env, "Labels": {}}}

    def fake(command, **kwargs):
        if command[:2] == ["docker", "inspect"]:
            value = "true" if "{{.State.Running}}" in command else json.dumps(details)
            return SimpleNamespace(returncode=0, stdout=value, stderr="")
        if command[:2] == ["docker", "top"]:
            return SimpleNamespace(returncode=0, stdout="PID COMMAND\n123 px4\n", stderr="")
        raise AssertionError(command)
    monkeypatch.setattr(collector, "_docker_executable", lambda plan: "docker")
    monkeypatch.setattr(collector.subprocess, "run", fake)


@pytest.mark.parametrize("requested,env,passed", [
    (False, [], None),
    (True, [f"{ENV}=1"], True),
    (True, [], False),
    (False, [f"{ENV}=1"], False),
])
def test_container_env_must_match_request(tmp_path, monkeypatch, requested, env, passed):
    _inspect_stub(monkeypatch, env)
    environment = collector.DockerSimEnvironment(_plan(tmp_path, gimbal_host_pose_20ms=requested), "test")
    if passed is False:
        with pytest.raises(collector.BridgeStabilizeMismatch) as raised:
            environment.remember_px4_process()
        assert raised.value.args and raised.value.identity["host_pose_20ms_check"]["passed"] is False
        return
    identity = environment.remember_px4_process()
    if passed is None:
        assert "host_pose_20ms_check" not in identity
    else:
        assert identity["host_pose_20ms_check"] == {"requested": True, "env_enabled": True, "passed": True}
    assert identity["bridge_stabilize_check"]["passed"] is True


def test_patch_only_changes_the_init_schedule_and_keeps_200ms_default():
    text = PATCH.read_text()
    assert text.count("@@") == 2  # one hunk
    added = [line[1:] for line in text.splitlines() if line.startswith("+") and not line.startswith("+++")]
    removed = [line[1:] for line in text.splitlines() if line.startswith("-") and not line.startswith("---")]
    assert removed == ["\tScheduleOnInterval(_stabilize ? PoseInterval : 200_ms);"]
    assert "\tScheduleOnInterval((_stabilize || host_pose_20ms) ? PoseInterval : 200_ms);" in added
    assert "\tconst bool host_pose_20ms = !_stabilize && host_pose && std::strcmp(host_pose, \"1\") == 0;" in added
    assert not any("_pose_active" in line and "=" in line for line in added)


def test_build_script_pins_patch_hashes_and_a_new_tag():
    script = BUILD.read_text()
    for name in ("gz-gimbal-horizon-53afcc82.patch", PATCH.name):
        digest = hashlib.sha256((ROOT / "simulation/px4/patches" / name).read_bytes()).hexdigest()
        assert f"{digest}  simulation/px4/patches/{name}" in script
    tag = re.search(r"^tag=(\S+)$", script, re.M).group(1)
    assert tag == "multidetect/px4-sitl-gazebo:fwrtl-53afcc82-gimbal-host20-r1"
    assert 'Refusing to overwrite $tag' in script
    assert script.index('apply "$repo/$patch"') < script.index('apply "$repo/$host20_patch"')
