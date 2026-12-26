//! W19-AUDIT ⑤: a process that outlives the call, with an owner.
//!
//! `exec.run` waits for the program to exit, so "start a local server and look at it" and "run
//! the long build while I keep reading" had no shape at all. These tests are about the
//! *lifecycle*, not about the prompt: a process registered under a task id, bound to the turn
//! that started it, stopped by that turn's cancel, stopped when a later turn arrives, stopped
//! when its lifetime runs out, and proven gone — by an enumeration this test does not trust the
//! tool's own word for.
//!
//! The external proof is `tasklist`: the harness's own job object says "no processes", and a
//! process listing from outside the process says the pid is not there either. Both, because a
//! job that lies about being empty is exactly the bug this class of change produces.
#![cfg(windows)]

use std::sync::Arc;
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use pet_kernel::event::{ErrorClass, Outcome};
use pet_kernel::ports::{Tool, ToolContext};
use pet_kernel::{CancelToken, Identity};

use pet_tools::background::{BackgroundProcesses, ExecList, ExecStart, ExecStop};

/// A program that stays alive for about a minute without touching any file.
///
/// `ping` with a loop count is the cheapest such program on Windows and needs no interpreter —
/// which matters here: this lane must not need `--allow-interpreters` to test a lifecycle.
const SLOW_PROGRAM: &str = "ping";
const SLOW_ARGS: [&str; 3] = ["-n", "60", "127.0.0.1"];

struct Fixture {
    root: std::path::PathBuf,
    workspace: std::path::PathBuf,
    processes: Arc<BackgroundProcesses>,
}

impl Fixture {
    fn new(label: &str) -> Fixture {
        let root = std::env::temp_dir().join(format!(
            "pet-w19-bg-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        std::fs::write(workspace.join("inside.txt"), "INSIDE\n").expect("file");
        let processes = Arc::new(BackgroundProcesses::new());
        processes.set_retention_log(Arc::new(MemoryRetentionLog));
        Fixture {
            root,
            workspace,
            processes,
        }
    }

    fn ctx(&self, turn: &str) -> ToolContext {
        ToolContext {
            identity: Identity::new(
                "profile:w19",
                "instance:w19",
                1,
                "backend:w19",
                "session:w19",
                "branch:w19",
            )
            .with_turn(turn)
            .with_operation("operation:w19"),
            workspace_root: self.workspace.clone(),
            permission_revision: 1,
            non_interactive: true,
            outside_workspace: false,
        }
    }

    fn start(&self) -> ExecStart {
        ExecStart::new(Arc::clone(&self.processes))
    }

    fn list(&self) -> ExecList {
        ExecList::new(Arc::clone(&self.processes))
    }

    fn stop(&self) -> ExecStop {
        ExecStop::new(Arc::clone(&self.processes))
    }
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

fn runtime() -> tokio::runtime::Runtime {
    tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .expect("runtime")
}

fn arguments(program: &str, args: &[&str]) -> Value {
    json!({"program": program, "args": args})
}

/// Starts one process and returns its task id and pid, failing loudly when it did not start.
fn start_slow(fixture: &Fixture, turn: &str, cancel: CancelToken) -> (String, u64) {
    let ctx = fixture.ctx(turn);
    let prepared = fixture
        .start()
        .prepare(&arguments(SLOW_PROGRAM, &SLOW_ARGS), &ctx)
        .expect("prepare");
    let execution = runtime().block_on(fixture.start().execute(&prepared, ctx, cancel));
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let details = execution.details.expect("details");
    (
        details["taskId"].as_str().expect("taskId").to_string(),
        details["pid"].as_u64().expect("pid"),
    )
}

fn list_details(fixture: &Fixture, turn: &str) -> Value {
    let ctx = fixture.ctx(turn);
    let prepared = fixture
        .list()
        .prepare(&json!({}), &ctx)
        .expect("prepare list");
    let execution = runtime().block_on(fixture.list().execute(&prepared, ctx, CancelToken::new()));
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    execution.details.expect("details")
}

fn entry_of<'a>(details: &'a Value, task_id: &str) -> &'a Value {
    details["processes"]
        .as_array()
        .expect("processes")
        .iter()
        .find(|entry| entry["taskId"].as_str() == Some(task_id))
        .expect("the task id must be listed")
}

/// Whether the operating system still has this pid, asked from outside the harness.
///
/// This is the check that must not be the harness's own opinion: `activeProcesses` comes from
/// the job object the harness owns, and a job that reports zero while the process runs would be
/// believed by both halves of the tool if this test did not look from the outside.
fn process_exists(pid: u64) -> bool {
    let output = std::process::Command::new("tasklist")
        .args(["/FI", &format!("PID eq {pid}"), "/NH", "/FO", "CSV"])
        .output()
        .expect("tasklist runs");
    let text = String::from_utf8_lossy(&output.stdout).to_string();
    text.contains(&format!("\"{pid}\""))
}

fn wait_until_stopped(fixture: &Fixture, turn: &str, task_id: &str, within: Duration) -> Value {
    let deadline = Instant::now() + within;
    loop {
        let details = list_details(fixture, turn);
        let entry = entry_of(&details, task_id).clone();
        if entry["state"].as_str() != Some("running") || Instant::now() >= deadline {
            return entry;
        }
        std::thread::sleep(Duration::from_millis(100));
    }
}

#[test]
fn exec_start_registers_a_process_and_exec_list_reports_it() {
    let fixture = Fixture::new("register");
    let (task_id, pid) = start_slow(&fixture, "turn:w19-a", CancelToken::new());
    assert!(process_exists(pid), "the started process must be running");

    let details = list_details(&fixture, "turn:w19-a");
    let entry = entry_of(&details, &task_id);
    assert_eq!(entry["state"], json!("running"), "{entry}");
    assert_eq!(entry["ownedByThisTurn"], json!(true), "{entry}");
    assert_eq!(entry["pid"], json!(pid), "{entry}");
    assert_eq!(entry["program"], json!(SLOW_PROGRAM), "{entry}");
    assert!(
        entry["resolvedExecutable"]
            .as_str()
            .unwrap_or_default()
            .to_lowercase()
            .contains("ping"),
        "the answer must also say what was actually resolved: {entry}"
    );
    // The tree count is the job object's own answer. It is asserted as "at least the process
    // we started" rather than an exact number: a console-subsystem program can pull a helper
    // into the job on this platform, and an exact number here would be a claim about Windows
    // rather than about the lifecycle. The exact count that matters is zero, asserted after
    // the stop, and even that is checked again from outside this process.
    assert!(
        entry["activeProcesses"].as_u64().unwrap_or(0) >= 1,
        "the started process must be in the job: {entry}"
    );

    let stop = {
        let ctx = fixture.ctx("turn:w19-a");
        let prepared = fixture
            .stop()
            .prepare(&json!({"taskId": task_id}), &ctx)
            .expect("prepare stop");
        runtime().block_on(fixture.stop().execute(&prepared, ctx, CancelToken::new()))
    };
    assert_eq!(stop.outcome, Outcome::Succeeded, "{}", stop.summary);
    let stopped = stop.details.expect("details");
    assert_eq!(stopped["state"], json!("stopped"), "{stopped}");
    assert_eq!(
        stopped["activeProcesses"],
        json!(0),
        "the whole tree must be gone, not just the direct child: {stopped}"
    );
    assert!(
        !process_exists(pid),
        "pid {pid} is still in the operating system's process list after exec.stop"
    );
    let _ = std::fs::remove_dir_all(&fixture.root);
}

/// Cancelling the turn is the one signal that reaches a process whose tool call has long
/// returned. This is the acceptance shape the audit asks for: start a long process, cancel the
/// turn, and the tree is empty — proven from outside the process.
#[test]
fn cancelling_the_turn_stops_the_process_tree() {
    let fixture = Fixture::new("cancel");
    let cancel = CancelToken::new();
    let (task_id, pid) = start_slow(&fixture, "turn:w19-b", cancel.clone());
    assert!(process_exists(pid), "the process must be running first");

    cancel.cancel("user_stop", "2026-11-16T00:00:00.000Z");
    let entry = wait_until_stopped(&fixture, "turn:w19-b", &task_id, Duration::from_secs(15));
    assert_eq!(entry["state"], json!("stopped"), "{entry}");
    assert_eq!(
        entry["stopReason"],
        json!("the turn was cancelled"),
        "{entry}"
    );
    assert_eq!(entry["activeProcesses"], json!(0), "{entry}");
    let gone_deadline = Instant::now() + Duration::from_secs(10);
    while process_exists(pid) && Instant::now() < gone_deadline {
        std::thread::sleep(Duration::from_millis(100));
    }
    assert!(!process_exists(pid), "pid {pid} survived the turn's cancel");
    let _ = std::fs::remove_dir_all(&fixture.root);
}

/// A process nobody owns is the defect this item exists to prevent. A later turn's `exec.start`
/// stops what an earlier one left, and the answer says so instead of listing it as if it were a
/// live fact.
///
/// The reclamation used to happen inside `exec.list`, which made "what is running?" a question
/// that stopped things (L1 §16.6): a read is a read now, and the sweep happens where a new
/// process is admitted.
#[test]
fn a_process_left_by_an_earlier_turn_is_stopped_and_reported() {
    let fixture = Fixture::new("reclaim");
    let (task_id, pid) = start_slow(&fixture, "turn:w19-c", CancelToken::new());

    // Reading does not stop it.
    let details = list_details(&fixture, "turn:w19-d");
    assert!(
        details.get("reclaimed").is_none(),
        "a read must not reclaim: {details}"
    );
    assert_eq!(
        entry_of(&details, &task_id)["state"],
        json!("running"),
        "the earlier turn's process must still be running after a read"
    );
    assert!(process_exists(pid));

    // Admitting a process in the later turn is what stops it, and the answer names it.
    let ctx = fixture.ctx("turn:w19-d");
    let prepared = fixture
        .start()
        .prepare(&arguments(SLOW_PROGRAM, &SLOW_ARGS), &ctx)
        .expect("prepare");
    let execution = runtime().block_on(fixture.start().execute(&prepared, ctx, CancelToken::new()));
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let details = execution.details.expect("details");
    assert!(
        details["reclaimed"]
            .as_array()
            .expect("reclaimed")
            .iter()
            .any(|id| id.as_str() == Some(task_id.as_str())),
        "the earlier turn's process must be named as reclaimed: {details}"
    );
    let entry = wait_until_stopped(&fixture, "turn:w19-d", &task_id, Duration::from_secs(15));
    assert_eq!(entry["state"], json!("stopped"), "{entry}");
    assert_eq!(entry["ownedByThisTurn"], json!(false), "{entry}");
    let gone_deadline = Instant::now() + Duration::from_secs(10);
    while process_exists(pid) && Instant::now() < gone_deadline {
        std::thread::sleep(Duration::from_millis(100));
    }
    assert!(
        !process_exists(pid),
        "pid {pid} survived the arrival of the next turn"
    );
    let _ = std::fs::remove_dir_all(&fixture.root);
}

#[test]
fn the_registry_refuses_a_process_past_its_ceiling_and_names_the_running_ids() {
    let fixture = Fixture::new("ceiling");
    let mut started = Vec::new();
    for index in 0..pet_tools::background::MAX_BACKGROUND_PROCESSES {
        let (task_id, pid) = start_slow(&fixture, "turn:w19-e", CancelToken::new());
        assert!(process_exists(pid), "process {index} must be running");
        started.push((task_id, pid));
    }
    let ctx = fixture.ctx("turn:w19-e");
    let prepared = fixture
        .start()
        .prepare(&arguments(SLOW_PROGRAM, &SLOW_ARGS), &ctx);
    // The refusal may land in either place: `prepare` refuses what it can see without the
    // registry, and the registry's ceiling is only knowable at the exec point.
    match prepared {
        Err(error) => assert_eq!(error.class, ErrorClass::InvalidInput),
        Ok(prepared) => {
            let execution =
                runtime().block_on(fixture.start().execute(&prepared, ctx, CancelToken::new()));
            assert_eq!(execution.outcome, Outcome::Failed, "{}", execution.summary);
            assert_eq!(execution.error_class, Some(ErrorClass::ResourceExhausted));
            assert!(
                execution.summary.contains(&started[0].0),
                "the refusal must name the ids that are running: {}",
                execution.summary
            );
        }
    }
    for (task_id, _) in started {
        let ctx = fixture.ctx("turn:w19-e");
        let prepared = fixture
            .stop()
            .prepare(&json!({"taskId": task_id}), &ctx)
            .expect("prepare stop");
        let _ = runtime().block_on(fixture.stop().execute(&prepared, ctx, CancelToken::new()));
    }
    let _ = std::fs::remove_dir_all(&fixture.root);
}

/// "I do not hold that id" is not "it is already stopped": those are two different facts and
/// only one of them is good news.
#[test]
fn exec_stop_refuses_an_id_the_deployment_does_not_hold() {
    let fixture = Fixture::new("unknown-id");
    let ctx = fixture.ctx("turn:w19-f");
    let prepared = fixture
        .stop()
        .prepare(&json!({"taskId": "bg-999"}), &ctx)
        .expect("prepare");
    let execution = runtime().block_on(fixture.stop().execute(&prepared, ctx, CancelToken::new()));
    assert_eq!(execution.outcome, Outcome::Failed, "{}", execution.summary);
    assert_eq!(execution.error_class, Some(ErrorClass::NotFound));
    assert!(
        execution.summary.contains("bg-999"),
        "the refusal must name the id that was asked for: {}",
        execution.summary
    );
    let _ = std::fs::remove_dir_all(&fixture.root);
}

/// The lifetime is a deadline, not a suggestion: nothing keeps running because it was started in
/// the background.
#[test]
fn a_background_process_is_stopped_when_its_lifetime_runs_out() {
    let fixture = Fixture::new("lifetime");
    let ctx = fixture.ctx("turn:w19-g");
    let prepared = fixture
        .start()
        .prepare(
            &json!({"program": SLOW_PROGRAM, "args": SLOW_ARGS, "lifetimeMs": 300}),
            &ctx,
        )
        .expect("prepare");
    let execution = runtime().block_on(fixture.start().execute(&prepared, ctx, CancelToken::new()));
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let details = execution.details.expect("details");
    let task_id = details["taskId"].as_str().expect("taskId").to_string();
    let pid = details["pid"].as_u64().expect("pid");

    let entry = wait_until_stopped(&fixture, "turn:w19-g", &task_id, Duration::from_secs(15));
    assert_eq!(entry["state"], json!("stopped"), "{entry}");
    assert_eq!(
        entry["stopReason"],
        json!("its 300 ms lifetime ran out"),
        "{entry}"
    );
    let gone_deadline = Instant::now() + Duration::from_secs(10);
    while process_exists(pid) && Instant::now() < gone_deadline {
        std::thread::sleep(Duration::from_millis(100));
    }
    assert!(!process_exists(pid), "pid {pid} outlived its lifetime");
    let _ = std::fs::remove_dir_all(&fixture.root);
}

/// Without an explicit `lifetimeMs` no wall-clock timer is armed: the view says there is no
/// deadline and no lifetime enforcement, and the process is not killed for age alone. An
/// explicit lifetime past the old ten-minute default / thirty-minute ceiling is accepted.
#[test]
fn no_implicit_timer_is_armed_and_a_long_explicit_lifetime_is_honoured() {
    let fixture = Fixture::new("no-implicit-timer");
    let (task_id, pid) = start_slow(&fixture, "turn:w19-i1", CancelToken::new());
    let details = list_details(&fixture, "turn:w19-i1");
    let entry = entry_of(&details, &task_id);
    assert_eq!(entry["state"], json!("running"), "{entry}");
    assert_eq!(
        entry["deadlineAt"],
        Value::Null,
        "no implicit deadline is invented: {entry}"
    );
    assert_eq!(entry["deadlineScope"], json!("session_end"), "{entry}");
    assert_eq!(
        entry["lifetimeEnforced"],
        json!(false),
        "with no explicit lifetime there is no wall-clock timer to enforce: {entry}"
    );
    assert_eq!(entry["lifetimeMs"], Value::Null, "{entry}");
    assert!(process_exists(pid));
    let stop = {
        let ctx = fixture.ctx("turn:w19-i1");
        let prepared = fixture
            .stop()
            .prepare(&json!({"taskId": task_id}), &ctx)
            .expect("prepare stop");
        runtime().block_on(fixture.stop().execute(&prepared, ctx, CancelToken::new()))
    };
    assert_eq!(stop.outcome, Outcome::Succeeded, "{}", stop.summary);

    // An explicit lifetime beyond both the old 10-minute default and the old 30-minute ceiling
    // is a positive integer the caller may choose; it arms a real explicit deadline.
    let long_lifetime = 31 * 60 * 1000u64;
    let ctx = fixture.ctx("turn:w19-i2");
    let prepared = fixture
        .start()
        .prepare(
            &json!({"program": SLOW_PROGRAM, "args": SLOW_ARGS, "lifetimeMs": long_lifetime}),
            &ctx,
        )
        .expect("an explicit lifetime longer than 30 minutes is accepted");
    let execution = runtime().block_on(fixture.start().execute(&prepared, ctx, CancelToken::new()));
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let details = execution.details.expect("details");
    let long_id = details["taskId"].as_str().expect("taskId").to_string();
    assert_eq!(details["deadlineScope"], json!("explicit"), "{details}");
    assert_eq!(details["lifetimeEnforced"], json!(true), "{details}");
    assert_eq!(details["lifetimeMs"], json!(long_lifetime), "{details}");
    assert!(
        details["deadlineAt"].as_str().is_some(),
        "an explicit lifetime names its deadline timestamp: {details}"
    );

    let ctx = fixture.ctx("turn:w19-i2");
    let prepared = fixture
        .stop()
        .prepare(&json!({"taskId": long_id}), &ctx)
        .expect("prepare stop");
    let _ = runtime().block_on(fixture.stop().execute(&prepared, ctx, CancelToken::new()));
    let _ = std::fs::remove_dir_all(&fixture.root);
}

/// A background process that exits on its own is reported as `exited` with its own exit code;
/// there is no stop reason pretending somebody killed it.
#[test]
fn a_background_process_that_finishes_reports_exited_with_its_exit_code() {
    let fixture = Fixture::new("natural-exit");
    let ctx = fixture.ctx("turn:w19-natural");
    let prepared = fixture
        .start()
        .prepare(
            &json!({"program": "cmd", "args": ["/c", "exit", "7"]}),
            &ctx,
        )
        .expect("prepare");
    let execution = runtime().block_on(fixture.start().execute(&prepared, ctx, CancelToken::new()));
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let details = execution.details.expect("details");
    let task_id = details["taskId"].as_str().expect("taskId").to_string();
    let entry = wait_until_stopped(
        &fixture,
        "turn:w19-natural",
        &task_id,
        Duration::from_secs(10),
    );
    assert_eq!(entry["state"], json!("exited"), "{entry}");
    assert_eq!(entry["exitCode"], json!(7), "{entry}");
    assert_eq!(entry["stopReason"], Value::Null, "{entry}");
    assert_eq!(entry["deadlineAt"], Value::Null, "{entry}");
    let _ = std::fs::remove_dir_all(&fixture.root);
}

struct MemoryRetentionLog;

impl pet_tools::background::RetentionLog for MemoryRetentionLog {
    fn record(&self, _record: &pet_tools::background::RetentionRecord) -> Result<String, String> {
        Ok("event:test-retention".to_string())
    }
}

/// A process with no explicit lifetime is owned by the turn until the user retains it; the
/// retain moves it to the session and a session end still stops it.
#[test]
fn a_retained_process_without_a_lifetime_lives_until_the_session_ends() {
    let fixture = Fixture::new("retain-session-end");
    fixture
        .processes
        .set_retention_log(Arc::new(MemoryRetentionLog));
    let ctx = fixture.ctx("turn:w19-retain");
    let (task_id, pid) = start_slow(&fixture, "turn:w19-retain", CancelToken::new());
    fixture
        .processes
        .retain(&task_id, &ctx.identity, None)
        .expect("retain");
    let details = list_details(&fixture, "turn:w19-retain");
    let entry = entry_of(&details, &task_id);
    assert_eq!(entry["ownerScope"], json!("session"), "{entry}");
    assert_eq!(entry["cancelArmed"], json!(false), "{entry}");
    assert_eq!(entry["lifetimeEnforced"], json!(false), "{entry}");
    assert_eq!(entry["deadlineAt"], Value::Null, "{entry}");
    assert_eq!(entry["state"], json!("running"), "{entry}");
    assert!(process_exists(pid));

    let stopped = runtime().block_on(fixture.processes.stop_session(&ctx.identity));
    assert_eq!(stopped, vec![task_id.clone()]);
    let entry = wait_until_stopped(
        &fixture,
        "turn:w19-retain",
        &task_id,
        Duration::from_secs(15),
    );
    assert_eq!(entry["state"], json!("stopped"), "{entry}");
    assert_eq!(entry["stopReason"], json!("its session ended"), "{entry}");
    let gone_deadline = Instant::now() + Duration::from_secs(10);
    while process_exists(pid) && Instant::now() < gone_deadline {
        std::thread::sleep(Duration::from_millis(100));
    }
    assert!(
        !process_exists(pid),
        "pid {pid} survived the session ending"
    );
    let _ = std::fs::remove_dir_all(&fixture.root);
}

#[test]
fn a_lifetime_outside_the_range_is_refused_rather_than_replaced() {
    let fixture = Fixture::new("bad-lifetime");
    let ctx = fixture.ctx("turn:w19-h");
    for value in [
        json!(0),
        json!(pet_tools::background::BACKGROUND_LIFETIME_MAX_MS + 1),
        json!("soon"),
    ] {
        let error = fixture
            .start()
            .prepare(
                &json!({"program": SLOW_PROGRAM, "args": SLOW_ARGS, "lifetimeMs": value}),
                &ctx,
            )
            .expect_err("a lifetime outside the range is not a lifetime");
        assert_eq!(error.class, ErrorClass::InvalidInput, "{value}");
        assert!(
            error.message.contains("lifetimeMs"),
            "the refusal must name the option, got {:?}",
            error.message
        );
    }
    let _ = std::fs::remove_dir_all(&fixture.root);
}

// ---------------------------------------------------------------------------
// 域二 2-04: the shell's alias of a search is refused at the entrance
// ---------------------------------------------------------------------------

use pet_tools::ExecRun;

fn exec_prepare(fixture: &Fixture, program: &str, args: &[&str]) -> Result<Value, String> {
    let ctx = fixture.ctx("turn:w19-guard");
    match ExecRun.prepare(&arguments(program, args), &ctx) {
        Ok(_) => Ok(json!(null)),
        Err(error) => Err(format!("{:?}: {}", error.class, error.message)),
    }
}

/// The open tier: this is where the guard has to do the work.
///
/// Inside the fenced tier the *fence* already refuses a path outside the workspace, so a
/// test that ran only there would assert the fence's message and never reach this rule. The
/// case the rule exists for is the operator who has said "this machine is in reach": the fence
/// is open, and a long-running `rg /` is still the wrong question.
fn exec_prepare_open(fixture: &Fixture, program: &str, args: &[&str]) -> Result<Value, String> {
    let mut ctx = fixture.ctx("turn:w19-guard");
    ctx.outside_workspace = true;
    match ExecRun.prepare(&arguments(program, args), &ctx) {
        Ok(_) => Ok(json!(null)),
        Err(error) => Err(format!("{:?}: {}", error.class, error.message)),
    }
}

/// One `rg /` can run for a very long time and answer with the first files of a disk.
/// The refusal has to happen before the spawn, and it has to point at the tool that does this
/// with a deadline and a statement about what it did not look at.
#[test]
fn exec_run_refuses_a_search_aimed_at_a_drive_root() {
    let fixture = Fixture::new("guard-root");
    let error = exec_prepare_open(&fixture, "rg", &["needle", "C:/"])
        .expect_err("a search of a drive root must be refused before any process starts");
    assert!(error.contains("InvalidInput"), "{error}");
    assert!(
        error.contains("fs.search"),
        "the refusal must point at the tool that does this properly: {error}"
    );
    let error = exec_prepare_open(&fixture, "grep", &["-r", "needle", "C:/"])
        .expect_err("grep -r is the same mistake");
    assert!(error.contains("fs.search"), "{error}");
    let _ = std::fs::remove_dir_all(&fixture.root);
}

#[test]
fn exec_run_refuses_the_shell_form_of_the_same_search() {
    let fixture = Fixture::new("guard-shell");
    let error = exec_prepare_open(&fixture, "cmd", &["/c", "rg", "needle", "C:/"])
        .expect_err("the shell form must not be a way around the guard");
    assert!(error.contains("fs.search"), "{error}");
    let _ = std::fs::remove_dir_all(&fixture.root);
}

#[test]
fn exec_run_refuses_a_search_whose_target_the_shell_would_build() {
    let fixture = Fixture::new("guard-substitution");
    let error = exec_prepare_open(&fixture, "rg", &["needle", "$(echo C:/)"])
        .expect_err("a target only the shell can evaluate is not a checked target");
    assert!(error.contains("shell construct"), "{error}");
    let _ = std::fs::remove_dir_all(&fixture.root);
}

/// The guard is about one mistake, not about search commands: a search of the workspace and a
/// command that is not a search at all both stay available.
#[test]
fn the_guard_does_not_refuse_an_ordinary_command() {
    let fixture = Fixture::new("guard-allowed");
    exec_prepare(&fixture, "rg", &["needle", "."]).expect("a search of the workspace is fine");
    exec_prepare(&fixture, "find", &["."]).expect("find over the workspace is fine");
    exec_prepare(&fixture, "ping", &["-n", "1", "127.0.0.1"]).expect("ping is not a search");
    exec_prepare(&fixture, "notepad", &["find.txt"]).expect("a file name is not a command");
    let _ = std::fs::remove_dir_all(&fixture.root);
}

#[test]
fn ending_one_turn_does_not_stop_another_turns_process() {
    let fixture = Fixture::new("w20-owner-scope");
    let (task_id, pid) = start_slow(&fixture, "turn:w20-owner", CancelToken::new());
    let unrelated = fixture.ctx("turn:w20-other");
    let pending = runtime().block_on(fixture.start().on_turn_end(&unrelated.identity));
    assert!(pending.is_empty());
    assert!(
        process_exists(pid),
        "another turn cannot collect this process"
    );
    let mut same_name = fixture.ctx("turn:w20-owner");
    same_name.identity.session_id = "session:other".into();
    assert!(runtime()
        .block_on(fixture.start().on_turn_end(&same_name.identity))
        .is_empty());
    assert!(
        process_exists(pid),
        "a same-named turn in another session owns nothing here"
    );
    let owner = fixture.ctx("turn:w20-owner");
    let pending = runtime().block_on(fixture.start().on_turn_end(&owner.identity));
    assert!(pending.is_empty(), "{pending:?}");
    let details = list_details(&fixture, "turn:w20-owner");
    let row = entry_of(&details, &task_id);
    assert_eq!(row["state"], "stopped");
    assert_eq!(row["stopReason"], "its turn ended");
    assert_eq!(row["activeProcesses"], 0);
    assert!(!process_exists(pid));
    assert!(runtime()
        .block_on(fixture.start().on_turn_end(&owner.identity))
        .is_empty());
}
