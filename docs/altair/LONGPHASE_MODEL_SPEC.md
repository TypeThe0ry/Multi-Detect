# Long-distance MC return phase-entry model (draft for independent review)

Basis `ASSUMED_SIM`, scope SITL-only. Nothing here is a flight claim. Status: DRAFT, no code, no signed byte changed.

## Purpose
`MCRecoveryEnvelope` (src/multidetect/autonomy/x1_visible_recovery.py) bounds one native RTL from an entry
point through capture, one monotone cruise and terminal descent. Today its fields are filled only for near-home
entries. The long-57 real fault is ~202 m from HOME and returns `mc_phase_envelope_does_not_cover_entry`,
so the goal layer gets no return row. This spec says how the isolated phase-cell measurement
(`mc-return-longphase-full`, scope sha e569bf3c...) turns into a reviewed envelope for that entry.

## Measured inputs (full pack, native RTL, upper bounds; summary json
`dispatch1125/annot/phase-energy-summary.json`, brackets approved by the compute line 12-07)
| cell | entry from HOME | capture | cruise | braking | terminal | total |
|---|---|---|---|---|---|---|
| r1-h1-v1 | ~63 m | 6.8 s / 1.92 Wh | 12.0 s / 3.36 Wh | 5.5 s / 1.47 Wh | 62.8 s / 16.39 Wh | 23.08 Wh |
| r1-h2-v2 | ~64 m | 6.8 s / 1.89 Wh | 12.3 s / 3.47 Wh | 5.4 s / 1.44 Wh | 64.0 s / 16.61 Wh | 23.36 Wh |
| r2-h1-v1 | ~148 m | 6.8 s / 1.86 Wh | 29.3 s / 8.22 Wh | 5.3 s / 1.44 Wh | 62.5 s / 16.17 Wh | 27.64 Wh |
| r2-h1-v2 | ~150 m | 6.9 s / 1.94 Wh | 29.5 s / 8.33 Wh | 5.1 s / 1.39 Wh | 61.9 s / 16.00 Wh | 27.58 Wh |
Cruise progress over ground (truth): mean 4.68-4.86 m/s, min 3.98 m/s (speed ramp), max 5.03 m/s.
Peak pack power 2.7-3.1 kW in capture/cruise/terminal. Unreachable (recorded as measurement conclusions):
all v3 (5.05 m/s entry) cells under the current 1 Hz HEARTBEAT hand-over; r3 (longest) cells fail the
full-pack energy gate (shortfall 3.3-11.5 Wh). Three more collected cells still lack ULog/ESC coverage.

## Model
For entry distance d from HOME (chord), entry error e, wind w:
- capture: `capture_seconds` = max measured capture duration (6.9 s) + margin; `capture_max_path_speed_mps` from truth.
- cruise: time = (d + e + 1 + capture_m) / (progress - w) exactly as `bounds()` already does;
  `cruise_min_progress_mps` = measured minimum cruise-window progress (3.98 -> pin 3.9), `cruise_max_path_speed_mps` = max measured (5.03 -> pin 5.1);
  `cruise_power_w` = max measured peak pack power in the cruise window plus margin.
- terminal: `touchdown_seconds` = max measured terminal duration (64.0 s) + margin, `touchdown_power_w` = max measured terminal peak.
- energy = sum(p_i * t_i)/3600 with the existing formula (peak-power x time is conservative; the measured mean
  powers are 0.28 Wh/s cruise and 0.26 Wh/s terminal, i.e. ~1.0 kW).
Worked 202 m example: cruise ~ (202+e+1+capture_m)/(3.9-w) -> must be recomputed by the signer; the measured
points imply ~41 s at the 4.9 m/s mean (about 11.6 Wh) and ~31 Wh total vs the 67 Wh gate.

## Validity limits (what the certificate may and may not claim)
1. Distance: measured 63 and ~149 m; 202 m is an extrapolation of +36% on cruise length only. Capture and
   terminal do not scale with distance in the data (6.8-6.9 s, 62-64 s). The certificate must state the
   interpolation basis and refuse entries beyond the longest measured distance times a pinned factor (proposal 1.4 -> 208 m).
2. Entry speed: only the grid points that were reachable (v1, v2). v3 stays out; the envelope refuses entry speed above the highest collected point.
3. Heights h1 and h2 only; wind within the measurement (SITL no-wind) so `wind_upper_mps` must be certified separately.
4. Power cap uses measured peaks of 4 flights; require at least the compute-line-approved cells, record N and the minimum margin policy
   (proposal: +10% on power, +10% on time) so the cap is not the measured maximum itself.
5. Provenance string must be new (not MC_PHASE_CAPS_PROVENANCE) and bind the summary json sha, approved windows sha, scope sha and counter manifest sha.

## Signer/collector work (after review)
- new provenance constant + `MCRecoveryEnvelope` builder taking the summary json (strict_json_loads, digests), refusing missing bindings.
- tests: bound arithmetic vs the four cells (envelope must cover each measured cell with the stated margin), refusal tests for d > limit, v > limit, wind, mismatched sha.
- no change to `bounds()` formula; no change to wire v2 or the 67.056 gate; goal layer consumes only via the existing return row.

## Review ask
Independent reviewer: (1) is peak-power x time with +10% margins an acceptable upper bound given the 4-flight sample; (2) is the 1.4 distance factor / extrapolation acceptable or must a 200 m cell be measured first (needs the 12-07 r3 energy-gate decision, since r3 does not reach); (3) provenance/binding list complete.
