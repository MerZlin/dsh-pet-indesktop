//! An empty completion is its own fact, and the one it is allowed is bounded.
//!
//! Upstream classifies a completed response with no content as `EMPTY_RESPONSE` and puts
//! it in the default retry set (`dsh` `packages/llm/llm/src/error.ts:42`,
//! `llm-pi-ai/src/stream.ts:104`, `llm/src/retry-policy.ts:19`). The classification is
//! borrowed; the retry is bounded by this turn's own state
//! (`evidence/45/D4.5-ASTRA-DECISIONS-2026-11-13.md` §A4/A5):
//!
//! * at most two more requests per class, only when nothing irreversible happened, the
//!   turn was not cancelled and the request ceiling still allows one;
//! * whether a tool already ran does **not** gate the re-ask (2026-12-18): an empty
//!   completion produced nothing, so asking again replays nothing. The old
//!   `tool_executions == 0` clause made the recovery dead in every long turn and let a
//!   transient provider silence end the turn (real runs S2/S4/S5);
//! * after a clean tool run an empty completion is delivered as the local summary
//!   ("Ran N tool operations; the model stopped without a summary.") — that branch runs
//!   before the retry check (the two tool tests below);
//! * never past the ceiling, never for a reasoning-only answer — that one has its own
//!   code and its own meaning;
//! * the requests it costs are real rows in the turn's usage ledger, so the retry count
//!   is countable in the record instead of being a story.

use std::path::{Path, PathBuf};
use std::sync::Arc;

use serde_json::json;

use pet_kernel::event::{Category, EventEnvelope, TerminalState};
use pet_kernel::ports::{PermissionMode, VerifyMode};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity, VerifySpec};
use pet_loop::{
    ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering,
    TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_store::{Store, StoreOptions};

struct Fixture {
    root: PathBuf,
    store: Store,
    provider: Arc<ScriptedProvider>,
    identity: Identity,
    workspace: PathBuf,
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

impl Fixture {
    fn new(label: &str, build: impl FnOnce(&Path) -> Vec<ScriptedTurn>) -> Fixture {
        let root = std::env::temp_dir().join(format!(
            "pet-empty-response-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        let store = Store::open(StoreOptions::new(
            root.join("store"),
            "profile:test",
            "instance:empty-response",
            1,
        ))
        .expect("store opens");
        let turns = build(&workspace);
        Fixture {
            root,
            store,
            provider: Arc::new(ScriptedProvider::new(Script::new(turns))),
            identity: Identity::new(
                "profile:test",
                "instance:empty-response",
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

    async fn run(
        &self,
        text: &str,
        verified: bool,
        tweak: impl FnOnce(&mut LoopConfig),
    ) -> pet_loop::TurnReport {
        let (payload, spec) = if verified {
            let argv: Vec<String> = if cfg!(windows) {
                ["cmd", "/c", "exit 0"]
            } else {
                ["sh", "-c", "exit 0"]
            }
            .iter()
            .map(|part| part.to_string())
            .collect();
            let spec = VerifySpec {
                mode: VerifyMode::Command,
                command: argv.clone(),
                cwd: self.workspace.clone(),
                expect_exit_code: 0,
                expect_file: None,
                expect_digest: None,
                artifacts: Vec::new(),
            };
            (
                json!({
                    "text": text,
                    "verification": {"command": argv, "cwd": display(&self.workspace), "expectExitCode": 0},
                }),
                Some(spec),
            )
        } else {
            (json!({"text": text}), None)
        };
        let dedup = DedupKey::from_identity(&self.identity, "submission:sub1");
        let receipt = match self
            .store
            .accept_submission(&dedup, &payload, "receipt:r1", None)
            .expect("accept")
        {
            AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
            AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
        };
        let request = TurnRequest {
            identity: self.identity.clone(),
            submission_id: "submission:sub1".to_string(),
            receipt,
            payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
            intent_kind: pet_kernel::IntentKind::UserMessage,
            source_kind: None,
            host_system: None,
            content: text.to_string(),
            verification: spec,
            attachments: Vec::new(),
        };
        let mut config = LoopConfig {
            provider_id: self.provider.script().provider_id.clone(),
            model_id: self.provider.script().model_id.clone(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            ..LoopConfig::default()
        };
        config.budget.max_tokens = None;
        tweak(&mut config);
        let runner = TurnRunner::new(
            self.store.clone(),
            self.provider.clone(),
            pet_tools::registry(&self.workspace),
            PolicyConfig::for_workspace(&display(&self.workspace), 1)
                .journal_root(&display(&self.root.join("store"))),
            Arc::new(ProcessVerifier::new()),
            config,
        );
        runner
            .run_turn(
                request,
                TurnControl {
                    cancel: CancelToken::new(),
                    display: Arc::new(NullDisplay),
                    approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
                    steering: Arc::new(SharedSteering::new()),
                },
            )
            .await
            .expect("the turn runs")
    }

    fn events(&self) -> Vec<EventEnvelope> {
        self.store
            .read_all_events("session:s1", "branch:b1")
            .expect("read events")
    }

    fn tool_calls(&self) -> usize {
        self.events()
            .into_iter()
            .filter(|event| event.category == Category::ToolCall)
            .count()
    }
}

/// The empty completion arrives on a turn that has done nothing yet. One retry is
/// allowed — and the record shows exactly two requests, not one.
#[tokio::test(flavor = "multi_thread")]
async fn an_empty_completion_with_nothing_dispatched_is_asked_once_more() {
    let fixture = Fixture::new("retry", |_workspace| {
        vec![
            ScriptedTurn::text(""),
            ScriptedTurn::text("the answer, second time"),
        ]
    });
    let report = fixture
        .run("say something", true, |config| {
            config.budget.max_model_requests = Some(4);
        })
        .await;

    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.answer, "the answer, second time");
    assert_eq!(
        fixture.provider.call_count(),
        2,
        "the retry is a real request"
    );
    assert_eq!(
        report.request_usage.len(),
        2,
        "the retry is a row in the turn's own ledger, not a hidden second attempt"
    );
    let detail = report
        .reason_codes
        .iter()
        .filter_map(|code| code.detail.clone())
        .collect::<Vec<_>>()
        .join(" ");
    assert!(
        detail.contains("retry") || detail.contains("empty"),
        "the record has to say a retry happened: {detail}"
    );
    fixture.cleanup();
}

/// A tool already ran cleanly: the empty completion is the "stopped without a summary"
/// delivery (DeliveredUnverified with the local summary), not a retry — the delivery
/// branch runs before the retry check. (2026-12-18: the `tool_executions == 0` gate that
/// used to sit in front of the retry check is gone; the delivery is unchanged.)
#[tokio::test(flavor = "multi_thread")]
async fn an_empty_completion_after_a_tool_ran_is_not_retried() {
    let fixture = Fixture::new("after-tool", |workspace| {
        let file = workspace.join("note.txt");
        vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.write".to_string(),
                arguments: json!({"path": display(&file), "content": "written"}),
                delay_ms: None,
            }]),
            ScriptedTurn::text(""),
        ]
    });
    let report = fixture
        .run("write note.txt", false, |config| {
            config.budget.max_model_requests = Some(8);
        })
        .await;

    assert_eq!(
        fixture.provider.call_count(),
        2,
        "the work request and the empty one: no third request after a side effect"
    );
    assert_eq!(report.tool_executions, 1);
    fixture.cleanup();
}

/// A tool already ran and failed (the operation is known, not clean): the empty completion
/// is now asked again once — the gate no longer refuses on `tool_executions > 0`, and a
/// failed read left nothing to replay (2026-12-18).
#[tokio::test(flavor = "multi_thread")]
async fn an_empty_completion_after_a_failed_tool_is_asked_again_once() {
    let fixture = Fixture::new("after-failed-tool", |workspace| {
        vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.read".to_string(),
                arguments: json!({"path": display(&workspace.join("missing.txt"))}),
                delay_ms: None,
            }]),
            ScriptedTurn::text(""),
            ScriptedTurn::text("the answer, after the failed tool"),
        ]
    });
    let report = fixture
        .run("read missing.txt", false, |config| {
            config.budget.max_model_requests = Some(8);
        })
        .await;

    assert_eq!(
        fixture.provider.call_count(),
        3,
        "the failed tool round, the empty completion, and the one bounded re-ask"
    );
    assert_eq!(report.tool_executions, 1);
    assert_eq!(report.answer, "the answer, after the failed tool");
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_turn_that_already_succeeded_does_not_end_as_empty_response() {
    let fixture = Fixture::new("deliver-after-tool", |workspace| {
        vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.write".to_string(),
                arguments: json!({"path": display(&workspace.join("answer.txt")), "content": "written"}),
                delay_ms: None,
            }]),
            ScriptedTurn::text(""),
        ]
    });
    let report = fixture
        .run("write answer.txt", false, |config| {
            config.budget.max_model_requests = Some(8);
        })
        .await;

    assert_eq!(
        std::fs::read_to_string(fixture.workspace.join("answer.txt")).expect("tool wrote the file"),
        "written"
    );
    assert_eq!(report.tool_executions, 1);
    assert_eq!(
        fixture.provider.call_count(),
        2,
        "one request dispatched the tool and exactly one followed it"
    );
    assert_eq!(report.request_usage.len(), 2);
    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.exit_code, 5);
    assert!(report
        .reason_codes
        .iter()
        .all(|code| code.code != "empty_response"));
    assert_eq!(
        report.answer,
        "Ran 1 tool operation; the model stopped without a summary."
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_turn_without_tools_fails_after_two_empty_retries() {
    let fixture = Fixture::new("retry-still-empty", |_| {
        vec![ScriptedTurn::text(""), ScriptedTurn::text("")]
    });
    let report = fixture.run("say something", false, |_| {}).await;

    assert_eq!(
        fixture.provider.call_count(),
        3,
        "the original request plus two bounded empty-completion retries"
    );
    assert_eq!(report.request_usage.len(), 3);
    assert_eq!(fixture.tool_calls(), 0);
    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(report.reason_codes[0].code, "empty_response");
    let detail = report.reason_codes[0].detail.clone().unwrap_or_default();
    assert!(
        detail.contains("2 retries were already issued"),
        "the record states the retry allowance was spent: {detail}"
    );
    fixture.cleanup();
}

/// An empty completion on the round that also reaches the request ceiling.
///
/// The ceiling is checked before the empty completion is classified, so this turn ends
/// on the budget's own single wrap-up rather than on a retry: no path in this loop makes
/// two requests out of one empty answer, and the ceiling is still the thing that decides
/// there is room for at most one more.
#[tokio::test(flavor = "multi_thread")]
async fn an_empty_completion_at_the_request_ceiling_gets_no_retry() {
    let fixture = Fixture::new("ceiling", |_workspace| {
        vec![ScriptedTurn::text(""), ScriptedTurn::text("also empty")]
    });
    let report = fixture
        .run("say something", false, |config| {
            config.budget.max_model_requests = Some(1);
        })
        .await;

    assert_eq!(report.terminal_state, TerminalState::BudgetExhausted);
    assert_eq!(report.reason_codes[0].code, "budget_user_limit");
    assert_ne!(report.terminal_state, TerminalState::Completed);
    assert_eq!(
        fixture.provider.call_count(),
        2,
        "the round against the ceiling, and the budget's one wrap-up — no third request"
    );
    fixture.cleanup();
}

/// Reasoning without text is a different shape and keeps its own code: the model did say
/// something, it just was not an answer. Retrying it would spend a request on the same
/// prompt that produced it.
#[tokio::test(flavor = "multi_thread")]
async fn reasoning_without_text_keeps_its_own_code_and_is_not_retried() {
    let fixture = Fixture::new("reasoning-only", |_workspace| {
        let mut turn = ScriptedTurn::text("");
        turn.reasoning = "considered the question at length".to_string();
        vec![turn, ScriptedTurn::text("unreachable")]
    });
    let report = fixture
        .run("say something", false, |config| {
            config.budget.max_model_requests = Some(8);
        })
        .await;

    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(
        report.reason_codes[0].code, "reasoning_only_no_text",
        "{:?}",
        report.reason_codes
    );
    assert_eq!(
        fixture.provider.call_count(),
        1,
        "reasoning is an answer the model gave; it is not an empty completion"
    );
    assert_eq!(fixture.tool_calls(), 0);
    fixture.cleanup();
}
