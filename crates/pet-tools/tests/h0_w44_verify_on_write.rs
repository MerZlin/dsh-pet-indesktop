//! Verify-on-Write (guide §4.2): a written file is parsed at once, and the answer says so.
//!
//! The guide's own words for this row are "文件 `Write` 后立即触发对应的 Lint/Syntax 检查并
//! 返回结果", and its own listed abuse is "验证耗时过长，阻塞主执行循环". Both halves are
//! pinned here:
//!
//! * the check lands **in the same answer** the model reads, on the line the problem is on,
//!   so a broken file is a fact the turn can act on rather than something the next command
//!   discovers;
//! * a file whose format this build cannot parse says that, with the reason, instead of
//!   returning silence — silence and "checked, clean" must not look the same;
//! * a clean write adds **nothing**, because a check that appends "no errors" to every write
//!   is a per-turn tax on the model for saying what did not happen.
//!
//! Red-then-green: this file was written before `pet_tools::verify_on_write` was wired into
//! `fs.write` / `fs.edit`; the first run failed behaviourally (no `syntaxCheck` in the
//! details, no line in the output), which is recorded in the ledger row P0-4.

use std::path::{Path, PathBuf};

use serde_json::{json, Value};

use pet_kernel::event::Outcome;
use pet_kernel::ports::{Tool, ToolContext};
use pet_kernel::{CancelToken, Identity};

use pet_tools::{FsEdit, FsWrite};

fn workspace(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-verify-on-write-{label}-{}-{}",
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
        .with_turn("turn:w44")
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

fn output_text(execution: &pet_kernel::ports::ToolExecution) -> String {
    execution
        .output
        .as_ref()
        .map(|bytes| String::from_utf8_lossy(bytes).to_string())
        .unwrap_or_default()
}

fn syntax_check(execution: &pet_kernel::ports::ToolExecution) -> &Value {
    execution
        .details
        .as_ref()
        .and_then(|details| details.get("syntaxCheck"))
        .expect("every write states what the check concluded, including that it could not run")
}

async fn write_file(root: &Path, file: &Path, content: &str) -> pet_kernel::ports::ToolExecution {
    let ctx = context(root, "operation:w44-write");
    let args = json!({"path": display(file), "content": content});
    let tool = FsWrite;
    let prepared = tool.prepare(&args, &ctx).expect("prepare write");
    tool.execute(&prepared, ctx, CancelToken::new()).await
}

/// A JSON document that does not parse is rejected **in the write's own answer**, on the
/// line the problem is on.
#[tokio::test(flavor = "multi_thread")]
async fn a_written_json_file_that_does_not_parse_is_reported_on_its_own_line() {
    let root = workspace("json");
    let file = root.join("config.json");
    let execution = write_file(&root, &file, "{\n  \"a\": 1,\n  \"b\": 2,\n}\n").await;

    // The write happened. A syntax error in what was written is a fact about the file, not
    // a reason to call the write a failure: the bytes are on disk either way.
    assert_eq!(execution.outcome, Outcome::Succeeded);
    assert_eq!(
        std::fs::read_to_string(&file).expect("the file is there"),
        "{\n  \"a\": 1,\n  \"b\": 2,\n}\n"
    );

    let text = output_text(&execution);
    assert!(
        text.contains("syntax (json)"),
        "the model reads the output, not the summary: {text}"
    );
    assert!(
        text.contains("line 4"),
        "the complaint names the line the parser stopped on — the `}}` the trailing comma          precedes: {text}"
    );

    let check = syntax_check(&execution);
    assert_eq!(check["checker"], json!("json"));
    assert_eq!(check["verdict"], json!("rejected"));
    assert_eq!(check["issues"][0]["line"], json!(4));
}

/// A file that parses adds nothing to the answer.
#[tokio::test(flavor = "multi_thread")]
async fn a_clean_write_adds_no_lines_to_the_answer() {
    let root = workspace("clean");
    let file = root.join("config.json");
    let execution = write_file(&root, &file, "{\"a\": [1, 2]}\n").await;
    assert_eq!(execution.outcome, Outcome::Succeeded);
    let text = output_text(&execution);
    assert!(
        !text.contains("syntax"),
        "a clean file must not spend the model's context on saying nothing happened: {text}"
    );
    // The record still states the conclusion: "nothing to report" is a result, not an
    // omission.
    assert_eq!(syntax_check(&execution)["verdict"], json!("clean"));
}

/// A format this build cannot parse says so, with the reason, in the same answer.
#[tokio::test(flavor = "multi_thread")]
async fn a_format_with_no_checker_says_so_instead_of_staying_silent() {
    let root = workspace("unsupported");
    let file = root.join("notes.md");
    let execution = write_file(&root, &file, "# heading\n").await;
    assert_eq!(execution.outcome, Outcome::Succeeded);
    let text = output_text(&execution);
    assert!(
        text.contains("not checked") && text.contains(".md"),
        "the boundary has to be visible to the model, and it has to name the format: {text}"
    );
    let check = syntax_check(&execution);
    assert_eq!(check["verdict"], json!("unavailable"));
    assert!(check["reason"].as_str().expect("a reason").contains(".md"));
}

/// A Python file is parsed by an interpreter without being imported.
///
/// The interpreter is a machine fact, so a machine without one gets the honest half of this
/// test: the check states that nothing judged the file. A machine with one gets the finding.
#[tokio::test(flavor = "multi_thread")]
async fn a_written_python_file_is_parsed_and_the_broken_line_is_named() {
    let root = workspace("python");
    let file = root.join("broken.py");
    let execution = write_file(&root, &file, "def f(:\n    return 1\n").await;
    assert_eq!(execution.outcome, Outcome::Succeeded);

    let check = syntax_check(&execution);
    match check["verdict"].as_str().expect("a verdict") {
        "rejected" => {
            assert_eq!(check["checker"], json!("python-ast"));
            assert_eq!(
                check["issues"][0]["line"],
                json!(1),
                "the missing parameter name is on line 1: {check}"
            );
            let text = output_text(&execution);
            assert!(text.contains("line 1"), "{text}");
        }
        "unavailable" => {
            // No interpreter on this machine: the write is still honest about it, and this
            // test says which branch it took instead of passing on a check it never made.
            let reason = check["reason"].as_str().unwrap_or_default();
            assert!(
                reason.contains("interpreter"),
                "the only acceptable reason to skip a written .py is that no interpreter \
                 could be started: {reason}"
            );
            eprintln!("skipped the parse assertion: {reason}");
        }
        other => panic!("a .py file is either parsed or explicitly not: {other}"),
    }
}

/// `fs.edit` carries the same finding in its JSON report, because its answer is a report
/// rather than a line of text.
#[tokio::test(flavor = "multi_thread")]
async fn an_edit_that_breaks_a_json_file_reports_the_line_it_broke() {
    let root = workspace("edit");
    let file = root.join("config.json");
    std::fs::write(&file, "{\n  \"a\": 1\n}\n").expect("seed");

    let ctx = context(&root, "operation:w44-edit");
    let tool = FsEdit;
    // Read first: `fs.edit` requires a prior read of the same revision.
    let read_ctx = context(&root, "operation:w44-read");
    let read = pet_tools::FsRead::default();
    let read_prepared = read
        .prepare(&json!({"path": display(&file)}), &read_ctx)
        .expect("prepare read");
    read.execute(&read_prepared, read_ctx, CancelToken::new())
        .await;

    let args = json!({
        "path": display(&file),
        "oldText": "\"a\": 1",
        "newText": "\"a\": 1,,"
    });
    let prepared = tool.prepare(&args, &ctx).expect("prepare edit");
    let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
    assert_eq!(execution.outcome, Outcome::Succeeded);

    let reported: Value = serde_json::from_slice(execution.output.as_ref().expect("a JSON report"))
        .expect("the edit report is JSON");
    let check = reported
        .get("syntax")
        .expect("the report carries what the check concluded");
    assert_eq!(check["verdict"], json!("rejected"));
    assert_eq!(check["issues"][0]["line"], json!(2));
    assert_eq!(syntax_check(&execution)["verdict"], json!("rejected"));

    let _ = std::fs::remove_dir_all(&root);
}
