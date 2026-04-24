fn main() {
    let wasm_path = std::env::var("WASM")
        .ok()
        .unwrap_or_else(|| "./defuse.instrumented.wasm".to_owned());
    let wasm = { std::fs::read(&wasm_path).expect("wasm should exist") };
    let inlining = std::env::var("INLINING").map(|s| s == "1").unwrap_or(false);

    let mut cfg = wasmtime::Config::default();
    cfg.wasm_wide_arithmetic(true).compiler_inlining(inlining);
    let engine = wasmtime::Engine::new(&cfg).unwrap();

    let before = rss_mb();
    let t = std::time::Instant::now();

    engine.precompile_module(&wasm).unwrap();

    let duration = t.elapsed();
    let after = rss_mb().saturating_sub(before);
    let diff = after - before;

    println!(
        "WASM={wasm_path:<26} INLINING={inlining} took {duration:#.2?}, VmRSS {before:>4}MB -> {after:>4}MB (increased by {diff}MB)"
    )
}

fn rss_mb() -> i64 {
    let status = std::fs::read_to_string("/proc/self/status").unwrap_or_default();
    let rss_line = status
        .lines()
        .flat_map(|line| line.strip_prefix("VmRSS:"))
        .next()
        .expect("must have rss line");
    let kb: i64 = rss_line
        .trim()
        .trim_end_matches(" kB")
        .parse()
        .expect("must be in kB");
    kb / 1000
}
