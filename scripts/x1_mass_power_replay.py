#!/usr/bin/env python3
"""Compute mass sensitivity from the archived X1 SITL MAVLink battery curves."""
from __future__ import annotations

import argparse
from bisect import bisect_left
from dataclasses import dataclass
from hashlib import sha256
import json
import math
from pathlib import Path
from statistics import median

if __package__:
    from .x1_mass_control import AIRSPEED_MASS, BASE, GRAVITY, MASS, WRAPPER, build
else:
    from x1_mass_control import AIRSPEED_MASS, BASE, GRAVITY, MASS, WRAPPER, build

CAPACITY_WH = 95.04  # 4S at 14.4 V nominal, 6.6 Ah.
INDUCED_FRACTION = 0.40
DISK_AREA_M2 = 4 * math.pi * (0.254/2)**2
DENSITY_KG_M3 = 1.15
# Receiver-clock seconds from the first sample of the named power-reporting battery.
# Climb is the sustained ~3 m/s segment, hover is near 65 m, cruise is settled FW.
WINDOWS = {
    'elec-validate-20261203T113204Z':    (1, (27, 39), (48, 53), (105, 225)),
    'bat1-validate-20261203T120646Z':   (0, (29, 41), (51, 55), (107, 227)),
    'bat1-validate-20261203T122112Z':   (0, (29, 41), (54, 80), (135, 255)),
    'bat1-validate-20261203T123615Z':   (0, (28, 40), (50, 54), (106, 226)),
}


@dataclass(frozen=True)
class Battery:
    t: float
    voltage: float
    amps: float
    charge_mah: int

    @property
    def power(self) -> float:
        return self.voltage * self.amps


def interpolate(x: list[float], y: list[float], t: float) -> float:
    i = bisect_left(x, t)
    if i < len(x) and x[i] == t:
        return y[i]
    if not 0 < i < len(x):
        raise ValueError('requested sample is outside measured coverage')
    return y[i-1] + (y[i] - y[i-1]) * (t - x[i-1]) / (x[i] - x[i-1])


def integrated(x: list[float], y: list[float], start: float, stop: float) -> float:
    ts = [start] + [t for t in x if start < t < stop] + [stop]
    ys = [interpolate(x, y, start), *[v for t, v in zip(x, y) if start < t < stop], interpolate(x, y, stop)]
    return math.fsum((b-a)*(v+w)/2 for a, b, v, w in zip(ts, ts[1:], ys, ys[1:]))


def factors(reference_kg: float, mass_kg: float, climb_mps: float, induced_fraction: float) -> dict:
    ratio = mass_kg / reference_kg

    def climb_power(mass: float) -> float:
        thrust = mass * GRAVITY
        disk_speed = climb_mps/2 + math.sqrt((climb_mps/2)**2 + thrust/(2*DENSITY_KG_M3*DISK_AREA_M2))
        return thrust * disk_speed

    return {'climb': climb_power(mass_kg)/climb_power(reference_kg), 'hover': ratio**1.5,
            'cruise': (1-induced_fraction) + induced_fraction*ratio**2}


def analyze(path: Path) -> dict:
    run = path.parents[2].name
    pack, climb, hover, cruise = WINDOWS[run]
    hash_state = sha256()
    battery = []
    pose = []
    airspeeds = []
    first_arm = first_battery = last_armed = image = None
    fw_transitions = []
    was_fw = False
    for line in path.open('rb'):
        hash_state.update(line)
        m = json.loads(line)
        kind = m['message_type']
        if kind == 'collector_container_started':
            image = m['image']
        if (m.get('_source_system'), m.get('_source_component')) != (1, 1):
            continue
        t = m['receive_monotonic_ns'] / 1e9
        if kind == 'HEARTBEAT' and m['base_mode'] & 128:
            if first_arm is None:
                first_arm = t
            last_armed = t
        elif kind == 'EXTENDED_SYS_STATE':
            fw = m['vtol_state'] == 4
            if fw != was_fw:
                fw_transitions.append(t)
                was_fw = fw
        elif kind == 'LOCAL_POSITION_NED':
            s = m['time_boot_ms']/1000
            if not pose or (t > pose[-1][0] and s >= pose[-1][1]):
                pose.append((t, s, -m['vz'], math.hypot(m['vx'], m['vy'])))
        elif kind == 'VFR_HUD':
            airspeeds.append((t, m['airspeed']))
        elif kind == 'BATTERY_STATUS' and m['id'] == pack:
            if first_battery is None:
                first_battery = t
            voltage_mv = [v for v in (*m['voltages'], *m.get('voltages_ext', [])) if 0 < v < 65535]
            amps = m['current_battery'] / 100
            if voltage_mv and amps >= 0 and m['current_consumed'] >= 0:
                battery.append(Battery(t, math.fsum(voltage_mv)/1000, amps, m['current_consumed']))
    if first_arm is None or first_battery is None or not image or len(fw_transitions) != 2:
        raise ValueError(f'missing provenance or phase transitions in {path}')
    receive_ts, boot_ts, _, _ = map(list, zip(*pose))
    battery = [b for b in battery if receive_ts[0] <= b.t <= receive_ts[-1]]
    times = [b.t for b in battery]
    boot = [interpolate(receive_ts, boot_ts, t) for t in times]
    if any(b <= a or b-a > 3.0 for a, b in zip(boot, boot[1:])):
        raise ValueError(f'battery sample gap or nonmonotonic time in {path}')
    phases = {}
    for phase, (lo, hi) in zip(('climb', 'hover', 'cruise'), (climb, hover, cruise)):
        start, end = first_battery+lo, first_battery+hi
        start_boot, stop_boot = (interpolate(receive_ts, boot_ts, t) for t in (start, end))
        duration = stop_boot-start_boot
        samples = [(vz, gs) for t, _, vz, gs in pose if start <= t <= end]
        phase_vz, phase_gs = map(median, zip(*samples))
        phase_airspeed = [s for t, s in airspeeds if start <= t <= end and s > 0]
        phases[phase] = {'receive_window_s': [lo, hi], 'boot_duration_s': duration,
                         'battery_samples': sum(start <= t <= end for t in times),
                         'mean_power_W': integrated(boot, [b.power for b in battery], start_boot, stop_boot)/duration,
                         'median_vz_up_mps': phase_vz, 'median_ground_mps': phase_gs,
                         'median_airspeed_mps': median(phase_airspeed) if phase_airspeed else None}
    reference = build(BASE.read_bytes(), WRAPPER.read_bytes(), None)[1]['mass_kg']
    results = {}
    arm_boot = interpolate(receive_ts, boot_ts, first_arm)
    stop_boot = min(boot[-1], interpolate(receive_ts, boot_ts, min(last_armed, receive_ts[-1])))
    trace_start = max(boot[0], arm_boot)
    climb_cut = [interpolate(receive_ts, boot_ts, first_battery+t) for t in climb]
    fw_cut = [interpolate(receive_ts, boot_ts, t) for t in fw_transitions]
    edges = [trace_start, *climb_cut, *fw_cut, stop_boot]
    if edges != sorted(edges):
        raise ValueError('unexpected phase ordering')
    for label, mass in {'default': reference, **MASS}.items():
        f = factors(reference, mass, phases['climb']['median_vz_up_mps'], INDUCED_FRACTION)
        phase_watts = {k: f[k] * row['mean_power_W'] for k, row in phases.items()}
        # Replay the logged route once. Non-FW outside the core climb uses MC scaling, including transitions.
        legs = list(zip(edges, edges[1:], (f['hover'], f['climb'], f['hover'], f['cruise'], f['hover'])))
        watts = [b.power for b in battery]

        def used_wh(stop: float) -> float:
            return math.fsum(mult * integrated(boot, watts, a, min(b, stop))/3600
                             for a, b, mult in legs if stop > a)

        def crossing(wh: float) -> float | None:
            if used_wh(stop_boot) < wh:
                return None
            low, high = trace_start, stop_boot
            for _ in range(40):
                mid = (low + high)/2
                if used_wh(mid) < wh:
                    low = mid
                else:
                    high = mid
            return high - arm_boot

        results[label] = {'factor': f, 'phase_W': phase_watts,
                          'fw_factor_range_induced_share_0_to_1': [1, (mass/reference)**2],
                          'minutes_if_baseline_exhausts_in_8_by_phase': {k: 8/v for k, v in f.items()},
                          'minutes_at_95_04_Wh_if_constant_phase': {k: CAPACITY_WH*60/v for k, v in phase_watts.items()},
                          'route_Wh_at_480_s': used_wh(arm_boot+480) if stop_boot >= arm_boot+480 else None,
                          'route_Wh_at_last_covered_armed_sample': used_wh(stop_boot),
                          'route_first_95_04_Wh_s_after_arm': crossing(CAPACITY_WH)}
    crossing_mah = next(((b, t) for b, t in zip(battery, boot) if b.charge_mah >= 6600), None)
    return {'run': run, 'source': str(path.resolve()), 'sha256': hash_state.hexdigest(), 'image_id': image,
            'battery_mavlink_id': pack, 'reference_mass_kg': reference, 'airspeed_link_kg': AIRSPEED_MASS,
            'route_covered_seconds_after_arm': stop_boot-arm_boot,
            'first_reported_6600_mAh_s_after_arm': crossing_mah[1]-arm_boot if crossing_mah else None,
            'battery_samples': len(battery), 'last_charge_mah': battery[-1].charge_mah,
            'fw_seconds_after_arm': [t-arm_boot for t in fw_cut], 'phase': phases, 'mass_variant': results}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('trace', nargs='+', type=Path)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    result = {'capacity_Wh': CAPACITY_WH, 'fw_baseline_induced_fraction': INDUCED_FRACTION,
              'runs': [analyze(path) for path in args.trace]}
    with args.out.open('x', encoding='utf-8') as f:
        json.dump(result, f, indent=2)
        f.write('\n')


if __name__ == '__main__':
    main()
