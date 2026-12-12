//! P1-7, `exec.run`: a truncated answer has a path the complete output can be read back from.
//!
//! What was missing: the complete output only ever landed in the content-addressed blob store,
//! so the `preview` block stated a `nextStartChar` nothing consumed. A model that wanted the
//! middle of an output back had exactly one move — run the command again — and a command may
//! have side effects, so "read what it printed" could mean doing it twice.
//!
//! What these cases pin, end to end and against a real child process:
//!
//! * the scratchpad entry `details.readBack` names exists and holds the complete output;
//! * the summary says where it is and how to read it;
//! * the cursor the preview states is usable: following `readBack.nextStartLine` with the real
//!   `fs.read` lands exactly on the first character the preview omitted;
//! * the region is bounded — the same command run twice lands one file, and a file that is not
//!   one of ours is never touched;
//! * nothing is written outside `.pet-scratch`, and the tool's own artifact is not reported as
//!   something the command produced.

use std::path::{Path, PathBuf};

use serde_json::{json, Value};

use pet_kernel::canonical::sha256_digest;
use pet_kernel::ports::{Tool, ToolContext};
use pet_kernel::tool_delivery::TOOL_DELIVERY_MAX_CHARS as DELIVERED_TOOL_TEXT_CHARS;
use pet_kernel::{CancelToken, Identity};

use pet_tools::{ExecRun, FsRead};

const SCRATCH: &str = ".pet-scratch";
const TOOL_OUTPUT: &str = "tool-output";
/// The key the read-back block travels under, in the envelope and in `details` alike.
const READ_BACK: &str = "readBack";

fn context(root: &Path) -> ToolContext {
    ToolContext {
        identity: Identity::new(
            "profile:p17",
            "instance:p17",
            1,
            "backend:p17",
            "session:s",
            "branch:br",
        )
        .with_turn("turn:t1")
        .with_operation("operation:o1"),
        workspace_root: root.to_path_buf(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    }
}

fn workspace(label: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!(
        "pet-p17-readback-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).expect("workspace");
    dir
}

fn normalized(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

/// A command that copies a file to stdout, so a test controls the exact bytes the child writes.
fn print_file_arguments(file: &Path) -> (&'static str, Value) {
    if cfg!(windows) {
        (
            "cmd",
            json!([
                "/c",
                "type",
                pet_kernel::paths::native_path(&normalized(file))
            ]),
        )
    } else {
        ("cat", json!([normalized(file)]))
    }
}

async fn run_in(root: &Path, program: &str, args: Value) -> pet_kernel::ports::ToolExecution {
    let ctx = context(root);
    let prepared = ExecRun
        .prepare(&json!({"program": program, "args": args}), &ctx)
        .expect("prepare");
    ExecRun.execute(&prepared, ctx, CancelToken::new()).await
}

/// 4 000 lines: over the inline budget by a wide margin, and line-addressed, so a cursor that
/// names a line can be checked against the line it names.
fn long_output() -> String {
    (0..4_000)
        .map(|index| format!("line {index:04} of the long output\n"))
        .collect()
}

fn body_of(report: &Value) -> String {
    let stdout = report["stdoutText"].as_str().unwrap_or_default();
    let stderr = report["stderrText"].as_str().unwrap_or_default();
    if stderr.is_empty() {
        stdout.to_string()
    } else {
        format!("{stdout}\n[stderr]\n{stderr}")
    }
}

fn byte_of_char(text: &str, char_offset: usize) -> usize {
    text.char_indices()
        .nth(char_offset)
        .map(|(byte, _)| byte)
        .unwrap_or_else(|| text.len())
}

fn line_of_char(text: &str, char_offset: usize) -> usize {
    1 + text[..byte_of_char(text, char_offset)]
        .matches('\n')
        .count()
}

/// The names in `tool-output` that this tool owns: sixteen lowercase hex characters and `.log`.
fn scratch_entries(root: &Path) -> Vec<String> {
    let dir = root.join(SCRATCH).join(TOOL_OUTPUT);
    let Ok(read) = std::fs::read_dir(&dir) else {
        return Vec::new();
    };
    let mut names: Vec<String> = read
        .flatten()
        .map(|entry| entry.file_name().to_string_lossy().to_string())
        .filter(|name| {
            name.strip_suffix(".log").is_some_and(|stem| {
                stem.len() == 16
                    && stem
                        .chars()
                        .all(|c| c.is_ascii_digit() || ('a'..='f').contains(&c))
            })
        })
        .collect();
    names.sort();
    names
}

fn top_level(root: &Path) -> Vec<String> {
    let mut names: Vec<String> = std::fs::read_dir(root)
        .expect("workspace")
        .flatten()
        .map(|entry| entry.file_name().to_string_lossy().to_string())
        .collect();
    names.sort();
    names
}

/// A truncated run names a path whose bytes are the complete output, and the cursor it states
/// is a call that lands on the first character the preview omitted.
#[tokio::test]
async fn a_truncated_run_names_a_path_holding_the_complete_output() {
    let root = workspace("complete");
    let content = long_output();
    let big = root.join("big.txt");
    std::fs::write(&big, &content).expect("fixture");
    let (program, args) = print_file_arguments(&big);

    let execution = run_in(&root, program, args).await;
    assert_eq!(
        execution.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "{execution:?}"
    );
    assert!(execution.truncated, "the answer is not the whole output");
    let report: Value =
        serde_json::from_slice(execution.output.as_deref().expect("envelope")).expect("json");
    assert_eq!(report["stdoutText"].as_str(), Some(content.as_str()));
    let body = body_of(&report);
    let details = execution.details.clone().expect("details");
    let read_back = details
        .get(READ_BACK)
        .unwrap_or_else(|| panic!("a truncated run must name where to read it back: {details}"));
    assert_eq!(
        report.get(READ_BACK),
        Some(read_back),
        "the envelope and the details carry one block, not two answers"
    );

    // (1) The path exists, is inside the one dot directory, and holds the complete capture —
    // not the preview, not the head, not a re-rendering of the envelope.
    let path = PathBuf::from(read_back["path"].as_str().expect("a path"));
    assert!(
        path.starts_with(root.join(SCRATCH).join(TOOL_OUTPUT)),
        "the read-back path is the workspace scratchpad: {}",
        normalized(&path)
    );
    assert_eq!(path.extension().and_then(|ext| ext.to_str()), Some("log"));
    let landed = std::fs::read(&path).expect("the read-back path exists");
    assert_eq!(
        landed,
        body.as_bytes(),
        "the file holds the complete output, byte for byte"
    );
    assert_eq!(
        landed.len(),
        content.len(),
        "and it is the whole capture, not the window the answer carried"
    );
    assert_eq!(read_back["bytes"], json!(landed.len() as u64));
    assert_eq!(read_back["sha256"], json!(sha256_digest(&landed)));
    // The name is the digest's own head, so the same output cannot land twice.
    let name = path
        .file_name()
        .and_then(|name| name.to_str())
        .expect("name");
    assert_eq!(
        name,
        format!("{}.log", &sha256_digest(&landed)[7..23]),
        "content-addressed: the name is the digest's first sixteen hex characters"
    );

    // (2) The summary says where it is and which call reads it, in words a model can act on.
    assert!(
        execution.summary.contains(&normalized(&path)),
        "the summary names the path: {}",
        execution.summary
    );
    assert!(
        execution.summary.contains("fs.read"),
        "the summary names the call: {}",
        execution.summary
    );
    // The model does not read the summary of a tool that produced output — it reads the output
    // (the envelope at `outputRef`). So the same block rides in the envelope, and it has to sit
    // inside the shared delivery ceiling.
    assert_eq!(
        report.get(READ_BACK).and_then(|block| block.get("path")),
        Some(&json!(normalized(&path))),
        "the delivered envelope carries the read-back block: {report}"
    );
    let delivered: String = String::from_utf8_lossy(execution.output.as_deref().expect("envelope"))
        .chars()
        .take(DELIVERED_TOOL_TEXT_CHARS)
        .collect();
    assert!(
        delivered.contains(&format!("\"{READ_BACK}\":")),
        "the block survives the character cut that delivers a tool result: {read_back}"
    );
    assert!(
        delivered.contains(&normalized(&path)),
        "and the path it names is in the delivered text, not only in the record"
    );

    // (3) The cursor has a consumer. `preview.nextStartChar` is a character offset into the
    // body, the landed file *is* the body, and the line it lands on is one `fs.read` call away.
    let preview = &report["preview"];
    let cursor = read_back["nextStartChar"]
        .as_u64()
        .expect("the read-back carries the cursor") as usize;
    assert_eq!(
        cursor,
        preview["nextStartChar"].as_u64().expect("cursor") as usize,
        "the same character cursor the preview states"
    );
    // And the block says what that cursor is counted in, plus where a byte-level read goes:
    // the blob at `outputRef` is content-addressed and has no offsets to page.
    let basis = read_back["cursorBasis"].as_str().unwrap_or_default();
    assert!(
        basis.contains("characters") && basis.contains("outputRef"),
        "the cursor states its own unit and the route for bytes: {read_back}"
    );
    assert_eq!(
        cursor,
        preview["omittedFromChar"].as_u64().expect("from") as usize,
        "which is the first character the preview left out"
    );
    let omitted = &body[byte_of_char(&body, preview["omittedFromChar"].as_u64().unwrap() as usize)
        ..byte_of_char(&body, preview["omittedToChar"].as_u64().unwrap() as usize)];
    assert!(
        landed[byte_of_char(&body, cursor)..].starts_with(omitted.as_bytes()),
        "reading from the cursor lands exactly on the omitted span"
    );
    let line = read_back["nextStartLine"]
        .as_u64()
        .expect("the cursor is expressed as the line fs.read takes") as usize;
    assert_eq!(line, line_of_char(&body, cursor), "{read_back}");
    assert_eq!(
        read_back["continuation"],
        json!({
            "tool": "fs.read",
            "arguments": {"path": normalized(&path), "startLine": line},
        }),
        "the pointer is a call, not a hint"
    );

    // (4) Following that call with the real `fs.read` — no special case for `.pet-scratch`,
    // it is inside the workspace and the fence already reaches it — answers exactly the line
    // the cursor named, and that line is where the omitted text starts.
    let read_ctx = context(&root);
    let continuation = &read_back["continuation"]["arguments"];
    let prepared = FsRead::default()
        .prepare(continuation, &read_ctx)
        .expect("fs.read accepts the continuation as written");
    let answer = FsRead::default()
        .execute(&prepared, read_ctx, CancelToken::new())
        .await;
    assert_eq!(
        answer.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "{answer:?}"
    );
    let text = String::from_utf8(answer.output.clone().expect("lines")).expect("utf8");
    let first = text.lines().next().expect("the window carries a line");
    let (number, carried) = first
        .split_once('\u{2192}')
        .unwrap_or_else(|| panic!("every line carries its number: {first:?}"));
    assert_eq!(number.parse::<usize>().expect("a line number"), line);
    let expected = body
        .lines()
        .nth(line - 1)
        .unwrap_or_else(|| panic!("the body has a line {line}"));
    assert_eq!(
        carried, expected,
        "the line the cursor names is the body's own line"
    );
    // That line is half-shown by the preview: what it already carried is its head, and the
    // rest of it is the first line of the omitted span. This is the whole point of the
    // cursor — the omission is not a line boundary, and the line is where `fs.read` can start.
    let line_head = body[..byte_of_char(&body, cursor)]
        .rsplit('\n')
        .next()
        .unwrap_or_default();
    assert!(
        carried.starts_with(line_head),
        "the cursor's line begins with what the preview already showed: {carried:?}"
    );
    assert!(
        omitted.starts_with(&carried[line_head.len()..]),
        "and the rest of that line is the first of the omitted text: {:?}",
        &carried[line_head.len()..]
    );

    // (5) Nothing was written outside the one dot directory, and the tool's own artifact is
    // not reported as something the command produced.
    assert_eq!(
        top_level(&root),
        vec![SCRATCH.to_string(), "big.txt".to_string()],
        "one dot directory and the user's file, nothing else"
    );
    let changes = &details["workspaceChanges"];
    assert_eq!(
        changes["added"],
        json!([]),
        "the tool's own artifact is not the command's output: {changes}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// The region is bounded: the same command twice lands one file, a different output lands a
/// second, and a file that is not one of ours is never touched.
#[tokio::test]
async fn running_the_same_command_twice_lands_one_file_and_leaves_strangers_alone() {
    let root = workspace("bounded");
    // Two files that are not this tool's: one beside the region, one inside it. Neither name
    // is sixteen hex characters, so neither is ever considered — not for age, not for room.
    let keep_beside = root.join(SCRATCH).join("keep.md");
    std::fs::create_dir_all(keep_beside.parent().expect("parent")).expect("region");
    std::fs::write(&keep_beside, "a note of the user's").expect("beside");
    let keep_inside = root.join(SCRATCH).join(TOOL_OUTPUT).join("handwritten.log");
    std::fs::create_dir_all(keep_inside.parent().expect("parent")).expect("region");
    std::fs::write(&keep_inside, "my own log").expect("inside");

    let first = root.join("first.txt");
    std::fs::write(&first, long_output()).expect("fixture");
    let (program, args) = print_file_arguments(&first);

    let one = run_in(&root, program, args.clone()).await;
    let two = run_in(&root, program, args).await;
    for execution in [&one, &two] {
        assert!(
            execution.truncated,
            "a 4 000-line output is not an inline answer"
        );
    }
    let path_of = |execution: &pet_kernel::ports::ToolExecution| {
        execution
            .details
            .clone()
            .expect("details")
            .get("readBack")
            .and_then(|read_back| read_back.get("path"))
            .and_then(Value::as_str)
            .expect("a read-back path")
            .to_string()
    };
    assert_eq!(
        path_of(&one),
        path_of(&two),
        "the same output lands at the same content-addressed path"
    );
    assert_eq!(
        scratch_entries(&root).len(),
        1,
        "running the same command twice does not grow the region: {:?}",
        scratch_entries(&root)
    );

    // A different output is a different file, and the first one is still readable.
    let second = root.join("second.txt");
    std::fs::write(
        &second,
        long_output().replace("the long output", "the other output"),
    )
    .expect("fixture");
    let (program, args) = print_file_arguments(&second);
    let three = run_in(&root, program, args).await;
    let landed = scratch_entries(&root);
    assert_eq!(landed.len(), 2, "{landed:?}");
    assert!(
        Path::new(&path_of(&one)).exists(),
        "the first answer stays readable"
    );
    assert!(Path::new(&path_of(&three)).exists());

    // Strangers survive: the policy only ever considers names it produced itself.
    assert_eq!(
        std::fs::read_to_string(&keep_beside).expect("beside survives"),
        "a note of the user's"
    );
    assert_eq!(
        std::fs::read_to_string(&keep_inside).expect("inside survives"),
        "my own log"
    );
    assert_eq!(
        top_level(&root),
        vec![
            SCRATCH.to_string(),
            "first.txt".to_string(),
            "second.txt".to_string()
        ],
        "nothing lands outside .pet-scratch"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// A run whose answer already carries everything creates no region at all: the scratchpad is
/// for output a model cannot see, not a copy of every call.
#[tokio::test]
async fn a_run_that_fits_creates_no_scratchpad_and_names_no_read_back() {
    let root = workspace("fits");
    let small = root.join("small.txt");
    std::fs::write(&small, "hello\n").expect("fixture");
    let (program, args) = print_file_arguments(&small);

    let execution = run_in(&root, program, args).await;
    assert!(!execution.truncated, "the whole output arrived inline");
    let details = execution.details.clone().expect("details");
    assert!(
        details.get(READ_BACK).is_none(),
        "there is nothing to read back: {details}"
    );
    let report: Value =
        serde_json::from_slice(execution.output.as_deref().expect("envelope")).expect("json");
    assert!(
        report.get(READ_BACK).is_none(),
        "and the envelope names no path either: {report}"
    );
    assert!(
        !root.join(SCRATCH).exists(),
        "an answer that fits does not create a dot directory in the user's workspace"
    );
    let _ = std::fs::remove_dir_all(&root);
}
