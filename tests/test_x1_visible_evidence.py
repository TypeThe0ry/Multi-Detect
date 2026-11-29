import ast
from copy import deepcopy
from dataclasses import asdict, replace
from pathlib import Path

import pytest
from multidetect.autonomy.x1_contingency_state import compact_json
from multidetect.autonomy.x1_mission_first import (
    Action,
    Bounds,
    Clearance,
    Code,
    Policy,
    Quality,
    Reachability,
    evaluate,
    select_action,
)

from multidetect.autonomy.airframe_profile import load_airframe_profile
from multidetect.autonomy.x1_visible_evidence import (
    VISIBLE_LABEL_POLICY,
    RouteEnvelope,
    VisiblePackageConstants,
    evidence_from_request,
    label_is_trainable,
)

C, R, L, T = Action.CONTINUE, Action.RETURN, Action.LAND_NOW, Action.RETASK
CONSTANTS = VisiblePackageConstants(
    authorized_actions=frozenset({R, L, T}),
    distance_error_m=0.01,
    continue_route=RouteEnvelope(100, 8, 15, 1),
    return_route=RouteEnvelope(50, 8, 15, 1),
    max_ground_speed_mps=30,
    min_travel_power_w=90,
    power_upper_factor=1,
    transition_max_s=20,
    land_now_max_s=10,
)


@pytest.fixture(scope="module")
def profile():
    root = Path(__file__).resolve().parents[1]
    return load_airframe_profile(root / "configs/airframes/delta_tailsitter_gimbal.json")


def battery_result(wh=15, error=3, *, age=10, ok=True):
    return {
        "schema": "x1.contingency.tool.v1",
        "tool": "battery_status",
        "ok": ok,
        "age_ms": age,
        "source": "battery_bounded_energy",
        "error": None if ok else "stale",
        "data": {"remaining_wh": wh, "absolute_error_wh": error} if ok else None,
    }


def request(*, results=(), home=100, waypoint=200, mode="mc", phase="cruise"):
    return {
        "schema": "x1.contingency.request.v1",
        "request_id": "oracle:1",
        "event_id": 1,
        "deadline_ms": 4_000,
        "native_owner": None,
        "remaining_plan_sha256": "a" * 64,
        "actions": [a.value for a in (C, R, L, T)],
        "hold_refs": [],
        "mission_progress": {
            "home_distance_m": home,
            "next_waypoint_distance_m": waypoint,
            "step_id": "test-step",
            "primitive": "fw_goto_waypoint",
            "phase": phase,
            "remaining_energy_wh": 50,
            "remaining_time_s": 300,
            "remaining_plan_sha256": "a" * 64,
            "hold": {"active": False},
        },
        "state": {
            "t_ms": 1_000,
            "telemetry": {
                "battery": {"age_ms": 50, "pct": 42, "charge_state": 1},
                "vtol": {"age_ms": 20, "state": mode},
            },
        },
        "perception": {"schema": "x1.contingency.tool.v1", "results": list(results)},
    }


def canonical(evidence):
    return compact_json({action.value: asdict(row) for action, row in evidence.items()}).encode()


def reverse_keys(value):
    if isinstance(value, dict):
        return {k: reverse_keys(v) for k, v in reversed(tuple(value.items()))}
    if isinstance(value, list):
        return [reverse_keys(item) for item in value]
    return value


@pytest.mark.parametrize(
    "name,results,home,waypoint,mode,expected,energy,quality",
    [
        ("overlap", [battery_result()], 100, 200, "fw", C, Reachability.UNKNOWN, Quality.VERIFIED),
        (
            "ample",
            [battery_result(50)],
            100,
            200,
            "fw",
            C,
            Reachability.PROVEN_REACHABLE,
            Quality.VERIFIED,
        ),
        (
            "possible crash is not proof",
            [battery_result(0, 0)],
            100,
            200,
            "fw",
            None,
            Reachability.PROVEN_UNREACHABLE,
            Quality.VERIFIED,
        ),
        (
            "mc below separate floor",
            [battery_result(1, 0.2)],
            2400,
            3000,
            "mc",
            None,
            Reachability.PROVEN_UNREACHABLE,
            Quality.VERIFIED,
        ),
        (
            "no battery and no calibrated fallback",
            [],
            100,
            200,
            "mc",
            C,
            Reachability.UNKNOWN,
            Quality.MISSING,
        ),
    ],
)
def test_golden_vectors(profile, name, results, home, waypoint, mode, expected, energy, quality):
    req = request(results=results, home=home, waypoint=waypoint, mode=mode)
    saved = deepcopy(req)
    first = evidence_from_request(req, profile=profile, package_constants=CONSTANTS)
    again = evidence_from_request(reverse_keys(req), profile=profile, package_constants=CONSTANTS)
    assert first == again and canonical(first) == canonical(again)
    assert canonical(first) == canonical(
        evidence_from_request(
            req,
            profile=profile,
            package_constants=CONSTANTS,
        )
    )
    assert req == saved
    assert tuple(first) == (C, R, L, T)
    selection = select_action(VISIBLE_LABEL_POLICY, first)
    assert selection == select_action(VISIBLE_LABEL_POLICY, dict(reversed(tuple(again.items()))))
    assert selection.action is expected, name
    assert not selection.emergency_unavailable
    assert evaluate(VISIBLE_LABEL_POLICY, first[C]).energy is energy
    assert first[C].quality is quality
    assert first[L].emergency.immediate.applicable is (mode == "mc")
    assert not first[L].emergency.immediate.qualified_pad
    assert not first[C].emergency.uncontrolled_contact_proven
    assert not first[C].emergency.recovery_set_complete
    assert not first[T].action_valid  # Permission alone cannot supply a replacement plan.
    for row in first.values():
        decision = evaluate(VISIBLE_LABEL_POLICY, row)
        assert decision.terrain is decision.obstacle is Clearance.UNKNOWN
        assert row.resources.hard_clock is None
        assert row.resources.plan_remaining_s == Bounds(300, 300)
    if name in {"possible crash is not proof", "mc below separate floor"}:
        assert not label_is_trainable(selection.action, {L})
        assert Code.ENERGY_UNREACHABLE in {r.code for r in selection.blocking_reasons[C]}


def test_clock_free_visible_projection(profile, monkeypatch):
    import time

    req = request(results=[battery_result()])
    first = canonical(evidence_from_request(req, profile=profile, package_constants=CONSTANTS))

    def fail():
        raise AssertionError("oracle read a clock")

    with monkeypatch.context() as patch:
        for name in (
            "time",
            "time_ns",
            "monotonic",
            "monotonic_ns",
            "perf_counter",
            "perf_counter_ns",
        ):
            patch.setattr(time, name, fail)
        again = canonical(evidence_from_request(req, profile=profile, package_constants=CONSTANTS))
    assert first == again


def test_bounds_and_return_only_targets_home(profile):
    req = request(results=[battery_result()], home=100, waypoint=200, mode="fw")

    def build():
        return evidence_from_request(req, profile=profile, package_constants=CONSTANTS)

    nominal = build()
    assert nominal[C].resources.available_wh == Bounds(12, 18)
    transit_s = (100.01 + 2 * 200.01 + 100) / 8 + 15
    assert nominal[C].resources.duration_s.upper == pytest.approx(transit_s + 20)
    assert nominal[C].resources.demand_wh.upper == pytest.approx(transit_s * 750 / 3600 + 6)
    assert nominal[C].resources.demand_wh.lower == pytest.approx((200 - 0.01) / 30 * 90 / 3600)
    assert nominal[R].resources.duration_s.upper == pytest.approx((100.01 + 50) / 8 + 15 + 20)
    req["mission_progress"]["next_waypoint_distance_m"] = 9876
    req["hold_refs"] = ["closer-is-not-a-landing-site"]
    changed = build()
    assert changed[R] == nominal[R]
    assert changed[C].resources.demand_wh.upper > nominal[C].resources.demand_wh.upper
    assert changed[C].resources.demand_wh.lower > nominal[C].resources.demand_wh.lower
    # An overlapping battery cannot become an impossibility from the modeled upper alone.
    upper_only = evidence_from_request(
        req,
        profile=profile,
        package_constants=replace(
            CONSTANTS,
            min_travel_power_w=None,
        ),
    )[C]
    assert upper_only.resources.demand_wh.lower == 0
    assert evaluate(VISIBLE_LABEL_POLICY, upper_only).energy is Reachability.UNKNOWN


def test_transition_and_hold_use_only_visible_times(profile):
    req = request(results=[battery_result()], phase="transition", mode="front_transition")
    req["mission_progress"]["hold"] = {"active": True, "remaining_s": 7}
    evidence = evidence_from_request(req, profile=profile, package_constants=CONSTANTS)
    assert evidence[C].resources.duration_s.upper == pytest.approx((100.01 + 400.02 + 100) / 8 + 62)
    req["mission_progress"]["hold"].pop("remaining_s")
    assert (
        evidence_from_request(req, profile=profile, package_constants=CONSTANTS)[C].quality
        is Quality.MISSING
    )


def test_explicit_battery_fallback_and_ordered_tool_priority(profile):
    req = request()
    constants = replace(CONSTANTS, progress_energy_error_wh=6, battery_pct_error_points=5)

    def build(**kwargs):
        return evidence_from_request(req, profile=profile, package_constants=constants, **kwargs)[C]

    assert build().resources.available_wh == Bounds(44, 56)
    req["mission_progress"].pop("remaining_energy_wh")
    pct = build().resources.available_wh
    assert (pct.lower, pct.upper) == pytest.approx((97.68 * 0.37, 97.68 * 0.47))
    req["perception"]["results"] = [battery_result(15), battery_result(3, 1)]
    assert build(tool_results=[battery_result(70)]).resources.available_wh == Bounds(2, 4)
    req["perception"]["results"].append(battery_result(age=1001))
    assert build().quality is Quality.MISSING
    req.pop("perception")
    assert build(tool_results=[battery_result(0, 3)]).resources.available_wh == Bounds(0, 3)


@pytest.mark.parametrize(
    "bad",
    [
        battery_result(age=-1),
        battery_result(age=True),
        battery_result(ok=False),
        battery_result(1000),
        battery_result(float("nan")),
        battery_result(error=-1),
        battery_result(error=None),
    ],
)
def test_unusable_last_tool_result_is_missing(profile, bad):
    req = request(results=[battery_result(), bad])
    evidence = evidence_from_request(
        req,
        profile=profile,
        package_constants=replace(
            CONSTANTS,
            progress_energy_error_wh=1,
        ),
    )
    assert evidence[C].resources.available_wh is None
    assert evidence[C].quality is Quality.MISSING
    assert select_action(VISIBLE_LABEL_POLICY, evidence).action is C


def test_stale_telemetry_and_binding(profile):
    req = request()
    req["state"]["telemetry"]["battery"]["age_ms"] = 5001
    req["state"]["telemetry"]["vtol"]["age_ms"] = 1501
    constants = replace(CONSTANTS, progress_energy_error_wh=1, battery_pct_error_points=1)
    evidence = evidence_from_request(req, profile=profile, package_constants=constants)
    assert evidence[C].quality is Quality.MISSING and evidence[C].resources.available_wh is None
    assert not evidence[L].emergency.immediate.applicable
    assert select_action(Policy(), evidence).action is C
    req["mission_progress"]["remaining_plan_sha256"] = "b" * 64
    evidence = evidence_from_request(req, profile=profile, package_constants=constants)
    assert not evidence[C].installed_continue
    assert select_action(VISIBLE_LABEL_POLICY, evidence).action is None


def test_unlisted_fields_cannot_supply_emergency_or_retask(profile):
    req = request(results=[battery_result()])
    first = evidence_from_request(req, profile=profile, package_constants=CONSTANTS)
    req["state"]["t_ms"] += 100_000
    req["deadline_ms"] += 200_000
    req["motion_proof"] = {"collision": True, "qualified_pad": True}
    req["live_admission"] = [L.value, T.value]
    req["state"]["telemetry"]["gps"] = {"age_ms": 0, "fix_type": 3}
    req["mission_progress"]["eta_s"] = 0
    again = evidence_from_request(req, profile=profile, package_constants=CONSTANTS)
    assert canonical(first) == canonical(again)


def test_sampled_clearance_does_not_become_a_sweep(profile):
    req = request(
        results=[
            battery_result(),
            {"tool": "terrain_ahead", "ok": True, "data": {"min_sample_margin_m": 100}},
            {"tool": "route_status", "ok": True, "data": {"steps": []}},
        ]
    )
    req["state"]["telemetry"]["obstacle"] = {"age_ms": 0, "conflict": False, "clearance_m": 100}
    evidence = evidence_from_request(req, profile=profile, package_constants=CONSTANTS)
    decision = evaluate(VISIBLE_LABEL_POLICY, evidence[C])
    assert decision.terrain is decision.obstacle is Clearance.UNKNOWN
    assert not evidence[C].environment.landing_survey_verified


@pytest.mark.parametrize(
    "label,admission,expected",
    [
        (C, set(), True),
        ("continue", set(), True),
        (None, {C}, False),
        (L, {R}, False),
        (L, {"land-now"}, True),
        ("return", {R}, True),
        (R, "return", False),
        ("unsupported", {"unsupported"}, False),
    ],
)
def test_gate(label, admission, expected):
    assert label_is_trainable(label, admission) is expected


def test_projection_uses_no_runtime_modules():
    repo = Path(__file__).resolve().parents[1]
    module = repo / "src/multidetect/autonomy/x1_visible_evidence.py"
    modules = {
        node.module
        for node in ast.walk(ast.parse(module.read_text(encoding="utf-8")))
        if isinstance(node, ast.ImportFrom) and node.level
    }
    assert modules == {
        "airframe_profile", "x1_contingency_state", "x1_mission_first",
        "x1_request_wire", "x1_retask_menu", "x1_visible_battery", "serialization",
        "x1_plan",  # static public capability name only
    }
    # The oracle can decode the frozen interval without importing a collector,
    # calibration producer, sealed policy, or any readback dependencies.
    codec = module.with_name("x1_visible_battery.py")
    assert {
        node.module for node in ast.walk(ast.parse(codec.read_text(encoding="utf-8")))
        if isinstance(node, ast.ImportFrom) and node.level
    } == {"x1_mission_first"}
    assert not any(
        isinstance(node, ast.Import)
        for node in ast.walk(ast.parse(module.read_text(encoding="utf-8")))
    )
