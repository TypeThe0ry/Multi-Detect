# X1 corridor-dogleg 净空诊断（SITL / ASSUMED_SIM）

本文沉淀 `x1-corridor-resize` 的重搜结论，供 `corridor-dogleg` 用例与 `continue` 准入审阅。所有数值都是 CPU 离线回放或 SITL 假设，不是实机测量。

## 1. 结论

- 旧 47 m AGL 几何在 `continue` 的后过渡扫掠上缺少地形余量；合规 FW 样本的证明先在地形门失败。
- 采用重搜第一名（候选 1）：65 m AGL，`(N,E)` = `(-125.000, 216.506)` → `(-225.798, 43.764)`，三腿约 250/200/230 m，FW 总路程约 680 m。实际 Iowa DEM 与障碍库存下，16/16 个 FW 巡航采样点被 CPU 接纳。
- 候选 1 只解决 **FW 巡航 `continue`** 的净空和能量，不能仅靠几何让起飞/MC、前过渡、`back_transition`、MC 返航等阶段产生走廊证明。这些阶段记为“走廊证明器未覆盖”。
- **验收口径**：正式验收只要求 **FW 巡航阶段的 `continue` 被接纳**；其余阶段证明器未覆盖。**候选 1 的 DEM 最小余量仅 +0.325 m、储备后能量余量 +5.7 Wh，不代表可泛化航程。**

## 2. 输入与回放口径

- 基线 `origin/main`：`08a9293e`（PR #110，2×4S 3300 mAh / 97.68 Wh）。历史飞行目录：`x1-corridor-s8/.tmp/s8-injected/run4`。
- 使用 `decisions.jsonl` 的请求/回执、`flight/result.json` 的原始计划、`flight/mission-package.json` 的绑定证据、原模板和 Iowa 6 km DEM。原包含 3,238 个障碍包围盒，回放不删减。
- DEM SHA-256：`4bb6d4a0d3bf3bd6adaf512af722135bbf99448907161a328326a0d620a97cae`，误差界 12 m。
- 名义能量口径：97.68 Wh，20% 储备 19.536 Wh；模板绑定的 SIM 容量为 95.04 Wh。历史回放及下文表格采用当时的 500 W FW 腿证明功率。回放从该容量扣爬升、前过渡和已飞 FW 功耗，最后按执行器公式扣储备。
- 路径：`LiveContinueEvidence.check_entry → build_proof → X1MotionProofBuilder → X1Envelope.veto`。不把 `None` 当成零边距；离线试算不等于 runner 对 package/plan 的 scope SHA 授权。
- 回执 `action=null` 的 `cadence_mode_changed` 不是正式 `continue`；其中仍为 FW 的后过渡入口单独作诊断。

### 当前走廊模板功率

依据 `REPORT-motor-assumed.md` 对 70 份 ULog 的回放，非盘旋 FW 巡航在悲观参数组的未限幅需求 P95 为 699.6 W。Iowa 走廊模板将 `fw_leg_peak_power_w` 从 500 W 提高至 **700 W**（向上取整，仅 SITL `ASSUMED_SIM`）。中值参数组 P95 为 619.6 W（约 **620 W**），用于敏感性对照。

按实际任务包的 65 m AGL、5 m 地形上界、680 m FW 总长、505 m MC 返航项和 19.536 Wh 储备，候选 1 在 700 W 下的静态余量为 **+21.931 Wh**。下文的逐点能量、净空和接纳数字仍对应历史回放。

## 3. 47 m 基线的失败定位

七份合规 FW 样本的证明首先在地形门失败；即使只补净空，能量仍不足。请求 #5 需要 62.44 Wh / 324.39 s，遥测预算 67.68 Wh / 467.292 s，扣储备后为 −9.56 Wh / +52.91 s。#9 在扫掠前即以 `current_fw_airspeed_limit` 拒绝（19.55 m/s，超过 18 m/s 上限）。

#5 全后缀的最坏后过渡片 C4.11 的 DEM 余量为 **−23.95 m**；预测最低过渡 AGL 16.05 m，比机型 30 m 最低过渡高度少 13.95 m。旧航向的 505 m runout 终点 `(−477.78, −163.56)` m 仍在围栏矩形内，所以不是越界，而是地形净空不足。其他输入固定时，旧路线至少要把巡航抬到约 70.95 m AGL 才能填平该缺口；仅抬高度仍不能满足旧 1,204.62 m FW 航线的巡航能量。重搜在 47 m 档的旧路线同样录得 0/16，最小 DEM 余量 −23.95 m。

无扫掠的阶段不是几何问题：

| 原回执 | 原阶段 | 原因 | 移动 POI 或抬高能否改变 |
|---|---|---|---|
| #1 | 起飞/MC | 生命周期没有有效 `active_motion_index` | 否 |
| #2、#3 | 前过渡/MC | 命令索引 0 不属于走廊 `continue` 入口；`front_transition` 不产生扫掠 | 否 |
| #14 | `back_transition` | `_corridor_continue_sweep` 不支持该飞行模式；索引 4 只证明仍为 FW、尚未转换 | 否 |
| #16–#19 | MC 返航/approach | 名义模板只有 suffix `1`，索引 5 的 MC `continue` 要求 suffix `3` | 否 |

## 4. 候选几何对比

| 试验 | AGL m | 两个 POI `(N,E)` m | FW 总长 m | CPU 合规 FW 回放 |
|---|---:|---|---:|---|
| 原始 47 m | 47 | (300,0) → (555,190) | 1,204.62 | 0/16，最小 DEM −23.95 m |
| **候选 1（采纳）** | **65** | **(-125.000,216.506) → (-225.798,43.764)** | **680.00** | **16/16** |
| 候选 1 第二名 | 65 | (-176.777,176.777) → (-229.431,-16.168) | 680.00 | 16/16 |
| 候选 1 第三名 | 65 | (-64.705,-241.481) → (-206.777,-100.714) | 680.00 | 16/16 |
| K 短线 | 75 | (60,0) → (30,52) | 180.07 | 16/16，但首腿约 60 m < 250 m 筛选下限 |

候选 1 的 home、围栏矩形、lowering 逻辑、障碍库存、预算、505 m runout 与所有余量常数均不变；巡航高度对应 383.645 m AMSL。末腿新朝向把 505 m 端点移至 `(495.774, -96.091)` m，并按原围栏与全部障碍重新逐片验证，不是把边界外移。

候选 1 关键余量：

| 项目 | 值 |
|---|---:|
| 最坏 DEM 余量 | +0.325 m |
| 最低预测过渡 AGL | 40.325 m |
| 围栏最小余量 | +38.415 m |
| FW 巡航最小障碍余量 | +49.605 m |

候选 1 的逐腿 CPU 回放（16 个采样点，扣 19.536 Wh 储备；每腿取最差采样点）：

| 腿 / 索引 | 需求 Wh | 可用 Wh | 储备后 ΔWh | 需求 s | 储备后 Δs | 采样点裁决 |
|---:|---:|---:|---:|---:|---:|---|
| 1 / 1 | 56.370 | 81.633 | +5.726 | 280.67 | +106.90 | 全部接纳 |
| 2 / 2 | 53.477 | 79.312 | +6.299 | 259.83 | +111.03 | 全部接纳 |
| 3 / 3 | 51.162 | 76.654 | +5.956 | 243.17 | +108.55 | 全部接纳 |
| 4 / 4（后过渡前仍为 FW） | 48.500 | 76.627 | +8.591 | 224.00 | +127.53 | 接纳 |

## 5. 覆盖边界与验收

协调方验收决定：正式验收只看 **FW 巡航阶段的 `continue` 被接纳**。起飞/MC、前过渡、`back_transition`、MC 返航/approach 不在走廊证明器覆盖范围，报告中如实记为“走廊证明器未覆盖”，既不作为通过条件，也不因此放宽判定。设计选项 B（为这些阶段补走廊 `continue` 证明）不做。宿主仍按原样拒绝这些请求，不改动模式门、判定或余量常数。

候选 1 在 16 个 FW 巡航采样点全部被接纳；19.55 m/s 超速样本仍被 `current_fw_airspeed_limit` 拒绝；无扫掠阶段仍是 `unverified_clearance`。这些是 CPU/SITL 假设结果，不是飞行观测。

## 6. 测试与限制

- `tests/test_x1_corridor_dogleg_clearance.py` 用实际 Iowa DEM 加独立测试障碍，覆盖三条 FW 腿、后过渡发令前仍为 FW 的入口、旧 47 m 拒绝、候选 1 的 FW 巡航接纳、超速拒绝，以及无扫掠阶段的显式断言。
- 未改动任何判定、余量常数、onboard 配置或 `x1-model-gate-v1.json`。候选 1 的数值仅适用于该 `ASSUMED_SIM`、仅 SITL 用例。
- 候选 1 的最小 DEM 余量仅 +0.325 m、储备后能量余量约 +5.7 Wh：它只作为机制验证几何，不代表可泛化航程，也不能外推到更长航线、其他风况或真实机体；真实模型的规划能力不由本诊断证明。

## Live plan-injected flight of candidate 1 (2026-11-29)

Plan-injected (recorded plan, not model planning), FL11 s57 as the decision model, SITL only. The flight completed:
three waypoints reached, `back_transition`, MC return and landing, `flight.status=pass`, 160.5 s from takeoff
complete to landing, 343 m maximum displacement from home.

Decision rounds (19): `continue` was admitted (`continued/no_new_command`) on 3 of the 5 requests made in FW cruise
and rejected (`unverified_clearance`) on 2. Both rejections happened right after a vertex, with the next waypoint
238 m / 258 m away: the aircraft is still outside the new leg's 55 m tube while inside the turn pad, and the
corridor `continue` entry uses the current leg's tube without the vertex pad (conservative by design, see the step 6
review notes). No judgement or margin was loosened. The other phases (takeoff/MC, front transition, `back_transition`,
MC approach) are not covered by the corridor prover and are rejected as before; three `cadence_mode_changed`
rejections are timing races at mode changes.
Acceptance for this case is therefore "continue admitted in FW cruise on straight legs"; admission just after a
vertex was a known gap (see section 7 for the reviewed follow-up).

## 7. 顶点后窗口（vertex turn-pad window）

PR#111 的两次 `unverified_clearance` 都发生在刚过顶点之后：飞机仍在转弯圆盘内，却已不在新腿的 55 m 直筒内，而走廊
`continue` 入口只按“当前腿 tube”判位置，于是被保守拒绝。本节记录对此窗口的定向放宽；**只放宽“位置必须在 tube 内”这一条**。

- 判定改动：`X1MotionProofBuilder._position_in_leg` 现在接受 **当前腿 tube ∪ 当前腿起点顶点的圆形转弯 pad**。pad 半径
  就是 `_corridor_turn_pad_m()`（`2*R_min + fly_through + fw_tracking + wind_drift`），与 `_in_corridor_union` 使用的
  圆盘完全同源；仅对 `index > 1` 且 `vertex_turn_deg > 1e-6` 的真实顶点生效，首腿起点（home）没有 pad。
- 实时入口：`LiveContinueEvidence._corridor_admits` 在 `1 <= index <= n` 时直接复用同一谓词，因此 SITL 入口与
  motion proof 不会出现判定分叉。
- 其余约束原样保留：围栏、DEM、障碍、能量、时间、逐片扫掠、`failure_revalidation_enforced`、空速界、不得跳腿。证明仍从
  实际 fix 出发重新扫掠并逐片检查；pad 只影响“当前位置属于当前腿”这一入门条件，不改变几何、余量常数或危险框。
- 无空窗：第 `i` 条腿接受“tube_i ∪ pad(V_{i-1})”，相邻腿在顶点附近由“上一腿 tube”和“本腿起点 pad”重叠覆盖，不会出现
  “两条腿都不认”。stage 序号仍是 `index -> leg[index-1]`；未到达的后续腿不会被更早的 stage 接纳。
- 回归口径：用 PR#111 被拒请求的 next-waypoint 238 m / 258 m 几何在 CPU 上复放——旧 tube-only 入口判否、新窗口判接纳，
  且 pad 外、tube 外仍 closed，跳腿仍 closed；`corridor=None` 单航点黄金测试逐字节不变。
- 适用边界：仅 `ASSUMED_SIM`/SITL 走廊模式。候选 1 的余量不变（最坏 DEM +0.325 m、储备后能量约 +5.7 Wh），本改动不
  代表可泛化航程，也不改变起飞/MC、前过渡、`back_transition`、MC 返航等未覆盖阶段的拒绝行为。

## 8. Mission-first 的 SITL 验收入口

`scripts/run_x1_closed_loop_suite.py --mission-first` 只运行 `corridor-dogleg`。worker 调用 `generate_x1_assumed_sim_bounds.generate_mission_first` 在本次尝试目录生成精确模板，并将模板和 `--mission-first-profile x1-mission-first-continue-gaps-v1` 同时交给预检及飞行入口。基线用 `--case corridor-dogleg` 选择同一航线。默认清单仍为八个用例。

A/B 应固定任务包、模型、seed 与环境，分别保存 FW 航点到达、返航与接地读回、原生接管和逐票审计。崩溃和 near-miss 的结论需要对应的飞行证据。预检和 CPU 回归覆盖模板绑定及审计损坏路径，实际航迹由 SITL 读回检验。
