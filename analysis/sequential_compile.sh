#!/bin/bash
# Run repro{36,44} on each instrumented wasm in a directory, sequentially,
# in fresh processes (mimicking precompile_contract per deploy action).
# Sums per-compile times reported by each child, plus reports total wall time.
#
# Usage:
#   sequential_compile.sh <WT> <dir-of-instrumented-wasms> [REGALLOC]
#     WT=36 default (backtracking).  WT=44 with REGALLOC=single_pass typical.

set -euo pipefail

wt="${1:?WT}"
dir="${2:?dir}"
regalloc="${3:-backtracking}"

repro="$HOME/src6/wasmtime-inline-memory-usage/target/release/repro${wt}"
[ -x "$repro" ] || { echo "no repro for WT=$wt at $repro" >&2; exit 1; }

shopt -s nullglob
files=( "$dir"/*.wasm )
n="${#files[@]}"
[ "$n" -gt 0 ] || { echo "no .wasm files in $dir" >&2; exit 1; }

echo "wt=$wt regalloc=$regalloc files=$n dir=$dir"

sum_ms=0
t0=$(python3 -c 'import time; print(int(time.monotonic_ns()))')
for f in "${files[@]}"; do
  out=$(WASM="$f" INLINING=1 OPT_LEVEL=none REGALLOC="$regalloc" REPEATS=1 "$repro")
  # Match "took X.XXs" or "took X.XXms" or "took X.XXµs" / us.
  took=$(echo "$out" | grep -oE 'took [0-9.]+[a-zµu]+s?' | head -1)
  num=$(echo "$took" | sed -E 's/took ([0-9.]+).*/\1/')
  unit=$(echo "$took" | sed -E 's/took [0-9.]+(.*)/\1/')
  case "$unit" in
    s)        ms=$(python3 -c "print(int(round($num*1000)))");;
    ms)       ms=$(python3 -c "print(int(round($num)))");;
    µs|us)    ms=$(python3 -c "print(int(round($num/1000)))");;
    *)        echo "unparsed took unit: '$unit'"; exit 1;;
  esac
  sum_ms=$((sum_ms + ms))
  printf "  %-70s %s\n" "$(basename "$f")" "$took"
done
t1=$(python3 -c 'import time; print(int(time.monotonic_ns()))')
wall_ms=$(( (t1 - t0) / 1000000 ))

avg_ms=$((sum_ms / n))
echo
printf "compiles  : %d\n" "$n"
printf "sum  child took: %d ms (%.3fs)\n" "$sum_ms" "$(python3 -c "print($sum_ms/1000)")"
printf "wall full loop : %d ms (%.3fs)  [includes process startup x N]\n" "$wall_ms" "$(python3 -c "print($wall_ms/1000)")"
printf "avg / compile  : %d ms\n" "$avg_ms"
