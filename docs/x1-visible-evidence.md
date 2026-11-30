# X1：只用模型可见输入生成 oracle 标签

`evidence_from_request(request, *, profile, package_constants, tool_results=None)`
只接受模型最终决策那一轮的 `x1.contingency.request.v1` JSON（不是外层聊天
请求）、同一轮模型可见的有序工具结果，以及固定参考资料。`AirframeProfile` 与
`VisiblePackageConstants` 必须对训练/评测的同一 profile/任务包固定版本；禁止根据
当票现场放行、SITL 真值或执行结果补写常量。常量中的 `authorized_actions` 是从模型
可见的任务包授权句或等价结构化字段**预先**规范化得到的白名单；这里不猜测自然语言
含义，也不把 `request.actions`（协议菜单）当成授权。函数不读文件、时钟或执行器，
不修改入参；返回固定键顺序 `continue, return, land-now, retask`。工具调用列表的顺序
有意义，JSON 对象键顺序没有意义。

## Evidence 字段来源

| 字段 | 来源及含义 |
| --- | --- |
| `action` | 四种候选动作；协议中的 `retask` 即「有授权才考虑重规划」。不合成 `loiter`。 |
| `proof_bound` | 可见代理条件：请求 schema 正确、顶层 `remaining_plan_sha256` 是 64 个小写十六进制字符且等于 `mission_progress.remaining_plan_sha256`。这不验证实体轨迹。 |
| `installed_continue` | 上述绑定成立，且 `mission_progress.step_id`、`.primitive` 都是合法请求 token。 |
| `control_verified` | 可见代理条件：`request.native_owner` 显式为 `null`，主动候选还须有新鲜的稳定 `mc`/`fw` 模态；不等同于飞控控制权验证。被动 CONTINUE 不要求模态可见。 |
| `authorized` | CONTINUE 用已安装后缀，其它动作用公开任务包白名单。 |
| `action_valid` | 必须出现在 `request.actions`；RETURN 还需要 `home_distance_m`，LAND_NOW 需要 `ImmediateLanding.applicable`。RETask 即使获授权也无可见的替代计划与路径，保持 `false`，需求未知。`hold_refs` 不是着陆点或授权。 |
| `resources.battery` | 见下文。不填 `independent_remaining_wh`；模型没有独立的电池检定。 |
| `resources.demand_wh`, `duration_s` | 见下文。没有标定时不填上界；不会拿上界充当下界。 |
| `resources.energy_reserve_wh`, `time_reserve_s` | `profile.endurance.battery_wh × reserve_fraction`（计划余量，不是硬需求）；时间 reserve 不声明，保持 `0`。 |
| `resources.hard_clock`, `plan_remaining_s` | 硬时钟为 `None`。`mission_progress.remaining_time_s` 只填计划预算；`request.deadline_ms` 是票据时限，`eta_s` 是瞬时估算，均不能证明飞行截止时间。 |
| `environment.*` | `terrain_slices=()`、`terrain_complete=false`、`obstacle=UNKNOWN`、`landing_survey_verified=false`、`check_soft_agl=false`、`soft_agl_margin_m=None`。`terrain_ahead` 是名义线上的点采样，`route_status` 是步骤和端点距离；AGL、障碍读数和 `conflict=false` 不是覆盖全候选路径的证明。地形和障碍都始终 `UNKNOWN`。 |
| `emergency.immediate` | 仅当新鲜 `telemetry.vtol.state == "mc"` 且 `"vtol" in profile.landing.methods`，`applicable=true`。`qualified_pad=false`；可执行垂直着陆并不证明此处可以安全着陆。 |
| `emergency` 其它字段 | `sustainable_flight_s` 两端未知、`uncontrolled_contact_proven=false`、`recovery_set_complete=false`、`alternatives=()`、`delay=None`。低电不等于延迟必坠。 |
| `quality` | 绑定、必要的请求字段和定量读数齐备时为 `VERIFIED`（仅指本模型的可见定量输入），缺失、过期或读数不可用为 `MISSING`。独立的地形/障碍/安全场地缺口仍由 `evaluate` 分别处理。 |

## 电池界和时效

- 若 `request.perception.results` 存在，以它为准；只有未携带这个字段时才用
  `tool_results`，该参数只能是同一轮实际展示给模型的有序工具结果。最后一条
  `battery_status` 必须是 `x1.contingency.tool.v1`、`ok=true`、无错误、
  `0 ≤ age_ms ≤ 1000` 的有效结果；读取 `data.remaining_wh` 和
  `data.absolute_error_wh`。最后一条存在但过期或失败，直接记缺失，不回退到旧读数。
- 没有电池工具结果时，回退要求 `state.telemetry.battery.age_ms ≤ 5000` 且其
  `charge_state ∈ {1,2,3}`（与当前请求进度电量来源的可接受状态一致）。优先用
  `mission_progress.remaining_energy_wh` 为中心、静态 `progress_energy_error_wh`
  为误差；否则用 `C × pct/100`、`C × battery_pct_error_points/100`。
  `C = profile.endurance.battery_wh`。当前请求生成器的进度电量可能是保守预算，
  不是经校准的中心观测：只有常量能包络它与真实可用能量的偏差时才启用该回退。
  没标注误差就不默认零；无可信输入则 `Battery.quality=MISSING`。
- 两端为 `max(0, center − error)`、`min(C, center + error)`；中心须落在 `[0,C]`，
  端点向外舍入。VTOL 使用请求内 `age_ms ≤ 1500`。年龄必须是非负整数。
  已封装在请求中的字段没有额外时间基准；离线重放不会让样本继续变老。

## 路径和着陆需求界

没有完整后缀几何，单靠两个距离无法为任意多段路线给出有限需求上界。因此只有
**预先标定**的 `RouteEnvelope` 才能把下列公式用成完整候选界。常量必须覆盖所用任务
包中各合法后缀、航迹绕行、风、转弯、垂直段/接地时间等；未验证覆盖时不要填该
envelope。`CONTINUE` envelope 只适用于必须经过报出的下一航点并在 home 接地的
任务包；`RETURN` 仅对 **home**，既不读 hold 引用，也不假定存在更近的备降点。

记 `h=home_distance_m`、`n=next_waypoint_distance_m`，`δ=distance_error_m`（至少
覆盖可见距离量化及已承诺的定位误差）。用三角不等式 `d(next, home) ≤ n+h`：

```text
Dhi(continue) = h + δ + 2(n + δ) + continue_route.extra_distance_m
Dhi(return)   = h + δ           + return_route.extra_distance_m
v_floor = min(profile.cruise_airspeed_mps, route.min_ground_speed_mps)
base_s = Dhi / v_floor + route.max_stationary_s + visible_hold_s
N = route.max_transitions + int(phase==transition 或新鲜模态为前/后转换)
Thi = base_s + N × transition_max_s
W_hi = power_upper_factor × max(cruise, hover, climb, descent, loiter power)
Ehi = base_s × W_hi/3600
      + N × max(profile.endurance.transition_energy_wh, transition_max_s × W_hi/3600)
```

`extra_distance_m` 必须覆盖经下一点后的全部绕行及飞行段误差；`max_stationary_s`
覆盖除转换和当前可见 HOLD 之外的非平移与进近/下降耗时。`visible_hold_s` 只在
CONTINUE 已在 HOLD 时取 `mission_progress.hold.remaining_s`，未知时不填上界。
`min_ground_speed_mps` 必须是适用于所经 FW/MC 直移段的地速**下限**；瞬时空速
和 `eta_s` 都不是地速保证。`transition_max_s`、每次转换的能耗上限及功率倍率也须
由静态标定覆盖，不能把 nominal/timeout 当作实测保证。对所有模式取功率最大值，
可能偏保守；`phase` 与新鲜模态至少有一项指示转换时只加一次。无转换不需要
`transition_max_s`。MC 的 LAND_NOW 可独立填 `[0, land_now_max_s]` 及
`[0, land_now_max_s × W_hi/3600]`，这些只是已标定的动作代价，不证明能完成。

独立下界只用必经的直线距离及经静态标定的地速上限 `vmax`、持续平移功率下限
`Pmin`：

```text
Dlo(continue) = max(0, h − δ, n − δ)
Dlo(return)   = max(0, h − δ)
Tlo = Dlo / vmax
Elo = Tlo × Pmin/3600
```

没有独立下界常量时，存在上界的量使用平凡下界 `0`；有单端信息但缺另一端时，
当前 `evaluate` 仍把区间判为 `UNKNOWN`。统一用向外舍入；上下界相互矛盾则不输出
该候选区间。`Ehi` 和保守规划器的需求估计绝不写到 `Elo`。只有 `Elo` 严格大于
电池上界才能判定能量不可达；接触或重叠不是不可达，也不是已证可达。

## Selector / gate

```python
visible = evidence_from_request(request, profile=profile, package_constants=constants)
label = select_action(VISIBLE_LABEL_POLICY, visible).action  # L，仅模型可见输入
trainable = label_is_trainable(label, live_admission)         # A，真实独立放行集合
```

`VISIBLE_LABEL_POLICY` 只为已安装的被动 CONTINUE 放宽本来就没有的环境、时间和
未知电量证明；不豁免硬拒绝或绑定/控制前提。`A` 来自 live executor 对同一票据实际
放行的动作集合，不是请求菜单、选择器诊断、猜测或仅发送了命令。若 `L is None`，
或 `L != continue` 且 `L ∉ A`，样本记 `not-trainable`，不写金标，也不从 `A` 选
替代标签。若 `L == continue` 则按被动标签例外保留；若其它 `L ∈ A` 才保留。

当前 wire 没有候选路径的 DEM 扫掠、障碍覆盖、合格落地点、延迟至接地的证据，
也没有替代计划；live 侧车可持有这些以及绑定电池提供器、经核验的任务包约束和各
候选证据。在当前 PR #135 selector 下，可见投影只会选 `continue` 或弃权；即使已
证明原任务不可达，也不能把 `land-now` 标成正确答案。「必坠且立即着陆可行 →
LAND_NOW」由 selector 的完整证据测试覆盖；把它变为可见黄金向量，需要先在公开
协议中提供可验证的紧急条件及可执行着陆证明，并相应审查环境证据契约。不能用
隐藏侧车补造样本，也不能把碰撞/着陆证明设为默认真值来使这个向量通过。

### Scoped MC continuation (`ASSUMED_SIM`, wire v2)

The opt-in MC battery variants can supply `s` and install bit 0 when the
collector's sealed nominal route slot agrees with the active accepted
reposition command, cursor, frame and revision. The event's base-plan digest
is then replaced by the slot's exact remaining suffix digest. Having the same
hash without the slot and command acknowledgement does not establish installation.

`c` uses the mandatory waypoint chords (including the connector home), expanded
or contracted for position and waypoint-acceptance errors. The lower bound only
charges forward flight at the scoped speed cap and a positive 532 W assumed
minimum. That value is the rounded-down median-parameter replay sample minimum
(532.94 W; P5 = 715.36 W), with MC hover used explicitly as a proxy for MC
translation. It is not a measured aircraft or universal controller minimum.
The upper bound reuses the still-air PR152 phase caps, charges both captures
per motion leg, and includes touchdown. An ineligible entry or missing phase
proof leaves `c` absent. Replay statistics, phase times/caps, and the suffix
and entry bindings are recorded outside the model-facing wire.

A settled mandatory waypoint can set bit 2; the nominal AUTO.LOITER
reposition is not installed auto-recovery (bit 3 stays clear). The sealed
runner can confirm an empty retask set and the home-only recovery menu when
its corresponding dispatch and contact gates are conclusive. Neither the v1
renderer nor the default 17% MC profile uses this continuation producer.
