//! A successful `fs.write` leaves the session with an equivalent read state.
//!
//! Writing a file is the strongest possible observation of its current bytes, so an
//! immediately following `fs.edit` must not demand a redundant `fs.read`. The record
//! still carries the digest of what was written, so an external change after the write
//! is refused exactly like one after a read.

use std::path::{Path, PathBuf};

use serde_json::{json, Value};

use pet_kernel::canonical::sha256_digest;
use pet_kernel::event::{ErrorClass, Outcome};
use pet_kernel::ports::{Tool, ToolContext, ToolExecution};
use pet_kernel::{CancelToken, Identity};

use pet_tools::{FsEdit, FsRead, FsWrite};

fn workspace(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-write-then-edit-{label}-{}-{}",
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
        .with_turn("turn:write-edit")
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

fn output_json(execution: &ToolExecution) -> Value {
    serde_json::from_slice(execution.output.as_deref().unwrap_or(b"{}"))
        .unwrap_or_else(|_| json!({}))
}

async fn write(ctx: &ToolContext, path: &Path, content: &str) -> ToolExecution {
    let tool = FsWrite;
    let prepared = tool
        .prepare(&json!({"path": display(path), "content": content}), ctx)
        .expect("prepare write");
    tool.execute(&prepared, ctx.clone(), CancelToken::new())
        .await
}

async fn read(ctx: &ToolContext, path: &Path) -> ToolExecution {
    let tool = FsRead::default();
    let prepared = tool
        .prepare(&json!({"path": display(path)}), ctx)
        .expect("prepare read");
    tool.execute(&prepared, ctx.clone(), CancelToken::new())
        .await
}

async fn edit(
    ctx: &ToolContext,
    path: &Path,
    old_text: &str,
    new_text: &str,
) -> Result<ToolExecution, pet_kernel::ports::ToolError> {
    let tool = FsEdit;
    let prepared = tool.prepare(
        &json!({
            "path": display(path),
            "oldText": old_text,
            "newText": new_text
        }),
        ctx,
    )?;
    Ok(tool
        .execute(&prepared, ctx.clone(), CancelToken::new())
        .await)
}

#[tokio::test(flavor = "multi_thread")]
async fn write_then_edit_succeeds_without_a_prior_read() {
    let root = workspace("fresh");
    let file = root.join("note.txt");
    let ctx = context(&root, "operation:write-then-edit");

    let written = write(&ctx, &file, "alpha\nbeta\n").await;
    assert_eq!(written.outcome, Outcome::Succeeded, "{}", written.summary);

    let edited = edit(&ctx, &file, "beta", "BETA")
        .await
        .expect("an edit right after our own write must not need a read");
    assert_eq!(edited.outcome, Outcome::Succeeded, "{}", edited.summary);
    assert_eq!(
        std::fs::read_to_string(&file).expect("file"),
        "alpha\nBETA\n"
    );
    let report = output_json(&edited);
    assert_eq!(
        report["revisionBefore"],
        json!(sha256_digest(b"alpha\nbeta\n")),
        "the edit must compare against the content the write confirmed"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread")]
async fn overwrite_then_edit_succeeds_without_a_read_record() {
    let root = workspace("overwrite");
    let file = root.join("note.txt");
    std::fs::write(&file, "old content\n").expect("fixture");
    let ctx = context(&root, "operation:overwrite-then-edit");

    let written = write(&ctx, &file, "new content\n").await;
    assert_eq!(written.outcome, Outcome::Succeeded, "{}", written.summary);

    let edited = edit(&ctx, &file, "new", "latest")
        .await
        .expect("prepare edit after overwrite");
    assert_eq!(edited.outcome, Outcome::Succeeded, "{}", edited.summary);
    assert_eq!(
        std::fs::read_to_string(&file).expect("file"),
        "latest content\n"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread")]
async fn write_then_external_change_then_edit_is_refused() {
    let root = workspace("stale-after-write");
    let file = root.join("note.txt");
    let ctx = context(&root, "operation:stale-after-write");

    let written = write(&ctx, &file, "alpha\nbeta\n").await;
    assert_eq!(written.outcome, Outcome::Succeeded, "{}", written.summary);

    std::fs::write(&file, "alpha\nbeta\nchanged by someone else\n").expect("external write");
    let execution = edit(&ctx, &file, "beta", "BETA")
        .await
        .expect("record exists, so prepare passes");
    assert_eq!(execution.outcome, Outcome::Failed);
    assert_eq!(execution.error_class, Some(ErrorClass::InvalidInput));
    assert!(
        execution.summary.contains("changed"),
        "got {:?}",
        execution.summary
    );
    assert!(!execution.side_effect_started);
    assert_eq!(
        std::fs::read_to_string(&file).expect("file"),
        "alpha\nbeta\nchanged by someone else\n",
        "the other writer's content must survive"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread")]
async fn read_then_external_change_then_edit_is_still_refused() {
    let root = workspace("stale-after-read");
    let file = root.join("note.txt");
    std::fs::write(&file, "alpha\nbeta\n").expect("fixture");
    let ctx = context(&root, "operation:stale-after-read");

    let read_result = read(&ctx, &file).await;
    assert_eq!(
        read_result.outcome,
        Outcome::Succeeded,
        "{}",
        read_result.summary
    );

    std::fs::write(&file, "alpha\nbeta\nexternal\n").expect("external write");
    let execution = edit(&ctx, &file, "beta", "BETA")
        .await
        .expect("record exists, so prepare passes");
    assert_eq!(execution.outcome, Outcome::Failed);
    assert_eq!(execution.error_class, Some(ErrorClass::InvalidInput));
    assert!(
        execution.summary.contains("changed"),
        "got {:?}",
        execution.summary
    );
    assert!(!execution.side_effect_started);
    assert_eq!(
        std::fs::read_to_string(&file).expect("file"),
        "alpha\nbeta\nexternal\n"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread")]
async fn write_then_wrong_old_text_still_fails() {
    let root = workspace("wrong-old-text");
    let file = root.join("note.txt");
    let ctx = context(&root, "operation:wrong-old-text");

    let written = write(&ctx, &file, "alpha\nbeta\n").await;
    assert_eq!(written.outcome, Outcome::Succeeded, "{}", written.summary);

    let execution = edit(&ctx, &file, "not in the file", "x")
        .await
        .expect("prepare edit");
    assert_eq!(execution.outcome, Outcome::Failed);
    assert_eq!(execution.error_class, Some(ErrorClass::InvalidInput));
    assert!(
        execution.summary.contains('0'),
        "got {:?}",
        execution.summary
    );
    assert!(!execution.side_effect_started);
    assert_eq!(
        std::fs::read_to_string(&file).expect("file"),
        "alpha\nbeta\n"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// The revision check in `execute` and the rename are two steps. A third party writes in
/// that window (reached deterministically at `WRITE_BEFORE_PUBLISH`): the conditional
/// publish must re-check the approved revision and preserve the newer bytes instead of
/// replacing them with an edit derived from stale content.
#[test]
fn edit_conflict_in_the_before_publish_window_preserves_the_third_party_version() {
    let root = workspace("publish-race");
    let file = root.join("note.txt");
    std::fs::write(&file, "alpha\nbeta\n").expect("fixture");
    let ctx = context(&root, "operation:edit-publish-race");
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .expect("runtime");
    let read_result = runtime.block_on(read(&ctx, &file));
    assert_eq!(
        read_result.outcome,
        Outcome::Succeeded,
        "{}",
        read_result.summary
    );
    let prepared = FsEdit
        .prepare(
            &json!({
                "path": display(&file),
                "oldText": "beta",
                "newText": "BETA"
            }),
            &ctx,
        )
        .expect("prepare edit");

    let seam = pet_kernel::failpoint::arm(pet_kernel::failpoint::WRITE_BEFORE_PUBLISH);
    let thread_file = file.clone();
    let thread_ctx = ctx.clone();
    let worker = std::thread::spawn(move || {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("runtime");
        runtime.block_on(FsEdit.execute(&prepared, thread_ctx, CancelToken::new()))
    });
    let hit = seam.wait_hit(std::time::Duration::from_secs(10));
    if !hit {
        seam.release();
    }
    assert!(hit, "the edit reached the before-publish window");
    std::fs::write(&thread_file, "alpha\nbeta\nthird party save\n").expect("third party write");
    seam.release();
    let execution = worker.join().expect("edit thread");

    assert_eq!(
        execution.outcome,
        Outcome::Failed,
        "a changed revision must be refused, not overwrite the third-party save: {}",
        execution.summary
    );
    assert_eq!(execution.error_class, Some(ErrorClass::InvalidInput));
    assert!(
        execution.summary.contains("changed")
            || execution.summary.contains("conflict")
            || execution.summary.contains("revision")
            || execution.summary.contains("preserved"),
        "the answer must state the conflict: {:?}",
        execution.summary
    );
    assert!(!execution.side_effect_started, "{execution:?}");
    assert_eq!(
        std::fs::read_to_string(&file).expect("file"),
        "alpha\nbeta\nthird party save\n",
        "the third party's version must survive the refused edit"
    );
    let staging: Vec<String> = std::fs::read_dir(&root)
        .expect("dir")
        .flatten()
        .map(|entry| entry.file_name().to_string_lossy().into_owned())
        .filter(|name| name.starts_with(".note.txt.") && name.contains(".tmp-"))
        .collect();
    assert!(
        staging.is_empty(),
        "a refused conditional publish leaves no staging file: {staging:?}"
    );
    let _ = std::fs::remove_dir_all(&root);
}
