"""Pure motor electrical model for the X1 delta tailsitter.

This module turns the Gazebo ``MulticopterMotorModel`` shaft speed/torque into
electrical power, bus current and pack state of charge.  It deliberately has no
Gazebo, PX4, network or filesystem dependency and performs no I/O.

Basis
-----
Everything here is ``ASSUMED_SIM``.  The motor constants that TT has not yet
supplied (Kv, phase resistance, no-load current, ESC efficiency, pack internal
resistance) default to ``None``.  A calculation that needs one of those values
raises :class:`ValueError` naming the missing parameter instead of inventing a
number.  Callers that intentionally explore candidate ranges must use
:func:`sweep_bus_metrics`, whose rows are labelled ``ASSUMED_PARAMS_SWEEP``.

Gazebo constants are taken from
``simulation/gazebo/models/delta_tailsitter/model.sdf``::

    T = motorConstant * omega**2
    tau = momentConstant * T

The electrical model is::

    Kv_si = kv_rpm_per_v * 2*pi / 60          rad/s/V
    Kt    = 1 / Kv_si                        N*m/A
    I     = tau / Kt + i0                    A
    Vm    = omega / Kv_si + I * Rm           V
    P_motor = Vm * I                         W
    P_bus   = sum(P_motor) / esc_eff         W

The pack terminal voltage uses the linear open-circuit curve between the empty
and full cell voltages and a linear internal-resistance drop::

    Voc(SoC) = cells * (empty_cell_v + SoC * (full_cell_v - empty_cell_v))
    Vbus     = Voc(SoC) - I_bus * R_int
    P_bus    = Vbus * I_bus

so ``I_bus`` is the physical root of ``R_int * I**2 - Voc * I + P_bus = 0``.
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import ClassVar

GAZEBO_MOTOR_CONSTANT = 1.3388429752066115e-05  # N/(rad/s)^2
GAZEBO_MOMENT_CONSTANT = 0.025  # m
RAD_S_PER_RPM = 2.0 * math.pi / 60.0
SWEEP_BASIS = "ASSUMED_PARAMS_SWEEP"

_MISSING_TEMPLATE = "missing required motor electrical parameter(s): {names}"
_ESC_EFF_RANGE = "esc_eff must be in (0, 1]"


def _finite(name: str, value: float, *, minimum: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    if minimum is not None and number < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return number


@dataclass(frozen=True, slots=True)
class PackParams:
    """Series/parallel pack description.

    The default is the TT-provided hardware fact: two 4S 3300 mAh packs in
    parallel, i.e. 4S 6600 mAh.  Cell voltage endpoints are configurable but
    their defaults are the design values, not motor measurements.
    """

    cells: int = 4
    parallel: int = 2
    capacity_mah_per_pack: float = 3300.0
    nominal_cell_v: float = 3.7
    full_cell_v: float = 4.2
    empty_cell_v: float = 3.3

    def __post_init__(self) -> None:
        if isinstance(self.cells, bool) or not isinstance(self.cells, int) or self.cells <= 0:
            raise ValueError("cells must be a positive integer")
        if (
            isinstance(self.parallel, bool)
            or not isinstance(self.parallel, int)
            or self.parallel <= 0
        ):
            raise ValueError("parallel must be a positive integer")
        _finite("capacity_mah_per_pack", self.capacity_mah_per_pack, minimum=0.0)
        nominal = _finite("nominal_cell_v", self.nominal_cell_v, minimum=0.0)
        full = _finite("full_cell_v", self.full_cell_v, minimum=0.0)
        empty = _finite("empty_cell_v", self.empty_cell_v, minimum=0.0)
        if not empty < full:
            raise ValueError("empty_cell_v must be below full_cell_v")
        if not empty <= nominal <= full:
            raise ValueError("nominal_cell_v must lie between empty_cell_v and full_cell_v")

    @property
    def total_capacity_mah(self) -> float:
        return self.parallel * float(self.capacity_mah_per_pack)

    @property
    def total_capacity_ah(self) -> float:
        return self.total_capacity_mah / 1000.0

    @property
    def nominal_voltage_v(self) -> float:
        return self.cells * float(self.nominal_cell_v)

    @property
    def nominal_energy_wh(self) -> float:
        return self.nominal_voltage_v * self.total_capacity_ah

    @property
    def full_energy_wh(self) -> float:
        return self.cells * float(self.full_cell_v) * self.total_capacity_ah

    @property
    def empty_energy_wh(self) -> float:
        return self.cells * float(self.empty_cell_v) * self.total_capacity_ah

    def open_circuit_voltage_v(self, soc: float) -> float:
        """Linear open-circuit pack voltage at ``soc`` in ``[0, 1]``."""
        fraction = _finite("soc", soc, minimum=0.0)
        if fraction > 1.0:
            raise ValueError("soc must be in [0, 1]")
        span = float(self.full_cell_v) - float(self.empty_cell_v)
        cell_v = float(self.empty_cell_v) + fraction * span
        return self.cells * cell_v


@dataclass(frozen=True, slots=True)
class MotorElectricalParams:
    """Motor, ESC and pack parameters.

    Parameters TT has not supplied default to ``None``.  They are required for
    any numerical result and are reported by :meth:`missing_required`.
    """

    kv_rpm_per_v: float | None = None
    rm_ohm: float | None = None
    i0_a: float | None = None
    esc_eff: float | None = None
    esc_max_current_a: float = 80.0
    pack: PackParams = field(default_factory=PackParams)
    pack_internal_resistance_ohm: float | None = None
    pack_max_discharge_c: float | None = None
    motor_count: int = 4

    REQUIRED: ClassVar[tuple[str, ...]] = (
        "kv_rpm_per_v",
        "rm_ohm",
        "i0_a",
        "esc_eff",
        "pack_internal_resistance_ohm",
    )

    def missing_required(self) -> tuple[str, ...]:
        return tuple(name for name in self.REQUIRED if getattr(self, name) is None)

    def require_complete(self) -> None:
        missing = self.missing_required()
        if missing:
            raise ValueError(_MISSING_TEMPLATE.format(names=", ".join(missing)))
        _finite("kv_rpm_per_v", self.kv_rpm_per_v, minimum=0.0)
        if self.kv_rpm_per_v == 0:
            raise ValueError("kv_rpm_per_v must be > 0")
        _finite("rm_ohm", self.rm_ohm, minimum=0.0)
        _finite("i0_a", self.i0_a, minimum=0.0)
        _finite("esc_eff", self.esc_eff)
        if not 0.0 < float(self.esc_eff) <= 1.0:
            raise ValueError(_ESC_EFF_RANGE)
        _finite("esc_max_current_a", self.esc_max_current_a, minimum=0.0)
        _finite("pack_internal_resistance_ohm", self.pack_internal_resistance_ohm, minimum=0.0)
        if self.pack_max_discharge_c is not None:
            _finite("pack_max_discharge_c", self.pack_max_discharge_c, minimum=0.0)
        if (
            isinstance(self.motor_count, bool)
            or not isinstance(self.motor_count, int)
            or self.motor_count <= 0
        ):
            raise ValueError("motor_count must be a positive integer")

    @property
    def kv_rad_s_per_v(self) -> float:
        self.require_complete()
        return float(self.kv_rpm_per_v) * RAD_S_PER_RPM

    @property
    def kt_nm_per_a(self) -> float:
        return 1.0 / self.kv_rad_s_per_v

    @property
    def unknown_required(self) -> tuple[str, ...]:
        return self.missing_required()


@dataclass(frozen=True, slots=True)
class BusState:
    """One electrical operating point for all motors on the shared bus."""

    motor_speed_rad_s: tuple[float, ...]
    shaft_torque_nm: tuple[float, ...]
    per_motor_current_a: tuple[float, ...]
    per_motor_terminal_voltage_v: tuple[float, ...]
    per_motor_electrical_power_w: tuple[float, ...]
    per_motor_mechanical_power_w: tuple[float, ...]
    bus_voltage_v: float
    bus_current_a: float
    bus_power_w: float
    soc: float
    open_circuit_voltage_v: float
    c_rate: float
    esc_max_current_a: float
    esc_over_current: tuple[bool, ...]
    esc_any_over_current: bool
    c_rate_limit: float | None
    c_rate_over_limit: bool | None
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class EnergyIntegral:
    """Rectangular integration of bus power/current over sample intervals."""

    energy_wh: float
    consumed_mah: float
    initial_soc: float
    final_soc: float
    soc_trace: tuple[float, ...]
    energy_exhausted: bool


@dataclass(frozen=True, slots=True)
class SweepRow:
    """One ``ASSUMED_PARAMS_SWEEP`` point, never a measurement."""

    basis: str
    params: MotorElectricalParams
    state: BusState


def thrust_n_from_speed(
    omega_rad_s: float,
    *,
    motor_constant: float = GAZEBO_MOTOR_CONSTANT,
) -> float:
    omega = _finite("omega_rad_s", omega_rad_s, minimum=0.0)
    kt2 = _finite("motor_constant", motor_constant, minimum=0.0)
    return kt2 * omega * omega


def shaft_torque_nm_from_speed(
    omega_rad_s: float,
    *,
    motor_constant: float = GAZEBO_MOTOR_CONSTANT,
    moment_constant: float = GAZEBO_MOMENT_CONSTANT,
) -> float:
    """Gazebo shaft torque ``momentConstant * motorConstant * omega**2``."""
    return _finite("moment_constant", moment_constant, minimum=0.0) * thrust_n_from_speed(
        omega_rad_s, motor_constant=motor_constant
    )


def _validated_vectors(
    omegas_rad_s: Sequence[float],
    torques_nm: Sequence[float],
    params: MotorElectricalParams,
) -> tuple[tuple[float, ...], tuple[float, ...]]:
    params.require_complete()
    if len(omegas_rad_s) != params.motor_count:
        raise ValueError(
            f"expected {params.motor_count} motor speeds, got {len(omegas_rad_s)}")
    if len(torques_nm) != params.motor_count:
        raise ValueError(
            f"expected {params.motor_count} shaft torques, got {len(torques_nm)}")
    omegas = tuple(
        _finite(f"omega[{i}]", value, minimum=0.0) for i, value in enumerate(omegas_rad_s))
    torques = tuple(
        _finite(f"tau[{i}]", value, minimum=0.0) for i, value in enumerate(torques_nm))
    return omegas, torques


def bus_state(
    omegas_rad_s: Sequence[float],
    torques_nm: Sequence[float],
    *,
    soc: float,
    params: MotorElectricalParams,
) -> BusState:
    """Evaluate the electrical operating point for the given shaft state."""
    omegas, torques = _validated_vectors(omegas_rad_s, torques_nm, params)
    soc = _finite("soc", soc, minimum=0.0)
    if soc > 1.0:
        raise ValueError("soc must be in [0, 1]")

    kv = params.kv_rad_s_per_v
    kt = params.kt_nm_per_a
    rm = float(params.rm_ohm)
    i0 = float(params.i0_a)

    currents = tuple(tau / kt + i0 for tau in torques)
    voltages = tuple(
        omega / kv + current * rm for omega, current in zip(omegas, currents, strict=True))
    electrical = tuple(
        voltage * current for voltage, current in zip(voltages, currents, strict=True))
    mechanical = tuple(omega * tau for omega, tau in zip(omegas, torques, strict=True))

    bus_power = sum(electrical) / float(params.esc_eff)
    voc = params.pack.open_circuit_voltage_v(soc)
    r_int = float(params.pack_internal_resistance_ohm)
    if bus_power < 0.0:
        raise ValueError("bus power must be non-negative")
    if r_int == 0.0:
        bus_current = bus_power / voc
    else:
        discriminant = voc * voc - 4.0 * r_int * bus_power
        if discriminant < 0.0:
            raise ValueError(
                "no physical bus current: requested power exceeds Voc^2/(4*R_int)")
        bus_current = (voc - math.sqrt(discriminant)) / (2.0 * r_int)
    bus_voltage = voc - bus_current * r_int
    if bus_voltage <= 0.0 or bus_current < 0.0:
        raise ValueError("bus voltage/current is not physical")

    c_rate = bus_current / params.pack.total_capacity_ah
    over = tuple(current > float(params.esc_max_current_a) for current in currents)
    warnings: list[str] = []
    for index, flag in enumerate(over):
        if flag:
            warnings.append(
                f"motor[{index}] current {currents[index]:.2f} A exceeds ESC limit "
                f"{float(params.esc_max_current_a):.2f} A")
    c_limit = None if params.pack_max_discharge_c is None else float(params.pack_max_discharge_c)
    c_over = None if c_limit is None else c_rate > c_limit
    if c_limit is None:
        warnings.append("pack_max_discharge_c not set; C-rate limit check unavailable")
    elif c_over:
        warnings.append(
            f"pack discharge {c_rate:.2f}C exceeds limit {c_limit:.2f}C")

    return BusState(
        motor_speed_rad_s=omegas,
        shaft_torque_nm=torques,
        per_motor_current_a=currents,
        per_motor_terminal_voltage_v=voltages,
        per_motor_electrical_power_w=electrical,
        per_motor_mechanical_power_w=mechanical,
        bus_voltage_v=bus_voltage,
        bus_current_a=bus_current,
        bus_power_w=bus_power,
        soc=soc,
        open_circuit_voltage_v=voc,
        c_rate=c_rate,
        esc_max_current_a=float(params.esc_max_current_a),
        esc_over_current=over,
        esc_any_over_current=any(over),
        c_rate_limit=c_limit,
        c_rate_over_limit=c_over,
        warnings=tuple(warnings),
    )


def bus_state_from_speeds(
    omegas_rad_s: Sequence[float],
    *,
    soc: float,
    params: MotorElectricalParams,
    motor_constant: float = GAZEBO_MOTOR_CONSTANT,
    moment_constant: float = GAZEBO_MOMENT_CONSTANT,
) -> BusState:
    """Derive shaft torque from Gazebo speed constants and evaluate the bus."""
    torques = tuple(
        shaft_torque_nm_from_speed(
            omega, motor_constant=motor_constant, moment_constant=moment_constant)
        for omega in omegas_rad_s
    )
    return bus_state(omegas_rad_s, torques, soc=soc, params=params)


def integrate_energy(
    powers_w: Sequence[float],
    currents_a: Sequence[float],
    dt_s: float | Sequence[float],
    *,
    params: MotorElectricalParams,
    initial_soc: float = 1.0,
) -> EnergyIntegral:
    """Rectangular ``sum(P*dt)`` and ``sum(I*dt)`` on the 6600 mAh pack."""
    params.require_complete()
    if len(powers_w) != len(currents_a):
        raise ValueError("powers_w and currents_a must have the same length")
    n = len(powers_w)
    if isinstance(dt_s, (int, float)) and not isinstance(dt_s, bool):
        durations = (float(dt_s),) * n
    else:
        durations = tuple(float(value) for value in dt_s)  # type: ignore[arg-type]
        if len(durations) != n:
            raise ValueError("dt_s must be scalar or have one duration per sample")
    initial = _finite("initial_soc", initial_soc, minimum=0.0)
    if initial > 1.0:
        raise ValueError("initial_soc must be in [0, 1]")

    energy_wh = 0.0
    consumed_mah = 0.0
    soc = initial
    trace: list[float] = []
    capacity_mah = params.pack.total_capacity_mah
    for power, current, duration in zip(powers_w, currents_a, durations, strict=True):
        power = _finite("power", power)
        current = _finite("current", current)
        duration = _finite("dt_s", duration, minimum=0.0)
        energy_wh += power * duration / 3600.0
        consumed_mah += current * duration / 3.6
        soc -= (current * duration / 3.6) / capacity_mah
        trace.append(soc)
    return EnergyIntegral(
        energy_wh=energy_wh,
        consumed_mah=consumed_mah,
        initial_soc=initial,
        final_soc=soc,
        soc_trace=tuple(trace),
        energy_exhausted=soc < 0.0,
    )


def integrate_bus_states(
    states: Sequence[BusState],
    dt_s: float | Sequence[float],
    *,
    params: MotorElectricalParams,
    initial_soc: float = 1.0,
) -> EnergyIntegral:
    """Convenience wrapper around :func:`integrate_energy` for bus samples."""
    return integrate_energy(
        [state.bus_power_w for state in states],
        [state.bus_current_a for state in states],
        dt_s,
        params=params,
        initial_soc=initial_soc,
    )


def sweep_bus_metrics(
    base: MotorElectricalParams,
    omegas_rad_s: Sequence[float],
    torques_nm: Sequence[float],
    *,
    soc: float = 1.0,
    kv_rpm_per_v: Sequence[float] | None = None,
    rm_ohm: Sequence[float] | None = None,
    i0_a: Sequence[float] | None = None,
    esc_eff: Sequence[float] | None = None,
    pack_internal_resistance_ohm: Sequence[float] | None = None,
    max_points: int = 1000,
) -> tuple[SweepRow, ...]:
    """Cartesian sensitivity sweep over candidate parameter ranges.

    This is explicitly ``ASSUMED_PARAMS_SWEEP``.  It is not a measurement and
    no axis value is a recommended motor constant.  ``None`` keeps the base
    value for that axis.  Sweeping a parameter that is ``None`` in ``base``
    still raises unless a candidate sequence is supplied for it.
    """
    axes = {
        "kv_rpm_per_v": kv_rpm_per_v,
        "rm_ohm": rm_ohm,
        "i0_a": i0_a,
        "esc_eff": esc_eff,
        "pack_internal_resistance_ohm": pack_internal_resistance_ohm,
    }
    names = list(axes)
    choices: list[tuple[float, ...]] = []
    for name in names:
        values = axes[name]
        if values is None:
            base_value = getattr(base, name)
            if base_value is None:
                raise ValueError(_MISSING_TEMPLATE.format(names=name))
            choices.append((float(base_value),))
        else:
            values = tuple(_finite(name, value) for value in values)
            if not values:
                raise ValueError(f"{name} sweep must not be empty")
            choices.append(values)
    total = math.prod(len(values) for values in choices)
    if total > max_points:
        raise ValueError(f"sweep would produce {total} points, above max_points={max_points}")

    rows: list[SweepRow] = []
    for combination in itertools.product(*choices):
        params = replace(base, **dict(zip(names, combination, strict=True)))
        rows.append(SweepRow(
            basis=SWEEP_BASIS,
            params=params,
            state=bus_state(omegas_rad_s, torques_nm, soc=soc, params=params),
        ))
    return tuple(rows)


