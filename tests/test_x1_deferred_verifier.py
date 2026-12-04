"""verify_x1_evidence_follow accepts re-looks of the same target on deferred tickets, and only those."""
from scripts.verify_x1_evidence_follow import _tools_match

DET = {"track_ref": "t", "class": "survey_marker", "bearing_deg": 10.0, "elevation_deg": -20.0,
       "position_estimate": {"lat_deg": 42.0, "lon_deg": -93.0, "alt_amsl_m": 318.0, "error_bound_m": 8.0}}


def rows(captured, bearing, elevation):
    shared = {"schema": "x1.contingency.tool.v1", "ok": True, "source": "fault", "error": None, "age_ms": 100}
    return [
        {**shared, "tool": "look", "data": {"captured_ms": captured, "track_id": "t", "truncated": False,
                                            "detections": [{"class": "survey_marker", "bearing_deg": bearing,
                                                            "elevation_deg": elevation}]}},
        {**shared, "tool": "target_status", "data": {
            "captured_ms": captured, "track_id": "t", "visible": True, "last_seen_age_ms_at_snapshot": 0,
            "position_wgs84_amsl": [42.0, -93.0, 318.0], "error_bound_m": 8.0}},
    ]


def test_relook_matches_only_on_a_deferred_perception():
    relooked = {"injected_tool_results": rows(9999, -50.0, -30.0)}
    single = {"t_ms": 1000, "detection": DET}
    assert not _tools_match(relooked, single, scoped=True)
    assert _tools_match(relooked, {**single, "first_seen_ms": 1000}, scoped=True)
    assert _tools_match({"injected_tool_results": rows(1000, 10.0, -20.0)}, single, scoped=True)


def test_a_different_target_never_matches():
    other = rows(9999, -50.0, -30.0)
    other[1]["data"]["error_bound_m"] = 9.0
    assert not _tools_match({"injected_tool_results": other}, {"t_ms": 1000, "first_seen_ms": 1000, "detection": DET},
                            scoped=True)
