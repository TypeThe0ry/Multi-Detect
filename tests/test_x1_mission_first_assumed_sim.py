"""CPU tests of the X1 runtime-only ASSUMED_SIM issuance boundary."""

from __future__ import annotations

import ast
import hashlib
import json
from copy import deepcopy
from dataclasses import FrozenInstanceError, asdict, replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from multidetect.autonomy.mission_package import load_mission_package
from multidetect.autonomy.mission_plan import validate_mission_plan
from multidetect.autonomy.mission_security import sign_document
from multidetect.autonomy.x1_mission_first import Code
from multidetect.autonomy.x1_plan import corridor_primitives_input
from scripts import collect_sim_teacher_episodes as collector
from scripts import generate_x1_assumed_sim_bounds as generator
from scripts import run_x1_autonomy_demo as demo
from scripts import run_x1_closed_loop_suite as suite
from scripts.realworld import x1_resume, x1_site_evidence

TEMPLATE = demo.ROOT / "configs/simulation/x1-assumed-sim-bounds-iowa-corridor-mission-first.json"
LEGACY = demo.ROOT / suite.CORRIDOR_BOUNDS
PROFILE = generator.MISSION_FIRST_PROFILE_ID
VERIFY_SITE_BOUNDS = x1_site_evidence.verify_site_bounds
SCENARIO = Path(suite.SCENARIO)


@pytest.fixture
def inputs(tmp_path, monkeypatch):
    radius, corridor = demo.verified_assumed_corridor(TEMPLATE, mission_first_profile=PROFILE)
    document = demo.read_object(demo.ROOT / suite.CORRIDOR_DOGLEG_PACKAGE)
    document["task_text"] = suite.CORRIDOR_DOGLEG_SENTENCE
    package = load_mission_package(
        document,
        mode="sim",
        allow_assumed_sim=True,
        assumed_sim_corridor=corridor,
        assumed_sim_max_distance_m=radius,
    )
    caps = frozenset(package.document["capabilities"])
    wire = demo.read_object(demo.ROOT / "tests/fixtures/x1_corridor_dogleg_plan.json")
    plan = demo.canonical_mission_plan(validate_mission_plan(wire, capabilities=caps))
    dem_path = demo.ROOT / f"simulation/terrain/{generator.WORLD}.dem.json"
    terrain = demo.load_local_dem_grid(dem_path)
    lowered = corridor_primitives_input(
        plan,
        package,
        caps,
        terrain=terrain,
        profile=demo.load_airframe_profile(demo.PROFILE),
        mission_radius_m=radius,
    )
    base = demo.compiled_mission_digest(package, plan)
    scope = demo.clearance_scope(
        lowered.steps,
        (),
        profile_sha256=generator.PROFILE_SHA,
        world_sha256=generator.WORLD_SHA,
        image=generator.IMAGE,
        wind_plugin_sha256=None,
    )
    assert base == generator.CORRIDOR_BASE_SHA and scope == generator.CORRIDOR_SCOPES["nominal"]
    site = SimpleNamespace(
        scenario=SCENARIO,
        scenario_id=generator.WORLD,
        terrain=terrain,
        world_sdf=tmp_path / "world.sdf",
        dem_path=dem_path,
        world_sha256=generator.WORLD_SHA,
    )
    runtime, truth = collector._scenario_channels(site.scenario)
    collection = collector.CollectionPlan(
        str(SCENARIO),
        str(runtime),
        str(truth),
        "explore",
        1,
        len(lowered.steps),
        1,
        str(tmp_path),
        image=generator.IMAGE,
        airframe=demo.AIRFRAME,
    )
    bounds_path = tmp_path / "iowa.site-bounds.json"
    bounds_path.write_text(
        json.dumps(
            dict(
                scope_sha256=scope,
                dem_sha256=terrain.source_sha256,
                base_mission_sha256=base,
                obstacles=[],
                obstacle_coverage=[-1800, 1800, -1500, 1500, 200, 600],
            )
        ),
        encoding="utf-8",
    )
    # Only external I/O (audited deployment mesh inventory and Docker image inspect) is stubbed.
    monkeypatch.setattr(
        demo.x1_site_evidence, "verify_site_bounds", lambda path, **_: demo.read_object(path)
    )
    monkeypatch.setattr(x1_resume, "image_check", lambda image: generator.IMAGE_ID)
    return (
        dict(
            package=package,
            site=site,
            collector_plan=collection,
            faults=(),
            site_bounds=None,
            site_bounds_path=bounds_path,
            scope=scope,
            base_digest=base,
            plan=plan,
            steps=lowered.steps,
            mission_first_profile=PROFILE,
            allow_assumed_sim=True,
        ),
        wire,
        lowered,
    )


def test_exact_template_and_frozen_capability(inputs):
    kwargs, _, _ = inputs
    data = TEMPLATE.read_bytes()
    assert (
        data
        == (
            json.dumps(
                generator.generate_mission_first(
                    mode="sim",
                    world=generator.WORLD,
                    image=generator.IMAGE,
                    profile_path=demo.PROFILE,
                ),
                ensure_ascii=False,
                indent=2,
            )
            + "\n"
        ).encode()
    )
    package, bounds, state = demo.load_assumed_sim(TEMPLATE, **kwargs)
    policy = state["mission_first_policy"]
    assert policy.profile_id == PROFILE
    assert policy.policy.continue_gaps == frozenset(
        {
            Code.ENERGY_UNKNOWN,
            Code.TIME_UNKNOWN,
            Code.TERRAIN_UNKNOWN,
            Code.OBSTACLE_UNKNOWN,
            Code.LANDING_SURVEY_UNKNOWN,
            Code.SOFT_AGL,
        }
    )
    assert policy.template_sha256 == state["sha256"] == generator.MISSION_FIRST_TEMPLATE_SHA256
    assert hashlib.sha256(data).hexdigest() == policy.template_sha256
    assert (policy.base_mission_sha256, policy.scope_sha256) == (
        kwargs["base_digest"],
        kwargs["scope"],
    )
    assert (policy.world_sha256, policy.dem_sha256) == (generator.WORLD_SHA, generator.DEM_SHA)
    assert (policy.airframe_profile_sha256, policy.image_id) == (
        generator.PROFILE_SHA,
        generator.IMAGE_ID,
    )
    assert policy.site_bounds_sha256 == demo.canonical_sha256(
        demo.read_object(kwargs["site_bounds_path"])
    )
    assert len(policy.run_nonce) == 64
    with pytest.raises(FrozenInstanceError):
        policy.run_nonce = "replay"
    with pytest.raises(ValueError, match="must be issued"):
        replace(policy, scope_sha256="a" * 64)
    with pytest.raises(ValueError, match="must be issued"):
        demo.SITLMissionFirstPolicy(**asdict(policy))
    _, _, again = demo.load_assumed_sim(TEMPLATE, **kwargs)
    assert again["mission_first_policy"].run_nonce != policy.run_nonce
    legacy, legacy_bounds, legacy_state = demo.load_assumed_sim(
        LEGACY,
        **{
            **kwargs,
            "mission_first_profile": None,
            "site_bounds": demo.read_object(kwargs["site_bounds_path"]),
        },
    )
    assert package == legacy and bounds == legacy_bounds
    assert "mission_first_policy" not in legacy_state
    assert "mission_first" not in json.dumps(package.document)


@pytest.mark.parametrize("mode", ["flight", "real", "hil", "live", None, "SIM"])
def test_runner_rejects_every_non_sim_mode(inputs, mode):
    kwargs, _, _ = inputs
    with pytest.raises(ValueError, match="explicit sim mode"):
        demo.load_assumed_sim(
            TEMPLATE, **{**kwargs, "package": replace(kwargs["package"], mode=mode)}
        )


@pytest.mark.parametrize(
    "options",
    [
        {"allow_assumed_sim": False},
        {"allow_assumed_sim": 1},
        {"flight_mode": True},
        {"require_signature": True},
        {"key": b""},
        {"key": b"x" * 32},
        {"key_path": ""},
        {"key_path": "/not/read"},
        {"operator_key_path": ""},
        {"operator_key_path": "/not/read"},
        {"mode": "flight"},
        {"mode": "real"},
        {"mode": "hil"},
        {"mode": "live"},
        {"mode": None},
        {"mode": "SIM"},
    ],
)
def test_package_isolation(inputs, options):
    kwargs, _, _ = inputs
    package = kwargs["package"]
    with pytest.raises(ValueError, match="authorized.*SITL"):
        load_mission_package(
            package.document,
            **{
                "mode": "sim",
                "allow_assumed_sim": True,
                "assumed_sim_corridor": package.assumed_sim_corridor,
                "assumed_sim_max_distance_m": package.assumed_sim_max_distance_m,
                **options,
            },
        )


def test_signed_document_and_document_policy_injection(inputs):
    kwargs, _, _ = inputs
    package = kwargs["package"]
    key = b"x" * 32
    signed = sign_document(package.document, key)
    with pytest.raises(ValueError, match="unsigned SITL"):
        load_mission_package(
            signed,
            mode="sim",
            allow_assumed_sim=True,
            assumed_sim_corridor=package.assumed_sim_corridor,
            assumed_sim_max_distance_m=package.assumed_sim_max_distance_m,
        )
    with pytest.raises(ValueError, match="unsigned SITL"):
        demo.load_assumed_sim(TEMPLATE, **{**kwargs, "package": replace(package, document=signed)})
    injection = demo.read_object(TEMPLATE)["mission_first"]
    for section in (None, "x1_planning", "x1_live_evidence"):
        document = deepcopy(package.document)
        target = document if section is None else document.setdefault(section, {})
        target["mission_first"] = injection
        with pytest.raises(ValueError):
            load_mission_package(
                document,
                mode="sim",
                allow_assumed_sim=True,
                assumed_sim_corridor=package.assumed_sim_corridor,
                assumed_sim_max_distance_m=package.assumed_sim_max_distance_m,
            )
    with pytest.raises(TypeError, match="mission_first_policy"):
        load_mission_package(package.document, mode="sim", mission_first_policy=injection)


@pytest.mark.parametrize(
    "change",
    [
        "top-extra",
        "top-missing",
        "top-duplicate",
        "policy-extra",
        "policy-missing",
        "policy-duplicate",
        "version",
        "profile",
        "gap-order",
        "gap-type",
        "gap-value",
        "justification",
        "format",
    ],
)
def test_mutations_fail_in_preflight_and_loader(inputs, tmp_path, change):
    kwargs, _, _ = inputs
    text = TEMPLATE.read_text(encoding="utf-8")
    document = json.loads(text)
    policy = document["mission_first"]
    if change == "top-duplicate":
        text = text.replace('"mission_first": {', '"mission_first": {}, "mission_first": {')
    elif change == "policy-duplicate":
        text = text.replace('"profile_id":', '"profile_id": "fake", "profile_id":')
    elif change == "format":
        text += "\n"  # Identical canonical JSON, wrong full-file SHA.
    else:
        if change == "top-extra":
            document["extra"] = True
        elif change == "top-missing":
            del document["assumed_sim_corridor_justification"]
        elif change == "policy-extra":
            policy["vertex_pad_extra_m"] = 0
        elif change == "policy-missing":
            del policy["scope"]
        elif change == "version":
            policy["schema"] = "x1.mission-first.v2"
        elif change == "profile":
            policy["profile_id"] += "-other"
        elif change == "gap-order":
            policy["continue_gaps"].reverse()
        elif change == "gap-type":
            policy["continue_gaps"] = "mf_soft_agl"
        elif change == "gap-value":
            policy["continue_gaps"][-1] = "current_fw_airspeed_limit"
        else:
            document["dem_error_m"]["justification"] += "."
        text = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    path = tmp_path / "mutated.json"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError):
        demo.verified_assumed_corridor(path, mission_first_profile=PROFILE)
    with pytest.raises(ValueError):
        demo.load_assumed_sim(path, **kwargs)


@pytest.mark.parametrize(
    "change",
    [
        "disabled",
        "no-option",
        "wrong-option",
        "legacy-template",
        "replayed-scope",
        "base-digest",
        "package",
        "route",
        "faults",
        "world",
        "world-sha",
        "dem",
        "profile-file",
        "image-ref",
        "image-id",
        "transport",
        "attached",
        "onboard",
        "runtime",
        "runtime-content",
        "site-scope",
        "site-extra",
        "site-missing",
        "fake-site-dict",
        "no-corridor",
        "fake-package",
    ],
)
def test_host_replay_transport_and_preflight_fail_closed(inputs, monkeypatch, tmp_path, change):
    kwargs, _, _ = inputs
    collection, package, site = (kwargs[k] for k in ("collector_plan", "package", "site"))
    path = TEMPLATE
    if change == "disabled":
        kwargs["allow_assumed_sim"] = False
    elif change == "no-option":
        kwargs["mission_first_profile"] = None
    elif change == "wrong-option":
        kwargs["mission_first_profile"] = PROFILE + "-other"
    elif change == "legacy-template":
        path = LEGACY
    elif change == "replayed-scope":
        kwargs["scope"] = generator.SCOPES["target_found"]
    elif change == "base-digest":
        kwargs["base_digest"] = generator.BASE_SHA
    elif change == "package":
        kwargs["package"] = replace(
            package, document={**package.document, "task_text": "Different task"}
        )
    elif change == "route":
        kwargs["steps"] = kwargs["steps"][:-1]
    elif change == "faults":
        kwargs["faults"] = (SimpleNamespace(kind="nominal"),) * 2
    elif change == "world":
        site.scenario_id += "_other"
    elif change == "world-sha":
        site.world_sha256 = "0" * 64
    elif change == "dem":
        site.terrain = SimpleNamespace(source_sha256="0" * 64)
    elif change == "profile-file":
        changed = tmp_path / "profile.json"
        changed.write_bytes(demo.PROFILE.read_bytes() + b"\n")
        monkeypatch.setattr(demo, "PROFILE", changed)
    elif change == "image-ref":
        kwargs["collector_plan"] = replace(collection, image="other")
    elif change == "image-id":
        monkeypatch.setattr(x1_resume, "image_check", lambda _: "sha256:" + "0" * 64)
    elif change == "transport":
        kwargs["collector_plan"] = SimpleNamespace(**asdict(collection), transport="hardware")
    elif change == "attached":
        kwargs["collector_plan"] = replace(collection, attach_container="other")
    elif change == "onboard":
        kwargs["collector_plan"] = replace(collection, onboard_config="onboard.json")
    elif change == "runtime":
        kwargs["collector_plan"] = replace(collection, runtime=str(tmp_path / "runtime.json"))
    elif change == "runtime-content":
        runtime = tmp_path / "runtime.json"
        runtime.write_bytes(Path(collection.runtime).read_bytes() + b"\n")
        monkeypatch.setattr(
            collector, "_scenario_channels", lambda _: (runtime, Path(collection.truth))
        )
        kwargs["collector_plan"] = replace(collection, runtime=str(runtime))
    elif change in {"site-scope", "site-extra", "site-missing"}:
        bounds = demo.read_object(kwargs["site_bounds_path"])
        if change == "site-scope":
            bounds["scope_sha256"] = generator.SCOPES["target_found"]
        elif change == "site-extra":
            bounds["extra"] = True
        else:
            del bounds["obstacles"]
        kwargs["site_bounds_path"].write_text(json.dumps(bounds), encoding="utf-8")
    elif change == "fake-site-dict":
        kwargs["site_bounds"] = demo.read_object(kwargs.pop("site_bounds_path"))
    elif change == "no-corridor":
        kwargs["package"] = replace(package, assumed_sim_corridor=None)
    else:
        kwargs["package"] = SimpleNamespace(**vars(package))
    with pytest.raises(ValueError):
        demo.load_assumed_sim(path, **kwargs)


def test_unverified_site_file_cannot_issue_policy(inputs, monkeypatch):
    kwargs, _, _ = inputs
    monkeypatch.setattr(x1_site_evidence, "verify_site_bounds", VERIFY_SITE_BOUNDS)
    with pytest.raises(ValueError, match="cannot verify Iowa site bounds"):
        demo.load_assumed_sim(TEMPLATE, **kwargs)


def test_runner_preflight_does_not_issue_and_live_handoff_does(inputs, tmp_path, monkeypatch):
    kwargs, wire, lowered = inputs
    monkeypatch.setattr(demo, "load_site", lambda *_: kwargs["site"])
    monkeypatch.setattr(
        demo,
        "prepare",
        lambda *_, **__: (
            kwargs["collector_plan"],
            lowered.steps,
            {},
            {"observed_margins": {}, "corridor_lowering": lowered},
        ),
    )
    args = dict(
        sentence=suite.CORRIDOR_DOGLEG_SENTENCE,
        world=suite.SITE,
        scenario=SCENARIO,
        mission_package=demo.ROOT / suite.CORRIDOR_DOGLEG_PACKAGE,
        slot=7,
        assumed_sim_bounds=TEMPLATE,
        mission_first_profile=PROFILE,
        decision_cadence_s=10,
        decision_port=9999,
        generate_live_evidence=True,
    )

    def post(*_):
        return json.dumps(wire)

    def never_launch(*_):
        pytest.fail("preflight reached launch")

    def unexpected_inspect(*_):
        pytest.fail("preflight tried to issue a capability")

    with monkeypatch.context() as guard:
        guard.setattr(x1_resume, "image_check", unexpected_inspect)
        dry = tmp_path / "preflight"
        assert (
            demo.run(
                SimpleNamespace(**args, output=dry, plan_only=True), post=post, launch=never_launch
            )
            == 0
        )
        result = demo.read_object(dry / "result.json")
        assert result["flight"]["status"] == "plan_only"
        assert "mission_first_profile" not in result["contingency_scenario"]

    def stop_at_launch(_args, _collector, _steps, mission, result):
        issued = mission["assumed_sim"]["mission_first_policy"]
        assert type(issued) is demo.SITLMissionFirstPolicy
        assert "mission_first" not in json.dumps(mission["scenario_package"].document)
        assert result["contingency_scenario"]["mission_first_profile"] == PROFILE
        raise RuntimeError("CPU fixture stopped before SITL launch")

    live = tmp_path / "live"
    assert (
        demo.run(
            SimpleNamespace(
                **args,
                output=live,
                plan_only=False,
                live_evidence_bounds=kwargs["site_bounds_path"],
            ),
            post=post,
            launch=stop_at_launch,
        )
        == 1
    )
    assert demo.read_object(live / "result.json")["flight"]["reason"] == (
        "CPU fixture stopped before SITL launch"
    )


@pytest.mark.parametrize("lost", ["path", "file", "row"])
def test_required_log_loss_makes_runner_fail(inputs, tmp_path, monkeypatch, lost):
    kwargs, wire, lowered = inputs
    monkeypatch.setattr(demo, "load_site", lambda *_: kwargs["site"])
    monkeypatch.setattr(
        demo,
        "prepare",
        lambda *_, **__: (
            kwargs["collector_plan"],
            lowered.steps,
            {},
            {"observed_margins": {}, "corridor_lowering": lowered},
        ),
    )
    args = dict(
        sentence=suite.CORRIDOR_DOGLEG_SENTENCE,
        world=suite.SITE,
        scenario=SCENARIO,
        mission_package=demo.ROOT / suite.CORRIDOR_DOGLEG_PACKAGE,
        slot=7,
        assumed_sim_bounds=TEMPLATE,
        mission_first_profile=PROFILE,
        decision_cadence_s=10,
        decision_port=9999,
        generate_live_evidence=True,
    )

    def post(*_):
        return json.dumps(wire)

    def launch(run_args, *_unused):
        record = _unused[-1]
        episode = run_args.output / "episode"
        episode.mkdir()
        (episode / "episode.json").write_text("{}", encoding="utf-8")
        if lost != "path":
            events = run_args.output / "mission-first-events.jsonl"
            record["contingency_scenario"]["mission_first_events_path"] = str(events)
            if lost == "row":
                events.write_text("", encoding="utf-8")
                (episode / "mavlink.jsonl").write_text(json.dumps({
                    "message_type": "scenario_decision_receipt", "run_id": "run", "request_id": "only-ticket",
                    "action": "continue",
                }) + "\n", encoding="utf-8")
        return episode

    output = tmp_path / "live"
    assert demo.run(SimpleNamespace(**args, output=output, plan_only=False,
                                    live_evidence_bounds=kwargs["site_bounds_path"]), post=post, launch=launch) == 1
    flight = demo.read_object(output / "result.json")["flight"]
    assert flight["status"] == "error" and "mission-first" in flight["reason"]


def test_mission_first_ast_allowlist():
    symbols = {
        "SITLMissionFirstPolicy",
        "_MISSION_FIRST_SEAL",
        "_verify_mission_first_transport",
        "generate_mission_first",
        "mission_first_policy_section",
        "mission_first_profile",
        "MISSION_FIRST_FLAG",
        "MISSION_FIRST_PROFILE_ID",
        "MISSION_FIRST_TEMPLATE_SHA256",
        "--mission-first-profile",
        "mission-first",
        "mission_first",
        "mission_first_policy",
        "x1_mission_first",
    }
    actual = set()
    constructors = set()
    for directory in ("scripts", "src", "deploy"):
        for path in (demo.ROOT / directory).rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            if not any(token in text for token in symbols):
                continue
            nodes = list(ast.walk(ast.parse(text)))
            references = {
                name
                for node in nodes
                for name in (
                    getattr(node, "name", None),
                    getattr(node, "module", None),
                    getattr(node, "id", None),
                    getattr(node, "attr", None),
                    getattr(node, "arg", None),
                    getattr(node, "value", None),
                )
                if isinstance(name, str)
            }
            if any(ref.split(".")[-1] in symbols for ref in references):
                actual.add(path.relative_to(demo.ROOT).as_posix())
            for target in (node for node in nodes if isinstance(node, ast.FunctionDef)):
                if any(
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Name)
                    and call.func.id == "SITLMissionFirstPolicy"
                    for call in ast.walk(target)
                ):
                    constructors.add((path.relative_to(demo.ROOT).as_posix(), target.name))
    assert actual == {
        "scripts/run_x1_autonomy_demo.py",
        "scripts/generate_x1_assumed_sim_bounds.py",
        # Suite and reporting tools observe or select the existing SITL opt-in.
        "scripts/run_x1_closed_loop_suite.py",
        "scripts/x1_closed_loop_harvest.py",
        "scripts/x1_gate_trend.py",
        "scripts/x1_mission_first_audit.py",
        "scripts/x1_model_gate.py",
        "scripts/x1_propulsion_lowpad.py",  # CPU preflight, no issuer
        "src/multidetect/autonomy/mission_package.py",
        "src/multidetect/autonomy/x1_contingency_executor.py",
        "src/multidetect/autonomy/x1_sitl_policy.py",
        "src/multidetect/sim_teacher/x1_scenario_decision.py",
        # Offline, pure oracle evidence; no executor or SITL capabilities.
        "scripts/build_x1_flight_loop_sft.py",
        "src/multidetect/autonomy/x1_visible_evidence.py",
        "src/multidetect/autonomy/x1_visible_battery.py",
        "src/multidetect/autonomy/x1_visible_calibration.py",
        "src/multidetect/autonomy/x1_visible_recovery.py",
        "src/multidetect/autonomy/x1_visible_flight.py",
        "src/multidetect/autonomy/x1_retask_menu.py",  # pure recipe menu, no capability
        # Evidence producers and explicitly allowed SITL admission consumers.
        "src/multidetect/autonomy/x1_motion_proof.py",
        "src/multidetect/sim_teacher/x1_live_clearance.py",
        "src/multidetect/sim_teacher/x1_visible_paths.py",
        "src/multidetect/sim_teacher/x1_mc_propulsion.py",  # readback adapter, no issuer
        "src/multidetect/sim_teacher/x1_mc_stress.py",  # scoped MC evidence only
        "src/multidetect/sim_teacher/x1_visible_retask.py",  # scoped retask preview producer
        "src/multidetect/sim_teacher/x1_scenario.py",
    }
    assert constructors == {("scripts/run_x1_autonomy_demo.py", "load_assumed_sim")}
