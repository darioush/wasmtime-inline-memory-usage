#!/usr/bin/env python3
"""
Bench every contract in a directory through:
    A) wasmtime 36 + alt-gas instrumentation (no single_pass, only backtracking)
    B) wasmtime 44 + single_pass + alt-gas instrumentation

Both runs use the same alt-gas instrumented bytes (produced once per contract
via nearcore's `bench-instrument-wasm` bin). Production-equivalent engine
config (INLINING=true, OPT=none) — same defaults as run.sh.

Reports:
  - Top 10 by total wall time (time36 + time44)
  - Top 10 by (time36 + time44) / loading_gas

Deploy tx gas (mainnet, self-deploy = send + exec fee):
    receipt_overhead = 2 * 108_059_500_000                         # action_receipt_creation
    deploy_action    = 2 * 184_765_750_000 + 2 * 6_812_999 * raw   # action_deploy_contract[_per_byte]
    deploy_gas       = receipt_overhead + deploy_action
                     = 585_650_500_000 + 13_625_998 * raw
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

INSTRUMENT_BIN        = NEARCORE / "target/release/bench-instrument-wasm"
INSTRUMENT_BIN_MASTER = NEARCORE / "target/release/bench-instrument-wasm-master"
REPRO36               = REPRO    / "target/release/repro36"
REPRO44               = REPRO    / "target/release/repro44"

# Both send_sir/_not_sir/execution are equal for these; deploy charges send+exec → 2x.
RECEIPT_BASE_PER_FEE = 108_059_500_000     # action_receipt_creation, charged twice
DEPLOY_BASE_PER_FEE  = 184_765_750_000     # action_deploy_contract,  charged twice
DEPLOY_BYTES_PER_FEE = 6_812_999           # action_deploy_contract_per_byte, charged twice

# Parses lines like:
# [repro36] WASM=...  INLINING=true OPT=none ... took 2.85s, RSS 8MB -> 234MB (+226MB)
TIME_RE = re.compile(r"took ([0-9.]+)(s|ms|µs|us)")

def parse_duration(stdout: str) -> float:
    m = TIME_RE.search(stdout)
    if not m:
        raise RuntimeError(f"could not parse time from: {stdout!r}")
    val = float(m.group(1))
    unit = m.group(2)
    if unit == "ms":  return val / 1000.0
    if unit in ("us", "µs"): return val / 1_000_000.0
    return val

def run_one(bin_path: Path, wasm_path: Path, repeats: int) -> float:
    env = {
        **os.environ,
        "WASM": str(wasm_path),
        "INLINING": "1",
        "OPT_LEVEL": "none",
        "REPEATS": str(repeats),
    }
    if bin_path.name == "repro44":
        env["REGALLOC"] = "single_pass"
    else:
        env["REGALLOC"] = "backtracking"
    out = subprocess.run([str(bin_path)], capture_output=True, text=True,
                         env=env, check=True)
    return parse_duration(out.stdout)

def progress(i: int, total: int, start: float, label: str = "") -> None:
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

def fmt_gas_t(g: int) -> str:
    return f"{g/1e12:.3f} TGas"

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dir", help="directory of .wasm files")
    ap.add_argument("--limit", type=int, default=None,
                    help="process only first N contracts (smoke test)")
    ap.add_argument("--out", default="bench_all_results.csv",
                    help="output CSV path")
    ap.add_argument("--resume", action="store_true",
                    help="skip contracts already in --out")
    ap.add_argument("--repeats", type=int, default=3,
                    help="compiles per (contract,version); reports min (default 3)")
    ap.add_argument("--report-only", action="store_true",
                    help="skip measurement; just emit the report from --out CSV")
    args = ap.parse_args()

    if not args.report_only:
        for tool in (INSTRUMENT_BIN, INSTRUMENT_BIN_MASTER, REPRO36, REPRO44):
            if not tool.exists():
                sys.exit(f"missing binary: {tool}")

    wasms = sorted(Path(args.dir).glob("*.wasm"))
    if args.limit:
        wasms = wasms[: args.limit]

    if args.report_only:
        if not Path(args.out).exists():
            sys.exit(f"--report-only but {args.out} doesn't exist")
        # Skip the whole measurement loop; jump straight to reporting.
        # (Reporting code below reads args.out directly.)
        f_out = None  # sentinel; nothing to close
    else:
        done = set()
        if args.resume and Path(args.out).exists():
            with open(args.out) as f:
                for row in csv.DictReader(f):
                    done.add(row["name"])

        fields = ["name", "raw_size",
                  "instrumented_size", "instrumented_master_size",
                  "deploy_gas",
                  "time36_master_s", "time36_s", "time44_s",
                  "total_s"]
        if args.resume and Path(args.out).exists():
            f_out = open(args.out, "a", newline="")
            writer = csv.DictWriter(f_out, fieldnames=fields)
        else:
            f_out = open(args.out, "w", newline="")
            writer = csv.DictWriter(f_out, fieldnames=fields)
            writer.writeheader()

    if not args.report_only:
        tmpdir = Path(tempfile.mkdtemp(prefix="instrumented-"))
        try:
            start = time.time()
            for i, wasm in enumerate(wasms, 1):
                name = wasm.name
                progress(i, len(wasms), start, name)
                if name in done:
                    continue
                raw = wasm.stat().st_size
                inst        = tmpdir / f"{name}.altgas.wasm"
                inst_master = tmpdir / f"{name}.master.wasm"

                def instrument(bin_path: Path, out: Path) -> int:
                    cp = subprocess.run(
                        [str(bin_path), str(wasm), str(out)],
                        capture_output=True, check=True, text=True,
                    )
                    if not out.exists():
                        raise RuntimeError(
                            f"{bin_path.name} exited 0 but did not produce "
                            f"{out.name}; stderr={cp.stderr[-300:]!r}"
                        )
                    return out.stat().st_size

                try:
                    inst_master_size = instrument(INSTRUMENT_BIN_MASTER, inst_master)
                    inst_size = instrument(INSTRUMENT_BIN, inst)
                    t36_master = run_one(REPRO36, inst_master, args.repeats)
                    t36 = run_one(REPRO36, inst, args.repeats)
                    t44 = run_one(REPRO44, inst, args.repeats)
                except (subprocess.CalledProcessError, RuntimeError, OSError) as e:
                    sys.stderr.write(f"\n[skip] {name}: {e}\n")
                    writer.writerow({"name": name, "raw_size": raw,
                                     "instrumented_size": -1,
                                     "instrumented_master_size": -1,
                                     "deploy_gas": -1,
                                     "time36_master_s": -1,
                                     "time36_s": -1, "time44_s": -1, "total_s": -1})
                    f_out.flush()
                    continue
                finally:
                    inst.unlink(missing_ok=True)
                    inst_master.unlink(missing_ok=True)

                gas = (2 * RECEIPT_BASE_PER_FEE
                       + 2 * DEPLOY_BASE_PER_FEE
                       + 2 * DEPLOY_BYTES_PER_FEE * raw)
                writer.writerow({"name": name, "raw_size": raw,
                                 "instrumented_size": inst_size,
                                 "instrumented_master_size": inst_master_size,
                                 "deploy_gas": gas,
                                 "time36_master_s": f"{t36_master:.4f}",
                                 "time36_s": f"{t36:.4f}",
                                 "time44_s": f"{t44:.4f}",
                                 "total_s": f"{t36+t44:.4f}"})
                f_out.flush()
            progress(len(wasms), len(wasms), start, "done")
            sys.stderr.write("\n")
        finally:
            f_out.close()
            shutil.rmtree(tmpdir, ignore_errors=True)

    # Reports.
    # Build code_hash -> label map from accounts.jsonl + globals.jsonl (siblings of `dir`).
    base = Path(args.dir).parent
    accounts = defaultdict(list)
    globals_set = set()
    af = base / "accounts.jsonl"
    if af.exists():
        with open(af) as f:
            for line in f:
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                accounts[d["code_hash"]].append(d["account_id"])
    gf = base / "globals.jsonl"
    if gf.exists():
        with open(gf) as f:
            for line in f:
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                globals_set.add(d["code_hash"])

    def label_for(name: str) -> str:
        # name = "<hash>.wasm"
        h = name[:-5] if name.endswith(".wasm") else name
        names = accounts.get(h, [])
        is_global = h in globals_set
        tag = "[G]" if is_global else ""
        if not names:
            return tag if tag else "(unknown)"
        head = names[0]
        if len(names) > 1:
            head += f" +{len(names)-1}"
        return f"{tag} {head}".strip()

    rows = []
    with open(args.out) as f:
        for r in csv.DictReader(f):
            try:
                r["raw_size"] = int(r["raw_size"])
                r["instrumented_size"] = int(r["instrumented_size"])
                r["instrumented_master_size"] = int(r.get("instrumented_master_size", -1))
                r["deploy_gas"] = int(r["deploy_gas"])
                r["time36_master_s"] = float(r.get("time36_master_s", -1))
                r["time36_s"] = float(r["time36_s"])
                r["time44_s"] = float(r["time44_s"])
                r["total_s"] = float(r["total_s"])
            except (ValueError, KeyError):
                continue  # spurious header row from earlier append-without-resume bug
            if r["instrumented_size"] < 0:
                continue
            rows.append(r)

    def report(rows, key, title):
        print(f"\n=== {title} ===")
        print(f"{'account':<40}  {'raw_KB':>7}  {'inst_KB':>8}  {'instM_KB':>9}  {'TGas':>6}  "
              f"{'t36M':>7}  {'t36':>7}  {'t44':>7}  "
              f"{'ms36M/TG':>9}  {'ms36/TG':>9}  {'ms44/TG':>9}")
        for r in sorted(rows, key=key, reverse=True)[:10]:
            tgas = r["deploy_gas"] / 1e12
            r36m = (r["time36_master_s"] * 1000) / tgas if r["time36_master_s"] >= 0 else 0.0
            r36 = (r["time36_s"] * 1000) / tgas
            r44 = (r["time44_s"] * 1000) / tgas
            label = label_for(r["name"])[:40]
            instM = r["instrumented_master_size"] / 1024 if r["instrumented_master_size"] >= 0 else 0
            print(f"{label:<40}  {r['raw_size']/1024:>7.0f}  "
                  f"{r['instrumented_size']/1024:>8.0f}  "
                  f"{instM:>9.0f}  "
                  f"{tgas:>5.1f}T  "
                  f"{r['time36_master_s']:>6.3f}s  {r['time36_s']:>6.3f}s  "
                  f"{r['time44_s']:>6.3f}s  "
                  f"{r36m:>9.2f}  {r36:>9.2f}  {r44:>9.2f}")

    def quantile(xs, q):
        if not xs:
            return 0.0
        s = sorted(xs)
        i = max(0, min(len(s) - 1, int(round(q * (len(s) - 1)))))
        return s[i]

    def summary(label, xs, fmt):
        n = len(xs)
        if n == 0:
            print(f"{label:<28} (no data)")
            return
        mean = sum(xs) / n
        print(f"{label:<28}  n={n}  mean={fmt(mean)}  p50={fmt(quantile(xs,0.5))}  "
              f"p90={fmt(quantile(xs,0.9))}  p99={fmt(quantile(xs,0.99))}  "
              f"max={fmt(max(xs))}")

    print(f"\n=== Summary ({len(rows)} contracts) ===")
    summary("raw size (KB)",          [r["raw_size"]/1024 for r in rows],          lambda x: f"{x:,.0f}")
    summary("instrumented alt (KB)",  [r["instrumented_size"]/1024 for r in rows], lambda x: f"{x:,.0f}")
    have_master = [r for r in rows if r["instrumented_master_size"] >= 0]
    if have_master:
        summary("instrumented master(KB)", [r["instrumented_master_size"]/1024 for r in have_master], lambda x: f"{x:,.0f}")
    summary("alt / raw ratio",        [r["instrumented_size"]/r["raw_size"] for r in rows], lambda x: f"{x:.2f}x")
    summary("deploy gas (TGas)",      [r["deploy_gas"]/1e12 for r in rows],        lambda x: f"{x:.1f}")
    if have_master:
        summary("t36_master (s)",     [r["time36_master_s"] for r in have_master], lambda x: f"{x:.3f}")
    summary("t36 (s)",                [r["time36_s"] for r in rows],               lambda x: f"{x:.3f}")
    summary("t44 (s)",                [r["time44_s"] for r in rows],               lambda x: f"{x:.3f}")
    if have_master:
        summary("ms/TGas (t36_master)", [(r["time36_master_s"]*1000)/(r["deploy_gas"]/1e12) for r in have_master], lambda x: f"{x:.2f}")
    summary("ms/TGas (t36)",          [(r["time36_s"]*1000)/(r["deploy_gas"]/1e12) for r in rows], lambda x: f"{x:.2f}")
    summary("ms/TGas (t44)",          [(r["time44_s"]*1000)/(r["deploy_gas"]/1e12) for r in rows], lambda x: f"{x:.2f}")

    if have_master:
        report(have_master, lambda r: r["time36_master_s"], "Top 10 by t36_master (wt36 + master inline-gas)")
        report(have_master, lambda r: r["time36_master_s"] / r["deploy_gas"],
               "Top 10 by t36_master / deploy gas (worst undercharged, wt36+master)")
    report(rows, lambda r: r["time36_s"], "Top 10 by t36 (wt36 + alt-gas)")
    report(rows, lambda r: r["time44_s"], "Top 10 by t44 (wt44 + single_pass + alt-gas)")
    report(rows, lambda r: r["time36_s"] / r["deploy_gas"],
           "Top 10 by t36 / deploy gas (worst undercharged on wt36)")
    report(rows, lambda r: r["time44_s"] / r["deploy_gas"],
           "Top 10 by t44 / deploy gas (worst undercharged on wt44)")

    # "Stuffed receipt" attack: pack same contract up to 10x into a 4 MiB receipt.
    MAX_RECEIPT = 4_194_304
    STUFF_CAP = 10
    for r in rows:
        r["n_stuffed"] = max(1, min(STUFF_CAP, MAX_RECEIPT // max(1, r["raw_size"])))
        r["stuffed_t36"] = r["n_stuffed"] * r["time36_s"]
        r["stuffed_t44"] = r["n_stuffed"] * r["time44_s"]

    def stuffed_report(rows, key, title):
        print(f"\n=== {title} ===")
        print(f"{'account':<40}  {'raw_KB':>7}  {'inst_KB':>8}  {'n':>3}  "
              f"{'t36':>7}  {'stuff_t36':>10}  {'t44':>7}  {'stuff_t44':>10}")
        for r in sorted(rows, key=key, reverse=True)[:10]:
            label = label_for(r["name"])[:40]
            print(f"{label:<40}  {r['raw_size']/1024:>7.0f}  "
                  f"{r['instrumented_size']/1024:>8.0f}  "
                  f"{r['n_stuffed']:>3}  "
                  f"{r['time36_s']:>6.3f}s  {r['stuffed_t36']:>9.3f}s  "
                  f"{r['time44_s']:>6.3f}s  {r['stuffed_t44']:>9.3f}s")

    stuffed_report(rows, lambda r: r["stuffed_t36"],
                   f"Worst stuffed (wt36): up to {STUFF_CAP}x same contract in 4 MiB receipt")
    stuffed_report(rows, lambda r: r["stuffed_t44"],
                   f"Worst stuffed (wt44): up to {STUFF_CAP}x same contract in 4 MiB receipt")

    print(f"\n{len(rows)} contracts succeeded; results in {args.out}")

if __name__ == "__main__":
    main()
