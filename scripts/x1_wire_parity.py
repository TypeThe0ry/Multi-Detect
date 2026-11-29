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
from multidetect.autonomy.x1_request_wire import parse_x1_request
from multidetect.autonomy.x1_visible_evidence import project_v2, visible_selection_audit
from scripts.build_x1_flight_loop_sft import policy
from scripts.x1_closed_loop_harvest import gate_visible_selection

ACTIVE = {'land-now', 'return'}
LIVE_VETO = {
    'decision_timeout', 'decision_or_frame_stale', 'superseded_mission_or_event',
    'preempted_by_event', 'visible_v2_live_binding_changed', 'native_handoff_required',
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


def parity_report(trace):
    tickets = defaultdict(lambda: defaultdict(list))
    errors = []
    for row in trace:
        kind = row.get('kind')
        if kind not in {'turn_sent', 'wire_v2_source', 'receipt'}:
            continue
        if kind == 'turn_sent':
            try:
                request = outbound_request(row)
                if request.get('wire_v') != 2:
                    continue
                index = row['call_index']
                if (request['request_id'] != row['request_id'] or type(index) is not int or index < 0):
                    raise ValueError('outbound identity mismatch')
                row = (index, request)
                request_id = request['request_id']
            except (ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
                errors.append(f'{row.get("request_id")}: {exc}')
                continue
        else:
            request_id = row.get('request_id')
        tickets[request_id][kind].append(row)

    rows = []
    for request_id, entries in tickets.items():
        turns = entries['turn_sent']
        if not turns:
            continue
        base = terminal = None
        comparison = {'request_id': request_id, 'status': 'unverified'}
        try:
            turns.sort(key=lambda turn: turn[0])
            if [index for index, _ in turns] != list(range(len(turns))):
                raise ValueError('duplicate or missing outbound turns')
            base, terminal = turns[0][1], turns[-1][1]
            comparison.update(ticket=ticket_key(base), builder=builder_key(terminal))
            gate = visible_selection_audit(gate_visible_selection(base, terminal))
            comparison['gate'] = gate['key']
            source, = entries['wire_v2_source']
            frozen = {k: v for k, v in base.items() if k != 'perception'}
            if source['request_sha256'] != canonical_sha256(frozen):
                raise ValueError('source fingerprint mismatch')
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
