"""Pure, opt-in ASSUMED_SIM position evidence. Never a navigation input."""

from __future__ import annotations

import math
import re
from dataclasses import asdict, dataclass, replace
from hashlib import sha256

from multidetect.autonomy.serialization import canonical_sha256
from multidetect.autonomy.x1_visible_calibration import (
    MAX_AGE_US,
    PX4_PIN,
    PX4_TRUTH_IMAGE_ID,
    TRUTH_JOIN_US,
    FrameStamp,
    PositionObservation,
    PositionTruthPair,
    SitlIdentity,
)
from multidetect.autonomy.x1_visible_calibration import (
    position_truth_residual as _chord_residual,
)
from multidetect.autonomy.x1_visible_recovery import (
    MCImmediateDescentEnvelope,
    MCRecoveryEnvelope,
    PathReadback,
)
from multidetect.target_geolocation import wgs84_forward_from_ned, wgs84_radii_of_curvature
from multidetect.terrain_dem import LocalDemGrid

DATUM = "iowa-dem-local-NE/AMSL"
TOPIC = "vehicle_local_position_groundtruth"
IMAGE_ID = PX4_TRUTH_IMAGE_ID
JOIN_US = TRUTH_JOIN_US
SITE_REFERENCE = (42.015, -93.71, 318.23)  # Pinned Iowa world WGS84/AMSL.
SIM_UNFLAGGED = "sim_publisher_unflagged"
_FLAGGED = "publisher_flagged"
_REFERENCE_HORIZONTAL_M = 1.0
_REFERENCE_VERTICAL_M = 1.0
_CONTINUITY_NOISE_M = 0.10
_CONTINUITY_ACCEL_MPS2 = 4.0
ROUND_TRIP_LIMIT_M = 0.05  # Consistency guard; measured transform error belongs in sync_error_m.
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_FLAGS = ("xy_valid", "z_valid", "xy_global", "z_global")
_COUNTERS = ("xy_reset_counter", "z_reset_counter")
_TIMES = ("timestamp", "timestamp_sample", "ref_timestamp")
_COORDS = ("x", "y", "z", "ref_lat", "ref_lon", "ref_alt")
_FIELDS = frozenset((*_FLAGS, *_COUNTERS, *_TIMES, *_COORDS))
_VELOCITY = ("vx", "vy", "vz")
_VALIDITY = ("xy_valid", "z_valid", "v_xy_valid", "v_z_valid")
_VELOCITY_COUNTERS = ("vxy_reset_counter", "vz_reset_counter")
_PARSED = _FIELDS | set((*_VALIDITY, *_VELOCITY, *_VELOCITY_COUNTERS))
_AGE = re.compile(r"(?m)^\s*timestamp: [0-9]+ \(([0-9]+\.[0-9]{6}) seconds ago\)\s*$")
_NOTIFICATION = re.compile(rf"(?m)^[ \t]*TOPIC: {TOPIC} instance 0 #([0-9]+)[ \t\r]*$")


def live_listener_batch(text, begin_us, end_us, binding, *, px4_pid, count):
    """Decode a finite listener burst, keeping each original notification hash."""
    headers = list(_NOTIFICATION.finditer(_ANSI.sub(lambda m: " " * len(m[0]), text)))
    if [int(header[1]) for header in headers] != list(range(1, count + 1)):
        raise ValueError("mc_truth_invalid_fields")
    return tuple(
        LiveTruthSample.read(
            text[header.start():headers[i + 1].start() if i + 1 < count else len(text)],
            begin_us, end_us, binding, px4_pid=px4_pid, require_header=False,
        )
        for i, header in enumerate(headers)
    )


def parse_listener(text: str, *, require_header: bool = True) -> dict:
    """Parse exactly one PX4 notification; NaNs are retained for diagnostics only."""
    lines = _ANSI.sub("", text).splitlines()
    headers = [line.strip() for line in lines if line.lstrip().startswith("TOPIC:")]
    if require_header and headers != [f"TOPIC: {TOPIC} instance 0 #1"]:
        raise ValueError("expected exactly one groundtruth instance-0 notification")
    fields = {}
    for line in lines:
        key, colon, raw = line.strip().partition(":")
        if not colon or key not in _PARSED:
            continue
        if key in fields:
            raise ValueError(f"duplicate listener field: {key}")
        match = re.fullmatch(r"\s*(\S+)(?:\s+\([^\r\n]*\))?\s*", raw)
        if match is None:
            raise ValueError(f"malformed listener field: {key}")
        value = match[1]
        if key in _FLAGS or key in _VALIDITY:
            flags = {"true": True, "false": False, "1": True, "0": False}
            if value.lower() not in flags:
                raise ValueError(f"invalid listener flag: {key}")
            fields[key] = flags[value.lower()]
        elif key in _TIMES or key in _COUNTERS or key in _VELOCITY_COUNTERS:
            if not re.fullmatch(r"[0-9]{1,20}", value) or int(value) >= 2**64:
                raise ValueError(f"invalid listener integer: {key}")
            fields[key] = int(value)
        else:
            fields[key] = float(value)
    if not fields:
        raise ValueError("no groundtruth notification fields")
    return fields


def _sha(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _real(value):
    return type(value) in (int, float) and math.isfinite(value)


def _positive_us(value):
    return type(value) is int and 0 < value < 2**64


def _vectors(values, n):
    return type(values) is tuple and len(values) == n and all(map(_real, values))


def _amsl(value):
    # Same supported altitude interval as CollectorScenario._motion_position.
    return _real(value) and -500 <= value <= 10_000


def fields_valid(fields: dict, *, check_position_flags=True) -> bool:
    return (
        fields.keys() >= _FIELDS
        and fields["xy_global"] is fields["z_global"] is True
        and (not check_position_flags or fields["xy_valid"] is fields["z_valid"] is True)
        and all(_positive_us(fields[k]) for k in _TIMES)
        and fields["ref_timestamp"] <= fields["timestamp_sample"] <= fields["timestamp"]
        and all(type(fields[k]) is int and 0 <= fields[k] <= 255 for k in _COUNTERS)
        and all(_real(fields[k]) for k in _COORDS)
        and -90 < fields["ref_lat"] < 90
        and -180 <= fields["ref_lon"] <= 180
        and _amsl(fields["ref_alt"])
        and _amsl(fields["ref_alt"] - fields["z"])
    )


def listener_age_us(text):
    """PX4 listener publication age, rounded up one µs for display precision."""
    match = _AGE.search(_ANSI.sub("", text))
    return None if match is None else int(match[1].replace(".", "")) + 1


def _site_reference_matches(row, reference):
    lat, lon, alt = reference
    # Tight local WGS-84 upper scales (m/degree) for the pinned Iowa site.
    dn = 112_000 * (row["ref_lat"] - lat)
    de = 112_000 * (row["ref_lon"] - lon)
    return (math.hypot(dn, de) <= _REFERENCE_HORIZONTAL_M
            and abs(row["ref_alt"] - alt) <= _REFERENCE_VERTICAL_M)


def sim_publisher_status(previous, current, *, reference=SITE_REFERENCE):
    """Return (acceptance, rejection) for adjacent samples of the pinned publisher."""
    rows = (previous, current)
    if any(not fields_valid(row, check_position_flags=False)
           or not all(type(row.get(k)) is bool for k in _VALIDITY)
           or not all(_real(row.get(k)) for k in _VELOCITY)
           or not all(type(row.get(k)) is int and 0 <= row[k] <= 255
                      for k in _VELOCITY_COUNTERS) for row in rows):
        return None, "mc_truth_invalid_fields"
    for key in ("timestamp", "timestamp_sample"):
        delta = current[key] - previous[key]
        if delta <= 0:
            return None, "mc_truth_hrt_not_increasing"
        if delta > MAX_AGE_US:
            return None, "mc_truth_stale"
    generation = ("ref_lat", "ref_lon", "ref_alt", "ref_timestamp", *_COUNTERS, *_VELOCITY_COUNTERS)
    if (any(previous[k] != current[k] for k in generation)
            or not _site_reference_matches(current, reference)):
        return None, "mc_truth_reference_or_reset_mismatch"
    dt = (current["timestamp_sample"] - previous["timestamp_sample"]) / 1_000_000
    tolerance = _CONTINUITY_NOISE_M + 0.5 * _CONTINUITY_ACCEL_MPS2 * dt**2
    if (any(math.hypot(*(row[k] for k in _VELOCITY)) > 21 for row in rows)
            or any(abs(current[p] - previous[p] - row[v] * dt) > tolerance
                   for p, v in zip(("x", "y", "z"), _VELOCITY, strict=True) for row in rows)):
        return None, "mc_truth_motion_inconsistent"
    flagged = all(row[k] for row in rows for k in _VALIDITY)
    return (_FLAGGED if flagged else SIM_UNFLAGGED), None


@dataclass(frozen=True, slots=True)
class LiveTruthSample:
    row: dict
    sha256: str
    host_begin_us: int
    host_end_us: int
    oldest_host_us: int
    frame_binding: tuple
    px4_pid: str | None
    stream_number: int | None = None

    @classmethod
    def read(cls, text, begin_us, end_us, binding, *, px4_pid=None, require_header=True):
        row = parse_listener(text, require_header=require_header)
        age = listener_age_us(text)
        if (age is None or not fields_valid(row, check_position_flags=False)
                or not all(_real(row.get(k)) for k in _VELOCITY)):
            raise ValueError("mc_truth_invalid_fields")
        oldest_us = begin_us - age - (row["timestamp"] - row["timestamp_sample"])
        if not 0 < oldest_us <= begin_us <= end_us or end_us - oldest_us > MAX_AGE_US:
            raise ValueError("mc_truth_stale")
        return cls(row, sha256(text.encode()).hexdigest(), begin_us, end_us, oldest_us, binding, px4_pid)

    @classmethod
    def read_stream(cls, text, begin_us, end_us, binding, *, px4_pid, number):
        clean = _ANSI.sub("", text)
        headers = [line.strip() for line in clean.splitlines() if line.lstrip().startswith("TOPIC:")]
        if headers != [f"TOPIC: {TOPIC} instance 0 #{number}"]:
            raise ValueError("mc_truth_invalid_fields")
        return replace(cls.read(text, begin_us, end_us, binding, px4_pid=px4_pid, require_header=False),
                       stream_number=number)


def dem_to_wgs84(dem: LocalDemGrid, ne: tuple[float, float]) -> tuple[float, float] | None:
    """Invert the DEM's mean-latitude local projection, not a direct geodesic."""
    try:
        if not _vectors(ne, 2) or not dem.contains_local(*ne):
            return None
        n, e = ne
        origin = dem.origin_latitude_deg
        latitude = origin
        for _ in range(8):
            m, _ = wgs84_radii_of_curvature((origin + latitude) / 2)
            latitude = origin + math.degrees(n / m)
        mean = (origin + latitude) / 2
        _, nu = wgs84_radii_of_curvature(mean)
        longitude = (
            dem.origin_longitude_deg + math.degrees(e / (nu * math.cos(math.radians(mean)))) + 180
        ) % 360 - 180
        if math.dist(ne, dem.local_from_wgs84(latitude, longitude)) <= ROUND_TRIP_LIMIT_M:
            return latitude, longitude
    except (TypeError, ValueError, OverflowError, ZeroDivisionError):
        return None
    return None


def _project(dem, ref_lat, ref_lon, ref_amsl, ned):
    n, e, down = ned
    lat, lon = wgs84_forward_from_ned(
        latitude_deg=ref_lat, longitude_deg=ref_lon, north_offset_m=n, east_offset_m=e
    )
    ne = dem.local_from_wgs84(lat, lon)
    alt = ref_amsl - down
    if (
        not _amsl(ref_amsl)
        or not _amsl(alt)
        or not dem.contains_local(*ne)
        or dem_to_wgs84(dem, ne) is None
    ):
        raise ValueError("truth outside DEM/AMSL domain or round-trip guard")
    return (*ne, alt)


def ned_to_dem(
    dem: LocalDemGrid,
    ned: tuple[float, float, float],
    *,
    ref_lat: float,
    ref_lon: float,
    ref_alt: float,
    altitude_datum: str,
) -> tuple[float, float, float] | None:
    """NED relative to its own origin; no implicit AMSL/ellipsoid conversion."""
    try:
        if (
            altitude_datum != "AMSL"
            or not _vectors(ned, 3)
            or not all(map(_real, (ref_lat, ref_lon, ref_alt)))
        ):
            return None
        return _project(dem, ref_lat, ref_lon, ref_alt, ned)
    except (TypeError, ValueError, OverflowError):
        return None


def enu_to_dem(
    dem: LocalDemGrid,
    enu: tuple[float, float, float],
    *,
    world_yaw_deg: float,
    ref_lat: float,
    ref_lon: float,
    ref_alt: float,
    altitude_datum: str,
) -> tuple[float, float, float] | None:
    """Geometry only, not an HRT join. Yaw is CCW from geographic east about +up."""
    try:
        if not _vectors(enu, 3) or not _real(world_yaw_deg) or abs(world_yaw_deg) > 360:
            return None
        x, y, up = enu
        yaw = math.radians(world_yaw_deg)
        sine, cosine = math.sin(yaw), math.cos(yaw)
        return ned_to_dem(
            dem,
            (sine * x + cosine * y, cosine * x - sine * y, -up),
            ref_lat=ref_lat,
            ref_lon=ref_lon,
            ref_alt=ref_alt,
            altitude_datum=altitude_datum,
        )
    except (TypeError, ValueError, OverflowError):
        return None


@dataclass(frozen=True, slots=True)
class TruthCapture:
    frame: FrameStamp  # Collector association, not inferred from the listener text.
    text: str
    raw_sha256: str
    host_begin_us: int
    host_end_us: int
    topic: str
    instance: int
    timebase: str


@dataclass(frozen=True, slots=True)
class TruthScope:
    """Independent trusted pins; do not construct these from an unverified capture.

    The caller must verify timestamp_sample and ref_alt semantics on this image
    before using this collector, and supply the audited sync/transform bound.
    """

    identity: SitlIdentity
    dem_sha256: str
    altitude_datum: str
    sync_error_m: float
    phase: str
    seed: int
    source_hrt_verified: bool = False
    reference_verified: bool = False  # Includes world zero, yaw and AMSL semantics.
    site_reference: tuple[float, float, float] | None = None


@dataclass(frozen=True, slots=True)
class TruthEvidence:
    pair: PositionTruthPair
    residual_m: float
    truth_ne_amsl: tuple[float, float, float]
    manifest: dict


def _capture_fields(capture, expected, *, site_reference=None):
    if not isinstance(capture, TruthCapture):
        return None
    frame = capture.frame
    if (
        frame.identity != expected
        or not frame.frame_id
        or capture.topic != TOPIC
        or type(capture.instance) is not int
        or capture.instance != 0
        or capture.timebase != "px4_hrt"
        or frame.timebase != capture.timebase
        or not _positive_us(frame.hrt_us)
        or not _positive_us(frame.received_us)
        or not _positive_us(capture.host_begin_us)
        or not _positive_us(capture.host_end_us)
        or not 0 <= capture.host_end_us - capture.host_begin_us <= MAX_AGE_US
        or not 0 <= frame.received_us - capture.host_begin_us <= MAX_AGE_US
        or not _sha(capture.raw_sha256)
        or sha256(capture.text.encode("utf-8")).hexdigest() != capture.raw_sha256
    ):
        return None
    row = parse_listener(capture.text)
    if (
        not fields_valid(row, check_position_flags=site_reference is None)
        or (site_reference is not None and (
            (age := listener_age_us(capture.text)) is None
            or frame.received_us - capture.host_begin_us + age
            + row["timestamp"] - row["timestamp_sample"] > MAX_AGE_US
        ))
        or frame.age(
            source_us=row["timestamp_sample"],
            received_us=capture.host_end_us,
            timebase=capture.timebase,
        )
        is None
        or frame.age(
            source_us=row["timestamp"], received_us=capture.host_end_us, timebase=capture.timebase
        )
        is None
    ):
        return None
    return row


def collect_position_truth(
    position: PositionObservation,
    path: PathReadback,
    *,
    previous: TruthCapture,
    current: TruthCapture,
    scope: TruthScope,
    dem: LocalDemGrid,
) -> TruthEvidence | None:
    """Join two adjacent, same-generation captures; return only admissible evidence."""
    try:
        f, p, expected = position.frame, previous.frame, scope.identity
        if (
            expected.image_id != IMAGE_ID
            or expected.px4_revision != PX4_PIN
            or expected.transport != "isolated-sitl"
            or not expected.boot
            or not expected.session
            or not all(
                map(
                    _sha,
                    (
                        expected.world_sha256,
                        expected.model_sha256,
                        expected.bridge_sha256,
                        scope.dem_sha256,
                        f.parameter_sha256,
                    ),
                )
            )
            or scope.dem_sha256 != dem.source_sha256
            or scope.altitude_datum != "AMSL"
            or scope.source_hrt_verified is not True
            or scope.reference_verified is not True
            or type(scope.phase) is not str
            or not scope.phase.strip()
            or type(scope.seed) is not int
            or scope.seed < 0
            or not _real(scope.sync_error_m)
            or scope.sync_error_m < 0
            or current.frame != f
            or path.frame != f
            or p.frame_id == f.frame_id
            or not all(
                type(x) is int and x >= 0
                for x in (
                    f.parameter_generation,
                    f.fault_generation,
                    p.parameter_generation,
                    p.fault_generation,
                )
            )
            or (p.parameter_generation, p.parameter_sha256, p.fault_generation)
            != (f.parameter_generation, f.parameter_sha256, f.fault_generation)
            or not 0 < f.hrt_us - p.hrt_us <= MAX_AGE_US
            or not 0 < f.received_us - p.received_us <= MAX_AGE_US
            or not 0 <= current.host_begin_us - previous.host_end_us <= MAX_AGE_US
            or position.datum != DATUM
            or position.same_estimator_and_reference is not True
            or position.reset is not False
            or type(position.gps_fix_type) is not int
            or position.gps_fix_type < 3
            or not _positive_us(position.source_us)
            or not _positive_us(position.received_us)
            or position.source_us != path.source_us
            or position.received_us != path.received_us
            or position.timebase != path.timebase
            or not _sha(path.source_sha256)
            or f.age(
                source_us=position.source_us,
                received_us=position.received_us,
                timebase=position.timebase,
            )
            is None
            or not _vectors(position.fix_ne_m, 2)
            or not _vectors(path.point_ne_amsl, 3)
            or position.fix_ne_m != path.point_ne_amsl[:2]
            or not _amsl(path.point_ne_amsl[2])
            or not dem.contains_local(*position.fix_ne_m)
            or not _real(position.fix_and_sync_bound_m)
            or position.fix_and_sync_bound_m < 0
            or not _real(position.speed_upper_mps)
            or position.speed_upper_mps < 0
        ):
            return None
        old = _capture_fields(previous, expected, site_reference=scope.site_reference)
        row = _capture_fields(current, expected, site_reference=scope.site_reference)
        if (
            old is None
            or row is None
            or any(
                old[k] != row[k]
                for k in ("ref_lat", "ref_lon", "ref_alt", "ref_timestamp", *_COUNTERS)
            )
            or any(not 0 < row[k] - old[k] <= MAX_AGE_US for k in ("timestamp", "timestamp_sample"))
            or abs(row["timestamp_sample"] - position.source_us) > JOIN_US
        ):
            return None
        status = _FLAGGED
        if scope.site_reference is not None:
            if scope.site_reference != SITE_REFERENCE:
                return None
            status, _ = sim_publisher_status(old, row, reference=scope.site_reference)
            if status is None:
                return None
        point = ned_to_dem(
            dem,
            tuple(row[k] for k in ("x", "y", "z")),
            ref_lat=row["ref_lat"],
            ref_lon=row["ref_lon"],
            ref_alt=row["ref_alt"],
            altitude_datum=scope.altitude_datum,
        )
        if point is None:
            return None
        manifest = {
            "schema": "x1-position-truth/v1",
            "basis": "ASSUMED_SIM",
            "publisher_status": status,
            "datum": DATUM,
            "scope": asdict(scope),
            "projection": "wgs84_forward_from_ned/LocalDemGrid.local_from_wgs84",
            "round_trip_limit_m": ROUND_TRIP_LIMIT_M,
            "dem_origin_wgs84_amsl": [
                dem.origin_latitude_deg,
                dem.origin_longitude_deg,
                dem.origin_elevation_m,
            ],
            "dem_bounds_ne_m": [
                dem.north_origin_m,
                dem.north_max_m,
                dem.east_origin_m,
                dem.east_max_m,
            ],
            "truth_ne_amsl": list(point),
            "current": asdict(current),
            "previous": asdict(previous),
            "fields": row,
            "estimate": {**asdict(position), "fix_ne_m": list(position.fix_ne_m)},
            "path_sha256": path.source_sha256,
        }
        pair = PositionTruthPair(
            position,
            position.fix_ne_m,
            point[:2],
            scope.sync_error_m,
            DATUM,
            scope.phase,
            scope.seed,
            row["timestamp_sample"],
            canonical_sha256(manifest),
            status,
        )
        residual = _chord_residual(pair)
        if not _real(residual) or not 0 <= residual <= position.fix_and_sync_bound_m:
            return None
        return TruthEvidence(pair, residual, point, manifest)
    except (AttributeError, TypeError, ValueError, KeyError, OverflowError):
        return None


def live_position_truth(position, path, previous, current, *, dem, seed, diagnostics=None):
    """Join the latest background pair to an unchanged estimate and path."""
    frame = position.frame
    identity = frame.identity
    binding = (identity, frame.parameter_generation, frame.parameter_sha256, frame.fault_generation)
    if (identity.image_id != IMAGE_ID or identity.px4_revision != PX4_PIN
            or identity.transport != "isolated-sitl" or not identity.boot or not identity.session
            or previous.frame_binding != binding or current.frame_binding != binding
            or not current.px4_pid or previous.px4_pid != current.px4_pid):
        return None, "mc_truth_scope_mismatch"
    if (path.frame != frame or (path.source_us, path.received_us, path.timebase)
            != (position.source_us, position.received_us, position.timebase)
            or position.datum != DATUM or position.fix_ne_m != path.point_ne_amsl[:2]
            or position.same_estimator_and_reference is not True or position.reset is not False
            or type(position.gps_fix_type) is not int or position.gps_fix_type < 3
            or not _vectors(position.fix_ne_m, 2) or not _sha(path.source_sha256)
            or not _sha(dem.source_sha256)
            or not _site_reference_matches(dict(ref_lat=dem.origin_latitude_deg,
                                                ref_lon=dem.origin_longitude_deg,
                                                ref_alt=dem.origin_elevation_m), SITE_REFERENCE)):
        return None, "mc_truth_scope_mismatch"
    # Archived bursts share one host interval. A streaming window shares
    # only the start, so its next numbered notification needs a later commit.
    streamed = previous.stream_number is not None and current.stream_number is not None
    same_window = previous.host_begin_us == current.host_begin_us
    same_burst = (not streamed and same_window and previous.host_end_us == current.host_end_us)
    if ((streamed and same_window and current.stream_number != previous.stream_number + 1)
            or (not same_burst and not 0 < current.host_end_us - previous.host_end_us <= MAX_AGE_US)
            or (not same_burst and not (streamed and same_window)
                and not 0 <= current.host_begin_us - previous.host_end_us <= MAX_AGE_US)
            or not 0 <= frame.received_us - current.host_end_us
            or frame.received_us - current.oldest_host_us > MAX_AGE_US):
        return None, "mc_truth_stale"
    status, reason = sim_publisher_status(previous.row, current.row)
    if reason is not None:
        return None, reason
    row = current.row
    estimate_current = frame.age(source_us=position.source_us, received_us=position.received_us,
                                 timebase=position.timebase) is not None
    publish_current = -JOIN_US <= frame.hrt_us - row["timestamp"] <= MAX_AGE_US
    sample_aligned = abs(row["timestamp_sample"] - position.source_us) <= JOIN_US
    if not (estimate_current and publish_current and sample_aligned):
        if diagnostics is not None:
            diagnostics["clock_rejections"] = [reason for ok, reason in (
                (estimate_current, "estimate_outside_frame_age"),
                (publish_current, "truth_publication_outside_frame_hrt"),
                (sample_aligned, "truth_estimate_hrt_delta_exceeded"),
            ) if not ok]
        return None, "mc_position_truth_join_invalid"
    point = ned_to_dem(dem, tuple(row[k] for k in ("x", "y", "z")), ref_lat=row["ref_lat"],
                       ref_lon=row["ref_lon"], ref_alt=row["ref_alt"], altitude_datum="AMSL")
    if point is None:
        return None, "mc_truth_projection_invalid"
    # Covers site reference tolerance and horizontal projection/round-trip allowance.
    sync_error_m = 1.0 + ROUND_TRIP_LIMIT_M
    manifest = {
        "schema": "x1-position-truth/v2", "basis": "ASSUMED_SIM", "publisher_status": status,
        "datum": DATUM, "site_reference_wgs84_amsl": SITE_REFERENCE,
        "reference_tolerance_m": [_REFERENCE_HORIZONTAL_M, _REFERENCE_VERTICAL_M],
        "continuity_noise_m": _CONTINUITY_NOISE_M, "continuity_accel_mps2": _CONTINUITY_ACCEL_MPS2,
        "host_max_age_us": MAX_AGE_US, "join_max_us": JOIN_US, "seed": seed,
        "sync_error_m": sync_error_m, "dem_sha256": dem.source_sha256,
        "estimate": asdict(position), "path_sha256": path.source_sha256,
        "previous": _live_sample_manifest(previous), "current": _live_sample_manifest(current),
        "truth_ne_amsl": point,
    }
    pair = PositionTruthPair(position, position.fix_ne_m, point[:2], sync_error_m, DATUM,
                             "mc", seed, row["timestamp_sample"], canonical_sha256(manifest), status)
    residual = _chord_residual(pair)
    if residual is None:
        if diagnostics is not None:
            diagnostics["clock_rejections"] = ["truth_pair_residual_unverifiable"]
        return None, "mc_position_truth_join_invalid"
    return TruthEvidence(pair, residual, point, manifest), None


def _live_sample_manifest(sample):
    return {"raw_sha256": sample.sha256, "fields": sample.row,
            "host_begin_us": sample.host_begin_us, "received_us": sample.host_end_us,
            "oldest_host_us": sample.oldest_host_us, "px4_process_identity": sample.px4_pid,
            **({"stream_notification": sample.stream_number} if sample.stream_number is not None else {})}


def position_truth_residual(
    pair: PositionTruthPair,
    *,
    position: PositionObservation,
    path: PathReadback,
    previous: TruthCapture,
    current: TruthCapture,
    scope: TruthScope,
    dem: LocalDemGrid,
) -> float | None:
    """Strict live-side check: rederive the pair and verify its full binding and SHA."""
    try:
        if (
            not isinstance(pair, PositionTruthPair)
            or not _vectors(pair.fix_ne_m, 2)
            or not _vectors(pair.truth_ne_m, 2)
            or not _real(pair.sync_error_m)
            or not _positive_us(pair.truth_source_us)
            or type(pair.seed) is not int
            or canonical_sha256(asdict(pair.observation)) != canonical_sha256(asdict(position))
        ):
            return None
        evidence = collect_position_truth(
            position, path, previous=previous, current=current, scope=scope, dem=dem
        )
        return evidence.residual_m if evidence is not None and evidence.pair == pair else None
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


def make_mc_bounds_readback(
    *, previous: TruthCapture, current: TruthCapture, scope: TruthScope, dem: LocalDemGrid
):
    """Build a pure, single-frame §3.4 callback; no power envelopes in PR-1."""

    def mc_bounds_readback(
        position: PositionObservation, path: PathReadback
    ) -> tuple[
        PositionTruthPair | None,
        MCRecoveryEnvelope | None,
        MCImmediateDescentEnvelope | None,
    ]:
        evidence = collect_position_truth(
            position, path, previous=previous, current=current, scope=scope, dem=dem
        )
        return evidence.pair if evidence else None, None, None

    return mc_bounds_readback
