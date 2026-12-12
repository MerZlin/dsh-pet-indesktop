//! **D3**: a spent round may be given **one** budget top-up, and only one.
//!
//! The defect this replaces (`4.5-NO-OMISSION-LEDGER` D3): after `budget_exhausted` the
//! person's only way forward was to open a new round with a new budget — so the ceiling
//! was, in practice, "however often the person clicks". Nothing recorded how much more a
//! round was given, who gave it, or what the ceilings became; `grep 追加预算` had zero
//! product hits because there was no such thing anywhere.
//!
//! The rules these tests pin:
//!
//! * a round that ended `budget_exhausted` can be extended by exactly the amount the
//!   person granted (`requests` + `wallClockMs`), and the extended turn really does get
//!   those requests — the grant is not a label on a second round with the same ceiling;
//! * the grant lands in a durable ledger **before** the turn that spends it starts, and
//!   the row says which round was spent, which round spends the grant, who granted it,
//!   when, how much, and what the two ceilings became;
//! * the round gets **one** top-up. A second ask — whether it names the original round or
//!   the turn the first grant paid for — is refused, and the refusal names the first
//!   grant. That is what keeps "追加" from becoming "永不耗尽";
//! * a round that did not stop on its budget has nothing to extend, and a process may not
//!   raise its own ceiling.

use std::path::PathBuf;
use std::sync::Arc;

use serde_json::{json, Value};

use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::event::TerminalState;
use pet_kernel::ports::PermissionMode;
use pet_kernel::CancelToken;
use pet_loop::{ApprovalDecision, NullDisplay, ScriptedBroker, SharedSteering, TurnControl};
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};

/// The round's own ceiling in these fixtures. Two requests is enough to spend it: the
/// second round is the last work request, and the wrap-up that follows is the one request
/// a spent round is always allowed.
const ROUND_REQUESTS: u64 = 2;

/// What the person grants: the loop's own default size.
const TOP_UP: (u64, u64) = (8, 10 * 60 * 1000);

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "h0-w66-top-up-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

/// One tool round that reads a file which really exists in the fixture workspace.
fn read_round(workspace: &std::path::Path, name: &str) -> ScriptedTurn {
    let path = workspace.join(name);
    std::fs::write(&path, format!("{name} contents")).expect("fixture file");
    ScriptedTurn::tool_use(vec![ScriptedToolCall {
        name: "fs.read".to_string(),
        arguments: json!({"path": pet_kernel::paths::display_path(&path)}),
        delay_ms: None,
    }])
}

struct Fixture {
    root: PathBuf,
    harness: Harness,
    provider: Arc<ScriptedProvider>,
}

impl Fixture {
    fn new(label: &str, script: Script) -> Fixture {
        let root = temp_root(label);
        let workspace = root.join("workspace");
        let provider = Arc::new(ScriptedProvider::new(script));
        // The store lives under `<root>/store`; the top-up ledger is a sibling of it, so a
        // test can read the durable row without opening anything.
        let mut config = HarnessConfig::new(root.join("store"), &workspace);
        config.profile_id = "profile:h0-w66".to_string();
        config.workflow = ApprovalPolicy::Allow;
        config.loop_config.mode = PermissionMode::Interactive;
        config.loop_config.interactive = true;
        config.loop_config.ui_available = true;
        config.loop_config.budget.max_model_requests = ROUND_REQUESTS;
        // The token gate stays derived, which is the default deployment: a grant then moves
        // it through the request count instead of rewriting a number nobody stated.
        config.loop_config.budget.max_tokens = None;
        let harness = Harness::open(config)
            .expect("the harness opens")
            .with_provider(provider.clone());
        Fixture {
            root,
            harness,
            provider,
        }
    }

    fn control(&self) -> TurnControl {
        TurnControl {
            cancel: CancelToken::new(),
            display: Arc::new(NullDisplay),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        }
    }

    fn identity(&self, turn: &str) -> pet_kernel::Identity {
        self.harness.instance_identity().with_turn(turn)
    }

    async fn run(
        &self,
        turn: &str,
        submission: &str,
        payload: Value,
    ) -> Result<pet_loop::TurnReport, String> {
        self.harness
            .run_once(self.identity(turn), submission, &payload, self.control())
            .await
    }

    /// The payload a product sends when the person clicks the top-up action.
    fn top_up_payload(stopped_turn: &str, requests: u64, wall_clock_ms: u64) -> Value {
        json!({
            "text": "接着把刚才那一轮做完",
            "budgetTopUp": {
                "stoppedTurnId": stopped_turn,
                "requestedBy": "user",
                "requests": requests,
                "wallClockMs": wall_clock_ms,
            },
        })
    }

    fn ledger_text(&self) -> String {
        std::fs::read_to_string(self.root.join("store").join("budget-top-up.jsonl"))
            .unwrap_or_default()
    }

    fn cleanup(&self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

/// A spent round: two work requests and the wrap-up, then nothing.
fn spent_round_script(workspace: &std::path::Path) -> Script {
    let mut turns = vec![
        read_round(workspace, "a.txt"),
        read_round(workspace, "b.txt"),
    ];
    turns.push(ScriptedTurn::text("预算用完了，先把做到的说到这里。"));
    Script::new(turns)
}

// ---------------------------------------------------------------------------
// ① the grant really buys requests
// ---------------------------------------------------------------------------

/// The heart of D3: the topped-up round gets the requests the person granted.
///
/// The script after the spent round is **five** tool rounds and an answer — six requests
/// against a two-request ceiling. With the grant the turn reaches its answer; without it
/// the turn stops on the same ceiling it stopped on before, which is exactly what the
/// product used to be stuck with.
#[tokio::test]
async fn a_topped_up_round_really_gets_the_requests_that_were_granted() {
    let root = temp_root("spend");
    let workspace = root.join("workspace");
    let mut turns = vec![
        read_round(&workspace, "a.txt"),
        read_round(&workspace, "b.txt"),
    ];
    turns.push(ScriptedTurn::text("预算用完了，先把做到的说到这里。"));
    for index in 0..5 {
        turns.push(read_round(&workspace, &format!("more{index}.txt")));
    }
    turns.push(ScriptedTurn::text("全部做完了。"));
    let fixture = Fixture::new("spend", Script::new(turns));

    let first = fixture
        .run(
            "turn:t1",
            "submission:top-up-1",
            json!({"text": "把这几份文件读完"}),
        )
        .await
        .expect("the first round runs");
    assert_eq!(
        first.terminal_state,
        TerminalState::BudgetExhausted,
        "the fixture's round has to spend its budget first"
    );
    assert_eq!(
        first.model_calls,
        ROUND_REQUESTS + 1,
        "two work requests plus the wrap-up"
    );

    let second = fixture
        .run(
            "turn:t2",
            "submission:top-up-2",
            Fixture::top_up_payload("turn:t1", TOP_UP.0, TOP_UP.1),
        )
        .await
        .expect("the topped-up round runs");
    assert_ne!(
        second.terminal_state,
        TerminalState::BudgetExhausted,
        "the topped-up round must not stop on the ceiling it was just granted more of"
    );
    assert_eq!(second.answer, "全部做完了。");
    assert!(
        second.model_calls > ROUND_REQUESTS + 1,
        "the grant is only real if the turn spent more than the round's own ceiling: {}",
        second.model_calls
    );
    assert_eq!(
        fixture.provider.call_count() as u64,
        first.model_calls + second.model_calls,
        "every request the two turns made was served by the scripted endpoint"
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// ② the record
// ---------------------------------------------------------------------------

/// The durable row: who granted what, when, and what the ceilings became.
///
/// Read from the file, not from memory — the ledger is the thing a restart has to be able
/// to consult, and a row that only exists in a process is not a record.
#[tokio::test]
async fn the_grant_is_written_down_before_it_is_spent_and_says_what_changed() {
    let root = temp_root("ledger");
    let workspace = root.join("workspace");
    let fixture = Fixture::new("ledger", spent_round_script(&workspace));

    fixture
        .run("turn:t1", "submission:ledger-1", json!({"text": "读一遍"}))
        .await
        .expect("spent round");
    assert_eq!(
        fixture.ledger_text(),
        "",
        "no top-up was asked for, so there is nothing to record"
    );

    fixture
        .run(
            "turn:t2",
            "submission:ledger-2",
            Fixture::top_up_payload("turn:t1", TOP_UP.0, TOP_UP.1),
        )
        .await
        .expect("topped-up round");

    let grants = fixture.harness.budget_top_ups();
    assert_eq!(
        grants.len(),
        1,
        "one grant, one row: {:?}",
        fixture.ledger_text()
    );
    let grant = &grants[0];
    assert_eq!(grant.root_turn_id, "turn:t1");
    assert_eq!(grant.stopped_turn_id, "turn:t1");
    assert_eq!(
        grant.granted_turn_id, "turn:t2",
        "the row has to name the turn that spends the grant"
    );
    assert_eq!(grant.requested_by, "user");
    assert!(!grant.granted_at.trim().is_empty(), "when it was granted");
    assert_eq!((grant.requests, grant.wall_clock_ms), TOP_UP);
    assert_eq!(grant.max_model_requests_before, ROUND_REQUESTS);
    assert_eq!(
        grant.max_model_requests_after,
        ROUND_REQUESTS + TOP_UP.0,
        "the record says what the ceiling became"
    );
    assert_eq!(
        grant.max_wall_clock_ms_after,
        grant.max_wall_clock_ms_before + TOP_UP.1
    );
    assert!(
        grant.token_ceiling_derived,
        "a derived token gate moves with the request count; the row says which case it was"
    );

    // The row is on disk as a JSON line, and it is the same object the accessor returns.
    let raw = fixture.ledger_text();
    assert_eq!(raw.lines().count(), 1, "{raw}");
    let parsed: Value = serde_json::from_str(raw.trim()).expect("one JSON line");
    assert_eq!(parsed["grantedTurnId"], "turn:t2");
    assert_eq!(parsed["requests"], TOP_UP.0);
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// ③ one per round
// ---------------------------------------------------------------------------

/// The round gets one top-up, and the second ask says when the first was granted.
///
/// Both directions matter: asking again for the original round, and asking for the turn
/// the first grant paid for. The second is the shape "never runs out" would take.
#[tokio::test]
async fn the_second_ask_for_the_same_round_is_refused_with_the_first_grant_named() {
    let root = temp_root("second");
    let workspace = root.join("workspace");
    let mut turns = vec![
        read_round(&workspace, "a.txt"),
        read_round(&workspace, "b.txt"),
    ];
    turns.push(ScriptedTurn::text("预算用完了。"));
    // The topped-up round spends its grant too: ten requests are enough for this.
    for index in 0..10 {
        turns.push(read_round(&workspace, &format!("again{index}.txt")));
    }
    turns.push(ScriptedTurn::text("又用完了。"));
    let fixture = Fixture::new("second", Script::new(turns));

    fixture
        .run("turn:t1", "submission:second-1", json!({"text": "读一遍"}))
        .await
        .expect("spent round");
    let topped = fixture
        .run(
            "turn:t2",
            "submission:second-2",
            Fixture::top_up_payload("turn:t1", TOP_UP.0, TOP_UP.1),
        )
        .await
        .expect("topped-up round");
    assert_eq!(topped.terminal_state, TerminalState::BudgetExhausted);

    // (a) naming the round the grant paid for — the "keep clicking" shape.
    let refusal = fixture
        .run(
            "turn:t3",
            "submission:second-3",
            Fixture::top_up_payload("turn:t2", TOP_UP.0, TOP_UP.1),
        )
        .await
        .expect_err("a round that was itself a top-up may not be topped up again");
    assert!(refusal.contains("already_granted"), "{refusal}");
    assert!(
        refusal.contains("turn:t1"),
        "the first grant is named: {refusal}"
    );

    // (b) naming the original round again — the same fact, one round later.
    let again = fixture
        .run(
            "turn:t4",
            "submission:second-4",
            Fixture::top_up_payload("turn:t1", TOP_UP.0, TOP_UP.1),
        )
        .await
        .expect_err("the round's one top-up is spent");
    assert!(again.contains("already_granted"), "{again}");

    assert_eq!(
        fixture.harness.budget_top_ups().len(),
        1,
        "a refused ask must not leave a row behind"
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// ④ the ask has to be legitimate
// ---------------------------------------------------------------------------

/// A round that finished normally has no spent budget, so a "top-up" of it would be a new
/// round wearing the old one's name.
#[tokio::test]
async fn a_round_that_did_not_spend_its_budget_has_nothing_to_extend() {
    let fixture = Fixture::new(
        "finished",
        Script::new(vec![ScriptedTurn::text("直接答完了。")]),
    );
    let report = fixture
        .run(
            "turn:t1",
            "submission:finished-1",
            json!({"text": "答一句"}),
        )
        .await
        .expect("an unhurried round");
    assert_ne!(report.terminal_state, TerminalState::BudgetExhausted);

    let refusal = fixture
        .run(
            "turn:t2",
            "submission:finished-2",
            Fixture::top_up_payload("turn:t1", TOP_UP.0, TOP_UP.1),
        )
        .await
        .expect_err("nothing was spent");
    assert!(refusal.contains("not_budget_stopped"), "{refusal}");
    assert_eq!(fixture.ledger_text(), "");
    fixture.cleanup();
}

/// A ceiling only the person paying may raise, and only by an amount this build accepts.
#[tokio::test]
async fn only_a_person_may_grant_a_top_up_and_the_ask_is_bounded() {
    let root = temp_root("bounds");
    let workspace = root.join("workspace");
    let fixture = Fixture::new("bounds", spent_round_script(&workspace));
    fixture
        .run("turn:t1", "submission:bounds-1", json!({"text": "读一遍"}))
        .await
        .expect("spent round");

    let by_process = fixture
        .run(
            "turn:t2",
            "submission:bounds-2",
            json!({
                "text": "接着做",
                "budgetTopUp": {
                    "stoppedTurnId": "turn:t1",
                    "requestedBy": "harness",
                    "requests": 8,
                    "wallClockMs": 600_000,
                },
            }),
        )
        .await
        .expect_err("a process may not raise its own ceiling");
    assert!(by_process.contains("not_requested_by_user"), "{by_process}");

    let oversized = fixture
        .run(
            "turn:t3",
            "submission:bounds-3",
            Fixture::top_up_payload("turn:t1", 10_000, 600_000),
        )
        .await
        .expect_err("a grant bigger than the ceiling it extends is a new budget");
    assert!(oversized.contains("requests_too_large"), "{oversized}");

    let unstated = fixture
        .run(
            "turn:t4",
            "submission:bounds-4",
            json!({"text": "接着做", "budgetTopUp": {"requestedBy": "user",
                                                   "requests": 8, "wallClockMs": 600_000}}),
        )
        .await
        .expect_err("a top-up extends one named round");
    assert!(unstated.contains("stoppedTurnId"), "{unstated}");
    assert_eq!(
        fixture.ledger_text(),
        "",
        "no refused ask is recorded as a grant"
    );
    fixture.cleanup();
}
