"""SITL-only Altair decision transport and llama-server admission checks."""

from __future__ import annotations

import csv
import hashlib
import json
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener

DEVICE = "orin-emu"
PREFILL_CHARGES = ("computed", "full")
PREFIX_CACHE_ASSUMPTION = "assumed_pending_on_device_confirmation"
UNBOUND_GOAL_BASIS = "simulated_throttle_estimated_rates_not_assumed_sim_bound"
# TODO: empty this allowlist once these scenarios use the canonical bounded admission.
UNBOUND_GOAL_CASES = {
    "target_lost": "occlusion",
    "wind_step": "weather",
    "no_fly": "nofly",
}
CHECKPOINT_NAME = "lfm3-omni-2b-Q5_K_M.gguf"
MMPROJ_NAME = "mmproj-lfm3-omni-2b-Q8_0.gguf"
CAP_BYTES = 3_500_000_000
# deploy/jetson/x1-altair/x1-altair-llama.service, with explicit llama.cpp F16 KV
# defaults and fitting disabled so the workstation cannot silently change the shape.
CUDA_FLAGS = ("-ngl", "all", "-c", "8192", "-np", "1", "--no-webui", "--cache-ram", "0",
              "--cache-type-k", "f16", "--cache-type-v", "f16", "--fit", "off")
SMI_QUERY = ("nvidia-smi", "--query-compute-apps=gpu_uuid,pid,used_gpu_memory",
             "--format=csv,noheader,nounits")
DIRECT_HTTP = build_opener(ProxyHandler({}))
RESPONSE_LIMIT = 65_536


@dataclass(frozen=True)
class Profile:
    prefill_tokens_per_s: float
    decode_tokens_per_s: float
    sha256: str
    path: Path
    prefill_charge: str
    source_sha256: str

    def provenance(self):
        return {"orin_profile_sha256": self.sha256, "prefill_charge": self.prefill_charge,
                "prefix_cache_assumption": PREFIX_CACHE_ASSUMPTION}

    @classmethod
    def load(cls, path, *, prefill_charge=None):
        path = Path(path).resolve()
        raw = path.read_bytes()
        body = json.loads(raw)
        if not isinstance(body, dict) or body.get("schema") != "x1-orin-emu-throughput-v1":
            raise ValueError("invalid Orin throughput profile schema")
        rates = []
        for name in ("prefill", "decode"):
            entry = body.get(name)
            if not isinstance(entry, dict):
                raise ValueError(f"missing Orin {name} profile section")
            rate = entry.get("tokens_per_s")
            if (not positive_number(rate)
                    or any(not isinstance(entry.get(key), str) or not entry[key].strip()
                           for key in ("source", "status"))):
                raise ValueError(f"Orin {name} requires a positive finite rate, source and status")
            rates.append(float(rate))
        configured_charge = body.get("prefill_charge", "computed")
        if configured_charge not in PREFILL_CHARGES or (
                prefill_charge is not None and prefill_charge not in PREFILL_CHARGES):
            raise ValueError("Orin prefill_charge must be 'computed' or 'full'")
        if body.get("prefix_cache_assumption", PREFIX_CACHE_ASSUMPTION) != PREFIX_CACHE_ASSUMPTION:
            raise ValueError("Orin prefix_cache_assumption must be pending on-device confirmation")
        charge = configured_charge if prefill_charge is None else prefill_charge
        digest_input = raw
        if (body.get("prefill_charge") != charge or "prefix_cache_assumption" not in body):
            # Bind CLI overrides (and defaults for older profiles) to the effective profile hash.
            effective = dict(body, prefill_charge=charge, prefix_cache_assumption=PREFIX_CACHE_ASSUMPTION)
            digest_input = (json.dumps(effective, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        return cls(*rates, hashlib.sha256(digest_input).hexdigest(), path, charge, hashlib.sha256(raw).hexdigest())


def positive_number(value):
    return type(value) in (int, float) and 1e-9 <= value <= 1e9


def gguf_identity(path, expected_name):
    path = Path(path).resolve()
    with path.open("rb") as handle:
        if path.name.lower() != expected_name.lower() or handle.read(4) != b"GGUF":
            raise ValueError(f"--decision-device orin-emu needs an Altair {expected_name} export")
        handle.seek(0)
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
        size = handle.tell()
    return {"path": str(path), "sha256": digest, "bytes": size}


def verify_gpu_memory(pid, *, run=subprocess.run):
    """Return a fail-closed receipt for the owned, single-device CUDA process."""
    receipt = {"pid": pid, "cap_bytes": CAP_BYTES, "argv": list(SMI_QUERY), "passed": False}
    try:
        query = run(SMI_QUERY, capture_output=True, text=True, encoding="utf-8", timeout=5, check=False)
        if query.returncode != 0 or query.stderr.strip():
            raise ValueError(f"nvidia-smi exited {query.returncode}: {query.stderr.strip() or query.stdout.strip()}")
        samples = []
        for uuid, reported_pid, memory in csv.reader(query.stdout.splitlines(), skipinitialspace=True, strict=True):
            if int(reported_pid) != pid:
                continue
            if not uuid.startswith("GPU-") or not memory.strip().isascii() or not memory.strip().isdecimal():
                raise ValueError("invalid or unavailable per-process CUDA memory")
            samples.append((uuid, int(memory)))
        if len(samples) != 1 or samples[0][1] <= 0:
            raise ValueError("expected exactly one positive per-process CUDA memory sample")
        uuid, mib = samples[0]
        # NVIDIA reports whole MiB. Reserve the next MiB for measurement granularity.
        upper_bytes = (mib + 1) * 1024**2
        receipt.update(gpu_uuid=uuid, reported_mib=mib, upper_bytes=upper_bytes)
        if upper_bytes > CAP_BYTES:
            raise ValueError(f"CUDA footprint upper bound {upper_bytes} bytes exceeds {CAP_BYTES} bytes")
        receipt["passed"] = True
    except (OSError, subprocess.SubprocessError, ValueError, csv.Error) as exc:
        receipt["error"] = f"{type(exc).__name__}: {exc}"
    return receipt


def read_completion(response, *, stream):
    """Read a complete decision, using final server usage instead of text/chunk counts."""
    if not stream:
        raw = response.read(RESPONSE_LIMIT + 1)
        if len(raw) > RESPONSE_LIMIT:
            raise ValueError("oversized Orin decision response")
        obj = json.loads(raw)
        return obj["choices"][0]["message"]["content"], obj["usage"], obj["timings"]

    parts, usage, timings, size = [], None, None, 0
    while line := response.readline(RESPONSE_LIMIT - size + 1):
        size += len(line)
        if size > RESPONSE_LIMIT:
            raise ValueError("oversized Orin decision stream")
        if not line.startswith(b"data:"):
            continue
        payload = line[5:].strip()
        if payload == b"[DONE]":
            return "".join(parts), usage, timings
        obj = json.loads(payload)
        if "error" in obj:
            raise ValueError("llama-server returned an error in the Orin decision stream")
        usage = obj.get("usage") or usage
        timings = obj.get("timings") or timings
        for choice in obj.get("choices", []):
            content = choice.get("delta", {}).get("content")
            if content is not None:
                parts.append(content)
    raise ValueError("incomplete Orin decision stream")


def pace_plan(usage, timings, profile):
    if not isinstance(usage, dict) or not isinstance(timings, dict):
        raise ValueError("missing llama-server usage or phase timing for Orin decision")
    phases = {}
    for phase, token_key, evaluated_key, time_key, rate in (
        ("prefill", "prompt_tokens", "prompt_n", "prompt_ms", profile.prefill_tokens_per_s),
        ("decode", "completion_tokens", "predicted_n", "predicted_ms", profile.decode_tokens_per_s),
    ):
        count, evaluated, ms = usage.get(token_key), timings.get(evaluated_key), timings.get(time_key)
        if (type(count) is not int or not 0 <= count <= 1_000_000
                or type(evaluated) is not int or not 0 <= evaluated <= count
                or type(ms) not in (float, int) or not 0 <= ms <= 1e9
                or (phase == "decode" and count != evaluated)
                or (phase == "prefill" and count == 0)):
            raise ValueError(f"invalid llama-server {phase} count or timing")
        # llama.cpp always evaluates at least one prompt token; a reported 0 is not trusted as a full cache hit.
        charged = evaluated if phase == "prefill" and profile.prefill_charge == "computed" and evaluated >= 1 else count
        phases[phase] = (count, evaluated, charged, ms / 1000, max(0.0, charged / rate - ms / 1000))
    return phases


def paced_completion(req, *, timeout_s, profile, audit, clock=time.monotonic, sleep=time.sleep, open_response=None):
    """In-process proxy for one complete model reply with a bounded pacing wait."""
    started = clock()
    deadline = started + timeout_s
    body = json.loads(req.data)
    stream = body.get("stream", False)
    if stream:
        body["stream_options"] = {**body.get("stream_options", {}), "include_usage": True}
        body["timings_per_token"] = False  # Only the final (aggregate) timings are needed.
        req = Request(req.full_url, json.dumps(body).encode(), dict(req.header_items()))
    audit.update(**profile.provenance(), pacing_complete=False,
                 n_prefill_computed_tokens=None, n_prefill_charged_tokens=None)
    for phase, rate in (("prefill", profile.prefill_tokens_per_s), ("decode", profile.decode_tokens_per_s)):
        audit.update({f"{phase}_configured_tokens_per_s": rate, f"{phase}_actual_tokens_per_s": None,
                      f"n_{'prompt' if phase == 'prefill' else phase}_tokens": None, f"{phase}_ms": None})
    try:
        with (open_response or DIRECT_HTTP.open)(req, timeout=timeout_s) as response:
            wire, usage, timings = read_completion(response, stream=stream)
        if not isinstance(wire, str):
            raise ValueError("Orin decision response must contain text")
        # Keep the upstream reply even when pacing is cut by the HTTP/ticket deadline (the caller only sees the error).
        audit["upstream_output"] = wire[:2000]
        phases = pace_plan(usage, timings, profile)
        audit["n_prefill_computed_tokens"] = phases["prefill"][1]
        audit["n_prefill_charged_tokens"] = phases["prefill"][2]
        for phase, (count, evaluated, charged, upstream, deficit) in phases.items():
            audit.update({f"n_{'prompt' if phase == 'prefill' else phase}_tokens": count,
                          f"{phase}_upstream_ms": upstream * 1000,
                          f"{phase}_upstream_tokens_per_s": evaluated / upstream if upstream else None,
                          f"{phase}_requested_delay_ms": deficit * 1000,
                          f"{phase}_added_delay_ms": 0.0,
                          f"{phase}_ms": upstream * 1000,
                          f"{phase}_actual_tokens_per_s": charged / upstream if upstream else None})
        for phase, (_count, _evaluated, charged, upstream, deficit) in phases.items():
            before = clock()
            target = before + deficit
            while (now := clock()) < min(deadline, target):
                sleep(min(deadline, target) - now)
            waited = max(0.0, clock() - before) if deficit else 0.0
            elapsed = upstream + waited
            audit.update({f"{phase}_ms": elapsed * 1000, f"{phase}_added_delay_ms": waited * 1000,
                          f"{phase}_actual_tokens_per_s": charged / elapsed if elapsed else None})
            if clock() >= deadline:
                raise TimeoutError("Orin decision reached the existing HTTP deadline")
        audit["pacing_complete"] = True
        return wire
    finally:
        audit["total_ms"] = (clock() - started) * 1000
