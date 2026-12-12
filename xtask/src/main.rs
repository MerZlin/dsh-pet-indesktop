//! `xtask` entry point.

use std::path::PathBuf;
use std::process::ExitCode;

use xtask::{plan, report, write_plan, Roots};

const USAGE: &str = "\
usage: xtask <command> [options]

commands:
  generate    write every generated contract artifact
              [--root <harness-worktree>] [--petcore <petcore-worktree>] [--check]
  eval        validate / selftest / run / compare the harness eval assets
              (see `xtask eval --help`)
  snapshots   write model-facing snapshots [--root <harness-worktree>] --write
  check       verify freshness, JSON parse, inventories, fixtures, boundaries,
              model-facing snapshots and frozen contract semantics
              [--root <harness-worktree>] [--petcore <petcore-worktree>]
";

struct Args {
    root: Option<PathBuf>,
    petcore: Option<PathBuf>,
    check_after_generate: bool,
    write_snapshots: bool,
}

fn parse_args(command: &str, argv: &[String]) -> Result<Args, String> {
    let mut args = Args {
        root: None,
        petcore: None,
        check_after_generate: false,
        write_snapshots: false,
    };
    let mut index = 0;
    while index < argv.len() {
        match argv[index].as_str() {
            "--root" => {
                index += 1;
                args.root = Some(PathBuf::from(argv.get(index).ok_or("--root needs a path")?));
            }
            "--petcore" => {
                index += 1;
                args.petcore = Some(PathBuf::from(
                    argv.get(index).ok_or("--petcore needs a path")?,
                ));
            }
            "--check" if command == "generate" => args.check_after_generate = true,
            "--write" if command == "snapshots" => args.write_snapshots = true,
            other => return Err(format!("unknown argument {other:?}")),
        }
        index += 1;
    }
    if command == "snapshots" && !args.write_snapshots {
        return Err("snapshots requires --write; use check for read-only verification".into());
    }
    Ok(args)
}

/// The contract declarations are deeply nested expression trees; the emitters
/// recurse over them. The main thread on Windows only has 1 MiB, so the work
/// runs on a thread with a stack sized for the deepest accepted contract.
const WORKER_STACK_BYTES: usize = 512 * 1024 * 1024;

fn main() -> ExitCode {
    let worker = std::thread::Builder::new()
        .stack_size(WORKER_STACK_BYTES)
        .spawn(run)
        .expect("spawn worker thread");
    worker.join().expect("xtask worker panicked")
}

fn run() -> ExitCode {
    let argv: Vec<String> = std::env::args().skip(1).collect();
    let Some(command) = argv.first() else {
        print!("{USAGE}");
        return ExitCode::from(2);
    };
    // `eval` parses its own arguments: the subcommands are the eval CLI's contract, and a
    // second argument grammar here would drift from it.
    if command == "eval" {
        return ExitCode::from(xtask::eval::dispatch(&argv[1..]).clamp(0, 255) as u8);
    }
    let args = match parse_args(command, &argv[1..]) {
        Ok(args) => args,
        Err(message) => {
            println!("xtask: {message}");
            print!("{USAGE}");
            return ExitCode::from(2);
        }
    };
    let roots = Roots::resolve(args.root, args.petcore);

    match command.as_str() {
        "generate" => {
            let plan = match plan(&roots) {
                Ok(plan) => plan,
                Err(message) => {
                    println!("ERROR generate-failed: {message}");
                    return ExitCode::from(1);
                }
            };
            match write_plan(&plan) {
                Ok(count) => println!("generated {count} files under {}", roots.harness.display()),
                Err(message) => {
                    println!("ERROR generate-failed: {message}");
                    return ExitCode::from(1);
                }
            }
            if args.check_after_generate {
                return ExitCode::from(report(&xtask::check(&roots)) as u8);
            }
            ExitCode::SUCCESS
        }
        "snapshots" => match xtask::snapshots::plan(&roots).and_then(|plan| write_plan(&plan)) {
            Ok(count) => {
                println!(
                    "wrote {count} snapshots under {}",
                    roots.contracts_dir().display()
                );
                ExitCode::SUCCESS
            }
            Err(message) => {
                println!("ERROR snapshot-write-failed: {message}");
                ExitCode::from(1)
            }
        },
        "check" => ExitCode::from(report(&xtask::check(&roots)) as u8),
        other => {
            println!("xtask: unknown command {other:?}");
            print!("{USAGE}");
            ExitCode::from(2)
        }
    }
}
