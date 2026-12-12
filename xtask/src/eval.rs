//! `xtask eval …`: route the eval commands, do not reimplement them.
//!
//! Every judge, every fixture check and every denominator rule already exists in Python
//! (`eval/core.py`, `eval/spec.py`, `eval/verify.py`, `eval/runner.py`) and is exercised by
//! the migrated lanes. Re-writing them in Rust would produce two implementations of the
//! same rule, and the first time they disagree the verdict is whichever one the report
//! happened to quote. So this file does exactly three things: find the workspace, find a
//! Python, and hand the arguments over with the exit code preserved.
//!
//! The exit code is the contract (`eval/cli.py` documents it): 0 held, 1 did not hold,
//! 2 could not run as asked. A wrapper that swallowed that code would make `cargo run -p
//! xtask -- eval validate` unable to fail, which is the one property a gate must have.

use std::path::{Path, PathBuf};
use std::process::Command;

const USAGE: &str = "\
usage: xtask eval <command> [options]

commands:
  validate --manifest <eval/suites/release45.json>
takes every spec the manifest names, re-reads every pin from disk and fails on a stale one
  selftest --suite <gate-id> --out <run-dir> [--manifest <path>]
runs a suite with fixtures and local servers only; no real provider call
  run --suite <gate-id> --out <run-dir> --profile <id|path> --budget-requests <n> --wall-clock-ms <n> [--surface cli|headless|gui|package]
spawns a real turn through the named profile, under a stated request ceiling and wall clock;
refuses with a reason code on stdout (profile-required / budget-required / suite-mode-unsupported …)
  compare --left <run-dir|scoreboard> --right <run-dir|scoreboard> [--out <json>]
diffs two runs cell by cell; a scoreboard in evidence/ is read-only input
  compare --paired --results <paired-result.json> [--out <json>]
the gap diagnosis over a two-system paired comparison (baseline vs candidate, same tasks,
same external verifier, interleaved); the result is produced by
`python -m eval.paired run --manifest <paired manifest> --out <dir>`. The output states
that three repeats are a diagnostic and not a statistical conclusion

environment:
  PET_EVAL_PYTHON   interpreter to use (default: python on PATH)
";

/// The workspace root: the directory that owns `eval/`.
fn workspace_root() -> Option<PathBuf> {
    if let Ok(cwd) = std::env::current_dir() {
        for candidate in cwd.ancestors() {
            if candidate.join("eval").join("cli.py").is_file() {
                return Some(candidate.to_path_buf());
            }
        }
    }
    if let Ok(exe) = std::env::current_exe() {
        for candidate in exe.ancestors() {
            if candidate.join("eval").join("cli.py").is_file() {
                return Some(candidate.to_path_buf());
            }
        }
    }
    None
}

fn python() -> String {
    std::env::var("PET_EVAL_PYTHON").unwrap_or_else(|_| "python".to_string())
}

fn cli_path(root: &Path) -> PathBuf {
    root.join("eval").join("cli.py")
}

pub fn dispatch(args: &[String]) -> i32 {
    let Some(command) = args.first() else {
        print!("{USAGE}");
        return 2;
    };
    if command == "--help" || command == "-h" || command == "help" {
        print!("{USAGE}");
        return 0;
    }
    match command.as_str() {
        "validate" | "selftest" | "run" | "compare" => {}
        other => {
            println!("xtask eval: unknown command {other:?}");
            print!("{USAGE}");
            return 2;
        }
    }
    let Some(root) = workspace_root() else {
        println!(
            "ERROR eval-no-workspace: cannot find eval/cli.py above {}",
            std::env::current_dir()
                .map(|path| path.display().to_string())
                .unwrap_or_else(|_| "<no cwd>".to_string())
        );
        return 2;
    };
    // `-m eval.cli`, not `eval/cli.py`: the package's own imports are relative, and running
    // the file as a script gives every module a separate identity (`eval.core` vs `core`),
    // so a pin checked by one would be unknown to the other.
    //
    // `compare --paired` is the one command whose Python module is not `eval.cli`. A paired
    // result holds two systems and one verdict per (chain, system, repeat) — a shape the
    // single-arm diff cannot express — and its reader lives in `eval/paired.py` beside the
    // runner that writes it. Routing it here rather than teaching `cli.py` a second grammar
    // for a result type it never produces keeps one implementation of each answer.
    let module = if command == "compare" && args.iter().skip(1).any(|arg| arg == "--paired") {
        "eval.paired"
    } else {
        "eval.cli"
    };
    let _ = cli_path(&root);
    let status = Command::new(python())
        .arg("-m")
        .arg(module)
        .args(args)
        .current_dir(&root)
        .env("PYTHONPATH", &root)
        .env("PYTHONIOENCODING", "utf-8")
        .status();
    match status {
        Ok(status) => status.code().unwrap_or(1),
        Err(error) => {
            println!(
                "ERROR eval-no-python: could not start {:?} ({error}); set PET_EVAL_PYTHON",
                python()
            );
            2
        }
    }
}
