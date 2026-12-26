//! A replace that lands on a file which changed after the read must say so.
//!
//! The adversarial timeline is the one a person produces by saving in their editor while a
//! turn is running: the model reads the file, the file changes, the model writes. `fs.edit`
//! refuses that change outright, because its premise is that `oldText` is still on disk
//! (`read_ledger`, `MismatchClass::ContentChanged`). `fs.write` has no such premise — it
//! declares itself a replace — so the bytes it replaces cannot be refused without turning a
//! replace into an edit.
//!
//! What it must not do is stay silent. Before D4.5-A10 the answer was `wrote 15 bytes to …`
//! and nothing else: the user's just-saved content was gone, the record said the write
//! succeeded, and no reader could tell a planned replace from a destroyed edit. The facts
//! needed to tell them apart were already in the process (the read ledger's revision and the
//! digest of the version about to be replaced), which is what makes silence here a defect
//! rather than a limitation.

use std::path::{Path, PathBuf};

use serde_json::json;

use pet_kernel::canonical::sha256_digest;
use pet_kernel::event::Outcome;
use pet_kernel::ports::{Tool, ToolContext, ToolExecution};
use pet_kernel::{CancelToken, Identity};

use pet_tools::{FsRead, FsWrite};

const ORIGINAL: &str = "line-1 ORIGINAL\n";
const USER_SAVE: &str = "line-1 ORIGINAL\nUSER-ADDED-DO-NOT-LOSE\n";
const MODEL: &str = "MODEL-REPLACED\n";

fn workspace(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-concurrent-write-{label}-{}-{}",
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
        .with_turn("turn:concurrent")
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

async fn read(root: &Path, file: &Path) {
    let ctx = context(root, "operation:read");
    let tool = FsRead::default();
    let prepared = tool
        .prepare(&json!({"path": display(file)}), &ctx)
        .expect("prepare read");
    let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
    assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
}

async fn write(root: &Path, file: &Path, content: &str) -> ToolExecution {
    let ctx = context(root, "operation:write");
    let tool = FsWrite;
    let prepared = tool
        .prepare(&json!({"path": display(file), "content": content}), &ctx)
        .expect("prepare write");
    tool.execute(&prepared, ctx, CancelToken::new()).await
}

/// The reported defect. The model's read is followed by a save from outside, and the write
/// that lands afterwards destroys those bytes — which is allowed, because a replace is a
/// replace — but the answer must name the change instead of reporting a clean write.
#[tokio::test(flavor = "multi_thread")]
async fn a_write_that_replaces_a_change_made_after_the_read_states_the_change() {
    let root = workspace("states");
    let file = root.join("target.txt");
    std::fs::write(&file, ORIGINAL).expect("original");

    read(&root, &file).await;
    // The person saves their own edit while the turn is still running.
    std::fs::write(&file, USER_SAVE).expect("user save");

    let execution = write(&root, &file, MODEL).await;
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "a replace still replaces: {execution:?}"
    );
    assert_eq!(
        std::fs::read_to_string(&file).expect("file"),
        MODEL,
        "the write itself is unchanged: fs.write replaces"
    );
    assert!(
        execution
            .summary
            .contains("had changed since this session read it"),
        "the answer must not read as a clean write over an edit it destroyed: {}",
        execution.summary
    );
    let details = execution
        .details
        .as_ref()
        .and_then(|details| details.get("changedSinceRead"))
        .unwrap_or_else(|| panic!("the change must be a fact, not a sentence: {execution:?}"));
    assert_eq!(
        details["readRevision"],
        json!(sha256_digest(ORIGINAL.as_bytes())),
        "the revision the model saw is the one the report must name"
    );
    assert_eq!(
        details["replacedRevision"],
        json!(sha256_digest(USER_SAVE.as_bytes())),
        "the revision that was destroyed is the one the report must name"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// The control: the same read-then-write with nobody else touching the file says nothing
/// extra, because a write that states a change every time states nothing.
#[tokio::test(flavor = "multi_thread")]
async fn a_write_after_a_read_of_unchanged_content_says_nothing_extra() {
    let root = workspace("quiet");
    let file = root.join("target.txt");
    std::fs::write(&file, ORIGINAL).expect("original");

    read(&root, &file).await;
    let execution = write(&root, &file, MODEL).await;
    assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
    assert!(
        !execution.summary.contains("had changed since"),
        "an unmodified file must not be reported as a conflict: {}",
        execution.summary
    );
    assert!(
        execution
            .details
            .as_ref()
            .map(|details| details.get("changedSinceRead").is_none())
            .unwrap_or(true),
        "{execution:?}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// A second write in the same turn compares against what this turn wrote, not against the
/// read that predates it — otherwise every follow-up write to a file the model has read
/// would claim a concurrent edit that never happened.
#[tokio::test(flavor = "multi_thread")]
async fn a_second_write_of_the_same_session_is_not_reported_as_a_concurrent_change() {
    let root = workspace("second");
    let file = root.join("target.txt");
    std::fs::write(&file, ORIGINAL).expect("original");

    read(&root, &file).await;
    std::fs::write(&file, USER_SAVE).expect("user save");
    let first = write(&root, &file, "first pass\n").await;
    assert_eq!(first.outcome, Outcome::Succeeded, "{first:?}");
    assert!(
        first.summary.contains("had changed since"),
        "the first write lands on the user's version and must say so: {}",
        first.summary
    );

    let second = write(&root, &file, "second pass\n").await;
    assert_eq!(second.outcome, Outcome::Succeeded, "{second:?}");
    assert!(
        !second.summary.contains("had changed since"),
        "the session's own previous write is not somebody else's edit: {}",
        second.summary
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// A file this session never read has no revision to compare against, so there is nothing
/// to report — an unknown premise is not a conflict.
#[tokio::test(flavor = "multi_thread")]
async fn a_write_to_a_file_this_session_never_read_says_nothing_extra() {
    let root = workspace("unread");
    let file = root.join("fresh.txt");

    let execution = write(&root, &file, MODEL).await;
    assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
    assert!(
        !execution.summary.contains("had changed since"),
        "{}",
        execution.summary
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// `fs.write` is a replace, not an edit: even when another writer changes the file in the
/// before-publish window, the unconditional write still publishes (and does not turn the
/// replace into a false conflict). The conditional publisher is for `fs.edit` / `doc.replace`.
#[test]
fn an_unconditional_write_across_the_before_publish_window_still_publishes() {
    let root = workspace("publish-race-unconditional");
    let file = root.join("target.txt");
    std::fs::write(&file, ORIGINAL).expect("original");
    let ctx = context(&root, "operation:write-publish-race");
    let prepared = FsWrite
        .prepare(&json!({"path": display(&file), "content": MODEL}), &ctx)
        .expect("prepare write");

    let seam = pet_kernel::failpoint::arm(pet_kernel::failpoint::WRITE_BEFORE_PUBLISH);
    let thread_file = file.clone();
    let thread_ctx = ctx.clone();
    let worker = std::thread::spawn(move || {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("runtime");
        runtime.block_on(FsWrite.execute(&prepared, thread_ctx, CancelToken::new()))
    });
    let hit = seam.wait_hit(std::time::Duration::from_secs(10));
    if !hit {
        seam.release();
    }
    assert!(hit, "the write reached the before-publish window");
    std::fs::write(&thread_file, USER_SAVE).expect("third party write");
    seam.release();
    let execution = worker.join().expect("write thread");

    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "fs.write remains an unconditional replace: {:?} {}",
        execution,
        execution.summary
    );
    assert_eq!(
        std::fs::read_to_string(&file).expect("file"),
        MODEL,
        "the unconditional write publishes its bytes"
    );
    let _ = std::fs::remove_dir_all(&root);
}
