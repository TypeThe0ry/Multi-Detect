"""Upper discharge counters for the owned X1 57% return simulation scopes only."""
from __future__ import annotations

import json
import re
from collections import deque
from dataclasses import dataclass
from hashlib import sha256
from math import ceil, exp, inf, nextafter, sqrt
from pathlib import Path

from multidetect.autonomy.serialization import strict_json_loads
from multidetect.autonomy.x1_sitl_policy import MC_LONG_RETURN_PROFILE
from .x1_motor_electrical import (
    GAZEBO_MOMENT_CONSTANT, GAZEBO_MOTOR_CONSTANT, SWEEP_BASIS,
    MotorElectricalParams, PackParams, bus_state_from_speeds,
)

BASIS = "ASSUMED_SIM"
SCHEMA = "x1.sitl-electrical-counter.v1"
REVIEW_SCHEMA = "x1.sitl-electrical-counter-review.v1"
SCHEMA_V2 = "x1.sitl-electrical-counter.v2"
REVIEW_SCHEMA_V2 = "x1.sitl-electrical-counter-review.v2"
SAME_TICK_RULE = "same-hrt-bounded-per-motor-max-v2"
ENV = "FL17_ELECTRICAL_BOUNDS"
STEP_US = 4000
SAME_TICK_MAX_DELTA_RAD_S = 8
# Measured esc_status publication in the X1 SITL image (12-05 flight, 5856 samples): 12 ms 71%, 16 ms 11%, 8 ms 9%; the
# poll-to-poll gaps are ~210 ms. A normal step is 0 < dt <= STEP_MAX_US (ASSUMED_SIM: no command spike inside it).
STEP_MAX_US = 20_000
CADENCE_EVIDENCE_SHA256 = "571d3aa324e6c4a82f2e6cf4dc781361015ed8c96fece1cf029e72500ca482b2"  # raw ESC bursts the 20 ms assumption was measured on
DT_BUCKET_EDGES_US = (3_000, 5_000, 10_000, 100_000)
MAX_AGE_US = 500_000
MAX_SPEED = 1100
AUX_W = 100
MIN_V, MAX_V = 14.4, 16.2
RESISTANCE_OHM = 0.06
# Gazebo multicopter motor model, first-order response. After a command drop the real speed decays no faster than
# tau_down, so a per-motor real-speed upper bound is tracked across samples. A command spike inside a sampling gap can
# raise the real speed by at most the up-lag response toward the command ceiling; longer gaps keep the full ceiling.
MOTOR_TAU_UP_US = 12_500
MOTOR_TAU_DOWN_US = 25_000
GAP_LAG_MAX_US = 100_000
MAX_BURST_SAMPLES = 48
# REPORT-motor-assumed.md: same demand point as the 699.6 W FW P95.
PACK = PackParams(empty_cell_v=3.6, full_cell_v=4.05)
DEMAND = MotorElectricalParams(kv_rpm_per_v=880, rm_ohm=.15, i0_a=1, esc_eff=.9,
                               pack_internal_resistance_ohm=0, pack_max_discharge_c=20, pack=PACK)


def manifest(*, template_sha256, scope_sha256, schedule_sha256, image_id,
             profile_id=MC_LONG_RETURN_PROFILE, counter_rule=None):
    if counter_rule not in (None, SAME_TICK_RULE):
        raise ValueError("unknown electrical counter rule")
    doc = {
        "schema": SCHEMA, "basis": BASIS, "scope": "SITL-only",
        "profile_id": profile_id, "template_sha256": template_sha256,
        "scope_sha256": scope_sha256, "schedule_sha256": schedule_sha256, "image_id": image_id,
        "model": {
            "basis": SWEEP_BASIS, "source": "REPORT-motor-assumed.md / PR #126 (699.6 W demand P95)",
            "kv_rpm_per_v": DEMAND.kv_rpm_per_v, "rm_ohm": DEMAND.rm_ohm, "i0_a": DEMAND.i0_a,
            "esc_eff": DEMAND.esc_eff, "pack_internal_resistance_ohm": RESISTANCE_OHM,
            "pack_max_discharge_c": DEMAND.pack_max_discharge_c, "capacity_mah": PACK.total_capacity_mah,
            "pack_voltage_v": [MIN_V, MAX_V], "motor_constant": GAZEBO_MOTOR_CONSTANT,
            "moment_constant_m": GAZEBO_MOMENT_CONSTANT, "auxiliary_upper_w": AUX_W,
            "command_upper_rad_s": MAX_SPEED, "esc_functions": [101, 102, 103, 104],
            "step_us": STEP_US, "step_max_us": STEP_MAX_US,
            "cadence_evidence": {"file": "docs/evidence/x1-esc-raw-20261205T173913.jsonl", "sha256": CADENCE_EVIDENCE_SHA256,
                                 "samples": 5856, "max_adjacent_speed_change_rad_s": 11}, "dt_bucket_edges_us": list(DT_BUCKET_EDGES_US),
            "max_age_us": MAX_AGE_US,
            "gap_policy": "decay_tracked_real_speed_plus_first_order_up_lag_then_full_command_ceiling",
            "gap_lag_tau_up_us": MOTOR_TAU_UP_US, "gap_lag_tau_down_us": MOTOR_TAU_DOWN_US,
            "gap_lag_max_us": GAP_LAG_MAX_US,
            "no_root_policy": "half_minimum_ocv_stress_proxy_capped_at_pack_max_discharge_c",
            "soc_policy": "verified_same_generation_simulator_fault_floor",
        },
    }
    if counter_rule == SAME_TICK_RULE:
        doc["schema"] = SCHEMA_V2
        doc["counter_rule"] = counter_rule
        doc["producer_source_sha256"] = sha256(Path(__file__).read_bytes()).hexdigest()
    return doc


@dataclass(frozen=True)
class CounterBounds:
    sha256: str
    template_sha256: str
    scope_sha256: str
    image_id: str
    review_sha256: str | None
    counter_rule: str | None = None


def load_bounds(path: Path, expected: dict) -> CounterBounds:
    data = path.read_bytes()
    digest = sha256(data).hexdigest()
    if data != manifest_bytes(expected):
        raise ValueError("electrical counter bounds differ from the generated 57% return manifest")
    review = path.with_suffix(".validation.json")
    try:
        review_data = review.read_bytes()
    except FileNotFoundError:
        review_digest = None  # A generated but unreviewed manifest is diagnostic only.
    else:
        verdict = strict_json_loads(review_data, name=str(review))
        schema = REVIEW_SCHEMA_V2 if expected["schema"] == SCHEMA_V2 else REVIEW_SCHEMA
        if verdict != {"schema": schema, "basis": BASIS, "scope": "SITL-only",
                       "bounds_sha256": digest, "decision": "approved"}:
            raise ValueError("electrical counter review does not approve the generated manifest digest")
        review_digest = sha256(review_data).hexdigest()
    return CounterBounds(digest, expected["template_sha256"], expected["scope_sha256"],
                         expected["image_id"], review_digest, expected.get("counter_rule"))


def manifest_bytes(document: dict) -> bytes:
    return (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode()


@dataclass(frozen=True)
class EscSample:
    hrt_us: int
    speed_rad_s: tuple[int, ...]


_ESC_TOPIC = re.compile(r"(?m)^TOPIC: esc_status instance 0 #[0-9]+\s*$")
_ESC_REPORT = re.compile(r"(?m)^  esc\[([0-9]+)\] \(esc_report\):$")


def parse_esc_batch(text: str) -> tuple[EscSample, ...]:
    rows = _ESC_TOPIC.split(text)[1:]
    if not rows or len(rows) > MAX_BURST_SAMPLES:
        raise ValueError("missing instance-0 ESC samples")
    samples = []
    for row in rows:
        header, *reports = _ESC_REPORT.split(row)
        # Some instances publish before the bridge populates all four outputs.
        if _field(header, "esc_count") != 4 or _field(header, "esc_online_flags") != 15:
            raise ValueError("incomplete X1 ESC publication")
        hrt = _field(header, "timestamp")
        motors = {}
        for index, report in zip(reports[::2], reports[1::2], strict=True):
            index = int(index)
            if index >= 4:
                continue  # EscStatus has fixed-size storage for unused channels.
            function = _field(report, "actuator_function")
            rpm_echo = _field(report, "esc_rpm")
            if (function != 101 + index or function in motors or not 0 <= rpm_echo <= MAX_SPEED
                    or not 0 <= hrt - _field(report, "timestamp") < STEP_US):
                raise ValueError("ESC command mapping, clock or range mismatch")
            motors[function] = rpm_echo
        if set(motors) != {101, 102, 103, 104}:
            raise ValueError("missing X1 ESC command channels")
        samples.append(EscSample(hrt, tuple(motors[i] for i in range(101, 105))))
    return tuple(samples)


def _field(text, field):
    hits = re.findall(rf"(?m)^ +{field}: ([0-9]+)(?:\s|$)", text)
    if len(hits) != 1:
        raise ValueError(f"missing or ambiguous uORB {field}")
    return int(hits[0])


def parse_vehicle_status(text):
    return tuple(_field(text, key) for key in ("timestamp", "arming_state", "armed_time"))


@dataclass(frozen=True)
class CounterReading:
    source_us: int
    host_us: int
    arm_us: int
    used_hj_upper: int
    used_mah_upper: int
    uncovered_us: int
    no_root_samples: int
    samples: int
    sample_sha256: str
    process_boot_sha256: str
    # Adjacent-sample interval histogram (buckets: <3 ms, 3-5, 5-10, 10-100, >=100 ms), for the review record.
    dt_hist: tuple[int, ...] = ()

    @property
    def used_wh_upper(self):
        return self.used_hj_upper / 36.0


@dataclass(frozen=True)
class ElectricalBatteryEvidence:
    bounds: CounterBounds
    reading: CounterReading
    soc_error_pct: int
    wire_lower_wh: float


def _load(speed):
    # Pack resistance does not enter actuator demand. Evaluate that demand even
    # when the original 60 mΩ point has no physical bus-current solution.
    power = bus_state_from_speeds(speed, soc=0, params=DEMAND).bus_power_w + AUX_W
    root = MIN_V**2 - 4 * RESISTANCE_OHM * power
    # Across the entire SOC range the high-voltage root, when feasible,
    # never goes below MIN_V/2. Beyond feasibility this is a stress charge
    # proxy, not a solved or measured terminal current.
    volts = (MIN_V + sqrt(root)) / 2 if root >= 0 else MIN_V / 2
    fault_floor_v = MIN_V + .57 * (MAX_V - MIN_V)
    no_root_at_floor = fault_floor_v**2 < 4 * RESISTANCE_OHM * power
    current = power / volts
    if root < 0:
        # No physical bus-current solution: the stress proxy is an upper bound on charge, never above what the
        # pack can deliver (pack_max_discharge_c times its capacity).
        current = min(current, DEMAND.pack_max_discharge_c * PACK.total_capacity_ah)
    return power, current, no_root_at_floor


class ElectricalCounter:
    """Single boot and single pre-arm-observed epoch. Totals never reset on fault edges."""

    def __init__(self, *, record_interval=None, counter_rule=None):
        if counter_rule not in (None, SAME_TICK_RULE):
            raise ValueError("unknown electrical counter rule")
        self._counter_rule = counter_rule
        # The recorder upserts by (lo, hi): a same-tick reading can reprice the last interval.
        self._ceiling = _load((MAX_SPEED,) * 4)
        self._boot = self._arm = self._last = None
        self._prearm = False
        self._gap = False
        self._invalid = False
        self._integral = [0., 0.]
        self._missing_us = 0
        self._dt_hist = [0] * (len(DT_BUCKET_EDGES_US) + 1)
        self._no_root = 0
        self._samples = 0
        self._high = [0, 0]
        self._trace = sha256()
        self._before_last = None
        self._tick_min = None
        self._history = deque(maxlen=256)
        self._record_interval = record_interval

    def invalidate(self):
        self._invalid = True

    def mark_gap(self):
        """Withhold readings and charge the next distinct interval at the full ceiling."""
        self._history.clear()
        self._gap = True

    def update(self, boot, status, samples, host_us):
        if self._invalid:
            return
        status_us, arming_state, arm_us = status
        if self._boot is None:
            self._boot = boot
        if boot != self._boot or not 0 < status_us < 2**32 * 1000:
            self.invalidate()
            return
        if arming_state != 2:
            if self._arm is not None:
                self.invalidate()
            elif arming_state == 1 and arm_us == 0:
                self._prearm = True
            return
        if (not self._prearm or not 0 < arm_us <= status_us
                or self._arm not in (None, arm_us)):
            self.invalidate()
            return
        self._arm = arm_us
        for sample in samples:
            if (type(sample.hrt_us) is not int or not 0 < sample.hrt_us < 2**32 * 1000
                    or len(sample.speed_rad_s) != 4 or any(type(speed) is not int
                    or not 0 <= speed <= MAX_SPEED for speed in sample.speed_rad_s)):
                self.invalidate()
                return
            if sample.hrt_us < arm_us:
                continue
            previous = self._last
            if previous is not None and sample.hrt_us < previous[0].hrt_us:
                self.invalidate()
                return
            if previous is not None and sample.hrt_us == previous[0].hrt_us:
                if sample == previous[0]:  # first read of the next burst can repeat
                    continue
                if self._counter_rule != SAME_TICK_RULE:
                    self.invalidate()
                    return
                lower = tuple(map(min, self._tick_min, sample.speed_rad_s))
                upper = tuple(map(max, previous[0].speed_rad_s, sample.speed_rad_s))
                if any(hi - lo > SAME_TICK_MAX_DELTA_RAD_S
                       for lo, hi in zip(lower, upper, strict=True)):
                    self.invalidate()
                    return
                self._tick_min = lower
                if upper != previous[0].speed_rad_s:
                    self._bill_tick(EscSample(sample.hrt_us, upper), host_us, replace=True)
                continue
            self._tick_min = sample.speed_rad_s
            self._before_last = previous, self._gap, tuple(self._integral), self._trace, self._no_root
            self._bill_tick(sample, host_us)

    def _bill_tick(self, sample, host_us, *, replace=False):
        previous, incoming_gap, integral, trace, no_root = self._before_last
        # The bridge truncates Gazebo's floating-point command into int32.
        speed_upper = tuple(min(x + 1, MAX_SPEED) for x in sample.speed_rad_s)
        demand = _load(speed_upper)
        dt_us = sample.hrt_us - (previous[0].hrt_us if previous else self._arm)
        # Per-motor upper bound on the REAL speed: the command, or the previous real bound decayed by tau_down.
        if previous is None or dt_us <= 0:
            decayed = speed_upper
        else:
            keep = exp(-dt_us / MOTOR_TAU_DOWN_US)
            decayed = tuple(max(a, min(ceil(b * keep) + 1, MAX_SPEED))
                            for a, b in zip(speed_upper, previous[3], strict=True))
        real_upper = decayed
        if not incoming_gap and previous is not None and 0 < dt_us <= STEP_MAX_US:
            # The real speed runs from its start-of-interval bound down to the decayed one: bill the higher.
            power, current = (max(a, b, c, d) for a, b, c, d in zip(
                previous[1][:2], demand[:2], _load(decayed)[:2], _load(previous[3])[:2], strict=True))
        elif not incoming_gap and previous is not None and 0 < dt_us <= GAP_LAG_MAX_US:
            # The real speed at the previous sample may still be above its command (decay from earlier,
            # higher commands), and an unseen command inside the gap can only raise it through the up-lag.
            start = tuple(max(a, b, c) for a, b, c in zip(previous[3], previous[2], speed_upper, strict=True))
            rise = 1.0 - exp(-dt_us / MOTOR_TAU_UP_US)
            lagged = tuple(min(ceil(b + (MAX_SPEED - b) * rise) + 1, MAX_SPEED) for b in start)
            gap = _load(lagged)
            power, current = (max(a, b, c) for a, b, c in zip(previous[1][:2], demand[:2], gap[:2], strict=True))
            if not replace:
                self._missing_us += dt_us
            real_upper = tuple(max(a, b) for a, b in zip(decayed, lagged, strict=True))
        else:
            power, current, _ = self._ceiling
            if not replace:
                self._missing_us += dt_us
            real_upper = (MAX_SPEED,) * 4
        # A duplicate contributes zero time. Recompute only the original incoming interval from
        # its checkpoint, and carry the merged speed forward to price the outgoing interval.
        if self._record_interval is not None and dt_us > 0:
            self._record_interval(sample.hrt_us - dt_us, sample.hrt_us, power)
        if not replace:
            self._gap = False
            if previous is not None:
                self._dt_hist[sum(dt_us >= edge for edge in DT_BUCKET_EDGES_US)] += 1
            self._samples += 1
        self._integral[0] = nextafter(integral[0] + power * dt_us, inf)
        self._integral[1] = nextafter(integral[1] + current * dt_us, inf)
        self._trace = trace.copy()
        self._trace.update(f"{sample.hrt_us}:{sample.speed_rad_s}\n".encode())
        self._no_root = no_root + demand[2]
        self._last = sample, demand, speed_upper, real_upper
        if not self._gap:
            # Keep the original freshness clock and record when this version became visible.
            received_us = self._history[-1][1] if replace else host_us
            entry = (sample.hrt_us, received_us, tuple(self._integral), self._missing_us,
                     self._no_root, self._samples, self._trace.hexdigest(), tuple(self._dt_hist), host_us)
            if replace and self._history[-1][-1] == host_us:
                self._history[-1] = entry
            else:
                self._history.append(entry)

    def reading(self, frame_us, host_us):
        if self._invalid or self._last is None:
            return None
        entry = next((x for x in reversed(self._history) if x[0] <= frame_us and x[-1] <= host_us), None)
        if entry is None:
            return None
        hrt, received_us, integral, missing_us, no_root, samples, trace, dt_hist, _ = entry
        dt = frame_us - hrt
        if dt > MAX_AGE_US or host_us - received_us > MAX_AGE_US:
            return None
        # hJ = (W·us) / 10^8. mAh = (A·us) / (3.6·10^6).
        for i, divisor in enumerate((100_000_000, 3_600_000)):
            candidate = ceil(nextafter((integral[i] + self._ceiling[i] * dt) / divisor, inf))
            self._high[i] = max(self._high[i], candidate)
        return CounterReading(hrt, received_us, self._arm, *self._high, missing_us + dt,
                              no_root, samples, trace, sha256(self._boot.encode()).hexdigest(), dt_hist)
