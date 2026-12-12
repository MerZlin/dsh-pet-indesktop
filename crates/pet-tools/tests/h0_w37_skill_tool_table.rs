//! W37-D1: the skill tools are handed the tool table this build really offers.
//!
//! `SkillsConfig::with_tool_names` existed and was tested, but nothing in production called it:
//! `registry_with_host` built the config with no table, so every `requires-tools` declaration came
//! back `unverifiable` — the "missing tool" class could never be reported, and a skill that named a
//! tool this build does not have looked exactly like one that named an existing tool.
//!
//! The fix is ordering, and ordering is what these cases pin:
//!
//! * `the_production_registry_answers_a_requires_tools_declaration` — through the real
//!   `registry()`, `skill.list` and `skill.read` both answer `present` for `exec.run` and
//!   `missing` for `exec.absent`, and nothing is left `unverifiable`.
//! * `the_table_read_is_the_table_after_every_other_registration` — the skill tools are
//!   registered last, so the table they see contains the tools registered before them: a skill
//!   depending on `test.sleep` gets a verdict in the test surface and `missing` in production,
//!   and `skill.update` is `present` exactly when a state port was wired.

use std::path::{Path, PathBuf};
use std::sync::Arc;

use serde_json::{json, Value};

use pet_kernel::event::Outcome;
use pet_kernel::ports::{Tool, ToolContext, ToolExecution};
use pet_kernel::CancelToken;
use pet_tools::{HostWiring, SkillScope, SkillState, SkillsState};

fn temp_dir(label: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!(
        "pet-tools-w37-skill-table-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).expect("temp dir");
    dir
}

fn runtime() -> tokio::runtime::Runtime {
    tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        .worker_threads(2)
        .build()
        .expect("runtime")
}

fn context(root: &Path) -> ToolContext {
    ToolContext {
        identity: pet_kernel::ids::Identity::new(
            "profile:p",
            "instance:i",
            1,
            "backend:b",
            "session:w37s",
            "branch:d1",
        )
        .with_turn("turn:w37s")
        .with_operation("operation:w37s"),
        workspace_root: root.to_path_buf(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    }
}

/// One skill under the workspace's own `.agents/skills`, which is the root
/// `SkillsConfig::for_workspace` already reads: nothing here declares an extra root, so the case
/// exercises the same config the production constructor builds.
fn write_skill(workspace: &Path, folder: &str, front: &str) {
    let dir = workspace.join(".agents").join("skills").join(folder);
    std::fs::create_dir_all(&dir).expect("skill dir");
    std::fs::write(
        dir.join("SKILL.md"),
        format!("---\n{front}\n---\n\nBody text.\n"),
    )
    .expect("skill file");
}

fn call(
    runtime: &tokio::runtime::Runtime,
    tool: &dyn Tool,
    root: &Path,
    arguments: Value,
) -> ToolExecution {
    let ctx = context(root);
    match tool.prepare(&arguments, &ctx) {
        Ok(prepared) => {
            let execution = runtime.block_on(tool.execute(&prepared, ctx, CancelToken::new()));
            assert_eq!(
                execution.outcome,
                Outcome::Succeeded,
                "expected an answer: {}",
                execution.summary
            );
            execution
        }
        Err(error) => panic!("the call was refused: {}", error.message),
    }
}

/// The `requires` rows of one skill, as the catalog reports them.
fn requires(
    runtime: &tokio::runtime::Runtime,
    tool: &dyn Tool,
    root: &Path,
    name: &str,
) -> Vec<Value> {
    let execution = call(runtime, tool, root, json!({}));
    let report = execution
        .details
        .clone()
        .expect("skill.list answers with structured facts");
    report["skills"]
        .as_array()
        .expect("rows")
        .iter()
        .find(|row| row["name"] == json!(name))
        .unwrap_or_else(|| panic!("no row named {name:?}: {report}"))
        .get("requires")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
}

fn verdict(rows: &[Value], name: &str) -> Value {
    rows.iter()
        .find(|row| row["kind"] == json!("tool") && row["name"] == json!(name))
        .unwrap_or_else(|| panic!("no tool row for {name}: {rows:?}"))
        .clone()
}

/// The workspace every case reads: three skills, one per thing a table can and cannot answer.
fn workspace(label: &str) -> PathBuf {
    let root = temp_dir(label);
    let workspace = root.join("ws");
    std::fs::create_dir_all(&workspace).expect("workspace");
    // One tool this build has, one it does not, and the two skill tools themselves.
    write_skill(
        &workspace,
        "needs-tool",
        "name: needs-tool\ndescription: names tools this build does and does not have\n\
         requires-tools: exec.run, exec.absent, skill.list, skill.read",
    );
    // A tool that exists only in a build wired with the probe.
    write_skill(
        &workspace,
        "probe",
        "name: probe\ndescription: depends on the test-only probe\nrequires-tools: test.sleep",
    );
    // A tool that exists only when somewhere to persist the decision was wired.
    write_skill(
        &workspace,
        "switcher",
        "name: switcher\ndescription: depends on the switch-off tool\nrequires-tools: skill.update",
    );
    workspace
}

struct FixedState(SkillsState);

impl SkillState for FixedState {
    fn state(&self, _scope: &SkillScope) -> Result<SkillsState, String> {
        Ok(self.0.clone())
    }
}

fn state() -> Arc<dyn SkillState> {
    Arc::new(FixedState(SkillsState {
        disabled: Vec::new(),
        source: "test record".to_string(),
        scanned_events: 0,
        scan_truncated: false,
    }))
}

// ---------------------------------------------------------------------------
// 1. the production registry answers instead of saying it cannot see the table
// ---------------------------------------------------------------------------

#[test]
fn the_production_registry_answers_a_requires_tools_declaration() {
    let workspace = workspace("production");
    let registry = pet_tools::registry(&workspace);
    let runtime = runtime();
    let listing = registry
        .get(pet_tools::SKILL_LIST_TOOL)
        .expect("the production table has skill.list");

    let rows = requires(&runtime, listing.as_ref(), &workspace, "needs-tool");
    assert_eq!(rows.len(), 4, "{rows:?}");

    let present = verdict(&rows, "exec.run");
    assert_eq!(present["status"], json!("present"), "{present}");
    assert_eq!(
        present.get("reason"),
        None,
        "a present row carries no reason: {present}"
    );

    let absent = verdict(&rows, "exec.absent");
    assert_eq!(absent["status"], json!("missing"), "{absent}");
    assert!(
        absent["reason"]
            .as_str()
            .unwrap_or_default()
            .contains("tool table"),
        "a missing tool says which table it is missing from: {absent}"
    );

    // The skill tools are in their own table: one skill may depend on another skill's surface.
    for name in [pet_tools::SKILL_LIST_TOOL, pet_tools::SKILL_READ_TOOL] {
        let row = verdict(&rows, name);
        assert_eq!(row["status"], json!("present"), "{name}: {row}");
    }

    // The whole point of the lane: no row in production is left unanswered any more.
    for row in &rows {
        assert_ne!(
            row["status"],
            json!("unverifiable"),
            "the production registry was handed no tool table: {row}"
        );
    }

    // `skill.read` answers from the same config, so a model that read the skill without reading
    // the catalog still gets the same verdicts.
    let read = registry
        .get(pet_tools::SKILL_READ_TOOL)
        .expect("the production table has skill.read");
    let execution = call(
        &runtime,
        read.as_ref(),
        &workspace,
        json!({"name": "needs-tool"}),
    );
    let details = execution.details.clone().expect("structured facts");
    assert_eq!(
        details["requires"],
        json!(rows),
        "reading a skill carries the same classification as listing it: {details}"
    );

    let _ = std::fs::remove_dir_all(workspace.parent().expect("root"));
}

// ---------------------------------------------------------------------------
// 2. the table is read after the last registration, and only after it
// ---------------------------------------------------------------------------

#[test]
fn the_table_read_is_the_table_after_every_other_registration() {
    let workspace = workspace("ordering");
    let runtime = runtime();

    // The probe is registered last of everything optional, and the skill tools after it. A table
    // read too early would report `test.sleep` as missing here — the one build where it exists.
    let test_registry = pet_tools::test_registry(&workspace);
    let listing = test_registry
        .get(pet_tools::SKILL_LIST_TOOL)
        .expect("skill.list");
    let rows = requires(&runtime, listing.as_ref(), &workspace, "probe");
    assert_eq!(
        verdict(&rows, "test.sleep")["status"],
        json!("present"),
        "the skill tools are constructed after the probe is registered: {rows:?}"
    );
    // And the probe does not appear in production at all, so there it is missing.
    let production = pet_tools::registry(&workspace);
    let listing = production
        .get(pet_tools::SKILL_LIST_TOOL)
        .expect("skill.list");
    let rows = requires(&runtime, listing.as_ref(), &workspace, "probe");
    assert_eq!(
        verdict(&rows, "test.sleep")["status"],
        json!("missing"),
        "a test-only tool is not part of the production table: {rows:?}"
    );

    // `skill.update` exists only with somewhere to persist the decision; the table says so, both
    // when the port is wired and when it is not.
    let rows = requires(&runtime, listing.as_ref(), &workspace, "switcher");
    assert_eq!(
        verdict(&rows, pet_tools::SKILL_UPDATE_TOOL)["status"],
        json!("missing"),
        "a switch with nothing behind it is not offered: {rows:?}"
    );

    let wired = pet_tools::registry_with_host(
        &workspace,
        HostWiring {
            skill_state: Some(state()),
            ..HostWiring::default()
        },
    );
    let listing = wired.get(pet_tools::SKILL_LIST_TOOL).expect("skill.list");
    let rows = requires(&runtime, listing.as_ref(), &workspace, "switcher");
    assert_eq!(
        verdict(&rows, pet_tools::SKILL_UPDATE_TOOL)["status"],
        json!("present"),
        "the switch is in the table once it can persist: {rows:?}"
    );

    let _ = std::fs::remove_dir_all(workspace.parent().expect("root"));
}
