#!/usr/bin/env python3
"""Emit an ASSUMED_SIM electrical JSONL sidecar for an X1 fwrtl ULog."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from dataclasses import replace
from pathlib import Path
from tempfile import NamedTemporaryFile

if __package__:
    from .analyze_x1_fw_power_electrical import (
        MAX_INTEGRATION_GAP_S,
        load_flight_trace,
        params_from_mapping,
    )
    from .analyze_x1_motor_param_sweep import (
        _axes,
        _combos,
        _merged_reference,
        _params_for,
        _read_document,
        _reference_values,
    )
else:
    from analyze_x1_fw_power_electrical import (
        MAX_INTEGRATION_GAP_S,
        load_flight_trace,
        params_from_mapping,
    )
    from analyze_x1_motor_param_sweep import (
        _axes,
        _combos,
        _merged_reference,
        _params_for,
        _read_document,
        _reference_values,
    )

from multidetect.sim_teacher.x1_motor_electrical import SWEEP_BASIS, bus_state_from_speeds

BASIS = "ASSUMED_SIM"
PX4_COMMIT = "53afcc82b2a51a90424ff7e2c35583e491587eb5"
PX4_MOTOR_PARAMS = {
    "CA_ROTOR_COUNT": 4,
    **{f"SIM_GZ_EC_FUNC{i}": i + 100 for i in range(1, 5)},
    **{f"SIM_GZ_EC_MIN{i}": 0 for i in range(1, 5)},
    **{f"SIM_GZ_EC_MAX{i}": 1100 for i in range(1, 5)},
}
PX4_PACK_PARAMS = (
    "BAT1_N_CELLS", "BAT1_CAPACITY", "BAT1_V_CHARGED", "BAT1_V_EMPTY", "BAT1_R_INTERNAL",
)


def missing_telemetry_audit(ulog):
    """Audit which electrical fields are missing/sentinel in the source ULog."""
    by_name = {topic.name: topic.data for topic in ulog.data_list}
    audit = {}
    esc = by_name.get("esc_status")
    if esc is not None:
        audit["esc_voltage_all_zero"] = all(
            all(float(v) == 0.0 for v in esc.get(f"esc[{i}].esc_voltage", ()))
            for i in range(4)
        )
        audit["esc_current_all_zero"] = all(
            all(float(v) == 0.0 for v in esc.get(f"esc[{i}].esc_current", ()))
            for i in range(4)
        )
        audit["esc_power_all_zero"] = all(
            all(int(v) == 0 for v in esc.get(f"esc[{i}].esc_power", ()))
            for i in range(4)
        )
    bat = by_name.get("battery_status")
    if bat is not None:
        currents = [float(v) for v in bat.get("current_a", ())]
        discharged = [float(v) for v in bat.get("discharged_mah", ())]
        audit["battery_current_a_all_invalid"] = bool(currents) and all(v == -1.0 for v in currents)
        audit["battery_discharged_mah_all_zero"] = bool(discharged) and all(
            v == 0.0 for v in discharged
        )
    return audit


def px4_config(ulog):
    """Bind the rad/s interpretation to the audited firmware and X1 output mapping."""
    if ulog.msg_info_dict.get("ver_sw") != PX4_COMMIT:
        raise ValueError(f"ULog ver_sw must be {PX4_COMMIT}")
    esc_topics = [topic for topic in ulog.data_list if topic.name == "esc_status"]
    if len(esc_topics) != 1 or esc_topics[0].multi_id != 0:
        raise ValueError("expected exactly one esc_status stream (instance 0)")
    config = {}
    for name in (*PX4_MOTOR_PARAMS, *PX4_PACK_PARAMS):
        value = ulog.initial_parameters.get(name)
        if not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError(f"missing or invalid ULog initial parameter {name}")
        config[name] = value
    for name, expected in PX4_MOTOR_PARAMS.items():
        if config[name] != expected:
            raise ValueError(f"ULog {name} must be {expected} for X1")
    for _, name, value in ulog.changed_parameters:
        if name in config and value != config[name]:
            raise ValueError(f"ULog changes {name}; one mapping/pack per trace is required")
    cells = config["BAT1_N_CELLS"]
    if cells != 4 or config["BAT1_CAPACITY"] <= 0 or config["BAT1_V_EMPTY"] <= 0:
        raise ValueError("expected a 4S X1 battery with positive capacity and voltage endpoints")
    return config


def sweep_point(document, mode, index, config):
    base, missing = params_from_mapping(_merged_reference(document))
    if missing:
        raise ValueError(f"incomplete sweep.reference: {', '.join(missing)}")
    if document.get("sweep", {}).get("basis") != SWEEP_BASIS:
        raise ValueError(f"expected an {SWEEP_BASIS} parameter document")
    reference = _reference_values(base, document)
    if mode == "reference":
        combos = [reference]
    else:
        key = "grid_axes" if mode == "grid" and document["sweep"].get("grid_axes") else "axes"
        axes = _axes(document, key)
        if not axes or not axes.keys() <= reference.keys():
            raise ValueError("sweep axes must be nonempty and have reference values")
        combos = _combos(mode, reference, axes)
    if not 0 <= index < len(combos):
        raise ValueError(f"--combo-index must be in [0, {len(combos) - 1}]")
    combo = combos[index]
    if not {"motor_constant", "moment_constant_m"} <= combo.keys():
        raise ValueError("provide both Gazebo motor_constant and moment_constant_m")
    params, speed = _params_for(base, combo)
    empty_v = config["BAT1_V_EMPTY"]
    full_v = config["BAT1_V_CHARGED"]
    nominal_v = min(max(params.pack.nominal_cell_v, empty_v), full_v)
    pack = replace(
        params.pack,
        cells=int(config["BAT1_N_CELLS"]),
        parallel=1,  # Equivalent pack using PX4's total capacity.
        capacity_mah_per_pack=config["BAT1_CAPACITY"],
        nominal_cell_v=nominal_v,
        full_cell_v=full_v,
        empty_cell_v=empty_v,
    )
    cell_r = config["BAT1_R_INTERNAL"]
    resistance = cell_r * pack.cells if cell_r >= 0 else params.pack_internal_resistance_ohm
    params = replace(params, motor_count=4, pack=pack, pack_internal_resistance_ohm=resistance)
    params.require_complete()
    return params, speed, combo, len(combos)


def _applied_power_pct(terminal_v, bus_v):
    """Map V_m / V_bus to PX4 EscReport.esc_power int8 [0, 100]% (duty proxy, not watts)."""
    if bus_v is None or bus_v <= 0.0:
        return None
    ratio = min(max(terminal_v / bus_v, 0.0), 1.0)
    return int(round(ratio * 100.0))


def sample(t_s, phase, omega, soc, params, speed, *, discharged_mah=None):
    kwargs = {
        "motor_constant": speed["motor_constant"],
        "moment_constant": speed["moment_constant_m"],
    }
    soc_exhausted = soc < 0.0
    eval_soc = 0.0 if soc_exhausted else soc
    has_bus_solution = not soc_exhausted
    bus_solution = "soc_exhausted" if soc_exhausted else "solved"
    try:
        state = bus_state_from_speeds(omega, soc=eval_soc, params=params, **kwargs)
    except ValueError as exc:
        if not str(exc).startswith("no physical bus current:"):
            raise
        has_bus_solution = False
        bus_solution = "no_physical_root"
        # Zero R leaves terminal/ESC demand unchanged. Discard its bus V and I.
        ideal_pack = replace(params, pack_internal_resistance_ohm=0.0)
        state = bus_state_from_speeds(omega, soc=eval_soc, params=ideal_pack, **kwargs)
    bus_v = state.bus_voltage_v if has_bus_solution else None
    bus_i = state.bus_current_a if has_bus_solution else None
    esc_demand = [power / params.esc_eff for power in state.per_motor_electrical_power_w]
    insufficient_voltage = (
        max(state.per_motor_terminal_voltage_v) > bus_v if bus_v is not None else None
    )
    motors = [
        {
            "actuator_function": 101 + i,
            "terminal_voltage_v": state.per_motor_terminal_voltage_v[i],
            "equivalent_current_a": state.per_motor_current_a[i],
            "terminal_electrical_power_w": state.per_motor_electrical_power_w[i],
            "esc_input_voltage_v": bus_v,
            "esc_input_current_a": power / bus_v if bus_v is not None else None,
            "esc_input_demand_power_w": power,
            "esc_applied_power_pct": _applied_power_pct(
                state.per_motor_terminal_voltage_v[i], bus_v
            ),
            "esc_over_current": state.esc_over_current[i],
        }
        for i, power in enumerate(esc_demand)
    ]
    return {
        "kind": "sample",
        "basis": BASIS,
        "timestamp_us": round(t_s * 1e6),
        "phase": phase,
        "soc": soc,
        "energy_exhausted": soc_exhausted,
        "discharged_mah": discharged_mah,
        "command_speed_rad_s": list(omega),
        "bus_solution": bus_solution,
        "bus_voltage_v": bus_v,
        "bus_current_a": bus_i,
        "bus_demand_power_w": state.bus_power_w,
        "c_rate": state.c_rate if has_bus_solution else None,
        "c_rate_over_limit": state.c_rate_over_limit if has_bus_solution else None,
        "esc_any_over_current": state.esc_any_over_current,
        "motor_terminal_voltage_exceeds_bus": insufficient_voltage,
        "motors": motors,
        "px4_shadow_telemetry": {
            "basis": BASIS,
            "esc_status": [
                {
                    "actuator_function": m["actuator_function"],
                    "esc_rpm_command_rad_s": omega[i],
                    "esc_voltage": m["esc_input_voltage_v"],
                    "esc_current": m["esc_input_current_a"],
                    "esc_power": m["esc_applied_power_pct"],
                }
                for i, m in enumerate(motors)
            ],
            "battery_status": {
                "voltage_v": bus_v,
                "current_a": bus_i,
                "power_w": state.bus_power_w if has_bus_solution else None,
                "remaining": soc,
                "discharged_mah": discharged_mah,
            },
        },
    }


def write_trace(source, params_json, output, soc, mode, index, *, soc_mode="fixed"):
    from pyulog import ULog

    if not math.isfinite(soc) or not 0.0 <= soc <= 1.0:
        raise ValueError("--soc must be in [0, 1]")
    if soc_mode not in ("fixed", "integrated"):
        raise ValueError("--soc-mode must be 'fixed' or 'integrated'")
    ulog = ULog(str(source), message_name_filter_list=["esc_status", "battery_status"])
    config = px4_config(ulog)
    missing_audit = missing_telemetry_audit(ulog)
    document = _read_document(params_json)
    params, speed, combo, combo_count = sweep_point(document, mode, index, config)
    trace = load_flight_trace(source, omega_source="esc_rpm", esc_rpm_unit="rad_s", motor_count=4)
    if not trace.timestamps:
        raise ValueError("no powered, phase-classified ESC samples")
    with source.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest() if hasattr(
            hashlib, "file_digest"
        ) else _sha256_stream(stream)
    r_basis = (
        "PX4_CONFIG_PER_CELL_TIMES_CELL_COUNT"
        if config["BAT1_R_INTERNAL"] >= 0 else SWEEP_BASIS
    )
    header = {
        "kind": "header",
        "schema": "x1_sitl_electrical_trace/v1",
        "basis": BASIS,
        "sweep_basis": SWEEP_BASIS,
        "input_ulog": str(source.resolve()),
        "input_ulog_sha256": digest,
        "input_px4_ver_sw": PX4_COMMIT,
        "speed_source": "GZ bridge esc_status.esc_rpm command echo, rad/s",
        "scope": "powered phase-classified samples",
        "soc_mode": soc_mode,
        "fixed_soc_assumed": soc if soc_mode == "fixed" else None,
        "initial_soc_assumed": soc,
        "px4_initial_parameters": config,
        "source_telemetry_missing_fields": missing_audit,
        "parameter_provenance": {
            "motor_count": "PX4_ULOG_INITIAL_PARAM",
            "pack.cells": "PX4_ULOG_INITIAL_PARAM",
            "pack.capacity_mah": "PX4_ULOG_INITIAL_PARAM",
            "pack.full_cell_v": "PX4_ULOG_INITIAL_PARAM",
            "pack.empty_cell_v": "PX4_ULOG_INITIAL_PARAM",
            "pack_internal_resistance_ohm": r_basis,
            "kv_rpm_per_v": SWEEP_BASIS,
            "rm_ohm": SWEEP_BASIS,
            "i0_a": SWEEP_BASIS,
            "esc_eff": SWEEP_BASIS,
            "motor_constant": "GAZEBO_SDF_OR_SWEEP",
            "moment_constant_m": "GAZEBO_SDF_OR_SWEEP",
        },
        "pack_resistance_basis": (
            "PX4_CONFIG_PER_CELL_TIMES_CELL_COUNT"
            if config["BAT1_R_INTERNAL"] >= 0 else BASIS
        ),
        "effective_pack_internal_resistance_ohm": params.pack_internal_resistance_ohm,
        "sweep_mode": mode,
        "sweep_index": index,
        "sweep_point_count": combo_count,
        "sweep_values": combo,
    }
    # Publish only a complete JSONL file, with no replacement of any existing path.
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=output.parent, delete=False) as stream:
        temporary_path = Path(stream.name)
        try:
            stream.write(json.dumps(header, allow_nan=False) + "\n")
            current_soc = soc
            discharged_mah = 0.0 if soc_mode == "integrated" else None
            previous_t = None
            for t_s, phase, omega in zip(trace.timestamps, trace.phases, trace.omegas, strict=True):
                if any(value > 1100 for value in omega):
                    raise ValueError("ESC command exceeds the audited 1100 rad/s limit")
                row = sample(
                    t_s,
                    phase,
                    omega,
                    current_soc,
                    params,
                    speed,
                    discharged_mah=discharged_mah,
                )
                stream.write(json.dumps(row, allow_nan=False) + "\n")
                if soc_mode == "integrated":
                    if (
                        previous_t is not None
                        and row["bus_current_a"] is not None
                        and 0.0 < t_s - previous_t <= MAX_INTEGRATION_GAP_S
                    ):
                        delta_mah = row["bus_current_a"] * (t_s - previous_t) / 3.6
                        discharged_mah += delta_mah
                        current_soc -= delta_mah / params.pack.total_capacity_mah
                    previous_t = t_s
            stream.close()
            os.link(temporary_path, output)
        finally:
            temporary_path.unlink()
    return len(trace.timestamps)


def _sha256_stream(stream):
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1 << 20), b""):
        digest.update(chunk)
    return digest.hexdigest()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True, help="one fwrtl-53afcc82-r1 ULog")
    parser.add_argument("--params-json", type=Path, required=True, help="existing sweep document")
    parser.add_argument("--trace-out", type=Path, required=True, help="new JSONL path")
    parser.add_argument("--soc", type=float, required=True, help="assumed pack SOC (0..1)")
    parser.add_argument(
        "--soc-mode",
        choices=("fixed", "integrated"),
        default="fixed",
        help="keep SOC fixed at --soc or integrate coulomb discharge across gaps <= 5 s",
    )
    parser.add_argument("--mode", choices=("reference", "oat", "grid"), default="reference")
    parser.add_argument("--combo-index", type=int, default=0, help="zero-based sweep point index")
    args = parser.parse_args(argv)
    try:
        count = write_trace(
            args.source,
            args.params_json,
            args.trace_out,
            args.soc,
            args.mode,
            args.combo_index,
            soc_mode=args.soc_mode,
        )
    except (OSError, ValueError) as exc:
        parser.exit(2, f"{parser.prog}: {exc}\n")
    print(f"{BASIS}: {count} samples -> {args.trace_out.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
