"""Run one reviewed X1 phase-cell measurement in an owned Iowa SITL instance."""

import argparse
from contextlib import ExitStack
from dataclasses import replace
import fcntl
from hashlib import file_digest
import json
from math import hypot
import os
from pathlib import Path
from shutil import copyfile
import subprocess
import sys
from types import SimpleNamespace
from uuid import uuid4

from multidetect.autonomy.serialization import strict_json_loads
from scripts import x1_phase_cell_scope as scope_api
from scripts.x1_phase_cell_scope import AIRFRAME_PATH, ROOT, SCENARIO, manifest_bytes

RESULT_SCHEMA = 'x1.phase-cell-result.v1'


def artifact(path, root):
    with path.open('rb') as stream:
        digest = file_digest(stream, 'sha256').hexdigest()
    return dict(path=path.relative_to(root).as_posix(), sha256=digest, bytes=path.stat().st_size)


def archive_input(source, root, name):
    dest = root / 'inputs' / name
    copyfile(source, dest)
    return dest


def read_rows(path):
    # EpisodeRecorder may encode NaN in unused telemetry fields. The selected
    # evidence and control rows are individually checked by their consumers.
    with path.open(encoding='utf-8') as stream:
        return [json.loads(line) for line in stream]


def _require(check_name, predicate, *args, **kwargs):
    return predicate(*args, **kwargs)


def check_static_geometry(scope, plan, site, survey, package, profile, template, *, check=_require):
    """Run the collector's prelaunch sweep, with an optional offline check recorder."""
    from multidetect.autonomy.x1_mission import POSITION_MARGIN_M, _terrain_bounds
    from multidetect.sim_teacher.x1_live_clearance import _clearance
    from scripts import run_x1_autonomy_demo as demo
    from scripts.x1_closed_loop_mc import _check_mc_budget, _check_sweep

    home = scope['inherited_physical_inputs']['home_ne_amsl_m']
    safety_policy = site.source['mission_compile_runtime']['safety_policy']

    def check_box(box, north, east):
        clearance = _clearance(box, survey['obstacle_coverage'], survey['obstacles'])
        centre = demo.GeoPoint.from_mapping(safety_policy['geofence_center'])
        fence = site.terrain.local_from_wgs84(centre.latitude_deg, centre.longitude_deg)
        radius = max(hypot(n - fence[0], e - fence[1]) for n, e in zip(north, east, strict=True))
        altitude = box[5] - home[2]
        if (clearance is None or clearance <= 0 or radius >= safety_policy['geofence_radius_m']
                or altitude > safety_policy['maximum_relative_altitude_m']):
            raise ValueError(f'phase_cell_survey_veto: clearance={clearance}, '
                             f'fence_radius={radius:g}, relative_altitude={altitude:g}')
        return dict(box=box, clearance_m=clearance, fence_radius_m=radius, relative_altitude_m=altitude)

    def check_terrain(box):
        ceiling = _terrain_bounds(site.terrain, box[:4])[1] + template['dem_error_m']['value']
        if ceiling >= box[4]:
            raise ValueError(f'phase_cell_terrain_clearance_veto: terrain_upper={ceiling:g}, '
                             f'tube_lower={box[4]:g}')
        return box[4] - ceiling

    stage = plan['staging']
    # Keep the original geometric survey and pad checks. Include capture runout,
    # return transit and terminal tracking padding in the independent sweep.
    rtl = template['native']['return']['3']['value']['legs']
    lateral_pad = rtl[0]['padding_ne_m']
    vertical_pad = rtl[0]['padding_alt_m']
    start = min(0, stage['limit_along_m'], stage['start_along_m'])
    end = max(0, stage['limit_along_m'], stage['start_along_m'])
    if scope['scenario_id'] in scope_api.DIRECT_RTL_SCENARIOS:
        # The live route fence permits this extra tolerance after the write.
        end += stage['radius_tolerance_m']
    a, b = package.document['places']['poi:yard']
    a, b = a / hypot(a, b), b / hypot(a, b)
    height = plan['target']['height_m']
    altitude = home[2] + height
    radius = package.document['x1_planning']['max_distance_from_home_m']
    for distance in (start, end):
        if distance:
            sweep = check(f'route_dem_{distance:g}_m', _check_sweep, package, site.terrain,
                          home[:2], (a * distance, b * distance), radius, altitude)
            if sweep is not None:
                check(f'launch_budget_{distance:g}_m', _check_mc_budget, package, profile,
                      height, sweep, long_return=True)
    for label, lo, hi, zlo, zhi, pad in (
        ('transit', start, end, altitude - vertical_pad, altitude + vertical_pad, lateral_pad),
        ('pad', 0, 0, home[2] - scope['pad']['elevation_error_m'], altitude + vertical_pad, scope['pad']['radius_m']),
    ):
        north, east = zip(*((a * d + ne, b * d + ee) for d in (lo, hi)
                            for ne in (-pad, pad) for ee in (-pad, pad)), strict=True)
        box = (min(north), max(north), min(east), max(east), zlo, zhi)
        check(f'{label}_obstacles_geofence', check_box, box, north, east)
        if lo != hi:
            check(f'{label}_terrain_clearance', check_terrain, box)
    # Only the fail-closed live preflight can authorize widening. A diagnostic
    # recorder can report failed sweeps without raising, so return no width to it.
    if check is _require and tuple(home[:2]) == (0, 0) and 0 < stage['start_along_m'] <= end:
        return min(lateral_pad, POSITION_MARGIN_M)
    return None


def _prepare_live(args, output, scope, plan, cell, counter, site_bounds, survey_receipt):
    from multidetect.autonomy.mission_package import load_mission_package
    from scripts import collect_sim_teacher_episodes as collector
    from scripts import run_x1_autonomy_demo as demo
    from scripts.realworld import long_range_flight as long_range
    from scripts.run_simulator_docker import resolve_px4_profile
    from scripts.x1_phase_cell_scenario import MeasurementReadbacks, PhaseCellScenario, rtl_runup_screen
    from multidetect.sim_teacher.x1_scenario import load_schedule

    legacy, pins = scope_api.LEGACY, scope['inherited_physical_inputs']
    scenario_path = ROOT / ('configs/scenarios/realworld/delta_tailsitter_gimbal_cam/'
                            f'{scope["world"]}.scenario.json')
    site = demo.load_site(scope['world'].split('__', 1)[0], scenario_path)
    runtime, truth_path = collector._scenario_channels(scenario_path)
    paths = {'scenario.json': (scenario_path, pins['scenario_sha256']),
             'runtime.json': (runtime, pins['runtime_sha256']), 'truth.json': (truth_path, pins['truth_sha256']),
             'site.json': (long_range.sidecar_path(scenario_path), pins['site_profile_sha256']),
             'world.sdf': (site.world_sdf, scope['world_sha256']), 'dem.json': (site.dem_path, scope['dem_sha256']),
             'package.json': (ROOT / legacy.package, pins['package_sha256']),
             'schedule.json': (scope_api.schedule_path(scope), pins['schedule_sha256']),
             'long57-template.json': (ROOT / legacy.template, pins['long57_template_sha256']),
             'airframe.json': (AIRFRAME_PATH, scope['airframe_profile_sha256'])}
    copies = {}
    for name, (path, wanted) in paths.items():
        retained = archive_input(path, output, name)
        copies[name] = retained
        if artifact(retained, output)['sha256'] != wanted:
            raise ValueError(f'phase_cell_pinned_input_mismatch:{name}')
    if not survey_receipt.is_file():
        raise ValueError('survey_provenance_missing')
    survey = demo._verified_site_bounds(site_bounds, site)
    if survey.get('dem_sha256') != scope['dem_sha256']:
        raise ValueError('phase_cell_survey_dem_mismatch')
    template = strict_json_loads(copies['long57-template.json'].read_bytes(), name='long-57 physical pins')
    doc = strict_json_loads(copies['package.json'].read_bytes(), name='reserve source')
    doc['task_text'] = 'Measure the reviewed Iowa SITL phase cell.'
    package = load_mission_package(doc, mode='sim')
    profile = demo.load_airframe_profile(AIRFRAME_PATH)
    home = pins['home_ne_amsl_m']
    if site.terrain.sample_local(*home[:2]).elevation_m != home[2]:
        raise ValueError('phase_cell_survey_home_mismatch')
    demo.verify_retask_home_survey(site.terrain, home[:2], template, survey)
    swept_transit_cross_track_m = check_static_geometry(scope, plan, site, survey, package, profile, template)
    if scope['scenario_id'] in scope_api.FULL_PACK_SCENARIOS and cell['action'] == 'return' and plan['staging']['command_speed_mps'] > 0:
        runup = rtl_runup_screen(plan['staging'], plan['target'], scope['parameters'],
                                 direct=scope['scenario_id'] in scope_api.DIRECT_RTL_SCENARIOS)
        if runup['reason'] is not None:
            raise ValueError(f'staging_runup_infeasible:{plan["cell_id"]}:{json.dumps(runup, sort_keys=True)}')
    prearm = {**scope['parameters'], 'BAT1_CAPACITY': scope_api.pinned.SITL_BATTERY_CAPACITY_MAH,
              'SIM_BAT_DRAIN': template['battery']['value']['nominal_drain_s'],
              'SIM_BAT_MIN_PCT': template['battery']['value']['nominal_floor_pct']}
    mission = dict(airframe=demo.AIRFRAME, source=site.source, seed=pins['seed'], targets=[],
                   geometry=SimpleNamespace(home=site.home, takeoff_altitude_m=plan['target']['height_m']),
                   terrain=site.terrain)
    with long_range._preview_slot(args.slot):
        collector_plan = long_range.collection_plan(scenario_path, output / 'flight', args.slot, mission)
    collector_plan = replace(collector_plan, image=scope['image_id'], steps_per_episode=0,
                             capture_depth=False, keep_px4_ulog=True, video_hz=0.0, compress_mavlink=False,
                             container_prefix=f'md-rw-long-slot-{args.slot}-phase-cell',
                             px4_profile=pins['px4_profile'], extra_sim_params=tuple((k, str(v)) for k, v in prearm.items()))
    if (collector_plan.attach_container is not None
            or resolve_px4_profile(collector_plan.px4_profile) != pins['px4_profile']):
        raise ValueError('phase_cell_owned_pinned_sitl_required')
    source = dict(revision=subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip(),
                  files={name: scope_api.digest((ROOT / name).read_bytes()) for name in scope_api.SOURCE_FILES})
    (output / 'inputs/source.json').write_bytes(manifest_bytes(source))
    provider = MeasurementReadbacks(scope, copies['long57-template.json'].read_bytes(),
                                   copies['airframe.json'].read_bytes(), counter, site.terrain, uuid4().hex)
    faults = (() if scope['scenario_id'] in scope_api.FULL_PACK_SCENARIOS
              else load_schedule(copies['schedule.json'], ('battery_drop',)))
    scenario = PhaseCellScenario(scenario_id=args.scenario_id, opt_in=args.enable_sitl_phase_cell,
                                 scope=scope, plan=plan, cell=cell, provider=provider, site=site, package=package,
                                 faults=faults, swept_transit_cross_track_m=swept_transit_cross_track_m)
    policy = demo.MissionPolicy((), -45, nominal_mc=True)
    return collector_plan, mission, policy, scenario


def _launch(args, output, scope, plan, cell, counter, site_bounds, survey_receipt):
    from scripts import collect_sim_teacher_episodes as collector
    from scripts.realworld import collection_guard, long_range_flight as long_range, x1_gpu, x1_resume
    from scripts.realworld.x1_lock import LOCK, demo_flight_lock
    from scripts.sitl_lock import SITL_LOCK_HELD_ENV, SitlLock, sitl_lock_context

    if os.environ.get(SITL_LOCK_HELD_ENV) == '1' or Path(sys.executable).resolve() != Path(long_range.SITL_PYTHON).resolve():
        raise ValueError('run phase-cell collection with the configured SITL Python outside an inherited SITL lock')
    env = {'X1_TRUTH_RAW_LOG': str(output / 'truth.jsonl'), 'X1_ESC_RAW_LOG': str(output / 'esc.jsonl'),
           'MULTIDETECT_RTF_WORLD_ROOT': str(args.world_root.resolve()), 'MULTIDETECT_PX4_LOGGER_MODE': 'default',
           'CUDA_VISIBLE_DEVICES': ''}
    with ExitStack() as stack:
        for key, value in env.items():
            old = os.environ.get(key)
            stack.callback(os.environ.pop, key, None) if old is None else stack.callback(os.environ.__setitem__, key, old)
            os.environ[key] = value
        cfg, mission, policy, scenario = _prepare_live(args, output, scope, plan, cell, counter,
                                                        site_bounds, survey_receipt)
        stack.enter_context(demo_flight_lock(LOCK))
        if x1_resume.image_check(scope['image_id']) != scope['image_id']:
            raise ValueError('phase_cell_runtime_image_mismatch')
        x1_resume.flight_gate((args.slot,))
        stack.enter_context(sitl_lock_context(
            SitlLock(label=args.scenario_id, slots=8, slot=args.slot, retry_s=20.0), wait=False))
        selection = x1_gpu.select(output / 'GPU-PREFLIGHT.json', skip_leased=True)
        gpu, uuid = selection['gpu_index'], selection['gpu_uuid']
        lock_root = Path(os.environ.get('RTF_MATRIX_GPU_LOCK_ROOT') or x1_gpu.GPU_LOCK_ROOT)
        lock_root.mkdir(parents=True, exist_ok=True)
        lease = stack.enter_context((lock_root / f'{uuid}.lock').open('ab'))
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            receipt = dict(state='WAITING', gpu_index=gpu, gpu_uuid=uuid,
                           gpu_reason='selected_gpu_lease_lost_after_probe')
            try:
                (output / 'GPU-STATUS.json').write_bytes(manifest_bytes(receipt))
            except OSError:
                pass  # Preserve the original lease failure if the receipt cannot be written.
            raise
        admission = collection_guard.x1_start(output, gpu, collection_guard.environment_settings(), uuid)
        (output / 'GPU-ADMISSION.json').write_bytes(manifest_bytes(admission))
        cfg = replace(cfg, requested_image=scope['image_id'], gpu_render=True,
                      gpu_device=str(gpu), gpu_devices=(str(gpu),))
        with long_range.collector_overrides(collector, mission):
            episode = collector.run_episode(cfg, Path(cfg.truth), 0, land_after_route=True,
                                            policy_override=policy, x1_scenario=scenario)
        metadata = json.loads((episode / 'episode.json').read_bytes())
        if metadata['status'] != 'complete':
            raise RuntimeError(f"collector_episode_incomplete:{metadata['status']}")
        if scenario.landing is None or scenario.abort_reason is not None:
            raise RuntimeError(scenario.abort_reason or 'native_landing_unconfirmed')
        return scenario.landing


def finalize(output, scope, cell, landing, failure, *, requested_cell_id=None):
    from scripts.x1_phase_cell_audit import certify_episode_contact

    episodes = sorted((output / 'flight/episodes').glob('*/mavlink.jsonl'))
    groups = ('phase_cell_', 'scenario_native_', 'scenario_sitl_electrical_counter', 'scenario_injected',
              'collector_route_superseded')
    if len(episodes) == 1:
        try:
            rows = read_rows(episodes[0])
        except (OSError, ValueError) as exc:
            rows = []
            failure = failure or f'mavlink_archive_unreadable:{exc}'
    else:
        rows = []
        failure = failure or 'exactly_one_mavlink_episode_required'
    decisions = [row for row in rows if row.get('message_type', '').startswith(groups)]
    (output / 'decisions.json').write_bytes(manifest_bytes(decisions))
    raw = {k: artifact(output / f'{k}.jsonl', output) for k in ('esc', 'truth')
           if (output / f'{k}.jsonl').is_file()}
    commands = [row for row in rows if row.get('message_type') == 'scenario_native_command']
    sent_ns = commands[0].get('sent_monotonic_ns') if len(commands) == 1 else None
    contact = certify_episode_contact(rows, scope, sent_ns, raw)
    # Keep original episode captures and omit the collector's duplicate compatibility copy.
    ulogs = sorted(path for episode in episodes for path in episode.parent.rglob('*.ulg'))
    if any(row.get('message_type') == 'phase_cell_abort' for row in rows):
        failure = failure or 'scenario_recorded_abort'
    failure = failure or (None if contact['state'] == 'certified' and set(raw) == {'esc', 'truth'} else contact['reason']
                          or 'raw_artifact_unavailable')
    phase_state = ('awaiting_reviewed_hrt_brackets' if len(ulogs) == 1 else 'single_ulog_unavailable')
    result = dict(schema=RESULT_SCHEMA, basis='ASSUMED_SIM', scope='SITL-only', scenario_id=scope['scenario_id'],
                  scope_sha256=scope['scope_sha256'], cell_id=cell['cell_id'] if cell else requested_cell_id,
                  retries=0, status='aborted' if failure else 'collected', reason=failure,
                  action=cell['action'] if cell else None, landing=landing, contact=contact,
                  phase_windows={'status': phase_state},
                  mavlink=artifact(episodes[0], output) if len(episodes) == 1 else None,
                  raw_logs=raw, ulogs=[artifact(path, output) for path in ulogs],
                  inputs={p.name: artifact(p, output) for p in sorted((output / 'inputs').iterdir())},
                  gpu_evidence={name: artifact(output / name, output)
                                for name in ('GPU-PREFLIGHT.json', 'GPU-STATUS.json', 'GPU-ADMISSION.json')
                                if (output / name).is_file()},
                  decisions=artifact(output / 'decisions.json', output))
    result_path = output / 'flight/result.json'
    if scope['scenario_id'] in scope_api.PREDICTION_GATE_SCENARIOS:
        result['energy_gate_frames'] = [
            {**row['energy_gate'], 'checkpoint': row['message_type'], 'frame_id': row['frame_id'],
             'frame_hrt_us': row.get('frame_hrt_us'), 'allowed': row['allowed'], 'reason': row['reason']}
            for row in decisions
            if row['message_type'] in ('phase_cell_staged_reserve', 'phase_cell_precommand_reserve')
            and 'energy_gate' in row
        ]
    if scope['scenario_id'] in scope_api.PREDICTION_GATE_SCENARIOS and result['status'] == 'collected':
        from scripts.x1_phase_cell_audit import _verify_attempt

        try:
            trace, _ = _verify_attempt(output, draft_result=result)
            result.update(prediction_exceeded=trace['prediction_exceeded'],
                          energy_prediction_observation=trace['energy_prediction_observation'])
        except (OSError, TypeError, ValueError, KeyError) as exc:
            result.update(status='aborted', reason=f'archive_verification_failed:{exc}')
        result_path.write_bytes(manifest_bytes(result))
        return result_path, result
    result_path.write_bytes(manifest_bytes(result))
    if result['status'] == 'collected':
        from scripts.x1_phase_cell_audit import verify_attempt

        try:
            verify_attempt(output)
        except (OSError, TypeError, ValueError, KeyError) as exc:
            result.update(status='aborted', reason=f'archive_verification_failed:{exc}')
            result_path.write_bytes(manifest_bytes(result))
    return result_path, result


def collect(args):
    from scripts.realworld import x1_site_evidence

    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    (output / 'flight').mkdir()
    (output / 'inputs').mkdir()
    if args.enable_sitl_phase_cell is not True or args.scenario_id not in scope_api.SCOPE_PATHS:
        raise ValueError('phase_cell_explicit_scenario_opt_in_required')
    scenario_id = args.scenario_id
    scope, cell, landing, failure = scope_api.expected_scope(scenario_id), None, None, None
    try:
        scope_path = archive_input(scope_api.SCOPE_PATHS[scenario_id], output, 'scope.json')
        scope_api.checked_scope(scope_path, scenario_id=scenario_id)
        source_counter = args.counter or scope_api.COUNTER_PATHS[scenario_id]
        counter_path = archive_input(source_counter, output, 'counter.json')
        review = source_counter.with_suffix('.validation.json')
        if review.is_file():
            archive_input(review, output, 'counter.validation.json')
        counter = scope_api.check_counter(counter_path, scope)
        if counter.review_sha256 is None:
            if scenario_id in scope_api.PREDICTION_GATE_SCENARIOS:
                raise ValueError('phase_cell_prediction_counter_review_required')
            if scenario_id in scope_api.DIRECT_RTL_SCENARIOS:
                raise ValueError('phase_cell_direct_rtl_counter_review_required')
        plan_path = archive_input(args.plan, output, 'plan.json')
        review_path = archive_input(args.review, output, 'plan-review.json')
        evidence_path = archive_input(args.evidence, output, 'plan-evidence')
        plan, cell = scope_api.check_plan(scope, plan_path, review_path, evidence_path)
        if args.cell_id != cell['cell_id']:
            raise ValueError('phase_cell_requested_id_differs_from_review')
        site_bounds = archive_input(args.site_bounds, output, 'iowa.site-bounds.json')
        survey_receipt = archive_input(x1_site_evidence._provenance_path(args.site_bounds), output,
                                       x1_site_evidence._provenance_path(site_bounds).name)
        landing = _launch(args, output, scope, plan, cell, counter, site_bounds, survey_receipt)
    except Exception as exc:
        failure = f'{type(exc).__name__}: {exc}'
    return finalize(output, scope, cell, landing, failure, requested_cell_id=args.cell_id)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--list-cells', action='store_true')
    parser.add_argument('--enable-sitl-phase-cell', action='store_true')
    parser.add_argument('--scenario-id', choices=scope_api.SCOPE_PATHS)
    parser.add_argument('--cell-id')
    for field in ('plan', 'review', 'evidence', 'output', 'world-root', 'site-bounds'):
        parser.add_argument(f'--{field}', type=Path)
    parser.add_argument('--counter', type=Path)
    parser.add_argument('--slot', choices=range(8), type=int)
    args = parser.parse_args(argv)
    if args.list_cells:
        if args.enable_sitl_phase_cell:
            parser.error('--list-cells is offline')
        scope = scope_api.checked_scope(scenario_id=args.scenario_id or SCENARIO)
        sys.stdout.buffer.write(manifest_bytes({'scenario_id': scope['scenario_id'], 'scope_sha256': scope['scope_sha256'],
                                               'cells': scope['cells'], 'land_controls': scope['land_controls']}))
        return 0
    if not (args.enable_sitl_phase_cell and args.scenario_id in scope_api.SCOPE_PATHS and args.slot is not None
            and all((args.cell_id, args.plan, args.review, args.evidence, args.output, args.world_root, args.site_bounds))):
        parser.error('requires --enable-sitl-phase-cell, exact --scenario-id, --cell-id, --plan, --review, '
                     '--evidence, --output, --world-root, --site-bounds and --slot')
    try:
        result_path, result = collect(args)
    except (OSError, ValueError) as exc:
        parser.exit(2, f'{parser.prog}: {exc}\n')
    print(result_path)
    return 0 if result['status'] == 'collected' else 1


if __name__ == '__main__':
    raise SystemExit(main())
