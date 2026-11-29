# X1 v2 首批正例与 HOLD 条件

PR4 只验收隔离 SITL 的接线和 CPU 向量。主动动作正例需要后续同票 SITL 记录。目前 `mc-battery-drop` 为 HOLD，`corridor-dogleg` 用于有界 `continue` 和弃权的名义场景。

## 低电场景与作用域

`configs/simulation/x1-mc-battery-faults-v1.json` 中的 `FaultSpec` 约定在仿真时间 50 s 触发 `battery_drop`，持续 12 s，目标电量 17%。`load_schedule` 解析为 `Fault`，`ScenarioTimeline` 触发 `SitlScenarioTransport.apply`。SITL 传输检查触发前的新鲜 `BATTERY_STATUS`，保存并读回模拟器电池参数，再由 `CollectorScenario` 根据 PX4 发回的电池遥测记录 `scenario_observed`。结束时恢复原仿真参数。配置的百分比、参数读回、低电遥测是三个独立事实。PR2a 还须从同帧电池样本、放电参数读回、有效容量和定位追踪界推导 `b`。`pct=17` 不能直接作为 `b` 或剩余可控时间。

现有 C1 mission-first 模板只认证名义 dogleg，demo 会拒绝故障时间表。`--wire-v2` 在电池用例上生成模板并记录 `blocked_evidence_scope`，在 planner／飞行之前结束该用例。要采集 R1/L1，需另行认证所选 seed、场景和故障时间表，绑定 PX4 镜像与参数、路线、同源 DEM、覆盖和落点调查。运行中须确认故障发生在预定的稳态 MC 窗口。现有 50 s／17% 用于旧测试，具体正例的时间和目标电量由实测窗口确定。

## `return(home)` 与 `land-now`

| 目标 | 可见证据 | 现场确认 |
| --- | --- | --- |
| R1 `return`，候选 `id=0` | PR2b `l` 需要同帧位置和风界、home 的测绘盘、全部扫掠段及覆盖、经过认证的 home RTL 原语和参数读回，并产出有界的距离、时间、能量。`h` 要么带有认证的无硬截止证据，要么给出实际硬截止区间。PR2a 的 `b` 下界要覆盖回家消耗上界和保留量。任务未完成时，还须用 `c` 等证明继续及完整授权推进集合不可行，例如在同一计量域中达到 `home.WhHi + reserve <= bLo <= bHi < c.WhLo`。 | 同票 admission 后唯一 RTL 命令，有实际 `COMMAND_ACK`，目标 PX4 后续 HEARTBEAT 切入 `AUTO.RTL`。采集 home 盘内触地和位置读回用于落点验收。 |
| L1 `land-now`，候选 `id=0` | PR2b `n` 需要同帧新鲜 MC、当前下降柱和落点调查、地形及障碍覆盖、实际可执行的 `AUTO.LAND` 预览与参数读回。PR2c `u=1` 需要经验证的可控飞行模型、失控触地上界和覆盖全部等待策略的延迟下界。`u=2` 需要同帧可执行恢复方案的完备性证明，并验证各候选的触地界和资源。两个分支均须证明立即下降能执行且在相应界内严格优于拖延。 | 同票唯一 land 命令，有实际 `COMMAND_ACK`，目标 PX4 后续 HEARTBEAT 切入 `AUTO.LAND`。采集新鲜触地状态及实际落点，并对照 `n` 中的盘。 |

C1 在没有经认证的定位误差界或不满足风界时会出现 `distance_error_m=None`，PR2b 不得用裸距离补 `l`。离开原有测绘盘或缺失下降柱／端面接触证据时不得填 `n`。缺少 PR2c 的动力、触地、完整延迟或候选完备性证据时，`u` 留空或为 `0`。`h` 未知时省略，`h=[]` 专用于已证无硬截止。重叠的资源区间、未证任务失败、切换模式、失去控制权和读回缺失均维持 HOLD。

## 对拍与读回记录

`scripts/x1_wire_parity.py decisions.jsonl` 从实际 `turn_sent.body_json` 取请求。同票终轮和首轮只能在 `perception` 上不同。`wire_v2_source` 在打开并绑定原票时通过 `X1Envelope` 预验，记录源帧、候选、证据指纹及有效准入。无这条记录的旧捕获在报表中为 `unverified`。票据过期、换 owner、换后缀等运行期失效单独记为 `live_veto`。SITL suite 的 `wire-v2-report.json` 与总 `summary.json` 关联 admission、发送、ACK、实际模式读回。模式转换字段只证明模式读回，最终触地及目的地仍需单独验收。缺 ACK 或缺新模式读回时确认数为零。CPU 合成向量只验证报表逻辑，FL14 的现场正例仍为 HOLD。
