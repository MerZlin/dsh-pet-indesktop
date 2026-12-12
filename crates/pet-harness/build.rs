//! Link-time stack budget for the `pet-harness` executable.
//!
//! MSVC's default main-thread reserve is 1 MiB. `pet-harness run` polls its async chain
//! synchronously on that thread, and an unoptimized build nests large poll frames — the widest
//! measured span, `run_model_rounds`, is 410,352 bytes — so a real semantic-summary request
//! exhausted the budget and the child exited with `0xC00000FD`. The control experiment that
//! showed this is a finite budget, not recursion, changed nothing but this PE field and went
//! 10/10. 2 MiB is that tolerance: it does not shrink any frame.

fn main() {
    println!("cargo:rerun-if-changed=build.rs");
    let target_os = std::env::var("CARGO_CFG_TARGET_OS").unwrap_or_default();
    let target_env = std::env::var("CARGO_CFG_TARGET_ENV").unwrap_or_default();
    if target_os == "windows" && target_env == "msvc" {
        // Bin-only: the library and every test target keep the linker's 1 MiB default, so a
        // test thread's stack is never widened along with the executable's.
        println!("cargo:rustc-link-arg-bin=pet-harness=/STACK:2097152");
    }
}
