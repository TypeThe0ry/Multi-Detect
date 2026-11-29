"""Unit tests for the pure X1 motor electrical model.

The numeric fixture values below are explicitly test inputs, not X1 hardware
facts.  The only hardware facts asserted are the TT-provided 4S2P 3300 mAh
pack, the 80 A ESC limit and the Gazebo constants already committed in the
model SDF.
"""

from __future__ import annotations

import math

import pytest

from multidetect.sim_teacher.x1_motor_electrical import (
    GAZEBO_MOMENT_CONSTANT,
    GAZEBO_MOTOR_CONSTANT,
    SWEEP_BASIS,
    EnergyIntegral,
    MotorElectricalParams,
    PackParams,
    bus_state,
    bus_state_from_speeds,
    integrate_bus_states,
    integrate_energy,
    shaft_torque_nm_from_speed,
    sweep_bus_metrics,
    thrust_n_from_speed,
)

TEST_PARAMS = dict(
    kv_rpm_per_v=1000.0,
    rm_ohm=0.1,
    i0_a=1.0,
    esc_eff=0.9,
    pack_internal_resistance_ohm=0.01,
    pack_max_discharge_c=20.0,
)


def params(**changes) -> MotorElectricalParams:
    values = {**TEST_PARAMS, **changes}
    return MotorElectricalParams(**values)


def test_pack_defaults_are_the_tt_battery_fact() -> None:
    pack = PackParams()
    assert pack.total_capacity_mah == pytest.approx(6600.0)
    assert pack.total_capacity_ah == pytest.approx(6.6)
    assert pack.nominal_voltage_v == pytest.approx(14.8)
    assert pack.nominal_energy_wh == pytest.approx(97.68)
    assert pack.full_energy_wh == pytest.approx(110.88)
    assert pack.empty_energy_wh == pytest.approx(87.12)


def test_esc_limit_default_is_the_tt_fact_and_motor_constants_are_unknown() -> None:
    p = MotorElectricalParams()
    assert p.esc_max_current_a == 80.0
    assert p.motor_count == 4
    assert p.missing_required() == (
        "kv_rpm_per_v",
        "rm_ohm",
        "i0_a",
        "esc_eff",
        "pack_internal_resistance_ohm",
    )


def test_open_circuit_voltage_is_linear_between_cell_endpoints() -> None:
    pack = PackParams()
    assert pack.open_circuit_voltage_v(0.0) == pytest.approx(13.2)
    assert pack.open_circuit_voltage_v(0.5) == pytest.approx(15.0)
    assert pack.open_circuit_voltage_v(1.0) == pytest.approx(16.8)
    with pytest.raises(ValueError, match="soc"):
        pack.open_circuit_voltage_v(1.01)


@pytest.mark.parametrize("name", MotorElectricalParams.REQUIRED)
def test_each_missing_required_parameter_is_named(name: str) -> None:
    values = dict(TEST_PARAMS)
    values[name] = None
    with pytest.raises(ValueError, match=name):
        MotorElectricalParams(**values).require_complete()


def test_missing_parameters_are_reported_together() -> None:
    with pytest.raises(ValueError, match="kv_rpm_per_v.*rm_ohm.*i0_a.*esc_eff"):
        MotorElectricalParams(esc_max_current_a=80.0).require_complete()


@pytest.mark.parametrize("esc_eff", [0.0, -0.1, 1.0001, float("nan")])
def test_esc_efficiency_must_be_in_unit_interval(esc_eff: float) -> None:
    with pytest.raises(ValueError, match="esc_eff"):
        params(esc_eff=esc_eff).require_complete()


def test_kv_to_si_and_kt_are_reciprocal() -> None:
    p = MotorElectricalParams(
        kv_rpm_per_v=60.0,
        rm_ohm=0.0,
        i0_a=0.0,
        esc_eff=1.0,
        pack_internal_resistance_ohm=0.0,
    )
    assert p.kv_rad_s_per_v == pytest.approx(2.0 * math.pi)
    assert p.kt_nm_per_a == pytest.approx(1.0 / (2.0 * math.pi))


def test_gazebo_speed_to_thrust_and_torque_constants() -> None:
    assert thrust_n_from_speed(1100.0) == pytest.approx(16.2, rel=1e-12)
    assert shaft_torque_nm_from_speed(1100.0) == pytest.approx(
        GAZEBO_MOMENT_CONSTANT * GAZEBO_MOTOR_CONSTANT * 1100.0**2
    )
    assert shaft_torque_nm_from_speed(1100.0) == pytest.approx(0.405, rel=1e-12)
    with pytest.raises(ValueError, match="omega"):
        thrust_n_from_speed(-1.0)


def test_analytic_operating_point_and_bus_self_consistency() -> None:
    p = params()
    state = bus_state([1000.0] * 4, [0.1] * 4, soc=1.0, params=p)
    kt = 1.0 / (1000.0 * 2.0 * math.pi / 60.0)
    expected_current = 0.1 / kt + 1.0
    expected_voltage = 1000.0 / (1000.0 * 2.0 * math.pi / 60.0) + expected_current * 0.1
    expected_power = expected_voltage * expected_current
    assert state.per_motor_current_a[0] == pytest.approx(expected_current)
    assert state.per_motor_terminal_voltage_v[0] == pytest.approx(expected_voltage)
    assert state.per_motor_electrical_power_w[0] == pytest.approx(expected_power)
    assert state.bus_power_w == pytest.approx(4.0 * expected_power / 0.9)
    assert state.bus_current_a == pytest.approx(state.bus_power_w / state.bus_voltage_v)
    assert state.bus_voltage_v == pytest.approx(
        state.open_circuit_voltage_v - state.bus_current_a * 0.01)


def test_mechanical_power_never_exceeds_electrical_power() -> None:
    state = bus_state([800.0] * 4, [0.2] * 4, soc=0.7, params=params())
    for electrical, mechanical in zip(
        state.per_motor_electrical_power_w, state.per_motor_mechanical_power_w,
        strict=True,
    ):
        assert electrical >= mechanical


def test_zero_torque_still_draws_no_load_current() -> None:
    p = params(i0_a=1.5)
    state = bus_state([500.0] * 4, [0.0] * 4, soc=1.0, params=p)
    assert state.per_motor_current_a == pytest.approx((1.5, 1.5, 1.5, 1.5))
    assert state.per_motor_mechanical_power_w == pytest.approx((0.0, 0.0, 0.0, 0.0))
    assert state.bus_power_w > 0.0


def test_power_is_monotonic_in_speed_for_fixed_torque() -> None:
    p = params()
    powers = [
        bus_state([speed] * 4, [0.1] * 4, soc=1.0, params=p).bus_power_w
        for speed in (200.0, 400.0, 800.0, 1100.0)
    ]
    assert powers == sorted(powers)
    assert len(set(powers)) == len(powers)


def test_power_is_monotonic_in_speed_with_gazebo_torque() -> None:
    p = params()
    powers = [
        bus_state_from_speeds([speed] * 4, soc=1.0, params=p).bus_power_w
        for speed in (200.0, 400.0, 800.0, 1100.0)
    ]
    assert powers == sorted(powers)


def test_esc_current_limit_and_flag() -> None:
    p = params(kv_rpm_per_v=100.0, rm_ohm=0.01, i0_a=0.0, pack_max_discharge_c=100.0)
    state = bus_state([100.0] * 4, [8.0] * 4, soc=1.0, params=p)
    assert state.per_motor_current_a[0] > 80.0
    assert state.esc_any_over_current is True
    assert all(state.esc_over_current)
    assert any("exceeds ESC limit" in warning for warning in state.warnings)
    assert state.c_rate_over_limit is False


def test_c_rate_limit_and_unknown_limit_warning() -> None:
    p = params(pack_max_discharge_c=0.1)
    state = bus_state([1000.0] * 4, [0.1] * 4, soc=1.0, params=p)
    assert state.c_rate == pytest.approx(state.bus_current_a / 6.6)
    assert state.c_rate_over_limit is True
    assert any("exceeds limit" in warning for warning in state.warnings)

    unknown = bus_state(
        [1000.0] * 4, [0.1] * 4, soc=1.0,
        params=params(pack_max_discharge_c=None))
    assert unknown.c_rate_over_limit is None
    assert any("C-rate limit check unavailable" in warning for warning in unknown.warnings)


def test_energy_integration_matches_rectangular_integral() -> None:
    p = params()
    result = integrate_energy([100.0, 100.0], [5.0, 5.0], 1800.0, params=p)
    assert isinstance(result, EnergyIntegral)
    assert result.energy_wh == pytest.approx(100.0)
    assert result.consumed_mah == pytest.approx(5000.0)
    assert result.final_soc == pytest.approx(1.0 - 5000.0 / 6600.0)
    assert result.soc_trace[0] == pytest.approx(1.0 - 2500.0 / 6600.0)
    assert result.soc_trace[-1] == pytest.approx(result.final_soc)


def test_energy_integration_from_bus_states() -> None:
    p = params()
    state = bus_state([500.0] * 4, [0.05] * 4, soc=1.0, params=p)
    result = integrate_bus_states([state, state], 10.0, params=p)
    assert result.energy_wh == pytest.approx(2.0 * state.bus_power_w * 10.0 / 3600.0)
    assert result.consumed_mah == pytest.approx(2.0 * state.bus_current_a * 10.0 / 3.6)
    assert result.final_soc < 1.0


def test_energy_exhaustion_is_reported_not_clamped() -> None:
    p = params()
    result = integrate_energy([100.0], [10.0], 3600.0, params=p)
    assert result.energy_exhausted is True
    assert result.final_soc < 0.0


def test_bus_state_rejects_wrong_motor_count_and_negative_inputs() -> None:
    p = params()
    with pytest.raises(ValueError, match="motor speeds"):
        bus_state([1.0], [0.0] * 4, soc=1.0, params=p)
    with pytest.raises(ValueError, match="shaft torques"):
        bus_state([1.0] * 4, [0.0], soc=1.0, params=p)
    with pytest.raises(ValueError, match="omega"):
        bus_state([-1.0] + [1.0] * 3, [0.0] * 4, soc=1.0, params=p)
    with pytest.raises(ValueError, match="tau"):
        bus_state([1.0] * 4, [-1.0] + [0.0] * 3, soc=1.0, params=p)


def test_sweep_is_explicitly_assumed_and_cartesian() -> None:
    base = params()
    rows = sweep_bus_metrics(
        base,
        [900.0] * 4,
        [0.1] * 4,
        soc=0.8,
        kv_rpm_per_v=[900.0, 1000.0, 1100.0],
        rm_ohm=[0.05, 0.1],
    )
    assert len(rows) == 6
    assert {row.basis for row in rows} == {SWEEP_BASIS}
    assert {row.params.kv_rpm_per_v for row in rows} == {900.0, 1000.0, 1100.0}
    assert {row.params.rm_ohm for row in rows} == {0.05, 0.1}
    assert all(row.state.soc == 0.8 for row in rows)


def test_sweep_refuses_to_invent_a_missing_base_parameter() -> None:
    with pytest.raises(ValueError, match="kv_rpm_per_v"):
        sweep_bus_metrics(
            MotorElectricalParams(),
            [900.0] * 4,
            [0.1] * 4,
        )


def test_sweep_point_limit_and_empty_axis() -> None:
    with pytest.raises(ValueError, match="max_points"):
        sweep_bus_metrics(
            params(), [900.0] * 4, [0.1] * 4,
            kv_rpm_per_v=[900.0, 1000.0], rm_ohm=[0.05, 0.1], max_points=3)
    with pytest.raises(ValueError, match="must not be empty"):
        sweep_bus_metrics(params(), [900.0] * 4, [0.1] * 4, kv_rpm_per_v=[])
