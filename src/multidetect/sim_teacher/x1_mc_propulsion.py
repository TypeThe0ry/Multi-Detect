"""ASSUMED_SIM low-pad propulsion readback and PR2c adapter."""

from dataclasses import asdict, dataclass
from hashlib import sha256
from math import hypot, isclose

from multidetect.autonomy.serialization import canonical_sha256, strict_json_loads
from multidetect.autonomy.x1_mission_first import Bounds
from multidetect.autonomy.x1_visible_battery import _scalar
from multidetect.autonomy.x1_visible_calibration import FrameStamp, _digest
from multidetect.autonomy.x1_visible_flight import (
    DELAY_FAMILIES,
    DelayClass,
    FlightReadback,
    MCHover,
    MotorLoss,
    preview_flight,
)

CASE_ID = "mc-propulsion-loss-land-now"
PROFILE_ID = "x1-mission-first-mc-propulsion-cutoff-lowpad-v1"


@dataclass(frozen=True, slots=True)
class DelayAudit:
    bound: DelayClass
    source_sha256: str


@dataclass(frozen=True, slots=True)
class PropulsionSample:
    """Collector-owned physics/geometry audit, joined to the PX4 frame."""

    frame: FrameStamp
    source_us: int
    received_us: int
    timebase: str
    dynamics_sha256: str
    installed_suffix_sha256: str
    sim_ns: int  # Paired with source_us by the collector's owned sim clock join.
    motor_readback_json: str
    pad_readback_sha256: str
    active_motors: tuple[int, ...]
    cutoff_latched_for_all_motors: bool
    airborne_mc: bool
    energy_wh: Bounds
    power_w: Bounds
    overhead_s: Bounds
    cutoff_contact_gap_upper_m: float
    cutoff_upward_speed_upper_mps: float
    cutoff_down_accel_lower_mps2: float
    delay_audit: tuple[DelayAudit, ...]


def _armed_motor_readback(raw, *, sim_ns, power_w, energy_wh, envelope):
    """Check the owned plugin's exact row before using a collector's bounds."""
    if type(raw) is not str or len(raw) > 4096:
        return False
    row = strict_json_loads(raw, name="low-pad motor readback")
    if (type(row) is not dict or row.keys() != {"sim_ns", "state", "armed_sim_ns", "energy_wh",
            "all_commands_cut", "pack_sample", "joint_rad_s", "base_pose_enu", "base_velocity_enu"}
            or type(row["state"]) is not int or row["state"] != 1 or row["all_commands_cut"] is not False):
        return False
    now, armed = row["sim_ns"], row["armed_sim_ns"]
    if (type(now) is not int or type(armed) is not int or type(sim_ns) is not int
            or now != sim_ns or not 0 < armed <= now):
        return False
    power, joints, pose, velocity = (row[k] for k in ("pack_sample", "joint_rad_s", "base_pose_enu",
                                                     "base_velocity_enu"))
    if any(type(values) is not list or len(values) != length for values, length in
           ((power, 2), (joints, 4), (pose, 7), (velocity, 3))):
        return False
    if type(power[0]) is not int or power[0] < 0 or now - power[0] != envelope["physics_step_ns"]:
        return False
    quaternion = tuple(_scalar(value) for value in pose)[3:]
    return (all(_scalar(speed) != 0 for speed in joints)
            and _scalar(power_w.lower) <= _scalar(power[1]) <= _scalar(power_w.upper)
            and _scalar(energy_wh.lower) <= _scalar(row["energy_wh"]) <= _scalar(energy_wh.upper)
            and isclose(hypot(*quaternion), 1.0, abs_tol=1e-6)
            and hypot(_scalar(velocity[0]), _scalar(velocity[1])) <= envelope["horizontal_speed_upper_mps"]
            and _scalar(velocity[2]) <= _scalar(envelope["upward_speed_upper_mps"]))


def propulsion_readback(frame, sample, *, dynamics_sha256, envelope):
    """Issue a finite-flight input only from the matching applied fault generation."""
    if (type(sample) is not PropulsionSample or sample.frame != frame
            or frame.fault_generation != 1 or frame.identity.transport != "isolated-sitl"
            or not _digest(dynamics_sha256) or sample.dynamics_sha256 != dynamics_sha256
            or not all(_digest(value) for value in (sample.installed_suffix_sha256, sample.pad_readback_sha256))
            or frame.age(source_us=sample.source_us, received_us=sample.received_us,
                         timebase=sample.timebase) is None
            or sample.airborne_mc is not True or sample.active_motors != (0, 1, 2, 3)):
        return None
    try:
        for bounds, key in ((sample.energy_wh, "energy_wh"), (sample.power_w, "power_w"),
                            (sample.overhead_s, "overhead_s")):
            if not (type(bounds) is Bounds and _scalar(envelope[key][0]) <= _scalar(bounds.lower)
                    <= _scalar(bounds.upper) <= _scalar(envelope[key][1])):
                return None
        if not _armed_motor_readback(sample.motor_readback_json, sim_ns=sample.sim_ns,
                                     power_w=sample.power_w, energy_wh=sample.energy_wh, envelope=envelope):
            return None
        loss = None
        if (sample.cutoff_latched_for_all_motors is True
                and 0 < _scalar(sample.cutoff_contact_gap_upper_m) <= _scalar(envelope["contact_gap_upper_m"])
                and 0 <= _scalar(sample.cutoff_upward_speed_upper_mps) <= _scalar(envelope["upward_speed_upper_mps"])
                and _scalar(sample.cutoff_down_accel_lower_mps2) >= _scalar(envelope["down_accel_lower_mps2"])):
            loss = MotorLoss(sample.cutoff_contact_gap_upper_m, sample.cutoff_upward_speed_upper_mps,
                             sample.cutoff_down_accel_lower_mps2, True)
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    delay = ()
    if (type(sample.delay_audit) is tuple
            and all(type(row) is DelayAudit and type(row.bound) is DelayClass
                    and _digest(row.source_sha256) for row in sample.delay_audit)
            and len(sample.delay_audit) == len(DELAY_FAMILIES)
            and {row.bound.family for row in sample.delay_audit} == DELAY_FAMILIES):
        delay = tuple(row.bound for row in sample.delay_audit)
    manifest = asdict(sample)
    manifest["motor_readback_sha256"] = sha256(manifest.pop("motor_readback_json").encode()).hexdigest()
    return FlightReadback(
        frame, sample.source_us, sample.received_us, sample.timebase, canonical_sha256(manifest),
        dynamics_sha256, sample.installed_suffix_sha256, True,
        MCHover(sample.energy_wh, sample.power_w, sample.overhead_s, loss), delay,
    )


def preview_propulsion_flight(frame, readback, *, registered_dynamics, installed_suffix, mode, battery, n, l_rows):
    # Electricity remaining in the pack is a separate proof from energy above
    # the simulated motor cutoff. Require the immediate path to fit both.
    if readback is not None and n is not None:
        try:
            if _scalar(n[2]) > _scalar(readback.model.usable_energy_wh.lower):
                n = None
        except (AttributeError, IndexError, TypeError, ValueError):
            n = None
    return preview_flight(frame, readback, registered_dynamics=registered_dynamics,
                          installed_suffix=installed_suffix, mode=mode, battery=battery, n=n, l_rows=l_rows)
