//! An exec receipt accepted after a restart names the current store instance.
//!
//! The terminal fact keeps the epoch that wrote it; the acceptance is written by the instance
//! that consumed it now, never by copying the terminal's historical identity.

use std::path::{Path, PathBuf};
use std::sync::Arc;

use pet_harness::async_inputs::AsyncInputs;
use pet_harness::background_journal::StoreBackgroundJournal;
use pet_harness::tasks::{ChildRunContext, ChildRunOutcome, ChildRunner, TaskConfig, TaskService};
use pet_kernel::ports::{AsyncInputSource, BoxFut, ChildResultSource, ChildTurnScope};
use pet_kernel::{CancelToken, Identity};
use pet_store::{Store, StoreOptions};
use pet_tools::background::{
    BackgroundJournal, BackgroundProcesses, ExecEndedRecord, ExecStartRecord,
};

struct NeverRunner;

impl ChildRunner for NeverRunner {
    fn run(&self, _ctx: ChildRunContext, _cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        Box::pin(async { ChildRunOutcome::failed("this fixture starts no child") })
    }
}

const PROFILE: &str = "profile:exec-ack";
const SESSION: &str = "session:exec-ack";
const BRANCH: &str = "branch:main";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-exec-ack-epoch-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn open(root: &Path) -> Store {
    Store::open(StoreOptions::new(
        root.join("store"),
        PROFILE,
        "instance:exec-ack",
        1,
    ))
    .expect("store opens")
}

fn identity(epoch: u64, turn: &str) -> Identity {
    Identity::new(
        PROFILE,
        &format!("instance:{epoch}"),
        epoch,
        "backend:local-harness",
        SESSION,
        BRANCH,
    )
    .with_turn(turn)
}

#[test]
fn exec_acceptance_after_reopen_uses_the_current_instance_epoch() {
    let root = temp_root("reopen");
    {
        let store = open(&root);
        assert_eq!(store.instance_epoch(), 1);
        let first = identity(1, "turn:one");
        store
            .record_turn_start(&first, "turn:one", None)
            .expect("first turn recorded");
        let journal = StoreBackgroundJournal::new(store.clone());
        let revision = journal
            .started(&ExecStartRecord {
                identity: first.clone(),
                task_id: "bg-ack".to_string(),
                program: "worker".to_string(),
                args: Vec::new(),
                cwd: std::env::temp_dir().display().to_string(),
            })
            .expect("exec started")
            .revision;
        journal
            .ended(&ExecEndedRecord {
                identity: first.clone(),
                task_id: "bg-ack".to_string(),
                revision,
                program: "worker".to_string(),
                status: "completed",
                exit_code: Some(0),
                stop_reason: None,
                stdout_ref: None,
                stderr_ref: None,
            })
            .expect("exec ended");
    }

    let store = open(&root);
    assert_eq!(store.instance_epoch(), 2, "reopen is a new instance");
    let second = identity(2, "turn:two");
    store
        .record_turn_start(&second, "turn:two", None)
        .expect("second turn recorded");
    let tasks = TaskService::new(
        TaskConfig::new(1),
        Arc::new(NeverRunner),
        root.join("tasks"),
    )
    .with_store(store.clone());
    let inputs = AsyncInputs::new(store.clone(), tasks, Arc::new(BackgroundProcesses::new()));
    let scope = ChildTurnScope {
        session_id: SESSION.to_string(),
        branch_id: BRANCH.to_string(),
        turn_id: "turn:two".to_string(),
    };
    let adoption = ChildResultSource::adopted_for_turn(&inputs, &scope)
        .expect("the unconsumed exec terminal is offered");
    assert!(
        adoption
            .refs
            .iter()
            .any(|reference| reference == "exec:bg-ack@1"),
        "{:?}",
        adoption.refs
    );
    AsyncInputSource::accepted(&inputs, &scope, &adoption.refs);

    let events = store.read_all_events(SESSION, BRANCH).expect("events");
    let ended = events
        .iter()
        .find(|event| {
            event.payload.get("kind").and_then(|value| value.as_str()) == Some("background_ended")
        })
        .expect("terminal fact");
    assert_eq!(
        ended.identity.instance_epoch, 1,
        "the terminal keeps the instance that wrote it"
    );
    let accepted = events
        .iter()
        .find(|event| {
            event.payload.get("kind").and_then(|value| value.as_str())
                == Some("background_accepted")
        })
        .expect("acceptance fact");
    assert_eq!(
        accepted.identity.instance_epoch, 2,
        "the acceptance names the consuming instance: {:?}",
        accepted.identity
    );
    assert_eq!(accepted.identity.instance_id, "instance:2");
    assert_eq!(accepted.identity.backend_id, "backend:local-harness");
    assert_eq!(accepted.identity.session_id, SESSION);
    assert_eq!(accepted.identity.branch_id, BRANCH);
    assert_eq!(accepted.identity.turn_id.as_deref(), Some("turn:two"));
    let _ = store;
    let _ = std::fs::remove_dir_all(&root);
}
