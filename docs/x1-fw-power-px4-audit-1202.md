# X1 FW 功率模型（仿真 + 电机/电调电气模型，PX4 参数核对与最小接线）报告

日期：2026-12-02  
Worktree：`/data/projects/Multi-Detect-env/mdwt/fwpower-1202`（分支 `wt/fwpower-1202`，基线 `3372d4f6`，跟踪文件 0 改动）  
交付范围：仅 CPU 离线源码审计、最小旁路电气 trace 实现、70 架次 ULog 扫描复算与报告；**未启动 GPU/SITL，未修改任何安全判定、配置、任务包、profile、受证据约束文件或外部项目**。

---

## 0. 结论先行

1. **PX4 参数/源码核对结论（镜像 `fwrtl-53afcc82-r1`，PX4 `53afcc82b2a51a90424ff7e2c35583e491587eb5`）**：
   - 全量核对镜像 `parameters.json.xz`（SHA-256 `36d4e1d1aa422c9a0ecfe0b202ee536303d9be36e54e773d54ce9aacca25dc54`，共 2,134 项参数）、`4050_gz_delta_tailsitter`、`GZMixingInterfaceESC.cpp`、`BatterySimulator.cpp`、`src/lib/battery/battery.{h,cpp}`、`src/drivers/dshot/`、`src/modules/esc_battery/EscBattery.cpp`、`boards/px4/sitl/default.px4board` 及 70 份历史 ULog。
   - **PX4 可直读项**：仅电机数（`CA_ROTOR_COUNT=4`）、通道映射与命令转速上限（`SIM_GZ_EC_FUNC1..4=101..104`、`MIN=0`、`MAX=1100` rad/s）、推力线性化系数（`THR_MDL_FAC=1.0`）、气动反扭矩比例（`CA_ROTOR0..3_KM=±0.025`）及电池拓扑/端点（`BAT1_N_CELLS=4`、`BAT1_CAPACITY=5000` mAh 历史值 / 6600 mAh 当前配置、`BAT1_V_CHARGED=4.2 V`、`BAT1_V_EMPTY=3.6 V`、`BAT1_R_INTERNAL=-1.0` 在线估计开关）。
   - **PX4 不可读项**：全库 2,134 项参数与全部 SITL/DShot/ESC 消息均**不包含** `kv_rpm_per_v`、`rm_ohm`、`i0_a`、`esc_eff`、`esc_max_current_a`、`pack_max_discharge_c`；`BAT1_R_INTERNAL=-1` 时在线 RLS 估计因 `battery_status.current_a ≡ -1.0` 永不更新，恒停在初始种子 `R_DEFAULT = 0.005 Ω/cell`（4S = 20 mΩ）。
   - **SITL 遥测核实（70/70 ULog 全量唯一值）**：`esc_status.esc[0..3].esc_voltage ≡ 0.0`、`esc_current ≡ 0.0`、`esc_power ≡ 0`、`esc_temperature ≡ 50.0`（硬编码占位）；`esc_rpm` 为 `GZMixingInterfaceESC` 对自身 `/command/motor_speed` 的命令回声（单位 **rad/s**，最大 `1100.0`，未换算 RPM）；`battery_status.current_a ≡ -1.0`、`current_average_a ≡ 15.0`、`discharged_mah ≡ 0.0`。此外 `EscReport.msg:18` 定义 `esc_power` 为 **0–100% 占空比/施加功率百分比（`int8`）而非瓦特**。
2. **仿真侧最小接入方案（CPU 已实现 + 未来 SITL 写回设计）**：
   - 在本 worktree 沿用并完善了 `scripts/trace_x1_sitl_electrical.py`（基于 `src/multidetect/sim_teacher/x1_motor_electrical.py`、`scripts/analyze_x1_fw_power_electrical.py`、`scripts/analyze_x1_motor_param_sweep.py`）：由 PX4 `esc_status.esc_rpm`（rad/s 命令回声）+ `BAT1_*` 初始参数 + 显式 `ASSUMED_PARAMS_SWEEP` 扫描点，逐样本求解母线与逐电机 `V / I / P`，输出 `x1_sitl_electrical_trace/v1` JSONL 旁路 trace，包含源 ULog 缺失字段审计、参数来源 `parameter_provenance`、`px4_shadow_telemetry`（对齐 `EscBattery.cpp:108` 的 `ΣI_esc_in == I_bus` 与 `esc_power ∈ [0,100]%` 语义）、`--soc-mode {fixed,integrated}`、无实根与 SOC 耗尽显式标记。**所有未识别参数保持显式 `ASSUMED_SIM` / `ASSUMED_PARAMS_SWEEP`，不得写成实测。**
   - 给出未来若需写回实时 SITL 遥测的最小 C++ 改造点（`GZMixingInterfaceESC.cpp:118-153` 写回 `esc_voltage/esc_current/esc_power` + 启用 `CONFIG_MODULES_ESC_BATTERY=y` 挂影子电池实例 `BAT2_SOURCE=2`，保持 `BAT1_SOURCE=0` 的 `BatterySimulator` 与 `SIM_BAT_DRAIN` failsafe 不受污染）。
3. **FW 各相位功率包络与 500 → 700 W 走廊证明功率对照（70 份 ULog、129,228 个分类样本，全部 `ASSUMED_PARAMS_SWEEP`）**：
   - **FW 巡航（43,811 样本）**：64 角点中有实根的 59 组 P50/P95/max 为 **85.3–312.2 / 165.6–622.4 / 390.0–1554.4 W**；剔除任何样本 `V_m > V_bus` 的 24 组电压可行子集为 **85.3–260.2 / 165.6–490.3 / 390.0–1160.2 W**。现行走廊证明功率 **700 W**（由 `REPORT-motor-assumed.md` 悲观非盘旋 P95 `699.6 W` 取整）完整覆盖 70 架次全部 59 组巡航 P95（上沿 `622.4 W`），而原 **500 W** 仅覆盖 24 组电压可行子集（`490.3 W`）和旧反推 η=0.75 P95（`497 W`）。
   - **FW 爬升（2,160 样本）**：59 组 P95 **401.1–1602.0 W**（24 组电压可行 **401.1–1195.0 W**），**显著高于 700 W 及 profile `climb_power_w=750 W`**；700 W 仅适用于平飞 FW 走廊腿，不得外推至持续 FW 爬升。
   - **FW 下降（2,879 样本）**：59 组 P95 **151.0–565.2 W**（24 组电压可行 **151.0–450.0 W**），700 W 完全覆盖。
   - **过渡（12,373 样本）**：59 组 P95 **309.5–1164.2 W**、max 达 **1693.3 W**（24 组电压可行 P95 **309.5–913.0 W**），高于 700 W 与 corridor suffix 的 `750 W`；但规划层 `transition_energy_wh = 6.0 Wh` 对单次过渡仍有能量余量，5/64 组合的电池方程无实根集中发生在高需求/过渡峰值点。
4. **测试与边界**：新增/迁移 3 个测试文件至 `tests/`，**44/44 passed**（`1.01 s`），`py_compile` 通过；沿用上次中断前工作树与 `gimbal-diag-1202` 的磁盘约束（ULog 仅在 `/tmp` tmpfs 解压校验并在完成后清理，`/data` 零新增大文件）。

---

## 一、PX4 源码与参数逐项核对表（`fwrtl-53afcc82-r1`）

### 1.1 审计对象与校验指纹

| 审计来源 | 路径 / 标识 | 校验 / 版本 |
|---|---|---|
| SITL 镜像参数库 | `opt/px4-gazebo/etc/extras/parameters.json.xz`（与 `fwrtl-build-r3` overlay 及 `fwpower-1202-cpu.nJxJ7G/parameters.json.xz` 逐字节一致） | SHA-256 `36d4e1d1aa422c9a0ecfe0b202ee536303d9be36e54e773d54ce9aacca25dc54`，共 2,134 项参数 |
| PX4 源码树 | `/mnt/nas/AdminHome/volatic/x1-evidence-1129/fwrtl-build-r3.tar.zst` → `fwrtl-build-r3/src/` | `ver_sw = 53afcc82b2a51a90424ff7e2c35583e491587eb5` |
| X1 机架启动脚本 | `simulation/px4/airframes/4050_gz_delta_tailsitter`（镜像内对应 `fwpower-1202-cpu.nJxJ7G/image-4050`） | 4051 继承 4050 |
| Gazebo 机架模型 | `simulation/gazebo/models/delta_tailsitter/model.sdf` | 4×`MulticopterMotorModel`，无 `LinearBatteryPlugin` |
| 历史 SITL ULog 集合 | `x1-fw-rtl.matrix1.tar.zst`（32 份）+ `x1-fw-rtl.matrix2.tar.zst`（38 份）= 70 份 `.ulg` | 70/70 通过 `cleanup-fwpower1202-ulog-dedup-20261202-165029/SHA256SUMS` 校验，全部 `ver_sw = 53afcc82…` |

### 1.2 PX4 参数可复核表（电机 / 电调 / 电池）

| 类别 | 参数名 | `parameters.json.xz` 默认值 | 4050 Airframe / 70 份 ULog 实测初值 | 源码依据 | 是否可直接用于电气模型 |
|---|---|---:|---:|---|---|
| 电机拓扑 | `CA_ROTOR_COUNT` | `0` | `4`（70/70） | `image-4050:21` | **可读**（`motor_count=4`） |
| 电机气动反扭矩 | `CA_ROTOR0..3_KM` | `0.05` | `+0.025, +0.025, -0.025, -0.025` | `image-4050:27,31,35,39`；`model.sdf:284` | **仅气动设计代理**（`momentConstant`），非电气 `Kt` |
| 电机推力线性化 | `THR_MDL_FAC` | `0.0` | `1.0`（70/70） | `image-4050:57` | **可读**（确认 `u ∝ ω²` 平方根映射） |
| GZ ESC 通道映射 | `SIM_GZ_EC_FUNC1..4` | `0` | `101, 102, 103, 104`（Motor1–4） | `image-4050:42-45`；`GZMixingInterfaceESC.cpp:135` | **可读**（确定 4 路电机索引） |
| GZ ESC 输出上下限 | `SIM_GZ_EC_MIN1..4` / `MAX1..4` | `0` / `1000` | `0` / `1100`（70/70） | `image-4050:46-53`；`gz_bridge/module.yaml:18-20` | **可读**（确认命令角速度范围 `0..1100 rad/s`，与 `model.sdf:282 maxRotVelocity=1100` 一致） |
| GZ ESC 停转/反向 | `SIM_GZ_EC_DIS1..4` / `REV` / `SIGNED` | `0 / 0 / 0` | `0 / 0 / 0` | `gz_bridge/module.yaml:18,81-109`；`GZMixingInterfaceESC.cpp:81-89` | **可读**（仅非电机通道签名/反相，无电气量） |
| ESC 告警/检查 | `ESC_TEMP_WARN_TH` / `COM_ARM_CHK_ESCS` | `90.0 °C` / `0` | `90.0 °C` / `0` | `parameters.json.xz`（全库仅此 2 项 ESC 参数） | **无电气参数**（无电流上限/效率/内阻） |
| 电池串数 | `BAT1_N_CELLS` | `0` | `4`（70/70） | `src/lib/battery/module.yaml:58-85`；`image-4050:59` | **可读**（`pack.cells=4`；PX4 不观测 `2P` 并联拆分） |
| 电池总容量 | `BAT1_CAPACITY` | `-1.0 mAh` | `5000.0 mAh`（70/70 历史日志；当前 profile/4050 方案待定 6600） | `src/lib/battery/module.yaml:87-101`；`image-4050:60` | **可读**（仅总容量 mAh；回放/trace 按需绑定） |
| 满电/空电单体电压 | `BAT1_V_CHARGED` / `BAT1_V_EMPTY` | `4.2 V` / `3.6 V` | `4.2 V` / `3.6 V`（70/70） | `src/lib/battery/module.yaml:8-39` | **可读**（构成 `Voc(SoC)` 线性端点 `14.4–16.8 V`） |
| 单体电池内阻 | `BAT1_R_INTERNAL` | `-1.0 Ω/cell` | `-1.0`（70/70，表示走在线估计） | `src/lib/battery/module.yaml:41-56`；`battery.cpp:276-281` | **SITL 未识别**：`-1` 时回落到 RLS 种子 `0.005 Ω/cell` 且因 `current_a=-1` 永不更新；若显式配置 `≥0`，整包等效内阻为 `N_CELLS × BAT1_R_INTERNAL` |
| 电池监测源 | `BAT1_SOURCE` / `BAT2..3_SOURCE` | `0` / `-1` | `0`（Power Module） / `-1`（Disabled） | `src/lib/battery/module.yaml:103-119`；`battery.cpp:209` | **可读**：`0=PowerModule(BatterySimulator)`、`1=External`、`2=ESCs(EscBattery)` |
| 电池电流占位/覆盖 | `BAT_AVRG_CURRENT` / `BAT1_I_OVERWRITE` | `15.0 A` / `0.0 A` | `15.0 A` / `0.0 A`（70/70） | `battery.cpp:115-121,414` | **非实测**：`15 A` 仅初始化均值滤波；`I_OVERWRITE` 仅未解锁生效 |
| 仿真计时掉电 | `SIM_BAT_DRAIN` / `SIM_BAT1_DRAIN` / `SIM_BAT*_MIN_PCT` | `60 s / -1 / 50% / -1` | 启动 `60 s / 50%`，运行期改为 `600` 或 `1800 s` | `BatterySimulator.cpp:126-149,173-183` | **纯计时器**，与电机负载无关 |
| DShot 驱动参数 | `DSHOT_MOT_POL1..12`、`DSHOT_ESC_TYPE`、`DSHOT_MIN`、`DSHOT_BIDIR_EDT`、`DSHOT_TEL_CFG` | **不在 `parameters.json.xz` 中**（`default.px4board` 未编入 `CONFIG_DRIVERS_DSHOT`） | N/A（SITL 不存在） | `src/drivers/dshot/module.yaml:1-91`；`boards/px4/sitl/default.px4board:1-95` | **不可用**：即便实机 NuttX 也仅含磁极数（eRPM→RPM 换算）与协议开关，**无 `Kv / Rm / i0 / esc_eff`** |

### 1.3 PX4 模块与 uORB 状态消息逐字段核对表

| 模块 / 消息 | 字段或行为 | 源码行号（PX4 `53afcc82`） | 70 份 SITL ULog 实测值 | 核对结论 |
|---|---|---|---|---|
| `GZMixingInterfaceESC` | 订阅与发布同一 gz 话题 `/{model}/command/motor_speed` | `GZMixingInterfaceESC.cpp:41-50,91-105` | 全部 70 份 | `motorSpeedCallback` 收到的是**自身发出的命令转速回声**，不含 Gazebo `MulticopterMotorModel` 滞后（`timeConstantUp=0.0125 s / Down=0.025 s`）或真实轴速 |
| `EscStatus` / `EscReport` | `esc[i].esc_rpm`（消息注释 `[rpm]`，`int32`） | `EscReport.msg:4`；`GZMixingInterfaceESC.cpp:132` | `0..1100`（整截断） | **直接写入 `actuators.velocity(i)`（rad/s）未乘 `60/(2π)`**；在 `fwrtl-53afcc82-r1` 下必须按 **rad/s** 解释 |
| `EscStatus` / `EscReport` | `esc[i].esc_voltage` (`float32 [V]`) | `EscReport.msg:5`；`GZMixingInterfaceESC.cpp:126` | 恒 `{0.0}` | `esc_status{}` 零初始化，未赋值（**缺失**） |
| `EscStatus` / `EscReport` | `esc[i].esc_current` (`float32 [A]`) | `EscReport.msg:6`；`GZMixingInterfaceESC.cpp:126` | 恒 `{0.0}` | `esc_status{}` 零初始化，未赋值（**缺失**） |
| `EscStatus` / `EscReport` | `esc[i].esc_power` (`int8 [%] [@range 0,100]`) | `EscReport.msg:18`；`GZMixingInterfaceESC.cpp:126` | 恒 `{0}` | 零初始化，未赋值；**注意语义为施加功率/占空比百分比（0–100%），非瓦特** |
| `EscStatus` / `EscReport` | `esc[i].esc_temperature` (`float32 [degC]`) | `EscReport.msg:7`；`GZMixingInterfaceESC.cpp:133` | 恒 `{50.0}` | 源码硬编码 `50.f; // arbitrary, fixed ESC temperature` |
| `EscStatus` / `EscReport` | `actuator_function` / `esc_online_flags` / `esc_armed_flags` | `GZMixingInterfaceESC.cpp:134-143` | `101..104` / `0x0f` / `0x0f` | 正常填充，可用于识别 4 路电机通道 |
| `BatterySimulator` + `Battery` | `battery_status.current_a` (`float32 [A]`, `@invalid -1`) | `BatteryStatus.msg:14`；`BatterySimulator.cpp:122,148` | 恒 `{-1.0}` | 源码写死 `const float ibatt = -1.0f; // no current sensor in simulation` |
| `BatterySimulator` + `Battery` | `battery_status.current_average_a` (`float32 [A]`) | `BatteryStatus.msg:15`；`battery.cpp:178,412-430` | 恒 `{15.0}` | 因 `current_a == -1` 跳过滤波更新，恒停在 `BAT_AVRG_CURRENT=15.0 A` |
| `BatterySimulator` + `Battery` | `battery_status.discharged_mah` (`float32 [mAh]`) | `BatteryStatus.msg:16`；`battery.cpp:251-261` | 恒 `{0.0}` | `fabsf(current_a + 1.f) > FLT_EPSILON` 为假，库仑计永不累加 |
| `BatterySimulator` + `Battery` | `battery_status.voltage_v` (`float32 [V]`) | `BatteryStatus.msg:13`；`BatterySimulator.cpp:128-147` | `15.7719..16.8000 V` | 仅由解锁时长按 `SIM_BAT*_DRAIN` 线性插值 `N_CELLS × (V_EMPTY..V_CHARGED)`，**与推力/电流无关** |
| `BatterySimulator` + `Battery` | `battery_status.internal_resistance_estimate` (`float32 [Ohm]`) | `BatteryStatus.msg:72`；`battery.h:225`；`battery.cpp:273-326` | 恒 `{0.005}` | `current_a > FLT_EPSILON` 为假，RLS 永不更新，恒停在 `R_DEFAULT=0.005 Ω/cell` |
| `DShot` / `DShotTelemetry` / `AM32Settings` | KISS 10B 串口 / BDShot EDT / AM32 48B EEPROM | `DShotTelemetry.cpp:321-349`；`DShot.cpp:695-812`；`AM32Settings.cpp:38-100` | SITL 未编译 | 实机 DShot 仅能读回运行时 `T / V / I / eRPM`（`consumption` 字段在 `DShotTelemetry.cpp:341` 被注释忽略）；AM32 EEPROM 仅原样透传 48 字节 `esc_eeprom_read`，PX4 自身不解析也不存 `Rm / i0 / esc_eff` |
| `EscBattery` | 订阅 `esc_status` 合成 `battery_status`（`SOURCE_ESCS=2`） | `EscBattery.cpp:42-119`；`default.px4board`；`rcS:274` | SITL 未编译/未启动 | **关键接口发现**：`EscBattery` 对在线 ESC 取 `mean(esc_voltage)` 作母线电压、`sum(esc_current)` 作母线总电流，证明 PX4 语义下 `esc_voltage / esc_current` 是 **ESC 直流母线输入侧量**，而非电机相端量 |

### 1.4 电气模型 5+1 项核心参数来源判定

| 模型参数 | PX4 `fwrtl-53afcc82-r1` 可读状态 | 证据基线 | 说明 |
|---|---|---|---|
| `kv_rpm_per_v` | **不可读（无此参数）** | `ASSUMED_PARAMS_SWEEP`（设计报告标称 880 KV，非 PX4/实测） | 需电机铭牌/台架反电动势实测；理想空载下界仅 `1100×60/(2π×16.8)=625.3 rpm/V` |
| `rm_ohm` | **不可读（无此参数）** | `ASSUMED_PARAMS_SWEEP` | 需电机相间阻值 LCR/四线法测量 |
| `i0_a` | **不可读（无此参数）** | `ASSUMED_PARAMS_SWEEP` | 需空载台架测试 |
| `esc_eff` | **不可读（无此参数）** | `ASSUMED_PARAMS_SWEEP` | 需直流输入 `V_bus·I_bus` 与电机输出对测 |
| `pack_internal_resistance_ohm` | **未识别（`BAT1_R_INTERNAL=-1`）** | `ASSUMED_PARAMS_SWEEP`（PX4 仅含 `0.005 Ω/cell` 种子） | 若实机/配置显式设置 `BAT1_R_INTERNAL ≥ 0`，则可按 `N_CELLS × BAT1_R_INTERNAL` 读取 |
| `pack_max_discharge_c`（可选） | **不可读（无此参数）** | `UNKNOWN`（仅设计报告选型要求 `≥25C`） | 未设置时仅报 C 率，不判越限 |

---

## 二、仿真侧最小电气接入方案（设计与本 worktree CPU 实现）

### 2.1 从缺失字段出发的物理口径与映射

在 `esc_status` 与 `battery_status` 缺失字段的基础上，由命令转速 $\omega_i$（`esc_status.esc[i].esc_rpm`，rad/s）和 Gazebo 常数（`motorConstant`, `momentConstant`）经 `x1_motor_electrical.bus_state_from_speeds` 推算：

- **电机端量**（每电机 $i \in \{0..3\}$）：$\tau_i = k_M k_T \omega_i^2$，$I_{m,i} = \tau_i / K_t + i_0$，$V_{m,i} = \omega_i / K_{v,\text{si}} + I_{m,i} R_m$，$P_{m,i} = V_{m,i} I_{m,i}$。
- **ESC 直流输入侧量**（对齐 PX4 `EscBattery.cpp:105-116` 语义）：
  - 每路 ESC 输入需求功率：$P_{\text{esc},i} = P_{m,i} / \eta_{\text{esc}}$，母线总需求功率：$P_{\text{bus}} = \sum_{i=0}^{3} P_{\text{esc},i}$。
  - 联立电池方程 $V_{\text{bus}} = V_{\text{oc}}(\text{SoC}) - I_{\text{bus}} R_{\text{int}}$ 与 $P_{\text{bus}} = V_{\text{bus}} I_{\text{bus}}$ 解物理根 $I_{\text{bus}} = \frac{V_{\text{oc}} - \sqrt{V_{\text{oc}}^2 - 4 R_{\text{int}} P_{\text{bus}}}}{2 R_{\text{int}}}$。
  - 写回/影子映射表（全部标注 `basis = "ASSUMED_SIM"`）：

| 目标 PX4 话题/字段 | 原 SITL 缺失值 | 电气模型映射公式 | 物理校验 / 异常保护 |
|---|---|---|---|
| `esc_status.esc[i].esc_voltage` | `0.0` | $V_{\text{bus}}$（有实根时），否则 `null` | 对在线 4 路取均值即 $V_{\text{bus}}$，兼容 `EscBattery.cpp:112` |
| `esc_status.esc[i].esc_current` | `0.0` | $I_{\text{esc},i} = P_{\text{esc},i} / V_{\text{bus}}$ | **严格守恒** $\sum_i I_{\text{esc},i} = I_{\text{bus}}$，兼容 `EscBattery.cpp:108`；单电机端电流 $I_{m,i}$ 另独立记录并做 80 A 越限检查 |
| `esc_status.esc[i].esc_power` | `0` | `round(clamp(V_m,i / V_bus, 0, 1) * 100)` (`int8 [%]`) | 遵守 `EscReport.msg:18` 百分比语义（非瓦特）；另记录 `motor_terminal_voltage_exceeds_bus = (max V_m > V_bus)` |
| `battery_status.voltage_v` | 时间线性 `Voc` | $V_{\text{bus}}$（含 $I_{\text{bus}} R_{\text{int}}$ 压降） | 判别式 $<0$ 时记 `bus_solution="no_physical_root"`，丢弃母线 V/I、保留未限幅需求功率 |
| `battery_status.current_a` | `-1.0` | $I_{\text{bus}}$ | 同上 |
| `battery_status.discharged_mah` | `0.0` | $\sum I_{\text{bus}} \Delta t / 3.6$（`--soc-mode integrated`，仅在 $0 < \Delta t \le 5\text{ s}$ 积分） | `--soc-mode fixed` 下明确为 `null` |
| `battery_status.remaining` | 计时 SOC | `soc`（`fixed` 或库仑积分） | `soc < 0` 时记 `energy_exhausted=true`、`bus_solution="soc_exhausted"`，不截断、不伪装成 0 |

### 2.2 本 worktree 已实现的 CPU 旁路 Trace 方案

文件：`scripts/trace_x1_sitl_electrical.py`（依赖 `src/multidetect/sim_teacher/x1_motor_electrical.py`、`scripts/analyze_x1_fw_power_electrical.py`、`scripts/analyze_x1_motor_param_sweep.py`）。

关键设计约束与行为：
1. **固件与参数绑定**：强校验 ULog `ver_sw == 53afcc82b2a51a90424ff7e2c35583e491587eb5`、唯一 `esc_status` 实例 0、`CA_ROTOR_COUNT=4`、`SIM_GZ_EC_FUNC1..4=101..104`、`MIN=0`、`MAX=1100`、4S 有效电池参数且运行期未变更；任一样本转速超过 `1100 rad/s` 即拒绝。
2. **显式缺失审计与来源隔离**：JSONL 首行 `header`（schema `x1_sitl_electrical_trace/v1`）记录 `source_telemetry_missing_fields`（逐项核验原 ULog 的 5 个缺失字段）、`basis="ASSUMED_SIM"`、`sweep_basis="ASSUMED_PARAMS_SWEEP"` 以及逐参数的 `parameter_provenance`（严格区分 `PX4_ULOG_INITIAL_PARAM`、`GAZEBO_SDF_OR_SWEEP` 与 `ASSUMED_PARAMS_SWEEP`）。仅当 `BAT1_R_INTERNAL >= 0` 时使用 `PX4_CONFIG_PER_CELL_TIMES_CELL_COUNT`，否则显式走 sweep 值。
3. **强制经由 Sweep 接口**：输入 JSON 必须满足 `sweep.basis == "ASSUMED_PARAMS_SWEEP"`，支持 `--mode {reference,oat,grid}` 与 `--combo-index`，拒绝非 sweep 文档或缺失参数。
4. **双 SOC 模式与原子输出**：支持 `--soc-mode fixed`（固定 SOC 点评估）和 `--soc-mode integrated`（按 $\Delta t \le 5\text{ s}$ 积分 `discharged_mah` 与 `soc`）；逐样本输出 `motors[]`（含电机端与 ESC 输入端两套量）及 `px4_shadow_telemetry`（直接对应 `esc_status` 与 `battery_status` 缺失字段）；通过临时文件 + `os.link` 原子发布，拒绝覆盖已有文件，禁止 NaN/Inf。

**真实 ULog 端到端 CPU 验证**（样本：`x1-fw-rtl.matrix2/matrix/alternate-loiter-o0-w0-b1800-a85-r1/.../00_29_01.ulg`，1,388 个分类有动力样本）：
- `--soc 0.8 --mode reference`（fixed）与 `--soc 1.0 --soc-mode integrated --mode grid --combo-index 0` 均正常退出 0，输出 1,389 行合法 JSONL；
- `header.source_telemetry_missing_fields` 5 项全 `true`；
- 末样本（`t=197.108 s`, `mc_descent`）实测：`esc_input_current_a` 之和 `4.6108 + 3.8265 + 4.5927 + 3.8425 = 16.8724 A == bus_current_a`，`V_bus × I_bus = 16.4417 × 16.8724 = 277.41 W == bus_demand_power_w`，累计积分放电 `570.68 mAh`（`remaining = 0.8859`）。

### 2.3 未来实机/SITL 实时写回最小 C++ 方案（仅设计，本轮未改镜像/未启 SITL）

若后续需要让运行中的 SITL 自身在 uORB/ULog/MAVLink 中输出该模型计算值，最小侵入路径分两档：

| 方案 | 改动位置（基于 PX4 `53afcc82`） | 优点 | 风险与门禁 |
|---|---|---|---|
| **方案 1（推荐）：影子遥测写回，不污染 failsafe** | 1. `GZMixingInterfaceESC.cpp:118-153`：增加 opt-in `ASSUMED_SIM` 参数组（默认关闭，未显式提供全部参数则保持原 0 输出），在 `motorSpeedCallback` 用命令转速 $\omega_i$ 求解并写入 `esc_status.esc[i].{esc_voltage, esc_current, esc_power}`；<br>2. `boards/px4/sitl/default.px4board` 启用 `CONFIG_MODULES_ESC_BATTERY=y`，但将 `EscBattery` 绑定到独立影子电池实例 `id=2`（`BAT2_SOURCE=2`，`BAT2_N_CELLS=4`，`BAT2_CAPACITY=6600`），**保持 `BAT1_SOURCE=0` 的 `BatterySimulator` 与 `SIM_BAT_DRAIN` 不变**。 | 最小 C++ 改动（无需写新 Gazebo 插件）；PX4 logger 自动记录 `esc_status` 与 `battery_status[1]`；不改变现有 `BAT1` failsafe 与所有回归测试。 | 仍为命令转速回声（无 Gazebo `0.0125/0.025 s` 滞后）；须重编 SITL 镜像并固定新 digest；日志/receipt 必须强制标记 `ASSUMED_SIM`，禁止当成 `MEASURED_SIM`。 |
| **方案 2（闭环替代 `BAT1`，暂不推荐）** | 同方案 1 写入 `esc_status`，同时切 `BAT1_SOURCE=2`、`esc_battery` 接管主电池 `id=1`，并停用/改造 `BatterySimulator` 对应通道；如需真实转子滞后，再在 Gazebo `MulticopterMotorModel` 旁增加读取实际 joint velocity 的系统插件。 | `battery_status[0]` 与 PX4 电量估计、low/crit RTL failsafe 闭环耦合。 | 直接改变所有基于 `SIM_BAT1_DRAIN` 的电池故障测试与 ASSUMED_SIM bounds SHA 绑定；在 `Kv/Rm/i0/esc_eff/R_int` 实测前会导致假设参数驱动安全 failsafe，违背保守门禁。 |

---

## 三、FW 各相位输出功率包络与 500 → 700 W 走廊证明功率对照

复现命令（仅 CPU 离线读取 `/tmp` 中经 SHA-256 校验的 70 份 ULog，使用 `docs/evidence/x1-motor-electrical-params.evidence.json`）：

```bash
PYTHONPATH=src /root/ai-env/bin/python scripts/analyze_x1_motor_param_sweep.py \
  --params-json docs/evidence/x1-motor-electrical-params.evidence.json \
  --source /tmp/fwpower-1202/ulog/x1-fw-rtl.matrix1 \
  --source /tmp/fwpower-1202/ulog/x1-fw-rtl.matrix2 \
  --omega-source esc_rpm --esc-rpm-unit rad_s --mode both \
  --json-out /tmp/fwpower-1202/sweep-70.json
```

扫描轴（全部为 `ASSUMED_PARAMS_SWEEP` 工程假设区间，非实装硬件标定）：`kv_rpm_per_v ∈ [700, 1000]`、`rm_ohm ∈ [0.05, 0.15] Ω`、`i0_a ∈ [0.1, 1.5] A`、`esc_eff ∈ [0.90, 0.99]`、`pack_internal_resistance_ohm ∈ [0.005, 0.050] Ω`、`moment_constant_m ∈ [0.011, 0.025] m`（`2^6 = 64` 角点 + 13 点 OAT）。

- **70 份（matrix1+2，129,228 分类样本）**：64 角点中 **5 个被拒**（电池方程 $V_{\text{oc}}^2 - 4 R_{\text{int}} P_{\text{bus}} < 0$，均发生在 `rm=0.15 Ω, R_int=0.05 Ω, moment_constant=0.025 m`），**59 个有实根**（其中 35 个存在至少 1 个采样 $V_m > V_{\text{bus}}$），**24 个全程电压可行**。
- **38 份（matrix2，70,754 分类样本）**对照：同样 5 组被拒、59 组有实根、24 组电压可行，数值与 `docs/x1-motor-electrical-model.md` §9 逐项一致。

### 3.1 FW 核心四相位与 MC 参考功率包络表（70 份 ULog，`ASSUMED_PARAMS_SWEEP`）

| 相位 | 样本数（航次） | 59 组有解 `P_bus` P50 / P95 / max (W) | 24 组电压可行 `P_bus` P50 / P95 / max (W) | 13 点 OAT `P_bus` P95 (W) | 59 组 `I_bus` P95 (A) / 单电机 `I` P95 (A) | 旧反推 `η=0.75` P50 / P95 / max (W) |
|---|---:|---:|---:|---:|---:|---:|
| **FW 巡航** | 43,811 (70) | 85.3–312.2 / **165.6–622.4** / 390.0–1554.4 | 85.3–260.2 / **165.6–490.3** / 390.0–1160.2 | 197.4–464.6 | 9.9–38.4 / 7.2–24.6 | 334 / 497 / 1114 |
| **FW 爬升** | 2,160 (64) | 228.2–873.1 / **401.1–1602.0** / 409.4–1638.5 | 228.2–675.8 / **401.1–1195.0** / 409.4–1220.0 | 466.9–1157.0 | 24.2–115.8 / 13.1–43.8 | 751 / 1151 / 1182 |
| **FW 下降** | 2,879 (65) | 69.9–258.3 / **151.0–565.2** / 274.8–1051.1 | 69.9–214.2 / **151.0–450.0** / 274.8–815.7 | 183.1–422.8 | 9.1–34.8 / 6.6–22.5 | 250 / 476 / 787 |
| **过渡** | 12,373 (70) | 254.0–943.1 / **309.5–1164.2** / 422.3–1693.3 | 254.0–749.7 / **309.5–913.0** / 422.3–1261.6 | 365.6–868.3 | 18.6–72.3 / 10.3–34.5 | — |
| MC 悬停（参考） | 14,053 (70) | 246.6–913.1 / 275.3–1028.7 / 323.4–1259.1 | 246.6–727.9 / 275.3–812.5 / 323.4–961.5 | 327.1–769.7 | 16.6–64.7 / 8.8–29.8 | 708 / 790 / 924 |
| MC 爬升（参考） | 21,318 (70) | 251.8–932.9 / 257.7–955.8 / 358.5–1351.2 | 251.8–743.0 / 257.7–760.4 / 358.5–1056.2 | 307.1–718.4 | 15.4–58.0 / 6.5–22.1 | — |
| MC 下降（参考） | 32,634 (70) | 246.2–911.5 / 256.5–951.2 / 329.7–1266.9 | 246.2–726.8 / 256.5–756.8 / 329.7–977.7 | 305.7–715.1 | 15.5–60.4 / 6.4–22.0 | — |

附：38 份（`matrix2`）核心 FW 四相位 59 组有解 / 24 组电压可行 P95 对照：
- FW 巡航（24,360 样本）：`161.9–607.7 W` / `161.9–479.7 W`
- FW 爬升（1,261 样本）：`400.5–1599.1 W` / `400.5–1192.9 W`
- FW 下降（1,661 样本）：`147.2–549.9 W` / `147.2–439.7 W`
- 过渡（6,751 样本）：`309.6–1164.4 W` / `309.6–913.4 W`

全相位电流与极限（70 份 ULog）：
- 峰值母线电流：59 组 **25.4–134.6 A**（17/59 超 80 A）；24 组电压可行 **25.4–78.1 A**（0/24 超 80 A）。
- 峰值单电机电流：**13.2–43.9 A**（**0/59 超 80 A/路**）。
- 6600 mAh FW 巡航算术续航（按 P50，不含任务段/航电/完整放电）：59 组名义（97.68 Wh）**18.8–68.7 min**、留 20% **15.0–54.9 min**（24 组电压可行 **18.0–54.9 min**；按 PX4 3.6 V 下限 95.04 Wh 留 20% 为 **14.6–53.5 min**）。

### 3.2 与现有 500 → 700 W 走廊证明功率及其他口径对照

| 对照口径 | 数值 | 与本次 70 架次相位包络的关系（只作分析，不改配置） |
|---|---:|---|
| 原走廊 FW 腿证明功率（`x1/corridor-power500`） | **500 W** | 仅覆盖 FW 巡航 24 组电压可行 P95（上沿 `490.3 W`）和旧反推 `η=0.75` P95（`497 W`）；**低于** 59 组巡航 P95 上沿（`622.4 W`）、FW 下降 59 组上沿（`565.2 W`）及 `REPORT-motor-assumed.md` 非盘旋中值/悲观 P95（`619.6 / 699.6 W`）。 |
| 现行 Iowa 走廊 FW 腿证明功率（`x1/power700`，`fw_leg_peak_power_w`） | **700 W** | **覆盖** 70 架次全部 59 组 FW 巡航 P95（`622.4 W`）、全部 59 组 FW 下降 P95（`565.2 W`）以及 `REPORT-motor-assumed.md` 固定 `momentConstant=0.025 m` 的非盘旋悲观 P95（`699.6 W`）。但**不覆盖**巡航瞬时峰值（最高 `1554.4 W`）、**不覆盖** FW 爬升 P95（电压可行即达 `1195.0 W`，全有解 `1602.0 W`）、**不覆盖**过渡 P95（电压可行 `913.0 W`，全有解 `1164.2 W`）。因此 **700 W 仅适合维持作等高 FW 巡航走廊腿的 `ASSUMED_SIM` 压力预算，不应调低，也不可直接替代爬升/过渡预算**。 |
| 遗留通用 proof / suffix FW 口径 | **344 W**（`2×172`） | 高于 59 组 FW 巡航 P50 上沿（`312.2 W`），但显著低于 59 组与 24 组电压可行巡航 P95 上沿（`622.4 / 490.3 W`），作为峰值证明偏乐观。 |
| 机架 profile 巡航/爬升/下降/过渡 | `160 / 750 / 420 W`、`6.0 Wh` | `160 W` 位于巡航 P50 区间中下段；`750 W` 低于 FW 爬升电压可行 P95 上沿（`1195 W`）；`420 W` 略低于 FW 下降电压可行 P95 上沿（`450 W`）；`6.0 Wh` 过渡固定能量对典型 5–10 s 单次过渡仍较宽裕，但 corridor suffix 的 `transition peak_power_w = 750 W` 低于本次过渡 P95 上沿（`913–1164 W`）。 |
| MC 峰值证明口径（`mc_peak_power_w`） | **750 W** | 与 MC 爬升/下降电压可行 P95 上沿（`760.4 / 756.8 W`）几乎持平，略低于 MC 悬停电压可行 P95 上沿（`812.5 W`）及旧反推 `η=0.75` P95（`790 W`）。 |

---

## 四、本 worktree 产物、单元测试与边界核查

### 4.1 Worktree 文件清单（`/data/projects/Multi-Detect-env/mdwt/fwpower-1202`）

| 文件 | 状态 | 作用 |
|---|---|---|
| `src/multidetect/sim_teacher/x1_motor_electrical.py` | 沿用上次中断 worktree（与 `origin/main` 一致） | 纯电气模型（未识别参数默认 `None`，缺失必抛 `ValueError`，sweep 标 `ASSUMED_PARAMS_SWEEP`） |
| `scripts/analyze_x1_fw_power_electrical.py` | 沿用上次中断 worktree（与 `origin/main` 一致） | 离线 ULog 电气回放与分相位统计 |
| `scripts/analyze_x1_motor_param_sweep.py` | 沿用上次中断 worktree（与 `origin/main` 一致） | OAT / 64 角点敏感性扫描与电压可行包络 |
| `scripts/trace_x1_sitl_electrical.py` | 沿用并完善 | CPU 旁路 SITL 电气 trace 生成器（新增缺失字段审计、`parameter_provenance`、`px4_shadow_telemetry`、`esc_power` 百分比语义、`--soc-mode {fixed,integrated}`） |
| `tests/test_x1_motor_electrical.py` | 新增至 `tests/` | 29 项纯模型单测（量纲、缺参拒绝、单调性、越限、积分、sweep） |
| `tests/test_x1_motor_electrical_replay.py` | 新增至 `tests/` | 10 项回放与 sweep 单测（缺参清单、相位分类、fallback、`ASSUMED_PARAMS_SWEEP`） |
| `tests/test_trace_x1_sitl_electrical.py` | 新增至 `tests/` | 5 项旁路 trace 综合单测（固件/参数校验、缺失审计、`BAT1_R_INTERNAL` 覆盖、母线电流守恒、无实根/SOC 耗尽、固定/积分双模式、原子非覆盖写盘） |

### 4.2 测试与语法检查结果

```bash
PYTHONPATH=src:. /root/ai-env/bin/python -m pytest \
  tests/test_x1_motor_electrical.py \
  tests/test_x1_motor_electrical_replay.py \
  tests/test_trace_x1_sitl_electrical.py -o addopts="" -v
# 44 passed in 1.01s

/root/ai-env/bin/python -m py_compile \
  src/multidetect/sim_teacher/x1_motor_electrical.py \
  scripts/analyze_x1_fw_power_electrical.py \
  scripts/analyze_x1_motor_param_sweep.py \
  scripts/trace_x1_sitl_electrical.py \
  tests/test_x1_motor_electrical.py \
  tests/test_x1_motor_electrical_replay.py \
  tests/test_trace_x1_sitl_electrical.py
# exit 0
```

### 4.3 边界与纪律确认

- **未修改任何仓库跟踪文件**（`git diff --stat` 为空）：未改安全判定、配置、任务包、profile、ASSUMED_SIM bounds 或受证据约束文件。
- **未修改 `artifacts/`**（只读）；**未触碰** Gaius、Frontline、f1-aero 或桌面客户端项目。
- **未启动 GPU / SITL**，GPU3 保持留给 X1。
- **磁盘保护**（沿用 `gimbal-diag-1202` 经验）：70 份 ULog（5.05 GB）与 PX4 源码抽样仅在 `/tmp`（tmpfs）处理并随后清理，未向 `/data`（剩余约 51 GiB）写入任何大文件。
- **未打印任何密钥/凭据**；全部假设参数与输出明确标注 `ASSUMED_SIM` / `ASSUMED_PARAMS_SWEEP`，未写成实测。
