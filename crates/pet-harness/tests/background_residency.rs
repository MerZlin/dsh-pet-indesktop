//! What a deployment keeps in memory after a long run of short work.
//!
//! A finished exec used to keep its entry for the life of the process — program, args, cwd, pid,
//! the bounded preview and the whole chunk index of both streams — and `exec.list` walked every
//! entry it held. None of that is the record: a finished run's details, exit status and log
//! references live in the branch facts, and its log is readable by offset from the reference
//! those facts carry. These regressions pin the split:
//!
//! * the resident table follows the work that is live plus a bounded window of recent
//!   completions, not the number of runs this deployment has ever executed;
//! * every finished run is still named by `exec.list`, from its durable fact, with its log
//!   reference and without a live view;
//! * a run's ordered chunks still page its bytes while it is recent, and its whole-stream
//!   reference still reads them after it left the window;
//! * a service the user retained is not "finished work" and is not collected by finishing work;
//! * the branch publication gate table follows the writers in flight, not the branches visited.

use std::path::PathBuf;
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use pet_harness::background_journal::{read_exec_branch, StoreBackgroundJournal};
use pet_harness::output_blob::StoreOutputBlob;
use pet_kernel::ports::{Tool, ToolContext};
use pet_kernel::{CancelToken, Identity};
use pet_store::{ReferencedBlob, Store, StoreOptions};
use pet_tools::background::{
    BackgroundProcesses, ControlRefusal, ExecList, ExecStart, ExecStop, BACKGROUND_LOG_CHUNK_BYTES,
    RECENT_COMPLETIONS_RETAINED,
};

const SESSION: &str = "session:bg-resident";

struct Fixture {
    root: PathBuf,
    workspace: PathBuf,
    store: Store,
    processes: Arc<BackgroundProcesses>,
}

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-bg-resident-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

impl Fixture {
    /// A deployment with a store behind it: the journal, the blob store and the registry the
    /// host wires together.
    fn journaled(label: &str) -> Fixture {
        let root = temp_root(label);
        let workspace = root.join("workspace");
        let store = Store::open(StoreOptions::new(
            root.join("store"),
            "profile:bg-resident",
            "instance:bg-resident",
            1,
        ))
        .expect("store opens");
        let fixture = Fixture {
            root,
            workspace,
            store,
            processes: Arc::new(BackgroundProcesses::new()),
        };
        fixture
            .processes
            .set_output_blob(Arc::new(StoreOutputBlob(fixture.store.clone())));
        fixture
            .processes
            .set_retention_log(Arc::new(pet_harness::StoreRetentionLog::new(
                fixture.store.clone(),
            )));
        fixture
            .processes
            .set_journal(Arc::new(StoreBackgroundJournal::new(fixture.store.clone())));
        fixture
    }

    /// A deployment without a durable projection: the registry's own table is all there is.
    fn memory_only(label: &str) -> Fixture {
        let root = temp_root(label);
        let workspace = root.join("workspace");
        let store = Store::open(StoreOptions::new(
            root.join("store"),
            "profile:bg-resident",
            "instance:bg-resident",
            1,
        ))
        .expect("store opens");
        let fixture = Fixture {
            root,
            workspace,
            store,
            processes: Arc::new(BackgroundProcesses::new()),
        };
        fixture
            .processes
            .set_output_blob(Arc::new(StoreOutputBlob(fixture.store.clone())));
        fixture
    }

    fn identity(&self, branch: &str, turn: &str) -> Identity {
        Identity::new(
            "profile:bg-resident",
            "instance:bg-resident",
            1,
            "backend:local-harness",
            SESSION,
            branch,
        )
        .with_turn(turn)
    }

    fn context(&self, branch: &str, turn: &str) -> ToolContext {
        ToolContext {
            identity: self.identity(branch, turn).with_operation(&format!(
                "operation:{}-{}",
                branch.replace(':', "-"),
                turn.replace(':', "-")
            )),
            workspace_root: self.workspace.clone(),
            permission_revision: 1,
            non_interactive: true,
            outside_workspace: false,
        }
    }

    fn cleanup(self) {
        drop(self.store);
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

/// A program that exits at once, so a "short exec" is one turn of work and nothing more.
fn short_program() -> (String, Vec<String>) {
    if cfg!(windows) {
        (
            "cmd".to_string(),
            vec!["/c".into(), "exit".into(), "0".into()],
        )
    } else {
        ("sh".to_string(), vec!["-c".into(), "exit 0".into()])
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
            vec!["-c".into(), "echo kept; sleep 60".into()],
        )
    }
}

async fn start(
    fixture: &Fixture,
    branch: &str,
    turn: &str,
    program: &str,
    args: &[String],
) -> Value {
    let tool = ExecStart::new(Arc::clone(&fixture.processes));
    let ctx = fixture.context(branch, turn);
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
    execution.details.expect("start details")
}

async fn start_short(fixture: &Fixture, branch: &str, turn: &str) -> String {
    let (program, args) = short_program();
    let details = start(fixture, branch, turn, &program, &args).await;
    details["taskId"].as_str().expect("taskId").to_string()
}

async fn list(fixture: &Fixture, branch: &str) -> Value {
    let tool = ExecList::new(Arc::clone(&fixture.processes));
    let ctx = fixture.context(branch, "turn:reader");
    let prepared = tool.prepare(&json!({}), &ctx).expect("exec.list prepares");
    let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
    assert_eq!(
        execution.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "{}",
        execution.summary
    );
    execution.details.expect("list details")
}

fn row<'a>(details: &'a Value, section: &str, task_id: &str) -> Option<&'a Value> {
    details[section]
        .as_array()?
        .iter()
        .find(|row| row["taskId"].as_str() == Some(task_id))
}

/// Waits until the run's terminal fact is in the branch log: the point after which nothing about
/// it is owed.
async fn wait_terminal(fixture: &Fixture, branch: &str, task_id: &str) {
    let deadline = Instant::now() + Duration::from_secs(30);
    loop {
        let state = read_exec_branch(&fixture.store, SESSION, branch).expect("branch state");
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

/// Waits until the run's terminal fact carries its whole-stream log reference.
async fn wait_log_reference(fixture: &Fixture, branch: &str, task_id: &str) {
    let deadline = Instant::now() + Duration::from_secs(30);
    loop {
        let state = read_exec_branch(&fixture.store, SESSION, branch).expect("branch state");
        if state
            .facts
            .iter()
            .any(|fact| fact.task_id == task_id && fact.stdout_ref.is_some())
        {
            return;
        }
        assert!(
            Instant::now() < deadline,
            "{task_id} never recorded its stdout reference"
        );
        tokio::time::sleep(Duration::from_millis(5)).await;
    }
}

async fn wait_stopped(fixture: &Fixture, branch: &str, task_id: &str) -> Value {
    let deadline = Instant::now() + Duration::from_secs(30);
    loop {
        let view = fixture
            .processes
            .service(task_id, &fixture.identity(branch, "turn:reader"))
            .expect("the run is still registered");
        if view["state"] != json!("running") {
            return view;
        }
        assert!(Instant::now() < deadline, "{task_id} never stopped: {view}");
        tokio::time::sleep(Duration::from_millis(5)).await;
    }
}

/// Waits until both the process stopped and its stream readers reached EOF. The tail chunk is
/// written at EOF, so a view taken at "exited" can still be one chunk short of the stream.
async fn wait_stream_complete(fixture: &Fixture, branch: &str, task_id: &str) -> Value {
    let deadline = Instant::now() + Duration::from_secs(30);
    loop {
        let view = fixture
            .processes
            .service(task_id, &fixture.identity(branch, "turn:reader"))
            .expect("the run is still registered");
        if view["state"] != json!("running") && view["stdout"]["complete"] == json!(true) {
            return view;
        }
        assert!(
            Instant::now() < deadline,
            "{task_id} never finished its stream: {view}"
        );
        tokio::time::sleep(Duration::from_millis(5)).await;
    }
}

/// Number of short runs in the residency test: three times the window, over three branches.
fn short_runs() -> usize {
    RECENT_COMPLETIONS_RETAINED * 3
}

/// After a long run of short turns, branches and execs, the resident table follows the live work
/// and a bounded recent window — not the history — while every run is still readable as history.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_long_run_of_short_execs_keeps_memory_with_the_live_work() {
    let fixture = Fixture::journaled("residency");
    let branches = ["branch:a", "branch:b", "branch:c"];

    // A service the user retained is work, not history: it must survive everything below.
    let retained = {
        let (program, args) = long_program();
        let details = start(&fixture, branches[0], "turn:retain", &program, &args).await;
        let task_id = details["taskId"].as_str().expect("taskId").to_string();
        fixture
            .processes
            .retain(
                &task_id,
                &fixture.identity(branches[0], "turn:retain"),
                Some(1),
            )
            .expect("the user keeps the service running");
        task_id
    };

    let mut started: Vec<(String, String)> = Vec::new();
    for index in 0..short_runs() {
        let branch = branches[index % branches.len()];
        let task_id = start_short(&fixture, branch, &format!("turn:{index}")).await;
        wait_terminal(&fixture, branch, &task_id).await;
        started.push((branch.to_string(), task_id));
    }

    // The bound: the live work and the recent-completion window share one table, and the
    // retained service is live work inside it — so the table stays inside the window.
    let resident = fixture.processes.resident();
    assert!(
        resident <= RECENT_COMPLETIONS_RETAINED,
        "{resident} runs resident after {} short execs: a finished run must not outlive its \
         window",
        started.len()
    );
    assert!(
        fixture.processes.retired() >= (started.len() - RECENT_COMPLETIONS_RETAINED) as u64,
        "only {} of {} finished runs left the table",
        fixture.processes.retired(),
        started.len()
    );

    // The oldest run is history: its durable fact is the record, its entry is gone.
    let (oldest_branch, oldest) = started.first().expect("runs").clone();
    assert!(
        matches!(
            fixture
                .processes
                .service(&oldest, &fixture.identity(&oldest_branch, "turn:reader")),
            Err(ControlRefusal::UnknownTask { .. })
        ),
        "a run older than the window is not resident"
    );

    // History is not the resident table: every run is still named, once, from its fact.
    for branch in branches {
        let details = list(&fixture, branch).await;
        let rows = details["processes"].as_array().expect("processes");
        for (owner, task_id) in &started {
            if owner != branch {
                continue;
            }
            let matches: Vec<&Value> = rows
                .iter()
                .filter(|row| row["taskId"].as_str() == Some(task_id.as_str()))
                .collect();
            assert_eq!(
                matches.len(),
                1,
                "{task_id} must be named exactly once on {branch}: {details}"
            );
            let row = matches[0];
            assert_eq!(
                row["source"],
                json!("history"),
                "a finished run is read from its fact, not from an entry: {row}"
            );
            assert!(
                row.get("stdout").is_none(),
                "a history row carries its log reference, not a live preview: {row}"
            );
            assert!(
                row.get("pid").is_none(),
                "a history row does not name a process this deployment no longer holds: {row}"
            );
            assert!(
                row.get("stdoutRef").is_some(),
                "a history row names where its log is: {row}"
            );
            assert!(
                row["receipt"]
                    .as_str()
                    .unwrap_or_default()
                    .contains(task_id.as_str()),
                "a history row carries the run's receipt: {row}"
            );
        }
        assert!(
            row(&details, "processes", &retained).is_none(),
            "the retained service is not branch work: {details}"
        );
        assert_eq!(
            details["sessionServiceCount"],
            json!(1),
            "the retained service is one, from any branch: {details}"
        );
    }

    // ... and it is still the same running service, not something a finished run displaced.
    let still_running = fixture
        .processes
        .service(&retained, &fixture.identity(branches[0], "turn:reader"))
        .expect("the retained service is still registered");
    assert_eq!(still_running["state"], json!("running"), "{still_running}");
    assert_eq!(
        still_running["ownerScope"],
        json!("session"),
        "{still_running}"
    );

    // The publication gate table belongs to the writers, not to the branches visited.
    assert!(
        fixture.store.branch_publish_gate_count() <= 1,
        "{} branches published and the store still holds {} gates",
        branches.len(),
        fixture.store.branch_publish_gate_count()
    );

    let stop = ExecStop::new(Arc::clone(&fixture.processes));
    let ctx = fixture.context(branches[0], "turn:cleanup");
    let prepared = stop
        .prepare(&json!({"taskId": retained}), &ctx)
        .expect("exec.stop prepares");
    let execution = stop.execute(&prepared, ctx, CancelToken::new()).await;
    assert_eq!(
        execution.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "{}",
        execution.summary
    );
    fixture.cleanup();
}

/// A finished run's bytes page from its ordered chunks while it is recent, and from its
/// whole-stream reference once it has left the window: neither read is lost with the entry.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_finished_runs_log_pages_as_chunks_and_outlives_its_entry_as_a_reference() {
    let fixture = Fixture::journaled("log-paging");
    let expected: Vec<u8> = (0..BACKGROUND_LOG_CHUNK_BYTES * 4 + 1024)
        .map(|index| (index % 251) as u8)
        .collect();
    std::fs::write(fixture.workspace.join("big.bin"), &expected).expect("fixture file");

    let (program, args) = if cfg!(windows) {
        (
            "cmd".to_string(),
            vec!["/c".into(), "type".into(), "big.bin".into()],
        )
    } else {
        ("sh".to_string(), vec!["-c".into(), "cat big.bin".into()])
    };
    let details = start(&fixture, "branch:log", "turn:log", &program, &args).await;
    let task_id = details["taskId"].as_str().expect("taskId").to_string();

    // Recent: the run's own chunk index pages the stream in order, byte for byte.
    let view = wait_stream_complete(&fixture, "branch:log", &task_id).await;
    let chunks = view["stdout"]["chunks"].as_array().expect("chunks");
    assert!(
        chunks.len() >= 5,
        "a {} byte stream cannot be a handful of chunks: {}",
        expected.len(),
        chunks.len()
    );
    let mut offset = 0u64;
    let mut reassembled = Vec::new();
    for (index, chunk) in chunks.iter().enumerate() {
        assert_eq!(chunk["sequence"], json!(index as u64), "order: {chunk}");
        assert_eq!(chunk["offset"], json!(offset), "contiguity: {chunk}");
        let digest = chunk["blobRef"]["digest"].as_str().expect("digest");
        let bytes = match fixture
            .store
            .read_referenced_blob("profile:bg-resident", digest)
            .expect("chunk read")
        {
            ReferencedBlob::Bytes(bytes) => bytes,
            other => panic!("a chunk's bytes must be readable: {other:?}"),
        };
        offset += bytes.len() as u64;
        reassembled.extend_from_slice(&bytes);
    }
    assert_eq!(
        reassembled, expected,
        "the ordered chunks must reassemble the whole stream"
    );

    // Push the run out of the window, then read it the way history is read.
    for index in 0..=RECENT_COMPLETIONS_RETAINED {
        let task = start_short(&fixture, "branch:log", &format!("turn:churn-{index}")).await;
        wait_terminal(&fixture, "branch:log", &task).await;
    }
    assert!(
        matches!(
            fixture
                .processes
                .service(&task_id, &fixture.identity("branch:log", "turn:reader")),
            Err(ControlRefusal::UnknownTask { .. })
        ),
        "the run has left the window"
    );

    wait_log_reference(&fixture, "branch:log", &task_id).await;
    let details = list(&fixture, "branch:log").await;
    let row = row(&details, "processes", &task_id).expect("history still names the run");
    assert_eq!(row["source"], json!("history"), "{row}");
    assert_eq!(row["state"], json!("completed"), "{row}");
    let digest = row["stdoutRef"]["digest"]
        .as_str()
        .expect("the history row carries the log reference");
    match fixture
        .store
        .read_referenced_blob("profile:bg-resident", digest)
        .expect("log read")
    {
        ReferencedBlob::Bytes(bytes) => assert_eq!(
            bytes, expected,
            "the whole stream must still be readable from the fact's reference"
        ),
        other => panic!("the log reference must be readable: {other:?}"),
    }

    fixture.cleanup();
}

/// Without a durable projection the registry is the only record, so `exec.list` must still be
/// looking at bounded work instead of building one full view per run ever executed.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn without_a_journal_exec_list_lists_bounded_work() {
    let fixture = Fixture::memory_only("live-registry");
    let mut started = Vec::new();
    for index in 0..RECENT_COMPLETIONS_RETAINED * 2 {
        let task_id = start_short(&fixture, "branch:main", &format!("turn:{index}")).await;
        wait_stopped(&fixture, "branch:main", &task_id).await;
        started.push(task_id);
    }

    let details = list(&fixture, "branch:main").await;
    let rows = details["processes"].as_array().expect("processes");
    assert!(
        rows.len() <= RECENT_COMPLETIONS_RETAINED,
        "{} finished runs produced {} live views",
        started.len(),
        rows.len()
    );
    assert_eq!(
        details["historySource"],
        json!("live-registry"),
        "this deployment has no projection to read: {details}"
    );
    // What is listed is the window, not an arbitrary subset: the newest run is still there.
    assert!(
        row(&details, "processes", started.last().expect("runs")).is_some(),
        "the newest run must still be listed: {details}"
    );

    fixture.cleanup();
}
