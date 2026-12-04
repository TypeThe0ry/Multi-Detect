# ruff: noqa: F811 -- pytest resolves these fixture imports by name.
"""PR2d CPU vectors. Fault observations are synthetic, not detector successes."""

import json
from dataclasses import replace

import pytest
from test_x1_visible_calibration import c1, inputs  # noqa: F401
from test_x1_visible_recovery import ACTIONS, clock, scenario

from multidetect.autonomy.mission_plan import validate_mission_plan
from multidetect.autonomy.x1_perception_tools import PerceptionSources, ToolRunner
from multidetect.autonomy.x1_request_wire import render_x1_request
from multidetect.autonomy.x1_retask_menu import AUTHORIZED_TASK, recipe
from multidetect.sim_teacher.x1_retask import AirborneRouteSlot
from multidetect.sim_teacher.x1_scenario_decision import DecisionTick
from multidetect.sim_teacher.x1_scenario_observation import (
    injected_target_reading,
    project_target_found,
)
from multidetect.sim_teacher.x1_visible_retask import (
    final_home_matches,
    preview_retask,
    reprove_scoped_dispatch,
    suffix_sha256,
)


requires_tokenizers = pytest.mark.skipif(
    __import__("importlib.util").util.find_spec("tokenizers") is None,
    reason="wire v2 token-budget checks need the tokenizers package (live venv-vlm has it)",
)


@pytest.fixture
def boundary(c1, monkeypatch):
    terrain = c1[4]
    home = terrain.sample_local(0, 0).elevation_m
    live, frame, request, context = scenario(
        c1, phase="fw", index=4, ne=(0, 0), z=home + 65, speed=14, flight_factory=lambda *_: None
    )
    # Positive contract vector uses a flat synthetic surveyed surface. Never
    # use this stand-in to certify the Iowa route or real terrain/obstacles.
    monkeypatch.setattr(
        "multidetect.autonomy.x1_motion_proof._terrain_bounds", lambda _terrain, _box: (home, home)
    )
    slot = AirborneRouteSlot()
    slot.enter_tick(4)
    live.retask_bounds = json.loads(c1[3].template_bytes)["airborne_retask"]["value"]
    # CPU-only entry certificate: the pinned nominal C1 template has no FW
    # retask slot. This synthetic bound must never be installed in production.
    live.suffixes[2] = replace(live.suffixes[1], entry=(-28, 28, -28, 28, home + 62, home + 68))
    live.stage_retask = slot.stage
    live.check_entry(4, frame.position_ne_amsl, dict(x=0, y=0, z=home + 65, vx=14, vy=0, vz=0))
    obs = project_target_found(
        {
            "track_ref": "track:1",
            "class": "survey_marker",
            "bearing_deg": 12,
            "elevation_deg": -10,
            "position_estimate": {
                "lat_deg": terrain.origin_latitude_deg + 0.001,
                "lon_deg": terrain.origin_longitude_deg + 0.002,
                "alt_amsl_m": home,
                "error_bound_m": 2,
            },
        },
        observed_ms=9000,
        now_ms=9000,
    )
    reading = injected_target_reading(obs)
    frame = replace(
        frame,
        retask_boundary=True,
        retask_gimbal_ready=True,
        retask_finding_ne=terrain.local_from_wgs84(*reading.position_wgs84_amsl[:2]),
        retask_finding_error_m=reading.error_bound_m,
        remaining_energy_wh=95,
        remaining_time_s=540,
    )
    request["state"].update(
        latest_event_id=1,
        telemetry={"target": {**obs["target_status"], "source": "fault"}},
        events=[dict(id=1, type="target_found", t_ms=9000, source="fault")],
    )
    context.update(task=AUTHORIZED_TASK, route_slot=slot, executor_supported=True)
    return live, frame, request, reading, context


def test_exact_suffix_preview_and_install_readback(boundary):
    live, frame, request, reading, context = boundary
    offer = preview_retask(*boundary[:4], **context)
    assert offer is not None
    assert offer.resources_reachable()
    assert offer.path.j == (0.0, 64.1, 0, 304, 15)  # C1 route proof, not the plan budget
    assert [step.command.kind for step in offer.steps] == [
        "orbit",
        "reposition",
        "transition",
        "mc_reposition",
        "land",
    ]
    assert offer.steps[0].command.radius_m == 56 and offer.steps[0].command.duration_s == 12
    assert offer.steps[2].command.metadata["x1_retask_timeout_s"] == 20
    assert offer.steps[-2].command.metadata["x1_retask_timeout_s"] == 119
    assert offer.path.legs[-1].end == live.pad.point
    slot = context["route_slot"]
    assert slot.prepared is None and slot.at(4) is None
    plan = validate_mission_plan(
        recipe(), capabilities=frozenset(request.get("capabilities", ["airframe:x1"]))
    )
    assert slot.stage_scoped(plan, 1, offer)
    assert slot.replace_remaining(plan, 1)
    installed = slot.installed_at(4)
    assert (
        installed.revision == 2
        and installed.scoped_suffix_sha256 == suffix_sha256(installed.steps) == offer.suffix_sha256
    )
    assert installed.steps[0].command.to_dict() == offer.install_template()["active_command"]
    assert not slot.replace_remaining(plan, 1) and not slot.stage_scoped(plan, 1, offer)
    assert preview_retask(live, frame, request, reading, **context) is None
    evidence = dict(
        revision=2,
        suffix_digest=installed.scoped_suffix_sha256,
        landed_state=1,
        vtol_state=3,
        position=live.pad.point,
        radius_m=live.pad.radius_m,
        elevation_error_m=live.pad.elevation_error_m,
    )
    assert final_home_matches(offer, **evidence)
    for change in (
        dict(revision=1),
        dict(suffix_digest="0" * 64),
        dict(landed_state=2),
        dict(vtol_state=4),
        dict(position=(17, 0, live.pad.point[2])),
    ):
        assert not final_home_matches(offer, **(evidence | change))


@pytest.mark.parametrize(
    "change",
    [
        "authorization",
        "track",
        "detector",
        "boundary",
        "phase",
        "executor",
        "owner",
        "earth",
        "wind",
        "gimbal",
        "revision",
        "suffix",
        "home",
        "expired",
        "event",
        "survey",
    ],
)
def test_no_offer_without_complete_contract(boundary, change):
    live, frame, request, reading, context = boundary
    if change == "authorization":
        context["task"] = "Do not retask. " + AUTHORIZED_TASK
    elif change == "track":
        reading = replace(reading, track_id="track:2")
    elif change == "detector":
        request["state"]["events"][0]["source"] = "tracker"
    elif change == "boundary":
        frame = replace(frame, active_motion_index=3)
    elif change == "phase":
        frame = replace(frame, vtol_state="mc")
    elif change == "executor":
        context["executor_supported"] = False
    elif change == "owner":
        context["route_owner"] = "PX4"
    elif change == "earth":
        live.builder.obstacle_clearance = lambda _: None
    elif change == "wind":
        old = frame.mission_first_inputs.visible_proof
        frame = replace(
            frame,
            mission_first_inputs=replace(
                frame.mission_first_inputs,
                visible_proof=replace(old, constants=replace(old.constants, distance_error_m=None)),
            ),
        )
    elif change == "gimbal":
        frame = replace(frame, retask_gimbal_ready=False)
    elif change == "revision":
        frame = replace(frame, revision=2)
    elif change == "suffix":
        request["remaining_plan_sha256"] = "f" * 64
    elif change == "home":
        old = frame.mission_first_inputs.visible_proof
        frame = replace(
            frame,
            mission_first_inputs=replace(
                frame.mission_first_inputs,
                visible_proof=replace(
                    old,
                    capture=replace(
                        old.capture, path=replace(old.capture.path, native_home_ne_amsl=(1, 2, 3))
                    ),
                ),
            ),
        )
    elif change == "expired":
        frame = replace(frame, t_ms=9501)
    elif change == "event":
        request["state"]["latest_event_id"] = 2
    elif change == "survey":
        live._visible_site_bounds = None
    assert preview_retask(live, frame, request, reading, **context) is None
    assert context["route_slot"].prepared is None


@requires_tokenizers
def test_menu_wire_tools_plan_and_resource_equalities(boundary):
    offer = preview_retask(*boundary[:4], **boundary[4])
    assert offer is not None
    request = boundary[2] | offer.wire()
    for style in ("live", "canonical"):
        doc = json.loads(
            render_x1_request(task=AUTHORIZED_TASK, base_request=request, style=style).user_content
        )
        assert doc["request"]["recovery"]["r"] == [0, *offer.path.j]
        assert doc["request"]["retask_menu"]["plan"] == recipe()
    tools = tuple(
        dict(tool=name, ok=True, source="fault", data=offer.reading.data(name))
        for name in ("look", "target_status")
    )
    assert offer.tools_match(tools)
    assert not offer.tools_match(tools[1:])
    assert not offer.tools_match((tools[0] | {"source": "detector"}, tools[1]))
    assert not offer.tools_match(
        (tools[0], tools[1] | {"data": tools[1]["data"] | {"track_id": "track:2"}})
    )
    w, t = offer.path.j[1], offer.path.j[3]
    equal = replace(offer, b=(w, w + 1), h=(t, t + 1))
    assert equal.resources_reachable()
    assert not replace(equal, b=(w - 0.1, w + 1)).resources_reachable()
    assert not replace(equal, h=(t - 1, t + 1)).resources_reachable()
    assert not replace(equal, h=None).resources_reachable()
    assert replace(equal, h=()).resources_reachable()
    for params in (
        dict(radius_m=57),
        dict(duration_s=13),
        dict(altitude_agl_m=66),
        dict(target_ref="finding:2"),
    ):
        plan = recipe()
        plan["steps"][0]["params"].update(params)
        assert not offer.matches_plan(
            validate_mission_plan(plan, capabilities=frozenset({"airframe:x1"}))
        )


@requires_tokenizers
@pytest.mark.parametrize(
    ("variant", "expected"),
    [
        ("exact", "mission_plan_replaced"),
        ("v2_exact", "mission_plan_replaced"),
        ("v2_tampered", "visible_v2_candidate_mismatch"),
        ("v2_low_reserve", "visible_v2_candidate_mismatch"),
        ("tampered", "retask_candidate_plan_mismatch"),
        ("one_tool", "retask_candidate_tools_mismatch"),
        ("no_authorization", "retask_candidate_not_offered"),
        ("owner_changed", "retask_candidate_stale"),
        ("revision_changed", "event_revision_changed"),
    ],
)
def test_decision_tick_tool_runner_and_slot(boundary, variant, expected):
    live, frame, _, reading, context = boundary
    captured = frame.mission_first_inputs.visible_proof
    if variant in ("v2_exact", "v2_tampered"):
        # Synthetic high-SoC contract vector; not a measured C1 flight.
        captured = replace(captured, battery_proof=replace(captured.battery_proof, b=(92, 93)))
    capture = captured.capture
    capture = replace(
        capture,
        clock=clock(capture.scope, candidates=(*ACTIONS, "abort-transition", "gimbal-retarget")),
    )
    frame = replace(
        frame,
        mission_first_inputs=replace(
            frame.mission_first_inputs, visible_proof=replace(captured, capture=capture)
        ),
    )
    slot = context["route_slot"]
    markers = []
    requests = []
    now = lambda: 9000  # noqa: E731 -- one host tick / fixed CPU clock
    perception = project_target_found(
        {
            "track_ref": reading.track_id,
            "class": reading.label,
            "bearing_deg": reading.bearing_deg,
            "elevation_deg": reading.elevation_deg,
            "position_estimate": dict(
                zip(("lat_deg", "lon_deg", "alt_amsl_m"), reading.position_wgs84_amsl, strict=True),
                error_bound_m=reading.error_bound_m,
            ),
        },
        observed_ms=reading.captured_ms,
        now_ms=now(),
    )
    tools = ("target_status",) if variant == "one_tool" else ("look", "target_status")

    def backend(request):
        idx = request["perception"]["call_index"]
        requests.append(request)
        if idx < len(tools):
            return json.dumps(
                dict(
                    schema="x1.contingency.tool.v1",
                    tool=tools[idx],
                    args={},
                    request_id=request["request_id"],
                    call_index=idx,
                )
            )
        plan = recipe()
        if variant in ("tampered", "v2_tampered"):
            plan["steps"][0]["params"]["radius_m"] = 57
        return json.dumps(
            dict(
                schema="x1.contingency.decision.v1",
                request_id=request["request_id"],
                event_id=request["event_id"],
                mission_id=request["state"]["mission_id"],
                revision=request["state"]["revision"],
                action="retask",
                params={"plan": plan},
            )
        )

    task = "Return home and land." if variant == "no_authorization" else AUTHORIZED_TASK
    context["task"] = task
    v2 = variant.startswith("v2_")
    backend.x1_wire_version = 2 if v2 else 1
    backend.x1_task = task

    def visible_ticket(frame, request):
        return live.preview_visible_ticket(frame, request, **{
            k: context[k] for k in ("custom_mode", "lifecycle", "route_owner", "native_available", "plan_digest")
        })

    def produce(frame, request, reading, *, offered=None, decision=None):
        offer = preview_retask(live, frame, request, reading, offered=offered, **context)
        if decision is None or offer is None:
            return offer
        assert offer.resources_reachable()
        assert slot.stage_scoped(decision.plan, frame.revision, offer)
        return offer.build_motion_proof(live, decision, frame)

    runtime = DecisionTick(
        live.builder.package,
        live.builder.profile,
        backend,
        None,
        markers.append,
        run_id="r",
        plan_digest=context["plan_digest"],
        now_ms=now,
        replace_remaining=slot.replace_remaining,
        mission_first_policy=live._visible_capability,
        mission_first_event=lambda _: True,
        scoped_retask_task=task,
        visible_wire=v2, sitl_transport=v2,
        tool_runner=ToolRunner(PerceptionSources(injected_target=lambda: reading), clock_ms=now),
    )
    try:
        runtime.tick(
            frame,
            events=(("target_found", "fault"),),
            observations=(("target", perception["target_status"], "fault"),),
            step_boundary=True,
            perception=perception,
            visible_retask=produce,
            visible_ticket=visible_ticket if v2 else None,
        )
        reply = runtime.future.result(timeout=2)
        assert ("retask_menu" in requests[-1]) == (variant != "no_authorization")
        offer = runtime.pending_retask
        if variant == "owner_changed":
            context["route_owner"] = "PX4"
        if variant == "revision_changed":
            frame = replace(frame, revision=2)
        runtime.tick(frame, step_boundary=True, perception=perception, visible_retask=produce)
        assert runtime.recent_receipts[-1]["reason"] == expected
        assert runtime.pending_retask is None
        if v2:
            assert requests[-1]["recovery"] == requests[0]["recovery"]
            selected = None if variant == "v2_low_reserve" else ("retask", 0)
            assert runtime.executor.last_visible_audit["oracle"] == selected
            if variant == "v2_low_reserve":
                assert "mf_energy_reserve_shortfall" in runtime.executor.last_visible_audit["blocking_reasons"]["retask"]
        if variant in ("exact", "v2_exact"):
            route = slot.installed_at(4)
            assert route.revision == runtime.revision == 2
            assert route.plan_sha256 == runtime.plan_digest == offer.plan_sha256
            assert suffix_sha256(route.steps) == offer.suffix_sha256
            decision, admitted = runtime.installed_retask
            assert (
                reprove_scoped_dispatch(
                    live, decision, admitted, offer, route.steps, custom_mode=context["custom_mode"]
                )
                is not None
            )
            assert (
                reprove_scoped_dispatch(
                    live,
                    decision,
                    admitted,
                    offer,
                    route.steps[1:],
                    custom_mode=context["custom_mode"],
                )
                is None
            )
            from dataclasses import replace as _replace

            from multidetect.autonomy.x1_sitl_policy import RETASK_DISPATCH_MAX_AGE_MS

            captured = offer.reading.captured_ms
            for age, expected in ((RETASK_DISPATCH_MAX_AGE_MS, True), (RETASK_DISPATCH_MAX_AGE_MS + 1, False),
                                  (-1, False)):
                aged = _replace(admitted, t_ms=captured + age)
                result = reprove_scoped_dispatch(
                    live, decision, aged, offer, route.steps, custom_mode=context["custom_mode"])
                if not expected:
                    assert result is None, age
                else:
                    assert result is not None, age
            assert (
                runtime.executor.apply(reply.wire, frame, now_ms=now()).reason
                == "unmatched_or_consumed_request"
            )
        else:
            assert slot.end is None
    finally:
        runtime.close()


def test_nominal_c1_does_not_inherit_old_retask_entry(boundary):
    live, frame, request, reading, context = boundary
    del live.suffixes[2]
    assert preview_retask(live, frame, request, reading, **context) is None
