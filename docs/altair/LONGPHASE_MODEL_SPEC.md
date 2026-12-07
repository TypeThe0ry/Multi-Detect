# Long-distance MC return phase-entry model (draft for independent review)

Basis `ASSUMED_SIM`, scope SITL-only. Nothing here is a flight claim. Status: DRAFT, no code, no signed byte changed.

## Purpose
`MCRecoveryEnvelope` (src/multidetect/autonomy/x1_visible_recovery.py) bounds one native RTL from an entry
point through capture, one monotone cruise and terminal descent. Today its fields are filled only for near-home
entries. The long-57 real fault is ~202 m from HOME and returns `mc_phase_envelope_does_not_cover_entry`,
so the goal layer gets no return row. This spec says how the isolated phase-cell measurement
(`mc-return-longphase-full`, scope sha e569bf3c...) turns into a reviewed envelope for that entry.

## Measured inputs (full pack, native RTL, upper bounds; `dispatch1125/annot/final-covered-cells.json`;
brackets reviewed by the compute line 12-07, which recomputed them and found them matching; 7 covered cells, r2-h2-v1 unknown)
| cell | entry from HOME | capture | cruise | braking | terminal | total |
|---|---|---|---|---|---|---|
| r1-h1-v1 | ~63 m | 6.8 s / 1.92 Wh | 12.0 s / 3.36 Wh | 5.5 s / 1.47 Wh | 62.8 s / 16.39 Wh | 23.08 Wh |
| r1-h1-v2 | ~63 m | 6.9 s / 1.89 Wh | 12.3 s / 3.42 Wh | 5.4 s / 1.44 Wh | 64.8 s / 16.72 Wh | 23.44 Wh |
| r1-h2-v1 | ~63 m | 6.8 s / 1.89 Wh | 12.0 s / 3.36 Wh | 5.3 s / 1.42 Wh | 64.8 s / 16.75 Wh | 23.33 Wh |
| r1-h2-v2 | ~64 m | 6.8 s / 1.89 Wh | 12.3 s / 3.47 Wh | 5.4 s / 1.44 Wh | 64.0 s / 16.61 Wh | 23.36 Wh |
| r2-h1-v1 | ~148 m | 6.8 s / 1.86 Wh | 29.3 s / 8.22 Wh | 5.3 s / 1.44 Wh | 62.5 s / 16.17 Wh | 27.64 Wh |
| r2-h1-v2 | ~150 m | 6.9 s / 1.94 Wh | 29.5 s / 8.33 Wh | 5.1 s / 1.39 Wh | 61.9 s / 16.0 Wh | 27.58 Wh |
| r2-h2-v2 | ~150 m | 6.9 s / 1.92 Wh | 29.5 s / 8.22 Wh | 5.3 s / 1.42 Wh | 64.9 s / 16.83 Wh | 28.33 Wh |
| 200-h1-v1 | ~200 m | 6.8 s / 1.89 Wh | 39.2 s / 11.03 Wh | 5.2 s / 1.39 Wh | 61.8 s / 15.94 Wh | 30.19 Wh |
| 200-h1-v2 | ~200 m | 6.8 s / 1.89 Wh | 39.5 s / 11.08 Wh | 5.3 s / 1.42 Wh | 64.4 s / 16.75 Wh | 31.08 Wh |
| 200-h2-v2 | ~200 m | 6.8 s / 1.92 Wh | 39.5 s / 11.08 Wh | 5.2 s / 1.39 Wh | 63.7 s / 16.53 Wh | 30.83 Wh |
(200 m rows: scope `mc-return-longphase-200`, gate R = max(47.52, 1.25 x E_pred), prediction_exceeded=false for all three; compute-line bracket review of these three pending at the time of writing. The 1.25 multiplier was set after seeing 1.5 would likely reject the cells.)

Cruise progress over ground (truth, 4 cells r1-h1-v1, r1-h2-v2, r2-h1-v1, r2-h1-v2): mean 4.68-4.86 m/s, min 3.98 m/s (speed ramp), max 5.03 m/s.
Peak pack power varies by phase and flight (capture 1.04-2.87 kW, braking 1.0-2.7 kW, cruise 1.02-3.09 kW, terminal 2.67-3.03 kW), up to 2.7x for the same phase,
which is why peaks are not used. Window mean-upper rates (energy_upper/duration): capture+braking max 0.2775, cruise max 0.2824, terminal max 0.261 Wh/s.
Unreachable (recorded as measurement conclusions): the six v3 (5.05 m/s entry) cells under the 1 Hz HEARTBEAT LOITER confirmation (see limit 2), and the six r3 cells fail the full-pack energy gate
(re-flown shortfall 3.3-11.5 Wh). r2-h2-v1 stays unknown (ULog dropouts inside the native window on three attempts).

## Model (revised after independent review)
`bounds()` returns energy = (p1*capture + p2*cruise_s + p3*touchdown)/3600 with
`cruise_s = (chord + error + 1 + capture_m)/(progress - w)`. It has no braking field, so braking is charged to
capture (`capture_seconds` = measured capture + braking, max over cells, 12.4 s with margin) and the capture power is the
duration-weighted mean-upper of capture+braking. Peak power x time is NOT used: at 3.1 kW it prices a 63 m entry
near 95 Wh against a measured 23 Wh and would refuse every entry.
Per-phase power = measured `energy_upper_hj` / measured duration (window mean upper), floored at the maximum
across the covered cells, then +10% (power) and +10% (time):
- pre-margin rates 0.2775 / 0.2824 / 0.261 Wh/s (capture+braking / cruise / terminal); post-margin 0.305 / 0.311 / 0.287 Wh/s. Terminal seconds: max 64.9 s, 71.4 s after +10%.
- `cruise_min_progress_mps` = 3.9 (measured min 3.98 in the speed ramp), `cruise_max_path_speed_mps` = 5.1 (measured max 5.03).
  `capture_m` = 13.6 s x 5.1 m/s = 69.6 m is charged as extra cruise length, so at 202 m cruise_s = (202+e+1+69.6)/3.9 = 70-73 s, against ~41 s from the measured 4.9 m/s mean; the model deliberately keeps the conservative pin.
- Fields the builder must also set: `capture_power_w`, `touchdown_max_path_speed_mps`, `capture_max_path_speed_mps`,
  `entry_error_m`, `altitude_error_m`, each from the measured truth with its derivation recorded. `capture_radius_m` is left unset (None), because bounds() refuses when capture_m exceeds it and capture_m is 69.6 m by this model.
- The certificate must cover each measured cell: envelope energy at that cell's own entry >= measured `energy_upper_hj`/36; report n and the minimum margin.
Independent recomputation (second review, w = 0): total envelope energy 35.3-36.1 Wh at 63 m, 42.1-42.9 Wh at 149 m, 46.4-47.2 Wh at 202 m (e = 0 / 10 m),
each at or above the measured total of the cell at its own entry (23.1-23.4 Wh at ~63 m, 27.6-28.3 Wh at ~149 m) and phase by phase. Sensitivity: w = 1 m/s gives ~54 Wh and w = 2 m/s ~69 Wh (over the 67.056 gate),
so the separately certified wind limit must be at most ~1.5 m/s. The signer recomputes these numbers; they are not signed values.

## Validity limits (what the certificate may and may not claim)
1. Distance: measured points are ~63, ~149 and ~200 m (three cells at ~200 m: native cruise 39.2-39.5 s, total 30.2-31.1 Wh, below both E_pred 42.2-42.7 Wh and the model envelope ~47 Wh); the 202 m entry is now +1% beyond the longest measurement. Before the 200 m cells this was an extrapolation whose
   cruise-time side is covered only through the conservative 3.9 m/s pin. Capture and terminal do not scale with distance in the data
   (6.8-6.9 s, 62-64 s). The distance limit is 208 m (1.4 x 149) only if reviewers accept a 3% margin; the independent review recommends measuring a ~200 m cell first.
2. Entry speed: only reachable grid points (v1, v2). v3 stays out. (The v3 failure was recorded under 1 Hz HEARTBEAT confirmation; PR 253 asks for 10 Hz, so v3 should be re-measured, not declared permanently unreachable.)
3. Heights: h1 and h2 both covered at ~63 m (r1-h2-v1, r1-h2-v2) and h2 at ~150 m by one cell (r2-h2-v2; r2-h2-v1 unknown).
4. Wind: SITL still air only; `wind_upper_mps` must be certified separately.
5. Power spread: peaks vary up to 2.7x for the same phase across 7 flights, so peak caps are weak; mean-upper with a floor at the max plus margins is used instead.
6. Truth conservation: compute-review-1207.json recorded truth_cons=false for r1-h1-v1, r2-h1-v1 and r2-h1-v2 (true for r1-h2-v2); its values for the three cells added later (r1-h1-v2, r1-h2-v1, r2-h2-v2) are in their review messages, not in that file.
   The compute line has approved brackets and coverage per cell, not a certificate; its review file has no decision field. The builder must refuse cells without an explicit approval record.
7. Coverage: r2-h2-v1 is unknown (ULog dropouts inside the native window, three attempts). The six v3 and six r3 cells are unreachable as described above.
8. Cruise progress statistics and distances above come from the truth logs, not the summary json; they must be bound to a truth-derived file in the certificate.

## Signer/collector work (after review)
- bindings (add to the reviewer list): per-cell esc_log sha256, touchdown_input_sha256, process_boot_sha256, counter_sample_sha256, parameter_sha256; counter bounds_sha256 30a5cbee... and review_sha256 88cd9087...; the counter manifest the measurements used; compute-review file sha plus an explicit approval record and the list of cells; image/PX4 pins, world and DEM shas, package budget, airframe profile, audit/verifier code revisions; margin constants, distance and speed limits; frame binding; `certification_sha256`.
- new provenance constant + `MCRecoveryEnvelope` builder taking the summary json (strict_json_loads, digests), refusing missing bindings.
- tests: bound arithmetic vs the seven covered cells (envelope must cover each measured cell with the stated margin), refusal tests for d > limit, v > limit, wind, mismatched sha.
- no change to `bounds()` formula; no change to wire v2 or the 67.056 gate; goal layer consumes only via the existing return row.

## Review ask
Independent reviewer: (1) is window-mean-upper power with a max floor and +10% power/+10% time acceptable given 7 flights; (2) is the 1.4 distance factor / extrapolation acceptable or must a 200 m cell be measured first (needs the 12-07 r3 energy-gate decision, since r3 does not reach); (3) provenance/binding list complete.
