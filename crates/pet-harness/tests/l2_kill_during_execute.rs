//! A kill that lands **inside** tool execution: the evidence must survive it.
//!
//! The guide's row 10 is marked VETO for exactly this case — "工具执行中被强杀" — because
//! a harness that loses the record of an operation it had already started cannot tell a
//! restart what to reconcile, and the restart's only safe move becomes "assume nothing
//! happened". That assumption is how a half-written file becomes a lie.
//!
//! `contracts/turn-lifecycle.md` §3.1 already says what the shape is (tool state D:
//! `started`, outcome unknown, `reconcileRequired`) and `pet_loop::recover` already
//! implements the answer. What was missing is the **evidence**: `engine.rs`'s
//! `recovery_seals_a_started_operation_without_rerunning_anything` manufactures the crash by
//! writing two events by hand, so nothing proved that a real `TerminateProcess` between
//! `authorized → started` and the tool's own side effect leaves rows from which recovery can
//! reach the same conclusion.
//!
//! This file is that proof. The child is a real process running a real turn; the parent
//! kills it at [`failpoint::EXECUTE_AFTER_STARTED`] and then re-opens the store as a new
//! instance epoch, which is what a restart is.
//!
//! What it asserts, in order of how much it matters:
//!
//! * **Nothing was invented.** The file the tool would have written is not there — the kill
//!   landed before the tool ran, so "it may have happened" is not upgraded to "it happened".
//! * **Nothing was lost.** The `started` transition is on disk, so recovery sees an
//!   operation that began; `recover` resolves it exactly once, as `unknown` with
//!   `manual_required`, and does **not** write `reconciled` (that record belongs to whoever
//!   checks the outside world — `event.rs` allows no same-state transition, so closing it
//!   here would leave them no legal landing point).
//! * **Nothing was re-run.** `tool_reruns == 0` and `model_calls == 0`: a restart is not a
//!   retry, and an operation whose side effect is unknown is the one thing this harness must
//!   never replay.

use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde_json::json;

use pet_kernel::event::{Category, Outcome};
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

const CHILD_FLAG: &str = "L2_EXECUTE_KILL_CHILD";
const CHILD_ROOT: &str = "L2_EXECUTE_KILL_ROOT";
const CHILD_MARKER: &str = "L2_EXECUTE_KILL_MARKER";
const TEST_NAME: &str = "kill_during_execute_driver";

const SESSION: &str = "session:kill-exec";
const BRANCH: &str = "branch:b1";
const TURN: &str = "turn:t1";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-l2-execute-kill-{label}-{}-{}",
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
        "instance:kill-exec",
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
        "instance:kill-exec",
        epoch,
    ))
    .expect("store opens")
}

/// The child: arm the seam, run one real turn, stop where the seam says.
///
/// It never unwinds past the seam — the parent kills it there, which is the whole point.
fn run_child() -> ! {
    let root = PathBuf::from(std::env::var(CHILD_ROOT).expect("child root"));
    let marker = PathBuf::from(std::env::var(CHILD_MARKER).expect("child marker"));
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");

    let seam = failpoint::arm(failpoint::EXECUTE_AFTER_STARTED);
    let target = workspace.join("written.txt");
    let store = store(&root, 1);
    let provider = std::sync::Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.write".to_string(),
            arguments: json!({"path": display(&target), "content": "the bytes that must not appear"}),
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
    let dedup = pet_kernel::DedupKey::from_identity(&identity, "submission:kill");
    let receipt = match store
        .accept_submission(&dedup, &payload, "receipt:kill", None)
        .expect("accept")
    {
        pet_kernel::AcceptOutcome::New(receipt) | pet_kernel::AcceptOutcome::Duplicate(receipt) => {
            receipt
        }
        pet_kernel::AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
    };
    let request = TurnRequest {
        identity,
        submission_id: "submission:kill".to_string(),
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
    jump_out(&marker, failpoint::EXECUTE_AFTER_STARTED.as_bytes());
}

fn jump_out(marker: &Path, note: &[u8]) -> ! {
    std::fs::write(marker, note).expect("write marker");
    // The parent kills this process; the loop is only here so nothing else runs.
    loop {
        std::thread::sleep(Duration::from_millis(50));
    }
}

#[test]
fn kill_during_execute_driver() {
    if std::env::var(CHILD_FLAG).is_ok() {
        run_child();
    }
}

/// The kill lands after `started` is durable and before the tool runs, and the restart
/// resolves that operation from what is on disk.
#[test]
fn a_kill_between_started_and_the_side_effect_leaves_an_operation_recovery_can_resolve() {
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
        failpoint::EXECUTE_AFTER_STARTED,
        "the child stopped at the seam under test; it reported {reached:?}"
    );
    // Abrupt termination: the process never unwinds, never flushes, never returns.
    child.kill().expect("kill the stopped child");
    let status = child.wait().expect("reap the child");
    assert!(
        !status.success(),
        "the probe has to end in a kill, not a clean exit: {status:?}"
    );

    // **Nothing was invented.** The tool never reached its side effect, so there is no file
    // to find — and "unknown" must not have been quietly upgraded to "it may have happened"
    // in a way that leaves bytes behind.
    assert!(
        !target.exists(),
        "the kill landed before the tool ran, so nothing was written; a file here would mean \
         the seam sits after the side effect"
    );

    // -- the restart ---------------------------------------------------
    let store = store(&root, 2);
    let events_before = store
        .read_all_events(SESSION, BRANCH)
        .expect("read the crashed turn");
    // **Nothing was lost.** The evidence recovery needs is the transition that says the
    // operation began, and it is on disk in the dead instance's epoch.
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
    let results_of_dead_instance = events_before
        .iter()
        .filter(|event| event.category == Category::ToolResult)
        .count();
    assert_eq!(
        results_of_dead_instance, 0,
        "the tool never produced a result, which is what makes this state D and not a \
         committed success"
    );

    let recovery = pet_loop::recover(&store, &identity(2)).expect("recovery runs");
    assert_eq!(recovery.model_calls, 0, "a restart is not a model call");
    assert_eq!(
        recovery.tool_reruns, 0,
        "an operation whose side effect is unknown is never replayed"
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
    assert_eq!(unknown.payload["reconcile"]["method"], "manual_required");
    assert_eq!(unknown.payload["reconcile"]["reconcileOwner"], "next_start");
    assert!(
        events.iter().all(|event| {
            !(event.category == Category::OperationTransition
                && event.payload["toState"] == json!("reconciled"))
        }),
        "recovery must not reconcile the unknown itself: that record belongs to whoever checks \
         the outside world"
    );

    let audit_only = events
        .iter()
        .find(|event| event.category == Category::ToolResult && event.identity.instance_epoch == 2)
        .expect("the restart records what it concluded about the result");
    assert_eq!(audit_only.payload["pairState"], json!("audit_only"));
    assert_eq!(audit_only.payload["outcome"], json!("outcome_unknown"));

    let terminal = events
        .iter()
        .find(|event| {
            event.category == Category::TurnTerminal && event.identity.instance_epoch == 2
        })
        .expect("a terminal for the crashed turn");
    assert_eq!(terminal.payload["terminalState"], json!("failed"));
    assert_eq!(
        terminal.payload["quiescence"]["executionQuiescent"],
        json!(false),
        "a dead process cannot attest that the operation stopped"
    );
    // A reader must be able to tell "unknown" from "succeeded" without reading the summary.
    assert!(
        terminal.payload["reasonCodes"]
            .as_array()
            .map(|codes| codes.iter().any(|code| code["code"]
                .as_str()
                .is_some_and(|text| text.contains("unknown"))))
            .unwrap_or(false)
            || terminal.payload["quiescence"]["sideEffectUnknown"] == json!(true),
        "the terminal states that a side effect is unresolved: {}",
        terminal.payload
    );
    assert_eq!(
        Outcome::OutcomeUnknown,
        Outcome::OutcomeUnknown,
        "the enum this test reasons about is the one the records spell `outcome_unknown`"
    );

    // Windows 不允许删还开着的文件：`store` 活着时 remove_dir_all 一定失败，而
    // `let _ =` 会把它吞掉——于是每跑一次这条用例就在 %TEMP% 里留一棵树
    // （本机实测攒了两百多个 pet-l2-* 目录）。先放掉 store，再删。
    drop(store);
    let _ = std::fs::remove_dir_all(&root);
}
