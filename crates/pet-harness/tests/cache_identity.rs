//! CACHE Task 1: the epoch a request is booked under is an **identity**, not a digest of the
//! messages.
//!
//! What was wrong before this batch, in the shape it appeared on a real run: `cache_epoch` was
//! derived from the system prompt plus the *stable prefix messages*, so
//!
//! - every request that pushed a turn across the tail/prefix boundary looked like a cache
//!   rebuild even though nothing was rebuilt, and a hit rate computed from those epochs was an
//!   artifact of where the cut happened to fall;
//! - the same words sent with a different provider, model or role produced the **same** epoch,
//!   so two cache domains were compared as one;
//! - the tool schema — which is on the wire and is cached by the endpoint — was in no epoch at
//!   all.
//!
//! The rules this file pins, all of them observed from **outside** the context crate (the rows
//! the loop really booked, under the epochs the assembler really derived):
//!
//! | rule | test |
//! |---|---|
//! | a second turn of the same session keeps the epoch (the prefix was extended, not rebuilt) | `a_second_turn_extends_the_prefix_without_moving_the_epoch` |
//! | a different model is a different cache domain | `a_model_change_is_a_different_epoch` |
//! | a different role is a different cache domain | `a_role_change_is_a_different_epoch` |
//! | a different tool table (an operator switch) is a different cache domain | `a_narrowed_tool_table_is_a_different_epoch` |
//! | two requests of one turn that differ only in their appended history share the epoch | `a_tool_round_keeps_the_epoch_of_the_request_before_it` |
//!
//! Every check reads `report.request_usage[*].epoch_id` — the value the loop actually booked —
//! rather than recomputing an epoch of its own, because a test that re-derives the thing under
//! test only agrees with itself.

use std::collections::VecDeque;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use serde_json::json;

use pet_kernel::event::FinishReason;
use pet_kernel::ports::{
    BoxFut, ModelLimits, Provider, ProviderError, ProviderErrorClass, ProviderErrorStage,
    ProviderOutcome, ProviderRequest, ProviderSink, ToolCallDraft, Usage,
};
use pet_kernel::{AcceptOutcome, AcceptanceReceipt, CancelToken, DedupKey, Identity, IntentKind};
use pet_loop::{
    ApprovalDecision, DisplaySink, DisplayUpdate, LoopConfig, ProcessVerifier, ScriptedBroker,
    SharedSteering, TurnControl, TurnReport, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_store::{Store, StoreOptions};

/// The endpoint's own words when a prompt does not fit: the overflow recovery reads them, and
/// nothing else in a 400 has a remedy the caller owns.
const WINDOW_REFUSAL: &str = r#"400 {"error":{"message":"This model's maximum context length is 8192 tokens. However, your messages resulted in 9123 tokens.","type":"invalid_request_error","code":"context_length_exceeded"}}"#;

/// A summary the model could really have written, so the compaction's own request gets a usable
/// answer instead of prose (`unfinished` is the only required key).
const SUMMARY_ANSWER: &str =
    r#"{"unfinished":["the acceptance check was never run"],"facts":[],"decisions":[]}"#;

const TEST_LIMITS: ModelLimits = ModelLimits {
    context_window: 131_072,
    max_output_tokens: 8_192,
};

/// The connection and endpoint these turns are booked under (CACHE review P2-1).
///
/// Stated, not defaulted: the identity the rows carry is the one the launch path books, so a test
/// that says "the epoch held" is saying it about a fully stated identity.
const CONNECTION: &str = "conn:work";
const ENDPOINT: &str = "https://api.example.test/v1";
const ENDPOINT_DIGEST: &str =
    "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";

// ---------------------------------------------------------------------------
// A provider whose answers are stated by the test
// ---------------------------------------------------------------------------

enum Step {
    Text(String),
    Read(PathBuf),
    /// A failure: `stage` says whether the request reached the endpoint (Some) or the adapter
    /// refused to build it (None) — the same distinction `ProviderError` documents.
    Fail {
        class: ProviderErrorClass,
        stage: Option<ProviderErrorStage>,
    },
    /// A refusal whose own words the loop reads — the window-overflow recovery looks for a
    /// context-length message before it folds and asks again.
    Refuse {
        class: ProviderErrorClass,
        stage: Option<ProviderErrorStage>,
        message: &'static str,
    },
}

struct ScriptedProvider {
    steps: Mutex<VecDeque<Step>>,
    limits: ModelLimits,
}

impl Provider for ScriptedProvider {
    fn provider_id(&self) -> &str {
        "test-cache"
    }

    fn default_model_id(&self) -> &str {
        "test-cache-model"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(self.limits)
    }

    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            if cancel.is_cancelled() {
                return Err(ProviderError::cancelled());
            }
            // The usage is a function of the request **as it was received**, so a row's
            // `input_tokens` is evidence that the conversation really grew — a fixed number
            // would let a test claim a growing prefix while sending the same bytes.
            let prompt = request.messages.len() as u64 * 100;
            let step = self
                .steps
                .lock()
                .expect("steps")
                .pop_front()
                .unwrap_or_else(|| Step::Text("script exhausted".to_string()));
            let failure = match step {
                Step::Fail { class, stage } => Some((class, stage, "the endpoint went away")),
                Step::Refuse {
                    class,
                    stage,
                    message,
                } => Some((class, stage, message)),
                _ => None,
            };
            if let Some((class, stage, message)) = failure {
                // A failure the attempt really produced: `stage` is the fact that says whether
                // these bytes reached the endpoint, and the loop books it either way.
                return Err(ProviderError {
                    class,
                    message: message.to_string(),
                    stage,
                    observed_usage: None,
                    attempts: 1,
                    deadline_exceeded: false,
                    parent_budget: None,
                });
            }
            let outcome = match step {
                Step::Text(text) => ProviderOutcome {
                    finish_reason: FinishReason::Stop,
                    usage: Usage::reported(prompt, 20),
                    text: text.clone(),
                    reasoning: String::new(),
                    tool_calls: Vec::new(),
                    attempts: 1,
                },
                Step::Read(path) => ProviderOutcome {
                    finish_reason: FinishReason::ToolUse,
                    usage: Usage::reported(prompt, 20),
                    text: String::new(),
                    reasoning: String::new(),
                    tool_calls: vec![ToolCallDraft {
                        call_index: 0,
                        tool_name: "fs.read".to_string(),
                        arguments: json!({"path": display(&path)}),
                    }],
                    attempts: 1,
                },
                Step::Fail { .. } | Step::Refuse { .. } => {
                    unreachable!("a failure returns before the outcome is built")
                }
            };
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
        })
    }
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
        "pet-cache-identity-{label}-{}-{}",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::SeqCst)
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

/// The operator's own channel: what the loop said to a person, kept so a test can read it.
#[derive(Clone, Default)]
struct RecordingDisplay {
    lines: Arc<Mutex<Vec<String>>>,
}

impl RecordingDisplay {
    fn notes(&self) -> Vec<String> {
        self.lines.lock().expect("notes").clone()
    }
}

impl DisplaySink for RecordingDisplay {
    fn display(&self, _update: DisplayUpdate<'_>) {}

    fn diagnostic(&self, _identity: &Identity, _kind: &str, note: &str) {
        self.lines.lock().expect("notes").push(note.to_string());
    }

    fn durable(&self, _event: &pet_kernel::event::EventEnvelope) {}
}

struct Fixture {
    root: PathBuf,
    store: Store,
    provider: Arc<ScriptedProvider>,
    identity: Identity,
    workspace: PathBuf,
    /// What the loop said to the operator, so a test can read the guard's own report.
    display: RecordingDisplay,
    /// The process's cross-turn context memory, as a real harness shares it across the runner
    /// it builds for each turn.
    memory: Arc<pet_loop::ContextMemory>,
}

impl Fixture {
    fn new(label: &str, steps: Vec<Step>) -> Fixture {
        Fixture::with_limits(label, steps, TEST_LIMITS)
    }

    fn with_limits(label: &str, steps: Vec<Step>, limits: ModelLimits) -> Fixture {
        let root = temp_root(label);
        let workspace = root.join("workspace");
        // One readable file, so a tool round needs no other setup.
        std::fs::write(workspace.join("input.txt"), "the input the model reads").expect("seed");
        let store = Store::open(StoreOptions::new(
            root.join("store"),
            "profile:test",
            "instance:cache",
            1,
        ))
        .expect("store opens");
        Fixture {
            root,
            store,
            provider: Arc::new(ScriptedProvider {
                steps: Mutex::new(steps.into()),
                limits,
            }),
            identity: Identity::new(
                "profile:test",
                "instance:cache",
                1,
                "backend:local-harness",
                "session:s1",
                "branch:b1",
            )
            .with_turn("turn:t1"),
            workspace,
            display: RecordingDisplay::default(),
            memory: pet_loop::ContextMemory::new(),
        }
    }

    fn cleanup(&self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }

    /// Whether the loop told the operator that a prefix was replaced.
    fn saw_replaced_prefix(&self) -> bool {
        self.display
            .notes()
            .iter()
            .any(|note| note.contains("cached prefix was replaced"))
    }

    fn runner(
        &self,
        tweak: impl FnOnce(&mut LoopConfig),
        narrow: impl FnOnce(&mut PolicyConfig),
    ) -> TurnRunner {
        let mut config = LoopConfig {
            provider_id: self.provider.provider_id().to_string(),
            model_id: "test-cache-model".to_string(),
            // The endpoint identity the launch path books (CACHE review P2-1): every test below
            // runs with a real one, so "the epoch did not move" is a claim about a fully stated
            // identity and not about empty strings.
            connection_id: CONNECTION.to_string(),
            endpoint: ENDPOINT.to_string(),
            endpoint_digest: ENDPOINT_DIGEST.to_string(),
            interactive: false,
            ui_available: false,
            ..LoopConfig::default()
        };
        tweak(&mut config);
        let mut policy = PolicyConfig::for_workspace(&display(&self.workspace), 1)
            .journal_root(&display(&self.root.join("store")));
        narrow(&mut policy);
        TurnRunner::new(
            self.store.clone(),
            self.provider.clone(),
            pet_tools::registry(&self.workspace),
            policy,
            Arc::new(ProcessVerifier::new()),
            config,
        )
        // One runner per turn, one memory for the process — the shape the harness builds.
        .with_context_memory(Arc::clone(&self.memory))
    }

    /// One submission, accepted under its own ids so a second turn is a second submission
    /// instead of a duplicate of the first. The turn id moves with the ordinal: event ids are
    /// derived from it, and two turns may not share one.
    fn request(&self, ordinal: u32, text: &str) -> TurnRequest {
        let identity = self.identity.clone().with_turn(&format!("turn:t{ordinal}"));
        let payload = json!({"text": text});
        let submission_id = format!("submission:sub{ordinal}");
        let dedup = DedupKey::from_identity(&identity, &submission_id);
        let receipt: AcceptanceReceipt = match self
            .store
            .accept_submission(&dedup, &payload, &format!("receipt:r{ordinal}"), None)
            .expect("accept")
        {
            AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
            AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
        };
        TurnRequest {
            identity,
            submission_id,
            receipt,
            payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
            intent_kind: IntentKind::UserMessage,
            source_kind: None,
            host_system: None,
            content: text.to_string(),
            verification: None,
            attachments: Vec::new(),
        }
    }

    /// A turn run by a runner with **no** context memory — a process that just started.
    ///
    /// The only baseline it can possibly have is the one the store recorded, which is exactly the
    /// restart case (CACHE Task 2).
    async fn run_in_fresh_process(&self, ordinal: u32, text: &str) -> TurnReport {
        let control = TurnControl {
            cancel: CancelToken::new(),
            display: Arc::new(self.display.clone()),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        };
        let config = LoopConfig {
            provider_id: self.provider.provider_id().to_string(),
            model_id: "test-cache-model".to_string(),
            connection_id: CONNECTION.to_string(),
            endpoint: ENDPOINT.to_string(),
            endpoint_digest: ENDPOINT_DIGEST.to_string(),
            interactive: false,
            ui_available: false,
            ..LoopConfig::default()
        };
        let policy = PolicyConfig::for_workspace(&display(&self.workspace), 1)
            .journal_root(&display(&self.root.join("store")));
        TurnRunner::new(
            self.store.clone(),
            self.provider.clone(),
            pet_tools::registry(&self.workspace),
            policy,
            Arc::new(ProcessVerifier::new()),
            config,
        )
        .run_turn(self.request(ordinal, text), control)
        .await
        .expect("the turn runs")
    }

    /// Every projection this conversation recorded, in order.
    fn projections(&self) -> Vec<serde_json::Value> {
        self.store
            .read_all_events("session:s1", "branch:b1")
            .expect("events")
            .into_iter()
            .filter(|event| event.category == pet_kernel::event::Category::ContextProjection)
            .map(|event| event.payload)
            .collect()
    }

    /// The same as [`Fixture::run`], for a turn that is **meant** to end in a refusal: the error
    /// is the evidence there, not a broken fixture.
    async fn try_run(&self, ordinal: u32, text: &str) -> Result<TurnReport, pet_loop::LoopError> {
        let control = TurnControl {
            cancel: CancelToken::new(),
            display: Arc::new(self.display.clone()) as Arc<dyn DisplaySink>,
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        };
        self.runner(|_| {}, |_| {})
            .run_turn(self.request(ordinal, text), control)
            .await
    }

    async fn run(
        &self,
        ordinal: u32,
        text: &str,
        tweak: impl FnOnce(&mut LoopConfig),
        narrow: impl FnOnce(&mut PolicyConfig),
    ) -> TurnReport {
        let control = TurnControl {
            cancel: CancelToken::new(),
            display: Arc::new(self.display.clone()),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        };
        self.runner(tweak, narrow)
            .run_turn(self.request(ordinal, text), control)
            .await
            .expect("the turn runs")
    }

    /// The epoch of the turn's **last** request: the one a following turn extends.
    fn last_epoch(report: &TurnReport) -> String {
        report
            .request_usage
            .last()
            .unwrap_or_else(|| panic!("a turn made no request: {report:#?}"))
            .epoch_id
            .clone()
    }

    fn epochs(report: &TurnReport) -> Vec<String> {
        report
            .request_usage
            .iter()
            .map(|row| row.epoch_id.clone())
            .collect()
    }
}

// ---------------------------------------------------------------------------
// The rules
// ---------------------------------------------------------------------------

/// A **restart** compares its first request against the projection the log recorded, not against
/// nothing. Without this, the first request after every restart would be compared with an empty
/// baseline — reported as "no violation" while proving nothing (CACHE Task 2).
#[tokio::test(flavor = "multi_thread")]
async fn a_restart_compares_against_the_durable_baseline() {
    const TURNS: u32 = 6;
    let fixture = Fixture::new(
        "restart",
        (0..=TURNS)
            .map(|turn| Step::Text(format!("answer {turn}")))
            .collect(),
    );
    for turn in 1..=TURNS {
        let _ = fixture
            .run(turn, &format!("question {turn}"), |_| {}, |_| {})
            .await;
    }
    let before = fixture.projections();
    assert_eq!(
        before.len() as u32,
        TURNS,
        "one record per dispatched request"
    );
    assert_eq!(
        before.last().expect("a record")["baselineSource"],
        serde_json::json!("process"),
        "inside one process the baseline is the loop's own memory"
    );

    // The process is gone: a runner with no memory at all.
    let _ = fixture
        .run_in_fresh_process(TURNS + 1, "the question after the restart")
        .await;
    let after = fixture.projections();
    let cold = after.last().expect("the restart's record");
    assert_eq!(
        cold["baselineSource"],
        serde_json::json!("durable"),
        "the restart read the baseline back from the log: {cold}"
    );
    assert_eq!(
        cold["projection"]["epochId"],
        before.last().expect("a record")["epochId"],
        "and it is the same cache domain: the prefix was extended, not rebuilt"
    );
    assert_eq!(
        cold["assertion"]["verdict"],
        serde_json::json!("ok"),
        "a legal append across a restart is not a violation: {cold}"
    );

    // The epochs the log rebuilds agree with what the requests said.
    let records = fixture
        .store
        .cache_epochs("session:s1", "branch:b1")
        .expect("epochs");
    assert_eq!(
        records.len(),
        1,
        "one domain for this conversation: {records:#?}"
    );
    assert_eq!(records[0].profile_id, "profile:test");
    assert_eq!(
        records[0].epoch_id,
        cold["epochId"].as_str().expect("epoch")
    );
    assert!(records[0].closed_at.is_none(), "the epoch is still open");
    fixture.cleanup();
}

/// A conversation whose log predates the record has **no** baseline, and says so: the first
/// request after the upgrade makes no prefix claim rather than a claim it cannot support.
#[tokio::test(flavor = "multi_thread")]
async fn a_legacy_log_records_no_baseline_instead_of_a_clean_one() {
    let fixture = Fixture::new(
        "legacy",
        vec![
            Step::Text("the first answer".to_string()),
            Step::Text("the second answer".to_string()),
        ],
    );
    let _ = fixture.run(1, "the first question", |_| {}, |_| {}).await;
    // A log written before this record existed: the projection records are gone, the requests
    // they described are not.
    {
        let database = fixture.root.join("store").join("harness.sqlite3");
        let connection = rusqlite::Connection::open(&database).expect("open the store");
        let removed = connection
            .execute(
                "DELETE FROM events WHERE category = 'context_projection'",
                [],
            )
            .expect("drop the records");
        assert!(removed >= 1, "the fixture must have written one");
    }
    // A fresh process, with nothing in memory and nothing on the record.
    let _ = fixture
        .run_in_fresh_process(2, "the question after the upgrade")
        .await;
    let records = fixture.projections();
    let record = records.last().expect("the new record");
    assert_eq!(
        record["baselineSource"],
        serde_json::json!("none"),
        "no baseline was found, and the record says so: {record}"
    );
    assert!(
        record["assertion"].is_null(),
        "with no baseline there is no comparison to report, not an `ok`: {record}"
    );
    fixture.cleanup();
}

/// The baseline is the last request that **really went out**, not the last one that was
/// assembled.
///
/// A turn can assemble a prompt and then never send it: no room for an answer, a budget already
/// spent, a cancellation before dispatch. Remembering such a projection makes the next comparison
/// describe bytes the endpoint never saw. This is the case that used to be wrong: the baseline
/// advanced inside the assembly, before anything decided whether the request could go out at
/// all.
#[tokio::test(flavor = "multi_thread")]
async fn a_request_that_never_left_the_process_is_not_a_baseline() {
    // A window this small cannot hold the tool declarations plus an answer, so the turn
    // assembles, measures, compacts — and refuses. Nothing reaches the endpoint.
    let tiny = ModelLimits {
        context_window: 512,
        max_output_tokens: 256,
    };
    let fixture = Fixture::with_limits(
        "never-sent",
        vec![Step::Text("the only answer".to_string())],
        tiny,
    );
    let refused = fixture.try_run(1, "the first question").await;
    let message = match refused {
        Ok(report) => panic!("the fixture was supposed to refuse the turn: {report:#?}"),
        Err(error) => error.to_string(),
    };
    assert!(
        message.contains("Nothing was sent"),
        "the refusal does not say the request was never sent: {message}"
    );
    assert!(
        fixture.memory.recall("session:s1").is_none(),
        "a turn that never dispatched anything left a baseline behind ({} records), so the next \
         request would be compared against a prompt the endpoint never saw",
        fixture
            .memory
            .recall("session:s1")
            .map(|baseline| baseline.projection.prefix_records.len())
            .unwrap_or(0)
    );
    fixture.cleanup();
}

/// A request that **failed after it reached the endpoint** is a real dispatch: its tokens were
/// spent and the endpoint may have cached its prefix, so the next request must be compared
/// against it. Remembering only successful answers would silently compare against a request two
/// turns old — and report a replaced prefix for an edit nobody made.
#[tokio::test(flavor = "multi_thread")]
async fn a_request_that_failed_after_it_reached_the_endpoint_is_a_baseline() {
    // More turns than `DEFAULT_KEEP_RECENT_TURNS`, so the stable prefix really carries records:
    // with fewer, every projection would be the same empty prefix and nothing could move.
    const WARM_UP: u32 = 5;
    let mut steps: Vec<Step> = (0..WARM_UP)
        .map(|turn| Step::Text(format!("answer {turn}")))
        .collect();
    steps.push(Step::Fail {
        class: ProviderErrorClass::Transport,
        stage: Some(ProviderErrorStage::Header),
    });
    steps.push(Step::Text("after the failure".to_string()));
    let fixture = Fixture::new("failed-sent", steps);

    let mut last = None;
    for turn in 1..=WARM_UP {
        last = Some(
            fixture
                .run(turn, &format!("question {turn}"), |_| {}, |_| {})
                .await,
        );
    }
    let before = fixture.memory.recall("session:s1").expect("baseline");
    assert_eq!(
        before.projection.epoch_id,
        Fixture::last_epoch(&last.expect("a warm-up turn")),
        "the baseline is the last request that answered"
    );

    let failed = fixture
        .run(WARM_UP + 1, "the question that fails", |_| {}, |_| {})
        .await;
    let after_failure = fixture
        .memory
        .recall("session:s1")
        .expect("a dispatched failure is a baseline too");
    assert_ne!(
        after_failure.projection.projection_id, before.projection.projection_id,
        "the test would pass trivially if the baseline had not moved"
    );
    assert_eq!(
        after_failure.projection.epoch_id,
        Fixture::last_epoch(&failed),
        "the failed-but-sent request replaced the baseline: its prefix is on the wire"
    );

    // And the next turn is an ordinary append of the request that failed: no replaced prefix.
    let _ = fixture
        .run(
            WARM_UP + 2,
            "the question after the failure",
            |_| {},
            |_| {},
        )
        .await;
    assert!(
        !Fixture::saw_replaced_prefix(&fixture),
        "a legal append after a dispatched failure was reported as a replaced prefix: {:?}",
        fixture.display.notes()
    );
    fixture.cleanup();
}

/// A failure that never reached the endpoint (the adapter refused to build the request, or a
/// cancellation landed first) is **not** a dispatch: nothing was sent, so nothing may become the
/// reference the next request is measured against.
#[tokio::test(flavor = "multi_thread")]
async fn a_request_refused_before_dispatch_is_not_a_baseline() {
    const WARM_UP: u32 = 5;
    let mut steps: Vec<Step> = (0..WARM_UP)
        .map(|turn| Step::Text(format!("answer {turn}")))
        .collect();
    steps.push(Step::Fail {
        class: ProviderErrorClass::RequestRejected,
        stage: None,
    });
    steps.push(Step::Text("after the refusal".to_string()));
    let fixture = Fixture::new("refused", steps);

    for turn in 1..=WARM_UP {
        let _ = fixture
            .run(turn, &format!("question {turn}"), |_| {}, |_| {})
            .await;
    }
    let before = fixture.memory.recall("session:s1").expect("baseline");
    let _ = fixture
        .run(WARM_UP + 1, "the question that is refused", |_| {}, |_| {})
        .await;
    let after_refusal = fixture.memory.recall("session:s1").expect("baseline");
    assert_eq!(
        after_refusal.projection.projection_id, before.projection.projection_id,
        "a request that never left the process became the baseline"
    );
    // The next turn extends the request that really went out, so it is still a legal append.
    let _ = fixture
        .run(
            WARM_UP + 2,
            "the question after the refusal",
            |_| {},
            |_| {},
        )
        .await;
    assert!(
        !Fixture::saw_replaced_prefix(&fixture),
        "the next turn was accused of replacing a prefix it never had: {:?}",
        fixture.display.notes()
    );
    fixture.cleanup();
}

/// A question with enough body that folding it saves the prompt real tokens.
fn seeded_question(turn: u32) -> String {
    format!("question {turn} {}", "x".repeat(4_000))
}

/// The window-overflow recovery asks again **inside one turn**, and the record must say what the
/// re-request really compared against.
///
/// The refused attempt here reports `stage: Some(Header)`: its bytes reached the endpoint, its
/// input tokens were spent, so the retry is a comparison against a request the wire saw and the
/// record states `process` plus the verdict. The other ordering — a refusal that never left the
/// process — must claim neither; `acp_compaction_roundtrip::a_rejected_prompt_really_compacts_the_turn`
/// pins that half, because that fixture models its refusal with no wire stage.
///
/// Why this is its own test: the projection used to take its origin from a per-turn counter and
/// its verdict from a per-request comparison, so the two could disagree — and did, writing
/// `baselineSource=none` with an assertion and getting the gate (rightly) to refuse the turn.
#[tokio::test(flavor = "multi_thread")]
async fn a_re_request_after_a_window_refusal_states_the_comparison_it_really_made() {
    const WARM_UP: u32 = 5;
    let mut steps: Vec<Step> = (0..WARM_UP)
        .map(|turn| Step::Text(format!("answer {turn}")))
        .collect();
    steps.push(Step::Refuse {
        class: ProviderErrorClass::RequestRejected,
        stage: Some(ProviderErrorStage::Header),
        message: WINDOW_REFUSAL,
    });
    // The compaction asks the model for its summary before the cut is recorded.
    steps.push(Step::Text(SUMMARY_ANSWER.to_string()));
    steps.push(Step::Text("answered after the cut".to_string()));
    let fixture = Fixture::new("window-recovery", steps);

    // The history has to be worth folding: the recovery only asks again when the cut really
    // makes the prompt smaller, and a summary over ten tiny records saves nothing.
    for turn in 1..=WARM_UP {
        let _ = fixture
            .run(turn, &seeded_question(turn), |_| {}, |_| {})
            .await;
    }
    let before = fixture.projections().len();
    let report = fixture
        .run(
            WARM_UP + 1,
            "the question the window refuses",
            |_| {},
            |_| {},
        )
        .await;
    assert_eq!(
        report.answer,
        "answered after the cut",
        "the turn recovers and answers; terminal {:?} reasons {:?} calls {} notes {:#?}",
        report.terminal_state,
        report.reason_codes,
        report.model_calls,
        fixture.display.notes()
    );

    let records = fixture.projections();
    let recovery = records.get(before + 1).unwrap_or_else(|| {
        panic!(
            "the recovery request wrote no projection of its own: {}",
            records.len()
        )
    });
    assert_eq!(
        recovery["baselineSource"],
        json!("process"),
        "the assembly it compared against went out in this process: {recovery}"
    );
    assert!(
        !recovery["assertion"].is_null(),
        "a request compared against a real one must carry its verdict: {recovery}"
    );
    assert_eq!(
        recovery["assertion"]["verdict"],
        json!("legal_invalidation"),
        "the cut replaced the head, and that is a switch somebody made, not a violation: {recovery}"
    );
    // The refused attempt is recorded too (its tokens were spent), and it compared against the
    // previous turn's request — the same domain, extended.
    let refused = &records[before];
    assert_eq!(
        refused["baselineSource"],
        json!("process"),
        "the refused attempt compared against the previous turn's request: {refused}"
    );
    assert_eq!(
        refused["assertion"]["verdict"],
        json!("ok"),
        "it was a legal append of a request that reached the endpoint: {refused}"
    );
    fixture.cleanup();
}

/// The ordinary path, as the third leg of the same rule: an answered request is the baseline, and
/// the turn after it is an append.
#[tokio::test(flavor = "multi_thread")]
async fn an_answered_request_becomes_the_baseline() {
    const TURNS: u32 = 6;
    let fixture = Fixture::new(
        "answered",
        (0..TURNS)
            .map(|turn| Step::Text(format!("answer {turn}")))
            .collect(),
    );
    let mut last = None;
    for turn in 1..=TURNS {
        last = Some(
            fixture
                .run(turn, &format!("question {turn}"), |_| {}, |_| {})
                .await,
        );
    }
    let report = last.expect("a turn");
    assert_eq!(
        fixture
            .memory
            .recall("session:s1")
            .expect("baseline")
            .projection
            .epoch_id,
        Fixture::last_epoch(&report),
        "the last answered request is the reference"
    );
    assert!(
        !Fixture::saw_replaced_prefix(&fixture),
        "an ordinary append was reported as a replaced prefix: {:?}",
        fixture.display.notes()
    );
    fixture.cleanup();
}

/// A **finalization** sends no tool declarations, so it is not the round's cache domain even
/// though every message, the system prompt and the cut are identical. The usage row has to say
/// so: its epoch differs from the round's, and its cache comparison says the prefix domain
/// changed (so no cached delta is invented across the two).
///
/// The round itself must stay exactly as it was: a plain turn books the epoch it was assembled
/// under, which is what the control fixture below pins.
#[tokio::test(flavor = "multi_thread")]
async fn a_finalization_is_booked_under_the_empty_tool_table() {
    // One request for the round: it asks for a tool, the budget is then spent, and the wrap-up
    // (the finalization that withholds the tools) is the turn's one delivery.
    let input = PathBuf::from("input.txt");
    let fixture = Fixture::new(
        "wrapup-tools",
        vec![
            Step::Read(input),
            Step::Text("the wrap-up answer".to_string()),
        ],
    );
    let report = fixture
        .run(
            1,
            "read the input",
            |config| config.budget.max_model_requests = Some(1),
            |_| {},
        )
        .await;
    let kinds: Vec<&str> = report
        .request_usage
        .iter()
        .map(|row| row.request_kind.as_str())
        .collect();
    assert_eq!(
        kinds,
        ["planner", "finalization"],
        "one round that asked for a tool, then the wrap-up: {report:#?}"
    );
    let round = &report.request_usage[0];
    let wrap_up = &report.request_usage[1];
    assert_ne!(
        wrap_up.epoch_id, round.epoch_id,
        "the wrap-up carries no tools, so it is not the round's cache domain"
    );
    assert!(
        !wrap_up.cache.prefix_epoch_unchanged,
        "the loop's own row must not compare the two as one prefix: {:?}",
        wrap_up.cache
    );
    assert_eq!(
        wrap_up.cache.cached_delta, None,
        "a delta across two domains is not an observation"
    );

    // The control, in the **same fixture**: an ordinary turn (its round carries the tools, and
    // there is no wrap-up) books the epoch it was assembled under, unchanged. A separate fixture
    // could not prove this — each fixture has its own workspace root, and the workspace is part
    // of the system prompt, so its epoch is a different domain for an honest reason.
    let plain = fixture.run(2, "the next question", |_| {}, |_| {}).await;
    assert_eq!(plain.request_usage.len(), 1, "a plain turn is one request");
    assert_eq!(plain.request_usage[0].request_kind.as_str(), "answer");
    assert_eq!(
        plain.request_usage[0].epoch_id, round.epoch_id,
        "an ordinary round is booked under the table it attaches, and the wrap-up's restatement \
         did not leak into it"
    );
    fixture.cleanup();
}

/// A history that lost a record: the one way a healthy install can produce a replaced prefix that
/// nobody chose (a repaired log, a window that dropped records without a cut, a foreign writer).
///
/// Three things must happen at once, and none of them is "refuse the turn": the request goes out
/// and is answered, the operator is told the prefix was replaced, and the epoch moves so no later
/// measurement compares the two prefixes as one cache. This is the difference between a guard and
/// a test-only claim — the loop has to know.
#[tokio::test(flavor = "multi_thread")]
async fn a_history_that_lost_a_record_is_reported_and_still_answered() {
    // More turns than `DEFAULT_KEEP_RECENT_TURNS`, so earlier turns really are in the stable
    // prefix: with fewer, everything still sits in the dynamic tail and nothing is compared.
    const TURNS: u32 = 6;
    let fixture = Fixture::new(
        "drift",
        (0..=TURNS)
            .map(|turn| Step::Text(format!("answer {turn}")))
            .collect(),
    );
    let mut last = None;
    for turn in 1..=TURNS {
        last = Some(
            fixture
                .run(turn, &format!("question {turn}"), |_| {}, |_| {})
                .await,
        );
    }
    let before = Fixture::last_epoch(&last.expect("the last ordinary turn"));
    assert!(
        fixture.display.notes().is_empty(),
        "an ordinary conversation says nothing to the operator: {:?}",
        fixture.display.notes()
    );

    // The log loses one record — the confirmed answer of the first turn. Its row digest still
    // validates; only the record is gone, which is exactly the hole a per-row digest cannot see.
    let lost = {
        let database = fixture.root.join("store").join("harness.sqlite3");
        let connection = rusqlite::Connection::open(&database).expect("open the store");
        let event_id: String = connection
            .query_row(
                "SELECT event_id FROM events WHERE session_id = 'session:s1' \
                 AND category = 'model_message' ORDER BY sequence LIMIT 1",
                [],
                |row| row.get(0),
            )
            .expect("the first answer is on the record");
        let changed = connection
            .execute("DELETE FROM events WHERE event_id = ?1", [&event_id])
            .expect("delete the record");
        assert_eq!(changed, 1, "exactly one record was removed");
        event_id
    };

    let report = fixture
        .run(TURNS + 1, "the next question", |_| {}, |_| {})
        .await;

    // ① The request was made and answered: a cache fact never becomes an outage.
    assert!(
        !report.request_usage.is_empty(),
        "the turn made its request: {report:#?}"
    );
    // ② The operator was told, in the loop's own words.
    let notes = fixture.display.notes();
    assert!(
        notes
            .iter()
            .any(|note| note.contains("the cached prefix was replaced instead of extended")),
        "the loop did not report the replaced prefix: {notes:?}"
    );
    assert!(
        notes
            .iter()
            .any(|note| note.contains("opens a new cache domain")),
        "the report does not say what it means for the cache: {notes:?}"
    );
    // ③ The domain moved, so nothing compares the two prefixes as one cache.
    let after = Fixture::last_epoch(&report);
    assert_ne!(
        after, before,
        "a replaced prefix must open a new domain (the record {lost} is gone)"
    );
    fixture.cleanup();
}

/// A second turn of the same session appends to the conversation, so its request is the first
/// turn's prefix **extended**. The epoch must not move: an extension is a cache the endpoint
/// still holds, and treating it as a rebuild is what made the old hit rate an artifact of where
/// the tail cut fell.
///
/// The comparison spans more turns than `DEFAULT_KEEP_RECENT_TURNS`, which is the only way the
/// stable prefix can grow: with fewer turns everything still sits in the dynamic tail and the
/// old epoch (system + prefix messages) would not have moved either, so a shorter test would
/// pass for the wrong reason.
#[tokio::test(flavor = "multi_thread")]
async fn a_second_turn_extends_the_prefix_without_moving_the_epoch() {
    const TURNS: u32 = 6;
    let fixture = Fixture::new(
        "append",
        (0..TURNS)
            .map(|turn| Step::Text(format!("answer {turn}")))
            .collect(),
    );
    let mut reports = Vec::new();
    for turn in 1..=TURNS {
        reports.push(
            fixture
                .run(turn, &format!("question {turn}"), |_| {}, |_| {})
                .await,
        );
    }
    let epochs = reports
        .iter()
        .map(Fixture::last_epoch)
        .collect::<Vec<String>>();
    assert_eq!(
        epochs.iter().collect::<std::collections::BTreeSet<_>>().len(),
        1,
        "one session, branch, model, role and tool table: one epoch, {TURNS} turns — got {epochs:#?}"
    );
    // And the conversation really grew: the endpoint was sent more messages on the last turn
    // than on the first, so the stable epoch above is not a claim about identical requests.
    let first_tokens = reports[0].request_usage[0].usage.input_tokens;
    let last_tokens = reports
        .last()
        .expect("reports")
        .request_usage
        .last()
        .expect("a row")
        .usage
        .input_tokens;
    assert!(
        last_tokens > first_tokens,
        "the last request carried more history than the first ({first_tokens} -> {last_tokens})"
    );
    fixture.cleanup();
}

/// The model is part of the cache identity: an endpoint caches per model, so the same words
/// under another model name are another cache domain.
#[tokio::test(flavor = "multi_thread")]
async fn a_model_change_is_a_different_epoch() {
    let fixture = Fixture::new(
        "model",
        vec![
            Step::Text("first answer".to_string()),
            Step::Text("second answer".to_string()),
        ],
    );
    let first = fixture.run(1, "the task", |_| {}, |_| {}).await;
    let other = fixture
        .run(
            2,
            "the task",
            |config| config.model_id = "test-cache-model-2".to_string(),
            |_| {},
        )
        .await;
    assert_ne!(
        Fixture::last_epoch(&first),
        Fixture::last_epoch(&other),
        "a different model is a different cache"
    );
    fixture.cleanup();
}

/// CACHE review P2-1 (`endpoint-identity-gap`) at the loop, observed on the rows the loop booked:
/// the same adapter pointed at **another endpoint** is another cache domain.
///
/// Before this the epoch named `provider_id` — the protocol, `openai_chat` — and nothing else, so
/// two deployments of one protocol shared one epoch, and a hit rate measured against one of them
/// described the other. Both halves are checked here: the readable endpoint and the digest that
/// carries the query (which is never published).
#[tokio::test(flavor = "multi_thread")]
async fn a_second_endpoint_of_the_same_adapter_is_a_different_epoch() {
    let fixture = Fixture::new(
        "endpoint",
        vec![
            Step::Text("first answer".to_string()),
            Step::Text("second answer".to_string()),
            Step::Text("third answer".to_string()),
        ],
    );
    let first = fixture.run(1, "the task", |_| {}, |_| {}).await;

    let other_host = fixture
        .run(
            2,
            "the task",
            |config| {
                config.endpoint = "https://api.other.test/v1".to_string();
                config.endpoint_digest = format!("sha256:{}", "b".repeat(64));
            },
            |_| {},
        )
        .await;
    assert_ne!(
        Fixture::last_epoch(&first),
        Fixture::last_epoch(&other_host),
        "the same adapter at another endpoint is another cache"
    );

    // A connection is one credential plus one endpoint: naming another connection is the same
    // move even while the URL happens to read the same (two connections can point at one host
    // with different keys, and a provider may key its cache per deployment).
    let other_connection = fixture
        .run(
            3,
            "the task",
            |config| config.connection_id = "conn:review".to_string(),
            |_| {},
        )
        .await;
    assert_ne!(
        Fixture::last_epoch(&first),
        Fixture::last_epoch(&other_connection),
        "another connection is another deployment"
    );
    fixture.cleanup();
}

/// The record states the connection and endpoint the request was **really** booked under, both
/// in the epoch identity and in the digest the epoch is taken from — a projection that showed
/// them but hashed neither would be an identity nobody could check.
#[tokio::test(flavor = "multi_thread")]
async fn the_epoch_identity_names_the_connection_and_endpoint_it_dialled() {
    let fixture = Fixture::new("endpoint-record", vec![Step::Text("answer".to_string())]);
    let report = fixture.run(1, "the task", |_| {}, |_| {}).await;
    assert_eq!(report.request_usage.len(), 1, "{:?}", report.request_usage);

    let projections = fixture.projections();
    assert_eq!(projections.len(), 1, "{projections:?}");
    let identity = &projections[0]["projection"]["epochIdentity"];
    assert_eq!(identity["connectionId"], json!(CONNECTION));
    assert_eq!(identity["endpoint"], json!(ENDPOINT));
    assert_eq!(identity["endpointDigest"], json!(ENDPOINT_DIGEST));
    assert_eq!(
        projections[0]["epochId"],
        json!(Fixture::last_epoch(&report)),
        "the record and the usage row name one epoch"
    );
    fixture.cleanup();
}

/// The workspace is part of the cache identity too — not as a copied field, but through the
/// bytes that state it: the system prompt names the workspace root and the tools resolve
/// against it. Two turns in two workspaces are two cache domains even with identical words,
/// and the fixture's own temp roots make that difference real rather than hypothetical.
#[tokio::test(flavor = "multi_thread")]
async fn a_different_workspace_is_a_different_epoch() {
    let here = Fixture::new("workspace-a", vec![Step::Text("answer a".to_string())]);
    let there = Fixture::new("workspace-b", vec![Step::Text("answer a".to_string())]);
    let first = here.run(1, "the task", |_| {}, |_| {}).await;
    let other = there.run(1, "the task", |_| {}, |_| {}).await;
    assert_ne!(
        Fixture::last_epoch(&first),
        Fixture::last_epoch(&other),
        "two workspaces are two caches, even under one model, role and tool table"
    );
    here.cleanup();
    there.cleanup();
}

/// The role is part of the cache identity, and it is only ever *stated* — never inferred. Two
/// role children of one parent can send byte-identical prompts, and their requests must still
/// be booked under their own epochs.
#[tokio::test(flavor = "multi_thread")]
async fn a_role_change_is_a_different_epoch() {
    let fixture = Fixture::new(
        "role",
        vec![
            Step::Text("coordinator answer".to_string()),
            Step::Text("reviewer answer".to_string()),
        ],
    );
    let coordinator = fixture
        .run(
            1,
            "the task",
            |config| config.role_id = "role:coordinator".to_string(),
            |_| {},
        )
        .await;
    let reviewer = fixture
        .run(
            2,
            "the task",
            |config| config.role_id = "role:reviewer".to_string(),
            |_| {},
        )
        .await;
    assert_ne!(
        Fixture::last_epoch(&coordinator),
        Fixture::last_epoch(&reviewer),
        "the same words under two roles are two cache domains"
    );
    fixture.cleanup();
}

/// A **resumed** child continues the work it already did, so it must run as the role it ran
/// as. This is the fact the resume path protects: the same role for two turns is one cache
/// domain, and a resume that forgot it would put the continuation in a second one without a
/// single byte changing on the wire.
///
/// The harness side proves the resume restores the role (`tasks::runner::tests::
/// a_resumed_child_runs_as_the_role_it_ran_as`, plus the durable snapshot in
/// `fish_school_provider::a_resumed_child_keeps_its_endpoint_protocol_model_and_key_after_the_
/// directory_moved`); this is what that restoration is worth.
#[tokio::test(flavor = "multi_thread")]
async fn a_restored_role_stays_in_the_domain_it_was_interrupted_in() {
    let fixture = Fixture::new(
        "resume-role",
        vec![
            Step::Text("first run".to_string()),
            Step::Text("resumed run".to_string()),
            Step::Text("resumed without a role".to_string()),
        ],
    );
    let first = fixture
        .run(
            1,
            "the task",
            |config| config.role_id = "role:executor".to_string(),
            |_| {},
        )
        .await;
    let resumed = fixture
        .run(
            2,
            "continue the task",
            |config| config.role_id = "role:executor".to_string(),
            |_| {},
        )
        .await;
    let forgotten = fixture
        .run(
            3,
            "continue the task",
            |config| config.role_id = String::new(),
            |_| {},
        )
        .await;
    assert_eq!(
        Fixture::last_epoch(&resumed),
        Fixture::last_epoch(&first),
        "a resume that keeps its role keeps the domain it was interrupted in"
    );
    assert_ne!(
        Fixture::last_epoch(&forgotten),
        Fixture::last_epoch(&resumed),
        "a resume that dropped the role is a different domain, and the epoch says so"
    );
    fixture.cleanup();
}

/// The tool table is on the wire and the endpoint caches it, so an operator switch that
/// withholds a tool is a different cache domain.
///
/// What this test does **not** isolate: the system prompt names the tools it offers and the
/// ones it withholds, so a narrowed table moves the prompt too. The digest's own weight — a
/// request whose tool *definitions* changed while every other byte stayed put — is pinned in
/// `pet-context` (`the_same_words_under_a_different_identity_are_a_different_epoch`, whose
/// `toolSchemaDigest` case fails if the field is dropped from the head). Both facts matter and
/// they are not the same fact: the prompt lists tool names, the digest covers their full
/// definitions.
#[tokio::test(flavor = "multi_thread")]
async fn a_narrowed_tool_table_is_a_different_epoch() {
    let fixture = Fixture::new(
        "tools",
        vec![
            Step::Text("answer with the full table".to_string()),
            Step::Text("answer with the narrowed table".to_string()),
        ],
    );
    let full = fixture.run(1, "the task", |_| {}, |_| {}).await;
    let narrowed = fixture
        .run(
            2,
            "the task",
            |_| {},
            |policy| policy.denied_tools = vec!["fs.read".to_string()],
        )
        .await;
    assert_ne!(
        Fixture::last_epoch(&full),
        Fixture::last_epoch(&narrowed),
        "a request that attaches a different tool table is a different cache"
    );
    fixture.cleanup();
}

/// Two requests of one turn: the second carries a tool round's result, which is history the
/// first request did not have. The epoch stays put — the second request's messages begin with
/// the first's — and the loop's own row says the prefix was unchanged instead of leaving a
/// reader to infer it from two epoch ids.
#[tokio::test(flavor = "multi_thread")]
async fn a_tool_round_keeps_the_epoch_of_the_request_before_it() {
    let input = PathBuf::from("input.txt");
    let fixture = Fixture::new(
        "in-turn",
        vec![Step::Read(input), Step::Text("the only answer".to_string())],
    );
    let report = fixture.run(1, "read the input", |_| {}, |_| {}).await;
    let epochs = Fixture::epochs(&report);
    assert_eq!(epochs.len(), 2, "a tool round and its answer: {report:#?}");
    assert_eq!(
        epochs[0], epochs[1],
        "the same turn, the same identity: the second request extends the first"
    );
    assert!(
        report.request_usage[1].cache.prefix_epoch_unchanged,
        "the loop's own row says so: {:?}",
        report.request_usage[1].cache
    );

    // The durable half: the second request's assertion compared **real records** — the first
    // request's message plus the assistant/tool pair the round appended — and found every one of
    // them present, in order, with the same identity and payload digest.
    //
    // On the product's recency window the first request's stable prefix is empty, so before this
    // batch the assertion compared zero records and still said `isPrefix: true`
    // (`REAL-CACHE-REPORT-2026-11-23.md` §7.5.2).
    let projections = fixture.projections();
    assert_eq!(projections.len(), 2, "{projections:#?}");
    let assertion = &projections[1]["assertion"];
    assert_eq!(
        assertion["verdict"],
        json!("ok"),
        "a legal tool round is a verified append: {assertion:#?}"
    );
    let comparison = &assertion["comparison"]["messagePrefix"];
    assert_eq!(
        comparison["comparedMessages"],
        json!(1),
        "the first request carried one record and it was compared: {assertion:#?}"
    );
    assert_eq!(comparison["isPrefix"], json!(true));
    let before = projections[0]["projection"]["prefixRecords"]
        .as_array()
        .expect("records")
        .clone();
    let after = projections[1]["projection"]["prefixRecords"]
        .as_array()
        .expect("records")
        .clone();
    assert_eq!(before.len(), 1, "one message was sent: {before:#?}");
    assert_eq!(
        after.len(),
        before.len() + 3,
        "the round appended the assistant message, the tool call that rides inside it and the          tool answer — three durable records for two wire messages: {after:#?}"
    );
    for (index, earlier) in before.iter().enumerate() {
        assert_eq!(
            earlier, &after[index],
            "record {index} is the same record, in the same place"
        );
    }
    fixture.cleanup();
}
