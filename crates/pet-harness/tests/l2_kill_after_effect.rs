//! A kill that lands **after** the tool's side effect and **before** its receipt.
//!
//! `l2_kill_during_execute.rs` covers the near side of the execute barrier: it kills the child
//! at [`failpoint::EXECUTE_AFTER_STARTED`] and asserts that the file the tool would have
//! written is **not** there. That test therefore never exercises the window this file exists
//! for — a real effect already committed to the workspace whose `tool_result` row never landed.
//!
//! The two windows need separate cases because they are not the same failure mode:
//!
//! * on the near side, "no result means nothing happened" is *true*, so a recovery that
//!   assumes it passes the test while being wrong in general;
//! * here the same assumption is false and observable: bytes are on disk. A recovery that
//!   resolved `started` by assuming the tool never ran would let a branch continue over a file
//!   that already changed, and a retry would apply the effect twice.
//!
//! What recovery can read is deliberately identical in both windows — `started` is durable, no
//! `tool_result` exists — which is the whole argument for `manual_required`: nothing in the
//! store separates "may have happened" from "did happen", so the machine must not decide.
//!
//! The assertions are in three layers, and each names the promise it holds:
//!
//! 1. **Nothing was invented.** The side effect really happened — the file is on disk with the
//!    exact bytes the call asked for, and no staging file was left behind.
//! 2. **Nothing was lost.** In the dead instance's epoch the `started` transition and the
//!    operation row that projects it are both on disk, and there are zero `tool_result` rows.
//! 3. **Nothing was replayed.** `recover` runs no model and re-runs no tool; the operation goes
//!    `started → unknown` with `reconcile.method = manual_required`; the turn's terminal is
//!    `failed` with `executionQuiescent = false`; and no `reconciled` transition is written at
//!    all — that record belongs to whoever checks the outside world.

use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde_json::json;

use pet_kernel::event::{Category, OperationState, Outcome, TerminalState};
use pet_kernel::failpoint;
use pet_kernel::ports::PermissionMode;
use pet_kernel::CancelToken;
use pet_kernel::Identity;
use pet_loop::{
    ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering,
    TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_store::{Store, StoreOptions};

const CHILD_FLAG: &str = "L2_AFTER_EFFECT_KILL_CHILD";
const CHILD_ROOT: &str = "L2_AFTER_EFFECT_KILL_ROOT";
const CHILD_MARKER: &str = "L2_AFTER_EFFECT_KILL_MARKER";
const TEST_NAME: &str = "kill_after_effect_driver";

const SESSION: &str = "session:kill-effect";
const BRANCH: &str = "branch:b1";
const TURN: &str = "turn:t1";
/// The bytes the tool is asked to write. Content is compared, not mere existence: an empty or
/// half-written file would mean the seam was reached inside `write_atomically` rather than
/// after it, and "the effect landed" would be an overstatement.
const WRITTEN: &str = "the bytes that landed before the receipt";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-l2-after-effect-kill-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("scratch dir");
    root
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

fn identity(epoch: u64) -> Identity {
    Identity::new(
        "profile:test",
        "instance:kill-effect",
        epoch,
        "backend:local-harness",
        SESSION,
        BRANCH,
    )
    .with_turn(TURN)
}

fn store(root: &Path, epoch: u64) -> Store {
    Store::open(StoreOptions::new(
        root.join("store"),
        "profile:test",
        "instance:kill-effect",
        epoch,
    ))
    .expect("store opens")
}

/// The child: arm the seam, run one real turn, stop once the write is on disk and its receipt
/// is not.
///
/// The tool here is the production `fs.write` from `pet_tools::registry`, i.e. the same
/// `write_atomically` every other write goes through, so the effect the parent asserts on is
/// produced by the shipping code path rather than by a fixture.
fn run_child() -> ! {
    let root = PathBuf::from(std::env::var(CHILD_ROOT).expect("child root"));
    let marker = PathBuf::from(std::env::var(CHILD_MARKER).expect("child marker"));
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");

    let seam = failpoint::arm(failpoint::EXECUTE_AFTER_EFFECT);
    let target = workspace.join("written.txt");
    let store = store(&root, 1);
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.write".to_string(),
            arguments: json!({"path": display(&target), "content": WRITTEN}),
            delay_ms: None,
        }]),
    ])));
    let config = LoopConfig {
        provider_id: provider.script().provider_id.clone(),
        model_id: provider.script().model_id.clone(),
        mode: PermissionMode::Interactive,
        interactive: true,
        ui_available: true,
        ..LoopConfig::default()
    };
    let runner = TurnRunner::new(
        store.clone(),
        provider,
        pet_tools::registry(&workspace),
        PolicyConfig::for_workspace(&display(&workspace), 1)
            .journal_root(&display(&root.join("store"))),
        Arc::new(ProcessVerifier::new()),
        config,
    );

    let identity = identity(1);
    let payload = json!({"text": "write it"});
    let dedup = pet_kernel::DedupKey::from_identity(&identity, "submission:kill-effect");
    let receipt = match store
        .accept_submission(&dedup, &payload, "receipt:kill-effect", None)
        .expect("accept")
    {
        pet_kernel::AcceptOutcome::New(receipt) | pet_kernel::AcceptOutcome::Duplicate(receipt) => {
            receipt
        }
        pet_kernel::AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
    };
    let request = TurnRequest {
        identity,
        submission_id: "submission:kill-effect".to_string(),
        receipt,
        payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
        intent_kind: pet_kernel::IntentKind::UserMessage,
        source_kind: None,
        host_system: None,
        content: "write it".to_string(),
        verification: None,
        attachments: Vec::new(),
    };
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    };

    // The turn runs on its own thread so this one can report the seam and then wait to be
    // killed; the seam blocks the turn's thread, which is exactly the state under test.
    let turn = std::thread::spawn(move || {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("runtime");
        let _ = runtime.block_on(runner.run_turn(request, control));
    });
    if !seam.wait_hit(Duration::from_secs(120)) {
        jump_out(&marker, b"missed");
    }
    let _ = turn;
    jump_out(&marker, failpoint::EXECUTE_AFTER_EFFECT.as_bytes());
}

fn jump_out(marker: &Path, note: &[u8]) -> ! {
    std::fs::write(marker, note).expect("write marker");
    // The parent kills this process; the loop is only here so nothing else runs.
    loop {
        std::thread::sleep(Duration::from_millis(50));
    }
}

#[test]
fn kill_after_effect_driver() {
    if std::env::var(CHILD_FLAG).is_ok() {
        run_child();
    }
}

/// The kill lands after the write is on disk and before its `tool_result`, and the restart
/// neither assumes the effect away nor repeats it.
#[test]
fn a_kill_after_the_side_effect_before_the_receipt_is_handed_to_a_person_not_replayed() {
    let root = temp_root("main");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let target = workspace.join("written.txt");
    let marker = root.join("crash-marker");

    let mut child = Command::new(std::env::current_exe().expect("test executable"))
        .arg("--exact")
        .arg(TEST_NAME)
        .arg("--test-threads=1")
        .env(CHILD_FLAG, "1")
        .env(CHILD_ROOT, &root)
        .env(CHILD_MARKER, &marker)
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .expect("spawn the crash child");

    let deadline = Instant::now() + Duration::from_secs(180);
    while Instant::now() < deadline {
        if marker.is_file() {
            break;
        }
        if let Some(status) = child.try_wait().expect("poll the child") {
            let note = std::fs::read_to_string(&marker).unwrap_or_default();
            panic!("the child left before reaching the seam ({status:?}), marker: {note:?}");
        }
        std::thread::sleep(Duration::from_millis(20));
    }
    let reached = std::fs::read_to_string(&marker).unwrap_or_default();
    assert_eq!(
        reached,
        failpoint::EXECUTE_AFTER_EFFECT,
        "the child stopped at the seam under test; it reported {reached:?}"
    );
    // Abrupt termination: the process never unwinds, never flushes, never returns. Whatever is
    // on disk now is what the process had committed, which is the input recovery will read.
    child.kill().expect("kill the stopped child");
    let status = child.wait().expect("reap the child");
    assert!(
        !status.success(),
        "the probe has to end in a kill, not a clean exit: {status:?}"
    );

    // -- (1) nothing was invented: the effect really happened ------------------------------
    // The seam is reached only after `Tool::execute` returned, so the write it performs has
    // already been published by `write_atomically` (temp file, `sync_all`, rename). If this
    // file is missing, the seam sits *before* the side effect and the whole case below is
    // being run against the wrong world.
    let landed = std::fs::read_to_string(&target).unwrap_or_else(|error| {
        panic!(
            "the kill landed after the tool returned, so the write has to be on disk at {}: \
             {error}",
            target.display()
        )
    });
    assert_eq!(
        landed, WRITTEN,
        "the effect that landed is the one the call asked for, in full — a partial file would \
         mean the seam sits inside `write_atomically` instead of after it"
    );
    let staging: Vec<String> = std::fs::read_dir(&workspace)
        .expect("read the workspace")
        .filter_map(|entry| entry.ok())
        .map(|entry| entry.file_name().to_string_lossy().to_string())
        .filter(|name| name.contains(".tmp-"))
        .collect();
    assert!(
        staging.is_empty(),
        "a published write leaves no staging file behind, so nothing here is a write still in \
         flight: {staging:?}"
    );

    // -- (2) nothing was lost: the dead epoch's records are on disk -------------------------
    let store = store(&root, 2);
    let events_before = store
        .read_all_events(SESSION, BRANCH)
        .expect("read the crashed turn");
    let started = events_before
        .iter()
        .find(|event| {
            event.category == Category::OperationTransition
                && event.payload["toState"] == json!("started")
        })
        .expect("a killed run leaves the `started` transition it had already committed");
    let operation_id = started.payload["operationId"]
        .as_str()
        .expect("the transition names its operation")
        .to_string();
    assert_eq!(
        started.identity.instance_epoch, 1,
        "the row belongs to the instance that died"
    );
    // The projection, not only the event: recovery selects operations from this table, so a
    // turn whose event survived while its row did not would be invisible to it.
    let operations = store
        .operations_for_turn(TURN)
        .expect("the dead turn's operations");
    assert_eq!(
        operations.len(),
        1,
        "one dispatched call, one operation: {operations:?}"
    );
    assert_eq!(operations[0].operation_id, operation_id);
    assert_eq!(
        operations[0].state,
        OperationState::Started,
        "the durable state is `started`, which is the input recovery reads"
    );
    let results_of_dead_instance = events_before
        .iter()
        .filter(|event| event.category == Category::ToolResult)
        .count();
    assert_eq!(
        results_of_dead_instance, 0,
        "the receipt never landed — that absence is what makes this an unknown outcome rather \
         than a committed success, and it is the half of the window the near-side test cannot \
         reach"
    );

    // -- (3) nothing was replayed: the restart hands it to a person -------------------------
    let recovery = pet_loop::recover(&store, &identity(2)).expect("recovery runs");
    assert_eq!(recovery.model_calls, 0, "a restart is not a model call");
    assert_eq!(
        recovery.tool_reruns, 0,
        "an operation whose side effect is unknown is never replayed — here a replay would \
         write the bytes a second time rather than merely waste a step"
    );
    assert_eq!(
        recovery.settled.len(),
        1,
        "one started operation, one resolution: {recovery:?}"
    );
    assert_eq!(
        recovery.settled[0].started_operations,
        vec![operation_id.clone()]
    );
    assert_eq!(
        recovery.settled[0].terminal_state,
        TerminalState::Failed,
        "a turn the process did not finish is settled as failed, not resumed"
    );

    let events = store.read_all_events(SESSION, BRANCH).expect("events");
    let unknown = events
        .iter()
        .find(|event| {
            event.category == Category::OperationTransition
                && event.payload["toState"] == json!("unknown")
                && event.identity.instance_epoch == 2
        })
        .expect("started -> unknown transition written by the restart");
    assert_eq!(unknown.payload["operationId"], json!(operation_id));
    assert_eq!(
        unknown.payload["fromState"],
        json!("started"),
        "the operation is resolved from the state it really was in"
    );
    assert_eq!(
        unknown.payload["reconcile"]["method"], "manual_required",
        "the store cannot tell `may have happened` from `did happen`, so a person decides"
    );
    assert_eq!(unknown.payload["reconcile"]["reconcileOwner"], "next_start");
    assert!(
        events.iter().all(|event| {
            !(event.category == Category::OperationTransition
                && event.payload["toState"] == json!("reconciled"))
        }),
        "recovery must not reconcile the unknown itself: the effect is on disk and only a \
         person who checks the workspace may close it"
    );
    // The projection follows the event: a row left at `started` would let a later pass resolve
    // the same operation twice.
    let operations = store
        .operations_for_turn(TURN)
        .expect("the recovered turn's operations");
    assert_eq!(
        operations[0].state,
        OperationState::Unknown,
        "the durable state moved with the transition"
    );

    // The restart's own result row is an audit statement, never a second receipt for the
    // tool's work: it says the outcome is unknown and pairs with nothing.
    let audit_only = events
        .iter()
        .find(|event| event.category == Category::ToolResult && event.identity.instance_epoch == 2)
        .expect("the restart records what it concluded about the result");
    assert_eq!(audit_only.payload["operationId"], json!(operation_id));
    assert_eq!(audit_only.payload["pairState"], json!("audit_only"));
    assert_eq!(
        serde_json::to_value(Outcome::OutcomeUnknown).expect("serializes"),
        json!("outcome_unknown"),
        "the enum this test reasons about is the string the record carries"
    );
    assert_eq!(audit_only.payload["outcome"], json!("outcome_unknown"));
    assert_eq!(
        audit_only.payload["executionQuiescent"],
        json!(false),
        "the process that ran the tool is the one that died, so it cannot attest the stop"
    );

    let terminal = events
        .iter()
        .find(|event| {
            event.category == Category::TurnTerminal && event.identity.instance_epoch == 2
        })
        .expect("a terminal for the crashed turn");
    assert_eq!(terminal.payload["terminalState"], json!("failed"));
    assert!(
        terminal.payload.get("usage").is_none(),
        "recovery cannot invent empty usage that would appear as zero spend: {}",
        terminal.payload
    );
    assert_eq!(
        terminal.payload["quiescence"]["executionQuiescent"],
        json!(false),
        "a dead process cannot attest that the operation stopped"
    );
    assert_eq!(
        terminal.payload["quiescence"]["sideEffectUnknown"],
        json!(true),
        "the terminal says out loud that a side effect is unresolved: {}",
        terminal.payload
    );
    assert!(
        terminal.payload["pendingItems"]
            .as_array()
            .map(|items| items.iter().any(|item| item
                .as_str()
                .is_some_and(|text| text.starts_with(&operation_id))))
            .unwrap_or(false),
        "the operation is named as owed to a person, not merely counted: {}",
        terminal.payload
    );

    // Windows refuses to delete a directory while a handle inside it is open, so the store has
    // to be dropped first: without this the test leaves a `%TEMP%` tree behind on every
    // *passing* run, which turns a green suite into a disk filler. The sibling near-side test
    // has the same leak, which is why its own scratch roots are still on this machine.
    drop(store);
    let _ = std::fs::remove_dir_all(&root);
}
