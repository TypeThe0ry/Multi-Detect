"""Offline X1 long-phase envelope replay. Run with python -m scripts.x1_mc_long_envelope.

Obtain the certificate pin from an out-of-band approved source (a source-pinned
allowlist or a caller-supplied trusted pin). Never derive the expected pin from
an envelope. The approval rows' ``message_ref`` is free text whose authenticity
rests on that external pin.

All ten cells were measured in still air. The 1.5 m/s wind limit is a model
extension without measured wind evidence. The 5.1 m/s cruise speed cap is only
0.6% above the measured 5.0713 m/s maximum, and the 3.9 m/s progress floor is
1.6% below the measured 3.961 m/s minimum. The tightest per-phase headroom is
0.363 Wh in the rtl-r2-h1-v2 braking phase.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, replace
from fractions import Fraction
from hashlib import sha256
from math import ceil, hypot
from pathlib import Path

from multidetect.autonomy.serialization import canonical_json, canonical_sha256, strict_json_loads
from multidetect.autonomy.x1_visible_battery import _round_float, _scalar
from multidetect.autonomy.x1_visible_calibration import (
    BASIS, MAX_AGE_US, FrameStamp, SitlIdentity, _digest,
)
from multidetect.autonomy.x1_visible_recovery import (
    MC_LONGPHASE_DISTANCE_M, MC_LONGPHASE_HEIGHT_M, MC_LONGPHASE_PROVENANCE,
    MC_LONGPHASE_SPEED_MPS, MC_LONGPHASE_WIND_MPS, MCLongPhaseBinding,
    MCRecoveryEnvelope, mc_longphase_entry_in_domain,
)
from scripts.x1_longphase_audit import _digest as file_sha256
from scripts.x1_mc_native_energy import audit_native_energy
from scripts.x1_phase_cell_audit import verify_attempt
from scripts.x1_phase_cell_scope import FULL_SCENARIO, LONG200_SCENARIO, LONG200_SUMMARY_SHA256

ROOT = Path(__file__).resolve().parents[1]
PHASES = ('capture', 'cruise', 'braking', 'terminal')
POWER_MARGIN = TIME_MARGIN = Fraction(11, 10)
PROGRESS_MPS, PATH_SPEED_MPS = 3.9, 5.1
C1_ENTRY_ERROR_M = 8 + 1 + 1 + 21 * MAX_AGE_US / 1_000_000
SCOPE = 'SITL-only'
ARCHIVES = {
    'annot': ('phase-energy-summary.json', 'd7e72aeb7d30ab39654cdb6580f1a2a08a6bf433ba007228c6e2185d901543d2',
              'compute-review-1207.json', 'f02b81ce2acc49686f4da08635740f13d60579469bb6362ef6366449d8d8e0f4',
              ('rtl-r1-h1-v1', 'rtl-r1-h2-v2', 'rtl-r2-h1-v1', 'rtl-r2-h1-v2')),
    'annot2': ('phase-energy-summary2.json', '4500ec0472ffdbfb3a5716dc46fad2671498ef70e0a9388791e57149c7f5ad57',
               'compute-review-1207b.json', '07870feb713549109fd301664ed821e113aa63ef8a27f1fb4a33d16a412caa2d',
               ('rtl-r1-h1-v2', 'rtl-r1-h2-v1')),
    'annot3': ('phase-energy-summary3.json', 'f8e418665ce09b2dc3b3644b07d56c21bca85c7f24f5f01639468d511efaef02',
               'compute-review-1207c.json', '78ad36bd2b14008b02bbcae594897a19dab3b5e7d4dcad11c681a8c9138f4f45',
               ('rtl-r2-h2-v2',)),
    'annot200': ('phase-energy-summary200.json', '3da200f9d0c967c6c1d8753eca2f0423519ba48f1e7dd8dbc175eb408dbe4e47',
                 'compute-review-200.json', '50cd61eba9f56362c63b43e5c9bc3163191704aaa32c85bd866d991c8a9ec703',
                 ('rtl-200-h1-v1', 'rtl-200-h1-v2', 'rtl-200-h2-v2')),
}
COUNTERS = {
    FULL_SCENARIO: (
        'e569bf3c1f6bc74c135285464c647f096c1f68e1c5c3a74731f71d967cb63bf2',
        '30a5cbee13c9d281d9fd89dc95a74356120156a8f024ab72a6b0e9a5d5810114',
        '88cd90875fe3be14772aab85c1c464d6e5427920af26a4ca8cb0e5beac03a6c0',
    ),
    LONG200_SCENARIO: (
        'ac330da4fab5077bced5eefab151d0fae292973a6b109ca645e98cb1bc538446',
        'dec416dd9667454281cf16f754228394580cd192acb480cec22bef27c610991c',
        '3b2639bec24f1aaa8c153d6795e27bc2e533c209283235a26bb6163fd7da0c2b',
    ),
}
CELL_REVIEWS = {cell: row[3] for row in ARCHIVES.values() for cell in row[4]}
# Exact archived result and bracket bytes. The pinned result binds raw truth,
# ESC, MAVLink, ULog, the collection source and the signed collection inputs.
CELL_ARTIFACTS = {
    'rtl-200-h1-v1': (
        'a33cc2f2917b887af3ea67e279358da0980a090ebc493201a523a5906e7be827',
        '717fc57285a3b8be1888b6a1345fced91faf90df7c50b864a31a75d802b8d0c4',
    ),
    'rtl-200-h1-v2': (
        'a280a5510b46233b9c359548956b4e0a756cb7ab7267702fe58c65dccf2367d6',
        'd1ff8f8121de957f61439b6d43d5039b52548eeb16c33bab071e1614c8079931',
    ),
    'rtl-200-h2-v2': (
        '4264c581e45abd61a6a8df7cf3b6c846cbb40c1489d09378ca4655a8d0111246',
        '106166eabf522bb4431f177668eca2317c2544163f8f81f406a7f558a3343f17',
    ),
    'rtl-r1-h1-v1': (
        'bf0e0ad0fba8018341763ea882476973a49620e2232d11f2664f2f23e5e4c2a3',
        '737212d8bb0be917121398fbadaf5b04f83fb9caefc4dfccfd573cdbd7b63dc8',
    ),
    'rtl-r1-h1-v2': (
        '9c7f8ac840210f39c12fb918b49f463e1a1382f7b3c650ef9a1603ac545d44e8',
        'a4ae9c80b59eb8e75a14c8795db759aba04e99fe37aa18fc0d2142cdeb9942ea',
    ),
    'rtl-r1-h2-v1': (
        'faa30c2a4609fec928dbccc9ef1ee3767c1be39728fdb109c21212565ff18859',
        'd5fbee00ca25f4709e8e973a6df515259cae0f9c719edfbf1a71c4562263b7a6',
    ),
    'rtl-r1-h2-v2': (
        '5a8f2010a8828a7de8bf0087389ea65cc36c582317c96e4e6ff195252a47ea71',
        '019373f1fc670adb1f6ada48f09d0e30062f5d81725cc437b678802d71c9bd1f',
    ),
    'rtl-r2-h1-v1': (
        '16ec7a6fa1519217e464c459c76d48dfd9b552a4fb65c88e910b7d37b4be4294',
        '6d1a0cd572be72f08d331859b0f66ac41ca3c39ef2d33b1f67ae204753dacb4c',
    ),
    'rtl-r2-h1-v2': (
        '5ddcd923d55f169044fa885b8428ff4a82db450ea441c3fe614434169a205c64',
        '7608e23db02a1f9e3ec9562dd34e7b6902628892891ec2f8f011cb89e72d301d',
    ),
    'rtl-r2-h2-v2': (
        '3687a1eb16ec2526e9222a5cc58783c9fc6ea02692c2e76444072ed53ba7dd9a',
        '5c9ce86685f6a4c3af3a872921ca6a031fd96cf67be095ff6d5a3bea7600124a',
    ),
}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def load(path, expected=None):
    data = path.read_bytes()
    digest = sha256(data).hexdigest()
    require(expected is None or digest == expected, f'{path}: SHA-256 mismatch')
    return strict_json_loads(data, name=str(path)), digest


def approval_record(data, expected_sha256, *, preview):
    digest = sha256(data).hexdigest()
    if not preview or expected_sha256 is not None:
        require(digest == expected_sha256, 'approval input lacks a matching external SHA-256 pin')
    record = strict_json_loads(data, name='compute-line cell record')
    _validate_cell_record(record, preview=preview)
    return record, digest


def _validate_cell_record(record, *, preview):
    require(record['schema'] == 'x1.mc-longphase-cell-record.v1' and record['source'] == 'compute line',
            'invalid compute-line cell record')
    state = 'pending_compute_line_confirmation' if preview else 'approved'
    require(record['status'] == state, f'compute-line cell list must be {state}')
    rows = record['cells']
    require(len(rows) == len(CELL_REVIEWS) and {r['cell'] for r in rows} == CELL_REVIEWS.keys(),
            'missing, duplicate or uncovered cell in compute-line record')
    for row in rows:
        require(row['compute_review_sha256'] == CELL_REVIEWS[row['cell']]
                and row['message_date'] == '2026-12-07', f'{row["cell"]}: compute-line reference mismatch')
        if not preview:
            require(isinstance(row.get('message_ref'), str) and row['message_ref'].strip(),
                    f'{row["cell"]}: missing explicit compute-line approval message reference')


def truth_metrics(truth, rows, energy, home, package):
    """Use same-boot joined truth, and the adjacent precommand estimator snapshot."""
    start, end = energy['truth_interval_hrt_us']
    native = [r for r in truth if start <= r['hrt_us'] <= end]
    first = native[0]
    require(first['hrt_us'] == start and native[-1]['hrt_us'] == end
            and all(r['process_boot_sha256'] == energy['process_boot_sha256'] for r in native),
            'native truth interval missing or wrong process boot')
    # The verified contact audit checks reference/reset continuity and the
    # raw capture join. Translate NED using the joined truth reference altitude.
    tx, ty, tz = first['x'], first['y'], first['ref_alt'] - first['z']
    stage = next(r['frame'] for r in rows if r.get('message_type') == 'phase_cell_precommand_reserve')
    n, e = package['places']['poi:yard']
    a, b = n / hypot(n, e), e / hypot(n, e)
    along, cross = stage['along_m'], stage['cross_m']
    fix = (along * a - cross * b, along * b + cross * a, home[2] + stage['height_m'])
    phases = {}
    for phase, window in energy['rtl_phases']['measurements'].items():
        lo, hi = window['window_hrt_us']
        samples = [r for r in native if lo <= r['hrt_us'] <= hi]
        require(samples, f'{phase}: no joined truth samples')
        phases[phase] = {'path_speed_max_mps': max(hypot(r['vx'], r['vy'], r['vz']) for r in samples)}
        if phase == 'cruise':
            progress = [((home[0] - r['x']) * r['vx'] + (home[1] - r['y']) * r['vy'])
                        / hypot(home[0] - r['x'], home[1] - r['y']) for r in samples]
            phases[phase]['progress_mps'] = [min(progress), sum(progress) / len(progress), max(progress)]
    return dict(entry_ne_amsl=[tx, ty, tz], entry_distance_m=hypot(tx - home[0], ty - home[1]),
                entry_speed_mps=hypot(first['vx'], first['vy'], first['vz']),
                estimator_entry_ne_amsl=fix, horizontal_delta_m=hypot(tx - fix[0], ty - fix[1]),
                vertical_delta_m=abs(tz - fix[2]), phases=phases)


def replay_cell(directory, cell, summary, review):
    require(summary['coverage'] == 'observed_path_only', f'{cell}: uncovered cell')
    measured = summary['energy']
    expected_result_sha, expected_windows_sha = CELL_ARTIFACTS[cell]
    windows, windows_sha = load(directory / f'{cell}.windows.json', expected_windows_sha)
    annotation, _ = load(directory / f'{cell}.annot.json')
    attempt = Path(annotation['attempt'])
    edges = windows['boundaries_hrt_us']
    require(review['att'] == attempt.name and review['bracket_mine'] == edges
            and review['brackets_match'] == dict.fromkeys(PHASES[1:], True),
            f'{cell}: attempt or compute-line bracket mismatch')
    require(file_sha256(attempt / 'flight/result.json') == expected_result_sha,
            f'{cell}: flight result SHA-256 mismatch')
    trace, verified = verify_attempt(attempt)
    require(verified is not None, f'{cell}: archive did not verify')
    result, rows, truth, contact, bound = verified
    scope_sha, counter_sha, counter_review_sha = COUNTERS[result['scenario_id']]
    require(result['cell_id'] == annotation['cell_id'] == cell
            and trace['flight_result_sha256'] == annotation['flight_result_sha256'] == expected_result_sha
            and trace['mavlink_sha256'] == annotation['mavlink_sha256'] == windows['mavlink_sha256']
            and trace['scope_sha256'] == annotation['scope_sha256'] == scope_sha
            and bound['bounds_sha256'] == counter_sha and bound['review_sha256'] == counter_review_sha
            and result['raw_logs']['truth']['sha256'] == annotation['raw_truth_sha256']
            and result['raw_logs']['esc']['sha256'] == annotation['raw_esc_sha256'],
            f'{cell}: result, scope, counter or raw evidence SHA-256 mismatch')
    ulog = [log for log in result['ulogs'] if log['sha256'] == windows['ulog_sha256']]
    require(len(ulog) == 1 and file_sha256(attempt / ulog[0]['path']) == windows['ulog_sha256'],
            f'{cell}: ULog SHA-256 mismatch')
    esc = result['raw_logs']['esc']
    energy = audit_native_energy(contact, truth, action='return', sent_ns=trace['native_send_ns'],
                                 esc_log={**esc, 'path': str(attempt / esc['path'])}, counter_meta=bound,
                                 rtl_boundaries=edges)
    require(energy == measured and energy['state'] == 'covered'
            and tuple(energy['rtl_phases']['measurements']) == PHASES,
            f'{cell}: phase energy or same-frame binding differs from archive ({energy.get("reason")})')
    identity_keys = ('touchdown_input_sha256', 'process_boot_sha256', 'counter_sample_sha256', 'parameter_sha256')
    require(all(_digest(energy[key]) for key in identity_keys), f'{cell}: missing native binding')
    scope, scope_file_sha = load(attempt / 'inputs/scope.json', result['inputs']['scope.json']['sha256'])
    package, package_sha = load(attempt / 'inputs/package.json', scope['inherited_physical_inputs']['package_sha256'])
    source, source_sha = load(attempt / 'inputs/source.json', result['inputs']['source.json']['sha256'])
    home = scope['inherited_physical_inputs']['home_ne_amsl_m']
    metrics = truth_metrics(truth, rows, energy, home, package)
    limits = next(r for r in scope['cells'] if r['cell_id'] == cell)
    # The archive verifier already checks the estimator's staged height against
    # the exact h1/h2 plan. Keep any truth/estimator delta in the derived error
    # cap. The strict altitude domain applies to requested certificate entries.
    require(len(limits['height_m']) == 3 and limits['height_m'][0] >= MC_LONGPHASE_HEIGHT_M[0]
            and limits['height_m'][-1] <= MC_LONGPHASE_HEIGHT_M[1]
            and metrics['entry_distance_m'] <= MC_LONGPHASE_DISTANCE_M
            and metrics['entry_speed_mps'] <= MC_LONGPHASE_SPEED_MPS,
            f'{cell}: measured entry outside source scope: {metrics["entry_ne_amsl"]}')
    return dict(
        cell=cell, attempt=attempt.name, scope=result['scenario_id'], scope_sha256=scope_sha,
        scope_file_sha256=scope_file_sha, bounds_sha256=counter_sha, review_sha256=counter_review_sha,
        flight_result_sha256=trace['flight_result_sha256'], mavlink_sha256=windows['mavlink_sha256'],
        windows_sha256=windows_sha, ulog_sha256=windows['ulog_sha256'],
        raw_truth_sha256=result['raw_logs']['truth']['sha256'], esc_log_sha256=esc['sha256'],
        truth_conservation=review.get('truth_cons'), truth=metrics,
        source=source, source_sha256=source_sha, frame_id=energy['frame_id'],
        home_ne_amsl=home, total_upper_hj=energy['energy_upper_hj'],
        phases=energy['rtl_phases']['measurements'],
        pins={**{key: scope[key] for key in ('image_id', 'px4_commit', 'world_sha256', 'dem_sha256',
                                             'airframe_profile_sha256')},
              'package_sha256': package_sha, 'package_budget': package['budget']},
        **{key: energy[key] for key in identity_keys},
    )


def collect_evidence(archive):
    published, published_sha = load(archive / 'annot/final-covered-cells.json', LONG200_SUMMARY_SHA256)
    published = {cell: (phases, total) for cell, phases, total in published}
    cells, inputs = [], {}
    for folder, (summary_file, summary_sha, review_file, review_sha, ids) in ARCHIVES.items():
        summary, _ = load(archive / folder / summary_file, summary_sha)
        review, _ = load(archive / folder / review_file, review_sha)
        inputs[f'{folder}/{summary_file}'] = summary_sha
        inputs[f'{folder}/{review_file}'] = review_sha
        for cell in ids:
            record = replay_cell(archive / folder, cell, summary[cell], review[cell])
            if folder != 'annot200':
                phases, total = published.pop(cell)
                reproduced = {phase: [round(row['duration_upper_us'] / 1e6, 1),
                                      round(row['energy_upper_hj'] / 36, 2), row['peak_pack_power_upper_w']]
                              for phase, row in record['phases'].items()}
                require((reproduced, round(record['total_upper_hj'] / 36, 2)) == (phases, total),
                        f'{cell}: final seven-cell summary does not match exact measurement')
            record['compute_review_sha256'] = review_sha
            cells.append(record)
    require(not published, 'uncovered cell in final seven-cell summary')
    paths = ('scripts/x1_mc_long_envelope.py', 'scripts/x1_mc_native_energy.py',
             'scripts/x1_phase_cell_audit.py', 'scripts/x1_touchdown_certification.py',
             'scripts/x1_phase_cell_scope.py', 'scripts/x1_phase_cell_collect.py',
             'src/multidetect/sim_teacher/x1_sitl_electrical_counter.py',
             'src/multidetect/autonomy/x1_visible_recovery.py',
             'src/multidetect/sim_teacher/x1_visible_paths.py')
    return dict(summaries_and_reviews={**inputs, 'annot/final-covered-cells.json': published_sha},
                cells=sorted(cells, key=lambda r: r['cell']),
                verifier_source_sha256={name: file_sha256(ROOT / name) for name in paths},
                truth_sha256=canonical_sha256({'truth': {r['cell']: r['truth'] for r in cells}}))


@dataclass(frozen=True)
class Entry:
    frame: FrameStamp
    entry_ne_amsl: tuple[float, float, float]
    home_ne_amsl: tuple[float, float, float]
    position_truth_sha256: str
    altitude_error_m: float
    entry_speed_mps: float
    wind_upper_mps: float
    wind_evidence_sha256: str | None = None


def upper(value):
    return _round_float(value, float('inf'))


def _fit(cells):
    rates = [[], [], []]
    times = [[], [], []]
    for cell in cells:
        for j, names in enumerate((('capture', 'braking'), ('cruise',), ('terminal',))):
            t = sum(cell['phases'][p]['duration_upper_us'] for p in names)
            hj = sum(cell['phases'][p]['energy_upper_hj'] for p in names)
            require(type(t) is int and type(hj) is int and min(t, hj) > 0, 'invalid measured phase')
            times[j].append(Fraction(t, 1_000_000))
            rates[j].append(Fraction(100 * hj * 1_000_000, t))
    peak_capture = max(c['truth']['phases'][p]['path_speed_max_mps'] for c in cells
                       for p in ('capture', 'braking'))
    peak_terminal = max(c['truth']['phases']['terminal']['path_speed_max_mps'] for c in cells)
    require(all(c['truth']['phases']['cruise']['progress_mps'][0] >= PROGRESS_MPS
                and c['truth']['phases']['cruise']['path_speed_max_mps'] <= PATH_SPEED_MPS for c in cells),
            'archived cruise truth exceeds the fixed progress/speed pins')
    return dict(
        capture_seconds=upper(max(times[0]) * TIME_MARGIN),
        touchdown_seconds=upper(max(times[2]) * TIME_MARGIN),
        # The fixed displacement allowance uses at least the spec's 5.1 m/s,
        # even though capture/braking samples are slower than settled cruise.
        capture_max_path_speed_mps=max(PATH_SPEED_MPS, ceil(10 * peak_capture) / 10),
        touchdown_max_path_speed_mps=ceil(10 * peak_terminal) / 10,
        entry_error_m=max(C1_ENTRY_ERROR_M, ceil(max(c['truth']['horizontal_delta_m'] for c in cells))),
        altitude_error_m=ceil(10 * max(c['truth']['vertical_delta_m'] for c in cells)) / 10,
        **{name: upper(max(values) * POWER_MARGIN) for name, values in
           zip(('capture_power_w', 'cruise_power_w', 'touchdown_power_w'), rates, strict=True)},
    )


def _coverage(model, cells):
    checks = {}
    for cell in cells:
        entry = tuple(cell['truth']['entry_ne_amsl'])
        home = tuple(cell['home_ne_amsl'])
        model_at_entry = replace(model, entry_ne_amsl=entry, home_ne_amsl=home, wind_upper_mps=0)
        sec = model_at_entry.bounds(frame=model.frame, entry=entry, home=home, error=0, altitude_error=0,
                                    speed=cell['truth']['entry_speed_mps'], wind=0, ground_speed_cap=21)
        require(sec is not None, f'{cell["cell"]}: model bounds unavailable at measured entry')
        _, total_s, total_wh = sec
        capture_s, terminal_s = map(_scalar, (model.capture_seconds, model.touchdown_seconds))
        cruise_s = total_s - capture_s - terminal_s
        phase = cell['phases']
        # The model bills one capture block. Partition that block by the
        # observed capture/braking durations to verify both contributions.
        capture_us = phase['capture']['duration_upper_us']
        braking_us = phase['braking']['duration_upper_us']
        capture_share = Fraction(capture_us, capture_us + braking_us)
        durations = (capture_s * capture_share, cruise_s, capture_s * (1 - capture_share), terminal_s)
        powers = (model.capture_power_w, model.cruise_power_w, model.capture_power_w, model.touchdown_power_w)
        deltas = {key: seconds * _scalar(watts) / 3600 - Fraction(phase[key]['energy_upper_hj'], 36)
                  for key, seconds, watts in zip(PHASES, durations, powers, strict=True)}
        total_margin = total_wh - Fraction(cell['total_upper_hj'], 36)
        cruise_time = Fraction(phase['cruise']['duration_upper_us'], 1_000_000)
        require(min(total_margin, *deltas.values()) >= 0 and cruise_s >= cruise_time * TIME_MARGIN and total_wh < 95,
                f'{cell["cell"]}: measured phase, total or time margin not covered')
        checks[cell['cell']] = dict(measured_wh=cell['total_upper_hj'] / 36, bound_wh=float(total_wh),
                                    total_margin_wh=float(total_margin),
                                    phase_margin_wh={key: float(delta) for key, delta in deltas.items()})
    return checks


def build(archive, approval_bytes, entry, *, approval_sha256=None, wind_evidence_bytes=None, preview=False):
    """Build from the exact archived campaign. Preview has no usable certificate digest."""
    approvals, approval_digest = approval_record(approval_bytes, approval_sha256, preview=preview)
    require(_digest(entry.position_truth_sha256), 'missing position-truth binding')
    require(mc_longphase_entry_in_domain(entry.entry_ne_amsl, entry.home_ne_amsl, _scalar(entry.altitude_error_m),
                                        _scalar(entry.entry_speed_mps), _scalar(entry.wind_upper_mps)),
            'entry outside 208 m, h1/h2, v2 or wind limit')
    if entry.wind_upper_mps > 0 or entry.wind_evidence_sha256 is not None or wind_evidence_bytes is not None:
        require(wind_evidence_bytes is not None and _digest(entry.wind_evidence_sha256)
                and sha256(wind_evidence_bytes).hexdigest() == entry.wind_evidence_sha256,
                'missing or mismatched positive wind evidence binding')
        wind = strict_json_loads(wind_evidence_bytes, name='separately admitted wind evidence')
        require(wind['schema'] == 'x1.mc-longphase-wind.v1' and wind['scope'] == SCOPE and wind['basis'] == BASIS
                and wind['frame_sha256'] == canonical_sha256(asdict(entry.frame))
                and _scalar(wind['wind_upper_mps']) == _scalar(entry.wind_upper_mps),
                'wind evidence frame, limit or scope mismatch')
    evidence = collect_evidence(archive)
    return _build_verified(evidence, approvals, approval_digest, entry, preview=preview)


def _build_verified(evidence, approvals, approval_digest, entry, *, preview):
    cells = evidence['cells']
    require(len(cells) == len(CELL_REVIEWS) and {r['cell'] for r in cells} == CELL_REVIEWS.keys(),
            'missing or uncovered measurements')
    first = cells[0]
    pins = first['pins']
    require(all(c['pins'] == pins and tuple(c['home_ne_amsl']) == entry.home_ne_amsl for c in cells),
            'measurement package, physical pins or HOME mismatch')
    frame = entry.frame
    identity = frame.identity
    require((identity.image_id, identity.px4_revision, identity.world_sha256) ==
            (pins['image_id'], pins['px4_commit'], pins['world_sha256'])
            and identity.transport == 'isolated-sitl' and identity.session and identity.boot
            and (identity.sysid, identity.compid) == (1, 1)
            and all(_digest(d) for d in (identity.model_sha256, identity.bridge_sha256, frame.parameter_sha256))
            and frame.age(source_us=frame.hrt_us, received_us=frame.received_us, timebase='px4_hrt') == 0
            and type(frame.parameter_generation) is int and frame.parameter_generation >= 0,
            'missing or mismatched frame identity binding')
    model = MCRecoveryEnvelope(frame, '0' * 64, entry.entry_ne_amsl, entry.home_ne_amsl,
                               entry_speed_mps=MC_LONGPHASE_SPEED_MPS, wind_upper_mps=entry.wind_upper_mps,
                               cruise_min_progress_mps=PROGRESS_MPS, cruise_max_path_speed_mps=PATH_SPEED_MPS,
                               **_fit(cells))
    require(entry.altitude_error_m <= model.altitude_error_m, 'entry altitude uncertainty exceeds truth-derived cap')
    checks = _coverage(model, cells)
    evidence = dict(evidence, cell_record=approvals, cell_record_sha256=approval_digest,
                    frame_request=asdict(entry), coverage=checks, scope=SCOPE, basis=BASIS,
                    limits=dict(distance_m=MC_LONGPHASE_DISTANCE_M, height_m=MC_LONGPHASE_HEIGHT_M,
                                entry_speed_mps=MC_LONGPHASE_SPEED_MPS, wind_mps=MC_LONGPHASE_WIND_MPS),
                    margins=dict(power_multiplier=float(POWER_MARGIN), time_multiplier=float(TIME_MARGIN),
                                 c1_entry_error_floor_m=C1_ENTRY_ERROR_M, home_datum_error_m=1),
                    derivation=dict(capture_speed='max of 5.1 and upward 0.1 m/s rounded capture/braking truth',
                                    touchdown_speed='upward 0.1 m/s rounded terminal 3D truth',
                                    altitude_error='upward 0.1 m rounded adjacent truth/estimator altitude delta',
                                    entry_error='max of C1 admitted error and upward metre rounded NE delta'))
    evidence_sha = canonical_sha256(evidence)
    envelope = replace(model, longphase=MCLongPhaseBinding(evidence_sha, entry.position_truth_sha256),
                       provenance=MC_LONGPHASE_PROVENANCE)
    if not preview:
        envelope = replace(envelope, certification_sha256=envelope.longphase_digest())
        require(envelope.bounds(frame=frame, entry=entry.entry_ne_amsl, home=entry.home_ne_amsl,
                                error=0, altitude_error=entry.altitude_error_m, speed=entry.entry_speed_mps,
                                wind=entry.wind_upper_mps, ground_speed_cap=21) is not None,
                'certificate cannot bound the supplied frame and entry')
    payload = asdict(envelope)
    del payload['longphase']['model_sha256']  # Keep the standalone certificate schema unchanged.
    if preview:
        payload['certification_sha256'] = None
    return dict(schema='x1.mc-longphase-envelope.v1', state='preview' if preview else 'certified',
                envelope=payload, evidence=evidence, evidence_sha256=evidence_sha)


def _entry_from_json(data):
    frame = data['frame']
    return Entry(**{**data, 'frame': FrameStamp(**{**frame, 'identity': SitlIdentity(**frame['identity'])}),
                    'entry_ne_amsl': tuple(data['entry_ne_amsl']), 'home_ne_amsl': tuple(data['home_ne_amsl'])})


def read_certificate(data, *, expected_sha256):
    """Reconstruct the exact envelope after checking an independently trusted pin."""
    result = strict_json_loads(data, name='longphase certificate')
    require(result['schema'] == 'x1.mc-longphase-envelope.v1' and result['state'] == 'certified',
            'expected a certified longphase envelope')
    payload = result['envelope']
    evidence = result['evidence']
    request = _entry_from_json(evidence['frame_request'])
    envelope = MCRecoveryEnvelope(**{**payload, 'frame': request.frame,
                                    'entry_ne_amsl': tuple(payload['entry_ne_amsl']),
                                    'home_ne_amsl': tuple(payload['home_ne_amsl']),
                                    'longphase': MCLongPhaseBinding(**payload['longphase'])})
    require(canonical_sha256(evidence) == result['evidence_sha256'] == envelope.longphase.evidence_sha256
            and payload['frame'] == evidence['frame_request']['frame']
            and envelope.certification_sha256 == expected_sha256
            and envelope.longphase.position_truth_sha256 == request.position_truth_sha256
            and envelope.wind_upper_mps == request.wind_upper_mps
            and envelope.provenance == MC_LONGPHASE_PROVENANCE
            and envelope.bounds(frame=request.frame, entry=request.entry_ne_amsl, home=request.home_ne_amsl,
                                error=0, altitude_error=request.altitude_error_m, speed=request.entry_speed_mps,
                                wind=request.wind_upper_mps, ground_speed_cap=21) is not None,
            'certificate digest, entry limits or frame binding mismatch')
    _validate_cell_record(evidence['cell_record'], preview=False)
    cells = evidence['cells']
    require(all(getattr(envelope, field) == value for field, value in _fit(cells).items()),
            'certificate envelope fields do not match the evidence fit')
    require((envelope.entry_speed_mps, envelope.cruise_min_progress_mps, envelope.cruise_max_path_speed_mps)
            == (MC_LONGPHASE_SPEED_MPS, PROGRESS_MPS, PATH_SPEED_MPS),
            'certificate envelope fields do not match the fixed pins')
    # Replay measured entries on the pre-binding model, as build() does. The
    # certificate digest is specific to the requested entry, not the ten cells.
    model = replace(envelope, certification_sha256='0' * 64, longphase=None, provenance=None)
    require(evidence['coverage'] == _coverage(model, cells),
            'certificate stored coverage does not match the evidence replay')
    return envelope


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', required=True, type=Path)
    parser.add_argument('--approved-cells', required=True, type=Path)
    parser.add_argument('--approval-sha256', help='independently obtained digest of the compute-line-approved bytes')
    parser.add_argument('--entry', required=True, type=Path, help='JSON Entry with frame, HOME, truth, speed and wind')
    parser.add_argument('--wind-evidence', type=Path, help='separately admitted wind record for positive wind')
    parser.add_argument('--preview', action='store_true', help='replay the proposed cells without issuing a digest')
    args = parser.parse_args(argv)
    try:
        entry = _entry_from_json(load(args.entry)[0])
        result = build(args.archive, args.approved_cells.read_bytes(), entry,
                       approval_sha256=args.approval_sha256, preview=args.preview,
                       wind_evidence_bytes=args.wind_evidence.read_bytes() if args.wind_evidence else None)
        print(canonical_json(result))
    except (AttributeError, IndexError, KeyError, OSError, TypeError, ValueError) as exc:
        parser.exit(1, f'longphase envelope refused: {exc}\n')


if __name__ == '__main__':
    main()
