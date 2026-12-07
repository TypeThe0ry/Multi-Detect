"""Verify the independent phase-cell archive before the native energy replay."""

from fractions import Fraction
from pathlib import Path

from multidetect.autonomy.x1_visible_calibration import (
    BatteryReadback, FrameStamp, RawBatterySample, SitlBatteryProducer, SitlIdentity,
)

from multidetect.autonomy.serialization import strict_json_loads
from multidetect.sim_teacher.x1_sitl_electrical_counter import MAX_AGE_US
from scripts import x1_phase_cell_scope as scope_api
from scripts.x1_mc_native_energy import audit_native_energy
from scripts.x1_phase_cell_collect import RESULT_SCHEMA, artifact, read_rows
from scripts.x1_touchdown_certification import (
    TRUTH_POSE_FIELDS, TRUTH_REFERENCE_FIELDS, TRUTH_RESET_FIELDS, certify_touchdown,
)
from multidetect.sim_teacher.x1_mc_stress import TOUCHDOWN_SETTLE_S


def _load(path):
    return strict_json_loads(path.read_bytes(), name=str(path))


def _checked_file(root, descriptor, *, expected_path=None):
    rel = Path(descriptor['path'])
    path = root / rel
    if (rel.is_absolute() or '..' in rel.parts or path.resolve() != path
            or (expected_path is not None and rel.as_posix() != expected_path)
            or descriptor != artifact(path, root)):
        raise ValueError('phase_cell_artifact_binding_mismatch:' + str(rel))
    return path


def certify_episode_contact(rows, scope, sent_ns, raw):
    truth = [row for row in rows if row.get('message_type') == 'scenario_visible_truth_sample']
    ess = [row for row in rows if row.get('message_type') == 'EXTENDED_SYS_STATE'
           and (row.get('_source_system'), row.get('_source_component')) == (1, 1)]
    gap = next((row['gap'] for row in rows if row.get('message_type') == 'scenario_visible_truth_poll'
                and row.get('event') == 'exited' and row.get('gap')), None)
    return certify_touchdown(truth, ess, pad_radius_m=scope['pad']['radius_m'],
        home_amsl_m=scope['inherited_physical_inputs']['home_ne_amsl_m'][2],
        poller_gap=gap or ('native_send_not_recorded' if type(sent_ns) is not int or sent_ns <= 0 else None),
        not_before_received_us=sent_ns // 1000 if type(sent_ns) is int else None, raw_logs=raw)


def _one(rows, kind, predicate=lambda _: True):
    selected = [row for row in rows if row.get('message_type') == kind and predicate(row)]
    if len(selected) != 1:
        raise ValueError(f'phase_cell_requires_exactly_one:{kind}')
    return selected[0]


def _verify_pins(root, inputs, scope):
    inherited = scope['inherited_physical_inputs']
    pins = {
        'scenario.json': inherited['scenario_sha256'], 'runtime.json': inherited['runtime_sha256'],
        'truth.json': inherited['truth_sha256'], 'site.json': inherited['site_profile_sha256'],
        'world.sdf': scope['world_sha256'], 'dem.json': scope['dem_sha256'], 'package.json': inherited['package_sha256'],
        'schedule.json': inherited['schedule_sha256'], 'long57-template.json': inherited['long57_template_sha256'],
        'airframe.json': scope['airframe_profile_sha256'],
    }
    for name, wanted in pins.items():
        _checked_file(root, inputs[name], expected_path='inputs/' + name)
        if inputs[name]['sha256'] != wanted:
            raise ValueError(f'phase_cell_pinned_input_mismatch:{name}')
    survey = _load(_checked_file(root, inputs['iowa.site-bounds.json'], expected_path='inputs/iowa.site-bounds.json'))
    receipt = _load(_checked_file(root, inputs['iowa.provenance.json'],
                                  expected_path='inputs/iowa.provenance.json'))
    if (survey.get('dem_sha256') != scope['dem_sha256'] or receipt.get('world_sha256') != scope['world_sha256']
            or receipt.get('dem_sha256') != scope['dem_sha256']
            or receipt.get('bounds_sha256') != inputs['iowa.site-bounds.json']['sha256']):
        raise ValueError('phase_cell_survey_binding_mismatch')



def _identity_boot_bound(rows, prearm, identity, scope):
    """Prove SitlIdentity.boot (<container_id>/<StartedAt>) belongs to this episode's container and PX4 process boot."""
    boot = identity.boot
    if not isinstance(boot, str):
        return False
    container_id, sep, started_at = boot.partition('/')
    if not (sep == '/' and container_id and started_at):
        return False
    if 'identity_boot_sha256' in prearm:
        if scope_api.digest(boot.encode()) != prearm['identity_boot_sha256']:
            return False
    started = [row for row in rows if row.get('message_type') == 'collector_container_started']
    if (len(started) != 1 or started[0].get('container_id') != container_id
            or started[0].get('image') != scope['image_id']):
        return False
    providers = [row for row in rows if row.get('message_type') == 'scenario_visible_provider']
    if (len(providers) != 1 or providers[0].get('status') != 'bound'
            or (providers[0].get('image_id'), providers[0].get('world_sha256'),
                providers[0].get('model_sha256'), providers[0].get('bridge_sha256'))
            != (identity.image_id, identity.world_sha256, identity.model_sha256, identity.bridge_sha256)):
        return False
    polls = [row for row in rows if row.get('message_type') == 'scenario_visible_truth_poll']
    windows = []
    for row in polls:
        thread = row.get('thread')
        if thread is not None and (not isinstance(thread, dict) or thread.get('container_id') != container_id):
            return False
        if row.get('event') == 'stream_window':
            if not isinstance(thread, dict) or thread.get('container_id') != container_id:
                return False
            windows.append(row)
    if not windows:
        return False
    boots = set()
    for row in windows:
        px4_boot = row.get('boot')
        if not isinstance(px4_boot, str) or not px4_boot:
            return False
        boots.add(px4_boot)
    if len(boots) != 1:
        return False
    px4_boot = next(iter(boots))
    return scope_api.digest(f'{container_id}/{px4_boot}'.encode()) == prearm['boot_sha256']


def _verify_raw_capture(root, rows, prearm, settle):
    boot = prearm['boot_sha256']
    truth = [row for row in rows if row.get('message_type') == 'scenario_visible_truth_sample']
    fields = TRUTH_POSE_FIELDS + TRUTH_REFERENCE_FIELDS + TRUTH_RESET_FIELDS
    raw = {}
    for entry in read_rows(root / 'truth.jsonl'):
        raw[(entry['received_us'], entry['row']['timestamp'])] = entry['row']
    for row in truth:
        source = raw.get((row['received_us'], row['hrt_us']))
        if (source is None or row['process_boot_sha256'] != boot
                or any(source[key] != row[key] for key in fields)):
            raise ValueError('phase_cell_raw_truth_join_mismatch')
    if (not truth or not truth[0]['hrt_us'] <= prearm['truth_hrt_us'] < truth[-1]['hrt_us']
            or truth[-1]['hrt_us'] < settle['end_boot_ms'] * 1000 - MAX_AGE_US):
        raise ValueError('phase_cell_raw_truth_does_not_cover_settle')
    previous = None
    host_us = 0
    prearm_anchor = False
    for burst in read_rows(root / 'esc.jsonl'):
        status = burst['vehicle_after']
        if (burst['process_boot_sha256'] != boot or burst['vehicle_before'] != previous
                or not host_us < burst['end_us'] or (previous is not None and status[0] < previous[0])):
            raise ValueError('phase_cell_raw_esc_chain_mismatch')
        prearm_anchor |= status[1:] == [1, 0] and burst['end_us'] <= prearm['receive_monotonic_ns'] // 1000
        previous, host_us = status, burst['end_us']
    if (not prearm_anchor or previous is None or previous[0] < settle['end_boot_ms'] * 1000 - MAX_AGE_US):
        raise ValueError('phase_cell_raw_esc_does_not_cover_settle')
    return truth

def verify_attempt(attempt):
    return _verify_attempt(attempt)


def _direct_handover_ns(rows, command, handoff, frame_ns, precommand_ns, handover):
    offboard = _one(rows, 'phase_cell_stage_mode_confirmed', lambda row: row['mode'] == handover['mode_before'])
    write = _one(rows, 'phase_cell_native_write')
    stamp = write['write_ns']
    max_age_ns = handover['max_proof_age_ms'] * 1_000_000
    if (any((row.get('message_type') == 'phase_cell_stage_mode_send' and row.get('requested') == [4, 3])
            or (row.get('message_type') == 'phase_cell_stage_mode_confirmed' and row.get('mode') == [4, 3])
            for row in rows)
            or write['mode_before'] != handover['mode_before'] or write['attempt'] != 1
            or write['decision_ns'] != frame_ns or write['precommand_ns'] != precommand_ns
            or write['frame_id'] != str(precommand_ns)
            or not offboard['heartbeat_ns'] <= write['heartbeat_ns'] <= stamp
            or stamp - write['heartbeat_ns'] > 1_500_000_000
            or not command['sent_monotonic_ns'] <= precommand_ns <= stamp <= command['ack_monotonic_ns']
            or any(type(write[key]) is not int or not 0 <= stamp - write[key] <= max_age_ns
                   for key in ('decision_ns', 'precommand_ns', 'local_ns', 'global_ns', 'setpoint_ns'))
            or not command['ack_monotonic_ns'] < handoff['readback_monotonic_ns'] <= handoff['receive_monotonic_ns']
            or handoff['observed_mode'] != handover['mode_after']):
        raise ValueError('phase_cell_direct_rtl_handover_unproven')
    return offboard['heartbeat_ns']


def _verify_attempt(attempt, *, draft_result=None):
    root = attempt.resolve()
    result_path = root / 'flight/result.json'
    result = _load(result_path) if draft_result is None else draft_result
    scenario_id = result['scenario_id']
    if ((result['schema'], result['basis'], result['scope'], result['retries']) != (
            RESULT_SCHEMA, 'ASSUMED_SIM', 'SITL-only', 0) or type(result['retries']) is not int
            or scenario_id not in scope_api.PROFILES):
        raise ValueError('expected an exact phase-cell collection result')
    inputs = result['inputs']
    scope_path = _checked_file(root, inputs['scope.json'], expected_path='inputs/scope.json')
    scope = scope_api.checked_scope(scope_path, scenario_id=scenario_id)
    full_pack = scenario_id in scope_api.FULL_PACK_SCENARIOS
    direct = scenario_id in scope_api.DIRECT_RTL_SCENARIOS
    if result['scope_sha256'] != scope['scope_sha256']:
        raise ValueError('phase_cell_result_scope_mismatch')
    trace = dict(attempt=str(root), basis='ASSUMED_SIM', scope='SITL-only',
                 scope_sha256=scope['scope_sha256'], cell_id=result['cell_id'], action=result['action'],
                 flight_result_sha256=(artifact(result_path, root)['sha256'] if draft_result is None else None),
                 coverage='unknown')
    if result['status'] != 'collected':
        return dict(trace, reason=result['reason'] or 'phase_cell_not_collected'), None
    _verify_pins(root, inputs, scope)
    source = _load(_checked_file(root, inputs['source.json'], expected_path='inputs/source.json'))
    if set(source['files']) != set(scope_api.SOURCE_FILES):
        raise ValueError('phase_cell_source_receipt_incomplete')
    counter_path = _checked_file(root, inputs['counter.json'], expected_path='inputs/counter.json')
    if 'counter.validation.json' in inputs:
        _checked_file(root, inputs['counter.validation.json'], expected_path='inputs/counter.validation.json')
    elif counter_path.with_suffix('.validation.json').exists():
        raise ValueError('phase_cell_counter_review_unarchived')
    counter = scope_api.check_counter(counter_path, scope)
    if direct and counter.review_sha256 is None:
        raise ValueError('phase_cell_direct_rtl_counter_review_required')
    plan, cell = scope_api.check_plan(scope, *(
        _checked_file(root, inputs[name], expected_path='inputs/' + name)
        for name in ('plan.json', 'plan-review.json', 'plan-evidence')
    ))
    if result['cell_id'] != cell['cell_id'] or result['action'] != cell['action']:
        raise ValueError('phase_cell_result_plan_mismatch')
    mavlink = _checked_file(root, result['mavlink'])
    episodes = list((root / 'flight/episodes').glob('*/mavlink.jsonl'))
    if episodes != [mavlink]:
        raise ValueError('phase_cell_mavlink_not_single_owned_episode')
    rows = read_rows(mavlink)
    decisions = _load(_checked_file(root, result['decisions'], expected_path='decisions.json'))
    groups = ('phase_cell_', 'scenario_native_', 'scenario_sitl_electrical_counter', 'scenario_injected',
              'collector_route_superseded')
    if decisions != [row for row in rows if row.get('message_type', '').startswith(groups)]:
        raise ValueError('phase_cell_decision_archive_differs_from_episode')
    action = cell['action']
    command = _one(rows, 'scenario_native_command')
    handoff = _one(rows, 'scenario_native_handoff')
    superseded = _one(rows, 'collector_route_superseded')
    prearm = _one(rows, 'phase_cell_prearm')
    decision = _one(rows, 'phase_cell_decision')
    wire = _one(rows, 'phase_cell_wire_v2')
    if [row for row in rows if row.get('message_type') == 'phase_cell_abort']:
        raise ValueError('phase_cell_archive_contains_abort')
    wanted = (20, [0] * 7, [4, 5]) if action == 'return' else (176, [1, 4, 6, 0, 0, 0, 0], [4, 6])
    sent = command['sent_monotonic_ns']
    frame_id = decision['frame_id']
    frame_ns = int(frame_id)
    mode_before = scope['handover']['mode_before'] if direct else [4, 3]
    if direct:
        last = _one(rows, 'phase_cell_precommand_reserve')
        stage_mode_ns = _direct_handover_ns(rows, command, handoff, frame_ns, int(last['frame_id']), scope['handover'])
    else:
        stage_mode_ns = _one(rows, 'phase_cell_stage_mode_confirmed', lambda row: row['mode'] == mode_before)['heartbeat_ns']
    settle = _one(rows, 'phase_cell_settle')
    if (settle['end_boot_ms'] - settle['start_boot_ms'] < TOUCHDOWN_SETTLE_S * 1000
            or not handoff['receive_monotonic_ns'] <= settle['start_ns'] <= settle['end_ns']
            or type(sent) is not int or command['ack_result'] != 0 or command['mode_before'] != mode_before
            or command['action'] != action or (command['command'], command['params'], command['expected_mode']) != wanted
            or handoff['status'] != 'confirmed' or handoff['action'] != action or handoff['command'] != wanted[0]
            or handoff['sent_monotonic_ns'] != sent or handoff['expected_mode'] != wanted[2]
            or handoff['ack_monotonic_ns'] != command['ack_monotonic_ns']
            or not 0 <= sent - frame_ns <= MAX_AGE_US * 1000
            or not (stage_mode_ns <= frame_ns < superseded['receive_monotonic_ns'] <= sent
                    <= command['ack_monotonic_ns'] <= handoff['receive_monotonic_ns'] <= settle['end_ns'])
            or superseded['owner'] != 'native' or superseded['phase'] != 'phase_cell'
            or prearm['scope_sha256'] != scope['scope_sha256'] or prearm['peer'] != [1, 1]
            or prearm['px4_revision'] != scope['px4_commit']
            or any(prearm['parameters'].get(name) != value for name, value in scope['parameters'].items())
            or decision['allowed'] is not True or decision['cell_id'] != cell['cell_id'] or decision['action'] != action
            or wire['request']['wire_v'] != 2 or wire['frame_id'] != frame_id or not wire['gaps'].get('l')
            or result['landing']['landed_state'] != 1 or result['landing']['method'] != 'native_' + action):
        raise ValueError('phase_cell_dispatch_contract_unproven')
    if full_pack:
        parameters = BatteryReadback(**prearm['battery_readback'])
        initial = scope['initial_battery']
        if (any(row['message_type'] in ('phase_cell_fault_observed', 'scenario_injected') for row in rows)
                or prearm['generation'] != 0 or not (scope_api.PREARM_FULL_PCT_MIN <= prearm['initial_battery_pct'] <= 100)
                or not 0 <= prearm['receive_monotonic_ns'] - prearm['battery_wire_ns'] <= MAX_AGE_US * 1000
                or parameters.generation != 0
                or (parameters.drain_s, parameters.floor_pct) != (initial['nominal_drain_s'], initial['nominal_floor_pct'])
                or decision['elapsed_s'] * 1000 < decision['origin_boot_ms'] + initial['staging_not_before_ms']):
            raise ValueError('phase_cell_nominal_full_pack_unproven')
        parameter_sha, generation = parameters.parameter_sha256, 0
    else:
        observed = _one(rows, 'phase_cell_fault_observed')
        injected = _one(rows, 'scenario_injected')
        if (observed['generation'] != 1 or observed['battery_pct'] != scope['fault_floor_pct']
                or injected['scheduled_offset_ms'] != scope['inherited_physical_inputs']['at_ms']
                or injected['origin_boot_ms'] != decision['origin_boot_ms']
                or injected['observed_boot_ms'] < injected['origin_boot_ms'] + injected['scheduled_offset_ms']
                or injected['applied']['floor_pct'] != scope['fault_floor_pct'] or injected['applied']['drain_s'] != 1):
            raise ValueError('phase_cell_fault_contract_unproven')
        parameter_sha, generation = observed['parameter_sha256'], 1
    from scripts.x1_phase_cell_scenario import StageFrame, reserve_rejection, stage_rejection

    data = decision['frame']
    frame = StageFrame(**{**data, 'mode': tuple(data['mode'])})
    if stage_rejection(frame, plan['staging'], cell, plan['target'],
                       floor=scope.get('fault_floor_pct'), pad_radius=scope['pad']['radius_m'], direct=direct):
        raise ValueError('phase_cell_staging_contract_unproven')
    package = _load(root / 'inputs/package.json')
    budget = package['budget']
    if reserve_rejection(elapsed_s=decision['elapsed_s'], battery_lower_wh=decision['battery_lower_wh'],
                         counter_used_wh=decision['counter_used_wh'], stage=plan['staging'], budget=budget,
                         scope=scope):
        raise ValueError('phase_cell_reserve_contract_unproven')
    raw = result['raw_logs']
    for kind in ('esc', 'truth'):
        _checked_file(root, raw[kind], expected_path=kind + '.jsonl')
    truth = _verify_raw_capture(root, rows, prearm, settle)
    contact = certify_episode_contact(rows, scope, sent, raw)
    if contact != result['contact'] or contact['state'] != 'certified':
        # The certificate uses tuples in memory and arrays in JSON.
        if scope_api.manifest_bytes(contact) != scope_api.manifest_bytes(result['contact']) or contact['state'] != 'certified':
            raise ValueError('phase_cell_contact_replay_mismatch')
    bound = _one(rows, 'scenario_sitl_electrical_counter', lambda row: row.get('frame_id') == frame_id)
    if (bound['status'] != 'bound' or bound['basis'] != 'ASSUMED_SIM' or bound['scope'] != 'SITL-only'
            or bound['applies'] is not False or bound['bounds_sha256'] != counter.sha256
            or bound['review_sha256'] != counter.review_sha256 or bound['generation'] != generation
            or bound.get('counter_rule') != counter.counter_rule
            or decision['counter_used_wh'] != bound['counter']['used_hj_upper'] / 36.0
            or decision['battery_lower_wh'] != wire['request']['recovery']['b'][0]
            or bound['parameter_sha256'] != parameter_sha
            or bound['counter']['process_boot_sha256'] != prearm['boot_sha256']
            or bound['frame_received_us'] != frame_ns // 1000
            or not 0 <= bound['frame_hrt_us'] - bound['raw_voltage_source_us'] <= MAX_AGE_US
            or not 0 <= bound['frame_hrt_us'] - bound['counter']['source_us'] <= MAX_AGE_US):
        raise ValueError('phase_cell_same_frame_counter_binding_mismatch')
    if full_pack:
        last = _one(rows, 'phase_cell_precommand_reserve')
        last_ns = int(last['frame_id'])
        last_frame = StageFrame(**{**last['frame'], 'mode': tuple(last['frame']['mode'])})
        raw_battery = last['battery']
        identity = SitlIdentity(**raw_battery['identity'])
        sample = RawBatterySample(**{**raw_battery, 'identity': identity})
        stamp = FrameStamp(identity, last['frame_id'], last['frame_hrt_us'], last_ns // 1000,
                           0, parameter_sha, 0)
        battery = (SitlBatteryProducer(identity, identity.boot + '/episode-arm').produce(stamp, parameters, sample)
                   if isinstance(identity.boot, str) else None)
        reading = last.get('counter')
        # NativeHandoffPort timestamps immediately before entering send_native.
        clauses = (
            ('allowed', lambda: last['allowed'] is True),
            ('reason', lambda: last['reason'] is None),
            ('generation', lambda: last['generation'] == 0),
            ('parameter_sha', lambda: last['parameter_sha256'] == parameter_sha),
            ('timestamp_order', lambda: (
                type(last['receive_monotonic_ns']) is int
                and sent <= last_ns <= last['receive_monotonic_ns'] <= command['ack_monotonic_ns']
            )),
            ('frame_age', lambda: last['receive_monotonic_ns'] - last_ns <= MAX_AGE_US * 1000),
            ('identity', lambda: (
                identity.image_id, identity.px4_revision, identity.world_sha256, identity.sysid, identity.compid,
            ) == (scope['image_id'], scope['px4_commit'], scope['world_sha256'], 1, 1)),
            ('identity_boot', lambda: _identity_boot_bound(rows, prearm, identity, scope)),
            ('counter_missing', lambda: isinstance(reading, dict)),
            ('counter_boot_sha', lambda: reading.get('process_boot_sha256') == prearm['boot_sha256']),
            ('counter_arm_us', lambda: reading.get('arm_us') == bound['counter']['arm_us']),
            ('counter_hrt_age', lambda: (
                type(last['frame_hrt_us']) is int and type(reading.get('source_us')) is int
                and 0 <= last['frame_hrt_us'] - reading['source_us'] <= MAX_AGE_US
            )),
            ('counter_host_age', lambda: (
                type(reading.get('host_us')) is int and 0 <= last_ns // 1000 - reading['host_us'] <= MAX_AGE_US
            )),
            ('counter_monotonic', lambda: (
                type(reading.get('used_hj_upper')) is int
                and reading['used_hj_upper'] >= bound['counter']['used_hj_upper']
            )),
            ('battery_unavailable', lambda: battery is not None and battery.b is not None),
            ('battery_wh_mismatch', lambda: list(battery.b) == last['battery_wh']),
            ('elapsed_monotonic', lambda: (
                scope_api.finite(last['elapsed_s']) and last['elapsed_s'] >= decision['elapsed_s']
            )),
            ('battery_floor', lambda: (
                type(last_frame.battery_pct) is int and last_frame.battery_pct >= initial['nominal_floor_pct']
            )),
            ('stage_rejection', lambda: not stage_rejection(
                last_frame, plan['staging'], cell, plan['target'],
                floor=None, pad_radius=scope['pad']['radius_m'], direct=direct,
            )),
            ('reserve_rejection', lambda: not reserve_rejection(
                elapsed_s=last['elapsed_s'], battery_lower_wh=battery.b[0],
                counter_used_wh=reading['used_hj_upper'] / 36.0,
                stage=plan['staging'], budget=budget, scope=scope,
            )),
        )
        for clause, ok in clauses:
            if not ok():
                raise ValueError(f'phase_cell_precommand_reserve_unproven:{clause}')
        bound = {**bound, 'frame_id': last['frame_id'], 'frame_hrt_us': last['frame_hrt_us'],
                 'frame_received_us': last_ns // 1000, 'counter': reading,
                 'raw_voltage_v': sample.voltage_v, 'raw_voltage_source_us': sample.source_us}
    if scenario_id in scope_api.PREDICTION_GATE_SCENARIOS:
        if counter.review_sha256 is None:
            raise ValueError('phase_cell_prediction_counter_review_required')
        comparison = _prediction_reconciliation(root, result, truth, contact, sent, bound, plan)
        if draft_result is None and (
            result.get('prediction_exceeded') is not comparison['prediction_exceeded']
            or result.get('energy_prediction_observation') != comparison['energy_prediction_observation']
        ):
            raise ValueError('phase_cell_prediction_result_mismatch')
        trace.update(comparison)
    trace.update(mavlink=str(mavlink), mavlink_sha256=result['mavlink']['sha256'],
                 touchdown_state=contact['state'], native_send_ns=sent, settle=settle,
                 counter_review_sha256=counter.review_sha256, mode=wanted[2])
    return trace, (result, rows, truth, contact, bound)


def _prediction_reconciliation(root, result, truth, contact, sent, bound, plan):
    """Compare the independently replayed command-to-certified-contact ESC upper bound."""
    esc = result['raw_logs']['esc']
    path = _checked_file(root, esc, expected_path='esc.jsonl')
    energy = audit_native_energy(contact, truth, action=result['action'], sent_ns=sent,
                                 esc_log={**esc, 'path': str(path)}, counter_meta=bound)
    used = energy.get('energy_upper_hj')
    if energy.get('state') != 'covered' or type(used) is not int or used < 0:
        raise ValueError('phase_cell_prediction_counter_uncovered:' + energy.get('reason', 'missing_upper_bound'))
    prediction = plan['energy_prediction']['E_pred_wh']
    return dict(prediction_exceeded=Fraction(used, 36) > Fraction(str(prediction)),
                energy_prediction_observation=dict(E_pred_wh=prediction, energy_upper_hj=used,
                    interval='native command to certified contact', billed_interval_hrt_us=energy['billed_interval_hrt_us']))


# Required native-flight ULog evidence. Raw truth remains an independent join.
ULOG_TOPICS = frozenset({'vehicle_local_position_groundtruth', 'position_setpoint_triplet',
                         'trajectory_setpoint', 'vehicle_status', 'vehicle_local_position',
                         'vehicle_attitude', 'battery_status', 'vehicle_land_detected'})
PHASE_EVIDENCE_TOPICS = ULOG_TOPICS - {'vehicle_attitude', 'battery_status', 'vehicle_land_detected'}
ULOG_MARGIN_US = 2_000_000


def _ulog_evidence_window(trace, truth, contact):
    # The command marker is on the host clock. The last verified truth sample
    # received before it gives a conservative lower bound in PX4 HRT.
    before_send = next((row['hrt_us'] for row in reversed(truth)
                        if row['received_us'] * 1000 < trace['native_send_ns']), None)
    touchdown = contact['touchdown_sample']['hrt_us']
    if before_send is None or not 0 < before_send < touchdown:
        return None
    settle_end = max(touchdown + TOUCHDOWN_SETTLE_S * 1_000_000,
                     trace['settle']['end_boot_ms'] * 1000)
    return before_send - ULOG_MARGIN_US, settle_end + ULOG_MARGIN_US


def _ulog_dropouts(parsed, evidence_window):
    diagnostics = []
    accepted_warnings = set()
    for dropout in parsed.dropouts:
        before, after = dropout.before_hrt_us, dropout.after_hrt_us
        outside = False
        if evidence_window is not None and before is not None and after is not None and before <= after:
            start, end = evidence_window
            outside = after + dropout.duration_ms * 1000 < start or before > end
        diagnostics.append(dict(byte_offset=dropout.byte_offset, bracket_hrt_us=[before, after],
                                duration_ms=dropout.duration_ms, outside_evidence_window=outside))
        if outside:
            accepted_warnings.add(dropout.warning)
    return diagnostics, [warning for warning in parsed.warnings if warning not in accepted_warnings]


def _phase_annotations(root, result, mavlink_sha, ulog, boundaries, *, evidence_window):
    from scripts.analyze_px4_ulog import _parse_internal

    data = ulog.read_bytes()
    sha = scope_api.digest(data)
    if not any(artifact(_checked_file(root, row), root)['sha256'] == sha for row in result['ulogs']):
        raise ValueError('phase_cell_ulog_not_archived')
    parsed = _parse_internal(data, ulog)
    missing = ULOG_TOPICS - {name for name, topic in parsed.topics.items() if topic.rows}
    dropouts, warnings = _ulog_dropouts(parsed, evidence_window)
    if missing or warnings:
        raise ValueError(f'phase_cell_ulog_evidence_incomplete: missing={sorted(missing)}, warnings={warnings}')
    diagnostics = dict(ulog_sha256=sha, ulog_evidence_window_hrt_us=evidence_window, ulog_dropouts=dropouts)
    if boundaries is None:
        return None, diagnostics
    times = {row['timestamp'] for name in PHASE_EVIDENCE_TOPICS for row in parsed.topics[name].rows
             if type(row.get('timestamp')) is int}
    if not isinstance(boundaries, dict):
        raise ValueError('phase_cell_annotation_phase_set_invalid')
    order = ('climb', 'cruise', 'braking', 'terminal') if 'climb' in boundaries else ('cruise', 'braking', 'terminal')
    if set(boundaries) != set(order):
        raise ValueError('phase_cell_annotation_phase_set_invalid')
    last = 0
    for label in order:
        edge = boundaries[label]
        if (not isinstance(edge, list) or len(edge) != 2 or any(type(t) is not int or t not in times for t in edge)
                or not last < edge[0] < edge[1]):
            raise ValueError(f'phase_cell_annotation_needs_ulog_hrt_bracket:{label}')
        last = edge[1]
    return dict(mavlink_sha256=mavlink_sha, ulog_sha256=sha, boundaries_hrt_us=boundaries), diagnostics


def record_phase_windows(attempt, *, observations, ulog):
    """Bind reviewer-marked HRT pairs to the archived inputs and persist exactly once."""
    trace, evidence = verify_attempt(attempt)
    if evidence is None or evidence[0]['action'] != 'return':
        raise ValueError('phase_cell_annotations_require_collected_rtl')
    result, _, truth, contact, _ = evidence
    boundaries = _load(observations)
    if boundaries is None:
        raise ValueError('phase_cell_annotation_phase_set_invalid')
    windows, _ = _phase_annotations(attempt.resolve(), result, trace['mavlink_sha256'], ulog, boundaries,
                                    evidence_window=_ulog_evidence_window(trace, truth, contact))
    destination = attempt.resolve() / 'phase-windows.json'
    with destination.open('xb') as stream:
        stream.write(scope_api.manifest_bytes(windows))
    return destination

def audit_attempt(attempt, *, phase_windows=None, ulog=None, esc_override=None, phase_windows_unreviewed=False):
    trace, evidence = verify_attempt(attempt)
    if evidence is None:
        return trace
    result, _, truth, contact, counter = evidence
    root = attempt.resolve()
    boundaries = None
    if phase_windows is not None or ulog is not None:
        if result['action'] != 'return' or ulog is None:
            raise ValueError('only phase-cell RTL accepts bound ULog and HRT phase annotations')
        windows = _load(phase_windows) if phase_windows is not None else None
        if phase_windows is not None:
            boundaries = windows['boundaries_hrt_us']
            if boundaries is None:
                raise ValueError('phase_cell_annotation_phase_set_invalid')
        bound_windows, diagnostics = _phase_annotations(root, result, trace['mavlink_sha256'], ulog, boundaries,
                                                        evidence_window=_ulog_evidence_window(trace, truth, contact))
        trace.update(diagnostics)
        if phase_windows is not None:
            if windows != bound_windows:
                raise ValueError('phase_cell_annotation_binding_mismatch')
            trace['phase_annotation_sha256'] = scope_api.digest(phase_windows.read_bytes())
    if phase_windows_unreviewed:
        trace['phase_annotation_review'] = 'automatic, review pending'
    esc = result['raw_logs']['esc']
    esc_path = esc_override.resolve() if esc_override is not None else root / esc['path']
    energy = audit_native_energy(contact, truth, action=result['action'], sent_ns=trace['native_send_ns'],
                                 esc_log={**esc, 'path': str(esc_path)}, counter_meta=counter,
                                 rtl_boundaries=boundaries)
    phase = energy.get('rtl_phases', {})
    # An unsigned counter can be replayed for diagnosis without granting coverage.
    reason = (energy.get('reason') or ('phase_windows_review_pending' if phase_windows_unreviewed else None)
              or ('counter_review_pending' if counter['review_sha256'] is None else None)
              or (phase.get('reason', 'rtl_phase_boundaries_missing')
                  if result['action'] == 'return' and phase.get('state') != 'observed_path_only' else None))
    if reason is not None:
        # Diagnostics only: no energy or power number may be read off an uncovered/unapproved audit.
        numeric = ('energy_upper_hj', 'peak_pack_power_upper_w', 'energy_wh', 'duration_s', 'power_w')
        energy = {key: value for key, value in energy.items() if key not in numeric and not key.endswith(('_hj', '_wh'))}
        energy['state'] = 'unknown'
        if isinstance(energy.get('rtl_phases'), dict):
            energy['rtl_phases'] = {k: v for k, v in energy['rtl_phases'].items() if k in ('state', 'reason')}
    return dict(trace, energy=energy, coverage='observed_path_only' if reason is None else 'unknown', reason=reason)
