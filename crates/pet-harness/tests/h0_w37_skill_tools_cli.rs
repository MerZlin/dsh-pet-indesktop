//! W37-D1: the shipped binary answers `requires-tools` from its own tool table.
//!
//! `pet-harness skills` is the surface a page and a script read, and until this lane it printed
//! `unverifiable` for every tool a skill declared — not because the tools were absent, but because
//! the executable built its `SkillsConfig` without the table its own registry holds. The unit test
//! next door pins the registry; this one pins the executable, because "the constructor was fixed"
//! and "the command a user runs now answers" are different claims, and only the second is
//! user-visible.

use std::path::{Path, PathBuf};
use std::process::Command;

use serde_json::Value;

fn binary() -> PathBuf {
    PathBuf::from(env!("CARGO_BIN_EXE_pet-harness"))
}

fn temp_workspace(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-harness-w37-skill-tools-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("workspace");
    root
}

fn write_skill(workspace: &Path, folder: &str, front: &str) {
    let dir = workspace.join(".agents").join("skills").join(folder);
    std::fs::create_dir_all(&dir).expect("skill dir");
    std::fs::write(
        dir.join("SKILL.md"),
        format!("---\n{front}\n---\n\nBody text.\n"),
    )
    .expect("skill file");
}

/// One `pet-harness skills --workspace <ws>` run, as the JSON object it printed.
fn skills_document(workspace: &Path) -> Value {
    let output = Command::new(binary())
        .arg("skills")
        .arg("--workspace")
        .arg(workspace)
        // The declaration is process-wide state; a value left in this shell must not change what
        // the case is measuring.
        .env_remove(pet_tools::HOST_TOOLS_ENV)
        .output()
        .expect("run `pet-harness skills`");
    assert!(
        output.status.success(),
        "skills must exit 0, got {:?}: {}",
        output.status.code(),
        String::from_utf8_lossy(&output.stderr)
    );
    serde_json::from_slice(&output.stdout).expect("skills prints one JSON object")
}

fn verdict(document: &Value, skill: &str, name: &str) -> Value {
    let rows = document["skills"]
        .as_array()
        .expect("rows")
        .iter()
        .find(|row| row["name"] == serde_json::json!(skill))
        .unwrap_or_else(|| panic!("no row named {skill:?}: {document}"))
        .get("requires")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    rows.iter()
        .find(|row| {
            row["kind"] == serde_json::json!("tool") && row["name"] == serde_json::json!(name)
        })
        .unwrap_or_else(|| panic!("no tool row for {name}: {rows:?}"))
        .clone()
}

#[test]
fn the_binary_answers_requires_tools_instead_of_declining_to_check() {
    let workspace = temp_workspace("present-and-missing");
    write_skill(
        &workspace,
        "needs-tool",
        "name: needs-tool\ndescription: names one tool this build has and one it does not\n\
         requires-tools: exec.run, exec.absent",
    );

    let document = skills_document(&workspace);

    let present = verdict(&document, "needs-tool", "exec.run");
    assert_eq!(
        present["status"],
        serde_json::json!("present"),
        "`exec.run` is in this build's table: {present}"
    );

    let absent = verdict(&document, "needs-tool", "exec.absent");
    assert_eq!(
        absent["status"],
        serde_json::json!("missing"),
        "the table was handed over, so a tool that is not in it is missing: {absent}"
    );
    assert!(
        absent["reason"]
            .as_str()
            .unwrap_or_default()
            .contains("tool table"),
        "the reason says which table was consulted: {absent}"
    );

    // The whole catalog, not just this skill: nothing is left unanswered.
    let all = document["skills"].as_array().expect("rows");
    for row in all {
        for requirement in row["requires"].as_array().cloned().unwrap_or_default() {
            assert_ne!(
                requirement["status"],
                serde_json::json!("unverifiable"),
                "`pet-harness skills` still declined to answer: {requirement}"
            );
        }
    }

    let _ = std::fs::remove_dir_all(&workspace);
}
