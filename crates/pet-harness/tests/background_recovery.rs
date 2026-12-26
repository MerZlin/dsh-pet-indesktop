//! Durable exec facts: start + terminal events live in the same branch log as task
//! receipts, restart recovery is derived from that log, crash-open starts become
//! explicit `unknown`, duplicate terminal writes are idempotent, and a fork cut never
//! leaks post-cut exec facts into the child branch.

use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use pet_harness::async_inputs::AsyncInputs;
use pet_harness::background_journal::{
    read_exec_branch, recover_open_execs, StoreBackgroundJournal,
};
use pet_harness::output_blob::StoreOutputBlob;
use pet_harness::tasks::{ChildRunContext, ChildRunOutcome, ChildRunner, TaskConfig, TaskService};
use pet_harness::{Harness, HarnessConfig, StoreRetentionLog};
use pet_kernel::canonical::payload_digest;
use pet_kernel::event::{Category, EventEnvelope};
use pet_kernel::ports::{
    AcceptanceReceipt, AsyncInputSource, BoxFut, ChildResultSource, ChildTurnScope, Tool,
    ToolContext,
};
use pet_kernel::{CancelToken, Identity};
use pet_loop::TurnControl;
use pet_providers::{Script, ScriptedProvider, ScriptedTurn};
use pet_store::branch::BranchForkRequest;
use pet_store::{NewEvent, Store, StoreOptions};
use pet_tools::background::{
    BackgroundJournal, BackgroundProcesses, BranchExecProjection, ControlRefusal,
    ExecAcceptedRecord, ExecEndedRecord, ExecList, ExecOutputRecord, ExecStart, ExecStartRecord,
    ExecStop, JournalError, StartFact, RECENT_COMPLETIONS_RETAINED,
};
use pet_tools::wait::WaitTool;

struct NeverRunner;

impl ChildRunner for NeverRunner {
    fn run(&self, _ctx: ChildRunContext, _cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        Box::pin(async { ChildRunOutcome::failed("the recovery fixture spawns nothing") })
    }
}

struct Fixture {
    root: PathBuf,
    workspace: PathBuf,
    store: Store,
    identity: Identity,
}

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-bg-recovery-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

impl Fixture {
    fn new(label: &str) -> Fixture {
        let root = temp_root(label);
        let workspace = root.join("workspace");
        let store = Store::open(StoreOptions::new(
            root.join("store"),
            "profile:bg",
            "instance:bg",
            1,
        ))
        .expect("store opens");
        let identity = Identity::new(
            "profile:bg",
            "instance:bg",
            1,
            "backend:local-harness",
            "session:bg",
            "branch:main",
        )
        .with_turn("turn:bg-1");
        Fixture {
            root,
            workspace,
            store,
            identity,
        }
    }

    fn cleanup(self) {
        drop(self.store);
        let _ = std::fs::remove_dir_all(&self.root);
    }

    fn journal(&self) -> Arc<StoreBackgroundJournal> {
        Arc::new(StoreBackgroundJournal::new(self.store.clone()))
    }

    fn background(&self) -> Arc<BackgroundProcesses> {
        let background = Arc::new(BackgroundProcesses::new());
        background.set_output_blob(Arc::new(StoreOutputBlob(self.store.clone())));
        background.set_journal(self.journal());
        background
    }

    fn inputs(&self, background: Arc<BackgroundProcesses>) -> (Arc<TaskService>, Arc<AsyncInputs>) {
        let tasks = TaskService::new(
            TaskConfig::new(1),
            Arc::new(NeverRunner),
            self.root.join("tasks"),
        )
        .with_store(self.store.clone());
        let inputs = Arc::new(AsyncInputs::new(
            self.store.clone(),
            Arc::clone(&tasks),
            background,
        ));
        (tasks, inputs)
    }

    fn scope(&self, branch: &str) -> ChildTurnScope {
        ChildTurnScope {
            session_id: self.identity.session_id.clone(),
            branch_id: branch.to_string(),
            turn_id: self.identity.turn_id.clone().unwrap_or_default(),
        }
    }

    fn tool_context(&self, _branch: &str) -> ToolContext {
        ToolContext {
            identity: self
                .identity
                .clone()
                .with_turn("turn:bg-1")
                .with_operation("operation:bg-1"),
            workspace_root: self.workspace.clone(),
            permission_revision: 1,
            non_interactive: true,
            outside_workspace: false,
        }
    }
}

fn branch_events(store: &Store, session: &str, branch: &str) -> Vec<(String, Value)> {
    store
        .canonical_history(session, branch, 0)
        .expect("canonical history")
        .events
        .into_iter()
        .filter(|event| event.category == Category::Branch)
        .map(|event| {
            let kind = event.payload["kind"].as_str().unwrap_or("").to_string();
            (kind, event.payload)
        })
        .collect()
}

fn user_payload(store: &Store, label: &str, text: &str) -> Value {
    let blob = store.put_blob(text.as_bytes()).expect("user blob");
    json!({
        "submissionId": format!("submission:{label}"),
        "acceptanceReceiptRef": format!("receipt:{label}"),
        "intentKind": "user_message",
        "sourceKind": "ui",
        "payloadDigest": payload_digest(&json!({"text": text})).expect("digest"),
        "canonicalizationVersion": "g1-cjson-v1",
        "contentRef": {
            "blobId": format!("blob:{}", blob.digest),
            "digest": blob.digest,
            "totalBytes": blob.total_bytes,
            "preview": text.chars().take(40).collect::<String>(),
            "durability": "fsynced",
            "reachable": true,
        },
    })
}

fn answer_payload(label: &str, text: &str) -> Value {
    json!({
        "requestId": format!("request:{label}"),
        "providerId": "test-scripted",
        "modelId": "test-model",
        "finishReason": "stop",
        "blocks": [{"kind": "text", "text": text}],
    })
}

/// Seeds one published user message on `branch` and returns its envelope (the fork anchor).
fn seed_user_event(
    store: &Store,
    identity: &Identity,
    branch: &str,
    label: &str,
    text: &str,
) -> EventEnvelope {
    let mut seeded = identity.clone();
    seeded.branch_id = branch.to_string();
    seeded.turn_id = Some(format!("turn:{label}"));
    let event = NewEvent::new(
        format!("event:{label}-user"),
        Category::UserIntent,
        &seeded,
        user_payload(store, label, text),
    );
    let written = store.append_events(vec![event]).expect("seed user event");
    let last = written
        .iter()
        .map(|event| event.sequence)
        .max()
        .unwrap_or(0);
    store
        .publish_through(&seeded.session_id, branch, last)
        .expect("publish seed");
    written[0].clone()
}

fn child_wait_context(fixture: &Fixture, branch: &str, turn: &str) -> ToolContext {
    let mut identity = fixture.identity.clone();
    identity.branch_id = branch.to_string();
    identity.turn_id = Some(turn.to_string());
    identity.operation_id = Some(format!("operation:wait-{turn}"));
    ToolContext {
        identity,
        workspace_root: fixture.workspace.clone(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    }
}

async fn wait_until(mut done: impl FnMut() -> bool, label: &str) {
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(10);
    while std::time::Instant::now() < deadline {
        if done() {
            return;
        }
        tokio::time::sleep(std::time::Duration::from_millis(10)).await;
    }
    panic!("timed out waiting for {label}");
}

fn quick_program() -> (String, Vec<String>) {
    if cfg!(windows) {
        (
            "ping".to_string(),
            vec!["-n".into(), "1".into(), "127.0.0.1".into()],
        )
    } else {
        ("sh".to_string(), vec!["-c".into(), "echo hello".into()])
    }
}

fn long_program() -> (String, Vec<String>) {
    if cfg!(windows) {
        (
            "ping".to_string(),
            vec!["-n".into(), "60".into(), "127.0.0.1".into()],
        )
    } else {
        (
            "sh".to_string(),
            vec!["-c".into(), "echo new-process-marker; sleep 60".into()],
        )
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn exec_start_and_terminal_write_ordered_durable_events_and_survive_restart() {
    let fixture = Fixture::new("ordered");
    let background = fixture.background();
    let tool = ExecStart::new(Arc::clone(&background));
    let ctx = fixture.tool_context("branch:main");
    let (program, args) = quick_program();
    let prepared = tool
        .prepare(&json!({"program": program, "args": args}), &ctx)
        .expect("exec.start prepares");
    let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
    assert_eq!(
        execution.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let task_id = execution.details.expect("details")["taskId"]
        .as_str()
        .expect("taskId")
        .to_string();

    wait_until(
        || {
            branch_events(&fixture.store, "session:bg", "branch:main")
                .iter()
                .any(|(kind, payload)| {
                    kind == "background_ended" && payload["taskId"] == json!(task_id)
                })
        },
        "the terminal event",
    )
    .await;

    let history = fixture
        .store
        .canonical_history("session:bg", "branch:main", 0)
        .expect("history");
    for wanted in ["background_started", "background_ended"] {
        let event = history
            .events
            .iter()
            .find(|event| {
                event.category == Category::Branch
                    && event.payload["kind"] == json!(wanted)
                    && event.payload["taskId"] == json!(task_id)
            })
            .unwrap_or_else(|| panic!("{wanted} event is in branch history"));
        assert_eq!(event.identity.session_id, "session:bg", "{event:?}");
        assert_eq!(event.identity.branch_id, "branch:main", "{event:?}");
    }

    let events = branch_events(&fixture.store, "session:bg", "branch:main");
    let started_at = events
        .iter()
        .position(|(kind, payload)| {
            kind == "background_started" && payload["taskId"] == json!(task_id)
        })
        .expect("started fact");
    let ended_at = events
        .iter()
        .position(|(kind, payload)| {
            kind == "background_ended" && payload["taskId"] == json!(task_id)
        })
        .expect("ended fact");
    assert!(
        started_at < ended_at,
        "start must precede terminal: {events:?}"
    );
    let ended = &events[ended_at].1;
    assert_eq!(ended["status"], json!("completed"), "{ended}");
    assert_eq!(ended["exitCode"], json!(0), "{ended}");
    assert_eq!(ended["revision"], json!(1), "{ended}");
    assert!(
        ended["stdoutRef"].is_object(),
        "the terminal fact carries the stdout log ref: {ended}"
    );
    assert!(
        ended["stderrRef"].is_object() || ended["stderrRef"].is_null(),
        "the terminal fact carries a stderr ref or states null: {ended}"
    );

    // A fresh process: no in-memory process entry, only the branch log.
    let restarted_background = fixture.background();
    let (_tasks, restarted) = fixture.inputs(restarted_background);
    let receipt = format!("exec:{task_id}@1");
    let adoption = ChildResultSource::adopted_for_turn(&*restarted, &fixture.scope("branch:main"))
        .expect("unconsumed terminal survives restart");
    assert!(adoption.text.contains(&task_id), "{}", adoption.text);
    assert!(adoption.text.contains("completed"), "{}", adoption.text);
    let fact_line = adoption
        .text
        .lines()
        .find(|line| line.contains(&task_id))
        .expect("the adoption line for the terminal fact");
    assert!(
        fact_line.contains("blob.read"),
        "a fact with output logs must point at blob.read: {fact_line}"
    );
    assert_eq!(adoption.refs, vec![receipt.clone()]);

    let wait_tool = WaitTool::new(restarted.async_inputs());
    let wait_ctx = fixture.tool_context("branch:main");
    let prepared = wait_tool
        .prepare(&json!({"taskId": task_id, "timeoutMs": 5_000}), &wait_ctx)
        .expect("wait prepares");
    let waited = wait_tool
        .execute(&prepared, wait_ctx, CancelToken::new())
        .await;
    assert_eq!(
        waited.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "{}",
        waited.summary
    );
    let details = waited.details.expect("wait details");
    assert_eq!(details["kind"], json!("exec"), "{details}");
    assert_eq!(details["status"], json!("completed"), "{details}");
    assert_eq!(details["receipt"], json!(receipt), "{details}");

    AsyncInputSource::accepted(&*restarted, &fixture.scope("branch:main"), &adoption.refs);
    assert!(
        ChildResultSource::adopted_for_turn(&*restarted, &fixture.scope("branch:main")).is_none(),
        "acceptance is recorded only after we accepted"
    );
    let accepted_count = branch_events(&fixture.store, "session:bg", "branch:main")
        .iter()
        .filter(|(kind, payload)| {
            kind == "background_accepted" && payload["taskId"] == json!(task_id)
        })
        .count();
    assert_eq!(accepted_count, 1);

    // Another restart keeps the accepted state from the same branch log.
    let (_tasks, again) = fixture.inputs(fixture.background());
    assert!(
        ChildResultSource::adopted_for_turn(&*again, &fixture.scope("branch:main")).is_none(),
        "an accepted receipt is not delivered again after restart"
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_crash_before_terminal_recovers_as_explicit_unknown_not_completed() {
    let fixture = Fixture::new("crash");
    let journal = fixture.journal();
    let revision = journal
        .started(&ExecStartRecord {
            identity: fixture.identity.clone(),
            task_id: "bg-7".to_string(),
            program: "sleep".to_string(),
            args: vec!["30".to_string()],
            cwd: fixture.workspace.display().to_string(),
        })
        .expect("start fact")
        .revision;
    assert_eq!(revision, 1);
    assert!(
        branch_events(&fixture.store, "session:bg", "branch:main")
            .iter()
            .all(|(kind, _)| kind != "background_ended"),
        "there is no terminal fact before recovery"
    );
    drop(journal);

    // A fresh process opens its owner-side projection; the open start is settled by the one
    // startup pass that owns it, not by every reader that happens to construct a projection.
    let (_tasks, restarted) = fixture.inputs(fixture.background());
    assert!(
        branch_events(&fixture.store, "session:bg", "branch:main")
            .iter()
            .all(|(kind, _)| kind != "background_ended"),
        "constructing a projection is a read and settles nothing"
    );
    let recovered = recover_open_execs(&fixture.store).expect("the startup recovery pass");
    assert_eq!(recovered, vec!["bg-7@1".to_string()]);
    let events = branch_events(&fixture.store, "session:bg", "branch:main");
    let ended: Vec<&Value> = events
        .iter()
        .filter(|(kind, payload)| kind == "background_ended" && payload["taskId"] == json!("bg-7"))
        .map(|(_, payload)| payload)
        .collect();
    assert_eq!(ended.len(), 1, "{events:?}");
    assert_eq!(ended[0]["status"], json!("unknown"), "{}", ended[0]);
    assert_eq!(ended[0]["exitCode"], Value::Null, "{}", ended[0]);
    assert_eq!(ended[0]["stdoutRef"], Value::Null, "{}", ended[0]);
    assert_eq!(ended[0]["stderrRef"], Value::Null, "{}", ended[0]);
    assert_eq!(ended[0]["revision"], json!(1), "{}", ended[0]);

    let adoption = ChildResultSource::adopted_for_turn(&*restarted, &fixture.scope("branch:main"))
        .expect("the recovered unknown is offered as a receipt");
    assert!(adoption.text.contains("bg-7"), "{}", adoption.text);
    assert!(adoption.text.contains("unknown"), "{}", adoption.text);
    assert_eq!(adoption.refs, vec!["exec:bg-7@1".to_string()]);

    let wait_tool = WaitTool::new(restarted.async_inputs());
    let wait_ctx = fixture.tool_context("branch:main");
    let prepared = wait_tool
        .prepare(&json!({"taskId": "bg-7", "timeoutMs": 5_000}), &wait_ctx)
        .expect("wait prepares");
    let waited = wait_tool
        .execute(&prepared, wait_ctx, CancelToken::new())
        .await;
    let details = waited.details.expect("wait details");
    assert_eq!(details["status"], json!("unknown"), "{details}");
    assert_ne!(details["status"], json!("completed"), "{details}");

    // Recovery is idempotent: a second pass appends nothing.
    let recovered = recover_open_execs(&fixture.store).expect("second recovery pass");
    assert!(recovered.is_empty(), "{recovered:?}");
    let ended_again = branch_events(&fixture.store, "session:bg", "branch:main")
        .iter()
        .filter(|(kind, payload)| kind == "background_ended" && payload["taskId"] == json!("bg-7"))
        .count();
    assert_eq!(ended_again, 1);
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn duplicate_terminal_and_acceptance_notifications_are_idempotent() {
    let fixture = Fixture::new("duplicate");
    let journal = fixture.journal();
    let revision = journal
        .started(&ExecStartRecord {
            identity: fixture.identity.clone(),
            task_id: "bg-dup".to_string(),
            program: "worker".to_string(),
            args: Vec::new(),
            cwd: fixture.workspace.display().to_string(),
        })
        .expect("start fact")
        .revision;
    let ended = ExecEndedRecord {
        identity: fixture.identity.clone(),
        task_id: "bg-dup".to_string(),
        revision,
        program: "worker".to_string(),
        status: "completed",
        exit_code: Some(0),
        stop_reason: None,
        stdout_ref: None,
        stderr_ref: None,
    };
    let first = journal.ended(&ended).expect("first terminal");
    let second = journal.ended(&ended).expect("duplicate terminal");
    assert_eq!(first, second);
    let first_accepted = journal
        .accepted(&ExecAcceptedRecord {
            identity: fixture.identity.clone(),
            task_id: "bg-dup".to_string(),
            revision,
        })
        .expect("acceptance");
    let second_accepted = journal
        .accepted(&ExecAcceptedRecord {
            identity: fixture.identity.clone(),
            task_id: "bg-dup".to_string(),
            revision,
        })
        .expect("duplicate acceptance");
    assert_eq!(first_accepted, second_accepted);

    let events = branch_events(&fixture.store, "session:bg", "branch:main");
    let ended_count = events
        .iter()
        .filter(|(kind, payload)| {
            kind == "background_ended" && payload["taskId"] == json!("bg-dup")
        })
        .count();
    let accepted_count = events
        .iter()
        .filter(|(kind, payload)| {
            kind == "background_accepted" && payload["taskId"] == json!("bg-dup")
        })
        .count();
    assert_eq!(
        ended_count, 1,
        "duplicate terminal must not add a second record"
    );
    assert_eq!(
        accepted_count, 1,
        "duplicate acceptance must not add a second record"
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_restart_never_reuses_a_background_id_so_stale_controls_cannot_hit_a_new_process() {
    let fixture = Fixture::new("id-reuse");
    let ctx = fixture.tool_context("branch:main");

    // First registry: start and finish bg-1, leaving a completed fact with its own log pointer.
    let first = fixture.background();
    let start = ExecStart::new(Arc::clone(&first));
    let (program, args) = quick_program();
    let prepared = start
        .prepare(&json!({"program": program, "args": args}), &ctx)
        .expect("exec.start prepares");
    let finished = start
        .execute(&prepared, ctx.clone(), CancelToken::new())
        .await;
    assert_eq!(
        finished.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "{}",
        finished.summary
    );
    let old_task = finished.details.expect("details")["taskId"]
        .as_str()
        .expect("taskId")
        .to_string();
    assert_eq!(old_task, "bg-1");
    wait_until(
        || {
            branch_events(&fixture.store, "session:bg", "branch:main")
                .iter()
                .any(|(kind, payload)| {
                    kind == "background_ended" && payload["taskId"] == json!(old_task)
                })
        },
        "the first process terminal",
    )
    .await;
    drop(start);
    drop(first);

    // Second registry after a restart, on the same store and branch.
    let second = Arc::new(BackgroundProcesses::new());
    second.set_output_blob(Arc::new(StoreOutputBlob(fixture.store.clone())));
    second.set_retention_log(Arc::new(pet_harness::StoreRetentionLog::new(
        fixture.store.clone(),
    )));
    second.set_journal(fixture.journal());
    let start = ExecStart::new(Arc::clone(&second));
    let (program, args) = long_program();
    let prepared = start
        .prepare(&json!({"program": program, "args": args}), &ctx)
        .expect("exec.start prepares");
    let running = start
        .execute(&prepared, ctx.clone(), CancelToken::new())
        .await;
    assert_eq!(
        running.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "{}",
        running.summary
    );
    let new_task = running.details.expect("details")["taskId"]
        .as_str()
        .expect("taskId")
        .to_string();
    assert_ne!(
        new_task, old_task,
        "a restart must not hand a new process the previous process's external id"
    );
    assert_eq!(new_task, "bg-2");

    // A stale page still holding bg-1's view (revision 1) must not reach the new bg-2 process.
    let page = fixture.identity.clone().with_operation("operation:page");
    let retained = second.retain(&old_task, &page, Some(1));
    assert!(
        matches!(retained, Err(ControlRefusal::UnknownTask { .. })),
        "stale page retain must not reach the new process: {retained:?}"
    );
    let stopped = second.stop_task(&old_task, &page, Some(1), "stale page stop");
    assert!(
        matches!(stopped, Err(ControlRefusal::UnknownTask { .. })),
        "stale page stop must not reach the new process: {stopped:?}"
    );

    // The model's old instruction `exec.stop(bg-1)` must not stop the new bg-2 process either.
    let stop = ExecStop::new(Arc::clone(&second));
    let prepared = stop
        .prepare(&json!({"taskId": old_task}), &ctx)
        .expect("exec.stop prepares");
    let stale = stop
        .execute(&prepared, ctx.clone(), CancelToken::new())
        .await;
    assert_eq!(
        stale.outcome,
        pet_kernel::event::Outcome::Failed,
        "{}",
        stale.summary
    );
    assert_eq!(
        stale.error_class,
        Some(pet_kernel::event::ErrorClass::NotFound),
        "{}",
        stale.summary
    );

    let view = second
        .service(&new_task, &fixture.identity)
        .expect("the new process is still registered");
    assert_eq!(
        view["state"],
        json!("running"),
        "stale old-id controls must leave the new process running: {view}"
    );
    let stale_actions = branch_events(&fixture.store, "session:bg", "branch:main")
        .iter()
        .filter(|(kind, payload)| {
            kind == "background_retention" && payload["taskId"] == json!(old_task)
        })
        .count();
    assert_eq!(
        stale_actions, 0,
        "a stale old-id control must not write a new retention record for the old id"
    );

    second
        .stop_task(&new_task, &fixture.identity, None, "cleanup")
        .expect("the new process stops through its own id");
    wait_until(
        || {
            branch_events(&fixture.store, "session:bg", "branch:main")
                .iter()
                .any(|(kind, payload)| {
                    kind == "background_ended" && payload["taskId"] == json!(new_task)
                })
        },
        "the new process terminal",
    )
    .await;

    let state = pet_harness::background_journal::read_exec_branch(
        &fixture.store,
        "session:bg",
        "branch:main",
    )
    .expect("branch state");
    let old_fact = state
        .facts
        .iter()
        .find(|fact| fact.task_id == old_task)
        .expect("the old process fact is kept");
    let new_fact = state
        .facts
        .iter()
        .find(|fact| fact.task_id == new_task)
        .expect("the new process fact is kept");
    assert_eq!(old_fact.revision, 1);
    assert_eq!(new_fact.revision, 1);
    assert_eq!(old_fact.receipt, format!("exec:{old_task}@1"));
    assert_eq!(new_fact.receipt, format!("exec:{new_task}@1"));
    assert_ne!(old_fact.receipt, new_fact.receipt);
    assert!(
        old_fact.stdout_ref.is_some(),
        "the old process carries its log pointer"
    );
    assert!(
        new_fact.stdout_ref.is_some(),
        "the new process carries its log pointer"
    );
    assert_ne!(
        old_fact.stdout_ref, new_fact.stdout_ref,
        "two process runs keep distinct stdout log pointers: old={:?} new={:?}",
        old_fact.stdout_ref, new_fact.stdout_ref
    );

    drop(start);
    drop(second);
    fixture.cleanup();
}

#[test]
fn a_fork_cut_keeps_post_cut_exec_events_out_of_the_child_branch() {
    let fixture = Fixture::new("fork-cut");
    let main = "branch:main";
    let child = "branch:child";
    let identity = |branch: &str, turn: &str| {
        Identity::new(
            "profile:bg",
            "instance:bg",
            1,
            "backend:local-harness",
            "session:bg",
            branch,
        )
        .with_turn(turn)
    };
    let seed = |branch: &str, label: &str, text: &str| -> Vec<EventEnvelope> {
        let identity = identity(branch, &format!("turn:{label}"));
        let written = fixture
            .store
            .append_events(vec![
                NewEvent::new(
                    format!("event:{label}-user"),
                    Category::UserIntent,
                    &identity,
                    user_payload(&fixture.store, label, text),
                ),
                NewEvent::new(
                    format!("event:{label}-answer"),
                    Category::ModelMessage,
                    &identity,
                    answer_payload(label, "answer"),
                ),
            ])
            .expect("seed turn");
        let last = written
            .iter()
            .map(|event| event.sequence)
            .max()
            .unwrap_or(0);
        fixture
            .store
            .publish_through("session:bg", branch, last)
            .expect("publish turn");
        written
    };
    seed(main, "t1", "first request");
    let journal = fixture.journal();
    let pre_revision = journal
        .started(&ExecStartRecord {
            identity: identity(main, "turn:t1"),
            task_id: "bg-pre".to_string(),
            program: "before-cut".to_string(),
            args: Vec::new(),
            cwd: fixture.workspace.display().to_string(),
        })
        .expect("pre-cut start")
        .revision;
    journal
        .ended(&ExecEndedRecord {
            identity: identity(main, "turn:t1"),
            task_id: "bg-pre".to_string(),
            revision: pre_revision,
            program: "before-cut".to_string(),
            status: "completed",
            exit_code: Some(0),
            stop_reason: None,
            stdout_ref: None,
            stderr_ref: None,
        })
        .expect("pre-cut terminal");

    let anchor = seed(main, "t2", "taken back")[0].clone();
    let cut = anchor.sequence - 1;
    fixture
        .store
        .record_branch_fork(BranchForkRequest::recall(
            &identity(main, "turn:t2"),
            "event:bg-fork",
            child,
            "turn:t2",
            &anchor.event_id,
        ))
        .expect("fork recorded");
    assert_eq!(
        fixture
            .store
            .branch_fork("session:bg", child)
            .unwrap()
            .unwrap()
            .forked_at_sequence,
        cut
    );

    // A terminal recorded on the parent after the cut stays on the parent.
    let post_revision = journal
        .started(&ExecStartRecord {
            identity: identity(main, "turn:t2"),
            task_id: "bg-post".to_string(),
            program: "after-cut".to_string(),
            args: Vec::new(),
            cwd: fixture.workspace.display().to_string(),
        })
        .expect("post-cut start")
        .revision;
    journal
        .ended(&ExecEndedRecord {
            identity: identity(main, "turn:t2"),
            task_id: "bg-post".to_string(),
            revision: post_revision,
            program: "after-cut".to_string(),
            status: "completed",
            exit_code: Some(0),
            stop_reason: None,
            stdout_ref: None,
            stderr_ref: None,
        })
        .expect("post-cut terminal");

    let (_tasks, inputs) = fixture.inputs(fixture.background());
    let child_adoption = ChildResultSource::adopted_for_turn(&*inputs, &fixture.scope(child))
        .expect("the inherited pre-cut terminal is visible");
    assert!(
        child_adoption.text.contains("bg-pre"),
        "{}",
        child_adoption.text
    );
    assert!(
        !child_adoption.text.contains("bg-post"),
        "a post-cut terminal must not leak into the child branch: {}",
        child_adoption.text
    );
    assert_eq!(child_adoption.refs, vec!["exec:bg-pre@1".to_string()]);

    // Accepting on the child writes an acceptance event on the child branch only.
    AsyncInputSource::accepted(&*inputs, &fixture.scope(child), &child_adoption.refs);
    let (_tasks, child_restarted) = fixture.inputs(fixture.background());
    assert!(
        ChildResultSource::adopted_for_turn(&*child_restarted, &fixture.scope(child)).is_none(),
        "the child acceptance survives its own restart"
    );
    let parent_adoption =
        ChildResultSource::adopted_for_turn(&*child_restarted, &fixture.scope(main))
            .expect("parent branch keeps its own unread facts");
    assert!(
        parent_adoption.text.contains("bg-pre"),
        "{}",
        parent_adoption.text
    );
    assert!(
        parent_adoption.text.contains("bg-post"),
        "{}",
        parent_adoption.text
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_failed_request_does_not_accept_an_exec_receipt() {
    let root = temp_root("failed-request");
    let workspace = root.join("workspace");
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::failing("the network was down"),
    ])));
    let mut config = HarnessConfig::new(root.join("store"), &workspace);
    config.profile_id = "profile:bg".to_string();
    let harness = Harness::open(config)
        .expect("harness opens")
        .with_provider(provider);
    let identity = harness.instance_identity().with_turn("turn:failed");
    let journal = StoreBackgroundJournal::new(harness.store().clone());
    let revision = journal
        .started(&ExecStartRecord {
            identity: identity.clone(),
            task_id: "bg-fail".to_string(),
            program: "worker".to_string(),
            args: Vec::new(),
            cwd: workspace.display().to_string(),
        })
        .expect("start fact")
        .revision;
    journal
        .ended(&ExecEndedRecord {
            identity: identity.clone(),
            task_id: "bg-fail".to_string(),
            revision,
            program: "worker".to_string(),
            status: "completed",
            exit_code: Some(0),
            stop_reason: None,
            stdout_ref: None,
            stderr_ref: None,
        })
        .expect("terminal fact");
    let _ = harness
        .run_once(
            identity.clone(),
            "submission:failed",
            &json!({"text": "go"}),
            TurnControl::headless(CancelToken::new()),
        )
        .await;
    let accepted = branch_events(harness.store(), &identity.session_id, &identity.branch_id)
        .iter()
        .filter(|(kind, _)| kind == "background_accepted")
        .count();
    assert_eq!(
        accepted, 0,
        "a request that produced no answer must leave the receipt unaccepted"
    );
    let state = pet_harness::background_journal::read_exec_branch(
        harness.store(),
        &identity.session_id,
        &identity.branch_id,
    )
    .expect("branch state");
    let fact = state
        .facts
        .iter()
        .find(|fact| fact.task_id == "bg-fail")
        .expect("fact exists");
    assert!(
        !fact.accepted,
        "the failed request did not consume the fact"
    );
    drop(harness);
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// P1-6: terminal persistence — append and publish are judged separately, and
// the supervisor retries a refused terminal before notifying/waking wait.
// ---------------------------------------------------------------------------

#[test]
fn journal_ended_separates_append_and_publish_failures() {
    let fixture = Fixture::new("journal-append-publish");
    let journal = fixture.journal();
    let identity = fixture.identity.clone().with_turn("turn:t1");
    let raw = rusqlite::Connection::open(pet_store::schema::db_path(fixture.store.root()))
        .expect("raw connection");

    // Publish failure: the append commits, the publish is refused, and the error is
    // returned rather than swallowed because the row exists.
    let publish_revision = journal
        .started(&ExecStartRecord {
            identity: identity.clone(),
            task_id: "bg-publish-fail".to_string(),
            program: "worker".to_string(),
            args: Vec::new(),
            cwd: fixture.workspace.display().to_string(),
        })
        .expect("started")
        .revision;
    raw.execute_batch(
        "CREATE TRIGGER refuse_bg_publish BEFORE UPDATE OF published_at ON events \
         WHEN NEW.published_at IS NOT NULL AND OLD.published_at IS NULL \
           AND json_extract(NEW.envelope, '$.payload.kind') = 'background_ended' \
         BEGIN SELECT RAISE(ABORT, 'publish refused for this test'); END;",
    )
    .expect("publish trigger");
    let publish_record = ExecEndedRecord {
        identity: identity.clone(),
        task_id: "bg-publish-fail".to_string(),
        revision: publish_revision,
        program: "worker".to_string(),
        status: "completed",
        exit_code: Some(0),
        stop_reason: None,
        stdout_ref: None,
        stderr_ref: None,
    };
    let error = journal
        .ended(&publish_record)
        .expect_err("a refused publish must be an error");
    assert!(
        !error.to_string().trim().is_empty(),
        "the publish failure must name its reason"
    );
    let status_query = |task_id: &str| -> (i64, i64) {
        raw.query_row(
            "SELECT COUNT(*), COALESCE(SUM(CASE WHEN published_at IS NULL THEN 1 ELSE 0 END), 0) \
             FROM events \
             WHERE json_extract(envelope, '$.payload.kind') = 'background_ended' \
               AND json_extract(envelope, '$.payload.taskId') = ?1",
            [task_id],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .expect("count ended rows")
    };
    assert_eq!(
        status_query("bg-publish-fail"),
        (1, 1),
        "the terminal was appended but remains unpublished"
    );
    raw.execute_batch("DROP TRIGGER refuse_bg_publish;")
        .expect("drop publish trigger");
    journal
        .ended(&publish_record)
        .expect("the same record retries the publish");
    assert_eq!(
        status_query("bg-publish-fail"),
        (1, 0),
        "the retry publishes the one existing row exactly once"
    );

    // Append failure: nothing is durable, and the same record writes once after recovery.
    let append_revision = journal
        .started(&ExecStartRecord {
            identity: identity.clone(),
            task_id: "bg-append-fail".to_string(),
            program: "worker".to_string(),
            args: Vec::new(),
            cwd: fixture.workspace.display().to_string(),
        })
        .expect("started")
        .revision;
    raw.execute_batch(
        "CREATE TRIGGER refuse_bg_append BEFORE INSERT ON events \
         WHEN json_extract(NEW.envelope, '$.payload.kind') = 'background_ended' \
           AND json_extract(NEW.envelope, '$.payload.taskId') = 'bg-append-fail' \
         BEGIN SELECT RAISE(ABORT, 'append refused for this test'); END;",
    )
    .expect("append trigger");
    let append_record = ExecEndedRecord {
        identity: identity.clone(),
        task_id: "bg-append-fail".to_string(),
        revision: append_revision,
        program: "worker".to_string(),
        status: "completed",
        exit_code: Some(0),
        stop_reason: None,
        stdout_ref: None,
        stderr_ref: None,
    };
    let error = journal
        .ended(&append_record)
        .expect_err("a refused append must be an error");
    assert!(!error.to_string().trim().is_empty());
    assert_eq!(
        status_query("bg-append-fail"),
        (0, 0),
        "an append refused in its transaction writes nothing"
    );
    raw.execute_batch("DROP TRIGGER refuse_bg_append;")
        .expect("drop append trigger");
    journal
        .ended(&append_record)
        .expect("the retry writes the terminal once");
    assert_eq!(status_query("bg-append-fail"), (1, 0));
    drop(raw);
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn supervisor_retries_refused_terminal_and_wait_gets_true_terminal() {
    for (label, trigger_sql) in [
        (
            "append",
            "CREATE TRIGGER refuse_bg_ended_append BEFORE INSERT ON events \
             WHEN json_extract(NEW.envelope, '$.payload.kind') = 'background_ended' \
             BEGIN SELECT RAISE(ABORT, 'append refused for this test'); END;",
        ),
        (
            "publish",
            "CREATE TRIGGER refuse_bg_ended_publish BEFORE UPDATE OF published_at ON events \
             WHEN NEW.published_at IS NOT NULL AND OLD.published_at IS NULL \
               AND json_extract(NEW.envelope, '$.payload.kind') = 'background_ended' \
             BEGIN SELECT RAISE(ABORT, 'publish refused for this test'); END;",
        ),
    ] {
        let fixture = Fixture::new(&format!("supervisor-retry-{label}"));
        let background = fixture.background();
        let (_tasks, inputs) = fixture.inputs(Arc::clone(&background));
        let raw = rusqlite::Connection::open(pet_store::schema::db_path(fixture.store.root()))
            .expect("raw connection");
        raw.execute_batch(trigger_sql).expect("refusal trigger");

        let tool = ExecStart::new(Arc::clone(&background));
        let ctx = fixture.tool_context("branch:main");
        let (program, args) = quick_program();
        let prepared = tool
            .prepare(&json!({"program": program, "args": args}), &ctx)
            .expect("exec.start prepares");
        let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
        assert_eq!(
            execution.outcome,
            pet_kernel::event::Outcome::Succeeded,
            "{}",
            execution.summary
        );
        let task_id = execution.details.expect("details")["taskId"]
            .as_str()
            .expect("taskId")
            .to_string();

        let wait = WaitTool::new(inputs.async_inputs());
        let wait_ctx = fixture.tool_context("branch:main");
        let prepared = wait
            .prepare(&json!({"taskId": task_id, "timeoutMs": 2500}), &wait_ctx)
            .expect("wait prepares");
        let waited = wait.execute(&prepared, wait_ctx, CancelToken::new()).await;
        assert_eq!(
            waited.details.expect("details")["reason"],
            json!("timeout"),
            "a terminal that is not persisted yet must not be reported as completed: {}",
            waited.summary
        );

        // Recovery: drop the refusal; the supervisor's own backoff retry finishes and wakes wait.
        let trigger = if label == "append" {
            "refuse_bg_ended_append"
        } else {
            "refuse_bg_ended_publish"
        };
        raw.execute_batch(&format!("DROP TRIGGER {trigger};"))
            .expect("drop refusal trigger");
        let wait_ctx = fixture.tool_context("branch:main");
        let prepared = wait
            .prepare(&json!({"taskId": task_id, "timeoutMs": 8000}), &wait_ctx)
            .expect("wait prepares");
        let waited = wait.execute(&prepared, wait_ctx, CancelToken::new()).await;
        let details = waited.details.expect("details");
        assert_eq!(
            details["reason"],
            json!("result"),
            "wait sees the real terminal after recovery: {}",
            waited.summary
        );
        assert_eq!(details["kind"], json!("exec"));
        assert_eq!(details["status"], json!("completed"));
        assert_eq!(details["taskId"], json!(task_id));
        assert_eq!(
            details["receipt"],
            json!(format!("exec:{task_id}@1")),
            "the receipt is the one durable terminal"
        );

        let ended = branch_events(&fixture.store, "session:bg", "branch:main")
            .into_iter()
            .filter(|(kind, payload)| {
                kind == "background_ended" && payload["taskId"] == json!(task_id)
            })
            .collect::<Vec<_>>();
        assert_eq!(
            ended.len(),
            1,
            "exactly one ended row after retries: {ended:?}"
        );
        assert_eq!(ended[0].1["status"], json!("completed"));
        assert_eq!(ended[0].1["exitCode"], json!(0));

        // A restart reads the same true terminal, not `unknown`, and still one ended row.
        let (_tasks_restarted, restarted) = fixture.inputs(fixture.background());
        let adoption =
            ChildResultSource::adopted_for_turn(&*restarted, &fixture.scope("branch:main"))
                .expect("the true terminal survives a restart");
        assert!(adoption.text.contains(&task_id), "{}", adoption.text);
        assert!(adoption.text.contains("completed"), "{}", adoption.text);
        assert_eq!(
            branch_events(&fixture.store, "session:bg", "branch:main")
                .into_iter()
                .filter(|(kind, payload)| {
                    kind == "background_ended" && payload["taskId"] == json!(task_id)
                })
                .count(),
            1
        );
        drop(raw);
        fixture.cleanup();
    }
}

// ---------------------------------------------------------------------------
// P1-3: a fork/rewind cut between start and end never turns an inherited start
// into a live process on the child branch.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn fork_cut_between_start_and_end_projects_unknown_not_running() {
    let fixture = Fixture::new("fork-orphan");
    let main = "branch:main";
    let child = "branch:child";
    let journal = fixture.journal();
    let main_identity = fixture.identity.clone().with_turn("turn:t1");
    let revision = journal
        .started(&ExecStartRecord {
            identity: main_identity.clone(),
            task_id: "bg-orphan".to_string(),
            program: "worker".to_string(),
            args: Vec::new(),
            cwd: fixture.workspace.display().to_string(),
        })
        .expect("started before the cut")
        .revision;
    let anchor = seed_user_event(&fixture.store, &main_identity, main, "t2", "taken back");
    let cut = anchor.sequence - 1;
    fixture
        .store
        .record_branch_fork(BranchForkRequest::recall(
            &main_identity.clone().with_turn("turn:t2"),
            "event:bg-orphan-fork",
            child,
            "turn:t2",
            &anchor.event_id,
        ))
        .expect("fork recorded");
    assert_eq!(
        fixture
            .store
            .branch_fork("session:bg", child)
            .unwrap()
            .unwrap()
            .forked_at_sequence,
        cut
    );
    journal
        .ended(&ExecEndedRecord {
            identity: main_identity.clone().with_turn("turn:t2"),
            task_id: "bg-orphan".to_string(),
            revision,
            program: "worker".to_string(),
            status: "completed",
            exit_code: Some(0),
            stop_reason: None,
            stdout_ref: None,
            stderr_ref: None,
        })
        .expect("parent ends after the cut");

    let state = read_exec_branch(&fixture.store, &main_identity.session_id, child)
        .expect("child exec state");
    assert!(
        state.running.is_empty(),
        "an ancestor's start without an inherited terminal is not a live process: {:?}",
        state.running
    );
    let orphan = state
        .facts
        .iter()
        .find(|fact| fact.task_id == "bg-orphan")
        .expect("the inherited orphan is projected as an explicit terminal");
    assert_eq!(orphan.status, "unknown");
    assert_eq!(orphan.exit_code, None);
    assert!(
        orphan
            .stop_reason
            .as_deref()
            .is_some_and(|reason| reason.contains("ancestor") || reason.contains("branch")),
        "the orphan names why it cannot be resumed here: {:?}",
        orphan.stop_reason
    );

    let background = fixture.background();
    let (_tasks, inputs) = fixture.inputs(background);
    let wait = WaitTool::new(inputs.async_inputs());
    let ctx = child_wait_context(&fixture, child, "turn:t3");
    let prepared = wait
        .prepare(&json!({"taskId": "bg-orphan", "timeoutMs": 300}), &ctx)
        .expect("wait prepares");
    let started = Instant::now();
    let waited = wait
        .execute(&prepared, ctx.clone(), CancelToken::new())
        .await;
    let elapsed = started.elapsed();
    let details = waited.details.expect("wait details");
    assert_eq!(
        details["reason"],
        json!("result"),
        "child wait must not wait for a phantom live process: {}",
        waited.summary
    );
    assert_eq!(details["kind"], json!("exec"));
    assert_eq!(details["status"], json!("unknown"));
    assert_eq!(details["taskId"], json!("bg-orphan"));
    assert!(
        elapsed < Duration::from_secs(2),
        "the orphan projection answers promptly, took {elapsed:?}"
    );

    // wait(any) takes the same explicit unknown, not a 300 ms phantom wait.
    let prepared = wait
        .prepare(&json!({"timeoutMs": 300}), &ctx)
        .expect("wait prepares");
    let waited = wait.execute(&prepared, ctx, CancelToken::new()).await;
    assert_eq!(
        waited.details.expect("details")["status"],
        json!("unknown"),
        "{}",
        waited.summary
    );

    // Restart reconstructs the same explicit unknown, not running.
    let (_tasks_restarted, restarted) = fixture.inputs(fixture.background());
    let adoption = ChildResultSource::adopted_for_turn(&*restarted, &fixture.scope(child))
        .expect("the orphan remains an explicit terminal after restart");
    assert!(adoption.text.contains("bg-orphan"), "{}", adoption.text);
    assert!(adoption.text.contains("unknown"), "{}", adoption.text);
    let orphan_reason = orphan
        .stop_reason
        .clone()
        .expect("the orphan carries its stopReason");
    assert!(
        adoption.text.contains(&orphan_reason),
        "the orphan's stopReason is in the model-readable explanation: {}",
        adoption.text
    );
    let orphan_line = adoption
        .text
        .lines()
        .find(|line| line.contains("bg-orphan"))
        .expect("the adoption line for the inherited orphan");
    assert!(
        orphan_line.contains("stopReason"),
        "the orphan line names its stopReason: {orphan_line}"
    );
    assert!(
        orphan_line.contains("cannot be resumed"),
        "the orphan line says it cannot be resumed or waited on: {orphan_line}"
    );
    assert!(
        orphan_line.contains("registry may have no record"),
        "the orphan line says the current registry may have no record of it: {orphan_line}"
    );
    assert!(
        !orphan_line.contains("details: `exec.list`"),
        "the orphan line must not only point at exec.list: {orphan_line}"
    );
    let state = read_exec_branch(&fixture.store, "session:bg", child).expect("child state");
    assert!(state.running.is_empty());
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn fork_parent_terminal_statuses_do_not_make_the_child_live() {
    for (index, (status, exit_code)) in [
        ("completed", Some(0i64)),
        ("failed", Some(1i64)),
        ("cancelled", None),
    ]
    .into_iter()
    .enumerate()
    {
        let fixture = Fixture::new(&format!("fork-status-{index}"));
        let main = "branch:main";
        let child = "branch:child";
        let journal = fixture.journal();
        let main_identity = fixture.identity.clone().with_turn("turn:t1");
        let revision = journal
            .started(&ExecStartRecord {
                identity: main_identity.clone(),
                task_id: "bg-status".to_string(),
                program: "worker".to_string(),
                args: Vec::new(),
                cwd: fixture.workspace.display().to_string(),
            })
            .expect("started")
            .revision;
        let anchor = seed_user_event(&fixture.store, &main_identity, main, "t2", "cut");
        fixture
            .store
            .record_branch_fork(BranchForkRequest::recall(
                &main_identity.clone().with_turn("turn:t2"),
                format!("event:bg-status-fork-{index}"),
                child,
                "turn:t2",
                &anchor.event_id,
            ))
            .expect("fork");
        journal
            .ended(&ExecEndedRecord {
                identity: main_identity.clone().with_turn("turn:t2"),
                task_id: "bg-status".to_string(),
                revision,
                program: "worker".to_string(),
                status,
                exit_code,
                stop_reason: None,
                stdout_ref: None,
                stderr_ref: None,
            })
            .expect("parent ended");
        let state = read_exec_branch(&fixture.store, "session:bg", child).expect("child state");
        assert!(
            state.running.is_empty(),
            "{status}: the parent's post-cut terminal must not leave a child running"
        );
        let fact = state
            .facts
            .iter()
            .find(|fact| fact.task_id == "bg-status")
            .expect("unknown fact");
        assert_eq!(
            fact.status, "unknown",
            "{status}: not borrowed from the parent"
        );
        let background = fixture.background();
        let (_tasks, inputs) = fixture.inputs(background);
        let wait = WaitTool::new(inputs.async_inputs());
        let ctx = child_wait_context(&fixture, child, "turn:t3");
        let prepared = wait
            .prepare(&json!({"taskId": "bg-status", "timeoutMs": 300}), &ctx)
            .expect("prepare");
        let waited = wait.execute(&prepared, ctx, CancelToken::new()).await;
        assert_eq!(
            waited.details.expect("details")["status"],
            json!("unknown"),
            "{status}: child wait must answer unknown immediately: {}",
            waited.summary
        );
        fixture.cleanup();
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn new_revision_on_forked_branch_is_independent_of_inherited_orphan() {
    let fixture = Fixture::new("fork-new-revision");
    let main = "branch:main";
    let child = "branch:child";
    let journal = fixture.journal();
    let main_identity = fixture.identity.clone().with_turn("turn:t1");
    let revision = journal
        .started(&ExecStartRecord {
            identity: main_identity.clone(),
            task_id: "bg-same".to_string(),
            program: "ancestor-worker".to_string(),
            args: Vec::new(),
            cwd: fixture.workspace.display().to_string(),
        })
        .expect("ancestor start")
        .revision;
    let anchor = seed_user_event(&fixture.store, &main_identity, main, "t2", "cut");
    fixture
        .store
        .record_branch_fork(BranchForkRequest::recall(
            &main_identity.clone().with_turn("turn:t2"),
            "event:bg-same-fork",
            child,
            "turn:t2",
            &anchor.event_id,
        ))
        .expect("fork");
    journal
        .ended(&ExecEndedRecord {
            identity: main_identity.clone().with_turn("turn:t2"),
            task_id: "bg-same".to_string(),
            revision,
            program: "ancestor-worker".to_string(),
            status: "completed",
            exit_code: Some(0),
            stop_reason: None,
            stdout_ref: None,
            stderr_ref: None,
        })
        .expect("ancestor end after cut");

    let background = fixture.background();
    let (_tasks, inputs) = fixture.inputs(background);
    let mut child_identity = fixture.identity.clone();
    child_identity.branch_id = child.to_string();
    child_identity.turn_id = Some("turn:t1".to_string());
    let child_identity = child_identity;
    let child_revision = journal
        .started(&ExecStartRecord {
            identity: child_identity.clone(),
            task_id: "bg-same".to_string(),
            program: "child-worker".to_string(),
            args: Vec::new(),
            cwd: fixture.workspace.display().to_string(),
        })
        .expect("child starts a new revision")
        .revision;
    assert_eq!(
        child_revision, 2,
        "the child's own run continues past the inherited start revision"
    );
    let state = read_exec_branch(&fixture.store, "session:bg", child).expect("child state");
    assert_eq!(
        state.running.get("bg-same"),
        Some(&2),
        "only the child's own started fact is live: {:?}",
        state.running
    );

    let wait = WaitTool::new(inputs.async_inputs());
    let ctx = child_wait_context(&fixture, child, "turn:t3");
    let prepared = wait
        .prepare(&json!({"taskId": "bg-same", "timeoutMs": 300}), &ctx)
        .expect("prepare");
    let waited = wait.execute(&prepared, ctx, CancelToken::new()).await;
    assert_eq!(
        waited.details.expect("details")["reason"],
        json!("timeout"),
        "wait for the live child revision must not be satisfied by the inherited orphan: {}",
        waited.summary
    );

    journal
        .ended(&ExecEndedRecord {
            identity: child_identity,
            task_id: "bg-same".to_string(),
            revision: child_revision,
            program: "child-worker".to_string(),
            status: "completed",
            exit_code: Some(0),
            stop_reason: None,
            stdout_ref: None,
            stderr_ref: None,
        })
        .expect("child end");
    let ctx = child_wait_context(&fixture, child, "turn:t4");
    let prepared = wait
        .prepare(&json!({"taskId": "bg-same", "timeoutMs": 3000}), &ctx)
        .expect("prepare");
    let waited = wait.execute(&prepared, ctx, CancelToken::new()).await;
    let details = waited.details.expect("details");
    assert_eq!(details["reason"], json!("result"), "{}", waited.summary);
    assert_eq!(details["status"], json!("completed"));
    assert_eq!(
        details["receipt"],
        json!("exec:bg-same@2"),
        "the child's own revision is the receipt, not the inherited orphan"
    );
    let state = read_exec_branch(&fixture.store, "session:bg", child).expect("child state");
    assert!(state.running.is_empty());
    let orphan = state
        .facts
        .iter()
        .find(|fact| fact.task_id == "bg-same" && fact.revision == 1)
        .expect("inherited orphan kept distinct");
    assert_eq!(orphan.status, "unknown");
    let own = state
        .facts
        .iter()
        .find(|fact| fact.task_id == "bg-same" && fact.revision == 2)
        .expect("child terminal");
    assert_eq!(own.status, "completed");
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// Publication ordering across the recovery producers and the exec journal
// ---------------------------------------------------------------------------

/// The failpoint seam is process-wide, so the two tests that drive a settlement through the
/// append->publish window take turns: one armed seam must never stop another test's producer,
/// or the wrong thread satisfies `wait_hit` and the assertions are about the wrong producer.
static SETTLEMENT_SEAM: Mutex<()> = Mutex::new(());

/// `START_DURABLE_READ_SEAM` is process-wide too: every test whose refused start publish reaches
/// the follow-up durable read must take turns, or another test's producer satisfies this test's
/// seam hit and the table it renames races that producer instead of its own.
static DURABLE_READ_SEAM: std::sync::LazyLock<tokio::sync::Mutex<()>> =
    std::sync::LazyLock::new(|| tokio::sync::Mutex::new(()));

/// A display sink that stops the publishing thread on one event, so a test can ask the
/// store whether another writer can still reach the branch at the moment a live consumer is
/// being told about a row.
struct StoppingDisplay {
    seen: Arc<Mutex<Vec<EventEnvelope>>>,
    stop_on: EventMatcher,
    hit: Arc<(Mutex<bool>, std::sync::Condvar)>,
    release: Arc<(Mutex<bool>, std::sync::Condvar)>,
}

type EventMatcher = fn(&EventEnvelope) -> bool;

impl StoppingDisplay {
    fn new(stop_on: EventMatcher) -> StoppingDisplay {
        StoppingDisplay {
            seen: Arc::new(Mutex::new(Vec::new())),
            stop_on,
            hit: Arc::new((Mutex::new(false), std::sync::Condvar::new())),
            release: Arc::new((Mutex::new(false), std::sync::Condvar::new())),
        }
    }

    fn wait_hit(&self, timeout: std::time::Duration) -> bool {
        let (flag, signal) = &*self.hit;
        let mut hit = flag.lock().expect("hit lock");
        let deadline = std::time::Instant::now() + timeout;
        while !*hit {
            let Some(left) = deadline.checked_duration_since(std::time::Instant::now()) else {
                return false;
            };
            let (next, _) = signal.wait_timeout(hit, left).expect("hit wait");
            hit = next;
        }
        true
    }

    fn release(&self) {
        let (flag, signal) = &*self.release;
        *flag.lock().expect("release lock") = true;
        signal.notify_all();
    }

    fn ids(&self) -> Vec<String> {
        self.seen
            .lock()
            .expect("seen")
            .iter()
            .map(|event| event.event_id.clone())
            .collect()
    }
}

impl pet_loop::DisplaySink for StoppingDisplay {
    fn display(&self, _update: pet_loop::DisplayUpdate<'_>) {}
    fn diagnostic(&self, _identity: &Identity, _kind: &str, _note: &str) {}
    fn durable(&self, event: &EventEnvelope) {
        self.seen.lock().expect("seen").push(event.clone());
        if !(self.stop_on)(event) {
            return;
        }
        let (flag, signal) = &*self.hit;
        *flag.lock().expect("hit lock") = true;
        signal.notify_all();
        let (flag, signal) = &*self.release;
        let mut released = flag.lock().expect("release lock");
        while !*released {
            released = signal.wait(released).expect("release wait");
        }
    }
}

/// Opens one turn with no terminal, so the settlement under test is the producer.
fn open_turn(store: &Store, identity: &Identity, label: &str) -> String {
    let turn_id = format!("turn:{label}");
    store
        .record_turn_start(identity, &turn_id, Some(&format!("submission:{label}")))
        .expect("the turn starts");
    turn_id
}

fn is_terminal(event: &EventEnvelope) -> bool {
    event.category == Category::TurnTerminal
}

fn is_drained_receipt(event: &EventEnvelope) -> bool {
    event.category == Category::SteeringReceipt
        && matches!(
            event.payload["status"].as_str(),
            Some("drained" | "deferred")
        )
}

/// While a settlement is telling a live consumer about its terminal, the branch's
/// publication gate is still held: another publisher cannot reach the log in that window.
///
/// The window matters because a publisher that got there first would publish the
/// settlement's terminal itself — that settlement's display would then be empty, and the
/// terminal would reach the live stream through a producer whose sink is not the one that
/// carries the claim/quiescence callbacks.
#[test]
fn a_settlement_displays_its_terminal_before_it_releases_the_gate() {
    let _turn = SETTLEMENT_SEAM.lock().unwrap_or_else(|e| e.into_inner());
    let fixture = Fixture::new("settle-gate");
    let identity = fixture.identity.clone();
    let turn_id = open_turn(&fixture.store, &identity, "settle-gate");
    let before = fixture
        .store
        .high_watermark(&identity.session_id, &identity.branch_id)
        .expect("watermark");

    let display = Arc::new(StoppingDisplay::new(is_terminal));
    let settlement = {
        let store = fixture.store.clone();
        let identity = identity.clone();
        let display = Arc::clone(&display);
        let turn_id = turn_id.clone();
        std::thread::spawn(move || {
            pet_loop::recovery::settle_live(
                &store,
                &identity,
                &turn_id,
                pet_loop::recovery::SettlementCause::StoreBusy,
                &*display,
                None,
            )
        })
    };
    assert!(
        display.wait_hit(Duration::from_secs(10)),
        "the settlement displayed its terminal"
    );

    // The settlement is inside its display callback. A publisher that can finish here is a
    // publisher that ran between the settlement's publish and its display.
    let (published_tx, published_rx) = std::sync::mpsc::channel();
    let publisher = {
        let store = fixture.store.clone();
        let session = identity.session_id.clone();
        let branch = identity.branch_id.clone();
        std::thread::spawn(move || {
            let result = store.publish_through(&session, &branch, u64::MAX);
            published_tx.send(result).expect("publish result");
        })
    };
    assert!(
        published_rx
            .recv_timeout(Duration::from_millis(200))
            .is_err(),
        "another publisher reached the branch while the settlement was displaying"
    );
    display.release();
    let settled = settlement.join().expect("settlement thread joins");
    assert_eq!(
        settled.expect("the settlement succeeds"),
        Some(true),
        "this call wrote the terminal"
    );
    let interleaved = published_rx
        .recv_timeout(Duration::from_secs(20))
        .expect("the publisher resumes after the settlement released the gate")
        .expect("the publishing store call succeeds");
    assert!(
        interleaved.is_empty(),
        "the settlement had already published everything up to its terminal: {:?}",
        interleaved
            .iter()
            .map(|event| &event.event_id)
            .collect::<Vec<_>>()
    );
    publisher.join().expect("publisher joins");

    let replay: Vec<String> = fixture
        .store
        .canonical_history(&identity.session_id, &identity.branch_id, 0)
        .expect("canonical history")
        .events
        .iter()
        .filter(|event| event.sequence > before)
        .map(|event| event.event_id.clone())
        .collect();
    assert_eq!(
        display.ids(),
        replay,
        "the settlement's own display carries every row its publish step made visible"
    );
    assert!(
        fixture
            .store
            .read_turn_terminal(&identity.session_id, &identity.branch_id, Some(&turn_id))
            .expect("terminal read")
            .is_some(),
        "the terminal is published"
    );
    fixture.cleanup();
}

/// The settlement's append and its publish happen inside one gate hold, and an exec journal
/// terminal naming the same branch waits outside it.
///
/// Both producers publish the same log. Whoever publishes first makes the other's rows
/// visible; if that could happen between an append and its publish, the second producer's
/// own display would come out empty and its rows would be announced by the wrong sink.
#[test]
fn a_settlement_and_the_exec_journal_never_swap_their_rows() {
    let _turn = SETTLEMENT_SEAM.lock().unwrap_or_else(|e| e.into_inner());
    let fixture = Fixture::new("settle-journal");
    let identity = fixture.identity.clone();
    let journal = fixture.journal();
    let revision = journal
        .started(&ExecStartRecord {
            identity: identity.clone(),
            task_id: "bg-settle".to_string(),
            program: "worker".to_string(),
            args: Vec::new(),
            cwd: fixture.workspace.display().to_string(),
        })
        .expect("start fact")
        .revision;
    let turn_id = open_turn(&fixture.store, &identity, "settle-journal");
    let before = fixture
        .store
        .high_watermark(&identity.session_id, &identity.branch_id)
        .expect("watermark");

    let seam = pet_kernel::failpoint::arm(pet_loop::recovery::SETTLEMENT_AFTER_APPEND);
    let settlement_display = Arc::new(Mutex::new(Vec::<EventEnvelope>::new()));
    let settlement = {
        let store = fixture.store.clone();
        let identity = identity.clone();
        let seen = Arc::clone(&settlement_display);
        struct Collector(Arc<Mutex<Vec<EventEnvelope>>>);
        impl pet_loop::DisplaySink for Collector {
            fn display(&self, _update: pet_loop::DisplayUpdate<'_>) {}
            fn diagnostic(&self, _identity: &Identity, _kind: &str, _note: &str) {}
            fn durable(&self, event: &EventEnvelope) {
                self.0.lock().expect("seen").push(event.clone());
            }
        }
        let collector = Arc::new(Collector(seen));
        std::thread::spawn(move || {
            pet_loop::recovery::settle_live(
                &store,
                &identity,
                &turn_id,
                pet_loop::recovery::SettlementCause::StoreBusy,
                &*collector,
                None,
            )
        })
    };
    assert!(
        seam.wait_hit(Duration::from_secs(10)),
        "the settlement reached its append->publish window"
    );

    let journal_seen = Arc::new(Mutex::new(Vec::<EventEnvelope>::new()));
    let recorded = Arc::clone(&journal_seen);
    let journal = Arc::new(StoreBackgroundJournal::with_notifier(
        fixture.store.clone(),
        Arc::new(move |event: &EventEnvelope| {
            recorded.lock().expect("seen").push(event.clone());
        }),
    ));
    let (ended_tx, ended_rx) = std::sync::mpsc::channel();
    let journal_thread = {
        let identity = identity.clone();
        let journal = Arc::clone(&journal);
        std::thread::spawn(move || {
            let result = journal.ended(&ExecEndedRecord {
                identity,
                task_id: "bg-settle".to_string(),
                revision,
                program: "worker".to_string(),
                status: "completed",
                exit_code: Some(0),
                stop_reason: None,
                stdout_ref: None,
                stderr_ref: None,
            });
            ended_tx.send(result).expect("journal result");
        })
    };
    assert!(
        ended_rx.recv_timeout(Duration::from_millis(150)).is_err(),
        "the journal terminal waits for the settlement's append/publish pair"
    );
    seam.release();
    settlement
        .join()
        .expect("settlement joins")
        .expect("the settlement succeeds");
    let ended_id = ended_rx
        .recv_timeout(Duration::from_secs(20))
        .expect("the journal finishes after the settlement releases the gate")
        .expect("the terminal is recorded");
    journal_thread.join().expect("journal joins");

    let settlement_ids: Vec<String> = settlement_display
        .lock()
        .expect("seen")
        .iter()
        .map(|event| event.event_id.clone())
        .collect();
    let journal_ids: Vec<String> = journal_seen
        .lock()
        .expect("seen")
        .iter()
        .map(|event| event.event_id.clone())
        .collect();
    let replay: Vec<String> = fixture
        .store
        .canonical_history(&identity.session_id, &identity.branch_id, 0)
        .expect("canonical history")
        .events
        .iter()
        .filter(|event| event.sequence > before)
        .map(|event| event.event_id.clone())
        .collect();
    let journal_len = journal_ids.len();
    let mut merged = settlement_ids.clone();
    merged.extend(journal_ids.clone());
    assert_eq!(
        merged, replay,
        "the two live streams together are the log from the subscription point, once each"
    );
    assert_eq!(
        journal_ids,
        vec![ended_id.clone()],
        "the journal announced its own terminal and nobody else's"
    );
    assert_eq!(
        &replay[replay.len() - journal_len..],
        journal_ids.as_slice(),
        "the journal announced the tail of the log"
    );
    assert_eq!(
        settlement_ids.last().cloned(),
        replay.get(settlement_ids.len() - 1).cloned(),
        "the settlement announced the rows it published, in order: {settlement_ids:?}"
    );
    assert_eq!(replay.last(), Some(&ended_id), "the journal's row is last");
    let mut unique = merged.clone();
    unique.sort();
    unique.dedup();
    assert_eq!(unique.len(), merged.len(), "no row is announced twice");
    fixture.cleanup();
}

/// A steering receipt transition is published under the gate and displayed before the gate
/// is released, so a concurrent publisher cannot announce the receipt in its place.
#[test]
fn a_steering_transition_is_displayed_before_the_gate_is_released() {
    use pet_loop::{SharedSteering, SteeringInput, SteeringQueue, SteeringStatus};

    let fixture = Fixture::new("steering-gate");
    let identity = fixture.identity.clone();
    let payload = json!({"text": "steer me"});
    let submission_id = "submission:steer-gate";
    let receipt: AcceptanceReceipt = match fixture
        .store
        .accept_submission(
            &pet_kernel::DedupKey::from_identity(&identity, submission_id),
            &payload,
            "receipt:steer-gate",
            None,
        )
        .expect("accept")
    {
        pet_kernel::AcceptOutcome::New(receipt) | pet_kernel::AcceptOutcome::Duplicate(receipt) => {
            receipt
        }
        pet_kernel::AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
    };
    let queue = Arc::new(SharedSteering::new());
    queue.push(SteeringInput {
        submission_id: submission_id.to_string(),
        steering_receipt: pet_loop::SteeringReceipt {
            submission_id: submission_id.to_string(),
            accepted_at: receipt.accepted_at.clone(),
            target_turn_id: identity.turn_id.clone(),
            status: SteeringStatus::Accepted,
            reason: None,
        },
        receipt,
        text: "steer me".to_string(),
    });
    let before = fixture
        .store
        .high_watermark(&identity.session_id, &identity.branch_id)
        .expect("watermark");

    let display = Arc::new(StoppingDisplay::new(is_drained_receipt));
    let flush = {
        let store = fixture.store.clone();
        let identity = identity.clone();
        let queue = Arc::clone(&queue);
        let display = Arc::clone(&display);
        std::thread::spawn(move || {
            pet_loop::recovery::flush_steering(&store, &identity, &*queue, &*display, false)
        })
    };
    assert!(
        display.wait_hit(Duration::from_secs(10)),
        "the flush displayed its receipt transition"
    );

    let (published_tx, published_rx) = std::sync::mpsc::channel();
    let publisher = {
        let store = fixture.store.clone();
        let session = identity.session_id.clone();
        let branch = identity.branch_id.clone();
        std::thread::spawn(move || {
            let result = store.publish_through(&session, &branch, u64::MAX);
            published_tx.send(result).expect("publish result");
        })
    };
    assert!(
        published_rx
            .recv_timeout(Duration::from_millis(200))
            .is_err(),
        "another publisher reached the branch while the flush was displaying"
    );
    display.release();
    let (admitted, written) = flush
        .join()
        .expect("flush joins")
        .expect("the flush succeeds");
    assert!(
        admitted.iter().any(|id| id == submission_id),
        "{admitted:?}"
    );
    assert!(written > 0, "the flush published its receipt");
    let interleaved = published_rx
        .recv_timeout(Duration::from_secs(20))
        .expect("the publisher resumes once the flush released the gate")
        .expect("the publishing store call succeeds");
    assert!(
        interleaved.is_empty(),
        "the flush had already published its rows: {:?}",
        interleaved
            .iter()
            .map(|event| &event.event_id)
            .collect::<Vec<_>>()
    );
    publisher.join().expect("publisher joins");

    let replay: Vec<String> = fixture
        .store
        .canonical_history(&identity.session_id, &identity.branch_id, 0)
        .expect("canonical history")
        .events
        .iter()
        .filter(|event| event.sequence > before)
        .map(|event| event.event_id.clone())
        .collect();
    assert_eq!(
        display.ids(),
        replay,
        "the flush displayed exactly its rows"
    );
    let receipts = fixture
        .store
        .steering_receipt(&identity.session_id, &identity.branch_id, submission_id)
        .expect("receipt read")
        .expect("the receipt exists");
    assert_eq!(receipts.status, "drained");
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// Start handoff, unpublished-tail recovery, terminal ownership, turn quiescence
// and log references.
// ---------------------------------------------------------------------------

/// Durable/published row counts for one lane kind and task id.
fn lane_rows(raw: &rusqlite::Connection, kind: &str, task: &str) -> (i64, i64) {
    raw.query_row(
        "SELECT COUNT(*), \
                COALESCE(SUM(CASE WHEN published_at IS NULL THEN 1 ELSE 0 END), 0) \
         FROM events \
         WHERE json_extract(envelope, '$.payload.kind') = ?1 \
           AND json_extract(envelope, '$.payload.taskId') = ?2",
        rusqlite::params![kind, task],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )
    .expect("lane rows")
}

/// A store-level refusal of the publish step for one lane kind.
fn refuse_publish(raw: &rusqlite::Connection, trigger: &str, kind: &str) {
    raw.execute_batch(&format!(
        "CREATE TRIGGER {trigger} BEFORE UPDATE OF published_at ON events \
         WHEN NEW.published_at IS NOT NULL AND OLD.published_at IS NULL \
           AND json_extract(NEW.envelope, '$.payload.kind') = '{kind}' \
         BEGIN SELECT RAISE(ABORT, 'publish refused for this test'); END;"
    ))
    .expect("publish refusal trigger");
}

/// A store-level refusal of the append step for one lane kind of one task.
fn refuse_append(raw: &rusqlite::Connection, trigger: &str, kind: &str, task: &str) {
    raw.execute_batch(&format!(
        "CREATE TRIGGER {trigger} BEFORE INSERT ON events \
         WHEN json_extract(NEW.envelope, '$.payload.kind') = '{kind}' \
           AND json_extract(NEW.envelope, '$.payload.taskId') = '{task}' \
         BEGIN SELECT RAISE(ABORT, 'append refused for this test'); END;"
    ))
    .expect("append refusal trigger");
}

/// A program that outlives the start call by enough for a test to arm a refusal, and then
/// really exits (unlike [`long_program`]).
fn slow_exit_program() -> (String, Vec<String>) {
    if cfg!(windows) {
        (
            "ping".to_string(),
            vec!["-n".into(), "2".into(), "127.0.0.1".into()],
        )
    } else {
        (
            "sh".to_string(),
            vec!["-c".into(), "sleep 0.4; echo hello".into()],
        )
    }
}

/// A started fact whose publish step is refused is a process that already ran: the answer must
/// not claim "nothing started", and the run must still get a durable terminal.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_start_whose_start_fact_cannot_be_published_is_stopped_and_still_terminalised() {
    let _durable_seam = DURABLE_READ_SEAM.lock().await;
    let fixture = Fixture::new("start-publish-refused");
    let background = fixture.background();
    let raw = rusqlite::Connection::open(pet_store::schema::db_path(fixture.store.root()))
        .expect("raw connection");
    refuse_publish(&raw, "refuse_bg_started_publish", "background_started");

    let tool = ExecStart::new(Arc::clone(&background));
    let ctx = fixture.tool_context("branch:main");
    let (program, args) = quick_program();
    let prepared = tool
        .prepare(&json!({"program": program, "args": args}), &ctx)
        .expect("exec.start prepares");
    let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
    assert_eq!(
        execution.outcome,
        pet_kernel::event::Outcome::Failed,
        "{}",
        execution.summary
    );
    assert!(
        execution.side_effect_started,
        "the process was created and then withdrawn; claiming nothing ran is a false statement: {}",
        execution.summary
    );
    assert!(
        execution.execution_quiescent,
        "the withdrawn process was killed and reaped, so it is proven gone: {}",
        execution.summary
    );
    let details = execution.details.expect("details");
    assert_eq!(
        details["startState"],
        json!("terminal_pending"),
        "{details}"
    );

    let allocated = fixture
        .store
        .read_background_started_task_ids()
        .expect("started ids");
    assert_eq!(allocated.len(), 1, "{allocated:?}");
    let task = allocated[0].clone();
    assert_eq!(
        lane_rows(&raw, "background_started", &task),
        (1, 1),
        "the start fact is durable and unpublished"
    );
    assert_eq!(
        lane_rows(&raw, "background_ended", &task),
        (1, 1),
        "a durable start whose start fact cannot be published still owes a terminal: {task}"
    );

    // The owed terminal is retried, not abandoned: once the store takes the publish, the run
    // settles without any new business write.
    raw.execute_batch("DROP TRIGGER refuse_bg_started_publish;")
        .expect("drop publish refusal");
    wait_until(
        || {
            let (rows, unpublished) = lane_rows(&raw, "background_ended", &task);
            rows == 1 && unpublished == 0
        },
        "the withdrawn start terminal",
    )
    .await;
    let state = read_exec_branch(&fixture.store, "session:bg", "branch:main").expect("state");
    assert!(
        state.running.is_empty(),
        "no withdrawn start may stay open: {:?}",
        state.running
    );
    assert_eq!(state.facts.len(), 1, "{:?}", state.facts);
    assert_eq!(lane_rows(&raw, "background_started", &task), (1, 0));
    drop(raw);
    fixture.cleanup();
}

/// The append of the start fact itself failed: nothing durable exists, the process is still
/// killed, and there is no terminal to owe because there is no start to settle.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_start_whose_start_fact_cannot_be_appended_is_killed_and_owns_no_fact() {
    let fixture = Fixture::new("start-append-refused");
    let background = fixture.background();
    let raw = rusqlite::Connection::open(pet_store::schema::db_path(fixture.store.root()))
        .expect("raw connection");
    raw.execute_batch(
        "CREATE TRIGGER refuse_bg_started_append BEFORE INSERT ON events \
         WHEN json_extract(NEW.envelope, '$.payload.kind') = 'background_started' \
         BEGIN SELECT RAISE(ABORT, 'append refused for this test'); END;",
    )
    .expect("append refusal");

    let tool = ExecStart::new(Arc::clone(&background));
    let ctx = fixture.tool_context("branch:main");
    let (program, args) = quick_program();
    let prepared = tool
        .prepare(&json!({"program": program, "args": args}), &ctx)
        .expect("exec.start prepares");
    let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
    assert_eq!(
        execution.outcome,
        pet_kernel::event::Outcome::Failed,
        "{}",
        execution.summary
    );
    assert!(
        execution.side_effect_started,
        "the process was created before the fact could be written: {}",
        execution.summary
    );
    assert!(
        execution.execution_quiescent,
        "it was killed and reaped: {}",
        execution.summary
    );
    assert_eq!(
        execution.details.expect("details")["startState"],
        json!("stopped_after_start")
    );
    assert!(
        fixture
            .store
            .read_background_started_task_ids()
            .expect("started ids")
            .is_empty(),
        "nothing durable was written"
    );
    assert_eq!(
        read_exec_branch(&fixture.store, "session:bg", "branch:main")
            .expect("state")
            .facts
            .len(),
        0
    );
    drop(raw);
    fixture.cleanup();
}

/// A start fact left durable but unpublished by a crash is recovered by publishing the tail
/// first: only then can the startup pass decide the run is an orphan.
#[test]
fn recovery_publishes_the_durable_unpublished_tail_before_it_judges_an_orphan() {
    let _durable_seam = DURABLE_READ_SEAM.blocking_lock();
    let fixture = Fixture::new("tail");
    let journal = fixture.journal();
    let raw = rusqlite::Connection::open(pet_store::schema::db_path(fixture.store.root()))
        .expect("raw connection");
    refuse_publish(&raw, "refuse_bg_started_publish", "background_started");
    let error = journal
        .started(&ExecStartRecord {
            identity: fixture.identity.clone(),
            task_id: "bg-tail".to_string(),
            program: "worker".to_string(),
            args: Vec::new(),
            cwd: fixture.workspace.display().to_string(),
        })
        .expect_err("the publish is refused, so the write is not complete");
    assert!(!format!("{error}").trim().is_empty());
    assert_eq!(
        lane_rows(&raw, "background_started", "bg-tail"),
        (1, 1),
        "the append committed and only the publish is missing"
    );
    raw.execute_batch("DROP TRIGGER refuse_bg_started_publish;")
        .expect("drop publish refusal");
    drop(journal);

    let recovered = recover_open_execs(&fixture.store).expect("recovery");
    assert_eq!(
        recovered,
        vec!["bg-tail@1".to_string()],
        "the unpublished start is visible to the startup pass once its tail is published"
    );
    assert_eq!(
        lane_rows(&raw, "background_started", "bg-tail"),
        (1, 0),
        "recovery publishes the durable tail before it judges the orphan"
    );
    let state = read_exec_branch(&fixture.store, "session:bg", "branch:main").expect("state");
    assert!(state.running.is_empty(), "{:?}", state.running);
    assert_eq!(state.facts.len(), 1, "{:?}", state.facts);
    assert_eq!(state.facts[0].status, "unknown");
    assert_eq!(
        recover_open_execs(&fixture.store).expect("second pass"),
        Vec::<String>::new(),
        "recovery is idempotent"
    );
    drop(raw);
    fixture.cleanup();
}

/// While the owner still holds a run whose terminal has not landed, a recovery pass must not
/// settle it: the owner's own retry is what the run is owed.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn recovery_never_settles_a_run_the_owner_still_holds() {
    let fixture = Fixture::new("owner-held");
    let background = fixture.background();
    let tool = ExecStart::new(Arc::clone(&background));
    let ctx = fixture.tool_context("branch:main");
    let (program, args) = slow_exit_program();
    let prepared = tool
        .prepare(&json!({"program": program, "args": args}), &ctx)
        .expect("exec.start prepares");
    let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
    assert_eq!(
        execution.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let task_id = execution.details.expect("details")["taskId"]
        .as_str()
        .expect("taskId")
        .to_string();

    // The process exits while the store refuses its terminal: the run is settled by nobody yet.
    let raw = rusqlite::Connection::open(pet_store::schema::db_path(fixture.store.root()))
        .expect("raw connection");
    refuse_append(
        &raw,
        "refuse_bg_ended_append_for_task",
        "background_ended",
        &task_id,
    );
    wait_until(
        || {
            background
                .service(&task_id, &fixture.identity)
                .map(|view| view["state"] == json!("exited"))
                .unwrap_or(false)
        },
        "the process exits with its terminal still owed",
    )
    .await;

    let recovered = pet_harness::background_journal::recover_open_execs_except(
        &fixture.store,
        &|_session, _branch, task| background.has_live_process("session:bg", "branch:main", task),
    )
    .expect("recovery");
    assert!(
        recovered.is_empty(),
        "a run its owner still holds is not an orphan: {recovered:?}"
    );
    assert_eq!(
        lane_rows(&raw, "background_ended", &task_id),
        (0, 0),
        "recovery wrote nothing for a held run"
    );

    raw.execute_batch("DROP TRIGGER refuse_bg_ended_append_for_task;")
        .expect("drop append refusal");
    wait_until(
        || {
            lane_rows(&raw, "background_ended", &task_id).1 == 0
                && lane_rows(&raw, "background_ended", &task_id).0 == 1
        },
        "the owner's own terminal",
    )
    .await;
    let ended = branch_events(&fixture.store, "session:bg", "branch:main")
        .into_iter()
        .filter(|(kind, payload)| kind == "background_ended" && payload["taskId"] == json!(task_id))
        .collect::<Vec<_>>();
    assert_eq!(ended.len(), 1, "{ended:?}");
    assert_eq!(
        ended[0].1["status"],
        json!("completed"),
        "the true terminal is the only one: {:?}",
        ended[0].1
    );
    drop(raw);
    fixture.cleanup();
}

/// A second component that projects the same branch must not settle a run another owner is
/// still finishing: constructing the projection is a read, not a fact.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn constructing_async_inputs_does_not_settle_a_running_execution() {
    let fixture = Fixture::new("projection-no-settle");
    let background = fixture.background();
    let tool = ExecStart::new(Arc::clone(&background));
    let ctx = fixture.tool_context("branch:main");
    let (_program, _args) = slow_exit_program();
    let prepared = tool
        .prepare(&json!({"program": _program, "args": _args}), &ctx)
        .expect("exec.start prepares");
    let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
    assert_eq!(
        execution.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let task_id = execution.details.expect("details")["taskId"]
        .as_str()
        .expect("taskId")
        .to_string();

    let raw = rusqlite::Connection::open(pet_store::schema::db_path(fixture.store.root()))
        .expect("raw connection");
    refuse_append(
        &raw,
        "refuse_bg_ended_append_task",
        "background_ended",
        &task_id,
    );
    wait_until(
        || {
            background
                .service(&task_id, &fixture.identity)
                .map(|view| view["state"] == json!("exited"))
                .unwrap_or(false)
        },
        "the process exits with its terminal still owed",
    )
    .await;

    // A second projection over the same store, as another component of the process builds one.
    let (_tasks, restarted) = fixture.inputs(fixture.background());
    assert_eq!(
        lane_rows(&raw, "background_ended", &task_id),
        (0, 0),
        "building a projection wrote a terminal fact nobody executed"
    );

    raw.execute_batch("DROP TRIGGER refuse_bg_ended_append_task;")
        .expect("drop append refusal");
    wait_until(
        || {
            read_exec_branch(&fixture.store, "session:bg", "branch:main")
                .map(|state| state.facts.iter().any(|fact| fact.task_id == task_id))
                .unwrap_or(false)
        },
        "the owner's published terminal projection",
    )
    .await;
    let state = read_exec_branch(&fixture.store, "session:bg", "branch:main").expect("state");
    let fact = state
        .facts
        .iter()
        .find(|fact| fact.task_id == task_id)
        .expect("the terminal fact");
    assert_eq!(
        fact.status, "completed",
        "the real terminal must not be masked by an invented unknown"
    );
    let adoption = ChildResultSource::adopted_for_turn(&*restarted, &fixture.scope("branch:main"))
        .expect("the true terminal is offered");
    assert!(adoption.text.contains("completed"), "{}", adoption.text);
    drop(raw);
    fixture.cleanup();
}

/// One deterministic id cannot carry two different facts: a competing terminal is refused
/// instead of silently answering with the stored one.
#[test]
fn a_deterministic_terminal_id_that_names_a_different_fact_is_a_conflict() {
    let fixture = Fixture::new("conflict");
    let journal = fixture.journal();
    let revision = journal
        .started(&ExecStartRecord {
            identity: fixture.identity.clone(),
            task_id: "bg-conflict".to_string(),
            program: "worker".to_string(),
            args: Vec::new(),
            cwd: fixture.workspace.display().to_string(),
        })
        .expect("start fact")
        .revision;
    journal
        .ended(&ExecEndedRecord {
            identity: fixture.identity.clone(),
            task_id: "bg-conflict".to_string(),
            revision,
            program: "worker".to_string(),
            status: "completed",
            exit_code: Some(0),
            stop_reason: None,
            stdout_ref: None,
            stderr_ref: None,
        })
        .expect("the true terminal");

    let error = journal
        .ended(&ExecEndedRecord {
            identity: fixture.identity.clone(),
            task_id: "bg-conflict".to_string(),
            revision,
            program: "worker".to_string(),
            status: "unknown",
            exit_code: None,
            stop_reason: Some("the owner process ended before the terminal was recorded".into()),
            stdout_ref: None,
            stderr_ref: None,
        })
        .expect_err("a different fact under the same deterministic id must be refused");
    let text = format!("{error}").to_lowercase();
    assert!(
        text.contains("conflict") || text.contains("different"),
        "the refusal names what it found: {text}"
    );
    let state = read_exec_branch(&fixture.store, "session:bg", "branch:main").expect("state");
    assert_eq!(state.facts.len(), 1, "{:?}", state.facts);
    assert_eq!(
        state.facts[0].status, "completed",
        "the stored fact is untouched, not overwritten by the competitor"
    );
    fixture.cleanup();
}

/// A terminal still being published is not unproven execution: the tree is static and the
/// output readers are done, so the turn is quiescent and the next turn is admitted.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_terminal_still_being_published_does_not_hold_turn_quiescence() {
    let fixture = Fixture::new("quiescence");
    let background = fixture.background();
    let raw = rusqlite::Connection::open(pet_store::schema::db_path(fixture.store.root()))
        .expect("raw connection");
    refuse_publish(&raw, "refuse_bg_ended_publish_q", "background_ended");

    let tool = ExecStart::new(Arc::clone(&background));
    let ctx = fixture.tool_context("branch:main");
    let (program, args) = quick_program();
    let prepared = tool
        .prepare(&json!({"program": program, "args": args}), &ctx)
        .expect("exec.start prepares");
    let execution = tool
        .execute(&prepared, ctx.clone(), CancelToken::new())
        .await;
    assert_eq!(
        execution.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let task_id = execution.details.expect("details")["taskId"]
        .as_str()
        .expect("taskId")
        .to_string();
    wait_until(
        || {
            background
                .service(&task_id, &fixture.identity)
                .map(|view| view["state"] == json!("exited"))
                .unwrap_or(false)
                && lane_rows(&raw, "background_ended", &task_id).1 <= 1
        },
        "the process exits while its publish is refused",
    )
    .await;

    let pending = tool.on_turn_end(&fixture.identity).await;
    assert!(
        pending.is_empty(),
        "the process tree is static and its output is drained; only the journal lags: {pending:?}"
    );

    let (program, args) = quick_program();
    let prepared = tool
        .prepare(&json!({"program": program, "args": args}), &ctx)
        .expect("the next exec.start prepares");
    let next = tool
        .execute(&prepared, ctx.clone(), CancelToken::new())
        .await;
    assert_eq!(
        next.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "a terminal pending publication must not block the next turn: {}",
        next.summary
    );

    raw.execute_batch("DROP TRIGGER refuse_bg_ended_publish_q;")
        .expect("drop publish refusal");
    wait_until(
        || {
            let (rows, unpublished) = lane_rows(&raw, "background_ended", &task_id);
            rows == 1 && unpublished == 0
        },
        "the withheld terminal converges without a new request",
    )
    .await;
    let ended = branch_events(&fixture.store, "session:bg", "branch:main")
        .into_iter()
        .filter(|(kind, payload)| kind == "background_ended" && payload["taskId"] == json!(task_id))
        .count();
    assert_eq!(ended, 1, "the terminal exists exactly once");
    drop(raw);
    fixture.cleanup();
}

/// An output reader that finishes after the terminal fact was written still lands its log
/// reference: the terminal is immutable, so the reference travels in a later fact of the same
/// run and the projection folds it.
struct SlowStreamBlob {
    inner: Arc<StoreOutputBlob>,
    delay: Duration,
    seen: Arc<Mutex<Vec<(String, pet_kernel::BlobRef)>>>,
}

impl pet_tools::output_blob::OutputBlob for SlowStreamBlob {
    fn write_stream(
        &self,
        identity: &Identity,
        stream: &str,
        reader: &mut dyn std::io::Read,
    ) -> Result<pet_kernel::BlobRef, String> {
        let result = self.inner.write_stream(identity, stream, reader);
        std::thread::sleep(self.delay);
        if let Ok(blob) = &result {
            self.seen
                .lock()
                .expect("seen")
                .push((stream.to_string(), blob.clone()));
        }
        result
    }

    fn write_chunk(
        &self,
        identity: &Identity,
        stream: &str,
        sequence: u64,
        offset: u64,
        bytes: &[u8],
    ) -> Result<pet_kernel::BlobRef, String> {
        self.inner
            .write_chunk(identity, stream, sequence, offset, bytes)
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn an_output_drain_that_outlives_the_terminal_bound_is_folded_back_as_a_log_reference() {
    let fixture = Fixture::new("slow-drain");
    let background = fixture.background();
    let seen = Arc::new(Mutex::new(Vec::new()));
    background.set_output_blob(Arc::new(SlowStreamBlob {
        inner: Arc::new(StoreOutputBlob(fixture.store.clone())),
        delay: Duration::from_millis(900),
        seen: Arc::clone(&seen),
    }));

    let tool = ExecStart::new(Arc::clone(&background));
    let ctx = fixture.tool_context("branch:main");
    let (program, args) = quick_program();
    let prepared = tool
        .prepare(&json!({"program": program, "args": args}), &ctx)
        .expect("exec.start prepares");
    let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
    assert_eq!(
        execution.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let task_id = execution.details.expect("details")["taskId"]
        .as_str()
        .expect("taskId")
        .to_string();

    wait_until(
        || {
            branch_events(&fixture.store, "session:bg", "branch:main")
                .iter()
                .any(|(kind, payload)| {
                    kind == "background_output_finalized"
                        && payload["taskId"] == json!(task_id)
                        && payload["stream"] == json!("stdout")
                })
        },
        "the output reference of the finished stream",
    )
    .await;

    let events = branch_events(&fixture.store, "session:bg", "branch:main");
    let ended = events
        .iter()
        .find(|(kind, payload)| kind == "background_ended" && payload["taskId"] == json!(task_id))
        .expect("the terminal fact");
    assert_eq!(
        ended.1["stdoutRef"],
        Value::Null,
        "the fixture needs a terminal written before its output drained: {}",
        ended.1
    );
    let finalized = events
        .iter()
        .find(|(kind, payload)| {
            kind == "background_output_finalized"
                && payload["taskId"] == json!(task_id)
                && payload["stream"] == json!("stdout")
        })
        .expect("the finalized fact");
    assert!(
        finalized.1["blobRef"].is_object(),
        "the later fact carries the reference: {}",
        finalized.1
    );

    let state = read_exec_branch(&fixture.store, "session:bg", "branch:main").expect("state");
    let fact = state
        .facts
        .iter()
        .find(|fact| fact.task_id == task_id)
        .expect("the terminal fact");
    assert!(
        fact.stdout_ref.is_some(),
        "a reopened projection folds the later reference into the run: {fact:?}"
    );
    assert!(
        !seen.lock().expect("seen").is_empty(),
        "the fixture really delayed a stream write"
    );
    fixture.cleanup();
}

/// The id space is the store's, not the in-memory registry's: the journal allocates, a prune
/// collects every record that named the id, and a reopen still moves forward.
#[test]
fn a_background_id_allocated_by_the_journal_is_not_reused_across_prune_and_reopen() {
    let root = temp_root("journal-id");
    let workspace = root.join("workspace");
    let policy = pet_store::RetentionPolicy::from_limits(1, 60).with_rows_per_pass(100);
    let options = || {
        let mut options = StoreOptions::new(root.join("store"), "profile:bg", "instance:bg", 1);
        options.retention = Some(policy);
        options
    };
    let store = Store::open(options()).expect("store opens");
    let identity = Identity::new(
        "profile:bg",
        "instance:bg",
        1,
        "backend:local-harness",
        "session:bg",
        "branch:main",
    )
    .with_turn("turn:bg-prune");
    store
        .record_turn_start(&identity, "turn:bg-prune", Some("submission:bg-prune"))
        .expect("turn start");

    let journal = StoreBackgroundJournal::new(store.clone());
    let task = journal
        .next_task_id()
        .expect("allocation")
        .expect("the store owns the numbering");
    assert_eq!(task, "bg-1");
    let revision = journal
        .started(&ExecStartRecord {
            identity: identity.clone(),
            task_id: task.clone(),
            program: "worker".to_string(),
            args: Vec::new(),
            cwd: workspace.display().to_string(),
        })
        .expect("start fact")
        .revision;
    journal
        .ended(&ExecEndedRecord {
            identity: identity.clone(),
            task_id: task.clone(),
            revision,
            program: "worker".to_string(),
            status: "completed",
            exit_code: Some(0),
            stop_reason: None,
            stdout_ref: None,
            stderr_ref: None,
        })
        .expect("terminal fact");
    journal
        .accepted(&ExecAcceptedRecord {
            identity: identity.clone(),
            task_id: task.clone(),
            revision,
        })
        .expect("acceptance");
    store
        .record_turn_terminal("turn:bg-prune", "completed", "event:terminal-bg-prune")
        .expect("the turn settles");
    drop(journal);

    // Everything the settled run wrote ages out of the window. One pass computes its protected
    // set from the rows it sees, so a marker that this pass protects can become collectable in
    // the next one: reaching the floor takes more than one pass, and `pending` alone does not
    // say how many.
    let now = pet_kernel::time::now_epoch_millis().saturating_add(10 * 86_400 * 1000);
    for _ in 0..20 {
        if branch_events(&store, "session:bg", "branch:main").is_empty() {
            break;
        }
        store.prune_at(Some(now)).expect("prune");
    }
    assert!(
        branch_events(&store, "session:bg", "branch:main").is_empty(),
        "the fixture needs the records that named bg-1 gone"
    );
    drop(store);

    let store = Store::open(options()).expect("store reopens");
    let journal = StoreBackgroundJournal::new(store.clone());
    let next = journal
        .next_task_id()
        .expect("allocation after reopen")
        .expect("the store owns the numbering");
    assert_eq!(
        next, "bg-2",
        "a reopened journal must not hand out an id the pruned log no longer names"
    );
    drop(store);
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// P1-4: exec.list is scoped to the caller's branch lineage. A process started
// after a fork cut is invisible on the child branch, a retained session service
// is expressed apart from branch history, and another session's process never
// reaches this list. Reclaiming only touches the caller's own branch.
// ---------------------------------------------------------------------------

fn scoped_identity(session: &str, branch: &str, turn: &str) -> Identity {
    Identity::new(
        "profile:bg",
        "instance:bg",
        1,
        "backend:local-harness",
        session,
        branch,
    )
    .with_turn(turn)
}

fn scoped_context(fixture: &Fixture, session: &str, branch: &str, turn: &str) -> ToolContext {
    ToolContext {
        identity: scoped_identity(session, branch, turn)
            .with_operation(&format!("operation:{}", turn.replace(':', "-"))),
        workspace_root: fixture.workspace.clone(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    }
}

/// Whether the operating system still has this pid, asked from outside this process.
fn process_exists(pid: u64) -> bool {
    #[cfg(windows)]
    {
        let output = std::process::Command::new("tasklist")
            .args(["/FI", &format!("PID eq {pid}"), "/NH", "/FO", "CSV"])
            .output()
            .expect("tasklist runs");
        String::from_utf8_lossy(&output.stdout).contains(&format!("\"{pid}\""))
    }
    #[cfg(not(windows))]
    {
        std::process::Command::new("kill")
            .args(["-0", &pid.to_string()])
            .status()
            .map(|status| status.success())
            .unwrap_or(false)
    }
}

async fn start_background(
    background: &Arc<BackgroundProcesses>,
    ctx: &ToolContext,
    program: &str,
    args: &[String],
) -> Value {
    let tool = ExecStart::new(Arc::clone(background));
    let prepared = tool
        .prepare(&json!({"program": program, "args": args}), ctx)
        .expect("exec.start prepares");
    let execution = tool
        .execute(&prepared, ctx.clone(), CancelToken::new())
        .await;
    assert_eq!(
        execution.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "{}",
        execution.summary
    );
    execution.details.expect("start details")
}

async fn list_background(background: &Arc<BackgroundProcesses>, ctx: &ToolContext) -> Value {
    let tool = ExecList::new(Arc::clone(background));
    let prepared = tool.prepare(&json!({}), ctx).expect("exec.list prepares");
    let execution = tool
        .execute(&prepared, ctx.clone(), CancelToken::new())
        .await;
    assert_eq!(
        execution.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "{}",
        execution.summary
    );
    execution.details.expect("list details")
}

fn listed<'a>(details: &'a Value, section: &str, task_id: &str) -> Option<&'a Value> {
    details[section]
        .as_array()?
        .iter()
        .find(|entry| entry["taskId"].as_str() == Some(task_id))
}

fn pid_text(pid: u64) -> String {
    format!("\"pid\":{pid}")
}

/// Forks `branch:main` at a fresh user record and returns the child branch id.
fn fork_main_branch(fixture: &Fixture, label: &str, child: &str) -> Identity {
    let parent = scoped_identity("session:bg", "branch:main", "turn:t2");
    // The anchor cannot be the first record of a branch: there must be a prefix to inherit.
    seed_user_event(
        &fixture.store,
        &scoped_identity("session:bg", "branch:main", "turn:t1"),
        "branch:main",
        &format!("{label}-prefix"),
        "first request",
    );
    let anchor = seed_user_event(&fixture.store, &parent, "branch:main", "t2", "fork here");
    fixture
        .store
        .record_branch_fork(BranchForkRequest::recall(
            &parent,
            format!("event:{label}-fork"),
            child,
            "turn:t2",
            &anchor.event_id,
        ))
        .expect("fork recorded");
    parent
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn fork_cut_hides_the_parents_post_cut_process_from_the_child_exec_list() {
    let fixture = Fixture::new("fork-exec-list");
    let background = fixture.background();
    let child_branch = "branch:child";
    fork_main_branch(&fixture, "fork-exec-list", child_branch);

    // The parent starts this process *after* the cut, so nothing about it is inherited.
    let parent_ctx = scoped_context(&fixture, "session:bg", "branch:main", "turn:t2");
    let (program, args) = long_program();
    let parent = start_background(&background, &parent_ctx, &program, &args).await;
    let parent_task = parent["taskId"].as_str().expect("taskId").to_string();
    let parent_pid = parent["pid"].as_u64().expect("pid");
    assert!(
        process_exists(parent_pid),
        "the parent process must be live"
    );

    let parent_list = list_background(&background, &parent_ctx).await;
    let entry = listed(&parent_list, "processes", &parent_task).expect("parent lists its own");
    assert_eq!(entry["state"], json!("running"), "{parent_list}");

    // The child's history ends at the cut: the post-cut start is not a fact here, so neither
    // its status nor its program/args/cwd/logs may be visible.
    let child_ctx = scoped_context(&fixture, "session:bg", child_branch, "turn:t3");
    let child_list = list_background(&background, &child_ctx).await;
    let text = child_list.to_string();
    assert!(
        listed(&child_list, "processes", &parent_task).is_none(),
        "the child branch must not name a process started after its cut: {child_list}"
    );
    assert!(
        !text.contains(&pid_text(parent_pid)),
        "the child branch must not see the parent pid: {child_list}"
    );
    assert!(
        !text.contains(&program),
        "the child branch must not see the parent program: {child_list}"
    );
    assert!(
        !text.contains(&fixture.workspace.display().to_string()),
        "the child branch must not see the parent cwd: {child_list}"
    );
    assert_eq!(
        child_list["processes"].as_array().map(Vec::len),
        Some(0),
        "the child branch inherits no exec fact from after the cut: {child_list}"
    );
    assert_eq!(
        parent_list["branchId"],
        json!("branch:main"),
        "{parent_list}"
    );
    assert_eq!(
        parent_list["sessionServices"].as_array().map(Vec::len),
        Some(0),
        "{parent_list}"
    );
    assert!(
        process_exists(parent_pid),
        "reading the child branch stopped the parent branch's process"
    );

    // Admitting a child process must not reclaim the parent branch's process either.
    let (child_program, child_args) = long_program();
    let child = start_background(&background, &child_ctx, &child_program, &child_args).await;
    assert_eq!(
        child["reclaimed"],
        json!([]),
        "a different branch's process is not 'left behind' by this turn: {child}"
    );
    let child_task = child["taskId"].as_str().expect("taskId").to_string();
    let child_pid = child["pid"].as_u64().expect("pid");
    assert!(
        process_exists(parent_pid),
        "exec.start on the child branch reclaimed the parent branch's process"
    );

    let child_list = list_background(&background, &child_ctx).await;
    assert!(
        listed(&child_list, "processes", &child_task).is_some(),
        "the child lists the process it started: {child_list}"
    );
    let child_text = child_list.to_string();
    assert!(
        !child_text.contains(&pid_text(parent_pid)),
        "the child list still sees the parent pid: {child_list}"
    );
    assert!(
        child_text.contains(&pid_text(child_pid)),
        "the child list must see its own pid: {child_list}"
    );

    let parent_list = list_background(&background, &parent_ctx).await;
    let parent_text = parent_list.to_string();
    assert!(
        parent_text.contains(&pid_text(parent_pid)),
        "the parent still sees its own process: {parent_list}"
    );
    assert!(
        !parent_text.contains(&pid_text(child_pid)),
        "the parent must not see the child branch's process: {parent_list}"
    );

    // A later turn of the *same* branch still reclaims what the previous turn left behind:
    // the fix narrows reclamation to the branch, it does not disable it.
    let later_ctx = scoped_context(&fixture, "session:bg", "branch:main", "turn:t4");
    let (later_program, later_args) = long_program();
    let later = start_background(&background, &later_ctx, &later_program, &later_args).await;
    assert!(
        later["reclaimed"]
            .as_array()
            .expect("reclaimed")
            .iter()
            .any(|id| id.as_str() == Some(parent_task.as_str())),
        "the same branch's earlier-turn process must still be reclaimed: {later}"
    );

    let gone = Instant::now() + Duration::from_secs(10);
    while process_exists(parent_pid) && Instant::now() < gone {
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    assert!(
        !process_exists(parent_pid),
        "the reclaimed pid must be gone"
    );

    let later_task = later["taskId"].as_str().expect("taskId").to_string();
    let _ = background.stop_task(&child_task, &child_ctx.identity, None, "test cleanup");
    let _ = background.stop_task(&later_task, &later_ctx.identity, None, "test cleanup");
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_retained_session_service_is_expressed_apart_from_branch_tasks_after_a_fork() {
    let fixture = Fixture::new("fork-retained-list");
    let background = fixture.background();
    background.set_retention_log(Arc::new(StoreRetentionLog::new(fixture.store.clone())));
    let child_branch = "branch:child";
    fork_main_branch(&fixture, "fork-retained-list", child_branch);

    let parent_ctx = scoped_context(&fixture, "session:bg", "branch:main", "turn:t2");
    let (program, args) = long_program();
    let parent = start_background(&background, &parent_ctx, &program, &args).await;
    let parent_task = parent["taskId"].as_str().expect("taskId").to_string();
    let parent_pid = parent["pid"].as_u64().expect("pid");
    background
        .retain(&parent_task, &parent_ctx.identity, Some(1))
        .expect("the user keeps the service running");

    // On its own branch the retained service is no longer a branch task: it is a session
    // service, and the two are separate sections, not one global list.
    let parent_list = list_background(&background, &parent_ctx).await;
    assert!(
        listed(&parent_list, "processes", &parent_task).is_none(),
        "a retained service is not branch task work: {parent_list}"
    );
    let service = listed(&parent_list, "sessionServices", &parent_task)
        .unwrap_or_else(|| panic!("the retained service must be listed apart: {parent_list}"));
    assert_eq!(service["ownerScope"], json!("session"), "{parent_list}");
    assert_eq!(service["state"], json!("running"), "{parent_list}");
    assert_eq!(
        parent_list["sessionServiceCount"],
        json!(1),
        "{parent_list}"
    );
    assert_eq!(parent_list["runningCount"], json!(1), "{parent_list}");
    assert_eq!(parent_list["quiescent"], json!(false), "{parent_list}");

    // The child branch's cut hides the post-cut start event, but a retained service belongs
    // to the session, so it is still expressed — in the service section only.
    let child_ctx = scoped_context(&fixture, "session:bg", child_branch, "turn:t3");
    let child_list = list_background(&background, &child_ctx).await;
    assert_eq!(
        child_list["processes"].as_array().map(Vec::len),
        Some(0),
        "the cut leaves no branch task here: {child_list}"
    );
    let service = listed(&child_list, "sessionServices", &parent_task)
        .unwrap_or_else(|| panic!("the session service follows the session: {child_list}"));
    assert_eq!(service["ownerScope"], json!("session"), "{child_list}");
    assert_eq!(service["state"], json!("running"), "{child_list}");
    assert!(
        process_exists(parent_pid),
        "listing the session service stopped it"
    );

    let _ = background.stop_task(&parent_task, &parent_ctx.identity, None, "test cleanup");
    let gone = Instant::now() + Duration::from_secs(10);
    while process_exists(parent_pid) && Instant::now() < gone {
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn another_sessions_process_never_reaches_this_exec_list() {
    let fixture = Fixture::new("exec-list-session");
    let background = fixture.background();
    let own_ctx = scoped_context(&fixture, "session:bg", "branch:main", "turn:t2");
    let other_ctx = scoped_context(&fixture, "session:other", "branch:main", "turn:t9");

    let (program, args) = long_program();
    let own = start_background(&background, &own_ctx, &program, &args).await;
    let own_pid = own["pid"].as_u64().expect("pid");
    let other = start_background(&background, &other_ctx, &program, &args).await;
    let other_pid = other["pid"].as_u64().expect("pid");

    let own_list = list_background(&background, &own_ctx).await;
    let own_text = own_list.to_string();
    assert!(own_text.contains(&pid_text(own_pid)), "{own_list}");
    assert!(
        !own_text.contains(&pid_text(other_pid)),
        "another session's process leaked into this list: {own_list}"
    );
    assert_eq!(
        own_list["sessionServices"].as_array().map(Vec::len),
        Some(0),
        "{own_list}"
    );

    let other_list = list_background(&background, &other_ctx).await;
    let other_text = other_list.to_string();
    assert!(other_text.contains(&pid_text(other_pid)), "{other_list}");
    assert!(
        !other_text.contains(&pid_text(own_pid)),
        "this session's process leaked into another session's list: {other_list}"
    );

    let _ = background.stop_task(
        own["taskId"].as_str().expect("taskId"),
        &own_ctx.identity,
        None,
        "test cleanup",
    );
    let _ = background.stop_task(
        other["taskId"].as_str().expect("taskId"),
        &other_ctx.identity,
        None,
        "test cleanup",
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// Start handoff, sustained terminal debt, and closing reader evidence
// ---------------------------------------------------------------------------

struct BlockingStartJournal {
    inner: Arc<StoreBackgroundJournal>,
    entered: Mutex<Option<std::sync::mpsc::Sender<String>>>,
    release: Arc<(Mutex<bool>, std::sync::Condvar)>,
}

impl BlockingStartJournal {
    fn new(
        inner: Arc<StoreBackgroundJournal>,
        entered: std::sync::mpsc::Sender<String>,
    ) -> BlockingStartJournal {
        BlockingStartJournal {
            inner,
            entered: Mutex::new(Some(entered)),
            release: Arc::new((Mutex::new(false), std::sync::Condvar::new())),
        }
    }

    fn release(&self) {
        let (lock, signal) = &*self.release;
        *lock.lock().expect("release lock") = true;
        signal.notify_all();
    }
}

impl BackgroundJournal for BlockingStartJournal {
    fn next_task_id(&self) -> Result<Option<String>, String> {
        self.inner.next_task_id()
    }

    fn started(&self, record: &ExecStartRecord) -> Result<StartFact, JournalError> {
        if let Some(entered) = self.entered.lock().expect("entered lock").take() {
            let _ = entered.send(record.task_id.clone());
        }
        let (lock, signal) = &*self.release;
        let mut released = lock.lock().expect("release lock");
        while !*released {
            released = signal.wait(released).expect("release wait");
        }
        self.inner.started(record)
    }

    fn ended(&self, record: &ExecEndedRecord) -> Result<String, JournalError> {
        self.inner.ended(record)
    }

    fn output_finalized(&self, record: &ExecOutputRecord) -> Result<String, JournalError> {
        self.inner.output_finalized(record)
    }

    fn accepted(&self, record: &ExecAcceptedRecord) -> Result<String, JournalError> {
        self.inner.accepted(record)
    }

    fn branch_state(&self, identity: &Identity) -> Result<Option<BranchExecProjection>, String> {
        self.inner.branch_state(identity)
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum EndMode {
    Accept,
    Refuse,
    Conflict,
}

struct ModeJournal {
    inner: Arc<StoreBackgroundJournal>,
    mode: Mutex<EndMode>,
}

impl ModeJournal {
    fn new(inner: Arc<StoreBackgroundJournal>, mode: EndMode) -> ModeJournal {
        ModeJournal {
            inner,
            mode: Mutex::new(mode),
        }
    }

    fn set_mode(&self, mode: EndMode) {
        *self.mode.lock().expect("mode lock") = mode;
    }
}

impl BackgroundJournal for ModeJournal {
    fn next_task_id(&self) -> Result<Option<String>, String> {
        self.inner.next_task_id()
    }

    fn started(&self, record: &ExecStartRecord) -> Result<StartFact, JournalError> {
        self.inner.started(record)
    }

    fn ended(&self, record: &ExecEndedRecord) -> Result<String, JournalError> {
        match *self.mode.lock().expect("mode lock") {
            EndMode::Accept => self.inner.ended(record),
            EndMode::Refuse => Err(JournalError::Unavailable {
                message: "the store refused every terminal write".to_string(),
                durable: None,
            }),
            EndMode::Conflict => Err(JournalError::Conflict(
                "the deterministic id already names a different fact".to_string(),
            )),
        }
    }

    fn output_finalized(&self, record: &ExecOutputRecord) -> Result<String, JournalError> {
        self.inner.output_finalized(record)
    }

    fn accepted(&self, record: &ExecAcceptedRecord) -> Result<String, JournalError> {
        self.inner.accepted(record)
    }

    fn branch_state(&self, identity: &Identity) -> Result<Option<BranchExecProjection>, String> {
        self.inner.branch_state(identity)
    }
}

fn exit_program() -> (String, Vec<String>) {
    if cfg!(windows) {
        (
            "cmd".to_string(),
            vec!["/c".into(), "exit".into(), "0".into()],
        )
    } else {
        ("sh".to_string(), vec!["-c".into(), "exit 0".into()])
    }
}

async fn wait_terminal(fixture: &Fixture, branch: &str, task_id: &str) {
    let deadline = Instant::now() + Duration::from_secs(30);
    loop {
        let state = read_exec_branch(&fixture.store, "session:bg", branch).expect("branch state");
        if state.facts.iter().any(|fact| fact.task_id == task_id) {
            return;
        }
        assert!(
            Instant::now() < deadline,
            "{task_id} never reached a terminal fact on {branch}"
        );
        tokio::time::sleep(Duration::from_millis(5)).await;
    }
}

async fn wait_not_running(
    background: &Arc<BackgroundProcesses>,
    identity: &Identity,
    task_id: &str,
) {
    let deadline = Instant::now() + Duration::from_secs(10);
    loop {
        match background.service(task_id, identity) {
            Ok(view) if view["state"] != json!("running") => return,
            Err(ControlRefusal::UnknownTask { .. }) => return,
            _ => {}
        }
        assert!(Instant::now() < deadline, "{task_id} never stopped running");
        tokio::time::sleep(Duration::from_millis(5)).await;
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_gate_timeout_before_the_durable_start_leaves_the_caller_to_settle_the_terminal() {
    let fixture = Fixture::new("gate-timeout-before-start");
    let background = fixture.background();
    let (entered_tx, entered_rx) = std::sync::mpsc::channel();
    let blocking = Arc::new(BlockingStartJournal::new(
        Arc::new(StoreBackgroundJournal::new(fixture.store.clone())),
        entered_tx,
    ));
    background.set_journal(blocking.clone());
    background.set_lifecycle_timings(
        Duration::from_secs(5),
        Duration::from_millis(120),
        Duration::from_secs(2),
    );
    let tool = ExecStart::new(Arc::clone(&background));
    let ctx = fixture.tool_context("branch:main");
    let (program, args) = long_program();
    let prepared = tool
        .prepare(&json!({"program": program, "args": args}), &ctx)
        .expect("exec.start prepares");
    let handle =
        tokio::spawn(async move { tool.execute(&prepared, ctx, CancelToken::new()).await });
    let task_id = entered_rx
        .recv_timeout(Duration::from_secs(5))
        .expect("journal.started entered");
    tokio::time::sleep(Duration::from_millis(350)).await;
    blocking.release();
    let execution = tokio::time::timeout(Duration::from_secs(10), handle)
        .await
        .expect("start finishes")
        .expect("start task joins");
    assert_eq!(
        execution.outcome,
        pet_kernel::event::Outcome::Failed,
        "{}",
        execution.summary
    );
    let details = execution.details.expect("details");
    assert_ne!(
        details["startState"],
        json!("unconfirmed"),
        "the caller confirmed the withdrawn process and owns its terminal: {details}"
    );
    wait_until(
        || {
            branch_events(&fixture.store, "session:bg", "branch:main")
                .iter()
                .any(|(kind, payload)| {
                    kind == "background_ended" && payload["taskId"] == json!(task_id)
                })
        },
        "the caller-settled terminal for the withdrawn start",
    )
    .await;
    let state = read_exec_branch(&fixture.store, "session:bg", "branch:main").expect("state");
    assert!(state.running.is_empty(), "{:?}", state.running);
    assert_eq!(
        state
            .facts
            .iter()
            .filter(|fact| fact.task_id == task_id)
            .count(),
        1,
        "{:?}",
        state.facts
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_durable_start_published_before_the_gate_timeout_is_settled_by_the_supervisor() {
    let fixture = Fixture::new("durable-before-gate-timeout");
    let background = fixture.background();
    background.set_lifecycle_timings(
        Duration::from_secs(5),
        Duration::from_millis(120),
        Duration::from_secs(2),
    );
    let seam = pet_kernel::failpoint::arm(pet_tools::background::START_BEFORE_GATE_RUN_SEAM);
    let tool = ExecStart::new(Arc::clone(&background));
    let ctx = fixture.tool_context("branch:main");
    let (program, args) = long_program();
    let prepared = tool
        .prepare(&json!({"program": program, "args": args}), &ctx)
        .expect("exec.start prepares");
    let handle =
        tokio::spawn(async move { tool.execute(&prepared, ctx, CancelToken::new()).await });
    assert!(
        seam.wait_hit(Duration::from_secs(5)),
        "the start reached the seam after publishing its durable start"
    );
    wait_until(
        || {
            branch_events(&fixture.store, "session:bg", "branch:main")
                .iter()
                .any(|(kind, _)| kind == "background_ended")
        },
        "the supervisor terminal while the caller is paused",
    )
    .await;
    seam.release();
    let execution = tokio::time::timeout(Duration::from_secs(10), handle)
        .await
        .expect("start finishes")
        .expect("start task joins");
    assert_eq!(
        execution.outcome,
        pet_kernel::event::Outcome::Failed,
        "{}",
        execution.summary
    );
    let details = execution.details.expect("details");
    assert_ne!(
        details["startState"],
        json!("unconfirmed"),
        "the supervisor withdrew and settled the known durable start: {details}"
    );
    let ended = branch_events(&fixture.store, "session:bg", "branch:main")
        .into_iter()
        .filter(|(kind, payload)| kind == "background_ended" && payload["taskId"] == json!("bg-1"))
        .count();
    assert_eq!(ended, 1, "exactly one terminal for the withdrawn start");
    drop(seam);
    fixture.cleanup();
}

#[test]
fn a_durable_start_is_not_downgraded_when_the_follow_up_read_fails() {
    let _durable_seam = DURABLE_READ_SEAM.blocking_lock();
    let fixture = Fixture::new("durable-read-failure");
    let journal = fixture.journal();
    let raw = rusqlite::Connection::open(pet_store::schema::db_path(fixture.store.root()))
        .expect("raw connection");
    refuse_publish(&raw, "refuse_bg_started_publish_read", "background_started");
    let seam = pet_kernel::failpoint::arm(pet_tools::background::START_DURABLE_READ_SEAM);
    let (result_tx, result_rx) = std::sync::mpsc::channel();
    let identity = fixture.identity.clone();
    let workspace = fixture.workspace.display().to_string();
    let journal_thread = Arc::clone(&journal);
    let worker = std::thread::spawn(move || {
        let result = journal_thread.started(&ExecStartRecord {
            identity,
            task_id: "bg-durable-read".to_string(),
            program: "worker".to_string(),
            args: Vec::new(),
            cwd: workspace,
        });
        result_tx.send(result).expect("result returns");
    });
    assert!(
        seam.wait_hit(Duration::from_secs(5)),
        "the durable start reached its follow-up read"
    );
    raw.execute_batch("ALTER TABLE events RENAME TO events_unavailable;")
        .expect("hide the events table to fail the follow-up read");
    seam.release();
    let result = result_rx
        .recv_timeout(Duration::from_secs(5))
        .expect("started returns");
    raw.execute_batch("ALTER TABLE events_unavailable RENAME TO events;")
        .expect("restore the events table");
    worker.join().expect("worker joins");
    drop(raw);
    drop(journal);
    let error = result.expect_err("the follow-up read failure is still an error");
    assert_eq!(
        error.durable(),
        Some(1),
        "the known durable revision must survive the follow-up read failure: {error}"
    );
    drop(seam);
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn sustained_terminal_conflicts_settle_explicitly_and_do_not_hold_the_window() {
    let fixture = Fixture::new("conflict-window");
    let background = fixture.background();
    let journal = Arc::new(ModeJournal::new(
        Arc::new(StoreBackgroundJournal::new(fixture.store.clone())),
        EndMode::Conflict,
    ));
    background.set_journal(journal.clone());
    let tool = ExecStart::new(Arc::clone(&background));
    let ctx = fixture.tool_context("branch:main");
    let (program, args) = exit_program();
    let total = RECENT_COMPLETIONS_RETAINED * 2;
    let mut ids = Vec::new();
    for _ in 0..total {
        let prepared = tool
            .prepare(&json!({"program": program, "args": args}), &ctx)
            .expect("exec.start prepares");
        let execution = tool
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        assert_eq!(
            execution.outcome,
            pet_kernel::event::Outcome::Succeeded,
            "{}",
            execution.summary
        );
        let task_id = execution.details.expect("details")["taskId"]
            .as_str()
            .expect("taskId")
            .to_string();
        wait_not_running(&background, &fixture.identity, &task_id).await;
        ids.push(task_id);
    }
    let _ = background.services(&fixture.identity);
    assert!(
        background.resident() <= RECENT_COMPLETIONS_RETAINED,
        "{} conflict terminals left {} entries resident",
        total,
        background.resident()
    );
    assert!(
        background.retired() >= (total - RECENT_COMPLETIONS_RETAINED) as u64,
        "only {} entries retired",
        background.retired()
    );
    let debt = background.journal_debt();
    let conflicts = debt["conflicts"].as_array().expect("conflict evidence");
    assert!(
        conflicts
            .iter()
            .any(|record| record["taskId"] == json!(ids[0])),
        "the conflict is an explicit terminal with evidence: {debt}"
    );
    assert!(
        debt["pending"]
            .as_array()
            .map(Vec::is_empty)
            .unwrap_or(false),
        "a conflict is resolved rather than owed forever: {debt}"
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn sustained_terminal_refusal_keeps_visible_debt_without_pinning_entries() {
    let fixture = Fixture::new("refusal-debt");
    let background = fixture.background();
    let journal = Arc::new(ModeJournal::new(
        Arc::new(StoreBackgroundJournal::new(fixture.store.clone())),
        EndMode::Refuse,
    ));
    background.set_journal(journal.clone());
    let tool = ExecStart::new(Arc::clone(&background));
    let ctx = fixture.tool_context("branch:main");
    let (program, args) = exit_program();
    let total = RECENT_COMPLETIONS_RETAINED * 2;
    let mut first = String::new();
    let mut ids = Vec::with_capacity(total);
    for index in 0..total {
        let prepared = tool
            .prepare(&json!({"program": program, "args": args}), &ctx)
            .expect("exec.start prepares");
        let execution = tool
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        assert_eq!(
            execution.outcome,
            pet_kernel::event::Outcome::Succeeded,
            "{}",
            execution.summary
        );
        let task_id = execution.details.expect("details")["taskId"]
            .as_str()
            .expect("taskId")
            .to_string();
        if index == 0 {
            first = task_id.clone();
        }
        ids.push(task_id);
        wait_not_running(&background, &fixture.identity, &ids[index]).await;
    }
    // `wait_not_running` observes the process exit; the supervisor registers the terminal
    // obligation only after the bounded pipe drain. Wait until all `total` terminal facts were
    // actually attempted and refused, so the snapshot below describes all of them.
    let deadline = Instant::now() + Duration::from_secs(20);
    loop {
        let debt = background.journal_debt();
        let pending = debt["pending"].as_array().cloned().unwrap_or_default();
        let observed = ids.iter().all(|task_id| {
            pending.iter().any(|record| {
                record["taskId"] == json!(task_id)
                    && record["kind"] == json!("terminal")
                    && record["phase"] == json!("retrying")
                    && record["attempts"].as_u64().unwrap_or(0) >= 1
            })
        });
        if observed {
            break;
        }
        assert!(
            Instant::now() < deadline,
            "not every refused terminal was observed as retrying debt: {debt}"
        );
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    let _ = background.services(&fixture.identity);
    assert!(
        background.resident() <= RECENT_COMPLETIONS_RETAINED,
        "{} refused terminals left {} full process entries resident",
        total,
        background.resident()
    );
    assert!(
        background.retired() >= (total - RECENT_COMPLETIONS_RETAINED) as u64,
        "only {} entries retired",
        background.retired()
    );
    assert!(
        matches!(
            background.service(&first, &fixture.identity),
            Err(ControlRefusal::UnknownTask { .. })
        ),
        "the oldest run left the process window"
    );
    assert!(
        background.has_live_process("session:bg", "branch:main", &first),
        "the pending terminal still keeps the run owned"
    );
    let debt = background.journal_debt();
    let pending = debt["pending"].as_array().expect("pending debt");
    assert_eq!(
        pending.len(),
        total,
        "every refused terminal is visible debt: {debt}"
    );
    assert!(
        pending
            .iter()
            .all(|record| record["kind"] == json!("terminal")),
        "{debt}"
    );
    journal.set_mode(EndMode::Accept);
    let deadline = Instant::now() + Duration::from_secs(20);
    loop {
        let debt = background.journal_debt();
        if debt["pending"]
            .as_array()
            .map(Vec::is_empty)
            .unwrap_or(false)
        {
            break;
        }
        assert!(
            Instant::now() < deadline,
            "the refused terminals never drained: {debt}"
        );
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    let state = read_exec_branch(&fixture.store, "session:bg", "branch:main").expect("state");
    assert!(state.running.is_empty(), "{:?}", state.running);
    assert_eq!(
        state.facts.len(),
        total,
        "every owed terminal landed once: {}",
        state.facts.len()
    );
    assert!(
        !background.has_live_process("session:bg", "branch:main", &first),
        "a settled terminal releases ownership"
    );
    fixture.cleanup();
}

struct GatedStreamBlob {
    inner: Arc<StoreOutputBlob>,
    block_stdout: std::sync::atomic::AtomicBool,
    entered: Mutex<Option<std::sync::mpsc::Sender<()>>>,
    release: Arc<(Mutex<bool>, std::sync::Condvar)>,
}

impl pet_tools::output_blob::OutputBlob for GatedStreamBlob {
    fn write_stream(
        &self,
        identity: &Identity,
        stream: &str,
        reader: &mut dyn std::io::Read,
    ) -> Result<pet_kernel::BlobRef, String> {
        if stream == "stdout"
            && self
                .block_stdout
                .swap(false, std::sync::atomic::Ordering::SeqCst)
        {
            if let Some(entered) = self.entered.lock().expect("entered lock").take() {
                let _ = entered.send(());
            }
            let (lock, signal) = &*self.release;
            let mut released = lock.lock().expect("release lock");
            while !*released {
                released = signal.wait(released).expect("release wait");
            }
        }
        self.inner.write_stream(identity, stream, reader)
    }

    fn write_chunk(
        &self,
        identity: &Identity,
        stream: &str,
        sequence: u64,
        offset: u64,
        bytes: &[u8],
    ) -> Result<pet_kernel::BlobRef, String> {
        self.inner
            .write_chunk(identity, stream, sequence, offset, bytes)
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_reader_still_draining_when_its_entry_is_pruned_stays_reported_until_eof() {
    let fixture = Fixture::new("reader-window");
    let background = fixture.background();
    let (entered_tx, entered_rx) = std::sync::mpsc::channel();
    let release = Arc::new((Mutex::new(false), std::sync::Condvar::new()));
    background.set_output_blob(Arc::new(GatedStreamBlob {
        inner: Arc::new(StoreOutputBlob(fixture.store.clone())),
        block_stdout: std::sync::atomic::AtomicBool::new(true),
        entered: Mutex::new(Some(entered_tx)),
        release: Arc::clone(&release),
    }));
    background.set_lifecycle_timings(
        Duration::from_secs(5),
        Duration::from_secs(5),
        Duration::from_millis(250),
    );
    let tool = ExecStart::new(Arc::clone(&background));
    let slow_ctx = fixture.tool_context("branch:main");
    let (program, args) = quick_program();
    let prepared = tool
        .prepare(&json!({"program": program, "args": args}), &slow_ctx)
        .expect("exec.start prepares");
    let execution = tool
        .execute(&prepared, slow_ctx.clone(), CancelToken::new())
        .await;
    assert_eq!(
        execution.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let slow_id = execution.details.expect("details")["taskId"]
        .as_str()
        .expect("taskId")
        .to_string();
    entered_rx
        .recv_timeout(Duration::from_secs(5))
        .expect("the stdout reader entered its drain");
    wait_terminal(&fixture, "branch:main", &slow_id).await;

    let (short_program, short_args) = exit_program();
    for index in 0..RECENT_COMPLETIONS_RETAINED + 4 {
        let churn_identity = fixture
            .identity
            .clone()
            .with_turn(&format!("turn:churn-{index}"))
            .with_operation(&format!("operation:churn-{index}"));
        let churn_ctx = ToolContext {
            identity: churn_identity,
            workspace_root: fixture.workspace.clone(),
            permission_revision: 1,
            non_interactive: true,
            outside_workspace: false,
        };
        let prepared = tool
            .prepare(
                &json!({"program": short_program, "args": short_args}),
                &churn_ctx,
            )
            .expect("short exec.start prepares");
        let short = tool.execute(&prepared, churn_ctx, CancelToken::new()).await;
        assert_eq!(
            short.outcome,
            pet_kernel::event::Outcome::Succeeded,
            "{}",
            short.summary
        );
        let short_id = short.details.expect("details")["taskId"]
            .as_str()
            .expect("taskId")
            .to_string();
        wait_terminal(&fixture, "branch:main", &short_id).await;
    }
    let deadline = Instant::now() + Duration::from_secs(5);
    while background.service(&slow_id, &fixture.identity).is_ok() && Instant::now() < deadline {
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    assert!(
        matches!(
            background.service(&slow_id, &fixture.identity),
            Err(ControlRefusal::UnknownTask { .. })
        ),
        "the slow run left the resident window while its reader still drains"
    );

    let pending = tool.on_turn_end(&fixture.identity).await;
    assert!(
        pending
            .iter()
            .any(|message| message.contains(&slow_id) && message.contains("stdout")),
        "the pending output evidence was lost when its entry retired: {pending:?}"
    );

    {
        let (lock, signal) = &*release;
        *lock.lock().expect("release lock") = true;
        signal.notify_all();
    }
    let deadline = Instant::now() + Duration::from_secs(10);
    loop {
        let pending = tool.on_turn_end(&fixture.identity).await;
        if pending.is_empty() {
            break;
        }
        assert!(
            Instant::now() < deadline,
            "turn end never converged after EOF: {pending:?}"
        );
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    wait_until(
        || {
            branch_events(&fixture.store, "session:bg", "branch:main")
                .iter()
                .any(|(kind, payload)| {
                    kind == "background_output_finalized"
                        && payload["taskId"] == json!(slow_id)
                        && payload["stream"] == json!("stdout")
                })
        },
        "the output reference after EOF",
    )
    .await;
    let state = read_exec_branch(&fixture.store, "session:bg", "branch:main").expect("state");
    let fact = state
        .facts
        .iter()
        .find(|fact| fact.task_id == slow_id)
        .expect("the terminal fact");
    assert!(
        fact.stdout_ref.is_some(),
        "the reference lands after EOF: {fact:?}"
    );
    fixture.cleanup();
}

fn noise_event(identity: &Identity, event_id: &str) -> NewEvent {
    NewEvent::new(
        event_id,
        Category::UserIntent,
        identity,
        json!({
            "submissionId": format!("submission:{event_id}"),
            "acceptanceReceiptRef": format!("receipt:{event_id}"),
            "intentKind": "user_message",
            "sourceKind": "cli",
            "payloadDigest": "sha256:0000000000000000000000000000000000000000000000000000000000000000",
            "canonicalizationVersion": "g1-cjson-v1",
        }),
    )
}

fn aged_branch_event(store: &Store, identity: &Identity, event_id: &str, payload: Value) {
    let mut event = NewEvent::new(event_id, Category::Branch, identity, payload);
    event.recorded_at = pet_kernel::time::format_rfc3339_millis(
        pet_kernel::time::now_epoch_millis().saturating_sub(30 * 86_400 * 1000),
    );
    let written = store.append_events(vec![event]).expect("append aged lane");
    let last = written
        .iter()
        .map(|event| event.sequence)
        .max()
        .unwrap_or(0);
    store
        .publish_through(&identity.session_id, &identity.branch_id, last)
        .expect("publish aged lane");
}

#[test]
fn recovery_finds_a_sparse_open_start_and_writes_it_under_the_current_instance() {
    let root = temp_root("sparse-retention-recovery");
    let workspace = root.join("workspace");
    let policy = pet_store::RetentionPolicy::from_limits(4, 60).with_rows_per_pass(1_000);
    let options = || {
        let mut options = StoreOptions::new(root.join("store"), "profile:bg", "instance:bg", 1);
        options.retention = Some(policy);
        options
    };
    let store = Store::open(options()).expect("store opens");
    let identity = Identity::new(
        "profile:bg",
        "instance:bg",
        1,
        "backend:local-harness",
        "session:bg",
        "branch:main",
    )
    .with_turn("turn:t1")
    .with_request("request:req-1")
    .with_operation("operation:op-1");
    let journal = StoreBackgroundJournal::new(store.clone());
    let revision = journal
        .started(&ExecStartRecord {
            identity: identity.clone(),
            task_id: "bg-sparse".to_string(),
            program: "worker".to_string(),
            args: Vec::new(),
            cwd: workspace.display().to_string(),
        })
        .expect("start fact")
        .revision;
    let mut noise = Vec::new();
    for index in 0..99 {
        noise.push(noise_event(&identity, &format!("event:noise-{index:03}")));
    }
    let written = store.append_events(noise).expect("noise events");
    let last = written
        .iter()
        .map(|event| event.sequence)
        .max()
        .unwrap_or(0);
    store
        .publish_through("session:bg", "branch:main", last)
        .expect("publish noise");

    let outcome = store.prune().expect("prune");
    assert_eq!(outcome.pruned_rows, 96, "{outcome:?}");
    let history = store
        .canonical_history("session:bg", "branch:main", 0)
        .expect("canonical history");
    assert_eq!(
        history
            .events
            .iter()
            .map(|event| event.sequence)
            .collect::<Vec<_>>(),
        vec![1, 98, 99, 100],
        "tiny retention leaves the open start behind a gap"
    );
    let canonical_lane: Vec<String> = history
        .events
        .iter()
        .filter(|event| {
            event.category == Category::Branch
                && matches!(
                    event.payload["kind"].as_str(),
                    Some("background_started" | "background_ended")
                )
        })
        .map(|event| event.event_id.clone())
        .collect();
    let lane: Vec<String> = store
        .branch_lane_events_in_lineage(
            "session:bg",
            "branch:main",
            &["background_started", "background_ended"],
        )
        .expect("lane read")
        .into_iter()
        .map(|event| event.event_id)
        .collect();
    assert_eq!(
        canonical_lane, lane,
        "canonical and lane agree before the restart"
    );
    drop(journal);
    drop(store);

    let store = Store::open(options()).expect("store reopens");
    assert_eq!(store.instance_epoch(), 2, "reopen is a new instance");
    let recovered = recover_open_execs(&store).expect("recovery");
    assert_eq!(recovered, vec!["bg-sparse@1".to_string()]);
    let state = read_exec_branch(&store, "session:bg", "branch:main").expect("exec state");
    assert!(
        state.running.is_empty(),
        "the sparse start must not remain running: {:?}",
        state.running
    );
    assert_eq!(state.facts.len(), 1, "{:?}", state.facts);
    assert_eq!(state.facts[0].task_id, "bg-sparse");
    assert_eq!(state.facts[0].status, "unknown");
    assert_eq!(state.facts[0].revision, revision);
    let ended: Vec<EventEnvelope> = store
        .canonical_history("session:bg", "branch:main", 0)
        .expect("history after recovery")
        .events
        .into_iter()
        .filter(|event| {
            event.payload["kind"] == json!("background_ended")
                && event.payload["taskId"] == json!("bg-sparse")
        })
        .collect();
    assert_eq!(ended.len(), 1, "exactly one recovered terminal: {ended:?}");
    let envelope = &ended[0];
    assert_eq!(envelope.identity.instance_epoch, 2);
    assert_eq!(envelope.identity.instance_id, "instance:2");
    assert_eq!(envelope.identity.profile_id, "profile:bg");
    assert_eq!(envelope.identity.session_id, "session:bg");
    assert_eq!(envelope.identity.branch_id, "branch:main");
    assert_eq!(envelope.identity.turn_id.as_deref(), Some("turn:t1"));
    assert_eq!(
        envelope.identity.request_id.as_deref(),
        Some("request:req-1")
    );
    assert_eq!(
        envelope.identity.operation_id.as_deref(),
        Some("operation:op-1")
    );
    assert_eq!(envelope.identity.backend_id, "backend:local-harness");
    assert_eq!(
        recover_open_execs(&store).expect("second pass"),
        Vec::<String>::new(),
        "recovery is idempotent"
    );
    drop(store);
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn an_orphan_consumed_on_a_fork_child_does_not_resurrect_across_prune_reopen_and_refork() {
    let root = temp_root("orphan-consume-refork");
    let workspace = root.join("workspace");
    let policy = pet_store::RetentionPolicy::from_limits(1, 60).with_rows_per_pass(100);
    let options = || {
        let mut options = StoreOptions::new(root.join("store"), "profile:bg", "instance:bg", 1);
        options.retention = Some(policy);
        options
    };
    let store = Store::open(options()).expect("store opens");
    let parent = Identity::new(
        "profile:bg",
        "instance:bg",
        1,
        "backend:local-harness",
        "session:bg",
        "branch:main",
    )
    .with_turn("turn:parent");
    let journal = StoreBackgroundJournal::new(store.clone());
    let revision = journal
        .started(&ExecStartRecord {
            identity: parent.clone(),
            task_id: "bg-orphan".to_string(),
            program: "worker".to_string(),
            args: Vec::new(),
            cwd: workspace.display().to_string(),
        })
        .expect("start fact")
        .revision;
    let anchor = seed_user_event(&store, &parent, "branch:main", "fork-anchor", "fork anchor");
    store
        .record_branch_fork(BranchForkRequest::recall(
            &parent.clone().with_turn("turn:fork-anchor"),
            "event:orphan-fork",
            "branch:child",
            "turn:fork-anchor",
            &anchor.event_id,
        ))
        .expect("fork recorded");
    let mut child = parent.clone().with_turn("turn:child");
    child.branch_id = "branch:child".to_string();
    aged_branch_event(
        &store,
        &child,
        "event:child-consumed-orphan",
        json!({
            "kind": "async_consumed",
            "requestId": "request:child-1",
            "receipt": "exec:bg-orphan@1",
        }),
    );
    aged_branch_event(
        &store,
        &child,
        "event:child-accepted-orphan",
        json!({
            "kind": "background_accepted",
            "taskId": "bg-orphan",
            "revision": revision,
        }),
    );
    for _ in 0..20 {
        let outcome = store.prune().expect("prune");
        if !outcome.pending {
            break;
        }
    }
    let lane_kinds = [
        "background_started",
        "background_ended",
        "background_accepted",
        "async_consumed",
    ];
    let lane = store
        .branch_lane_events_in_lineage("session:bg", "branch:child", &lane_kinds)
        .expect("child lane");
    for event_id in ["event:child-consumed-orphan", "event:child-accepted-orphan"] {
        assert!(
            lane.iter().any(|event| event.event_id == event_id),
            "the child's consumption marker must survive retention: {event_id} {:?}",
            lane.iter().map(|event| &event.event_id).collect::<Vec<_>>()
        );
    }
    drop(journal);
    drop(store);

    let store = Store::open(options()).expect("store reopens");
    assert_eq!(store.instance_epoch(), 2);
    let state = read_exec_branch(&store, "session:bg", "branch:child").expect("child state");
    assert!(state.running.is_empty(), "{:?}", state.running);
    assert_eq!(state.facts.len(), 1, "{:?}", state.facts);
    assert!(state.facts[0].orphaned);
    assert_eq!(state.facts[0].status, "unknown");
    assert!(state.facts[0].accepted, "the acceptance marker survived");
    assert!(
        state.consumed.contains("exec:bg-orphan@1"),
        "the replayable consumption receipt survived: {:?}",
        state.consumed
    );

    let background = Arc::new(BackgroundProcesses::new());
    background.set_output_blob(Arc::new(StoreOutputBlob(store.clone())));
    background.set_journal(Arc::new(StoreBackgroundJournal::new(store.clone())));
    let tasks = TaskService::new(
        TaskConfig::new(1),
        Arc::new(NeverRunner),
        root.join("tasks"),
    )
    .with_store(store.clone());
    let inputs = AsyncInputs::new(store.clone(), tasks, background);
    let scope = |branch: &str, turn: &str| ChildTurnScope {
        session_id: "session:bg".to_string(),
        branch_id: branch.to_string(),
        turn_id: turn.to_string(),
    };
    assert!(
        ChildResultSource::adopted_for_turn(&inputs, &scope("branch:child", "turn:child"))
            .is_none(),
        "a consumed orphan must not be offered again"
    );

    let child_now = Identity {
        instance_id: format!("instance:{}", store.instance_epoch()),
        instance_epoch: store.instance_epoch(),
        ..child.clone()
    };
    let grand_anchor = seed_user_event(
        &store,
        &child_now,
        "branch:child",
        "grand-anchor",
        "grand anchor",
    );
    store
        .record_branch_fork(BranchForkRequest::recall(
            &child_now.clone().with_turn("turn:grand-anchor"),
            "event:grand-fork",
            "branch:grand",
            "turn:grand-anchor",
            &grand_anchor.event_id,
        ))
        .expect("second fork recorded");
    let grand_state =
        read_exec_branch(&store, "session:bg", "branch:grand").expect("grandchild state");
    assert!(
        grand_state.consumed.contains("exec:bg-orphan@1"),
        "the grandchild inherits the consumption fact: {:?}",
        grand_state.consumed
    );
    assert_eq!(grand_state.facts.len(), 1, "{:?}", grand_state.facts);
    assert!(grand_state.facts[0].accepted);
    assert!(
        ChildResultSource::adopted_for_turn(&inputs, &scope("branch:grand", "turn:grand"))
            .is_none(),
        "a fork of the consumed orphan must not resurrect it"
    );

    let parent_now = Identity {
        instance_id: format!("instance:{}", store.instance_epoch()),
        instance_epoch: store.instance_epoch(),
        ..parent.clone()
    };
    StoreBackgroundJournal::new(store.clone())
        .ended(&ExecEndedRecord {
            identity: parent_now.clone(),
            task_id: "bg-orphan".to_string(),
            revision,
            program: "worker".to_string(),
            status: "completed",
            exit_code: Some(0),
            stop_reason: None,
            stdout_ref: None,
            stderr_ref: None,
        })
        .expect("parent's real terminal");
    for _ in 0..20 {
        let outcome = store.prune().expect("prune after terminal");
        if !outcome.pending {
            break;
        }
    }
    let parent_state = read_exec_branch(&store, "session:bg", "branch:main").expect("parent state");
    assert_eq!(parent_state.facts.len(), 1, "{:?}", parent_state.facts);
    assert_eq!(parent_state.facts[0].status, "completed");
    assert!(!parent_state.facts[0].accepted);
    assert!(!parent_state.consumed.contains("exec:bg-orphan@1"));
    let parent_adoption =
        ChildResultSource::adopted_for_turn(&inputs, &scope("branch:main", "turn:parent"))
            .expect("the parent's own real terminal is delivered independently");
    assert!(
        parent_adoption.text.contains("bg-orphan"),
        "{}",
        parent_adoption.text
    );
    assert!(
        parent_adoption.text.contains("completed"),
        "{}",
        parent_adoption.text
    );
    assert!(
        ChildResultSource::adopted_for_turn(&inputs, &scope("branch:child", "turn:child"))
            .is_none(),
        "the child's consumed orphan stays consumed after the parent terminal"
    );
    assert!(
        ChildResultSource::adopted_for_turn(&inputs, &scope("branch:grand", "turn:grand"))
            .is_none(),
        "the grandchild's consumed orphan stays consumed after the parent terminal"
    );
    drop(inputs);
    drop(store);
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// Effective exec consumption projection: `async_consumed` and legacy
// `background_accepted` are separate raw events, but `exec.list` reports the
// effective consumption answer.
// ---------------------------------------------------------------------------

fn publish_branch_event(store: &Store, identity: &Identity, event_id: &str, payload: Value) {
    let written = store
        .append_events(vec![NewEvent::new(
            event_id,
            Category::Branch,
            identity,
            payload,
        )])
        .expect("append branch event");
    let last = written
        .iter()
        .map(|event| event.sequence)
        .max()
        .unwrap_or(0);
    store
        .publish_through(&identity.session_id, &identity.branch_id, last)
        .expect("publish branch event");
}

async fn exec_list_details(store: &Store, identity: &Identity, workspace: &Path) -> Value {
    let background = Arc::new(BackgroundProcesses::new());
    background.set_journal(Arc::new(StoreBackgroundJournal::new(store.clone())));
    let ctx = ToolContext {
        identity: identity.clone().with_operation("operation:exec-list"),
        workspace_root: workspace.to_path_buf(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    };
    list_background(&background, &ctx).await
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn exec_list_reports_consumed_terminal_when_legacy_acceptance_failed_and_after_restart() {
    let root = temp_root("exec-list-consumed");
    let workspace = root.join("workspace");
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::text("background terminal consumed"),
    ])));
    let mut config = HarnessConfig::new(root.join("store"), &workspace);
    config.profile_id = "profile:bg".to_string();
    let harness = Harness::open(config.clone())
        .expect("harness opens")
        .with_provider(provider);
    let identity = harness.instance_identity().with_turn("turn:consumed");
    let journal = StoreBackgroundJournal::new(harness.store().clone());
    let revision = journal
        .started(&ExecStartRecord {
            identity: identity.clone(),
            task_id: "bg-consumed".to_string(),
            program: "worker".to_string(),
            args: Vec::new(),
            cwd: workspace.display().to_string(),
        })
        .expect("start fact")
        .revision;
    journal
        .ended(&ExecEndedRecord {
            identity: identity.clone(),
            task_id: "bg-consumed".to_string(),
            revision,
            program: "worker".to_string(),
            status: "completed",
            exit_code: Some(0),
            stop_reason: None,
            stdout_ref: None,
            stderr_ref: None,
        })
        .expect("terminal fact");

    // The model reply and its `async_consumed` fact commit atomically; only the legacy
    // `background_accepted` index write is refused.
    let raw = rusqlite::Connection::open(pet_store::schema::db_path(harness.store().root()))
        .expect("raw connection");
    raw.execute_batch(
        "CREATE TRIGGER refuse_bg_accepted BEFORE INSERT ON events \
         WHEN json_extract(NEW.envelope, '$.payload.kind') = 'background_accepted' \
         BEGIN SELECT RAISE(ABORT, 'legacy acceptance refused for this test'); END;",
    )
    .expect("legacy acceptance refusal trigger");

    harness
        .run_once(
            identity.clone(),
            "submission:consumed",
            &json!({"text": "go"}),
            TurnControl::headless(CancelToken::new()),
        )
        .await
        .expect("the turn commits its reply and consumption fact");

    let events = branch_events(harness.store(), &identity.session_id, &identity.branch_id);
    let consumed_count = events
        .iter()
        .filter(|(kind, payload)| {
            kind == "async_consumed" && payload["receipt"] == json!("exec:bg-consumed@1")
        })
        .count();
    assert_eq!(
        consumed_count, 1,
        "the consumption fact is durable: {events:?}"
    );
    assert_eq!(
        events
            .iter()
            .filter(|(kind, _)| kind == "background_accepted")
            .count(),
        0,
        "the legacy acceptance write was refused: {events:?}"
    );

    let state = read_exec_branch(harness.store(), &identity.session_id, &identity.branch_id)
        .expect("branch state");
    let fact = state
        .facts
        .iter()
        .find(|fact| fact.task_id == "bg-consumed")
        .expect("terminal fact");
    assert!(
        !fact.accepted,
        "the raw legacy acceptance flag stays false: {fact:?}"
    );
    assert!(
        state.consumed.contains("exec:bg-consumed@1"),
        "the replayable consumption fact is preserved: {:?}",
        state.consumed
    );
    assert!(
        pet_harness::background_journal::exec_fact_consumed(fact, &state.consumed),
        "effective consumption includes async_consumed"
    );

    let listed_details = exec_list_details(
        harness.store(),
        &identity.clone().with_turn("turn:list"),
        &workspace,
    )
    .await;
    let entry = listed(&listed_details, "processes", "bg-consumed")
        .unwrap_or_else(|| panic!("the terminal is listed: {listed_details}"));
    assert_eq!(entry["source"], json!("history"), "{listed_details}");
    assert_eq!(entry["state"], json!("completed"), "{listed_details}");
    assert_eq!(
        entry["accepted"],
        json!(true),
        "exec.list must report a consumed receipt even when the legacy acceptance failed: \
         {listed_details}"
    );

    raw.execute_batch("DROP TRIGGER refuse_bg_accepted;")
        .expect("drop refusal trigger");
    drop(raw);
    drop(journal);
    drop(harness);

    // A fresh process reads the same effective consumption from the branch log.
    let restarted = Harness::open(config).expect("harness reopens");
    let restarted_identity = restarted.instance_identity().with_turn("turn:restarted");
    let state = read_exec_branch(
        restarted.store(),
        &restarted_identity.session_id,
        &restarted_identity.branch_id,
    )
    .expect("restarted branch state");
    let fact = state
        .facts
        .iter()
        .find(|fact| fact.task_id == "bg-consumed")
        .expect("terminal fact after restart");
    assert!(
        !fact.accepted,
        "restart does not invent a legacy acceptance"
    );
    assert!(state.consumed.contains("exec:bg-consumed@1"));
    let restarted_list =
        exec_list_details(restarted.store(), &restarted_identity, &workspace).await;
    let entry = listed(&restarted_list, "processes", "bg-consumed")
        .unwrap_or_else(|| panic!("the terminal is listed after restart: {restarted_list}"));
    assert_eq!(
        entry["accepted"],
        json!(true),
        "exec.list keeps the effective consumption projection after restart: {restarted_list}"
    );

    let tasks = TaskService::new(
        TaskConfig::new(1),
        Arc::new(NeverRunner),
        root.join("tasks"),
    )
    .with_store(restarted.store().clone());
    let restarted_background = Arc::new(BackgroundProcesses::new());
    restarted_background.set_journal(Arc::new(StoreBackgroundJournal::new(
        restarted.store().clone(),
    )));
    let inputs = AsyncInputs::new(restarted.store().clone(), tasks, restarted_background);
    let scope = ChildTurnScope {
        session_id: restarted_identity.session_id.clone(),
        branch_id: restarted_identity.branch_id.clone(),
        turn_id: "turn:restarted".to_string(),
    };
    assert!(
        ChildResultSource::adopted_for_turn(&inputs, &scope).is_none(),
        "a consumed terminal is not offered again after restart"
    );
    drop(inputs);
    drop(restarted);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn fork_inherits_exec_consumption_in_exec_list_and_keeps_post_cut_consumption_local() {
    let fixture = Fixture::new("exec-list-fork-consumed");
    let main = "branch:main";
    let child = "branch:child";
    let journal = fixture.journal();
    let main_identity = fixture.identity.clone().with_turn("turn:t1");
    for task_id in ["bg-inherited", "bg-post-cut"] {
        let revision = journal
            .started(&ExecStartRecord {
                identity: main_identity.clone(),
                task_id: task_id.to_string(),
                program: "worker".to_string(),
                args: Vec::new(),
                cwd: fixture.workspace.display().to_string(),
            })
            .expect("start fact")
            .revision;
        journal
            .ended(&ExecEndedRecord {
                identity: main_identity.clone(),
                task_id: task_id.to_string(),
                revision,
                program: "worker".to_string(),
                status: "completed",
                exit_code: Some(0),
                stop_reason: None,
                stdout_ref: None,
                stderr_ref: None,
            })
            .expect("terminal fact");
    }
    publish_branch_event(
        &fixture.store,
        &main_identity,
        "event:consumed-inherited",
        json!({
            "kind": "async_consumed",
            "requestId": "request:parent-before-cut",
            "receipt": "exec:bg-inherited@1",
        }),
    );
    let anchor = seed_user_event(
        &fixture.store,
        &main_identity,
        main,
        "fork-cut",
        "cut after the inherited consumption",
    );
    fixture
        .store
        .record_branch_fork(BranchForkRequest::recall(
            &main_identity.clone().with_turn("turn:fork-cut"),
            "event:exec-list-fork",
            child,
            "turn:fork-cut",
            &anchor.event_id,
        ))
        .expect("fork recorded");
    // Consumption of the second terminal happens on the parent after the cut and must not
    // leak into the child branch.
    publish_branch_event(
        &fixture.store,
        &main_identity,
        "event:consumed-post-cut",
        json!({
            "kind": "async_consumed",
            "requestId": "request:parent-after-cut",
            "receipt": "exec:bg-post-cut@1",
        }),
    );

    let background = fixture.background();
    let parent_details = list_background(&background, &fixture.tool_context(main)).await;
    for task_id in ["bg-inherited", "bg-post-cut"] {
        let entry = listed(&parent_details, "processes", task_id)
            .unwrap_or_else(|| panic!("{task_id} is listed on the parent: {parent_details}"));
        assert_eq!(entry["accepted"], json!(true), "{parent_details}");
    }

    let child_ctx = scoped_context(&fixture, "session:bg", child, "turn:t3");
    let child_details = list_background(&background, &child_ctx).await;
    let inherited = listed(&child_details, "processes", "bg-inherited")
        .unwrap_or_else(|| panic!("the inherited terminal is listed: {child_details}"));
    assert_eq!(inherited["source"], json!("history"), "{child_details}");
    assert_eq!(inherited["state"], json!("completed"), "{child_details}");
    assert_eq!(
        inherited["accepted"],
        json!(true),
        "the child branch inherits its parent's pre-cut consumption: {child_details}"
    );
    let post_cut = listed(&child_details, "processes", "bg-post-cut")
        .unwrap_or_else(|| panic!("the inherited post-cut terminal is listed: {child_details}"));
    assert_eq!(post_cut["source"], json!("history"), "{child_details}");
    assert_eq!(post_cut["state"], json!("completed"), "{child_details}");
    assert_eq!(
        post_cut["accepted"],
        json!(false),
        "consumption recorded after the fork cut stays on the parent: {child_details}"
    );

    let state = read_exec_branch(&fixture.store, "session:bg", child).expect("child state");
    let inherited_fact = state
        .facts
        .iter()
        .find(|fact| fact.task_id == "bg-inherited")
        .expect("inherited fact");
    assert!(
        !inherited_fact.accepted,
        "no legacy acceptance event exists for the inherited fact"
    );
    assert!(
        state.consumed.contains("exec:bg-inherited@1"),
        "the inherited consumption fact is preserved: {:?}",
        state.consumed
    );
    let post_cut_fact = state
        .facts
        .iter()
        .find(|fact| fact.task_id == "bg-post-cut")
        .expect("post-cut fact");
    assert!(!post_cut_fact.accepted);
    assert!(
        !state.consumed.contains("exec:bg-post-cut@1"),
        "a post-cut consumption record is not inherited: {:?}",
        state.consumed
    );

    let (_tasks, inputs) = fixture.inputs(fixture.background());
    let adoption = ChildResultSource::adopted_for_turn(&*inputs, &fixture.scope(child))
        .expect("the post-cut terminal is still unconsumed on the child");
    assert!(
        !adoption.text.contains("bg-inherited"),
        "an inherited consumed terminal is not offered: {}",
        adoption.text
    );
    assert!(
        adoption.text.contains("bg-post-cut"),
        "an unconsumed inherited terminal is offered: {}",
        adoption.text
    );
    assert_eq!(adoption.refs, vec!["exec:bg-post-cut@1".to_string()]);

    // A fresh registry over the same store reads the same effective consumption.
    let restarted = list_background(&fixture.background(), &child_ctx).await;
    assert_eq!(
        listed(&restarted, "processes", "bg-inherited").expect("inherited fact")["accepted"],
        json!(true),
        "{restarted}"
    );
    assert_eq!(
        listed(&restarted, "processes", "bg-post-cut").expect("post-cut fact")["accepted"],
        json!(false),
        "{restarted}"
    );
    fixture.cleanup();
}
