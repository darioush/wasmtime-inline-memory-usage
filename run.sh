#!/bin/bash
# Picks bin by WT env var. Default = 36 (matches nearcore prod).
#   WT=32  -> wasmtime 32 (MSRV 1.84, has SinglePass)   no Rust bump for nearcore
#   WT=36  -> wasmtime 36 (MSRV 1.86, nearcore prod)    no SinglePass support
#   WT=44  -> wasmtime 44 (MSRV 1.92, newest)           latest reference
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
wt="${WT:-36}"
bin="$DIR/target/release/repro${wt}"
[ -x "$bin" ] || { echo "no bin for WT=$wt at $bin" >&2; exit 1; }
exec "$bin"
