//! Restored durable observations authorize edits without restoring repeat-read exposure.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

use serde_json::json;

use pet_kernel::canonical::sha256_digest;
use pet_kernel::event::Outcome;
use pet_kernel::ports::{Tool, ToolContext};
use pet_kernel::{CancelToken, Identity};
use pet_tools::{FsEdit, FsRead, RecoveredFileObservation};

static NEXT: AtomicU64 = AtomicU64::new(0);

fn temp_dir(label: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!(
        "pet-tools-durable-restore-{label}-{}-{}",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::SeqCst)
    ));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).expect("temp dir");
    dir
}

fn session(label: &str) -> String {
    format!(
        "session:durable-restore-{label}-{}",
        NEXT.fetch_add(1, Ordering::SeqCst)
    )
}

fn context(root: &Path, operation: &str, turn: &str, session: &str, branch: &str) -> ToolContext {
    ToolContext {
        identity: Identity::new("profile:p", "instance:i", 1, "backend:b", session, branch)
            .with_turn(turn)
            .with_operation(operation),
        workspace_root: root.to_path_buf(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    }
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

async fn read(ctx: &ToolContext, path: &Path) -> pet_kernel::ports::ToolExecution {
    let tool = FsRead::default();
    let prepared = tool
        .prepare(&json!({"path": display(path)}), ctx)
        .expect("prepare read");
    tool.execute(&prepared, ctx.clone(), CancelToken::new())
        .await
}

fn restore(
    root: &Path,
    session: &str,
    branch: &str,
    path: &Path,
    revision: String,
    truncated: bool,
) {
    pet_tools::restore_file_observations(
        session,
        branch,
        root,
        &[RecoveredFileObservation {
            normalized_path: display(path),
            revision,
            truncated,
        }],
    );
}

#[tokio::test]
async fn restored_observation_authorizes_edit_without_creating_repeat_exposure() {
    let dir = temp_dir("edit-no-exposure");
    let file = dir.join("note.txt");
    let body = "unique body\nsecond line\n";
    std::fs::write(&file, body).expect("fixture");
    let session = session("edit-no-exposure");
    let branch = "branch:br";
    restore(
        &dir,
        &session,
        branch,
        &file,
        sha256_digest(body.as_bytes()),
        false,
    );

    let read_ctx = context(&dir, "op:read", "turn:t1", &session, branch);
    let first = read(&read_ctx, &file).await;
    assert_eq!(first.outcome, Outcome::Succeeded, "{}", first.summary);
    let text = String::from_utf8(first.output.clone().expect("body")).expect("utf8");
    assert!(
        text.contains("unique body"),
        "restoring an observation must not create a repeat suppression: {text:?}"
    );

    let repeated = read(&read_ctx, &file).await;
    assert!(
        repeated.output.is_none(),
        "the live read that followed still establishes repeat suppression"
    );
    assert!(repeated.summary.contains("unchanged since the last read"));

    let edit_ctx = context(&dir, "op:edit", "turn:t1", &session, branch);
    let prepared = FsEdit
        .prepare(
            &json!({
                "path": display(&file),
                "oldText": "unique body",
                "newText": "edited body"
            }),
            &edit_ctx,
        )
        .expect("restored observation authorizes the edit");
    let edited = FsEdit
        .execute(&prepared, edit_ctx, CancelToken::new())
        .await;
    assert_eq!(edited.outcome, Outcome::Succeeded, "{}", edited.summary);
    assert_eq!(
        std::fs::read_to_string(&file).expect("edited file"),
        "edited body\nsecond line\n"
    );
    let _ = std::fs::remove_dir_all(&dir);
}

#[tokio::test]
async fn restored_stale_revision_still_refuses_an_externally_changed_file() {
    let dir = temp_dir("stale");
    let file = dir.join("note.txt");
    let original = "unique body\nsecond line\n";
    std::fs::write(&file, original).expect("fixture");
    let session = session("stale");
    let branch = "branch:br";
    restore(
        &dir,
        &session,
        branch,
        &file,
        sha256_digest(original.as_bytes()),
        false,
    );

    std::fs::write(&file, "changed by someone else\nsecond line\n").expect("external change");
    let edit_ctx = context(&dir, "op:edit", "turn:t1", &session, branch);
    let prepared = FsEdit
        .prepare(
            &json!({
                "path": display(&file),
                "oldText": "unique body",
                "newText": "edited body"
            }),
            &edit_ctx,
        )
        .expect("the recovered observation still authorizes an edit attempt");
    let edited = FsEdit
        .execute(&prepared, edit_ctx, CancelToken::new())
        .await;
    assert_eq!(edited.outcome, Outcome::Failed, "{edited:?}");
    assert!(
        edited.summary.contains("changed since"),
        "stale detection must compare against the recovered revision: {}",
        edited.summary
    );
    assert!(!edited.side_effect_started);
    assert_eq!(
        std::fs::read_to_string(&file).expect("file"),
        "changed by someone else\nsecond line\n"
    );
    let _ = std::fs::remove_dir_all(&dir);
}

#[tokio::test]
async fn restored_truncated_flag_survives_to_the_edit_summary() {
    let dir = temp_dir("truncated");
    let file = dir.join("note.txt");
    let body = "first line\nsecond line\n";
    std::fs::write(&file, body).expect("fixture");
    let session = session("truncated");
    let branch = "branch:br";
    restore(
        &dir,
        &session,
        branch,
        &file,
        sha256_digest(body.as_bytes()),
        true,
    );

    let edit_ctx = context(&dir, "op:edit", "turn:t1", &session, branch);
    let prepared = FsEdit
        .prepare(
            &json!({
                "path": display(&file),
                "oldText": "second line",
                "newText": "SECOND line"
            }),
            &edit_ctx,
        )
        .expect("recovered observation authorizes the edit");
    let edited = FsEdit
        .execute(&prepared, edit_ctx, CancelToken::new())
        .await;
    assert_eq!(edited.outcome, Outcome::Succeeded, "{}", edited.summary);
    assert!(
        edited
            .summary
            .contains("earlier read returned only a prefix"),
        "the recovered truncated flag must reach the tool answer: {}",
        edited.summary
    );
    let _ = std::fs::remove_dir_all(&dir);
}
