#!/usr/bin/env python3
"""Sensitivity sweep for the X1 motor electrical replay.

The FC/simulation configuration fixes the pack topology, the Gazebo thrust and
torque constants and the motor count, but it does not contain a measured phase
resistance, no-load current, ESC efficiency or pack internal resistance.  This
script therefore does not invent a single "complete" parameter set: it replays
the same ULog traces over an explicit range of candidate values and reports the
resulting envelope.  Every row is ``ASSUMED_PARAMS_SWEEP`` and is not a
measurement.

The parameter JSON is the one written by the evidence pass, e.g.
``configs/simulation/x1-motor-electrical-params.json``.  Numeric values live in
``motor_electrical`` / ``pack``; values that are only known as a range live in
``sweep.reference`` and ``sweep.axes``.

Typical use::

    PYTHONPATH=src python scripts/analyze_x1_motor_param_sweep.py \
        --params-json configs/simulation/x1-motor-electrical-params.json \
        --mode both --json-out /tmp/x1-motor-sweep.json
"""

from __future__ import annotations

import argparse
import dataclasses
import itertools
import json
import math
from pathlib import Path
from typing import Any

try:  # ``python -m scripts...`` (repo root on sys.path)
    from scripts.analyze_x1_fw_power_electrical import (
        DEFAULT_SOURCES,
        PHASES,
        FlightTrace,
        discover_logs,
        load_flight_trace,
        params_from_mapping,
        replay_trace,
        summarize,
    )
except ModuleNotFoundError:  # ``python scripts/...`` (script dir on sys.path)
    from analyze_x1_fw_power_electrical import (  # type: ignore[no-redef]
        DEFAULT_SOURCES,
        PHASES,
        FlightTrace,
        discover_logs,
        load_flight_trace,
        params_from_mapping,
        replay_trace,
        summarize,
    )
from multidetect.sim_teacher.x1_motor_electrical import MotorElectricalParams

SWEEP_BASIS = "ASSUMED_PARAMS_SWEEP"
SPEED_AXES = ("motor_constant", "moment_constant_m")
PARAM_AXES = (
    "kv_rpm_per_v",
    "rm_ohm",
    "i0_a",
    "esc_eff",
    "pack_internal_resistance_ohm",
    "pack_max_discharge_c",
)
ALL_AXES = PARAM_AXES + SPEED_AXES

METRICS = ("p50", "p95", "max")


def _read_document(path: Path) -> dict[str, Any]:
    document = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise ValueError("parameter document must be a JSON object")
    return document


def _merged_reference(document: dict[str, Any]) -> dict[str, Any]:
    """Merge numeric params with the sweep's explicit reference values."""
    motor = document.get("motor_electrical", {})
    if not isinstance(motor, dict):
        raise ValueError("motor_electrical must be an object")
    merged: dict[str, Any] = dict(motor)
    pack = dict(motor.get("pack", {})) if isinstance(motor.get("pack"), dict) else {}
    sweep = document.get("sweep", {})
    if not isinstance(sweep, dict):
        raise ValueError("sweep must be an object")
    reference = sweep.get("reference", {})
    if not isinstance(reference, dict):
        raise ValueError("sweep.reference must be an object")
    for key, value in reference.items():
        if key == "pack" and isinstance(value, dict):
            pack.update(value)
        else:
            merged[key] = value
    if pack:
        merged["pack"] = pack
    return merged


def _axes(document: dict[str, Any], key: str = "axes") -> dict[str, list[float]]:
    sweep = document.get("sweep", {})
    axes = sweep.get(key, {}) if isinstance(sweep, dict) else {}
    if not isinstance(axes, dict):
        raise ValueError(f"sweep.{key} must be an object")
    result: dict[str, list[float]] = {}
    for name, values in axes.items():
        if name not in ALL_AXES:
            raise ValueError(f"unsupported sweep axis: {name}")
        if not isinstance(values, list) or not values:
            raise ValueError(f"sweep axis {name} must be a non-empty list")
        parsed = []
        for value in values:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"sweep axis {name} values must be numbers")
            number = float(value)
            if not math.isfinite(number):
                raise ValueError(f"sweep axis {name} values must be finite")
            parsed.append(number)
        result[name] = sorted(set(parsed))
    return result


def _reference_values(
    params: MotorElectricalParams,
    document: dict[str, Any],
) -> dict[str, float]:
    reference = {
        "kv_rpm_per_v": params.kv_rpm_per_v,
        "rm_ohm": params.rm_ohm,
        "i0_a": params.i0_a,
        "esc_eff": params.esc_eff,
        "pack_internal_resistance_ohm": params.pack_internal_resistance_ohm,
        "pack_max_discharge_c": params.pack_max_discharge_c,
    }
    values = {name: float(value) for name, value in reference.items() if value is not None}
    sweep = document.get("sweep", {})
    gazebo = document.get("gazebo", {})
    if isinstance(sweep, dict):
        configured = sweep.get("reference", {})
        if isinstance(configured, dict):
            for name in SPEED_AXES:
                if configured.get(name) is not None:
                    values[name] = float(configured[name])
    if isinstance(gazebo, dict):
        if gazebo.get("motorConstant") is not None:
            values.setdefault("motor_constant", float(gazebo["motorConstant"]))
        if gazebo.get("momentConstant") is not None:
            values.setdefault("moment_constant_m", float(gazebo["momentConstant"]))
    return {name: value for name, value in values.items() if name in ALL_AXES}


def _combos(
    mode: str,
    reference: dict[str, float],
    axes: dict[str, list[float]],
) -> list[dict[str, float]]:
    active = {name: values for name, values in axes.items() if name in reference}
    if mode == "oat":
        combos = [dict(reference)]
        for name, values in active.items():
            for value in values:
                if value == reference.get(name):
                    continue
                combo = dict(reference)
                combo[name] = value
                combos.append(combo)
    elif mode == "grid":
        names = list(active)
        choices = [active[name] for name in names]
        combos = []
        for values in itertools.product(*choices):
            combo = dict(reference)
            combo.update(dict(zip(names, values, strict=True)))
            combos.append(combo)
    else:
        raise ValueError(f"unknown mode: {mode}")
    unique: dict[tuple[float, ...], dict[str, float]] = {}
    for combo in combos:
        key = tuple(combo[name] for name in sorted(combo))
        unique[key] = combo
    return list(unique.values())


def _params_for(
    base: MotorElectricalParams,
    combo: dict[str, float],
) -> tuple[MotorElectricalParams, dict[str, float]]:
    changes = {
        name: combo[name] for name in PARAM_AXES
        if name in combo and getattr(base, name) != combo[name]
    }
    params = dataclasses.replace(base, **changes) if changes else base
    speed = {name: combo[name] for name in SPEED_AXES if name in combo}
    return params, speed


def _evaluate(
    traces: list[FlightTrace],
    params: MotorElectricalParams,
    speed: dict[str, float],
    initial_soc: float,
) -> dict[str, Any]:
    samples = []
    for trace in traces:
        samples.extend(replay_trace(
            trace,
            params,
            motor_constant=speed.get("motor_constant"),
            moment_constant=speed.get("moment_constant_m"),
            initial_soc=initial_soc,
        ))
    return summarize(samples, params)


def _envelope(
    results: list[tuple[dict[str, float], dict[str, Any]]],
) -> dict[str, Any]:
    phases: dict[str, Any] = {}
    for phase in PHASES:
        phase_rows = [
            result["phases"][phase] for _, result in results
            if result["phases"].get(phase, {}).get("n_samples")
        ]
        if not phase_rows:
            phases[phase] = {"n_combos": 0}
            continue
        phases[phase] = {
            "n_combos": len(phase_rows),
            "n_samples": phase_rows[0]["n_samples"],
            "n_flights": phase_rows[0]["n_flights"],
        }
        for metric, key in (
            ("bus_power_w", "bus_power_w"),
            ("bus_current_a", "bus_current_a"),
            ("max_motor_current_a", "max_motor_current_a"),
            ("c_rate", "c_rate"),
        ):
            stats = [row[key] for row in phase_rows]
            phases[phase][metric] = {
                quantile: {
                    "min": min(item[quantile] for item in stats),
                    "max": max(item[quantile] for item in stats),
                }
                for quantile in METRICS
            }
        phases[phase]["combos_with_esc_over_80a"] = sum(
            1 for row in phase_rows if row.get("esc_over_current_samples"))

    peaks = {
        "bus_current_a": {
            "min": min(result["peak_bus_current_a"] for _, result in results),
            "max": max(result["peak_bus_current_a"] for _, result in results),
        },
        "bus_power_w": {
            "min": min(result["peak_bus_power_w"] for _, result in results),
            "max": max(result["peak_bus_power_w"] for _, result in results),
        },
        "motor_current_a": {
            "min": min(result["peak_motor_current_a"] for _, result in results),
            "max": max(result["peak_motor_current_a"] for _, result in results),
        },
    }
    endurance_rows = [
        result["fw_cruise_endurance"] for _, result in results
        if result.get("fw_cruise_endurance")
    ]
    endurance = {}
    if endurance_rows:
        for key in ("nominal_minutes", "usable_80pct_minutes",
                    "px4_floor_80pct_minutes"):
            values = [row[key] for row in endurance_rows if row.get(key) is not None]
            if values:
                endurance[key] = {"min": min(values), "max": max(values)}
        p50 = [row["p50_power_w"] for row in endurance_rows if row.get("p50_power_w")]
        if p50:
            endurance["p50_power_w"] = {"min": min(p50), "max": max(p50)}

    return {
        "n_combos": len(results),
        "phases": phases,
        "peaks": peaks,
        "combos_any_esc_over_80a": sum(
            1 for _, result in results if result["any_esc_over_current"]),
        "combos_peak_bus_over_80a": sum(
            1 for _, result in results if result["peak_bus_current_a"] > 80.0),
        "combos_with_terminal_voltage_exceeds_bus": sum(
            1 for _, result in results if result["terminal_voltage_exceeds_bus_samples"]),
        "endurance": endurance,
    }


def _format_range(values: dict[str, float] | None, digits: int = 1) -> str:
    if not values:
        return "-"
    return f"{values['min']:.{digits}f}..{values['max']:.{digits}f}"


def render_sweep(
    mode: str,
    axes: dict[str, list[float]],
    envelope: dict[str, Any],
    rejected: int,
) -> str:
    lines = [f"## {mode}: assumption envelope", ""]
    lines.extend([
        "",
        f"Axes: {', '.join(f'{name}={values}' for name, values in axes.items())}",
        f"Combos evaluated: {envelope['n_combos']}; rejected: {rejected}",
        "",
        "## Envelope of per-phase statistics",
        "",
        "| phase | P_bus W p50 | P_bus W p95 | P_bus W max | "
        "I_bus A p95 | max motor A p95 | C-rate p95 | combos with ESC>80 A |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    for phase in PHASES:
        row = envelope["phases"][phase]
        if not row.get("n_combos"):
            lines.append(f"| {phase} | 0 | - | - | - | - | - | - |")
            continue
        lines.append(
            f"| {phase} | {_format_range(row['bus_power_w']['p50'])} | "
            f"{_format_range(row['bus_power_w']['p95'])} | "
            f"{_format_range(row['bus_power_w']['max'])} | "
            f"{_format_range(row['bus_current_a']['p95'])} | "
            f"{_format_range(row['max_motor_current_a']['p95'])} | "
            f"{_format_range(row['c_rate']['p95'], 2)} | "
            f"{row['combos_with_esc_over_80a']}/{row['n_combos']} |")
    peaks = envelope["peaks"]
    lines.extend([
        "",
        "## Peak and limit envelope",
        "",
        f"- Peak bus current: {_format_range(peaks['bus_current_a'])} A "
        f"({envelope['combos_peak_bus_over_80a']}/{envelope['n_combos']} combos > 80 A)",
        f"- Peak bus power: {_format_range(peaks['bus_power_w'], 0)} W",
        f"- Peak per-motor current: {_format_range(peaks['motor_current_a'])} A "
        f"({envelope['combos_any_esc_over_80a']}/{envelope['n_combos']} > 80 A)",
        "- Combinations with required motor voltage above the available bus: "
        f"{envelope['combos_with_terminal_voltage_exceeds_bus']}/{envelope['n_combos']} "
        "(unclipped demand, not necessarily achievable).",
        "",
        "## FW cruise endurance at 6600 mAh",
        "",
        f"- P50 bus power: {_format_range(envelope['endurance'].get('p50_power_w'))} W",
        f"- Nominal (97.68 Wh): {_format_range(envelope['endurance'].get('nominal_minutes'))} min",
        f"- 80% of nominal: {_format_range(envelope['endurance'].get('usable_80pct_minutes'))} min",
        f"- 80% of PX4 3.6 V floor (95.04 Wh): "
        f"{_format_range(envelope['endurance'].get('px4_floor_80pct_minutes'))} min",
    ])
    return "\n".join(lines)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--params-json", type=Path, required=True)
    parser.add_argument("--source", type=Path, action="append",
                        help="ULog file or directory (repeatable)")
    parser.add_argument("--omega-source", choices=("auto", "esc_rpm", "actuator_motors"),
                        default="auto")
    parser.add_argument("--esc-rpm-unit", choices=("auto", "rad_s", "rpm"), default="auto")
    parser.add_argument("--initial-soc", type=float, default=1.0)
    parser.add_argument("--mode", choices=("oat", "grid", "both"), default="both")
    parser.add_argument("--max-combos", type=int, default=256)
    parser.add_argument("--json-out", type=Path)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    document = _read_document(args.params_json)
    merged = _merged_reference(document)
    params, missing = params_from_mapping(merged)
    if missing:
        print("# X1 motor parameter sweep — reference parameters incomplete")
        print()
        print("Missing required parameters: " + ", ".join(missing))
        print("Fill sweep.reference in the parameter JSON; no numbers are emitted.")
        return 2
    axes = _axes(document)
    grid_axes = _axes(document, "grid_axes") if document.get("sweep", {}).get("grid_axes") else None
    reference = _reference_values(params, document)
    if not axes or not set(axes) <= reference.keys() or (grid_axes and not set(grid_axes) <= reference.keys()):
        print("sweep axes must be nonempty and each have a reference value")
        return 2

    sources = args.source or list(DEFAULT_SOURCES)
    logs = discover_logs(sources)
    if not math.isfinite(args.initial_soc) or not 0.0 < args.initial_soc <= 1.0:
        print("--initial-soc must be in (0, 1]")
        return 2
    if not logs:
        print(f"no .ulg files under: {', '.join(str(path) for path in sources)}")
        return 1
    traces: list[FlightTrace] = []
    errors: dict[str, str] = {}
    for path in logs:
        try:
            trace = load_flight_trace(
                path,
                omega_source=args.omega_source,
                esc_rpm_unit=args.esc_rpm_unit,
                motor_count=params.motor_count,
            )
            if not trace.timestamps:
                raise ValueError("no powered, phase-classified samples")
            traces.append(trace)
        except Exception as exc:
            errors[str(path)] = str(exc)

    if errors:
        for path, error in errors.items():
            print(f"{path}: {error}")
        return 1

    modes = ("oat", "grid") if args.mode == "both" else (args.mode,)
    payload: dict[str, Any] = {
        "basis": SWEEP_BASIS,
        "sources": [str(path) for path in sources],
        "n_logs": len(logs),
        "n_traces": len(traces),
        "flight_errors": errors,
        "reference": reference,
        "initial_soc": args.initial_soc,
        "omega_sources": sorted({trace.speed_source for trace in traces}),
        "modes": {},
    }
    source_desc = ", ".join(str(path) for path in sources)
    output_lines = [
        "# X1 motor parameter sweep (ASSUMED_PARAMS_SWEEP)",
        "",
        f"Sources: {source_desc}",
        f"ULogs: {len(logs)} input, {len(errors)} failed, {len(traces)} traces",
        "",
    ]
    cache: dict[tuple[tuple[str, float], ...], dict[str, Any] | str] = {}

    for mode in modes:
        mode_axes = grid_axes if mode == "grid" and grid_axes else axes
        combos = _combos(mode, reference, mode_axes)
        if len(combos) > args.max_combos:
            print(f"{mode} sweep would evaluate {len(combos)} combos, "
                  f"above --max-combos={args.max_combos}")
            return 2
        results: list[tuple[dict[str, float], dict[str, Any]]] = []
        rejected = []
        for combo in combos:
            key = tuple(sorted(combo.items()))
            if key not in cache:
                combo_params, speed = _params_for(params, combo)
                try:
                    cache[key] = _evaluate(traces, combo_params, speed, args.initial_soc)
                except ValueError as exc:
                    if not str(exc).startswith(("no physical bus current:", "soc must be")):
                        raise
                    cache[key] = str(exc)
            outcome = cache[key]
            if isinstance(outcome, str):
                rejected.append({"combo": combo, "error": outcome})
            else:
                results.append((combo, outcome))
        if not results:
            print(f"{mode}: all {len(combos)} combinations rejected: {rejected}")
            return 2
        envelope = _envelope(results)
        voltage_feasible = [
            row for row in results if not row[1]["terminal_voltage_exceeds_bus_samples"]
        ]
        payload["modes"][mode] = {
            "combos": combos,
            "rejected": rejected,
            "envelope": envelope,
            "voltage_feasible_envelope": _envelope(voltage_feasible) if voltage_feasible else None,
        }
        output_lines.append(render_sweep(mode, mode_axes, envelope, len(rejected)))
        output_lines.append(
            f"Combos without voltage infeasibility at any classified sample: "
            f"{len(voltage_feasible)}/{len(combos)} (see voltage_feasible_envelope in JSON)."
        )
        output_lines.append("")

    markdown = "\n".join(output_lines)
    print(markdown)
    if args.json_out:
        args.json_out.write_text(
            json.dumps(payload, indent=2, sort_keys=True, allow_nan=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
