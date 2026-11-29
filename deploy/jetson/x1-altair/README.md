# X1 Altair decision service on Jetson Orin

This directory is the deployment template for the single Altair X1 contingency
model:

- `lfm3-omni-2b-Q5_K_M.gguf` (1,258,664,832 bytes)
- `mmproj-lfm3-omni-2b-Q8_0.gguf` (540,892,064 bytes)
- served by `llama-server` on `127.0.0.1` only
- decision contract `x1.contingency.decision.v1` / tool turn
  `x1.contingency.tool.v1`, 3 s event deadline

It adds **no flight-command path**. There is no MAVLink, serial, actuator,
gimbal or payload socket in this unit. The X1 executor and PX4 retain their own
admission and native safety behaviour.

## Files

| File | Purpose |
| --- | --- |
| `x1-altair-llama.service` | systemd unit: loopback bind, `-ngl all -c 8192 -np 1 --no-webui --cache-ram 0`, memory/CPU caps, `Restart=always`, `/health` start probe |
| `runtime.env.example` | model paths and loopback port only; copy to `/etc/x1-altair/runtime.env` |
| `x1-altair-healthcheck` | start-time `/health` wait used by `ExecStartPost` |
| `multi-detect-x1-altair.conf` | optional description-only drop-in for a future consumer; `After=`/`Wants=` only |

The repository builder also copies this directory into the generated bundle and
adds a `manifest.json`, a `verify_bundle.py`, a smoke request and a rollback
note. See `scripts/build_orin_altair_bundle.py` and
`docs/x1-orin-deploy.md`.

## Target layout and permissions

```text
/opt/x1-altair/bin/llama-server             root:root 0755 (target-built, CUDA)
/opt/x1-altair/bin/x1-altair-healthcheck    root:root 0755
/opt/x1-altair/models/*.gguf                x1altair:x1altair 0644
/opt/x1-altair/README.md                    root:root 0644
/etc/x1-altair/runtime.env                  root:x1altair 0640
/var/cache/x1-altair/                       x1altair:x1altair 0750
/var/log/x1-altair/                         x1altair:x1altair 0750
```

`llama-server` is deliberately not installed setuid and the service is not run
as root. `ProtectSystem=strict` plus `ReadOnlyPaths=/opt/x1-altair/models`
keeps the model immutable at runtime.

## Install (after the bundle is copied to the Orin)

```bash
sudo useradd --system --home /opt/x1-altair --shell /usr/sbin/nologin x1altair
sudo install -d -o x1altair -g x1altair -m 0750 /var/cache/x1-altair /var/log/x1-altair
sudo install -d -o root -g root -m 0755 /opt/x1-altair/bin
sudo install -o root -g root -m 0755 \
  /opt/x1-altair/bundle/llama-server /opt/x1-altair/bin/llama-server
sudo install -o root -g root -m 0755 \
  /opt/x1-altair/bundle/x1-altair-healthcheck /opt/x1-altair/bin/x1-altair-healthcheck
sudo install -d -o x1altair -g x1altair -m 0755 /opt/x1-altair/models
sudo install -o x1altair -g x1altair -m 0644 \
  /opt/x1-altair/bundle/models/*.gguf /opt/x1-altair/models/
sudo install -d -o root -g x1altair -m 0750 /etc/x1-altair
sudo install -o root -g x1altair -m 0640 \
  /opt/x1-altair/bundle/systemd/runtime.env.example /etc/x1-altair/runtime.env
sudo install -o root -g root -m 0644 \
  /opt/x1-altair/bundle/systemd/x1-altair-llama.service \
  /etc/systemd/system/x1-altair-llama.service
sudo systemctl daemon-reload
sudo systemd-analyze verify /etc/systemd/system/x1-altair-llama.service
```

Start it only after `verify_bundle.py --offline` passes on the device. Enabling
at boot is an explicit operations decision; the template does not enable it.

## Dependency on multi-detect.service

`multi-detect.service` is unchanged by this directory. If a future multi-detect
consumer is taught to POST to `127.0.0.1:9934`, install the optional drop-in:

```bash
sudo install -d /etc/systemd/system/multi-detect.service.d
sudo install -m 0644 multi-detect-x1-altair.conf \
  /etc/systemd/system/multi-detect.service.d/10-x1-altair.conf
```

That drop-in is `After=`/`Wants=` only. Do not add `Requires=`/`BindsTo=`:
a model restart must not take down perception, and the consumer must treat an
unavailable decision model as "no decision" rather than synthesising a command.
The X1 service itself never starts, stops or commands the aircraft.

## Health, watchdog and restart

`llama-server` does not implement `sd_notify`, so a literal `WatchdogSec=`
would kill a healthy process that never pings systemd. This template uses a
start-time `/health` probe (`ExecStartPost`) plus `Restart=always`,
`RestartSec=3`, `StartLimitBurst=5`. For a long-running watchdog, use an
external timer that runs:

```bash
curl -fsS --max-time 2 "http://${X1_ALTAIR_HOST}:${X1_ALTAIR_PORT}/health"
```

and restarts only this unit on failure. Do not point a watchdog at a flight
controller or any non-loopback interface.

## Launch contract

The launch flags are fixed in the unit and match the live runner:

```text
--model ${X1_ALTAIR_MODEL_PATH}
--mmproj ${X1_ALTAIR_MMPROJ_PATH}
--host 127.0.0.1
--port ${X1_ALTAIR_PORT}
-ngl all -c 8192 -np 1 --no-webui --cache-ram 0
```

`--cache-ram 0` is required: llama-server otherwise keeps evicted prompt state
in host RAM up to 8 GiB, which an 8 GB Orin Nano cannot afford. The live runner
also sends `temperature=0`, `max_tokens=512` and one user message containing
`{"task": ..., "request": ...}`. Do not add a second parallel slot without
re-measuring peak memory and the 3 s deadline.
