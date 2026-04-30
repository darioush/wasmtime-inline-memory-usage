#!/usr/bin/env python3
"""
Take the top 100 contracts from each of the 6 ranking tables in an existing
bench_all CSV, uniquify, then re-measure them with high --repeats into a fresh
CSV. Does not touch the original CSV.

Same engine config / instrumentation / gas formula as bench_all.py.
"""
import argparse
import csv
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path

NEARCORE = Path.home() / "src6/nearcore"
REPRO    = Path.home() / "src6/wasmtime-inline-memory-usage"

INSTRUMENT_BIN = NEARCORE / "target/release/bench-instrument-wasm"
REPRO36        = REPRO    / "target/release/repro36"
REPRO44        = REPRO    / "target/release/repro44"

RECEIPT_BASE_PER_FEE = 108_059_500_000
DEPLOY_BASE_PER_FEE  = 184_765_750_000
DEPLOY_BYTES_PER_FEE = 6_812_999

MAX_RECEIPT = 4_194_304
STUFF_CAP   = 10
TOP_N       = 100

TIME_RE = re.compile(r"took ([0-9.]+)(s|ms|µs|us)")

def parse_duration(stdout: str) -> float:
    m = TIME_RE.search(stdout)
    if not m: raise RuntimeError(f"no time in: {stdout!r}")
    val, u = float(m.group(1)), m.group(2)
    if u == "ms": return val / 1e3
    if u in ("us", "µs"): return val / 1e6
    return val

def run_one(bin_path: Path, wasm: Path, repeats: int) -> float:
    env = {**os.environ, "WASM": str(wasm), "INLINING": "1",
           "OPT_LEVEL": "none", "REPEATS": str(repeats)}
    env["REGALLOC"] = "single_pass" if bin_path.name == "repro44" else "backtracking"
    out = subprocess.run([str(bin_path)], capture_output=True, text=True,
                         env=env, check=True)
    return parse_duration(out.stdout)

def progress(i, total, start, label=""):
    elapsed = time.time() - start
    rate = i / elapsed if elapsed > 0 else 0
    eta = (total - i) / rate if rate > 0 else 0
    bar_w = 30
    filled = int(bar_w * i / total) if total else bar_w
    bar = "#" * filled + "-" * (bar_w - filled)
    sys.stderr.write(
        f"\r[{bar}] {i}/{total}  {rate:.2f}/s  eta {eta/60:.1f}m  {label[:40]:<40}"
    )
    sys.stderr.flush()

def load_rows(path: Path):
    rows = []
    with open(path) as f:
        for r in csv.DictReader(f):
            try:
                r["raw_size"]          = int(r["raw_size"])
                r["instrumented_size"] = int(r["instrumented_size"])
                r["deploy_gas"]        = int(r["deploy_gas"])
                r["time36_s"]          = float(r["time36_s"])
                r["time44_s"]          = float(r["time44_s"])
                r["total_s"]           = float(r["total_s"])
            except (ValueError, KeyError):
                continue
            if r["instrumented_size"] < 0:
                continue
            rows.append(r)
    return rows

def select_union(rows, top_n: int) -> list:
    """Return list of contract names (preserving CSV order) appearing in any of
    the 6 top-N rankings."""
    keep = set()
    keys = [
        ("time36_s",                                  False),
        ("time44_s",                                  False),
        ("t36_per_gas",                               False),
        ("t44_per_gas",                               False),
        ("stuffed_t36",                               False),
        ("stuffed_t44",                               False),
    ]
    for r in rows:
        n = max(1, min(STUFF_CAP, MAX_RECEIPT // max(1, r["raw_size"])))
        r["t36_per_gas"]  = r["time36_s"] / r["deploy_gas"]
        r["t44_per_gas"]  = r["time44_s"] / r["deploy_gas"]
        r["stuffed_t36"]  = n * r["time36_s"]
        r["stuffed_t44"]  = n * r["time44_s"]
    for key, _rev in keys:
        for r in sorted(rows, key=lambda r: r[key], reverse=True)[:top_n]:
            keep.add(r["name"])
    # Preserve original-CSV order for stable iteration.
    return [r["name"] for r in rows if r["name"] in keep]

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dir", help="directory of .wasm files")
    ap.add_argument("--in", dest="in_csv", required=True,
                    help="existing bench_all CSV to take top-100 from")
    ap.add_argument("--out", required=True, help="new CSV path")
    ap.add_argument("--repeats", type=int, default=5)
    ap.add_argument("--top", type=int, default=TOP_N)
    ap.add_argument("--resume", action="store_true",
                    help="skip contracts already in --out")
    args = ap.parse_args()

    for tool in (INSTRUMENT_BIN, REPRO36, REPRO44):
        if not tool.exists():
            sys.exit(f"missing binary: {tool}")

    rows = load_rows(Path(args.in_csv))
    sys.stderr.write(f"loaded {len(rows)} rows from {args.in_csv}\n")

    targets = select_union(rows, args.top)
    sys.stderr.write(f"selected {len(targets)} unique contracts "
                     f"(top {args.top} from each of 6 rankings)\n")

    fields = ["name", "raw_size", "instrumented_size", "deploy_gas",
              "time36_s", "time44_s", "total_s"]
    done = set()
    if args.resume and Path(args.out).exists():
        with open(args.out) as f:
            for r in csv.DictReader(f):
                done.add(r["name"])
        f_out = open(args.out, "a", newline="")
        writer = csv.DictWriter(f_out, fieldnames=fields)
    else:
        f_out = open(args.out, "w", newline="")
        writer = csv.DictWriter(f_out, fieldnames=fields)
        writer.writeheader()

    src_dir = Path(args.dir)
    tmpdir = Path(tempfile.mkdtemp(prefix="instrumented-"))
    try:
        start = time.time()
        for i, name in enumerate(targets, 1):
            progress(i, len(targets), start, name)
            if name in done:
                continue
            wasm = src_dir / name
            if not wasm.exists():
                continue
            raw = wasm.stat().st_size
            inst = tmpdir / f"{name}.instrumented.wasm"
            try:
                subprocess.run([str(INSTRUMENT_BIN), str(wasm), str(inst)],
                               capture_output=True, check=True, text=True)
                inst_size = inst.stat().st_size
                t36 = run_one(REPRO36, inst, args.repeats)
                t44 = run_one(REPRO44, inst, args.repeats)
            except (subprocess.CalledProcessError, RuntimeError):
                writer.writerow({"name": name, "raw_size": raw,
                                 "instrumented_size": -1, "deploy_gas": -1,
                                 "time36_s": -1, "time44_s": -1, "total_s": -1})
                f_out.flush()
                continue
            finally:
                inst.unlink(missing_ok=True)

            gas = (2 * RECEIPT_BASE_PER_FEE
                   + 2 * DEPLOY_BASE_PER_FEE
                   + 2 * DEPLOY_BYTES_PER_FEE * raw)
            writer.writerow({"name": name, "raw_size": raw,
                             "instrumented_size": inst_size,
                             "deploy_gas": gas,
                             "time36_s": f"{t36:.4f}",
                             "time44_s": f"{t44:.4f}",
                             "total_s": f"{t36+t44:.4f}"})
            f_out.flush()
        progress(len(targets), len(targets), start, "done")
        sys.stderr.write("\n")
    finally:
        f_out.close()
        shutil.rmtree(tmpdir, ignore_errors=True)

    sys.stderr.write(f"\nstabilized CSV at {args.out}\n"
                     f"point bench_all.py --resume at it to emit the report tables.\n")

if __name__ == "__main__":
    main()
