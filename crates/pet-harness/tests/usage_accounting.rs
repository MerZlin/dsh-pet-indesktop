//! Usage accounting honesty: what the harness *measured*, what it only estimated,
//! and what it must refuse to pretend.
//!
//! The defects these tests pin, in the shape they appear on a real run:
//!
//! - `Usage` only carried input/output, so an OpenAI-compatible endpoint's
//!   `prompt_tokens_details.cached_tokens` and `prompt_cache_hit_tokens`/`_miss_`
//!   pair were dropped and a cache hit could not be observed or reported.
//! - A request with no provider report became `Usage::default()` — a *measured*
//!   zero. The turn then spent nothing, so a token budget could never fire.
//! - The finalization record stated `usageRecorded: true` while carrying that
//!   default, and `cachedInputTokens: 0` where nothing had been observed.
//! - Per-request usage did not exist at all: only a turn total, which is exactly the
//!   "203,688 tokens with no breakdown" the context contract forbids.
//!
//! The rules: an estimate is never a measurement (`contracts/context.md` T3), a
//! missing report is explicit and zero-valued with a reason (L6), cached input is a
//! subset of the full input (L3/L8), and a hit rate is unknown when the provider did
//! not report cache detail.

use std::collections::VecDeque;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use serde_json::{json, Value};

use pet_kernel::event::{Category, EventEnvelope, FinishReason, TerminalState};
use pet_kernel::ports::{
    BoxFut, ModelLimits, Provider, ProviderError, ProviderErrorClass, ProviderOutcome,
    ProviderRequest, ProviderSink, ToolCallDraft, Usage, UsageSource,
    USAGE_MISSING_PROVIDER_DID_NOT_REPORT,
};
use pet_kernel::{
    AcceptOutcome, AcceptanceReceipt, CancelToken, DedupKey, Identity, IntentKind, VerifyMode,
    VerifySpec,
};
use pet_loop::{
    ApprovalDecision, LoopConfig, ProcessVerifier, RequestKind, ScriptedBroker, SharedSteering,
    TurnControl, TurnReport, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_store::{Store, StoreOptions};

const TEST_LIMITS: ModelLimits = ModelLimits {
    context_window: 131_072,
    max_output_tokens: 8_192,
};

// ---------------------------------------------------------------------------
// A provider whose every answer — including its usage — is stated by the test
// ---------------------------------------------------------------------------

enum Step {
    Answer(ProviderOutcome),
    Fail(ProviderErrorClass, String),
}

struct UsageProvider {
    steps: Mutex<VecDeque<Step>>,
    calls: AtomicU64,
}

impl UsageProvider {
    fn new(steps: Vec<Step>) -> UsageProvider {
        UsageProvider {
            steps: Mutex::new(steps.into()),
            calls: AtomicU64::new(0),
        }
    }

    fn calls(&self) -> u64 {
        self.calls.load(Ordering::SeqCst)
    }
}

impl Provider for UsageProvider {
    fn provider_id(&self) -> &str {
        "test-usage"
    }

    fn default_model_id(&self) -> &str {
        "test-usage-model"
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
                    Step::Fail(ProviderErrorClass::Internal, "script exhausted".into())
                });
            match step {
                Step::Fail(class, message) => Err(ProviderError::new(class, message)),
                Step::Answer(outcome) => {
                    if !outcome.reasoning.is_empty() {
                        sink.on_reasoning(&outcome.reasoning);
                    }
                    if !outcome.text.is_empty() {
                        sink.on_text(&outcome.text);
                    }
                    for call in &outcome.tool_calls {
                        sink.on_tool_call(call.clone());
                    }
                    sink.on_usage(outcome.usage.clone());
                    Ok(outcome)
                }
            }
        })
    }
}

fn text_answer(text: &str, usage: Usage) -> Step {
    Step::Answer(ProviderOutcome {
        finish_reason: FinishReason::Stop,
        usage,
        text: text.to_string(),
        reasoning: String::new(),
        tool_calls: Vec::new(),
        attempts: 1,
    })
}

fn read_answer(path: &Path, usage: Usage) -> Step {
    Step::Answer(ProviderOutcome {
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
    })
}

/// A length answer with reasoning only: the input the bounded finalization reacts to.
fn reasoning_only_length(usage: Usage) -> Step {
    Step::Answer(ProviderOutcome {
        finish_reason: FinishReason::Length,
        usage,
        text: String::new(),
        reasoning: "thinking out loud".to_string(),
        tool_calls: Vec::new(),
        attempts: 1,
    })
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
        "pet-usage-{label}-{}-{}",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::SeqCst)
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn contracts_dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .and_then(|path| path.parent())
        .expect("workspace root")
        .join("contracts")
}

fn load_schema(name: &str) -> Value {
    let path = contracts_dir().join(name);
    let text = std::fs::read_to_string(&path)
        .unwrap_or_else(|error| panic!("cannot read {}: {error}", path.display()));
    serde_json::from_str(&text).unwrap_or_else(|error| panic!("{}: {error}", path.display()))
}

fn assert_valid(schema: &Value, definition: &str, instance: &Value, what: &str) {
    let wrapper = json!({
        "$ref": format!("#/$defs/{definition}"),
        "$defs": schema["$defs"].clone(),
    });
    let validator = jsonschema::validator_for(&wrapper).expect("schema compiles");
    let errors: Vec<String> = validator
        .iter_errors(instance)
        .map(|error| format!("{error} at {}", error.instance_path))
        .collect();
    assert!(
        errors.is_empty(),
        "{what} is not {definition}-valid:\n{}\ninstance: {}",
        errors.join("\n"),
        serde_json::to_string_pretty(instance).unwrap_or_default()
    );
}

fn assert_schema_valid(schema: &Value, instance: &Value, what: &str) {
    let validator = jsonschema::validator_for(schema).expect("schema compiles");
    let errors: Vec<String> = validator
        .iter_errors(instance)
        .map(|error| format!("{error} at {}", error.instance_path))
        .collect();
    assert!(
        errors.is_empty(),
        "{what} is not schema-valid:\n{}\ninstance: {}",
        errors.join("\n"),
        serde_json::to_string_pretty(instance).unwrap_or_default()
    );
}

/// Both argv spellings of "a command that exits 0": the verifier executes the argv
/// verbatim, so the test states the one this OS can run.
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
    provider: Arc<UsageProvider>,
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
            "instance:usage",
            1,
        ))
        .expect("store opens");
        let input = workspace.join("input.txt");
        std::fs::write(&input, "the input the model reads").expect("seed input");
        let steps = steps(&input);
        Fixture {
            root,
            store,
            provider: Arc::new(UsageProvider::new(steps)),
            identity: Identity::new(
                "profile:test",
                "instance:usage",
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

    fn runner(&self, tweak: impl FnOnce(&mut LoopConfig)) -> TurnRunner {
        let mut config = LoopConfig {
            provider_id: self.provider.provider_id().to_string(),
            model_id: "test-usage-model".to_string(),
            interactive: false,
            ui_available: false,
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

    fn request(&self, text: &str) -> TurnRequest {
        self.request_with(text, true)
    }

    /// `verified = false` builds the submission a caller makes when it declares no
    /// verification at all: the turn can still be stopped by its budget, and it cannot
    /// claim completion.
    fn request_with(&self, text: &str, verified: bool) -> TurnRequest {
        let spec = passing_verify_spec(&self.workspace);
        let payload = if verified {
            json!({
                "text": text,
                "verification": {
                    "command": spec.command,
                    "cwd": display(&self.workspace),
                    "expectExitCode": 0,
                },
            })
        } else {
            json!({"text": text})
        };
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
            verification: verified.then_some(spec),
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

    async fn run(&self, tweak: impl FnOnce(&mut LoopConfig)) -> TurnReport {
        self.run_requested(self.request("do the task"), tweak).await
    }

    async fn run_requested(
        &self,
        request: TurnRequest,
        tweak: impl FnOnce(&mut LoopConfig),
    ) -> TurnReport {
        self.runner(tweak)
            .run_turn(request, self.control())
            .await
            .expect("the turn runs")
    }

    fn events(&self) -> Vec<EventEnvelope> {
        self.store
            .read_all_events("session:s1", "branch:b1")
            .expect("read events")
    }

    fn finalization_record(&self, report: &TurnReport) -> Value {
        assert_eq!(
            report.finalization_records.len(),
            1,
            "one finalization attempt was made"
        );
        let blob = self
            .store
            .get_blob(&report.finalization_records[0].digest)
            .expect("finalization record blob");
        serde_json::from_slice(&blob).expect("record JSON")
    }
}

// ---------------------------------------------------------------------------
// The per-request ledger
// ---------------------------------------------------------------------------

/// Every request lands in the ledger with the epoch it ran under and a comparison
/// against the request before it. Within one turn the stable prefix does not change,
/// so the epoch stays put and the cached delta is a real observation.
#[tokio::test(flavor = "multi_thread")]
async fn every_request_lands_in_the_ledger_with_its_epoch_and_prefix_comparison() {
    let fixture = Fixture::new("ledger", |input| {
        vec![
            read_answer(input, Usage::reported(1_000, 40).with_cached(Some(100))),
            text_answer(
                "done reading",
                Usage::reported(1_400, 25).with_cached(Some(900)),
            ),
        ]
    });
    let report = fixture.run(|_| {}).await;
    assert_eq!(report.terminal_state, TerminalState::Completed);
    let rows = &report.request_usage;
    assert_eq!(rows.len(), 2, "one row per request, got {rows:#?}");
    assert_eq!(
        fixture.provider.calls(),
        rows.len() as u64,
        "one row per request actually sent"
    );
    assert_eq!(rows[0].request_kind, RequestKind::Planner);
    assert_eq!(rows[1].request_kind, RequestKind::Answer);
    assert!(rows.iter().all(|row| row.attempt == 1));

    assert_eq!(rows[0].usage.input_tokens, 1_000);
    assert_eq!(rows[0].usage.output_tokens, 40);
    assert_eq!(rows[0].usage.cached_input_tokens, Some(100));
    assert_eq!(rows[0].usage.source, UsageSource::ProviderReported);
    assert!(rows[0].epoch_id.starts_with("epoch:"));
    assert_eq!(rows[0].cache.previous_epoch_id, None);
    assert_eq!(rows[0].cache.cached_delta, None);
    assert_eq!(rows[0].cache.hit_rate, Some(0.1));

    assert_eq!(
        rows[1].epoch_id, rows[0].epoch_id,
        "the stable prefix is the same within one turn, so the epoch is too"
    );
    assert!(rows[1].cache.prefix_epoch_unchanged);
    assert_eq!(rows[1].cache.previous_cached_input_tokens, Some(100));
    assert_eq!(rows[1].cache.cached_delta, Some(800));
    assert_eq!(rows[1].usage.hit_rate(), Some(900.0 / 1_400.0));

    assert!(report.usage_complete);
    assert!(report.usage_missing_requests.is_empty());
    assert_eq!(report.tokens_measured, 1_000 + 40 + 1_400 + 25);
    assert_eq!(report.tokens_estimated, 0);
    fixture.cleanup();
}

/// A provider that says nothing about caching leaves the hit rate unknown — never
/// 0 %. This is the one place a fabricated zero is most tempting and least visible.
#[tokio::test(flavor = "multi_thread")]
async fn an_unreported_cache_leaves_the_hit_rate_unknown() {
    let fixture = Fixture::new("no-cache-detail", |_| {
        vec![text_answer("answered", Usage::reported(500, 20))]
    });
    let report = fixture.run(|_| {}).await;
    let row = &report.request_usage[0];
    assert_eq!(row.usage.cached_input_tokens, None);
    assert!(!row.usage.cache_detail_reported());
    assert_eq!(row.cache.hit_rate, None);
    assert_eq!(row.cache.cached_delta, None);
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// Missing usage
// ---------------------------------------------------------------------------

/// No provider report is an explicit absence: the turn says it is incomplete, adds
/// nothing to the measured total, and never claims a zero measurement.
#[tokio::test(flavor = "multi_thread")]
async fn an_absent_report_is_explicit_and_adds_nothing_to_the_measured_total() {
    let fixture = Fixture::new("missing", |_| {
        vec![text_answer(
            "answered without a usage report",
            Usage::missing(USAGE_MISSING_PROVIDER_DID_NOT_REPORT),
        )]
    });
    let report = fixture.run(|_| {}).await;
    assert_eq!(report.terminal_state, TerminalState::Completed);
    assert!(!report.usage_complete);
    assert_eq!(report.request_usage.len(), 1);
    let row = &report.request_usage[0];
    assert_eq!(row.usage.source, UsageSource::ProviderMissing);
    assert_eq!(
        row.usage
            .missing
            .as_ref()
            .map(|missing| missing.reason.as_str()),
        Some("provider_did_not_report")
    );
    assert_eq!(report.tokens_measured, 0, "an absence is not a measurement");
    assert!(
        report.tokens_estimated > 0,
        "a missing report still has to be charged something, got {}",
        report.tokens_estimated
    );
    assert_eq!(report.usage_missing_requests, vec![row.request_id.clone()]);
    fixture.cleanup();
}

/// The bypass this closes: with no usage report the turn used to spend 0 tokens, so
/// the token gate could never fire. The gate now charges a labelled estimate — and
/// the estimate stays out of the measured figure.
#[tokio::test(flavor = "multi_thread")]
async fn a_missing_report_cannot_bypass_the_token_budget() {
    let fixture = Fixture::new("budget-missing", |_| {
        vec![
            text_answer(
                "first",
                Usage::missing(USAGE_MISSING_PROVIDER_DID_NOT_REPORT),
            ),
            text_answer(
                "second",
                Usage::missing(USAGE_MISSING_PROVIDER_DID_NOT_REPORT),
            ),
        ]
    });
    let report = fixture
        .run_requested(
            fixture.request_with("spend without a report", false),
            |config| config.budget.max_tokens = Some(5),
        )
        .await;
    assert_eq!(report.terminal_state, TerminalState::BudgetExhausted);
    assert_eq!(
        report.reason_codes[0].code, "budget_tokens",
        "a turn that reports no usage must still stop at its token budget: {:#?}",
        report.reason_codes
    );
    assert_eq!(
        report.tokens_measured, 0,
        "the charged estimate must not be reported as a measurement"
    );
    assert!(report.tokens_estimated >= 5);
    let detail = report.reason_codes[0].detail.clone().unwrap_or_default();
    assert!(
        detail.contains("estimated"),
        "the trigger must say the spend was estimated, got {detail:?}"
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// Finalization
// ---------------------------------------------------------------------------

/// The record used to claim `usageRecorded: true` over a `Usage::default()`, and
/// `cachedInputTokens: 0` over a cache nobody had observed. A failed finalization now
/// states the absence with its reason and leaves the cache detail null.
#[tokio::test(flavor = "multi_thread")]
async fn a_failed_finalization_does_not_claim_a_recorded_usage() {
    let fixture = Fixture::new("finalization-missing", |_| {
        vec![
            reasoning_only_length(Usage::reported(2_000, 2_048).with_cached(Some(1_500))),
            Step::Fail(ProviderErrorClass::Transport, "the endpoint hung up".into()),
        ]
    });
    let report = fixture.run(|_| {}).await;
    assert_eq!(report.terminal_state, TerminalState::Failed);
    let record = fixture.finalization_record(&report);
    let metering = &record["finalization"]["metering"];
    assert_eq!(metering["usageRecorded"], false);
    assert_eq!(metering["usageSource"], "provider_missing");
    assert_eq!(metering["inputTokens"], 0);
    assert_eq!(metering["outputTokens"], 0);
    assert_eq!(
        metering["cachedInputTokens"],
        Value::Null,
        "an unobserved cache must not become 0"
    );
    assert_eq!(metering["missing"]["reason"], "http_error_no_body");

    let schema = load_schema("turn-lifecycle.schema.json");
    assert_schema_valid(&schema, &record, "finalization record");
    fixture.cleanup();
}

/// A recovered finalization did get a report: the record says so and keeps the
/// provider's cache figure — which is a subset of the input, not a subtraction.
#[tokio::test(flavor = "multi_thread")]
async fn a_recovered_finalization_records_the_usage_it_received() {
    let fixture = Fixture::new("finalization-recovered", |_| {
        vec![
            reasoning_only_length(Usage::reported(2_000, 2_048).with_cached(Some(1_500))),
            text_answer(
                "the answer, finally",
                Usage::reported(1_900, 12)
                    .with_cached(Some(1_600))
                    .with_source(UsageSource::ProviderStreamFinal),
            ),
        ]
    });
    let report = fixture.run(|_| {}).await;
    assert_eq!(report.terminal_state, TerminalState::Completed);
    let record = fixture.finalization_record(&report);
    let metering = &record["finalization"]["metering"];
    assert_eq!(metering["usageRecorded"], true);
    assert_eq!(metering["inputTokens"], 1_900);
    assert_eq!(metering["outputTokens"], 12);
    assert_eq!(metering["cachedInputTokens"], 1_600);
    assert_eq!(metering["usageSource"], "provider_stream_final");
    assert_eq!(metering["missing"], Value::Null);

    // Both requests are in the ledger, and the finalization is named as such.
    assert_eq!(report.request_usage.len(), 2);
    assert_eq!(
        report.request_usage[1].request_kind,
        RequestKind::Finalization
    );
    assert!(report.usage_complete);

    let schema = load_schema("turn-lifecycle.schema.json");
    assert_schema_valid(&schema, &record, "finalization record");
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// Contract shape
// ---------------------------------------------------------------------------

/// The rows the harness keeps project onto the contract's `usage_request` and
/// validate against the shipped schema — including the `provider_missing` branch,
/// where a fabricated number would show up first.
#[tokio::test(flavor = "multi_thread")]
async fn the_ledger_rows_project_onto_the_contract_usage_request_shape() {
    let fixture = Fixture::new("contract-shape", |input| {
        vec![
            read_answer(input, Usage::reported(700, 30).with_cached(Some(420))),
            text_answer(
                "answered",
                Usage::missing(USAGE_MISSING_PROVIDER_DID_NOT_REPORT),
            ),
        ]
    });
    let report = fixture.run(|_| {}).await;
    let schema = load_schema("context.schema.json");
    let mut saw_missing = false;
    for row in &report.request_usage {
        let projected = row.to_contract_usage_request(&fixture.identity);
        assert_valid(
            &schema,
            "usageRequest",
            &projected,
            "projected usage request",
        );
        assert_eq!(projected["accountingBasis"], "full_input");
        let input = projected["inputTokens"].as_u64().expect("input");
        let output = projected["outputTokens"].as_u64().expect("output");
        let total = projected["totalTokens"].as_u64().expect("total");
        assert_eq!(total, input + output, "the total is input plus output");
        match projected["cachedInputTokens"].as_u64() {
            Some(cached) => assert!(cached <= input, "cached input is a subset of the input"),
            None => assert_eq!(
                projected["usageSource"], "provider_missing",
                "only a request with no report may leave the cached part unknown"
            ),
        }
        if projected["usageSource"] == "provider_missing" {
            saw_missing = true;
            assert_eq!(projected["inputTokens"], 0);
            assert_eq!(projected["outputTokens"], 0);
            assert_eq!(projected["totalTokens"], 0);
            assert!(projected["missing"]["reason"].is_string());
        }
    }
    assert!(
        saw_missing,
        "the missing branch of the schema must be exercised"
    );

    let rollup = report.usage_rollup(&fixture.identity);
    assert_valid(&schema, "usageRollup", &rollup, "usage rollup");
    assert_eq!(rollup["usageComplete"], false);
    assert_eq!(
        rollup["missingRequestIds"],
        json!([report.request_usage[1].request_id])
    );
    assert_eq!(rollup["attemptCount"], 2);
    assert_eq!(rollup["requestCount"], 2);
    fixture.cleanup();
}

/// The durable event a request leaves behind carries the same usage block, so the
/// ledger is not only in memory: a reader of the event log can total the turn.
#[tokio::test(flavor = "multi_thread")]
async fn the_model_message_event_carries_the_usage_block() {
    let fixture = Fixture::new("event-usage", |_| {
        vec![text_answer(
            "answered with a report",
            Usage::reported(900, 18)
                .with_cached(Some(500))
                .with_source(UsageSource::ProviderStreamFinal),
        )]
    });
    let report = fixture.run(|_| {}).await;
    assert_eq!(report.terminal_state, TerminalState::Completed);

    let events = fixture.events();
    let message = events
        .iter()
        .find(|event| event.category == Category::ModelMessage)
        .expect("a model message event");
    let usage = &message.payload["usage"];
    assert_eq!(usage["inputTokens"], 900);
    assert_eq!(usage["cachedInputTokens"], 500);
    assert_eq!(usage["outputTokens"], 18);
    assert_eq!(usage["totalTokens"], 918);
    assert_eq!(usage["usageSource"], "provider_stream_final");
    assert_eq!(usage["accountingBasis"], "full_input");
    assert!(usage["epochId"]
        .as_str()
        .unwrap_or_default()
        .starts_with("epoch:"));
    assert_eq!(usage["missing"], Value::Null);

    let schema = load_schema("events.schema.json");
    for event in &events {
        let value = serde_json::to_value(event).expect("event serializes");
        assert_schema_valid(&schema, &value, &format!("event {}", event.event_id));
    }
    fixture.cleanup();
}

/// Reads a durable `model_message` usage block back into a `Usage` — the reader half
/// of what the ledger promises. `provider_raw` is the object a reader fetched from
/// the blob the block points at; `None` means the block named no object.
fn usage_from_block(block: &Value, provider_raw: Option<Value>) -> Usage {
    if let Some(reason) = block["missing"]["reason"].as_str() {
        return Usage::missing(reason);
    }
    let source = match block["usageSource"].as_str().expect("usageSource") {
        "provider_reported" => UsageSource::ProviderReported,
        "provider_stream_final" => UsageSource::ProviderStreamFinal,
        other => panic!("a measured row cannot have usageSource {other}"),
    };
    let usage = Usage::reported(
        block["inputTokens"].as_u64().expect("inputTokens"),
        block["outputTokens"].as_u64().expect("outputTokens"),
    )
    .with_cached(block["cachedInputTokens"].as_u64())
    .with_cache_write(block["cacheWriteTokens"].as_u64())
    .with_reasoning(block["reasoningTokens"].as_u64())
    .with_source(source);
    match provider_raw {
        Some(raw) => usage.with_raw(raw),
        None => usage,
    }
}

/// A usage row is the evidence, so the whole row has to survive the turn. The parsed
/// numbers did survive (`cacheWriteTokens`, `reasoningTokens`), but the provider's own
/// usage object did not: only the fields this build happens to parse were written, so
/// everything else a vendor reported was gone the moment the event landed and a
/// restart could not rebuild it.
///
/// All three are pinned here, and the assertions are made against a store reopened from
/// the same directory, because a restart is the case the ledger exists for.
#[tokio::test(flavor = "multi_thread")]
async fn the_durable_usage_row_keeps_cache_write_reasoning_and_the_provider_object() {
    // One step: the parts this build parses, and two fields it does not.
    let vendor = json!({
        "prompt_tokens": 2_000,
        "completion_tokens": 120,
        "total_tokens": 2_120,
        "prompt_tokens_details": {"cached_tokens": 1_500, "cache_write_tokens": 900},
        "completion_tokens_details": {"reasoning_tokens": 40},
        "service_tier": "scale",
        "x_vendor_detail": {"escalated": true, "note": "kept verbatim"},
    });
    let reported = Usage::reported(2_000, 120)
        .with_cached(Some(1_500))
        .with_cache_write(Some(900))
        .with_reasoning(Some(40))
        .with_raw(vendor.clone());
    let fixture = Fixture::new("durable-raw", move |_| {
        vec![text_answer("done", reported.clone())]
    });
    let report = fixture.run(|_| {}).await;
    assert_eq!(report.terminal_state, TerminalState::Completed);
    assert_eq!(report.request_usage.len(), 1);
    let in_memory = report.request_usage[0].usage.clone();
    assert_eq!(in_memory.cache_write_tokens, Some(900));
    assert_eq!(in_memory.reasoning_tokens, Some(40));

    let projected = report.request_usage[0].to_contract_usage_request(&fixture.identity);
    let live = fixture
        .events()
        .into_iter()
        .find(|event| event.category == Category::ModelMessage)
        .map(|event| event.payload["usage"].clone())
        .expect("a model message event");
    let root = fixture.root.clone();
    // The lease goes with the fixture: what follows is a restart, not a second handle.
    drop(fixture);

    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:test",
        "instance:usage",
        1,
    ))
    .expect("the store reopens");
    let reopened = store
        .read_all_events("session:s1", "branch:b1")
        .expect("events after the restart");
    let block = reopened
        .iter()
        .find(|event| event.category == Category::ModelMessage)
        .map(|event| event.payload["usage"].clone())
        .expect("a model message event after the restart");
    assert_eq!(
        block, live,
        "a restart reads back the same usage bytes it wrote"
    );

    assert_eq!(block["usageSource"], "provider_reported");
    assert_eq!(block["inputTokens"], 2_000);
    assert_eq!(block["cachedInputTokens"], 1_500);
    assert_eq!(
        block["cacheWriteTokens"], 900,
        "the cache write the provider reported is part of the row"
    );
    assert_eq!(block["outputTokens"], 120);
    assert_eq!(
        block["reasoningTokens"], 40,
        "the reasoning part of the output is part of the row"
    );
    assert_eq!(block["totalTokens"], 2_120);
    assert_eq!(block["missing"], Value::Null);

    // The provider's own object, landed before the event that names it.
    let raw_ref = &block["providerRaw"];
    assert!(
        raw_ref.is_object(),
        "the object itself is persisted, not only the numbers parsed out of it: {raw_ref}"
    );
    assert_eq!(raw_ref["durability"], "fsynced");
    assert_eq!(raw_ref["reachable"], true);
    let digest = raw_ref["digest"].as_str().expect("digest");
    assert_eq!(raw_ref["blobId"], json!(format!("blob:{digest}")));
    let bytes = store
        .get_blob(digest)
        .expect("the provider object is readable after the restart");
    assert_eq!(raw_ref["totalBytes"].as_u64(), Some(bytes.len() as u64));
    let stored_vendor: Value =
        serde_json::from_slice(&bytes).expect("the blob is the provider's own JSON");
    assert_eq!(
        stored_vendor, vendor,
        "verbatim: the fields this build does not parse are the reason to keep it"
    );

    // The row rebuilds into the usage the turn actually had.
    assert_eq!(
        usage_from_block(&block, Some(stored_vendor)),
        in_memory,
        "the durable row is enough to reconstruct the measurement"
    );

    // The contract projection carries the same three fields and stays schema-valid.
    assert_eq!(projected["cacheWriteTokens"], 900);
    assert_eq!(projected["reasoningTokens"], 40);
    assert_eq!(
        projected["providerRaw"]["digest"],
        block["providerRaw"]["digest"]
    );
    assert_valid(
        &load_schema("context.schema.json"),
        "usageRequest",
        &projected,
        "projected usage request with a provider object",
    );
    let schema = load_schema("events.schema.json");
    for event in &reopened {
        let value = serde_json::to_value(event).expect("event serializes");
        assert_schema_valid(&schema, &value, &format!("event {}", event.event_id));
    }
    drop(store);
    let _ = std::fs::remove_dir_all(&root);
}

/// The other half of the same rule: a request with no provider report persists no
/// object and no cache/reasoning detail — absence stays absent instead of becoming a
/// zero someone could total.
#[tokio::test(flavor = "multi_thread")]
async fn a_missing_report_persists_no_provider_object() {
    let fixture = Fixture::new("durable-raw-missing", |_| {
        vec![text_answer(
            "done",
            Usage::missing(USAGE_MISSING_PROVIDER_DID_NOT_REPORT),
        )]
    });
    let report = fixture.run(|_| {}).await;
    assert_eq!(report.terminal_state, TerminalState::Completed);
    let root = fixture.root.clone();
    drop(fixture);

    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:test",
        "instance:usage",
        1,
    ))
    .expect("the store reopens");
    let block = store
        .read_all_events("session:s1", "branch:b1")
        .expect("events after the restart")
        .into_iter()
        .find(|event| event.category == Category::ModelMessage)
        .map(|event| event.payload["usage"].clone())
        .expect("a model message event after the restart");

    assert_eq!(block["usageSource"], "provider_missing");
    assert_eq!(block["missing"]["reason"], "provider_did_not_report");
    assert_eq!(
        block["providerRaw"],
        Value::Null,
        "nothing was reported, so nothing is referenced"
    );
    assert_eq!(block["cacheWriteTokens"], Value::Null);
    assert_eq!(block["reasoningTokens"], Value::Null);
    assert_eq!(block["cachedInputTokens"], Value::Null);
    assert_eq!(block["inputTokens"], 0);
    assert_eq!(block["outputTokens"], 0);
    assert_eq!(block["totalTokens"], 0);
    drop(store);
    let _ = std::fs::remove_dir_all(&root);
}

/// The turn total is the sum of its rows — the property that makes the number
/// explainable instead of a single unexplained counter.
#[tokio::test(flavor = "multi_thread")]
async fn the_measured_total_matches_the_sum_of_the_rows() {
    let fixture = Fixture::new("sum", |input| {
        vec![
            read_answer(input, Usage::reported(300, 10)),
            text_answer("answered", Usage::reported(400, 25)),
        ]
    });
    let report = fixture.run(|_| {}).await;
    let summed: u64 = report
        .request_usage
        .iter()
        .map(|row| row.usage.total())
        .sum();
    assert_eq!(report.tokens_measured, summed);
    assert_eq!(report.tokens_measured, 735);
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// The shipped schema
// ---------------------------------------------------------------------------

/// The amended metering rule, checked against the shipped schema in both directions:
/// the accepted contract samples stay valid, every accepted negative sample stays
/// rejected, and an attempt that recorded nothing must name its absence.
#[test]
fn the_finalization_metering_schema_still_pins_the_unmetered_case() {
    let schema = load_schema("turn-lifecycle.schema.json");
    let fixture: Value = serde_json::from_str(
        &std::fs::read_to_string(contracts_dir().join("fixtures/turn/finalization-bounded.json"))
            .expect("fixture"),
    )
    .expect("fixture JSON");

    for record in fixture["records"].as_array().expect("records") {
        assert_schema_valid(&schema, record, "accepted finalization sample");
    }
    let mut rejected = 0;
    for entry in fixture["invalidRecords"]
        .as_array()
        .expect("invalidRecords")
    {
        let validator = jsonschema::validator_for(&schema).expect("schema compiles");
        assert!(
            validator.validate(&entry["record"]).is_err(),
            "{} must stay schema-invalid: {}",
            entry["record"]["recordId"],
            entry["why"]
        );
        rejected += 1;
    }
    assert_eq!(rejected, 10, "every accepted negative sample was checked");

    let sample = fixture["records"]
        .as_array()
        .expect("records")
        .iter()
        .find(|record| record["recordKind"] == "finalization_attempt")
        .expect("a finalization sample")
        .clone();
    let mut state_the_absence = sample.clone();
    {
        let metering = state_the_absence["finalization"]["metering"]
            .as_object_mut()
            .expect("metering");
        metering.insert("usageRecorded".to_string(), json!(false));
        metering.insert("usageSource".to_string(), json!("provider_missing"));
        metering.insert("inputTokens".to_string(), json!(0));
        metering.insert("outputTokens".to_string(), json!(0));
        metering.insert("cachedInputTokens".to_string(), Value::Null);
        metering.insert("costMicroUsd".to_string(), Value::Null);
        metering.insert(
            "missing".to_string(),
            json!({"reason": "http_error_no_body"}),
        );
    }
    assert_schema_valid(
        &schema,
        &state_the_absence,
        "an attempt that states it recorded no usage",
    );

    let mut reasonless = state_the_absence.clone();
    reasonless["finalization"]["metering"]
        .as_object_mut()
        .expect("metering")
        .remove("missing");
    let validator = jsonschema::validator_for(&schema).expect("schema compiles");
    assert!(
        validator.validate(&reasonless).is_err(),
        "usageRecorded=false without a reason must be rejected"
    );

    let mut claimed_without_report = sample.clone();
    claimed_without_report["finalization"]["metering"]["missing"] =
        json!({"reason": "provider_did_not_report"});
    assert!(
        validator.validate(&claimed_without_report).is_err(),
        "usageRecorded=true with a missing block must be rejected"
    );
}
