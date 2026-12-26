//! Default budgets have no fixed request ceiling and no implicit whole-turn token ceiling.
//!
//! The regression this pins: a normal long task used to be stopped by a build default
//! request count (`--max-requests 128` from the product, 32 in `BudgetConfig`) and the
//! token gate was derived as `context_window * max_model_requests`, so a long turn was cut
//! by counts unrelated to what it was doing. Explicit `--max-requests N` and
//! `--budget-tokens N` remain real gates.

use std::path::{Path, PathBuf};
use std::sync::Arc;

use serde_json::{json, Value};

use pet_kernel::event::{Category, EventEnvelope, TerminalState};
use pet_kernel::ports::{ModelLimits, PermissionMode};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering,
    TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_store::{Store, StoreOptions};

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

struct Fixture {
    root: PathBuf,
    store: Store,
    provider: Arc<ScriptedProvider>,
    identity: Identity,
    workspace: PathBuf,
}

impl Fixture {
    fn new(label: &str, build: impl FnOnce(&Path) -> Script) -> Fixture {
        let root = std::env::temp_dir().join(format!(
            "pet-budget-defaults-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        let store = Store::open(StoreOptions::new(
            root.join("store"),
            "profile:test",
            "instance:budget-defaults",
            1,
        ))
        .expect("store opens");
        let script = build(&workspace);
        Fixture {
            root,
            store,
            provider: Arc::new(ScriptedProvider::new(script)),
            identity: Identity::new(
                "profile:test",
                "instance:budget-defaults",
                1,
                "backend:local-harness",
                "session:s1",
                "branch:b1",
            )
            .with_turn("turn:t1"),
            workspace,
        }
    }

    fn cleanup(self) {
        drop(self.store);
        let _ = std::fs::remove_dir_all(&self.root);
    }

    fn runner(&self, tweak: impl FnOnce(&mut LoopConfig)) -> TurnRunner {
        let mut config = LoopConfig {
            provider_id: self.provider.script().provider_id.clone(),
            model_id: self.provider.script().model_id.clone(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            ..LoopConfig::default()
        };
        tweak(&mut config);
        TurnRunner::new(
            self.store.clone(),
            self.provider.clone(),
            pet_tools::registry(&self.workspace),
            PolicyConfig::for_workspace(&display(&self.workspace), 1)
                .journal_root(&display(&self.root.join("store"))),
            Arc::new(ProcessVerifier::new()),
            config,
        )
    }

    fn control(&self) -> TurnControl {
        TurnControl {
            cancel: CancelToken::new(),
            display: Arc::new(NullDisplay),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        }
    }

    fn request(&self, text: &str) -> TurnRequest {
        let payload = json!({"text": text});
        let dedup = DedupKey::from_identity(&self.identity, "submission:sub1");
        let receipt = match self
            .store
            .accept_submission(&dedup, &payload, "receipt:r1", None)
            .expect("accept")
        {
            AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
            AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
        };
        TurnRequest {
            identity: self.identity.clone(),
            submission_id: "submission:sub1".to_string(),
            receipt,
            payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
            intent_kind: pet_kernel::IntentKind::UserMessage,
            source_kind: None,
            host_system: None,
            content: text.to_string(),
            verification: None,
            attachments: Vec::new(),
        }
    }

    async fn run(&self, text: &str, tweak: impl FnOnce(&mut LoopConfig)) -> pet_loop::TurnReport {
        self.runner(tweak)
            .run_turn(self.request(text), self.control())
            .await
            .expect("the turn runs")
    }

    fn events(&self) -> Vec<EventEnvelope> {
        self.store
            .read_all_events("session:s1", "branch:b1")
            .expect("read events")
    }

    fn blob(&self, reference: &Value) -> Value {
        let digest = reference
            .get("digest")
            .and_then(Value::as_str)
            .expect("a blob reference");
        let bytes = self.store.get_blob(digest).expect("blob reads back");
        serde_json::from_slice(&bytes).expect("blob is JSON")
    }
}

fn distinct_read(workspace: &Path, index: usize) -> ScriptedTurn {
    let path = workspace.join(format!("note-{index}.txt"));
    std::fs::write(&path, format!("distinct body {index}")).expect("fixture file");
    ScriptedTurn::tool_use(vec![ScriptedToolCall {
        name: "fs.read".to_string(),
        arguments: json!({"path": display(&path)}),
        delay_ms: None,
    }])
}

/// 150 distinct work requests plus the answer: with no `--max-requests` and no
/// `--budget-tokens`, neither a fixed request count nor a derived token ceiling stops it.
///
/// The reported usage adds up to more than the old derived ceiling (32 * 131_072 = 4 194 304
/// tokens) so a reintroduced implicit token gate would fail this test too.
#[tokio::test(flavor = "multi_thread")]
async fn a_long_turn_without_explicit_budgets_is_not_stopped_by_request_or_token_count() {
    const WORK_REQUESTS: usize = 150;
    let fixture = Fixture::new("long", |workspace| {
        let mut turns: Vec<ScriptedTurn> = (0..WORK_REQUESTS)
            .map(|index| distinct_read(workspace, index))
            .collect();
        turns.push(ScriptedTurn::text("read all 150 notes"));
        let mut script = Script::new(turns).with_limits(ModelLimits {
            context_window: 131_072,
            max_output_tokens: 8_192,
        });
        for turn in script.turns.iter_mut() {
            turn.input_tokens = Some(40_000);
            turn.output_tokens = Some(1_000);
        }
        script
    });

    let report = fixture
        .run("read 150 notes and answer", |config| {
            assert_eq!(config.budget.max_model_requests, None);
            assert_eq!(config.budget.max_tokens, None);
            config.environment_tail = false;
        })
        .await;

    assert_eq!(
        report.model_calls as usize,
        WORK_REQUESTS + 1,
        "every distinct request and the final answer were made: {:?}",
        report.reason_codes
    );
    assert_eq!(fixture.provider.call_count(), WORK_REQUESTS + 1);
    assert_eq!(report.tool_executions as usize, WORK_REQUESTS);
    assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    assert!(
        report
            .reason_codes
            .iter()
            .all(|code| !code.code.starts_with("budget_")),
        "no budget gate fired on a turn with no explicit budget: {:?}",
        report.reason_codes
    );
    let spent = report.tokens_measured + report.tokens_estimated;
    assert!(
        spent > 32 * 131_072,
        "the fixture must exceed the old derived ceiling: spent {spent}"
    );
    fixture.cleanup();
}

/// The shape stop still produces a budget snapshot with the default unbounded budgets:
/// `modelRequests.budget` is `null` (not `0`).
#[tokio::test(flavor = "multi_thread")]
async fn a_default_budget_snapshot_serializes_no_request_ceiling_as_null() {
    let fixture = Fixture::new("snapshot", |workspace| {
        let file = workspace.join("input.txt");
        std::fs::write(&file, "one answer\n").expect("input file");
        let read_again = || {
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.read".to_string(),
                arguments: json!({"path": display(&file)}),
                delay_ms: None,
            }])
        };
        Script::new(vec![
            read_again(),
            read_again(),
            read_again(),
            read_again(),
            ScriptedTurn::text("done"),
        ])
    });

    let report = fixture
        .run("read the same file repeatedly", |config| {
            assert_eq!(config.budget.max_model_requests, None);
            assert_eq!(config.budget.max_tokens, None);
            config.progress.max_repeats = 3;
            config.progress.repeat_warning_thresholds.clear();
        })
        .await;
    assert_eq!(report.terminal_state, TerminalState::BudgetExhausted);
    assert_eq!(report.reason_codes[0].code, "budget_repeat_fingerprint");

    let terminal = fixture
        .events()
        .into_iter()
        .find(|event| event.category == Category::TurnTerminal)
        .expect("terminal event")
        .payload;
    let snapshot = fixture.blob(
        terminal
            .get("budgetSnapshotRef")
            .filter(|value| !value.is_null())
            .expect("a shape stop writes a budget snapshot"),
    );
    assert_eq!(
        snapshot["budgetMeasurement"]["measured"]["modelRequests"]["budget"],
        Value::Null,
        "no request ceiling is serialized as null, not 0: {snapshot}"
    );
    assert_eq!(
        snapshot["budgetMeasurement"]["measured"]["tokens"]["budget"], 0,
        "the closed snapshot schema types tokens.budget as a number; 0 states no token ceiling"
    );
    assert_eq!(
        snapshot["budgetMeasurement"]["trigger"]["dimension"],
        "repeat_fingerprint"
    );
    fixture.cleanup();
}
