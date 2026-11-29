# X1 Altair 决策模型 Orin 真机部署

本文只描述 **Altair X1 在途决策模型** 的部署与验证：单个
`LFM3-Omni-2B Q5_K_M` 权重 + `mmproj Q8_0`，由 `llama-server` 在
`127.0.0.1` 提供 `/v1/chat/completions`，返回
`x1.contingency.decision.v1` 动作或 `x1.contingency.tool.v1` 只读工具请求。
契约、deadline、工具轮语义见 [x1-contingency-interface.md](x1-contingency-interface.md)。

本部署 **不引入任何飞控命令接口**：没有 MAVLink、串口、作动器、云台或载荷
socket。X1 执行器仍按原有准入逻辑验证动作，PX4 原生保底不变。本文所有
Orin 延迟/内存数字都必须由设备实测填写；在拿到设备数据前，任何数字都只是
估算或工作站代理值。

## 1. 组件与目录

```text
scripts/build_orin_altair_bundle.py    生成可搬运部署包
scripts/bench_x1_decision_latency.py   回放真实请求测延迟
deploy/jetson/x1-altair/               systemd、env、健康检查、verify 模板
docs/x1-orin-deploy.md                 本文
```

部署包内：

```text
manifest.json                 模型/种子/来源/量化/契约/编译参数/文件哈希
models/*.gguf                 权重与 mmproj
systemd/                      x1-altair-llama.service、runtime.env.example、
                              healthcheck、multi-detect 可选 drop-in
source/                       原始 export 的 manifest/provenance/sha256
smoke/request.json            固定冒烟请求（合成，不是门禁证据）
verify_bundle.py              离线哈希 + 联机冒烟
bench_x1_decision_latency.py  设备上回放延迟
ROLLBACK.md                   版本与回滚步骤
```

## 2. 工作站上生成部署包

源目录为 Altair 交付目录（当前样例
`/data/scratch/cx/altair/deliver/x1fl11-s57/`，包含
`manifest.json`、`export-provenance.json`、`export.sha256`、两个 GGUF）。
构建器先按源 manifest 和 `export.sha256` 校验每个文件的字节数与 SHA-256，
再写入包内。模型默认复制；`--model-mode link` 只适合本机校验或
`rsync --copy-links`，因为 tar 会解引用符号链接。

```bash
cd /data/projects/Multi-Detect-env/mdwt/x1-orin-deploy
python3 scripts/build_orin_altair_bundle.py \
  --source /data/scratch/cx/altair/deliver/x1fl11-s57 \
  --output .tmp/x1-orin-bundle/x1fl11-s57 \
  --model-mode copy \
  --llama-build b11998 \
  --archive .tmp/x1-orin-bundle/x1fl11-s57-orin-r1.tar.gz
```

`manifest.json` 记录：

- 模型名、seed（当前 provenance `tag=57`）、Q5_K_M / mmproj Q8_0；
- 源 package、`export-provenance` SHA-256、`export.sha256` SHA-256；
- 契约版本 v1、3000 ms deadline、512 max tokens、temperature 0；
- 固定启动参数 `-ngl all -c 8192 -np 1 --no-webui --cache-ram 0`；
- 目标编译参数 `-DGGML_CUDA=ON -DCMAKE_CUDA_ARCHITECTURES=87`；
- 每个包内文件的字节数与 SHA-256；
- 估算内存预算（下方）。

`.tar.zst` 也可用，但设备上必须已有 `zstd`；否则用 `.tar.gz`。

## 3. SSH 打通后的完整安装步骤

以下命令假设主机名 `orin` 已可解析且 SSH 可用。没有 SSH 时只能完成第 2 节
和工作站代理验证，不能把任何结果当作 Orin 实测。

### 3.1 拷贝并解包

```bash
scp .tmp/x1-orin-bundle/x1fl11-s57-orin-r1.tar.gz orin:/tmp/
ssh orin
sudo mkdir -p /opt/x1-altair/bundle
sudo tar -xzf /tmp/x1fl11-s57-orin-r1.tar.gz -C /opt/x1-altair/bundle \
  --strip-components=1
```

### 3.2 在 Orin 上用 JetPack 6 的 CUDA 构建 llama.cpp

目标为 aarch64 + JetPack 6（CUDA 12.x，Orin `sm_87`）。下面只给命令，不声称
已经在该设备上构建或跑出结果。构建版本应与交付 provenance 中的
`llama_build` 一致（当前 `b11998`）；若该 tag 不可用，使用包内
`manifest.json` 记录的版本并重新跑门禁。

```bash
export PATH=/usr/local/cuda/bin:$PATH
sudo apt-get update
sudo apt-get install -y git cmake build-essential libcurl4-openssl-dev
cd /opt/x1-altair
sudo git clone https://github.com/ggml-org/llama.cpp src/llama.cpp
sudo git -C src/llama.cpp checkout b11998
sudo cmake -S src/llama.cpp -B src/llama.cpp/build \
  -DGGML_CUDA=ON \
  -DCMAKE_CUDA_ARCHITECTURES=87 \
  -DCMAKE_BUILD_TYPE=Release \
  -DLLAMA_CURL=OFF
sudo cmake --build src/llama.cpp/build --config Release -j"$(nproc)"
sudo install -m 0755 src/llama.cpp/build/bin/llama-server \
  /opt/x1-altair/bin/llama-server
```

确认 CUDA 后端真正加载：

```bash
/opt/x1-altair/bin/llama-server --version
/opt/x1-altair/bin/llama-server --help | grep -E -- '--cache-ram|-ngl|--no-webui'
```

如果 CMake 找不到 CUDA，先核对 `/usr/local/cuda` 指向 JetPack 自带 CUDA，
并在干净 shell 中重跑 `cmake`。不要在 Orin 上使用工作站 x86_64 的
`llama-server` 二进制。

### 3.3 安装服务、模型和权限

```bash
cd /opt/x1-altair/bundle
python3 verify_bundle.py --bundle-dir . --offline

sudo useradd --system --home /opt/x1-altair --shell /usr/sbin/nologin x1altair
sudo install -d -o x1altair -g x1altair -m 0750 /var/cache/x1-altair /var/log/x1-altair
sudo install -d -o x1altair -g x1altair -m 0755 /opt/x1-altair/models
sudo install -o x1altair -g x1altair -m 0644 models/*.gguf /opt/x1-altair/models/
sudo install -o root -g root -m 0755 \
  systemd/x1-altair-healthcheck /opt/x1-altair/bin/x1-altair-healthcheck
sudo install -d -o root -g x1altair -m 0750 /etc/x1-altair
sudo install -o root -g x1altair -m 0640 \
  systemd/runtime.env.example /etc/x1-altair/runtime.env
sudo install -o root -g root -m 0644 \
  systemd/x1-altair-llama.service /etc/systemd/system/x1-altair-llama.service
sudo systemctl daemon-reload
sudo systemd-analyze verify /etc/systemd/system/x1-altair-llama.service
```

编辑 `/etc/x1-altair/runtime.env` 只改模型路径和端口。端口默认 `9934`；
如果同一台 Orin 上 `multi-detect` 的 identity `llama-server` 占用 `9933`，
不要复用，也不要在 8 GB 设备上同时常驻两个大模型。

`x1-altair-llama.service` 的内存限制为 `MemoryHigh=3G`、
`MemoryMax=3500M`、`MemorySwapMax=0`，CPU 配额 `500%`，`Restart=always`。
由于 `llama-server` 不支持 `sd_notify`，单元用启动时 `/health` 探测
（`ExecStartPost`）而不是 `WatchdogSec=`；运行期 watchdog 应由外部定时器请求
`http://127.0.0.1:9934/health` 后只重启本单元。

### 3.4 启动与验证

```bash
sudo systemctl start x1-altair-llama.service
systemctl status x1-altair-llama.service
journalctl -u x1-altair-llama.service -n 100 --no-pager
curl -fsS http://127.0.0.1:9934/health
```

联机冒烟（离线哈希已通过后）：

```bash
cd /opt/x1-altair/bundle
python3 verify_bundle.py --bundle-dir . --online \
  --llama-server /opt/x1-altair/bin/llama-server
```

冒烟检查返回必须是合法 `x1.contingency.decision.v1` 或
`x1.contingency.tool.v1`，且墙钟时间 < 3000 ms。它只验证服务可用，不证明
决策正确性，也不替代门禁/闭环归档。

### 3.5 与 `multi-detect.service` 的关系

现有 `multi-detect.service` 不因本部署而改变。如果未来某个 multi-detect
消费者被明确授权向 `127.0.0.1:9934` 发决策请求，可安装可选 drop-in：

```bash
sudo install -d /etc/systemd/system/multi-detect.service.d
sudo install -m 0644 /opt/x1-altair/bundle/systemd/multi-detect-x1-altair.conf \
  /etc/systemd/system/multi-detect.service.d/10-x1-altair.conf
```

drop-in 只有 `After=` / `Wants=`，没有 `Requires=` / `BindsTo=`。模型不可用时，
消费者必须按“无决策/不安全”处理，不能自行合成动作。X1 服务本身不启动、
停止或命令飞机。

## 4. 设备上测延迟

`bench_x1_decision_latency.py` 从门禁/闭环归档的 `decisions.jsonl` 读取
`turn_sent.body_json`，**原样** POST 到指定服务；不重建 prompt，不改
temperature/max_tokens/messages。TTFT 取 llama-server 非流式响应的
`timings.prompt_ms`，总延迟取完整 HTTP 墙钟。

```bash
cd /opt/x1-altair/bundle
python3 bench_x1_decision_latency.py \
  /path/to/live/*/attempt-01/decisions.jsonl \
  --endpoint http://127.0.0.1:9934 \
  --limit 50 --warmup 1 --concurrency 1 \
  --output /tmp/x1-decision-latency.json \
  --markdown /tmp/x1-decision-latency.md
```

输出按工具轮/动作轮、录制动作、`call_index`、触发器分组，包含 P50/P95/max、
生成 token、>3000 ms 占比、逐条样本和请求体 SHA-256。建议：

- 至少 30 条，覆盖 `action` 和 `tool` 两类轮次；
- 先跑 1–5 条 warmup，排除首轮加载/编译；
- 在设备稳定温度下再跑一轮，记录是否热降频；
- 把 JSON/Markdown 与设备、JetPack、llama.cpp 版本一起归档；
- 不做并发 >1 的测量；`-np 1` 下并发会排队，数字没有意义。

工作站的代理结果只能说明脚本和包格式可用，不能填写为 Orin 实测。

## 5. 内存预算（估算，未在 Orin 上实测）

统一内存由 CPU、CUDA、内核、相机缓冲共同占用。下表为规划包线，不是实测峰值。

| 项目 | 估算 | 依据/说明 |
| --- | ---: | --- |
| Q5_K_M 权重 | 1.26 GB（1,258,664,832 B） | 源 manifest 字节数 |
| mmproj Q8_0 | 0.54 GB（540,892,064 B） | 源 manifest 字节数 |
| KV cache（-c 8192，f16） | 约 98.5 MiB | 6 个 full-attention 层 × 8192 token + 5 个 sliding-attention 层 × 256 token；4 KV heads、head_dim 128、K/V 各 2 B |
| KV cache 上限（若 SWA 按满上下文分配） | 约 176 MiB | 11 个 attention 层 × 8192 token |
| 权重 + KV 上限 | 约 1.85 GiB（1.98 GB） | 不含 compute/graph 缓冲 |
| 推理 compute/graph 缓冲与预填充 | 约 0.4–0.7 GiB | 规划经验值，需设备实测 |
| OS、相机/驱动、安全余量 | ≥1.0 GiB | 必须保留 |
| **目标预算** | **≤3.5 GB** | Altair 峰值内存约束 |

KV 数值来自模型结构：`text_config` 有 24 层，其中 6 个 `full_attention`、
5 个 `sliding_attention`（window 256），其余为 conv；只有 attention 层有 KV。
这些是 **估算**，实际分配受 llama.cpp 版本、KV 类型、batch/ubatch 和 CUDA
缓冲影响。若实测接近 3.5 GB，先测量再调整 batch/ubatch，不要用 `--mlock`
或 `--no-mmap` 硬顶。

## 6. 失败模式清单

| 失败 | 现象 | 处理 |
| --- | --- | --- |
| OOM | systemd 因 `MemoryMax` 杀进程；`dmesg`/journal 出现 OOM；`/health` 不返回 | 确认没有第二个大模型/训练进程；检查 `-c 8192`、batch/ubatch；保留 ≥1 GiB OS 余量；不要加 swap 掩盖 |
| 热降频 | 首几条正常，持续后 P95 上升；`tegrastats` 温度/频率下降 | 降低持续请求率；记录温度；在稳定热状态下重测；不要用单条冷启动数字验收 |
| 首轮冷启动延迟 | 第一条远慢于后续（加载/编译/CUDA 初始化） | warmup 1–5 条；报告中单独标注冷启动；deadline 验收用稳态 P95 与 max 同时看 |
| 端口占用 | 启动失败 `address already in use`；`ss -ltnp` 看到 9933/9934 | 只保留一个模型服务；改 `runtime.env` 端口并同步 consumer/bench；不要 kill 不认识的进程 |
| CUDA 后端未加载 | CPU 上极慢或 `llama-server --version` 无 CUDA | 检查 JetPack CUDA、`-DGGML_CUDA=ON`、`CMAKE_CUDA_ARCHITECTURES=87`；在 Orin 上重建，不搬 x86 二进制 |
| `--cache-ram` 不支持 | 启动参数被拒绝 | 使用 manifest 记录的 b11998 或更新版本；`llama-server --help` 确认 |
| `/health` 超时 | service 启动事务失败 | 看 journal 中模型加载错误；确认模型路径/权限；延长 `ExecStartPost` 超时前先查根因 |
| 工具轮超时 | 决策返回工具请求但下一轮来不及 | 工具窗口 2500 ms、单次 150 ms、最多 3 次；不要延长原 deadline；按“无决策”失败关闭 |

## 7. 与飞控/MAVLink 的隔离

- 服务只监听 `127.0.0.1:9934`，并用 systemd `IPAddressAllow=localhost` +
  `IPAddressDeny=any` 在 cgroup 层再次限制；没有外网、串口、CAN 或 UDP
  MAVLink 绑定。
- 没有 `pymavlink`、`pyserial`、作动器、云台或载荷依赖；包内没有
  飞控命令脚本。
- 决策动作由既有 X1 执行器验证/准入后才会进入原有控制路径；本部署不新增
  任何命令通道，也不改变安全判定。
- 工具协议是只读的；工具结果不构成 `MotionProof`，不授予执行权限。
- 可选 multi-detect drop-in 只表达启动顺序，不传递命令、不共享凭据。

## 8. 工作站作为代理：做法与局限

SSH 未打通时，可在工作站用同一份 `manifest.json`、同一组 GGUF、同一
`llama-server` 启动参数（`-ngl all -c 8192 -np 1 --no-webui --cache-ram 0`）
跑第 4 节的 bench 和第 3.3 节的离线校验。这样能验证：请求解析、原样 body、
统计、工具/动作分组、bundle 哈希、verify 冒烟格式都可用。

局限：

- 工作站是 x86_64 + RTX 3080，Orin 是 aarch64 + 统一内存；CUDA 后端、内存
  带宽、CPU、散热和功耗都不同。
- 工作站上单轮经验值约 0.3 s；Orin 会慢多少 **未知**，可能受模型加载、
  KV/内存带宽和热降频影响。
- 工作站 GPU 可能同时跑其他任务，测到的不是干净基线；报告中必须注明
  “工作站代理”，不得写成 Orin 实测。
- 3 s deadline 必须在 Orin 上用真实归档请求测；工作站通过不代表设备通过。

代理运行的推荐命令：

```bash
cd /data/projects/Multi-Detect-env/mdwt/x1-orin-deploy
python3 scripts/build_orin_altair_bundle.py \
  --source /data/scratch/cx/altair/deliver/x1fl11-s57 \
  --output .tmp/x1-orin-bundle/x1fl11-s57 \
  --created-utc "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
python3 .tmp/x1-orin-bundle/x1fl11-s57/verify_bundle.py \
  --bundle-dir .tmp/x1-orin-bundle/x1fl11-s57 --offline
CUDA_VISIBLE_DEVICES=3 /data/scratch/llama-b11998/build-cuda/bin/llama-server \
  --model .tmp/x1-orin-bundle/x1fl11-s57/models/lfm3-omni-2b-Q5_K_M.gguf \
  --mmproj .tmp/x1-orin-bundle/x1fl11-s57/models/mmproj-lfm3-omni-2b-Q8_0.gguf \
  --host 127.0.0.1 --port 9934 -ngl all -c 8192 -np 1 --no-webui --cache-ram 0
python3 scripts/bench_x1_decision_latency.py \
  '/data/scratch/cx-wc-sampling/.tmp/x1-model-gate-x1fl12-s57-*/live/*/attempt-01/decisions.jsonl' \
  --endpoint http://127.0.0.1:9934 --limit 30 --warmup 3 \
  --output .tmp/x1-decision-latency-proxy.json
```

只在确认某张卡空闲 ≥3 GiB 且
`systemctl list-units 'md-x1-*'` 没有门禁/飞行任务时使用 GPU；否则全程用
CPU 跑流程验证。无论哪种，代理数据都必须与 Orin 数据分开归档。
