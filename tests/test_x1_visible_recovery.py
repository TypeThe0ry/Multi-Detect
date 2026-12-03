# ruff: noqa: F811 -- imported pytest fixtures are injected by name
"""CPU vectors for C1 PR2b; explicitly not SITL telemetry or dispatch evidence."""

import json
from dataclasses import asdict, replace

import pytest
from test_x1_visible_calibration import c1, inputs, producer, sample  # noqa: F401

from multidetect.autonomy.serialization import canonical_sha256
from multidetect.autonomy.x1_mission_first import (
    Action,
    Battery,
    Bounds,
    Code,
    Environment,
    Evidence,
    HardClock,
    HardClockStatus,
    Policy,
    Reachability,
    Resources,
    evaluate,
)
from multidetect.autonomy.x1_motion_proof import MissionFirstFrame, MotionInputs
from multidetect.autonomy.x1_request_wire import render_x1_request
from multidetect.autonomy.x1_visible_calibration import VisibleFrameCapture
from multidetect.autonomy.x1_visible_recovery import (
    CLOCK_SOURCES,
    ClockReadback,
    ClockRule,
    JMask,
    PathReadback,
    preview_clock,
    quantize,
)
from multidetect.sim_teacher.x1_live_clearance import LiveContinueEvidence
from multidetect.sim_teacher.x1_native_handoff import AUTO_LAND
from multidetect.sim_teacher.x1_scenario_decision import DecisionTick

OFFBOARD = 6 << 16
ACTIONS = ("continue", "return", "land-now", "loiter", "retask")


def clock(scope, *, rule=ClockRule.NONE, candidates=ACTIONS, **changes):
    frame = scope.frame
    return replace(
        ClockReadback(
            frame,
            frame.hrt_us,
            frame.received_us,
            frame.timebase,
            "d" * 64,
            CLOCK_SOURCES,
            True,
            rule,
            tuple((a, rule) for a in candidates),
        ),
        **changes,
    )


def eligible(action, resources):
    return Evidence(
        action,
        resources,
        Environment(),
        proof_bound=True,
        control_verified=True,
        authorized=True,
        action_valid=True,
        installed_continue=action is Action.CONTINUE,
    )


def test_clock_not_applicable_is_not_unknown(c1):
    scope = c1[3]
    missing = preview_clock(
        scope.frame, None, frozenset(ACTIONS), continuous=True, control_current=True
    )
    absent = preview_clock(
        scope.frame, clock(scope), frozenset(ACTIONS), continuous=True, control_current=True
    )
    assert missing.h is None and missing.status is HardClockStatus.UNKNOWN
    assert absent.h == () and absent.status is HardClockStatus.ABSENT_CERTIFIED
    resources = Resources(
        Bounds(1, 1), Bounds(1, 1), Battery(10, 0, 95), plan_remaining_s=Bounds(0, 0)
    )
    ev = eligible(Action.RETURN, resources)
    for example in (resources, missing.apply_v2(resources)):
        checked = evaluate(Policy(), replace(ev, resources=example))
        assert checked.time is Reachability.UNKNOWN and Code.TIME_UNKNOWN in {
            x.code for x in checked.reasons
        }
    checked = evaluate(Policy(), replace(ev, resources=absent.apply_v2(resources)))
    assert checked.time is Reachability.NOT_APPLICABLE and checked.resources_reachable
    assert checked.available_time_s is checked.time_reserve_slack_s is None
    assert Code.PLAN_LATE in {r.code for r in checked.reasons}
    assert not {Code.TIME_UNKNOWN, Code.TIME_UNREACHABLE} & {r.code for r in checked.reasons}
    bad = replace(absent.apply_v2(resources), hard_clock=HardClock(Bounds(0, 0), Bounds(0, 1)))
    assert Code.INVALID_EVIDENCE in {
        r.code for r in evaluate(Policy(), replace(ev, resources=bad)).reasons
    }


def test_clock_bounded_and_strict(c1):
    scope = c1[3]
    scope = replace(scope, frame=replace(scope.frame, hrt_us=100_500_000))
    audit = clock(
        scope,
        rule=ClockRule.TOUCHDOWN_REQUIRED,
        now_s=Bounds(100, 101),
        deadline_s=Bounds(110, 112),
    )
    preview = preview_clock(
        scope.frame, audit, frozenset(ACTIONS), continuous=True, control_current=True
    )
    assert preview.h == (9, 12) and preview.status is HardClockStatus.PRESENT
    for lo, hi, expected in [
        (0, 9, Reachability.PROVEN_REACHABLE),
        (12, 13, Reachability.UNKNOWN),
        (13, 14, Reachability.PROVEN_UNREACHABLE),
    ]:
        e = eligible(Action.RETURN, preview.apply_v2(Resources(Bounds(0, 1), Bounds(lo, hi))))
        assert evaluate(Policy(), e).time is expected
    for deadline, expected in [
        (Bounds(0, 2), (0, 0)),
        (Bounds(110.5, 111.1), (9, 12)),
        (Bounds(4, 3), None),
        (Bounds(20_000, 20_000), None),
        (None, None),
    ]:
        assert (
            preview_clock(
                scope.frame,
                replace(audit, deadline_s=deadline),
                frozenset(ACTIONS),
                continuous=True,
                control_current=True,
            ).h
            == expected
        )
    assert quantize(0.11, 0.21, scale=10) == (0.1, 0.3)


@pytest.mark.parametrize(
    "changes",
    [
        dict(audited_sources=frozenset()),
        dict(continuous_and_aligned=False),
        dict(timebase="host"),
        dict(received_us=8_499_999),
        dict(candidate_rules=(("continue", ClockRule.NONE),)),
        dict(
            candidate_rules=(
                (
                    *tuple((a, ClockRule.NONE) for a in ACTIONS),
                    ("return", ClockRule.TOUCHDOWN_REQUIRED),
                )
            )
        ),
        dict(deadline_s=Bounds(540, 540)),
    ],
)
def test_no_default_clock_exemption(c1, changes):
    scope = c1[3]
    assert (
        preview_clock(
            scope.frame,
            clock(scope, **changes),
            frozenset(ACTIONS),
            continuous=True,
            control_current=True,
        ).h
        is None
    )


def scenario(
    c1,
    *,
    ne=(60, -8),
    z=None,
    phase="mc",
    index=5,
    lifecycle=None,
    speed=1,
    mode=OFFBOARD,
    wind=3,
    error=0.1,
    terrain_case=None,
    manifest=True,
    owner=None,
    audit=True,
    path_change=None,
    refs=(),
    native=True,
    dynamics_sha256=None,
    flight_factory=None,
    site_bounds=None,
    position_age_us=0,
    position_transform_error=0,
    position_reference_error=0,
    altitude_error=0.1,
):
    package, profile, route, scope, terrain, assumed = c1
    survey = {
        k: package.document["x1_live_evidence"][k]
        for k in ("scope_sha256", "dem_sha256", "obstacle_coverage", "obstacles")
    }
    survey["base_mission_sha256"] = scope.capability.base_mission_sha256
    # The source JSON has integers; the runtime package normalizes coverage to float.
    survey["obstacle_coverage"] = [int(v) for v in survey["obstacle_coverage"]]
    if site_bounds is not None:
        survey = site_bounds
    assert canonical_sha256(survey) == scope.capability.site_bounds_sha256
    z = 400 if z is None else z
    point = (*ne, z)
    pos = replace(
        scope.position,
        fix_ne_m=ne,
        source_us=scope.frame.hrt_us - position_age_us,
        received_us=scope.frame.received_us - position_age_us,
        fix_and_sync_bound_m=error,
        transform_bound_m=position_transform_error,
        reference_bound_m=position_reference_error,
    )
    scope = replace(scope, wind_upper_mps=wind, position=pos)
    plan = "a" * 64  # models the final compiled package/plan hash, not the base package hash
    start_index = len(route.steps) - 1 if lifecycle else index + 1
    suffix = route.steps[start_index:]
    remaining = canonical_sha256(
        dict(compiled_plan_sha256=plan, steps=[asdict(step) for step in suffix])
    )
    readback = PathReadback(
        scope.frame,
        scope.frame.hrt_us,
        scope.frame.received_us,
        scope.frame.timebase,
        "e" * 64,
        (mode >> 16 & 0xFF, mode >> 24 & 0xFF),
        point,
        altitude_error,
        speed,
        installed_suffix_sha256=remaining,
        confirmed_step_id=suffix[0].source_step_id,
        revision=1,
        confirmed_terminal_step_id=suffix[-1].source_step_id,
        suffix_envelope_verified=True,
        confirmed_step_index=start_index,
        confirmed_terminal_primitive=suffix[-1].primitive,
        native_home_ne_amsl=(
            *tuple(package.document["home"]),
            terrain.sample_local(*package.document["home"]).elevation_m,
        ),
        native_parameters=tuple(
            json.loads(scope.template_bytes)["px4_native_parameters"]["value"].items()
        ),
        verified_native_actions=frozenset({"return", "land-now"}),
    )
    if path_change:
        readback = replace(readback, **path_change)
    capture = VisibleFrameCapture(
        scope,
        sample(scope) if flight_factory else None,
        clock(scope, candidates=(*ACTIONS, *(f"loiter:{r}" for r in refs))) if audit else None,
        readback,
        flight_factory(scope.frame, remaining) if flight_factory else None,
    )
    p = producer(scope)
    host = LiveContinueEvidence(
        package,
        profile,
        terrain,
        route.steps,
        scope=scope.capability.scope_sha256,
        assumed_sim=assumed,
        corridor=route,
        mission_first_enabled=True,
        visible_provider=lambda **_: (capture, p),
        mission_first_capability=scope.capability,
        visible_site_bounds=survey,
        visible_dynamics_sha256=dynamics_sha256,
    )
    if manifest:
        # Independent precondition only; exercises existing gate, never transmits.
        host._corridor_rtl_available = lambda: True
    host.check_entry(index, point, dict(x=ne[0], y=ne[1], z=z, vx=speed, vy=0, vz=0))
    preview = host.capture_visible_proof(
        state=None,
        now_ns=int(scope.frame.frame_id),
        boot_ms=2000,
        point=point,
        global_boot_ms=pos.source_us // 1000,
        index=index,
    )
    frame = MissionFirstFrame(
        int(scope.frame.frame_id),
        9000,
        package.mission_id,
        1,
        0,
        False,
        True,
        phase,
        83,
        15,
        True,
        {},
        position_ne_amsl=point,
        active_motion_index=None if lifecycle else index,
        mission_first_inputs=MotionInputs(visible_proof=preview),
    )
    request = dict(
        request_id="run:1",
        event_id=1,
        state=dict(mission_id=package.mission_id, revision=1),
        remaining_plan_sha256=remaining,
        native_owner=None,
        actions=ACTIONS,
        hold_refs=refs,
        trigger="cadence",
    )
    if terrain_case == "pad":
        host.pad = replace(host.pad, radius_m=17)
    elif terrain_case == "dem":
        host.terrain = object()
    elif terrain_case == "negative_coverage":
        host.builder.obstacle_clearance = lambda box: -1.0  # overlap is not unavoidable collision
    elif terrain_case == "missing_coverage":
        host.builder.obstacle_clearance = lambda box: None
    kwargs = dict(
        custom_mode=mode,
        lifecycle=lifecycle,
        route_owner=owner,
        native_available=native,
        plan_digest=plan,
    )
    return host, frame, request, kwargs


def preview(*args, **kwargs):
    host, frame, request, context = scenario(*args, **kwargs)
    return host.preview_visible_ticket(frame, request, **context)


def test_stage_5_home_route_and_native_readback_preview(c1):
    result = preview(c1, refs=("hold:mc-here",))
    fields = result.recovery()
    assert fields["h"] == [] and "n" not in fields
    assert "l" in fields, (result.gaps, fields)
    assert len(fields["l"]) == 1
    pad, low, high, whlo, whhi, seconds_lo, seconds_hi, mask = fields["l"][0]
    assert (pad, low, high, whlo, whhi, seconds_lo, seconds_hi, mask) == (
        0,
        44,
        4515,
        0,
        44.8,
        2,
        215,
        15,
    )
    rtl = next(p for p in result.paths if p.action == "return")
    assert rtl.primitive.command == "MAV_CMD_NAV_RETURN_TO_LAUNCH"
    assert rtl.primitive.mode_after_command == "AUTO.RTL"
    assert rtl.primitive.target_ne_amsl == rtl.legs[-1].end
    assert "pose in home disk" in rtl.primitive.expected_readbacks
    assert [leg.phase for leg in rtl.legs] == ["mc", "mc", "landing"]
    assert result.installed_suffix_sha256 == result.request_key[-1]
    assert result.alternates[0].pad == 1 and result.alternates[0].hold_ref == "hold:mc-here"
    assert not preview(c1, manifest=False).recovery()["l"][0][-1] & JMask.ACTION_EXECUTABLE


def test_fw_suffix_previews_all_remaining_turns_and_touchdown(c1):
    route = c1[2]
    first = route.legs[0]
    point = tuple((a + b) / 2 for a, b in zip(first.start_amsl, first.end_amsl, strict=True))
    entry = dict(ne=point[:2], z=point[2], phase="fw", index=first.index, speed=15)
    result = preview(c1, **entry, error=0.001)
    assert set(result.recovery()) == {"h", "c"}
    (suffix,) = result.paths
    assert "c" not in preview(c1, **entry, error=0.1).recovery()
    assert suffix.legs[0].start == point
    assert tuple(leg.end for leg in suffix.legs if leg.phase == "fw" and leg.command_end) == (
        tuple(leg.end_amsl for leg in route.legs)
    )
    assert len(suffix.turn_boxes) == sum(leg.vertex_turn_deg > 1e-6 for leg in route.legs)
    assert {leg.phase for leg in suffix.legs} == {"fw", "transition", "mc", "landing"}
    assert suffix.legs[-1].end == suffix.primitive.target_ne_amsl
    assert suffix.primitive.command == "none; execute installed suffix"


def test_immediate_only_in_qualified_mc_entry_and_terminal_is_passive(c1):
    result = preview(c1, ne=(2, 0))
    assert result.recovery()["n"] == [0, 0, 17.8, 0, 85, 143]
    path = next(p for p in result.paths if p.action == "land-now")
    assert path.legs[0].end[:2] == path.legs[0].start[:2] == (2, 0)
    assert path.primitive.mode_after_command == "AUTO.LAND"
    auto_land = AUTO_LAND[0] << 16 | AUTO_LAND[1] << 24
    terminal = preview(c1, ne=(2, 0), lifecycle="approach", mode=auto_land, z=350)
    assert len(terminal.paths) == 1 and terminal.paths[0].action == "continue"
    assert terminal.paths[0].legs[0].phase == "landing" and terminal.paths[0].j[-1] == 15
    assert "n" not in terminal.recovery() and "l" not in terminal.recovery()
    for change in (
        {"ne": (10, 0), "error": 3},
        {"ne": (2, 0), "speed": 2.01},
        {"ne": (2, 0), "phase": "fw"},
        {"ne": (2, 0), "native": False},
        {"ne": (2, 0), "z": 405},
    ):
        assert "n" not in preview(c1, **change).recovery()


@pytest.mark.parametrize(
    "change",
    [
        dict(terrain_case="dem"),
        dict(terrain_case="pad"),
        dict(wind=3.01),
        dict(phase="back_transition"),
        dict(index=4),
        dict(owner="failsafe"),
        dict(path_change={"native_home_ne_amsl": (1, 0, 318.23)}),
        dict(path_change={"native_parameters": (("RTL_TYPE", 1),)}),
        dict(path_change={"source_us": 1_499_999}),
    ],
)
def test_no_home_row_for_wrong_scope_phase_or_readback(c1, change):
    result = preview(c1, **change)
    assert "l" not in result.recovery()
    if "owner" in change:
        assert "h" not in result.recovery()


@pytest.mark.parametrize("coverage", ["negative_coverage", "missing_coverage"])
def test_obstacle_overlap_or_missing_coverage_not_clear_or_collision(c1, coverage):
    row = preview(c1, terrain_case=coverage).recovery()["l"][0]
    assert not row[-1] & (JMask.OBSTACLE_CLEAR | JMask.OBSTACLE_COLLISION | JMask.ACTION_EXECUTABLE)
    assert "n" not in preview(c1, ne=(2, 0), terrain_case=coverage).recovery()


def test_route_upper_bound_does_not_get_reused_for_current_suffix(c1):
    data = preview(c1).recovery()
    assert data["c"] != data["l"][0][3:]
    clock_proof = preview(c1).clock
    home = data["l"][0][3:]
    battery = Battery(65, 0, 95)
    # Synthetic additional independent demand lower bound, not supplied by C1's 0 W model.
    for action, demand, duration, expected in (
        (Action.RETURN, Bounds(*home[:2]), Bounds(*home[2:4]), Reachability.PROVEN_REACHABLE),
        (Action.CONTINUE, Bounds(66, 70), Bounds(1, 240), Reachability.PROVEN_UNREACHABLE),
    ):
        ev = eligible(action, clock_proof.apply_v2(Resources(demand, duration, battery)))
        assert evaluate(Policy(), ev).energy is expected


def test_live_capture_rejects_duplicate_backwards_and_parameter_race(c1):
    live, frame, req, kwargs = scenario(c1)
    old = frame.mission_first_inputs.visible_proof.capture
    p = live._visible_battery_producer
    for hrt, gen, expected in (
        (2_000_000, 1, False),
        (1_999_999, 1, False),
        (2_100_000, 2, False),
        (2_200_000, 2, True),
    ):
        now_ns = 9_001_000_000 + hrt * 1000
        params = replace(old.scope.parameters, generation=gen, parameter_sha256=str(gen) * 64)
        stamp = replace(
            old.scope.frame,
            hrt_us=hrt,
            received_us=now_ns // 1000,
            frame_id=str(now_ns),
            parameter_generation=gen,
            parameter_sha256=params.parameter_sha256,
        )
        scope = replace(old.scope, parameters=params, frame=stamp, position=None)
        capture = replace(old, scope=scope, clock=clock(scope))
        live.visible_provider = lambda capture=capture, **_: (capture, p)
        proof = live.capture_visible_proof(
            state=None, now_ns=now_ns, boot_ms=hrt // 1000, point=None, global_boot_ms=None, index=5
        )
        active = replace(
            frame, frame_id=now_ns, mission_first_inputs=MotionInputs(visible_proof=proof)
        )
        assert ("h" in live.preview_visible_ticket(active, req, **kwargs).recovery()) is expected
    assert (
        "h" not in live.preview_visible_ticket(replace(frame, frame_id=1), req, **kwargs).recovery()
    )


@pytest.mark.parametrize("ticket_kind", ["event", "cadence"])
def test_real_ticket_ledger_key_and_v1_bytes_do_not_change(c1, ticket_kind):
    host, frame, request, context = scenario(c1)
    package, profile = c1[:2]
    seen = []
    for with_preview in (False, True):
        records = []

        def backend(wire):
            seen.append(wire)
            return b"{}"

        runtime = DecisionTick(
            package,
            profile,
            backend,
            None,
            records.append,
            run_id="r",
            plan_digest=context["plan_digest"],
            now_ms=lambda: frame.t_ms,
            decision_cadence_s=1 if ticket_kind == "cadence" else 0,
        )
        opt = {}
        if with_preview:
            # Exact offered action menu, including non-recovery actions (all _FIELDS).
            from multidetect.autonomy.x1_contingency_executor import _FIELDS

            old = frame.mission_first_inputs.visible_proof
            capture = replace(
                old.capture, clock=clock(old.capture.scope, candidates=tuple(_FIELDS))
            )
            reduced = replace(
                frame,
                mission_first_inputs=MotionInputs(visible_proof=replace(old, capture=capture)),
            )
            opt["visible_ticket"] = lambda f, r: host.preview_visible_ticket(f, r, **context)
        else:
            reduced = replace(frame, mission_first_inputs=MotionInputs())
        options = (
            dict(events=(("target_lost", "tracker"),), ticket_kind="event")
            if ticket_kind == "event"
            else dict(
                mission_progress={
                    "phase": "approach",
                    "remaining_plan_sha256": request["remaining_plan_sha256"],
                },
                ticket_kind="cadence",
            )
        )
        try:
            runtime.tick(reduced, **options, **opt)
            assert runtime.future is not None
            runtime.future.result(timeout=2)
        finally:
            runtime.pool.shutdown()
        assert len(
            [rec for rec in records if rec["message_type"] == "scenario_visible_pr2b"]
        ) == int(with_preview)
        if with_preview:
            ledger = next(rec for rec in records if rec["message_type"] == "scenario_visible_pr2b")
            assert ledger["request_key"] == (
                seen[-1]["request_id"],
                seen[-1]["event_id"],
                package.mission_id,
                1,
                seen[-1]["remaining_plan_sha256"],
            )
            assert ledger["recovery_preview"]["h"] == []
            json.dumps(ledger, allow_nan=False)
        assert not ("recovery" in seen[-1] or "wire_v" in seen[-1])
    for style in ("live", "canonical"):
        ordinary, previewed = [
            render_x1_request(task="fixture", base_request=x, style=style).user_content.encode()
            for x in seen
        ]
        assert ordinary == previewed


def test_mismatched_active_step_does_not_claim_installed_suffix(c1):
    outcome = preview(c1, path_change={"confirmed_step_index": 7})
    assert "c" not in outcome.recovery() and outcome.installed_suffix_sha256 is None
