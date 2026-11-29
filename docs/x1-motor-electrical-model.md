# X1 电机电气模型（框架与飞控参数取证）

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

因此 `REPORT-power.md` 的推力/转速反推是唯一有物理依据的功率证据层。本模块把转速/轴扭矩显式映射到电机电流、母线功率、母线电流、SOC 与限值，供电气参数有依据时做离线复算；本次飞控取证见第 9 节。

## 2. 硬件事实与参数表

| 参数 | 值 | 来源/状态 |
|---|---|---|
| 电池 | 2×4S 3300 mAh 并联 = 4S 6600 mAh | **TT 给定** |
| 标称电压 | 14.8 V（3.7 V/芯 × 4） | **TT 给定**，与 4S 一致 |
| 标称能量 | 14.8 V × 6.6 Ah = **97.68 Wh** | 由 TT 给定值计算 |
| 满电/空电单体 | 4.2 V / 3.3 V（16.8 V / 13.2 V 整包） | 可配置设计值 |
| ESC 持续电流上限 | **80 A（每个电调/电机）** | **TT 给定** |
| 电机数量 | 4 | **TT 给定** |
| 电机 KV | `kv_rpm_per_v = None` | **未识别；见第 9 节** |
| 相电阻等效 | `rm_ohm = None` | **未识别；见第 9 节** |
| 空载电流 | `i0_a = None` | **未识别；见第 9 节** |
| 电调效率 | `esc_eff = None`（0..1） | **未识别；见第 9 节** |
| 电池内阻 | `pack_internal_resistance_ohm = None` | **未识别；见第 9 节** |
| 电池持续放电倍率 | `pack_max_discharge_c = None` | **未识别；见第 9 节**；缺省只报 C 率，不判越限 |
| Gazebo 推力常数 | `motorConstant = 1.3388429752066115e-5 N/(rad/s)²` | 仓库 `model.sdf`，非 TT 硬件实测 |
| Gazebo 扭矩常数 | `momentConstant = 0.025 m` | 仓库 `model.sdf`，非 TT 硬件实测 |

约定：所有未识别的参数默认 `None`。任何必需参数缺失时，模型抛出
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

1. 把有证据支持的 Kv、Rm、i0、ESC 效率、电池内阻和已知持续 C 率写入独立 JSON（不要写进安全配置/任务包）。示例键见脚本 docstring。
2. 先跑离线回放，确认量纲与量级：
   ```bash
   PYTHONPATH=src python scripts/analyze_x1_fw_power_electrical.py \
       --params-json /path/to/x1_motor_params.json --json-out /tmp/x1-electric.json
   ```
3. 用同一参数集对 matrix2 的 38 份 ULog 复算，按相位对比 `REPORT-power.md` 的 η=0.50..0.75 反推区间；检查 ESC 80 A 越限和 C 率告警。
4. 对不确定参数做显式敏感性 sweep（`sweep_bus_metrics`，结果标 `ASSUMED_PARAMS_SWEEP`），只用于排序敏感性，不得写成实测。
5. 若决定采纳 6600 mAh 或接入仿真，按第 6 节清单单独提改动，重新生成 SHA 绑定，并跑全量 X1/任务包/真实世界测试。
6. 若采用方案 B，先离线回放与插件输出逐样本对齐（转速、电流、母线功率），再验证 PX4 `battery_status`/`esc_status` 日志，最后才评估 failsafe 影响。

## 9. 从飞控/仿真配置取得的参数与重算结果

**结论：飞控能确定仿真转速、推力映射和电池配置，不能提供一套完整的电气模型参数。** 因此没有写入 `configs/simulation/x1-motor-electrical-params.json`，也没有发布单点电功率。独立的 [证据 JSON](evidence/x1-motor-electrical-params.evidence.json) 保留空值，且只在独立 `sweep` 区定义显式扫描假设；把它直接交给普通回放入口会以退出码 2 拒绝出数。该次参数扫描沿用当时的 **500 W** FW 腿证明功率。前文的 3.3 V 是原框架默认，不是本次 PX4 回放的空电配置。

### 来源层级与运行值

| 来源 | 查得的参数和含义 |
|---|---|
| 仓库两套 4050/4051 | `simulation/px4/airframes/4050_gz_delta_tailsitter:16–58,84–100,114–120`；`airframes-main/4050_gz_delta_tailsitter:18–60,86–102,117–123`：4 电机、零舵面，`BAT1_N_CELLS=4`、`CAPACITY=6600`。`CA_ROTOR0…3` 的 `(PX,PY,PZ;KM)` 依次为 `(.141,.6,-.041;+.025)`、`(-.159,-.6,-.041;+.025)`、`(.141,-.6,-.041;-.025)`、`(-.159,.6,-.041;-.025)`；轴 `(0,0,-1)`、`CT=6.5` 来自默认，不是 SDF 的物理推力系数。`SIM_GZ_EC_FUNC1…4=101…104`，`MIN=0`、`MAX=1100`；`THR_MDL_FAC=1`，`MPC_THR_HOVER/MIN/MAX=.44/.12/1`；`FW_THR_TRIM/MAX/MIN/IDLE=.32/.8/.05/.05`，`VT_F_TRANS_THR=.25`、`VT_FW_DIFTHR_EN=7`。两套 4051 均在 `:4–18` 加载 4050、再启用云台，不另设电气参数。`scripts/run_simulator_docker.py:913–934` 可覆盖镜像内置机架。 |
| 现存 SITL 镜像与编译元数据 | `fwrtl-53afcc82-r1`（本地 manifest `sha256:6ef7805c139866d61a2f20c7c260a789179aff984522654069e273ab3ab8aa79`）的 `etc/extras/parameters.json.xz` 从本地 OCI 层直接读取，与构建 overlay、install 副本同哈希 `36d4e1d1aa422c9a0ecfe0b202ee536303d9be36e54e773d54ce9aacca25dc54`。编译默认 `BAT1_N_CELLS/CAPACITY=0/-1`，候选镜像内置 4050 是 `4/5000`。`V_CHARGED/EMPTY=4.20/3.60 V/芯`、`R_INTERNAL=-1`、`SOURCE=0`、`I_OVERWRITE=0`、`BAT_AVRG_CURRENT=15 A`；`BAT_LOW/CRIT/EMERGEN_THR=.15/.07/.05`。归档父镜像 `gz-rendering-830-r1-gimbal-horizon4`（元数据 SHA-256 `1016f682dc5f136de2b6740a9e24ee11274fe36a3a5714723fef7dfc38d85640`）的满电默认是 **4.05 V/芯**；不能用它替代本批实际值。编译默认 `CA_ROTOR_COUNT=0`、`CT=6.5`、`KM=.05`；Gazebo 通道默认 `FUNC/MIN/MAX=0/0/1000`；`THR_MDL_FAC=0`、`MPC_THR_HOVER=.50`、`FW_THR_TRIM/MAX/MIN/IDLE=.60/1/0/0`。元数据和 ULog 均没有 `BAT1_V_LOAD_DROP`、`CA_ROTOR*_KT`、`DSHOT_*`。`PWM_MAIN_FUNC1…16=0`、`PWM_MAIN_REV=0`；没有 `PWM_MAIN_MIN/MAXn`，没有可用的硬件 ESC 电气配置，`ESC_TEMP_WARN_TH=90` 是温度告警。 |
| 实际 ULog（pyulog） | 取 `flight/episodes/*/container-evidence/px4-ulog/*.ulg`，不重复计算 `flight/jobs` 副本。matrix2 **38** 份、matrix1 **32** 份，合计 **70 个不同 SHA-256**；`ver_sw=53afcc82b2a51a90424ff7e2c35583e491587eb5`。相关的 257 个初始字段两批一致：实际 `BAT1_N_CELLS/CAPACITY=4/5000`、`V_CHARGED/EMPTY=4.2/3.6`、`R_INTERNAL=-1`，四通道及 `CA_ROTOR0…3` 与上面的机架映射一致；`SIM_BAT_DRAIN/MIN_PCT=60 s/50%`，逐组 `SIM_BAT{1,2,3}_{DRAIN,MIN_PCT}=-1`。`changed_parameters` 另记录 `SIM_BAT_DRAIN=1800 s`、`SIM_BAT1_DRAIN=600/1800 s`、`SIM_BAT1_MIN_PCT=50%`；逐组正值覆盖全局放电时间，不等于实际电流或续航。两批 `battery_status.current_a=-1`、`current_average_a=15`、`discharged_mah=0`；四路 ESC V/I/P 恒为 0。 |
| Gazebo 外形与动力 | `simulation/gazebo/models/delta_tailsitter/model.sdf:235–245,273–290,330–347,387–404,444–461`：4×`MulticopterMotorModel`；`motorConstant=1.3388429752066115e-5 N/(rad/s)²`、`momentConstant=.025 m`、`maxRotVelocity=1100 rad/s`；升/降时间常数 `.0125/.025 s`；`rotorDragCoefficient=8.06428e-5`、`rollingMomentCoefficient=1e-6`、`rotorVelocitySlowdownSim=10`；转子各 `.018 kg`，惯量对角 `7.25805e-5/7.25805e-5/1.45161e-4 kg·m²`，交叉项为 0。`0/1=CCW`，`2/3=CW`。相机包装模型、广域/分割覆盖复用基础动力；无机型 `LinearBatteryPlugin` 或电气 ESC 耦合。 |
| 机架 profile 与设计报告 | `configs/airframes/delta_tailsitter_gimbal.json:108–118,130–137`：`endurance` 的 97.68 Wh、20% 储备、悬停/巡航/盘旋/爬升/下降 `500/160/172/750/420 W`、过渡 `6 Wh`、滑翔下沉 `2 m/s`、风裕度 `3 m/s` 都是 profile 输入，不是遥测；**没有 `propulsion` 键**。`provenance.power` 记载两块 4S 3300 mAh 并联。设计报告 `md-scratch/px4-upstream/delta_tailsitter_design_report.txt:194–221,258–289,534` 是旧选型，列 880 KV、4S 5000 mAh、40 A ESC、选型建议至少 25C，以及四个 4S 台架点，不是当前装机 BOM。 |

### 电气模型槽覆盖表

| 槽 | 取值 | 证据与推导边界 |
|---|---:|---|
| `motor_count` | 4 | 直读 `CA_ROTOR_COUNT`，SDF 四电机一致。 |
| `kv_rpm_per_v` | 880（设计标称） | `DIRECT_DESIGN_REPORT`，设计报告 `:194,258`；飞控/SDF 不直接给 KV。`ASSUMED_FROM_SIM_CONFIG`：若硬件能在不超过 16.8 V 时达到 1100 rad/s，则理想无压降最低要求为 `1100×60/(2π×16.8)=625.25 rpm/V`。带负载需要更大的 KV；这是条件**下界**，不是上界。 |
| `rm_ohm` | `None` | 台架 1650 gf / 27.2 A / 403 W 的电流是电池侧，转速、电机端电压和绕组电流未知。用 SDF 强行共点时，`T=16.2 N`、`τ=.025×16.2=.405 N·m`，`τω=445.5 W` 已高于 403 W 输入（`ASSUMED_FROM_SIM_CONFIG`），不能把两套工况拼成相电阻。 |
| `i0_a` | `None` | 无空载测试或电流遥测。 |
| `esc_eff` | `None` | 无损耗模型、无 ESC V/I/P；旧反推 `η=.75` 是综合效率，不是 ESC 效率。 |
| `pack_internal_resistance_ohm` | `None` | `BAT1_R_INTERNAL=-1` 意味不指定固定每芯内阻。PX4 同提交 `battery.h:225`、`battery.cpp:320–326` 给每芯估算初值 `5 mΩ`，两批 ULog 的 `battery_status.internal_resistance_estimate` 恒等该值。`ASSUMED_FROM_SIM_CONFIG`：4S 对应 `4×5 mΩ=.020 Ω` 的整包**估算器初值**，可作扫描中心，不能用作识别值。 |
| `pack_max_discharge_c` | `None` | `≥25C` 是旧选型建议，不是当前电池已查证的额定值。场景比较如要用 15/25/35C，按 `6.6 Ah × C` 对照 `99/165/231 A`；改变 C 门限不会改变模型功率、电流或续航，不能据此给出是否越限的实机结论。 |
| `esc_max_current_a` | 80 A/路 | 现有 TT/模型门槛，不是 PX4 读回；旧报告列 40 A，不能混用。母线总电流超过 80 A 与任一路 ESC 超过 80 A 是两件事。 |
| `pack.cells` / `parallel` / `capacity_mah_per_pack` | `4 / 2 / 3300` | 4S 及 6600 mAh 直读当前 4050，回放使用新容量；实跑历史 5000 mAh。拆分 2×3300 来自 profile 记录，不是 FC 观测。 |
| `pack.full_cell_v` / `empty_cell_v` / `nominal_cell_v` | `4.2 / 3.6 / 3.7 V` | 前两者为实际 PX4 充满/空电端点；`ASSUMED_FROM_SIM_CONFIG`：`97.68 Wh/(6.6 Ah×4)=3.7 V/芯`，空电端点乘容量是 `95.04 Wh` 的算术代理，不是测得能量。 |

### CPU 离线敏感性回放（`ASSUMED_PARAMS_SWEEP`）

采用 `scripts/analyze_x1_fw_power_electrical.py` 的速度/分相位/电气计算，由 `scripts/analyze_x1_motor_param_sweep.py` 对同一批时间序列作多组回放。候选 PX4 的 `GZMixingInterfaceESC.cpp:39–50,92–103,118–135` 订阅 `/command/motor_speed`，把 `Actuators.velocity` 写入名为 `esc_rpm` 的字段，不做单位转换；和 SDF 对照后显式用 **rad/s**，是**命令转速代理**，不是转子实测转速（未重建插件滞后）。分相位沿用原回放入口：空中有效有动力样本，FW 要求真空速≥8 m/s，巡航 `|vz|<0.5`，爬/降 `|vz|>1`，过渡含切换后 2 s；MC 悬停要求 `|vz|<0.5` 且地速<2 m/s。每架从假设 SOC=1 计算，并只在相邻分类采样间隔不超过 5 s 时积分，故峰值电流不是完整放电/任务峰值。

扫描轴是**工程假设区间，不是实装典型范围的验证**：KV 700–1000 rpm/V、Rm .05–.15 Ω、空载电流 .1–1.5 A、ESC 效率 .90–.99、整包内阻 .005–.050 Ω、气动扭矩/推力比 .011–.025 m。两端点做 `2⁶=64` 个角点；另作 13 点单因素交叉检查。P50/P95/max 分别先按该相位汇总所有样本，再取参数组合间的最小/最大；三个区间端点未必出自同一个参数组。电池方程无实根的组合记为拒绝，不填零或静默丢样。满足电池方程的组合也可能要求电机端电压高于母线，应解读为**未限幅的需求**，不是实际可实现输出。

| 相位 | matrix2 采样数 | 母线功率 P50 (W) | P95 (W) | max (W) |
|---|---:|---:|---:|---:|
| FW 巡航 | 24,360 | 85.2–311.7 | 161.9–607.7 | 390.0–1554.4 |
| FW 爬升 | 1,261 | 209.4–795.8 | 400.5–1599.1 | 409.4–1638.5 |
| FW 下降 | 1,661 | 58.2–215.8 | 147.2–549.9 | 274.8–1051.1 |
| 过渡 | 6,751 | 253.8–942.2 | 309.6–1164.4 | 422.3–1693.3 |
| MC 悬停 | 7,433 | 246.6–913.0 | 275.3–1029.7 | 320.8–1248.1 |
| MC 爬升 | 11,621 | 251.8–933.0 | 257.1–953.3 | 358.5–1351.2 |
| MC 下降 | 17,667 | 246.1–911.2 | 256.0–949.2 | 329.7–1266.9 |

- **matrix2 / 38 份**：70,754 个分类样本。64 个角点中 5 个因电池方程无实根被拒；其余 59 个的峰值母线电流为 **25.4–132.6 A**，16/59 超过 80 A；单路电机峰值为 **13.2–43.9 A**，0/59 超过 80 A/路。59 个组合中 35 个在至少一个分类样本需要超过母线可用电压。只保留剩余 24 个时，峰值母线 **25.4–78.0 A**（0/24 超过 80 A），FW 巡航 P50/P95 为 **85.2–259.7 / 161.9–479.7 W**。这只排查了本模型的电压约束，不是硬件放行。
- **6600 mAh 巡航续航算术值**：按持续巡航样本 P50，`60×97.68 Wh/P50` 为 **18.8–68.8 min**，留 20% 为 **15.0–55.0 min**（仅 24 个未见电压不足的组合为 **18.1–55.0 min**）；用 95.04 Wh 算术代理且留 20% 为 14.6–53.6 min。不包含任务段切换、载荷/航电耗电和完整电池放电，不能作飞行时长承诺。
- **matrix1+2 / 70 份对照**：共 129,228 个分类样本；59 个有实根（5 个被拒），FW 巡航 P50/P95/max **85.3–312.2 / 165.6–622.4 / 390.0–1554.4 W**；母线峰值 25.4–134.6 A（17/59 超 80 A），0/59 单路超 80 A。
- **与先前反推对照**：70 架次旧模型 `η=.75` 的巡航 P50/P95/max 是 **334/497/1114 W**（`REPORT-power.md`）。新包络的 P50 低于 334 W、全部有实根组合的 P95 区间覆盖 497 W；排除任何样本有电压不足的 38 份子集，P95 上沿约 480 W。旧法是分相位的气动/诱导功率反推后除总效率，新法是指令转速 + 电机等效损耗，且分类采样也不同。差异不证明旧口径错，也不支持将 500 W 证明值调低。

复现（`matrix2` 为主结果；增加一个 `--source .../x1-fw-rtl.matrix1` 得到 70 份对照）：

```bash
PYTHONPATH=src python scripts/analyze_x1_motor_param_sweep.py \
  --params-json docs/evidence/x1-motor-electrical-params.evidence.json \
  --source /data/scratch/cx-wc-sampling/.tmp/x1-fw-rtl.matrix2 \
  --omega-source esc_rpm --esc-rpm-unit rad_s --mode both --json-out /tmp/x1-motor-sweep.json
```

## 10. Iowa 走廊证明功率更新

`REPORT-motor-assumed.md` 以同级电机、电调和电池的假设参数回放 70 份 ULog。非盘旋 FW 巡航中，中值参数组的 P50/P95 为 **272.9/619.6 W**，悲观参数组的未限幅需求 P50/P95 为 **308.6/699.6 W**。悲观回放出现电压方程无实根和电流超限，因此该组数值用于压力预算。

Iowa 走廊 SITL 模板用悲观 P95 向上取整后的 **700 W** 替换原 **500 W**；约 **620 W** 的中值组 P95 用于敏感性对照。`fw_leg_peak_power_w` 是 `ASSUMED_SIM` 的走廊证明输入。旧版通用 proof 默认仍为 344 W，规划器巡航字段仍为 160 W。真机功率需由电压和电流实测确定。
