# Long-distance MC return phase-entry model (draft for independent review)

Basis `ASSUMED_SIM`, scope SITL-only. Nothing here is a flight claim. Status: DRAFT, no code, no signed byte changed.

## Purpose
`MCRecoveryEnvelope` (src/multidetect/autonomy/x1_visible_recovery.py) bounds one native RTL from an entry
point through capture, one monotone cruise and terminal descent. Today its fields are filled only for near-home
entries. The long-57 real fault is ~202 m from HOME and returns `mc_phase_envelope_does_not_cover_entry`,
so the goal layer gets no return row. This spec says how the isolated phase-cell measurement
(`mc-return-longphase-full`, scope sha e569bf3c...) turns into a reviewed envelope for that entry.

## Measured inputs (full pack, native RTL, upper bounds; summary json
`dispatch1125/annot/phase-energy-summary.json`, brackets reviewed by the compute line 12-07, which recomputed them and found them matching)
| cell | entry from HOME | capture | cruise | braking | terminal | total |
|---|---|---|---|---|---|---|
| r1-h1-v1 | ~63 m | 6.8 s / 1.92 Wh | 12.0 s / 3.36 Wh | 5.5 s / 1.47 Wh | 62.8 s / 16.39 Wh | 23.08 Wh |
| r1-h2-v2 | ~64 m | 6.8 s / 1.89 Wh | 12.3 s / 3.47 Wh | 5.4 s / 1.44 Wh | 64.0 s / 16.61 Wh | 23.36 Wh |
| r2-h1-v1 | ~148 m | 6.8 s / 1.86 Wh | 29.3 s / 8.22 Wh | 5.3 s / 1.44 Wh | 62.5 s / 16.17 Wh | 27.64 Wh |
| r2-h1-v2 | ~150 m | 6.9 s / 1.94 Wh | 29.5 s / 8.33 Wh | 5.1 s / 1.39 Wh | 61.9 s / 16.00 Wh | 27.58 Wh |
Cruise progress over ground (truth): mean 4.68-4.86 m/s, min 3.98 m/s (speed ramp), max 5.03 m/s.
Peak pack power varies by phase and flight (capture 1.06-2.87 kW, braking 1.0-2.7 kW, cruise 2.7-3.1 kW, terminal 2.67-2.88 kW). Unreachable (recorded as measurement conclusions):
all v3 (5.05 m/s entry) cells under the current 1 Hz HEARTBEAT hand-over; r3 (longest) cells fail the
full-pack energy gate (shortfall 3.3-11.5 Wh). Four more collected cells lack ULog/ESC coverage (see limit 7).

## Model (revised after independent review)
`bounds()` returns energy = (p1*capture + p2*cruise_s + p3*touchdown)/3600 with
`cruise_s = (chord + error + 1 + capture_m)/(progress - w)`. It has no braking field, so braking is charged to
capture (`capture_seconds` = measured capture + braking, max over cells, 12.4 s with margin) and the capture power is the
duration-weighted mean-upper of capture+braking. Peak power x time is NOT used: at 3.1 kW it prices a 63 m entry
near 95 Wh against a measured 23 Wh and would refuse every entry.
Per-phase power = measured `energy_upper_hj` / measured duration (window mean upper), floored at the maximum
across the covered cells, then +10% (power) and +10% (time):
- capture+braking: ~0.31 Wh/s; cruise: ~0.28 Wh/s; terminal: ~0.26 Wh/s (about 1.0 kW).
- `cruise_min_progress_mps` = 3.9 (measured min 3.98 in the speed ramp), `cruise_max_path_speed_mps` = 5.1 (measured max 5.03).
  At 202 m this gives cruise_s of ~62 s by the model, against ~41 s from the measured 4.9 m/s mean; the model deliberately keeps the conservative pin.
- Fields the builder must also set: `capture_power_w`, `touchdown_max_path_speed_mps`, `capture_max_path_speed_mps`,
  `entry_error_m`, `altitude_error_m`, `capture_radius_m`; each from the measured truth with its derivation recorded.
- The certificate must cover each measured cell: envelope energy at that cell's own entry >= measured `energy_upper_hj`/36; report n and the minimum margin.
Expected model result at 202 m with these pins: roughly 2 + 62*0.31 + 64*0.29 Wh before margins, i.e. well under the 95 Wh pack; the signer recomputes it, the number here is an estimate only.

## Validity limits (what the certificate may and may not claim)
1. Distance: measured points are ~63 and ~149 m only; two distances cannot validate linearity, so 202 m is an extrapolation (+36%) whose
   cruise-time side is covered only through the conservative 3.9 m/s pin. Capture and terminal do not scale with distance in the data
   (6.8-6.9 s, 62-64 s). The distance limit is 208 m (1.4 x 149) only if reviewers accept a 3% margin; the independent review recommends measuring a ~200 m cell first.
2. Entry speed: only reachable grid points (v1, v2). v3 stays out. (The v3 failure was recorded under 1 Hz HEARTBEAT confirmation; PR 253 asks for 10 Hz, so v3 should be re-measured, not declared permanently unreachable.)
3. Heights: h2 is covered by one cell only (r1-h2-v2); both r2-h2 cells are uncovered. No h2 data near 150 m.
4. Wind: SITL still air only; `wind_upper_mps` must be certified separately.
5. Power spread: peaks vary up to 2.7x for the same phase across 4 flights, so peak caps are weak; mean-upper with a floor at the max plus margins is used instead.
6. Truth conservation: compute-review-1207.json records truth_cons=false for r1-h1-v1, r2-h1-v1 and r2-h1-v2 (true only for r1-h2-v2). The compute line has approved the brackets, not a certificate; their review file has no decision field. The builder must refuse cells without an explicit approval record.
7. Coverage: four collected cells are not usable (r1-h1-v2, r2-h2-v1, r2-h2-v2: ULog dropouts inside the native window; r1-h2-v1: ESC counter invalidated by a duplicate hrt). Re-flights are queued.
8. Cruise progress statistics and distances above come from the truth logs, not the summary json; they must be bound to a truth-derived file in the certificate.

## Signer/collector work (after review)
- bindings (add to the reviewer list): per-cell esc_log sha256, touchdown_input_sha256, process_boot_sha256, counter_sample_sha256, parameter_sha256; counter bounds_sha256 30a5cbee... and review_sha256 88cd9087...; the counter manifest the measurements used; compute-review file sha plus an explicit approval record and the list of cells; image/PX4 pins, world and DEM shas, package budget, airframe profile, audit/verifier code revisions; margin constants, distance and speed limits; frame binding.
- new provenance constant + `MCRecoveryEnvelope` builder taking the summary json (strict_json_loads, digests), refusing missing bindings.
- tests: bound arithmetic vs the four cells (envelope must cover each measured cell with the stated margin), refusal tests for d > limit, v > limit, wind, mismatched sha.
- no change to `bounds()` formula; no change to wire v2 or the 67.056 gate; goal layer consumes only via the existing return row.

## Review ask
Independent reviewer: (1) is window-mean-upper power with a max floor and +10% power/+10% time acceptable given 4 flights; (2) is the 1.4 distance factor / extrapolation acceptable or must a 200 m cell be measured first (needs the 12-07 r3 energy-gate decision, since r3 does not reach); (3) provenance/binding list complete.
