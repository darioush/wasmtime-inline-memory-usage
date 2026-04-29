# wasmtime-inline-memory-usage — three-wasmtime-versions branch

Extends Jakob's original repro (https://github.com/jakmeier/wasmtime-inline-memory-usage)
to compare wasmtime 32, 36, and 44, with knobs for cranelift opt level, regalloc
algorithm, and wasmtime's compiler inlining toggle. Engine config mirrors
nearcore's production `WasmtimeVM` config in
`runtime/near-vm-runner/src/wasmtime_runner/mod.rs`.

## Setup

Get the input wasms (not checked in here):

```sh
# from upstream
curl -L -o defuse.wasm                https://github.com/jakmeier/wasmtime-inline-memory-usage/raw/main/defuse.wasm
curl -L -o defuse.instrumented.wasm   https://github.com/jakmeier/wasmtime-inline-memory-usage/raw/main/defuse.instrumented.wasm
```

Or regenerate `defuse.instrumented.wasm` from `defuse.wasm` using nearcore's
prepare logic (output is byte-identical to upstream):

```sh
cargo run --release --bin bench-instrument-wasm -p near-vm-runner -- defuse.wasm
```

(see `darioush/altgas-bench-instrument` branch on `darioush/nearcore` for the bin
plus the alt-gas instrumentation variant)

## Layout

- `bin32/` — wasmtime 32 (MSRV 1.84)
- `bin36/` — wasmtime 36 (MSRV 1.86, matches nearcore prod)
- `bin44/` — wasmtime 44 (MSRV 1.92, latest)
- `shared/main.rs` — single source file, gated via cargo features
- `run.sh` — picks bin by `WT` env var

Build with Rust 1.95 (any rust >= the highest MSRV will do):

```sh
cargo +1.95 build --release
```

## Knobs (env vars)

- `WASM=path` — input wasm
- `INLINING=0|1` — wasmtime cranelift inliner. Ignored on `WT=32` (no inliner).
- `OPT_LEVEL=none|speed|speed_and_size` — cranelift opt level
- `REGALLOC=backtracking|single_pass` — regalloc algo. `WT=36` only supports backtracking.
- `WT=32|36|44` — wasmtime version (selects which compiled bin to invoke)

## Examples

```sh
# default (matches nearcore prod): wt36, inliner=on, opt=none, backtracking
WASM=./defuse.instrumented.wasm INLINING=1 OPT_LEVEL=none REGALLOC=backtracking WT=36 ./run.sh

# best stack without Rust bump: wt32 + single_pass
WASM=./defuse.instrumented.wasm OPT_LEVEL=none REGALLOC=single_pass WT=32 ./run.sh
```
