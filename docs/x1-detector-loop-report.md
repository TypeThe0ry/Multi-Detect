# X1 检测闭环真值报告

`report` 读取 episode 下的 `mavlink.jsonl` 或 `mavlink.jsonl.gz`，输出逐帧证据、指标和判定。`compare` 将 A 基线和 B 候选 D 的 trace 配对，输出两腿报告、配对行号、同帧指标和 `B − A` 的差值。两个命令都在 CPU 上离线运行。

```bash
PY=/data/projects/Multi-Detect-env/Multi-Detect/.venv/bin/python
"$PY" scripts/x1_detector_report.py report A/mavlink.jsonl.gz --run A/run.json --json-out A-report.json
"$PY" scripts/x1_detector_report.py compare A/mavlink.jsonl.gz B/mavlink.jsonl.gz \
  --a-run A/run.json --b-run B/run.json --protocol ab-protocol.json --json-out ab-report.json
```

## 证据与指标

- Opt-in 闭环向 `mavlink.jsonl` 记录 `collector_x1_detector_frame`。每个进入命令处理的 detector 帧先进入独立清单。收尾时输出一条 `collector_x1_detector_census`，包含预期的帧 ID、仿真时间戳、采集单调时间和 PNG SHA-256。清单覆盖闭环接收并提交处理的帧集合。推理仍在运行时跳过的原始相机帧以及退阶段时取消的推理不在该集合内。
- 真值仍由命令发出后的记录端读取。帧 ID 和闭环采集时间必须精确匹配。真值位置保留原始仿真时间戳，允许与帧相差最多 100 ms。投影使用帧时刻的 C11 姿态和标定，按 `x1_gimbal_eval` 的视锥判定几何可见性。几何可见性不测遮挡。
- 每帧保留检测、tracker 状态、命令、读回、匹配框序号和真值绑定。真值投影点落入任一检测框即记一次命中。单点真值适用于命中率和丢检统计。类别级 precision、框 IoU 和遮挡需额外标注。`LOCKED/observed` 且绑定当前帧的样本计算角度误差，bearing 环绕到 ±180°，elevation 直接相减。汇总对几何可见的有效观测取绝对值 P50、P95、最大值。预测帧保留状态，角误差为空。
- `locked_fraction` 以全部有效帧为分母。`detector_track_lock_rate` 以真值几何可见的有效帧为分母。两者的分子都是绑定到本帧的 `LOCKED/observed`。`lock_gate` 使用 legacy evaluator 的 hold 几何指标。
- 连续真值可见而未命中的帧形成一段丢检。重捕获从该段首个丢检到同一阶段下一次命中计时。离开视野、切换阶段、遇到无效帧或 trace 结束时，未恢复的区间按右删失处理，并保留已观测的长度下界。时延统计包括推理、采集至推理完成、采集至指令开始和采集至读回。读回的主机单调时间和载具时间都必须晚于发送。
- 来源包括 manifest、weights、provider 的 SHA-256 和模型 ID。provider SHA-256 包含选定 provider 名称及安装的 ONNX Runtime 原生运行库文件名与内容摘要。episode、trace 与检测工具返回之间的已记录来源必须一致。

## 运行身份与 A/B 协议

`run.json` 在每腿收尾后绑定原始 trace 的 SHA-256。压缩 trace 按磁盘上的压缩文件计算摘要。`seed` 核对 `episode.json`。其余身份字段填写本次实际运行的场景、路线、环境、策略、共同推理设置和代码版本。推荐使用对应清单或配置的稳定 ID 或摘要。两腿仅替换检测器 manifest 和权重。

```json
{
  "seed": 42,
  "scenario": "SCENARIO_ID",
  "route": "ROUTE_SHA",
  "environment": "IMAGE_AND_ENVIRONMENT_ID",
  "policy": "POLICY_ID",
  "inference": "SHARED_INFERENCE_SETTINGS_ID",
  "code_version": "CODE_SHA",
  "trace_sha256": "TRACE_SHA256"
}
```

开跑前将同样的七个身份字段写到 `ab-protocol.json` 的 `identity` 中。`a`、`b` 各填写一个含 `manifest_sha256` 和 `weights_sha256` 的对象。`tolerances` 填写 `match_rate_drop`（0 到 1 的绝对比例差）、`longest_loss_increase_ms` 和 `reacquisition_p95_increase_ms`（非负毫秒数）。工具要求显式提供三项容差。审批及协议锁定时间由运行记录保留。

配对键为任务步、仿真时间戳和帧 ID，且真值目标标识必须相同。供比较的完整帧集合应一致。两腿的采集主机时间和图像内容可以不同。目标命中、丢检和重捕获比较使用双方都可见的帧，另报每腿的可见帧数及锁定比例。仿真调度导致帧集合不一致时，报告照常列出交集和指标，结论为 `HOLD`。

## PASS、FAIL、HOLD

| 判定 | 退出码 | 条件 |
| --- | --- | --- |
| `PASS` | 0 | 帧、真值、来源、几何和运行证据完整，且适用门槛均通过。A/B 还须通过配对、来源固定和回归门。 |
| `FAIL` | 1 | 证据完整，至少一条绝对几何门槛或 A/B 回归门未通过。 |
| `HOLD` | 2 | 证据不完整或运行不符合评估条件。缺帧、错时戳、无真值、重复帧、缺读回、旧 trace 缺清单、来源不明、缺任一腿、无共同可见样本或缺少已登记容差时适用。无法确定重捕获时长的 A/B 比较也留在 `HOLD`。 |

原生 episode 的 `mavlink.jsonl[.gz]`、`episode.json`、视频 manifest 和飞行证据一起确定几何和运行状态。报告复用 `x1_gimbal_eval` 的同一 hold 窗口及瞬态、稳态划分。`lock_gate` 要求几何 `lock_rate >= 0.90`。按可达目标和实测光轴计算 `pointing_error`，要求 P95 ≤ 2°、最大值 ≤ 5°。`track_horizon_error` 使用同一窗口的实测图像滚转定义。绝对 horizon gate 继续采用 legacy `horizon_acceptance` 口径，默认可行样本 P95 ≤ 4°、最大值 ≤ 8°，degraded ≤ 5%，unavailable ≤ 15%，且 `passed=true`。缺失、陈旧、覆盖率或截断证据保持 `HOLD`。运行还需记录 RTF ≥ 0.90、零已观测拒绝 ACK、路线完成和站点规定的最小航程。

A/B 除两腿绝对门槛外，还检查 B 的 `lock_gate` 不低于 A、瞬态和稳态 `pointing_error`、`track_horizon_error` 的 P95 和最大值不升高，并检查可达指向误差和可行 horizon 误差的 P95 和最大值。检测命中率、最长丢检与重捕获延迟 P95 使用协议里的容差。没有丢检的一腿没有重捕获样本，相关差值为 `null`。
