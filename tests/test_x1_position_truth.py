from dataclasses import replace
from hashlib import sha256
from math import isnan

import pytest

from multidetect.autonomy.serialization import canonical_sha256
from multidetect.autonomy.x1_visible_calibration import (
    PX4_PIN,
    FrameStamp,
    PositionObservation,
    SitlIdentity,
)
from multidetect.autonomy.x1_visible_recovery import PathReadback
from multidetect.sim_teacher import x1_position_truth as truth
from multidetect.target_geolocation import wgs84_forward_from_ned
from multidetect.terrain_dem import LocalDemGrid


def _text(sample, *, publish=None, **overrides):
    fields = dict(
        timestamp=publish if publish is not None else sample + 2_000,
        timestamp_sample=sample,
        ref_timestamp=300_000,
        ref_lat=42.0001,
        ref_lon=-93.0001,
        ref_alt=300.0,
        xy_valid="True",
        z_valid="True",
        xy_global="True",
        z_global="True",
        x=12.0,
        y=24.0,
        z=-40.0,
        xy_reset_counter=0,
        z_reset_counter=0,
    )
    fields.update(overrides)
    return f"TOPIC: {truth.TOPIC} instance 0 #1\n" + "\n".join(
        f"{k}: {v}" for k, v in fields.items()
    )


def _capture(frame, sample, **overrides):
    text = _text(sample, **overrides)
    return truth.TruthCapture(
        frame,
        text,
        sha256(text.encode()).hexdigest(),
        frame.received_us - 20_000,
        frame.received_us - 10_000,
        truth.TOPIC,
        0,
        "px4_hrt",
    )


@pytest.fixture
def sample():
    dem = LocalDemGrid(
        "iowa", 42, -93, 300, -3000, -3000, 6000, 6000, ((300, 300), (300, 300)), 1, 0.01, "a" * 64
    )
    identity = SitlIdentity(
        truth.IMAGE_ID,
        PX4_PIN,
        "b" * 64,
        "c" * 64,
        "d" * 64,
        "isolated-sitl",
        "test-run",
        "container/start/pid",
        1,
        1,
    )
    frame = FrameStamp(identity, "now", 1_060_000, 900_100_000, 0, "e" * 64, 0)
    previous = _capture(
        replace(frame, frame_id="prior", hrt_us=1_000_000, received_us=900_040_000), 990_000
    )
    current = _capture(frame, 1_030_000)
    fixed_ne = truth.ned_to_dem(
        dem,
        (12.0, 24.0, -40.0),
        ref_lat=42.0001,
        ref_lon=-93.0001,
        ref_alt=300.0,
        altitude_datum="AMSL",
    )[:2]
    fix = (fixed_ne[0] + 1.00001, fixed_ne[1])
    position = PositionObservation(
        frame,
        1_020_000,
        900_090_000,
        "px4_hrt",
        truth.DATUM,
        True,
        3,
        False,
        8.0,
        1.0,
        1.0,
        20.0,
        fix,
    )
    path = PathReadback(
        frame,
        position.source_us,
        position.received_us,
        "px4_hrt",
        "9" * 64,
        (4, 3),
        (*fix, 340.0),
        1.0,
        20.0,
    )
    scope = truth.TruthScope(
        identity,
        dem.source_sha256,
        "AMSL",
        0.25,
        "hover",
        7,
        source_hrt_verified=True,
        reference_verified=True,
    )
    return dict(
        position=position, path=path, previous=previous, current=current, scope=scope, dem=dem
    )


def test_truth_and_residual(sample):
    evidence = truth.collect_position_truth(**sample)
    assert evidence.residual_m == pytest.approx(1.451)  # 1.001 ceil-mm + 0.25 + 20 m/s * 10 ms
    assert evidence.truth_ne_amsl[2] == 340.0
    pair = evidence.pair
    assert pair.observation == sample["position"] and pair.fix_ne_m == sample["position"].fix_ne_m
    assert pair.truth_source_sha256 == canonical_sha256(evidence.manifest)
    assert truth.position_truth_residual(pair, **sample) == evidence.residual_m
    assert (
        truth.position_truth_residual(replace(pair, truth_source_sha256="0" * 64), **sample) is None
    )
    assert truth.position_truth_residual(replace(pair, truth_datum="ellipsoid"), **sample) is None
    assert truth.position_truth_residual(replace(pair, fix_ne_m=(0, 0)), **sample) is None
    assert (
        truth.position_truth_residual(replace(pair, truth_ne_m=(float("nan"), 0)), **sample) is None
    )
    assert (
        truth.position_truth_residual(
            replace(pair, observation=replace(pair.observation, reset=0)), **sample
        )
        is None
    )
    callback = truth.make_mc_bounds_readback(
        **{k: v for k, v in sample.items() if k not in {"position", "path"}}
    )
    assert callback(sample["position"], sample["path"]) == (pair, None, None)
    assert callback(replace(sample["position"], datum="other"), sample["path"]) == (
        None,
        None,
        None,
    )


def test_ned_wgs84_dem_roundtrip_and_enu_yaw(sample):
    dem = sample["dem"]
    origin = dict(ref_lat=42.0001, ref_lon=-93.0001, ref_alt=300.0, altitude_datum="AMSL")
    ref = dem.local_from_wgs84(origin["ref_lat"], origin["ref_lon"])
    n, e, altitude = truth.ned_to_dem(dem, (2150.0, 1775.0, -12.0), **origin)
    assert n - ref[0] == pytest.approx(2150, abs=1)
    assert e - ref[1] == pytest.approx(1775, abs=1)
    assert altitude == 312
    wgs84 = wgs84_forward_from_ned(
        latitude_deg=origin["ref_lat"],
        longitude_deg=origin["ref_lon"],
        north_offset_m=2150,
        east_offset_m=1775,
    )
    assert truth.dem_to_wgs84(dem, (n, e)) == pytest.approx(wgs84, abs=1e-9, rel=0)
    for yaw, ned in [
        (0.0, (5.0, 20.0, -12.0)),
        (90.0, (20.0, -5.0, -12.0)),
        (-90.0, (-20.0, 5.0, -12.0)),
    ]:
        assert truth.enu_to_dem(
            dem, (20.0, 5.0, 12.0), world_yaw_deg=yaw, **origin
        ) == pytest.approx(truth.ned_to_dem(dem, ned, **origin), abs=1e-8, rel=0)
    assert truth.enu_to_dem(dem, (20.0, 5.0, 12.0), world_yaw_deg=None, **origin) is None
    assert truth.ned_to_dem(dem, (5_000.0, 0.0, 0.0), **origin) is None
    assert truth.dem_to_wgs84(dem, (0.0, 5_000.0)) is None
    for datum in ("relative-home", "ellipsoid", "world-z", None):
        assert (
            truth.ned_to_dem(dem, (20.0, 0.0, -12.0), **{**origin, "altitude_datum": datum}) is None
        )


@pytest.mark.parametrize(
    "overrides",
    [
        dict(xy_valid="False"),
        dict(z_valid="False"),
        dict(xy_global="0"),
        dict(z_global="0"),
        dict(ref_timestamp=0),
        dict(ref_timestamp=300_001),
        dict(ref_lat="nan"),
        dict(ref_alt=301),
        dict(x="nan"),
        dict(y="inf"),
        dict(xy_reset_counter=1),
        dict(z_reset_counter=1),
        dict(xy_reset_counter=256),
        dict(ref_lon=-93.0002),
        dict(publish=1_020_000),
    ],
)
def test_invalid_ref_flags_resets_nan(sample, overrides):
    sample["current"] = _capture(sample["current"].frame, 1_030_000, **overrides)
    assert truth.collect_position_truth(**sample) is None


@pytest.mark.parametrize(
    "bad",
    [
        "source_host",
        "receive_hrt",
        "timebase",
        "stale_truth_host",
        "stale_fix_hrt",
        "stale_truth_hrt",
        "join",
        "opaque_fix",
        "nonmatching_fix",
        "fix_reset",
        "bound_exceeded",
        "stalled",
        "source_backwards",
        "publish_stalled",
        "reference_datum",
        "dem_sha",
        "raw_sha",
        "world_sha",
        "model_sha",
        "boot",
        "image",
        "revision",
        "frame",
        "path_frame",
        "parameter_generation",
        "fault_generation",
    ],
)
def test_fail_closed(sample, bad):
    p, path, cur, prev, s = (
        sample[k] for k in ("position", "path", "current", "previous", "scope")
    )
    if bad == "source_host":
        p = replace(p, source_us=p.received_us)
        path = replace(path, source_us=p.source_us)
    elif bad == "receive_hrt":
        p = replace(p, received_us=p.source_us)
        path = replace(path, received_us=p.received_us)
    elif bad == "timebase":
        cur = replace(cur, timebase="host_monotonic")
    elif bad == "stale_truth_host":
        cur = replace(
            cur,
            host_begin_us=cur.frame.received_us - 510_000,
            host_end_us=cur.frame.received_us - 500_001,
        )
    elif bad == "stale_fix_hrt":
        p = replace(p, source_us=p.frame.hrt_us - 500_001)
        path = replace(path, source_us=p.source_us)
    elif bad == "stale_truth_hrt":
        cur = _capture(cur.frame, 550_000)
    elif bad == "join":
        p = replace(p, source_us=979_999)
        path = replace(path, source_us=p.source_us)
    elif bad == "opaque_fix":
        p = replace(p, fix_ne_m=None)
    elif bad == "nonmatching_fix":
        p = replace(p, fix_ne_m=(1, 2))
    elif bad == "fix_reset":
        p = replace(p, reset=True)
    elif bad == "bound_exceeded":
        p = replace(p, fix_and_sync_bound_m=1.4)
    elif bad in {"stalled", "source_backwards", "publish_stalled"}:
        cur = _capture(
            cur.frame,
            {"stalled": 990_000, "source_backwards": 989_999, "publish_stalled": 991_999}[bad],
            publish=992_000 if bad == "publish_stalled" else None,
        )
    elif bad == "reference_datum":
        s = replace(s, altitude_datum="relative-home")
    elif bad == "dem_sha":
        s = replace(s, dem_sha256="0" * 64)
    elif bad == "raw_sha":
        cur = replace(cur, raw_sha256="0" * 64)
    elif bad in {"boot", "image", "revision", "world_sha", "model_sha"}:
        key, val = {
            "boot": ("boot", "other"),
            "image": ("image_id", "sha256:" + "2" * 64),
            "revision": ("px4_revision", "3" * 40),
            "world_sha": ("world_sha256", "4" * 64),
            "model_sha": ("model_sha256", "5" * 64),
        }[bad]
        prev = replace(prev, frame=replace(prev.frame, identity=replace(s.identity, **{key: val})))
    elif bad == "frame":
        cur = replace(cur, frame=replace(cur.frame, frame_id="other"))
    elif bad == "path_frame":
        path = replace(path, frame=replace(path.frame, frame_id="other"))
    else:
        prev = replace(prev, frame=replace(prev.frame, **{bad: 1}))
    assert (
        truth.collect_position_truth(
            **{**sample, "position": p, "path": path, "scope": s, "current": cur, "previous": prev}
        )
        is None
    )


def test_inclusive_join_limit(sample):
    p = replace(sample["position"], source_us=980_000)
    path = replace(sample["path"], source_us=p.source_us)
    evidence = truth.collect_position_truth(**{**sample, "position": p, "path": path})
    assert evidence.residual_m == pytest.approx(2.251)


def test_parser_annotation_duplicates_and_non_finite():
    row = truth.parse_listener(
        "\x1b[32mtimestamp: 400000 (0.001 seconds ago)\x1b[0m\nref_lat: nan", require_header=False
    )
    assert row["timestamp"] == 400_000 and isnan(row["ref_lat"])
    with pytest.raises(ValueError, match="duplicate"):
        truth.parse_listener("timestamp: 1\ntimestamp: 2", require_header=False)


def test_capture_wrong_topic_and_unverified_scope(sample):
    cur = sample["current"]
    other = cur.text.replace(truth.TOPIC, "vehicle_local_position")
    assert (
        truth.collect_position_truth(
            **{
                **sample,
                "current": replace(cur, text=other, raw_sha256=sha256(other.encode()).hexdigest()),
            }
        )
        is None
    )
    for flag in ("source_hrt_verified", "reference_verified"):
        assert (
            truth.collect_position_truth(
                **{**sample, "scope": replace(sample["scope"], **{flag: False})}
            )
            is None
        )


def test_hard_age_boundary_is_inclusive_and_independent(sample):
    p, path, cur, prev = (sample[k] for k in ("position", "path", "current", "previous"))
    time = p.frame.hrt_us - truth.MAX_AGE_US
    kwargs = {
        **sample,
        "position": replace(p, source_us=time),
        "path": replace(path, source_us=time),
        "current": _capture(cur.frame, time),
        "previous": _capture(prev.frame, time - 5_000),
    }
    assert truth.collect_position_truth(**kwargs) is not None
    assert (
        truth.collect_position_truth(**{**kwargs, "current": _capture(cur.frame, time - 1)}) is None
    )


@pytest.mark.parametrize(
    "defect, expected_reason",
    [(None, None), ("motion", "mc_truth_motion_inconsistent"),
     ("backwards", "mc_truth_hrt_not_increasing"), ("stalled", "mc_truth_hrt_not_increasing"),
     ("stale", "mc_truth_stale"), ("reference", "mc_truth_reference_or_reset_mismatch"),
     ("join", "mc_position_truth_join_invalid"), ("boot", "mc_truth_scope_mismatch"),
     ("hardware", "mc_truth_scope_mismatch")],
)
def test_probe_listener_to_live_pair(sample, defect, expected_reason):
    from test_x1_truth_probe import flight_sample

    dem = replace(sample["dem"], origin_latitude_deg=42.015, origin_longitude_deg=-93.71,
                  origin_elevation_m=318.23, elevations_m=((318.23, 318.23), (318.23, 318.23)))
    position, path = sample["position"], sample["path"]
    frame = replace(position.frame, hrt_us=95_890_000, received_us=2_000_000)
    if defect == "stale":
        frame = replace(frame, received_us=frame.received_us + 500_000)
    if defect == "hardware":
        frame = replace(frame, identity=replace(frame.identity, transport="serial"))
    position = replace(position, frame=frame, source_us=95_870_000 if defect != "join" else 95_825_000,
                       received_us=frame.received_us - 5_000, fix_ne_m=(124., 0.1))
    path = replace(path, frame=frame, source_us=position.source_us, received_us=position.received_us,
                   point_ne_amsl=(*position.fix_ne_m, 403.0))
    binding = (frame.identity, frame.parameter_generation, frame.parameter_sha256, frame.fault_generation)
    alt = 338.63864 if defect == "reference" else 318.63864
    old = truth.LiveTruthSample.read(flight_sample(95_536_000, 120.79459, ref_alt=alt),
                                    1_550_000, 1_650_000, binding, px4_pid="100")
    hrt = {"backwards": 95_535_000, "stalled": 95_536_000}.get(defect, 95_876_000)
    new = truth.LiveTruthSample.read(flight_sample(hrt, 143.24488 if defect == "motion" else 123.24488,
                                                  y=0.08366, z=-84.50869, ref_alt=alt),
                                    1_890_000, 1_990_000, binding,
                                    px4_pid="200" if defect == "boot" else "100")
    evidence, reason = truth.live_position_truth(position, path, old, new, dem=dem, seed=91000)
    assert reason == expected_reason
    if reason is not None:
        assert evidence is None
    else:
        assert evidence.pair.publisher_status == "sim_publisher_unflagged"
        assert evidence.pair.truth_source_sha256 == canonical_sha256(evidence.manifest)
        assert evidence.pair.observation is position and evidence.truth_ne_amsl[2] == pytest.approx(403.14733)
        assert 1.0 < evidence.residual_m < 3.0
