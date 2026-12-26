//! L1: a service the user keeps running is no longer turn-owned work.
//!
//! FEIYU-T0-AGENT-DESIGN §16.6 L1. These tests are about the *lifecycle split*, not about the
//! page: an ordinary `exec.start` still belongs to the turn that started it, and a service the
//! user retained belongs to the session until the user stops it, the session ends or the product
//! exits. Everything they assert is either the tool's own answer or a fact the operating system
//! reports from outside this process (`tasklist`), because a supervisor that says "stopped" while
//! the process runs would be believed by both halves of the tool.
//!
//! Timing is never guessed: the race between a retain and the turn's own settlement is driven by
//! a `Barrier`, so the two decisions really are concurrent and the test can only pass if the
//! control lock made exactly one of them the winner.
#![cfg(windows)]

use std::collections::BTreeMap;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Barrier, Mutex};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use pet_kernel::event::{ErrorClass, Outcome};
use pet_kernel::ports::{Tool, ToolContext};
use pet_kernel::{CancelToken, Identity};

use pet_tools::background::{
    BackgroundProcesses, ControlRefusal, ExecList, ExecStart, ExecStop, OwnerScope, RetentionLog,
    RetentionRecord, BACKGROUND_LOG_CHUNK_BYTES,
};
use pet_tools::output_blob::OutputBlob;

/// A program that runs for about a minute without touching a file.
const SLOW_PROGRAM: &str = "ping";
const SLOW_ARGS: [&str; 3] = ["-n", "60", "127.0.0.1"];

// ---------------------------------------------------------------------------
// fixtures
// ---------------------------------------------------------------------------

/// One retain/stop record, as it reached the log.
#[derive(Clone, Debug)]
struct Recorded {
    record: RetentionRecord,
    event_id: String,
}

#[derive(Default)]
struct FakeLog {
    rows: Mutex<Vec<Recorded>>,
    fail: AtomicBool,
    next: AtomicU64,
}

impl FakeLog {
    fn rows(&self) -> Vec<Recorded> {
        lock(&self.rows).clone()
    }
}

impl RetentionLog for FakeLog {
    fn record(&self, record: &RetentionRecord) -> Result<String, String> {
        if self.fail.load(Ordering::SeqCst) {
            return Err("the log refused the write".to_string());
        }
        let event_id = format!(
            "event:fake-retention-{}",
            self.next.fetch_add(1, Ordering::SeqCst)
        );
        lock(&self.rows).push(Recorded {
            record: record.clone(),
            event_id: event_id.clone(),
        });
        Ok(event_id)
    }
}

fn lock<T>(cell: &Mutex<T>) -> std::sync::MutexGuard<'_, T> {
    cell.lock().unwrap_or_else(|error| error.into_inner())
}

/// An in-memory blob port: it stores every chunk and every complete stream, and it can be told
/// to refuse a particular chunk so "a missing chunk is visible" has something to observe.
#[derive(Default)]
struct FakeBlob {
    objects: Mutex<BTreeMap<String, Vec<u8>>>,
    next: AtomicU64,
    refuse_sequence: Mutex<Option<u64>>,
}

impl FakeBlob {
    fn refuse(&self, sequence: u64) {
        *lock(&self.refuse_sequence) = Some(sequence);
    }

    fn bytes(&self, digest: &str) -> Option<Vec<u8>> {
        lock(&self.objects).get(digest).cloned()
    }
}

impl OutputBlob for FakeBlob {
    fn write_stream(
        &self,
        _identity: &Identity,
        _stream: &str,
        reader: &mut dyn std::io::Read,
    ) -> Result<pet_kernel::BlobRef, String> {
        let mut bytes = Vec::new();
        let _ = reader.read_to_end(&mut bytes);
        Ok(self.put(&bytes))
    }

    fn write_chunk(
        &self,
        _identity: &Identity,
        _stream: &str,
        sequence: u64,
        _offset: u64,
        bytes: &[u8],
    ) -> Result<pet_kernel::BlobRef, String> {
        if *lock(&self.refuse_sequence) == Some(sequence) {
            return Err(format!("chunk {sequence} was refused by the store"));
        }
        Ok(self.put(bytes))
    }
}

impl FakeBlob {
    fn put(&self, bytes: &[u8]) -> pet_kernel::BlobRef {
        let digest = format!(
            "sha256:{:064x}",
            self.next.fetch_add(1, Ordering::SeqCst) + 1
        );
        lock(&self.objects).insert(digest.clone(), bytes.to_vec());
        pet_kernel::BlobRef {
            blob_id: format!("blob:{digest}"),
            digest,
            total_bytes: bytes.len() as u64,
            preview: None,
            durability: "fsynced".to_string(),
            reachable: true,
        }
    }
}

struct Fixture {
    root: std::path::PathBuf,
    workspace: std::path::PathBuf,
    processes: Arc<BackgroundProcesses>,
    log: Arc<FakeLog>,
}

impl Fixture {
    fn new(label: &str) -> Fixture {
        let root = std::env::temp_dir().join(format!(
            "pet-l1-bg-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        std::fs::write(workspace.join("inside.txt"), "INSIDE\n").expect("file");
        let processes = Arc::new(BackgroundProcesses::new());
        let log = Arc::new(FakeLog::default());
        processes.set_retention_log(Arc::clone(&log) as Arc<dyn RetentionLog>);
        Fixture {
            root,
            workspace,
            processes,
            log,
        }
    }

    fn ctx(&self, turn: &str) -> ToolContext {
        self.ctx_in("session:l1", turn)
    }

    fn ctx_in(&self, session: &str, turn: &str) -> ToolContext {
        ToolContext {
            identity: Identity::new(
                "profile:l1",
                "instance:l1",
                1,
                "backend:l1",
                session,
                "branch:l1",
            )
            .with_turn(turn)
            .with_operation("operation:l1"),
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

fn start_with(fixture: &Fixture, ctx: &ToolContext, extra: Value) -> Value {
    let mut arguments = json!({"program": SLOW_PROGRAM, "args": SLOW_ARGS});
    if let Some(extra) = extra.as_object() {
        for (key, value) in extra {
            arguments[key] = value.clone();
        }
    }
    let prepared = fixture
        .start()
        .prepare(&arguments, ctx)
        .expect("prepare start");
    let execution = runtime().block_on(fixture.start().execute(
        &prepared,
        ctx.clone(),
        CancelToken::new(),
    ));
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    execution.details.expect("details")
}

fn start_slow(fixture: &Fixture, turn: &str) -> Value {
    start_with(fixture, &fixture.ctx(turn), json!(null))
}

fn list_details(fixture: &Fixture, ctx: &ToolContext) -> Value {
    let prepared = fixture
        .list()
        .prepare(&json!({}), ctx)
        .expect("prepare list");
    let execution = runtime().block_on(fixture.list().execute(
        &prepared,
        ctx.clone(),
        CancelToken::new(),
    ));
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    execution.details.expect("details")
}

fn host_view(fixture: &Fixture, identity: &Identity) -> Value {
    fixture.processes.services(identity)
}

fn entry_of<'a>(details: &'a Value, task_id: &str) -> &'a Value {
    details["processes"]
        .as_array()
        .expect("processes")
        .iter()
        .find(|entry| entry["taskId"].as_str() == Some(task_id))
        .expect("the task id must be listed")
}

/// Whether the operating system still has this pid, asked from outside this process.
fn process_exists(pid: u64) -> bool {
    let output = std::process::Command::new("tasklist")
        .args(["/FI", &format!("PID eq {pid}"), "/NH", "/FO", "CSV"])
        .output()
        .expect("tasklist runs");
    String::from_utf8_lossy(&output.stdout).contains(&format!("\"{pid}\""))
}

fn wait_gone(pid: u64, within: Duration) -> bool {
    let deadline = Instant::now() + within;
    while Instant::now() < deadline {
        if !process_exists(pid) {
            return true;
        }
        std::thread::sleep(Duration::from_millis(50));
    }
    !process_exists(pid)
}

fn wait_state(fixture: &Fixture, ctx: &ToolContext, task_id: &str, state: &str) -> Value {
    let deadline = Instant::now() + Duration::from_secs(15);
    loop {
        let details = list_details(fixture, ctx);
        let entry = entry_of(&details, task_id).clone();
        if entry["state"].as_str() == Some(state) || Instant::now() >= deadline {
            return entry;
        }
        std::thread::sleep(Duration::from_millis(50));
    }
}

// ---------------------------------------------------------------------------
// 1. the ordinary path is unchanged
// ---------------------------------------------------------------------------

#[test]
fn a_plain_start_is_still_stopped_when_its_turn_ends() {
    let fixture = Fixture::new("plain");
    let ctx = fixture.ctx("turn:l1-a");
    let details = start_slow(&fixture, "turn:l1-a");
    let task_id = details["taskId"].as_str().expect("taskId").to_string();
    let pid = details["pid"].as_u64().expect("pid");
    assert!(process_exists(pid), "the process must be running first");
    assert_eq!(
        details["ownerScope"], "turn",
        "an ordinary start belongs to its turn: {details}"
    );
    assert_eq!(
        details["keepAlive"]["granted"],
        json!(false),
        "nothing was retained, so nothing was granted: {details}"
    );

    let pending = runtime().block_on(fixture.start().on_turn_end(&ctx.identity));
    assert!(pending.is_empty(), "{pending:?}");
    let entry = wait_state(&fixture, &ctx, &task_id, "stopped");
    assert_eq!(entry["state"], "stopped", "{entry}");
    assert_eq!(entry["stopReason"], "its turn ended", "{entry}");
    assert!(
        wait_gone(pid, Duration::from_secs(10)),
        "pid {pid} outlived the turn that started it"
    );
}

// ---------------------------------------------------------------------------
// 2. the model can ask, not grant
// ---------------------------------------------------------------------------

#[test]
fn a_keep_alive_request_offers_a_choice_and_grants_nothing() {
    let fixture = Fixture::new("request");
    let ctx = fixture.ctx("turn:l1-b");
    let details = start_with(&fixture, &ctx, json!({"keepAlive": "request"}));
    let task_id = details["taskId"].as_str().expect("taskId").to_string();
    let pid = details["pid"].as_u64().expect("pid");

    assert_eq!(details["keepAlive"]["requested"], json!(true), "{details}");
    assert_eq!(details["keepAlive"]["granted"], json!(false), "{details}");
    assert_eq!(details["keepAlive"]["grantSource"], "none", "{details}");
    assert_eq!(details["ownerScope"], "turn", "{details}");
    assert_eq!(details["cancelArmed"], json!(true), "{details}");
    assert_eq!(details["revision"], json!(1), "{details}");
    let revision = details["revision"].as_u64().expect("revision");
    let identity = ctx.identity.clone();
    assert_eq!(
        fixture
            .processes
            .service(&task_id, &identity)
            .expect("read")["ownerScope"],
        "turn",
        "a request is not a grant, whatever the model wrote"
    );
    assert_eq!(revision, 1);

    // The request did not extend anything: the turn's end still stops it.
    let pending = runtime().block_on(fixture.start().on_turn_end(&ctx.identity));
    assert!(pending.is_empty(), "{pending:?}");
    assert!(
        wait_gone(pid, Duration::from_secs(10)),
        "a keep-alive request kept pid {pid} alive past its turn"
    );
}

#[test]
fn a_keep_alive_value_other_than_request_is_refused_rather_than_ignored() {
    let fixture = Fixture::new("bad-request");
    let ctx = fixture.ctx("turn:l1-c");
    for value in [json!("grant"), json!(true), json!(1)] {
        let error = fixture
            .start()
            .prepare(
                &json!({"program": SLOW_PROGRAM, "args": SLOW_ARGS, "keepAlive": value}),
                &ctx,
            )
            .expect_err("only `request` is a keep-alive value");
        assert_eq!(error.class, ErrorClass::InvalidInput, "{value}");
        assert!(
            error.message.contains("keepAlive"),
            "the refusal must name the option: {}",
            error.message
        );
    }
}

// ---------------------------------------------------------------------------
// 3. a retained service outlives its turn
// ---------------------------------------------------------------------------

#[test]
fn a_retained_service_survives_its_turn_and_later_views() {
    let fixture = Fixture::new("retain");
    let ctx = fixture.ctx("turn:l1-d");
    let details = start_slow(&fixture, "turn:l1-d");
    let task_id = details["taskId"].as_str().expect("taskId").to_string();
    let pid = details["pid"].as_u64().expect("pid");
    let identity = ctx.identity.clone();

    let retained = fixture
        .processes
        .retain(&task_id, &identity, Some(1))
        .expect("retain");
    assert_eq!(retained.scope, OwnerScope::Session);
    assert_eq!(retained.revision, 2);
    assert!(!retained.duplicate);
    assert!(
        retained.user_action_event.is_some(),
        "the receipt must reference the record of the user's act"
    );
    let rows = fixture.log.rows();
    assert_eq!(rows.len(), 1, "one decision, one durable record: {rows:?}");
    assert_eq!(rows[0].record.kind, "retain");
    assert_eq!(rows[0].record.scope, "session");
    assert_eq!(rows[0].record.revision, 2);
    assert_eq!(
        Some(rows[0].event_id.clone()),
        retained.user_action_event,
        "the receipt references the record that was written"
    );

    // The turn ends. Its own work is drained, and the retained service is not its work.
    let pending = runtime().block_on(fixture.start().on_turn_end(&ctx.identity));
    assert!(pending.is_empty(), "{pending:?}");
    assert!(
        process_exists(pid),
        "pid {pid} was stopped by the turn its owner no longer is"
    );

    // A later turn of the same session neither kills it nor loses sight of it.
    let later = fixture.ctx("turn:l1-d-later");
    let view = list_details(&fixture, &later);
    let entry = entry_of(&view, &task_id);
    assert_eq!(entry["state"], "running", "{entry}");
    assert_eq!(entry["ownerScope"], "session", "{entry}");
    assert_eq!(entry["keepAlive"]["granted"], json!(true), "{entry}");
    assert_eq!(entry["keepAlive"]["grantSource"], "user", "{entry}");
    assert_eq!(view["quiescent"], json!(false), "{view}");

    // Admitting a new process in that later turn still leaves it alone.
    let later_details = start_slow(&fixture, "turn:l1-d-later");
    assert_eq!(
        later_details["reclaimed"],
        json!([]),
        "a retained service is not 'left behind': {later_details}"
    );
    assert!(
        process_exists(pid),
        "pid {pid} was reclaimed by a later turn although the user kept it"
    );

    let stopped = fixture
        .processes
        .stop_task(&task_id, &identity, None, "the user stopped it")
        .expect("stop");
    assert_eq!(stopped.state, "stopped");
    assert!(wait_gone(pid, Duration::from_secs(10)));
}

// ---------------------------------------------------------------------------
// 4. exactly one of retain / turn-end decides
// ---------------------------------------------------------------------------

/// The turn's cancel token is the one signal that reaches a process whose tool call has long
/// returned. Retaining is what takes that signal away: the user said "keep it", so the turn it
/// happens to have been started in no longer kills it.
#[test]
fn a_retained_service_is_no_longer_stopped_by_its_turns_cancel() {
    let fixture = Fixture::new("cancel");
    let ctx = fixture.ctx("turn:l1-cancel");
    let cancel = CancelToken::new();
    let prepared = fixture
        .start()
        .prepare(&json!({"program": SLOW_PROGRAM, "args": SLOW_ARGS}), &ctx)
        .expect("prepare");
    let execution = runtime().block_on(fixture.start().execute(
        &prepared,
        ctx.clone(),
        cancel.clone(),
    ));
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let details = execution.details.expect("details");
    let task_id = details["taskId"].as_str().expect("taskId").to_string();
    let pid = details["pid"].as_u64().expect("pid");

    fixture
        .processes
        .retain(&task_id, &ctx.identity, Some(1))
        .expect("retain");

    cancel.cancel("user_stop", "2026-11-18T00:00:00.000Z");
    // A barrier instead of a guess: the supervisor polls the token every 50 ms, and the proof
    // that it did not act is that the process is still there after several polls' worth of
    // decisions about it.
    let deadline = Instant::now() + Duration::from_secs(2);
    while Instant::now() < deadline {
        let entry = fixture
            .processes
            .service(&task_id, &ctx.identity)
            .expect("read");
        assert_eq!(
            entry["state"], "running",
            "a retained service was stopped by its turn's cancel: {entry}"
        );
        assert_eq!(entry["cancelArmed"], json!(false), "{entry}");
        std::thread::yield_now();
    }
    assert!(
        process_exists(pid),
        "pid {pid} did not survive the cancel of a turn it no longer belongs to"
    );
    let _ = fixture
        .processes
        .stop_task(&task_id, &ctx.identity, None, "test cleanup");
    assert!(wait_gone(pid, Duration::from_secs(10)));
}

#[test]
fn a_retain_and_the_turns_end_cannot_both_decide_one_process() {
    const ROUNDS: usize = 12;
    let fixture = Fixture::new("race");
    for round in 0..ROUNDS {
        let turn = format!("turn:l1-race-{round}");
        let ctx = fixture.ctx(&turn);
        let details = start_slow(&fixture, &turn);
        let task_id = details["taskId"].as_str().expect("taskId").to_string();
        let pid = details["pid"].as_u64().expect("pid");
        let identity = ctx.identity.clone();

        let barrier = Arc::new(Barrier::new(2));
        let retain_barrier = Arc::clone(&barrier);
        let processes = Arc::clone(&fixture.processes);
        let retain_id = identity.clone();
        let retain_task = task_id.clone();
        let retainer = std::thread::spawn(move || {
            retain_barrier.wait();
            processes.retain(&retain_task, &retain_id, Some(1))
        });
        let end_barrier = Arc::clone(&barrier);
        let end_tool = fixture.start();
        let end_identity = identity.clone();
        let ender = std::thread::spawn(move || {
            end_barrier.wait();
            runtime().block_on(end_tool.on_turn_end(&end_identity))
        });

        let retained = retainer.join().expect("retain thread");
        let pending = ender.join().expect("turn-end thread");
        assert!(pending.is_empty(), "{pending:?}");

        let entry = wait_state(&fixture, &ctx, &task_id, "running");
        let alive = process_exists(pid);
        match retained {
            Ok(answer) => {
                // The retain won: the service belongs to the session and is still running, and
                // the turn's own settlement did nothing to it.
                assert_eq!(answer.scope, OwnerScope::Session, "round {round}");
                assert_eq!(entry["state"], "running", "round {round}: {entry}");
                assert_eq!(entry["ownerScope"], "session", "round {round}: {entry}");
                assert!(alive, "round {round}: a retained process must be alive");
            }
            Err(ControlRefusal::NotRetainable { .. }) => {
                // The turn ended first: there was nothing left to retain, and the process is
                // gone. Refusing here is the honest half of the pair.
                let gone = wait_gone(pid, Duration::from_secs(10));
                assert!(
                    gone,
                    "round {round}: pid {pid} is neither retained nor gone"
                );
                assert_ne!(
                    entry["ownerScope"], "session",
                    "round {round}: a refused retain must not have retained anything"
                );
            }
            Err(other) => panic!("round {round}: unexpected refusal {other:?}"),
        }
        let _ = fixture
            .processes
            .stop_task(&task_id, &identity, None, "round cleanup");
        let _ = wait_gone(pid, Duration::from_secs(10));
    }
}

// ---------------------------------------------------------------------------
// 5. reading is not stopping
// ---------------------------------------------------------------------------

#[test]
fn a_later_view_stops_nothing_it_reads() {
    let fixture = Fixture::new("read-only");
    let earlier = fixture.ctx("turn:l1-e");
    let details = start_slow(&fixture, "turn:l1-e");
    let task_id = details["taskId"].as_str().expect("taskId").to_string();
    let pid = details["pid"].as_u64().expect("pid");

    let later = fixture.ctx("turn:l1-e-later");
    let view = list_details(&fixture, &later);
    let entry = entry_of(&view, &task_id);
    assert_eq!(
        entry["state"], "running",
        "a read must not stop what it reports: {entry}"
    );
    assert_eq!(entry["ownedByThisTurn"], json!(false), "{entry}");
    assert!(
        view.get("reclaimed").is_none(),
        "the list no longer has a reclamation side effect: {view}"
    );
    assert!(process_exists(pid), "pid {pid} was stopped by a read");
    // The same is true of the host's own list: reading is not deciding.
    let host = host_view(&fixture, &later.identity);
    assert_eq!(
        host["processes"].as_array().map(Vec::len),
        Some(1),
        "{host}"
    );
    assert!(process_exists(pid));

    let pending = runtime().block_on(fixture.start().on_turn_end(&earlier.identity));
    assert!(pending.is_empty(), "{pending:?}");
    assert!(wait_gone(pid, Duration::from_secs(10)));
}

// ---------------------------------------------------------------------------
// 6. another session cannot touch it
// ---------------------------------------------------------------------------

#[test]
fn another_session_cannot_keep_or_stop_this_service() {
    let fixture = Fixture::new("other-session");
    let ctx = fixture.ctx("turn:l1-f");
    let details = start_slow(&fixture, "turn:l1-f");
    let task_id = details["taskId"].as_str().expect("taskId").to_string();
    let pid = details["pid"].as_u64().expect("pid");
    let owner = ctx.identity.clone();

    let mut outsider = owner.clone();
    outsider.session_id = "session:l1-other".to_string();

    let refusal = fixture
        .processes
        .retain(&task_id, &outsider, None)
        .expect_err("another session cannot keep this running");
    assert!(
        matches!(refusal, ControlRefusal::NotOwner { .. }),
        "{refusal:?}"
    );
    let refusal = fixture
        .processes
        .stop_task(&task_id, &outsider, None, "not mine")
        .expect_err("another session cannot stop it");
    assert!(
        matches!(refusal, ControlRefusal::NotOwner { .. }),
        "{refusal:?}"
    );
    assert!(
        fixture.processes.service(&task_id, &outsider).is_err(),
        "another session cannot read it either"
    );
    let other_view = host_view(&fixture, &outsider);
    assert_eq!(
        other_view["processes"].as_array().map(Vec::len),
        Some(0),
        "another session's list must not name this service: {other_view}"
    );
    assert_eq!(other_view["quiescent"], json!(true), "{other_view}");
    assert!(
        process_exists(pid),
        "pid {pid} was affected by another session's view"
    );

    // A later turn of another session cannot reclaim it either.
    let other_turn = fixture.ctx_in("session:l1-other", "turn:l1-f-other");
    let details = start_with(&fixture, &other_turn, json!(null));
    assert_eq!(
        details["reclaimed"],
        json!([]),
        "another session must not reclaim this one's process: {details}"
    );
    assert!(process_exists(pid));

    // And the owner's own view still sees it as its own.
    let own = host_view(&fixture, &owner);
    assert_eq!(own["processes"].as_array().map(Vec::len), Some(1), "{own}");
    let _ = fixture
        .processes
        .stop_task(&task_id, &owner, None, "test cleanup");
    let _ = wait_gone(pid, Duration::from_secs(10));
}

// ---------------------------------------------------------------------------
// 7. stop is idempotent and names the revision it read
// ---------------------------------------------------------------------------

#[test]
fn stop_is_idempotent_and_checks_the_owner_revision() {
    let fixture = Fixture::new("revision");
    let ctx = fixture.ctx("turn:l1-g");
    let details = start_slow(&fixture, "turn:l1-g");
    let task_id = details["taskId"].as_str().expect("taskId").to_string();
    let identity = ctx.identity.clone();

    // A stale retain is refused rather than applied over the state the caller never saw.
    let stale = fixture
        .processes
        .retain(&task_id, &identity, Some(7))
        .expect_err("a revision nobody read is not a revision");
    match stale {
        ControlRefusal::RevisionConflict {
            expected, current, ..
        } => {
            assert_eq!(expected, 7);
            assert_eq!(current, 1);
        }
        other => panic!("{other:?}"),
    }

    let first = fixture
        .processes
        .retain(&task_id, &identity, Some(1))
        .expect("retain");
    assert_eq!(first.revision, 2);
    let again = fixture
        .processes
        .retain(&task_id, &identity, Some(2))
        .expect("a second retain is the same act");
    assert!(again.duplicate, "{again:?}");
    assert_eq!(again.revision, 2, "a repeat does not advance the revision");
    assert_eq!(
        fixture.log.rows().len(),
        1,
        "a repeat writes no second record"
    );

    let stopped = fixture
        .processes
        .stop_task(&task_id, &identity, Some(2), "the user stopped it")
        .expect("stop");
    assert_eq!(stopped.state, "stopped");
    assert_eq!(stopped.revision, 3);
    let stop_again = fixture
        .processes
        .stop_task(&task_id, &identity, Some(3), "the user stopped it")
        .expect("a second stop is the same act");
    assert!(stop_again.duplicate, "{stop_again:?}");
    assert_eq!(stop_again.revision, 3);
    let kinds: Vec<&'static str> = fixture
        .log
        .rows()
        .iter()
        .map(|row| row.record.kind)
        .collect();
    assert_eq!(kinds, vec!["retain", "stop"], "one record per decision");
    assert!(
        fixture.processes.retain(&task_id, &identity, None).is_err(),
        "a stopped process cannot be retained"
    );
}

#[test]
fn a_decision_that_cannot_be_recorded_is_not_reported_as_taken() {
    let fixture = Fixture::new("no-record");
    let ctx = fixture.ctx("turn:l1-h");
    let details = start_slow(&fixture, "turn:l1-h");
    let task_id = details["taskId"].as_str().expect("taskId").to_string();
    let pid = details["pid"].as_u64().expect("pid");
    let identity = ctx.identity.clone();

    fixture.log.fail.store(true, Ordering::SeqCst);
    let refusal = fixture
        .processes
        .retain(&task_id, &identity, Some(1))
        .expect_err("a retain nobody wrote down is not a retain");
    assert!(
        matches!(refusal, ControlRefusal::NotRecorded { .. }),
        "{refusal:?}"
    );
    let view = fixture
        .processes
        .service(&task_id, &identity)
        .expect("read");
    assert_eq!(
        view["ownerScope"], "turn",
        "the failed retain must not have granted anything: {view}"
    );
    assert_eq!(view["revision"], json!(1), "{view}");

    // The turn still holds it: the cancel token was re-armed, and the turn's end stops it.
    assert_eq!(view["cancelArmed"], json!(true), "{view}");
    let pending = runtime().block_on(fixture.start().on_turn_end(&ctx.identity));
    assert!(pending.is_empty(), "{pending:?}");
    assert!(
        wait_gone(pid, Duration::from_secs(10)),
        "pid {pid} survived because a failed retain disarmed its owner"
    );
}

// ---------------------------------------------------------------------------
// 8. quiescence is about the turn, never about the machine
// ---------------------------------------------------------------------------

#[test]
fn turn_quiescence_never_writes_a_running_service_off_as_stopped() {
    let fixture = Fixture::new("quiescence");
    let ctx = fixture.ctx("turn:l1-i");
    let details = start_slow(&fixture, "turn:l1-i");
    let task_id = details["taskId"].as_str().expect("taskId").to_string();
    let identity = ctx.identity.clone();
    fixture
        .processes
        .retain(&task_id, &identity, Some(1))
        .expect("retain");

    // The turn's own work is drained, and that is all the turn-end answer claims.
    let pending = runtime().block_on(fixture.start().on_turn_end(&ctx.identity));
    assert!(
        pending.is_empty(),
        "a retained service is not this turn's unfinished work: {pending:?}"
    );

    // The deployment says the opposite of "idle", with the count that proves it.
    let host = host_view(&fixture, &identity);
    assert_eq!(
        host["quiescent"],
        json!(false),
        "a running retained service is not quiescence: {host}"
    );
    assert_eq!(host["runningCount"], json!(1), "{host}");
    let entry = entry_of(&host, &task_id);
    assert_eq!(entry["state"], "running", "{entry}");
    assert_eq!(entry["ownerScope"], "session", "{entry}");

    let _ = fixture
        .processes
        .stop_task(&task_id, &identity, None, "test cleanup");
    let host = host_view(&fixture, &identity);
    assert_eq!(host["quiescent"], json!(true), "{host}");
    assert_eq!(host["runningCount"], json!(0), "{host}");
}

// ---------------------------------------------------------------------------
// 9. what a retain lifts, and what it does not
// ---------------------------------------------------------------------------

#[test]
fn a_retain_lifts_the_implicit_deadline_and_keeps_an_explicit_one() {
    let fixture = Fixture::new("deadline");

    // No explicit lifetime: no wall-clock timer is armed before or after the retain, and the
    // retain lifts the turn's cancel.
    let implicit = fixture.ctx("turn:l1-j");
    let details = start_slow(&fixture, "turn:l1-j");
    let implicit_id = details["taskId"].as_str().expect("taskId").to_string();
    assert_eq!(
        details["lifetimeEnforced"],
        json!(false),
        "no explicit lifetime arms no timer: {details}"
    );
    assert_eq!(details["deadlineScope"], "session_end", "{details}");
    let implicit_pid = details["pid"].as_u64().expect("pid");
    fixture
        .processes
        .retain(&implicit_id, &implicit.identity, None)
        .expect("retain");
    let entry = fixture
        .processes
        .service(&implicit_id, &implicit.identity)
        .expect("read");
    assert_eq!(entry["lifetimeEnforced"], json!(false), "{entry}");
    assert_eq!(entry["cancelArmed"], json!(false), "{entry}");
    assert_eq!(entry["deadlineAt"], Value::Null, "{entry}");
    assert_eq!(entry["deadlineScope"], "session_end", "{entry}");

    // Explicit: the caller named a deadline, so the retain leaves it in force and it is real.
    let explicit = fixture.ctx("turn:l1-j2");
    let details = start_with(&fixture, &explicit, json!({"lifetimeMs": 800}));
    let explicit_id = details["taskId"].as_str().expect("taskId").to_string();
    let explicit_pid = details["pid"].as_u64().expect("pid");
    assert_eq!(details["deadlineScope"], "explicit", "{details}");
    assert!(
        details["deadlineAt"].as_str().is_some(),
        "an explicit deadline is a timestamp a page can show: {details}"
    );
    fixture
        .processes
        .retain(&explicit_id, &explicit.identity, None)
        .expect("retain");
    let entry = fixture
        .processes
        .service(&explicit_id, &explicit.identity)
        .expect("read");
    assert_eq!(
        entry["lifetimeEnforced"],
        json!(true),
        "an explicit deadline is not the user's to lift by retaining: {entry}"
    );
    let stopped = wait_state(&fixture, &explicit, &explicit_id, "stopped");
    assert_eq!(stopped["state"], "stopped", "{stopped}");
    assert_eq!(
        stopped["stopReason"], "its 800 ms lifetime ran out",
        "{stopped}"
    );
    assert!(wait_gone(explicit_pid, Duration::from_secs(10)));

    let _ = fixture
        .processes
        .stop_task(&implicit_id, &implicit.identity, None, "test cleanup");
    assert!(wait_gone(implicit_pid, Duration::from_secs(10)));
}

// ---------------------------------------------------------------------------
// 10. the log is ordered chunks, and a hole in it is visible
// ---------------------------------------------------------------------------

#[test]
fn a_log_past_the_preview_pages_byte_for_byte_as_ordered_chunks() {
    let fixture = Fixture::new("chunks");
    let blobs = Arc::new(FakeBlob::default());
    fixture
        .processes
        .set_output_blob(Arc::clone(&blobs) as Arc<dyn OutputBlob>);

    // Past the 1 MiB preview, so "the preview is the log" would be a visible lie.
    let total = pet_tools::background::BACKGROUND_CAPTURE_BYTES + BACKGROUND_LOG_CHUNK_BYTES * 3;
    let expected: Vec<u8> = (0..total).map(|index| (index % 251) as u8).collect();
    std::fs::write(fixture.workspace.join("big.bin"), &expected).expect("fixture file");

    let ctx = fixture.ctx("turn:l1-k");
    let prepared = fixture
        .start()
        .prepare(
            &json!({"program": "cmd", "args": ["/c", "type", "big.bin"]}),
            &ctx,
        )
        .expect("prepare");
    let execution = runtime().block_on(fixture.start().execute(
        &prepared,
        ctx.clone(),
        CancelToken::new(),
    ));
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let task_id = execution.details.expect("details")["taskId"]
        .as_str()
        .expect("taskId")
        .to_string();

    let deadline = Instant::now() + Duration::from_secs(60);
    let entry = loop {
        let view = fixture
            .processes
            .service(&task_id, &ctx.identity)
            .expect("read");
        if view["stdout"]["complete"] == json!(true) {
            break view;
        }
        assert!(Instant::now() < deadline, "the log never completed: {view}");
        std::thread::yield_now();
    };

    let chunks = entry["stdout"]["chunks"].as_array().expect("chunks");
    assert!(
        chunks.len() >= 16,
        "a 1 MiB+ stream cannot be a handful of chunks: {}",
        chunks.len()
    );
    let mut offset = 0u64;
    let mut reassembled = Vec::new();
    for (index, chunk) in chunks.iter().enumerate() {
        assert_eq!(chunk["sequence"], json!(index as u64), "order: {chunk}");
        assert_eq!(chunk["offset"], json!(offset), "contiguity: {chunk}");
        assert_eq!(chunk["stream"], "stdout", "{chunk}");
        assert_eq!(chunk["error"], Value::Null, "{chunk}");
        let digest = chunk["blobRef"]["digest"].as_str().expect("digest");
        let bytes = blobs
            .bytes(digest)
            .expect("the chunk's bytes are in the store");
        assert_eq!(
            bytes.len() as u64,
            chunk["length"].as_u64().expect("length")
        );
        offset += bytes.len() as u64;
        reassembled.extend_from_slice(&bytes);
    }
    assert_eq!(
        reassembled, expected,
        "the chunks must reassemble the whole stream byte for byte"
    );
    assert_eq!(
        entry["stdout"]["logBytes"].as_u64(),
        Some(expected.len() as u64),
        "the log's own byte count covers the whole stream, not the preview: {}",
        entry["stdout"]["logBytes"]
    );
    assert_eq!(entry["stdout"]["missingChunks"], json!(0));

    // And the preview says, in the answer, that it is not the whole log.
    assert_eq!(
        entry["stdout"]["keptBytes"].as_u64(),
        Some(pet_tools::background::BACKGROUND_CAPTURE_BYTES as u64),
        "the preview is bounded"
    );
    assert!(
        entry["stdout"]["omittedBytes"].as_u64().unwrap_or(0) > 0,
        "the preview must count what it did not keep: {}",
        entry["stdout"]["omittedBytes"]
    );
}

#[test]
fn the_stop_tool_stops_a_retained_service_and_writes_the_record() {
    let fixture = Fixture::new("stop-tool");
    let ctx = fixture.ctx("turn:l1-m");
    let details = start_slow(&fixture, "turn:l1-m");
    let task_id = details["taskId"].as_str().expect("taskId").to_string();
    let pid = details["pid"].as_u64().expect("pid");
    fixture
        .processes
        .retain(&task_id, &ctx.identity, Some(1))
        .expect("retain");

    // Keeping it running never makes it unstoppable.
    let prepared = fixture
        .stop()
        .prepare(&json!({"taskId": task_id}), &ctx)
        .expect("prepare stop");
    let execution = runtime().block_on(fixture.stop().execute(
        &prepared,
        ctx.clone(),
        CancelToken::new(),
    ));
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let stopped = execution.details.expect("details");
    assert_eq!(stopped["state"], "stopped", "{stopped}");
    assert_eq!(stopped["ownerScope"], "session", "{stopped}");
    assert!(wait_gone(pid, Duration::from_secs(10)));

    let kinds: Vec<&'static str> = fixture
        .log
        .rows()
        .iter()
        .map(|row| row.record.kind)
        .collect();
    assert_eq!(
        kinds,
        vec!["retain", "stop"],
        "the stop tool writes the act it performed"
    );
    assert!(
        fixture.log.rows()[1].record.still_running,
        "the record says it was still running when the user stopped it"
    );

    // The page's own stop is the same act: the tool's stop already recorded it, so the port
    // answers with that decision instead of writing a second one.
    let duplicate = fixture
        .processes
        .stop_task(&task_id, &ctx.identity, None, "the page stopped it again")
        .expect("a repeated stop is the same act");
    assert!(duplicate.duplicate, "{duplicate:?}");
    assert_eq!(
        fixture.log.rows().len(),
        2,
        "no second stop record for the same act"
    );
}

#[test]
fn a_chunk_that_could_not_be_written_is_a_visible_hole() {
    let fixture = Fixture::new("hole");
    let blobs = Arc::new(FakeBlob::default());
    blobs.refuse(1);
    fixture
        .processes
        .set_output_blob(Arc::clone(&blobs) as Arc<dyn OutputBlob>);

    let expected: Vec<u8> = (0..BACKGROUND_LOG_CHUNK_BYTES * 2 + 128)
        .map(|index| (index % 97) as u8)
        .collect();
    std::fs::write(fixture.workspace.join("hole.bin"), &expected).expect("fixture file");

    let ctx = fixture.ctx("turn:l1-l");
    let prepared = fixture
        .start()
        .prepare(
            &json!({"program": "cmd", "args": ["/c", "type", "hole.bin"]}),
            &ctx,
        )
        .expect("prepare");
    let execution = runtime().block_on(fixture.start().execute(
        &prepared,
        ctx.clone(),
        CancelToken::new(),
    ));
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let task_id = execution.details.expect("details")["taskId"]
        .as_str()
        .expect("taskId")
        .to_string();

    let deadline = Instant::now() + Duration::from_secs(30);
    let entry = loop {
        let view = fixture
            .processes
            .service(&task_id, &ctx.identity)
            .expect("read");
        if view["stdout"]["complete"] == json!(true) {
            break view;
        }
        assert!(Instant::now() < deadline, "the log never completed: {view}");
        std::thread::yield_now();
    };
    let chunks = entry["stdout"]["chunks"].as_array().expect("chunks");
    let refused = chunks
        .iter()
        .find(|chunk| chunk["sequence"] == json!(1))
        .expect("the refused chunk keeps its place");
    assert_eq!(refused["blobRef"], Value::Null, "{refused}");
    assert!(
        refused["error"]
            .as_str()
            .unwrap_or_default()
            .contains("refused"),
        "the hole must say why: {refused}"
    );
    assert!(
        entry["stdout"]["missingChunks"].as_u64().unwrap_or(0) >= 1,
        "a hole in the log must be counted: {entry}"
    );
    assert_eq!(
        chunks
            .iter()
            .filter(|chunk| chunk["blobRef"].is_null())
            .count(),
        1,
        "only the refused chunk is missing: {chunks:?}"
    );
}

#[test]
fn stop_tool_and_control_api_share_the_record_refusal() {
    let fixture = Fixture::new("stop-record-refusal");
    let ctx = fixture.ctx("turn:l1-stop-refusal");
    let details = start_slow(&fixture, "turn:l1-stop-refusal");
    let task_id = details["taskId"].as_str().expect("taskId").to_string();
    let pid = details["pid"].as_u64().expect("pid");
    fixture.log.fail.store(true, Ordering::SeqCst);

    let refusal = fixture
        .processes
        .stop_task(&task_id, &ctx.identity, Some(1), "the page stopped it")
        .expect_err("a stop nobody recorded is not a stop");
    assert!(
        matches!(refusal, ControlRefusal::NotRecorded { .. }),
        "{refusal:?}"
    );
    assert!(
        process_exists(pid),
        "the refused control stop must not signal the process"
    );
    assert!(fixture.log.rows().is_empty());

    let prepared = fixture
        .stop()
        .prepare(&json!({"taskId": task_id}), &ctx)
        .expect("prepare stop");
    let execution = runtime().block_on(fixture.stop().execute(
        &prepared,
        ctx.clone(),
        CancelToken::new(),
    ));
    assert_ne!(
        execution.outcome,
        Outcome::Succeeded,
        "a stop whose record failed must not pretend success: {}",
        execution.summary
    );
    assert_eq!(
        execution.error_class,
        Some(ErrorClass::InternalError),
        "{}",
        execution.summary
    );
    let details = execution.details.expect("details");
    assert_eq!(details["reason"], json!("not_recorded"), "{details}");
    assert_eq!(details["partial"], json!(false), "{details}");
    assert!(
        process_exists(pid),
        "the refused model stop must not signal the process"
    );
    let view = fixture
        .processes
        .service(&task_id, &ctx.identity)
        .expect("the service is still registered");
    assert_eq!(view["state"], json!("running"), "{view}");
    assert_eq!(view["revision"], json!(1), "{view}");
    assert!(fixture.log.rows().is_empty(), "no record was written");

    fixture.log.fail.store(false, Ordering::SeqCst);
    let prepared = fixture
        .stop()
        .prepare(&json!({"taskId": task_id}), &ctx)
        .expect("prepare stop");
    let execution = runtime().block_on(fixture.stop().execute(
        &prepared,
        ctx.clone(),
        CancelToken::new(),
    ));
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let kinds: Vec<&'static str> = fixture
        .log
        .rows()
        .iter()
        .map(|row| row.record.kind)
        .collect();
    assert_eq!(kinds, vec!["stop"], "one decision, one record");
    assert!(
        wait_gone(pid, Duration::from_secs(10)),
        "pid {pid} survived the recorded stop"
    );
}

#[test]
fn a_stop_record_failure_over_a_stopped_process_is_an_explicit_partial_failure() {
    let fixture = Fixture::new("stop-record-partial");
    let ctx = fixture.ctx("turn:l1-stop-partial");
    let details = start_slow(&fixture, "turn:l1-stop-partial");
    let task_id = details["taskId"].as_str().expect("taskId").to_string();
    let pid = details["pid"].as_u64().expect("pid");
    let pending = runtime().block_on(fixture.start().on_turn_end(&ctx.identity));
    assert!(pending.is_empty(), "{pending:?}");
    assert!(wait_gone(pid, Duration::from_secs(10)));

    fixture.log.fail.store(true, Ordering::SeqCst);
    let prepared = fixture
        .stop()
        .prepare(&json!({"taskId": task_id}), &ctx)
        .expect("prepare stop");
    let execution = runtime().block_on(fixture.stop().execute(
        &prepared,
        ctx.clone(),
        CancelToken::new(),
    ));
    assert_eq!(execution.outcome, Outcome::Failed, "{}", execution.summary);
    assert_eq!(execution.error_class, Some(ErrorClass::InternalError));
    assert!(
        execution.side_effect_started,
        "the process is already stopped even though the record failed: {}",
        execution.summary
    );
    let details = execution.details.expect("details");
    assert_eq!(details["reason"], json!("not_recorded"), "{details}");
    assert_eq!(details["partial"], json!(true), "{details}");
    assert_eq!(details["applied"], json!(false), "{details}");
    assert!(fixture.log.rows().is_empty());
}
