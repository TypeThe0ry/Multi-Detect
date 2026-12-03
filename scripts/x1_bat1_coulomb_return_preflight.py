#!/usr/bin/env python3
"""CPU replay of the first natural BAT1 SOC crossing. Never sends commands."""

import argparse
from fractions import Fraction
from hashlib import sha256
import json
import math
from pathlib import Path

from multidetect.autonomy.serialization import strict_json_loads
from multidetect.sim_teacher.x1_bat1_soc_bound import (
    CAPACITY_MAH, CASE_DIR, IMAGE_ID, LEGACY_ERROR_PP, MAX_AGE_MS, PATCHES,
    PROFILE_ID, PROFILE_SHA256, REVIEWED_ERROR_PP, coulomb_row, load_review,
)


def load_case():
    case = strict_json_loads((CASE_DIR / 'case.json').read_bytes())
    profile_bytes = (CASE_DIR / case['profile']).read_bytes()
    profile = strict_json_loads(profile_bytes)
    faults = strict_json_loads((CASE_DIR / case['faults']).read_bytes())
    if (case['dispatch'] is not False or (case['id'], profile['id']) != (PROFILE_ID, PROFILE_ID)
            or sha256(profile_bytes).hexdigest() != PROFILE_SHA256
            or profile['image_id'] != IMAGE_ID or profile['patch_sha256'] != [digest for _, digest in PATCHES]
            or profile['battery']['capacity_mah'] != CAPACITY_MAH
            or case['trigger']['max_sample_age_ms'] != MAX_AGE_MS
            or faults != {'schema': 'x1.contingency.faults.v1', 'faults': []}
            or {'SIM_BAT_DRAIN', 'SIM_BAT_MIN_PCT'} & profile['px4']['params'].keys()
            or profile['px4']['params_without_writes'] != {'SIM_BAT_DRAIN': 0}):
        raise ValueError('natural BAT1 case requires CPU-only dispatch, an empty fault table and the pinned profile')
    return case, profile


def age_ms(new_ns, old_ns):
    return Fraction(new_ns - old_ns, 1_000_000)


def finite(value):
    return type(value) in (int, float) and math.isfinite(value)


class NaturalSocTrigger:
    """Consume same-peer packets in receive order and latch the first crossing."""

    def __init__(self, spec, bound=None):
        self.spec = spec
        self.bound = bound
        self.latest = {}
        self.crossing = None
        self.invalid = False
        self.previous = None
        self.boot_ms = None

    def observe(self, row, line):
        if self.crossing is not None or self.invalid or (row.get('_source_system'), row.get('_source_component')) != (1, 1):
            return
        name, ns = row.get('message_type'), row.get('receive_monotonic_ns')
        if type(ns) is not int or ns < 0:
            return
        if name in ('LOCAL_POSITION_NED', 'ATTITUDE', 'GLOBAL_POSITION_INT'):
            stamp = row.get('time_boot_ms')
            if type(stamp) is int and 0 < stamp < 2**32:
                self.boot_ms = stamp
        if name in ('LOCAL_POSITION_NED', 'GLOBAL_POSITION_INT', 'HEARTBEAT', 'EXTENDED_SYS_STATE', 'HOME_POSITION'):
            self.latest[name] = row
        if name != 'BATTERY_STATUS' or not coulomb_row(row):
            return
        charge, pct = row['current_consumed'], row['battery_remaining']
        if self.previous is not None:
            prev_charge, prev_pct, prev_ns = self.previous
            if ns <= prev_ns or charge < prev_charge or pct > prev_pct:
                self.invalid = True
                return
        had_above_threshold = self.previous is not None
        self.previous = charge, pct, ns
        if pct > self.spec['soc_threshold_pct']:
            return
        # Capture the current packet even when the entry window is missed.
        # A later packet cannot stand in for the first low-SOC packet.
        self.crossing = self._classify(row, line, ns, pct, charge)
        if not had_above_threshold and self.crossing['reason'] != 'no_usable_energy':
            self.crossing.update(event=None, reason='missing_pre_crossing_sample')
            self.crossing.pop('requested_action', None)

    def _classify(self, row, line, ns, pct, charge):
        result = {'line': line, 'received_ns': ns, 'battery_boot_ms': self.boot_ms,
                  'soc_pct': pct, 'current_consumed_mah': charge,
                  'current_battery_ca': row['current_battery'], 'event': None,
                  'soc_error_pct': self.bound.for_row(row) if self.bound else LEGACY_ERROR_PP}
        local = self.latest.get('LOCAL_POSITION_NED', {})
        global_pos = self.latest.get('GLOBAL_POSITION_INT', {})
        home = self.latest.get('HOME_POSITION', {})
        heartbeat = self.latest.get('HEARTBEAT', {})
        extended = self.latest.get('EXTENDED_SYS_STATE', {})
        result.update(armed=bool(heartbeat.get('base_mode', 0) & 128)
                      if type(heartbeat.get('base_mode')) is int else None,
                      vtol_state=extended.get('vtol_state'), landed_state=extended.get('landed_state'))
        limit = self.spec['max_sample_age_ms']
        geometry_rows = (local, global_pos, extended)
        stamp_rows = (local, global_pos)
        if pct <= 1:
            result['reason'] = 'no_usable_energy'
        elif (self.boot_ms is None or any(type(sample.get('time_boot_ms')) is not int
                or not 0 < sample['time_boot_ms'] <= self.boot_ms
                or self.boot_ms - sample['time_boot_ms'] > limit for sample in stamp_rows)
                or any(not sample or not 0 <= age_ms(ns, sample['receive_monotonic_ns']) <= limit
                       for sample in geometry_rows)
                or not heartbeat or not 0 <= age_ms(ns, heartbeat['receive_monotonic_ns']) <= 1500):
            result['reason'] = 'missing_or_stale_mavlink_join'
        elif (result['armed'] is not True
                or extended.get('vtol_state') != 3 or extended.get('landed_state') != 2):
            result['reason'] = 'requires_mc_armed_airborne'
        else:
            x, y, vx, vy, vz = (local.get(key) for key in ('x', 'y', 'vx', 'vy', 'vz'))
            hx, hy, rel_alt = home.get('x'), home.get('y'), global_pos.get('relative_alt')
            if not all(finite(value) for value in (x, y, vx, vy, vz, hx, hy, rel_alt)):
                result['reason'] = 'missing_entry_geometry'
                return result
            radius, height, speed = math.hypot(x-hx, y-hy), rel_alt / 1000, math.hypot(vx, vy)
            geometry_age = max(*(age_ms(ns, sample['receive_monotonic_ns']) for sample in stamp_rows),
                               *(self.boot_ms - sample['time_boot_ms'] for sample in stamp_rows))
            speed_upper = math.hypot(vx, vy, vz) + 2 * float(geometry_age) / 1000
            result.update(radius_m=radius, height_m=height, ground_speed_mps=speed,
                          speed_upper_mps=speed_upper, geometry_age_ms=float(geometry_age))
            h_lo, h_hi = self.spec['height_above_home_m']
            if (radius <= self.spec['max_radius_m'] < self.spec['landing_circle_m']
                    and h_lo <= height <= h_hi and speed_upper <= self.spec['max_speed_mps']):
                result.update(event=self.spec['event'], requested_action=self.spec['requested_action'], reason=None)
            else:
                result['reason'] = 'first_crossing_outside_entry_window'
        return result


def replay_trace(path, spec, *, bound=None):
    trigger = NaturalSocTrigger(spec, bound)
    with path.open('rb') as stream:
        for line, raw in enumerate(stream, 1):
            # The archived recorder emits NaN for optional MAVLink fields.
            # Treat these as missing; selected geometry/counter fields still fail closed.
            row = json.loads(raw, parse_constant=lambda _: None)
            trigger.observe(row, line)
            if trigger.crossing is not None or trigger.invalid:
                break
    return {'crossing': trigger.crossing, 'nonmonotonic_bat1': trigger.invalid}


def energy_table(profile, route_name):
    battery, rtl = profile['battery'], profile['rtl']
    route = profile['routes'][route_name]
    capacity = Fraction(battery['legacy_capacity_basis_v']) * CAPACITY_MAH / 1000
    cap = min(capacity, Fraction(battery['mission_energy_budget_wh']))
    margin = Fraction(rtl['minimum_margin_wh'])
    native = Fraction(sum(seconds * watts for seconds, watts in rtl['motion_legs_seconds_watts']), 3600)
    native += Fraction(rtl['motion_reserve_wh'])
    wire = Fraction(route['wire_rtl_hi_wh']) + Fraction(rtl['wire_reserve_wh'])
    rows = []
    for pct in (58, 60, 61, 62, 63, 64, 65):
        charge = CAPACITY_MAH * (100 - pct) // 100
        used = Fraction(battery['projected_used_upper_v']) * charge / 1000
        counter = cap - used - Fraction(battery['counter_error_wh'])
        legacy_soc, reviewed_soc = (capacity * (pct - error) / 100
                                    for error in (LEGACY_ERROR_PP, REVIEWED_ERROR_PP))
        execution = max(0, min(counter, reviewed_soc))
        rows.append(dict(soc_pct=pct, charge_mah=charge, legacy_soc_wh=legacy_soc, reviewed_soc_wh=reviewed_soc,
                         counter_term_wh=counter, execution_wh=execution,
                         soc_slack_vs_native_required_wh=reviewed_soc - native - margin,
                         execution_surplus_after_native_and_reserve_wh=execution - native))
    return dict(capacity_wh=capacity, original_continue_lo_wh=Fraction(route['continue_lo_wh']),
                original_unreachable=None, required_wire_wh=wire + margin, required_native_wh=native + margin,
                required_margin_wh=margin, rows=rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--trace', type=Path, help='read-only archived MAVLink JSONL')
    args = parser.parse_args()
    case, profile = load_case()
    report = dict(case_id=case['id'], dispatch=case['dispatch'], energy=energy_table(profile, case['route']))
    if args.trace:
        try:
            episode = strict_json_loads(args.trace.with_name('episode.json').read_bytes())
            container = episode.get('simulator_container', {}) if isinstance(episode, dict) else {}
        except (OSError, ValueError):
            container = {}
        bound = load_review(profile_id=profile['id'], container=container)
        report['review_sha256'] = bound.review_sha256 if bound else None
        report['replay'] = replay_trace(args.trace, case['trigger'], bound=bound)
    print(json.dumps(report, indent=2, default=float, allow_nan=False))


if __name__ == '__main__':
    main()
