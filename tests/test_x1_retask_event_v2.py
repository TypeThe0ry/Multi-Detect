"""CPU vectors for the separate, pinned SITL survey-marker case."""
import json
import os
from dataclasses import asdict, replace
from hashlib import sha256
from math import atan2, degrees, hypot
from pathlib import Path

import pytest

from scripts import generate_x1_assumed_sim_bounds as bounds
from scripts import run_x1_autonomy_demo as demo
from scripts import run_x1_closed_loop_suite as suite
from multidetect.autonomy.mission_plan import validate_mission_plan
from multidetect.autonomy.x1_retask_menu import AUTHORIZED_TASK, SURVEY_RECIPE_ID
from multidetect.sim_teacher.x1_position_truth import dem_to_wgs84
from multidetect.sim_teacher.x1_retask import AirborneRouteSlot
from multidetect.sim_teacher.x1_scenario_observation import injected_target_reading, project_target_found
from multidetect.sim_teacher.x1_visible_retask import _same_ticket_finding, preview_retask
from test_x1_mission_first_assumed_sim import inputs  # noqa: F401
from test_x1_visible_calibration import c1  # noqa: F401
from test_x1_visible_recovery import scenario

ROOT = demo.ROOT
TEMPLATE = ROOT / 'configs/simulation/x1-assumed-sim-bounds-iowa-evidence-follow-event-v2.json'
SCHEDULE = ROOT / bounds.RETASK_EVENT_SCHEDULE


def test_suite_opt_in():
    args, (case,) = suite.parse_args(['--wire-v2', '--case', bounds.RETASK_EVENT_CASE, '--list-cases'])
    assert args.decision_wire_v2 and args.decision_session_wire_version == 2
    assert (case.expected, case.sentence, case.cadence_s, case.tool_budget) == (
        ('retask',), AUTHORIZED_TASK, 0, 2,
    )
    assert bounds.RETASK_EVENT_CASE not in {case.id for case in suite.select_cases([])}
    assert args.retask_variant is None
    assert ROOT / case.schedule == SCHEDULE and ROOT / case.assumed_bounds == TEMPLATE
    with pytest.raises(SystemExit, match='2'):
        suite.parse_args(['--wire-v2', '--case', 'evidence-follow-event', '--list-cases'])


@pytest.fixture
def retask_case(inputs, c1, request):
    variant = getattr(request, 'param', None)
    pins = bounds.retask_event_pins(variant)
    template, schedule = ROOT / pins.bounds, ROOT / pins.schedule
    kwargs, _, _ = inputs
    radius, corridor = demo.verified_assumed_corridor(
        template, mission_first_profile=bounds.RETASK_EVENT_PROFILE_ID, retask_variant=variant,
    )
    document = demo.read_object(ROOT / bounds.RETASK_EVENT_PACKAGE)
    document['task_text'] = suite.CORRIDOR_DOGLEG_SENTENCE.replace('65 m', '80 m')
    base_package = demo.load_mission_package(document, mode='sim', allow_assumed_sim=True,
                                             assumed_sim_corridor=corridor, assumed_sim_max_distance_m=radius)
    capabilities = frozenset(base_package.document['capabilities'])
    plan = demo.canonical_mission_plan(validate_mission_plan(
        demo.read_object(ROOT / 'tests/fixtures/x1_evidence_follow_event_v2_launch_plan.json'),
        capabilities=capabilities,
    ))
    _, profile, _, nominal, terrain, _ = c1
    route = demo.corridor_primitives_input(plan, base_package, capabilities, terrain=terrain,
                                          profile=profile, mission_radius_m=radius)
    base_digest = demo.compiled_mission_digest(base_package, plan)
    faults = demo.load_schedule(schedule, ('target_found',))
    scope = demo.clearance_scope(
        route.steps, faults, profile_sha256=bounds.PROFILE_SHA, world_sha256=bounds.WORLD_SHA,
        image=bounds.IMAGE, wind_plugin_sha256=None,
    )
    path = kwargs['site_bounds_path'].with_name('retask.site-bounds.json')
    inventory_bounds = os.environ.get('X1_RETASK_VERIFIED_IOWA_BOUNDS') if variant is None else None
    if inventory_bounds:
        path.write_bytes(Path(inventory_bounds).read_bytes())
    else:
        path.write_text(json.dumps({**demo.read_object(kwargs['site_bounds_path']), 'scope_sha256': scope,
                                    'base_mission_sha256': base_digest}))
    kwargs = {**kwargs, 'package': base_package, 'plan': plan, 'steps': route.steps, 'base_digest': base_digest,
              'site_bounds_path': path, 'faults': faults, 'schedule_path': schedule, 'scope': scope,
              'mission_first_profile': bounds.RETASK_EVENT_PROFILE_ID, 'retask_variant': variant}
    package, survey, calibration = demo.load_assumed_sim(template, **kwargs)
    evidence, missing = demo.build_live_evidence(
        package, terrain=terrain, scope_sha256=scope, base_mission_sha256=kwargs['base_digest'],
        surveyed_bounds=survey, corridor=route,
    )
    assert not missing
    evidence.update(basis='ASSUMED_SIM', assumed_bounds_sha256=calibration['sha256'])
    package = replace(package, document={**package.document, 'x1_live_evidence': evidence})
    capability = calibration['mission_first_policy']
    identity = replace(nominal.readback, session=capability.run_nonce)
    stamp = replace(nominal.frame, identity=identity)
    position = replace(nominal.position, frame=stamp, source_us=stamp.hrt_us,
                       received_us=stamp.received_us)
    capture = replace(nominal, capability=capability, readback=identity, frame=stamp,
                      position=position, wind_upper_mps=0, template_bytes=template.read_bytes())
    if inventory_bounds:
        kwargs['fixture_site_bounds'] = demo.read_object(path)
    return (package, profile, route, capture, terrain, calibration), kwargs


def test_schedule_and_scope_pins(retask_case, tmp_path):
    _, kwargs = retask_case
    kwargs = {k: v for k, v in kwargs.items() if k != 'fixture_site_bounds'}
    path = tmp_path / 'schedule.json'
    path.write_bytes(SCHEDULE.read_bytes() + b'\n')
    with pytest.raises(ValueError, match=demo.CORRIDOR_BINDING_ERROR):
        demo.load_assumed_sim(TEMPLATE, **{**kwargs, 'schedule_path': path})
    with pytest.raises(ValueError, match='policy version'):
        demo.load_assumed_sim(TEMPLATE, **{**kwargs, 'mission_first_profile': bounds.MISSION_FIRST_PROFILE_ID})


@pytest.fixture
def event_boundary(retask_case, request):
    case, kwargs = retask_case
    route = case[2]
    last = route.legs[-1]
    late, wind, position_age_us = getattr(request, 'param', (0, 0, 0))
    dn, de = (b - a for a, b in zip(last.start_ne, last.end_ne, strict=True))
    length = hypot(dn, de)
    vn, ve = 14 * dn / length, 14 * de / length
    ne = last.end_ne[0] + late * dn / length, last.end_ne[1] + late * de / length
    live, frame, request, context = scenario(
        case, phase='fw', index=len(route.legs) + 1, ne=ne, z=last.cruise_msl,
        speed=14, wind=wind, error=8, flight_factory=lambda *_: None,
        position_age_us=position_age_us, position_transform_error=1, position_reference_error=1,
        altitude_error=2,
        site_bounds=kwargs.get('fixture_site_bounds'),
    )
    north, east, altitude = frame.position_ne_amsl
    obstacle_sweep = dict(x=north, y=east, z=altitude, vx=vn, vy=ve, vz=0)
    slot = AirborneRouteSlot()
    slot.enter_tick(frame.active_motion_index)
    live.stage_retask = slot.stage
    live.check_entry(frame.active_motion_index, frame.position_ne_amsl, obstacle_sweep)
    observed = project_target_found(kwargs['faults'][0].values, observed_ms=9000, now_ms=9000)
    finding = injected_target_reading(observed)
    frame = replace(frame, retask_boundary=True, retask_gimbal_ready=True,
                    retask_finding_ne=live.terrain.local_from_wgs84(*finding.position_wgs84_amsl[:2]),
                    retask_finding_error_m=finding.error_bound_m,
                    remaining_energy_wh=92, remaining_time_s=430)
    request['state'].update(latest_event_id=1,
                            telemetry={'target': {**observed['target_status'], 'source': 'fault'}},
                            events=[dict(id=1, type='target_found', t_ms=9000, source='fault')])
    context.update(task=AUTHORIZED_TASK, route_slot=slot, executor_supported=True)
    return live, frame, request, finding, context


def test_default_artifacts_and_generated_bytes():
    pins = bounds.retask_event_pins()
    assert sha256(SCHEDULE.read_bytes()).hexdigest() == pins.schedule_sha256 == (
        '4ebf547dedbaee248340569318d118e0a8274e6b661083eca8bdc170bc8a597b'
    )
    assert sha256(TEMPLATE.read_bytes()).hexdigest() == pins.template_sha256 == (
        '15b9367eec0bd1da7a8a17bedf018cd7b9f0045cc74ddbb91201d3ee1aa46bb4'
    )
    assert pins.motion_sha256 == 'a41b4d48b8d5b48b33a084d46c13471dbf0beba8c94f0cc13bddf2a2a18ff9b1'
    generated = bounds.generate_retask_event(mode='sim', world=bounds.WORLD, image=bounds.IMAGE,
                                             profile_path=demo.PROFILE)
    assert (json.dumps(generated, ensure_ascii=False, indent=2) + '\n').encode() == TEMPLATE.read_bytes()


def test_variants_are_distinct():
    finding_variants = tuple(f'{i:02}' for i in range(1, 9))
    assert bounds.RETASK_EVENT_VARIANTS == (*finding_variants, *(f't{v}' for v in finding_variants))
    pins = [bounds.retask_event_pins(variant) for variant in (None, *finding_variants)]
    for field in ('schedule_sha256', 'template_sha256', 'motion_sha256'):
        assert len({getattr(pin, field) for pin in pins}) == len(pins)
    findings = [demo.load_schedule(ROOT / pin.schedule)[0].values for pin in pins[1:]]
    assert len({tuple(f['position_estimate'].values())[:3] for f in findings}) == 8
    assert len({f['position_estimate']['error_bound_m'] for f in findings}) == 8
    assert len({f['bearing_deg'] for f in findings}) == len({f['elevation_deg'] for f in findings}) == 8


@pytest.mark.parametrize('extra', [
    ['--case', 'corridor-dogleg', '--retask-variant', '01'],
    ['--case', bounds.RETASK_EVENT_CASE, '--case', 'corridor-dogleg', '--retask-variant', '01'],
    ['--case', bounds.RETASK_EVENT_CASE, '--retask-variant', '1'],
    ['--case', bounds.RETASK_EVENT_CASE, '--retask-variant', '09'],
    ['--retask-variant', '01'],
])
def test_suite_rejects_invalid_variant_selection(extra):
    with pytest.raises(SystemExit, match='2'):
        suite.parse_args(['--wire-v2', '--list-cases', *extra])


@pytest.mark.parametrize('retask_case', [f'{i:02}' for i in range(1, 9)], indirect=True)
def test_variant_pins_and_finding_at_boundary(retask_case, event_boundary, tmp_path):
    case, kwargs = retask_case
    variant = kwargs['retask_variant']
    pins = bounds.retask_event_pins(variant)
    _, (selected,) = suite.parse_args(['--wire-v2', '--case', bounds.RETASK_EVENT_CASE,
                                      '--list-cases', '--retask-variant', variant])
    assert (selected.schedule, selected.assumed_bounds) == (pins.schedule, pins.bounds)
    schedule, template = ROOT / pins.schedule, ROOT / pins.bounds
    assert sha256(schedule.read_bytes()).hexdigest() == pins.schedule_sha256
    assert sha256(template.read_bytes()).hexdigest() == pins.template_sha256
    assert kwargs['scope'] == pins.motion_sha256
    assert kwargs['base_digest'] == bounds.RETASK_EVENT_BASE_SHA256
    generated = bounds.generate_retask_event(mode='sim', world=bounds.WORLD, image=bounds.IMAGE,
                                             profile_path=demo.PROFILE, retask_variant=variant)
    assert (json.dumps(generated, ensure_ascii=False, indent=2) + '\n').encode() == template.read_bytes()
    assert generated['scope']['retask_event_faults'] == [asdict(fault) for fault in kwargs['faults']]
    assert generated['scope']['scenarios'] == {'target_found': pins.motion_sha256}
    fault, = kwargs['faults']
    baseline, = demo.load_schedule(SCHEDULE)
    assert (fault.kind, fault.at_ms, fault.end_ms) == (baseline.kind, 1000, baseline.end_ms)
    assert fault.end_ms - fault.at_ms == 139_000

    live, frame, request, finding, context = event_boundary
    request['trigger'] = 'event'
    assert 4 <= finding.error_bound_m <= min(8, live.retask_bounds['finding_error_m'])
    assert _same_ticket_finding(live, frame, request, finding)
    assert preview_retask(live, frame, request, finding, **context) is not None
    # An on-line center with the same ticket and same error must fail the disk check.
    lat, lon = dem_to_wgs84(live.terrain, live.corridor.legs[0].end_ne)
    on_line = replace(finding, position_wgs84_amsl=(lat, lon, finding.position_wgs84_amsl[2]))
    assert not _same_ticket_finding(live, replace(frame, retask_finding_ne=live.terrain.local_from_wgs84(lat, lon)),
                                    request, on_line)

    last = case[2].legs[-1]
    n, e = frame.retask_finding_ne
    north, east, alt = frame.position_ne_amsl
    heading = atan2(last.end_ne[1] - last.start_ne[1], last.end_ne[0] - last.start_ne[0])
    azimuth = atan2(e - east, n - north)
    bearing = (degrees(azimuth - heading) + 180) % 360 - 180
    elevation = degrees(atan2(finding.position_wgs84_amsl[2] - alt, hypot(n - north, e - east)))
    assert finding.bearing_deg == pytest.approx(bearing, abs=1e-6)
    assert finding.elevation_deg == pytest.approx(elevation, abs=1e-6)

    tampered = tmp_path / 'tampered.json'
    tampered.write_bytes(schedule.read_bytes() + b'\n')
    with pytest.raises(ValueError, match=demo.CORRIDOR_BINDING_ERROR):
        demo.load_assumed_sim(template, **{**kwargs, 'schedule_path': tampered})
    with pytest.raises(ValueError, match='full template SHA-256 mismatch'):
        demo.load_assumed_sim(TEMPLATE, **kwargs)
    with pytest.raises(ValueError, match='full template SHA-256 mismatch'):
        demo.verified_assumed_corridor(template, mission_first_profile=bounds.RETASK_EVENT_PROFILE_ID)


@pytest.mark.parametrize('change', ('iowa_dem', 'wrong_event', 'wrong_track', 'expired'))
def test_survey_marker_boundary(event_boundary, change):
    live, frame, request, finding, context = event_boundary
    request['trigger'] = 'event'
    if change == 'wrong_event':
        request['event_id'] = 2
    if change == 'wrong_track':
        finding = replace(finding, track_id='track:2')
    if change == 'expired':
        frame = replace(frame, t_ms=frame.t_ms + 501)
    offer = preview_retask(live, frame, request, finding, **context)
    if change != 'iowa_dem':
        assert offer is None and context['route_slot'].end is None
    else:
        assert offer is not None
        assert offer.path.j[-1] == 15
        if os.environ.get('X1_RETASK_VERIFIED_IOWA_BOUNDS'):
            print('inventory-case', frame.position_ne_amsl, 'r', offer.path.j, 'b', offer.b, 'h', offer.h)



@pytest.mark.parametrize('event_boundary', [(0, 0, 0), (28, 0, 0), (0, 0, 100_000), (28, 0, 100_000), (0, 0, 500_000), (28, 0, 500_000)], indirect=True)
def test_position_age_at_runtime_bound(event_boundary):
    live, frame, request, finding, context = event_boundary
    request['trigger'] = 'event'
    offer = preview_retask(live, frame, request, finding, **context)
    assert offer is not None
    from multidetect.autonomy.x1_contingency_executor import Decision
    from multidetect.autonomy.x1_retask_menu import recipe

    public_plan = recipe(SURVEY_RECIPE_ID)
    plan = validate_mission_plan(public_plan, capabilities=frozenset(live.builder.package.document['capabilities']))
    decision = Decision('retask', request['request_id'], request['event_id'], frame.mission_id,
                        frame.revision, '1' * 64, {'plan': public_plan}, plan)
    proof = offer.build_motion_proof(live, decision, replace(frame, event_id=request['event_id']))
    print('boundary', frame.position_ne_amsl, 'j', offer.path.j, 'terrain_margin_m', proof.terrain_margin_m,
          'obstacle_margin_m', proof.obstacle_margin_m, 'min_transition_agl_m', proof.min_transition_agl_m)
    assert proof.terrain_margin_m >= 0 and proof.obstacle_margin_m > 0
    assert proof.min_transition_agl_m >= live.builder.profile.transition.minimum_height_m


@pytest.mark.parametrize('variant', ['exact', 'missing_look', 'wrong_recipe', 'changed_plan', 'expired_apply', 'insufficient_reserve'])
def test_tick_parity_and_cas(event_boundary, variant):
    from scripts.x1_wire_parity import parity_report, scoped_retask_chain
    from multidetect.autonomy.x1_mission_first import Bounds
    from multidetect.autonomy.x1_perception_tools import PerceptionSources, ToolRunner
    from multidetect.autonomy.x1_request_wire import render_x1_request
    from multidetect.autonomy.x1_retask_menu import recipe
    from multidetect.sim_teacher.x1_scenario_decision import DecisionTick
    from test_x1_visible_recovery import ACTIONS, clock

    live, frame, _, finding, context = event_boundary
    proof = frame.mission_first_inputs.visible_proof
    b = proof.battery_proof.b if variant == 'insufficient_reserve' else (92, 93)
    proof = replace(proof, battery_proof=replace(proof.battery_proof, b=b),
                    capture=replace(proof.capture, clock=clock(
                        proof.capture.scope, candidates=(*ACTIONS, 'abort-transition', 'gimbal-retarget'))))
    frame = replace(frame, mission_first_inputs=replace(
        frame.mission_first_inputs, visible_proof=proof, plan_remaining_s=Bounds(430, 430)))
    slot = context['route_slot']
    events, trace = [], []
    from time import monotonic_ns
    now = [9000]
    perception = project_target_found({
        'track_ref': finding.track_id, 'class': finding.label, 'bearing_deg': finding.bearing_deg,
        'elevation_deg': finding.elevation_deg, 'position_estimate': {
            **dict(zip(('lat_deg', 'lon_deg', 'alt_amsl_m'), finding.position_wgs84_amsl, strict=True)),
            'error_bound_m': finding.error_bound_m,
        },
    }, observed_ms=9000, now_ms=9000)
    events.append(dict(message_type='scenario_observed', fault='target_found', source='fault',
                       observed_value=perception, receive_monotonic_ns=monotonic_ns()))
    tools = ('look', 'target_status') if variant != 'missing_look' else ('target_status',)

    def backend(turn):
        index = turn['perception']['call_index']
        rid = turn['request_id']
        rendered = render_x1_request(task=AUTHORIZED_TASK, base_request=turn)
        trace.append(dict(kind='turn_sent', request_id=rid, call_index=index, request=turn,
                          body_json=json.dumps({'messages': [{'role': 'user', 'content': rendered.user_content}]})))
        if index < len(tools):
            return json.dumps(dict(schema='x1.contingency.tool.v1', tool=tools[index], args={},
                                   request_id=rid, call_index=index))
        plan = recipe(0 if variant == 'wrong_recipe' else SURVEY_RECIPE_ID)
        if variant == 'changed_plan':
            plan['steps'][0]['params']['radius_m'] = 57
        return json.dumps(dict(schema='x1.contingency.decision.v1', request_id=rid, event_id=turn['event_id'],
                               mission_id=turn['state']['mission_id'], revision=1,
                               action='retask', params={'plan': plan}))

    backend.x1_wire_version = 2
    backend.x1_task = AUTHORIZED_TASK

    def preview(frame, request):
        return live.preview_visible_ticket(frame, request, **{
            k: context[k] for k in ('custom_mode', 'lifecycle', 'route_owner', 'native_available', 'plan_digest')
        })

    def produce(frame, request, reading, *, offered=None, decision=None, source_only=False):
        if source_only:
            assert slot.prepared is None and slot.end is None
            return offered.build_motion_proof(live, decision, frame)
        candidate = preview_retask(live, frame, request, reading, offered=offered, **context)
        if candidate is None or decision is None:
            return candidate
        assert slot.stage_scoped(decision.plan, frame.revision, candidate)
        return candidate.build_motion_proof(live, decision, frame)

    runtime = DecisionTick(
        live.builder.package, live.builder.profile, backend, None, events.append, run_id='cpu',
        plan_digest=context['plan_digest'], now_ms=lambda: now[0], replace_remaining=slot.replace_remaining,
        mission_first_policy=live._visible_capability, mission_first_event=lambda _: True,
        scoped_retask_task=AUTHORIZED_TASK, visible_wire=True, sitl_transport=True, audit=trace.append,
        tool_runner=ToolRunner(PerceptionSources(injected_target=lambda: finding),
                               clock_ms=lambda: now[0], max_calls=2),
    )
    try:
        runtime.tick(frame, events=(('target_found', 'fault'),),
                     observations=(('target', perception['target_status'], 'fault'),),
                     step_boundary=True, perception=perception, visible_retask=produce, visible_ticket=preview)
        assert runtime.future is not None, repr(events[-1])
        runtime.future.result(timeout=2)
        assert slot.end is None
        offer = runtime.pending_retask
        assert offer is not None
        parity = parity_report(trace)
        row, = parity['rows']
        if os.environ.get('X1_RETASK_VERIFIED_IOWA_BOUNDS') and variant == 'exact':
            print('same-ticket', json.dumps(next(row['request']['recovery'] for row in trace if row.get('kind') == 'turn_sent'), sort_keys=True),
                  'parity', row['builder'], row['gate'], row['executor'])
        expected = None if variant == 'insufficient_reserve' else ['retask', SURVEY_RECIPE_ID]
        assert row['builder'] == row['gate'] == row['executor'] == expected, row
        if variant == 'expired_apply':
            now[0] += 501
            frame = replace(frame, t_ms=now[0])
        runtime.tick(frame, step_boundary=True, perception=perception, visible_retask=produce)
        receipt = runtime.recent_receipts[-1]
        if variant != 'exact':
            assert receipt['status'] == 'rejected'
            assert slot.end is None and runtime.revision == 1
            expected = {'missing_look': 'retask_candidate_tools_mismatch',
                        'changed_plan': 'visible_v2_candidate_mismatch', 'wrong_recipe': 'visible_v2_candidate_mismatch',
                        'expired_apply': 'retask_candidate_stale',
                        'insufficient_reserve': 'visible_v2_candidate_mismatch'}
            assert receipt['reason'] == expected[variant]
            return
        route = slot.installed_at(offer.boundary)
        assert receipt['status'] == 'installed'
        assert route.revision == 2 and route.plan_sha256 == offer.plan_sha256
        assert route.scoped_suffix_sha256 == offer.suffix_sha256
        assert scoped_retask_chain(trace, events, parity)['missing_or_invalid'] == 'install_and_readback'
        # The CPU slot is real. The collector's post-dispatch readback marker is
        # reproduced here from the installed slot for checking the audit join.
        events.append(dict(message_type='scenario_visible_pr2d_installed_readback', basis='ASSUMED_SIM',
                           request_key=offer.key, revision=route.revision,
                           suffix_sha256=route.scoped_suffix_sha256, active_command=route.steps[0].command.to_dict(),
                           terminal_home_ne_amsl=offer.terminal_home_ne_amsl,
                           receive_monotonic_ns=monotonic_ns()))
        captured = json.loads(json.dumps(events))
        report = scoped_retask_chain(trace, captured, parity)
        assert report['confirmed_install'], report
        assert report['plan_sha256'] == route.plan_sha256
        captured[-1]['suffix_sha256'] = 'f' * 64
        assert scoped_retask_chain(trace, captured, parity)['missing_or_invalid'] == 'install_and_readback'
    finally:
        runtime.close()


@pytest.mark.parametrize('number', [f'{i:02}' for i in range(1, 9)])
def test_pad_hold_variant_changes_only_the_pinned_hold(number):
    variant = f't{number}'
    base, hold = bounds.retask_event_pins(number), bounds.retask_event_pins(variant)
    assert (hold.schedule, hold.schedule_sha256, hold.motion_sha256) == (
        base.schedule, base.schedule_sha256, base.motion_sha256)
    assert hold.bounds.endswith(f'-{variant}.json') and hold.template_sha256 != base.template_sha256
    template = ROOT / hold.bounds
    assert sha256(template.read_bytes()).hexdigest() == hold.template_sha256
    generated = bounds.generate_retask_event(mode='sim', world=bounds.WORLD, image=bounds.IMAGE,
                                             profile_path=demo.PROFILE, retask_variant=variant)
    assert (json.dumps(generated, ensure_ascii=False, indent=2) + '\n').encode() == template.read_bytes()
    reference = bounds.generate_retask_event(mode='sim', world=bounds.WORLD, image=bounds.IMAGE,
                                             profile_path=demo.PROFILE, retask_variant=number)
    seconds = generated['scope'].pop('pad_hold_s')
    assert 20 <= seconds <= 60 and generated == reference
    assert 'pad_hold_s' not in reference['scope']
    # 540 s budget minus the pad hold leaves less than the 304 s path plus the 90 s time reserve at the ticket.
    assert 540 - (140 + seconds) < 304 + 90 + 6
