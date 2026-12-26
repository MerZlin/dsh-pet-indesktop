use super::*;
use crate::hooks::{
    HookContext, HookDecision, HookFuture, HookPayload, HookPoint, HookRegistry, LoopHook,
};
use crate::{
    ApprovalDecision, NullDisplay, ProcessVerifier, RequestKind, ScriptedBroker, SharedSteering,
};
use pet_kernel::event::{Category, EventEnvelope, TerminalState};
use pet_kernel::ports::{
    BoxFut, PermissionMode, ProviderError, ProviderOutcome, ProviderRequest, ProviderSink, Usage,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_store::StoreOptions;
use serde_json::Value;
use std::collections::VecDeque;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Mutex;

/// The window and reserve this fixture picks.
///
/// Large enough that the prompt plus its one message of history fits without any cut — a
/// window the prompt alone overflows is the assembler's own refusal, a different branch. The
/// reserve is small so that a measured round can sit *inside* the window while the prompt it
/// calibrates no longer leaves room for the answer: the exact fact the anchor reports.
const WINDOW: ModelLimits = ModelLimits {
    context_window: 64_000,
    max_output_tokens: 1_000,
};

/// The input count the endpoint reports for the first round of the subject turn.
///
/// One token short of the window's room after the reserve: the endpoint's own count of this
/// prompt already leaves the answer uncovered, and any growth of the prompt crosses the line.
/// Stated against `WINDOW` rather than as a literal on purpose — a hard-coded number would
/// silently stop triggering when the baseline prompt or the tool table moved, and this fixture
/// has to keep saying the same thing as the build next to it changes.
const ANCHOR_COUNT: u64 = WINDOW.context_window - WINDOW.max_output_tokens - 1;

/// The input count the endpoint reports for the shrinking turn's first round.
///
/// Above the window minus the answer reserve, so a pre-check on the raw measured count
/// would fire on the next round even after that prompt shrunk.
const SHRINK_FIRST_COUNT: u64 = WINDOW.context_window - WINDOW.max_output_tokens + 100;

/// How much text the `fs.read` result carries into the next prompt.
///
/// Below the delivery ceiling (`TOOL_DELIVERY_MAX_CHARS`, 24 000 characters) so the whole
/// result reaches the prompt, and large enough that the next estimate grows by far more than
/// the one token `ANCHOR_COUNT` left: the anchor is a *rate*, and the growth is what it is
/// applied to.
const TAIL_CHARS: usize = 12_000;

struct AnchorProvider {
    rounds: Mutex<VecDeque<ProviderOutcome>>,
    requests: Mutex<Vec<ProviderRequest>>,
}

impl AnchorProvider {
    fn new(rounds: Vec<ProviderOutcome>) -> AnchorProvider {
        AnchorProvider {
            rounds: Mutex::new(rounds.into()),
            requests: Mutex::new(Vec::new()),
        }
    }

    fn requests(&self) -> Vec<ProviderRequest> {
        self.requests.lock().expect("requests").clone()
    }
}

impl Provider for AnchorProvider {
    fn provider_id(&self) -> &str {
        "provider:anchor"
    }

    fn default_model_id(&self) -> &str {
        "model:anchor"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(WINDOW)
    }

    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        _cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        // A summary ask carries the frozen material as a user message beginning with its
        // fixed rule; a round carries the conversation. Telling them apart by content rather
        // than by arrival order is what keeps the fixture independent of an internal ordering
        // it never states.
        let summary = request
            .messages
            .iter()
            .any(|message| message.text.starts_with(pet_context::SUMMARY_REQUEST_RULE));
        self.requests.lock().expect("requests").push(request);
        Box::pin(async move {
            let outcome = if summary {
                // Not the JSON shape `adopt_semantic_summary` accepts, so the deterministic
                // summary is the one the cut keeps: the test is about which prompt is sent,
                // not about what a model would write.
                ProviderOutcome {
                    finish_reason: FinishReason::Stop,
                    usage: Usage::reported(40, 8),
                    text: "the cut covered the opening turn".to_string(),
                    reasoning: String::new(),
                    tool_calls: Vec::new(),
                    attempts: 1,
                }
            } else {
                self.rounds
                    .lock()
                    .expect("rounds")
                    .pop_front()
                    .expect("a scripted round for every round request")
            };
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

fn text_round(answer: &str, measured: u64) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason: FinishReason::Stop,
        usage: Usage::reported(measured, 10),
        text: answer.to_string(),
        reasoning: String::new(),
        tool_calls: Vec::new(),
        attempts: 1,
    }
}

fn read_round(path: &Path, measured: u64) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason: FinishReason::ToolUse,
        usage: Usage::reported(measured, 10),
        text: String::new(),
        reasoning: String::new(),
        tool_calls: vec![ToolCallDraft {
            call_index: 0,
            tool_name: "fs.read".to_string(),
            arguments: json!({ "path": display(path) }),
        }],
        attempts: 1,
    }
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

struct Fixture {
    root: PathBuf,
    store: Store,
    workspace: PathBuf,
    provider: Arc<AnchorProvider>,
}

impl Fixture {
    /// The workspace holds one file whose read is the tail the anchor is applied to.
    fn new(label: &str, build: impl FnOnce(&Path, &Path) -> Vec<ProviderOutcome>) -> Fixture {
        static NEXT: AtomicU64 = AtomicU64::new(0);
        let root = std::env::temp_dir().join(format!(
            "pet-anchor-fold-{label}-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::SeqCst)
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        let note = workspace.join("ledger.txt");
        let mut body = String::with_capacity(TAIL_CHARS + 64);
        while body.len() < TAIL_CHARS {
            body.push_str("entry 0000: the ledger row was recorded and reconciled\n");
        }
        std::fs::write(&note, body).expect("the note is written");
        let rounds = build(&workspace, &note);
        let store = Store::open(StoreOptions::new(
            root.join("store"),
            "profile:test",
            "instance:anchor",
            1,
        ))
        .expect("store opens");
        Fixture {
            root,
            store,
            workspace,
            provider: Arc::new(AnchorProvider::new(rounds)),
        }
    }

    fn runner(&self) -> TurnRunner {
        let mut config = LoopConfig {
            provider_id: "provider:anchor".to_string(),
            model_id: "model:anchor".to_string(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            ..LoopConfig::default()
        };
        // The spend gate is a different dimension: a window-sized gate would stop a
        // two-request turn before this branch could run, and this test is not about it.
        config.budget.max_tokens = None;
        TurnRunner::new(
            self.store.clone(),
            self.provider.clone(),
            self.tools(),
            PolicyConfig::for_workspace(&display(&self.workspace), 1)
                .journal_root(&display(&self.root.join("store"))),
            Arc::new(ProcessVerifier::new()),
            config,
        )
    }

    /// The production `fs.read`, and nothing else: see the module docs.
    fn tools(&self) -> ToolRegistry {
        let production = pet_tools::registry(&self.workspace);
        let mut tools = ToolRegistry::new();
        tools.register(
            production
                .get("fs.read")
                .expect("the production registry offers fs.read"),
        );
        tools
    }

    fn control(&self) -> TurnControl {
        TurnControl {
            cancel: CancelToken::new(),
            display: Arc::new(NullDisplay),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        }
    }

    fn request(&self, turn: &str, submission: &str, content: &str) -> TurnRequest {
        let identity = Identity::new(
            "profile:test",
            "instance:anchor",
            1,
            "backend:local-harness",
            "session:s1",
            "branch:b1",
        )
        .with_turn(turn);
        let payload = json!({ "text": content });
        let dedup = DedupKey::from_identity(&identity, submission);
        let receipt = match self
            .store
            .accept_submission(
                &dedup,
                &payload,
                &format!("receipt:{}", submission.replace(':', "-")),
                None,
            )
            .expect("accept")
        {
            AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
            AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
        };
        TurnRequest {
            identity,
            submission_id: submission.to_string(),
            receipt,
            payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
            intent_kind: IntentKind::UserMessage,
            source_kind: None,
            host_system: None,
            content: content.to_string(),
            verification: None,
            attachments: Vec::new(),
        }
    }

    async fn run(&self, turn: &str, submission: &str, content: &str) -> TurnReport {
        self.runner()
            .run_turn(self.request(turn, submission, content), self.control())
            .await
            .expect("the turn runs")
    }

    fn events(&self) -> Vec<EventEnvelope> {
        self.store
            .read_all_events("session:s1", "branch:b1")
            .expect("events")
    }

    fn of(&self, category: Category) -> Vec<Value> {
        self.events()
            .into_iter()
            .filter(|event| event.category == category)
            .map(|event| event.payload)
            .collect()
    }

    /// The summary text of one `context_compaction` record, read from its blob.
    fn summary_text(&self, payload: &Value) -> String {
        let digest = payload["summaryRef"]["digest"]
            .as_str()
            .unwrap_or_else(|| panic!("the cut carries its summary: {payload}"));
        let bytes = self.store.get_blob(digest).expect("the summary blob");
        let document: Value = serde_json::from_slice(&bytes).expect("the summary document");
        document["text"].as_str().unwrap_or_default().to_string()
    }

    /// The requests the endpoint was handed after `mark`, so a setup turn's requests are not
    /// counted as the subject turn's.
    fn requests_since(&self, mark: usize) -> Vec<ProviderRequest> {
        self.provider.requests().into_iter().skip(mark).collect()
    }

    /// The store is dropped first: on Windows an open SQLite handle keeps its files
    /// undeletable, so a fixture that removed its root earlier would leave the database.
    fn cleanup(self) {
        let Fixture {
            root,
            store,
            provider,
            ..
        } = self;
        drop(provider);
        drop(store);
        let _ = std::fs::remove_dir_all(&root);
    }
}

/// Requests made over the conversation. A summary ask carries the summary rule in its
/// material; every round carries the conversation.
fn round_requests(requests: &[ProviderRequest]) -> Vec<&ProviderRequest> {
    requests
        .iter()
        .filter(|request| {
            !request
                .messages
                .iter()
                .any(|message| message.text.starts_with(pet_context::SUMMARY_REQUEST_RULE))
        })
        .collect()
}

/// The endpoint count the overflow terminal quotes: "the endpoint counted at least N tokens
/// for this prompt".
fn counted_floor(detail: &str) -> Option<u64> {
    let rest = detail.split("the endpoint counted at least ").nth(1)?;
    let digits: String = rest.chars().take_while(|ch| ch.is_ascii_digit()).collect();
    digits.parse().ok()
}

/// A turn that delivered its answer.
///
/// The fixture declares no `verification` spec, so the loop reports
/// `delivered_without_criteria`: the answer arrived, and there is no independent criterion to
/// call it `completed`. Both are a finished, delivered turn, and this test is not about the
/// verdict — the arrow under test is the one from an anchor reading to a cut and a request.
fn assert_delivered(report: &TurnReport, answer: &str, what: &str) {
    assert!(
        matches!(
            report.terminal_state,
            TerminalState::Completed | TerminalState::DeliveredUnverified
        ),
        "{what} must finish delivered, not {:?}: {:?}",
        report.terminal_state,
        report.reason_codes
    );
    assert_eq!(report.answer, answer, "{what} delivered the wrong answer");
}

/// The raw measured count must not by itself be over the window.
///
/// With the fixture's count, `measured + reserved` is one token short of the window, so the
/// cut under test must come from `anchor_says_over` pricing the new prompt rather than from
/// a stale count alone.
///
/// The premise is checked at compile time: it is a property of `ANCHOR_COUNT` and `WINDOW`
/// alone, and a fixture whose counts moved off it should fail to build, not fail in one test.
fn assert_raw_count_alone_fits_the_window() {
    const {
        assert!(
            ANCHOR_COUNT + WINDOW.max_output_tokens < WINDOW.context_window,
            "the fixture's first count plus the reserve must stay inside the window, or the \
             cut under test would be a stale-count reading rather than the anchor pricing the \
             new prompt"
        );
    }
}

/// A prompt that shrinks below a previous round's measured count is not cut.
///
/// The first round carries a large hook directive, so the endpoint's count for that
/// request sits above the window minus the answer reserve. The next request drops the
/// directive and is far smaller: the shrink-adjusted floor (`MeasuredRound::floor_for_window`)
/// leaves the full reserve inside the window because the measured count itself fit it,
/// so the shrink is credited and no fold or cache refresh follows.
#[tokio::test]
async fn a_shrunk_prompt_is_not_folded_by_the_previous_measured_count() {
    let opening = "open the ledger for the second quarter";
    let opening_answer = "the ledger is open and reconciled: ".repeat(40);
    let answer = "the ledger is read and every row balances";
    let fixture = Fixture::new("shrunk", |_workspace, note| {
        vec![
            text_round(&opening_answer, 900),
            read_round(note, SHRINK_FIRST_COUNT),
            text_round(answer, 600),
        ]
    });
    let opening_report = fixture
        .run("turn:opening", "submission:opening", opening)
        .await;
    assert_delivered(&opening_report, &opening_answer, "the setup turn");
    let mark = fixture.provider.requests().len();

    let hooks = Arc::new(HookRegistry::new());
    hooks
        .register(
            "session:s1",
            Arc::new(FirstRoundDirective {
                directive: "shrink-basis ".repeat(5_000),
            }),
        )
        .expect("the directive hook registers");
    let report = fixture
        .runner()
        .with_hooks(hooks)
        .run_turn(
            fixture.request(
                "turn:subject",
                "submission:subject",
                "read the ledger and report",
            ),
            fixture.control(),
        )
        .await
        .expect("the turn runs");
    assert_delivered(&report, answer, "the shrunk turn");

    let subject_requests = fixture.requests_since(mark);
    let rounds = round_requests(&subject_requests);
    assert_eq!(
        rounds.len(),
        2,
        "the turn carries exactly its two model rounds; the endpoint was handed {} request(s)",
        subject_requests.len()
    );
    let first = serde_json::to_string(rounds[0]).expect("the first request serializes");
    let second = serde_json::to_string(rounds[1]).expect("the second request serializes");
    assert!(
        first.contains("shrink-basis"),
        "the first round must carry the directive that made it large"
    );
    assert!(
        !second.contains("shrink-basis"),
        "the second round must be the shrunk prompt"
    );
    let compactions = fixture.of(Category::ContextCompaction);
    assert_eq!(
        compactions.len(),
        0,
        "a shrunk prompt that fits the window must not be folded by the stale measured \
         count; the log holds {} cut(s): {:?}",
        compactions.len(),
        compactions
    );
    fixture.cleanup();
}

/// A hook that hands every turn a directive on its first model round only.
struct FirstRoundDirective {
    directive: String,
}

impl LoopHook for FirstRoundDirective {
    fn id(&self) -> &str {
        "test:first-round-directive"
    }

    fn points(&self) -> &'static [HookPoint] {
        &[HookPoint::StepStarting]
    }

    fn handle<'a>(&'a self, context: &'a HookContext, _payload: &'a HookPayload) -> HookFuture<'a> {
        let directive = (context.step == 1).then(|| self.directive.clone());
        Box::pin(async move {
            Ok(match directive {
                Some(directive) => HookDecision::Rewrite(HookPayload {
                    directive: Some(directive),
                    ..HookPayload::default()
                }),
                None => HookDecision::Allow,
            })
        })
    }
}

/// ① and ②: the anchor's remedy is one cut, and its rebuilt prompt is what goes out.
#[tokio::test]
async fn the_anchor_cuts_once_and_the_rebuilt_prompt_is_sent() {
    // An opening turn gives the subject turn's fold a legal boundary to land on:
    // `turn_boundary` never cuts inside the turn that is running, so a single-turn history
    // has nothing to fold (that shape is the other test).
    let opening = "open the ledger for the second quarter";
    let opening_answer = "the ledger is open and reconciled: ".repeat(40);
    let answer = "the ledger is read and every row balances";
    let fixture = Fixture::new("rebuilt", |_workspace, note| {
        vec![
            text_round(&opening_answer, 900),
            read_round(note, ANCHOR_COUNT),
            text_round(answer, 20_000),
        ]
    });
    let opening_report = fixture
        .run("turn:opening", "submission:opening", opening)
        .await;
    assert_delivered(&opening_report, &opening_answer, "the setup turn");
    let mark = fixture.provider.requests().len();

    let report = fixture
        .run(
            "turn:subject",
            "submission:subject",
            "read the ledger and report",
        )
        .await;

    // The cut must be the anchor's, not the estimator's: neither the raw count alone nor
    // the assembler's own estimate could have asked for it.
    assert_raw_count_alone_fits_the_window();
    let first_estimate = report
        .request_usage
        .iter()
        .find(|row| row.request_kind == RequestKind::Planner)
        .and_then(|row| row.context_composition.as_ref())
        .expect("the first round's assembly is on its usage row")
        .estimated_input_tokens;
    assert!(
        first_estimate + TAIL_CHARS as u64 + 256 + WINDOW.max_output_tokens < WINDOW.context_window,
        "the estimator's own total for the triggering prompt could reach {first_estimate} + \
         {TAIL_CHARS} + 256 + {} tokens — the window is {} — so the assembler could have \
         folded by itself and this test would cover the wrong branch",
        WINDOW.max_output_tokens,
        WINDOW.context_window
    );

    let compactions = fixture.of(Category::ContextCompaction);
    assert_eq!(
        compactions.len(),
        1,
        "the anchor must cut exactly once, and the log holds {} cut(s); declines: {:?}",
        compactions.len(),
        fixture.of(Category::ContextFoldDeclined)
    );
    let summary = fixture.summary_text(&compactions[0]);
    assert!(
        summary.contains("task (pinned, newest folded)"),
        "the cut did not carry the folded task, so nothing was really folded: {summary}"
    );

    let subject_requests = fixture.requests_since(mark);
    let rounds = round_requests(&subject_requests);
    assert_eq!(
        rounds.len(),
        2,
        "the rebuilt prompt must be sent after the cut (the first round and the rebuilt one); \
         the endpoint was handed {} request(s): {:?}",
        rounds.len(),
        subject_requests
            .iter()
            .map(|request| (
                request.messages.len(),
                request.tools.len(),
                request.max_tokens
            ))
            .collect::<Vec<_>>()
    );
    let rebuilt = rounds[1];
    assert_eq!(
        rebuilt.max_tokens, WINDOW.max_output_tokens,
        "the rebuilt request was granted {} tokens of answer room instead of the full \
         reserve {}: the prompt it carried did not leave the reserve inside the window",
        rebuilt.max_tokens, WINDOW.max_output_tokens
    );
    let wire = serde_json::to_string(rebuilt).expect("the request serializes");
    assert!(
        wire.contains("task (pinned, newest folded)"),
        "the rebuilt request does not carry the summary the forced cut wrote, so the cut \
         never reached the wire"
    );
    assert_delivered(&report, answer, "the rebuilt turn");

    // ②'s second half: the endpoint's own count of the rebuilt prompt plus the reserve it
    // was granted fits the window. Read off the durable usage row, which pairs the count with
    // the window and reserve this request was really assembled against.
    let rebuilt_row = report
        .request_usage
        .iter()
        .rfind(|row| row.request_kind == RequestKind::Answer)
        .expect("the rebuilt round is booked");
    let composition = rebuilt_row
        .context_composition
        .as_ref()
        .expect("the usage row carries the prompt composition");
    let measured = composition
        .measured
        .as_ref()
        .expect("the endpoint reported this prompt's input")
        .input_tokens;
    assert_eq!(
        measured, 20_000,
        "the row's measurement must be the count the endpoint reported for the rebuilt prompt"
    );
    assert!(
        measured + composition.reserved_output_tokens <= composition.window_tokens,
        "the rebuilt prompt was counted at {measured} tokens and reserved {} of a {} token \
         window",
        composition.reserved_output_tokens,
        composition.window_tokens
    );
    fixture.cleanup();
}

/// ③: an assembly that could not be cut, and still reads over the window, ends the turn on
/// the existing overflow terminal — no second cut, no request.
#[tokio::test]
async fn a_second_reading_still_over_ends_the_turn_without_another_cut() {
    // No opening turn on purpose: with one user turn and one closed model round there is
    // neither a turn boundary nor a round boundary to cut on, so the one forced assembly can
    // only decline — the case where the anchor's single remedy is spent.
    let fixture = Fixture::new("declined", |_workspace, note| {
        vec![
            read_round(note, ANCHOR_COUNT),
            text_round("this answer must never be requested", 20_000),
        ]
    });
    let report = fixture
        .run("turn:subject", "submission:subject", "read the ledger")
        .await;

    assert_raw_count_alone_fits_the_window();
    let requests = fixture.provider.requests();
    assert_eq!(
        round_requests(&requests).len(),
        1,
        "the turn sent the first round and must send nothing after the fold; the endpoint was \
         handed {} round request(s)",
        round_requests(&requests).len()
    );
    assert_eq!(
        fixture.of(Category::ContextCompaction).len(),
        0,
        "a cut that could not be made must not be recorded as one"
    );
    let declines = fixture.of(Category::ContextFoldDeclined);
    assert_eq!(
        declines.len(),
        1,
        "one forced assembly, one decline: {declines:?}"
    );
    assert_eq!(
        declines[0]["overBudget"],
        json!(false),
        "the assembler's own estimate plus reserve still fits the window; the endpoint's \
         count forced this cut, and overBudget states the assembler's measure: {}",
        declines[0]
    );
    assert_eq!(
        declines[0]["need"],
        json!("budget"),
        "the forced cut's need must be the window, not a hole in the window: {}",
        declines[0]
    );
    assert_eq!(
        declines[0]["reason"],
        json!("no_boundary"),
        "the one-turn history must decline for want of a boundary: {}",
        declines[0]
    );
    // The estimator did not ask for this cut: its own total plus the reserve still fits the
    // window, which is why `fold_declined` was `None` when the anchor forced the assembly.
    let estimated = declines[0]["estimatedTokens"]
        .as_u64()
        .expect("the decline carries the estimate it was decided on");
    let reserved = declines[0]["reservedOutputTokens"]
        .as_u64()
        .expect("the decline carries the reserve");
    let window = declines[0]["windowTokens"]
        .as_u64()
        .expect("the decline carries the window");
    assert!(
        estimated + reserved <= window,
        "the estimator's own total ({estimated} + {reserved} reserved) already said this \
         prompt fit the {window} token window, so the cut was forced by the endpoint's count \
         — the branch under test — and not by the estimator"
    );

    assert_eq!(
        report.terminal_state,
        TerminalState::Failed,
        "a prompt that cannot be cut and does not fit must fail the turn: {:?}",
        report.reason_codes
    );
    assert_eq!(
        report.reason_codes[0].code, "context_overflow_unrecoverable",
        "{:?}",
        report.reason_codes
    );
    let detail = report.reason_codes[0].detail.clone().unwrap_or_default();
    assert!(
        detail.contains("the fold found no legal cut"),
        "the terminal must name the declined cut as the reason nothing was sent: {detail}"
    );
    assert!(
        detail.contains("Nothing was sent"),
        "the terminal must say that nothing went out: {detail}"
    );
    let floor = counted_floor(&detail).expect("the terminal quotes the endpoint's count");
    assert!(
        floor >= WINDOW.context_window,
        "the second reading must still be over the {} token window; the terminal quotes \
         {floor} tokens: {detail}",
        WINDOW.context_window
    );
    assert!(
        !report
            .request_usage
            .iter()
            .any(|row| row.request_kind == RequestKind::Compaction),
        "no summary may be asked for a cut that was never taken"
    );
    fixture.cleanup();
}

/// A read repeated after an actual compaction cut delivers its body again: the cut folded
/// the first result behind the summary, and the endpoint asks for the same file again.
#[tokio::test]
async fn original_goal_and_steering_survive_an_actual_cut_on_the_wire() {
    let requirement = "ORIGINAL_REQUIREMENT_4K_GI_AND_SSR";
    let opening = format!(
        "{} {requirement}",
        "the rendering requirement has detailed constraints ".repeat(40)
    );
    let steering = "preserve the existing strengths and only correct the proportions";
    let opening_answer = "the ledger is open and reconciled: ".repeat(40);
    let answer = "the scene is delivered";
    let fixture = Fixture::new("goal-live-on-wire", |_workspace, note| {
        vec![
            text_round(&opening_answer, 900),
            read_round(note, ANCHOR_COUNT),
            text_round(answer, 20_000),
        ]
    });
    let opening_report = fixture
        .run("turn:opening", "submission:opening", &opening)
        .await;
    assert_delivered(&opening_report, &opening_answer, "the setup turn");
    let mark = fixture.provider.requests().len();

    let report = fixture
        .run("turn:subject", "submission:subject", steering)
        .await;
    assert_delivered(&report, answer, "the compacted turn");
    let compactions = fixture.of(Category::ContextCompaction);
    assert_eq!(compactions.len(), 1, "the test must make an actual cut");
    let summary = fixture.summary_text(&compactions[0]);
    assert!(
        !summary.contains(&opening),
        "the old summary abridges the full original goal even when it keeps the tail: {summary}"
    );
    let requests = fixture.requests_since(mark);
    let rounds = round_requests(&requests);
    let rebuilt = rounds.last().expect("the rebuilt request");
    let wire = serde_json::to_string(rebuilt).expect("the request serializes");
    assert!(
        wire.contains("[live context] goal.objective") && wire.contains(requirement),
        "the rebuilt request must retain the original goal in full: {wire}"
    );
    assert!(
        wire.contains("goal.steering.") && wire.contains(steering),
        "the same request must retain the later real user feedback: {wire}"
    );
    fixture.cleanup();
}

#[tokio::test]
async fn a_repeat_read_after_an_actual_compaction_cut_delivers_the_body_again() {
    let opening = "open the ledger for the second quarter";
    let opening_answer = "the ledger is open and reconciled: ".repeat(40);
    let answer = "the ledger is read and every row balances";
    let fixture = Fixture::new("repeat-after-cut", |_workspace, note| {
        vec![
            text_round(&opening_answer, 900),
            read_round(note, ANCHOR_COUNT),
            read_round(note, 20_000),
            text_round(answer, 20_000),
        ]
    });
    let opening_report = fixture
        .run("turn:opening", "submission:opening", opening)
        .await;
    assert_delivered(&opening_report, &opening_answer, "the setup turn");

    let report = fixture
        .run(
            "turn:subject",
            "submission:subject",
            "read the ledger, then read it again after the cut",
        )
        .await;
    assert_delivered(&report, answer, "the compacted turn");
    assert_eq!(
        fixture.of(Category::ContextCompaction).len(),
        1,
        "the anchor must cut exactly once before the repeat read"
    );
    let results: Vec<_> = fixture
        .events()
        .into_iter()
        .filter(|event| event.category == Category::ToolResult)
        .map(|event| event.payload)
        .collect();
    assert_eq!(results.len(), 2, "the subject turn issued two reads");
    assert!(
        results[0]["outputRef"].is_object(),
        "the first read delivered the body: {:?}",
        results[0]
    );
    assert!(
        results[1]["outputRef"].is_object(),
        "the repeat read after compaction must deliver the body again, not an unchanged short \
         answer: {:?}",
        results[1]
    );
    let second_summary = results[1]["summary"].as_str().unwrap_or_default();
    assert!(
        !second_summary.contains("unchanged since the last read"),
        "{second_summary}"
    );
    fixture.cleanup();
}

/// An identical read in a new turn delivers the body again, even in one process where the
/// ledger still holds the earlier observation.
#[tokio::test]
async fn a_same_argument_read_in_a_new_turn_delivers_the_body_again() {
    let fixture = Fixture::new("repeat-new-turn", |_workspace, note| {
        vec![
            read_round(note, 20_000),
            text_round("first turn answer", 20_000),
            read_round(note, 20_000),
            text_round("second turn answer", 20_000),
        ]
    });
    let first = fixture
        .run("turn:first", "submission:first", "read the ledger")
        .await;
    assert_delivered(&first, "first turn answer", "the first turn");
    let second = fixture
        .run("turn:second", "submission:second", "read the ledger again")
        .await;
    assert_delivered(&second, "second turn answer", "the second turn");
    let results: Vec<_> = fixture
        .events()
        .into_iter()
        .filter(|event| event.category == Category::ToolResult)
        .map(|event| event.payload)
        .collect();
    assert_eq!(results.len(), 2, "one read per turn");
    assert!(
        results[1]["outputRef"].is_object(),
        "a new turn with the same arguments must receive the body again: {:?}",
        results[1]
    );
    fixture.cleanup();
}
