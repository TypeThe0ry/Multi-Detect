# X1 延迟 retask 票据（deferred_retask）设计 v3

状态：v1、v2 各经一轮独立评审（各 3 个阻断项）；第 12 节为 v3 修订，**与前文冲突处以第 12 节为准**。时间门例外（§12.3）需 TT 批准后才可合并/实飞。范围：SITL / ASSUMED_SIM / evidence-follow-event-v2 / `--retask-cpu-decision`，新增 flag `--retask-deferred`，默认关闭，关闭时所有路径字节不变。

## 1. 问题

慢模型（Orin Nano 2B，每轮 3–10 s，一次决策 ≈ 9–30 s）无法在边界 tick 前后几百毫秒内完成决策：目标检测只在最后一条 FW 航段末端边界采样一次，事件、票据、`preview_retask` 全挤在边界 tick。旧草案“早期请求不带 r”不合法（`x1_visible_evidence.py:460` 要求 `('r' in fields)==('retask_menu' in request)`）；缓存回复重绑定会破坏 ticket 单次绑定、同帧绑定、`visible_turn_matches`；终答推理 >1 s 必败 `ToolReply.valid_through`。

## 2. 核心思路

最后一条 FW 航段开头（T0）开一张 `deferred_retask` 票据。请求是完整合法的 v2 请求，携带**预测的 r/b/h**（forecast），模型在航段内决策。**回复不是授权**：保持到边界，由采集端用边界 tick 的新帧、新读数把现有完整重证明链（`preview_retask` + `visible_retask` + MotionProof + CAS + `reprove_scoped_dispatch`）再跑一遍，只能收窄预测；任何不一致丢弃，继续基线。

## 3. 参数硬约束（v2 新增）

设最后一条航段飞行时长为 `L`，模型 p95 决策时长为 `D`，票据期限 `E = RETASK_CPU_DECISION_MS = 30 s`（从 T0 起算，`x1_contingency_executor.py:634`）。必须 `D + 裕量 ≤ L ≤ E − 裕量`；否则恒退化为 continue。这是场景几何参数（SITL 场景最后一条航段长度），不是安全参数，由启动器在 `--retask-deferred` 下校验并写入审计；校验失败拒绝启动。

## 4. 时间线（最后一条 FW 航段，索引 n = len(legs)）

| 时刻 | 动作 |
|---|---|
| T0：`active_motion_index == n` 首个 tick，target_found 故障窗口生效 | 采集端取一次注入检测：`captured_ms = T0`（此后**不再改写**），事件 `target_found` 时间 = T0。用 §5 的 forecast 构造器得到 `forecast`，开票据，渲染 v2 请求（含 r/b/h/menu），提交模型。 |
| T0…边界 | 工具调用时采集端提供**重读**（§6）。终答回来后若未到边界则保持（`x1_scenario_decision.py:365` 既有语义）。 |
| 边界 tick（`active_motion_index == n+1`，`step_boundary`，`retask_boundary` True，`native_owner is None`） | 做一次**真实再观测**（`reread_ms = 该 tick`），用新帧重新 `preview_retask` 得 candidate，核对 §7 全部条件，通过后走现有 `_apply_reply` → `executor.apply` → `visible_retask(offered=forecast)`。 |
| 边界后 | 票据过期、丢弃；晚到回复审计 `deferred_late`。 |

## 5. forecast 的来源（v2 重做）

评审指出：`preview_retask` 要求 `index == len(legs)+1`、`route_slot.boundary == index`、`frame.retask_boundary is True`、`vtol_state == "fw"`（`x1_visible_retask.py:281-299`），`ticket_preview` 还要求同帧；T0 帧不满足，放宽这些门违反硬约束。因此：

- **forecast 不调用 `preview_retask`。** 新增只读函数 `forecast_retask(live, ...)`，复用同一 `_bound_path` 上界公式（`x1_visible_paths.py:192`）与同一 recipe/menu，输入取最坏情形：起点 = 最后一条航段终点 `leg.end_ne`（带位置误差半径）、boundary = n+1、后缀 = 已安装计划 `steps[n+1:]` 的身份（用采集端运行游标 #200，不读真值）、风 = `wind_upper_mps`、地速 = `min_ground_speed_mps`、位置误差 = 约束中的最大位置误差。
- **不设自由配置的“悲观裕量”**：forecast 即为同公式的上界；它是 candidate 的上界，拒绝只应来自电池/风/revision/后缀变化。
- forecast 只进入模型/预言机输入；**不进入任何放行判断**，放行只看边界 candidate。
- forecast 的 `r` 取自上界 `j`；`JMask` 的 Lo 项/掩码不做“≤”比较。

## 6. 观测语义（v2 重做，修正“新鲜度洗白”）

评审指出：把 `captured_ms` 逐次改成当前时刻会使 500 ms/1500 ms 龄门恒真，等于放宽时间门，且与 `project_target_found`（“observed_ms must stay fixed”）、`injected_target_reading`（“without refreshing its capture time”）冲突。修正：

1. `captured_ms` 固定为 T0，表示“这次检测何时发生”；新增 `reread_ms`，表示“采集端最近一次对同一静止注入目标的再观测”。**这是一个明示的静态目标假设（ASSUMED_SIM，source=fault）**，审计行同时记录 `first_seen_ms/captured_ms/reread_ms`。
2. 再观测只用于：(a) 工具结果的发送龄（`look`/`target_status` 的 stamp 取 `reread_ms`，发给模型时龄 ≤1000 ms，不变）；(b) 边界龄门。位置估计与 `error_bound_m` 为注入常量；方位/仰角按当前位姿/云台对固定位置估计重算（FRD 角随机体移动）；不向模型暴露采样次数、`first_seen`、`reread_ms`、`last_seen_age_ms`。
3. 龄门（仅 deferred）：边界 `frame.t_ms − reread_ms ≤ RETASK_APPLY_MAX_AGE_MS (500)`，首发 ≤ `RETASK_DISPATCH_MAX_AGE_MS (1500)`（均不变），**另加** `frame.t_ms − captured_ms ≤ 票据期限 E`。边界必须发生一次真实再观测，否则放弃。
4. `_target_event_active`/`fault.end_ms`/`TARGET_FOUND_TTL`（2000 ms，`x1_contingency_state.py:35`）：deferred 下目标状态由再观测续期到边界，边界后清除；故障窗口须覆盖 T0..边界（启动器校验）。

## 7. 边界重证明（唯一授权点）

全部成立才绑定，否则丢弃并记录原因：

1. `active_motion_index == source + 1`；`retask_boundary is True`；`native_owner is None`；`vtol_state`、`native_hold_active` 与 T0 一致；revision 未变；`safe_boundary` 的其余条件满足。
2. **后缀语义（v2 修正）**：`installed_plan_sha256` 常态为 None（`x1_visible_paths.py:500`），`previous_suffix` 为 `steps[index+1:]`，index 由 n 变 n+1 哈希必变，因此**不**要求“T0 与边界一致”。改为：forecast 预算的后缀 == 边界 `paths.installed_suffix_sha256`（即 `offered.previous_suffix_sha256 == paths.installed_suffix_sha256`，`x1_visible_retask.py:312` 既有检查），且 `offered.boundary == n+1`。
3. 回复为 `retask`；plan sha == forecast == candidate；`suffix_sha256` 相同。
4. 发现物**身份**一致（track/label/位置估计/误差界；忽略 captured/reread/角度）。
5. **收窄规则沿用既有**：只比较 `j[1]`、`j[3]`（WhHi、sHi）`candidate ≤ forecast`，并要求 `mask & CLEAR`（`x1_scenario.py:1085`、`x1_visible_retask.py:463`）；`resources_reachable()` 在 candidate 上成立。
6. 全部既有守卫不变：HARD 下限、MotionProof、clearance、同帧、unsafe 拒绝、时间门、CAS、`check_retask_entry`、首发前再证明。

## 8. ToolReply/执行器改动（v2 收紧）

- `ToolReply.deferred`：**只放宽 `retask` 终答的 `valid_through`**（`x1_perception_tools.py:710-719` 与 `x1_scenario_decision.py:689` 两处检查一并处理）。`return`/`land-now`/`loiter`/`continue` 等其它动作的终答保持原新鲜度检查与 `standard_deadline`，因为它们会在航段内立即执行，依据的是 T0 冻结的 b/h/r。
- `_Ticket` 新增 `kind`、`target_index (=source.active_motion_index+1)`；`_visible_veto` 对 deferred 票据：live 绑定比较改为 `index == 源+1`，其余字段（`vtol_state`、`native_hold_active`、`native_owner`）保持相等；显式断言 `retask_boundary is True`。
- `open_request`：已有未消耗票据时抛错（堵 `open_request` 不检查 `_ticket` 的缺口，`:640`）；仅 deferred 路径新增，不改默认行为。
- `x1_scenario_decision.py`：`:370` `offered_detection == injected_target_reading(perception)` 与 `:670` `finding != scoped.reading` 在 deferred 下改为身份比较，避免 `retask_finding_ne` 被清空而必拒；`x1_visible_retask.py:311` `offered.reading != reading` 同改身份比较。
- `x1_scenario.py`：T0 检测触发、再观测、`detection_ready` 在 deferred 下由“距终点 ≤28 m”改为“T0 已触发”，不再有边界窗口丢失风险。

## 9. 待实测（前置 spike）

- `safe_boundary`（`x1_scenario_decision.py:348`）要求 `previous.step[1] == signature.step[1]`（mav 航点序号）在 index n → n+1 时是否不变；若变化需在 deferred 下改写该比较（实现前先用现有 SITL 记录核实）。
- 航段内 cadence 票据与 deferred 票据的互斥。

## 10. 不变量

I1 默认关闭、字节不变（含 `ToolReply`/`_Ticket` 新字段 golden）。I2 回复不授权，仅边界 candidate 全通过且 ≤ forecast 才进入 apply。I3 forecast 不进入放行判断。I4 `captured_ms` 固定；再观测单独记账，龄门不被洗白。I5 `deferred` 只放宽 `retask` 终答的一项。I6 ticket 单次使用；晚到/重复/错配丢弃。I7 SITL/ASSUMED_SIM 标注与完整审计（first_seen/captured/reread/forecast_sha256/丢弃原因）。

## 11. 测试计划

单元：期限与硬约束校验；`_visible_veto` index==源+1；`open_request` 重复开票抛错；身份比较变体；forecast 上界 ≥ candidate；ToolReply 仅放宽 retask。回放夹具边界结局：①一致→安装 ②plan 不同 ③身份变 ④candidate.j > forecast.j ⑤回复晚于边界 ⑥航段内 revision/后缀变化 ⑦continue ⑧航段内 `return` 回复仍走原新鲜度 ⑨边界 tick 丢失 ⑩航段 >30 s ⑪回复恰在边界 50 ms 内 ⑫`retask_gimbal_ready` 边界不成立。默认路径字节不变（现有 retask 测试全绿）。单架 SITL 零重试（slot 5–7、容器名带 `-slot-N-`、共享飞行锁），再 CPU llama 实飞。

## 12. v3 修订（第二轮评审，以此节为准）

1. **offer 替换**：forecast 只用于渲染请求里的 r 与作为收窄上界；边界全部通过后，用边界 candidate 替换 `pending_retask` 与 `installed_visible_retask`，首发复证（`check_retask_entry` → `reprove_scoped_dispatch`，含 `offer.path.j`、`offer.reading.captured_ms`、`offer.frame_stamp`、`offer.suffix_sha256`）只对 candidate。forecast 与 candidate 的一致性用 `plan_sha256` + 步骤骨架（去掉含高度的字段，`lower_airborne_suffix` 的 `height` 取 `start[2]`）比较，不比 suffix hash。
2. **多轮工具结果**：2B 模型每轮 3–10 s，前一轮 `look` 在第 3 轮发送时已超 1000 ms，`injected` 缺项使 `tools_match` 必败，放宽 `valid_through` 不解决。deferred 下，每次重发前采集端对 `source=="fault"` 的工具结果以最新再观测重读并刷新 stamp；`tools_match` 与 `_same_ticket_finding` 改为只比身份（class/track/label/位置估计/误差界），不比角度；`ToolReply.deferred` 仅放宽 retask 终答的 `valid_through`。
3. **时间门例外（需 TT 批准）**：deferred 把“静态靶”假设（`x1_sitl_policy.py:20`）从 2 s 级放大到约 30 s，边界 500/1500 ms 龄门实质依赖采集端再观测。范围限定：SITL-only、`source=="fault"`、仅 evidence-follow-event-v2、静态注入目标、默认关闭。再观测**不得自盖 now**：须绑定独立信号——边界帧位姿下，固定位置估计换算的机体射线落在相机视场内，且位置估计/误差界与注入常量逐位一致；否则再观测失败 → 丢弃。真机路径不适用。
4. **字段拆分**：`project_target_found` 的 `observed_ms` 目前同时是 captured 与 TTL 来源（`x1_scenario_observation.py` TTL 判定、`injected_target_reading` 取 `report["t_ms"]`，`x1_contingency_replay.py` 亦调用）。deferred 下新增 `reread_ms`；默认路径输出字节不变，replay 保持原语义（golden 覆盖）。
5. **`_visible_veto` 放宽仅限 `d.action=="retask"`**；非 retask 终答仍由 `standard_deadline`（T0+3 s）挡住，保持现状。测试⑧的断言改为“被 deadline 拒绝且原因不变”。
6. **新事件抢占**：航段内出现新事件（如 battery_drop）时作废 deferred 票据，审计 `deferred_preempted`，由新事件正常开票。
7. **forecast 实现**：不手写路径，构造**反事实帧**（`boundary=n+1`、`revision=1`、`retask_boundary=True`、`vtol_state=fw`、位置取终点并在位置误差半径内取沿/横向若干偏移取最大 j）走同一 `retask_sweep`/`_bound_path`；T0 的 shadow admission（`preview_visible_admission` → `source_proof` → `visible_retask(source_only)`）在 deferred 下跳过。性质测试：对随机偏移 `candidate.j ≤ forecast.j`；构造失败则不开 deferred 票据（恒 continue）。
8. **边界 apply 前**确认 `envelope.veto` 用边界帧的 `remaining_energy_wh`/`remaining_time_s` 复核（b/h 为 T0 冻结值仅供模型/预言机）；补测航段内电池下降。
9. 其余：`_boundary_waits` 在同一 index 会产生多个边界 tick，每 tick 再观测，测试覆盖；`EVENT_TTL_MS=15000` 对已冻结请求无影响，仅说明；行号修正：`record_proof` 内 `finding != scoped.reading`，`TARGET_FOUND_TTL` 在 `x1_scenario_observation.py:10`。

## 13. v3.1 实现期修正（forecast 来源）

实现时核实：§12.7 的“反事实帧走同一 `retask_sweep`/`_bound_path`”**不可行**。`_path_observation` 要求 `readback.point_ne_amsl == frame.position_ne_amsl`、`scope.position.fix_ne_m == frame.position_ne_amsl[:2]`、`frame_id == scope.frame.frame_id`（`x1_visible_paths.py:79-93, ticket_preview`），反事实位置需要伪造已验证的读回，不允许。改为：

- forecast 的资源区间取自**已钉住的 `airborne_retask` 上界**（`x1-assumed-sim-bounds-*.json`：`fw_s/orbit_entry_s/transition_s/mc_s/landing_s` 与对应功率上限），区间下界取 0、上界取各相之和。它是 candidate 的上界**由构造成立**（candidate 的 sweep 受同一组 limits 约束），不依赖伪造读回。
- 代价：上界松，预言机在电量紧时会弃权（保守，不会误放行）。边界 `candidate.j ≤ forecast.j` 与 `resources_reachable()` 照旧。
- 性质测试改为：对现有 `boundary` 夹具的真实 candidate，`candidate.j[1] ≤ forecast.j[1]` 且 `candidate.j[3] ≤ forecast.j[3]`。

## 14. v3.2 实测修正（第一架 SITL）

第一架零重试 SITL（预言机转发器，slot 7）显示：Iowa dogleg 的最后一条 FW 航段只有约 10 秒（230 m），首次有效观测落在边界 tick，ticket 在边界才开，退化为原路径。拉长航段需要重钉整条 case 的 sha 链（package/motion/template/scope），是地形线的场景工程，且超出 corridor 范围。改为不动场景：

- **开票时机**：任一 FW 航段上，剩余到 retask 边界的航线长度 ≤ `DEFERRED_OPEN_WITHIN_M`（340 m = 28 s × 慢巡航速度）时开 deferred 票据。窗口 ≈ 15–28 s，不超过 ticket 期限 30 s。
- **跨航段持有**：`_Ticket.boundary_index`（= len(legs)+1）；`forecast_retask` 允许 1 ≤ index ≤ len(legs)，forecast.boundary 恒为 len(legs)+1；`_visible_veto` 要求 `source.index < boundary_index` 且 `frame.index == boundary_index`；DecisionTick 的 `deferred_wait` 在中间航段边界持有（不拒、不应用），`safe_boundary` 对 deferred 改为 `index == boundary_index`（不要求 mav 序号相等）。
- 仍待 SITL 核实的：T0 路径读回给出 suffix 摘要；forecast 是否让模型看到 ACTION_EXECUTABLE。

## 15. v3.3 SITL 实测收口（第一至第七架）

零重试 SITL（预言机转发器，Iowa dogleg，slot 7）依次暴露并修复：

1. 最后一条 FW 航段只有约 10 s，目标首次有效观测落在边界 tick → 改为按"剩余航线 ≤ 460 m"开票，跨航段持有（§14）。
2. 非边界 tick 上的 v2 证据全是未验证（位置超帧龄、路径距离误差未验证）→ **只在串行边界 tick 开票**；中间 tick 只做再观测。
3. 再观测可达判定：机头 ±60° 锥与云台相机不符（目标在 60–75° 离轴处）→ 改为云台可达：500 m 内且目标在本地水平线以下至少 5°（与机体姿态无关，tailsitter 过渡时机体系仰角会翻到正值）。真机前必须换成标定云台的指向范围。
4. 已安装后缀身份（地形线 #200 运行游标）只在最后一条边界签发 → 对 deferred 放宽到早期 FW 边界（SITL-only）。
5. 边界 tick 第一拍路径读回缺（45 ms 后下一拍才有）→ **仅在路径读回已验证后缀的边界 tick 才开票**，事件保持 due（3 s）直到该拍。
6. 飞行脚本的重试条件、主机负载（<60）、/data（>60G）、GPU 租约都是外部门槛，不是代码问题。

**真机前必须验证**：真实检测器/跟踪器提供再观测（不是对静止注入目标的几何重算）；云台指向范围、相机视场和测距门限取标定值；forecast 上界在真实功率/风下仍是候选上界；mav 航点序号与 `safe_boundary`；中间航段边界处的持有不会遮蔽真实事件。
7. 第七架：T0 开票、forecast_j=[0,69.4,0,304,15]、模型（预言机转发器）2 个工具调用 + retask 终答共约 13 ms 到齐，但从第 2 段起点到边界实际用了约 46 s（航线 430 m，含转弯/等待，平均约 9.5 m/s），超过票据 30 s 期限，被 `decision_timeout` 拒绝。窗口距离改为 `DEFERRED_OPEN_WITHIN_M = 300 m`（第 3 段起点，约 19 s）。

## 16. SITL 结果（第十一架之后，rebase 到含 PR 208 的 main）

| 模型 | 设置 | 结果 |
|---|---|---|
| 预言机转发器 | deferred | 开票→持有→边界装入→orbit→FW 回家→回切→MC 回家→落地，`verify_x1_evidence_follow` 通过（链路证据，非模型能力） |
| 真实 ABL-B（CPU llama） | deferred | 内容正确（look→target_status→retask 计划），但 JSON 少一个 `}`（两次一致）→ invalid_backend_json |
| 真实 FL18 p1 s43 | deferred | 第一架装上：look 6 s、target_status 6 s、retask 计划 14 s（严格 JSON），installed，全程飞完，验证器通过 |
| 真实 ABL-B | `--decision-constrained-json`（schema） | JSON 合法；但 `goal` 被改写，不原样复制菜单计划 → invalid_final_action |
| 真实 FL18 p1 s43 | `--decision-constrained-json` | 装上 |
| 真实 ABL-B | 约束解码 + 钉住菜单计划 | 5 架中第 3 架装上；其余是证据波动（候选 stale ×2：云台就绪；一架请求无电量区间 b：mf_energy_unknown） |

附：不绑核。同一 gguf 在 llama-server 上预填 2.9k token：不绑核 48 线程 9 s；绑 0–23 号核 89 s（被其他项目占用）。CPU 单轮 5–25 s，随主机负载摇摆；deferred 预算 90 s，窗口 460 m（约 46 s）。

已知与本功能无关的失败：`test_x1_assumed_sim::…confined_to_the_scenario_runner`、`test_x1_mission_first_assumed_sim::test_mission_first_ast_allowlist`、`test_x1_model_gate::test_default_gate_output_matches_pre_change_fixture` 在 origin/main 上同样失败。
