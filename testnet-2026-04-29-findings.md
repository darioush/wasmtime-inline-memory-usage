# Testnet 2026-04-29: Compile-time and structural-metric scan

Scan of every unique wasm deployed to NEAR testnet at block height
247,993,407 (snapshot dated 2026-04-29). Goal: confirm proposed protocol
caps don't break real contracts, and characterize current compile-time
distribution under the post-altgas pipeline.

## TL;DR

- **77,425 unique wasms scanned** across 8 GCP c2-standard-16 VMs
  (~80 min wall, ~$9 total cost, results aggregated to
  `gs://nearone-contract-dumps/testnet-2026-04-29-bench/aggregated_results.csv`,
  also at `./testnet_2026-04-29_results.csv`).
- **98.81% pass `prepare_contract`** under both master and alt-gas pipelines
  with identical accept/reject sets.
- **Worst single-deploy compile** = 3.08 s under master gas, 1.20 s under
  alt-gas (monty-vm.testnet, 3.2 MB raw). Comfortably under the 5 s
  threshold from the call_indirect-storm writeup.
- **Proposed caps survive contact with reality**:
  - `max_call_indirect_per_function = 256`: **1 false positive** in 77,425
    contracts (poised-sun.testnet, 330 cind/fn).
  - `max_call_indirect_per_contract = 5,000`: 0 false positives, 3.6× margin
    from the worst real contract.
  - `max_operand_depth_per_function = 1,024`: 0 false positives,
    **12.8× margin** from the worst real contract (max = 80).

## Method

### Corpus

`gs://nearone-contract-dumps/testnet-2026-04-29/`:
- `accounts.jsonl` — 439,923 account→hash records
- `globals.jsonl` — 1,710 global-contract refs
- `wasm/<base58_code_hash>.wasm` — 77,425 unique wasm blobs (35.5 GiB)

### Pipeline (per contract)

1. **Structural scan** (Python, raw wasm) — 25 columns: section counts,
   per-fn maxima for body size, locals, params, blocks, call_indirects,
   plus block-nesting depth.
2. **Master-gas instrumentation** via `bench-instrument-wasm` from
   `~/src5/nearcore` (branch `darioush/bench-instr-master`) — produces
   `master_inst_size`, `master_status`.
3. **Alt-gas instrumentation** via `bench-instrument-wasm` from
   `~/src6/nearcore` (branch `darioush/altgas-compile-bench`) — produces
   `altgas_inst_size`, `altgas_status`.
4. **Operand stack analysis** (finite_wasm 0.6.0) — once per contract,
   gas-mode-independent. Two passes:
   - bytes (matches existing `max_stack_height = 262_144` cap)
   - depth-in-values (matches the proposed 1024 cap from the
     wasmtime_chains.rs PoC in nearcore-private commit 16cea426f3).
5. **wt36+BT compile** (REPEATS=2, OPT=none, INLINING=on) on each
   instrumented blob — produces `*_compile_s`, `*_cwasm_bytes`,
   `*_peak_rss_mb`. wt36 = wasmtime 36 (matches nearcore prod);
   BT = backtracking regalloc.

### Fleet

8 × `c2-standard-16` (16 vCPU, 64 GB RAM, 200 GB pd-ssd) in
`us-central1-a`, project `nearone-protocol`. Per-VM parallelism j=6
(peak compile RSS ~3 GB, 6×3 = 18 GB headroom on 64 GB). Round-robin
shard split → 9678/9679 wasms per VM. Wall time per VM ≈ 80 min;
fleet wall time ≈ 80 min (limited by the slowest VM).

Heartbeat JSON pushed to GCS every 30 s, results CSV pushed every 5 min.
Fleet aggregator + per-VM progress bar scripts at
`gs://nearone-contract-dumps/testnet-2026-04-29-bench/scripts/`.

## Acceptance rate (master == alt-gas, all 77,425 contracts)

| status | count | pct |
|---|---:|---:|
| OK | 76,503 | 98.81% |
| REJECTED:Instantiate | 571 | 0.74% |
| REJECTED:Deserialization | 306 | 0.40% |
| REJECTED:FunctionBodyTooLarge | 28 | 0.04% |
| REJECTED:TooManyTableElements | 9 | 0.01% |
| REJECTED:Memory | 7 | 0.01% |
| REJECTED:TooManyBlocksPerFunction | 1 | 0.00% |

`Instantiate` = "imports something not from `env`" (WASI builds, etc.) or
imports a host table/global. These are testnet leftovers that could never
have run on mainnet. Notably:

- **Alt-gas does not unlock any new contract that master rejects, and
  vice versa.** The 0.04%-0.01% rejections in the size-related buckets
  (FunctionBodyTooLarge, etc.) are validation-layer rejections that
  happen before gas-instrumentation expansion, so the gas mode doesn't
  affect them.

## Cap analysis vs. real contracts

p99 / p999 / max across the 77,425-contract corpus, against the cap that
would catch each:

| metric | p50 | p99 | p999 | max | cap | over | margin |
|---|---:|---:|---:|---:|---:|---:|---:|
| `raw_size` | 304 KB | 2.3 MB | 3.9 MB | 4.19 MB | 4.19 MB | 0 | – |
| `n_module_funcs` | 770 | 3,467 | 5,386 | 6,938 | 10,000 | 0 | 1.4× |
| `max_function_body_size` | 6.7 KB | 38 KB | 79 KB | (600 KB)\* | 192 KB | 28\* | – |
| `total_locals` | 1,739 | 69,790 | 175,272 | (uleb-overflow)\* | 1M | 1\* | – |
| `max_blocks_per_function` | 148 | 638 | 1,022 | (200,000)\* | 5,000 | 2\* | – |
| `max_blocks_per_contract` | 3,494 | 14,258 | 20,446 | 26,871 | 50,000 | 0 | 1.9× |
| `max_params_per_function` | 10 | 19 | 29 | 45 | PR-15611 = 64 | 0 | 1.4× |
| `total_params` | 1,812 | 8,146 | 11,978 | 15,914 | PR-15611 = 50k | 0 | 3.1× |
| `max_call_indirects_per_function` | 8 | 41 | 44 | **330** | proposed = 256 | **1** | 0.78× |
| `total_call_indirects` | 103 | 443 | 1,029 | 1,388 | proposed = 5,000 | 0 | 3.6× |
| **`max_operand_depth_per_function`** | 11 | 22 | 32 | **80** | proposed = 1,024 | **0** | **12.8×** |
| `master_inst_size` | 861 KB | 4.1 MB | 6.0 MB | 9.7 MB | 16 MB | 0 | 1.7× |
| `altgas_inst_size` | 426 KB | 2.2 MB | 3.3 MB | 5.0 MB | 16 MB | 0 | 3.3× |

\* Entries marked over-cap are validation-rejected contracts. The Python
scanner runs against raw bytes regardless of validation outcome, so it
sees the over-cap shape, but `prepare_contract` correctly rejects them
before gas instrumentation. They don't represent active mainnet/testnet
risk — just artifacts of the scan running before validation.

## Single over-cap accepted contract

`5rMuiujiqxT5KesVYS2V4awybiSrJPm9ZAMZ9e4ac9tp` = **poised-sun.testnet**
(s4.v3, 1.18 MB raw, OK status):

- `max_call_indirects_per_function = 330` (over the proposed 256 cap)
- `total_call_indirects = 917` (well under the proposed 5,000 cap)
- master compile = 1.33 s, altgas compile = 0.50 s

If the 256/fn cap is adopted, this single testnet account would need to
restructure its hot dispatch loop to split into multiple functions.
**0 mainnet contracts had cind/fn > 64**, so the 4× margin proposed in
the writeup is correctly sized for mainnet — the testnet outlier is a
test-only construction.

## Worst single-deploy compile time

Backtracking regalloc, OPT=none, REPEATS=2, on c2-standard-16 (x86_64).
Multiply by ~0.43 to get equivalent Mac M-series time.

| | master+BT | altgas+BT |
|---|---:|---:|
| p50 | 0.169 s | 0.105 s |
| p90 | 0.405 s | 0.241 s |
| p99 | 0.735 s | 0.448 s |
| p999 | 1.220 s | 0.663 s |
| **max** | **3.08 s** | **1.20 s** |

The worst contract is `monty-vm.testnet` (`qjkgicy…`), 3.21 MB raw,
9.69 MB master-instrumented. Likely a JS engine or similar large
runtime. Not adversarial in shape — just big.

### Top 10 by master compile time

| # | account | raw | m_inst | a_inst | m_cwasm | a_cwasm | m_s | a_s |
|---:|---|---:|---:|---:|---:|---:|---:|---:|
| 1 | monty-vm.testnet | 3,212,849 | 9,686,404 | 5,042,354 | 24,454,352 | 13,893,992 | 3.08 | 1.20 |
| 2 | 3747-dev-electron-contract.utsavjn.testnet | 657,640 | 2,679,104 | 1,222,895 | 7,409,336 | 4,119,792 | 2.01 | 0.63 |
| 3 | dev-1643924468635-62322403693144 | 1,673,606 | 4,993,795 | 2,754,408 | 10,941,784 | 6,409,160 | 1.91 | 0.69 |
| 4 | mpc-contract-gilcu3-test-f1ceaa5… | 1,441,279 | 5,729,886 | 2,648,860 | 15,250,464 | 8,351,848 | 1.90 | 0.58 |
| 5 | v7.nearibc.testnet | 1,564,785 | 6,116,371 | 2,967,315 | 15,772,456 | 9,080,328 | 1.88 | 0.71 |
| 6 | 6584-dev-electron-contract.utsavjn.testnet | 589,749 | 2,408,517 | 1,100,611 | 6,666,280 | 3,712,672 | 1.86 | 0.50 |
| 7 | (no account record) | 1,158,435 | 3,791,245 | 1,943,912 | 9,595,624 | 5,522,688 | 1.84 | 0.61 |
| 8 | dev-1659334891758-63195167081339 | 2,039,395 | 6,034,004 | 3,347,778 | 13,054,064 | 7,632,576 | 1.83 | 0.69 |
| 9 | mpc-contract-mb27alice2-e313c1ed… | 1,399,360 | 5,567,416 | 2,573,882 | 14,814,256 | 8,124,488 | 1.83 | 0.73 |
| 10 | 2025-10-20_14-22-01_dew_finance.testnet | 1,452,721 | 5,997,930 | 2,784,386 | 15,835,472 | 8,665,632 | 1.78 | 0.51 |

Master vs alt-gas:
- `inst_size` master/alt-gas ratio ≈ 1.9–2.4× (matches the writeup's
  ~7× vs ~2.6× expansion factors over raw, ratio ≈ 2.2-2.7×).
- `cwasm_size` master/alt-gas ratio ≈ 1.7–1.9×.
- `compile_s` master/alt-gas ratio ≈ 2.5–3.7×.

The compile-time speed-up under alt-gas is larger than the size shrink
because cranelift's backtracking regalloc cost is super-linear in
function body length — fewer instrumented bytes = disproportionately
faster compile.

## Operand-depth metric (proposed cap = 1024)

Computed via `finite_wasm-6::max_stack` analysis with a unit-size config
(`size_of_value() = 1` for every valtype). Distribution across all
77,425 contracts:

| | depth |
|---|---:|
| p50 | 11 |
| p90 | 14 |
| p99 | 22 |
| p999 | 32 |
| **max** | **80** |

Top contracts by operand depth:
- 80: `lalalqaz123.testnet`
- 70: `dev-1645992176525-63153604356182`
- 48: 6 contracts tied

The proposed 1024 cap leaves a **12.8× margin** to the worst real
contract. Adopting it would not affect any current testnet (or, by
extrapolation, mainnet) contract.

Note: finite_wasm's `visit_call_indirect` does not pop the i32
table-index from its model stack (only the type's params), which inflates
operand-depth measurements on adversarials chaining `call_indirect` with
no intervening block boundary. The 1024 cap is checked against this
inflated number — that's intentional, since it matches what nearcore's
pipeline actually checks. Real-world contracts use blocks/loops that
absorb the imbalance at frame boundaries, so the inflation doesn't
compound.

## Cost / RSS pressure

Per-deploy peak RSS during master+BT compile (worth tracking because the
validator's contract cache and per-deploy peak combine):

| | master | altgas |
|---|---:|---:|
| p50 | 183 MB | 97 MB |
| p99 | 624 MB | 294 MB |
| max | 2,134 MB | 929 MB |

The 2.1 GB master peak is monty-vm.testnet again. Within the
validator's typical RAM budget, but worth keeping an eye on if anyone
deploys a similarly-sized contract on mainnet.

## Conclusion

1. **The proposed `max_call_indirect_per_function = 256` cap is
   correctly sized.** Mainnet has 0 violators (max = 64), testnet has 1
   violator (poised-sun.testnet, max = 330). The single testnet
   violator is acceptable as a false positive.
2. **The proposed `max_operand_depth_per_function = 1024` cap has very
   wide margin.** Worst real contract (testnet) is at depth 80 — 12.8×
   from the cap. Mainnet is even further.
3. **Alt-gas is safe to merge.** It does not unlock any contract shape
   that master rejects. It dramatically reduces compile time and
   memory pressure for normal contracts (2-3× faster, 1.7-2× lower
   peak RSS) without expanding the attack surface.
4. **Worst real testnet contract compiles in ~3 s under master, ~1 s
   under alt-gas** (on x86 GCP, ~2.3× equivalent Mac time). No
   adversarial single-deploy CPU exhaustion vector exists in the
   testnet corpus today.

## Files

- `gs://nearone-contract-dumps/testnet-2026-04-29-bench/aggregated_results.csv`
  — 77,425 rows × 36 cols
- `gs://nearone-contract-dumps/testnet-2026-04-29-bench/results/darioush-cmp-{0..7}.csv`
  — per-VM CSVs (pre-aggregation)
- `gs://nearone-contract-dumps/testnet-2026-04-29-bench/scripts/`
  — bootstrap.sh, fast_bootstrap.sh, driver.sh, heartbeat.sh,
    process_one.sh, scan_one.py, start.sh, fix_hb.sh, farm_progress.sh,
    fleet_monitor.sh, summarize.py
- `~/src6/wasmtime-inline-memory-usage/testnet_2026-04-29_results.csv`
  — local copy of the aggregated CSV
- `~/src6/wasmtime-inline-memory-usage/analysis/scan_all_metrics.py`
  — Python scanner (47 cols, used pre-fleet for sanity validation
  against mainnet)

## Reproducibility

To re-run the analysis on a different snapshot:

1. Update the bucket path in `scripts/driver.sh`, `bootstrap.sh`,
   `fast_bootstrap.sh` to the new snapshot prefix.
2. Re-list and re-shard:
   ```sh
   gsutil ls gs://nearone-contract-dumps/<snapshot>/wasm/ > all.txt
   python3 -c "lines=sorted(open('all.txt').read().splitlines());
   [open(f'shard_{i}.txt','w').write('\n'.join(lines[i::8])+'\n') for i in range(8)]"
   gsutil -m cp shard_*.txt gs://.../shards/
   ```
3. Push branch updates to the `darioush/altgas-compile-bench` and
   `darioush/bench-instr-master` branches if anything in the prepare
   pipeline changed.
4. Provision: `gcloud compute instances create darioush-cmp-{0..7}
   --machine-type=c2-standard-16 --scopes=cloud-platform ...`.
5. Bootstrap one VM with `bootstrap.sh` (builds + uploads
   `binaries.tar.gz` to the stage prefix), then fan out to the other
   seven with `fast_bootstrap.sh + start.sh <shard_idx>`.
6. Watch with `bash farm_progress.sh` until done.
7. Aggregate with the steps in this doc and run `summarize.py`.

Total runtime ≈ 80 min, total cost ≈ $9 at c2-standard-16 list price.
