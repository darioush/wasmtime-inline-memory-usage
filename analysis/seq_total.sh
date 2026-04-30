#!/bin/bash
set -uo pipefail
dir="$1"; wt="$2"; regalloc="$3"
repro="$HOME/src6/wasmtime-inline-memory-usage/target/release/repro${wt}"
shopt -s nullglob
files=( "$dir"/*.wasm )
total_ms=0
for f in "${files[@]}"; do
  out=$(WASM="$f" INLINING=1 OPT_LEVEL=none REGALLOC="$regalloc" REPEATS=1 "$repro" 2>/dev/null)
  took=$(echo "$out" | grep -oE 'took [0-9.]+(s|ms)' | head -1)
  num=$(echo "$took" | sed -E 's/took ([0-9.]+).*/\1/')
  unit=$(echo "$took" | sed -E 's/took [0-9.]+(.*)/\1/')
  case "$unit" in
    s)  ms=$(python3 -c "print(int(round($num*1000)))") ;;
    ms) ms=$(python3 -c "print(int(round($num)))") ;;
  esac
  total_ms=$((total_ms + ms))
done
echo "$total_ms"
