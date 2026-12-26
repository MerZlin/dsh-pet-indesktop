//! A write that cannot be published must not leave its staged bytes behind.
//!
//! `write_atomically` stages the whole file next to the target and then renames, so any
//! kill between the two leaves `.{name}.tmp-{pid}` — which [`sweep_dead_staging_files`]
//! reclaims on the next write into that directory, and which the L2 crash matrix depends
//! on. A **returned error** is a different case: the process is alive and knows the rename
//! failed, so nothing needs the staged file and nobody should have to find it. Before
//! D4.5-A10 the directory kept it: an adversarial run against a read-only target left
//! `.locked.txt.tmp-33864` holding the model's bytes in the user's workspace, and the
//! write's own answer said only `write failed: …`.
//!
//! The failure is reproduced here without an attribute or an ACL: a directory stands where
//! the target should be, so the publish fails the same way on Windows and Unix.

use std::path::{Path, PathBuf};

use serde_json::json;

use pet_kernel::event::{ErrorClass, Outcome};
use pet_kernel::ports::{Tool, ToolContext};
use pet_kernel::{CancelToken, Identity};

use pet_tools::FsWrite;

fn workspace(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-write-failure-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("workspace");
    root
}

fn context(root: &Path, operation: &str) -> ToolContext {
    ToolContext {
        identity: Identity::new(
            "profile:p",
            "instance:i",
            1,
            "backend:b",
            "session:s",
            "branch:br",
        )
        .with_turn("turn:write-failure")
        .with_operation(operation),
        workspace_root: root.to_path_buf(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    }
}

async fn write(root: &Path, file: &Path, content: &str) -> pet_kernel::ports::ToolExecution {
    let ctx = context(root, "operation:write");
    let tool = FsWrite;
    let prepared = tool
        .prepare(
            &json!({"path": pet_kernel::paths::display_path(file), "content": content}),
            &ctx,
        )
        .expect("prepare write");
    tool.execute(&prepared, ctx, CancelToken::new()).await
}

fn staging_files(directory: &Path, name: &str) -> Vec<String> {
    let prefix = format!(".{name}.");
    let mut names: Vec<String> = std::fs::read_dir(directory)
        .expect("directory lists")
        .filter_map(|entry| entry.ok())
        .map(|entry| entry.file_name().to_string_lossy().into_owned())
        .filter(|entry| entry.starts_with(&prefix) && entry.contains(".tmp-"))
        .collect();
    names.sort();
    names
}

/// The reported defect: the write fails, and the bytes it staged stay in the user's
/// directory under a name only this build understands.
#[tokio::test(flavor = "multi_thread")]
async fn a_write_that_cannot_be_published_leaves_no_staging_file() {
    let root = workspace("blocked");
    let target = root.join("blocked");
    // Where the file should be, a directory is — so the rename cannot land.
    std::fs::create_dir_all(&target).expect("a directory in the target's place");

    let execution = write(&root, &target, "half a document\n").await;
    assert_eq!(
        execution.outcome,
        Outcome::Failed,
        "a publish that cannot land is a failure, not a write: {execution:?}"
    );
    assert_eq!(
        execution.error_class,
        Some(ErrorClass::ExternalError),
        "{execution:?}"
    );
    assert!(
        execution.summary.starts_with("write failed:"),
        "the answer must say what failed: {}",
        execution.summary
    );
    assert!(!execution.side_effect_started, "{execution:?}");
    assert!(execution.execution_quiescent, "{execution:?}");

    let leftovers = staging_files(&root, "blocked");
    assert!(
        leftovers.is_empty(),
        "a failed publish must not leave its staged bytes in the workspace, found {leftovers:?}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// The control: a write that lands leaves no staging file either, so the assertion above
/// is about the failure and not about the staging mechanism in general.
#[tokio::test(flavor = "multi_thread")]
async fn a_write_that_lands_leaves_no_staging_file() {
    let root = workspace("clean");
    let target = root.join("note.txt");
    let execution = write(&root, &target, "hello\n").await;
    assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
    assert_eq!(
        std::fs::read_to_string(&target).expect("the file is published"),
        "hello\n"
    );
    let leftovers = staging_files(&root, "note.txt");
    assert!(leftovers.is_empty(), "found {leftovers:?}");
    let _ = std::fs::remove_dir_all(&root);
}

/// A failed publish removes its own staging file and leaves another writer's staging file
/// alone: the cleanup is by exact path, not by a glob over the directory.
#[tokio::test(flavor = "multi_thread")]
async fn a_failed_publish_removes_only_its_own_staging_file() {
    let root = workspace("only-own");
    let target = root.join("blocked");
    std::fs::create_dir_all(&target).expect("a directory in the target's place");
    let sentinel = pet_tools::unique_staging_path(&target);
    std::fs::write(&sentinel, b"another writer's staging").expect("sentinel");
    let sentinel_name = sentinel
        .file_name()
        .expect("name")
        .to_string_lossy()
        .into_owned();

    let execution = write(
        &root,
        &target,
        "half a document
",
    )
    .await;
    assert_eq!(execution.outcome, Outcome::Failed, "{execution:?}");
    assert_eq!(
        staging_files(&root, "blocked"),
        vec![sentinel_name],
        "only the failed write's own staging file is cleaned up"
    );
    assert_eq!(
        std::fs::read(&sentinel).expect("sentinel survives"),
        b"another writer's staging"
    );
    let _ = std::fs::remove_dir_all(&root);
}
