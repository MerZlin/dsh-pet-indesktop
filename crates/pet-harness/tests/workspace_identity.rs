//! N06: a process is told **which workspace** it is the assistant for.
//!
//! `HarnessConfig::workspace_id` is the id a fact about "this project" is filed under, and it
//! is also the id a workspace fact is read back from (`memory_inject`). Its empty value is
//! meaningful — "no workspace was registered" — which is why filling it with a default would
//! be the wrong kind of fix. But until this batch **no real process could ever set it**: the
//! field exists, `HarnessMemoryPropose` refuses a workspace-scoped proposal when it is empty,
//! and the command line had no way to say it. Every `serve`/`run`/`acp` therefore ran with an
//! empty identity, so `memory.remember` with its default (`workspace`) scope answered
//! `scope_not_owned` for every model, forever — the one scope the model could still write
//! (`session`) is the one `memory_inject` never asks for.
//!
//! The flag lives in `build_config`, which an integration test cannot call (it is a private
//! function of the binary crate), so these cases go through the **real binary** and read the
//! two facts a caller can actually observe:
//!
//! * **the field's value**: the row the store keeps is filed under `config.workspace_id`
//!   verbatim (`HarnessMemoryPropose` clones it), so a row under `ws:…` is that field's value
//!   and nothing else;
//! * **what the model is told**: `stored` versus `refused / scope_not_owned` in the tool
//!   result — the answer the model would act on.
//!
//! Unstated and empty must behave **exactly** as they did before the flag existed: the process
//! owns no workspace and says so.

use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};

use serde_json::{json, Value};

use pet_harness::HarnessConfig;
use pet_kernel::event::Category;
use pet_providers::{Script, ScriptedToolCall, ScriptedTurn};
use pet_store::memory::{MemoryQuery, MemoryScope};
use pet_store::{Store, StoreOptions};

/// The identity string a host passes. Shaped like the product's own derivation
/// (`ws:<16 hex>`, `pet/assistant/harness_config.py::_derived_workspace_id`) on purpose: this
/// process does not care about the shape, and a fixture that invents a different one would
/// stop proving the product's value survives unchanged.
const WORKSPACE_ID: &str = "ws:0123456789abcdef";

const SESSION: &str = "session:workspace-identity";
const BRANCH: &str = "branch:main";

fn binary() -> PathBuf {
    PathBuf::from(env!("CARGO_BIN_EXE_pet-harness"))
}

fn temp_root(label: &str) -> PathBuf {
    static COUNTER: AtomicUsize = AtomicUsize::new(0);
    let root = std::env::temp_dir().join(format!(
        "pet-harness-workspace-identity-{label}-{}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis(),
        COUNTER.fetch_add(1, Ordering::SeqCst)
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

/// What one `pet-harness run` produced, for a red run that has to explain itself.
struct Ran {
    root: PathBuf,
    stdout: String,
    stderr: String,
}

/// One real one-shot turn: the scripted model calls `memory.remember {"text": …}` and says it
/// is done. The tool call states **no scope**, which is what makes the default (`workspace`)
/// the code path under test — exactly what a model does when it is not told otherwise.
fn run_one_turn(label: &str, workspace_id: Option<&str>) -> Ran {
    let root = temp_root(label);
    let workspace = root.join("workspace");

    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "memory.remember".to_string(),
            arguments: json!({"text": "这个项目的测试命令是 cargo test -p pet-harness"}),
            delay_ms: None,
        }]),
        ScriptedTurn::text("记下了"),
    ]);
    let script_path = root.join("script.json");
    std::fs::write(&script_path, script.to_json()).expect("script written");
    let task_path = root.join("task.json");
    std::fs::write(
        &task_path,
        serde_json::to_vec_pretty(&json!({
            "text": "记一下这个项目的测试命令",
            "sessionId": SESSION,
            "branchId": BRANCH,
        }))
        .expect("task serializes"),
    )
    .expect("task written");

    let mut command = Command::new(binary());
    command
        .arg("run")
        .arg("--root")
        .arg(root.join("store"))
        .arg("--workspace")
        .arg(&workspace)
        .arg("--script")
        .arg(&script_path)
        .arg("--task")
        .arg(&task_path)
        .arg("--approval")
        .arg("allow")
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    match workspace_id {
        Some(id) => command.arg("--workspace-id").arg(id),
        None => &mut command,
    };
    let output = command.output().expect("pet-harness run starts");
    Ran {
        root,
        stdout: String::from_utf8_lossy(&output.stdout).to_string(),
        stderr: String::from_utf8_lossy(&output.stderr).to_string(),
    }
}

impl Drop for Ran {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

impl Ran {
    /// The store this run left behind, reopened by the test. Safe because the child exited:
    /// the single-writer lease is released on exit, not on drop.
    fn store(&self) -> Store {
        Store::open(StoreOptions::new(
            self.root.join("store"),
            "profile:local",
            "instance:workspace-identity-reader",
            1,
        ))
        .expect("the store the run wrote reopens for reading")
    }

    /// The text of the one `tool_result` this turn wrote — the answer the model read.
    fn tool_result_text(&self) -> String {
        let store = self.store();
        let mut texts: Vec<String> = Vec::new();
        for (session, branch) in store
            .list_sessions("profile:local", "backend:local-harness", None, 64)
            .expect("sessions")
            .into_iter()
            .map(|row| (row.session_id, row.branch_id))
        {
            for event in store
                .read_all_events(&session, &branch)
                .expect("events are readable")
            {
                if event.category != Category::ToolResult {
                    continue;
                }
                let Some(digest) = event.payload["outputRef"]["digest"].as_str() else {
                    continue;
                };
                let bytes = store
                    .get_blob(digest)
                    .expect("the tool result body is readable");
                texts.push(String::from_utf8_lossy(&bytes).to_string());
            }
        }
        assert_eq!(
            texts.len(),
            1,
            "this turn makes exactly one tool call, so it writes exactly one result: {texts:?}\n\
             stdout: {}\nstderr: {}",
            self.stdout,
            self.stderr
        );
        texts.pop().expect("one result")
    }

    /// Every remembered line filed under `scope_id == workspace_id`, as `(scopeId, text)`.
    fn workspace_rows(&self, workspace_id: &str) -> Vec<(String, String)> {
        let store = self.store();
        let rows = store
            .memory_query(MemoryQuery {
                user_profile_id: store.profile_id().to_string(),
                scope: Some(MemoryScope::Workspace),
                workspace_id: Some(workspace_id.to_string()),
                persona_id: None,
                session_id: None,
                text: None,
                limit: 10,
                include_archived: false,
            })
            .expect("the authority answers");
        rows.entries
            .into_iter()
            .map(|entry| (entry.scope_id, entry.text))
            .collect()
    }
}

/// The flag is the identity: the fact is filed under the id the operator stated, and the model
/// is told `stored` instead of `scope_not_owned`.
#[test]
fn the_stated_workspace_id_is_the_id_a_project_fact_is_filed_under() {
    let ran = run_one_turn("stated", Some(WORKSPACE_ID));
    let result = ran.tool_result_text();
    assert!(
        result.contains("status: stored"),
        "with an identity, a workspace fact must be stored, not refused: {result}\n\
         stderr: {}",
        ran.stderr
    );
    assert!(
        !result.contains("scope_not_owned"),
        "the refusal this batch removes must be gone: {result}"
    );
    assert!(
        result.contains("scope: workspace"),
        "the default scope is the one under test: {result}"
    );
    let rows = ran.workspace_rows(WORKSPACE_ID);
    assert_eq!(
        rows.len(),
        1,
        "exactly one row, filed under the stated id: {rows:?}"
    );
    assert_eq!(
        rows[0].0, WORKSPACE_ID,
        "the stored scope id is `HarnessConfig.workspace_id` verbatim: {rows:?}"
    );
    assert!(
        rows[0].1.contains("cargo test -p pet-harness"),
        "the row carries what the model proposed: {rows:?}"
    );
}

/// Unstated: the process owns no workspace, and that is what it tells the model.
///
/// This is also the guard that the fix did not become "invent a default id" — a process that
/// was told nothing must keep refusing, not file the fact somewhere plausible.
#[test]
fn an_unstated_workspace_id_still_owns_no_workspace() {
    let ran = run_one_turn("unstated", None);
    let result = ran.tool_result_text();
    assert!(
        result.contains("status: refused"),
        "no identity means no workspace fact: {result}\nstderr: {}",
        ran.stderr
    );
    assert!(
        result.contains("scope_not_owned"),
        "and the reason is the one that names the missing identity: {result}"
    );
    assert!(
        result.contains("not told a workspace id"),
        "the detail says what is missing rather than blaming the model: {result}"
    );
    assert_eq!(
        ran.workspace_rows(""),
        Vec::new(),
        "a refused write writes no row"
    );
    assert!(
        ran.workspace_rows(WORKSPACE_ID).is_empty(),
        "and nothing is filed under an id this process was never told"
    );
}

/// The empty string is "unstated", byte for byte: an operator who passes `""` gets the same
/// process as one who passes nothing.
#[test]
fn an_empty_workspace_id_behaves_exactly_like_no_flag() {
    let ran = run_one_turn("empty", Some(""));
    let result = ran.tool_result_text();
    assert!(
        result.contains("status: refused") && result.contains("scope_not_owned"),
        "an empty value is not an identity: {result}\nstderr: {}",
        ran.stderr
    );
    assert!(
        ran.workspace_rows(WORKSPACE_ID).is_empty(),
        "and it files nothing"
    );
    assert!(
        HarnessConfig::new(Path::new("root"), Path::new("root/workspace"))
            .workspace_id
            .is_empty(),
        "the field's default is still empty — an unstated flag is not a chosen identity"
    );
}

/// A run's terminal report is not what this file tests, but a silently absent turn would make
/// every assertion above vacuous: this pins that the turn really ran and really called the
/// tool once.
#[test]
fn the_fixture_really_runs_a_turn_with_one_tool_call() {
    let ran = run_one_turn("fixture", Some(WORKSPACE_ID));
    let summary: Value = serde_json::from_str(ran.stdout.trim())
        .unwrap_or_else(|error| panic!("the one-shot summary is JSON ({error}): {}", ran.stdout));
    assert_eq!(
        summary["toolExecutions"],
        json!(1),
        "one tool call ran: {summary}"
    );
    assert_eq!(
        summary["modelCalls"],
        json!(2),
        "the model was asked twice (tool call, then the answer): {summary}"
    );
}
