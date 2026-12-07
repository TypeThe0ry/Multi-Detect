# Long-distance MC return phase-entry model

Basis `ASSUMED_SIM`. The model is an opt-in for the goal-mode SITL harness. The reviewed domain is still air, up to a **208 m HOME chord**, **3.5 m/s entry-speed upper bound**, and **83–86 m above HOME including altitude uncertainty**. The retained long-57 fault entry (~202 m, ~84 m, 5.039633 m/s) remains uncovered. It also lacks a causal same-frame counter and HOME return row. A successful replay of a different frame does not repair that historical frame.

## Measurement basis

The builder (`scripts/x1_mc_long_envelope.py`, PR 270) binds ten exact `observed_path_only` native returns: seven nominal 65/150 m v1/v2 cells and three nominal 200 m v1/v2 cells. The three near 200 m measure 39.160–39.532 s of billed cruise and 30.194–31.083 Wh over native return. The [program report](PHASECELL_PROGRAM_REPORT.md) records each cell, separately identifies as-flown and replay coverage, and lists phase timing, energy and gate margins.

The source corpus is the still-air Iowa world, same seed and pinned PX4, image, airframe, HOME and counter inputs. The 200 m scopes used a measurement gate of `max(47.52 Wh, 1.25 × E_pred)` after 1.5 was judged likely to reject those cells. That post-hoc choice is distinct from the fit margins, the original full-pack 67.056 Wh measurement gate and any product reserve.

## Bound calculation

`MCRecoveryEnvelope.bounds()` is unchanged. It prices a capture/braking block, a cruise block and a touchdown block. The fit derives per-block mean-upper power from each reviewed cell and uses the maximum across the cells, then applies 10% power and time margins as defined in the builder. Braking is billed with capture; the coverage check apportions it by the measured capture and braking durations to check both contributions. The whole-window energy bound is checked separately from overlapping phase windows. Peak pack power is not multiplied by the full window duration.

Cruise progress is pinned at 3.9 m/s, and cruise path speed at 5.1 m/s. The model charges a capture displacement allowance based on capture time and at least 5.1 m/s, a truth-derived horizontal error floor, and 1 m HOME datum allowance. The 208 m check applies to chord before these allowances; it is not an allowance for wind, increased entry speed or extra hover. At zero wind the cruise duration in the bound uses `(chord + horizontal error + HOME allowance + capture displacement) / progress`. The builder verifies per-cell phase, total and cruise-time margins and rejects missing or mismatched provenance.

## Evidence and frame binding

The adoption path (PRs 276 and 280) requires `--goal-longphase-approval` with the matching external file digest. The verifier recomputes pinned cells, fit, coverage and source checks. The model digest binds the coordinator decision. Its certificate binds the exact frame, same-frame truth and HOME readback; if the second preview cannot validate the certificate, the harness retains the baseline preview. Only a matching in-domain frame can emit the labelled row. Positive wind, excess speed or chord, out-of-domain altitude uncertainty, mismatched pins and tampered approval do not grant coverage.

A counter producer or verifier change requires fresh reviewed source pins and evidence, a replacement approval and a checked in-domain frame/certificate. The unchanged ten-row fit is not a substitute for those bindings. Historical signed files and as-flown outcomes are retained.

## Fast-entry boundary

Direct RTL removed the prior LOITER speed loss but did not establish 5 m/s coverage near 200 m as flown. At 5.00 m/s commanded, all four v3 measurement entries missed the 5.00 m/s lower bin edge. At 5.13 m/s commanded, v3b collected one near-150 m h2 path, while the other cells yielded a speed miss, fence stop or energy shortfall. At ~200 m, the v3c200 h1 decision was within the bin, but independent replay reconstructed the later pre-write upper bound above 5.10 m/s and verified zero RTL writes. The h2 native path landed but lost as-flown counter coverage; B1 is an independently reviewed historical replay with the later-approved counter rule.

The frozen C1 comparison includes B1 in its training data and is diagnostic only. B4 is a separate fast-h1 holdout. The 5.00–5.10 m/s measurement bin, decision and pre-write guards, and C1's ≤5.05 m/s evaluation ceiling are separate. A holdout miss, fence stop or shortfall is final. Even a passing holdout would require a reviewed domain change and a separate adoption decision before the goal harness could use a fast-entry row.
