# X1 模型门禁 · PASS

- 标签 `fixture`
- GGUF SHA-256 `91cb352f3b9fab14746e84ace0fe31d0a18609a8fd8b60e68b260b848b0962bc`
- 证据范围拒绝 0 次
- SFT 失败轮分类 `{'model': 1, 'evidence_scope': 1}`

| 指标 | 判定 | 分子 / 样本 | 门槛 |
| --- | --- | ---: | --- |
| schema_validity | PASS | 2 / 2 | min 1.0 |
| identity_echo | PASS | 2 / 2 | min 1.0 |
| unnecessary_actions | PASS | 0 / 11 | max 0 |
| deadline_miss_rate | PASS | 0 / 2 | lt 0.01 |
| turn_latency_over_5000_rate | PASS | 0 / 2 | lt 0.01 |
| event_tool_first | PASS | 1 / 1 | min 1.0 |
| retask_structure | PASS | 1 / 1 | min 1.0 |
| retask_timing | PASS | 1 / 1 | min 1.0 |
| battery_structure | PASS | 1 / 1 | min 1.0 |

| 用例 | 门禁 | 飞行状态 | 未满足的检查 | 范围拒绝 |
| --- | --- | --- | --- | ---: |
| mc-hover-waypoint-return | PASS | pass |  | 0 |
| vtol-transect | PASS | pass |  | 0 |
| ramped-wind | PASS | pass |  | 0 |
| mc-link-loss | PASS | pass |  | 0 |
| mc-battery-drop | PASS | pass |  | 0 |
| evidence-follow-event | PASS | pass |  | 0 |
| evidence-follow-cadence | PASS | pass |  | 0 |
| quiet-cadence | PASS | pass |  | 0 |
| long-range-transect | PASS | pass |  | 0 |
| long-range-wind | PASS | pass |  | 0 |
| corridor-dogleg | PASS | pass |  | 0 |

- 证据范围拒绝原因 `{}`
- 模型轮延时直方图（ms）`{'le_100': 2, 'over_5000': 0}`
- 决策回执延时直方图（ms）`{}`
- 计时覆盖 `{'turns_sent': 2, 'timed_turns': 2, 'deadline_unknown': 0, 'requests_unsent': 0, 'disrupted_requests': 0, 'retasks_required': 0, 'retasks_structure_package_checked': 0, 'event_tool_first_eligible': 0, 'event_tool_first_oracle_evaluated': 0, 'battery_structure_eligible': 0, 'evidence_scope_blocked_cases': 0}`
