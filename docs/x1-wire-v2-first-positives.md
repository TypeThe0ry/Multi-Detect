# X1 v2 首批正例与 HOLD 条件

PR4 只验收隔离 SITL 的接线和 CPU 向量。主动动作正例需要后续同票 SITL 记录。目前 `mc-battery-drop` 为 HOLD，`corridor-dogleg` 用于有界 `continue` 和弃权的名义场景。

## 低电场景与作用域

`configs/simulation/x1-mc-battery-faults-v1.json` 中的 `FaultSpec` 约定在仿真时间 50 s 触发 `battery_drop`，持续 12 s，目标电量 17%。`load_schedule` 解析为 `Fault`，`ScenarioTimeline` 触发 `SitlScenarioTransport.apply`。SITL 传输检查触发前的新鲜 `BATTERY_STATUS`，保存并读回模拟器电池参数，再由 `CollectorScenario` 根据 PX4 发回的电池遥测记录 `scenario_observed`。结束时恢复原仿真参数。配置的百分比、参数读回、低电遥测是三个独立事实。PR2a 还须从同帧电池样本、放电参数读回、有效容量和定位追踪界推导 `b`。`pct=17` 不能直接作为 `b` 或剩余可控时间。

原有 C1 mission-first 模板仍只接受无故障的 `corridor-dogleg`。`--wire-v2 --case mc-battery-drop` 选用独立 `mission-first-mc-battery` 模板，允许规划与 SITL 采集：Iowa Clear Noon、seed 91000、单架次、纯 MC 起飞 → `poi:yard`（正北 320 m、85 m AGL）→ 返家 → 垂直降落。模板绑定任务包、规范化路线和故障时间表的 SHA-256，校验完整模板字节及键集，锁定 PX4 镜像和 `pinned` 参数档、同源 DEM 与 home 圆盘（半径 16 m，中心 DEM 坐标 `[0, 0, 318.23]`，高程单位为 m AMSL）。仍要求经验证的 site bounds、runner 自有的无签名 SITL 传输，以及故障触发时新鲜的稳态 MC 读数。旧模板和不带 `--wire-v2` 的用例不变。

该作用域让用例进入采集路径，不代表已观察到 R1/L1。没有同帧校准生产器时，`visible_evidence_gaps` 保留 `distance_error_m: null`、电量区间、可执行恢复路径和落点证据的缺口；空 `suffixes` 表示没有已认证的 `continue` 扫掠。模式读回与触地标记不能替代同一 DEM 坐标系下带误差界的落点观测。不得使用首末 NED 样本差或 17% 目标电量补足这些证据。`wire-v2-report.json` 逐票列出对拍和 native 命令链，缺实证时 `positive_evidence` 为 `HOLD`。

## `return(home)` 与 `land-now`

| 目标 | 可见证据 | 现场确认 |
| --- | --- | --- |
| R1 `return`，候选 `id=0` | PR2b `l` 需要同帧位置和风界、home 的测绘盘、全部扫掠段及覆盖、经过认证的 home RTL 原语和参数读回，并产出有界的距离、时间、能量。`h` 要么带有认证的无硬截止证据，要么给出实际硬截止区间。PR2a 的 `b` 下界要覆盖回家消耗上界和保留量。任务未完成时，还须用 `c` 等证明继续及完整授权推进集合不可行，例如在同一计量域中达到 `home.WhHi + reserve <= bLo <= bHi < c.WhLo`。 | 同票 admission 后唯一 RTL 命令，有实际 `COMMAND_ACK`，目标 PX4 后续 HEARTBEAT 切入 `AUTO.RTL`。采集 home 盘内触地和位置读回用于落点验收。 |
| L1 `land-now`，候选 `id=0` | PR2b `n` 需要同帧新鲜 MC、当前下降柱和落点调查、地形及障碍覆盖、实际可执行的 `AUTO.LAND` 预览与参数读回。PR2c `u=1` 需要经验证的可控飞行模型、失控触地上界和覆盖全部等待策略的延迟下界。`u=2` 需要同帧可执行恢复方案的完备性证明，并验证各候选的触地界和资源。两个分支均须证明立即下降能执行且在相应界内严格优于拖延。 | 同票唯一 land 命令，有实际 `COMMAND_ACK`，目标 PX4 后续 HEARTBEAT 切入 `AUTO.LAND`。采集新鲜触地状态及实际落点，并对照 `n` 中的盘。 |

C1 在没有经认证的定位误差界或不满足风界时会出现 `distance_error_m=None`，PR2b 不得用裸距离补 `l`。离开原有测绘盘或缺失下降柱／端面接触证据时不得填 `n`。缺少 PR2c 的动力、触地、完整延迟或候选完备性证据时，`u` 留空或为 `0`。`h` 未知时省略，`h=[]` 专用于已证无硬截止。重叠的资源区间、未证任务失败、切换模式、失去控制权和读回缺失均维持 HOLD。

## 对拍与读回记录

`scripts/x1_wire_parity.py decisions.jsonl` 从实际 `turn_sent.body_json` 取请求。同票终轮和首轮只能在 `perception` 上不同。`wire_v2_source` 在打开并绑定原票时通过 `X1Envelope` 预验，记录源帧、候选、证据指纹及有效准入。无这条记录的旧捕获在报表中为 `unverified`。票据过期、换 owner、换后缀等运行期失效单独记为 `live_veto`。SITL suite 的 `wire-v2-report.json` 与总 `summary.json` 关联 admission、发送、ACK、实际模式读回。模式转换字段只证明模式读回，最终触地及目的地仍需单独验收。缺 ACK 或缺新模式读回时确认数为零。CPU 合成向量只验证报表逻辑，FL14 的现场正例仍为 HOLD。
