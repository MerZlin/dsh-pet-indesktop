//! Main-loop / background-journal publication ordering, live fanout and projection cost.
//!
//! The journal and the turn loop share one branch event log. These regressions pin:
//! * a journal publish that arrives while the loop holds the publication gate waits for the
//!   loop's append/publish pair, then fans out after it without stealing or duplicating events;
//! * every published branch fact is fanned out exactly once, in sequence order;
//! * the harness-wired journal fans its own events out live;
//! * reading the exec/task projection over a long history does not decode the whole
//!   history on every request/poll, and still observes new background facts.

use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use pet_harness::async_inputs::AsyncInputs;
use pet_harness::background_journal::{read_exec_branch, StoreBackgroundJournal};
use pet_harness::output_blob::StoreOutputBlob;
use pet_harness::tasks::{ChildRunContext, ChildRunOutcome, ChildRunner, TaskConfig, TaskService};
use pet_harness::{Harness, HarnessConfig};
use pet_kernel::event::{Category, EventEnvelope};
use pet_kernel::failpoint;
use pet_kernel::ports::{BoxFut, ChildResultSource, ChildTurnScope, Tool, ToolContext};
use pet_kernel::{CancelToken, Identity};
use pet_loop::{DisplaySink, DisplayUpdate, RefusingBroker, SharedSteering, TurnControl};
use pet_providers::{Script, ScriptedProvider, ScriptedTurn};
use pet_rpc::{ApprovalFanoutReply, ApprovalFanoutRequest, DisplayFanout, Fanout};
use pet_store::{NewEvent, Store, StoreOptions, TaskResultRow};
use pet_tools::background::{
    BackgroundJournal, BackgroundProcesses, ExecEndedRecord, ExecStart, ExecStartRecord,
};

struct NeverRunner;

impl ChildRunner for NeverRunner {
    fn run(&self, _ctx: ChildRunContext, _cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        Box::pin(async { ChildRunOutcome::failed("this fixture spawns no child") })
    }
}

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-bg-publish-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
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

fn identity(session: &str, branch: &str, turn: &str) -> Identity {
    Identity::new(
        "profile:bg-publish",
        "instance:bg-publish",
        1,
        "backend:local-harness",
        session,
        branch,
    )
    .with_turn(turn)
}

fn tool_context(identity: &Identity, workspace: &std::path::Path) -> ToolContext {
    ToolContext {
        identity: identity.clone().with_operation("operation:bg-publish"),
        workspace_root: workspace.to_path_buf(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    }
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

struct RecordingDisplay {
    events: Arc<Mutex<Vec<EventEnvelope>>>,
}

impl DisplaySink for RecordingDisplay {
    fn display(&self, _update: DisplayUpdate<'_>) {}
    fn diagnostic(&self, _identity: &Identity, _kind: &str, _note: &str) {}
    fn durable(&self, event: &EventEnvelope) {
        self.events.lock().expect("recorded").push(event.clone());
    }
}

struct RecordingFanout {
    events: Arc<Mutex<Vec<EventEnvelope>>>,
}

impl Fanout for RecordingFanout {
    fn durable(&self, event: &EventEnvelope) {
        self.events.lock().expect("recorded").push(event.clone());
    }
    fn display(&self, _update: DisplayFanout) {}
    fn diagnostic(&self, _identity: &Identity, _kind: &str, _note: &str) {}
    fn request_approval<'a>(
        &'a self,
        _request: ApprovalFanoutRequest,
    ) -> BoxFut<'a, ApprovalFanoutReply> {
        Box::pin(async move { panic!("this probe never asks for approval") })
    }
}

async fn wait_until(mut done: impl FnMut() -> bool, label: &str) {
    let deadline = Instant::now() + Duration::from_secs(10);
    while Instant::now() < deadline {
        if done() {
            return;
        }
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    panic!("timed out waiting for {label}");
}

/// The loop appended its event and is paused before publishing while holding the branch gate.
/// A concurrent journal terminal cannot finish until that pair is released. The turn must still
/// succeed, and live consumers must see every event exactly once in log order.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn background_journal_waits_for_loop_publication_and_fans_out_in_order() {
    let root = temp_root("race");
    let workspace = root.join("workspace");
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::text("race answer"),
        ScriptedTurn::text("unused"),
    ])));
    let mut config = HarnessConfig::new(root.join("store"), &workspace);
    config.profile_id = "profile:bg-publish".to_string();
    let harness = Harness::open(config)
        .expect("harness opens")
        .with_provider(provider);
    let identity = harness.instance_identity().with_turn("turn:race");
    let session = identity.session_id.clone();
    let branch = identity.branch_id.clone();
    let recorded: Arc<Mutex<Vec<EventEnvelope>>> = Arc::new(Mutex::new(Vec::new()));
    harness.attach_fanout(Arc::new(RecordingFanout {
        events: Arc::clone(&recorded),
    }));
    let notifier_events = Arc::clone(&recorded);
    let notifier: Arc<dyn Fn(&EventEnvelope) + Send + Sync> = Arc::new(move |event| {
        notifier_events
            .lock()
            .expect("recorded")
            .push(event.clone());
    });
    let journal = Arc::new(StoreBackgroundJournal::with_notifier(
        harness.store().clone(),
        notifier,
    ));
    let revision = journal
        .started(&ExecStartRecord {
            identity: identity.clone(),
            task_id: "bg-race".to_string(),
            program: "worker".to_string(),
            args: Vec::new(),
            cwd: workspace.display().to_string(),
        })
        .expect("start fact")
        .revision;

    let seam = failpoint::arm(failpoint::EMIT_AFTER_APPEND);
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(RecordingDisplay {
            events: Arc::clone(&recorded),
        }),
        approvals: Arc::new(RefusingBroker),
        steering: Arc::new(SharedSteering::new()),
    };
    let harness_for_turn = harness.clone();
    let identity_for_turn = identity.clone();
    let turn = tokio::spawn(async move {
        harness_for_turn
            .run_once(
                identity_for_turn,
                "submission:race",
                &json!({"text": "go"}),
                control,
            )
            .await
    });
    assert!(
        seam.wait_hit(Duration::from_secs(10)),
        "the loop reached the append->publish window"
    );
    let journal_for_end = Arc::clone(&journal);
    let ended_identity = identity.clone();
    let (attempting_tx, attempting_rx) = std::sync::mpsc::channel();
    let (ended_tx, ended_rx) = std::sync::mpsc::channel();
    let ended_thread = std::thread::spawn(move || {
        attempting_tx.send(()).expect("journal attempt starts");
        let result = journal_for_end.ended(&ExecEndedRecord {
            identity: ended_identity,
            task_id: "bg-race".to_string(),
            revision,
            program: "worker".to_string(),
            status: "completed",
            exit_code: Some(0),
            stop_reason: None,
            stdout_ref: None,
            stderr_ref: None,
        });
        ended_tx.send(result).expect("journal result returns");
    });
    attempting_rx
        .recv_timeout(Duration::from_secs(10))
        .expect("journal thread reaches its publish attempt");
    assert!(
        ended_rx.recv_timeout(Duration::from_millis(100)).is_err(),
        "the journal terminal must wait for the loop's append/publish pair"
    );
    seam.release();
    let ended_result = ended_rx
        .recv_timeout(Duration::from_secs(20))
        .expect("journal terminal finishes after publication is released");
    ended_thread.join().expect("journal thread joins");
    let report = tokio::time::timeout(Duration::from_secs(20), turn)
        .await
        .expect("turn finishes in time")
        .expect("turn task joins")
        .expect("the turn still succeeds despite the journal publish interleaving");
    assert_eq!(report.answer, "race answer");
    ended_result.expect("journal terminal persists and publishes");

    let canonical = harness
        .store()
        .canonical_history(&session, &branch, 0)
        .expect("canonical history")
        .events;
    let recorded_events = recorded.lock().expect("recorded").clone();
    let recorded_ids: Vec<String> = recorded_events
        .iter()
        .map(|event| event.event_id.clone())
        .collect();
    let canonical_ids: Vec<String> = canonical
        .iter()
        .map(|event| event.event_id.clone())
        .collect();
    assert!(
        recorded_ids.len() <= canonical_ids.len(),
        "live events cannot exceed the log"
    );
    assert_eq!(
        recorded_ids,
        canonical_ids[canonical_ids.len() - recorded_ids.len()..].to_vec(),
        "live fanout must match replay order exactly"
    );
    let mut unique = recorded_ids.clone();
    unique.sort();
    unique.dedup();
    assert_eq!(
        unique.len(),
        recorded_ids.len(),
        "every event is notified exactly once: {recorded_ids:?}"
    );
    let ended_count = recorded_events
        .iter()
        .filter(|event| {
            event.category == Category::Branch
                && event.payload["kind"] == json!("background_ended")
                && event.payload["taskId"] == json!("bg-race")
        })
        .count();
    assert_eq!(ended_count, 1, "the terminal is notified once");
    let _ = workspace;
    let _ = std::fs::remove_dir_all(&root);
}

/// The harness-wired journal (the one `exec.start` uses) fans its own events out live once.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn harness_background_journal_fans_started_and_ended_out_once() {
    let root = temp_root("fanout");
    let workspace = root.join("workspace");
    let harness =
        Harness::open(HarnessConfig::new(root.join("store"), &workspace)).expect("harness opens");
    let recorded: Arc<Mutex<Vec<EventEnvelope>>> = Arc::new(Mutex::new(Vec::new()));
    harness.attach_fanout(Arc::new(RecordingFanout {
        events: Arc::clone(&recorded),
    }));
    let identity = harness.instance_identity().with_turn("turn:bg-fanout");
    let background = harness.background();
    let start = ExecStart::new(Arc::clone(&background));
    let ctx = tool_context(&identity, &workspace);
    let (program, args) = quick_program();
    let prepared = start
        .prepare(&json!({"program": program, "args": args}), &ctx)
        .expect("exec.start prepares");
    let execution = start.execute(&prepared, ctx, CancelToken::new()).await;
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
            recorded.lock().expect("recorded").iter().any(|event| {
                event.category == Category::Branch
                    && event.payload["kind"] == json!("background_ended")
                    && event.payload["taskId"] == json!(task_id)
            })
        },
        "background_ended fanout",
    )
    .await;
    let events = recorded.lock().expect("recorded").clone();
    let branch_events: Vec<&EventEnvelope> = events
        .iter()
        .filter(|event| {
            event.identity.session_id == identity.session_id
                && event.identity.branch_id == identity.branch_id
                && event.category == Category::Branch
                && matches!(
                    event.payload["kind"].as_str(),
                    Some("background_started" | "background_ended")
                )
        })
        .collect();
    assert_eq!(
        branch_events.len(),
        2,
        "started and ended are each notified once: {branch_events:#?}"
    );
    assert_eq!(
        branch_events[0].payload["kind"],
        json!("background_started")
    );
    assert_eq!(branch_events[1].payload["kind"], json!("background_ended"));
    assert!(
        branch_events[0].sequence < branch_events[1].sequence,
        "notifications follow sequence order"
    );
    let canonical = harness
        .store()
        .canonical_history(&identity.session_id, &identity.branch_id, 0)
        .expect("canonical history");
    let expected: Vec<String> = canonical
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
    let got: Vec<String> = branch_events
        .iter()
        .map(|event| event.event_id.clone())
        .collect();
    assert_eq!(got, expected, "live order equals replay order");
    let _ = std::fs::remove_dir_all(&root);
}

/// Repeated projection reads over a long history do not decode the whole history, and a
/// new background fact still appears after the cache was warm.
#[test]
fn long_history_projection_is_narrow_and_observes_new_background_facts() {
    let root = temp_root("long-history");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:bg-publish",
        "instance:bg-publish",
        1,
    ))
    .expect("store opens");
    let identity = identity("session:perf", "branch:main", "turn:perf");
    let mut seed = Vec::with_capacity(4000);
    for index in 0..4000 {
        seed.push(NewEvent::new(
            format!("event:seed-{index}"),
            Category::ModelMessage,
            &identity,
            answer_payload(&format!("seed-{index}"), "history line"),
        ));
    }
    let written = store.append_events(seed).expect("seed events");
    let last = written
        .iter()
        .map(|event| event.sequence)
        .max()
        .unwrap_or(0);
    store
        .publish_through(&identity.session_id, &identity.branch_id, last)
        .expect("seed publish");

    let tasks = TaskService::new(
        TaskConfig::new(1),
        Arc::new(NeverRunner),
        root.join("tasks"),
    )
    .with_store(store.clone());
    let background = Arc::new(BackgroundProcesses::new());
    background.set_output_blob(Arc::new(StoreOutputBlob(store.clone())));
    background.set_journal(Arc::new(StoreBackgroundJournal::new(store.clone())));
    let inputs = Arc::new(AsyncInputs::new(
        store.clone(),
        Arc::clone(&tasks),
        Arc::clone(&background),
    ));
    let scope = ChildTurnScope {
        session_id: identity.session_id.clone(),
        branch_id: identity.branch_id.clone(),
        turn_id: "turn:perf".to_string(),
    };
    let started = Instant::now();
    for _ in 0..100 {
        assert!(
            ChildResultSource::adopted_for_turn(&*inputs, &scope).is_none(),
            "a branch with no completed exec facts projects nothing"
        );
    }
    let elapsed = started.elapsed();
    assert!(
        elapsed < Duration::from_millis(1200),
        "100 projection reads over a 4000-event history must stay cheap, took {elapsed:?}"
    );

    // A new background fact invalidates the cached projection and is delivered.
    let journal = StoreBackgroundJournal::new(store.clone());
    let revision = journal
        .started(&ExecStartRecord {
            identity: identity.clone(),
            task_id: "bg-new".to_string(),
            program: "worker".to_string(),
            args: Vec::new(),
            cwd: workspace.display().to_string(),
        })
        .expect("started")
        .revision;
    journal
        .ended(&ExecEndedRecord {
            identity: identity.clone(),
            task_id: "bg-new".to_string(),
            revision,
            program: "worker".to_string(),
            status: "completed",
            exit_code: Some(0),
            stop_reason: None,
            stdout_ref: None,
            stderr_ref: None,
        })
        .expect("ended");
    let adoption = ChildResultSource::adopted_for_turn(&*inputs, &scope)
        .expect("the new terminal appears after the cache watermark moves");
    assert!(adoption.text.contains("bg-new"), "{}", adoption.text);
    assert_eq!(adoption.refs, vec![format!("exec:bg-new@{revision}")]);
    let state =
        read_exec_branch(&store, &identity.session_id, &identity.branch_id).expect("exec state");
    assert!(state.running.is_empty());
    assert_eq!(state.facts.len(), 1);
    let _ = tasks;
    let _ = std::fs::remove_dir_all(&root);
}
/// Every row this journal step publishes is announced once, in log order — including a row
/// another producer made durable but left unpublished on the same branch.
///
/// A journal fact lives in the same log as everything else, and its publish step runs as a
/// watermark: publishing `background_ended` also publishes whatever was written before it.
/// Announcing only the journal's own id would leave the other producer's row visible in
/// replay and missing from the live stream.
#[test]
fn journal_announces_the_whole_publish_batch_in_order_and_never_twice() {
    let root = temp_root("batch");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:bg-publish",
        "instance:bg-publish",
        1,
    ))
    .expect("store opens");
    let identity = identity("session:batch", "branch:main", "turn:batch");

    let plain = StoreBackgroundJournal::new(store.clone());
    let revision = plain
        .started(&ExecStartRecord {
            identity: identity.clone(),
            task_id: "bg-batch".to_string(),
            program: "worker".to_string(),
            args: Vec::new(),
            cwd: root.join("workspace").display().to_string(),
        })
        .expect("start fact")
        .revision;
    let before = store
        .high_watermark(&identity.session_id, &identity.branch_id)
        .expect("watermark");

    // A fact another producer appended and did not publish. The journal's own publish is
    // what makes it visible, so the journal has to announce it too.
    let foreign_id = "event:foreign-task-fact";
    let written = store
        .append_events(vec![NewEvent::new(
            foreign_id,
            Category::Branch,
            &identity,
            json!({
                "kind": "task_guidance",
                "taskId": "bg-batch",
                "runGeneration": 1,
                "messageId": "guidance:bg-batch-1",
                "message": "durable guidance",
                "parentTurnId": "turn:batch",
                "sourceKind": "integration",
                "source": "coordinator",
            }),
        )])
        .expect("foreign row is durable");
    assert!(
        written[0].watermark.published_at.is_none(),
        "the fixture needs an unpublished row"
    );

    let notified: Arc<Mutex<Vec<EventEnvelope>>> = Arc::new(Mutex::new(Vec::new()));
    let recorded = Arc::clone(&notified);
    let notifier: Arc<dyn Fn(&EventEnvelope) + Send + Sync> = Arc::new(move |event| {
        recorded.lock().expect("recorded").push(event.clone());
    });
    let journal = StoreBackgroundJournal::with_notifier(store.clone(), notifier);
    let ended = |journal: &StoreBackgroundJournal| {
        journal.ended(&ExecEndedRecord {
            identity: identity.clone(),
            task_id: "bg-batch".to_string(),
            revision,
            program: "worker".to_string(),
            status: "completed",
            exit_code: Some(0),
            stop_reason: None,
            stdout_ref: None,
            stderr_ref: None,
        })
    };
    let ended_id = ended(&journal).expect("terminal fact");

    let notified_ids: Vec<String> = notified
        .lock()
        .expect("recorded")
        .iter()
        .map(|event| event.event_id.clone())
        .collect();
    assert_eq!(
        notified_ids,
        vec![foreign_id.to_string(), ended_id.clone()],
        "the whole batch is announced, in log order"
    );
    let replay: Vec<String> = store
        .canonical_history(&identity.session_id, &identity.branch_id, 0)
        .expect("canonical history")
        .events
        .iter()
        .filter(|event| event.sequence > before)
        .map(|event| event.event_id.clone())
        .collect();
    assert_eq!(replay, notified_ids, "live order equals replay order");

    let repeat = ended(&journal).expect("a repeat answers");
    assert_eq!(repeat, ended_id, "a repeat answers with the row it wrote");
    assert_eq!(
        notified.lock().expect("recorded").len(),
        2,
        "a repeat is not announced a second time"
    );
    let terminals = store
        .read_events_of_category(Category::Branch)
        .expect("branch rows")
        .into_iter()
        .filter(|event| {
            event.payload["kind"] == json!("background_ended")
                && event.payload["taskId"] == json!("bg-batch")
        })
        .count();
    assert_eq!(terminals, 1, "a repeat does not append a second terminal");
    let _ = std::fs::remove_dir_all(&root);
}

/// A task message names the same branch, so it waits for the journal's append/publish/announce
/// step instead of slipping into it.
///
/// The journal's publish runs as a watermark: a writer that reached the log first would make the
/// journal's row visible and leave the journal's own publish with nothing to announce. Both
/// producers therefore take one gate for their append, publish and announcement. Here the
/// journal's announcement is held open, which is inside that one hold.
#[test]
fn a_task_message_waits_for_the_journals_append_publish_pair() {
    let root = temp_root("task-race");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:bg-publish",
        "instance:bg-publish",
        1,
    ))
    .expect("store opens");
    let identity = identity("session:task-race", "branch:main", "turn:task-race");
    let notified: Arc<Mutex<Vec<EventEnvelope>>> = Arc::new(Mutex::new(Vec::new()));
    let hit = Arc::new((Mutex::new(false), std::sync::Condvar::new()));
    let release = Arc::new((Mutex::new(false), std::sync::Condvar::new()));
    let notifier: Arc<dyn Fn(&EventEnvelope) + Send + Sync> = {
        let recorded = Arc::clone(&notified);
        let hit = Arc::clone(&hit);
        let release = Arc::clone(&release);
        Arc::new(move |event: &EventEnvelope| {
            recorded.lock().expect("recorded").push(event.clone());
            if event.payload["kind"] != json!("background_ended") {
                return;
            }
            *hit.0.lock().expect("hit lock") = true;
            hit.1.notify_all();
            let mut released = release.0.lock().expect("release lock");
            while !*released {
                released = release.1.wait(released).expect("release wait");
            }
        })
    };
    let journal = Arc::new(StoreBackgroundJournal::with_notifier(
        store.clone(),
        notifier,
    ));
    let revision = journal
        .started(&ExecStartRecord {
            identity: identity.clone(),
            task_id: "bg-task".to_string(),
            program: "worker".to_string(),
            args: Vec::new(),
            cwd: root.join("workspace").display().to_string(),
        })
        .expect("start fact")
        .revision;
    let before = store
        .high_watermark(&identity.session_id, &identity.branch_id)
        .expect("watermark");

    let ended = {
        let journal = Arc::clone(&journal);
        let identity = identity.clone();
        std::thread::spawn(move || {
            journal.ended(&ExecEndedRecord {
                identity,
                task_id: "bg-task".to_string(),
                revision,
                program: "worker".to_string(),
                status: "completed",
                exit_code: Some(0),
                stop_reason: None,
                stdout_ref: None,
                stderr_ref: None,
            })
        })
    };
    {
        let (flag, signal) = &*hit;
        let mut seen = flag.lock().expect("hit lock");
        let deadline = Instant::now() + Duration::from_secs(10);
        while !*seen {
            let Some(left) = deadline.checked_duration_since(Instant::now()) else {
                panic!("the journal announced its terminal while holding the gate");
            };
            let (next, _) = signal.wait_timeout(seen, left).expect("hit wait");
            seen = next;
        }
    }

    let message_notified = Arc::clone(&notified);
    let message_recorder: Arc<dyn Fn(&EventEnvelope) + Send + Sync> =
        Arc::new(move |event: &EventEnvelope| {
            message_notified
                .lock()
                .expect("recorded")
                .push(event.clone());
        });
    let messages =
        pet_harness::task_messages::TaskMessages::with_notifier(store.clone(), message_recorder);
    let (done_tx, done_rx) = std::sync::mpsc::channel();
    let writer_identity = identity.clone();
    let writer = std::thread::spawn(move || {
        let result = messages.guidance(&pet_harness::task_messages::GuidanceRecord {
            sender: writer_identity.clone(),
            identity: writer_identity,
            task_id: "bg-task".to_string(),
            run_generation: 1,
            message: "durable guidance".to_string(),
            parent_turn_id: "turn:task-race".to_string(),
            operation_id: Some("operation:guidance".to_string()),
        });
        done_tx.send(result).expect("result returns");
    });
    assert!(
        done_rx.recv_timeout(Duration::from_millis(150)).is_err(),
        "a task message must wait for the journal's append/publish pair"
    );
    *release.0.lock().expect("release lock") = true;
    release.1.notify_all();
    ended
        .join()
        .expect("journal thread joins")
        .expect("journal terminal persists and publishes");
    let guidance = done_rx
        .recv_timeout(Duration::from_secs(20))
        .expect("the task message finishes after the pair is released")
        .expect("the guidance is recorded");
    writer.join().expect("writer joins");
    assert!(guidance.receipt.starts_with("guidance:"));

    // The subscription point is `before`: the journal's start fact was announced before it, and
    // what this test compares is everything the live stream carried from there on.
    let notified_ids: Vec<String> = notified
        .lock()
        .expect("recorded")
        .iter()
        .filter(|event| event.sequence > before)
        .map(|event| event.event_id.clone())
        .collect();
    let replay: Vec<String> = store
        .canonical_history(&identity.session_id, &identity.branch_id, 0)
        .expect("canonical history")
        .events
        .iter()
        .filter(|event| event.sequence > before)
        .map(|event| event.event_id.clone())
        .collect();
    assert_eq!(
        replay, notified_ids,
        "every row after the subscription point is announced once, in log order"
    );
    let mut unique = notified_ids.clone();
    unique.sort();
    unique.dedup();
    assert_eq!(
        unique.len(),
        notified_ids.len(),
        "no row is announced twice"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// A large already-read conversation history plus one small new task input: the read counters
/// separate returned rows, materialised rows and coordinate queries, and none of them scales
/// with the 4000-event history.
#[test]
fn big_read_history_plus_one_small_input_counts_returned_materialized_and_coordinates() {
    let root = temp_root("big-history-counts");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:bg-publish",
        "instance:bg-publish",
        1,
    ))
    .expect("store opens");
    let identity = identity("session:counts", "branch:main", "turn:counts");
    let mut seed = Vec::with_capacity(4000);
    for index in 0..4000 {
        seed.push(NewEvent::new(
            format!("event:seed-{index}"),
            Category::ModelMessage,
            &identity,
            answer_payload(&format!("seed-{index}"), "history line"),
        ));
    }
    let written = store.append_events(seed).expect("seed events");
    let last = written
        .iter()
        .map(|event| event.sequence)
        .max()
        .unwrap_or(0);
    store
        .publish_through(&identity.session_id, &identity.branch_id, last)
        .expect("seed publish");
    store
        .record_turn_start(&identity, "turn:counts", None)
        .expect("turn recorded");

    // One small new input: a task result.
    store
        .task_record_result(TaskResultRow {
            task_id: "task:new".to_string(),
            parent_turn_id: "turn:counts".to_string(),
            result_revision: 1,
            kind: "committed".to_string(),
            summary: "one new result".to_string(),
            result_ref: "task-result://task:new/1".to_string(),
            artifact_refs: "[]".to_string(),
            verification_state: "verified".to_string(),
            base_digest: "blake3:base".to_string(),
            changed_paths: "[]".to_string(),
            requests_used: 1,
            recorded_at: "2026-12-21T00:01:00.000Z".to_string(),
            consumed_at: None,
            merge_committed_at: None,
            merge_claim_at: None,
        })
        .expect("result recorded");

    let tasks = TaskService::new(
        TaskConfig::new(1),
        Arc::new(NeverRunner),
        root.join("tasks"),
    )
    .with_store(store.clone());
    let background = Arc::new(BackgroundProcesses::new());
    background.set_output_blob(Arc::new(StoreOutputBlob(store.clone())));
    background.set_journal(Arc::new(StoreBackgroundJournal::new(store.clone())));
    let inputs = Arc::new(AsyncInputs::new(
        store.clone(),
        Arc::clone(&tasks),
        Arc::clone(&background),
    ));
    let scope = ChildTurnScope {
        session_id: identity.session_id.clone(),
        branch_id: identity.branch_id.clone(),
        turn_id: "turn:counts".to_string(),
    };
    store.reset_read_counts();
    let adoption = ChildResultSource::adopted_for_turn(&*inputs, &scope)
        .expect("the small new input is projected");
    assert!(
        adoption.text.contains("one new result"),
        "{}",
        adoption.text
    );
    assert_eq!(adoption.refs, vec!["task:new@1".to_string()]);
    let counts = store.read_counts();
    assert_eq!(
        counts.full_log_rows, 0,
        "a small new input must not decode the whole 4000-event history: {counts:?}"
    );
    assert!(
        counts.event_rows > 0 && counts.event_rows < 32,
        "only the lane records around the new input are decoded: {counts:?}"
    );
    assert_eq!(
        counts.task_rows_returned, 1,
        "exactly the one returned result row is counted as returned: {counts:?}"
    );
    assert_eq!(
        counts.task_rows, 1,
        "exactly one task result row is materialised: {counts:?}"
    );
    assert!(
        counts.coordinate_queries > 0 && counts.coordinate_queries < 64,
        "branch coordinate checks are counted separately from row decoding: {counts:?}"
    );
    let _ = workspace;
    let _ = std::fs::remove_dir_all(&root);
}
