# X1 延迟 retask 票据（deferred_retask）设计 v1

状态：草案，待独立评审。范围：SITL / ASSUMED_SIM / evidence-follow-event-v2 / `--retask-cpu-decision`，新增 flag `--retask-deferred`，默认关闭，关闭时所有路径字节不变。

## 1. 问题

慢模型（Orin Nano 上 2B，每轮 3–10 s，一次决策 = 至多 2 次工具调用 + 终答 ≈ 9–30 s）无法在边界 tick 前后几百毫秒内完成决策：

- 目标检测只在最后一条 FW 航段末端的边界采样一次（`x1_scenario.py` `detection_ready`），事件、票据、`preview_retask` 全挤在边界 tick。
- 旧草案“早期请求不带 r”被驳回：v2 线协议要求 `('r' in fields) == ('retask_menu' in request)`（`x1_visible_evidence.py:460`），无 r 的请求没有可选的 retask。
- 缓存回复重绑定到新提议会破坏：ticket 单次绑定、`request_id`、同帧绑定（`_visible_veto`）、`visible_turn_matches` 对整个请求取哈希。
- 回复无法通过工具新鲜度：`ToolReply.valid_through = min(stamps)+1000 ms`，终答推理 >1 s 时必然过期。

## 2. 核心思路

在最后一条 FW 航段**开头**（T0）开一张“延迟票据”。请求本身是完整、合法的 v2 请求：它携带从**计划**预测的 `r`（以及 `b`、`h`），因此 wire 合法、预言机有意义、模型看到的就是真实的候选。模型在整条航段飞行期间决策。**回复不是授权**：它只是被保留，到边界 tick 时由采集端用该 tick 的新帧、新读数把原有的完整重证明链（`preview_retask` + `reprove_scoped_dispatch` + MotionProof + CAS）再跑一遍，且只能“收窄”预测。任何不一致一律丢弃，飞机继续基线航线（continue）。

## 3. 时间线（最后一条 FW 航段，索引 n = len(legs)）

| 时刻 | 动作 |
|---|---|
| T0：`active_motion_index == n` 的首个 tick，且 target_found 故障窗口生效 | 采集端取一次注入检测，`first_seen_ms = T0`，事件 `target_found` 时间 = T0。构造**预测帧**（见 §4），用其调用 `preview_retask` 得到 `forecast`（含 r）。开 `deferred_retask` 票据，渲染 v2 请求（含 r/b/h/menu），提交模型。 |
| T0…边界 | 模型进行工具调用：`look`/`target_status` 由采集端按**调用时刻**重新采样（§5）。终答回来后，若尚未到边界，**保持**（`decision tick` 已有 `retask and step_boundary is False → return` 的保持语义）。 |
| 边界 tick（`active_motion_index == n+1`、`step_boundary`） | 用该 tick 的新帧与新读数重新 `preview_retask` 得 `candidate`；核对 §6 全部条件；通过后走现有 `_apply_reply` → `executor.apply` → `visible_retask(..., offered=forecast)` 路径。 |
| 边界之后 | 票据过期，丢弃；继续基线。晚到的回复丢弃（审计 `deferred_late`）。 |

模型来不及（航段太短或推理太慢）→ 退化为 continue，不会放行任何东西。测试场景的最后一条航段需 ≥ 模型决策时间，这是场景几何参数，不是安全参数。

## 4. 预测帧与预测提议

- 预测帧只来自：已安装计划的几何（最后一条航段终点 `leg.end_ne`、巡航高度、计划速度）+ 采集端当前的风估计/地速（与边界重证明同一来源）+ 当前已安装后缀身份（运行游标，#200）。**不读 Gazebo 真值。**
- 预测边界时刻 `eta_ms = 剩余距离 / 当前地速`；用于票据期限与审计，不用于授权。
- `forecast` = 在预测帧上跑 `preview_retask`，并对资源界 `j` 应用**悲观裕量**（能量、时间；裕量取自 `motion.retask_bounds`，新增 `forecast_margin` 配置项，仅在 deferred 模式使用）。预言机/模型看到的 r 是悲观值；裕量下仍不可达则预言机弃权，模型不应 retask（保守）。
- 预测只用于“模型看到什么”。执行安全完全由边界重证明保证（§6）。

## 5. 观测与工具新鲜度

1. **不允许“冻结的采样”伪造观测**：T0 之后每次采集端取读数（工具调用时、边界 tick），方位/仰角按**当前机体位姿与云台**对固定的目标位置估计**重新计算**（FRD 角随飞机移动）；`position_estimate` 与 `error_bound_m` 保持注入值不变；`captured_ms` 为本次读数时刻。不向模型暴露采样次数或 `first_seen`；审计行记录两个时间。
2. **事件时间**：事件 `t_ms = first_seen_ms (T0)`。`_same_ticket_finding` 改为（仅 deferred 票据）：事件 t_ms == first_seen_ms，且 `captured_ms ≥ first_seen_ms`，`frame.t_ms − captured_ms ≤ RETASK_APPLY_MAX_AGE_MS`；身份比较（track/label/位置估计/误差界）忽略 captured_ms 与角度。
3. **工具结果新鲜度**：每次工具结果在**发给模型时**仍要求龄 ≤ 1000 ms（不变）。deferred 票据的终答不再要求“终答时刻 ≤ min(stamp)+1000 ms”（该条在 >1 s 推理下必败），改为：终答须在票据期限内到达，并且**不能**直接授权任何动作；真正的新鲜度门移到边界——采集端的读数龄 ≤500 ms、派发 ≤1500 ms（#205，不变）。ToolReply 为 deferred 票据新增 `deferred=True`，只放宽这一条，其余检查不变。该放宽只在 deferred 票据上生效。
4. 目标 TTL：deferred 模式下 `project_target_found` 的 TTL 以 `captured_ms` 计，持续到边界；边界后清除。

## 6. 边界重证明（唯一的授权点）

回复只有在以下**全部**成立时才与边界提议绑定，否则丢弃并记录原因：

1. `active_motion_index == source.active_motion_index + 1`；`installed_plan_sha256` 在 T0 与边界一致且等于预测的 `previous_suffix_sha256`；`vtol_state`、`native_hold_active`、`native_owner` 与 T0 一致；revision 未变。
2. 回复为 `retask`，其 plan sha == `forecast.plan_sha256` == `candidate.plan_sha256`；`suffix_sha256` 相同。
3. 发现物身份（§5.2）与模型所见一致；事件仍在有效窗口（`TARGET_FOUND`、ticket 期限 event+30 s）。
4. **只收窄，不放宽**（沿用 `reprove_scoped_dispatch` / `visible_retask` 的既有规则）：`candidate.path.j ≤ forecast.path.j`（逐项），`resources_reachable()` 在 candidate 上成立，终点 home、回收区、清除扫掠由 candidate 的完整 MotionProof 重新验证。
5. 全部既有守卫不变：HARD 下限、MotionProof、clearance、同帧、unsafe 拒绝、时间门、CAS、`check_retask_entry`、首发前再证明。

## 7. 代码改动面（最小）

| 文件 | 改动 |
|---|---|
| `x1_contingency_executor.py` | `_Ticket` 新增 `kind`、`target_index`（=source.active_motion_index+1）、`predicted_previous_suffix`；`open_request` 新增 `ticket_kind="deferred_retask"`（deadline = event+RETASK_CPU_DECISION_MS，仅 retask_cpu_decision 且 flag 开）；`_visible_veto` 对 deferred 票据把 live 绑定比较从“与源帧相等”改为“index == 源+1 且其余相等”。`apply` 的 `retask` 时间门沿用 `retask_cpu_decision`。 |
| `x1_scenario.py` | T0 检测触发（deferred 模式）；预测帧构造；读数按调用时刻重算；`detection_ready` 仍由现有路径负责默认情形。 |
| `x1_scenario_decision.py` | `tick`：T0 开 deferred 票据并保存 `forecast` 为 `pending_retask`；保持到边界；边界重证明后再 `_apply_reply`。 |
| `x1_visible_retask.py` | `_same_ticket_finding`/`tools_match` 的 deferred 变体（身份比较）；`forecast` 悲观裕量；`candidate ≤ forecast` 已有。 |
| `x1_perception_tools.py` | `ToolReply.deferred`；deferred 时仅放宽 `valid_through` 一项。 |
| `scripts/run_x1_closed_loop_suite.py` | `--retask-deferred`（要求 `--retask-cpu-decision`、wire-v2、事件案例）。 |

## 8. 不变量（评审请逐条验证）

- I1 默认关闭；关闭时请求、审计、哈希字节不变。
- I2 回复从不直接授权；仅当边界 candidate 全部通过且 ≤ forecast 才进入 `executor.apply`。
- I3 `forecast` 不进入任何放行判断，只进入模型/预言机输入。
- I4 重复读数的方位/仰角来自当前位姿；位置估计、误差界为注入常量；模型不可见采样次数。
- I5 deferred 对 ToolReply 的放宽仅限一项，且只在 deferred 票据上。
- I6 ticket 单次使用；晚到/重复/错配回复不会二次使用。
- I7 SITL / ASSUMED_SIM 标注；审计行含 `first_seen_ms`、`captured_ms`、`forecast_sha256`、丢弃原因。

## 9. 需要评审回答

1. 预测帧用计划终点 + 悲观裕量，会不会让 `select_v2` 在 T0 选出、而边界候选被 §6.4 拒绝的情况过多？裕量如何定？有没有更好的预测来源？
2. §5.3 放宽工具新鲜度是否等于“绕过”？如果是，有无只改“终答时刻”而不削弱“工具结果发给模型时的龄”的更小改法？
3. `_visible_veto` 的“index == 源+1”是否打开了新的重放窗口（例如 T0 之后、边界之前安装了别的后缀）？
4. `visible_turn_matches`/`request_sha256` 对同一请求在 T0 与边界的一致性：模型工具调用后的 `visible_turn` 是否仍绑定 T0 的请求？
5. FW 无法悬停：航段长度、边界等待（`_boundary_waits` 50 ms）与 deferred 的交互。
6. 采集端“按调用时刻重算方位”的实现是否会泄露真值或削弱 ASSUMED_SIM 标注？

## 10. 测试计划

- 单元：deferred 票据开启/期限/单次使用；`_visible_veto` index==源+1；`tools_match`/`_same_ticket_finding` 变体；forecast 裕量；ToolReply 放宽仅 deferred。
- CPU 回放夹具，边界结局：①一致→安装 ②plan 不同 ③发现物身份变 ④candidate.j > forecast.j ⑤回复晚于边界 ⑥航段内 revision/后缀变化 ⑦continue 回复。
- 默认路径字节不变（现有 retask 测试全绿 + 新增 golden）。
- 单架 SITL 零重试验证（slot 5–7，容器名带 `-slot-N-`，共享飞行锁），再用 CPU llama 实飞。
