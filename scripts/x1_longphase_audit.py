"""Audit archived long-57 RTL and optional phase measurements without signing."""

import argparse
from hashlib import sha256
import json
from math import hypot
from pathlib import Path

from multidetect.autonomy.serialization import strict_json_loads
from scripts.x1_long57_transit_audit import read_attempt
from scripts.x1_mc_native_energy import audit_native_energy


def _digest(path):
    with path.open('rb') as stream:
        return sha256_stream(stream)


def sha256_stream(stream):
    digest = sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b''):
        digest.update(chunk)
    return digest.hexdigest()


def _clock_range(previous, value):
    if previous is None:
        return [value, value]
    return [min(previous[0], value), max(previous[1], value)]


def inventory(path, kind):
    """Fingerprint the raw bytes and clocks without inferring an episode join."""
    digest = sha256()
    rows = samples = boot_rows = 0
    hrt_range = host_range = None
    with path.open('rb') as stream:
        for raw in stream:
            digest.update(raw)
            row = strict_json_loads(raw, name=str(path))
            rows += 1
            boot_rows += bool(row.get('process_boot_sha256'))
            if kind == 'esc':
                host = row['end_us']
                timestamps = [sample[0] for sample in row['samples']]
            else:
                host = row['received_us']
                timestamps = [row['row']['timestamp']]
            host_range = _clock_range(host_range, host)
            samples += len(timestamps)
            for timestamp in timestamps:
                hrt_range = _clock_range(hrt_range, timestamp)
    return dict(path=str(path.resolve()), sha256=digest.hexdigest(), rows=rows,
                process_bound_rows=boot_rows, samples=samples, host_us=host_range, hrt_us=hrt_range)


def _rtl_trace(path, expected_sha):
    digest = sha256()
    commands = []
    truth = []
    counters = []
    with path.open('rb') as stream:
        for raw in stream:
            digest.update(raw)
            row = json.loads(raw)
            kind = row.get('message_type')
            if kind == 'scenario_visible_truth_sample':
                truth.append(row)
            elif kind == 'scenario_native_command':
                commands.append(row)
            elif kind == 'scenario_sitl_electrical_counter' and row.get('status') == 'bound':
                counters.append(row)
    if digest.hexdigest() != expected_sha:
        raise ValueError('episode MAVLink bytes changed between audit passes')
    return commands, truth, counters


def audit_attempt(attempt, *, phase_windows=None, ulog=None, esc_override=None):
    replay = read_attempt(attempt)
    result_path = attempt / 'flight/result.json'
    flight = result_path.read_bytes()
    handoff = json.loads(flight).get('flight', {}).get('native_handoff') or {}
    contact = handoff.get('touchdown_certification') or {}
    commands, truth, counters = _rtl_trace(Path(replay['mavlink']), replay['mavlink_sha256'])
    result = {key: replay[key] for key in (
        'attempt', 'mavlink', 'mavlink_sha256', 'template_sha256', 'schedule_sha256', 'dem_sha256',
        'ticket', 'recovery_preview', 'recorded_mc_phase_inputs',
    )}
    result.update(basis='ASSUMED_SIM', scope='SITL-only', flight_result_sha256=sha256(flight).hexdigest(),
                  touchdown_state=contact.get('state'), touchdown_reason=contact.get('reason'),
                  native_commands=len(commands), truth_samples=len(truth), bound_counter_rows=len(counters),
                  coverage='unknown', reason=None)
    sent = [row for row in commands if row.get('sent_monotonic_ns') is not None]
    if len(sent) != 1:
        return dict(result, reason='exactly_one_native_send_required')
    command = sent[0]
    sent_ns = command['sent_monotonic_ns']
    result['native_send_ns'] = sent_ns
    if (command.get('action') != 'return' or command.get('command') != 20
            or command.get('ack_result') != 0 or handoff.get('action') != 'return'
            or handoff.get('confirmed') is not True or handoff.get('landed_by_native') is not True):
        return dict(result, reason='native_rtl_send_ack_mode_or_landing_unproven')
    if type(sent_ns) is not int or sent_ns <= 0:
        return dict(result, reason='native_command_clock_missing')
    before = next((row for row in reversed(truth) if row['received_us'] * 1000 < sent_ns), None)
    if before is not None:
        result['last_truth_before_command'] = dict(
            hrt_us=before['hrt_us'], host_age_us=sent_ns // 1000 - before['received_us'],
            ned_m=[before[axis] for axis in ('x', 'y', 'z')],
            radius_from_ned_origin_m=hypot(before['x'], before['y']),
            truth_speed_mps=hypot(before['vx'], before['vy'], before['vz']),
            process_boot_sha256=before.get('process_boot_sha256'),
        )
    if contact.get('state') != 'certified':
        return dict(result, reason='touchdown_not_certified')
    counter = next((row for row in reversed(counters)
                    if type(row.get('frame_received_us')) is int
                    and row['frame_received_us'] * 1000 <= sent_ns), None)
    if counter is None:
        return dict(result, reason='same_frame_counter_not_archived')
    esc_log = (contact.get('raw_logs') or {}).get('esc') or {}
    if not esc_log.get('path') or not esc_log.get('sha256'):
        return dict(result, reason='bound_esc_log_not_archived')
    # The existing replay verifies the recorded raw digest even for relocated archives.
    if esc_override is not None:
        esc_log = {**esc_log, 'path': str(esc_override.resolve())}
    boundaries = None
    if phase_windows is not None:
        window_bytes = phase_windows.read_bytes()
        windows = strict_json_loads(window_bytes, name=str(phase_windows))
        if (not isinstance(windows, dict)
                or set(windows) != {'mavlink_sha256', 'ulog_sha256', 'boundaries_hrt_us'}
                or windows['mavlink_sha256'] != replay['mavlink_sha256']
                or windows['ulog_sha256'] != _digest(ulog)
                or not isinstance(windows['boundaries_hrt_us'], dict)):
            return dict(result, reason='phase_annotation_binding_mismatch')
        boundaries = windows['boundaries_hrt_us']
        result['phase_annotation_sha256'] = sha256(window_bytes).hexdigest()
        result['ulog_sha256'] = windows['ulog_sha256']
    energy = audit_native_energy(contact, truth, action='return', sent_ns=sent_ns, esc_log=esc_log,
                                 counter_meta=counter, rtl_boundaries=boundaries)
    return dict(result, energy=energy, coverage='observed_path_only' if energy['state'] == 'covered' else 'unknown',
                reason=energy.get('reason'))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('attempt', type=Path, nargs='*')
    parser.add_argument('--phase-cell', action='store_true', help='require the independent phase-cell scope')
    parser.add_argument('--esc', type=Path, action='append', default=[], help='inventory an unjoined ESC archive')
    parser.add_argument('--truth', type=Path, action='append', default=[], help='inventory an unjoined truth archive')
    parser.add_argument('--esc-override', type=Path, help='relocated copy of the attempt’s hash-bound ESC log')
    parser.add_argument('--phase-windows', type=Path, help='annotated HRT transition brackets from the ULog')
    parser.add_argument('--phase-windows-unreviewed', action='store_true',
                        help='replay an automatic phase-cell proposal with coverage held at unknown')
    parser.add_argument('--ulog', type=Path)
    parser.add_argument('--record-phase-observations', type=Path,
                        help='archive a reviewer-marked JSON object of ULog HRT pairs for one phase-cell RTL')
    args = parser.parse_args(argv)
    if not (args.attempt or args.esc or args.truth):
        parser.error('supply an attempt, ESC archive or truth archive')
    annotations = args.phase_windows or args.record_phase_observations
    if (annotations and not args.ulog) or (args.ulog and not (annotations or args.phase_cell)):
        parser.error('use --ulog with phase-cell mode, windows or observations')
    if (args.ulog or args.esc_override) and len(args.attempt) != 1:
        parser.error('use --ulog and overrides with exactly one attempt')
    if args.record_phase_observations and (not args.phase_cell or args.phase_windows):
        parser.error('--record-phase-observations requires --phase-cell and excludes --phase-windows')
    if args.phase_windows_unreviewed and not (args.phase_cell and args.phase_windows):
        parser.error('--phase-windows-unreviewed requires --phase-cell and --phase-windows')
    try:
        if args.phase_cell:
            from scripts.x1_phase_cell_audit import audit_attempt as audit_phase_cell, record_phase_windows
            audit = audit_phase_cell
            if args.record_phase_observations:
                args.phase_windows = record_phase_windows(args.attempt[0], observations=args.record_phase_observations,
                                                        ulog=args.ulog)
        else:
            audit = audit_attempt
        review = {'phase_windows_unreviewed': True} if args.phase_windows_unreviewed else {}
        result = dict(attempts=[audit(attempt, phase_windows=args.phase_windows, ulog=args.ulog, **review,
                                             esc_override=args.esc_override) for attempt in args.attempt],
                      raw=[inventory(path, kind) for kind, paths in (('esc', args.esc), ('truth', args.truth))
                           for path in paths])
        print(json.dumps(result, indent=2, allow_nan=False))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(2, f'{parser.prog}: {exc}\n')


if __name__ == '__main__':
    main()
