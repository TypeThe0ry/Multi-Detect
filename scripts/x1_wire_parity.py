#!/usr/bin/env python3
"""Compare X1 v2 selectors and source-frame admission from a decisions.jsonl trace."""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if __name__ == '__main__':
    sys.path[:0] = [str(ROOT), str(ROOT / 'src')]

from multidetect.autonomy.serialization import canonical_sha256, strict_json_loads
from multidetect.autonomy.x1_perception_tools import RETASK_PREFETCH_TOOLS, TOOL_SCHEMA
from multidetect.autonomy.x1_request_wire import parse_x1_request
from multidetect.autonomy.x1_visible_evidence import project_v2, visible_selection_audit
from scripts.build_x1_flight_loop_sft import policy
from scripts.x1_closed_loop_harvest import gate_visible_selection

ACTIVE = {'land-now', 'return'}
LIVE_VETO = {
    'decision_timeout', 'decision_or_frame_stale', 'superseded_mission_or_event',
    'preempted_by_event', 'deferred_preempted', 'visible_v2_live_binding_changed', 'native_handoff_required',
    'native_handoff_not_available', 'px4_owns_or_flight_state_unknown', 'retask_candidate_stale',
    'cadence_step_changed', 'cadence_mode_changed', 'cadence_revision_changed',
    'cadence_flight_state_changed', 'event_step_changed', 'event_mode_changed', 'event_revision_changed',
}


def outbound_request(row):
    body = strict_json_loads(row['body_json'], name='X1 outbound body')
    user, = (message['content'] for message in body['messages'] if message['role'] == 'user')
    return parse_x1_request(user)['request']


def builder_key(request):
    projected = project_v2(request)
    reply = policy(request)
    if reply is None:
        return None
    action = reply['action']
    if action not in projected:
        raise ValueError('builder chose an action outside its projection')
    candidate_id = request['retask_menu']['id'] if action == 'retask' else 0 if action in ACTIVE else None
    return [action, candidate_id]


def ticket_key(request):
    return [request['request_id'], request['event_id'], request['state']['mission_id'],
            request['state']['revision'], request['remaining_plan_sha256']]


def _verify_host_prefetch(entries, frozen, terminal):
    (host_at, host), = entries['host_prefetch']
    (sent_at, sent), = entries['host_model_sent']
    (result_at, result), = entries['host_model_result']
    perception = terminal['perception']
    if not (host_at < sent_at < result_at and host['host_prefetch'] is True and host['model_called'] is False
            and 'body_json' not in host and 'model_output' not in host
            and 'r' in frozen.get('recovery', {}) and 'retask_menu' in frozen
            and host['request_sha256'] == canonical_sha256(frozen)
            and host['perception_sha256'] == canonical_sha256(perception)
            and canonical_sha256(sent['request']) == canonical_sha256(terminal)
            and type(result['call_index']) is int and result['call_index'] == len(RETASK_PREFETCH_TOOLS)
            and perception['schema'] == TOOL_SCHEMA and perception['state_sha256'] == canonical_sha256(frozen['state'])
            and type(perception['call_index']) is int and perception['call_index'] == len(RETASK_PREFETCH_TOOLS)
            and type(perception['calls_remaining']) is int and perception['calls_remaining'] == 0
            and perception['tools'] == []):
        raise ValueError('host prefetch does not bind the terminal model turn')

    rendered = host['rendered_ms']
    if type(rendered) is not int or not frozen['state']['t_ms'] <= rendered < frozen['deadline_ms']:
        raise ValueError('host prefetch render timestamp outside ticket')
    previous = frozen['state']['t_ms']
    for i, (tool, read, row) in enumerate(zip(RETASK_PREFETCH_TOOLS, host['reads'], perception['results'], strict=True)):
        start, end, captured = read['started_ms'], read['completed_ms'], read['captured_ms']
        age = row['age_ms']
        if not (type(read['call_index']) is int and read['call_index'] == i and read['tool'] == row['tool'] == tool
                and row['schema'] == TOOL_SCHEMA and type(start) is int and type(end) is int
                and previous <= start <= end <= rendered and read['result_sha256'] == canonical_sha256(row)
                and ((captured is None and age is None and row['ok'] is False)
                     or (type(captured) is int and 0 <= captured <= end
                         and type(age) is int and age == rendered - captured))
                and (row['ok'] is False or (row['ok'] is True and row['error'] is None
                     and isinstance(row['data'], dict) and 0 <= age <= 1000
                     and (row['source'] != 'fault' or row['data']['captured_ms'] == captured)))):
            raise ValueError('host prefetch reading mismatch')
        previous = end

    receipt, = entries['receipt']
    # A window can close before the reply reaches admission. Any reply that reached
    # admission carries the digest in the same receipt copied to the durable sink.
    if ('host_prefetch' in receipt or 'host_prefetch_sha256' in receipt
            or receipt.get('status') != 'rejected' or 'wire' in receipt):
        if receipt.get('host_prefetch') is not True or receipt.get('host_prefetch_sha256') != canonical_sha256(host):
            raise ValueError('host prefetch receipt fingerprint mismatch')
        if not (result_at < entries['host_receipt_position'][0] and result.get('backend_error') is None
                and isinstance(result.get('model_output'), str)):
            raise ValueError('host prefetch receipt does not follow a model result')
        # Existing evidence-follow verification also checks these against the separately
        # recorded finding. Here bind the receipt's readings to the exact prompt bytes.
        injected = [row for row in perception['results'] if row['ok'] and row['source'] == 'fault']
        if canonical_sha256(receipt.get('injected_tool_results', [])) != canonical_sha256(injected):
            raise ValueError('host prefetch receipt tool results mismatch')


def parity_report(trace):
    tickets = defaultdict(lambda: defaultdict(list))
    errors = []
    for position, row in enumerate(trace):
        kind = row.get('kind')
        if kind not in {'turn_sent', 'turn_result', 'host_prefetch', 'wire_v2_source', 'receipt'}:
            continue
        if kind == 'turn_sent':
            try:
                request = outbound_request(row)
                if request.get('wire_v') != 2:
                    continue
                index = row['call_index']
                if (request['request_id'] != row['request_id'] or type(index) is not int or index < 0):
                    raise ValueError('outbound identity mismatch')
                request_id = request['request_id']
                tickets[request_id]['host_model_sent'].append((position, row))
                row = (index, request)
            except (ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
                errors.append(f'{row.get("request_id")}: {exc}')
                continue
        else:
            request_id = row.get('request_id')
            if kind in {'host_prefetch', 'turn_result'}:
                if not isinstance(request_id, str) or not request_id:
                    if kind == 'host_prefetch':
                        errors.append('host prefetch missing request identity')
                    continue
                tickets[request_id]['host_prefetch' if kind == 'host_prefetch' else 'host_model_result'].append(
                    (position, row))
                continue
            if kind == 'receipt':
                tickets[request_id]['host_receipt_position'].append(position)
        tickets[request_id][kind].append(row)

    rows = []
    for request_id, entries in tickets.items():
        turns = entries['turn_sent']
        host = bool(entries['host_prefetch'])
        if not turns:
            if host or any('host_prefetch_sha256' in receipt for receipt in entries['receipt']):
                errors.append(f'{request_id}: host prefetch missing outbound model turn')
            continue
        base = terminal = None
        comparison = {'request_id': request_id, 'status': 'unverified'}
        try:
            turns.sort(key=lambda turn: turn[0])
            if [index for index, _ in turns] != ([len(RETASK_PREFETCH_TOOLS)] if host else list(range(len(turns)))):
                raise ValueError('duplicate or missing outbound turns')
            base, terminal = turns[0][1], turns[-1][1]
            comparison.update(ticket=ticket_key(base), builder=builder_key(terminal))
            gate = visible_selection_audit(gate_visible_selection(base, terminal))
            comparison['gate'] = gate['key']
            source, = entries['wire_v2_source']
            frozen = {k: v for k, v in base.items() if k != 'perception'}
            if source['request_sha256'] != canonical_sha256(frozen):
                raise ValueError('source fingerprint mismatch')
            if host:
                _verify_host_prefetch(entries, frozen, terminal)
                comparison['host_prefetch'] = True
            elif any('host_prefetch' in receipt or 'host_prefetch_sha256' in receipt
                     for receipt in entries['receipt']):
                raise ValueError('receipt missing host prefetch transcript')
            executor = source['effective']
            comparison.update(frame_id=source['frame_id'], executor=executor, source_reason=source['reason'])
            if (comparison['builder'] != gate['key'] or gate['key'] != executor
                    or any(gate[field] != source[field] for field in ('key', 'candidates', 'blocking_reasons'))):
                comparison['status'] = 'mismatch'
            else:
                comparison['status'] = 'match'
            if len(entries['receipt']) > 1:
                raise ValueError('duplicate receipts')
            if entries['receipt'] and entries['receipt'][0].get('reason') in LIVE_VETO:
                comparison['live_veto'] = entries['receipt'][0]['reason']
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
            comparison.update(status='unverified', error=str(exc))
        rows.append(comparison)
    counts = Counter(row['status'] for row in rows)
    return {'tickets': len(rows), 'matches': counts['match'], 'differences': counts['mismatch'],
            'unverified': counts['unverified'], 'live_vetoes': sum('live_veto' in row for row in rows),
            'errors': errors, 'passed': bool(rows) and not errors and counts['match'] == len(rows), 'rows': rows}


def native_chains(trace, handoffs):
    """Bind a receipt to only the send and newer PX4 readback for that command."""
    from multidetect.sim_teacher.x1_native_handoff import (
        ACK_ACCEPTED, AUTO_LAND, AUTO_RTL, MAV_CMD_DO_SET_MODE, MAV_CMD_NAV_RETURN_TO_LAUNCH,
    )

    send_counts = Counter(command.get('sent_monotonic_ns') for row in trace
                          if row.get('kind') == 'receipt' for command in row.get('native_commands', ()))
    ticket_counts = Counter(row.get('request_id') for row in trace if row.get('kind') == 'receipt')
    chains = []
    for row in trace:
        action = row.get('action')
        if row.get('kind') != 'receipt' or action not in ACTIVE:
            continue
        scope = row.get('native_commands', ())
        command = scope[0] if len(scope) == 1 else {}
        sent, ack = command.get('sent_monotonic_ns'), command.get('ack_monotonic_ns')
        result = command.get('ack_result')
        observed = [item for item in handoffs if sent is not None and item.get('sent_monotonic_ns') == sent]
        readback = observed[0] if len(observed) == 1 else {}
        read_ns = readback.get('readback_monotonic_ns')
        expected = list(AUTO_RTL if action == 'return' else AUTO_LAND)
        expected_command = MAV_CMD_NAV_RETURN_TO_LAUNCH if action == 'return' else MAV_CMD_DO_SET_MODE
        confirmed = (
            ticket_counts[row.get('request_id')] == 1 and send_counts[sent] == 1
            and row.get('status') == 'accepted_unconfirmed'
            and command.get('action') == readback.get('action') == action
            and type(result) is int and result in ACK_ACCEPTED and readback.get('ack_result') == result
            and readback.get('ack_monotonic_ns') == ack
            and all(type(t) is int for t in (sent, ack, read_ns)) and 0 < sent <= ack < read_ns
            and command.get('command') == readback.get('command') == expected_command
            and command.get('expected_mode') == readback.get('observed_mode') == expected
            and command.get('mode_before') != expected and readback.get('status') == 'confirmed'
            and readback.get('reason') == 'mode_observed'
        )
        chains.append({'request_id': row.get('request_id'), 'action': action, 'admission': row.get('status'),
                       'reason': row.get('reason'), 'sends': list(scope), 'readback': observed,
                       'confirmed_transition': confirmed})
    return chains


def scoped_retask_chain(trace, markers, parity):
    """Join the five SITL witnesses on the installed ticket and full digests."""
    from dataclasses import asdict

    from multidetect.autonomy.mission_plan import validate_mission_plan
    from multidetect.autonomy.x1_retask_menu import SURVEY_RECIPE_ID, menu, recipe
    from scripts.verify_x1_evidence_follow import _detection_identity, _tools_match

    def one(rows):
        row, = rows
        return row

    stage = 'admission'
    try:
        receipt = one(row for row in trace if row.get('kind') == 'receipt'
                      and row.get('action') == 'retask' and row.get('status') == 'installed')
        rid = receipt['request_id']
        admission = receipt['retask_admission']
        expected = ['retask', SURVEY_RECIPE_ID]
        stage = 'parity_and_recipe'
        match = one(row for row in parity['rows'] if row['request_id'] == rid)
        if not (match['status'] == 'match' and 'live_veto' not in match
                and match['builder'] == match['gate'] == match['executor'] == admission['key'] == expected):
            raise ValueError(stage)
        sent = sorted((row for row in trace if row.get('kind') == 'turn_sent' and row.get('request_id') == rid),
                      key=lambda row: row['call_index'])
        base = outbound_request(sent[0])
        terminal = outbound_request(sent[-1])
        key = ticket_key(base)
        body = strict_json_loads(receipt['wire'], name='retask admission')
        public_plan = recipe(SURVEY_RECIPE_ID)
        plan = validate_mission_plan(public_plan, capabilities=frozenset(base['capabilities']))
        plan_sha = canonical_sha256(asdict(plan))
        wire_sha = canonical_sha256(public_plan)
        forecasts = [row for row in markers if row.get('message_type') == 'scenario_deferred_forecast'
                     and list(row.get('request_key', ()))[:4] == key[:4]]
        deferred = bool(forecasts)
        if deferred and len(forecasts) != 1:
            raise ValueError(stage)
        forecast = forecasts[0] if deferred else None
        admission_key = list(admission['request_key'])
        request_key_ok = (
            (admission_key[:4] == key[:4] and admission_key == list(forecast['request_key']))
            if deferred else admission_key == key
        )
        if not (base['retask_menu'] == terminal['retask_menu'] == menu(SURVEY_RECIPE_ID)
                and base['recovery']['r'][0] == SURVEY_RECIPE_ID and base['recovery']['r'][-1] == 15
                and body['action'] == 'retask' and body['params']['plan'] == public_plan
                and [body[k] for k in ('request_id', 'event_id', 'mission_id', 'revision')] == key[:4]
                and match['ticket'] == key and request_key_ok
                and str(admission['source_frame_id']) == str(match['frame_id'])
                and admission['plan_sha256'] == plan_sha and admission['wire_plan_sha256'] == wire_sha
                and receipt['basis'] == receipt['motion_proof']['basis'] == 'ASSUMED_SIM'
                and receipt['motion_proof']['decision_digest'] == canonical_sha256(body)):
            raise ValueError(stage)

        stage = 'target_and_tools'
        request_marker = one(row for row in markers if row.get('message_type') == 'scenario_decision_request'
                             and row['request']['request_id'] == rid)
        observation = request_marker['request']['scenario_observation']
        captured = observation['t_ms']
        event_t_ms = observation.get('first_seen_ms') if deferred else captured
        if deferred and type(event_t_ms) is not int:
            raise ValueError(stage)
        snapshot = base['state']
        observed = one(row for row in markers if row.get('message_type') == 'scenario_observed'
                       and row.get('fault') == 'target_found' and row.get('source') == 'fault'
                       and _detection_identity(row['observed_value']) == _detection_identity(observation))
        if not (base.get('trigger', 'event') == 'event' and observation['source'] == 'fault'
                and any(e['id'] == key[1] and e['type'] == 'target_found' and e['source'] == 'fault'
                        and e['t_ms'] == event_t_ms for e in snapshot['events'])
                and 0 <= snapshot['t_ms'] - captured <= 500
                and observed['receive_monotonic_ns'] < request_marker['receive_monotonic_ns']
                and _tools_match(receipt, observation, scoped=True)
                and _tools_match({'injected_tool_results': terminal['perception']['results']}, observation,
                                 scoped=True)):
            raise ValueError(stage)

        stage = 'install_and_readback'
        def ticket_marker(kind, expected_key=key):
            return one(row for row in markers if row.get('message_type') == kind
                       and list(row.get('request_key', ())) == expected_key)

        if deferred:
            cas = ticket_marker('scenario_visible_pr2d_cas', admission_key)
            readback = ticket_marker('scenario_visible_pr2d_installed_readback', admission_key)
            offer = ticket_marker('scenario_visible_pr2d', [*key[:4], cas['previous_suffix_sha256']])
        else:
            offer = ticket_marker('scenario_visible_pr2d')
            cas = ticket_marker('scenario_visible_pr2d_cas')
            readback = ticket_marker('scenario_visible_pr2d_installed_readback')
        replaced = one(row for row in markers if row.get('message_type') == 'scenario_plan_replaced'
                       and row.get('request_id') == rid)
        suffix = admission['suffix_sha256']
        installed = offer['install_cas']
        install_fields = ('previous_revision', 'previous_suffix_sha256', 'revision', 'boundary',
                          'suffix_sha256', 'active_command', 'terminal_primitive', 'home_ne_amsl')
        if deferred:
            j_ok = (
                forecast['basis'] == 'ASSUMED_SIM'
                and list(forecast['forecast_j']) == base['recovery']['r'][1:]
                and len(offer['j']) == 5 and offer['j'][-1] == 15
                and offer['j'][1] <= forecast['forecast_j'][1]
                and offer['j'][3] <= forecast['forecast_j'][3]
            )
            suffix_ok = isinstance(installed['previous_suffix_sha256'], str) and bool(installed['previous_suffix_sha256'])
            order_ok = (
                forecast['receive_monotonic_ns'] <= request_marker['receive_monotonic_ns']
                < offer['receive_monotonic_ns'] <= cas['receive_monotonic_ns']
                <= replaced['receive_monotonic_ns'] < readback['receive_monotonic_ns']
            )
        else:
            j_ok = list(offer['j']) == base['recovery']['r'][1:]
            suffix_ok = installed['previous_suffix_sha256'] == key[4]
            order_ok = (
                offer['receive_monotonic_ns'] <= request_marker['receive_monotonic_ns']
                < cas['receive_monotonic_ns'] <= replaced['receive_monotonic_ns']
                < readback['receive_monotonic_ns']
            )
        if not (offer['basis'] == cas['basis'] == readback['basis'] == 'ASSUMED_SIM'
                and offer['plan_sha256'] == replaced['plan_sha256'] == plan_sha
                and str(offer['frame_id']) == str(match['frame_id'])
                and j_ok
                and all(cas[field] == installed[field] for field in install_fields)
                and installed['previous_revision'] == replaced['previous_revision'] == key[3]
                and suffix_ok
                and installed['revision'] == replaced['revision'] == readback['revision'] == key[3] + 1
                and installed['boundary'] == replaced['step_index']
                and installed['suffix_sha256'] == readback['suffix_sha256'] == suffix
                and readback['active_command'] == installed['active_command']
                and readback['terminal_home_ne_amsl'] == installed['home_ne_amsl']
                and cas['status'] == 'installed_slot_awaiting_readback'
                and order_ok):
            raise ValueError(stage)
        return {'confirmed_install': True, 'basis': 'ASSUMED_SIM', 'ticket': key,
                'candidate': expected, 'plan_sha256': plan_sha, 'wire_plan_sha256': wire_sha,
                'suffix_sha256': suffix}
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, RecursionError):
        return {'confirmed_install': False, 'basis': 'ASSUMED_SIM', 'missing_or_invalid': stage}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('trace', type=Path)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args(argv)
    with args.trace.open(encoding='utf-8') as source:
        report = parity_report([strict_json_loads(line, name='decisions.jsonl row') for line in source if line.strip()])
    text = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + '\n'
    if args.output is None:
        print(text, end='')
    else:
        args.output.write_text(text, encoding='utf-8')
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
