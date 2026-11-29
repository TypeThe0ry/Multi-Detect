# X1 Iowa 走廊折线搜索

这次搜索以 `origin/main` 的 `08a9293e`（PR #110，2×4S 3300 mAh / 97.68 Wh）为基线。验收要求同一次 plan-injected SITL 完成三个 FW 航点并落地，同时记录 FW 巡航阶段已接纳的 `continue` 数和正式 `continue` 请求总数。起飞、前过渡、后过渡和 MC 返航或落地阶段记为走廊证明器未覆盖。模式切换时 `action=null` 的回执单独记录。

搜索结果的第一名（候选 1）已由 `x1/corridor-c1` 纳入 `corridor-dogleg` 用例：65 m AGL，`poi:first-beacon (-125.000, 216.506)` → `poi:second-beacon (-225.798, 43.764)`，然后用 FW 直飞 home 上空再 `back_transition`。CPU 回放 16/16 个 FW 巡航入口被接纳。

## CPU 口径

- 三角形的三边依次是 home → POI 1、POI 1 → POI 2、POI 2 → home。粗网格分别取 `250/300/350`、`200/250/300`、`225/275/325` m，首腿方位每 30° 取样，左右各一组。短程细网格固定前两腿 `250/200` m，末腿取 `230/235/240` m，首腿方位每 15° 取样。两处转弯都只保留 30°–120° 的组合。
- 每组几何测试 `60/65/70/75/80/85/90` m AGL。末腿以 home 为目标，已降低的后过渡沿末腿方位延伸 505 m。使用仓库 Iowa DEM 和 PR #102 `run4` 包中的 3,238 个障碍包围盒，DEM 误差界为 12 m。保留现行矩形、ASSUMED_SIM 半径、500 W FW 功率和储备口径。
- 先跑 `check_plan_against_package` 和 `build_x1_corridor_steps`。静态拒绝时记录原始代码和消息，巡航接纳率及余量留空。通过后，在每条 FW 腿中心线的 `0%/25%/50%/75%/99%` 和仍为 FW 的后过渡入口取样，合计 16 点。空速和地速均设为 15 m/s，风使用没有新风读数时的既有保守口径。顺序调用 `check_entry → build_proof → X1Envelope.veto`。
- 名义电池预算为 97.68 Wh，20% 储备为 19.536 Wh，扣除储备后的名义可支配值为 78.144 Wh。CPU 回放从生成模板绑定的 95.04 Wh SIM 容量开始，扣除模型爬升、前过渡和已飞 FW 功耗，最后按执行器公式扣 19.536 Wh 储备。剩余时间用 540 s 减去模型已飞时间，再按执行器扣 90 s 储备。回放输入不包含新飞行的 SOC、PX4 已启动时间和实际航迹。
- 排名按 16 点中最小的储备后能量余量从高到低排序，余量相同时优先 DEM 余量更大的几何。围栏余量量取实际扫掠和转弯包围盒到矩形、半径和高度限制的最小有符号距离。表内接纳率适用于上述离散采样点。

## 复算

下方命令读取当前模板，所得结果使用 700 W。复现本文历史结果需在文首基线使用当时的 500 W 模板。

```bash
PY=/data/projects/Multi-Detect-env/Multi-Detect/.venv/bin/python
HISTORICAL=/data/projects/Multi-Detect-env/mdwt/x1-corridor-s8/.tmp/s8-injected/run4/flight/mission-package.json
mkdir -p .tmp/geometry-search
PYTHONPATH="$PWD/src:$PWD" "$PY" tests/search_x1_corridor_dogleg.py \
  --historical-package "$HISTORICAL" \
  --output .tmp/geometry-search/resize-grid.json --workers 32
```

脚本放在测试目录，沿用仓库对生产 `ASSUMED_SIM` 入口的限制。JSON 含每个候选的静态裁决、逐点否决码、DEM／障碍／围栏余量、储备后能量与时间余量以及输入 SHA-256。

## CPU 结果

2,016 个网格候选都通过静态准入和 Iowa DEM lowering。1,442 个候选在全部 16 个采样点接纳 `continue`。另有 10 个对照，越界对照返回 `X1_CORRIDOR` 和 `X1_CORRIDOR_TURN`。

| AGL (m) | 16/16 候选数 / 288 | 未通过的采样点 |
|---:|---:|---|
| 60 | 0 | 4,608 个 `unverified_clearance` |
| 65 | 43 | 3,837 个 `unverified_clearance` |
| 70 | 255 | 528 个 `unverified_clearance` |
| 75 | 288 | 0 |
| 80 | 288 | 0 |
| 85 | 288 | 0 |
| 90 | 280 | 8 个 `energy_or_reserve_limit` |

前三名均为 65 m AGL，三腿分别约 250、200、230 m，两处转弯约 119.74°、109.30°。坐标为相对 home 的 `(N,E)` 米，表中取三位小数，复算和预检使用 JSON 中的完整坐标。

| 名次 | 首腿方位 | POI 1 → POI 2 | 接纳 | 能量 (Wh) | 时间 (s) | DEM (m) | 障碍 (m) | 围栏 (m) |
|---:|---:|---|---:|---:|---:|---:|---:|---:|
| 1 | 120° | `(-125.000,216.506)` → `(-225.798,43.764)` | 16/16 | +5.726 | +106.903 | +0.325 | +49.605 | +38.415 |
| 2 | 135° | `(-176.777,176.777)` → `(-229.431,-16.168)` | 16/16 | +5.698 | +106.768 | +0.541 | +48.344 | +38.821 |
| 3 | 255° | `(-64.705,-241.481)` → `(-206.777,-100.714)` | 16/16 | +5.678 | +106.673 | +0.027 | +48.567 | +39.107 |

第一名的 505 m 后过渡扫掠端点约为 `(495.774,-96.091)` m，最低预测过渡 AGL 为 40.325 m。旧 1,204.62 m 路线在 47 m AGL 时接纳 0/16，最小 DEM 余量 −23.95 m。抬到 75 m 后，最小 DEM 余量为 +4.05 m，7/16 点被能量门否决，最差能量余量 −4.862 Wh，最小时间余量 +32.248 s。90 m 的长路线对照（非排名候选）同时录得最小能量 −16.357 Wh 和时间 −48.309 s。

## 与 K 短线对比

早先的 K 候选（75 m AGL，`(60,0)` → `(30,52)`）在 6600 mAh 口径下同样通过 16/16，最小 DEM 余量 +8.024 m，储备后能量余量 +12.997 Wh。但它的首腿只有约 60 m，低于 250 m 的筛选下限，因此不是重搜的合规候选；首航点 60 m 的距离也不满足本用例“先飞出足够距离再折返”的几何要求。K 被候选 1 取代，不是因为 CPU 拒绝，而是因为其首腿长度不满足搜索约束。旧 47 m 长路线仍在拒绝侧作为对照。

## 预检与飞行状态

候选 1 在重搜分支的隔离副本完成 plan-only 预检：runner 返回 `0`，`validator.verdict=accepted`，`flight.status=plan_only`。以该候选的 base mission 和 nominal scope 摘要更新生成器绑定值后，生成器与候选模板逐字节一致，共 10,941 字节，SHA-256 为 `ab683051e90dfc27c8abdb047093a1d9e893f52e7d0ec273365f451056bda789`（重搜分支的隔离值；本分支因用例名、POI 标签和句子不同而有新的摘要）。原精确模板与站点证据检查均通过，`assumed_sim_admission.accepted=true`，缺失证据字段为零。

SITL 待跑。重搜沙箱当时无法连接 systemd 系统总线，也没有 `/dev/nvidiactl`，因此无法验证门禁空闲、仿真卡显存和 llama-server 卡位。FW 巡航接纳数／总数、到点、落地、最大离家距离和耗时均待实飞取得。

## 约束说明

- 未放宽任何判定、余量、功率口径、走廊矩形或半径。候选 1 仍在原矩形 `N[-650,900]`、`E[-650,650]` 内，末腿 505 m runout 端点 `(495.774,-96.091)` 也在矩形内。
- 历史搜索使用 500 W FW 腿证明功率。当前模板采用 700 W，沿用 97.68 Wh 名义预算、19.536 Wh 能量储备和 90 s 时间储备。
- 候选 1 的最小 DEM 余量只有 +0.325 m；这是离散采样下的机制验证几何，不代表可泛化航程或真实净空。

## 验证与证据

- 重搜分支的 108 项 corridor 静态准入、lowering、能量、绑定和 MotionProof 测试通过。
- 重搜分支的 `.tmp/geometry-search/resize-grid.csv` 提供逐候选汇总；`.tmp/geometry-search/resize-grid.json` 保留逐点输入和裁决，SHA-256 为 `34c5ab7acd7cd20e8ececaa7d7c79ba3b366d8f81f537900d138558d33641849`。这些文件留在重搜工作树，未复制进本分支。
- 本分支的 `tests/search_x1_corridor_dogleg.py` 是产生上表的脚本；`tests/test_x1_corridor_dogleg_clearance.py` 用候选 1 与旧 47 m 对照做 CPU 回归。
