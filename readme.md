Reproduce test results by running:

```bash
INLINING=0 WASM=./defuse.wasm cargo +1.95 run --release >> results.txt
INLINING=0 WASM=./defuse.instrumented.wasm cargo +1.95 run --release >> results.txt
INLINING=1 WASM=./defuse.wasm cargo +1.95 run --release >> results.txt
INLINING=1 WASM=./defuse.instrumented.wasm cargo +1.95 run --release >> results.txt
```
