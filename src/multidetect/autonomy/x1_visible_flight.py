"""ASSUMED_SIM controlled-flight previews for a separately pinned SITL dynamics model."""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from math import ceil, isqrt
from typing import TYPE_CHECKING

from .serialization import canonical_sha256
from .x1_mission_first import (
    Bounds,
    DelayWindow,
    Emergency,
    ImmediateLanding,
    Quality,
    Reachability,
    RecoveryCandidate,
    _battery_bounds,
    _bounds,
    _emergency_required,
    _reach,
)
from .x1_visible_calibration import BASIS, FrameStamp, _digest
from .x1_visible_recovery import JMask, quantize

if TYPE_CHECKING:
    from .x1_mission_first import Battery

PRODUCER_ID = "x1-visible-c1-pr2c/v1"
# Every family needs a runtime audit row, even if independently ruled out.
DELAY_FAMILIES = frozenset(
    {"later_land", "native", "repeated", "transition", "loiter", "other_sites"}
)
_MAX_L = 2  # Visible-wire §5: first release has at most two sites.
_N_REQUIRED = (
    JMask.TERRAIN_CLEAR
    | JMask.OBSTACLE_CLEAR
    | JMask.LANDING_SURVEY
    | JMask.ACTION_EXECUTABLE
    | JMask.IMMEDIATE
)


@dataclass(frozen=True, slots=True)
class MotorLoss:
    """Swept terrain/contact-geometry and dynamics bounds through contact.

    down_accel_min excludes drag/support effects that would invalidate a
    constant net acceleration bound. The audit must rule out recapture,
    repower, controlled glide and controlled touchdown after power loss.
    """

    height_upper_m: float
    upward_speed_upper_mps: float
    down_accel_min_mps2: float
    no_control_or_repower_through_contact: bool


@dataclass(frozen=True, slots=True)
class MCHover:
    """Energy above the actual propulsion cutoff, aged to the admitted frame.

    Power covers all controlled modes in the certified box, including least-
    energy controlled descent. Overhead is (debit from lower, add to upper).
    An exhausted battery display alone cannot attest this contract.
    """

    usable_energy_wh: Bounds
    controlled_power_w: Bounds
    overhead_s: Bounds
    loss: MotorLoss | None = None


@dataclass(frozen=True, slots=True)
class FWGlide:
    """Already captured in stable unpowered glide at this frame.

    Height is a swept, common-datum contact gap. Sink is ground-relative,
    including wind. The contract covers the whole glide to first contact.
    """

    height_m: Bounds
    sink_mps: Bounds


@dataclass(frozen=True, slots=True)
class DelayClass:
    """All branches of one family, ruled out only by an affirmative audit.

    An exhaustive l proof additionally needs each surviving branch covered by
    its bound pad rows, whose duration includes the initial delay. If any row
    represents only one of several possible paths it cannot cover the family.
    Delay bounds may be absent when using the independent l proof.
    """

    family: str
    excluded: bool
    wait_lower_s: float | None = None
    touchdown_lower_s: float | None = None
    pads: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class FlightReadback:
    """Trusted port's applied, active contract and bound PX4/Gazebo observation.

    The source digest covers effective parameters, simulator state/actuators,
    scope/geometry and the audit of the non-immediate recovery opportunities.
    Dynamics are registered by digest before capture and tied to this frame's
    identity, parameter generation, fault generation and installed suffix.
    """

    frame: FrameStamp
    source_us: int
    received_us: int
    timebase: str
    source_sha256: str
    dynamics_sha256: str
    installed_suffix_sha256: str
    effective_and_in_envelope: bool
    model: MCHover | FWGlide
    delay_classes: tuple[DelayClass, ...] = ()
    complete_l_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class FlightPreview:
    reason: str
    u: tuple[int, ...] | None = None
    source_sha256: str | None = None
    dynamics_sha256: str | None = None
    source_us: int | None = None
    received_us: int | None = None
    uncontrolled_contact_upper_s: int | None = None
    basis: str = BASIS
    producer_id: str = PRODUCER_ID
    scope: str = "SITL-only"


def _interval(value):
    if not isinstance(value, Bounds) or _bounds(value) is not Quality.VERIFIED:
        return None
    return Fraction(str(value.lower)), Fraction(str(value.upper))


def _lower(value):
    interval = _interval(Bounds(value, value))
    return interval[0] if interval is not None else None


def _flight(model, mode, available):
    if isinstance(model, MCHover) and mode == "mc":
        energy = _interval(model.usable_energy_wh)
        power = _interval(model.controlled_power_w)
        overhead = _interval(model.overhead_s)
        if (
            energy is None
            or power is None
            or overhead is None
            or power[0] <= 0
            or available is None
            or energy[1] > Fraction(str(available.upper))
        ):
            return None
        return (
            max(0, 3600 * energy[0] / power[1] - overhead[0]),
            3600 * energy[1] / power[0] + overhead[1],
        )
    if isinstance(model, FWGlide) and mode == "fw":
        height = _interval(model.height_m)
        sink = _interval(model.sink_mps)
        if height is not None and sink is not None and height[0] > 0 and sink[0] > 0:
            return height[0] / sink[1], height[1] / sink[0]
    return None


def _contact_upper(loss):
    if not isinstance(loss, MotorLoss) or loss.no_control_or_repower_through_contact is not True:
        return None
    h, v, a = map(
        _lower, (loss.height_upper_m, loss.upward_speed_upper_mps, loss.down_accel_min_mps2)
    )
    if h is None or v is None or a is None or h <= 0 or a <= 0:
        return None
    discriminant = v * v + 2 * a * h
    root = isqrt(ceil(discriminant))
    if root * root < discriminant:
        root += 1
    return ceil((v + root) / a)


def _live_delay_rows(rows):
    if not isinstance(rows, tuple) or any(not isinstance(row, DelayClass) for row in rows):
        return ()
    if (
        len(rows) != len(DELAY_FAMILIES)
        or {row.family for row in rows} != DELAY_FAMILIES
        or any(type(row.excluded) is not bool for row in rows)
        or any(
            row.excluded
            and (row.wait_lower_s is not None or row.touchdown_lower_s is not None or row.pads)
            for row in rows
        )
    ):
        return ()
    return tuple(row for row in rows if not row.excluded)


def _immediate(flight, n, available):
    if n is None:
        return None
    _, wh_lo, wh_hi, s_lo, s_hi, mask = n
    if (
        mask & _N_REQUIRED == _N_REQUIRED
        and not mask & (JMask.TERRAIN_COLLISION | JMask.OBSTACLE_COLLISION)
        and _reach(Bounds(wh_lo, wh_hi), available) is Reachability.PROVEN_REACHABLE
        and _bounds(Bounds(s_lo, s_hi)) is Quality.VERIFIED
        and s_hi <= flight.lower
    ):
        return ImmediateLanding(True, True)
    return None


def _complete_set(readback, rows, l_rows):
    if not 0 < len(l_rows) <= _MAX_L or readback.complete_l_sha256 != canonical_sha256(l_rows):
        return None
    if any(not row.pads or any(type(pad) is not int for pad in row.pads) for row in rows):
        return None
    pads = {row[0] for row in l_rows}
    if len(pads) != len(l_rows) or pads != {pad for row in rows for pad in row.pads}:
        return None
    return tuple(
        RecoveryCandidate(
            Bounds(s_lo, s_hi), Bounds(wh_lo, wh_hi), bool(mask & JMask.ENERGY_NECESSARY)
        )
        for _, _, _, wh_lo, wh_hi, s_lo, s_hi, mask in l_rows
    )


def preview_flight(
    frame: FrameStamp,
    readback: FlightReadback | None,
    *,
    registered_dynamics: str | None,
    installed_suffix: str | None,
    mode: str,
    battery: Battery,
    n,
    l_rows,
) -> FlightPreview:
    """Consume PR2b's exact visible rows and emit the PR2c preview fragment."""
    if readback is None:
        return FlightPreview("missing_dynamics_readback")
    if (
        not isinstance(readback, FlightReadback)
        or readback.frame != frame
        or not _digest(registered_dynamics)
        or readback.dynamics_sha256 != registered_dynamics
        or not _digest(readback.source_sha256)
        or not _digest(installed_suffix)
        or readback.installed_suffix_sha256 != installed_suffix
        or readback.effective_and_in_envelope is not True
        or frame.age(
            source_us=readback.source_us,
            received_us=readback.received_us,
            timebase=readback.timebase,
        )
        is None
    ):
        return FlightPreview("unverified_dynamics_scope_or_readback")

    available, _ = _battery_bounds(battery)
    interval = _flight(readback.model, mode, available)
    trace = dict(
        source_sha256=readback.source_sha256,
        dynamics_sha256=readback.dynamics_sha256,
        source_us=readback.source_us,
        received_us=readback.received_us,
    )
    wire_interval = quantize(*interval) if interval is not None else None
    if wire_interval is None:
        return FlightPreview("unbounded_or_unencodable_controlled_flight", **trace)
    lo, hi = wire_interval
    sustainable = Bounds(lo, hi)
    u = (0, lo, hi)
    if isinstance(readback.model, FWGlide):
        return FlightPreview("controlled_glide", u, **trace)

    contact = _contact_upper(readback.model.loss)
    if contact is None:
        return FlightPreview("uncontrolled_contact_unproven", u, **trace)
    trace["uncontrolled_contact_upper_s"] = contact
    immediate = _immediate(sustainable, n, available)
    if immediate is None:
        return FlightPreview("immediate_landing_unavailable", u, **trace)
    rows = _live_delay_rows(readback.delay_classes)
    if not rows:
        return FlightPreview("delay_coverage_unproven", u, **trace)

    # Evaluate precisely what will be encoded. Outward rounding may erase a
    # strict proof. Independent minima cover every remaining delay branch.
    waits = [_lower(row.wait_lower_s) for row in rows]
    touchdowns = [_lower(row.touchdown_lower_s) for row in rows]
    if None not in waits and None not in touchdowns:
        wait_hi, touchdown_hi = min(waits), min(touchdowns)
        wait_row = quantize(wait_hi, wait_hi)
        touchdown_row = quantize(touchdown_hi, touchdown_hi)
    else:
        wait_row = touchdown_row = None
    if wait_row is not None and touchdown_row is not None:
        wait, touchdown = wait_row[0], touchdown_row[0]
        emergency = Emergency(
            sustainable, True, delay=DelayWindow(wait, touchdown, True), immediate=immediate
        )
        if _emergency_required(emergency, available):
            return FlightPreview("all_delays", (1, lo, hi, wait, touchdown), **trace)
    alternatives = _complete_set(readback, rows, l_rows)
    if alternatives is not None:
        emergency = Emergency(sustainable, True, True, alternatives, immediate=immediate)
        if _emergency_required(emergency, available):
            return FlightPreview("complete_delayed_recovery_set", (2, lo, hi), **trace)
    return FlightPreview("delayed_landing_not_excluded", u, **trace)
