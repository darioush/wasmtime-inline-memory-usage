use wasmtime::{
    Config, Engine, InstanceAllocationStrategy, OptLevel, PoolingAllocationConfig,
    RegallocAlgorithm, Strategy, WasmBacktraceDetails,
};

// Mirrors `runtime/near-vm-runner/src/wasmtime_runner/mod.rs` constants & limit defaults.
const MAX_CONCURRENCY: u32 = 1_000;
const DECOMMIT_BATCH_SIZE: usize = MAX_CONCURRENCY as usize / 2;
const DEFAULT_MAX_TABLES_PER_MODULE: u32 = 1;
const DEFAULT_MAX_ELEMENTS_PER_TABLE: usize = 10_000;
const GUEST_PAGE_SIZE: usize = 1 << 16;
// near_parameters::vm::Config::test() default for max_memory_pages on mainnet.
const MAX_MEMORY_PAGES: u32 = 2048;

const VERSION_TAG: &str = env!("CARGO_PKG_NAME");

fn main() {
    let wasm_path = std::env::var("WASM")
        .ok()
        .unwrap_or_else(|| "./defuse.instrumented.wasm".to_owned());
    let wasm = std::fs::read(&wasm_path).expect("wasm should exist");
    let inlining = std::env::var("INLINING").map(|s| s == "1").unwrap_or(true);
    let opt_level_str = std::env::var("OPT_LEVEL").unwrap_or_else(|_| "none".to_owned());
    let opt_level = match opt_level_str.as_str() {
        "none" => OptLevel::None,
        "speed" => OptLevel::Speed,
        "speed_and_size" => OptLevel::SpeedAndSize,
        other => panic!("unknown OPT_LEVEL={other}"),
    };
    let regalloc_str =
        std::env::var("REGALLOC").unwrap_or_else(|_| "backtracking".to_owned());
    let regalloc = match regalloc_str.as_str() {
        "backtracking" => RegallocAlgorithm::Backtracking,
        #[cfg(feature = "single_pass")]
        "single_pass" => RegallocAlgorithm::SinglePass,
        #[cfg(not(feature = "single_pass"))]
        "single_pass" => {
            panic!("single_pass regalloc is not supported in this wasmtime version ({VERSION_TAG})")
        }
        other => panic!("unknown REGALLOC={other}"),
    };

    let engine = build_engine(inlining, opt_level, regalloc);

    let before = rss_mb();
    let t = std::time::Instant::now();

    engine.precompile_module(&wasm).unwrap();

    let duration = t.elapsed();
    let after = rss_mb();
    let diff = after - before;

    println!(
        "[{VERSION_TAG}] WASM={wasm_path:<40} INLINING={inlining} OPT={opt_level_str:<14} REGALLOC={regalloc_str:<13} took {duration:#.2?}, RSS {before:>4}MB -> {after:>4}MB (+{diff}MB)"
    )
}

fn build_engine(inlining: bool, opt: OptLevel, regalloc: RegallocAlgorithm) -> Engine {
    let max_memory_size =
        usize::try_from(MAX_MEMORY_PAGES).unwrap().checked_mul(GUEST_PAGE_SIZE).unwrap();
    let max_tables_per_contract = DEFAULT_MAX_TABLES_PER_MODULE;
    let max_elements_per_contract_table = DEFAULT_MAX_ELEMENTS_PER_TABLE;
    let max_tables = MAX_CONCURRENCY.saturating_mul(max_tables_per_contract);

    let mut pooling_config = PoolingAllocationConfig::default();
    pooling_config
        .decommit_batch_size(DECOMMIT_BATCH_SIZE)
        .max_memory_size(max_memory_size)
        .table_elements(max_elements_per_contract_table)
        .total_component_instances(0)
        .total_core_instances(MAX_CONCURRENCY)
        .total_memories(MAX_CONCURRENCY)
        .total_tables(max_tables)
        .max_memories_per_module(1)
        .max_tables_per_module(max_tables_per_contract)
        .table_keep_resident(max_elements_per_contract_table);

    let mut cfg = Config::default();
    cfg.allocation_strategy(InstanceAllocationStrategy::Pooling(pooling_config))
        .native_unwind_info(false)
        .wasm_backtrace(false)
        .wasm_backtrace_details(WasmBacktraceDetails::Disable)
        .generate_address_map(false)
        .memory_init_cow(true)
        .max_wasm_stack(1024 * 1024 * 1024)
        .strategy(Strategy::Cranelift)
        .cranelift_opt_level(opt)
        .cranelift_regalloc_algorithm(regalloc)
        .signals_based_traps(true)
        .force_memory_init_memfd(true)
        .memory_guaranteed_dense_image_size(0)
        .guard_before_linear_memory(false)
        .memory_guard_size(0)
        .memory_may_move(false)
        .memory_reservation(max_memory_size.try_into().unwrap_or(u64::MAX))
        .memory_reservation_for_growth(0)
        .cranelift_nan_canonicalization(true)
        .wasm_wide_arithmetic(true);
    #[cfg(feature = "inlining")]
    cfg.compiler_inlining(inlining);
    #[cfg(not(feature = "inlining"))]
    let _ = inlining;

    Engine::new(&cfg).expect("failed to construct Wasmtime engine")
}

#[cfg(target_os = "linux")]
fn rss_mb() -> i64 {
    let status = std::fs::read_to_string("/proc/self/status").expect("read /proc/self/status");
    let rss_line = status
        .lines()
        .find_map(|l| l.strip_prefix("VmRSS:"))
        .expect("VmRSS line");
    let kb: i64 = rss_line
        .trim()
        .trim_end_matches(" kB")
        .parse()
        .expect("VmRSS must be integer kB");
    kb / 1024
}

#[cfg(not(target_os = "linux"))]
fn rss_mb() -> i64 {
    use std::process::Command;
    let pid = std::process::id().to_string();
    let out = Command::new("ps")
        .args(["-o", "rss=", "-p", &pid])
        .output()
        .expect("ps should run");
    let kb: i64 = String::from_utf8_lossy(&out.stdout)
        .trim()
        .parse()
        .expect("ps rss must be integer kB");
    kb / 1024
}
