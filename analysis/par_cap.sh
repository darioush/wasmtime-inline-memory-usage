#!/bin/bash
set -uo pipefail
dir="$1"; wt="$2"; regalloc="$3"; cap="$4"
repro="$HOME/src6/wasmtime-inline-memory-usage/target/release/repro${wt}"
shopt -s nullglob
files=( "$dir"/*.wasm )
total_ms=0
for ((i=0; i<${#files[@]}; i+=cap)); do
  chunk=( "${files[@]:i:cap}" )
  paths=$(IFS=,; echo "${chunk[*]}")
  out=$(WASMS="$paths" INLINING=1 OPT_LEVEL=none REGALLOC="$regalloc" "$repro" 2>/dev/null)
  wall=$(echo "$out" | grep -oE 'wall=[0-9.]+(s|ms)' | head -1 | sed 's/wall=//')
  num=$(echo "$wall" | sed -E 's/([0-9.]+).*/\1/')
  unit=$(echo "$wall" | sed -E 's/[0-9.]+(.*)/\1/')
  case "$unit" in
    s)  ms=$(python3 -c "print(int(round($num*1000)))") ;;
    ms) ms=$(python3 -c "print(int(round($num)))") ;;
  esac
  total_ms=$((total_ms + ms))
done
echo "$total_ms"
