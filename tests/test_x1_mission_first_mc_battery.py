"""CPU-only regressions for the independent event-only MC battery scope."""

from dataclasses import replace
from hashlib import sha256
import json
from copy import deepcopy
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from multidetect.autonomy.mission_security import sign_document
from multidetect.autonomy.x1_sitl_policy import MC_SHORT_RETURN_ALTITUDE_AGL_M
from scripts import collect_sim_teacher_episodes as collector
from scripts import run_x1_autonomy_demo as demo
from scripts import run_x1_closed_loop_suite as suite
from scripts.realworld import x1_resume

A = demo.assumptions
PROFILE = A.MC_BATTERY_PROFILE_ID
TEMPLATE = demo.ROOT / A.MC_BATTERY_TEMPLATE
SCHEDULE = demo.ROOT / A.MC_BATTERY_SCHEDULE
WIRE = dict(goal='Visit the yard and return home', plan_version=1, report=[], steps=[
    dict(id='t', on_fail='r', on_success='w', params={'altitude_agl_m': 85}, skill='vtol_takeoff'),
    dict(id='w', on_fail='r', on_success='r', params={'altitude_agl_m': 85, 'target_ref': 'poi:yard'},
         skill='x1_mc_reposition'),
    dict(id='r', on_fail=None, on_success=None, params={}, skill='return_home'),
])


def plan_wire(profile):
    wire = deepcopy(WIRE)
    if profile in A.MC_SHORT_RETURN_PROFILES:
        for step in wire["steps"][:2]:
            step["params"]["altitude_agl_m"] = MC_SHORT_RETURN_ALTITUDE_AGL_M
    return wire


def test_same_frame_battery_interval_is_scoped_to_mc():
    mavlink = SimpleNamespace(MAVLINK_MSG_ID_BATTERY_STATUS=147, MAVLINK_MSG_ID_WIND_COV=231)
    assert collector._x1_scenario_message_intervals(mavlink, mc_battery=True) == (
        (147, 100_000), (231, 200_000),
    )
    assert collector._x1_scenario_message_intervals(mavlink, mc_battery=False) == (
        (147, 200_000), (231, 200_000),
    )


def test_bytes_regenerated_and_legacy_unchanged():
    variants = (
        (A.generate_mission_first_mc_battery, A.MC_BATTERY_TEMPLATE,
         '81c0f7ce10674bec74570ac2ada7caea2e63641d25e34ce2b9229892670bf985'),
        (A.generate_mission_first, 'configs/simulation/x1-assumed-sim-bounds-iowa-corridor-mission-first.json',
         '57de0cfa31c179a9189210c1919d3369cbec8a6e7bcfe0bbc4336522c774e77a'),
        (A.generate_corridor, suite.CORRIDOR_BOUNDS,
         '31778b380c48868f51c67f6da987f8bae3f82674403a760937d50a238240e9d1'),
        (A.generate, suite.ASSUMED,
         '676009a41fcfd43ffe10db2971b2afb64a0bb7a08a9138903a739c08e4167cfe'),
        (A.generate_long_range, suite.LONG_RANGE_BOUNDS,
         '6b7d4e7394e20133082863a53830e188bb672c2ab155ba7b5e68795951277633'),
    )
    for generator, path, expected_sha in variants:
        raw = generator(mode='sim', world=A.WORLD, image=A.IMAGE, profile_path=demo.PROFILE)
        data = (json.dumps(raw, ensure_ascii=False, indent=2) + '\n').encode()
        assert data == (demo.ROOT / path).read_bytes()
        assert sha256(data).hexdigest() == expected_sha
    demo.verified_assumed_mc_battery(TEMPLATE, mission_first_profile=PROFILE)


@pytest.mark.parametrize('mutation', ['extra', 'missing', 'nested', 'whitespace', 'duplicate', 'wrong_profile'])
def test_mc_template_fails_closed(tmp_path, mutation):
    raw = demo.read_object(TEMPLATE)
    if mutation == 'extra':
        raw['new'] = True
    elif mutation == 'missing':
        del raw['mc_battery']
    elif mutation == 'nested':
        raw['mc_battery']['seed'] += 1
    text = json.dumps(raw, ensure_ascii=False, indent=2) + '\n'
    if mutation == 'whitespace':
        text += '\n'
    elif mutation == 'duplicate':
        text = '{"basis":"ASSUMED_SIM",' + text[1:]
    path = tmp_path / 'template.json'
    path.write_text(text, encoding='utf-8')
    with pytest.raises(ValueError):
        demo.verified_assumed_mc_battery(
            TEMPLATE if mutation == 'wrong_profile' else path,
            mission_first_profile=A.MISSION_FIRST_PROFILE_ID if mutation == 'wrong_profile' else PROFILE,
        )


@pytest.fixture
def inputs(tmp_path, monkeypatch, request):
    profile = getattr(request, "param", PROFILE)
    scope = A.MC_BATTERY_SCOPES[profile]
    root = os.environ.get('MULTIDETECT_RTF_WORLD_ROOT')
    if not root or not (Path(root) / 'rw_farm_iowa_w6km__clear_noon.sdf').is_file():
        pytest.skip('needs MULTIDETECT_RTF_WORLD_ROOT (inside the repo) holding the generated Iowa SDF')
    scenario = demo.ROOT / suite.SCENARIO
    runtime, _ = collector._scenario_channels(scenario)
    if collector.scenario_world_path(runtime) is None:
        # The generated Iowa SDF is external; on portable CPU runners stub only
        # its bytes. The scenario pair, sidecar, DEM and route are real.
        world = tmp_path / 'iowa.sdf'
        world.write_bytes(b'CPU world fixture; not a simulator input')
        monkeypatch.setattr(collector, 'scenario_world_path', lambda _: world)
        file_digest = demo.hashlib.file_digest
        monkeypatch.setattr(demo.hashlib, 'file_digest', lambda f, kind:
                            SimpleNamespace(hexdigest=lambda: A.WORLD_SHA)
                            if Path(f.name) == world else file_digest(f, kind))
        schedule_sha = demo.schedule_sha256
        monkeypatch.setattr(demo, 'schedule_sha256', lambda path:
                            A.WORLD_SHA if path == world else schedule_sha(path))
    monkeypatch.setenv('MULTIDETECT_PX4_PROFILE', 'pinned')
    monkeypatch.setattr(x1_resume, 'image_check', lambda _: A.IMAGE_ID)
    bounds = tmp_path / 'iowa.site-bounds.json'
    bounds.write_text(json.dumps(dict(
        scope_sha256=scope.motion_sha256, base_mission_sha256=scope.base_sha256,
        dem_sha256=A.DEM_SHA, obstacles=[], obstacle_coverage=[-1800, 1800, -1500, 1500, 200, 600],
    )))
    bounds_env = {
        A.MC_SHORT_RETURN_PROFILE: 'X1_SHORT_RETURN_CPU_SITE_BOUNDS',
        A.MC_SHORT_RETURN_EARLY_PROFILE: 'X1_SHORT_EARLY_CPU_SITE_BOUNDS',
        A.MC_INSIDE_RETURN_PROFILE: 'X1_INSIDE_CPU_SITE_BOUNDS',
    }.get(profile)
    reviewed_bounds = os.environ.get(bounds_env) if bounds_env else None
    if reviewed_bounds:
        bounds = Path(reviewed_bounds)
    else:
        # The portable CPU fixture verifies the rest of the sealed input with empty geometry.
        monkeypatch.setattr(demo.x1_site_evidence, 'verify_site_bounds',
                            lambda path, **_: demo.read_object(path))
    package = demo.ROOT / scope.package
    args = SimpleNamespace(output=tmp_path / 'demo', world=suite.SITE, scenario=scenario,
                           sentence=(A.MC_SHORT_RETURN_SENTENCE if profile in A.MC_SHORT_RETURN_PROFILES
                                     else A.MC_BATTERY_SENTENCE), plan_only=False, slot=7,
                           mission_package=package, mission_first_profile=profile,
                           assumed_sim_bounds=demo.ROOT / scope.template, live_evidence_bounds=bounds,
                           contingency_scenario=demo.ROOT / scope.schedule, inject_fault=['battery_drop'],
                           decision_wire_v2=True, decision_session_wire_version=2, decision_port=1234,
                           decision_cadence_s=0, generate_live_evidence=True, perception_tools=True)
    return args


@pytest.mark.parametrize("inputs", A.MC_BATTERY_SCOPES, indirect=True)
def test_actual_demo_reaches_mock_collector_with_sealed_event_scope(inputs, monkeypatch):
    args = inputs
    executed = []
    monkeypatch.setattr(demo, 'llama_decisions', lambda *_, **__: SimpleNamespace(x1_wire_version=2))
    finish = 'CPU boundary reached, SITL not started'

    def stop(args, collection, steps, mission, record):
        assert collection.seed == A.MC_BATTERY_SEED and collection.px4_profile == "pinned"
        assert collection.attach_container is None and collection.onboard_config is None
        assumed = mission['assumed_sim']
        cap = assumed['mission_first_policy']
        scope = A.MC_BATTERY_SCOPES[args.mission_first_profile]
        assert cap.template_sha256 == scope.template_sha256
        assert cap.scope_sha256 == scope.motion_sha256
        assert cap.base_mission_sha256 == scope.base_sha256
        assert demo.matches_package(cap, mission['scenario_package'])
        assert len(steps) == 4  # takeoff, MC waypoint and return, vertical landing
        scenario = demo.make_scenario(args, mission, steps, record)
        assert scenario.faults == demo.load_schedule(args.contingency_scenario, ['battery_drop'])
        tick = scenario.make_decision(None, lambda _: None, 'cpu-boundary', (1, 1))
        assert tick.executor.visible_wire_enabled
        assert scenario.motion_evidence.suffixes == {}
        assert set(scenario.motion_evidence.native_returns) == {0, 1}
        assert set(scenario.motion_evidence.native_landings) == {0, 1}
        for bound in scenario.motion_evidence.native_returns.values():
            assert bound.legs[0].end == pytest.approx(scenario.motion_evidence.builder.home_arrival)
        executed.append(True)
        raise RuntimeError(finish)

    assert demo.run(args, post=lambda *_: json.dumps(plan_wire(args.mission_first_profile)), launch=stop) == 1
    assert executed
    result = demo.read_object(args.output / 'result.json')
    assert result['validator']['verdict'] == 'accepted'
    assert result['flight']['reason'] == finish
    meta = result['contingency_scenario']
    assert meta['basis'] == 'ASSUMED_SIM'
    assert meta['mission_first_profile'] == args.mission_first_profile
    assert meta['visible_evidence_gaps']['distance_error_m'] is None
    assert meta['visible_evidence_gaps']['pad_contact'] is None


@pytest.mark.parametrize('invalid', ['schedule-bytes', 'other-faults', 'other-package', 'wrong-route',
                                     'v1', 'cadence', 'other-seed', 'attach', 'onboard', 'params',
                                     'runtime', 'wrong-image', 'wrong-dem', 'wrong-home', 'px4-main'])
def test_demo_scope_never_reaches_collector(inputs, tmp_path, monkeypatch, invalid):
    args = inputs
    wire = json.loads(json.dumps(WIRE))
    if invalid == 'schedule-bytes':
        args.contingency_scenario = tmp_path / 'schedule.json'
        args.contingency_scenario.write_bytes(SCHEDULE.read_bytes() + b'\n')
    elif invalid == 'other-faults':
        args.contingency_scenario = demo.ROOT / 'configs/simulation/x1-native-handoff-faults-v1.json'
        args.inject_fault = ['link_loss']
    elif invalid == 'other-package':
        args.mission_package = demo.ROOT / suite.CORRIDOR_DOGLEG_PACKAGE
    elif invalid == 'wrong-route':
        wire['steps'][1]['params']['target_ref'] = 'poi:other'
    elif invalid == 'v1':
        args.decision_wire_v2 = False
    elif invalid == 'cadence':
        args.decision_cadence_s = 1
    elif invalid == 'px4-main':
        monkeypatch.setenv('MULTIDETECT_PX4_PROFILE', 'main')
    elif invalid == 'wrong-image':
        monkeypatch.setattr(x1_resume, 'image_check', lambda _: 'sha256:' + '0' * 64)
    elif invalid == 'wrong-dem':
        load = demo.load_site
        monkeypatch.setattr(demo, 'load_site', lambda *a: replace(load(*a), dem_path=SCHEDULE))
    elif invalid == 'wrong-home':
        read = demo.load_assumed_sim

        def load(path, **kw):
            # Change the observed datum only after the canonical plan has been lowered.
            site = kw['site']
            altered = SimpleNamespace(source_sha256=A.DEM_SHA,
                                      sample_local=lambda *_: SimpleNamespace(elevation_m=0))
            return read(path, **{**kw, 'site': replace(site, terrain=altered)})

        monkeypatch.setattr(demo, 'load_assumed_sim', load)
    elif invalid in {'other-seed', 'attach', 'onboard', 'params', 'runtime'}:
        original = demo.prepare
        overrides = dict(other_seed={'seed': 91001}, attach={'attach_container': 'external'},
                         onboard={'onboard_config': 'external.json'}, params={'extra_sim_params': ('RTL_TYPE=2',)},
                         runtime={'runtime': str(SCHEDULE)})[invalid.replace('-', '_')]

        def prepare(*a, **k):
            c, *remaining = original(*a, **k)
            return (replace(c, **overrides), *remaining)

        monkeypatch.setattr(demo, 'prepare', prepare)
    assert demo.run(args, post=lambda *_: json.dumps(wire),
                    launch=lambda *_: pytest.fail(f'{invalid}: collector reached')) == 1
    verdict = demo.read_object(args.output / 'result.json')['validator']
    assert verdict['verdict'] == 'rejected'
    if invalid in {'wrong-image', 'wrong-dem', 'wrong-home', 'other-seed', 'attach', 'onboard', 'params', 'runtime', 'px4-main'}:
        expected = {'wrong-image': 'immutable SITL image', 'wrong-home': 'home survey datum',
                    'runtime': 'runtime or transport mismatch'}.get(invalid, 'seed or parameter overrides')
        assert expected in verdict['reason']


@pytest.mark.parametrize('mode', ['flight', 'real', 'hil', 'live', 'SIM'])
def test_generator_rejects_non_sitl(mode):
    with pytest.raises(ValueError, match='explicit sim mode'):
        A.generate_mission_first_mc_battery(mode=mode, world=A.WORLD, image=A.IMAGE, profile_path=demo.PROFILE)


@pytest.fixture
def issuance(inputs, monkeypatch):
    calls = []
    read = demo.load_assumed_sim

    def bind(path, **kw):
        calls.append(kw)
        return read(path, **kw)

    monkeypatch.setattr(demo, 'load_assumed_sim', bind)
    assert demo.run(inputs, post=lambda *_: json.dumps(plan_wire(inputs.mission_first_profile)),
                    launch=lambda *_: (_ for _ in ()).throw(RuntimeError('CPU boundary'))) == 1
    kw, = calls
    return read, kw


@pytest.mark.parametrize('invalid', ['flight', 'real', 'hil', 'signed', 'no-opt-in', 'scope',
                                     'different-fault-spec', 'wrong-world', 'site-bounds-hash'])
def test_sealed_issuance_isolation(issuance, invalid):
    read, kw = issuance
    package = kw['package']
    if invalid in {'flight', 'real', 'hil'}:
        kw['package'] = replace(package, mode=invalid)
    elif invalid == 'signed':
        kw['package'] = replace(package, document=sign_document(package.document, b'x' * 32))
    elif invalid == 'no-opt-in':
        kw['allow_assumed_sim'] = False
    elif invalid == 'scope':
        kw['scope'] = '0' * 64
    elif invalid == 'different-fault-spec':
        kw['faults'] = (replace(kw['faults'][0], values={'pct': 18}),)
        # Even a matching recomputed motion digest cannot authorize another FaultSpec.
        with pytest.raises(ValueError, match='fault schedule mismatch'):
            demo._verify_mc_battery_inputs(kw['site'], kw['collector_plan'], kw['faults'],
                                           schedule_path=kw['schedule_path'])
    elif invalid == 'wrong-world':
        kw['site'] = replace(kw['site'], world_sha256='0' * 64)
    elif invalid == 'site-bounds-hash':
        path = kw['site_bounds_path']
        bounds = demo.read_object(path)
        bounds['base_mission_sha256'] = '0' * 64
        path.write_text(json.dumps(bounds))
    with pytest.raises(ValueError):
        read(TEMPLATE, **kw)


NEW_PROFILES = tuple(profile for profile in A.MC_BATTERY_SCOPES if profile != PROFILE)


@pytest.mark.parametrize('profile', NEW_PROFILES)
def test_variant_template_byte_pin_and_scope_isolation(profile, tmp_path):
    scope = A.MC_BATTERY_SCOPES[profile]
    path = demo.ROOT / scope.template
    raw = A.generate_mission_first_mc_battery(mode='sim', world=A.WORLD, image=A.IMAGE,
                                              profile_path=demo.PROFILE, profile_id=profile)
    data = (json.dumps(raw, ensure_ascii=False, indent=2) + '\n').encode()
    assert path.read_bytes() == data and sha256(data).hexdigest() == scope.template_sha256
    assert sha256((demo.ROOT / scope.package).read_bytes()).hexdigest() == scope.package_sha256
    schedule = demo.ROOT / scope.schedule
    assert sha256(schedule.read_bytes()).hexdigest() == scope.schedule_sha256
    fault, = demo.load_schedule(schedule, ['battery_drop'])
    assert fault.values['pct'] == A.MC_BATTERY_FAULT_PCT[profile]
    assert (fault.at_ms, fault.end_ms) == (scope.at_ms, scope.at_ms + scope.duration_ms)
    assert A.MC_BATTERY_CASE_PROFILES[scope.case_id] == profile
    assert raw['scope']['base_mission_sha256'] == scope.base_sha256
    assert raw['scope']['scenarios'] == {scope.case_id: scope.motion_sha256}
    assert raw['mc_battery']['seed'] == 91000
    assert raw['scope']['image_id'] == A.IMAGE_ID
    assert raw['scope']['world_sha256'] == A.WORLD_SHA and raw['scope']['dem_sha256'] == A.DEM_SHA
    assert raw['mc_battery']['schedule_sha256'] == scope.schedule_sha256
    assert raw['battery']['value']['fault_floor_pct'] == A.MC_BATTERY_FAULT_PCT[profile]
    demo.verified_assumed_mc_battery(path, mission_first_profile=profile)
    for other, other_scope in A.MC_BATTERY_SCOPES.items():
        if other != profile:
            with pytest.raises(ValueError):
                demo.verified_assumed_mc_battery(demo.ROOT / other_scope.template, mission_first_profile=profile)
            with pytest.raises(ValueError):
                demo.verified_assumed_mc_battery(path, mission_first_profile=other)
    changed = tmp_path / 'changed.json'
    mutations = (
        {**raw, 'extra': True},
        {key: val for key, val in raw.items() if key != 'mc_battery'},
        {**raw, 'mc_battery': {**raw['mc_battery'], 'seed': 91001}},
        {**raw, 'mission_first': {**raw['mission_first'], 'extra': True}},
    )
    for content in (*[json.dumps(doc).encode() for doc in mutations], data + b'\n'):
        changed.write_bytes(content)
        with pytest.raises(ValueError):
            demo.verified_assumed_mc_battery(changed, mission_first_profile=profile)


def test_low_twenty_follows_low_ten_and_keeps_control_pins():
    low10, low20 = (A.MC_BATTERY_SCOPES[f'x1-mission-first-mc-battery-low-{pct}-v1'] for pct in (10, 20))
    assert low10.template_sha256 == 'a7521073fe5bbd908b95821088bb97cebadacc483c438192fdcd07a4f12bbde8'
    assert low10.schedule_sha256 == '829b8db7f3539c913e4870ecbba33c53548108700937a0602bb09e24f527f069'
    assert low10.motion_sha256 == '9563027c1bd788fbb0df3bc7f7d5465723297c9ad9ad26b55d00dd6e6a7f10dc'
    assert low10.base_sha256 == low20.base_sha256 == '38e318b30c7ccba4219d2bba0a58b2ba52136b819e2c72149f55f1e03e01c0ac'
    assert low10.package_sha256 == low20.package_sha256 == '3bc1010c0700c5febf1af98febafac0c069e8a00fb000b52ad775970965b4756'
    schedule10, schedule20 = ((demo.ROOT / scope.schedule).read_bytes() for scope in (low10, low20))
    assert schedule20 == schedule10.replace(b'"pct": 10', b'"pct": 20')
    assert low20.motion_sha256 != low10.motion_sha256
    case10, case20 = suite.select_cases([low10.case_id, low20.case_id])
    assert case10.expected == ('hold',) and case20.expected == ('land-now',)


@pytest.mark.parametrize('inputs', NEW_PROFILES, indirect=True)
def test_variant_issuance_rejects_other_fault_tables_and_isolated_inputs(issuance, inputs):
    read, kw = issuance
    profile = inputs.mission_first_profile
    site, plan, path = kw['site'], kw['collector_plan'], kw['schedule_path']
    for other, scope in A.MC_BATTERY_SCOPES.items():
        if other != profile:
            other_path = demo.ROOT / scope.schedule
            other_faults = demo.load_schedule(other_path, ['battery_drop'])
            for candidate_path, faults in ((other_path, other_faults), (path, other_faults), (other_path, kw['faults'])):
                with pytest.raises(ValueError, match='fault schedule mismatch'):
                    demo._verify_mc_battery_inputs(site, plan, faults, schedule_path=candidate_path,
                                                   mission_first_profile=profile)
    for changes in ({'collector_plan': replace(plan, seed=91001)},
                    {'collector_plan': replace(plan, attach_container='other')},
                    {'site': replace(site, world_sha256='0' * 64)},
                    {'package': replace(kw['package'], mode='hil')},
                    {'allow_assumed_sim': False}):
        with pytest.raises(ValueError):
            read(inputs.assumed_sim_bounds, **{**kw, **changes})


def test_variant_fault_floor_readback_is_profile_scoped():
    from multidetect.autonomy.x1_visible_calibration import BatteryReadback

    for profile, expected in A.MC_BATTERY_FAULT_PCT.items():
        for actual in set(A.MC_BATTERY_FAULT_PCT.values()):
            readback = BatteryReadback(1, 'a' * 64, 1, actual, 6600, 4, 3.6, 4.05, True, True, True)
            if actual != expected:
                with pytest.raises(ValueError, match='unverified SITL battery'):
                    readback.model(fault_pct=expected)
            else:
                assert float(readback.model(fault_pct=expected)[1]) == actual / 100


def test_phase_factor_requires_a_matching_template_pin(tmp_path, monkeypatch):
    profile = A.MC_BATTERY_CASE_PROFILES['mc-battery-drop-return-40']
    scope = A.MC_BATTERY_SCOPES[profile]
    raw = A.generate_mission_first_mc_battery(mode='sim', world=A.WORLD, image=A.IMAGE,
                                              profile_path=demo.PROFILE, profile_id=profile,
                                              phase_safety_factor=2.5)
    path = tmp_path / 'custom-phase-caps.json'
    data = (json.dumps(raw, ensure_ascii=False, indent=2) + '\n').encode()
    path.write_bytes(data)
    assert raw['mc_phase_caps'] == {'profile_safety_factor': 2.5}
    with pytest.raises(ValueError, match='SHA-256 mismatch'):
        demo.verified_assumed_mc_battery(path, mission_first_profile=profile)
    monkeypatch.setattr(A, 'MC_BATTERY_SCOPES', {
        **A.MC_BATTERY_SCOPES, profile: replace(scope, template_sha256=sha256(data).hexdigest()),
    })
    demo.verified_assumed_mc_battery(path, mission_first_profile=profile)


def test_early_return_files_and_cross_scope_pins():
    from multidetect.sim_teacher.x1_sitl_electrical_counter import manifest_bytes

    early = A.MC_SHORT_RETURN_EARLY_PROFILE
    original = A.MC_SHORT_RETURN_PROFILE
    scope, short = (A.MC_BATTERY_SCOPES[p] for p in (early, original))
    assert (scope.at_ms, scope.duration_ms) == (5000, 890000)
    args, (case,) = suite.parse_args([
        '--list-cases', '--wire-v2', '--case', scope.case_id, '--fl17-cpu-decision',
    ])
    assert args.fl17_cpu_decision and case.opt_in
    assert (case.schedule, case.mission_package, case.sentence) == (
        scope.schedule, scope.package, A.MC_SHORT_RETURN_SENTENCE,
    )
    for field in ('case_id', 'template', 'template_sha256', 'package', 'package_sha256',
                  'schedule', 'schedule_sha256', 'base_sha256', 'motion_sha256'):
        assert getattr(scope, field) != getattr(short, field)
    assert not demo.matches_assumed_mc_battery_plan(
        scope=short.motion_sha256, base_digest=scope.base_sha256, mission_first_profile=early,
    )
    assert not demo.matches_assumed_mc_battery_plan(
        scope=scope.motion_sha256, base_digest=short.base_sha256, mission_first_profile=early,
    )
    opts = dict(mode='sim', world=A.WORLD, image=A.IMAGE, profile_path=demo.PROFILE)
    generated = A.generate_mission_first_mc_battery(**opts, profile_id=early)
    generated_bytes = (json.dumps(generated, ensure_ascii=False, indent=2) + '\n').encode()
    assert generated_bytes == (demo.ROOT / scope.template).read_bytes()
    demo.verified_assumed_mc_battery(demo.ROOT / scope.template, mission_first_profile=early)
    for profile in (original, A.MC_LONG_RETURN_PROFILE):
        with pytest.raises(ValueError):
            demo.verified_assumed_mc_battery(demo.ROOT / scope.template, mission_first_profile=profile)
    old = A.generate_mission_first_mc_battery(**opts, profile_id=original)
    assert generated['mc_continue_speed'] == old['mc_continue_speed']
    assert generated['native'] == old['native']
    assert generated['battery'] == old['battery']
    assert generated['px4_native_parameters'] == old['px4_native_parameters']
    path = demo.ROOT / 'configs/simulation/x1-sitl-electrical-counter-return-short-57-early.json'
    assert path.read_bytes() == manifest_bytes(A.generate_electrical_counter_bounds(**opts, profile_id=early))
    # Independently approved by the compute line (ASSUMED_SIM, SITL-only); the record is bound to the manifest digest.
    assert A.load_electrical_counter_bounds(path, profile_id=early).review_sha256 is not None
    with pytest.raises(ValueError, match='manifest'):
        A.load_electrical_counter_bounds(path, profile_id=original)
    old_path = demo.ROOT / 'configs/simulation/x1-sitl-electrical-counter-return-short-57.json'
    with pytest.raises(ValueError, match='manifest'):
        A.load_electrical_counter_bounds(old_path, profile_id=early)


@pytest.mark.parametrize('inputs', [A.MC_SHORT_RETURN_EARLY_PROFILE], indirect=True)
@pytest.mark.parametrize('field', ['mission_package', 'contingency_scenario', 'assumed_sim_bounds'])
def test_early_demo_rejects_original_short_input(inputs, field):
    original = A.MC_BATTERY_SCOPES[A.MC_SHORT_RETURN_PROFILE]
    old = {'mission_package': original.package, 'contingency_scenario': original.schedule,
           'assumed_sim_bounds': original.template}
    setattr(inputs, field, demo.ROOT / old[field])
    assert demo.run(inputs, post=lambda *_: pytest.fail('planner reached with wrong pins'),
                    launch=lambda *_: pytest.fail('collector reached with wrong pins')) == 1
    assert demo.read_object(inputs.output / 'result.json')['validator']['verdict'] == 'rejected'
