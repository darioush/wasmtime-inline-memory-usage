#!/bin/bash
# For each (variant_dir, wt, regalloc) measure: sum compile time, peak RSS
# of any single child, and report cwasm of last child.
set -uo pipefail
dir="$1"; wt="$2"; regalloc="$3"
repro="$HOME/src6/wasmtime-inline-memory-usage/target/release/repro${wt}"
shopt -s nullglob
files=( "$dir"/*.wasm )
n=${#files[@]}
sum_ms=0; peak_rss=0; last_cwasm=0
for f in "${files[@]}"; do
  out=$(WASM="$f" INLINING=1 OPT_LEVEL=none REGALLOC="$regalloc" REPEATS=1 "$repro" 2>/dev/null)
  took=$(echo "$out" | grep -oE 'took [0-9.]+(s|ms)' | head -1)
  num=$(echo "$took" | sed -E 's/took ([0-9.]+).*/\1/')
  unit=$(echo "$took" | sed -E 's/took [0-9.]+(.*)/\1/')
  case "$unit" in
    s)  ms=$(python3 -c "print(int(round($num*1000)))") ;;
    ms) ms=$(python3 -c "print(int(round($num)))") ;;
  esac
  sum_ms=$((sum_ms + ms))
  rss=$(echo "$out" | grep -oE '> *[0-9]+MB' | grep -oE '[0-9]+' | head -1)
  [ "$rss" -gt "$peak_rss" ] && peak_rss=$rss
  last_cwasm=$(echo "$out" | grep -oE 'cwasm=[0-9]+B' | head -1 | grep -oE '[0-9]+')
done
printf "n=%d sum_ms=%d peak_rss_MB=%d cwasm=%d\n" "$n" "$sum_ms" "$peak_rss" "$last_cwasm"
