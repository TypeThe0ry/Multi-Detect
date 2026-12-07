# Native RTL phase-cell program report

Status: evidence consolidation, pending independent review. Basis `ASSUMED_SIM` (SITL only).

The current goal model uses ten reviewed still-air paths (seven from nominal 65 m and 150 m cells and three near 200 m). Its opt-in limit is **208 m HOME chord, 3.5 m/s entry-speed upper bound, and the 83–86 m height interval including uncertainty**. The real long-57 fault is about 202 m from HOME at about 84 m height; its retained frame shows a 5.039633 m/s upper bound and no same-frame counter or HOME return row. A native send 8.053 s later does not repair that missing frame evidence. No fast-path adoption was issued.

## Cell ledger

Rows are grouped by signed scope and report collector status separately from review coverage. Reviewed values are from the exact ten-row replay and the v3b/B1 phase summaries. Per-phase upper bounds can overlap; total Wh uses the whole window, not a sum of rounded phase values. Gate margin is remaining lower-bound energy minus the measurement gate, not the model or product reserve. For prediction scopes it is the minimum logged margin at the checkpoints present; the older full-pack scopes show a decision margin only when the archive supplies its operands. `—` means unavailable or inapplicable. Counts are attempt records with a result (not commands or independent trajectories).

### `mc-return-longphase-full`

Canonical scope SHA-256: `e569bf3c1f6bc74c135285464c647f096c1f68e1c5c3a74731f71d967cb63bf2`.

| Cell | Attempts (collected/aborted) | Reviewed measurement or final recorded disposition | Entry (m / m/s) | Phase upper bounds (capture / cruise / braking / terminal) | Total Wh | Gate margin Wh |
|---|---:|---|---|---|---:|---:|
| `rtl-r1-h1-v1` | 1/0 | `observed_path_only` | 64.753 / 1.213 truth | 6.820s 1.917Wh / 11.976s 3.361Wh / 5.468s 1.472Wh / 62.776s 16.389Wh | 23.083 | 5.505 (decision) |
| `rtl-r1-h1-v2` | 2/1 | `observed_path_only`; aborts: 1× stationary_prearm_truth_or_esc_anchor_missing | 65.939 / 2.766 truth | 6.864s 1.889Wh / 12.280s 3.417Wh / 5.412s 1.444Wh / 64.776s 16.722Wh | 23.444 | 6.033 (decision) |
| `rtl-r1-h1-v3` | 0/4 | No covered native window; aborts: 2× loiter_transition_removed_target_speed; 1× host horizon stabilization did not settle with fresh readback; 1× GPU admission | 65.065 / 4.755 decision | — | — | — |
| `rtl-r1-h2-v1` | 2/2 | `observed_path_only`; aborts: 1× route_fence; 1× same_frame_counter_unbound | 65.085 / 1.205 truth | 6.812s 1.889Wh / 11.980s 3.361Wh / 5.316s 1.417Wh / 64.784s 16.750Wh | 23.333 | 6.355 (decision) |
| `rtl-r1-h2-v2` | 1/1 | `observed_path_only`; aborts: 1× route_fence | 66.006 / 2.816 truth | 6.844s 1.889Wh / 12.296s 3.472Wh / 5.368s 1.444Wh / 64.000s 16.611Wh | 23.361 | 5.866 (decision) |
| `rtl-r1-h2-v3` | 0/2 | No covered native window; aborts: 2× loiter_transition_removed_target_speed | 64.782 / 4.849 decision | — | — | 2.238 (decision) |
| `rtl-r2-h1-v1` | 1/3 | `observed_path_only`; aborts: 1× host horizon stabilization did not settle with fresh readback; 1× GPU admission; 1× route_fence | 150.504 / 1.295 truth | 6.804s 1.861Wh / 29.268s 8.222Wh / 5.340s 1.444Wh / 62.512s 16.167Wh | 27.639 | 1.444 (decision) |
| `rtl-r2-h1-v2` | 1/2 | `observed_path_only`; aborts: 1× route_fence; 1× home_or_position_unbound:(('position', 'reset_counter_outside_frame_age'),) | 150.866 / 2.976 truth | 6.912s 1.944Wh / 29.464s 8.333Wh / 5.104s 1.389Wh / 61.912s 16.000Wh | 27.583 | 1.250 (decision) |
| `rtl-r2-h1-v3` | 0/2 | No covered native window; aborts: 2× loiter_transition_removed_target_speed | 149.257 / 4.945 decision | — | — | 0.927 (decision) |
| `rtl-r2-h2-v1` | 3/3 | Collected, coverage unknown (native-window ULog dropouts in three collected attempts); aborts: 2× stationary_prearm_truth_or_esc_anchor_missing; 1× route_fence | 150.721 / 1.241 pre-write | — | — | 1.500 (decision) |
| `rtl-r2-h2-v2` | 3/1 | `observed_path_only`; aborts: 1× route_fence | 150.678 / 3.006 truth | 6.860s 1.917Wh / 29.476s 8.222Wh / 5.292s 1.417Wh / 64.872s 16.833Wh | 28.333 | 1.527 (decision) |
| `rtl-r2-h2-v3` | 0/6 | No covered native window; aborts: 3× stationary_prearm_truth_or_esc_anchor_missing; 1× GPU admission; 1× route_fence; 1× loiter_transition_removed_target_speed | 149.442 / 4.912 decision | — | — | 0.816 (decision) |
| `rtl-r3-h1-v1` | 0/3 | No covered native window; aborts: 1× loiter_transition_removed_target_speed; 2× energy_reserve | — / — | — | — | — |
| `rtl-r3-h1-v2` | 0/4 | No covered native window; aborts: 1× route_fence; 2× same_frame_counter_unbound; 1× energy_reserve | — / — | — | — | — |
| `rtl-r3-h1-v3` | 0/4 | No covered native window; aborts: 2× GPU admission; 1× route_fence; 1× loiter_transition_removed_target_speed | 227.645 / 3.800 decision | — | — | — |
| `rtl-r3-h2-v1` | 0/7 | No covered native window; aborts: 1× stationary_prearm_truth_or_esc_anchor_missing; 2× GPU admission; 1× route_fence; 2× energy_reserve; 1× same_frame_counter_unbound | — / — | — | — | — |
| `rtl-r3-h2-v2` | 0/2 | No covered native window; aborts: 2× energy_reserve | — / — | — | — | — |
| `rtl-r3-h2-v3` | 0/1 | No covered native window; aborts: 1× loiter_transition_removed_target_speed | 224.735 / 4.926 decision | — | — | — |

The full pack also carried six landing controls (not RTL input rows). One further `r3-h2-v2` attempt ID remains indexed with no recovered result; none of the r3 outcomes is coverage. The original LOITER transition frequently shed staging speed.

Landing controls are not model input rows. The ledger below reports collector status, without a native RTL phase-energy or gate-margin claim.

| Landing control | Collected | Aborted | Indexed without result |
|---|---:|---:|---:|
| `land-h83-hover` | 1 | 14 | 1 |
| `land-h83-moving` | 2 | 10 | 2 |
| `land-h85-hover` | 1 | 6 | 0 |
| `land-h85-moving` | 1 | 5 | 0 |
| `land-h86-hover` | 1 | 6 | 0 |
| `land-h86-moving` | 1 | 4 | 1 |

### `mc-return-longphase-200`

Canonical scope SHA-256: `ac330da4fab5077bced5eefab151d0fae292973a6b109ca645e98cb1bc538446`.

| Cell | Attempts (collected/aborted) | Reviewed measurement or final recorded disposition | Entry (m / m/s) | Phase upper bounds (capture / cruise / braking / terminal) | Total Wh | Gate margin Wh |
|---|---:|---|---|---|---:|---:|
| `rtl-200-h1-v1` | 1/0 | `observed_path_only` | 200.474 / 1.398 truth | 6.824s 1.889Wh / 39.160s 11.028Wh / 5.196s 1.389Wh / 61.848s 15.944Wh | 30.194 | 12.825 |
| `rtl-200-h1-v2` | 1/1 | `observed_path_only`; aborts: 1× native ESC window uncovered | 200.234 / 3.240 truth | 6.792s 1.889Wh / 39.532s 11.083Wh / 5.320s 1.417Wh / 64.384s 16.750Wh | 31.083 | 11.815 |
| `rtl-200-h2-v2` | 1/0 | `observed_path_only` | 199.973 / 3.280 truth | 6.848s 1.917Wh / 39.472s 11.083Wh / 5.152s 1.389Wh / 63.692s 16.528Wh | 30.833 | 11.595 |

### `mc-return-longphase-v3`

Canonical scope SHA-256: `be58c5be697d5ec169fd15b29a441d280aaad3541a8451db8c2a584d65174cbd`.

| Cell | Attempts (collected/aborted) | Reviewed measurement or final recorded disposition | Entry (m / m/s) | Phase upper bounds (capture / cruise / braking / terminal) | Total Wh | Gate margin Wh |
|---|---:|---|---|---|---:|---:|
| `rtl-r1-h1-v3` | 0/2 | No covered native window; aborts: 1× GPU admission; 1× entry_speed_mps_miss | 65.102 / 4.878 decision | — | — | — |
| `rtl-r1-h2-v3` | 0/1 | No covered native window; aborts: 1× entry_speed_mps_miss | 65.077 / 4.915 decision | — | — | 2.266 (decision) |
| `rtl-r2-h1-v3` | 0/2 | No covered native window; aborts: 1× GPU admission; 1× entry_speed_mps_miss | 150.250 / 4.954 decision | — | — | — |
| `rtl-r2-h2-v3` | 0/1 | No covered native window; aborts: 1× entry_speed_mps_miss | 150.068 / 4.933 decision | — | — | 1.083 (decision) |

All four direct-RTL measurement entries on the 5.00 m/s command remained below the 5.00 m/s bin; the preceding two GPU refusals were operational aborts.

### `mc-return-longphase-v3b`

Canonical scope SHA-256: `f35f6f85efec35e4c8678a9a28c26985108315327c81a05be0045f32b96aa2d6`.

| Cell | Attempts (collected/aborted) | Reviewed measurement or final recorded disposition | Entry (m / m/s) | Phase upper bounds (capture / cruise / braking / terminal) | Total Wh | Gate margin Wh |
|---|---:|---|---|---|---:|---:|
| `rtl-r1-h1-v3b` | 0/1 | No covered native window; aborts: 1× entry_speed_mps_miss | 65.074 / 4.975 decision | — | — | 2.100 (decision) |
| `rtl-r1-h2-v3b` | 0/1 | No covered native window; native handover succeeded, fence stopped at 0.4848 m (limit 0.48 m); aborts: 1× route_fence | 65.114 / 5.046 pre-write | — | — | 1.666 (decision) |
| `rtl-r2-h1-v3b` | 0/1 | No covered native window; aborts: 1× energy_reserve | 150.022 / 5.043 decision | — | — | -0.395 (decision) |
| `rtl-r2-h2-v3b` | 1/1 | `observed_path_only`; separate from the ten-row model; outside C1 (5.055781 m/s pre-write); aborts: 1× same_frame_counter_unbound | 150.036 / 5.056 pre-write | 7.064s 1.972Wh / 30.520s 8.639Wh / 5.172s 1.389Wh / 62.844s 16.306Wh | 28.250 | 1.083 (decision) |

### `mc-return-longphase-v3c200`

Canonical scope SHA-256: `1cf06b44141cba6089510802feb9e7e1ab0ebf7d9a17320ad694e7b9b268a5fe`.

| Cell | Attempts (collected/aborted) | Reviewed measurement or final recorded disposition | Entry (m / m/s) | Phase upper bounds (capture / cruise / braking / terminal) | Total Wh | Gate margin Wh |
|---|---:|---|---|---|---:|---:|
| `rtl-200-h1-v3` | 0/1 | Final pre-write veto; reconstructed 5.1098095–5.1098115 m/s above 5.10 bin; zero RTL writes; aborts: 1× entry_speed_mps_miss | 200.033 / 5.093 decision | — | — | 11.272 |
| `rtl-200-h2-v3` | 0/3 | Aborted as flown; `observed_path_only`, **replayed with later-approved rule** (B1); aborts: 1× host horizon stabilization did not settle with fresh readback; 1× same_frame_counter_unbound; 1× native ESC window uncovered | 200.124 / 5.088 pre-write | 7.036s 1.972Wh / 40.552s 11.417Wh / 5.204s 1.389Wh / 63.884s 16.833Wh | 31.556 | 11.735 |

## B-series and the frozen comparison

| Package or replay | Cell | Evidence and disposition |
|---|---|---|
| B1 replay | `rtl-200-h2-v3` | See v3c200 row. 200.124 m / h85.505 m; 5.087975 m/s pre-write upper bound, 5.029481 m/s native truth. 9,949/9,971 ESC intervals ≤20 ms, maximum rise 30 rad/s and peak excess 21 rad/s. Original collector result remains aborted. |
| B1 rejected control | `rtl-200-h1-v2` (003552Z) | Original archive lacked ESC coverage; offline replay exceeded the 60 rad/s thresholds (72 rise; 63 peak excess). The separate collected 004732Z run above is the pinned h1-v2 result. |
| B2 | `rtl-202-h1-v3` | Unsigned, not flown; its contingency for a new flight was not met because the independently reviewed B1 historical replay supplied the requested evidence. |
| B3 | `rtl-202-h1-v3` | Exact original-counter alternate signed; not selected or flown. |
| A4 | `rtl-202-h1-v3` | Exact versioned-counter alternate signed; not selected or flown. |
| B4 | `rtl-202-v2-h1-v1` | Corrected and signed; selected by the coordinator on December 7, 2026. 202 m / h84 m, unmeasured 5.12 m/s command, 0.48 m fence, and >53.08625 Wh remaining lower bound. First launch admission refused on free space; no measurement. |

The eleven-row C1 fit includes the B1 h2 replay. It reproduces 31.556 Wh measured versus 46.362 Wh diagnostic for that row and a minimum phase margin of 0.363 Wh; this is an in-sample check. The independent fast-h1 test must pass the fixed kinematics, time and energy comparisons at both the reconstructed native and pre-write speed limits (≤5.05 m/s), without refitting. Flight guard admission and C1 comparison eligibility are separate. Keep B4 as the only selected attempt and preserve any measurement miss as recorded.

## Scope of the evidence

- One simulated Iowa world, seed, image/PX4, HOME, and bound airframe and measurement inputs. The source/evidence digests and the same-frame certificate are part of the claim. Keep wind at exactly zero; no out-of-domain row or product reserve follows from this program.
- The 200 m measurement gate uses `max(47.52 Wh, 1.25 × E_pred)`. The multiplier was chosen post hoc after a 1.5 screen threatened to reject the cells; it is not an independent validation factor. The full-pack decision margin uses the distinct 67.056 Wh gate.
- Same-HRT duplicate handling caused as-flown coverage losses. Only the independently accepted B1 recovery is counted here as replay coverage. A capture or landing alone is not reviewed phase evidence. ULog gaps, phase cadence, rise/peak and truth/estimator binding are separate audit inputs; the trusted set is the exact approved rows, not every collected file.
- The source-pinned approval refresh for the counter change still requires the issued approval and an independently checked new in-domain frame/certificate. Do not reuse an old approval on changed source pins.

## Evidence locations

- `/data/scratch/cx/altair/dispatch1125/{annot,annot2,annot3,annot200,annotv3b,annotv3c200}`: reviewed summaries, raw-attempt references, phase windows and B1 comparison.
- `/data/scratch/cx/altair/terrain-goal/G3-G4-inventory.MU6uW38P/`: result inventory, source scopes and reproduction commands. NAS archive under `/mnt/nas/AdminHome/volatic/phasecell-attempts-1207`.
- `/data/scratch/cx/altair/terrain-goal/REPLIES.md`: B1 acceptance/rejection, C1 frozen comparison, exact B4 review, independent v3c200 h1 replay and coordinator disposition. The independent v3c200 h1 replay supersedes the earlier plan-tolerance hypothesis for this specific veto.
