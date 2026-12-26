//! Recovery of a budget top-up grant whose turn never got its start row.
//!
//! The grant is fsynced to `budget-top-up.jsonl` before the turn row is written. A crash
//! or a failed SQLite write in that window used to leave the ledger holding the round's
//! only grant while `turns` had no row for it, and every retry was refused as
//! `already_granted`. These tests drive the real failure through a SQLite trigger on the
//! store, restart the harness, and require:
//!
//! * a grant whose granted turn has no start row is not consumed: the round may retry;
//! * a grant whose granted turn has a start row is consumed, even without a terminal;
//! * an unreadable ledger or a malformed row fails closed instead of acting as empty.

use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::event::TerminalState;
use pet_kernel::ports::PermissionMode;
use pet_kernel::{CancelToken, Identity};
use pet_loop::{ApprovalDecision, NullDisplay, ScriptedBroker, SharedSteering, TurnControl};
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_rpc::Backend;
use serde_json::{json, Value};

const ROUND_REQUESTS: u64 = 2;
const TOP_UP: (u64, u64) = (8, 10 * 60 * 1000);

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-budget-top-up-recovery-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn read_round(workspace: &Path, name: &str) -> ScriptedTurn {
    let path = workspace.join(name);
    std::fs::write(&path, format!("{name} contents")).expect("fixture file");
    ScriptedTurn::tool_use(vec![ScriptedToolCall {
        name: "fs.read".to_string(),
        arguments: json!({"path": pet_kernel::paths::display_path(&path)}),
        delay_ms: None,
    }])
}

/// A spent round: two work requests and the wrap-up.
fn spent_turns(workspace: &Path) -> Vec<ScriptedTurn> {
    vec![
        read_round(workspace, "a.txt"),
        read_round(workspace, "b.txt"),
        ScriptedTurn::text("预算用完了。"),
    ]
}

/// Enough requests for a topped-up round to finish.
fn retry_turns(workspace: &Path) -> Vec<ScriptedTurn> {
    let mut turns = Vec::new();
    for index in 0..5 {
        turns.push(read_round(workspace, &format!("more{index}.txt")));
    }
    turns.push(ScriptedTurn::text("追加上限后完成了。"));
    turns
}

/// A spent round followed by the topped-up round's requests.
fn recovery_script(workspace: &Path) -> Script {
    let mut turns = spent_turns(workspace);
    turns.extend(retry_turns(workspace));
    Script::new(turns)
}

fn open_at(root: &Path, script: Script) -> Harness {
    let workspace = root.join("workspace");
    let provider = Arc::new(ScriptedProvider::new(script));
    let mut config = HarnessConfig::new(root.join("store"), &workspace);
    config.profile_id = "profile:budget-recovery".to_string();
    config.workflow = ApprovalPolicy::Allow;
    config.loop_config.mode = PermissionMode::Interactive;
    config.loop_config.interactive = true;
    config.loop_config.ui_available = true;
    config.loop_config.budget.max_model_requests = Some(ROUND_REQUESTS);
    config.loop_config.budget.max_tokens = None;
    Harness::open(config)
        .expect("the harness opens")
        .with_provider(provider)
}

fn control() -> TurnControl {
    TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    }
}

fn top_up_payload(stopped_turn: &str) -> Value {
    json!({
        "text": "接着把刚才那一轮做完",
        "budgetTopUp": {
            "stoppedTurnId": stopped_turn,
            "requestedBy": "user",
            "requests": TOP_UP.0,
            "wallClockMs": TOP_UP.1,
        },
    })
}

async fn run_turn(
    harness: &Harness,
    turn: &str,
    submission: &str,
    payload: Value,
) -> Result<pet_loop::TurnReport, String> {
    harness
        .run_once(
            harness.instance_identity().with_turn(turn),
            submission,
            &payload,
            control(),
        )
        .await
}

async fn spend_round(harness: &Harness) {
    let report = run_turn(
        harness,
        "turn:t1",
        "submission:spent-1",
        json!({"text": "读一遍"}),
    )
    .await
    .expect("the spent round runs");
    assert_eq!(
        report.terminal_state,
        TerminalState::BudgetExhausted,
        "the fixture round has to spend its budget first"
    );
}

fn ledger_path(root: &Path) -> PathBuf {
    root.join("store").join("budget-top-up.jsonl")
}

/// Refuses every insert into `turns` — a real SQLite failure of `record_turn_start`.
fn block_turn_start(root: &Path, blocked: bool) {
    let connection = rusqlite::Connection::open(pet_store::schema::db_path(&root.join("store")))
        .expect("open the store database");
    connection
        .busy_timeout(Duration::from_secs(5))
        .expect("busy timeout");
    if blocked {
        connection
            .execute_batch(
                "CREATE TRIGGER IF NOT EXISTS test_block_turn_start \
                 BEFORE INSERT ON turns \
                 BEGIN SELECT RAISE(ABORT, 'turn start blocked by test'); END;",
            )
            .expect("install the turn start blocker");
    } else {
        connection
            .execute_batch("DROP TRIGGER IF EXISTS test_block_turn_start;")
            .expect("drop the turn start blocker");
    }
}

fn rpc_start_turn(
    harness: &Harness,
    identity: &Identity,
    submission_id: &str,
    payload: &Value,
) -> Result<Option<String>, pet_rpc::RpcFault> {
    let receipt = match Backend::accept(harness, identity, submission_id, payload, None)? {
        pet_kernel::AcceptOutcome::New(receipt) | pet_kernel::AcceptOutcome::Duplicate(receipt) => {
            receipt
        }
        pet_kernel::AcceptOutcome::Conflict { .. } => panic!("unexpected submission conflict"),
    };
    Backend::start_turn(harness, identity, &receipt, submission_id, payload)
}

async fn wait_for_terminal(harness: &Harness, identity: &Identity, turn_id: &str) -> Value {
    tokio::time::timeout(Duration::from_secs(30), async {
        loop {
            if let Some(terminal) = harness
                .store()
                .read_turn_terminal(&identity.session_id, &identity.branch_id, Some(turn_id))
                .expect("read turn terminal")
            {
                if Backend::running_turn(harness, &identity.session_id, &identity.branch_id)
                    .as_deref()
                    != Some(turn_id)
                {
                    break terminal.payload;
                }
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .expect("the turn settles")
}

// ---------------------------------------------------------------------------
// ① an orphan grant recovers after a restart
// ---------------------------------------------------------------------------

#[tokio::test]
async fn a_grant_without_a_turn_start_recovers_on_retry_after_restart() {
    let root = temp_root("run-once");
    let workspace = root.join("workspace");
    let harness = open_at(&root, Script::new(spent_turns(&workspace)));
    spend_round(&harness).await;

    block_turn_start(&root, true);
    let payload = top_up_payload("turn:t1");
    let error = run_turn(&harness, "turn:t2", "submission:top-up-1", payload.clone())
        .await
        .expect_err("the blocked turn start fails the attempt");
    assert!(error.contains("turn start blocked"), "{error}");

    let grants = harness.budget_top_ups();
    assert_eq!(
        grants.len(),
        1,
        "the grant was fsynced before the failed start"
    );
    assert_eq!(grants[0].granted_turn_id, "turn:t2");
    assert!(
        harness
            .store()
            .turn("turn:t2")
            .expect("read turn")
            .is_none(),
        "the failed start left no row in turns"
    );
    drop(harness);
    block_turn_start(&root, false);

    let restarted = open_at(&root, Script::new(retry_turns(&workspace)));
    let report = run_turn(&restarted, "turn:t2", "submission:top-up-1", payload)
        .await
        .expect("a grant with no turn start row is recoverable on retry");
    assert_eq!(report.answer, "追加上限后完成了。");
    assert!(
        restarted
            .store()
            .turn("turn:t2")
            .expect("read turn")
            .is_some(),
        "the retry writes the real turn start row"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread")]
async fn an_rpc_grant_without_a_turn_start_recovers_on_retry_after_restart() {
    let root = temp_root("rpc");
    let workspace = root.join("workspace");
    let harness = open_at(&root, Script::new(spent_turns(&workspace)));
    spend_round(&harness).await;
    let identity = harness.instance_identity();

    block_turn_start(&root, true);
    let payload = top_up_payload("turn:t1");
    let fault = rpc_start_turn(&harness, &identity, "submission:rpc-top-up-1", &payload)
        .expect_err("the blocked turn start fails the RPC start");
    assert!(
        fault.message.contains("turn start blocked"),
        "{}",
        fault.message
    );

    let grants = harness.budget_top_ups();
    assert_eq!(
        grants.len(),
        1,
        "the grant was fsynced before the failed start"
    );
    let orphan_turn = grants[0].granted_turn_id.clone();
    assert!(
        harness
            .store()
            .turn(&orphan_turn)
            .expect("read turn")
            .is_none(),
        "the failed start left no row in turns for {orphan_turn}"
    );
    drop(harness);
    block_turn_start(&root, false);

    let restarted = open_at(&root, Script::new(retry_turns(&workspace)));
    let turn_id = rpc_start_turn(&restarted, &identity, "submission:rpc-top-up-1", &payload)
        .expect("an orphan grant with no turn start row recovers on RPC retry")
        .expect("the retry starts a turn");
    let terminal = wait_for_terminal(&restarted, &identity, &turn_id).await;
    assert_ne!(
        terminal["terminalState"], "budget_exhausted",
        "the recovered grant paid for the retry: {terminal}"
    );
    assert!(
        restarted
            .store()
            .turn(&orphan_turn)
            .expect("read turn")
            .is_some(),
        "the retry ran under the grant's turn id and wrote its start row"
    );
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// ② a grant whose turn started is spent, even without a terminal
// ---------------------------------------------------------------------------

#[tokio::test]
async fn a_grant_with_a_turn_start_row_is_not_granted_again() {
    let root = temp_root("started");
    let workspace = root.join("workspace");
    let harness = open_at(&root, Script::new(spent_turns(&workspace)));
    spend_round(&harness).await;

    block_turn_start(&root, true);
    let payload = top_up_payload("turn:t1");
    run_turn(&harness, "turn:t2", "submission:started-1", payload.clone())
        .await
        .expect_err("the blocked turn start fails the attempt");
    assert_eq!(harness.budget_top_ups().len(), 1);
    drop(harness);
    block_turn_start(&root, false);

    // Record the start row without running the turn: this is the durable fact that the
    // grant bought a turn, and a retry must treat it as spent.
    let writing = open_at(&root, Script::new(retry_turns(&workspace)));
    writing
        .store()
        .record_turn_start(
            &writing.instance_identity(),
            "turn:t2",
            Some("submission:started-1"),
        )
        .expect("record the turn start row");
    drop(writing);

    let restarted = open_at(&root, Script::new(retry_turns(&workspace)));
    let refusal = run_turn(&restarted, "turn:t3", "submission:started-2", payload)
        .await
        .expect_err("a grant whose granted turn has a start row is consumed");
    assert!(refusal.contains("already_granted"), "{refusal}");
    assert_eq!(
        restarted.budget_top_ups().len(),
        1,
        "the refused retry must not append another grant"
    );
    assert!(
        restarted
            .store()
            .turn("turn:t3")
            .expect("read turn")
            .is_none(),
        "the refused retry must not start a turn"
    );
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// ③ the ledger fails closed
// ---------------------------------------------------------------------------

#[tokio::test]
async fn an_unreadable_ledger_refuses_a_top_up_instead_of_acting_empty() {
    let root = temp_root("unreadable");
    let workspace = root.join("workspace");
    let harness = open_at(&root, recovery_script(&workspace));
    spend_round(&harness).await;

    let unreadable = b"\xff\xfe not utf-8\n";
    std::fs::write(ledger_path(&root), unreadable).expect("write unreadable ledger");
    let refusal = run_turn(
        &harness,
        "turn:t2",
        "submission:unreadable-1",
        top_up_payload("turn:t1"),
    )
    .await
    .expect_err("an unreadable ledger must refuse the top-up");
    assert!(refusal.contains("ledger_unreadable"), "{refusal}");
    assert_eq!(
        std::fs::read(ledger_path(&root)).expect("read ledger"),
        unreadable,
        "a refused ask must not append a grant to an unreadable ledger"
    );
    assert!(
        harness
            .store()
            .turn("turn:t2")
            .expect("read turn")
            .is_none(),
        "a refused top-up must not start a turn"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test]
async fn a_malformed_ledger_row_refuses_a_top_up_instead_of_being_skipped() {
    let root = temp_root("malformed");
    let workspace = root.join("workspace");
    let harness = open_at(&root, recovery_script(&workspace));
    spend_round(&harness).await;

    for (index, corrupt) in [
        b"not json\n".as_slice(),
        b"{\"rootTurnId\":\"turn:t1\"}\n".as_slice(),
    ]
    .into_iter()
    .enumerate()
    {
        std::fs::write(ledger_path(&root), corrupt).expect("write malformed ledger");
        let turn = format!("turn:corrupt-{index}");
        let submission = format!("submission:corrupt-{index}");
        let refusal = run_turn(&harness, &turn, &submission, top_up_payload("turn:t1"))
            .await
            .expect_err("a malformed ledger row must refuse the top-up");
        assert!(refusal.contains("ledger_unreadable"), "{refusal}");
        assert_eq!(
            std::fs::read(ledger_path(&root)).expect("read ledger"),
            corrupt,
            "a refused ask must not append a grant beside a malformed row"
        );
        assert!(
            harness.store().turn(&turn).expect("read turn").is_none(),
            "a refused top-up must not start a turn"
        );
    }
    let _ = std::fs::remove_dir_all(&root);
}
