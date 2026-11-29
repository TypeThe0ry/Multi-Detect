"""Offline-only tests for the X1 electrical replay/impact scripts."""

from __future__ import annotations

import pytest

from scripts import analyze_x1_battery_capacity_impact as impact
from scripts import analyze_x1_fw_power_electrical as replay


def test_battery_capacity_impact_matches_proof_layer_expectations() -> None:
    rows = {
        (row["fw_leg_power_w"], row["height_m"]): row
        for row in impact.build_rows()
    }
    expected = {
        (344.0, 50.0): (1097.0, 2287.0),
        (344.0, 85.0): (716.0, 1905.0),
        (344.0, 110.0): (443.0, 1633.0),
        (500.0, 50.0): (755.0, 1573.0),
        (500.0, 85.0): (493.0, 1311.0),
        (500.0, 110.0): (305.0, 1123.0),
    }
    for key, (old, new) in expected.items():
        assert rows[key]["old_74wh_m"] == pytest.approx(old, abs=1.0)
        assert rows[key]["new_9768wh_m"] == pytest.approx(new, abs=1.0)


def test_missing_parameter_checklist_has_no_numbers() -> None:
    params, missing = replay.params_from_mapping({})
    assert missing == params.missing_required()
    lines = "\n".join(replay.missing_param_lines(params))
    assert "kv_rpm_per_v" in lines
    assert "待" not in lines
    with pytest.raises(ValueError):
        params.require_complete()


def test_flat_and_nested_parameter_json_are_equivalent() -> None:
    flat = {
        "kv_rpm_per_v": 1000.0,
        "rm_ohm": 0.1,
        "i0_a": 1.0,
        "esc_eff": 0.9,
        "pack_internal_resistance_ohm": 0.01,
        "pack_max_discharge_c": 20.0,
    }
    nested = {"motor_electrical": flat, "pack": {"cells": 4, "parallel": 2,
                                                 "capacity_mah_per_pack": 3300.0}}
    flat_params, flat_missing = replay.params_from_mapping(flat)
    nested_params, nested_missing = replay.params_from_mapping(nested)
    assert not flat_missing and not nested_missing
    assert flat_params.pack.nominal_energy_wh == pytest.approx(97.68)
    assert nested_params.pack.nominal_energy_wh == pytest.approx(97.68)
    assert nested_params.kv_rpm_per_v == flat_params.kv_rpm_per_v


def test_phase_classifier_covers_fw_mc_and_transition() -> None:
    assert replay.classify_phase(
        state=4, since_transition_s=10.0, vz_mps=0.0,
        ground_speed_mps=15.0, true_airspeed_mps=15.0) == "fw_cruise"
    assert replay.classify_phase(
        state=4, since_transition_s=10.0, vz_mps=-2.0,
        ground_speed_mps=15.0, true_airspeed_mps=15.0) == "fw_climb"
    assert replay.classify_phase(
        state=3, since_transition_s=10.0, vz_mps=0.0,
        ground_speed_mps=0.2, true_airspeed_mps=0.0) == "mc_hover"
    assert replay.classify_phase(
        state=4, since_transition_s=1.0, vz_mps=0.0,
        ground_speed_mps=15.0, true_airspeed_mps=15.0) == "transition"
    assert replay.classify_phase(
        state=4, since_transition_s=10.0, vz_mps=0.0,
        ground_speed_mps=15.0, true_airspeed_mps=5.0) is None
