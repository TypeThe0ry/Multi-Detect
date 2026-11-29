#!/usr/bin/env python3
"""Tabulate archived X1 horizon readback rejects against host one-minute load."""

from __future__ import annotations

import argparse
import gzip
import json
import math
import os
import statistics
import sys
from bisect import bisect_right
from collections import Counter, defaultdict
from pathlib import Path

FAILURE_MESSAGE = "host_horizon_readback_failure"
TIMEOUT = "horizon stabilization did not settle"


def variants(path):
    return path, path.with_suffix(path.suffix + ".gz")


def rows(path, *, jsonl=False, contains=None):
    if not path.is_file():
        return
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as stream:
        for line_number, text in enumerate(stream if jsonl else (stream.read(),), 1):
            if not text.strip() or (contains is not None and contains not in text):
                continue
            try:
                parsed = json.loads(text)
                if not isinstance(parsed, dict):
                    raise ValueError("expected a JSON object")
            except ValueError as exc:
                print(f"{path}:{line_number}: {exc}", file=sys.stderr)
            else:
                yield parsed


def number(value):
    return value if type(value) in (float, int) and math.isfinite(value) else None


def load_1m(value):
    if isinstance(value, str):
        parts = value.split()
        try:
            value = float(parts[0]) if parts else None
        except ValueError:
            return None
    return number(value)


def episode_rows(path, meta, max_gap_ns):
    horizon = meta.get("horizon_stabilization") or {}
    source = horizon.get("source") or "unknown"
    timeout = TIMEOUT in str(meta.get("failure", ""))
    if not horizon.get("readback_diagnostics") and not timeout:
        return
    folder = path.parent
    pressure_file = next((p for p in variants(folder / "host_pressure.jsonl") if p.is_file()), None)
    samples = {}  # Episode-local monotonic clock; latest row for duplicate timestamps.
    legacy_load = None
    if pressure_file:
        for row in rows(pressure_file, jsonl=True):
            stamp = number(row.get("monotonic_ns"))
            load = load_1m(row.get("loadavg"))
            if stamp is not None and load is not None:
                samples[stamp] = load
                if number(row.get("px4_sim_time_boot_ms")) is not None:
                    legacy_load = load
    stamps = sorted(samples)
    has_preflight = False
    trace = next((p for p in variants(folder / "mavlink.jsonl") if p.is_file()), None)
    if trace is not None:
        for row in rows(trace, jsonl=True, contains=FAILURE_MESSAGE):
            if row.get("message_type") != FAILURE_MESSAGE:
                continue
            stage, reason = row.get("stage"), row.get("reason")
            if not isinstance(stage, str) or not isinstance(reason, str):
                continue
            has_preflight |= stage == "preflight"
            check = number(row.get("check_monotonic_ns"))
            index = bisect_right(stamps, check) - 1 if check is not None else -1
            load = (samples[stamps[index]]
                    if index >= 0 and check - stamps[index] <= max_gap_ns else None)
            yield stage, row.get("source") or source, reason, "host_pressure_prior", load
    if timeout and not has_preflight:
        # This is an episode-level proxy, not the load of an individual poll.
        yield "legacy_timeout", source, "unknown", "last_boot_stamped_host_pressure", legacy_load


def receipt_rows(path):
    for row in rows(path, jsonl=True):
        if row.get("accepted") is True:
            reason = "accepted"
        elif (TIMEOUT in str((row.get("errors"), row.get("round_errors")))
              or attempt_logged_timeout(path, row.get("attempt_id"))):
            reason = "legacy_timeout_unknown"
        else:
            reason = row.get("voided_reason") or "not_accepted_unspecified"
        bridge = (row.get("inputs") or {}).get("gimbal_bridge_stabilize")
        source = "bridge" if bridge is True else "host" if bridge is False else "unknown"
        yield "receipt", source, reason, "attempt_start", load_1m(row.get("start_load"))


def attempt_logged_timeout(receipt, attempt_id):
    if not isinstance(attempt_id, str):
        return False
    attempt = Path(attempt_id)
    if attempt.is_absolute() or len(attempt.parts) != 2 or ".." in attempt.parts:
        return False
    log = receipt.parent / "jobs" / attempt / "matrix.stdout.log"
    for path in variants(log):
        if path.is_file():
            opener = gzip.open if path.suffix == ".gz" else open
            with opener(path, "rt", encoding="utf-8", errors="replace") as stream:
                return any(TIMEOUT in line for line in stream)
    return False


def table(title, values):
    counts = Counter()
    loads = defaultdict(list)
    for *key, load in values:
        key = tuple(key)
        counts[key] += 1
        if load is not None:
            loads[key].append(load)
    print(f"\n### {title}\n")
    print("| Stage | Source | Reason | Load context | N | N with load |"
          " Load 1m min | median | max |")
    print("|---|---|---|---|---:|---:|---:|---:|---:|")
    for key, count in sorted(counts.items()):
        samples = loads[key]
        stats = ["n/a"] * 3
        if samples:
            stats = [f"{x:.2f}" for x in (min(samples), statistics.median(samples), max(samples))]
        cells = (*key, count, len(samples), *stats)
        print("| " + " | ".join(str(cell).replace("|", "\\|") for cell in cells) + " |")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("roots", nargs="*", type=Path, default=[Path("runs")],
                        help="run roots or episode.json/results.jsonl files (default: runs)")
    parser.add_argument("--max-load-gap-s", type=float, default=10.0,
                        help="maximum age of a previous host-pressure sample (default: 10)")
    args = parser.parse_args(argv)
    if number(args.max_load_gap_s) is None or args.max_load_gap_s < 0:
        parser.error("--max-load-gap-s must be finite and nonnegative")
    paths = {}
    for root in args.roots:
        if not root.exists():
            parser.error(f"input does not exist: {root}")
        if root.is_file():
            files = [root]
        else:
            files = os.walk(root, onerror=lambda exc: print(exc, file=sys.stderr))
            files = (Path(folder) / name for folder, _, names in files
                     for name in names if name in ("episode.json", "episode.json.gz",
                                                   "results.jsonl", "results.jsonl.gz"))
        for file in files:
            file = file.resolve()
            canonical = file.with_suffix("") if file.suffix == ".gz" else file
            if canonical not in paths or file == canonical:
                paths[canonical] = file

    episodes, receipts = [], []
    seen_legacy = set()
    for path in sorted(paths.values()):
        if path.name in ("episode.json", "episode.json.gz"):
            meta = next(rows(path), None)
            if meta is None:
                continue
            observations = list(episode_rows(path, meta, args.max_load_gap_s * 1e9))
            for row in observations:
                identity = meta.get("episode_id")
                if row[0] == "legacy_timeout" and identity:
                    if identity in seen_legacy:
                        continue
                    seen_legacy.add(identity)
                episodes.append(row)
        elif path.name in ("results.jsonl", "results.jsonl.gz"):
            receipts.extend(receipt_rows(path))
    print(f"Inputs: {len(paths)} unique paths; load match: previous episode sample within "
          f"{args.max_load_gap_s:g} s. No missing load is imputed.")
    table("Trace rejects and legacy episode timeouts", episodes)
    table("Attempt receipts (separate population; not individual readback checks)", receipts)
    return 0


if __name__ == "__main__":
    sys.exit(main())
