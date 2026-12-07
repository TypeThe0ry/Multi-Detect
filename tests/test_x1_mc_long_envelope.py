"""Offline long-phase arithmetic, admission and replay of the ten archived cells."""

from dataclasses import asdict, replace
from fractions import Fraction
from hashlib import sha256
from math import hypot
from os import environ
from pathlib import Path
from types import SimpleNamespace

import pytest

from multidetect.autonomy.serialization import canonical_json, canonical_sha256
from multidetect.autonomy.x1_contingency_executor import Decision
from multidetect.autonomy.x1_mission_first import Clearance, Quality, VisibleEnvironment
from multidetect.autonomy.x1_motion_proof import ExecutionSweep, LandingPad, SweptLeg
from multidetect.autonomy.x1_visible_calibration import FrameStamp, SitlIdentity
from multidetect.autonomy.x1_visible_recovery import MC_LONGPHASE_SPEED_MPS, MCRecoveryEnvelope, PathReadback, PrimitivePreview
from multidetect.sim_teacher.x1_visible_paths import MC_PHASE_CAPS_PROVENANCE, _bound_path
from scripts import x1_mc_long_envelope as longphase


# Exact duration_us / energy_upper_hj pairs from the ten archive replays.
MEASUREMENTS = {
    'rtl-200-h1-v1': (200.4744, 1087, ((6824000, 68), (39160000, 397), (5196000, 50), (61848000, 574))),
    'rtl-200-h1-v2': (200.2338, 1119, ((6792000, 68), (39532000, 399), (5320000, 51), (64384000, 603))),
    'rtl-200-h2-v2': (199.9731, 1110, ((6848000, 69), (39472000, 399), (5152000, 50), (63692000, 595))),
    'rtl-r1-h1-v1': (64.7535, 831, ((6820000, 69), (11976000, 121), (5468000, 53), (62776000, 590))),
    'rtl-r1-h1-v2': (65.9386, 844, ((6864000, 68), (12280000, 123), (5412000, 52), (64776000, 602))),
    'rtl-r1-h2-v1': (65.0850, 840, ((6812000, 68), (11980000, 121), (5316000, 51), (64784000, 603))),
    'rtl-r1-h2-v2': (66.0056, 841, ((6844000, 68), (12296000, 125), (5368000, 52), (64000000, 598))),
    'rtl-r2-h1-v1': (150.5044, 995, ((6804000, 67), (29268000, 296), (5340000, 52), (62512000, 582))),
    'rtl-r2-h1-v2': (150.8663, 993, ((6912000, 70), (29464000, 300), (5104000, 50), (61912000, 576))),
    'rtl-r2-h2-v2': (150.6785, 1020, ((6860000, 69), (29476000, 296), (5292000, 51), (64872000, 606))),
}


@pytest.fixture
def entry():
    identity = SitlIdentity('sha256:' + 'a' * 64, 'b' * 40, 'c' * 64, 'd' * 64, 'e' * 64,
                            'isolated-sitl', 'synthetic', 'synthetic-boot', 1, 1)
    frame = FrameStamp(identity, 'ticket', 2_000_000, 5_000_000, 1, 'f' * 64, 1)
    return longphase.Entry(frame, (202, 0, 402.73), (0, 0, 318.23), '1' * 64, 0.4, 3.4, 0)


def record(*, approved=False):
    rows = [dict(cell=cell, message_date='2026-12-07', compute_review_sha256=digest)
            for cell, digest in sorted(longphase.CELL_REVIEWS.items())]
    if approved:
        for r in rows:
            r['message_ref'] = 'synthetic-unit-test-only'
    return dict(schema='x1.mc-longphase-cell-record.v1', source='compute line', cells=rows,
                status='approved' if approved else 'pending_compute_line_confirmation')


def encode(data):
    return canonical_json(data).encode()


@pytest.fixture
def measured(monkeypatch, entry):
    identity = entry.frame.identity
    pins = dict(image_id=identity.image_id, px4_commit=identity.px4_revision, world_sha256=identity.world_sha256)
    cells = []
    for id_, (distance, total, values) in MEASUREMENTS.items():
        cells.append(dict(cell=id_, home_ne_amsl=entry.home_ne_amsl, pins=pins, total_upper_hj=total,
                          phases={p: dict(duration_upper_us=t, energy_upper_hj=hj)
                                  for p, (t, hj) in zip(longphase.PHASES, values, strict=True)},
                          truth=dict(entry_ne_amsl=(distance, 0, 402.73), entry_speed_mps=3.3,
                                     horizontal_delta_m=0.071, vertical_delta_m=0.6873,
                                     phases={p: dict(path_speed_max_mps=v, progress_mps=[3.96, 4.9, 5.08])
                                             for p, v in zip(longphase.PHASES, (4.06, 5.08, 4.03, 2.12), strict=True)})))
    evidence = {'cells': cells}
    monkeypatch.setattr(longphase, 'collect_evidence', lambda _: evidence)
    return evidence


def certify(entry, *, wind_evidence_bytes=None):
    approval = encode(record(approved=True))
    document = longphase.build(Path('.'), approval, entry, approval_sha256=sha256(approval).hexdigest(),
                               wind_evidence_bytes=wind_evidence_bytes)
    expected = document['envelope']['certification_sha256']
    return document, longphase.read_certificate(encode(document), expected_sha256=expected)


def limits(envelope, *, error=0, **overrides):
    return envelope.bounds(**{**dict(frame=envelope.frame, entry=envelope.entry_ne_amsl,
                                     home=envelope.home_ne_amsl, error=error, altitude_error=0.4,
                                     speed=3.4, wind=0, ground_speed_cap=21), **overrides})


@pytest.mark.parametrize('distance,expected', [(63, (35.26, 36.06)), (149, (42.12, 42.92)),
                                             (200, (46.19, 46.99)), (202, (46.35, 47.15))])
def test_arithmetic_and_all_measured_cells(measured, entry, distance, expected):
    doc, envelope = certify(replace(entry, entry_ne_amsl=(distance, 0, 402.73)))
    assert envelope.capture_radius_m is None
    assert envelope.provenance != MC_PHASE_CAPS_PROVENANCE
    assert envelope.capture_seconds == pytest.approx(13.5168)
    assert envelope.touchdown_seconds == pytest.approx(71.3592)
    for e, wh in zip((0, 10), expected, strict=True):
        _, seconds, energy = limits(envelope, error=e)
        cruise = (distance + e + 1 + envelope.capture_seconds * 5.1) / 3.9
        assert seconds == pytest.approx(envelope.capture_seconds + cruise + envelope.touchdown_seconds)
        assert float(energy) == pytest.approx(wh, abs=0.06)
        assert energy < 95
    coverage = doc['evidence']['coverage']
    assert set(coverage) == MEASUREMENTS.keys()
    for cell, check in coverage.items():
        assert check['measured_wh'] == MEASUREMENTS[cell][1] / 36
        assert 0 < check['measured_wh'] < check['bound_wh'] < 95
        assert min(check['phase_margin_wh'].values()) > 0


@pytest.mark.parametrize('changes', [dict(entry_ne_amsl=(208.001, 0, 402.73)),
                                     dict(entry_ne_amsl=(202, 0, 404.24)),
                                     dict(entry_ne_amsl=(202, 0, 401.22)),
                                     dict(entry_speed_mps=3.501), dict(wind_upper_mps=1.501,
                                                                        wind_evidence_sha256='2' * 64)])
def test_build_refuses_outside_domain(entry, changes):
    with pytest.raises(ValueError, match='outside 208 m'):
        certify(replace(entry, **changes))


def test_limits_and_bound_validation(measured, entry):
    wind = encode(dict(schema='x1.mc-longphase-wind.v1', scope='SITL-only', basis='ASSUMED_SIM',
                       frame_sha256=canonical_sha256(asdict(entry.frame)), wind_upper_mps=1.5))
    _, edge = certify(replace(entry, entry_ne_amsl=(208, 0, 402.73), entry_speed_mps=MC_LONGPHASE_SPEED_MPS,
                              wind_upper_mps=1.5, wind_evidence_sha256=sha256(wind).hexdigest()),
                      wind_evidence_bytes=wind)
    assert limits(edge, error=10, wind=1.5, speed=MC_LONGPHASE_SPEED_MPS)[2] < 95
    assert limits(edge, wind=1.5001) is None
    assert limits(edge, speed=3.5001) is None
    for point in ((208.001, 0, 402.73), (208, 0, 404.24), (208, 0, 401.22)):
        forged = replace(edge, entry_ne_amsl=point)
        forged = replace(forged, certification_sha256=forged.longphase_digest())
        assert limits(forged) is None
    with pytest.raises(ValueError, match='positive wind evidence'):
        certify(replace(entry, wind_upper_mps=0.1))


def test_approval_and_archive_refusals(tmp_path, measured, entry, monkeypatch):
    approval = record(approved=True)
    def attempt(document, expected=None):
        data = encode(document)
        return longphase.build(tmp_path, data, entry, approval_sha256=expected or sha256(data).hexdigest())
    with pytest.raises(ValueError, match='must be approved'):
        attempt(record())
    with pytest.raises(ValueError, match='matching external SHA-256'):
        attempt(approval, '0' * 64)
    del approval['cells'][0]['message_ref']
    with pytest.raises(ValueError, match='missing explicit'):
        attempt(approval)
    approval['cells'][0]['cell'] = 'rtl-r2-h2-v1'
    with pytest.raises(ValueError, match='uncovered cell'):
        attempt(approval)
    measured['cells'].pop()
    with pytest.raises(ValueError, match='missing or uncovered measurements'):
        certify(entry)
    monkeypatch.undo()
    annotation = tmp_path / 'annot'
    annotation.mkdir()
    (annotation / 'final-covered-cells.json').write_text('[]')
    with pytest.raises(ValueError, match='SHA-256 mismatch'):
        attempt(record(approved=True))
    with pytest.raises(ValueError, match='duplicate JSON key'):
        longphase.approval_record(b'{"source":1,"source":2}', None, preview=True)


def test_deterministic_and_certificate_tamper(measured, entry):
    doc, envelope = certify(entry)
    assert encode(doc) == encode(certify(entry)[0])
    assert envelope.certification_sha256 != certify(replace(entry, entry_speed_mps=3.39))[1].certification_sha256
    doc['evidence']['coverage']['rtl-r1-h1-v1']['measured_wh'] += 1
    with pytest.raises(ValueError, match='certificate digest'):
        longphase.read_certificate(encode(doc), expected_sha256=envelope.certification_sha256)


@pytest.mark.parametrize('tamper,reason', [
    ('pending', 'must be approved'),
    ('missing_ref', 'missing explicit compute-line approval message reference'),
    ('blank_ref', 'missing explicit compute-line approval message reference'),
    ('fit', 'envelope fields do not match the evidence fit'),
    ('stored_coverage', 'stored coverage does not match the evidence replay'),
    ('uncovered', 'measured phase, total or time margin not covered'),
])
def test_reader_refuses_pinned_inconsistency(measured, entry, tamper, reason):
    doc, _ = certify(entry)
    evidence, payload = doc['evidence'], doc['envelope']
    approval = evidence['cell_record']
    if tamper == 'pending':
        approval['status'] = 'pending_compute_line_confirmation'
    elif tamper == 'missing_ref':
        del approval['cells'][-1]['message_ref']
    elif tamper == 'blank_ref':
        approval['cells'][-1]['message_ref'] = '   '
    elif tamper == 'fit':
        payload['touchdown_max_path_speed_mps'] += 1
    elif tamper == 'stored_coverage':
        evidence['coverage']['rtl-r1-h1-v1']['measured_wh'] += 1
    elif tamper == 'uncovered':
        evidence['cells'][0]['total_upper_hj'] += 10_000

    # A test-only pin over the tampered certificate isolates the consistency checks.
    evidence['cell_record_sha256'] = sha256(encode(approval)).hexdigest()
    evidence_sha = canonical_sha256(evidence)
    doc['evidence_sha256'] = payload['longphase']['evidence_sha256'] = evidence_sha
    del payload['certification_sha256']
    expected_sha = payload['certification_sha256'] = canonical_sha256(payload)
    with pytest.raises(ValueError, match=reason):
        longphase.read_certificate(encode(doc), expected_sha256=expected_sha)


def test_existing_return_consumer(measured, entry):
    _, envelope = certify(entry)
    pad = LandingPad(entry.home_ne_amsl, 16, 13)
    anchor = (*entry.home_ne_amsl[:2], entry.entry_ne_amsl[2])
    sweep = ExecutionSweep(1, 'decision', (SweptLeg('mc', entry.entry_ne_amsl, anchor, 1, 1, 60, 1200),
                                      SweptLeg('landing', anchor, pad.point, 1, 1, 80, 1200)),
                           None, None, None, None, None, landing_pad=pad)
    proof = SimpleNamespace(quality=Quality.VERIFIED, environment=VisibleEnvironment(
        obstacle=Clearance.CLEAR, terrain_summary=Clearance.CLEAR, landing_survey_verified=True))
    live = SimpleNamespace(mc_battery=True, pad=pad, builder=SimpleNamespace(
        build=lambda *args, **kwargs: SimpleNamespace(mission_first=proof, geofence_clear=True)))
    readback = PathReadback(entry.frame, entry.frame.hrt_us, entry.frame.received_us, 'px4_hrt',
                            'a' * 64, (4, 3), entry.entry_ne_amsl, entry.altitude_error_m, entry.entry_speed_mps,
                            mc_recovery=envelope, position_truth_sha256=entry.position_truth_sha256,
                            mc_longphase_certification_sha256=envelope.certification_sha256)
    scope = SimpleNamespace(frame=entry.frame, wind_upper_mps=0)
    frame = SimpleNamespace(position_ne_amsl=entry.entry_ne_amsl, active_motion_index=0)
    constants = SimpleNamespace(distance_error_m=10, max_ground_speed_mps=21)
    decision = Decision('return', 'ticket', 1, 'test', 1, 'decision', {})
    primitive = PrimitivePreview('RTL', 'AUTO.RTL', pad.point, ())

    def quote(snapshot):
        return _bound_path(live, decision, frame, sweep, (Fraction(10), Fraction('0.4')), constants,
                           primitive, scope=scope, readback=snapshot)

    accepted = quote(readback)
    assert accepted.bounds_sha256 == envelope.certification_sha256
    assert accepted.j[:2] == (0, pytest.approx(47.2, abs=0.1))
    for rejected in (replace(readback, mc_recovery=replace(envelope, provenance=MC_PHASE_CAPS_PROVENANCE)),
                     replace(readback, mc_recovery=replace(envelope, cruise_power_w=750)),
                     replace(readback, position_truth_sha256='2' * 64),
                     replace(readback, mc_longphase_certification_sha256='2' * 64),
                     replace(readback, mc_longphase_certification_sha256=None),
                     replace(readback, frame=replace(entry.frame, fault_generation=2)),
                     replace(readback, point_ne_amsl=(201, 0, 402.73))):
        row = quote(rejected)
        assert row.bounds_sha256 is None and row.j[:2] == (None, None)


def test_replay_real_archive():
    archive = Path(environ.get('X1_LONGPHASE_ARCHIVE') or '/data/scratch/cx/altair/dispatch1125').resolve()
    try:
        evidence = longphase.collect_evidence(archive)
    except FileNotFoundError as exc:
        pytest.skip(f'archived long-phase replay input missing: {exc.filename}')
    for cell in evidence['cells']:
        distance, total, values = MEASUREMENTS[cell['cell']]
        assert hypot(*cell['truth']['entry_ne_amsl'][:2]) == pytest.approx(distance, abs=0.0001)
        assert cell['total_upper_hj'] == total
        assert [(cell['phases'][p]['duration_upper_us'], cell['phases'][p]['energy_upper_hj'])
                for p in longphase.PHASES] == list(values)
    assert len(evidence['cells']) == 10
    model = MCRecoveryEnvelope(None, '0' * 64, (202, 0, 402.73), (0, 0, 318.23),
                               entry_speed_mps=MC_LONGPHASE_SPEED_MPS, wind_upper_mps=0,
                               cruise_min_progress_mps=3.9, cruise_max_path_speed_mps=5.1,
                               **longphase._fit(evidence['cells']))
    coverage = longphase._coverage(model, evidence['cells'])
    assert min(check['total_margin_wh'] for check in coverage.values()) > 0
    assert min(min(check['phase_margin_wh'].values()) for check in coverage.values()) > 0
