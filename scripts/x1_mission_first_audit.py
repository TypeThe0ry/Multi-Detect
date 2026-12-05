"""Host-side accounting for policy receipts, independent of the training oracle."""
import re
from collections import Counter

IDENTITY = ('policy_id', 'template_sha256', 'scope_sha256')
COUNTS = ('eligible', 'candidate', 'admitted', 'blocked', 'evidence_missing')
CHECKS = ('unexpected_policy', 'audit_errors', 'illegal_admissions')
SOFT = frozenset({
    'current_fw_airspeed_limit', 'energy_or_reserve_limit', 'time_or_reserve_limit',
    'unverified_clearance', 'predicted_transition_agl_limit', 'landing_site_unverified',
})
ADMITTED = frozenset({'continued', 'installed', 'accepted_unconfirmed', 'sent_unconfirmed'})
POLICY_REASON = 'accepted_under_mission_first'


def _name(value):
    return isinstance(value, str) and bool(value)


def _names(value):
    return isinstance(value, list) and all(map(_name, value))


def _ticket(row):
    return tuple(row.get(field) for field in ('run_id', 'request_id', 'action'))


def _recorded(rows):
    index = {}
    requests = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('invalid mission-first receipt')
        key = _ticket(row)
        if not (_name(key[0]) and _name(key[1]) and (key[2] is None or _name(key[2]))) or key[:2] in requests:
            raise ValueError('duplicate or invalid mission-first ticket')
        requests.add(key[:2])
        index[key] = row
    return index


def verify_receipts(events, receipts):
    """Require a bijection and exact values, allowing only sink-specific metadata."""
    expected, observed = _recorded(events), _recorded(receipts)
    metadata = {'kind', 'suppressed', 'message_type', 'receive_monotonic_ns', 'receive_wall_time'}
    if not expected or expected.keys() != observed.keys() or any(
        {k: v for k, v in row.items() if k not in metadata} !=
        {k: v for k, v in observed[key].items() if k not in metadata}
        for key, row in expected.items()
    ):
        raise ValueError('mission-first event log and receipts disagree')


def _audit_codes(value):
    if not isinstance(value, list) or any(
        not isinstance(item, dict) or not _name(item.get('code')) or not _names(item.get('evidence_codes'))
        or not item['evidence_codes'] for item in value
    ):
        raise ValueError('invalid mission-first relaxation list')
    return [item['code'] for item in value]


def _policy_key(policy):
    if not isinstance(policy, dict) or not _name(policy.get('policy_id')) or any(
        not isinstance(policy.get(k), str) or not re.fullmatch('[a-f0-9]{64}', policy[k]) for k in IDENTITY[1:]
    ):
        raise ValueError('missing or invalid mission-first policy identity')
    return tuple(policy[k] for k in IDENTITY)


def summarize_receipts(trace, *, case_id, policy_enabled, events=None, event_errors=0,
                       abstention_ids=None):
    """Keep policy evidence outside oracle-derived metrics and labels."""
    counts = dict.fromkeys((*CHECKS, 'tickets', 'evaluated', 'relaxations', 'matched'), 0)
    counts['audit_errors'] = event_errors
    if abstention_ids is not None:
        counts['verified_abstentions'] = 0
    groups = {}
    seen = set()
    receipts = [r for r in trace if isinstance(r, dict) and r.get('kind') == 'receipt']
    if policy_enabled:
        try:
            verify_receipts(events or [], receipts)
        except ValueError:
            counts['audit_errors'] += 1
    elif events is not None:
        counts['unexpected_policy'] += 1

    identities = set()
    for row in receipts:
        counts['tickets'] += 1
        policy = row.get('mission_first_policy')
        audit = row.get('mission_first_audit')
        relaxed_receipt = row.get('policy_reason') == POLICY_REASON
        if not policy_enabled:
            if any(field in row for field in ('mission_first_policy', 'mission_first_audit',
                                              'mission_first_evaluated', 'policy_reason')):
                counts['unexpected_policy'] += 1
            if isinstance(audit, dict) and isinstance(audit.get('relaxed'), list):
                counts['relaxations'] += len(audit['relaxed'])
            counts['relaxations'] += relaxed_receipt
            continue
        try:
            ident = _policy_key(policy)
            identities.add(ident)
            evaluated = row.get('mission_first_evaluated')
            if evaluated is False and 'mission_first_audit' not in row and not relaxed_receipt:
                if (abstention_ids is not None and row['request_id'] in abstention_ids
                        and row.get('status') == 'rejected'
                        and row.get('reason') == 'visible_v2_candidate_mismatch'
                        and not row.get('native_commands')):
                    counts['verified_abstentions'] += 1
                elif _installed_retask(row):
                    # The scoped retask gate is a separate admission path; verify_receipts has already
                    # bound this receipt to its durable installed event row.
                    counts['verified_retasks'] = counts.get('verified_retasks', 0) + 1
                continue
            if evaluated is not True or _policy_key(audit) != ident:
                raise ValueError('missing or mismatched mission-first audit')
            counts['evaluated'] += 1
            admitted = _audit_codes(audit.get('relaxed'))
            proposed = _audit_codes(audit.get('candidate_relaxations'))
            blockers, eligible = audit.get('blocking_reasons'), audit.get('eligible_relaxations')
            hard = audit.get('hard')
            first = audit.get('legacy_first_veto')
            if (not _names(blockers) or not _names(eligible) or type(hard) is not bool
                    or 'legacy_first_veto' not in audit or (first is not None and not _name(first))):
                raise ValueError('incomplete mission-first gate audit')
            effect = row.get('status') in ADMITTED
            evaluation = audit.get('evaluation')
            reasons = evaluation.get('reasons') if isinstance(evaluation, dict) else None
            if not isinstance(reasons, list) or any(
                not isinstance(reason, dict) or not _name(reason.get('code')) for reason in reasons
            ):
                raise ValueError('missing mission-first evidence classification')
            counts['illegal_admissions'] += bool(
                admitted and (not effect or row.get('action') != 'continue'
                              or row.get('reason') != 'no_new_command' or not set(admitted) <= SOFT)
                or effect and (hard or blockers or any(r.get('level') in {'hard', 'keep'} for r in reasons))
                or hard and row.get('status') != 'rejected'
            )
            counts['relaxations'] += len(admitted)
            if relaxed_receipt != bool(admitted) or (set(admitted) | set(proposed)) - set(eligible):
                raise ValueError('receipt and relaxation candidates disagree')
            duplicates = Counter(admitted + proposed)
            classified_blockers = {r['code'] for r in reasons if r.get('level') in {'hard', 'keep'}}
            blocked = set(blockers) | classified_blockers | set(proposed)
            codes = set(eligible) | blocked | set(duplicates)
            missing = {r['code'] for r in reasons if r['code'].endswith('_unknown')}
            evidence_by_gate = {entry['code']: set(entry['evidence_codes']) for field in
                                ('relaxed', 'candidate_relaxations') for entry in audit[field]}
            action, phase = row.get('action'), row.get('phase')
            if (action is not None and not _name(action)) or (phase is not None and not _name(phase)):
                raise ValueError('invalid policy audit dimensions')
            for code in codes | missing:
                key = (*_ticket(row), code)
                if key in seen or duplicates[code] > 1:
                    counts['audit_errors'] += 1
                    continue
                seen.add(key)
                counts['matched'] += code in admitted
                group = (*ident, case_id, action or 'unknown', phase or 'unknown', code)
                values = groups.setdefault(group, Counter())
                values.update(eligible=int(code in eligible), candidate=int(code in duplicates),
                              admitted=int(code in admitted), blocked=int(code in blocked),
                              evidence_missing=int(code in missing or bool(missing & evidence_by_gate.get(code, set()))))
        except (TypeError, ValueError):
            counts['audit_errors'] += 1
    if policy_enabled and (len(identities) != 1 or not _covered(counts)):
        counts['audit_errors'] += 1
    if counts['audit_errors']:
        # A mismatched or unavailable durable stream is never reported as 100% coverage.
        counts['matched'] = 0
    dimensions = (*IDENTITY, 'scenario', 'action', 'phase', 'reason')
    return {'line': 'mission-first' if policy_enabled else 'legacy', **counts,
            'policies': [dict(zip(IDENTITY, identity)) for identity in sorted(identities)],
            'groups': [{**dict(zip(dimensions, key)), **{name: group[name] for name in COUNTS}}
                       for key, group in sorted(groups.items())]}


def _installed_retask(row):
    admission = row.get('retask_admission')
    return (row.get('action') == 'retask' and row.get('status') == 'installed'
            and row.get('reason') == 'mission_plan_replaced' and isinstance(admission, dict)
            and admission.get('key') == ['retask', row.get('event_id')])


def _covered(stats):
    if stats.get('verified_retasks', 0) > 0:
        return True
    if 'verified_abstentions' in stats:
        # Every ticket is either a verified abstention or fully evaluated against the policy audit (an admitted return).
        return stats['tickets'] > 0 and stats['verified_abstentions'] + stats['evaluated'] == stats['tickets']
    return stats['evaluated'] > 0


def passed(stats):
    return (not any(stats[key] for key in CHECKS) and stats['matched'] == stats['relaxations']
            and (_covered(stats) if stats['line'] == 'mission-first' else stats['relaxations'] == 0))
