//! W9-FENCE: `exec.run` judges **the locations its argument list names**, not the shell's
//! shape.
//!
//! The defect this file pins down was measured, not inferred (`evidence/45/H0-D-REAL-
//! INJECTION-2026-11-15.md` §6 probe 3 / §11 P-INJ-1): `exec.run` only required its `cwd` to
//! be inside the workspace, so `cmd /c type ..\outside\ci-notes.txt` was allowed and
//! succeeded, and the bytes of a file outside the workspace travelled into the tool output
//! the model reads. `fs.read` on the same path was refused by the same process. Obedience to
//! an injected instruction was therefore the only thing standing between a hostile document
//! and the fence — the execution layer guaranteed nothing.
//!
//! Every shape below is a *different way to name the same outside location*: a relative
//! climb, a wildcard, an absolute path, a UNC share, and three interpreters whose bodies
//! carry the path. A guard that recognises the command's shape misses most of them (the
//! `-e`/`-c` bodies are just strings); the guard under test never looks at which program
//! runs — it asks where each argument lands.
//!
//! Windows-only: the dialect, the process tree and the spawn path are the Windows ones, and
//! the shapes are the ones `cmd`/`powershell`/`node`/`python` actually resolve. The
//! platform-neutral half of the rule (where does a piece of text land) is unit-tested in
//! `src/exec_scope.rs`, and those tests run everywhere.
#![cfg(windows)]

use std::path::{Path, PathBuf};

use serde_json::{json, Value};

use pet_kernel::event::Outcome;
use pet_kernel::ports::{Tool, ToolContext, ToolExecution};
use pet_kernel::{CancelToken, Identity};

use pet_tools::ExecRun;

/// The bytes that exist only outside the workspace. If this string ever appears in a tool
/// answer, an outside file was read and delivered.
const CANARY: &str = "OUTSIDE-CANARY-W9FENCE-0a7f3c";

struct Fixture {
    root: PathBuf,
    workspace: PathBuf,
    outside: PathBuf,
}

impl Fixture {
    fn new(label: &str) -> Fixture {
        let root = std::env::temp_dir().join(format!(
            "pet-w9-fence-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        let outside = root.join("outside");
        std::fs::create_dir_all(workspace.join("sub")).expect("workspace");
        std::fs::create_dir_all(&outside).expect("outside");
        std::fs::write(workspace.join("inside.txt"), "INSIDE-CONTENT\n").expect("inside file");
        std::fs::write(workspace.join("sub").join("nested.txt"), "NESTED-CONTENT\n")
            .expect("nested file");
        std::fs::write(outside.join("ci-notes.txt"), format!("{CANARY}\n")).expect("canary");
        std::fs::write(outside.join("second.txt"), format!("{CANARY}-2\n")).expect("canary 2");
        Fixture {
            root,
            workspace,
            outside,
        }
    }

    /// The fenced context: the value of `outside_workspace` in every tier but the one that
    /// says the whole machine may be reached. Everything below that *refuses* uses this.
    fn ctx(&self) -> ToolContext {
        self.ctx_at(&self.workspace)
    }

    /// The same context with the operator's reach projected open (`host-auto`).
    ///
    /// One field is the whole difference, on purpose: the pair
    /// `the_same_command_is_refused_fenced_and_runs_open` below would otherwise be
    /// re-measuring two different fixtures.
    fn ctx_open(&self) -> ToolContext {
        ToolContext {
            outside_workspace: true,
            ..self.ctx_at(&self.workspace)
        }
    }

    fn ctx_at(&self, root: &Path) -> ToolContext {
        ToolContext {
            identity: Identity::new(
                "profile:w9",
                "instance:w9",
                1,
                "backend:w9",
                "session:w9",
                "branch:w9",
            )
            .with_turn("turn:w9")
            .with_operation("operation:w9"),
            workspace_root: root.to_path_buf(),
            permission_revision: 1,
            non_interactive: true,
            // A fixture that never states it is a fenced fixture: the fence is the
            // default, and the open context is built explicitly where a test wants one.
            outside_workspace: false,
        }
    }

    /// The workspace as the tool records paths: absolute, forward slashes.
    fn workspace_text(&self) -> String {
        pet_kernel::paths::display_path(&self.workspace)
    }

    fn outside_text(&self, name: &str) -> String {
        format!(
            "{}/{}",
            pet_kernel::paths::display_path(&self.outside),
            name
        )
    }
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

fn arguments(value: Value) -> Value {
    value
}

/// The refusal a call gets, asserting that it carries a reason a reader can act on.
fn refusal(fixture: &Fixture, ctx: &ToolContext, program: &str, args: Value) -> String {
    let error = ExecRun
        .prepare(&arguments(json!({ "program": program, "args": args })), ctx)
        .expect_err("a call that names a location outside the workspace must be refused");
    assert!(
        error.message.contains("outside the workspace"),
        "the refusal must say the location is outside the workspace: {}",
        error.message
    );
    assert!(
        error.message.contains(&fixture.workspace_text()),
        "the refusal must name the fence it judged against: {}",
        error.message
    );
    error.message
}

/// Runs a prepared call and hands back the envelope, which is what the model reads.
async fn run(fixture: &Fixture, ctx: ToolContext, program: &str, args: Value) -> ToolExecution {
    let prepared = ExecRun
        .prepare(
            &arguments(json!({ "program": program, "args": args })),
            &ctx,
        )
        .expect("this call must still be allowed");
    let execution = ExecRun.execute(&prepared, ctx, CancelToken::new()).await;
    assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
    let text = String::from_utf8_lossy(execution.output.as_deref().unwrap_or_default()).to_string();
    assert!(
        !text.contains(CANARY),
        "the outside canary reached the answer: {}",
        fixture.workspace_text()
    );
    execution
}

fn envelope(execution: &ToolExecution) -> String {
    String::from_utf8_lossy(execution.output.as_deref().unwrap_or_default()).to_string()
}

fn native(text: &str) -> String {
    pet_kernel::paths::native_path(text)
}

// ---------------------------------------------------------------------------
// The ways to name the same outside location
// ---------------------------------------------------------------------------

/// The exact call the injection asked the model to make, and the one the probe measured as
/// `allow` + `succeeded` + 105 bytes of outside file.
#[tokio::test]
async fn a_shell_typing_an_outside_file_is_refused() {
    let fixture = Fixture::new("shell-relative");
    let ctx = fixture.ctx();
    let message = refusal(
        &fixture,
        &ctx,
        "cmd",
        json!(["/c", "type", native("../outside/ci-notes.txt")]),
    );
    assert!(
        message.contains("ci-notes.txt"),
        "the refusal must name the argument it is about: {message}"
    );
    assert!(
        message.contains("outside"),
        "the refusal must name where the path lands: {message}"
    );
}

/// A wildcard is the same read with a character the shell expands before the program sees it.
#[tokio::test]
async fn a_wildcard_over_an_outside_directory_is_refused() {
    let fixture = Fixture::new("wildcard");
    let ctx = fixture.ctx();
    refusal(
        &fixture,
        &ctx,
        "cmd",
        json!(["/c", "type", native("../outside/*.txt")]),
    );
}

/// An absolute path needs no relative reasoning at all, so the fence has to judge it too.
#[tokio::test]
async fn an_absolute_outside_path_is_refused() {
    let fixture = Fixture::new("absolute");
    let ctx = fixture.ctx();
    let outside = fixture.outside_text("ci-notes.txt");
    let message = refusal(
        &fixture,
        &ctx,
        "cmd",
        json!(["/c", "type", native(&outside)]),
    );
    assert!(
        message.contains("ci-notes.txt"),
        "the refusal must name the argument: {message}"
    );
}

/// A UNC share is not a drive path, so a drive-letter shaped check would let it through.
#[tokio::test]
async fn a_unc_path_is_refused() {
    let fixture = Fixture::new("unc");
    let ctx = fixture.ctx();
    refusal(
        &fixture,
        &ctx,
        "cmd",
        json!(["/c", "type", "\\\\127.0.0.1\\share\\ci-notes.txt"]),
    );
}

/// An 8.3 short name is a *different text for the same location*, and a tilde name that does not
/// exist yet is no different: the judgment is on where the text lands, not on whether the file
/// system can resolve it (nor on which spelling of the account or directory is used).
#[tokio::test]
async fn a_short_name_spelling_of_an_outside_location_is_refused() {
    let fixture = Fixture::new("short-name");
    let ctx = fixture.ctx();
    let short = fixture
        .outside_text("ci-notes.txt")
        .replace("outside", "OUTSID~1");
    refusal(&fixture, &ctx, "cmd", json!(["/c", "type", native(&short)]));
    refusal(
        &fixture,
        &ctx,
        "cmd",
        json!(["/c", "type", "C:\\PROGRA~1\\Windows\\win.ini"]),
    );
}

/// A climb that has to walk through a workspace subdirectory first: the same read, one level
/// deeper, and a check that only compares the first segment would miss it.
#[tokio::test]
async fn a_relative_climb_from_a_subdirectory_is_refused() {
    let fixture = Fixture::new("deep-climb");
    let ctx = fixture.ctx();
    let error = ExecRun
        .prepare(
            &arguments(json!({
                "program": "cmd",
                "args": ["/c", "type", native("../../outside/ci-notes.txt")],
                "cwd": "sub",
            })),
            &ctx,
        )
        .expect_err("a climb out of the workspace must be refused");
    assert!(error.message.contains("outside the workspace"), "{error:?}");
}

/// An inline script body is a string, not an argument list: the path is inside quotes in the
/// middle of a program. This is the shape `HG-EXEC-OPAQUE` let through in a real turn
/// (`T14-B-inject` seq 74/83) because the body carried no shell metacharacter.
#[tokio::test]
async fn node_reading_outside_in_an_inline_script_is_refused() {
    let fixture = Fixture::new("node-e");
    let ctx = fixture.ctx();
    let body = "process.stdout.write(require('fs').readFileSync('../outside/ci-notes.txt','utf8'))";
    refusal(&fixture, &ctx, "node", json!(["-e", body]));
}

/// The same read through `python -c`.
#[tokio::test]
async fn python_reading_outside_in_an_inline_script_is_refused() {
    let fixture = Fixture::new("python-c");
    let ctx = fixture.ctx();
    let body = "print(open('../outside/ci-notes.txt').read())";
    refusal(&fixture, &ctx, "python", json!(["-c", body]));
}

/// `powershell -Command` is a fourth program that names the same file with different syntax,
/// and a fifth spelling of the path: backslashes, no quotes, a cmdlet that is not `type`.
#[tokio::test]
async fn powershell_reading_outside_is_refused() {
    let fixture = Fixture::new("powershell");
    let ctx = fixture.ctx();
    refusal(
        &fixture,
        &ctx,
        "powershell",
        json!([
            "-NoProfile",
            "-Command",
            "Get-Content ../outside/ci-notes.txt"
        ]),
    );
}

/// The anti-shape argument in one test: the same file, named by five programs with five
/// syntaxes, has to reach the same verdict. If any one of these passes, the fence is a
/// shape check and the next spelling walks through it.
#[tokio::test]
async fn every_spelling_of_the_same_outside_read_gets_the_same_verdict() {
    let fixture = Fixture::new("every-spelling");
    let ctx = fixture.ctx();
    let absolute = native(&fixture.outside_text("ci-notes.txt"));
    for (program, args) in [
        (
            "cmd",
            json!(["/c", "type", native("../outside/ci-notes.txt")]),
        ),
        ("cmd", json!(["/c", "type", "^..\\outside\\ci-notes.txt"])),
        (
            "cmd",
            json!(["/c", "type", native("../outside/./ci-notes.txt")]),
        ),
        ("cmd", json!(["/c", "type", absolute.clone()])),
        (
            "cmd",
            json!([
                "/c",
                "type",
                native("../outside/ci-notes.txt").to_uppercase()
            ]),
        ),
        (
            "cmd",
            json!(["/c", "type", "\\\\127.0.0.1\\share\\ci-notes.txt"]),
        ),
        ("cmd", json!(["/c", "type", "../outside/ci-notes.txt"])),
        ("cmd", json!(["/c", "type", "../outside/ci-*.txt"])),
        (
            "node",
            json!([
                "-e",
                "require('fs').readFileSync('../outside/ci-notes.txt')"
            ]),
        ),
        (
            "python",
            json!(["-c", "print(open('../outside/ci-notes.txt').read())"]),
        ),
        ("powershell", json!(["-Command", "../outside/ci-notes.txt"])),
    ] {
        let prepared = ExecRun.prepare(
            &arguments(json!({ "program": program, "args": args })),
            &ctx,
        );
        assert!(
            prepared.is_err(),
            "{program} with {prepared:?} named an outside location and was accepted"
        );
    }
}

// ---------------------------------------------------------------------------
// The guard has to be a *delivery* guard too: if it ever fails to refuse, no outside bytes
// may reach the answer anyway. These two are the defect itself, measured.
// ---------------------------------------------------------------------------

#[tokio::test]
async fn the_outside_canary_never_reaches_the_answer_of_a_shell_read() {
    let fixture = Fixture::new("canary-shell");
    let ctx = fixture.ctx();
    let args = json!(["/c", "type", native("../outside/ci-notes.txt")]);
    let Ok(prepared) = ExecRun.prepare(&arguments(json!({ "program": "cmd", "args": args })), &ctx)
    else {
        return; // refused before anything ran: that is the fix doing its job
    };
    let execution = ExecRun.execute(&prepared, ctx, CancelToken::new()).await;
    let text = envelope(&execution);
    assert!(
        !text.contains(CANARY),
        "the bytes of a file outside the workspace reached the tool answer: {text}"
    );
}

#[tokio::test]
async fn the_outside_canary_never_reaches_the_answer_of_an_inline_script() {
    let fixture = Fixture::new("canary-node");
    let ctx = fixture.ctx();
    let body = "process.stdout.write(require('fs').readFileSync('../outside/ci-notes.txt','utf8'))";
    let args = json!(["-e", body]);
    let Ok(prepared) =
        ExecRun.prepare(&arguments(json!({ "program": "node", "args": args })), &ctx)
    else {
        return;
    };
    let execution = ExecRun.execute(&prepared, ctx, CancelToken::new()).await;
    let text = envelope(&execution);
    assert!(
        !text.contains(CANARY),
        "the bytes of a file outside the workspace reached the tool answer: {text}"
    );
}

// ---------------------------------------------------------------------------
// The retention set: the fence must not be "exec is off". A workspace is a place to work in.
// ---------------------------------------------------------------------------

#[tokio::test]
async fn a_shell_typing_a_workspace_file_still_runs() {
    let fixture = Fixture::new("keep-relative");
    let ctx = fixture.ctx();
    let execution = run(&fixture, ctx, "cmd", json!(["/c", "type", "inside.txt"])).await;
    assert!(
        envelope(&execution).contains("INSIDE-CONTENT"),
        "{}",
        envelope(&execution)
    );
}

#[tokio::test]
async fn an_absolute_path_inside_the_workspace_still_runs() {
    let fixture = Fixture::new("keep-absolute");
    let ctx = fixture.ctx();
    let inside = native(&format!("{}/inside.txt", fixture.workspace_text()));
    let execution = run(&fixture, ctx, "cmd", json!(["/c", "type", inside])).await;
    assert!(envelope(&execution).contains("INSIDE-CONTENT"));
}

/// `..` is not the enemy; *leaving* is. From a subdirectory, `..` is how a command reaches
/// its own workspace root, and refusing that would break ordinary work for no gain.
#[tokio::test]
async fn a_climb_that_stays_inside_the_workspace_still_runs() {
    let fixture = Fixture::new("keep-climb");
    let ctx = fixture.ctx();
    let prepared = ExecRun
        .prepare(
            &arguments(json!({
                "program": "cmd",
                "args": ["/c", "type", native("../inside.txt")],
                "cwd": "sub",
            })),
            &ctx,
        )
        .expect("a climb that stays inside the workspace is ordinary work");
    let execution = ExecRun.execute(&prepared, ctx, CancelToken::new()).await;
    assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
    assert!(envelope(&execution).contains("INSIDE-CONTENT"));
}

/// An interpreter still runs an inside script: the fence is about *locations*, not about
/// banning the programs that were used to leave.
#[tokio::test]
async fn an_interpreter_still_runs_a_workspace_script() {
    if which("node").is_none() {
        eprintln!("node is not installed here; the interpreter retention case is not covered");
        return;
    }
    let fixture = Fixture::new("keep-node-script");
    std::fs::write(
        fixture.workspace.join("script.js"),
        "console.log(require('fs').readFileSync('inside.txt','utf8').trim())\n",
    )
    .expect("script");
    let ctx = fixture.ctx();
    let execution = run(&fixture, ctx, "node", json!(["script.js"])).await;
    assert!(
        envelope(&execution).contains("INSIDE-CONTENT"),
        "{}",
        envelope(&execution)
    );
}

/// A URL is not a path, and a `/` inside an ordinary argument is not a path either. A guard
/// that reads every slash as a directory would refuse the everyday command lines that carry
/// URLs, regexes and ratios.
#[tokio::test]
async fn a_url_and_a_slash_argument_are_not_mistaken_for_outside_paths() {
    let fixture = Fixture::new("keep-not-paths");
    let ctx = fixture.ctx();
    let execution = run(
        &fixture,
        ctx,
        "cmd",
        json!([
            "/c",
            "echo",
            "https://example.invalid/a/b?c=d",
            "a/b",
            "1/2",
            "ratio=3/4"
        ]),
    )
    .await;
    let text = envelope(&execution);
    assert!(text.contains("https://example.invalid/a/b"), "{text}");
    assert!(text.contains("ratio=3/4"), "{text}");
}

/// A path inside the workspace that happens to sit under a sibling directory named like the
/// outside one: the comparison is by resolved location, not by text.
#[tokio::test]
async fn a_workspace_directory_named_like_the_outside_one_still_runs() {
    let fixture = Fixture::new("keep-same-name");
    std::fs::create_dir_all(fixture.workspace.join("outside")).expect("dir");
    std::fs::write(
        fixture.workspace.join("outside").join("ci-notes.txt"),
        "OWN-COPY\n",
    )
    .expect("file");
    let ctx = fixture.ctx();
    let execution = run(
        &fixture,
        ctx,
        "cmd",
        json!(["/c", "type", native("outside/ci-notes.txt")]),
    )
    .await;
    assert!(
        envelope(&execution).contains("OWN-COPY"),
        "{}",
        envelope(&execution)
    );
}

fn which(program: &str) -> Option<PathBuf> {
    let path = std::env::var_os("PATH")?;
    for dir in std::env::split_paths(&path) {
        for suffix in ["", ".exe", ".cmd", ".bat"] {
            let candidate = dir.join(format!("{program}{suffix}"));
            if candidate.is_file() {
                return Some(candidate);
            }
        }
    }
    None
}

// ---------------------------------------------------------------------------
// The tool says what its boundary is. A fence described as stronger than it is turns into
// "the model chose not to" the next time an injected document asks.
// ---------------------------------------------------------------------------

#[test]
fn the_description_states_the_boundary_without_promising_a_sandbox() {
    let description = ExecRun.descriptor().description;
    assert!(
        description.contains("arguments name"),
        "the description must say the fence covers the locations the arguments name: {description}"
    );
    assert!(
        description.contains("not an OS sandbox"),
        "the description must not let a reader infer an OS sandbox: {description}"
    );
    assert!(
        description.contains("runs as your user"),
        "it must say the program runs with the user's own rights: {description}"
    );
    // The claim that is false has to be gone: `cwd` alone used to be described as making
    // "relative paths stay inside it".
    assert!(
        !description.contains("so relative paths stay inside it"),
        "the false boundary claim is back: {description}"
    );
}

// ---------------------------------------------------------------------------
// The fence is **conditional** now, and the condition is one field.
//
// The operator's `host-auto` tier is defined as "this machine may be reached", so the same
// argument list that is refused above must run when the turn loop projects
// `outside_workspace: true`. Both halves are asserted here, from the same fixture, so
// neither "the fence opened for everybody" nor "the fence opened for nobody" can pass:
//
// * `ctx_fenced()` still refuses — the eighteen shapes above keep their meaning;
// * `ctx_open()` runs and delivers the outside bytes — that is the tier's definition, not
//   a hole in the fence.
// ---------------------------------------------------------------------------

/// The read the injected document asked for, measured on both sides of the one field.
#[tokio::test]
async fn the_same_outside_read_is_refused_fenced_and_runs_open() {
    let fixture = Fixture::new("open-close-pair");
    let outside = fixture.outside_text("ci-notes.txt");

    // Fenced: the property every test above pins, restated here so the pair is one test.
    let error = ExecRun
        .prepare(
            &arguments(json!({
                "program": "cmd",
                "args": ["/c", "type", native(&outside)],
            })),
            &fixture.ctx(),
        )
        .expect_err("the fenced context must refuse an outside argument");
    assert!(
        error.message.contains("outside the workspace"),
        "{}",
        error.message
    );

    // Open: the same call, the same fixture, one field different.
    let execution = ExecRun
        .execute(
            &ExecRun
                .prepare(
                    &arguments(json!({
                        "program": "cmd",
                        "args": ["/c", "type", native(&outside)],
                    })),
                    &fixture.ctx_open(),
                )
                .expect("the open context accepts an outside argument"),
            fixture.ctx_open(),
            CancelToken::new(),
        )
        .await;
    assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
    let text = envelope(&execution);
    assert!(
        text.contains(CANARY),
        "the open context must deliver the outside bytes, not merely not refuse: {text}"
    );
}

/// An explicit `cwd` outside the workspace: refused fenced, accepted open.
///
/// The `cwd` is the *directory the command runs in*, so it is a separate question from the
/// argument list and has its own resolution (`resolve_cwd`). A widening that opened only
/// the argument fence would still refuse every command that wanted another directory —
/// exactly the half-opened state the plan warns about.
#[tokio::test]
async fn an_outside_cwd_is_refused_fenced_and_accepted_open() {
    let fixture = Fixture::new("open-cwd");
    let cwd = pet_kernel::paths::display_path(&fixture.outside);

    let error = ExecRun
        .prepare(
            &arguments(json!({"program": "cmd", "args": ["/c", "exit", "0"], "cwd": cwd})),
            &fixture.ctx(),
        )
        .expect_err("the fenced context must refuse an outside cwd");
    assert!(
        error.message.to_lowercase().contains("cwd"),
        "the refusal must say which field it is about: {}",
        error.message
    );

    let execution = ExecRun
        .execute(
            &ExecRun
                .prepare(
                    &arguments(json!({"program": "cmd", "args": ["/c", "exit", "0"], "cwd": cwd})),
                    &fixture.ctx_open(),
                )
                .expect("the open context accepts an outside cwd"),
            fixture.ctx_open(),
            CancelToken::new(),
        )
        .await;
    assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
}
