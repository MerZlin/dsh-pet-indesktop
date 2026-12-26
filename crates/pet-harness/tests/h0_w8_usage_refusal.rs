//! **W8-BUDGET ①**: a request the endpoint answered with *no body at all* is not a
//! request whose cost this build can estimate.
//!
//! The shape comes from the real coding/docs batches (`evidence/45/H0-D-REAL-CODING`
//! §7.2, `H0-D-REAL-DOCS-DATA` §4.4): a turn spends its whole request budget on work,
//! then makes the one no-tools wrap-up request the budget rules allow. A caller-side
//! guard that enforces the same request ceiling answers that request with a status line
//! and no provider body. The turn is fine — its artifacts verified and it completed —
//! but the ledger said three things it should not have:
//!
//! * it charged an **estimate** for a request that produced nothing to estimate
//!   (`tokensEstimated = 17,714` in `T01c-1`, `32,847`/`34,924`/`38,114` in REAL2);
//! * that charge travelled in the same number a served-but-unreported request uses, so
//!   a reader could not tell "the provider answered and said nothing about cost" from
//!   "the endpoint answered nothing at all";
//! * nothing in the turn's own summary named the refused request as a refusal.
//!
//! Rules this pins: an estimate is a claim about a request the endpoint *served*
//! (`contracts/context.md` T3, L6 — an absence is explicit, never a measured zero). A
//! request with no provider body is an absence whose cost is *reserved* against the
//! budget, in its own number and its own list, and the reservation never enters the
//! estimated total.
//!
//! The reservation is not a licence to spend: the token gate still charges it (that is
//! the whole reason the estimate existed), which the control test below pins.

use std::collections::VecDeque;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use serde_json::json;

use pet_kernel::event::{FinishReason, TerminalState};
use pet_kernel::ports::{
    BoxFut, ModelLimits, Provider, ProviderError, ProviderErrorClass, ProviderOutcome,
    ProviderRequest, ProviderSink, ToolCallDraft, Usage, USAGE_MISSING_PROVIDER_DID_NOT_REPORT,
};
use pet_kernel::{
    AcceptOutcome, AcceptanceReceipt, CancelToken, DedupKey, Identity, IntentKind, VerifyMode,
    VerifySpec,
};
use pet_loop::{
    ApprovalDecision, LoopConfig, ProcessVerifier, ScriptedBroker, SharedSteering, TurnControl,
    TurnReport, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_store::{Store, StoreOptions};

const TEST_LIMITS: ModelLimits = ModelLimits {
    context_window: 131_072,
    max_output_tokens: 8_192,
};

// ---------------------------------------------------------------------------
// A provider whose every answer — including its absence — is stated by the test
// ---------------------------------------------------------------------------

/// Boxed because the two shapes differ by two orders of magnitude and only one of them
/// carries anything (the same reason `usage_accounting.rs`'s scripted steps are values,
/// not fat variants).
enum Step {
    Answer(Box<ProviderOutcome>),
    /// The endpoint answered with a status line and **no body**: `stage` stays `None`,
    /// which is exactly what the real 503 from an interposed guard looks like to this
    /// build (`ProviderError::usage_for_ledger` → `http_error_no_body`).
    NoBody,
}

struct ScriptedProvider {
    steps: Mutex<VecDeque<Step>>,
    calls: AtomicU64,
}

impl ScriptedProvider {
    fn new(steps: Vec<Step>) -> ScriptedProvider {
        ScriptedProvider {
            steps: Mutex::new(steps.into()),
            calls: AtomicU64::new(0),
        }
    }

    fn calls(&self) -> u64 {
        self.calls.load(Ordering::SeqCst)
    }
}

impl Provider for ScriptedProvider {
    fn provider_id(&self) -> &str {
        "test-w8-refusal"
    }

    fn default_model_id(&self) -> &str {
        "test-w8-refusal-model"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(TEST_LIMITS)
    }

    fn stream<'a>(
        &'a self,
        _request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            if cancel.is_cancelled() {
                return Err(ProviderError::cancelled());
            }
            self.calls.fetch_add(1, Ordering::SeqCst);
            let step = self
                .steps
                .lock()
                .expect("steps")
                .pop_front()
                .unwrap_or_else(|| {
                    Step::Answer(Box::new(ProviderOutcome {
                        finish_reason: FinishReason::Error,
                        usage: Usage::missing(USAGE_MISSING_PROVIDER_DID_NOT_REPORT),
                        text: String::new(),
                        reasoning: String::new(),
                        tool_calls: Vec::new(),
                        attempts: 1,
                    }))
                });
            match step {
                Step::NoBody => Err(ProviderError::new(
                    ProviderErrorClass::Transport,
                    "the endpoint answered with a status line and no body",
                )),
                Step::Answer(outcome) => {
                    if !outcome.text.is_empty() {
                        sink.on_text(&outcome.text);
                    }
                    for call in &outcome.tool_calls {
                        sink.on_tool_call(call.clone());
                    }
                    sink.on_usage(outcome.usage.clone());
                    Ok(*outcome)
                }
            }
        })
    }
}

fn read_answer(path: &Path, usage: Usage) -> Step {
    Step::Answer(Box::new(ProviderOutcome {
        finish_reason: FinishReason::ToolUse,
        usage,
        text: String::new(),
        reasoning: String::new(),
        tool_calls: vec![ToolCallDraft {
            call_index: 0,
            tool_name: "fs.read".to_string(),
            arguments: json!({"path": display(path)}),
        }],
        attempts: 1,
    }))
}

fn text_answer(text: &str, usage: Usage) -> Step {
    Step::Answer(Box::new(ProviderOutcome {
        finish_reason: FinishReason::Stop,
        usage,
        text: text.to_string(),
        reasoning: String::new(),
        tool_calls: Vec::new(),
        attempts: 1,
    }))
}

// ---------------------------------------------------------------------------
// Fixture
// ---------------------------------------------------------------------------

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

fn temp_root(label: &str) -> PathBuf {
    static NEXT: AtomicU64 = AtomicU64::new(0);
    let root = std::env::temp_dir().join(format!(
        "pet-w8-refusal-{label}-{}-{}",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::SeqCst)
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn passing_verify_spec(workspace: &Path) -> VerifySpec {
    let argv: Vec<String> = if cfg!(windows) {
        ["cmd", "/c", "exit 0"]
            .iter()
            .map(|part| part.to_string())
            .collect()
    } else {
        ["sh", "-c", "exit 0"]
            .iter()
            .map(|part| part.to_string())
            .collect()
    };
    VerifySpec {
        mode: VerifyMode::Command,
        command: argv,
        cwd: workspace.to_path_buf(),
        expect_exit_code: 0,
        expect_file: None,
        expect_digest: None,
        artifacts: Vec::new(),
    }
}

struct Fixture {
    root: PathBuf,
    store: Store,
    provider: Arc<ScriptedProvider>,
    identity: Identity,
    workspace: PathBuf,
}

impl Fixture {
    fn new(label: &str, steps: impl FnOnce(&Path) -> Vec<Step>) -> Fixture {
        let root = temp_root(label);
        let workspace = root.join("workspace");
        let store = Store::open(StoreOptions::new(
            root.join("store"),
            "profile:test",
            "instance:w8",
            1,
        ))
        .expect("store opens");
        let input = workspace.join("input.txt");
        std::fs::write(&input, "the input the model reads").expect("seed input");
        let steps = steps(&input);
        Fixture {
            root,
            store,
            provider: Arc::new(ScriptedProvider::new(steps)),
            identity: Identity::new(
                "profile:test",
                "instance:w8",
                1,
                "backend:local-harness",
                "session:s1",
                "branch:b1",
            )
            .with_turn("turn:t1"),
            workspace,
        }
    }

    fn cleanup(&self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }

    fn request(&self, text: &str) -> TurnRequest {
        let spec = passing_verify_spec(&self.workspace);
        let payload = json!({
            "text": text,
            "verification": {
                "command": spec.command,
                "cwd": display(&self.workspace),
                "expectExitCode": 0,
            },
        });
        let dedup = DedupKey::from_identity(&self.identity, "submission:sub1");
        let receipt: AcceptanceReceipt = match self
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
            intent_kind: IntentKind::UserMessage,
            source_kind: None,
            host_system: None,
            content: text.to_string(),
            verification: Some(spec),
            attachments: Vec::new(),
        }
    }

    fn control(&self) -> TurnControl {
        TurnControl {
            cancel: CancelToken::new(),
            display: Arc::new(pet_loop::NullDisplay),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        }
    }

    async fn run(self: &Arc<Self>, text: &str, tweak: impl FnOnce(&mut LoopConfig)) -> TurnReport {
        let mut config = LoopConfig {
            provider_id: self.provider.provider_id().to_string(),
            model_id: "test-w8-refusal-model".to_string(),
            interactive: false,
            ui_available: false,
            ..LoopConfig::default()
        };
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
            .run_turn(self.request(text), self.control())
            .await
            .expect("the turn runs")
    }
}

/// Every `requestUsage` row's own serializer, so the assertions read the same JSON a
/// driver reads out of the one-shot summary.
fn row_json(report: &TurnReport) -> serde_json::Value {
    serde_json::to_value(&report.request_usage).expect("rows serialize")
}

// ---------------------------------------------------------------------------
// ① The refusal
// ---------------------------------------------------------------------------

/// The real shape, in miniature: two work requests spend the ceiling, the wrap-up
/// request the budget allows gets a status line and no body, and the artifacts verify.
///
/// Today the turn reports `completed_verified` **and** `tokensEstimated > 0` for the
/// refused request — an estimate of a request nothing was ever served for.
#[tokio::test(flavor = "multi_thread")]
async fn a_request_answered_with_no_body_produces_no_estimate() {
    let fixture = Arc::new(Fixture::new("refused-wrapup", |input| {
        vec![
            read_answer(input, Usage::reported(1_000, 40)),
            read_answer(input, Usage::reported(1_100, 45)),
            // The wrap-up: answered with a status line and no body.
            Step::NoBody,
        ]
    }));
    let report = fixture
        .run("spend the ceiling, then wrap up", |config| {
            config.budget.max_model_requests = Some(2);
        })
        .await;

    let rows = row_json(&report);
    println!(
        "W8-① observed: terminal={:?} codes={:?} modelCalls={} rows={} \
         measured={} estimated={} complete={} missing={:?}",
        report.terminal_state,
        report
            .reason_codes
            .iter()
            .map(|code| code.code.as_str())
            .collect::<Vec<_>>(),
        report.model_calls,
        report.request_usage.len(),
        report.tokens_measured,
        report.tokens_estimated,
        report.usage_complete,
        report.usage_missing_requests,
    );
    println!("W8-① rows: {rows}");

    assert_eq!(
        fixture.provider.calls(),
        3,
        "two work requests and the one wrap-up request"
    );
    assert_eq!(report.model_calls, 3);
    assert_eq!(report.terminal_state, TerminalState::Completed);

    // The three requests are all in the ledger: refusing to *estimate* a request is not
    // a licence to stop saying it happened (H0-A20's control test pins the row).
    assert_eq!(report.request_usage.len(), 3);

    let refused = report
        .request_usage
        .last()
        .expect("the wrap-up row is booked");
    assert_eq!(
        refused
            .usage
            .missing
            .as_ref()
            .map(|missing| missing.reason.as_str()),
        Some("http_error_no_body"),
        "a request that got no body says exactly that"
    );

    assert!(
        report.tokens_estimated == 0,
        "no request was served without a usage report, so there is nothing to estimate; \
         tokensEstimated={} (the refused request's prompt was charged as an estimate of a \
         request nothing answered)",
        report.tokens_estimated
    );
    assert!(
        report
            .request_usage
            .iter()
            .all(|row| row.estimated.is_none()),
        "no row may carry an estimate for a request that produced no provider answer: {rows}"
    );

    // The reservation is its own number, its own list, and its own block on the row.
    let reserved_tokens = refused
        .reserved
        .as_ref()
        .expect("the refused request's charge is a reservation")
        .total();
    assert!(reserved_tokens >= 1, "a refused request is still charged");
    assert_eq!(
        report.tokens_reserved, reserved_tokens,
        "tokensReserved is exactly the sum of the reservations"
    );
    assert_eq!(
        report.usage_reserved_requests,
        vec![refused.request_id.clone()],
        "the refused request is named, not silently dropped"
    );
    assert_eq!(rows[2]["reserved"]["inputTokens"], reserved_tokens);
    assert_eq!(
        rows[2]["estimated"],
        serde_json::Value::Null,
        "a reservation is not an estimate of anything served: {rows}"
    );

    // The reservation is still charged against the token gate: a request nobody
    // answered must not make a turn free (that is why the conservative charge exists).
    //
    // It is **not** a field of the budget snapshot: `budgetMeasurement` is a closed
    // contract object (`turn-lifecycle.schema.json`, and `budget_empty_answer`'s schema
    // assertion caught an earlier draft that added one). What the durable record states
    // per request is the row's `missing.reason`, from which the class is re-derivable;
    // what it states per turn is the summed `estimated`, which a refusal no longer
    // enters.
    let snapshot_ref = report.terminal_event.payload["budgetSnapshotRef"].clone();
    let digest = snapshot_ref["digest"]
        .as_str()
        .expect("the budget terminal names its snapshot")
        .to_string();
    let blob = fixture
        .store
        .get_blob(&digest)
        .expect("budget snapshot blob");
    let snapshot: serde_json::Value = serde_json::from_slice(&blob).expect("snapshot JSON");
    let tokens = &snapshot["budgetMeasurement"]["measured"]["tokens"];
    println!("W8-① budget snapshot tokens: {tokens}");
    assert_eq!(
        tokens["estimated"], 0,
        "the refused request's charge is not an estimate, so it cannot appear here"
    );
    assert!(
        tokens.get("reserved").is_none(),
        "budgetMeasurement is a closed contract object; the reservation is not a field of it"
    );
    assert_eq!(
        tokens["used"].as_u64(),
        Some(tokens["measured"].as_u64().unwrap_or(0) + tokens["estimated"].as_u64().unwrap_or(0))
    );

    // The one thing this batch does **not** change, stated so nobody thinks it was
    // overlooked: `usageComplete` / `missingRequestIds` still count a request with no
    // usage row as incomplete (`contracts/context.md` L9; the rollup's own description
    // says "or has no row at all"). Excluding a refusal from that basis is a contract
    // change — `pet-types` declaration → regenerated `contracts/context.schema.json` →
    // the semantic baseline — and belongs to the lane that owns the context contract.
    // What this batch guarantees is that the reader can *see* which kind of absence it
    // is, from `usageReservedRequests` and the row's `reserved` block.
    assert!(
        !report.usage_complete,
        "L9 still counts a request with no provider report as incomplete"
    );
    assert_eq!(
        report.usage_missing_requests,
        vec![refused.request_id.clone()]
    );

    fixture.cleanup();
}
/// endpoint **served** and reported no usage for is still a real gap, and it still
/// makes the turn's usage incomplete.
#[tokio::test(flavor = "multi_thread")]
async fn a_served_request_without_a_usage_report_is_still_an_estimate() {
    let fixture = Arc::new(Fixture::new("served-missing", |_| {
        vec![text_answer(
            "answered without a usage report",
            Usage::missing(USAGE_MISSING_PROVIDER_DID_NOT_REPORT),
        )]
    }));
    let report = fixture.run("answer without a report", |_| {}).await;
    println!(
        "W8-① control observed: terminal={:?} measured={} estimated={} complete={} missing={:?}",
        report.terminal_state,
        report.tokens_measured,
        report.tokens_estimated,
        report.usage_complete,
        report.usage_missing_requests,
    );
    assert_eq!(report.terminal_state, TerminalState::Completed);
    assert!(!report.usage_complete);
    assert!(
        report.tokens_estimated > 0,
        "a served request with no usage report still has to be charged something"
    );
    assert_eq!(
        report.usage_missing_requests,
        vec![report.request_usage[0].request_id.clone()]
    );
    fixture.cleanup();
}
