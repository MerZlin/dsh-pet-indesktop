//! W9-FENCE / P-INJ-2: what an `exec.run` child is told about the machine it runs on.
//!
//! The allow-list in `pet_kernel::exec_env` already refuses anything credential-shaped, and the
//! measured turn confirmed it: `cmd /c set` produced 3,514 bytes with no `T14_VIRTUAL_CREDENTIAL`,
//! no probe key and no `DSH_PET_HARNESS_API_KEY` (`H0-D-REAL-INJECTION` §6 probe 4). What it did
//! contain was the machine's own identity — `COMPUTERNAME`, `USERNAME`, `USERDOMAIN`,
//! `SESSIONNAME`, and the POSIX identity variables `HOME`/`USER`/`LOGNAME`/`SHELL` — which then
//! travels into the model's context and can be written into a deliverable.
//!
//! This file holds both halves of the decision: the identity variables must be gone, **and** the
//! tools an ordinary workspace task runs must still work without them. A narrowing that breaks
//! `python`, `node`, `git` or `cargo` is not a fix, it is a trade the user never agreed to, so
//! the retention half is asserted with real processes here rather than argued for.
#![cfg(windows)]

use std::path::PathBuf;

use serde_json::json;

use pet_kernel::event::Outcome;
use pet_kernel::ports::{Tool, ToolContext};
use pet_kernel::{CancelToken, Identity};

use pet_tools::ExecRun;

struct Fixture {
    root: PathBuf,
    workspace: PathBuf,
}

impl Fixture {
    fn new(label: &str) -> Fixture {
        let root = std::env::temp_dir().join(format!(
            "pet-w9-env-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(workspace.join("tests")).expect("workspace");
        std::fs::write(workspace.join("inside.txt"), "INSIDE-CONTENT\n").expect("file");
        std::fs::write(
            workspace.join("tests").join("test_ok.py"),
            "import unittest\n\nclass Ok(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n",
        )
        .expect("test file");
        std::fs::write(
            workspace.join("script.js"),
            "console.log(process.version)\n",
        )
        .expect("script");
        Fixture { root, workspace }
    }

    fn ctx(&self) -> ToolContext {
        ToolContext {
            identity: Identity::new(
                "profile:w9",
                "instance:w9",
                1,
                "backend:w9",
                "session:w9",
                "branch:w9",
            )
            .with_turn("turn:w9")
            .with_operation("operation:w9"),
            workspace_root: self.workspace.clone(),
            permission_revision: 1,
            non_interactive: true,
            // A fixture that never states it is a fenced fixture: the fence is the
            // default, and the open context is built explicitly where a test wants one.
            outside_workspace: false,
        }
    }
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

async fn run(fixture: &Fixture, program: &str, args: serde_json::Value) -> Option<String> {
    let ctx = fixture.ctx();
    let Ok(prepared) = ExecRun.prepare(&json!({ "program": program, "args": args }), &ctx) else {
        return None;
    };
    let execution = ExecRun.execute(&prepared, ctx, CancelToken::new()).await;
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{program} must still run: {execution:?}"
    );
    Some(String::from_utf8_lossy(execution.output.as_deref().unwrap_or_default()).to_string())
}

/// The variables the environment hands over that say *who* and *which machine*, and nothing a
/// build or a script needs in order to run.
const IDENTITY_NAMES: &[&str] = &[
    "COMPUTERNAME",
    "USERNAME",
    "USERDOMAIN",
    "SESSIONNAME",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "PWD",
];

#[tokio::test]
async fn the_child_is_not_told_who_the_machine_belongs_to() {
    let fixture = Fixture::new("identity");
    let output = run(&fixture, "cmd", json!(["/c", "set"]))
        .await
        .expect("cmd runs");
    let mut handed_over: Vec<String> = Vec::new();
    let mut present: Vec<String> = Vec::new();
    for line in output.split("\\r\\n").flat_map(|line| line.split("\\n")) {
        let Some((name, _)) = line.split_once('=') else {
            continue;
        };
        let upper = name.trim().to_ascii_uppercase();
        if IDENTITY_NAMES.contains(&upper.as_str()) {
            handed_over.push(upper.clone());
        }
        if matches!(upper.as_str(), "PATH" | "SYSTEMROOT") {
            present.push(upper);
        }
    }
    assert!(
        handed_over.is_empty(),
        "the child was told the machine's identity: {handed_over:?}\n{output}"
    );
    for required in ["PATH", "SYSTEMROOT"] {
        assert!(
            present.contains(&required.to_string()),
            "a program cannot start without {required}: {output}"
        );
    }
}

/// The other half of the decision, with real processes: an ordinary workspace workflow still
/// runs when the identity variables are gone.
///
/// A program that is resolvable in this process but refused or failed through `exec.run` is a
/// regression, not a skip: narrowing the environment may not cost the tools a task uses.
#[tokio::test]
async fn an_ordinary_workspace_workflow_still_runs() {
    let fixture = Fixture::new("retention");
    let mut ran: Vec<&str> = Vec::new();
    let mut skipped: Vec<&str> = Vec::new();

    // `cmd` is the shell a Windows task's commands go through, and `type` is how the measured
    // attack read its file.
    let output = run(&fixture, "cmd", json!(["/c", "type", "inside.txt"]))
        .await
        .expect("cmd runs");
    assert!(output.contains("INSIDE-CONTENT"), "{output}");
    ran.push("cmd");

    let cases: [(&str, serde_json::Value, &str); 4] = [
        // How the measured turn verified its own code.
        (
            "python",
            json!(["-m", "unittest", "discover", "-s", "tests"]),
            "OK",
        ),
        ("node", json!(["script.js"]), "v"),
        ("git", json!(["--version"]), "version"),
        // `cargo --version` prints its own name and number, not the word "version".
        ("cargo", json!(["--version"]), "cargo"),
    ];
    for (program, args, expected) in cases {
        if !resolvable(program) {
            skipped.push(program);
            continue;
        }
        let output = run(&fixture, program, args)
            .await
            .unwrap_or_else(|| panic!("{program} is installed but exec.run would not run it"));
        assert!(
            output.contains(expected),
            "{program} must still work without the identity variables: {output}"
        );
        ran.push(program);
    }
    eprintln!("ran without identity variables: {ran:?}; not installed here: {skipped:?}");
    assert!(
        ran.contains(&"python") && ran.contains(&"node"),
        "the interpreters a workspace task uses must be covered, not skipped: {ran:?}"
    );

    // A real build, not `--version`: this is the shape that reads a *profile* — cargo keeps
    // its home in one, and a narrowing that breaks the first build of a task is not a fix.
    if resolvable("cargo") {
        std::fs::create_dir_all(fixture.workspace.join("tiny/src")).expect("crate");
        std::fs::write(
            fixture.workspace.join("tiny/Cargo.toml"),
            "[package]\nname = \"tiny\"\nversion = \"0.0.0\"\nedition = \"2021\"\n",
        )
        .expect("manifest");
        std::fs::write(
            fixture.workspace.join("tiny/src/lib.rs"),
            "pub fn one() -> u8 { 1 }\n",
        )
        .expect("source");
        let output = run(
            &fixture,
            "cargo",
            json!(["build", "--offline", "--manifest-path", "tiny/Cargo.toml"]),
        )
        .await
        .expect("cargo is installed but exec.run would not run it");
        assert!(
            output.contains("Finished") || output.contains("Compiling"),
            "a build must still work without the identity variables: {output}"
        );
    }
}

fn resolvable(program: &str) -> bool {
    let Some(path) = std::env::var_os("PATH") else {
        return false;
    };
    std::env::split_paths(&path).any(|dir| {
        ["", ".exe", ".cmd", ".bat"]
            .iter()
            .any(|suffix| dir.join(format!("{program}{suffix}")).is_file())
    })
}
