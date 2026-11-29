"""SITL-only executor admission and supervision, without sending MAVLink."""

import json
import math
from dataclasses import asdict, replace
from types import SimpleNamespace

import pytest

from multidetect.autonomy import x1_mission_first as mf
from multidetect.autonomy.mission_package import load_mission_package
from multidetect.autonomy.x1_contingency_executor import (
    Admission, DECISION_SCHEMA, RuntimeFrame, X1AirbornePlanAdapter, X1ContingencyExecutor,
    X1Envelope, decode_decision,
)
from multidetect.autonomy.x1_motion_proof import LiveMotionProof
from multidetect.sim_teacher.x1_native_handoff import RouteWriteGate, RouteWriteRevoked
from multidetect.sim_teacher.x1_scenario import CollectorScenario
from multidetect.sim_teacher.x1_scenario_decision import DecisionTick, MissionFirstAuditError
from test_x1_contingency import Vehicle, good_proof
from test_x1_mission_first_assumed_sim import TEMPLATE, demo, inputs  # noqa: F401 (fixture)


@pytest.fixture
def issued(inputs):
    kwargs, _, lowered = inputs
    package, bounds, state = demo.load_assumed_sim(TEMPLATE, **kwargs)
    capability = state["mission_first_policy"]
    live, missing = demo.build_live_evidence(
        package, terrain=kwargs["site"].terrain, scope_sha256=kwargs["scope"],
        base_mission_sha256=kwargs["base_digest"], surveyed_bounds=bounds, corridor=lowered,
    )
    assert missing == []
    live.update(basis="ASSUMED_SIM", assumed_bounds_sha256=capability.template_sha256)
    package = load_mission_package(
        {**package.document, "x1_live_evidence": live}, mode="sim", allow_assumed_sim=True,
        assumed_sim_corridor=package.assumed_sim_corridor,
        assumed_sim_max_distance_m=package.assumed_sim_max_distance_m,
    )
    return package, demo.load_airframe_profile(demo.PROFILE), capability


def evidence(action="continue"):
    return mf.Evidence(
        mf.Action(action),
        mf.Resources(mf.Bounds(20, 26), mf.Bounds(12, 14), mf.Battery(30, 2, 100),
                     mf.HardClock(mf.Bounds(0, 0), mf.Bounds(15, 16)),
                     energy_reserve_wh=8, time_reserve_s=4),
        mf.Environment((mf.TerrainSlice(mf.Bounds(22, 24), mf.Bounds(0, 1), True),),
                       True, mf.Clearance.CLEAR, True, True, 5),
        proof_bound=True, installed_continue=action == "continue",
    )


def apply(issued, sidecar, *, enabled=True, velocity=15, action="continue", proof_changes=None,
          override=None, proof_type=LiveMotionProof, frame_changes=None, package_override=None):
    package, profile, capability = issued
    active_capability = capability if enabled else override
    if package_override is not None:
        package = package_override
    vehicle, claimed, installed = Vehicle(), [], []
    mission = X1AirbornePlanAdapter(1, replace_remaining=lambda *args: installed.append(args) or True)
    caps = frozenset(package.document["capabilities"])
    executor = X1ContingencyExecutor(mission, vehicle, package, X1Envelope(profile, mission_first_policy=active_capability),
                                    claim_native=lambda: claimed.append(True) or True, capabilities=caps)
    snapshot = dict(schema="x1.contingency.state.v1", mission_id=package.mission_id, revision=1, t_ms=1000,
                    latest_event_id=4, telemetry={}, events=[dict(id=4, t_ms=900)])
    request = executor.open_request(snapshot, run_id="test")
    params = {} if action != "retask" else {"plan": {"plan_version": 1, "goal": "Return home",
        "report": [], "steps": [{"id": "home", "skill": "return_home", "params": {},
                                    "on_success": None, "on_fail": None}]}}
    wire = json.dumps(dict(schema=DECISION_SCHEMA, request_id=request["request_id"], event_id=4,
                           mission_id=package.mission_id, revision=1, action=action, params=params))
    frame = RuntimeFrame(7, 1100, package.mission_id, 1, 4, False, True, "fw", 50, velocity, True, {},
                         active_motion_index=1)
    if action == "retask":
        frame = replace(frame, vtol_state="mc", retask_boundary=True)
    if frame_changes:
        frame = replace(frame, **frame_changes)
    decision = decode_decision(wire, capabilities=caps)
    proof = replace(good_proof(frame.frame_id, decision.digest), basis="ASSUMED_SIM", **(proof_changes or {}))
    if proof_type is LiveMotionProof:
        proof = LiveMotionProof.with_evidence(proof, sidecar, capability=capability)
    result = executor.apply(wire, frame, now_ms=1100, proof=proof)
    return result, executor.last_policy_audit, vehicle.calls + claimed + installed


@pytest.mark.parametrize("kind, reason, detail", [
    ("energy", "energy_or_reserve_limit", mf.Code.ENERGY_UNREACHABLE),
    ("time", "time_or_reserve_limit", mf.Code.TIME_UNREACHABLE),
    ("emergency", "energy_or_reserve_limit", mf.Code.IMMEDIATE_LANDING_REQUIRED),
    ("terrain", "unverified_clearance", mf.Code.TERRAIN_COLLISION),
    ("obstacle", "unverified_clearance", mf.Code.OBSTACLE_COLLISION),
])
def test_hard_pierces_same_ticket_soft_failure(issued, kind, reason, detail):
    sidecar = evidence()
    resources, environment = sidecar.resources, sidecar.environment
    if kind == "energy":
        sidecar = replace(sidecar, resources=replace(resources, battery=mf.Battery(20, 2, 100),
                                                    demand_wh=mf.Bounds(23, 27)))
    elif kind == "time":
        sidecar = replace(sidecar, resources=replace(resources,
                          hard_clock=mf.HardClock(mf.Bounds(0, 0), mf.Bounds(9, 11))))
    elif kind == "emergency":
        sidecar = replace(sidecar, emergency=mf.Emergency(
            mf.Bounds(7, 8), uncontrolled_contact_proven=True, delay=mf.DelayWindow(2, 7, True)))
    elif kind == "terrain":
        sidecar = replace(sidecar, environment=replace(environment, terrain_slices=(
            mf.TerrainSlice(mf.Bounds(20, 20), mf.Bounds(20, 21), True),)))
    else:
        sidecar = replace(sidecar, environment=replace(environment, obstacle=mf.Clearance.COLLISION))
    changes = dict(landing_site_clear=False)
    frame_changes = {"installed_plan_sha256": "a" * 64}
    changes.update(plan_sha256="a" * 64, plan_revision=1)
    legacy, _, _ = apply(issued, sidecar, enabled=False, proof_changes=changes, frame_changes=frame_changes)
    result, audit, calls = apply(issued, sidecar, proof_changes=changes, frame_changes=frame_changes)
    assert legacy.reason == audit["legacy_first_veto"] == "landing_site_unverified"
    assert result == Admission("rejected", reason, "continue")
    assert audit["hard"] and not audit["relaxed"] and not calls
    assert detail in [item["code"] for item in audit["evaluation"]["reasons"]]


def test_resource_reserves_and_unknown_are_audited(issued):
    sidecar = evidence()
    changes = dict(available_energy_wh=28, required_energy_wh=26, available_time_s=15, required_time_s=14)
    receipt, audit, calls = apply(issued, sidecar, proof_changes=changes)
    assert asdict(receipt) == dict(status="continued", reason="no_new_command", action="continue",
                                   policy_reason="accepted_under_mission_first")
    assert audit["evaluation"]["energy_reserve_slack_wh"] == -6
    assert {item["code"] for item in audit["relaxed"]} == {"energy_or_reserve_limit", "time_or_reserve_limit"}
    assert not calls
    sidecar = replace(sidecar, environment=mf.Environment(check_soft_agl=True))
    receipt, audit, calls = apply(issued, sidecar, proof_changes=dict(terrain_margin_m=None, obstacle_margin_m=None,
                                   landing_site_clear=False, plan_revision=1, plan_sha256="a" * 64),
                                 frame_changes=dict(installed_plan_sha256="a" * 64))
    assert receipt.policy_reason == "accepted_under_mission_first"
    assert mf.Code.TERRAIN_UNKNOWN in audit["relaxed"][0]["evidence_codes"]
    assert mf.Code.OBSTACLE_UNKNOWN in audit["relaxed"][0]["evidence_codes"]
    assert not calls


@pytest.mark.parametrize("action", ["return", "retask"])
def test_new_maneuver_does_not_relax_unknown(issued, action):
    sidecar = replace(evidence(action), environment=mf.Environment())
    result, audit, calls = apply(issued, sidecar, action=action, proof_changes=dict(terrain_margin_m=None))
    assert result.reason == "unverified_clearance" and not calls
    assert audit["relaxed"] == []


@pytest.mark.parametrize("speed, allowed, hard", [(11, True, False), (20, True, False), (10, False, True),
    (22, False, True), (None, False, False), (math.nan, False, False)])
def test_current_fw_airspeed_window(issued, speed, allowed, hard):
    result, audit, calls = apply(issued, evidence(), velocity=speed)
    assert bool(audit["hard"]) is hard and not calls
    if allowed:
        assert result.policy_reason == "accepted_under_mission_first"
        assert audit["relaxed"][0]["evidence_codes"] == ["mf_airspeed_soft_window"]
    else:
        assert result == Admission("rejected", "current_fw_airspeed_limit", "continue")


def test_isolation_and_legacy_receipt(issued):
    _, _, capability = issued
    forged = object.__new__(type(capability))
    for key, value in vars(capability).items():
        object.__setattr__(forged, key, value)
    cases = [dict(enabled=False), dict(enabled=False, override=mf.Policy()),
             dict(enabled=False, override=forged), dict(proof_type=object),
             dict(package_override=replace(issued[0], mode="hil")),
             dict(package_override=replace(issued[0], assumed_sim_corridor=None))]
    for options in cases:
        result, audit, calls = apply(issued, evidence(), velocity=11, **options)
        assert json.dumps(asdict(result)) == ('{"status": "rejected", "reason": "current_fw_airspeed_limit", '
                                             '"action": "continue"}')
        assert audit is None and not calls
    with pytest.raises(ValueError):
        demo.SITLMissionFirstPolicy(**asdict(capability))


def test_hard_stops_route_writer_without_native_dispatch():
    gate = RouteWriteGate()
    sent = []
    send = gate.guard("next", lambda: sent.append("next"))
    result = Admission("rejected", "energy_or_reserve_limit", "continue")
    scenario = SimpleNamespace(native=None, decision=SimpleNamespace(
        last_admission=(result, None, 1, ""), executor=SimpleNamespace(last_policy_audit={"hard": True})),
        _seen_admission=None, route_gate=gate)
    with pytest.raises(RuntimeError, match="HARD veto"):
        CollectorScenario._after_decision(scenario)
    with pytest.raises(RouteWriteRevoked):
        send()
    assert gate.owner == "mission_first_hard_veto" and sent == []


@pytest.mark.parametrize("lost", [None, "durable", "observer"])
def test_finish_retains_cadence_receipt_and_enforces_required_sink(issued, lost):
    package, profile, capability = issued
    receipts, events, audits = [], [], []

    def observe(row):
        if lost == "observer":
            raise OSError("simulated audit I/O failure")
        audits.append(row)

    tick = DecisionTick(package, profile, None, None, receipts.append, run_id="test",
                        plan_digest="a" * 64, cpu_replay=True, mission_first_policy=capability,
                        mission_first_event=lambda row: events.append(row) or lost != "durable", audit=observe)
    request = {"request_id": "test:1", "event_id": 4, "trigger": "cadence", "state": {"t_ms": 1000},
               "mission_progress": {"phase": "cruise", "step_index": 2}}
    audit = {"relaxed": [], "candidate_relaxations": [{"code": "energy_or_reserve_limit"}],
             "legacy_first_veto": "energy_or_reserve_limit", "blocking_reasons": ["predicted_dynamics_limit"],
             "hard": False}
    admission = Admission("rejected", "predicted_dynamics_limit", "continue")
    try:
        if lost:
            with pytest.raises(MissionFirstAuditError):
                tick._finish(request, 1100, admission, policy_audit=audit)
        else:
            from scripts.x1_mission_first_audit import verify_receipts

            tick._finish(request, 1100, admission, policy_audit=audit)
            verify_receipts(events, receipts)
            verify_receipts(events, audits)
            assert events[0]["mission_first_audit"] == audit
            assert (events[0]["phase"], events[0]["run_id"], events[0]["step_index"]) == ("cruise", "test", 2)
    finally:
        tick.close()


def test_unconfigured_finish_preserves_legacy_quiet_audit_bytes(issued):
    package, profile, _ = issued
    records, audits = [], []
    tick = DecisionTick(package, profile, None, None, records.append, run_id="test", audit=audits.append,
                        plan_digest="a" * 64, cpu_replay=True)
    request = {"request_id": "test:1", "event_id": 4, "trigger": "cadence", "state": {"t_ms": 1000}}
    try:
        tick._finish(request, 1100, Admission("rejected", "flight_mode_or_position_unverified", "continue"))
        assert records == []
        assert json.dumps(audits[0], separators=(",", ":")) == (
            '{"kind":"receipt","request_id":"test:1","status":"rejected","action":"continue",'
            '"reason":"flight_mode_or_position_unverified","latency_ms":100,"suppressed":true}'
        )
    finally:
        tick.close()


@pytest.mark.parametrize("velocity, surveyed, expected", [(11, True, True), (22, True, False), (15, False, True)])
def test_live_corridor_producer_supplies_bound_legacy_and_policy_views(inputs, issued, velocity, surveyed, expected):
    from multidetect.sim_teacher.x1_live_clearance import LiveContinueEvidence
    from test_x1_mission_first_evidence import _mission_frame
    from test_x1_live_corridor import LOCAL, _decision, _frame

    package, profile, capability = issued
    kwargs, _, lowering = inputs
    _, _, state = demo.load_assumed_sim(TEMPLATE, **kwargs)
    live = LiveContinueEvidence(package, profile, kwargs["site"].terrain, lowering.steps,
                                scope=kwargs["scope"], assumed_sim=state, corridor=lowering,
                                mission_first_enabled=True)
    if not surveyed:
        live.pad = None
    leg = lowering.legs[-1]
    point = tuple((a + b) / 2 for a, b in zip(leg.start_amsl, leg.end_amsl, strict=True))
    point = live.check_entry(leg.index, point, LOCAL)
    assert point is not None
    frame = _mission_frame(replace(_frame(package, point, leg.index), airspeed_mps=velocity))
    decision = _decision(package)
    proof = live.build_mission_first_proof(decision, frame, capability)
    assert asdict(proof) == asdict(live.build_proof(decision, frame))
    assert proof.mission_first is not None and proof.mission_first.proof_bound
    legacy = X1Envelope(profile).veto(decision, frame, proof, package)
    rows = []
    result = X1Envelope(profile, mission_first_policy=capability).veto(
        decision, frame, proof, package, mission_first_audit=rows.append)
    assert rows[0]["legacy_first_veto"] == legacy
    assert (result is None) is expected, rows
