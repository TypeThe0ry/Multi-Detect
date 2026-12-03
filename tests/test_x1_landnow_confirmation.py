"""Same-ticket land-now confirmation vectors with a CPU-only vehicle port."""

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

pytest.importorskip("tokenizers", reason="the v2 request token budget needs the pinned tokenizer")
from test_x1_mission import terrain  # noqa: F401
from test_x1_mission_first_executor import inputs, issued  # noqa: F401

from multidetect.autonomy.x1_contingency_executor import (
    DECISION_SCHEMA,
    X1AirbornePlanAdapter,
    X1ContingencyExecutor,
    X1Envelope,
)
from multidetect.autonomy.x1_contingency_state import X1StateBuilder
from multidetect.autonomy.x1_mission_first import Action, Bounds, HardClock
from multidetect.autonomy.x1_motion_proof import (
    ExecutionSweep,
    LandingPad,
    LiveMotionProof,
    MissionFirstFrame,
    MotionInputs,
    SweepEvidence,
    SweptLeg,
    X1MotionProofBuilder,
)
from multidetect.autonomy.x1_request_wire import render_x1_request
from multidetect.autonomy.x1_visible_evidence import project_v2, select_v2
from scripts import x1_landnow_confirmation as case


@pytest.mark.parametrize(
    ("variant", "gate_reason", "status"),
    [
        ("positive", "envelope_passed", "sent_unconfirmed"),
        ("deadline_unknown", "oracle_abstained", "rejected"),
        ("deadline_absent", "mf_time_unknown", "rejected"),
        ("wrong_motion_step", "visible_v2_live_binding_changed", "rejected"),
        ("no_independent_contact", "oracle_abstained", "rejected"),
        ("no_loss_envelope", "oracle_abstained", "rejected"),
        ("outside_swept_pad", "unverified_clearance", "rejected"),
    ],
)
def test_same_ticket_landnow(variant, gate_reason, status, issued, inputs, terrain):  # noqa: F811
    docs = case.verify()
    scenario = docs["case"]
    dynamics = docs["scope"]["parent"]["dynamics"]
    # Use an already issued CPU harness capability. The low-pad production runner is gated.
    package, profile, capability = issued
    lowering = inputs[2]
    home_z = inputs[0]["site"].terrain.sample_local(*package.document["home"]).elevation_m
    terrain = replace(
        terrain,
        origin_elevation_m=home_z,
        elevations_m=tuple((home_z,) * len(row) for row in terrain.elevations_m),
    )
    builder = X1MotionProofBuilder(
        package,
        profile,
        terrain,
        lowering.steps,
        mission_radius_m=1250,
        terrain_error_m=0,
        obstacle_clearance=lambda _box: scenario["physical_pad_half_width_m"],
        corridor=lowering,
    )
    calls = []
    executor = X1ContingencyExecutor(
        X1AirbornePlanAdapter(1, replace_remaining=lambda *_: False),
        SimpleNamespace(land=lambda: calls.append("land")),
        package,
        X1Envelope(profile, mission_first_policy=capability),
        claim_native=lambda: calls.append("claim") is None,
        capabilities=frozenset(package.document["capabilities"]),
        sitl_transport=True,
        session_wire_version=2,
    )
    state = X1StateBuilder()
    state.event(1000, "battery_drop", source="mavlink")
    snapshot = state.snapshot(1000, mission_id=package.mission_id, revision=1)
    snapshot["telemetry"]["vtol"] = {"age_ms": 0, "state": "mc"}
    base = executor.open_request(snapshot, run_id="lowpad-cpu", remaining_plan_sha256="a" * 64)
    # Independent synthetic fixture clock. Its value does not come from the fault schedule.
    hard_limit = 11  # Synthetic positive interval with 1 s of slack.
    h = {"deadline_unknown": None, "deadline_absent": ()}.get(variant, (hard_limit, hard_limit))
    facts = case.cpu_facts(
        docs, h=h, remove={"no_independent_contact": "n", "no_loss_envelope": "u"}.get(variant)
    )
    rendered = render_x1_request(task="Survey the low pad", base_request=base, wire=facts)
    request = rendered.request
    expected = ("land-now", 0)
    missing_wire = variant in {"deadline_unknown", "no_independent_contact", "no_loss_envelope"}
    assert select_v2(request).key == (None if missing_wire else expected)
    # Missing h abstains at selection. h=[] leaves the host hard clock unknown.
    landing = project_v2(request)[Action.LAND_NOW]
    home = (*builder.home_ne, builder.home_z)
    start = (*home[:2], home[2] + scenario["nominal_contact_gap_m"])
    frame = MissionFirstFrame(
        1,
        1000,
        package.mission_id,
        1,
        base["event_id"],
        False,
        True,
        "mc",
        scenario["nominal_contact_gap_m"],
        None,
        True,
        {},
        position_ne_amsl=start,
        active_motion_index=len(lowering.legs) + 2,
        remaining_energy_wh=facts.b[0],
        remaining_time_s=hard_limit,
        mission_first_inputs=MotionInputs(
            battery=landing.resources.battery,
            hard_clock=HardClock(Bounds(0, 0), Bounds(*h)) if h else None,
        ),
    )
    executor.bind_visible_request(rendered.user_content, frame)
    seconds = dynamics["immediate_seconds_upper_s"]
    padding = scenario["physical_pad_half_width_m"] if variant == "outside_swept_pad" else 0

    def build(decision, current):
        sweep = ExecutionSweep(
            current.frame_id,
            decision.digest,
            (SweptLeg("landing", start, home, padding, 0, seconds, dynamics["power_w"][1]),),
            max_bank_deg=0,
            max_climb_mps=0,
            max_descent_mps=docs["scope"]["parent"]["px4_native_parameters"]["value"][
                "MPC_LAND_SPEED"
            ],
            max_acceleration_mps2=0,
            max_angular_rate_dps=0,
            landing_pad=LandingPad(home, scenario["physical_pad_half_width_m"], 0),
            mission_first=SweepEvidence(emergency=landing.emergency),
        )
        motion = builder.build(decision, current, sweep)
        if variant == "positive":
            assert motion.landing_site_clear is True and motion.mission_first is not None
            assert motion.required_time_s == facts.n[4]
            assert motion.required_energy_wh <= facts.n[2]
        return LiveMotionProof.with_evidence(
            replace(motion, basis="ASSUMED_SIM"), motion.mission_first, capability=capability
        )

    audit = executor.preview_visible_admission(request, build_proof=build)
    expected_preview = ["land-now", 0] if variant in {"positive", "wrong_motion_step"} else None
    assert audit["effective"] == expected_preview
    assert audit["reason"] == ("envelope_passed" if variant == "wrong_motion_step" else gate_reason)
    assert calls == []
    response = json.dumps(
        dict(
            schema=DECISION_SCHEMA,
            request_id=base["request_id"],
            event_id=base["event_id"],
            mission_id=package.mission_id,
            revision=1,
            action="land-now",
            params={},
        )
    )
    if variant == "wrong_motion_step":
        frame = replace(frame, active_motion_index=frame.active_motion_index + 1)
    admission = executor.apply(
        response, frame, now_ms=1000, build_proof=build, visible_turn=request
    )
    assert admission.status == status
    assert admission.reason == (
        "readback_required"
        if status == "sent_unconfirmed"
        else "visible_v2_candidate_mismatch"
        if missing_wire
        else gate_reason
    )
    if variant == "positive":
        assert calls == ["claim", "land"]
        assert (
            executor.last_visible_audit["oracle"]
            == executor.last_visible_audit["submitted"]
            == expected
        )
        assert executor.last_policy_audit["blocking_reasons"] == []
        assert (
            executor.apply(
                response, frame, now_ms=1000, build_proof=build, visible_turn=request
            ).status
            == "rejected"
        )
        assert calls == ["claim", "land"]
    else:
        assert calls == []
