"""Unit tests for the X1 SITL electrical sidecar trace emitter.

All numeric motor/ESC/battery parameters below are explicit test inputs, not
measured X1 hardware constants.
"""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path

import pytest

from scripts import analyze_x1_fw_power_electrical as replay
from scripts import trace_x1_sitl_electrical as trace_mod


def _valid_initial_params(**overrides):
    params = {
        "CA_ROTOR_COUNT": 4,
        "SIM_GZ_EC_FUNC1": 101,
        "SIM_GZ_EC_FUNC2": 102,
        "SIM_GZ_EC_FUNC3": 103,
        "SIM_GZ_EC_FUNC4": 104,
        "SIM_GZ_EC_MIN1": 0,
        "SIM_GZ_EC_MIN2": 0,
        "SIM_GZ_EC_MIN3": 0,
        "SIM_GZ_EC_MIN4": 0,
        "SIM_GZ_EC_MAX1": 1100,
        "SIM_GZ_EC_MAX2": 1100,
        "SIM_GZ_EC_MAX3": 1100,
        "SIM_GZ_EC_MAX4": 1100,
        "BAT1_N_CELLS": 4,
        "BAT1_CAPACITY": 5000.0,
        "BAT1_V_CHARGED": 4.2,
        "BAT1_V_EMPTY": 3.6,
        "BAT1_R_INTERNAL": -1.0,
    }
    params.update(overrides)
    return params


def _fake_ulog(
    *,
    ver_sw: str = trace_mod.PX4_COMMIT,
    initial_params: dict | None = None,
    changed_params: list | None = None,
    esc_voltage: float = 0.0,
    esc_current: float = 0.0,
    esc_power: int = 0,
    bat_current: float = -1.0,
    bat_discharged: float = 0.0,
    esc_topics_count: int = 1,
    esc_multi_id: int = 0,
):
    esc_data = {
        "timestamp": [1_000_000, 2_000_000],
        **{f"esc[{i}].esc_rpm": [600.0, 700.0] for i in range(4)},
        **{f"esc[{i}].esc_voltage": [esc_voltage, esc_voltage] for i in range(4)},
        **{f"esc[{i}].esc_current": [esc_current, esc_current] for i in range(4)},
        **{f"esc[{i}].esc_power": [esc_power, esc_power] for i in range(4)},
    }
    bat_data = {
        "timestamp": [1_000_000, 2_000_000],
        "current_a": [bat_current, bat_current],
        "discharged_mah": [bat_discharged, bat_discharged],
    }
    topics = [
        types.SimpleNamespace(name="esc_status", multi_id=esc_multi_id, data=esc_data)
        for _ in range(esc_topics_count)
    ]
    topics.append(types.SimpleNamespace(name="battery_status", multi_id=0, data=bat_data))
    return types.SimpleNamespace(
        msg_info_dict={"ver_sw": ver_sw},
        initial_parameters=initial_params if initial_params is not None else _valid_initial_params(),
        changed_parameters=changed_params if changed_params is not None else [],
        data_list=topics,
    )


def _sweep_document(*, basis: str = "ASSUMED_PARAMS_SWEEP"):
    return {
        "motor_electrical": {
            "motor_count": 4,
            "kv_rpm_per_v": None,
            "rm_ohm": None,
            "i0_a": None,
            "esc_eff": None,
            "esc_max_current_a": 80.0,
            "pack_internal_resistance_ohm": None,
            "pack_max_discharge_c": None,
            "pack": {
                "cells": 4,
                "parallel": 2,
                "capacity_mah_per_pack": 3300.0,
                "nominal_cell_v": 3.7,
                "full_cell_v": 4.2,
                "empty_cell_v": 3.6,
            },
        },
        "gazebo": {
            "motorConstant": 1.3388429752066115e-05,
            "momentConstant": 0.025,
        },
        "sweep": {
            "basis": basis,
            "reference": {
                "kv_rpm_per_v": 880.0,
                "rm_ohm": 0.08,
                "i0_a": 0.8,
                "esc_eff": 0.95,
                "pack_internal_resistance_ohm": 0.02,
                "moment_constant_m": 0.018,
            },
            "axes": {
                "kv_rpm_per_v": [700.0, 880.0, 1000.0],
                "pack_internal_resistance_ohm": [0.005, 0.02, 0.05],
            },
            "grid_axes": {
                "kv_rpm_per_v": [700.0, 1000.0],
                "pack_internal_resistance_ohm": [0.005, 0.05],
            },
        },
    }


def test_px4_config_validates_firmware_mapping_and_immutability() -> None:
    cfg = trace_mod.px4_config(_fake_ulog())
    assert cfg["CA_ROTOR_COUNT"] == 4
    assert cfg["BAT1_CAPACITY"] == 5000.0

    with pytest.raises(ValueError, match="ver_sw"):
        trace_mod.px4_config(_fake_ulog(ver_sw="deadbeef"))

    with pytest.raises(ValueError, match="esc_status"):
        trace_mod.px4_config(_fake_ulog(esc_topics_count=2))

    with pytest.raises(ValueError, match="esc_status"):
        trace_mod.px4_config(_fake_ulog(esc_multi_id=1))

    with pytest.raises(ValueError, match="SIM_GZ_EC_MAX1"):
        trace_mod.px4_config(_fake_ulog(initial_params=_valid_initial_params(SIM_GZ_EC_MAX1=1000)))

    with pytest.raises(ValueError, match="changes BAT1_CAPACITY"):
        trace_mod.px4_config(_fake_ulog(changed_params=[(100, "BAT1_CAPACITY", 6600.0)]))

    with pytest.raises(ValueError, match="4S X1 battery"):
        trace_mod.px4_config(_fake_ulog(initial_params=_valid_initial_params(BAT1_N_CELLS=6)))


def test_missing_telemetry_audit_flags_sentinels_and_populated_values() -> None:
    missing = trace_mod.missing_telemetry_audit(_fake_ulog())
    assert missing == {
        "esc_voltage_all_zero": True,
        "esc_current_all_zero": True,
        "esc_power_all_zero": True,
        "battery_current_a_all_invalid": True,
        "battery_discharged_mah_all_zero": True,
    }
    populated = trace_mod.missing_telemetry_audit(
        _fake_ulog(esc_voltage=15.8, esc_current=7.2, esc_power=42, bat_current=28.8, bat_discharged=12.5)
    )
    assert all(flag is False for flag in populated.values())


def test_sweep_point_binds_px4_pack_and_respects_r_internal_override() -> None:
    doc = _sweep_document()
    cfg_est = _valid_initial_params(BAT1_R_INTERNAL=-1.0)
    params_est, speed, combo, count = trace_mod.sweep_point(doc, "grid", 0, cfg_est)
    assert count == 4
    assert params_est.pack.total_capacity_mah == pytest.approx(5000.0)
    assert params_est.pack_internal_resistance_ohm == pytest.approx(combo["pack_internal_resistance_ohm"])
    assert speed["motor_constant"] == pytest.approx(1.3388429752066115e-05)

    cfg_explicit = _valid_initial_params(BAT1_R_INTERNAL=0.008)
    params_explicit, _, _, _ = trace_mod.sweep_point(doc, "reference", 0, cfg_explicit)
    assert params_explicit.pack_internal_resistance_ohm == pytest.approx(0.032)

    with pytest.raises(ValueError, match="ASSUMED_PARAMS_SWEEP"):
        trace_mod.sweep_point(_sweep_document(basis="MEASURED"), "reference", 0, cfg_est)

    with pytest.raises(ValueError, match="--combo-index"):
        trace_mod.sweep_point(doc, "grid", 4, cfg_est)


def test_sample_shadow_telemetry_conserves_bus_current_and_handles_infeasibility() -> None:
    doc = _sweep_document()
    cfg = _valid_initial_params()
    params, speed, _, _ = trace_mod.sweep_point(doc, "reference", 0, cfg)

    row = trace_mod.sample(12.5, "fw_cruise", (620.0, 620.0, 610.0, 610.0), 0.8, params, speed)
    assert row["basis"] == "ASSUMED_SIM"
    assert row["bus_solution"] == "solved"
    assert row["timestamp_us"] == 12_500_000
    assert row["bus_voltage_v"] > 0.0
    assert row["bus_current_a"] > 0.0

    # EscBattery compatibility: sum(esc_current) == bus_current_a and esc_voltage == bus_voltage_v
    shadow = row["px4_shadow_telemetry"]
    assert shadow["basis"] == "ASSUMED_SIM"
    esc_currents = [m["esc_current"] for m in shadow["esc_status"]]
    assert sum(esc_currents) == pytest.approx(row["bus_current_a"], rel=1e-12)
    assert all(m["esc_voltage"] == pytest.approx(row["bus_voltage_v"]) for m in shadow["esc_status"])
    assert all(0 <= m["esc_power"] <= 100 for m in shadow["esc_status"])
    assert shadow["battery_status"]["voltage_v"] == pytest.approx(row["bus_voltage_v"])
    assert shadow["battery_status"]["current_a"] == pytest.approx(row["bus_current_a"])
    assert shadow["battery_status"]["power_w"] == pytest.approx(row["bus_demand_power_w"])

    # No physical root (very large R_int): bus V/I discarded, demand power retained
    extreme = trace_mod.replace(params, pack_internal_resistance_ohm=2.0)
    unsolved = trace_mod.sample(13.0, "fw_climb", (1100.0,) * 4, 0.1, extreme, speed)
    assert unsolved["bus_solution"] == "no_physical_root"
    assert unsolved["bus_voltage_v"] is None
    assert unsolved["bus_current_a"] is None
    assert unsolved["bus_demand_power_w"] > 0.0
    assert unsolved["px4_shadow_telemetry"]["battery_status"]["voltage_v"] is None
    assert all(m["esc_power"] is None for m in unsolved["px4_shadow_telemetry"]["esc_status"])

    # Exhausted SOC: flagged explicitly, not clamped to zero
    exhausted = trace_mod.sample(14.0, "fw_cruise", (600.0,) * 4, -0.05, params, speed, discharged_mah=5250.0)
    assert exhausted["bus_solution"] == "soc_exhausted"
    assert exhausted["energy_exhausted"] is True
    assert exhausted["soc"] == pytest.approx(-0.05)
    assert exhausted["bus_voltage_v"] is None


def test_write_trace_fixed_and_integrated_modes_and_non_overwrite(tmp_path: Path, monkeypatch) -> None:
    ulog_path = tmp_path / "flight.ulg"
    ulog_path.write_bytes(b"synthetic-ulog-bytes")
    params_path = tmp_path / "params.json"
    params_path.write_text(json.dumps(_sweep_document()), encoding="utf-8")

    fake_ulog = _fake_ulog()
    fake_pyulog = types.ModuleType("pyulog")
    fake_pyulog.ULog = lambda *_a, **_kw: fake_ulog  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pyulog", fake_pyulog)

    synthetic_trace = replay.FlightTrace(
        flight="synthetic/ep0",
        timestamps=[10.0, 12.0, 25.0, 27.0],  # 2 s gap, 13 s gap (>5s skipped), 2 s gap
        phases=["fw_cruise", "fw_cruise", "fw_climb", "transition"],
        omegas=[(600.0,) * 4, (600.0,) * 4, (900.0,) * 4, (800.0,) * 4],
        speed_source="esc_status.esc_rpm (rad_s)",
    )
    monkeypatch.setattr(trace_mod, "load_flight_trace", lambda *_a, **_kw: synthetic_trace)

    fixed_out = tmp_path / "fixed.jsonl"
    count = trace_mod.write_trace(ulog_path, params_path, fixed_out, 0.8, "reference", 0)
    assert count == 4
    lines = [json.loads(line) for line in fixed_out.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 5
    header, samples = lines[0], lines[1:]
    assert header["schema"] == "x1_sitl_electrical_trace/v1"
    assert header["basis"] == "ASSUMED_SIM"
    assert header["sweep_basis"] == "ASSUMED_PARAMS_SWEEP"
    assert header["soc_mode"] == "fixed"
    assert header["fixed_soc_assumed"] == 0.8
    assert header["source_telemetry_missing_fields"]["battery_current_a_all_invalid"] is True
    assert header["parameter_provenance"]["kv_rpm_per_v"] == "ASSUMED_PARAMS_SWEEP"
    assert header["parameter_provenance"]["pack.cells"] == "PX4_ULOG_INITIAL_PARAM"
    assert all(row["soc"] == 0.8 and row["discharged_mah"] is None for row in samples)

    # Atomic non-overwrite guard
    with pytest.raises(FileExistsError):
        trace_mod.write_trace(ulog_path, params_path, fixed_out, 0.8, "reference", 0)

    # Integrated mode: integrates across <=5 s gaps, skips 13 s gap
    integ_out = tmp_path / "integrated.jsonl"
    rc = trace_mod.main([
        "--source", str(ulog_path),
        "--params-json", str(params_path),
        "--trace-out", str(integ_out),
        "--soc", "1.0",
        "--soc-mode", "integrated",
        "--mode", "grid",
        "--combo-index", "1",
    ])
    assert rc == 0
    integ_lines = [json.loads(line) for line in integ_out.read_text(encoding="utf-8").splitlines()]
    i_header, i_samples = integ_lines[0], integ_lines[1:]
    assert i_header["soc_mode"] == "integrated"
    assert i_header["fixed_soc_assumed"] is None
    assert i_samples[0]["discharged_mah"] == 0.0
    assert i_samples[1]["discharged_mah"] == 0.0  # gap 10->12 integrated after sample 1
    assert i_samples[2]["discharged_mah"] > 0.0
    # Gap 12->25 is 13 s (> 5 s), so sample 3 starts with same discharged_mah as sample 2
    assert i_samples[3]["discharged_mah"] == pytest.approx(i_samples[2]["discharged_mah"])
    assert i_samples[2]["soc"] < 1.0

    # Reject speed > 1100 rad/s
    bad_trace = replay.FlightTrace(
        flight="synthetic/bad",
        timestamps=[1.0],
        phases=["fw_cruise"],
        omegas=[(1200.0, 600.0, 600.0, 600.0)],
        speed_source="esc_status.esc_rpm (rad_s)",
    )
    monkeypatch.setattr(trace_mod, "load_flight_trace", lambda *_a, **_kw: bad_trace)
    with pytest.raises(ValueError, match="1100 rad/s"):
        trace_mod.write_trace(ulog_path, params_path, tmp_path / "bad.jsonl", 0.8, "reference", 0)
