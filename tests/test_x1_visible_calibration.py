"""PR2a CPU vectors; no Docker/TX and no synthetic readback is flight evidence."""
from dataclasses import replace
from fractions import Fraction

import pytest

from multidetect.autonomy.x1_mission_first import Action, Quality, _battery_bounds
from multidetect.autonomy.x1_visible_calibration import (
    BASIS, PX4_PIN, BatteryReadback, CounterCalibration, FrameStamp, PositionObservation,
    PositionTruthPair, RawBatterySample, SitlBatteryProducer, SitlIdentity,
    VerifiedSITLScope, VisibleFrameCapture, assumed_sim_distance_error,
    derive_visible_package_constants, validate_position_truth,
)
from multidetect.autonomy.x1_visible_battery import battery_from_visible_wh
from multidetect.autonomy.x1_visible_evidence import (
    RouteEnvelope, VisiblePackageConstants, evidence_from_request,
)
from multidetect.sim_teacher.x1_live_clearance import LiveContinueEvidence
from test_x1_mission_first_assumed_sim import TEMPLATE, demo, inputs  # noqa: F401
from test_x1_visible_evidence import battery_result, request


@pytest.fixture
def c1(inputs):  # noqa: F811
    kwargs, _, lowered = inputs
    package, survey, assumed = demo.load_assumed_sim(TEMPLATE, **kwargs)
    profile = demo.load_airframe_profile(demo.PROFILE)
    terrain = kwargs["site"].terrain
    evidence, missing = demo.build_live_evidence(
        package, terrain=terrain, scope_sha256=kwargs["scope"], base_mission_sha256=kwargs["base_digest"],
        surveyed_bounds=survey, corridor=lowered,
    )
    assert not missing
    evidence.update(basis=BASIS, assumed_bounds_sha256=assumed["sha256"])
    package = replace(package, document={**package.document, "x1_live_evidence": evidence})
    cap = assumed["mission_first_policy"]
    identity = SitlIdentity(cap.image_id, PX4_PIN, cap.world_sha256, "a" * 64, "b" * 64,
                            "isolated-sitl", cap.run_nonce, "boot-1", 1, 1)
    params = BatteryReadback(1, "c" * 64, 1800, 50, 6600, 4, 3.6, 4.05, True, True, True)
    stamp = FrameStamp(identity, "9000000000", 2_000_000, 9_000_000, 1, params.parameter_sha256, 0)
    position = PositionObservation(stamp, 1_500_000, 8_500_000, "px4_hrt", "iowa-dem-local-NE/AMSL",
                                   True, 3, False, 8, 1, 1, 21, (0, 0))
    scope = VerifiedSITLScope(cap, TEMPLATE.read_bytes(), demo.PROFILE.read_bytes(), identity,
                              "a" * 64, "b" * 64, params, stamp, 3, position)
    return package, profile, lowered, scope, terrain, assumed


def sample(scope, **kwargs):
    base = RawBatterySample(scope.readback, 1_500_000, 8_500_000, 1_500_000, 0, "px4_hrt",
                            1, "c" * 64, 0, "arm-1", 15.714, .002, 0, 1, 0, 1, 0,
                            True, False, True)
    return replace(base, **kwargs)


def producer(scope, *channels, **opts):
    return SitlBatteryProducer(scope.readback, "arm-1", counters=channels, **opts)


def test_constants_against_c1_table(c1):
    package, profile, lowered, scope, *_ = c1
    constants = derive_visible_package_constants(package, profile, lowered, scope)
    assert (constants.basis, constants.scope) == ("ASSUMED_SIM", "SITL-only")
    assert constants.authorized_actions == {Action.CONTINUE, Action.RETURN, Action.LAND_NOW}
    assert constants.continue_route == RouteEnvelope(180.1, 5., 224.9, 1)
    assert constants.return_route == RouteEnvelope(90., 2.25, 215., 0)
    assert constants.power_upper_factor == 1
    assert constants.transition_max_s == 20 and constants.land_now_max_s == 85
    assert constants.distance_error_m == 20.5
    assert constants.min_travel_power_w == 0 and constants.max_ground_speed_mps == 21
    assert constants.battery_capacity_wh == constants.progress_energy_error_wh == 95.04
    assert constants.battery_pct_error_points == 4 and constants.energy_reserve_wh == 19.536
    assert derive_visible_package_constants(package, profile, lowered, replace(scope, position=None)).distance_error_m is None
    no_wind = derive_visible_package_constants(package, profile, lowered, replace(scope, wind_upper_mps=None))
    assert no_wind.continue_route is no_wind.return_route is no_wind.distance_error_m is None
    assert no_wind.max_ground_speed_mps is None
    assert derive_visible_package_constants(replace(package, mode="hil"), profile, lowered, scope) == VisiblePackageConstants()
    assert derive_visible_package_constants(package, replace(profile, max_airspeed_mps=17), lowered, scope) == VisiblePackageConstants()


@pytest.mark.parametrize("change", [{"image_id": "unverified"}, {"transport": "hardware"},
                                   {"px4_revision": "unknown"}, {"model_sha256": "f" * 64},
                                   {"bridge_sha256": "f" * 64}])
def test_observed_identity_must_match(c1, change):
    package, profile, lowered, scope, *_ = c1
    readback = replace(scope.readback, **change)
    bad = replace(scope, readback=readback, frame=replace(scope.frame, identity=readback))
    assert derive_visible_package_constants(package, profile, lowered, bad) == VisiblePackageConstants()


def test_raw_nominal_500_ms_and_no_implicit_wallclock_drain(c1):
    scope = c1[3]
    p = producer(scope)
    proof = p.produce(scope.frame, scope.parameters, sample(scope))
    assert proof.quality is Quality.VERIFIED
    lo, hi = proof.b
    unrounded_lo = Fraction("95.04") * ((Fraction("15.712") - Fraction("14.4")) / Fraction("1.8") - Fraction(1, 3600))
    unrounded_hi = Fraction("95.04") * (Fraction("15.716") - Fraction("14.4")) / Fraction("1.8")
    assert Fraction(str(lo)) <= unrounded_lo <= unrounded_hi <= Fraction(str(hi))
    assert proof.b == (69.2, 69.5)
    fresh_at_500 = sample(scope, min_frame_update_us=500_000)
    earlier = producer(scope).produce(scope.frame, scope.parameters, fresh_at_500)
    assert earlier.b[1] <= hi
    for late in (replace(scope.frame, hrt_us=2_001_000), replace(scope.frame, received_us=9_001_000)):
        assert p.produce(late, scope.parameters, sample(scope)).quality is Quality.MISSING
    assert p.produce(scope.frame, scope.parameters, sample(scope, integration_us=1_499_000)).quality is Quality.MISSING


@pytest.mark.parametrize("params,frame,raw_changes", [
    ({"applied": False}, {}, {}), ({"generation": 2}, {}, {}), ({}, {"parameter_generation": 2}, {}),
    ({}, {}, {"parameter_sha256": "f" * 64}), ({}, {"fault_generation": 1}, {}),
    ({}, {}, {"timebase": "host_monotonic"}), ({}, {"timebase": "unix"}, {}),
    ({}, {}, {"source": "mavlink.battery_remaining"}), ({}, {}, {"battery_id": 1}),
    ({}, {}, {"armed": False}), ({}, {}, {"force_empty": True}),
    ({}, {}, {"continuous_to_frame": False}), ({}, {}, {"voltage_v": 15_714}),
])
def test_parameter_race_and_clock_rejection(c1, params, frame, raw_changes):
    scope = c1[3]
    assert producer(scope).produce(replace(scope.frame, **frame), replace(scope.parameters, **params),
                                  sample(scope, **raw_changes)).quality is Quality.INVALID


def test_calibrated_counters_units_intersection_and_rollback(c1):
    scope = c1[3]
    wh = CounterCalibration("independent-energy", "hJ", (79.39, 79.41), 0)
    mah = CounterCalibration("independent-charge", "mAh", (85.5, 85.5), 0, 16.2, 14.4)
    assert wh.remaining(360, 0) == (Fraction("69.39"), Fraction("69.41"))
    assert mah.remaining(1000, 0) == (Fraction("69.3"), Fraction("71.1"))
    assert replace(mah, voltage_min_v=None).remaining(1000, 0)[1] == Fraction("85.5")
    def row(count, *, sequence=1, hj=360):
        return sample(scope, sequence=sequence, counters=((wh.source, wh.unit, hj), (mah.source, mah.unit, count)))
    p = producer(scope, wh, mah)
    good = p.produce(scope.frame, scope.parameters, row(1000))
    assert good.b == (69.3, 69.5)
    assert p.produce(scope.frame, scope.parameters, row(1000)) == good  # same frozen source
    assert p.produce(scope.frame, scope.parameters, row(999, sequence=0)).reason == "out_of_order_sample"
    assert p.produce(scope.frame, scope.parameters, row(0, sequence=2)).reason == "counter_rollback"
    assert p.produce(scope.frame, scope.parameters, row(1001, sequence=3)).reason == "counter_rollback_latched"
    assert producer(scope, wh, mah).produce(scope.frame, scope.parameters, row(1000, hj=0)).reason == "counter_and_voltage_disagree"
    assert producer(scope, wh, mah).produce(scope.frame, scope.parameters, row(1000, hj=-1)).reason == "counter_unavailable_or_overflow"
    assert producer(scope, wh, mah).produce(scope.frame, scope.parameters, row(2**31)).reason == "counter_unavailable_or_overflow"
    assert producer(scope, wh, mah).produce(scope.frame, scope.parameters, sample(scope)).reason == "counter_source_mismatch"


def test_newly_applied_generation_and_platform(c1):
    scope = c1[3]
    fault = replace(scope.parameters, generation=2, drain_s=1, floor_pct=17)
    stamp = replace(scope.frame, parameter_generation=2, fault_generation=1)
    platform = sample(scope, voltage_v=14.706, parameter_generation=2, fault_generation=1,
                      min_frame_update_us=500_000)
    assert producer(scope).produce(stamp, fault, platform).quality is Quality.INVALID
    p = producer(scope, allow_battery_fault=True)
    assert p.produce(stamp, fault, platform).b == (16.1, 16.2)
    near_start = replace(platform, voltage_v=16.01, min_frame_update_us=0, sequence=2)
    left, right = p.produce(stamp, fault, near_start).b
    assert right - left > 47


@pytest.mark.parametrize("change", [{"speed_upper_mps": 21.1}, {"fix_and_sync_bound_m": 8.01},
                                   {"source_us": 1_499_000}, {"datum": "NED/ellipsoid"},
                                   {"same_estimator_and_reference": False}, {"reset": True}, {"gps_fix_type": 2}])
def test_position_gate(c1, change):
    scope = c1[3]
    assert assumed_sim_distance_error(scope.frame, replace(scope.position, **change)) is None


def test_offline_truth_validation_reports_miss_edge_and_violation(c1):
    scope = c1[3]
    pair = PositionTruthPair(scope.position, (0, 0), (8, 0), 0, scope.position.datum, "fw", 42,
                             truth_source_us=scope.position.source_us, truth_source_sha256="a" * 64)
    report = validate_position_truth([pair, replace(pair, truth_ne_m=(9, 0)), replace(pair, truth_ne_m=None),
                                      replace(pair, observation=replace(pair.observation, reset=True)),
                                      replace(pair, truth_datum="NED/ellipsoid"),
                                      replace(pair, truth_source_us=0)])
    assert report[(42, "fw")] == dict(samples=6, rejected=1, unmatched=3, violations=1, edge=1, max_residual_m=9.)


def test_same_battery_on_live_and_visible_c1_request(c1):
    package, profile, lowered, scope, terrain, assumed = c1
    p = producer(scope)
    capture = VisibleFrameCapture(scope, sample(scope))
    adapter = lambda **_: (capture, p)
    options = dict(scope=scope.capability.scope_sha256, assumed_sim=assumed, corridor=lowered)
    with pytest.raises(ValueError, match="admitted SITL"):
        LiveContinueEvidence(package, profile, terrain, lowered.steps, **options, visible_provider=adapter)
    host = LiveContinueEvidence(package, profile, terrain, lowered.steps, **options, mission_first_enabled=True,
                                visible_provider=adapter, mission_first_capability=scope.capability)
    capture_opts = dict(state=object(), now_ns=9_000_000_000, boot_ms=2_000, point=(0, 0, 383.23),
                        global_boot_ms=1_500, index=1)
    proof = host.capture_visible_proof(**capture_opts)
    live = host.mission_first_inputs(None, battery_quality=Quality.MISSING, clock_quality=Quality.VERIFIED,
                                     boot_ms=2000, visible_proof=proof)
    req = request(home=125, waypoint=125, mode="fw", results=[battery_result(0)])
    req["mission_progress"]["step_id"] = lowered.legs[0].source_step_id
    legacy = evidence_from_request(req, profile=profile, package_constants=VisiblePackageConstants())
    assert legacy[Action.CONTINUE].resources.battery.remaining_wh == 0
    req.update(wire_v=2, recovery=proof.recovery_b())
    evaluated = evidence_from_request(req, profile=profile, package_constants=proof.constants)
    costs = evaluated[Action.CONTINUE].resources
    battery, quality = _battery_bounds(costs.battery)
    live_bounds, live_quality = _battery_bounds(live.battery)
    assert live_quality is quality
    assert (live_bounds.lower, live_bounds.upper) == pytest.approx((battery.lower, battery.upper))
    assert quality is Quality.VERIFIED
    assert (battery.lower, battery.upper) == pytest.approx((69.2, 69.5))
    assert costs.demand_wh.lower is None and costs.duration_s.upper is None
    assert evaluated[Action.RETURN].resources.demand_wh.upper is None
    assert not evaluated[Action.RETURN].action_valid
    assert proof.ledger(request_key=("r", 1, "m", 3, "d"))["distance_error_m"] == 20.5
    assert host.capture_visible_proof(**{**capture_opts, "now_ns": 9_000_001_000}) is None
    assert host.capture_visible_proof(**{**capture_opts, "point": (1, 0, 383.23)}).constants.distance_error_m is None
    host.visible_provider = lambda **_: (capture, producer(scope))
    assert host.capture_visible_proof(**capture_opts).battery_proof.reason == "battery_anchor_changed"
    assert host.mission_first_inputs(None, battery_quality=Quality.VERIFIED, clock_quality=Quality.MISSING,
                                     boot_ms=None).battery.quality is Quality.MISSING
    req["recovery"] = {}
    assert evidence_from_request(req, profile=profile, package_constants=proof.constants)[Action.CONTINUE].resources.battery.quality is Quality.MISSING
    req["recovery"] = {"b": [69.5, 69.2]}
    with pytest.raises(ValueError, match=r"recovery\.b"):
        evidence_from_request(req, profile=profile, package_constants=proof.constants)
    assert _battery_bounds(battery_from_visible_wh([95., 95.1], 95.04))[0].upper == pytest.approx(95.04)
