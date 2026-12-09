# ruff: noqa: F811 -- pytest resolves imported fixtures by name.
"""CPU vectors using the real sealed MC demo entry, no SITL or model process."""

import json
import math
import os
from contextlib import contextmanager
from copy import copy
from dataclasses import replace
from fractions import Fraction
import subprocess
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_x1_mission_first_mc_battery import inputs, plan_wire  # noqa: F401

from multidetect.autonomy.serialization import canonical_sha256
from multidetect.autonomy.x1_mission_first import Action, Bounds, Code, HardClock, HardClockStatus, Quality, Reachability
from multidetect.autonomy.x1_motion_proof import MissionFirstFrame
from multidetect.autonomy.x1_request_wire import parse_x1_request, render_x1_request
from multidetect.autonomy.x1_visible_calibration import PX4_PIN, PositionTruthPair, SitlIdentity
from multidetect.autonomy.x1_visible_evidence import evidence_from_request, select_v2
from multidetect.autonomy.x1_visible_recovery import MCImmediateDescentEnvelope, MCRecoveryEnvelope, quantize
from multidetect.sim_teacher import x1_visible_provider as adapter
from multidetect.sim_teacher.streams import MavlinkReader, MavlinkState
from multidetect.sim_teacher.x1_position_truth import live_listener_batch
from scripts import run_x1_autonomy_demo as demo
from scripts import x1_wire_parity as parity


@pytest.fixture
def scene(inputs, monkeypatch):
    seen = []
    monkeypatch.setattr(
        demo,
        "llama_decisions",
        lambda *_, **__: SimpleNamespace(x1_wire_version=2, x1_task="survey"),
    )

    def launch(args, plan, steps, mission, record):
        scenario = demo.make_scenario(args, mission, steps, record)
        live = scenario.motion_evidence
        provider = live.visible_provider
        assert isinstance(provider, adapter.SitlVisibleProvider)
        cap = provider.cap
        identity = SitlIdentity(
            cap.image_id,
            PX4_PIN,
            cap.world_sha256,
            "d" * 64,
            adapter._PX4_SHA,
            "isolated-sitl",
            cap.run_nonce,
            "owned-boot",
            1,
            1,
        )
        monkeypatch.setattr(adapter, "_inspect", lambda *_: (identity, identity.model_sha256))
        monkeypatch.setattr(
            adapter,
            "Thread",
            lambda **_: SimpleNamespace(start=lambda: None, join=lambda **_: None, is_alive=lambda: False),
        )
        params = {
            **adapter._BATTERY_PINS,
            **provider.native,
            "COM_LOW_BAT_ACT": 2,
            "BAT_LOW_THR": 0.2,
            "BAT_CRIT_THR": 0.1,
            "BAT_EMERGEN_THR": 0.05,
            "SIM_BAT_DRAIN": 1800,
            "SIM_BAT_MIN_PCT": 50,
        }
        scenario.transport = SimpleNamespace(
            prepare=lambda _: None, _get_param=params.__getitem__, command=None
        )
        scenario._visible_runtime = (
            "docker",
            "container",
            record["prepared"]["world_sdf"],
            lambda *_: True,
        )
        scenario.target_peer, scenario.record = (1, 1), lambda _: None
        scenario.prepare()
        assert provider.producer is not None and provider.still_air
        provider._mc_bounds_readback = lambda pos, path: (
            fixture_truth(pos), None, MCImmediateDescentEnvelope(path.frame, "c" * 64, path.point_ne_amsl, 330))
        loop = scenario.make_decision(None, lambda _: None, "cpu", (1, 1))
        seen.append((scenario, live, provider, loop, params))
        raise RuntimeError("CPU fixture, no simulator started")

    assert demo.run(inputs, post=lambda *_: json.dumps(plan_wire(inputs.mission_first_profile)), launch=launch) == 1
    assert seen
    yield seen[0]
    seen[0][2].close()
    seen[0][3].close()


def fixture_truth(pos):
    return PositionTruthPair(pos, pos.fix_ne_m, pos.fix_ne_m, 0, pos.datum, "mc", 91000,
                             truth_source_us=pos.source_us, truth_source_sha256="a" * 64)


def snapshot(scene, *, offset=0, near=True, voltage=16.15, fault=False, omit=(), edits=None):
    scenario, live, provider, loop, params = scene
    if fault and provider.generation == 0:
        with scenario.transport.visible_battery_change():
            params.update(SIM_BAT_DRAIN=1, SIM_BAT_MIN_PCT=provider.fault_pct)
    boot = 127_216 + offset
    ns = 313_905_315_093_514 + offset * 1_000_000
    hrt = boot * 1000
    home_row = dict(latitude=420150000, longitude=-937100000, altitude=318641)
    alt = 402404
    rows = dict(
        GPS_RAW_INT=dict(fix_type=3, time_usec=hrt - 20_000),
        GLOBAL_POSITION_INT=dict(
            lat=420150000 if near else 420172000,
            lon=-937100000,
            alt=alt,
            relative_alt=alt - home_row["altitude"],
            time_boot_ms=boot - 10,
        ),
        LOCAL_POSITION_NED=dict(x=0, y=0, z=-84, vx=0.0, vy=0.0, vz=0.0, time_boot_ms=boot),
        HOME_POSITION=home_row,
        HEARTBEAT=dict(custom_mode=0x03040000, base_mode=128, system_status=4),
        EXTENDED_SYS_STATE=dict(vtol_state=3, landed_state=2),
        BATTERY_STATUS=dict(
            id=0,
            current_battery=-1,
            current_consumed=0,
            energy_consumed=-1,
            voltages=[round(voltage * 1000)] + [65535] * 9,
            charge_state=1,
            fault_bitmask=0,
            battery_remaining=19 if fault else 97,
        ),
    )
    for key, values in (edits or {}).items():
        rows[key].update(values)
    rows = {
        name: {**row, "_source_system": 1, "_source_component": 1}
        for name, row in rows.items()
        if name not in omit
    }
    state = MavlinkState(
        messages=rows,
        received_monotonic_ns={name: ns - 8_000_000 for name in rows},
        vehicle_time_boot_ms=boot,
        received_vehicle_ms={name: boot - 12 for name in rows},
    )
    provider.reset_state = (hrt - 12_000, ns - 10_000_000, (0,) * 4, hrt - 2_000_000)
    provider._store_battery(
        provider.parameters, hrt - 15_000, ns - 20_000_000, ns - 18_000_000, voltage
    )
    provider._store_battery(
        provider.parameters, hrt - 10_000, ns - 15_000_000, ns - 13_000_000, voltage
    )
    point, energy, remain, sidecar = scenario._motion_data(
        0, boot, state, now_ns=ns, include_mission_first=True
    )
    frame = MissionFirstFrame(
        frame_id=ns,
        t_ms=ns // 1_000_000,
        mission_id=loop.mission_id,
        revision=1,
        event_id=1,
        px4_failsafe=False,
        armed_in_air=True,
        vtol_state="mc",
        agl_m=84,
        airspeed_mps=0,
        position_ok=True,
        hold_sites={},
        position_ne_amsl=point,
        active_motion_index=0,
        remaining_energy_wh=energy,
        remaining_time_s=remain,
        mission_first_inputs=sidecar,
    )
    return frame, rows, state, boot


def render(scene, frame, **context):
    _, live, _, loop, _ = scene
    request = loop.executor.open_request(
        dict(
            schema="x1.contingency.state.v1",
            mission_id=loop.mission_id,
            revision=1,
            t_ms=frame.t_ms,
            latest_event_id=1,
            telemetry={"vtol": {"state": "mc", "age_ms": 8}},
            events=[dict(id=1, t_ms=frame.t_ms)],
        ),
        run_id="cpu",
        remaining_plan_sha256=loop.plan_digest,
    )
    proof = frame.mission_first_inputs.visible_proof
    preview = live.preview_visible_ticket(
        frame,
        request,
        custom_mode=0x03040000,
        lifecycle=None,
        route_owner=None,
        native_available=True,
        plan_digest=loop.plan_digest,
        **context,
    )
    req = loop._render_visible_ticket(request, frame, proof, preview)
    recovered = parse_x1_request(render_x1_request(task="survey", base_request=req).user_content)[
        "request"
    ]
    assert recovered == req
    return req, proof, preview


def test_same_frame_battery_history_freezes_wire_clocks():
    events = iter([
        {"type": "ATTITUDE", "time_boot_ms": 77156},
        {"type": "BATTERY_STATUS", "battery_remaining": 60},
        {"type": "ATTITUDE", "time_boot_ms": 77356},
        {"type": "BATTERY_STATUS", "battery_remaining": 59},
    ])

    def receive():
        message = next(events, None)
        if message is None:
            reader._stop.set()
        return message

    reader = MavlinkReader(SimpleNamespace(recv_msg=receive), clock=iter(range(100, 104)).__next__)
    reader._run()
    assert reader.error is None
    state = reader.latest_control_state()
    observed = [(row["battery_remaining"], receive_ns, boot_ms)
                for row, receive_ns, boot_ms in state.battery_history]
    assert observed == [(60, 101, 77156), (59, 103, 77356)]
    assert state.received_vehicle_ms["BATTERY_STATUS"] == 77356
    reader._battery_history.clear()
    assert len(state.battery_history) == 2


@pytest.mark.parametrize("inputs", [demo.assumptions.MC_SHORT_RETURN_EARLY_PROFILE], indirect=True)
@pytest.mark.parametrize("case", [
    "join", "raw_hrt_ahead", "raw_poll_ahead", "wire_stale_hrt", "wire_stale_host",
    "wire_conflict", "wrong_peer", "generation", "rollback", "new_wire_fault", "wire_generation",
])
def test_same_frame_battery_early_ticket(scene, case):
    _, live, provider, _, _ = scene
    frame, _, state, boot = snapshot(scene, fault=True, voltage=15.426,
                                    edits={"BATTERY_STATUS": {"battery_remaining": 59}})
    now_ns = frame.frame_id
    generation_age_ns = 100_000_000 if case == "wire_generation" else 4_000_000_000
    provider._battery_generation_started_ns = now_ns - generation_age_ns
    latest = state.get("BATTERY_STATUS")
    prior = {**latest, "battery_remaining": latest["battery_remaining"] + 1}
    latest_wire_ns = now_ns - 5_880_000
    prior_wire_ns = now_ns - (501_000_000 if case == "wire_stale_host" else 204_987_000)
    prior_boot_ms = boot - (501 if case == "wire_stale_hrt" else 188)
    if case == "wire_conflict":
        prior["voltages"] = [16200] + [65535] * 9
    if case == "wrong_peer":
        prior["_source_system"] = 2
    if case == "new_wire_fault":
        latest["fault_bitmask"] = 1
    state.received_vehicle_ms["BATTERY_STATUS"] = boot + 12
    state.received_monotonic_ns["BATTERY_STATUS"] = latest_wire_ns
    state.battery_history = (
        (prior, prior_wire_ns, prior_boot_ms), (latest, latest_wire_ns, boot + 12),
    )
    if case == "raw_hrt_ahead":
        provider._store_battery(
            provider.parameters, (boot + 1) * 1000, now_ns - 3000, now_ns - 2000, 14.9,
        )
    if case == "raw_poll_ahead":
        provider._store_battery(
            provider.parameters, (boot - 1) * 1000, now_ns - 1000, now_ns + 1000, 14.9,
        )
    if case == "rollback":
        provider._store_battery(
            provider.parameters, (boot - 11) * 1000, now_ns - 3000, now_ns - 2000, 15.426,
        )
    if case == "generation":
        provider._battery_samples.clear()
        provider._store_battery(
            provider.parameters, (boot - 10) * 1000, now_ns - 3000, now_ns - 2000, 15.426,
        )
    proof = live.capture_visible_proof(
        state=state, now_ns=now_ns, boot_ms=boot, point=frame.position_ne_amsl,
        global_boot_ms=boot - 10, index=0,
    )
    if case in {"join", "raw_hrt_ahead", "raw_poll_ahead"}:
        assert proof.capture.raw_battery.source_us == (boot - 10) * 1000
        assert proof.battery_proof.b == (54.1, 54.3)
    else:
        assert proof.capture.raw_battery is None
        assert proof.battery_proof.reason == "no_raw_voltage"


@pytest.mark.parametrize("near", [True, False])
def test_same_snapshot_round_trip_and_parity(scene, near):
    _, live, _, loop, _ = scene
    frame, _, _, _ = snapshot(scene, near=near)
    req, proof, preview = render(scene, frame)
    print("WIRE:", json.dumps(req["recovery"], sort_keys=True))
    assert proof.constants.distance_error_m == 20.5
    assert proof.capture.scope.position.fix_ne_m == frame.position_ne_amsl[:2]
    assert proof.capture.path.native_home_ne_amsl == live.pad.point
    assert proof.capture.path.frame is proof.capture.clock.frame is proof.capture.scope.frame
    assert proof.battery_proof.quality is Quality.VERIFIED
    assert proof.capture.flight is None
    assert preview.flight.reason == "no_registered_propulsion_cutoff_or_loss_envelope"
    rec = req["recovery"]
    assert {"b", "h", "l"} <= rec.keys()
    assert ("n" in rec) == near and "u" not in rec
    ev = evidence_from_request(req)
    assert ev[Action.RETURN].resources.hard_clock_status is HardClockStatus.ABSENT_CERTIFIED
    assert preview.native_route_sha256 == req["remaining_plan_sha256"] and rec["f"] & 1 == 0
    assert (
        parity.policy(req) is None
    )  # Neither the complete recovery set nor uncontrolled contact is certified.
    audit = loop.executor.preview_visible_admission(req, build_proof=loop.build_proof)
    report = parity.parity_report(
        [
            dict(
                kind="wire_v2_source",
                request_id=req["request_id"],
                request_sha256=canonical_sha256(req),
                **audit,
            ),
            dict(
                kind="turn_sent",
                request_id=req["request_id"],
                call_index=0,
                body_json=json.dumps(
                    dict(
                        messages=[
                            dict(
                                role="user",
                                content=render_x1_request(
                                    task="survey", base_request=req
                                ).user_content,
                            )
                        ]
                    )
                ),
            ),
        ]
    )
    print("PARITY:", report["matches"], report["differences"], report["rows"][0]["source_reason"])
    assert report["matches"] == 1 and report["differences"] == 0


def test_low_voltage_is_narrow_but_does_not_make_a_path_reachable(scene):
    frame, *_ = snapshot(scene, voltage=14.706, fault=True)
    req, proof, _ = render(scene, frame)
    assert proof.battery_proof.b == (16.1, 16.3)
    assert req["recovery"]["b"] == [16.1, 16.3]
    print("LOW_WIRE:", json.dumps(req["recovery"], sort_keys=True))
    assert {"b", "h", "l", "n"} <= req["recovery"].keys()
    assert parity.policy(req) is None
    assert req["recovery"]["l"][0][3:5] == [None, None]
    report = demo._mc_visible_gaps(
        [
            dict(
                message_type="scenario_visible_pr2a",
                request_key=[req["request_id"], req["event_id"], req["state"]["mission_id"],
                             req["state"]["revision"], req["remaining_plan_sha256"]],
                distance_error_m=20.5,
                battery_reason=proof.battery_proof.reason,
            ),
            dict(message_type="scenario_decision_request", request=req),
        ]
    )
    assert report["battery_interval_wh"] == [16.1, 16.3] and report["pad_contact"] is True
    assert report["distance_error_m"] == 20.5
    assert report["uncontrolled_flight"] is None and report["reason"] == "oracle_abstained"


def cpu_envelope(frame, entry, home):
    # Arithmetic fixture only; deliberately not used as a flight calibration.
    return MCRecoveryEnvelope(frame, "b" * 64, entry, home, 25, 3, 2, 0,
                              5, 2, 4.5, 5, 85, 0.5, 380, 340, 290)


def test_tight_native_bounds_require_truth_and_dynamics(scene):
    _, live, provider, _, _ = scene
    # Match the existing PR2a frame uncertainty to keep the archived distance lower bound.
    provider._mc_bounds_readback = lambda pos, p: (
        replace(fixture_truth(pos), sync_error_m=8), cpu_envelope(p.frame, p.point_ne_amsl, live.pad.point), None)
    frame, *_ = snapshot(scene, near=False, fault=True, voltage=14.706,
                          edits={"GLOBAL_POSITION_INT": {"lat": 420178763}})
    req, _, preview = render(scene, frame)
    row = req["recovery"]["l"][0]
    assert 250 < row[1] < row[2] < 500 and row[4] < 16.1 and row[-1] == 15
    assert preview.paths[0].bounds_sha256 == "b" * 64
    assert "n" not in req["recovery"] and "u" not in req["recovery"]
    assert select_v2(req).key is None  # No task completion/return authorization on this ticket.


@pytest.mark.parametrize("bad", ["missing", "wrong_datum", "stale", "outside_assumption"])
def test_unqualified_contact_is_not_published(scene, bad):
    _, _, provider, _, _ = scene
    changes = {"wrong_datum": {"truth_datum": "ellipsoid"}, "stale": {"truth_source_us": 0},
               "outside_assumption": {"sync_error_m": 8.01}}
    provider._mc_bounds_readback = (None if bad == "missing" else
                                   lambda pos, _: (replace(fixture_truth(pos), **changes[bad]), None, None))
    frame, *_ = snapshot(scene, near=True, fault=True, voltage=14.706)
    req, proof, _ = render(scene, frame)
    assert "n" not in req["recovery"] and "u" not in req["recovery"]
    if bad == "outside_assumption":
        assert proof.constants.distance_error_m is None and "l" not in req["recovery"]
    else:
        assert req["recovery"]["l"][0][3:5] == [None, None]


ARCHIVED_FACTS = {"b": [16.1, 16.3], "f": 2, "h": [], "l": [[0, 293, 4515, 0, 44.8, 13, 215, 15]],
                  "p": [877, 878], "q": [19.6, 120]}


def archived_request(facts):
    return dict(schema="x1.contingency.request.v1", wire_v=2, request_id="episode:1", event_id=1,
                remaining_plan_sha256="d" * 64, native_owner=None,
                state=dict(mission_id="x1-test", revision=1, telemetry={"vtol": {"state": "mc", "age_ms": 8}}),
                actions=["continue", "return", "land-now"], hold_refs=[], recovery=facts)


def test_archived_bounds_and_separately_qualified_oracle_vector(scene):
    frame, *_ = snapshot(scene)
    stamp = frame.mission_first_inputs.visible_proof.capture.scope.frame
    entry, home = (320.16, 0, 402.404), (0, 0, 318.23)
    envelope = cpu_envelope(stamp, entry, home)
    setup = dict(frame=stamp, entry=entry, home=home, altitude_error=2, speed=0, wind=0, ground_speed_cap=21)
    assert envelope.bounds(error=Fraction(41, 2), **{**setup, "wind": 1}) is None
    assert envelope.bounds(error=26, **setup) is None
    assert envelope.bounds(error=20, **{**setup, "frame": replace(stamp, fault_generation=1)}) is None
    assert replace(envelope, cruise_power_w=0).bounds(error=20, **setup) is None
    out = []
    for e in (Fraction("18.5"), Fraction("20.5"), Fraction("22.5")):
        meters, seconds, wh = envelope.bounds(error=e, **setup)
        out.append([0, 293, quantize(293, meters)[1], 0, quantize(0, wh, scale=10)[1],
                    13, quantize(13, seconds)[1], 15])
    assert out == [[0, 293, 442, 0, 14.8, 13, 168, 15],
                   [0, 293, 444, 0, 14.8, 13, 169, 15],
                   [0, 293, 446, 0, 14.8, 13, 169, 15]]
    home_key = (Action.RETURN, 0)
    base = select_v2(archived_request(ARCHIVED_FACTS))
    assert base.key is None and base.diagnoses[home_key].energy is Reachability.UNKNOWN
    exact = select_v2(archived_request({**ARCHIVED_FACTS, "l": [out[1]]}))
    assert exact.key is None and exact.diagnoses[home_key].energy is Reachability.PROVEN_REACHABLE
    assert Code.ENERGY_RESERVE in {r.code for r in exact.diagnoses[home_key].reasons}
    synthetic = {**ARCHIVED_FACTS, "f": 38, "q": [1, 120]}
    assert select_v2(archived_request(synthetic)).key is None
    assert select_v2(archived_request({**synthetic, "l": [out[1]]})).key == home_key
    overlap = [*out[1][:4], 16.2, *out[1][5:]]
    result = select_v2(archived_request({**synthetic, "l": [overlap], "q": [0, 120]}))
    assert result.key is None and result.diagnoses[home_key].energy is Reachability.UNKNOWN
    print("ARCHIVED: dHi=4515 WhHi=44.8 abstain; SYNTHETIC:", out, "old=abstain new=return overlap=abstain")


def test_failed_audit_keeps_projected_outbound_ticket(tmp_path, monkeypatch):
    from scripts import x1_mission_first_audit as audit

    req = archived_request(ARCHIVED_FACTS)
    original_key = [req["request_id"], 1, "x1-test", 1, "c" * 64]
    position = dict(message_type="scenario_visible_pr2a", request_key=original_key,
                    frame={"frame_id": "one"}, distance_error_m=20.5)
    rows = [position, {**position, "frame": {"frame_id": "wrong"}, "distance_error_m": 1},
            dict(message_type="scenario_visible_pr2b", request_key=original_key, frame_id="one",
                 native_route_sha256=req["remaining_plan_sha256"]),
            dict(message_type="scenario_decision_request", request=req)]
    (tmp_path / "episode.json").write_text("{}", encoding="utf-8")
    (tmp_path / "mavlink.jsonl").write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    events = tmp_path / "events.jsonl"
    events.touch()
    monkeypatch.setattr(audit, "summarize_receipts", lambda *_, **__: {})
    monkeypatch.setattr(audit, "passed", lambda _: False)
    scenario = dict(mission_first_profile="mc-battery-drop", mission_first_events_path=events,
                    visible_evidence_gaps={})
    with pytest.raises(ValueError, match="mission-first event coverage or admission audit failed"):
        demo.finish_flight(tmp_path, (), {"contingency_scenario": scenario})
    assert scenario["mission_first_audit_result"] == {}
    report = scenario["visible_evidence_gaps"]
    assert report["distance_error_m"] == 20.5 and report["pad_contact"] is None
    assert report["recovery_paths"] == {"l": ARCHIVED_FACTS["l"]}


@pytest.mark.parametrize(
    "omit,field",
    [
        (["BATTERY_STATUS"], "b"),
        (["GPS_RAW_INT"], "l"),
        (["HOME_POSITION"], "l"),
        (["LOCAL_POSITION_NED"], "b"),
    ],
)
def test_missing_or_unbound_input_stays_missing(scene, omit, field):
    frame, *_ = snapshot(scene, omit=omit)
    req, _, _ = render(scene, frame)
    assert field not in req["recovery"]
    assert "u" not in req["recovery"]


def test_counter_rollback_and_generation_are_not_new_packs(scene):
    _, _, provider, _, _ = scene
    frame, *_ = snapshot(scene, edits={"BATTERY_STATUS": {"current_consumed": 5}})
    assert frame.mission_first_inputs.battery.quality is Quality.MISSING  # no calibration
    frame, *_ = snapshot(scene, offset=30, voltage=14.706, fault=True)
    assert frame.mission_first_inputs.battery.quality is Quality.MISSING  # 5 -> 0 across fault edge
    assert provider._bad_pack and provider.generation == 1
    frame, *_ = snapshot(scene, offset=60, voltage=14.706, fault=True)
    assert frame.mission_first_inputs.battery.quality is Quality.MISSING


@pytest.mark.parametrize("near", [True, False])
def test_low_event_requires_verified_watchdog_for_h(scene, near):
    _, _, provider, _, _ = scene
    provider.watchdog = lambda *_: False
    frame, *_ = snapshot(scene, near=near, voltage=14.706, fault=True)
    request, proof, preview = render(scene, frame)
    fields = request["recovery"]
    assert proof.battery_proof.b == (16.1, 16.3)
    assert "h" not in fields and "u" not in fields
    assert ("n" in fields) == near and "l" in fields
    assert preview.clock.status is HardClockStatus.UNKNOWN
    assert parity.policy(request) is None


def test_generation_fence_and_stale_readback(scene):
    scenario, live, provider, _, params = scene
    frame, _, state, boot = snapshot(scene)
    old = provider.parameters
    with scenario.transport.visible_battery_change():
        assert (
            provider(
                state=state,
                now_ns=frame.frame_id,
                boot_ms=boot,
                point=frame.position_ne_amsl,
                index=0,
            )
            is None
        )
        params.update(SIM_BAT_DRAIN=1, SIM_BAT_MIN_PCT=17)
    provider._store_battery(old, boot * 1000, frame.frame_id - 4, frame.frame_id - 2, 16.1)
    assert not provider._battery_samples
    current = live.capture_visible_proof(
        state=state,
        now_ns=frame.frame_id + 501_000_000,
        boot_ms=boot,
        point=frame.position_ne_amsl,
        global_boot_ms=boot - 10,
        index=0,
    )
    assert current and current.battery_proof.quality is Quality.MISSING
    assert current.capture.scope.position is current.capture.path is None


def test_listener_admits_single_instance_shape_only():
    assert adapter._listener(
        "TOPIC: battery_status\ntimestamp: 123 (1 seconds ago)\nvoltage_v: 14.706",
        {"timestamp", "voltage_v"},
    ) == {"timestamp": "123", "voltage_v": "14.706"}
    with pytest.raises(ValueError, match="duplicate"):
        adapter._listener("timestamp: 1\ntimestamp: 2", {"timestamp"})


def test_control_and_omission_reasons_are_out_of_band(scene):
    _, live, provider, loop, _ = scene
    provider._mc_bounds_readback = None
    frame, *_ = snapshot(scene, near=False, fault=True, voltage=14.706)
    request, proof, preview = render(scene, frame)
    reasons = loop._visible_evidence_gaps(request, frame, proof, preview)
    assert request['recovery']['f'] & 2
    assert request['recovery']['l'][0][3:5] == [None, None]
    assert ('position_truth', 'mc_truth_scope_mismatch') in reasons['producer_gaps']
    assert ('mc_recovery', 'mc_phase_envelope_missing') in reasons['producer_gaps']
    assert 'mc_contact_position_truth_unproven' in reasons['omissions']['n']
    assert reasons['omissions']['u'] == ['no_registered_propulsion_cutoff_or_loss_envelope']
    assert 'omissions' not in request and 'producer_gaps' not in request['recovery']

    blocked = live.preview_visible_ticket(
        replace(frame, position_ok=None, px4_failsafe=True), {**request, 'native_owner': 'return'},
        custom_mode=None, lifecycle=None, route_owner='return', native_available=True,
        plan_digest=loop.plan_digest,
    )
    blocked_request = {**request, 'recovery': {'f': 0, 'b': request['recovery']['b']}}
    reasons = loop._visible_evidence_gaps(blocked_request, frame, proof, blocked)
    assert set(reasons['omissions']['f_control']) == {
        'route_writer_claimed', 'native_owner_claimed', 'control_position_unverified',
        'failsafe_active_or_unknown', 'mode_or_lifecycle_unverified', 'control_gate_unverified',
    }
    log = {'message_type': 'scenario_decision_evidence_gaps', 'request_sha256': canonical_sha256(blocked_request),
           **reasons}
    marker = {'message_type': 'scenario_decision_request', 'request': blocked_request}
    decoy = {**log, 'request_sha256': '0' * 64, 'distance_error_m': 5}
    report = demo._mc_visible_gaps([log, decoy, marker])
    assert report['omissions'] == reasons['omissions']
    assert report['distance_error_m'] == proof.constants.distance_error_m


@pytest.mark.parametrize('offset_ms, expected_reason', [
    (8, None), (501, 'global_outside_frame_age'),
])
def test_global_clock_advance_requires_same_snapshot_window(scene, offset_ms, expected_reason):
    scenario, _, _, _, _ = scene
    point, _, state, boot = snapshot(scene)
    state.messages['GLOBAL_POSITION_INT']['time_boot_ms'] = boot + offset_ms
    proof = scenario.motion_evidence.capture_visible_proof(
        state=state, now_ns=point.frame_id, boot_ms=boot, point=point.position_ne_amsl,
        global_boot_ms=boot + offset_ms, index=0,
    )
    if expected_reason is None:
        assert proof.capture.scope.frame.hrt_us == (boot + offset_ms) * 1000
        assert proof.capture.scope.position is not None
    else:
        assert proof.capture.scope.frame.hrt_us == boot * 1000
        assert proof.capture.scope.position is None
        assert ('position', expected_reason) in proof.capture.gaps


@pytest.mark.parametrize("cpu_proofs", [False, True], ids=["no-truth-phase", "cpu-truth-phase"])
def test_w2h_recorded_snapshot_cross_stream_hrt(scene, cpu_proofs):
    """Replay input rows at the exact decision frame. The CPU proof source is synthetic."""
    import os
    from pathlib import Path

    root = os.environ.get('MULTIDETECT_X1_W2H_REPLAY')
    if not root:
        pytest.skip('provide the read-only w2h attempt-01 via MULTIDETECT_X1_W2H_REPLAY')
    attempt = Path(root)
    decisions = [json.loads(line) for line in (attempt / 'decisions.jsonl').read_text().splitlines()]
    archived = next(row['request'] for row in decisions if row['kind'] == 'request_opened')
    source = next(row for row in decisions if row['kind'] == 'wire_v2_source')
    assert canonical_sha256(archived) == source['request_sha256']
    assert archived['recovery'] == {'b': [16.1, 16.3], 'f': 0, 'h': [], 'p': [874, 875], 'q': [19.6, 120]}
    assert select_v2(archived).key is None
    ns = source['frame_id']
    names = {'HEARTBEAT', 'EXTENDED_SYS_STATE', 'GPS_RAW_INT', 'GLOBAL_POSITION_INT',
             'LOCAL_POSITION_NED', 'BATTERY_STATUS', 'HOME_POSITION'}
    rows, received, archived_stamp = {}, {}, None
    with next(attempt.glob('flight/flight/episodes/*/mavlink.jsonl')).open() as stream:
        for line in stream:
            row = json.loads(line)
            kind, time_ns = row['message_type'], row['receive_monotonic_ns']
            if kind == 'scenario_visible_pr2a' and row['frame']['frame_id'] == str(ns):
                archived_stamp = row['frame']
            if kind in names and time_ns <= ns and (row.get('_source_system'), row.get('_source_component')) == (1, 1):
                rows[kind], received[kind] = row, time_ns
    assert rows.keys() == names and archived_stamp is not None
    boot = archived_stamp['hrt_us'] // 1000
    assert rows['GLOBAL_POSITION_INT']['time_boot_ms'] - boot == 8
    assert rows['LOCAL_POSITION_NED']['time_boot_ms'] == boot
    state = MavlinkState(messages=rows, received_monotonic_ns=received,
                         vehicle_time_boot_ms=rows['GLOBAL_POSITION_INT']['time_boot_ms'],
                         received_vehicle_ms={'BATTERY_STATUS': boot - 20})
    scenario, live, provider, loop, params = scene
    with scenario.transport.visible_battery_change():
        params.update(SIM_BAT_DRAIN=1, SIM_BAT_MIN_PCT=17)
    # The archived log lacks this off-wire uORB reset-counter poll. Use an
    # explicitly synthetic, stable reset counter and matching battery samples.
    provider.reset_state = (boot * 1000 - 12_000, ns - 10_000_000, (0,) * 4, boot * 1000 - 2_000_000)
    volts = rows['BATTERY_STATUS']['voltages'][0] / 1000
    for lag in (25, 15):
        provider._store_battery(provider.parameters, (boot - lag) * 1000,
                                ns - lag * 1_000_000, ns - (lag - 2) * 1_000_000, volts)

    def replay():
        point, energy, remain, inputs = scenario._motion_data(0, boot, state, now_ns=ns, include_mission_first=True)
        frame = MissionFirstFrame(
            frame_id=ns, t_ms=ns // 1_000_000, mission_id=loop.mission_id, revision=1, event_id=1,
            px4_failsafe=False, armed_in_air=True, vtol_state='mc', agl_m=84, airspeed_mps=0,
            position_ok=scenario._position_ok(rows, state=state, now_ns=ns), hold_sites={}, position_ne_amsl=point,
            active_motion_index=0, remaining_energy_wh=energy, remaining_time_s=remain, mission_first_inputs=inputs,
        )
        return render(scene, frame)

    provider._mc_bounds_readback = None
    if cpu_proofs:
        provider._mc_bounds_readback = lambda pos, path: (
            fixture_truth(pos), cpu_envelope(path.frame, path.point_ne_amsl, live.pad.point), None,
        )
    replayed, proof, preview = replay()
    print('W2H_ARCHIVED', archived['recovery'])
    print('W2H_REPLAY_WITH_CPU_TRUTH_PHASE' if cpu_proofs else 'W2H_REPLAY_WITHOUT_TRUTH_PHASE',
          replayed['recovery'])
    print('W2H_SCOPED_HRT', proof.capture.scope.frame.hrt_us)
    print('W2H_DISTANCE_ERROR_M', proof.constants.distance_error_m)
    assert proof.constants.distance_error_m == 20.5
    assert replayed['recovery']['f'] & 2
    assert 'n' not in replayed['recovery'] and 'u' not in replayed['recovery']
    assert select_v2(replayed).key is None
    row = replayed['recovery']['l'][0]
    if cpu_proofs:
        assert 250 < row[2] < 500 and row[4] < 16.1
        assert preview.paths[0].bounds_sha256 == 'b' * 64
    else:
        assert row[3:5] == [None, None]


@pytest.mark.parametrize("fix_lat, expected_floor", [(420161100, True), (420150000, False)])
def test_live_truth_on_off_preserves_control(scene, monkeypatch, fix_lat, expected_floor):
    from multidetect.autonomy.x1_contingency_executor import DECISION_SCHEMA
    from multidetect.sim_teacher.x1_position_truth import LiveTruthSample
    from test_x1_truth_probe import flight_sample

    _, live, provider, loop, _ = scene
    provider._mc_bounds_readback = None  # Use the production listener path.
    seed = provider._truth_seed
    assert seed == 91000
    watchdog_calls, dispatched = [], []
    provider.watchdog = lambda *args: watchdog_calls.append(args) is None
    monkeypatch.setattr(type(loop.executor), "_dispatch", lambda _, *args: dispatched.append(args))
    kwargs = {"voltage": 14.706, "fault": True, "edits": {"GLOBAL_POSITION_INT": {"lat": fix_lat}}}

    initial_executor, initial_producer = loop.executor, provider.producer

    def run():
        loop.executor = copy(initial_executor)  # Independent consumers of the same input frame.
        provider.producer = copy(initial_producer)
        provider._battery_samples.clear()
        live._visible_clock_stamp = live._visible_battery_producer = None
        frame, *_ = snapshot(scene, **kwargs)
        req, proof, preview = render(scene, frame)
        wire_text = render_x1_request(task="survey", base_request=req).user_content
        assert select_v2(req).key is None
        assert "n" not in req["recovery"]
        reply = json.dumps(dict(schema=DECISION_SCHEMA, request_id=req["request_id"],
                                mission_id=frame.mission_id, revision=frame.revision,
                                event_id=frame.event_id, action="return", params={}))
        admission = loop.executor.apply(reply, frame, now_ms=frame.t_ms, visible_turn=req)
        assert (admission.status, admission.reason) == ("rejected", "visible_v2_candidate_mismatch")
        return frame, req, proof, preview, wire_text, admission

    provider._truth_seed = None
    off = run()
    position = off[2].capture.scope.position
    hrt, host = position.source_us, position.frame.received_us
    params = provider.parameters
    binding = (provider.identity, params.generation, params.parameter_sha256, params.generation)
    provider._truth_samples = tuple(
        LiveTruthSample.read(text, host - age, host - age + 100_000, binding, px4_pid="100")
        for text, age in ((flight_sample(hrt - 340_000, 120.79459), 450_000),
                          (flight_sample(hrt, 123.24488, y=0.08366, z=-84.50869), 110_000))
    )
    provider._truth_seed = seed
    on = run()
    assert off[0].position_ne_amsl == on[0].position_ne_amsl
    assert off[2].capture.scope.position == on[2].capture.scope.position
    assert off[2].capture.path == replace(on[2].capture.path, position_truth_sha256=None,
                                          mc_recovery=None, mc_descent=None)
    assert off[2].capture.clock == on[2].capture.clock
    assert [path.primitive for path in off[3].paths] == [path.primitive for path in on[3].paths]
    assert off[5] == on[5]
    assert (off[4] != on[4]) is expected_floor
    assert off[1]["recovery"]["l"][0][3:5] == [None, None]
    assert (on[1]["recovery"]["l"][0][4] is not None) is expected_floor
    assert watchdog_calls[0] == watchdog_calls[1] and dispatched == []
    proof = on[2]
    pair = proof.capture.scope.position_truth
    assert pair.publisher_status == "sim_publisher_unflagged"
    assert pair.truth_source_sha256 == canonical_sha256(proof.capture.position_truth_manifest)
    assert proof.ledger(request_key=[])["position_truth_status"] == pair.publisher_status
    assert (proof.constants.distance_error_m == 20.5) is expected_floor
    assert proof.constants.distance_error_m >= 20.5
    gaps = loop._visible_evidence_gaps(on[1], on[0], proof, on[3])
    assert gaps["position_truth_sha256"] == pair.truth_source_sha256
    assert gaps["position_truth_poll"]["join"]["candidates"][0]["reason"] is None
    assert gaps["position_truth_poll"]["join"]["candidates"][0]["sample_minus_estimate_us"] == 0
    assert bool(gaps["mc_phase_inputs"]["provider_rejections"]) is not expected_floor
    assert (("mc_recovery", "mc_phase_envelope_missing") in gaps["producer_gaps"]) is not expected_floor
    assert (("mc_descent", "mc_descent_power_missing") in gaps["producer_gaps"]) is not expected_floor

    provider._truth_samples = tuple(replace(sample, host_end_us=sample.host_end_us - 510_000,
                                            host_begin_us=sample.host_begin_us - 510_000,
                                            oldest_host_us=sample.oldest_host_us - 510_000)
                                    for sample in provider._truth_samples)
    stale = run()
    assert stale[2].constants.distance_error_m == 20.5
    assert ("position_truth", "mc_truth_stale") in stale[2].capture.gaps
    assert stale[4:] == off[4:] and dispatched == []


def _truth_notification(hrt, x, number, boot=b"100:10"):
    from test_x1_truth_probe import flight_sample

    return (flight_sample(hrt, x).replace("#1", f"#{number}").encode().splitlines(keepends=True)
            + [b"X1-SAMPLE " + boot + b"\n"])


def test_truth_worker_fences_battery_change_and_boot(scene, monkeypatch):
    scenario, _, provider, _, params = scene
    records = []
    provider._truth_record = records.append
    clock_us = 10_000_000
    monkeypatch.setattr(adapter.time, "monotonic_ns", lambda: clock_us * 1000)
    control = BytesIO()

    def lines():
        nonlocal clock_us
        yield b"X1-READY 100:10\n"
        with scenario.transport.visible_battery_change():
            params.update(SIM_BAT_DRAIN=1, SIM_BAT_MIN_PCT=17)
            assert provider.parameters is None
        clock_us += 20_000
        yield from _truth_notification(95_196_000, 118.34430, 1)
        assert provider._truth_samples == ()
        yield b"X1-DONE 0\n"
        yield b"X1-READY 100:10\n"
        for number in (1, 2):
            clock_us += 20_000
            yield from _truth_notification(95_536_000 + (number - 1) * 20_000,
                                           120.79459 + (number - 1) * 0.144, number)
        assert len(provider._truth_samples) == 2
        assert all(row.frame_binding[1] == 1 for row in provider._truth_samples)
        yield b"X1-DONE 0\n"
        yield b"X1-READY 101:11\n"

    @contextmanager
    def stream(argv):
        assert argv[:6] == ["fake-docker", "exec", "-i", "fake-container", "/bin/sh", "-c"]
        assert argv[-6:] == [adapter._PX4 + "-listener", adapter.TOPIC, "-i", "0", "-n",
                            str(adapter._TRUTH_WINDOW)]
        yield control, lines()

    monkeypatch.setattr(provider, "_truth_stream", stream)
    provider._poll_truth("fake-docker", "fake-container")
    assert control.getvalue() == b"X1-LISTEN\n" * 2
    assert provider._truth_samples == () and provider._truth_gap == "mc_truth_boot_changed"
    start, first, second, end = [row for row in records if row["message_type"] == "scenario_visible_truth_poll"]
    assert start["event"] == "started" and end["event"] == "exited"
    assert first["gap"] == "mc_truth_scope_mismatch" and first["cache_count"] == 0
    assert second["cache_count"] == 2 and second["elapsed_us"] == 40_000
    assert second["samples"][0]["sample_hrt_us"] == 95_536_000
    assert second["samples"][0]["received_us"] == second["samples"][0]["cached_us"] == 10_040_000
    assert second["samples"][0]["publication_to_cache_upper_us"] == 24_001


@pytest.mark.parametrize('near,vx', [(True, 0.0), (False, -1.724)])
def test_stress_cap_q2_replay(scene, near, vx):
    from multidetect.sim_teacher.x1_mc_stress import PHASE_STATS, LEGACY_PROVENANCE, cutoff_preview, sign_mc_stress
    from multidetect.sim_teacher.x1_position_truth import live_listener_batch
    from test_x1_truth_probe import flight_sample

    _, live, provider, loop, _ = scene
    initial_executor = copy(loop.executor)
    initial_producer = copy(provider.producer)
    provider._mc_bounds_readback = None
    opts = dict(near=near, fault=True, voltage=14.705, edits={
        'GLOBAL_POSITION_INT': {'lat': 420150000 if near else 420178773,
                                'alt': 403017, 'relative_alt': 84271},
        'LOCAL_POSITION_NED': {'vx': vx},
    })
    frame, *_ = snapshot(scene, **opts)
    before, proof, _ = render(scene, frame)
    assert before['recovery']['b'] == [16.1, 16.3]
    assert before['recovery']['l'][0][3:5] == [None, None]
    assert 'n' not in before['recovery'] and select_v2(before).key is None
    pos = proof.capture.scope.position
    params = provider.parameters
    binding = (provider.identity, params.generation, params.parameter_sha256, params.generation)
    north = pos.fix_ne_m[0]
    text = '\n'.join(flight_sample(pos.source_us + i * 20_000, north + i * vx * 0.02,
                                   y=0.0, z=-84.38, vx=vx).replace('#1', f'#{i + 3}')
                     for i in range(-2, 2))
    with pytest.raises(ValueError, match='mc_truth_invalid_fields'):
        live_listener_batch(text.replace('#3', '#2'), pos.received_us - 100_000,
                            pos.received_us, binding, px4_pid='100', count=4)
    provider._truth_samples = live_listener_batch(text, pos.received_us - 100_000,
                                                  pos.received_us, binding, px4_pid='100', count=4)
    # The best same-frame sample is inside the buffer, not the latest notification.
    loop.executor = initial_executor
    provider.producer = initial_producer
    provider._battery_samples.clear()
    live._visible_clock_stamp = live._visible_battery_producer = None
    frame, *_ = snapshot(scene, **opts)
    after, proof, preview = render(scene, frame)
    capture, path = proof.capture, proof.capture.path
    pair = capture.scope.position_truth
    assert pair.truth_source_us == pos.source_us and pair.publisher_status == 'sim_publisher_unflagged'
    assert path.mc_recovery.provenance == LEGACY_PROVENANCE
    assert proof.constants.distance_error_m == 20.5
    rec = after['recovery']
    print('Q2_CPU', 'hover' if near else 'translation', 'baseline', before['recovery'], 'modified', rec)
    assert rec['b'] == [16.1, 16.3] and rec['l'][0][3] == 0 and rec['l'][0][4] > 16.3
    assert rec['l'][0][1] == (0 if near else 293)
    assert ('n' in rec) == near and select_v2(after).key is None
    assert 'u' not in rec
    if near:
        assert path.mc_descent.provenance == LEGACY_PROVENANCE
        assert rec['n'][1:3] == [0, 40.2]
        # An independent CPU vector supplies authorization and adequate charge.
        authorized = {**rec, 'b': [75, 76], 'f': 38}
        assert select_v2({**after, 'recovery': authorized}).key == (Action.RETURN, 0)
        print('Q2_CPU_AUTHORIZED_NEAR', authorized, 'return home')
        emergency = {**rec, 'b': [50, 51], 'u': [1, 90, 100, 96, 10]}
        assert select_v2({**after, 'recovery': emergency}).key == (Action.LAND_NOW, 0)
        print('Q2_CPU_AUTHORIZED_LANDING', emergency, 'land now')
    else:
        assert select_v2({**after, 'recovery': {**rec, 'f': 38}}).key is None
    scope = capture.scope
    kwargs = dict(home=provider.home, dem_sha256=provider.terrain.source_sha256,
                  native=provider.native, guards=provider.guards, seed=91000,
                  truth_altitude_m=capture.position_truth_manifest['truth_ne_amsl'][2])
    assert sign_mc_stress(scope, path, **kwargs)[:2] == (path.mc_recovery, path.mc_descent)
    assert sign_mc_stress(replace(scope, wind_upper_mps=0.01), path, **kwargs) == (None,) * 3
    assert sign_mc_stress(scope, replace(path, point_ne_amsl=(344, 0, 403)), **kwargs) == (None,) * 3
    assert sign_mc_stress(scope, path, **{**kwargs, 'dem_sha256': '0' * 64}) == (None,) * 3
    assert sign_mc_stress(scope, path, **{**kwargs, 'native': {}}) == (None,) * 3
    assert sign_mc_stress(scope, path, **{**kwargs, 'guards': {}}) == (None,) * 3
    image = replace(scope.readback, image_id='sha256:' + 'f' * 64)
    assert sign_mc_stress(replace(scope, readback=image), path, **kwargs) == (None,) * 3
    world = replace(scope.readback, world_sha256='f' * 64)
    assert sign_mc_stress(replace(scope, readback=world), path, **kwargs) == (None,) * 3
    px4 = replace(scope.readback, px4_revision='f' * 40)
    assert sign_mc_stress(replace(scope, readback=px4), path, **kwargs) == (None,) * 3
    assert sign_mc_stress(scope, path, **kwargs, stats=PHASE_STATS[:2]) == (None,) * 3
    peak = (*PHASE_STATS[:2], ('descent', 1700.01, 32634))
    assert sign_mc_stress(scope, path, **kwargs, stats=peak) == (None,) * 3
    assert cutoff_preview(capture, replace(proof.battery_proof, b=(30, 31)), mode='mc').u == (0, 29, 179)
    assert cutoff_preview(replace(capture, mc_stress_manifest=None), proof.battery_proof, mode='mc').u is None


@pytest.mark.parametrize('inputs', [p for p in demo.assumptions.MC_BATTERY_SCOPES
                                   if p != demo.MC_BATTERY_PROFILE_ID], indirect=True)
def test_new_scope_live_battery_path_rejects_wrong_floor_and_holds(inputs, scene):
    _, _, provider, _, _ = scene
    assert provider.cap.profile_id == inputs.mission_first_profile
    pct = provider.fault_pct
    frame, *_ = snapshot(scene, fault=True, voltage=14.4 + 1.8 * pct / 100)
    request, proof, _ = render(scene, frame)
    assert proof.capture.scope.verified()
    wrong_pct = 40 if pct == 10 else 10
    scope = replace(proof.capture.scope, parameters=replace(provider.parameters, floor_pct=wrong_pct))
    assert not scope.verified()
    expected_b = (stress_ticket(pct, 0)['recovery']['b'] if pct == 20
                  else {10: [9.5, 9.7], 57: [54.1, 54.3], 76: [72.2, 72.4]}[pct])
    assert request['recovery']['b'] == expected_b
    assert request['recovery']['q'] == [19.6, 120]
    assert not request['recovery']['f'] & (4 | 32)
    assert select_v2(request).key is None


def stress_ticket(pct, distance, *, flags=38):
    """Replay actual envelope and battery arithmetic on the declared CPU inputs."""
    from multidetect.autonomy.x1_request_wire import recovery_values
    from multidetect.autonomy.x1_visible_calibration import (
        BatteryReadback, FrameStamp, RawBatterySample, SitlBatteryProducer,
    )
    from multidetect.sim_teacher import x1_mc_stress as stress

    identity = SitlIdentity('sha256:' + 'a' * 64, PX4_PIN, 'b' * 64, 'c' * 64,
                            'd' * 64, 'isolated-sitl', 'run', 'boot', 1, 1)
    frame = FrameStamp(identity, 'cpu', 1_000_000, 2_000_000, 1, 'a' * 64, 1)
    params = BatteryReadback(1, frame.parameter_sha256, 1, pct, 6600, 4, 3.6, 4.05, True, True, True)
    raw = RawBatterySample(identity=identity, source_us=frame.hrt_us, received_us=frame.received_us,
                           integration_us=frame.hrt_us, min_frame_update_us=0, timebase=frame.timebase,
                           parameter_generation=1, parameter_sha256=frame.parameter_sha256,
                           fault_generation=1, arm_epoch='arm', voltage_v=round(14.4 + 1.8 * pct / 100, 5),
                           voltage_error_v=0.002, integration_soc_error=0, sequence=1, battery_id=0,
                           charge_state=2, fault_bitmask=0, armed=True, force_empty=False,
                           continuous_to_frame=True)
    proof = SitlBatteryProducer(identity, 'arm', allow_battery_fault=True, fault_pct=pct).produce(frame, params, raw)
    assert proof.quality is Quality.VERIFIED
    facts = {'b': proof.b, 'f': flags, 'h': [], 'q': [19.536, 120]}
    entry = (distance, 0, 402.404)
    home = (0, 0, 318.23)
    error = 20.5
    if distance + error <= stress.RADIUS_M:
        envelope = MCRecoveryEnvelope(
            frame, 'b' * 64, entry, home, error, 2, stress.ENTRY_SPEED_MPS, 0,
            stress.CAPTURE_S, stress.ENTRY_SPEED_MPS, stress.LEGACY_PROGRESS_MPS,
            stress.CRUISE_MAX_SPEED_MPS, stress.LEGACY_TOUCHDOWN_S, stress.TOUCHDOWN_MAX_SPEED_MPS,
            stress.LEGACY_CAP_W, stress.LEGACY_CAP_W, stress.LEGACY_CAP_W, capture_radius_m=stress.CAPTURE_M,
        )
        meters, seconds, wh = envelope.bounds(frame=frame, entry=entry, home=home, error=error,
                                               altitude_error=2, speed=0, wind=0, ground_speed_cap=21)
        facts['l'] = [[0, *quantize(max(0, distance - error - 16), meters), *quantize(0, wh, scale=10),
                       *quantize(0, seconds), 15]]
    return archived_request(recovery_values(facts, quantizing=True))


@pytest.mark.parametrize('pct,distance,b,wh_hi,picked', [
    (17, 320.16, [16.1, 16.3], 85.8, None),
    (10, 320.16, [9.5, 9.7], 85.8, None),
    (38, 320.16, [36.1, 36.3], 85.8, None),
    (40, 320.16, [38.0, 38.2], 85.8, None),
    (42, 320.16, [39.9, 40.1], 85.8, None),
    (40, 170.5, [38.0, 38.2], 68.2, None),
    (40, 470.5, [38.0, 38.2], None, None),
    (100, 320.16, [95.0, 95.1], 85.8, None),
    (40, 0, [38.0, 38.2], 48.0, None),
    (95, 170.5, [90.2, 90.4], 68.2, (Action.RETURN, 0)),
    (95, 191.5, [90.2, 90.4], 70.6, (Action.RETURN, 0)),
    (95, 192.0, [90.2, 90.4], 70.7, None),
    (95, 230.5, [90.2, 90.4], 75.3, None),
    (95, 470.5, [90.2, 90.4], None, None),
])
def test_stress_variant_energy_replay(pct, distance, b, wh_hi, picked):
    request = stress_ticket(pct, distance)
    rec = request['recovery']
    assert rec['b'] == b and rec['q'] == [19.6, 120]
    assert (rec['l'][0][4] if 'l' in rec else None) == wh_hi
    selection = select_v2(request)
    assert selection.key == picked
    if (Action.RETURN, 0) in selection.diagnoses:
        if picked:
            assert selection.diagnoses[picked].passes
        else:
            diagnosis = selection.diagnoses[Action.RETURN, 0]
            expected_reason = Code.ENERGY_UNKNOWN if wh_hi > b[0] else Code.ENERGY_RESERVE
            assert expected_reason in {r.code for r in diagnosis.reasons}
    assert select_v2({**request, 'recovery': {**rec, 'f': 2}}).key is None
    print('ENERGY', pct, distance, rec['b'], rec['q'], rec.get('l'), picked or 'HOLD')


def test_stress_low_battery_emergency_requires_full_delay_and_landing_energy():
    from multidetect.sim_teacher.x1_mc_stress import LEGACY_CAP_W, LEGACY_TOUCHDOWN_S

    request = stress_ticket(10, 0, flags=2)
    rec = request['recovery']
    descent_hi = quantize(0, Fraction(LEGACY_CAP_W * LEGACY_TOUCHDOWN_S, 3600), scale=10)[1]
    rec['n'] = [0, 0, descent_hi, 0, LEGACY_TOUCHDOWN_S, 143]
    for u in (None, [0, 10, 55], [1, 90, 100, 96, 4], [1, 90, 100, 96, 10]):
        facts = {**rec} if u is None else {**rec, 'u': u}
        assert select_v2({**request, 'recovery': facts}).key is None
    # Independent control with enough energy to land. Equality is insufficient
    # to prove every delay fails, while the strictly greater total does prove it.
    rec['b'] = [50, 51]
    for u in (None, [0, 90, 100], [1, 90, 100, 96, 4], [1, 90, 100, 96, 10]):
        facts = {**rec} if u is None else {**rec, 'u': u}
        expected = (Action.LAND_NOW, 0) if u == [1, 90, 100, 96, 10] else None
        assert select_v2({**request, 'recovery': facts}).key == expected


@pytest.mark.parametrize('inputs,latitude,expected_b,expected_wh,expected,previous_floor', [
    ('x1-mission-first-mc-battery-return-40-v1', 420178820, [72.2, 72.4], 52.5, (Action.RETURN, 0), 75),
    ('x1-mission-first-mc-battery-return-40-near-v1', 420165350, [72.2, 72.4], 42.5, (Action.RETURN, 0), 65),
    ('x1-mission-first-mc-battery-return-40-far-v1', 420192360, [72.2, 72.4], None, None, None),
    ('x1-mission-first-mc-battery-low-10-v1', 420178820, [9.5, 9.7], 52.5, None, None),
    ('x1-mission-first-mc-battery-low-10-v1', 420150000, [9.5, 9.7], 30.4, None, None),
    ('x1-mission-first-mc-battery-low-20-v1', 420150000, None, 30.4, None, None),
], indirect=['inputs'])
def test_phase_caps_scoped_cpu_replay(scene, inputs, latitude, expected_b, expected_wh, expected, previous_floor):
    from multidetect.sim_teacher import x1_mc_stress as stress
    from test_x1_truth_probe import flight_sample

    _, live, provider, loop, _ = scene
    original_executor = copy(loop.executor)
    original_producer = copy(provider.producer)
    provider._mc_bounds_readback = None
    transit = live.builder.home_arrival[2]
    opts = dict(fault=True, voltage=14.4 + 1.8 * provider.fault_pct / 100, edits={
        'GLOBAL_POSITION_INT': {'lat': latitude, 'alt': round(transit * 1000),
                                'relative_alt': round(transit * 1000) - 318641},
        'LOCAL_POSITION_NED': {'vx': 1.0},
    })
    frame, *_ = snapshot(scene, **opts)
    _, initial, _ = render(scene, frame)
    pos = initial.capture.scope.position
    params = provider.parameters
    binding = (provider.identity, params.generation, params.parameter_sha256, params.generation)
    text = '\n'.join(flight_sample(pos.source_us + i * 20_000, pos.fix_ne_m[0] + i * 0.02,
                                   y=pos.fix_ne_m[1], z=318.23 - transit - 0.206, vx=1.0).replace('#1', f'#{i + 3}')
                     for i in range(-2, 2))
    provider._truth_samples = live_listener_batch(text, pos.received_us - 100_000,
                                                          pos.received_us, binding, px4_pid='100', count=4)
    loop.executor = original_executor
    provider.producer = original_producer
    provider._battery_samples.clear()
    live._visible_clock_stamp = live._visible_battery_producer = None
    frame, *_ = snapshot(scene, **opts)
    request, proof, _ = render(scene, frame)
    capture = proof.capture
    rec = request['recovery']
    if expected_b is None:
        expected_b = stress_ticket(provider.fault_pct, 0)['recovery']['b']
    # Replay authorizations explicitly, without changing any producer flags or the oracle.
    authorized = {**request, 'recovery': {**rec, 'f': 38}}
    selected = select_v2(authorized).key
    wh = rec.get('l', [[None] * 5])[0][4]
    assert rec['b'] == expected_b and rec['q'] == [19.6, 120]
    assert select_v2(request).key is None
    print('PHASE_CPU', inputs.mission_first_profile, capture.path.point_ne_amsl,
          rec['b'], rec.get('l'), rec['f'], selected or 'HOLD')
    assert wh == expected_wh and selected == expected
    assert capture.scope.position_truth is not None
    if expected_wh is None:
        assert capture.diagnostics["mc_phase_inputs"]["entry_rejections"] == ["entry_radius_exceeded"]
        assert capture.path.point_ne_amsl[0] + 20.5 > stress.RADIUS_M
        assert capture.mc_stress_manifest is None
        assert capture.path.mc_recovery is None and capture.path.mc_descent is None
        return
    manifest = capture.mc_stress_manifest
    assert manifest['provenance'] == capture.path.mc_recovery.provenance == stress.PROVENANCE
    assert manifest['profile_safety_factor'] == 1.5
    assert manifest['phase_caps_w'] == dict(hover=1240, climb=1329, cruise=1240, descent=1249, touchdown=1249)
    assert capture.path.mc_recovery.cruise_min_progress_mps == 5
    assert manifest['terminal_phase_seconds'] == {'descent': 69 if latitude == 420165350 else 68, 'touchdown': 5}
    if latitude == 420150000:
        assert capture.path.mc_descent.provenance == stress.PROVENANCE
        assert rec['n'] == [0, 0, 25.4, 0, 73, 143]
        print('PHASE_AUTO_LAND', rec['n'])
        if provider.fault_pct in (10, 20):
            # Even with independent emergency proof, the scoped wire caps
            # require more energy than either fault floor proves available.
            emergency = {**rec, 'u': [1, 90, 100, 96, 10]}
            landing = (Action.LAND_NOW, 0)
            replay = select_v2({**request, 'recovery': emergency})
            assert replay.key is None and Code.ENERGY_UNKNOWN in {
                reason.code for reason in replay.diagnoses[landing].reasons
            }
            assert 'u' not in rec
    if previous_floor is not None:
        def outcome(pct):
            b = stress_ticket(pct, 0)['recovery']['b']
            return select_v2({**request, 'recovery': {**rec, 'b': b, 'f': 38}}).key

        assert outcome(previous_floor) is None
        assert outcome(previous_floor + 1) == (Action.RETURN, 0)
        print('PHASE_THRESHOLD', previous_floor, previous_floor + 1)
    kwargs = dict(home=provider.home, dem_sha256=provider.terrain.source_sha256,
                  native=provider.native, guards=provider.guards, seed=91000,
                  truth_altitude_m=capture.position_truth_manifest['truth_ne_amsl'][2])
    for phase in stress.PHASE_REPLAY:
        incomplete = {key: row for key, row in stress.PHASE_REPLAY.items() if key != phase}
        assert stress.sign_mc_stress(capture.scope, capture.path, **kwargs, phase_replay=incomplete) == (None,) * 3
    assert stress.sign_mc_stress(replace(capture.scope, wind_upper_mps=0.1), capture.path, **kwargs) == (None,) * 3
    high = provider.home[2] + 90
    too_high = replace(capture.path, point_ne_amsl=(*capture.path.point_ne_amsl[:2], high))
    assert stress.sign_mc_stress(
        capture.scope, too_high, **{**kwargs, 'truth_altitude_m': high},
    ) == (None,) * 3


def test_phase_caps_cover_pessimistic_p95_with_margin_and_fail_closed():
    from multidetect.sim_teacher import x1_mc_stress as stress

    profile = demo.PROFILE.read_bytes()
    caps = stress._phase_power(profile, 1.5, stress.PHASE_REPLAY)
    larger = stress._phase_power(profile, 2.5, stress.PHASE_REPLAY)
    for phase, (_, _, p95, peak, _) in stress.PHASE_REPLAY.items():
        assert caps[phase] - 100 >= max(1.1 * p95, peak)
        assert larger[phase] >= caps[phase]
    assert larger['climb'] > caps['climb']
    for invalid in (0, 3.01, float('nan'), True, '1.5'):
        assert stress._phase_power(profile, invalid, stress.PHASE_REPLAY) is None
    for field in {row[0] for row in stress.PHASE_REPLAY.values()}:
        raw = json.loads(profile)
        del raw['endurance'][field]
        assert stress._phase_power(json.dumps(raw).encode(), 1.5, stress.PHASE_REPLAY) is None


def test_real_listener_replay_rejects_old_cache_and_joins_current_cache(scene):
    from multidetect.sim_teacher.x1_position_truth import LiveTruthSample

    payload = json.loads((Path(__file__).parent / "fixtures/x1_truth_probe1_listener.json").read_text())
    _, _, provider, _, _ = scene
    provider._mc_bounds_readback = None
    frame, *_ = snapshot(scene)
    capture = frame.mission_first_inputs.visible_proof.capture
    params = provider.parameters
    binding = (provider.identity, params.generation, params.parameter_sha256, params.generation)
    samples = tuple(LiveTruthSample.read(
        c["stdout"], c["host_begin_monotonic_ns"] // 1000, c["host_end_monotonic_ns"] // 1000,
        binding, px4_pid="100:10",
    ) for c in payload["samples"])
    # Fix the decision between listener completion and the trailing host-side
    # `docker top` result. Only availability changes. The estimate uses the
    # same time_boot_ms conversion as the provider. Probe #3 is from a different
    # capture than the old decision logs, so this is a CPU scheduling replay.
    publication_slack_us = 2_000
    assert publication_slack_us < payload["docker_top_elapsed_us"]
    decision_us = samples[2].host_end_us + publication_slack_us
    estimate_us = adapter._time_us({"time_boot_ms": 96256}, "time_boot_ms", 1000)
    stamp = replace(capture.scope.frame, hrt_us=estimate_us, received_us=decision_us)
    position = replace(capture.scope.position, frame=stamp, source_us=estimate_us,
                       received_us=decision_us - 8000, fix_ne_m=(125.9, 0.1))
    path = replace(capture.path, frame=stamp, source_us=position.source_us, received_us=position.received_us,
                   point_ne_amsl=(*position.fix_ne_m, 403.0))
    provider._truth_samples = samples[:2]
    old = {}
    assert provider.mc_bounds_readback(position, path, diagnostics=old) == (None, "mc_position_truth_join_invalid")
    assert old["candidates"][0]["clock_rejections"] == ["truth_estimate_hrt_delta_exceeded"]
    assert old["candidates"][0]["sample_minus_estimate_us"] == -380_000
    provider._truth_samples = samples
    new = {}
    evidence, reason = provider.mc_bounds_readback(position, path, diagnostics=new)
    assert reason is None and evidence.pair.publisher_status == "sim_publisher_unflagged"
    assert new["candidates"][0]["sample_minus_estimate_us"] == 0
    assert evidence.residual_m < position.fix_and_sync_bound_m


@pytest.mark.parametrize("jitter_ms", [100, 150, 200])
def test_truth_stream_pair_available_before_ticket_under_jitter(scene, monkeypatch, jitter_ms):
    """Same 20 ms publisher and ticket, with host delay after the second notification."""
    from test_x1_truth_probe import flight_sample

    _, _, provider, _, _ = scene
    provider._mc_bounds_readback = None
    frame, *_ = snapshot(scene)
    capture = frame.mission_first_inputs.visible_proof.capture
    estimate_us = 68_036_000
    frame_us = capture.scope.frame.received_us
    stamp = replace(capture.scope.frame, hrt_us=estimate_us)
    position = replace(capture.scope.position, frame=stamp, source_us=estimate_us,
                       received_us=frame_us - 916, fix_ne_m=(125.9, 0.1))
    path = replace(capture.path, frame=stamp, source_us=estimate_us,
                   received_us=position.received_us, point_ne_amsl=(*position.fix_ne_m, 403.0))
    params = provider.parameters
    binding = (provider.identity, params.generation, params.parameter_sha256, params.generation)

    def burst(start, count):
        return "\n".join(flight_sample(start + i * 20_000, 125.4 + i * 0.144).replace("#1", f"#{i + 1}")
                         for i in range(count))

    provider._truth_samples = live_listener_batch(
        burst(67_912_000, 2), frame_us - 209_133, frame_us - 105_478,
        binding, px4_pid="100:10", count=2,
    )
    archived = {}
    assert provider.mc_bounds_readback(position, path, diagnostics=archived) == (None, "mc_position_truth_join_invalid")
    assert archived["candidates"][0]["sample_minus_estimate_us"] == -104_000
    assert archived["candidates"][0]["clock_rejections"] == ["truth_estimate_hrt_delta_exceeded"]
    clock_us = frame_us - 100_000
    observed = []

    def at_ticket():
        diagnostics = {}
        evidence, reason = provider.mc_bounds_readback(position, path, diagnostics=diagnostics)
        observed.append((evidence, reason, diagnostics))

    def lines():
        nonlocal clock_us
        yield b"X1-READY 100:10\n"
        clock_us = frame_us - 50_000
        yield from _truth_notification(67_988_000, 125.4, 1)
        clock_us = frame_us - 30_000
        yield from _truth_notification(68_008_000, 125.544, 2)
        clock_us = frame_us
        at_ticket()
        clock_us = frame_us - 30_000 + jitter_ms * 1000
        yield from _truth_notification(68_028_000, 125.688, 3)
        yield b"X1-DONE 0\n"
        # This sample is closer in HRT but its cache commit missed the ticket.
        at_ticket()
        provider.stop.set()

    @contextmanager
    def stream(_):
        yield BytesIO(), lines()

    def legacy_exec(argv, **kwargs):
        nonlocal clock_us
        clock_us = frame_us
        at_ticket()
        clock_us = frame_us - 30_000 + jitter_ms * 1000
        provider.stop.set()
        return subprocess.CompletedProcess(argv, 0, burst(67_988_000, 2).encode()
                                           + b"\nX1-PX4-BOOT 100:10\n", b"")

    monkeypatch.setattr(provider, "_truth_stream", stream, raising=False)
    monkeypatch.setattr(adapter.subprocess, "run", legacy_exec)
    monkeypatch.setattr(adapter.time, "monotonic_ns", lambda: clock_us * 1000)
    provider._poll_truth("fake-docker", "fake-container")
    if len(observed) == 1:
        at_ticket()
    evidence, reason, _ = observed[0]
    after, after_reason, diagnostics = observed[1]
    print(f"jitter_ms={jitter_ms} archived_delta_us=-104000 ticket={reason or 'joined'} "
          f"after={after_reason or 'joined'} truth_hrt_us={getattr(getattr(evidence, 'pair', None), 'truth_source_us', None)}")
    assert reason is None and after_reason is None
    assert evidence.pair.truth_source_us == after.pair.truth_source_us == 68_008_000
    assert diagnostics["candidates"][0]["sample_minus_estimate_us"] == -8_000
    assert diagnostics["candidates"][0]["reason"] == "mc_truth_stale"
    assert evidence.manifest["basis"] == "ASSUMED_SIM"
    assert evidence.manifest["join_max_us"] == 50_000
    assert evidence.pair.publisher_status == "sim_publisher_unflagged"
    assert evidence.residual_m < position.fix_and_sync_bound_m


@pytest.fixture
def fake_px4(tmp_path):
    import shutil
    import sys
    from time import sleep

    px4 = tmp_path / "px4"
    shutil.copyfile(sys.executable, px4)
    px4.chmod(0o700)
    with subprocess.Popen([str(px4), "-c", "from time import sleep; sleep(10)"],
                          env={**os.environ, "PYTHONHOME": sys.base_prefix}) as process:
        try:
            for _ in range(20):
                try:
                    if Path(f"/proc/{process.pid}/exe").readlink() == px4:
                        break
                except FileNotFoundError:
                    pass
                sleep(0.01)
            else:
                pytest.fail("stand-in PX4 process did not start")
            boot = f"{process.pid}:" + Path(f"/proc/{process.pid}/stat").read_text().rsplit(") ", 1)[1].split()[19]
            yield px4, process, boot
        finally:
            if process.poll() is None:
                process.terminate()


def test_guarded_listener_exec_verifies_px4_process(fake_px4):
    px4, process, boot = fake_px4
    cmd = ["/bin/sh", "-c", adapter._TRUTH_EXEC, "x1-truth", str(px4)]
    result = subprocess.run([*cmd, "printf", "listener\n"], capture_output=True, check=True, timeout=3)
    match = adapter._TRUTH_BOOT.search(result.stdout)
    assert match is not None and match[1].decode() == boot
    assert result.stdout[:match.start()] == b"listener\n"
    fail = subprocess.run([*cmd, "/bin/sh", "-c", "exit 23"], capture_output=True, timeout=3)
    assert fail.returncode == 23 and adapter._TRUTH_BOOT.search(fail.stdout)
    boot_change = subprocess.run([*cmd, "kill", str(process.pid)], capture_output=True, timeout=3)
    assert boot_change.returncode == 75 and boot_change.stdout.endswith(adapter._TRUTH_BOOT_CHANGED)


def test_electrical_exec_keeps_one_listener_and_fences_boot(fake_px4, tmp_path, monkeypatch):
    from contextlib import contextmanager
    from hashlib import sha256
    from threading import Event, Lock
    from time import sleep

    from multidetect.sim_teacher.x1_sitl_electrical_counter import ElectricalCounter
    from test_x1_live_electrical_counter import listener_line

    px4, process, boot = fake_px4
    status_calls = tmp_path / "status-calls"
    listener_pid = tmp_path / "listener-pid"
    proceed = tmp_path / "proceed"
    payload = tmp_path / "esc"
    payload.write_text("".join(listener_line(20_000 + i * 12_000) for i in range(9)))
    listener = px4.with_name("px4-listener")
    listener.write_text(f'''#!/bin/sh
case "$*" in
    "vehicle_status -i 0 -n 1")
        state=2
        arm=20000
        if [ ! -e "{status_calls}" ]; then state=1; arm=0; fi
        printf '1\n' >> "{status_calls}"
        printf 'TOPIC: vehicle_status instance 0 #1\n    timestamp: 116000\n    arming_state: %s\n    armed_time: %s\n' "$state" "$arm"
        ;;
    "esc_status -i 0 -n 2147483647")
        [ ! -e "{listener_pid}" ] || exit 73
        printf '%s\n' "$$" > "{listener_pid}"
        cat "{payload}"
        while [ ! -e "{proceed}" ]; do sleep .01; done
        cat "{payload}"
        while :; do sleep .01; done
        ;;
    *) exit 73 ;;
esac
''')
    listener.chmod(0o700)
    docker = tmp_path / "fake-docker"
    docker.write_text('#!/bin/sh\n[ "$1:$2:$3" = exec:-i:owned ] || exit 73\nshift 3\nexec "$@"\n')
    docker.chmod(0o700)
    monkeypatch.setattr(adapter, "_PX4", str(px4))
    provider = SimpleNamespace(stop=Event(), lock=Lock(), _electrical=ElectricalCounter())
    provider._run_electrical_stream = adapter.SitlVisibleProvider._run_electrical_stream.__get__(provider)
    observed = []

    @contextmanager
    def stream(argv):
        def check(lines):
            for line in lines:
                if line == adapter._TRUTH_BOOT_CHANGED.lstrip(b"\n"):
                    observed.append(line)
                yield line
                if adapter._TRUTH_BOOT.fullmatch(b"\n" + line):
                    reading = provider._electrical.reading(104_000, adapter.time.monotonic_ns() // 1000)
                    if reading is not None:
                        observed.append(reading)
                        process.terminate()
                        process.wait(timeout=2)
                        proceed.touch()

        with adapter.SitlVisibleProvider._truth_stream(provider, argv) as (control, lines):
            yield control, check(lines)

    provider._truth_stream = stream
    adapter.SitlVisibleProvider._poll_electrical(provider, str(docker), "owned")
    reading, marker = observed
    assert reading.samples == 8 and reading.uncovered_us == 0
    assert reading.process_boot_sha256 == sha256(f"owned/{boot}".encode()).hexdigest()
    assert marker == adapter._TRUTH_BOOT_CHANGED.lstrip(b"\n")
    assert status_calls.read_text().splitlines() == ["1"] * 3
    assert provider._electrical.reading(104_000, adapter.time.monotonic_ns() // 1000) is None
    child = Path("/proc") / listener_pid.read_text().strip()
    for _ in range(50):
        if not child.exists():
            break
        sleep(0.01)
    assert not child.exists()


def test_stream_guard_releases_first_record_and_fences_boot(fake_px4, tmp_path):
    from threading import Event

    px4, process, boot = fake_px4
    original = json.loads((Path(__file__).parent / "fixtures/x1_truth_probe1_listener.json").read_text())
    sample = original["samples"][0]["stdout"].encode()
    first = tmp_path / "first"
    first.write_bytes(sample)
    allow_second = tmp_path / "proceed"
    listener = ('cat "$1"; i=0; while [ ! -e "$2" ] && [ "$i" -lt 300 ]; do '
                'sleep .01; i=$((i+1)); done; cat "$1"')
    cmd = ["/bin/sh", "-c", adapter._TRUTH_STREAM_EXEC, "x1-truth", str(px4),
           "/bin/sh", "-c", listener, "fixture-listener", str(first), str(allow_second)]
    provider = SimpleNamespace(stop=Event())
    with adapter.SitlVisibleProvider._truth_stream(provider, cmd) as (control, lines):
        assert next(lines) == f"X1-READY {boot}\n".encode()
        control.write(b"X1-LISTEN\n")
        received = bytearray()
        for line in lines:
            if line == f"X1-SAMPLE {boot}\n".encode():
                break
            assert line != b"X1-DONE 0\n"
            received.extend(line)
        assert received == sample
        process.terminate()
        process.wait(timeout=2)
        allow_second.touch()
        for line in lines:
            if line == b"X1-PX4-BOOT-CHANGED\n":
                break
            assert not line.startswith((b"X1-SAMPLE", b"X1-DONE"))
        else:
            pytest.fail("missing boot-change marker")


@pytest.mark.parametrize("outcome,reason", [
    ("wrong_topic", "mc_truth_invalid_fields"),
    ("timeout", "mc_truth_listener_unavailable"),
    ("shell_boot_marker", "mc_truth_boot_changed"),
    ("sample_boot_mismatch", "mc_truth_boot_changed"),
    ("backwards_hrt", "mc_truth_hrt_not_increasing"),
])
def test_truth_stream_fails_closed(scene, monkeypatch, outcome, reason):
    _, _, provider, _, _ = scene
    records = []
    provider._truth_record = records.append

    def lines():
        yield b"X1-READY 100:10\n"
        yield from _truth_notification(95_536_000, 120.8, 1)
        assert len(provider._truth_samples) == 1
        if outcome == "timeout":
            raise TimeoutError("truth stream idle")
        if outcome == "wrong_topic":
            for line in _truth_notification(95_556_000, 120.9, 2):
                yield line.replace(adapter.TOPIC.encode(), b"vehicle_local_position")
        elif outcome == "shell_boot_marker":
            yield b"X1-PX4-BOOT-CHANGED\n"
        elif outcome == "sample_boot_mismatch":
            yield from _truth_notification(95_556_000, 120.9, 2, boot=b"101:11")
        else:
            yield from _truth_notification(95_516_000, 120.9, 2)

    @contextmanager
    def stream(_):
        yield BytesIO(), lines()

    monkeypatch.setattr(provider, "_truth_stream", stream)
    provider._poll_truth("fake-docker", "fake-container")
    assert not provider._truth_samples and provider._truth_gap == reason
    end = records[-1]
    assert not end["thread"]["alive"] and end["thread"]["exited_us"] >= end["thread"]["started_us"]
    json.dumps(records, allow_nan=False)


@pytest.mark.parametrize('inputs,entry_lat_delta', [
    ('x1-mission-first-mc-battery-return-40-v1', 0),
    (demo.assumptions.MC_LONG_RETURN_PROFILE, 0),
    (demo.assumptions.MC_LONG_RETURN_PROFILE, 15700),
    (demo.assumptions.MC_SHORT_RETURN_PROFILE, 0),
    (demo.assumptions.MC_SHORT_RETURN_PROFILE, 500),
    (demo.assumptions.MC_SHORT_RETURN_EARLY_PROFILE, 0),
    (demo.assumptions.MC_SHORT_RETURN_EARLY_PROFILE, 500),
    (demo.assumptions.MC_INSIDE_RETURN_PROFILE, 0),
    (demo.assumptions.MC_INSIDE_RETURN_PROFILE, 360),
    (demo.assumptions.MC_INSIDE_RETURN_PROFILE, 1360),
], indirect=['inputs'])
def test_mc_continue_same_frame_producer(scene, tmp_path, monkeypatch, entry_lat_delta):
    from test_x1_truth_probe import flight_sample

    scenario, live, provider, loop, _ = scene
    provider._mc_bounds_readback = None
    original_producer = copy(provider.producer)
    transit = live.builder.home_arrival[2]
    short_return = provider.cap.profile_id in demo.assumptions.MC_SHORT_RETURN_PROFILES
    return_57 = provider.cap.profile_id in demo.assumptions.MC_RETURN_57_PROFILES
    inside = provider.cap.profile_id == demo.assumptions.MC_INSIDE_RETURN_PROFILE
    entry_lat, entry_lon = (420152251, -937098039) if return_57 else (420178800, -937100000)
    if inside:
        entry_lat, entry_lon = 420150000, -937099638 if entry_lat_delta else -937100000
    opts = dict(fault=True, voltage=14.4 + 1.8 * provider.fault_pct / 100, edits={
        'GLOBAL_POSITION_INT': {'lat': entry_lat + entry_lat_delta, 'lon': entry_lon, 'alt': round(transit * 1000),
                                'relative_alt': round(transit * 1000) - 318641},
        'LOCAL_POSITION_NED': {'vx': 1.0},
        **({'BATTERY_STATUS': {'battery_remaining': 59}} if short_return else {}),
    })
    frame, *_ = snapshot(scene, **opts)
    pos = frame.mission_first_inputs.visible_proof.capture.scope.position
    params = provider.parameters
    binding = (provider.identity, params.generation, params.parameter_sha256, params.generation)
    text = '\n'.join(flight_sample(pos.source_us + i * 20_000, pos.fix_ne_m[0] + i * 0.02,
                                   y=pos.fix_ne_m[1], z=318.23 - transit - 0.206, vx=1.0).replace('#1', f'#{i + 3}')
                     for i in range(-2, 2))
    provider._truth_samples = live_listener_batch(text, pos.received_us - 100_000,
                                                          pos.received_us, binding, px4_pid='100', count=4)
    provider.producer = original_producer
    provider._battery_samples.clear()
    live._visible_clock_stamp = live._visible_battery_producer = None
    frame, *_ = snapshot(scene, **opts)
    slot = scenario.retask
    slot.install_nominal_mc(loop.revision, loop.plan_digest, scenario.cadence_steps)
    command = scenario.cadence_steps[1].command
    assert slot.nominal_mc_progress(frame, 0, None) is None
    assert slot.nominal_mc_progress(frame, 0, replace(command)) is None
    assert slot.nominal_mc_progress(replace(frame, revision=2), 0, command) is None
    future_command = scenario.cadence_steps[2].command
    future_command.metadata['test'] = 'changed suffix after install'
    assert slot.nominal_mc_progress(frame, 0, command) is None
    del future_command.metadata['test']
    nominal = slot.nominal_mc_progress(frame, 0, command)
    req, proof, preview = render(scene, frame, nominal_mc=nominal, mc_retask_unavailable=True)
    rec = req['recovery']
    if short_return:
        assert rec['b'] == [54.1, 54.3]
        capture = proof.capture
        phase = capture.diagnostics['mc_phase_inputs']
        radius_min, radius_max = (0, 8) if inside else (25, 30)
        assert phase['entry']['required_nominal_radius_m'] == [radius_min, radius_max]
        if entry_lat_delta and (not inside or entry_lat_delta > 360):
            assert phase['entry']['nominal_radius_m'] > radius_max
            assert phase['long_return_rejections'] == ['entry_outside_near_home_band']
            assert capture.scope.position_truth is not None
            assert capture.path.mc_recovery is None and capture.path.mc_descent is None
            assert rec['h'] == [] and rec['l'][0][3:5] == [None, None]
            assert 'c' not in rec and 'n' not in rec
            assert select_v2(req).key is None
            return
        assert radius_min <= phase['entry']['nominal_radius_m'] <= radius_max
        if inside:
            from multidetect.sim_teacher.x1_return_inside import ReturnInsideScenario

            assert isinstance(scenario, ReturnInsideScenario)
            assert phase['entry']['ground_speed_upper_mps'] <= 2
            assert capture.path.mc_recovery is not None and capture.path.mc_descent is not None
            assert math.hypot(*capture.position_truth_manifest['truth_ne_amsl'][:2]) <= 16
            if entry_lat_delta:
                assert rec['f'] == 19 and rec['s'] == [1, 2]
                assert rec['c'][0] - rec['b'][1] >= 2.5
                assert rec['l'][0][-1] == 15 and 'n' not in rec
                assert ('land-now', 'immediate_contact_or_clearance_unproven') in preview.gaps
                selection = select_v2(req)
                assert selection.key is None
                assert Code.AUTHORIZATION in {r.code for r in selection.diagnoses[('return', 0)].reasons}
                print('CPU_RETURN_INSIDE_PAD_GAP', json.dumps(dict(entry=frame.position_ne_amsl,
                                                                   recovery=rec, gaps=preview.gaps)))
                return
            assert rec['n'][-1] & 128
            assert select_v2({**req, 'recovery': {k: v for k, v in rec.items() if k != 'c'}}).key is None
            assert select_v2({**req, 'recovery': {k: v for k, v in rec.items() if k != 'b'}}).key is None
        if inside or provider.cap.profile_id == demo.assumptions.MC_SHORT_RETURN_EARLY_PROFILE:
            from multidetect.sim_teacher.x1_mc_stress import sign_mc_stress

            assert capture.path.mc_descent is not None
            power = capture.mc_stress_manifest["phase_caps_w"]
            assert capture.path.mc_descent.pack_power_upper_w == max(
                power["descent"], power["touchdown"],
            )
            diagnostic = {}
            fast = replace(capture.path, ground_speed_upper_mps=4.849686270035609)
            rtl, descent, manifest = sign_mc_stress(
                capture.scope, fast, home=provider.home, dem_sha256=provider.cap.dem_sha256,
                native=provider.native, guards=provider.guards, seed=91000,
                truth_altitude_m=capture.position_truth_manifest["truth_ne_amsl"][2],
                diagnostics=diagnostic,
            )
            assert rtl is not None and descent is None and "land_now" not in manifest
            assert diagnostic["land_now_rejections"] == ["land_now_entry_speed_exceeded"]
            assert diagnostic["entry"]["land_now_ground_speed_limit_mps"] == 2
            assert diagnostic["land_now_phase_caps_w"] == {
                phase: power[phase] for phase in ("descent", "touchdown")
            }
        assert rec['s'] == [1, 2] and rec['f'] == 51, (rec, preview.gaps, frame.position_ne_amsl)
        assert rec['c'][0] - rec['b'][1] >= 2.5
        assert rec['b'][0] - rec['l'][0][4] - rec['q'][0] >= 2.5
        assert rec['l'][0][4] <= 32.0
        assert select_v2(req).key == (Action.RETURN, 0)
        _check_short_executor(scene, frame, req, preview, tmp_path, monkeypatch)
        return
    if return_57:
        if entry_lat_delta:
            capture = proof.capture
            phase = capture.diagnostics['mc_phase_inputs']
            assert phase['entry']['nominal_radius_m'] > phase['entry']['required_nominal_radius_m'][1]
            assert phase['long_return_rejections'] == ['entry_outside_near_home_band']
            assert capture.scope.position_truth is not None
            assert capture.path.mc_recovery is None and capture.path.mc_descent is None
            assert 'n' not in rec
            assert not any(row[4] is not None for row in rec.get('l', ()))
            assert select_v2(req).key is None
            return
        assert rec['b'] == [54.1, 54.3]
        assert rec['s'] == [1, 2] and rec['f'] == 51, (rec, preview.gaps, frame.position_ne_amsl)
        assert rec['c'][::2][:2] == [55.8, 377]
        assert rec['l'][0][4] <= 32.8
        assert rec['h'] == []  # Verified absence of an independent hard deadline.
        assert all(value is not None for value in rec['l'][0][1:7])
        assert proof.capture.path.mc_recovery is not None
        assert proof.capture.path.mc_descent is not None
        assert proof.capture.path.position_truth_sha256 == proof.capture.scope.position_truth.truth_source_sha256
        assert select_v2(req).key == (Action.RETURN, 0)
        assert preview.continue_provenance['vmax_mps'] == 6.0
        cert = preview.continue_provenance['ground_speed_certificate']
        assert cert['installed_suffix_sha256'] == nominal.suffix_sha256
        assert cert['scope_sha256'] == provider.cap.scope_sha256
        assert cert['limits']['setpoint_limit_mps'] == 5.5
        assert cert['limits']['physics_step_ms'] == 4
        print('CPU_LONG_RETURN_PROVIDER', json.dumps(rec, sort_keys=True))
        return
    assert req['remaining_plan_sha256'] == nominal.suffix_sha256
    assert rec['s'] == [1, 2] and rec['f'] == 51, (rec, preview.gaps, frame.position_ne_amsl)
    assert rec['l'] == [[0, 293, 684, 0, 52.5, 13, 152, 15]]
    assert rec['c'][0] > 0 and rec['c'][0] < rec['c'][1]
    assert rec['c'][2] > 0 and rec['c'][2] < rec['c'][3]
    assert select_v2(req).key == (Action.CONTINUE, None)
    assert preview.continue_provenance['basis'] == 'ASSUMED_SIM'
    assert preview.continue_provenance['min_cruise_w'] == 532
    print('CPU_320M_PRODUCER', rec)
    key = preview.request_key
    from multidetect.sim_teacher.x1_visible_paths import _mc_installed_progress
    for bad in (replace(nominal, suffix_sha256='b' * 64), replace(nominal, revision=2),
                replace(nominal, frame_id=1), replace(nominal, steps=nominal.steps[1:])):
        assert _mc_installed_progress(bad, frame, key, loop.plan_digest, cadence=False) is None
    assert _mc_installed_progress(nominal, frame, (*key[:-1], 'b' * 64), loop.plan_digest,
                                  cadence=False) is None
    kwargs = dict(custom_mode=0x03040000, lifecycle=None, route_owner=None, native_available=True,
                  plan_digest=loop.plan_digest, nominal_mc=nominal, mc_retask_unavailable=True)
    assert live.preview_visible_ticket(frame, {**req, 'hold_refs': ['alt:1']}, **kwargs).verified_flags == 16
    assert live.preview_visible_ticket(frame, req, **{**kwargs, 'mc_retask_unavailable': False}).verified_flags == 32
    assert live.preview_visible_ticket(frame, req, **{**kwargs, 'route_owner': 'native'}).compact_progress is None
    altered = live.preview_visible_ticket(frame, {**req, 'remaining_plan_sha256': 'b' * 64}, **kwargs)
    assert altered.compact_progress is None and 'c' not in altered.recovery()
    assert select_v2({**req, 'recovery': {k: v for k, v in rec.items() if k != 'c'}}).key is None
    frame_at_home_leg = replace(frame, active_motion_index=1)
    home_command = scenario.cadence_steps[2].command
    assert not slot.nominal_mc_progress(frame_at_home_leg, 1, home_command).waypoint_completed
    slot.note_nominal_mc_waypoint(command)
    assert slot.nominal_mc_progress(frame_at_home_leg, 1, home_command).waypoint_completed

    # Only the battery sample is varied in this CPU sweep. The packaged wire
    # tests below separately exercise the c lower/upper inequality boundaries.
    for floor in (1, 2, 10, 25, 55, 70, 75, 76, 85, 95, 100):
        battery = stress_ticket(floor, 320)['recovery']['b']
        draft = {**req, 'recovery': {**rec, 'b': battery}}
        result = select_v2(draft)
        expected = None if battery[1] < rec['c'][0] else (Action.CONTINUE, None)
        assert result.key == expected
        print('CPU_320M_SWEEP', floor, battery, result.key or 'HOLD')


@pytest.mark.parametrize('c,expected', [
    ([80, 95, 150, 250, 7], (Action.RETURN, 0)),
    ([40, 60, 30, 140, 15], (Action.CONTINUE, None)),
    ([70, 76, 40, 150, 15], (Action.CONTINUE, None)),
    ([72.4, 90, 40, 150, 15], (Action.CONTINUE, None)),
    (None, None),
])
def test_mc_continue_s40a_oracle_intervals(c, expected):
    req = stress_ticket(76, 320, flags=51)
    req['remaining_plan_sha256'] = 'c' * 64
    req['recovery'].update(b=[72.2, 72.4], l=[[0, 293, 684, 0, 52.5, 13, 152, 15]],
                           p=[875, 875], s=[1, 2])
    if c is not None:
        req['recovery']['c'] = c
    assert select_v2(req).key == expected


def test_mc_continue_chords_and_upper_rounded_outward():
    from multidetect.sim_teacher.x1_mc_stress import mc_continue_resources

    envelope = SimpleNamespace(capture_radius_m=25, cruise_min_progress_mps=5,
                               capture_seconds=5, touchdown_seconds=73,
                               capture_power_w=1329, cruise_power_w=1240, touchdown_power_w=1249)
    travel, phases = mc_continue_resources((0, 0), [(320, 0), (0, 0)], error=Fraction(41, 2),
                                         vmax=Fraction(21), envelope=envelope)
    assert phases == [(10, 83), (10, 83)]
    assert travel == (3.8, 89.9, 26, 259)
    assert mc_continue_resources((0, 0), [(1, 0)], error=21, vmax=21, envelope=envelope) is None
    assert mc_continue_resources((0, 0), [(1, 0)], error=0, vmax=0, envelope=envelope) is None


def _check_short_executor(scene, frame, req, preview, tmp_path, monkeypatch):
    from multidetect.autonomy.x1_contingency_executor import DECISION_SCHEMA, decode_decision
    from multidetect.sim_teacher import x1_sitl_electrical_counter as counter

    _, live, provider, loop, _ = scene
    path = tmp_path / 'counter.json'
    A = demo.assumptions
    profile = provider.cap.profile_id
    companion = A.MC_BATTERY_SCOPES[profile].case_id.removeprefix('mc-battery-drop-')
    path.write_bytes((demo.ROOT / f'configs/simulation/x1-sitl-electrical-counter-{companion}.json').read_bytes())
    with pytest.raises(ValueError, match='manifest'):
        A.load_electrical_counter_bounds(path, profile_id=A.MC_LONG_RETURN_PROFILE)
    provider.electrical_bounds = A.load_electrical_counter_bounds(path, profile_id=profile)
    assert provider.electrical_bounds.review_sha256 is None
    with pytest.raises(ValueError, match='issued 57% return scope'):
        options = dict(mode='sim', world=A.WORLD, image=A.IMAGE, profile_path=demo.PROFILE)
        long_path = tmp_path / 'long-counter.json'
        long_path.write_bytes(counter.manifest_bytes(A.generate_electrical_counter_bounds(
            **options, profile_id=A.MC_LONG_RETURN_PROFILE)))
        adapter.SitlVisibleProvider(provider.cap, provider.template, provider.profile,
            terrain=provider.terrain, revision=1, home=(0, 0), pad={'elevation_error_m': 13},
            electrical_bounds=A.load_electrical_counter_bounds(long_path))

    visible = frame.mission_first_inputs.visible_proof
    stamp = visible.capture.scope.frame
    reading = counter.CounterReading(stamp.hrt_us, stamp.received_us, stamp.hrt_us - 10_000,
                                     1008, 1700, 0, 0, 100, 'a' * 64, 'b' * 64)
    monkeypatch.setattr(provider, '_electrical', SimpleNamespace(reading=lambda *_: reading))
    records = []
    monkeypatch.setattr(provider, '_electrical_record', records.append)
    row = dict(id=0, fault_bitmask=0, charge_state=1, battery_remaining=59,
               current_battery=-1, energy_consumed=-1, current_consumed=0)
    reviewed, electrical = provider.electrical_evidence(row, visible)
    assert not reviewed and electrical is not None and records[-1]['applies'] is False
    exact = {}
    reviewed_again, same_reading = provider.electrical_evidence(row, visible, diagnostics=exact)
    assert not reviewed_again and same_reading == electrical
    assert len(records) == 1  # The per-ticket copy does not bypass the MAVLink log throttle.
    key = 'scenario_sitl_electrical_counter'
    assert exact[key] == records[0]
    assert exact[key]['frame_id'] == stamp.frame_id
    assert exact[key]['frame_received_us'] == stamp.received_us
    diagnostic_marker = dict(message_type='scenario_decision_evidence_gaps',
                             frame_id=stamp.frame_id, request_sha256='c' * 64, **exact)
    unrelated_marker = {**diagnostic_marker, 'frame_id': 'different'}
    summary = demo._electrical_counter_summary([*records, unrelated_marker, diagnostic_marker])
    assert summary['periodic_status_counts'] == {'bound': 1}
    assert summary['tickets'] == [{**exact[key], 'request_sha256': 'c' * 64, 'coverage_fraction': 1.0}]
    periodic_only = demo._electrical_counter_summary(records)
    assert periodic_only['tickets'] == []
    assert periodic_only['latest_periodic_bound']['counter']['used_wh_upper'] == 28
    assert frame.remaining_energy_wh == pytest.approx(live.remaining_energy_wh(row)) == pytest.approx(4.752)
    executor = loop.executor
    wire = json.dumps(dict(schema=DECISION_SCHEMA, request_id=req['request_id'], event_id=req['event_id'],
                           mission_id=frame.mission_id, revision=frame.revision, action='return', params={}))
    decision = decode_decision(wire)
    calls = []
    monkeypatch.setattr(executor, 'claim_native', lambda: calls.append('claim') is None)
    monkeypatch.setattr(executor, 'vehicle', SimpleNamespace(rtl=lambda: calls.append('rtl') or SimpleNamespace(ok=True)))
    shadow = executor.preview_visible_admission(req, build_proof=loop.build_proof)
    assert shadow['effective'] is None and shadow['reason'] == 'energy_or_reserve_limit'
    assert calls == []

    # Exercise the existing review path with a temporary CPU-only fixture.
    path.with_suffix('.validation.json').write_text(json.dumps(dict(
        schema=counter.REVIEW_SCHEMA, basis=counter.BASIS, scope='SITL-only',
        bounds_sha256=provider.electrical_bounds.sha256, decision='approved',
    )))
    provider.electrical_bounds = A.load_electrical_counter_bounds(path, profile_id=profile)
    reviewed, electrical = provider.electrical_evidence(row, visible)
    assert reviewed and electrical.reading.used_wh_upper == 28
    available = live.remaining_energy_wh(row, electrical=electrical)
    assert available == 54.1
    source = replace(frame, remaining_energy_wh=available)
    executor._ticket = replace(executor._ticket, source_frame=source)
    motion = loop.build_proof(decision, source)
    assert motion.geofence_clear and motion.obstacle_margin_m > 0 and motion.terrain_margin_m > 0
    assert motion.required_energy_wh == pytest.approx((22 * 1329 + 67 * 1249) / 3600)
    assert motion.required_time_s == 89
    assert available - motion.required_energy_wh - 19.536 >= 2.5
    assert min(95.04 - 41.637, 95.04 * 0.57, available) - motion.required_energy_wh - 19.536 >= 2.5
    audit = executor.preview_visible_admission(req, build_proof=loop.build_proof)
    # The same-frame ticket audit proves the absence of a hard deadline (PRs 217–218).
    assert req['recovery']['h'] == []
    assert audit['effective'] == [Action.RETURN, 0] and audit['reason'] == 'envelope_passed', audit
    assert calls == []
    ticket_clock_reason = audit['reason']
    # Independent CPU hard-deadline fixture, with a conservative 140 s left in its own domain.
    clock = HardClock(Bounds(10, 10), Bounds(150, 150))
    source = replace(source, mission_first_inputs=replace(source.mission_first_inputs, hard_clock=clock))
    executor._ticket = replace(executor._ticket, source_frame=source)
    audit = executor.preview_visible_admission(req, build_proof=loop.build_proof)
    assert audit['effective'] == [Action.RETURN, 0] and audit['reason'] == 'envelope_passed', audit
    assert calls == []
    unsafe = replace(source, px4_failsafe=True)
    executor._ticket = replace(executor._ticket, source_frame=unsafe)
    unsafe_audit = executor.preview_visible_admission(req, build_proof=loop.build_proof)
    assert unsafe_audit['effective'] is None and unsafe_audit['reason'] == 'px4_owns_or_flight_state_unknown'
    assert calls == []
    executor._ticket = replace(executor._ticket, source_frame=source)
    result = executor.apply(wire, source, now_ms=source.t_ms, build_proof=loop.build_proof, visible_turn=req)
    assert (result.action, result.status, result.reason) == ('return', 'sent_unconfirmed', 'readback_required')
    assert calls == ['claim', 'rtl']
    assert executor.apply(wire, source, now_ms=source.t_ms).reason == 'unmatched_or_consumed_request'
    assert calls == ['claim', 'rtl']
    print('CPU_RETURN_INSIDE' if profile == A.MC_INSIDE_RETURN_PROFILE else 'CPU_SHORT_RETURN', json.dumps(dict(
        entry=source.position_ne_amsl, recovery=req['recovery'], wire_gaps=preview.gaps,
        shadow=shadow['reason'], reviewed_with_ticket_clock=ticket_clock_reason,
        reviewed_with_cpu_hard_clock=audit['reason'], dispatch=result.status,
        native_wh=motion.required_energy_wh, native_s=motion.required_time_s,
        native_terrain_m=motion.terrain_margin_m, native_obstacles_m=motion.obstacle_margin_m,
    ), sort_keys=True))


@pytest.mark.parametrize('profile, mc_battery, expected', [
    ('x1-mission-first-evidence-follow-event-v2', False, True),
    ('x1-mission-first-mc-battery-v1', True, True),
    ('x1-mission-first-corridor-v1', False, False),
])
def test_frame_clock_follows_global_fix_only_in_scoped_profiles(profile, mc_battery, expected):
    from multidetect.sim_teacher.x1_visible_provider import advances_frame_to_global
    assert advances_frame_to_global(profile, mc_battery) is expected


def test_truth_raw_log_is_optional_and_keeps_the_parsed_row(tmp_path, monkeypatch):
    import json as _json
    from multidetect.sim_teacher import x1_visible_provider as provider
    path = tmp_path / "truth.jsonl"
    provider._log_truth_row(5, 1, {"timestamp": 9})  # unset: nothing is written
    monkeypatch.setenv("X1_TRUTH_RAW_LOG", str(path))
    provider._log_truth_row(5, 1, {"timestamp": 9, "x": 1.5})
    provider._log_truth_row(6, 2, {"timestamp": 10, "x": 1.6})
    rows = [_json.loads(line) for line in path.read_text().splitlines()]
    assert rows == [{"notification": 1, "received_us": 5, "row": {"timestamp": 9, "x": 1.5}},
                    {"notification": 2, "received_us": 6, "row": {"timestamp": 10, "x": 1.6}}]
    monkeypatch.setenv("X1_TRUTH_RAW_LOG", str(tmp_path / "missing" / "t.jsonl"))
    provider._log_truth_row(7, 3, {})  # unwritable path never raises


@pytest.mark.parametrize('inputs', [demo.assumptions.MC_LONG_RETURN_PROFILE], indirect=True)
@pytest.mark.parametrize('reconnect_boot', [b'100:10', b'101:11'])
def test_long57_truth_idle_reconnect_keeps_process_fence(scene, monkeypatch, reconnect_boot):
    _, _, provider, _, _ = scene
    records = []
    provider._truth_record = records.append
    clock_us = 1_000_000
    sessions = 0

    def lines(attempt):
        nonlocal clock_us
        boot = b'100:10' if attempt == 1 else reconnect_boot
        yield b'X1-READY ' + boot + b'\n'
        if attempt == 1:
            yield from _truth_notification(95_536_000, 120.8, 1, boot=boot)
            assert len(provider._truth_samples) == 1
            raise TimeoutError('truth stream idle')
        assert provider._truth_samples == ()
        for i in range(1, 4):
            clock_us += 20_000
            yield from _truth_notification(95_536_000 + i * 20_000, 120.8 + i * .1, i, boot=boot)
        provider.stop.set()

    @contextmanager
    def stream(_):
        nonlocal sessions
        sessions += 1
        yield BytesIO(), lines(sessions)

    monkeypatch.setattr(adapter.time, 'monotonic_ns', lambda: clock_us * 1000)
    monkeypatch.setattr(provider, '_truth_stream', stream)
    provider._poll_truth('fake-docker', 'fake-container')
    assert sessions == 2
    assert any(row.get('event') == 'stream_idle' for row in records)
    if reconnect_boot == b'100:10':
        assert len(provider._truth_samples) == 3
        samples = [row for row in records if row['message_type'] == 'scenario_visible_truth_sample']
        assert {row['process_boot_sha256'] for row in samples} == {
            sha256(b'fake-container/100:10').hexdigest(),
        }
    else:
        assert not provider._truth_samples
        assert provider._truth_gap == 'mc_truth_boot_changed'
