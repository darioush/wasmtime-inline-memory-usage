#!/bin/bash
set -uo pipefail
dir="$1"; wt="$2"; regalloc="$3"
repro="$HOME/src6/wasmtime-inline-memory-usage/target/release/repro${wt}"
shopt -s nullglob
files=( "$dir"/*.wasm )
paths=$(printf "%s," "${files[@]}" | sed 's/,$//')
out=$(WASMS="$paths" INLINING=1 OPT_LEVEL=none REGALLOC="$regalloc" "$repro" 2>/dev/null)
wall=$(echo "$out" | grep -oE 'wall=[0-9.]+(s|ms)' | head -1)
maxt=$(echo "$out" | grep -oE 'max_thread=[0-9.]+(s|ms)' | head -1)
sumt=$(echo "$out" | grep -oE 'sum_thread=[0-9.]+(s|ms)' | head -1)
rss=$(echo "$out" | grep -oE '> *[0-9]+MB' | grep -oE '[0-9]+' | head -1)
cwasm=$(echo "$out" | grep -oE 'cwasm_total=[0-9]+B' | head -1)
echo "n=${#files[@]} $wall $maxt $sumt peak_rss_MB=$rss $cwasm"
