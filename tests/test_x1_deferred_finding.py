"""Deferred retask readings compare by identity; single-sample readings keep exact equality."""
from dataclasses import replace

from multidetect.autonomy.x1_perception_tools import InjectedTargetReading
from multidetect.sim_teacher.x1_scenario_observation import same_finding
from multidetect.sim_teacher.x1_visible_retask import RetaskPreview

R = InjectedTargetReading(1000, 'trk', 'survey_marker', 5.0, -20.0, (41.0, -93.0, 300.0), 5.0)


def test_single_sample_readings_compare_whole():
    assert same_finding(R, replace(R))
    assert not same_finding(R, replace(R, bearing_deg=6.0))
    assert not same_finding(R, replace(R, captured_ms=1001))
    assert same_finding(None, None) and not same_finding(R, None)


def test_deferred_readings_ignore_angles_and_reread_time_but_not_identity_or_first_seen():
    a = replace(R, first_seen_ms=900)
    b = replace(a, captured_ms=9000, bearing_deg=-30.0, elevation_deg=-10.0)
    assert same_finding(a, b, deferred=True) and not same_finding(a, b)
    assert not same_finding(a, replace(b, first_seen_ms=901), deferred=True)
    assert not same_finding(a, replace(b, error_bound_m=6.0), deferred=True)
    assert not same_finding(a, replace(b, position_wgs84_amsl=(41.0, -93.0001, 300.0)), deferred=True)
    assert not same_finding(a, R, deferred=True)  # a deferred reading never equals a single-sample one


def test_tools_match_deferred_uses_identity_only():
    deferred = replace(R, first_seen_ms=900)
    moved = replace(deferred, captured_ms=9000, bearing_deg=-30.0, elevation_deg=-10.0)
    rows = [{'tool': n, 'source': 'fault', 'ok': True, 'data': moved.data(n)} for n in ('look', 'target_status')]
    preview = RetaskPreview.__new__(RetaskPreview)
    object.__setattr__(preview, 'reading', deferred)
    assert not preview.tools_match(rows)  # whole-data comparison still refuses angle drift
    assert preview.tools_match(rows, deferred)
    other = [{**row, 'data': replace(moved, error_bound_m=9.0).data(row['tool'])} for row in rows]
    assert not preview.tools_match(other, deferred)
