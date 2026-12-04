from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import x1_retask_event_preflight as preflight


@pytest.fixture
def inputs(tmp_path, monkeypatch):
    args = SimpleNamespace(
        plan_only=True, output=tmp_path / "output", world_root=tmp_path, models_root=tmp_path / "models",
        checkpoint=tmp_path / "model.gguf", slots=(7,), site_inventory=tmp_path / "inventory.json",
    )
    world = tmp_path / f"{preflight.suite.WORLD}.sdf"
    world.write_bytes(b"staged world")
    case, = preflight.suite.select_cases([preflight.suite.assumptions.RETASK_EVENT_CASE])
    monkeypatch.setenv("MULTIDETECT_PX4_PROFILE", "pinned")
    monkeypatch.delenv("MULTIDETECT_PX4_AIRFRAME_SET", raising=False)
    for name in ("MULTIDETECT_RTF_WORLD_ROOT", "MULTIDETECT_RTF_MODEL_ROOT", preflight.x1_site_evidence.MODELS_ENV):
        monkeypatch.setenv(name, "old-value")
    return args, case, world


@pytest.mark.parametrize("overrides, plan_only", [
    ({}, False),
    ({"MULTIDETECT_PX4_PROFILE": "main"}, True),
    ({"MULTIDETECT_PX4_AIRFRAME_SET": "elec"}, True),
    ({"MULTIDETECT_PX4_AIRFRAME_SET": "elec-bat1"}, True),
])
def test_refuses_unsealed_inputs_before_worker(inputs, monkeypatch, overrides, plan_only):
    args, case, _ = inputs
    args.plan_only = plan_only
    for key, value in overrides.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(preflight.suite, "run_worker", lambda *_: pytest.fail("worker must not run"))
    with pytest.raises(ValueError, match="requires --plan-only|uses the pinned PX4 profile"):
        preflight.preflight(args, case)
    assert not args.output.exists()


@pytest.mark.parametrize("variant", [None, "08"])
@pytest.mark.parametrize("drift", [None, "image", "scope", "asset"])
def test_preflight_checks_staged_world_and_verified_site(inputs, monkeypatch, drift, variant):
    args, case, world = inputs
    args.retask_variant = variant
    pins = preflight.suite.assumptions
    variant_pins = pins.retask_event_pins(variant)
    site = SimpleNamespace(world_sha256=pins.WORLD_SHA)
    bounds = {"scope_sha256": variant_pins.motion_sha256, "dem_sha256": pins.DEM_SHA,
              "base_mission_sha256": pins.RETASK_EVENT_BASE_SHA256}
    plan = {"prepared": {"collector": {"image": pins.IMAGE}}}
    if drift == "image":
        plan["prepared"]["collector"]["image"] = "different-image"
    if drift == "scope":
        bounds["scope_sha256"] = "0" * 64
    inventory = {"inventory": True}

    def worker(spec):
        assert spec["args"]["plan_only"] is True
        assert spec["args"]["retask_variant"] == variant
        assert spec["args"]["checkpoint"] == str(args.checkpoint)
        staged = Path(preflight.os.environ["MULTIDETECT_RTF_WORLD_ROOT"]) / world.name
        assert staged.parent == args.output / "world"
        assert staged.read_bytes() == world.read_bytes()
        assert "MULTIDETECT_RTF_MODEL_ROOT" not in preflight.os.environ
        (args.output / "mission-first-bounds.json").write_bytes(b"generated template")
        return 0

    def write_bounds(path, result, source):
        assert result == plan and source == inventory
        path.write_bytes(b"generated bounds")

    def verify_bounds(path, observed_site):
        assert path.read_bytes() == b"generated bounds" and observed_site is site
        if drift == "asset":
            raise ValueError("deployed Iowa mesh changed")
        return bounds

    def verify_template(path, *, mission_first_profile, retask_variant):
        assert path.read_bytes() == b"generated template"
        assert mission_first_profile == pins.RETASK_EVENT_PROFILE_ID
        assert retask_variant == variant

    monkeypatch.setattr(preflight.suite, "run_worker", worker)
    monkeypatch.setattr(preflight.suite, "read_json", lambda _: plan)
    monkeypatch.setattr(preflight.demo, "load_site", lambda *_: site)
    monkeypatch.setattr(preflight.demo, "read_object", lambda _: inventory)
    monkeypatch.setattr(preflight.x1_site_evidence, "write_bounds", write_bounds)
    monkeypatch.setattr(preflight.demo, "_verified_site_bounds", verify_bounds)
    monkeypatch.setattr(preflight.demo, "verified_assumed_corridor", verify_template)
    if drift is not None:
        with pytest.raises(ValueError, match="differs from the retask pin|deployed Iowa mesh changed"):
            preflight.preflight(args, case)
        return
    report = preflight.preflight(args, case)
    assert report["basis"] == "ASSUMED_SIM"
    assert report["status"] == "cpu_preflight_pass"
    assert report["runtime_evidence"] == "unobserved"
    assert report["expected_image_id"] == pins.IMAGE_ID
    if variant is None:
        assert "retask_variant" not in report
    else:
        assert report["retask_variant"] == variant and report["schedule_sha256"] == variant_pins.schedule_sha256
