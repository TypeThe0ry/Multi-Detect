# X1 电机电气模型（框架，参数待 TT 提供）

状态：`ASSUMED_SIM` 纯计算框架。**尚未接入 Gazebo/PX4，未改任何安全判定、配置、任务包或机架 profile。**
代码：`src/multidetect/sim_teacher/x1_motor_electrical.py`
离线回放：`scripts/analyze_x1_fw_power_electrical.py`
容量影响复现：`scripts/analyze_x1_battery_capacity_impact.py`

## 1. 为什么需要这一层

现有 SITL 没有真实 V×A 来源（见 `REPORT-batt-evidence.md`）：

- `battery_status.current_a` 恒为 `-1`；`current_average_a` 恒为 `BAT_AVRG_CURRENT=15 A`；
- `esc_status.esc_voltage/current/power` 恒为 0；
- Gazebo 模型只有 4×`MulticopterMotorModel` 与 `LiftDrag`，没有 `LinearBatteryPlugin`；
- PX4 `battery_simulator` 只按 `SIM_BAT_DRAIN` 计时降低 SOC。

因此 `REPORT-power.md` 的推力/转速反推是唯一有物理依据的功率证据层。本模块把转速/轴扭矩显式映射到电机电流、母线功率、母线电流、SOC 与限值，为 TT 提供电机参数后做离线复算和后续仿真接线做准备。

## 2. 硬件事实与参数表

| 参数 | 值 | 来源/状态 |
|---|---|---|
| 电池 | 2×4S 3300 mAh 并联 = 4S 6600 mAh | **TT 给定** |
| 标称电压 | 14.8 V（3.7 V/芯 × 4） | **TT 给定**，与 4S 一致 |
| 标称能量 | 14.8 V × 6.6 Ah = **97.68 Wh** | 由 TT 给定值计算 |
| 满电/空电单体 | 4.2 V / 3.3 V（16.8 V / 13.2 V 整包） | 可配置设计值 |
| ESC 持续电流上限 | **80 A（每个电调/电机）** | **TT 给定** |
| 电机数量 | 4 | **TT 给定** |
| 电机 KV | `kv_rpm_per_v = None` | **待 TT 提供** |
| 相电阻等效 | `rm_ohm = None` | **待 TT 提供** |
| 空载电流 | `i0_a = None` | **待 TT 提供** |
| 电调效率 | `esc_eff = None`（0..1） | **待 TT 提供** |
| 电池内阻 | `pack_internal_resistance_ohm = None` | **待 TT 提供** |
| 电池持续放电倍率 | `pack_max_discharge_c = None` | **待 TT 提供**；缺省只报 C 率，不判越限 |
| Gazebo 推力常数 | `motorConstant = 1.3388429752066115e-5 N/(rad/s)²` | 仓库 `model.sdf`，非 TT 硬件实测 |
| Gazebo 扭矩常数 | `momentConstant = 0.025 m` | 仓库 `model.sdf`，非 TT 硬件实测 |

约定：所有“待 TT 提供”的参数默认 `None`。任何必需参数缺失时，模型抛出
`ValueError("missing required motor electrical parameter(s): ...")`，**不使用默认猜测值**。
需要做敏感性分析时只能调用显式 sweep 接口，结果标记为 `ASSUMED_PARAMS_SWEEP`，不得写成实测。

## 3. 公式

Gazebo 侧（`simulation/gazebo/models/delta_tailsitter/model.sdf`）：

```text
T   = motorConstant · ω²                 [N]
τ   = momentConstant · T                 [N·m]
```

电机侧（SI）：

```text
Kv_si = kv_rpm_per_v · 2π / 60           [rad/s/V]
Kt    = 1 / Kv_si                        [N·m/A]
I     = τ / Kt + i0                      [A]
Vm    = ω / Kv_si + I · Rm               [V]
P_motor_elec = Vm · I                    [W]
P_mech = τ · ω                           [W]
```

母线/电池侧：

```text
P_bus = Σ P_motor_elec / esc_eff          [W]
Voc(SoC) = cells · (empty_cell_v + SoC · (full_cell_v - empty_cell_v))
Vbus = Voc(SoC) - I_bus · R_int
P_bus = Vbus · I_bus
```

`I_bus` 取物理根：

```text
R_int · I_bus² - Voc · I_bus + P_bus = 0
I_bus = (Voc - sqrt(Voc² - 4·R_int·P_bus)) / (2·R_int)     (R_int > 0)
I_bus = P_bus / Voc                                        (R_int = 0)
```

能量与 SOC：

```text
E = ∫ P_bus dt
ΔQ = ∫ I_bus dt / 3.6                    [mAh]
SoC = SoC₀ - ΔQ / 6600
```

实现采用逐样本矩形积分；SOC 低于 0 时返回 `energy_exhausted=True`，**不截断、不伪装成 0**。
C 率按 `I_bus / 6.6 Ah` 计算；只有提供 `pack_max_discharge_c` 时才给越限布尔值。

## 4. 限值与拒绝行为

| 检查 | 行为 |
|---|---|
| 缺必需参数 | 抛 `ValueError`，列出全部缺失字段 |
| `esc_eff ∉ (0, 1]` | 抛 `ValueError` |
| 负转速/负扭矩/非有限值 | 抛 `ValueError` |
| 电机数不匹配 | 抛 `ValueError` |
| 单电机电流 > 80 A | `esc_over_current[i]=True`、`esc_any_over_current=True`，并写 warning |
| 母线功率导致 `Voc² - 4·R_int·P < 0` | 抛 `ValueError`（无物理母线电流） |
| C 率超 `pack_max_discharge_c` | `c_rate_over_limit=True`，并写 warning |
| 未给 C 率上限 | `c_rate_over_limit=None`，warning 说明无法判越限 |

## 5. 与现有 X1 口径的关系

- 本模型只新增纯计算和离线回放；**没有改** `x1_corridor_energy.py`、`x1_plan.py`、MotionProof、executor、PX4 参数或任务包。
- `REPORT-power.md` 的 `P_elec = P_mech_ref / η` 是效率区间反推；本模型把 `η` 拆成电机铜损/空载损耗（`Rm`、`i0`）与 ESC 效率（`esc_eff`），参数到位后可给出更可解释的区间。
- 离线回放读 `esc_status.esc_rpm`。在 matrix2 的 X1 ULog 中该字段最大值约 1100，和 Gazebo `maxRotVelocity=1100 rad/s` 一致。脚本 `--esc-rpm-unit auto` 据此使用上限启发式，在 `≤2000` 时按 `rad/s` 解释。仅凭幅值无法确定单位，对其他镜像或真实日志应显式传 `--esc-rpm-unit rad_s` 或 `rpm`。

## 6. 电池 74 Wh → 97.68 Wh 的影响

仅分析，不改配置。用真实的 `multidetect.autonomy.x1_corridor_energy.max_one_way_m(layer="proof", ...)`，只把 `battery_wh` 在内存中替换为 74 / 97.68，FW 腿功率取 344 / 500 W，H=50/85/110 m：

| FW 腿功率 W | H m | 74 Wh 单程上限 m | 97.68 Wh 单程上限 m | 增量 m | 倍数 |
|---:|---:|---:|---:|---:|---:|
| 344 | 50 | 1097 | 2287 | +1190 | 2.08× |
| 344 | 85 | 716 | 1905 | +1190 | 2.66× |
| 344 | 110 | 443 | 1633 | +1190 | 3.68× |
| 500 | 50 | 755 | 1573 | +818 | 2.08× |
| 500 | 85 | 493 | 1311 | +818 | 2.66× |
| 500 | 110 | 305 | 1123 | +818 | 3.68× |

复现：

```bash
PYTHONPATH=src python scripts/analyze_x1_battery_capacity_impact.py
```

解释：

- 表内 20% 储备、过渡能量、MC 峰值功率、爬升/下降段都不变；97.68 Wh 同时抬高可用能量与储备下限，净效果是更长的 FW 单程距离。
- 增量只与 FW 腿功率和电池能量差有关，所以同一功率下 H=50/85/110 的增量相同（+1190 m 或 +818 m）。
- 这是证明层单程上限；规划层还受 `x1_static_violations`、走廊边界、风界和任务包预算约束，不能直接把表中数字当成可飞距离。

### 若要在仓库采纳 6600 mAh，需要改的位置（本次均未改）

1. **机架 profile**：`configs/airframes/delta_tailsitter_gimbal.json` 的 `endurance.battery_wh`（当前 74.0，约第 109 行）。若还要保持非云台 profile 一致，检查 `configs/airframes/delta_tailsitter.json`（当前 74.0，约第 94 行）。
2. **PX4 airframe**：`simulation/px4/airframes/4050_gz_delta_tailsitter` 的 `BAT1_CAPACITY`（当前 5000，约第 58 行）与 `BAT1_N_CELLS=4`；`4051_gz_delta_tailsitter_gimbal` 通过 `. ${R}etc/init.d-posix/airframes/4050_gz_delta_tailsitter` 继承。`simulation/px4/airframes-main/4050_gz_delta_tailsitter` 也有同一参数（约第 60 行），需确认实际构建用的是哪棵树。
3. **任务包预算**：所有 `budget.energy_wh` / `reserve_energy_wh` / `battery_capacity_wh` 口径。至少检查：
   - `configs/simulation/x1-corridor-dogleg-mission.json`（74.0 / 14.8）
   - `configs/simulation/x1-longrange-mission.json`（200.0 / 20.0）
   - `configs/onboard/mission-suite-v2*.json`、`suite-*.json`（多处 200 / 40）
   - 运行时生成的 mission package `battery_capacity_wh` 来自 ASSUMED_SIM bounds（当前 72）。
4. **ASSUMED_SIM 模板与 SHA 绑定**：
   - `scripts/generate_x1_assumed_sim_bounds.py`：`capacity = 5.0 * 4 * 3.6`（72 Wh）、`battery_capacity_wh`、`battery.consumption_error_wh`、`max_voltage_v = 4×4.05`。
   - `configs/simulation/x1-assumed-sim-bounds-iowa.json`、`...-iowa-corridor.json`、`...-iowa-longrange.json`：`battery_capacity_wh.value=72`、`battery.value.consumption_error_wh=72`、`max_voltage_v=16.2`。
   - 上述文件里的 `scope.profile_sha256`（`b3faa1…`）与 `scope.base_mission_sha256`（`e8f973…`）依赖 profile/任务文件；改电池后必须重新生成并更新。
   - `tests/fixtures/x1_continue_after_retask/iowa-assumed-bounds.json`、`tests/fixtures/x1_assumed_sim_bounds_iowa_archived.json`、`tests/fixtures/x1_iowa_mc_return_battery.json` 内的 bounds/assumed SHA 也要同步。
5. **相关测试/脚本断言**：
   - `tests/test_x1_assumed_sim.py` 断言 `battery_capacity_wh == 72`；
   - `tests/test_x1_site_battery.py` 使用 `BAT1_CAPACITY=5000`、容量 72/74；
   - `tests/test_x1_live_clearance.py`、`tests/test_x1_live_corridor.py`、`tests/test_x1_corridor_native_return.py`、`tests/test_x1_live_retask.py` 使用 72/74；
   - `tests/test_x1_corridor_energy.py` 的 profile 断言会随 `battery_wh` 变化；
   - `scripts/build_x1_flight_loop_sft.py` 写入 `battery_capacity_wh=72`；
   - `scripts/realworld/x1_site_battery.py` 从 PX4 参数读 `BAT1_CAPACITY` 并按 4S×3.6 V 计算；
   - 文档 `docs/x1-closed-loop-suite.md`、`docs/x1-contingency-interface.md` 中的 “74 Wh / 59.2 Wh 可用” 表述。

**采纳前需单独评审**：本次只提供影响表和清单，不修改这些文件。

## 7. 与 gz/PX4 的接线方案（只描述，未实现）

### 方案 A：离线回放（当前已实现）

- 输入为 ULog 的 `esc_status.esc_rpm` 或 `actuator_motors.control` 的 sqrt-thrust 映射，以及 `vtol_vehicle_status`、位置和空速。默认优先使用电机转速全部有效的 ESC 行。没有这样的行时，回退到电机指令。显式选择 ESC 时，缺少完整转速会报错。
- 过渡包括 PX4 的两个过渡状态，以及 VTOL 状态切换后的短窗口。没有有效 VTOL 状态的日志会报错，回放汇总会列出失败和无可用样本的输入。
- 输出：按 FW 巡航/爬升/下降、过渡、MC 悬停等相位的 P50/P95/max、峰值母线电流、ESC 80 A 越限、6600 mAh 巡航续航。
- 优点：零镜像/PX4 改动，可重复，适合参数到位后快速复核。
- 局限：仍是模型回放，不是 V×A 实测；不能闭环影响 PX4 电量估计或 failsafe。
- 参数缺失时脚本只打印“参数未设置，待 TT 提供”清单并退出，不输出数字。

### 方案 B：Gazebo 电气系统插件 + PX4 桥接

- 在 Gazebo 侧新增系统插件，读取每个 `MulticopterMotorModel` 对应电机的实际转速（joint velocity 或插件内部 motor speed），用本模块公式计算每电机电流/功率与母线电压/电流/SOC，发布为 gz topic。
- 再桥接到 PX4：`battery_status`（电压/电流/剩余容量）和/或 `esc_status`（RPM/电流/电压/功率）。需要确认 PX4 侧 `battery_simulator` 与外部电池消息的优先级，避免两个来源冲突。
- 需要改镜像（新增/编译 gz 插件）并可能改 PX4 桥接或启动脚本；还要固定新镜像 digest、更新所有 `image_id`/SHA 绑定。
- 工作量：中到高（插件实现 + 桥接 + 参数注入 + 日志验证 + 镜像发布）。风险：插件 ABI/镜像 pin、Gazebo 版本兼容、PX4 battery/ESC 消息语义不一致、与现有时间驱动 `SIM_BAT_DRAIN` 冲突、failsafe 判定被误触发。**本任务不实施。**

## 8. 参数到位后的操作步骤

1. 把 TT 提供的 Kv、Rm、i0、ESC 效率、电池内阻、持续 C 率写入独立 JSON（不要写进安全配置/任务包）。示例键见脚本 docstring。
2. 先跑离线回放，确认量纲与量级：
   ```bash
   PYTHONPATH=src python scripts/analyze_x1_fw_power_electrical.py \
       --params-json /path/to/x1_motor_params.json --json-out /tmp/x1-electric.json
   ```
3. 用同一参数集对 matrix2 的 38 份 ULog 复算，按相位对比 `REPORT-power.md` 的 η=0.50..0.75 反推区间；检查 ESC 80 A 越限和 C 率告警。
4. 对不确定参数做显式敏感性 sweep（`sweep_bus_metrics`，结果标 `ASSUMED_PARAMS_SWEEP`），只用于排序敏感性，不得写成实测。
5. 若决定采纳 6600 mAh 或接入仿真，按第 6 节清单单独提改动，重新生成 SHA 绑定，并跑全量 X1/任务包/真实世界测试。
6. 若采用方案 B，先离线回放与插件输出逐样本对齐（转速、电流、母线功率），再验证 PX4 `battery_status`/`esc_status` 日志，最后才评估 failsafe 影响。
