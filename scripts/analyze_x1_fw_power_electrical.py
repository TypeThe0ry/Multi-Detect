#!/usr/bin/env python3
"""Offline X1 FW/MC replay through the pure motor electrical model.

The script reads PX4 ULogs with ``pyulog`` and evaluates
``multidetect.sim_teacher.x1_motor_electrical`` at every powered sample.  It is
an ASSUMED_SIM replay, not a bench or flight measurement.  If any required
motor parameter is missing it prints only the missing-parameter checklist and emits
no power/current numbers.

Typical use::

    PYTHONPATH=src python scripts/analyze_x1_fw_power_electrical.py \
        --params-json x1_motor_params.json

The JSON may be flat or nested under ``motor_electrical`` / ``pack``.
Supported keys are ``kv_rpm_per_v``, ``rm_ohm``, ``i0_a``, ``esc_eff``,
``pack_internal_resistance_ohm``, ``pack_max_discharge_c`` and the pack fields
``cells``, ``parallel``, ``capacity_mah_per_pack``, ``nominal_cell_v``,
``full_cell_v``, ``empty_cell_v``.
"""

from __future__ import annotations

import argparse
import bisect
import dataclasses
import json
import math
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from multidetect.sim_teacher.x1_motor_electrical import (
    MotorElectricalParams,
    PackParams,
    bus_state_from_speeds,
)

OMEGA_MAX_RAD_S = 1100.0
DEFAULT_SOURCES = (
    Path("/data/scratch/cx-wc-sampling/.tmp/x1-fw-rtl.matrix2"),
)
MAX_INTEGRATION_GAP_S = 5.0
PHASES = ("fw_cruise", "fw_climb", "fw_descent", "transition", "mc_hover",
          "mc_climb", "mc_descent")

PARAM_LABELS = {
    "kv_rpm_per_v": "kv_rpm_per_v (电机 KV，rpm/V)",
    "rm_ohm": "rm_ohm (相电阻等效，Ω)",
    "i0_a": "i0_a (空载电流，A)",
    "esc_eff": "esc_eff (电调效率，0..1)",
    "pack_internal_resistance_ohm": "pack_internal_resistance_ohm (电池内阻，Ω)",
}
OPTIONAL_LABELS = {
    "pack_max_discharge_c": (
        "pack_max_discharge_c (电池持续放电倍率，C)；未设置时只报 C 率、不能判越限"),
}


@dataclasses.dataclass
class ReplaySample:
    flight: str
    phase: str
    t_s: float
    soc: float
    bus_power_w: float
    bus_current_a: float
    bus_voltage_v: float
    max_motor_current_a: float
    c_rate: float
    esc_over: bool
    c_rate_over: bool | None
    omega_source: str
    terminal_voltage_exceeds_bus: bool = False


@dataclasses.dataclass
class ModelSeries:
    timestamp_s: list[float]
    values: list[float]

    def at(self, t: float, default: float = float("nan")) -> float:
        if not self.timestamp_s:
            return default
        index = bisect.bisect_left(self.timestamp_s, t)
        if index <= 0:
            return self.values[0]
        if index >= len(self.timestamp_s):
            return self.values[-1]
        before = self.timestamp_s[index - 1]
        after = self.timestamp_s[index]
        return self.values[index - 1] if (t - before) <= (after - t) else self.values[index]


@dataclasses.dataclass
class VtolTimeline:
    timestamp_s: list[float]
    state: list[int]

    def at(self, t: float) -> tuple[int, float]:
        index = bisect.bisect_right(self.timestamp_s, t) - 1
        if index < 0:
            return -1, math.inf
        return self.state[index], t - self.timestamp_s[index]


def _numeric(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    return number


def params_from_mapping(mapping: dict[str, Any]) -> tuple[MotorElectricalParams, tuple[str, ...]]:
    """Build params from flat or nested JSON, preserving missing values."""
    nested = mapping.get("motor_electrical")
    source = nested if isinstance(nested, dict) else mapping
    pack_source = source.get("pack", mapping.get("pack", {}))
    if not isinstance(pack_source, dict):
        raise ValueError("pack must be an object")

    pack_defaults = dataclasses.asdict(PackParams())
    pack_values = dict(pack_defaults)
    for key in pack_defaults:
        if key in pack_source:
            pack_values[key] = pack_source[key]
        elif key in source:
            pack_values[key] = source[key]
    pack = PackParams(**pack_values)

    def optional(name: str) -> float | None:
        value = source.get(name, mapping.get(name))
        return None if value is None else _numeric(value, name)

    params = MotorElectricalParams(
        kv_rpm_per_v=optional("kv_rpm_per_v"),
        rm_ohm=optional("rm_ohm"),
        i0_a=optional("i0_a"),
        esc_eff=optional("esc_eff"),
        esc_max_current_a=_numeric(
            source.get("esc_max_current_a", mapping.get("esc_max_current_a", 80.0)),
            "esc_max_current_a",
        ),
        pack=pack,
        pack_internal_resistance_ohm=optional("pack_internal_resistance_ohm"),
        pack_max_discharge_c=optional("pack_max_discharge_c"),
        motor_count=int(source.get("motor_count", mapping.get("motor_count", 4))),
    )
    return params, params.missing_required()


def missing_param_lines(params: MotorElectricalParams) -> list[str]:
    lines = [f"- {PARAM_LABELS[name]}" for name in params.missing_required()]
    if params.pack_max_discharge_c is None:
        lines.append(f"- {OPTIONAL_LABELS['pack_max_discharge_c']}")
    return lines


def _pct(values: list[float], q: float) -> float:
    if not values:
        return float("nan")
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * q
    low = int(math.floor(position))
    high = int(math.ceil(position))
    if low == high:
        return ordered[low]
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def _stats(values: list[float]) -> dict[str, float]:
    if not values:
        return {"n": 0, "p50": float("nan"), "p95": float("nan"),
                "max": float("nan"), "mean": float("nan")}
    return {
        "n": len(values),
        "p50": _pct(values, 0.50),
        "p95": _pct(values, 0.95),
        "max": max(values),
        "mean": sum(values) / len(values),
    }


def _flight_id(path: Path) -> str:
    parts = path.parts
    if "flight" in parts:
        index = parts.index("flight")
        case = parts[index - 1] if index else "?"
        if index + 2 < len(parts) and parts[index + 1] == "episodes":
            return f"{case}/{parts[index + 2]}"
    return str(path)


def discover_logs(sources: Iterable[Path]) -> list[Path]:
    logs: list[Path] = []
    for source in sources:
        if source.is_file():
            logs.append(source)
        elif source.is_dir():
            logs.extend(source.rglob("*.ulg"))
    episodes = [path for path in logs if "/episodes/" in str(path)]
    chosen = episodes or logs
    seen: set[tuple[int, int]] = set()
    unique: list[Path] = []
    for path in sorted(chosen):
        stat = path.stat()
        key = (stat.st_size, stat.st_mtime_ns)
        if key in seen:
            continue
        seen.add(key)
        unique.append(path)
    return unique


def _load_topics(path: Path) -> dict[str, Any]:
    from pyulog import ULog

    ulog = ULog(str(path))
    return {item.name: item.data for item in ulog.data_list}


def _columns(topic: dict[str, Any], names: Iterable[str]) -> list[list[float]]:
    return [[float(value) for value in topic[name]] for name in names]


def _series(topic: dict[str, Any] | None, key: str) -> ModelSeries:
    if not topic or key not in topic or "timestamp" not in topic:
        return ModelSeries([], [])
    pairs = sorted(zip(topic["timestamp"], topic[key], strict=True))
    return ModelSeries([float(t) / 1e6 for t, _ in pairs],
                       [float(v) for _, v in pairs])


def _vtol_timeline(topic: dict[str, Any] | None) -> VtolTimeline:
    if not topic or "vehicle_vtol_state" not in topic or "timestamp" not in topic:
        return VtolTimeline([], [])
    pairs = sorted(zip(topic["timestamp"], topic["vehicle_vtol_state"], strict=True))
    timestamps: list[float] = []
    states: list[int] = []
    for timestamp, state in pairs:
        state = int(state)
        timestamp = float(timestamp) / 1e6
        if not states or states[-1] != state:
            timestamps.append(timestamp)
            states.append(state)
    return VtolTimeline(timestamps, states)


def classify_phase(
    *,
    state: int,
    since_transition_s: float,
    vz_mps: float,
    ground_speed_mps: float,
    true_airspeed_mps: float,
) -> str | None:
    if state not in {1, 2, 3, 4} or not math.isfinite(vz_mps):
        return None
    if state in {1, 2} or since_transition_s < 2.0:
        return "transition"
    if state == 3:
        if abs(vz_mps) < 0.5 and ground_speed_mps < 2.0:
            return "mc_hover"
        if vz_mps < -1.0:
            return "mc_climb"
        if vz_mps > 1.0:
            return "mc_descent"
        return None
    if state == 4:
        if true_airspeed_mps < 8.0:
            return None
        if abs(vz_mps) < 0.5:
            return "fw_cruise"
        if vz_mps < -1.0:
            return "fw_climb"
        if vz_mps > 1.0:
            return "fw_descent"
        return None
    return None


def _omega_arrays(
    path: Path,
    topics: dict[str, Any],
    omega_source: str,
    esc_rpm_unit: str,
    motor_count: int = 4,
) -> tuple[list[float], list[tuple[float, ...]], str]:
    if omega_source != "actuator_motors":
        esc = topics.get("esc_status", {})
        keys = [f"esc[{i}].esc_rpm" for i in range(motor_count)]
        if "timestamp" in esc and all(key in esc for key in keys):
            rows = [
                (float(t) / 1e6, tuple(abs(value) for value in values))
                for t, *values in zip(esc["timestamp"], *_columns(esc, keys), strict=True)
                if all(math.isfinite(value) for value in values)
            ]
            if rows:
                unit = esc_rpm_unit
                if unit == "auto":
                    unit = "rad_s" if max(max(values) for _, values in rows) <= 2000 else "rpm"
                scale = 1.0 if unit == "rad_s" else 2.0 * math.pi / 60.0
                return (
                    [t for t, _ in rows],
                    [tuple(value * scale for value in values) for _, values in rows],
                    f"esc_status.esc_rpm ({unit})",
                )
        if omega_source == "esc_rpm":
            raise ValueError(f"{path}: no complete ESC speed samples for {motor_count} motors")

    motors = topics.get("actuator_motors", {})
    keys = [f"control[{i}]" for i in range(motor_count)]
    if "timestamp" not in motors or any(key not in motors for key in keys):
        raise ValueError(f"{path}: no complete actuator_motors controls for {motor_count} motors")
    rows = [
        (float(t) / 1e6, tuple(math.sqrt(min(max(value, 0.0), 1.0)) * OMEGA_MAX_RAD_S
                               for value in values))
        for t, *values in zip(motors["timestamp"], *_columns(motors, keys), strict=True)
        if all(math.isfinite(value) for value in values)
    ]
    return ([t for t, _ in rows], [values for _, values in rows],
            "actuator_motors.control (gz sqrt-thrust mapping)")


@dataclasses.dataclass
class FlightTrace:
    """Phase-classified motor speeds for one flight, reusable across parameter sets."""

    flight: str
    timestamps: list[float]
    phases: list[str]
    omegas: list[tuple[float, ...]]
    speed_source: str


def load_flight_trace(
    path: Path,
    *,
    omega_source: str = "auto",
    esc_rpm_unit: str = "auto",
    motor_count: int = 4,
) -> FlightTrace:
    """Read one ULog and keep only powered, phase-classified samples."""
    topics = _load_topics(path)
    timestamps, omegas, speed_source = _omega_arrays(
        path, topics, omega_source, esc_rpm_unit, motor_count)
    position = (
        topics.get("vehicle_local_position_groundtruth")
        or topics.get("vehicle_local_position"))
    if not position:
        raise ValueError(f"{path}: no local position topic")
    vz = _series(position, "vz")
    z = _series(position, "z")
    vx = _series(position, "vx")
    vy = _series(position, "vy")
    airspeed = _series(topics.get("airspeed_validated"), "true_airspeed_m_s")
    timeline = _vtol_timeline(topics.get("vtol_vehicle_status"))
    if not any(state in {1, 2, 3, 4} for state in timeline.state):
        raise ValueError(f"{path}: no usable vehicle_vtol_state in vtol_vehicle_status")
    flight = _flight_id(path)

    raw: list[tuple[float, str, tuple[float, ...]]] = []
    for timestamp, omega in zip(timestamps, omegas, strict=True):
        altitude = -z.at(timestamp)
        vertical_speed = vz.at(timestamp)
        if not math.isfinite(altitude) or altitude < 1.0:
            continue
        true_airspeed = airspeed.at(timestamp, 0.0)
        if not math.isfinite(true_airspeed) or true_airspeed < 0:
            true_airspeed = 0.0
        gx, gy = vx.at(timestamp, 0.0), vy.at(timestamp, 0.0)
        ground_speed = math.hypot(gx, gy) if math.isfinite(gx) and math.isfinite(gy) else 0.0
        state, since = timeline.at(timestamp)
        phase = classify_phase(
            state=state, since_transition_s=since, vz_mps=vertical_speed,
            ground_speed_mps=ground_speed, true_airspeed_mps=true_airspeed)
        if phase is None or max(omega) <= 1.0:
            continue
        raw.append((timestamp, phase, omega))

    raw.sort(key=lambda item: item[0])
    return FlightTrace(
        flight=flight,
        timestamps=[item[0] for item in raw],
        phases=[item[1] for item in raw],
        omegas=[item[2] for item in raw],
        speed_source=speed_source,
    )


def replay_trace(
    trace: FlightTrace,
    params: MotorElectricalParams,
    *,
    initial_soc: float = 1.0,
    motor_constant: float | None = None,
    moment_constant: float | None = None,
) -> list[ReplaySample]:
    """Evaluate one cached trace at a parameter set."""
    params.require_complete()
    speed_kwargs: dict[str, float] = {}
    if motor_constant is not None:
        speed_kwargs["motor_constant"] = motor_constant
    if moment_constant is not None:
        speed_kwargs["moment_constant"] = moment_constant

    soc = initial_soc
    previous = None
    samples: list[ReplaySample] = []
    for timestamp, phase, omega in zip(
        trace.timestamps, trace.phases, trace.omegas, strict=True
    ):
        state = bus_state_from_speeds(omega, soc=soc, params=params, **speed_kwargs)
        samples.append(ReplaySample(
            flight=trace.flight,
            phase=phase,
            t_s=timestamp,
            soc=soc,
            bus_power_w=state.bus_power_w,
            bus_current_a=state.bus_current_a,
            bus_voltage_v=state.bus_voltage_v,
            max_motor_current_a=max(state.per_motor_current_a),
            c_rate=state.c_rate,
            esc_over=state.esc_any_over_current,
            c_rate_over=state.c_rate_over_limit,
            omega_source=trace.speed_source,
            terminal_voltage_exceeds_bus=max(state.per_motor_terminal_voltage_v) > state.bus_voltage_v,
        ))
        if previous is not None and 0.0 < timestamp - previous <= MAX_INTEGRATION_GAP_S:
            soc -= (
                state.bus_current_a * (timestamp - previous) / 3.6
                / params.pack.total_capacity_mah)
        previous = timestamp
    return samples


def replay_flight(
    path: Path,
    params: MotorElectricalParams,
    *,
    omega_source: str = "auto",
    esc_rpm_unit: str = "auto",
    initial_soc: float = 1.0,
    motor_constant: float | None = None,
    moment_constant: float | None = None,
) -> list[ReplaySample]:
    params.require_complete()
    trace = load_flight_trace(
        path,
        omega_source=omega_source,
        esc_rpm_unit=esc_rpm_unit,
        motor_count=params.motor_count,
    )
    return replay_trace(
        trace,
        params,
        initial_soc=initial_soc,
        motor_constant=motor_constant,
        moment_constant=moment_constant,
    )


def summarize(samples: list[ReplaySample], params: MotorElectricalParams) -> dict[str, Any]:
    phases: dict[str, Any] = {}
    for phase in PHASES:
        rows = [sample for sample in samples if sample.phase == phase]
        if not rows:
            phases[phase] = {"n_samples": 0, "n_flights": 0}
            continue
        phases[phase] = {
            "n_samples": len(rows),
            "n_flights": len({row.flight for row in rows}),
            "bus_power_w": _stats([row.bus_power_w for row in rows]),
            "bus_current_a": _stats([row.bus_current_a for row in rows]),
            "bus_voltage_v": _stats([row.bus_voltage_v for row in rows]),
            "max_motor_current_a": _stats([row.max_motor_current_a for row in rows]),
            "c_rate": _stats([row.c_rate for row in rows]),
            "terminal_voltage_exceeds_bus_samples": sum(
                row.terminal_voltage_exceeds_bus for row in rows),
            "esc_over_current_samples": sum(1 for row in rows if row.esc_over),
            "esc_over_current_flights": len({row.flight for row in rows if row.esc_over}),
            "c_rate_over_samples": sum(1 for row in rows if row.c_rate_over),
        }

    cruise = [sample.bus_power_w for sample in samples if sample.phase == "fw_cruise"]
    endurance = {}
    if cruise:
        p50 = _pct(cruise, 0.50)
        nominal_wh = params.pack.nominal_energy_wh
        usable_wh = nominal_wh * 0.8
        floor_wh = (
            params.pack.cells * float(params.pack.empty_cell_v)
            * params.pack.total_capacity_ah)
        endurance = {
            "basis": "nominal pack energy divided by cruise sample P50; reserve not measured",
            "energy_wh": nominal_wh,
            "p50_power_w": p50,
            "nominal_hours": nominal_wh / p50 if p50 > 0 else None,
            "nominal_minutes": 60.0 * nominal_wh / p50 if p50 > 0 else None,
            "usable_80pct_minutes": 60.0 * usable_wh / p50 if p50 > 0 else None,
            "px4_floor_energy_wh": floor_wh,
            "px4_floor_80pct_minutes": 60.0 * floor_wh * 0.8 / p50 if p50 > 0 else None,
        }

    return {
        "basis": "ASSUMED_SIM",
        "motor_params": {name: getattr(params, name)
                         for name in MotorElectricalParams.REQUIRED},
        "pack": dataclasses.asdict(params.pack),
        "esc_max_current_a": params.esc_max_current_a,
        "pack_max_discharge_c": params.pack_max_discharge_c,
        "n_samples": len(samples),
        "n_flights": len({sample.flight for sample in samples}),
        "soc_range": [min((sample.soc for sample in samples), default=float("nan")),
                      max((sample.soc for sample in samples), default=float("nan"))],
        "peak_bus_current_a": max(
            (sample.bus_current_a for sample in samples), default=float("nan")),
        "peak_bus_power_w": max((sample.bus_power_w for sample in samples), default=float("nan")),
        "peak_motor_current_a": max(
            (sample.max_motor_current_a for sample in samples), default=float("nan")),
        "terminal_voltage_exceeds_bus_samples": sum(
            sample.terminal_voltage_exceeds_bus for sample in samples),
        "any_esc_over_current": any(sample.esc_over for sample in samples),
        "any_c_rate_over_limit": (
            None if params.pack_max_discharge_c is None
            else any(bool(sample.c_rate_over) for sample in samples)),
        "phases": phases,
        "fw_cruise_endurance": endurance,
    }


def _fmt(stats: dict[str, float], unit: str = "") -> str:
    if not stats.get("n"):
        return "-"
    return f"{stats['p50']:.1f}/{stats['p95']:.1f}/{stats['max']:.1f}{unit}"


def render_markdown(result: dict[str, Any], source_desc: str) -> str:
    lines = [
        "# X1 ULog replay through the motor electrical model (ASSUMED_SIM)",
        "",
        f"Sources: {source_desc}",
        "This is an offline model replay, not a measured V x A flight result.",
        "",
        "## Parameters",
        "",
    ]
    for name in MotorElectricalParams.REQUIRED:
        lines.append(f"- {name} = {result['motor_params'][name]}")
    lines.extend([
        f"- esc_max_current_a = {result['esc_max_current_a']}",
        f"- pack = {result['pack']}",
        f"- pack_max_discharge_c = {result['pack_max_discharge_c']}",
        "",
        f"Flights: {result['n_flights']}  samples: {result['n_samples']}  "
        f"SoC range: {result['soc_range'][0]:.3f}..{result['soc_range'][1]:.3f}",
        f"Peak bus current: {result['peak_bus_current_a']:.1f} A  "
        f"peak bus power: {result['peak_bus_power_w']:.0f} W  "
        f"ESC over-current: {result['any_esc_over_current']}  "
        f"C-rate over limit: {result['any_c_rate_over_limit']}",
        "",
        "| phase | samples (flights) | P_bus W p50/p95/max | I_bus A p50/p95/max | "
        "max motor A p50/p95/max | C-rate p50/p95/max | ESC over samples |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    for phase in PHASES:
        row = result["phases"][phase]
        if not row.get("n_samples"):
            lines.append(f"| {phase} | 0 | - | - | - | - | - |")
            continue
        lines.append(
            f"| {phase} | {row['n_samples']} ({row['n_flights']} flt) | "
            f"{_fmt(row['bus_power_w'])} | {_fmt(row['bus_current_a'])} | "
            f"{_fmt(row['max_motor_current_a'])} | {_fmt(row['c_rate'])} | "
            f"{row['esc_over_current_samples']} |")
    endurance = result["fw_cruise_endurance"]
    if endurance:
        lines.extend([
            "",
            "## FW cruise endurance at 6600 mAh",
            "",
            f"- P50 bus power: {endurance['p50_power_w']:.1f} W",
            f"- Nominal pack energy: {endurance['energy_wh']:.2f} Wh",
            f"- Nominal endurance: {endurance['nominal_minutes']:.1f} min",
            f"- 80% usable (no measured reserve): {endurance['usable_80pct_minutes']:.1f} min",
        ])
    return "\n".join(lines) + "\n"


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", type=Path, action="append",
                        help="ULog file or directory (repeatable)")
    parser.add_argument("--params-json", type=Path,
                        help="JSON motor/pack parameters")
    parser.add_argument("--kv-rpm-per-v", type=float)
    parser.add_argument("--rm-ohm", type=float)
    parser.add_argument("--i0-a", type=float)
    parser.add_argument("--esc-eff", type=float)
    parser.add_argument("--pack-internal-resistance-ohm", type=float)
    parser.add_argument("--pack-max-discharge-c", type=float)
    parser.add_argument("--omega-source", choices=("auto", "esc_rpm", "actuator_motors"),
                        default="auto")
    parser.add_argument("--esc-rpm-unit", choices=("auto", "rad_s", "rpm"), default="auto")
    parser.add_argument("--initial-soc", type=float, default=1.0)
    parser.add_argument("--json-out", type=Path)
    return parser.parse_args(argv)


def _mapping_from_args(args: argparse.Namespace) -> dict[str, Any]:
    mapping: dict[str, Any] = {}
    if args.params_json:
        mapping.update(json.loads(args.params_json.read_text(encoding="utf-8")))
    for name in ("kv_rpm_per_v", "rm_ohm", "i0_a", "esc_eff",
                 "pack_internal_resistance_ohm", "pack_max_discharge_c"):
        value = getattr(args, name)
        if value is not None:
            target = mapping.get("motor_electrical")
            (target if isinstance(target, dict) else mapping)[name] = value
    return mapping


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    params, _ = params_from_mapping(_mapping_from_args(args))
    missing = params.missing_required()
    if missing:
        print("# X1 motor electrical replay — 参数不全")
        print()
        print("以下必需参数尚未提供，按约定不输出任何功率/电流/续航数字：")
        for line in missing_param_lines(params):
            print(line)
        return 2

    sources = args.source or list(DEFAULT_SOURCES)
    logs = discover_logs(sources)
    if not logs:
        print(f"no .ulg files under: {', '.join(str(path) for path in sources)}")
        return 1

    samples: list[ReplaySample] = []
    errors: dict[str, str] = {}
    empty_flights: list[str] = []
    for path in logs:
        try:
            flight_samples = replay_flight(
                path, params, omega_source=args.omega_source,
                esc_rpm_unit=args.esc_rpm_unit, initial_soc=args.initial_soc)
            samples.extend(flight_samples)
            if not flight_samples:
                empty_flights.append(str(path))
        except Exception as exc:
            errors[str(path)] = str(exc)

    result = summarize(samples, params)
    result["omega_sources"] = sorted({sample.omega_source for sample in samples})
    result["n_logs"] = len(logs)
    result["empty_flights"] = empty_flights
    result["flight_errors"] = errors
    result["sources"] = [str(path) for path in sources]
    source_desc = ", ".join(str(path) for path in sources)
    markdown = render_markdown(result, source_desc)
    print(markdown)
    print(f"ULogs: {len(logs)} input, {len(errors)} failed, {len(empty_flights)} without samples")
    print(f"Speed sources: {', '.join(result['omega_sources']) or 'unavailable'}")
    for path, error in errors.items():
        print(f"- {path}: {error}")
    for path in empty_flights:
        print(f"- {path}: no classified powered samples")
    if args.json_out:
        args.json_out.write_text(
            json.dumps(result, indent=2, sort_keys=True, default=str), encoding="utf-8")
    return 0 if samples else 1


if __name__ == "__main__":
    raise SystemExit(main())
