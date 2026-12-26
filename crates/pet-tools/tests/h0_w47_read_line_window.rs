//! `fs.read` addresses a file by **lines**, and its answer is numbered (P1-6).
//!
//! The byte window this replaces had two costs that only show up in a real turn. A model had to
//! name a byte count — a unit it cannot see, so the same call read sixty lines of prose or one
//! minified line — and the answer came back as bare bytes, so quoting "the line where it breaks"
//! meant counting lines by hand. Both halves are pinned here: the window is lines, every line
//! the answer carries is prefixed with its own real number, and truncation says how many lines
//! came back, which lines they were, how many the file has, and which `startLine` continues.
//!
//! The staging-file sweep of `write_atomically` (P1-5) is here too because it is the other half
//! of "a tool must not leave garbage behind": a kill between "staged" and "published" used to
//! leave `.{name}.tmp-{pid}` forever, and the rule for reclaiming one has to be strict enough
//! that it never deletes a neighbour's file.

use std::path::{Path, PathBuf};

use serde_json::json;

use pet_kernel::event::Outcome;
use pet_kernel::ports::{Tool, ToolContext};
use pet_kernel::{CancelToken, Identity};

use pet_tools::{FsRead, HostTools, HostWiring, ReadLimits};

fn context(root: &Path, operation: &str) -> ToolContext {
    scoped_context(root, operation, "turn:t1", "session:s", "branch:br")
}

fn scoped_context(
    root: &Path,
    operation: &str,
    turn: &str,
    session: &str,
    branch: &str,
) -> ToolContext {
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

fn temp_dir(label: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!(
        "pet-tools-w47-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).expect("temp dir");
    dir
}

fn normalized(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

/// Runs one `fs.read` and answers with what the caller can see: the execution and its details.
async fn read(ctx: &ToolContext, arguments: serde_json::Value) -> pet_kernel::ports::ToolExecution {
    let prepared = FsRead::default()
        .prepare(&arguments, ctx)
        .unwrap_or_else(|error| panic!("{arguments} must prepare: {}", error.message));
    FsRead::default()
        .execute(&prepared, ctx.clone(), CancelToken::new())
        .await
}

/// The `(number, text)` pairs an answer carries, off the `{line}→{text}` prefix.
fn numbered(execution: &pet_kernel::ports::ToolExecution) -> Vec<(u64, String)> {
    let text = execution
        .output
        .clone()
        .map(|bytes| String::from_utf8(bytes).expect("the answer is UTF-8"))
        .unwrap_or_default();
    text.split('\n')
        .filter(|line| !line.is_empty())
        .map(|line| {
            let (number, content) = line
                .split_once('\u{2192}')
                .unwrap_or_else(|| panic!("every line carries its number: {line:?}"));
            (
                number
                    .parse::<u64>()
                    .unwrap_or_else(|_| panic!("the prefix is a plain number: {line:?}")),
                content.to_string(),
            )
        })
        .collect()
}

// ---------------------------------------------------------------------------
// 1. A small file is read whole, with real numbers in front of every line.
// ---------------------------------------------------------------------------

#[tokio::test]
async fn a_small_file_is_read_whole_with_its_real_line_numbers() {
    let dir = temp_dir("whole");
    let file = dir.join("note.txt");
    std::fs::write(&file, "first line\nsecond line\nthird line\n").expect("fixture");
    let ctx = context(&dir, "operation:read-whole");

    let execution = read(&ctx, json!({"path": normalized(&file)})).await;
    assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
    assert!(!execution.truncated, "{}", execution.summary);
    assert_eq!(
        numbered(&execution),
        vec![
            (1, "first line".to_string()),
            (2, "second line".to_string()),
            (3, "third line".to_string()),
        ],
        "the first line is line 1 and the arrow is U+2192: {}",
        execution.summary
    );
    // No padding: the number is followed by the arrow and nothing else, so a line copied out of
    // the answer and pasted into `fs.edit` does not carry invisible spaces.
    let text = String::from_utf8(execution.output.clone().expect("text")).expect("utf8");
    assert!(text.starts_with("1\u{2192}first line\n"), "{text:?}");

    let details = execution.details.clone().expect("details");
    assert_eq!(details["startLine"], json!(1), "{details}");
    assert_eq!(details["endLine"], json!(3), "{details}");
    assert_eq!(details["linesReturned"], json!(3), "{details}");
    assert_eq!(details["totalLines"], json!(3), "{details}");
    assert_eq!(details["eof"], json!(true), "{details}");
    assert_eq!(details["nextStartLine"], json!(null), "{details}");
    assert_eq!(details["continuation"], json!(null), "{details}");
    let _ = std::fs::remove_dir_all(&dir);
}

#[tokio::test]
async fn repeat_read_omits_body_and_reports_file_facts() {
    let dir = temp_dir("repeat");
    let file = dir.join("note.txt");
    let body = "unique body\nsecond line\n";
    std::fs::write(&file, body).expect("fixture");
    let ctx = context(&dir, "operation:repeat");
    let args = json!({"path": normalized(&file)});
    let first = read(&ctx, args.clone()).await;
    assert_eq!(numbered(&first).len(), 2);
    assert!(numbered(&first)[0].1.contains("unique body"));

    for count in 2..=3 {
        let again = read(&ctx, args.clone()).await;
        assert_eq!(again.outcome, Outcome::Succeeded);
        assert!(again.output.is_none(), "repeat read carried the file body");
        assert!(!again.summary.contains("unique body"));
        assert!(again.summary.contains("unchanged since the last read"));
        let details = again.details.expect("file facts");
        assert_eq!(
            details["revision"],
            pet_kernel::canonical::sha256_digest(body.as_bytes())
        );
        assert_eq!(details["totalBytes"], body.len());
        assert_eq!(details["totalLines"], 2);
        assert_eq!(details["readCount"], count);
        println!("{}", again.summary);
    }
    let edit = pet_tools::FsEdit;
    let edit_ctx = context(&dir, "operation:edit-after-repeat");
    let prepared = edit
        .prepare(
            &json!({"path": normalized(&file), "oldText": "unique body", "newText": "edited body"}),
            &edit_ctx,
        )
        .expect("repeat read still authorizes a revision-bound edit");
    let edited = edit.execute(&prepared, edit_ctx, CancelToken::new()).await;
    assert_eq!(edited.outcome, Outcome::Succeeded, "{}", edited.summary);
    assert_eq!(
        std::fs::read_to_string(&file).unwrap(),
        "edited body\nsecond line\n"
    );
    assert_eq!(numbered(&read(&ctx, args).await)[0].1, "edited body");
    let _ = std::fs::remove_dir_all(&dir);
}

#[tokio::test]
async fn a_new_turn_receives_the_body_again_for_the_same_read_arguments() {
    let dir = temp_dir("new-turn");
    let file = dir.join("note.txt");
    let body = "unique body\nsecond line\n";
    std::fs::write(&file, body).expect("fixture");
    let first_turn = scoped_context(&dir, "op:1", "turn:t1", "session:new-turn", "branch:br");
    let next_turn = scoped_context(&dir, "op:1", "turn:t2", "session:new-turn", "branch:br");
    let args = json!({"path": normalized(&file)});

    let first = read(&first_turn, args.clone()).await;
    assert_eq!(numbered(&first)[0].1, "unique body");
    let repeated = read(&first_turn, args.clone()).await;
    assert!(repeated.output.is_none(), "same context repeat stays short");
    assert!(repeated.summary.contains("unchanged since the last read"));

    let fresh = read(&next_turn, args.clone()).await;
    assert_eq!(fresh.outcome, Outcome::Succeeded, "{fresh:?}");
    assert_eq!(
        numbered(&fresh)[0].1,
        "unique body",
        "a new turn must receive the body again: {}",
        fresh.summary
    );
    let repeated_again = read(&next_turn, args).await;
    assert!(
        repeated_again.output.is_none(),
        "repeats within the new turn are still short"
    );
    let _ = std::fs::remove_dir_all(&dir);
}

#[tokio::test]
async fn compaction_invalidation_returns_the_body_and_keeps_the_observed_revision() {
    let dir = temp_dir("compaction-invalidation");
    let file = dir.join("note.txt");
    std::fs::write(&file, "unique body\nsecond line\n").expect("fixture");
    let session = "session:compaction-invalidation";
    let ctx = scoped_context(&dir, "op:read", "turn:t1", session, "branch:br");
    let args = json!({"path": normalized(&file)});
    assert_eq!(
        numbered(&read(&ctx, args.clone()).await)[0].1,
        "unique body"
    );
    assert!(read(&ctx, args.clone()).await.output.is_none());

    // An actual compaction cut folds the delivered body behind the summary.
    pet_tools::invalidate_read_exposure(session, "branch:br");

    let restored = read(&ctx, args).await;
    assert_eq!(restored.outcome, Outcome::Succeeded, "{restored:?}");
    assert_eq!(
        numbered(&restored)[0].1,
        "unique body",
        "the same arguments must deliver the body again: {}",
        restored.summary
    );

    // The observation survived the exposure drop: edit still sees the revision the
    // session read, so an external change is caught as stale instead of authorized.
    std::fs::write(&file, "changed by someone else\nsecond line\n").expect("external change");
    let edit_ctx = scoped_context(&dir, "op:edit", "turn:t1", session, "branch:br");
    let prepared = pet_tools::FsEdit
        .prepare(
            &json!({
                "path": normalized(&file),
                "oldText": "unique body",
                "newText": "edited body"
            }),
            &edit_ctx,
        )
        .expect("the observed revision still authorizes an edit attempt");
    let edited = pet_tools::FsEdit
        .execute(&prepared, edit_ctx, CancelToken::new())
        .await;
    assert_eq!(edited.outcome, Outcome::Failed, "{edited:?}");
    assert!(
        edited.summary.contains("changed since"),
        "stale detection must still compare against the observed revision: {}",
        edited.summary
    );
    let _ = std::fs::remove_dir_all(&dir);
}

#[tokio::test]
async fn invalidation_keeps_the_observation_for_an_edit_without_a_second_read() {
    let dir = temp_dir("invalidation-edit");
    let file = dir.join("note.txt");
    std::fs::write(&file, "unique body\nsecond line\n").expect("fixture");
    let session = "session:invalidation-edit";
    let ctx = scoped_context(&dir, "op:read", "turn:t1", session, "branch:br");
    let args = json!({"path": normalized(&file)});
    assert_eq!(
        numbered(&read(&ctx, args.clone()).await)[0].1,
        "unique body"
    );
    assert!(read(&ctx, args).await.output.is_none());

    pet_tools::invalidate_read_exposure(session, "branch:br");

    let edit_ctx = scoped_context(&dir, "op:edit", "turn:t1", session, "branch:br");
    let prepared = pet_tools::FsEdit
        .prepare(
            &json!({
                "path": normalized(&file),
                "oldText": "unique body",
                "newText": "edited body"
            }),
            &edit_ctx,
        )
        .expect("dropping the exposure must not drop the file observation");
    let edited = pet_tools::FsEdit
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
async fn path_invalidation_only_drops_the_exposure_it_targets() {
    let dir = temp_dir("path-invalidation");
    let first_file = dir.join("a.txt");
    let second_file = dir.join("b.txt");
    std::fs::write(&first_file, "alpha body\n").expect("fixture a");
    std::fs::write(&second_file, "beta body\n").expect("fixture b");
    let session = "session:path-invalidation";
    let ctx = scoped_context(&dir, "op:read", "turn:t1", session, "branch:br");
    let first_args = json!({"path": normalized(&first_file)});
    let second_args = json!({"path": normalized(&second_file)});
    assert_eq!(
        numbered(&read(&ctx, first_args.clone()).await)[0].1,
        "alpha body"
    );
    assert_eq!(
        numbered(&read(&ctx, second_args.clone()).await)[0].1,
        "beta body"
    );
    assert!(read(&ctx, first_args.clone()).await.output.is_none());
    assert!(read(&ctx, second_args.clone()).await.output.is_none());

    pet_tools::invalidate_read_exposure_at(&ctx, &normalized(&first_file));

    assert_eq!(
        numbered(&read(&ctx, first_args).await)[0].1,
        "alpha body",
        "the invalidated path delivers its body again"
    );
    assert!(
        read(&ctx, second_args).await.output.is_none(),
        "an unrelated path keeps its repeat suppression"
    );
    let _ = std::fs::remove_dir_all(&dir);
}

#[tokio::test]
async fn external_change_returns_new_body_and_still_refuses_a_stale_edit() {
    let dir = temp_dir("external-change");
    let file = dir.join("note.txt");
    std::fs::write(&file, "old\n").expect("fixture");
    let session = "session:external-change";
    let ctx = scoped_context(&dir, "op:read", "turn:t1", session, "branch:br");
    let args = json!({"path": normalized(&file)});
    assert_eq!(
        numbered(&read(&ctx, args.clone()).await),
        vec![(1, "old".into())]
    );
    assert!(read(&ctx, args.clone()).await.output.is_none());

    std::fs::write(&file, "new\n").expect("external change");

    let edit_ctx = scoped_context(&dir, "op:edit", "turn:t1", session, "branch:br");
    let prepared = pet_tools::FsEdit
        .prepare(
            &json!({
                "path": normalized(&file),
                "oldText": "old",
                "newText": "edited"
            }),
            &edit_ctx,
        )
        .expect("the prior read still authorizes an edit attempt");
    let edited = pet_tools::FsEdit
        .execute(&prepared, edit_ctx, CancelToken::new())
        .await;
    assert_eq!(edited.outcome, Outcome::Failed, "{edited:?}");
    assert!(
        edited.summary.contains("changed since"),
        "{}",
        edited.summary
    );

    let fresh = read(&ctx, args).await;
    assert_eq!(
        numbered(&fresh),
        vec![(1, "new".into())],
        "an external modification always yields the new body: {}",
        fresh.summary
    );
    let _ = std::fs::remove_dir_all(&dir);
}

#[tokio::test]
async fn repeat_read_returns_new_content_after_edit_at_same_size() {
    let dir = temp_dir("changed");
    let file = dir.join("note.txt");
    let ctx = context(&dir, "operation:changed");
    let args = json!({"path": normalized(&file)});
    std::fs::write(&file, "old\n").expect("fixture");
    assert_eq!(
        numbered(&read(&ctx, args.clone()).await),
        vec![(1, "old".into())]
    );
    std::fs::write(&file, "new\n").expect("changed fixture");
    assert_eq!(numbered(&read(&ctx, args).await), vec![(1, "new".into())]);
    let _ = std::fs::remove_dir_all(&dir);
}

#[tokio::test]
async fn repeat_read_returns_content_when_either_window_parameter_changes() {
    let dir = temp_dir("window-change");
    let file = dir.join("note.txt");
    std::fs::write(&file, "one\ntwo\nthree\n").expect("fixture");
    let ctx = context(&dir, "operation:window-change");
    for (start, count, expected) in [(1, 1, "one"), (2, 1, "two"), (2, 2, "two"), (1, 1, "one")] {
        let execution = read(
            &ctx,
            json!({"path": normalized(&file), "startLine": start, "lineCount": count}),
        )
        .await;
        let lines = numbered(&execution);
        assert_eq!(lines.len(), count);
        assert_eq!(lines[0], (start, expected.into()));
    }
    let _ = std::fs::remove_dir_all(&dir);
}

#[tokio::test]
async fn repeat_read_keeps_the_same_fingerprint_as_the_count_increases() {
    let dir = temp_dir("repeat-stop");
    let file = dir.join("note.txt");
    std::fs::write(&file, "unique body\n").expect("fixture");
    let tool = FsRead::default();
    let mut digests = Vec::new();
    for attempt in 1..=4 {
        let ctx = context(&dir, &format!("operation:read-{attempt}"));
        let prepared = tool
            .prepare(&json!({"path": normalized(&file)}), &ctx)
            .expect("prepare");
        assert!(tool.recheck(&prepared, &ctx).expect("recheck").matched);
        let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
        assert_eq!(execution.outcome, Outcome::Succeeded);
        assert_eq!(execution.output.is_some(), attempt == 1);
        digests.push(execution.progress_digest());
    }
    assert_ne!(digests[0], digests[1]);
    assert_eq!(digests[1], digests[2]);
    assert_eq!(digests[2], digests[3]);
    let _ = std::fs::remove_dir_all(&dir);
}

/// A last line without a trailing newline is a line, and it has a number.
#[tokio::test]
async fn a_file_without_a_final_newline_has_no_phantom_line() {
    let dir = temp_dir("no-final-newline");
    let file = dir.join("tail.txt");
    std::fs::write(&file, "one\ntwo").expect("fixture");
    let ctx = context(&dir, "operation:read-tail");

    let execution = read(&ctx, json!({"path": normalized(&file)})).await;
    assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
    assert_eq!(
        numbered(&execution),
        vec![(1, "one".to_string()), (2, "two".to_string())],
        "{}",
        execution.summary
    );
    let details = execution.details.clone().expect("details");
    assert_eq!(
        details["totalLines"],
        json!(2),
        "an unterminated last line is one line, not two: {details}"
    );
    assert_eq!(details["eof"], json!(true), "{details}");
    let _ = std::fs::remove_dir_all(&dir);
}

/// An empty file has no lines at all: not one empty line, and no `startLine` that reaches it.
#[tokio::test]
async fn an_empty_file_has_no_lines_and_says_so() {
    let dir = temp_dir("empty");
    let file = dir.join("empty.txt");
    std::fs::write(&file, "").expect("fixture");
    let ctx = context(&dir, "operation:read-empty");

    let execution = read(&ctx, json!({"path": normalized(&file)})).await;
    assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
    assert!(!execution.truncated, "{}", execution.summary);
    assert!(numbered(&execution).is_empty(), "no line to carry");
    let details = execution.details.clone().expect("details");
    assert_eq!(details["totalLines"], json!(0), "{details}");
    assert_eq!(details["linesReturned"], json!(0), "{details}");
    assert_eq!(details["nextStartLine"], json!(null), "{details}");
    assert!(
        execution.summary.contains("empty"),
        "the sentence says the file is empty rather than that the request missed: {}",
        execution.summary
    );
    let _ = std::fs::remove_dir_all(&dir);
}

// ---------------------------------------------------------------------------
// 2. startLine + lineCount open a window whose first line is the one asked for.
// ---------------------------------------------------------------------------

#[tokio::test]
async fn a_window_starts_at_the_line_it_was_asked_for() {
    let dir = temp_dir("window");
    let file = dir.join("lines.txt");
    let body: String = (1..=20).map(|line| format!("line {line:02}\n")).collect();
    std::fs::write(&file, &body).expect("fixture");
    let ctx = context(&dir, "operation:read-window");

    let execution = read(
        &ctx,
        json!({"path": normalized(&file), "startLine": 8, "lineCount": 3}),
    )
    .await;
    assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
    assert_eq!(
        numbered(&execution),
        vec![
            (8, "line 08".to_string()),
            (9, "line 09".to_string()),
            (10, "line 10".to_string()),
        ],
        "the first line of the window is the startLine asked for: {}",
        execution.summary
    );
    let details = execution.details.clone().expect("details");
    assert_eq!(details["startLine"], json!(8), "{details}");
    assert_eq!(details["endLine"], json!(10), "{details}");
    assert_eq!(details["totalLines"], json!(20), "{details}");
    assert_eq!(details["nextStartLine"], json!(11), "{details}");
    assert_eq!(
        details["continuation"]["arguments"]["startLine"],
        json!(11),
        "the continuation is the next line, as a call: {details}"
    );
    // Three lines of twenty: the answer says so, and says where the rest begins.
    assert!(execution.truncated, "{}", execution.summary);
    assert!(
        execution
            .summary
            .contains("continue with fs.read startLine=11"),
        "the model is told the exact call: {}",
        execution.summary
    );
    assert!(
        execution.summary.contains("3 line(s)") && execution.summary.contains("20"),
        "and how many lines it got out of how many: {}",
        execution.summary
    );
    let _ = std::fs::remove_dir_all(&dir);
}

/// The answer's ceilings still bound it when `lineCount` does not, and the truncation says which
/// ceiling arrived first and which line continues — the exact sentence a model has to be able to
/// act on.
///
/// The numbers come out of the answer itself (`maxChars`/`maxTokens`/`limitHit`), not out of this
/// test: a test that hard-coded them would keep passing while the tool declared one pair and cut
/// by another, which is the "two numbers about one answer" failure the pair exists to end.
#[tokio::test]
async fn a_budget_truncation_names_the_line_to_continue_from() {
    let dir = temp_dir("budget");
    let file = dir.join("bulk.txt");
    let body: String = (1..=2000)
        .map(|line| format!("{line:04} {}\n", "y".repeat(120)))
        .collect();
    std::fs::write(&file, &body).expect("fixture");
    let ctx = context(&dir, "operation:read-budget");

    let execution = read(&ctx, json!({"path": normalized(&file)})).await;
    assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
    assert!(execution.truncated, "{}", execution.summary);
    let details = execution.details.clone().expect("details");
    let max_chars = details["maxChars"]
        .as_u64()
        .expect("the answer states the character ceiling it was read under");
    let carried = execution
        .output
        .as_deref()
        .map(|bytes| String::from_utf8_lossy(bytes).chars().count() as u64)
        .unwrap_or(0);
    assert!(
        carried <= max_chars,
        "the answer stays inside the ceiling it declares: {carried} of {max_chars}"
    );
    assert!(
        carried + 200 > max_chars,
        "and uses it, instead of answering with a token line: {carried} of {max_chars}"
    );
    assert_eq!(
        details["limitHit"],
        json!("max_chars"),
        "120-byte lines are one byte per character, so the character ceiling is the one that \
         arrives first for them: {details}"
    );
    let end = details["endLine"].as_u64().expect("a last line");
    let next = details["nextStartLine"].as_u64().expect("a next line");
    assert_eq!(
        next,
        end + 1,
        "the pointer is the line after the last: {details}"
    );
    assert_eq!(details["totalLines"], json!(2000), "{details}");
    assert_eq!(details["linesReturned"], json!(end), "{details}");
    assert!(
        execution
            .summary
            .contains(&format!("continue with fs.read startLine={next}")),
        "the summary names the continuation exactly: {}",
        execution.summary
    );
    assert!(
        execution.summary.contains("max_chars")
            && execution.summary.contains(&max_chars.to_string()),
        "and the ceiling that ended it, with its number: {}",
        execution.summary
    );
    assert!(
        execution.summary.contains("2000"),
        "and the file's own line count, so the reader knows the size of what is left: {}",
        execution.summary
    );

    // Following the pointer picks up exactly the next unread line.
    let second = read(&ctx, json!({"path": normalized(&file), "startLine": next})).await;
    let lines = numbered(&second);
    assert_eq!(
        lines.first().map(|(number, _)| *number),
        Some(next),
        "the continuation window starts at the line the summary named"
    );
    let _ = std::fs::remove_dir_all(&dir);
}

// ---------------------------------------------------------------------------
// 3. A startLine past the end is honest, not a silent empty answer.
// ---------------------------------------------------------------------------

#[tokio::test]
async fn a_start_past_the_end_says_where_the_file_ends() {
    let dir = temp_dir("past-end");
    let file = dir.join("short.txt");
    std::fs::write(&file, "only line\n").expect("fixture");
    let ctx = context(&dir, "operation:read-past-end");

    let execution = read(&ctx, json!({"path": normalized(&file), "startLine": 40})).await;
    assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
    assert!(
        numbered(&execution).is_empty(),
        "there is no line 40, so nothing is carried"
    );
    assert!(!execution.truncated, "nothing was withheld either");
    let details = execution.details.clone().expect("details");
    assert_eq!(details["linesReturned"], json!(0), "{details}");
    assert_eq!(details["totalLines"], json!(1), "{details}");
    assert_eq!(details["nextStartLine"], json!(null), "{details}");
    assert!(
        execution.summary.contains("1 line") && execution.summary.contains("past"),
        "the sentence says how many lines the file has and that 40 is past them: {}",
        execution.summary
    );
    let _ = std::fs::remove_dir_all(&dir);
}

/// The retired byte spelling is refused, and the refusal names the live one.
#[tokio::test]
async fn a_byte_window_argument_is_refused_with_the_line_names() {
    let dir = temp_dir("retired");
    let file = dir.join("note.txt");
    std::fs::write(&file, "hello\n").expect("fixture");
    let ctx = context(&dir, "operation:read-retired");

    for arguments in [
        json!({"path": normalized(&file), "offset": 0}),
        json!({"path": normalized(&file), "limit": 10}),
        json!({"path": normalized(&file), "offset": 0, "limit": 10}),
    ] {
        let error = FsRead::default()
            .prepare(&arguments, &ctx)
            .expect_err(&format!("{arguments} must be refused"));
        assert!(
            error.message.contains("startLine") && error.message.contains("lineCount"),
            "the refusal points at the arguments to use instead: {}",
            error.message
        );
    }
    let _ = std::fs::remove_dir_all(&dir);
}

// ---------------------------------------------------------------------------
// 4. Binary and pictures are never windowed.
// ---------------------------------------------------------------------------

/// A picture is answered whole whichever line was asked for: line 1 of a PNG is not the picture
/// and not text either.
#[tokio::test]
async fn a_picture_is_answered_whole_whatever_line_was_asked_for() {
    let dir = temp_dir("picture");
    let file = dir.join("plate.png");
    // A 1×1 PNG: the smallest real picture, and still not text.
    const PNG_HEX: &str = concat!(
        "89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de",
        "0000000c4944415408d763f8cfc000000301010018dd8db00000000049454e44ae426082",
    );
    let png: Vec<u8> = (0..PNG_HEX.len() / 2)
        .map(|index| u8::from_str_radix(&PNG_HEX[index * 2..index * 2 + 2], 16).expect("hex"))
        .collect();
    std::fs::write(&file, &png).expect("fixture");
    let ctx = context(&dir, "operation:read-picture");

    let execution = read(
        &ctx,
        json!({"path": normalized(&file), "startLine": 2, "lineCount": 1}),
    )
    .await;
    assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
    assert!(
        execution.output.is_none(),
        "a picture's bytes are not handed over as text: {:?}",
        execution.output.as_ref().map(Vec::len)
    );
    let details = execution.details.clone().expect("details");
    let media = details[pet_kernel::ports::TOOL_MEDIA_KEY]
        .as_array()
        .unwrap_or_else(|| panic!("a picture read records a media fact: {details}"));
    assert_eq!(media.len(), 1, "{details}");
    assert_eq!(media[0]["mime"], json!("image/png"), "{details}");
    assert_eq!(
        media[0]["bytes"],
        json!(png.len() as u64),
        "the whole picture, not a window of it: {details}"
    );
    assert!(
        execution.summary.contains("whole"),
        "and the answer says the window was not applied: {}",
        execution.summary
    );
    let _ = std::fs::remove_dir_all(&dir);
}

/// Bytes that are not UTF-8 are still readable as lines: the answer is converted, not refused,
/// so a model can look at a binary file's shape without the tool inventing a codec.
#[tokio::test]
async fn a_binary_file_is_read_as_lossy_lines_instead_of_being_refused() {
    let dir = temp_dir("binary");
    let file = dir.join("blob.bin");
    // Two lines of bytes that are not UTF-8, with a newline between them.
    std::fs::write(&file, [0xff, 0xfe, b'\n', 0x80, 0x81, b'\n']).expect("fixture");
    let ctx = context(&dir, "operation:read-binary");

    let execution = read(&ctx, json!({"path": normalized(&file)})).await;
    assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
    let lines = numbered(&execution);
    assert_eq!(
        lines.iter().map(|(number, _)| *number).collect::<Vec<_>>(),
        vec![1, 2],
        "the shape of the file is what a binary read can honestly offer: {}",
        execution.summary
    );
    let details = execution.details.clone().expect("details");
    assert_eq!(details["totalLines"], json!(2), "{details}");
    let _ = std::fs::remove_dir_all(&dir);
}

// ---------------------------------------------------------------------------
// 5. The ceilings: characters first, estimated tokens first, and never half a character.
//
// One page is bounded by two numbers and whichever arrives first ends the answer. Which one
// that is depends on the script, which is exactly why there are two: a byte ceiling read a page
// of English and a third of a page of Chinese, and the answer never said which it had done.
// ---------------------------------------------------------------------------

/// One `fs.read` answer for a file the caller asked for no window of, through a tool instance the
/// caller configured: the declaration path a deployment really uses.
async fn read_with(
    tool: &dyn Tool,
    ctx: &ToolContext,
    arguments: serde_json::Value,
) -> pet_kernel::ports::ToolExecution {
    let prepared = tool
        .prepare(&arguments, ctx)
        .unwrap_or_else(|error| panic!("{arguments} must prepare: {}", error.message));
    tool.execute(&prepared, ctx.clone(), CancelToken::new())
        .await
}

/// The answer's text, decoded **strictly**: a byte sequence that is not UTF-8 is a failure here,
/// not a replacement character a later assertion would have to notice.
fn strict_text(execution: &pet_kernel::ports::ToolExecution) -> String {
    String::from_utf8(execution.output.clone().expect("an answer with text"))
        .expect("the answer is valid UTF-8")
}

/// A long ASCII file: the character ceiling is the one that arrives first, and the answer says so.
///
/// For text that averages one byte per character the character ceiling is reached before the
/// token one (12 000 estimated tokens is 48 000 ASCII characters), so this is the case where a
/// reader can count what it got: the answer's 24 000 characters are its own ceiling, not a
/// coincidence of byte arithmetic.
#[tokio::test]
async fn a_long_ascii_file_is_cut_by_the_character_ceiling_and_says_so() {
    let dir = temp_dir("ceiling-chars");
    let file = dir.join("log.txt");
    // 1 200 lines of 100 bytes: 120 000 characters, five times the character ceiling.
    let body: String = (0..1_200)
        .map(|line| format!("{line:04} {}\n", "z".repeat(95)))
        .collect();
    std::fs::write(&file, &body).expect("fixture");
    let ctx = context(&dir, "operation:read-ceiling-chars");

    let execution = read(&ctx, json!({"path": normalized(&file)})).await;
    assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
    assert!(execution.truncated, "{}", execution.summary);
    let details = execution.details.clone().expect("details");
    let max_chars = details["maxChars"].as_u64().expect("a declared ceiling");
    let max_tokens = details["maxTokens"].as_u64().expect("a declared ceiling");
    assert_eq!(
        details["limitHit"],
        json!("max_chars"),
        "one byte per character reaches the character ceiling first: {details}"
    );
    let text = strict_text(&execution);
    let chars = text.chars().count() as u64;
    assert_eq!(
        details["charsReturned"].as_u64(),
        Some(chars),
        "the answer counts the characters it actually carried: {details}"
    );
    assert!(
        chars <= max_chars,
        "the answer stays inside the ceiling it declares: {chars} of {max_chars}"
    );
    assert!(
        chars + 200 > max_chars,
        "and it uses that ceiling rather than stopping short: {chars} of {max_chars}"
    );
    assert!(
        details["estimatedTokens"]
            .as_u64()
            .is_some_and(|tokens| tokens <= max_tokens),
        "the ceiling that did not arrive first is still respected: {details}"
    );
    assert!(
        execution.summary.contains("max_chars")
            && execution.summary.contains(&max_chars.to_string()),
        "the sentence names the ceiling that arrived first, with its number: {}",
        execution.summary
    );
    let _ = std::fs::remove_dir_all(&dir);
}

/// A Chinese file and an emoji file: the token ceiling arrives first, and **no character arrives
/// halved** — checked by decoding the bytes strictly, not by looking for a replacement character.
///
/// The fixture for Chinese is deliberately a single line with no newline in it, because that is
/// the only way the cut lands *inside* a line: a byte ceiling used to be able to do that to any
/// line, and a cut that ends mid-character hands the model a byte sequence no reader can decode.
#[tokio::test]
async fn a_cjk_or_emoji_file_is_cut_by_the_token_ceiling_without_halving_a_character() {
    let dir = temp_dir("ceiling-tokens");
    let ctx = context(&dir, "operation:read-ceiling-tokens");

    // Each non-ASCII character bills five bytes: 20 000 characters is 100 006 billed bytes,
    // ~25 002 estimated tokens — over the token ceiling while still inside the character one.
    let hanzi = dir.join("hanzi.txt");
    std::fs::write(&hanzi, "中".repeat(20_000)).expect("fixture");
    let execution = read(&ctx, json!({"path": normalized(&hanzi)})).await;
    assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
    assert!(execution.truncated, "{}", execution.summary);
    let details = execution.details.clone().expect("details");
    assert_eq!(
        details["limitHit"],
        json!("max_tokens"),
        "the class-based estimate reaches the token ceiling first: {details}"
    );
    assert_eq!(
        details["lineCut"],
        json!(true),
        "the fixture is one line, so the cut lands inside it: {details}"
    );
    let text = strict_text(&execution);
    let content = text
        .strip_prefix("1\u{2192}")
        .unwrap_or_else(|| panic!("the line is numbered: {text:.20}"));
    assert_eq!(
        content.len() % 3,
        0,
        "a whole number of three-byte characters, or the cut halved one"
    );
    assert_eq!(
        content,
        "中".repeat(content.len() / 3),
        "nothing but the file's own characters"
    );
    assert!(
        !content.is_empty(),
        "a cut line carries text, not just its number"
    );
    assert!(
        details["estimatedTokens"].as_u64().unwrap_or(0)
            <= details["maxTokens"].as_u64().unwrap_or(0),
        "the answer stops at the token ceiling it was read under: {details}"
    );
    assert!(
        details["charsReturned"].as_u64().unwrap_or(u64::MAX)
            <= details["maxChars"].as_u64().unwrap_or(0),
        "and inside the character ceiling at the same time: {details}"
    );
    assert!(
        execution.summary.contains("max_tokens") && execution.summary.contains('~'),
        "the sentence says which ceiling cut it and that the token count is an estimate: {}",
        execution.summary
    );

    // Four UTF-8 bytes per character, billed five: 15 000 emoji is 60 000 bytes, and the same
    // ceiling arrives first — but on line boundaries this time, so the guard covers both cut
    // paths.
    let emoji = dir.join("emoji.txt");
    let body: String = (0..1_500)
        .map(|_| format!("{}\n", "🙂".repeat(10)))
        .collect();
    std::fs::write(&emoji, &body).expect("fixture");
    let execution = read(&ctx, json!({"path": normalized(&emoji)})).await;
    assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
    assert!(execution.truncated, "{}", execution.summary);
    let details = execution.details.clone().expect("details");
    assert_eq!(details["limitHit"], json!("max_tokens"), "{details}");
    assert_eq!(details["lineCut"], json!(false), "{details}");
    let text = strict_text(&execution);
    assert!(
        text.split('\n')
            .all(|line| line.chars().filter(|ch| *ch == '🙂').count() % 10 == 0),
        "every carried line is a whole line of the file, so no emoji is halved"
    );
    let _ = std::fs::remove_dir_all(&dir);
}

/// The same Chinese file that the default pair cuts is read **whole** when the host declares a
/// wider pair: the ceilings are a deployment's choice, and a wider one is honoured end to end.
///
/// It also states the cost of the default under the shared class-based estimate: 10 000 Chinese
/// characters cost 50 006 billed bytes, ~12 502 estimated tokens — over the default 12 000
/// token ceiling, which is why the default stops it and a wider one does not.
#[tokio::test]
async fn wider_declared_ceilings_read_the_same_file_whole() {
    let dir = temp_dir("ceiling-wider");
    let file = dir.join("hanzi.txt");
    std::fs::write(&file, "中".repeat(10_000)).expect("fixture");
    let ctx = context(&dir, "operation:read-ceiling-wider");

    let cut = read(&ctx, json!({"path": normalized(&file)})).await;
    let cut_details = cut.details.clone().expect("details");
    assert!(cut.truncated, "{}", cut.summary);
    assert_eq!(
        cut_details["limitHit"],
        json!("max_tokens"),
        "{cut_details}"
    );

    // The widest pair the declaration accepts: the character ceiling stays at the delivery page
    // (a longer answer is cut above this tool), and the token ceiling rises to what the byte
    // backstop would otherwise take over.
    let widest = ReadLimits::WIDEST;
    let tool = FsRead::with_limits(widest);
    let whole = read_with(
        &tool,
        &ctx,
        json!({"path": normalized(&file), "lineCount": 1}),
    )
    .await;
    assert_eq!(whole.outcome, Outcome::Succeeded, "{whole:?}");
    assert!(
        !whole.truncated,
        "10 000 characters is inside both wider ceilings: {}",
        whole.summary
    );
    let details = whole.details.clone().expect("details");
    assert_eq!(
        details["limitHit"],
        json!(null),
        "a ceiling that did not fire is not reported as one that did: {details}"
    );
    assert_eq!(details["maxChars"], json!(widest.max_chars), "{details}");
    assert_eq!(details["maxTokens"], json!(widest.max_tokens), "{details}");
    assert_eq!(details["charsReturned"], json!(10_002), "{details}");
    let bytes = whole.output.as_deref().map(<[u8]>::len).unwrap_or(0) as u64;
    assert_eq!(
        details["estimatedTokens"].as_u64(),
        Some(12_502),
        "the estimate is over the answer's characters by class: 10 000 Chinese characters plus the numbered prefix cost 50 006 billed bytes: {details}"
    );
    assert!(
        12_502 > bytes.div_ceil(4),
        "the old byte-over-four number undercounted Chinese: {bytes} bytes"
    );
    assert!(strict_text(&whole).ends_with(&"中".repeat(10_000)));
    let _ = std::fs::remove_dir_all(&dir);
}

/// A Chinese answer is charged at the same rate the context window charges Chinese text:
/// every non-ASCII character costs `WIDE_CHAR_BYTES` (five) billed bytes, divided by
/// `BYTES_PER_TOKEN` (four) once. 20 000 Chinese characters cost 100 006 billed bytes, so the
/// default 12 000-token ceiling carries 9 598 characters (47 996 billed bytes -> 11 999
/// estimated tokens) and the next character would cost 12 001.
#[tokio::test]
async fn a_cjk_answer_is_charged_at_the_context_window_rate() {
    let dir = temp_dir("cjk-window-rate");
    let file = dir.join("hanzi.txt");
    std::fs::write(&file, "中".repeat(20_000)).expect("fixture");
    let ctx = context(&dir, "operation:read-cjk-rate");
    let execution = read(&ctx, json!({"path": normalized(&file)})).await;
    assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
    assert!(execution.truncated, "{}", execution.summary);
    let details = execution.details.clone().expect("details");
    assert_eq!(details["limitHit"], json!("max_tokens"), "{details}");
    assert_eq!(details["lineCut"], json!(true), "{details}");
    assert_eq!(details["charsReturned"], json!(9_600), "{details}");
    assert_eq!(details["estimatedTokens"], json!(11_999), "{details}");
    assert_eq!(
        details["maxTokens"],
        json!(12_000),
        "the declared ceiling stays in the same unit: {details}"
    );
    let text = strict_text(&execution);
    assert_eq!(text, format!("1\u{2192}{}", "中".repeat(9_598)));
    assert_eq!(
        details["estimatedTokens"],
        json!(pet_kernel::token_estimate::estimate_tokens(&text)),
        "the answer's tokens are the shared estimator over the rendered text"
    );
    assert!(
        execution.summary.contains("~11999 estimated token(s)"),
        "the sentence reports the same estimate as the details: {}",
        execution.summary
    );
    let _ = std::fs::remove_dir_all(&dir);
}

/// Mixed ASCII and Chinese text is billed by character class, not by average bytes, and the
/// line-cut boundary lands on the same billed-byte sum the context layer charges.
#[tokio::test]
async fn mixed_ascii_and_cjk_text_is_charged_by_character_class() {
    let dir = temp_dir("mixed-window-rate");
    let ctx = context(&dir, "operation:read-mixed-rate");

    // Whole read: 4 000 ASCII (4 000 billed) + 4 000 Chinese (20 000 billed) + "1→" (6 billed)
    // = 24 006 billed bytes -> 6 002 estimated tokens. The old bytes/4 was 4 001.
    let whole_file = dir.join("mixed-whole.txt");
    std::fs::write(
        &whole_file,
        format!("{}{}", "a".repeat(4_000), "中".repeat(4_000)),
    )
    .expect("fixture");
    let execution = read(&ctx, json!({"path": normalized(&whole_file)})).await;
    assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
    assert!(!execution.truncated, "{}", execution.summary);
    let details = execution.details.clone().expect("details");
    assert_eq!(details["limitHit"], json!(null), "{details}");
    assert_eq!(details["estimatedTokens"], json!(6_002), "{details}");
    let text = strict_text(&execution);
    assert_eq!(
        text,
        format!("1\u{2192}{}{}", "a".repeat(4_000), "中".repeat(4_000))
    );
    assert_eq!(
        details["estimatedTokens"],
        json!(pet_kernel::token_estimate::estimate_tokens(&text)),
        "mixed text is charged by the shared estimator over the rendered answer"
    );

    // Cut line: 4 000 ASCII + 10 000 Chinese. The prefix costs 6 billed, the ASCII 4 000, and
    // the ceiling admits 8 798 Chinese (43 990 billed): 47 996 billed -> 11 999 tokens.
    let cut_file = dir.join("mixed-cut.txt");
    std::fs::write(
        &cut_file,
        format!("{}{}", "a".repeat(4_000), "中".repeat(10_000)),
    )
    .expect("fixture");
    let execution = read(&ctx, json!({"path": normalized(&cut_file)})).await;
    assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
    assert!(execution.truncated, "{}", execution.summary);
    let details = execution.details.clone().expect("details");
    assert_eq!(details["limitHit"], json!("max_tokens"), "{details}");
    assert_eq!(details["lineCut"], json!(true), "{details}");
    assert_eq!(details["charsReturned"], json!(12_800), "{details}");
    assert_eq!(details["estimatedTokens"], json!(11_999), "{details}");
    let text = strict_text(&execution);
    assert_eq!(
        text,
        format!("1\u{2192}{}{}", "a".repeat(4_000), "中".repeat(8_798))
    );
    assert_eq!(
        details["estimatedTokens"],
        json!(pet_kernel::token_estimate::estimate_tokens(&text)),
        "the cut mixed answer is charged by the same estimator"
    );
    let _ = std::fs::remove_dir_all(&dir);
}

/// The token ceiling is exact at its declared boundary: 203 Chinese characters plus the numbered
/// prefix cost 1 021 billed bytes -> 256 estimated tokens under a 256-token ceiling; one more
/// character costs 1 026 billed -> 257, so the ceiling cuts the line before it.
#[tokio::test]
async fn the_token_ceiling_is_the_shared_unit_at_the_boundary() {
    let dir = temp_dir("token-boundary");
    let ctx = context(&dir, "operation:read-token-boundary");
    let limits = ReadLimits {
        max_chars: 1_024,
        max_tokens: 256,
    };
    let tool = FsRead::with_limits(limits);

    let fits = dir.join("fits.txt");
    std::fs::write(&fits, "中".repeat(203)).expect("fixture");
    let execution = read_with(&tool, &ctx, json!({"path": normalized(&fits)})).await;
    assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
    assert!(!execution.truncated, "{}", execution.summary);
    let details = execution.details.clone().expect("details");
    assert_eq!(details["limitHit"], json!(null), "{details}");
    assert_eq!(details["lineCut"], json!(false), "{details}");
    assert_eq!(details["charsReturned"], json!(205), "{details}");
    assert_eq!(details["estimatedTokens"], json!(256), "{details}");
    assert_eq!(details["maxTokens"], json!(256), "{details}");

    let over = dir.join("over.txt");
    std::fs::write(&over, "中".repeat(204)).expect("fixture");
    let execution = read_with(&tool, &ctx, json!({"path": normalized(&over)})).await;
    assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
    assert!(execution.truncated, "{}", execution.summary);
    let details = execution.details.clone().expect("details");
    assert_eq!(details["limitHit"], json!("max_tokens"), "{details}");
    assert_eq!(details["lineCut"], json!(true), "{details}");
    assert_eq!(details["charsReturned"], json!(205), "{details}");
    assert_eq!(details["estimatedTokens"], json!(256), "{details}");
    assert_eq!(
        strict_text(&execution),
        format!("1\u{2192}{}", "中".repeat(203))
    );
    let _ = std::fs::remove_dir_all(&dir);
}

/// The pair arrives on the launch declaration, in the same object as every other capability
/// switch, and reaches the tool: what the deployment wrote is what the answer is cut by.
#[tokio::test]
async fn the_host_declaration_sets_the_ceilings_the_answer_is_cut_by() {
    let dir = temp_dir("ceiling-declared");
    let file = dir.join("bulk.txt");
    let body: String = (0..400)
        .map(|line| format!("{line:03} {}\n", "q".repeat(57)))
        .collect();
    std::fs::write(&file, &body).expect("fixture");
    let ctx = context(&dir, "operation:read-ceiling-declared");

    let host = HostTools::parse(Some(
        &json!({"readLimits": {"maxChars": 2_000, "maxTokens": 1_024}}).to_string(),
    ));
    assert!(
        host.read_limits_problem.is_none(),
        "{:?}",
        host.read_limits_problem
    );
    let registry = pet_tools::registry_with_host(&dir, HostWiring::declared(&host));
    let tool = registry
        .get("fs.read")
        .expect("the reader is always registered");
    let descriptor = tool.descriptor();
    assert!(
        descriptor.description.contains("2000 characters")
            && descriptor.description.contains("~1024 estimated tokens"),
        "the declaration is what the tool tells the model it will do: {}",
        descriptor.description
    );

    let execution = read_with(tool.as_ref(), &ctx, json!({"path": normalized(&file)})).await;
    assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
    assert!(execution.truncated, "{}", execution.summary);
    let details = execution.details.clone().expect("details");
    assert_eq!(details["maxChars"], json!(2_000), "{details}");
    assert_eq!(details["maxTokens"], json!(1_024), "{details}");
    assert_eq!(details["limitHit"], json!("max_chars"), "{details}");
    assert!(
        strict_text(&execution).chars().count() as u64 <= 2_000,
        "the declared ceiling is the one that cut the answer: {}",
        execution.summary
    );

    // A declaration this build cannot honour keeps the default pair and says why instead of
    // silently answering with a ceiling nobody chose.
    let broken = HostTools::parse(Some(
        &json!({"readLimits": {"maxChars": 0, "maxTokens": 50_000}}).to_string(),
    ));
    assert_eq!(broken.read_limits, Some(ReadLimits::default()));
    let problem = broken
        .read_limits_problem
        .clone()
        .expect("a reported problem");
    assert!(
        problem.contains("maxChars") && problem.contains("maxTokens"),
        "both refusals are named: {problem}"
    );
    let _ = std::fs::remove_dir_all(&dir);
}

/// The sentence a truncated answer carries names the **exact** line to continue from, and
/// following it reads the next unread line — one page after another, with nothing dropped and
/// nothing read twice.
#[tokio::test]
async fn a_truncated_answer_names_the_line_to_continue_from_and_the_ceiling_that_cut_it() {
    let dir = temp_dir("ceiling-cursor");
    let file = dir.join("bulk.txt");
    let body: String = (1..=900)
        .map(|line| format!("line {line:03} {}\n", "k".repeat(90)))
        .collect();
    std::fs::write(&file, &body).expect("fixture");
    let ctx = context(&dir, "operation:read-ceiling-cursor");

    let mut start = 1u64;
    let mut assembled = 0u64;
    let mut pages = 0u32;
    loop {
        let execution = read(&ctx, json!({"path": normalized(&file), "startLine": start})).await;
        pages += 1;
        let details = execution.details.clone().expect("details");
        let lines = numbered(&execution);
        assert_eq!(
            lines.first().map(|(number, _)| *number),
            Some(start),
            "a page starts at the line it was asked for: {}",
            execution.summary
        );
        assembled += lines.len() as u64;
        if details["eof"] == json!(true) {
            assert!(
                !execution
                    .summary
                    .contains("continue with fs.read startLine="),
                "a complete answer names no continuation: {}",
                execution.summary
            );
            break;
        }
        let next = details["nextStartLine"]
            .as_u64()
            .expect("a truncated answer carries the next line");
        assert_eq!(
            next,
            lines.last().map(|(number, _)| *number + 1).unwrap_or(start),
            "the pointer is the line after the last one carried: {details}"
        );
        assert!(
            execution
                .summary
                .contains(&format!("continue with fs.read startLine={next}")),
            "the summary states that exact call: {}",
            execution.summary
        );
        assert!(
            execution.summary.contains("max_chars") || execution.summary.contains("max_tokens"),
            "and which ceiling stopped it: {}",
            execution.summary
        );
        assert_eq!(
            details["continuation"]["arguments"]["startLine"],
            json!(next),
            "the same pointer is offered as a call: {details}"
        );
        start = next;
        assert!(pages < 100, "the pointer has to reach the end");
    }
    assert_eq!(assembled, 900, "the pages together are the whole file");
    assert!(pages > 1, "900 lines do not fit one page");
    let _ = std::fs::remove_dir_all(&dir);
}

// ---------------------------------------------------------------------------
// 6. P1-5: a dead writer's staging file is swept, and nothing else is touched.
// ---------------------------------------------------------------------------

/// The pid of a process that has certainly exited: a child of this test, reaped by `wait`.
fn dead_pid() -> u32 {
    let mut child = std::process::Command::new(if cfg!(windows) { "cmd" } else { "true" })
        .args(if cfg!(windows) {
            vec!["/c", "exit 0"]
        } else {
            vec![]
        })
        .spawn()
        .expect("a short-lived child");
    let pid = child.id();
    child.wait().expect("the child exits");
    pid
}

/// A killed write leaves `.{name}.tmp-{pid}` behind; the next write into that directory
/// reclaims it — and only files this tool could have written, only when the writer is gone.
#[test]
fn a_dead_writers_staging_file_is_swept_and_a_neighbours_file_is_not() {
    let dir = temp_dir("sweep");
    let target = dir.join("report.txt");
    let dead = dead_pid();
    let dead_leftover = dir.join(format!(".report.txt.tmp-{dead}"));
    // Not this tool's naming rule: no leading dot.
    let neighbour = dir.join(format!("report.txt.tmp-{dead}"));
    // Looks like the rule, but the pid is not a number.
    let not_a_pid = dir.join(".report.txt.tmp-crashed");
    // This tool's rule with a **live** pid: a write may be in flight right now.
    let live = dir.join(format!(".other.txt.tmp-{}", std::process::id()));
    for path in [&dead_leftover, &neighbour, &not_a_pid, &live] {
        std::fs::write(path, b"half a file").expect("fixture");
    }

    pet_tools::write_atomically(&target, b"the new bytes").expect("the write");

    assert_eq!(
        std::fs::read(&target).expect("the target was written"),
        b"the new bytes"
    );
    assert!(
        !dead_leftover.exists(),
        "a staging file whose writer is gone is reclaimed"
    );
    assert!(
        neighbour.exists(),
        "a file whose name is not this tool's rule is never deleted"
    );
    assert!(
        not_a_pid.exists(),
        "a name this tool cannot interpret is not evidence it wrote it"
    );
    assert!(
        live.exists(),
        "a live pid may be a write in flight: its staging file is not ours to delete"
    );
    // Nothing else was published, and no staging file of this write survived it.
    let staging: Vec<String> = std::fs::read_dir(&dir)
        .expect("read the directory")
        .flatten()
        .map(|entry| entry.file_name().to_string_lossy().to_string())
        .filter(|name| name.contains(".tmp-"))
        .collect();
    assert_eq!(
        staging.len(),
        3,
        "exactly the three files that must survive are left: {staging:?}"
    );
    let _ = std::fs::remove_dir_all(&dir);
}
