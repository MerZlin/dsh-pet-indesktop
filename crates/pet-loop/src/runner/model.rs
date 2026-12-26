use super::state::{DisplayRevisions, ToolCatalog};
use super::{context_identity_with_tools, TurnSession};
use crate::readout::TurnBudgetReading;
use crate::retry::RetryBackoff;
use crate::usage::{CacheObservation, RequestKind, RequestShape, RequestUsageRecord};
use crate::{
    bounded, DisplayPurpose, DisplaySink, DisplayStream, DisplayUpdate, LoopError, TurnRunner,
    REASON_DETAIL_LIMIT,
};
use crate::{idle, readout, usage};
use pet_context::ContextBudget;
use pet_kernel::event::{
    Block, Category, FinishReason, ModelMessagePayload, ASYNC_CONSUMED_EVENT_KIND,
};
use pet_kernel::ports::{
    AttemptLedger, CapabilityState, ChatMessage, ProviderErrorClass, ProviderOutcome,
    ProviderRequest, ProviderSink, ToolCallDraft, Usage, ATTEMPT_LEDGER,
};
use pet_kernel::Identity;
use std::sync::Arc;
use std::time::Duration;

/// How many times a turn may re-ask after a model-format failure (an empty completion or a
/// malformed tool call). Each class has its own counter; two retries per class is the
/// bounded model-output recovery allowance, gated on the turn's resource ledger (budget,
/// cancellation, no unknown operation outcome) rather than on whether earlier requests
/// dispatched work: a request that produced no output replayed nothing, and the earlier
/// tool results are already in the transcript.
pub(super) const EMPTY_COMPLETION_RETRY_LIMIT: u32 = 2;
pub(super) const MALFORMED_CALL_RETRY_LIMIT: u32 = 2;

/// How many times a turn may re-ask after a silent stream cut before any output arrived
/// (the transport/stream-idle transient class). A loop-level bound of its own, separate
/// from the provider layer's transport retry budget.
pub(super) const STREAM_IDLE_RETRY_LIMIT: u32 = 5;

pub(super) enum ModelCall {
    Cancelled,
    TimedOut,
    Failed(pet_kernel::ports::ProviderError),
    /// The idle watchdog ended the stream: the booked error, and the fact that
    /// says which silence it was — the remedy follows the phase, not the class.
    IdleTimeout(pet_kernel::ports::ProviderError, idle::IdleFact),
    Answered(ProviderOutcome),
}

/// What one `Provider::stream` call produced, as far as the usage ledger is concerned.
///
/// Three shapes, and the difference matters (H0-A20): an answer has a measurement, a
/// failure may still carry the usage its attempt observed before it broke, and a bound
/// the loop itself fired has neither. Only the first is a report; the second is a report
/// that arrived with bad news; the third is an absence with a reason.
enum RequestFact<'a> {
    Answered(&'a ProviderOutcome),
    Failed(&'a pet_kernel::ports::ProviderError),
    Unobserved(&'static str),
    Measured(&'a Usage),
}

impl<'a> RequestFact<'a> {
    fn unobserved(reason: &'static str) -> RequestFact<'a> {
        RequestFact::Unobserved(reason)
    }

    /// How many HTTP attempts the request spent. 0 when nobody said, which the caller
    /// books as one.
    fn attempts(&self) -> u32 {
        match self {
            RequestFact::Answered(outcome) => outcome.attempts,
            RequestFact::Failed(error) => error.attempts,
            RequestFact::Unobserved(_) | RequestFact::Measured(_) => 0,
        }
    }

    /// What this request measured, or the absence its own failure is allowed to claim.
    fn failed_with_frame(
        error: &'a pet_kernel::ports::ProviderError,
        stage: Option<pet_kernel::ports::ProviderErrorStage>,
    ) -> Self {
        let failed = Self::Failed(error);
        match stage {
            Some(stage) if !failed.usage().is_measured() => {
                Self::unobserved(stage.usage_missing_reason())
            }
            _ => failed,
        }
    }

    fn with_observation(self, observed: &'a Usage) -> Self {
        if observed.is_measured() && !self.usage().is_measured() {
            match self {
                Self::Answered(_) => self,
                _ => Self::Measured(observed),
            }
        } else {
            self
        }
    }

    fn usage(&self) -> Usage {
        match self {
            RequestFact::Answered(outcome) => outcome.usage.clone(),
            // The provider's own failure says both halves: a measurement if one arrived
            // before the break, otherwise the reason its stage may claim (never
            // "no body" for a stream that was already talking).
            RequestFact::Failed(error) => error.usage_for_ledger(),
            RequestFact::Unobserved(reason) => Usage::missing(reason),
            RequestFact::Measured(usage) => (*usage).clone(),
        }
    }
}

/// Why this request was made. It decides the request's `requestKind` in the usage
/// ledger: the loop knows the *outcome* by the time it books the row, so a round that
/// ends in an answer is `answer` and one that asks for tools is `planner`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum RequestIntent {
    Round,
    Finalization,
    ParentWrapUp,
    Checkpoint,
    /// The summary of a compaction cut: one request over the cut's frozen range, booked
    /// as `compaction` in the ledger (the contract already has the kind). It has no retry
    /// of its own: a summary that did not arrive is a mechanical summary with a stated
    /// reason, not a second request.
    Summary,
}

impl RequestIntent {
    /// The raw intent word a usage row's `requestShape.intent` carries. This is the one
    /// mapping from the loop's intent to the ledger's telemetry: unlike `requestKind`,
    /// it does not merge the recovery shapes into `finalization`.
    pub(super) fn wire_word(self) -> &'static str {
        match self {
            RequestIntent::Round => "round",
            RequestIntent::ParentWrapUp => "parent_wrap_up",
            RequestIntent::Finalization => "finalization",
            RequestIntent::Checkpoint => "checkpoint",
            RequestIntent::Summary => "summary",
        }
    }
}

/// The wire spelling of a finish reason, taken from the type itself so a new variant
/// cannot silently fall out of a hand-written mapping.
pub(super) fn finish_reason_name(reason: FinishReason) -> String {
    serde_json::to_value(reason)
        .ok()
        .and_then(|value| value.as_str().map(str::to_string))
        .unwrap_or_else(|| "error".to_string())
}

/// Whether the provider's own finish reason says this request was **served**: the model read
/// the prompt the request carried and concluded the request on its own terms.
///
/// The failure finishes are the reason this predicate exists. `Error`, `ContentFilter` and
/// `Cancelled` arrive as ordinary outcomes, but the endpoint ended the request instead of
/// answering it, and nothing that states "the model read this" — the model-message record, an
/// async input's receipt — may be written for them: accepting the receipt of an input the
/// model never saw reports a result as delivered, and the block is then never offered again.
///
/// A `Length` reply is served even when it was cut: what it produced is the prefix the
/// continuation builds on, so the request it carried really was read.
pub(super) fn outcome_served(outcome: &ProviderOutcome) -> bool {
    // Every variant is named: a new finish reason must decide here instead of falling into
    // "served" or "not served" by accident.
    match outcome.finish_reason {
        FinishReason::Stop | FinishReason::ToolUse | FinishReason::Length => true,
        FinishReason::Error | FinishReason::ContentFilter | FinishReason::Cancelled => false,
    }
}

/// Whether the reply carries a body this turn may hand over as its **answer**: a complete
/// `Stop` with prose.
///
/// Narrower than [`outcome_served`], and the two are not interchangeable. A tool-use reply is
/// served but asks for work instead of answering; a `Length` reply is served but its body is a
/// draft the continuation must finish; a failure finish may carry text the endpoint had already
/// streamed, and handing that over would present a refused or aborted reply as the turn's
/// delivery.
pub(super) fn outcome_delivers_body(outcome: &ProviderOutcome) -> bool {
    outcome.finish_reason == FinishReason::Stop && !outcome.text.trim().is_empty()
}

/// The stage a provider failure came from, as a reason-detail prefix (H0-A20).
///
/// Empty when the provider did not say — an unstated stage must not become a stated one,
/// and every provider older than this field would otherwise be given "header" it never
/// reported.
pub(super) fn stage_prefix(error: &pet_kernel::ports::ProviderError) -> String {
    match error.stage {
        Some(stage) => format!("at the {} stage, ", stage.label()),
        None => String::new(),
    }
}

/// The class's own sentence about what to do, when the class names one.
///
/// Empty for every other class, which keeps the details those classes already produce
/// byte-identical: a rejection, a rate limit and a transport failure all carry the
/// endpoint's own words and need nothing added. `QuotaExhausted` and `ContentFiltered`
/// are the two that cannot be inferred from the status line, so the class says what it
/// means instead of letting the turn report "HTTP 429" and be wrong about why.
pub(super) fn class_remedy(error: &pet_kernel::ports::ProviderError) -> String {
    match error.class.remedy() {
        Some(remedy) => format!(". What to do: {remedy}"),
        None => String::new(),
    }
}

pub(super) fn request_failure_reason(
    error: &pet_kernel::ports::ProviderError,
) -> pet_kernel::event::ReasonCode {
    // The shared pool's refusal is decided **before** dispatch: nothing reached an endpoint,
    // so its detail may not borrow a wire class. It used to print `RequestRejected`, which
    // said an endpoint had judged this request — the one thing that did not happen — and a
    // reader could not tell it from a 400.
    if error.class == ProviderErrorClass::ParentBudgetExhausted {
        let detail = if error.attempts == 0 {
            format!(
                "the shared task budget refused this request before anything was sent: {}",
                error.message
            )
        } else {
            format!(
                "the shared task budget refused the next POST after {} dispatched: {}",
                error.attempts, error.message
            )
        };
        return pet_kernel::event::ReasonCode::new(
            pet_kernel::event::REASON_PARENT_BUDGET_EXHAUSTED,
            Some(&detail),
        );
    }
    pet_kernel::event::ReasonCode::new(
        "provider_error",
        Some(&format!(
            "{}{:?}: {}{}",
            stage_prefix(error),
            error.class,
            error.message,
            class_remedy(error),
        )),
    )
}

/// Streams deltas to the transport while accumulating the whole message.
struct StreamingSink<'a> {
    display: Arc<dyn DisplaySink>,
    identity: Identity,
    /// What this request was made for, carried to every delta so the transport can say
    /// whether the text it just received is the agent speaking.
    purpose: DisplayPurpose,
    revisions: &'a mut DisplayRevisions,
    /// The idle watchdog's clock. Every callback here is by definition the model
    /// producing something, so each one stamps it — which is also what gives
    /// providers with no framing layer (the scripted one) the same liveness
    /// signal a real SSE adapter reports through `on_wire_event`.
    activity: idle::StreamActivity,
    text: String,
    reasoning: String,
    tool_calls: Vec<ToolCallDraft>,
    usage: Usage,
    pruned_tool_calls: usize,
}

impl<'a> StreamingSink<'a> {
    fn new(
        display: Arc<dyn DisplaySink>,
        identity: Identity,
        purpose: DisplayPurpose,
        revisions: &'a mut DisplayRevisions,
        activity: idle::StreamActivity,
    ) -> Self {
        Self {
            display,
            identity,
            purpose,
            revisions,
            activity,
            text: String::new(),
            reasoning: String::new(),
            tool_calls: Vec::new(),
            usage: Usage::default(),
            pruned_tool_calls: 0,
        }
    }
}

impl ProviderSink for StreamingSink<'_> {
    fn on_text(&mut self, delta: &str) {
        if !delta.is_empty() {
            self.activity.note_valid_chunk(true);
        }
        let replace = self.revisions.text != 0 && self.text.is_empty();
        self.text.push_str(delta);
        self.revisions.text += 1;
        self.display.display(DisplayUpdate {
            identity: &self.identity,
            stream: DisplayStream::AssistantText,
            purpose: self.purpose,
            revision: self.revisions.text,
            replace,
            delta,
            full_text: &self.text,
            complete: false,
        });
    }

    fn on_reasoning(&mut self, delta: &str) {
        if !delta.is_empty() {
            self.activity.note_valid_chunk(true);
        }
        let replace = self.revisions.reasoning != 0 && self.reasoning.is_empty();
        self.reasoning.push_str(delta);
        self.revisions.reasoning += 1;
        self.display.display(DisplayUpdate {
            identity: &self.identity,
            stream: DisplayStream::AssistantReasoning,
            purpose: self.purpose,
            revision: self.revisions.reasoning,
            replace,
            delta,
            full_text: &self.reasoning,
            complete: false,
        });
    }

    fn on_tool_call(&mut self, draft: ToolCallDraft) {
        self.activity.note_valid_chunk(true);
        self.tool_calls.push(draft);
    }

    fn on_usage(&mut self, usage: Usage) {
        self.activity.note_valid_chunk(false);
        if usage.is_measured() {
            let _ = ATTEMPT_LEDGER.try_with(|ledger| ledger.observe_usage(&usage));
            self.usage = usage;
        }
    }

    fn on_pruned_tool_calls(&mut self, count: usize) {
        self.pruned_tool_calls += count;
    }

    fn on_wire_event(&mut self) {
        // The framing layer's narrower signal: a complete payload arrived even
        // when it produced no delta (a role frame, an unknown field). Stamped
        // on the same clock, so "how long since the stream said something" has
        // exactly one answer.
        self.activity.note_valid_chunk(false);
    }
}

/// One request about to be booked, as the usage ledger records it.
///
/// The fields are the facts of a single request and they always travel together: the
/// caller holds them at the moment the provider reports (or fails to), and
/// `book_request` is the only reader. Passing them as one value is what stops a call
/// site from having to remember what the fifth of seven positional arguments meant.
struct BookedRequest<'a> {
    request_id: &'a str,
    intent: RequestIntent,
    /// The cache epoch the request was booked under.
    epoch_id: &'a str,
    prompt_tokens: u64,
    /// What this request's prompt was assembled from, when the caller stated it.
    composition: Option<pet_context::ContextComposition>,
    /// What the provider reported about this request.
    fact: RequestFact<'a>,
    /// Which HTTP attempt this row is; `None` lets the provider's own count decide.
    ordinal: Option<u32>,
    /// Whether this request asked the provider to think (the wire offer).
    reasoning_enabled: bool,
    /// Whether this request attached the turn's tool declarations.
    tools_offered: bool,
}

impl<'a> TurnSession<'a> {
    /// Whether this provider's dialect can actually say "do not think" (H0-A13).
    ///
    /// Asked of the provider rather than inferred from the model's name: forgetting to
    /// disable reasoning and having no way to are different facts, and only the provider
    /// knows which one it is.
    pub(super) fn reasoning_downgrade_expressible(&self) -> bool {
        !matches!(
            self.runner.provider.reasoning_downgrade_support(),
            CapabilityState::Unsupported
        )
    }

    /// What is left of the user's request ceiling, as the bound one request may spend
    /// on the wire (H0-A10).
    ///
    /// `maxModelRequests` is a budget of requests the endpoint sees, and an adapter's
    /// retry is one of those. Saturates at `u32::MAX` because that is the "no ceiling
    /// from the caller" value the port documents — a turn with a budget larger than
    /// that is a turn whose retries are nobody's constraint.
    pub(super) fn remaining_request_attempts(&self) -> u32 {
        let left = self
            .runner
            .request_limit()
            .map_or(u64::MAX, |limit| limit.saturating_sub(self.model_calls));
        u32::try_from(left).unwrap_or(u32::MAX)
    }

    /// The ceiling one model request runs against (H0-A12).
    ///
    /// `min(the configured request cap, what is left of the turn's wall clock)`. Both
    /// halves are load-bearing: the cap stops one request from becoming the whole turn, and
    /// the remaining budget stops a request from being *sent* that could only finish after
    /// the turn is already over. The wait is always at least 1 ms so the bound is a real
    /// bound rather than a race with an already-ready future.
    pub(super) fn request_deadline(&self) -> Option<Duration> {
        const FLOOR: Duration = Duration::from_millis(1);
        let remaining = self.wall_clock_remaining();
        let cap = self.runner.config.request_timeout_ms;
        match (remaining, cap) {
            (None, 0) => None,
            (Some(remaining), 0) => Some(remaining),
            (None, cap) => Some(Duration::from_millis(cap)),
            (Some(remaining), cap) => Some(remaining.min(Duration::from_millis(cap))),
        }
        .map(|duration| duration.max(FLOOR))
    }

    /// Which ceiling a fired deadline belonged to, and what to say about it.
    ///
    /// A deadline that fires is a fact about time, not an internal failure, and the two
    /// cases need different words: the turn's wall clock ran out (the caller can raise it,
    /// or shorten the task), or one request took longer than the request cap (the endpoint
    /// is slow, which is a provider fact).
    pub(super) fn deadline_reason(&self, deadline: Option<Duration>) -> (&'static str, String) {
        let cap = self.runner.config.request_timeout_ms;
        let waited = deadline.unwrap_or_default();
        if let Some(limit) = self.runner.config.wall_clock_limit_ms().filter(|_| {
            cap == 0 || deadline.is_some_and(|duration| duration < Duration::from_millis(cap))
        }) {
            (
                "budget_wall_clock",
                format!(
                    "the model request was bounded by what is left of the turn's wall-clock \
                     budget ({waited:?} of {} ms, {} ms already spent) and did not answer in \
                     time. The turn stopped instead of spending more of a budget it had \
                     already reached",
                    limit,
                    self.elapsed_without_approvals().as_millis()
                ),
            )
        } else {
            (
                "provider_error",
                format!(
                    "the model request exceeded this build's request cap of {} ms and was \
                     abandoned. Nothing from that response was used: a stream that was cut \
                     off cannot prove its call set was complete",
                    self.runner.config.request_timeout_ms
                ),
            )
        }
    }

    /// What this turn has used, against what it may use, **right now** (P1-13).
    ///
    /// Read off the same counters and by the same expressions
    /// [`TurnSession::budget_snapshot`] uses, so a running display and the closing record
    /// cannot state two different numbers about one turn. The three shape dimensions come
    /// from [`crate::progress::ProgressLedger::reading`] — the ledger that decides them, not a
    /// second count kept for display.
    fn budget_reading(&self) -> TurnBudgetReading {
        TurnBudgetReading {
            rounds: self.rounds,
            model_calls: self.model_calls,
            // The ceiling in force, not the one the turn started with: a top-up that landed
            // mid-turn raised it, and a reading that ignored that would tell the user they
            // had less room than they do.
            max_model_requests: self.runner.request_limit(),
            // The gate the turn is actually held to, if the caller stated one; `None` says
            // there is no whole-turn cumulative token ceiling.
            max_tokens: self.runner.config.budget.token_ceiling(),
            tokens_spent: self.tokens_spent(),
            tokens_measured: self.tokens_measured,
            tokens_estimated: self.tokens_estimated,
            tokens_reserved: self.tokens_reserved,
            max_wall_clock_ms: self.runner.config.wall_clock_limit_ms(),
            wall_clock_used_ms: self.elapsed_without_approvals().as_millis() as u64,
            tool_executions: self.tool_executions,
            progress: self.progress.reading(),
        }
    }

    /// Tells whoever is watching that the numbers moved (P1-13), **when they matter**.
    ///
    /// The transport's diagnostic channel, under its own `kind`: the durable event
    /// categories are a closed enum in `pet-kernel`, every durable payload is a closed
    /// contract object, and a running reading is not a record about the turn — it is a
    /// statement about a turn that has not settled. A client that shows sentences ignores
    /// [`readout::RUNNING_BUDGET_DIAGNOSTIC`] and is unaffected; one that wants the numbers
    /// parses the note.
    ///
    /// **Not every round.** A normal turn must stay silent towards the operator — that is a
    /// guarantee the harness already made and a test pins ("an ordinary conversation says
    /// nothing to the operator"). So a reading goes out only when something is actually at
    /// stake: a spend ceiling is half spent or more, or one of the shape ceilings has seen
    /// a step it would stop on. A quiet turn therefore produces exactly the notes it
    /// produced before this existed: none.
    pub(super) fn report_running_budget(&self) {
        let reading = self.budget_reading();
        if !readout::worth_reporting(&reading) {
            return;
        }
        let note = serde_json::to_string(&reading).expect("a reading of counters serializes");
        self.control
            .display
            .diagnostic(&self.identity, readout::RUNNING_BUDGET_DIAGNOSTIC, &note);
    }

    /// Records the failure this turn just observed, if it is the first one (P1-11).
    ///
    /// Called where the failure happens rather than where the turn is closed: the closing
    /// branch knows what ended the turn, and the whole point of the ledger is that those are
    /// two different moments. The detail is bounded here, once, so nothing longer than a
    /// `reasonCodes[].detail` may enter the ledger and be refused at write time.
    pub(super) fn note_failure(&mut self, code: &str, detail: &str) {
        self.failures
            .note(code, &bounded(detail, REASON_DETAIL_LIMIT));
    }

    /// The window facts of this turn, from the provider's declaration.
    ///
    /// Failure is the honest outcome when nothing declares the model: the loop
    /// cannot derive a context budget, a per-request output ceiling or a compaction
    /// threshold without them, and every invented fallback (16 000, 4 096, 1 024)
    /// produced a turn that either truncated a real answer or overflowed a real
    /// window.
    pub(super) fn model_limits(&self) -> Result<pet_kernel::ports::ModelLimits, LoopError> {
        self.runner.provider.model_limits().ok_or_else(|| {
            LoopError::Internal(format!(
                "the limits of model {:?} are not declared by provider {:?}, so this turn has no \
                 context window and no output ceiling to work from. Declare them \
                 (`--context-window <tokens> --max-output-tokens <tokens>`, the product model \
                 config, or an endpoint that lists them under GET /models) instead of guessing one",
                self.model_id(),
                self.runner.provider.provider_id()
            ))
        })
    }

    /// Keep text and/or reasoning a `Round` request already streamed to the display when
    /// its outcome will not go through `record_served_reply` (cancel, transport/stream
    /// error, `ContentFilter`/`Error`/`Cancelled` finish). Accepts text-only, text+reasoning
    /// and reasoning-only partials (never invents a text block for reasoning-only), and
    /// skips only when both are blank. Never carries `tool_calls`, never books usage again,
    /// and only accepts a non-served `finishReason` marker.
    fn note_unserved_partial_stream(
        &mut self,
        intent: RequestIntent,
        request_id: &str,
        text: &str,
        reasoning: &str,
        finish_reason: FinishReason,
    ) {
        if intent != RequestIntent::Round || (text.trim().is_empty() && reasoning.trim().is_empty())
        {
            return;
        }
        let finish_reason = match finish_reason {
            FinishReason::ContentFilter | FinishReason::Error | FinishReason::Cancelled => {
                finish_reason
            }
            _ => FinishReason::Error,
        };
        let mut blocks = Vec::with_capacity(2);
        if !reasoning.trim().is_empty() {
            blocks.push(Block::reasoning(reasoning));
        }
        if !text.trim().is_empty() {
            blocks.push(Block::text(text));
        }
        if let Ok(payload) = serde_json::to_value(ModelMessagePayload {
            request_id: request_id.to_string(),
            provider_id: self.runner.config.provider_id.clone(),
            model_id: self.model_id(),
            finish_reason: Some(finish_reason),
            blocks,
        }) {
            self.pending_partial_assistant = Some(payload);
        }
    }

    fn model_message_payload(
        &mut self,
        outcome: &ProviderOutcome,
    ) -> Result<(String, serde_json::Value, Option<pet_store::BlobPut>), LoopError> {
        let mut blocks = Vec::new();
        if !outcome.reasoning.is_empty() {
            blocks.push(Block::reasoning(&outcome.reasoning));
        }
        if !outcome.text.is_empty() {
            blocks.push(Block::text(&outcome.text));
        }
        if blocks.is_empty() {
            // The schema requires at least one block; an empty answer is recorded
            // as an empty text block rather than a fabricated one.
            blocks.push(Block::text(""));
        }
        // The request this answer belongs to, as the call itself named it: `model_calls`
        // counts HTTP attempts (H0-A10), so deriving the id from it after a retry would
        // point at a request that was never made.
        let request_id = self
            .last_request_id
            .clone()
            .unwrap_or_else(|| format!("request:{}-{}", self.turn_suffix, self.model_calls));
        let mut payload = serde_json::to_value(ModelMessagePayload {
            request_id: request_id.clone(),
            provider_id: self.runner.config.provider_id.clone(),
            // The same resolution the request used: a record that names a
            // different model than the one that answered is worse than no record.
            model_id: self.model_id(),
            finish_reason: Some(outcome.finish_reason),
            blocks,
        })
        .expect("payload serializes");
        // The event carries the request's usage row, so the durable log holds the same
        // per-request facts the report does: a turn total without its rows is exactly the
        // number nobody could explain.
        let mut raw_put = None;
        if let Some(index) = self
            .request_usage
            .iter()
            .rposition(|row| row.request_id == request_id)
        {
            // The provider's own object lands first, then the row that names it: an
            // event must never point at bytes that are not already on disk. Only the
            // fields this build parses survive otherwise, and the ones it does not are
            // exactly what a report is asked to explain later.
            let row = self.request_usage[index].clone();
            let row = match row.usage.raw.as_ref() {
                Some(raw) => {
                    let bytes = serde_json::to_vec(raw).map_err(|error| {
                        LoopError::Internal(format!(
                            "the provider's usage object cannot be persisted: {error}"
                        ))
                    })?;
                    // Owned by the caller: the model message committed by
                    // `record_served_reply` is the row that names this digest.
                    let put = self.store().put_blob_owned(&bytes)?;
                    let row = row.with_provider_raw_ref(put.reference().clone());
                    raw_put = Some(put);
                    row
                }
                None => row,
            };
            payload["usage"] = row.to_event_block();
            self.request_usage[index] = row;
        }
        Ok((request_id, payload, raw_put))
    }

    /// Records a served reply and the async-input receipts that request actually consumed.
    ///
    /// The model message and one `async_consumed` lane fact per receipt are one Store
    /// transaction and one publish batch, with the reply first. A crash or a failed legacy
    /// acceptance write after this commit therefore still leaves the consumption replayable:
    /// every projection filters on these facts, and the local `accepted_child_refs` set only
    /// receives receipts whose durable consumption row was written and published here.
    pub(super) async fn record_served_reply(
        &mut self,
        outcome: &ProviderOutcome,
    ) -> Result<(), LoopError> {
        let (request_id, payload, provider_raw) = self.model_message_payload(outcome)?;
        let mut seen = std::collections::HashSet::new();
        let pending: Vec<String> = self
            .pending_child_refs
            .iter()
            .filter(|receipt| !receipt.trim().is_empty())
            .filter(|receipt| seen.insert((*receipt).clone()))
            .filter(|receipt| !self.accepted_child_refs.contains(*receipt))
            .cloned()
            .collect();
        let identity = self.identity.clone();
        let mut entries = Vec::with_capacity(1 + pending.len());
        entries.push((Category::ModelMessage, identity.clone(), payload));
        for receipt in &pending {
            entries.push((
                Category::Branch,
                identity.clone(),
                serde_json::json!({
                    "kind": ASYNC_CONSUMED_EVENT_KIND,
                    "requestId": request_id,
                    "receipt": receipt,
                }),
            ));
        }
        let written = self.emit_batch(entries).await?;
        // The model message above names the provider's usage object, so the claim on those
        // bytes ends with its commit.
        if let Some(put) = provider_raw {
            put.adopt();
        }
        self.pending_child_refs.clear();
        let confirmed: Vec<String> = written
            .iter()
            .filter(|event| {
                event.category == Category::Branch
                    && event
                        .payload
                        .get("kind")
                        .and_then(serde_json::Value::as_str)
                        == Some(ASYNC_CONSUMED_EVENT_KIND)
            })
            .filter_map(|event| {
                event
                    .payload
                    .get("receipt")
                    .and_then(serde_json::Value::as_str)
                    .map(str::to_string)
            })
            .collect();
        let confirmed_set: std::collections::HashSet<&str> =
            confirmed.iter().map(String::as_str).collect();
        let refs: Vec<String> = pending
            .into_iter()
            .filter(|reference| {
                !self.accepted_child_refs.contains(reference)
                    && confirmed_set.contains(reference.as_str())
            })
            .collect();
        self.accepted_child_refs.extend(confirmed);
        if refs.is_empty() {
            return Ok(());
        }
        let Some(source) = self.runner.children.clone() else {
            return Ok(());
        };
        source.accepted(&TurnRunner::child_scope(&self.identity), &refs);
        Ok(())
    }

    /// The model this turn is talking to.
    ///
    /// An explicitly configured id wins; otherwise the provider's own model is
    /// used (the scripted provider declares one, the OpenAI-compatible adapter
    /// declares the model it was built with). An empty answer is a real error,
    /// not a name some other layer invented.
    pub(super) fn model_id(&self) -> String {
        let configured = self.runner.config.model_id.trim();
        if !configured.is_empty() {
            return configured.to_string();
        }
        self.runner.provider.default_model_id().trim().to_string()
    }

    /// The output ceiling one request may ask for, and the reason when it is none.
    ///
    /// The declared `maxOutputTokens` is a ceiling for the model, not a promise
    /// that this request has that much window left: the prompt already occupies
    /// part of it. A prompt that leaves no room is reported with both numbers
    /// instead of being sent as a request the endpoint can only reject.
    pub(super) fn request_output_tokens(
        &self,
        budget: &ContextBudget,
        prompt_tokens: u64,
    ) -> Result<u64, LoopError> {
        let asked = budget.request_output_tokens(prompt_tokens);
        if asked == 0 {
            // A named fact about the window, not a harness defect: `internal_error` here
            // told the user the loop had broken and gave the UI nothing to branch on.
            //
            // The numbers are the ones this request actually measured against — the declared
            // window, the prompt the assembler is about to send (which already includes the
            // base prompt, the capability snapshot and the tool declarations), and the answer
            // ceiling that was reserved — so "point the run at a model with a larger window"
            // comes with the number a caller can act on. There is deliberately no
            // "this build needs at least N tokens" promise: N was a claim about the baseline
            // growing, and a build that states a floor invites callers to treat it as an
            // admission rule instead of a fact about one model.
            let room = budget.max_tokens.saturating_sub(prompt_tokens);
            // D6: what the declaration set was when the refusal was decided. A caller who
            // reads "the catalog was already the smaller shape" knows the last remedy this
            // harness has is spent; a caller who reads "the full declarations are still
            // attached" knows the degradation was not applicable. Either way the fact is in
            // the refusal instead of being something the reader has to reconstruct.
            let declarations = match &self.tool_catalog {
                ToolCatalog::Degraded(cost) => format!(
                    "The tool declarations were already degraded to a catalog: {} tool(s) cost \
                     {} tokens as full schema and {} as a name plus one line, saving {}, and \
                     even that does not fit",
                    cost.tools,
                    cost.full_tokens,
                    cost.catalog_tokens,
                    cost.saved_tokens()
                ),
                ToolCatalog::Full => match self.offered_declarations().len() {
                    0 => "This turn attaches no tool declarations, so none could give way"
                        .to_string(),
                    tools => format!(
                        "The full declarations for {tools} tool(s) are still attached \
                         (`toolCatalogDegraded` is false): a catalog would not be smaller than \
                         the schema, or the overrun is not the declarations' to give (this \
                         request's own image parts, for instance)"
                    ),
                },
            };
            return Err(LoopError::ContextOverflow(format!(
                "the prompt is about {prompt_tokens} tokens (base prompt, capability snapshot \
                 and tool declarations included) against a declared context window of {} \
                 tokens, of which {} are reserved for the answer, so only {room} token(s) are \
                 left and no answer fits. {declarations}. The context was compacted as far as \
                 its own rules allow. Nothing was sent. Shorten the task, or declare a larger \
                 context window for this model",
                budget.max_tokens, budget.reserved_output_tokens
            )));
        }
        Ok(asked)
    }

    // Seven facts, each decided by a different caller and each required on this request
    // (the same shape the file already carries for `close_operation` / `finish_terminal`).
    #[allow(clippy::too_many_arguments)]
    pub(super) async fn model_call(
        &mut self,
        context: &pet_context::ContextState,
        messages: Vec<ChatMessage>,
        prompt_tokens: u64,
        reasoning_enabled: bool,
        deadline: Option<Duration>,
        intent: RequestIntent,
        offer_tools: bool,
    ) -> Result<ModelCall, LoopError> {
        self.model_call_with_recovery(
            context,
            messages,
            prompt_tokens,
            reasoning_enabled,
            deadline,
            intent,
            offer_tools,
            &mut None,
        )
        .await
    }

    #[allow(clippy::too_many_arguments)]
    pub(super) async fn model_call_with_recovery(
        &mut self,
        context: &pet_context::ContextState,
        mut messages: Vec<ChatMessage>,
        prompt_tokens: u64,
        reasoning_enabled: bool,
        deadline: Option<Duration>,
        intent: RequestIntent,
        offer_tools: bool,
        rejected_prompt: &mut Option<u64>,
    ) -> Result<ModelCall, LoopError> {
        if self.cancelled() {
            // The single most important guard in this file: a cancelled turn does
            // not call the model.
            return Ok(ModelCall::Cancelled);
        }
        // The epoch this request is booked under follows the **tool table it really attaches**.
        // A finalization (and a summary) sends no `tools` array, so the identity the assembly
        // recorded — the round's, with the turn's declarations — does not describe it. The
        // request itself is untouched: same messages, same system prompt, same cut. The summary
        // keeps that no-tools identity even while it reuses the conversation's system prefix.
        let restated = if offer_tools {
            None
        } else {
            context.made_with(&context_identity_with_tools(
                &self.base_context_identity(),
                &[],
            ))
        };
        let context: &pet_context::ContextState = restated.as_ref().unwrap_or(context);
        let limits = self.model_limits()?;
        let budget = self.context_budget(limits);
        let max_tokens = self.request_output_tokens(&budget, prompt_tokens)?;
        self.last_request_max_tokens = max_tokens;
        self.last_round_pruned_tool_calls = 0;
        // What this request's prompt is made of (AUTO-MODEL Task D). Three facts belong to this
        // site and to no other: whether the request really attaches the turn's tool table,
        // which output room it asked for, and what it carries beyond the assembly (image
        // payloads, a notice appended after it). Everything else is the assembly's own split,
        // which cannot drift from the estimate because both were computed from one expression.
        let composition = match intent {
            // A summary ask is composed over a frozen cut: its prompt is the reused system
            // prefix plus the material below, with no conversation messages or tool table, so
            // repeating the assembly's numbers here would describe bytes never sent.
            RequestIntent::Summary => Some(pet_context::standalone_composition(
                &messages, &budget, max_tokens,
            )),
            RequestIntent::Round
            | RequestIntent::ParentWrapUp
            | RequestIntent::Finalization
            | RequestIntent::Checkpoint => {
                context.context_composition.clone().map(|mut composition| {
                    // The tool number is a charge, and the basis is what stops a charge from
                    // being read as tokens of schema that reached the endpoint: a finalization
                    // and a summary ask withhold the tools, and so does a round whose model
                    // cannot call them.
                    composition.tool_schema_basis = if intent == RequestIntent::Checkpoint {
                        composition.tool_schema_tokens = 0;
                        pet_context::ToolSchemaBasis::AssemblyCharge
                    } else if offer_tools {
                        pet_context::ToolSchemaBasis::Attached
                    } else {
                        pet_context::ToolSchemaBasis::AssemblyCharge
                    };
                    composition.reserved_output_tokens = max_tokens;
                    composition.charge_request_extra(
                        prompt_tokens.saturating_sub(composition.stated_total()),
                    );
                    composition
                })
            }
        };
        let recovery_limit = rejected_prompt.take();
        let prompt_limit = budget
            .max_tokens
            .saturating_sub(max_tokens)
            .min(recovery_limit.map_or(u64::MAX, |previous| previous.saturating_sub(1)));
        let ledger = AttemptLedger::new(prompt_tokens, prompt_limit);
        let refresh = match intent {
            // A summary ask carries no live application: it is composed over a frozen cut.
            RequestIntent::Summary => None,
            _ => self.application_refresh(
                context,
                &mut messages,
                super::application::ApplicationRoom {
                    // What the window leaves after the answer ceiling this request asks for.
                    // The re-read may not spend it: a row that does not fit stays in the
                    // candidate for a later POST instead of turning a request that fitted
                    // into one the endpoint has to reject (B2).
                    prompt_room: prompt_limit,
                    prompt_tokens,
                },
            )?,
        };
        if refresh.is_none() && prompt_tokens > prompt_limit {
            return Err(LoopError::ContextOverflowRecovery(format!(
                "the endpoint rejected about {} prompt tokens; the recovery still needs {prompt_tokens} tokens. Nothing was re-sent",
                prompt_limit.saturating_add(1)
            )));
        }
        let request_id = format!("request:{}-{}", self.turn_suffix, self.model_calls + 1);
        let request = ProviderRequest {
            request_id: request_id.clone(),
            provider_id: self.runner.provider.provider_id().to_string(),
            model_id: self.model_id(),
            messages,
            // A wrap-up request is asked for the answer, not for more work: the tools
            // are withheld so the reply can only be words.
            tools: if offer_tools {
                self.request_declarations()
            } else {
                Vec::new()
            },
            max_tokens,
            reasoning_enabled,
            // The two bounds the caller owns (H0-A10, H0-A11): what is left of the
            // user's request ceiling, and the wall clock this request may run against.
            // An adapter that retries inside `stream` spends the first and waits inside
            // the second, so its retries are no longer invisible here.
            attempts_remaining: match intent {
                // A round is bounded by what the user's ceiling has left, retries included.
                RequestIntent::Round => self.remaining_request_attempts(),
                // Without a request ceiling the adapter may retry a transient refusal
                // inside the same continuation. A capped recovery still gets one POST.
                RequestIntent::Finalization if self.runner.request_limit().is_none() => u32::MAX,
                RequestIntent::ParentWrapUp
                | RequestIntent::Finalization
                | RequestIntent::Checkpoint => 1,
                // A summary is one request or none: it has a deterministic fallback, so a
                // retry would spend the user's budget on a summary that is already written.
                RequestIntent::Summary => 1,
            },
            deadline_ms: deadline.map(|value| value.as_millis().min(u128::from(u64::MAX)) as u64),
        };
        // Delivery proofs are only for pictures this final request actually carries: the
        // turn's admitted state can still name a picture folded out of the assembly.
        self.retain_pending_wire_tool_media(&request.messages);
        self.last_request_id = Some(request_id.clone());
        if let Some(observer) = &self.runner.request_observer {
            observer.observe(&self.identity, intent, &request);
        }
        // The intent is the fact a transport needs to tell the two kinds of streamed text
        // apart; it is read here because this is the only place that states it.
        let purpose = match intent {
            RequestIntent::Summary => DisplayPurpose::CompactionSummary,
            RequestIntent::Round
            | RequestIntent::ParentWrapUp
            | RequestIntent::Finalization
            | RequestIntent::Checkpoint => DisplayPurpose::Answer,
        };
        // The liveness clock for this one request: stamped by every sink callback
        // and by the framing layer's valid-chunk report, read by the watchdog
        // below. Created here, before the stream exists, because the wait for the
        // first chunk is measured from the moment the request is handed over.
        let activity = idle::StreamActivity::new();
        let mut sink = StreamingSink::new(
            if intent == RequestIntent::Checkpoint {
                Arc::new(crate::NullDisplay)
            } else {
                self.control.display.clone()
            },
            self.identity.clone(),
            purpose,
            &mut self.display_revisions,
            activity.clone(),
        );
        let cancel = self.control.cancel.clone();
        let policy = self
            .runner
            .config
            .stream_idle_enabled
            .then_some(self.runner.config.stream_idle);
        let request_cancel = if policy.is_some_and(|policy| policy.tick().is_some()) {
            cancel.child()
        } else {
            cancel.clone()
        };
        let _interrupted_request = super::interrupted::track_request(
            &request_id,
            intent,
            &context.cache_epoch,
            prompt_tokens,
            composition.clone(),
            ledger.clone(),
        );
        let future = if intent == RequestIntent::ParentWrapUp {
            self.runner
                .provider
                .stream_parent_wrap_up(request, &mut sink, request_cancel.clone())
        } else {
            self.runner
                .provider
                .stream(request, &mut sink, request_cancel.clone())
        };
        let per_dispatch = self.runner.provider.dispatch_accounting()
            == pet_kernel::ports::DispatchAccounting::PerDispatch;
        let mut polled = false;
        let invoke = async {
            polled = true;
            future.await
        };
        let streamed = ATTEMPT_LEDGER.scope(
            ledger.clone(),
            super::application::REFRESH.scope(refresh, invoke),
        );
        // Both timers and Stop arbitrate the same in-flight provider future.
        let watch = idle::StreamWatch {
            deadline,
            cancel,
            request_cancel,
            activity,
            policy,
            reasoning_enabled,
            display: self.control.display.clone(),
            identity: self.identity.clone(),
        };
        // Clear a previous attempt's unserved partial only here, when this Round's stream
        // is actually about to start. A cancel or pre-stream refusal before this point
        // still commits the earlier partial under its own requestId; once this stream
        // starts, the old value must not bleed into it.
        if intent == RequestIntent::Round {
            self.pending_partial_assistant = None;
        }
        let driven = idle::drive_stream(streamed, &watch).await;
        self.last_round_pruned_tool_calls = sink.pruned_tool_calls;
        let streamed_text = std::mem::take(&mut sink.text);
        let streamed_reasoning = std::mem::take(&mut sink.reasoning);
        let observed = &std::mem::take(&mut sink.usage);
        drop(sink);
        let sent = ledger.sent();
        let transport_entered = ledger.transport_entered();
        let dispatched = !sent.is_empty();
        let attempt_composition = |delta| {
            composition.clone().map(|mut composition| {
                composition.charge_reviewed_slot(delta);
                composition
            })
        };
        for (index, frame) in sent.iter().enumerate().take(sent.len().saturating_sub(1)) {
            let reason = frame.failure_stage.map_or(
                pet_kernel::ports::USAGE_MISSING_HTTP_ERROR_NO_BODY,
                |stage| stage.usage_missing_reason(),
            );
            self.book_request(BookedRequest {
                request_id: &request_id,
                intent,
                reasoning_enabled,
                tools_offered: offer_tools,
                epoch_id: &context.cache_epoch,
                prompt_tokens: frame.prompt_tokens,
                composition: attempt_composition(frame.delta),
                fact: RequestFact::unobserved(reason),
                ordinal: Some(index as u32 + 1),
            });
        }
        let attempt = sent.last().map(|frame| {
            (
                sent.len() as u32,
                frame.prompt_tokens,
                attempt_composition(frame.delta),
            )
        });
        let (ordinal, prompt_tokens, composition) = match attempt {
            Some((ordinal, tokens, composition)) => (Some(ordinal), tokens, composition),
            None => (None, prompt_tokens, composition),
        };
        let legacy = !per_dispatch && !transport_entered && polled;
        let invoked = legacy
            && (!self.runner.config.provider_refuses_before_dispatch
                || ledger.invocation_started());
        let bookable = dispatched || invoked;
        let known_failure = sent.last().and_then(|frame| frame.failure_stage);
        let last_failure =
            || known_failure.map(|stage| RequestFact::unobserved(stage.usage_missing_reason()));
        let result = match driven {
            idle::StreamDrive::Completed(result) => result,
            idle::StreamDrive::Deadline => {
                // The request was sent and no usage object arrived: an explicit
                // absence, with the prompt charged as a labelled estimate.
                if bookable {
                    self.book_request(BookedRequest {
                        request_id: &request_id,
                        intent,
                        reasoning_enabled,
                        tools_offered: offer_tools,
                        epoch_id: &context.cache_epoch,
                        prompt_tokens,
                        composition: composition.clone(),
                        fact: last_failure()
                            .unwrap_or_else(|| {
                                RequestFact::unobserved(
                                    pet_kernel::ports::USAGE_MISSING_PROVIDER_DID_NOT_REPORT,
                                )
                            })
                            .with_observation(observed),
                        ordinal,
                    });
                }
                // The provider was streaming when the turn's own bound fired: the request was
                // sent (only its report is missing), so its prefix is on the wire.
                self.note_dispatch(intent, bookable, context).await?;
                self.note_unserved_partial_stream(
                    intent,
                    &request_id,
                    &streamed_text,
                    &streamed_reasoning,
                    FinishReason::Error,
                );
                return Ok(ModelCall::TimedOut);
            }
            idle::StreamDrive::CancelUnconfirmed => {
                self.provider_stop_unconfirmed = true;
                if bookable {
                    self.book_request(BookedRequest {
                        request_id: &request_id,
                        intent,
                        reasoning_enabled,
                        tools_offered: offer_tools,
                        epoch_id: &context.cache_epoch,
                        prompt_tokens,
                        composition: composition.clone(),
                        fact: last_failure()
                            .unwrap_or_else(|| {
                                RequestFact::unobserved(
                                    pet_kernel::ports::USAGE_MISSING_PROVIDER_DID_NOT_REPORT,
                                )
                            })
                            .with_observation(observed),
                        ordinal,
                    });
                }
                self.note_dispatch(intent, bookable, context).await?;
                self.note_unserved_partial_stream(
                    intent,
                    &request_id,
                    &streamed_text,
                    &streamed_reasoning,
                    FinishReason::Cancelled,
                );
                return Ok(ModelCall::Cancelled);
            }
            idle::StreamDrive::IdleTimeout(fact) => {
                self.provider_stop_unconfirmed |= fact.stopped_attempts.is_none();
                let error = fact.provider_error();
                if bookable {
                    self.book_request(BookedRequest {
                        request_id: &request_id,
                        intent,
                        reasoning_enabled,
                        tools_offered: offer_tools,
                        epoch_id: &context.cache_epoch,
                        prompt_tokens,
                        composition: composition.clone(),
                        fact: RequestFact::failed_with_frame(&error, known_failure)
                            .with_observation(observed),
                        ordinal,
                    });
                }
                // The request really went out — its silence is the endpoint's fact,
                // not a refusal decided before dispatch.
                self.note_dispatch(intent, bookable, context).await?;
                self.note_unserved_partial_stream(
                    intent,
                    &request_id,
                    &streamed_text,
                    &streamed_reasoning,
                    FinishReason::Error,
                );
                return Ok(ModelCall::IdleTimeout(error, fact));
            }
        };
        match result {
            Ok(mut outcome) => {
                // A report came back. This is the first fact a budget wrap-up needs: a
                // turn whose every request died without one has nothing to put into words.
                self.answered_requests = self.answered_requests.saturating_add(1);
                if !outcome.usage.is_measured() && observed.is_measured() {
                    outcome.usage = observed.clone();
                }
                if dispatched || legacy {
                    self.book_request(BookedRequest {
                        request_id: &request_id,
                        intent,
                        reasoning_enabled,
                        tools_offered: offer_tools,
                        epoch_id: &context.cache_epoch,
                        prompt_tokens,
                        composition: composition.clone(),
                        fact: RequestFact::Answered(&outcome),
                        ordinal,
                    });
                }
                self.note_dispatch(intent, dispatched || legacy, context)
                    .await?;
                if self.cancelled() {
                    self.note_unserved_partial_stream(
                        intent,
                        &request_id,
                        &outcome.text,
                        &outcome.reasoning,
                        FinishReason::Cancelled,
                    );
                    return Ok(ModelCall::Cancelled);
                }
                if !outcome_served(&outcome) {
                    self.note_unserved_partial_stream(
                        intent,
                        &request_id,
                        &outcome.text,
                        &outcome.reasoning,
                        outcome.finish_reason,
                    );
                }
                Ok(ModelCall::Answered(outcome))
            }
            Err(error) if error.class == ProviderErrorClass::Cancelled => {
                if dispatched
                    || (invoked
                        && (ledger.invocation_started()
                            || error.stage.is_some()
                            || error.attempts > 0))
                {
                    let fact = RequestFact::failed_with_frame(&error, known_failure)
                        .with_observation(observed);
                    self.book_request(BookedRequest {
                        request_id: &request_id,
                        intent,
                        reasoning_enabled,
                        tools_offered: offer_tools,
                        epoch_id: &context.cache_epoch,
                        prompt_tokens,
                        composition: composition.clone(),
                        fact,
                        ordinal,
                    });
                }
                // A cancellation is only a dispatch when the attempt says it had a wire stage: a
                // Stop that landed before the request left sends nothing.
                self.note_dispatch(
                    intent,
                    dispatched || (legacy && error.stage.is_some()),
                    context,
                )
                .await?;
                self.note_unserved_partial_stream(
                    intent,
                    &request_id,
                    &streamed_text,
                    &streamed_reasoning,
                    FinishReason::Cancelled,
                );
                Ok(ModelCall::Cancelled)
            }
            // The caller's own bound fired: the same fact as a timed-out future above, so
            // it takes the same branch rather than becoming a provider failure (H0-A12).
            Err(error) if error.deadline_exceeded => {
                if bookable {
                    let fact = RequestFact::failed_with_frame(&error, known_failure)
                        .with_observation(observed);
                    self.book_request(BookedRequest {
                        request_id: &request_id,
                        intent,
                        reasoning_enabled,
                        tools_offered: offer_tools,
                        epoch_id: &context.cache_epoch,
                        prompt_tokens,
                        composition: composition.clone(),
                        fact,
                        ordinal,
                    });
                }
                self.note_dispatch(
                    intent,
                    dispatched || (legacy && error.stage.is_some()),
                    context,
                )
                .await?;
                self.note_unserved_partial_stream(
                    intent,
                    &request_id,
                    &streamed_text,
                    &streamed_reasoning,
                    FinishReason::Error,
                );
                Ok(ModelCall::TimedOut)
            }
            // A refusal decided **before dispatch** is not a model call. Only the runner can
            // say whether its provider does that (`LoopConfig::
            // provider_refuses_before_dispatch`, set where the budget wrapper is installed),
            // because the error itself cannot: a `RequestRejected` with no wire stage looks
            // exactly the same whether it came from a budget wrapper that sent nothing or
            // from a provider double standing in for an endpoint that answered 400. So the
            // rule is stated by the caller, and `stage: None` then confirms that nothing
            // reached the wire. Booking it would put an attempt no endpoint ever saw into the
            // request count and leave a usage row whose absence is a request that never
            // happened. The refusal still travels out as `ModelCall::Failed`, so the turn's
            // terminal names the reason instead of stopping silently.
            Err(error)
                if !dispatched && error.class == ProviderErrorClass::ParentBudgetExhausted =>
            {
                Ok(ModelCall::Failed(error))
            }
            Err(error)
                if recovery_limit.is_some()
                    && transport_entered
                    && !dispatched
                    && error.class == ProviderErrorClass::RequestRejected
                    && error.stage.is_none() =>
            {
                // The bounded recovery's own prompt cap, refused before anything was put on
                // the wire by this call. It is checked before the before-dispatch guard
                // below: that guard exists for a provider *wrapper*'s refusal (it never
                // enters the transport), while this one is the ledger's cap after the
                // transport was entered (`transport_entered`) and no frame was sent.
                Err(LoopError::ContextOverflowRecovery(error.message))
            }
            Err(error)
                if !dispatched
                    && !ledger.invocation_started()
                    && self.runner.config.provider_refuses_before_dispatch
                    && error.stage.is_none()
                    && error.class == ProviderErrorClass::RequestRejected =>
            {
                Ok(ModelCall::Failed(error))
            }
            Err(error) => {
                if pet_kernel::overflow::is_context_overflow(&error) {
                    *rejected_prompt = Some(prompt_tokens);
                }
                // What this request cost is what its own failure says: the usage the
                // attempt had already observed, or an absence whose reason its stage is
                // allowed to claim (H0-A20). It used to be `http_error_no_body` for
                // everything that was not a cancellation, which is a claim a stream that
                // broke mid-answer never made.
                if dispatched || legacy {
                    self.book_request(BookedRequest {
                        request_id: &request_id,
                        intent,
                        reasoning_enabled,
                        tools_offered: offer_tools,
                        epoch_id: &context.cache_epoch,
                        prompt_tokens,
                        composition: composition.clone(),
                        fact: RequestFact::failed_with_frame(&error, known_failure)
                            .with_observation(observed),
                        ordinal,
                    });
                }
                // The stage is what separates "the endpoint answered and then broke" from "the
                // adapter refused to build the request": only the first is a dispatch.
                self.note_dispatch(
                    intent,
                    dispatched || (legacy && error.stage.is_some()),
                    context,
                )
                .await?;
                self.note_unserved_partial_stream(
                    intent,
                    &request_id,
                    &streamed_text,
                    &streamed_reasoning,
                    FinishReason::Error,
                );
                Ok(ModelCall::Failed(error))
            }
        }
    }

    /// Remembers this request as the conversation's last **dispatched** request.
    ///
    /// Called once the endpoint has really seen the bytes, and never earlier. Which requests
    /// count, and why:
    ///
    /// * an answered request, obviously;
    /// * a failure that reports a wire stage — the bytes reached the endpoint, its input tokens
    ///   were spent, and its prefix may be cached;
    /// * the loop's own wall-clock bound firing while the provider streams (the request was sent;
    ///   only its report is missing).
    ///
    /// What does not count: anything decided **before** the request is handed over — no room for
    /// an answer, a budget already spent, a cancellation that landed first, an adapter that refused
    /// to build the request (`stage: None`). Remembering one of those would make the next
    /// comparison describe a prompt the endpoint never saw, so a clean prefix would be measured
    /// against a phantom and a real prefix break could be hidden behind it.
    ///
    /// Requests that are not a formal Round are excluded even when they were dispatched. A
    /// **summary ask** is composed over a frozen cut and not over the conversation's prefix, so
    /// the next round's prompt is not an extension of it. A **checkpoint** carries the gate's own
    /// instruction appended after the conversation, and a **finalization** request deliberately
    /// sends no tool declarations while the state it was composed from states the full table —
    /// the projection would describe a request shape that never existed.
    async fn note_dispatch(
        &mut self,
        intent: RequestIntent,
        dispatched: bool,
        context: &pet_context::ContextState,
    ) -> Result<(), LoopError> {
        if !dispatched || intent != RequestIntent::Round {
            return Ok(());
        }
        // The wire has now seen this prompt, so the assembly it was built from is a comparison
        // point the next round (or the next turn, through the runner's memory) may name. A
        // later draft (checkpoint, forced fold, refusal rebuild) does not replace it until it
        // is itself dispatched.
        if let Some(baseline) = context.prefix_baseline() {
            self.last_dispatched_round = Some(baseline);
        }
        self.runner.remember_baseline(context);
        // The durable half (CACHE Task 2): the epoch this request was booked under, what it
        // carried and the guard's verdict, so a restart can compare its first request against
        // this one and `(profileId, epochId)` epochs can be rebuilt from the log.
        //
        // `baselineSource` is the assembly's own answer, not a counter here: the guard's
        // comparison point and its origin are one decision inside `pet_context`, so the record
        // cannot state an origin without a comparison (or a comparison with no origin — the
        // defect this replaces, where a per-turn origin met a per-request verdict and an
        // attempt that never reached the wire was reported as `process`).
        let payload = serde_json::json!({
            "epochId": context.cache_epoch,
            "projection": context.request_projection,
            "assertion": context.prefix_assertion,
            "baselineSource": context.baseline_source.as_str(),
            "driftGeneration": context.prefix_drift_generation,
        });
        let identity = self.identity.clone();
        self.emit(Category::ContextProjection, &identity, payload)
            .await?;
        Ok(())
    }

    /// Writes this request's runtime snapshot into the audit trail.
    ///
    /// The row carries the canonical digest **and** the four revisions and the two tool
    /// lists it was taken over, because a digest alone answers "was it the same?" and not
    /// "which configuration was it?". A failure to write it is reported as a `warning`
    /// diagnostic: a turn that cannot say which snapshot it ran under must not look like one
    /// that can.
    fn record_request_snapshot(&mut self, request_id: &str, intent: RequestIntent) {
        let stage = match intent {
            RequestIntent::Round => "request",
            RequestIntent::ParentWrapUp | RequestIntent::Finalization => "request:finalization",
            RequestIntent::Checkpoint => "request:checkpoint",
            RequestIntent::Summary => "request:summary",
        };
        let turn_ref = self
            .identity
            .turn_id
            .as_deref()
            .or(self.identity.operation_id.as_deref());
        let detail = self
            .snapshot
            .audit_detail(stage, turn_ref, Some(request_id));
        if let Err(error) = self.store().audit("runtime_snapshot", detail) {
            // This used to go into a per-turn list nothing read. The failure is a thing a
            // person has to be told: a turn that cannot say which snapshot it ran under must
            // not look like one that can.
            self.control.display.diagnostic(
                &self.identity,
                "warning",
                &format!(
                    "{request_id}: the runtime snapshot digest {} could not be written to the \
                     audit trail ({error}), so which configuration was in force for this request \
                     is not answerable from the record",
                    self.snapshot.digest
                ),
            );
        }
    }

    /// Books one request: what it cost, which attempt it reached, and — when the provider
    /// reported it — the HTTP attempts it spent.
    ///
    /// HTTP frames carry their own ordinal and each cost one call. Only a legacy
    /// invocation falls back to the provider's attempts (or one if unreported).
    fn book_request(&mut self, booking: BookedRequest<'_>) {
        let BookedRequest {
            request_id,
            intent,
            epoch_id,
            prompt_tokens,
            composition,
            fact,
            ordinal,
            reasoning_enabled,
            tools_offered,
        } = booking;
        // The snapshot this request went out under, recorded before anything else about it:
        // a question asked later ("was the model told about a tool the dispatch refused?")
        // is answered by comparing digests, not by re-deriving the answer from today's
        // configuration.
        if ordinal.unwrap_or(1) == 1 {
            self.record_request_snapshot(request_id, intent);
        }
        let attempt = ordinal.unwrap_or_else(|| fact.attempts().max(1));
        self.model_calls = self
            .model_calls
            .saturating_add(u64::from(ordinal.map_or(attempt, |_| 1)));
        let outcome = match &fact {
            RequestFact::Answered(outcome) => Some(*outcome),
            _ => None,
        };
        let row = attempt_usage_row(
            request_id,
            intent,
            epoch_id,
            prompt_tokens,
            composition,
            fact.usage(),
            attempt,
            outcome,
            Some(reasoning_enabled),
            Some(tools_offered),
            usage::previous_round_usage(&self.request_usage),
        );
        if row.usage.is_measured() {
            self.tokens_measured += row.usage.total();
        } else if let Some(charge) = &row.estimated {
            self.tokens_estimated += charge.total();
        } else if let Some(charge) = &row.reserved {
            self.tokens_reserved += charge.total();
        }
        super::interrupted::booked(&row);
        self.request_usage.push(row);
    }

    /// Logical requests whose latest attempt still has no provider report.
    pub(super) fn missing_usage_requests(&self) -> Vec<String> {
        usage::missing_usage_requests(&self.request_usage)
    }

    /// True iff every request of this turn got a provider-reported usage.
    pub(super) fn usage_complete(&self) -> bool {
        self.missing_usage_requests().is_empty()
    }

    /// Logical requests the endpoint answered with no body at all (W8-BUDGET ①): the
    /// ones whose charge is a reservation rather than an estimate of a served request.
    pub(super) fn reserved_usage_requests(&self) -> Vec<String> {
        usage::unanswered_requests(&self.request_usage)
    }

    /// Whether this turn may ask again after an empty completion.
    ///
    /// The gate is turn state, not provider state, which is why the decision lives here
    /// rather than in the adapter's retry policy: a retry is booked as a real request
    /// and bounded by the turn's own allowance. Every condition is a fact:
    ///
    /// * no operation came back unknown — the workspace is not a state to build on;
    /// * not cancelled — a cancelled turn sends nothing further;
    /// * the request ceiling still allows one — a retry is a real request and is booked
    ///   as one;
    /// * the class has retries left — [`EMPTY_COMPLETION_RETRY_LIMIT`] bounded re-asks.
    ///
    /// Whether a tool already ran this turn does **not** gate a re-ask: a request that
    /// produced no output replayed nothing, and the tool calls of earlier requests are
    /// already in the transcript with their results. Refusing on `tool_executions > 0`
    /// turned a long turn's transient silence into a terminal failure (2026-12-18).
    pub(super) fn empty_completion_retry_allowed(&self) -> bool {
        self.bounded_retry_gate(self.empty_completions, EMPTY_COMPLETION_RETRY_LIMIT)
    }

    /// Why an empty completion was not asked again, in words a reader can act on.
    pub(super) fn empty_completion_retry_refusal(&self) -> String {
        if self.empty_completions >= EMPTY_COMPLETION_RETRY_LIMIT {
            return format!(
                "the {EMPTY_COMPLETION_RETRY_LIMIT} retries this turn may make for an empty \
                 completion have been made"
            );
        }
        if self.cancelled() {
            return "the turn was cancelled, so no further request was made".to_string();
        }
        if self.side_effect_unknown {
            return "an operation's outcome is unknown, so the workspace is not a state to \
                    rebuild from"
                .to_string();
        }
        match self.spent_ceiling() {
            Some((code, detail)) => format!("{code} is spent ({detail})"),
            None => "the request ceiling leaves no room for another request".to_string(),
        }
    }

    /// Whether an unreadable tool call may be retried *now*.
    ///
    /// The same questions the empty-completion retry asks, for the same reason, and
    /// deliberately the same shape: this is bounded model-output recovery in the turn's
    /// own state, not a second retry framework. What differs is what the retry *carries* —
    /// a note, never the identical prompt (see [`TurnSession::write_malformed_call_note`]).
    ///
    /// The failure this exists for is on the record twice in one real-provider batch
    /// (`evidence/45/d1-coding/runs/d1c-s2d`, `d1c-s2f`): a long `exec.run` argument
    /// string whose JSON was corrupted in transit, 3 693 and 4 103 completion tokens
    /// against an 8 192-token request ceiling, and a turn that died `provider_error` with
    /// the work going fine.
    pub(super) fn malformed_call_retry_allowed(&self) -> bool {
        self.bounded_retry_gate(self.malformed_call_retries, MALFORMED_CALL_RETRY_LIMIT)
    }

    /// The facts every bounded retry of this turn is gated on, written once.
    ///
    /// The gate is the same for an empty completion, an unreadable tool call and a
    /// stream that never spoke, because the question is the same: may *this turn*
    /// spend another request asking again? What differs between the three is what
    /// the retry carries, which counter says it already happened and the class's own
    /// allowance — all stay with the caller. `retries_used` is that counter and `limit`
    /// is the class allowance.
    ///
    /// `tool_executions` is deliberately **not** part of this gate: a request that
    /// produced no output (empty completion, unreadable call, silence before the first
    /// chunk) replayed nothing, and tool calls from earlier requests are already in the
    /// transcript with their results. Gating on `tool_executions == 0` made all three
    /// recoveries dead in every long turn — one provider silence after the first tool
    /// call ended the whole turn (S2/S4/S5, 2026-12-18).
    fn bounded_retry_gate(&self, retries_used: u32, limit: u32) -> bool {
        retries_used < limit
            && !self.side_effect_unknown
            && !self.cancelled()
            && self.spent_ceiling().is_none()
    }

    /// Wait the configured retry backoff before another attempt, returning `false` when
    /// Stop cancelled the turn during the wait. The wait is cancelled promptly because it
    /// races the turn's cancel token directly; an explicit turn wall budget that runs out
    /// during the wait ends the wait too (the next call then reports the wall-clock bound
    /// instead of sleeping through a backoff the turn can no longer afford).
    pub(super) async fn wait_retry_backoff(&mut self, retries_used: u32) -> bool {
        if self.cancelled() {
            return false;
        }
        let delay = self
            .runner
            .config
            .retry_backoff
            .delay(retries_used, RetryBackoff::clock_sample());
        let wall_left = self.wall_clock_remaining();
        tokio::select! {
            biased;
            _ = self.control.cancel.cancelled() => false,
            _ = async {
                match wall_left {
                    Some(remaining) => tokio::time::sleep(remaining).await,
                    None => std::future::pending::<()>().await,
                }
            } => true,
            _ = tokio::time::sleep(delay) => !self.cancelled(),
        }
    }

    /// Whether a pre-content silence may be re-asked *now*.
    ///
    /// Same gate, same reason: a stream that never produced a byte is the endpoint
    /// never pronouncing on the request, so a re-ask replays nothing the user saw —
    /// but it is still a real request on the wire, spent from the same budget. The
    /// phase decides whether this is even asked: a mid-stream silence is never
    /// re-asked at all (see the `IdleTimeout` arm of `run_model_rounds`).
    pub(super) fn stream_idle_retry_allowed(&self) -> bool {
        self.bounded_retry_gate(self.stream_idle_retries, STREAM_IDLE_RETRY_LIMIT)
    }

    /// Why a silent stream's re-ask did not happen, in words a reader can act on.
    pub(super) fn stream_idle_retry_refusal(&self) -> String {
        if self.stream_idle_retries >= STREAM_IDLE_RETRY_LIMIT {
            return format!(
                "the {STREAM_IDLE_RETRY_LIMIT} re-asks this turn may make for a silent stream \
                 have been made"
            );
        }
        if self.cancelled() {
            return "the turn was cancelled, so no further request was made".to_string();
        }
        if self.side_effect_unknown {
            return "an operation's outcome is unknown, so the workspace is not a state to \
                    rebuild from"
                .to_string();
        }
        match self.spent_ceiling() {
            Some((code, detail)) => format!("{code} is spent ({detail})"),
            None => "the request ceiling leaves no room for another request".to_string(),
        }
    }

    /// Why a malformed tool call retry did not happen, in words a reader can act on.
    pub(super) fn malformed_call_retry_refusal(&self) -> String {
        if self.malformed_call_retries >= MALFORMED_CALL_RETRY_LIMIT {
            return format!(
                "the {MALFORMED_CALL_RETRY_LIMIT} retries this turn may make for an unreadable \
                 tool call have been made"
            );
        }
        if self.cancelled() {
            return "the turn was cancelled, so no further request was made".to_string();
        }
        if self.side_effect_unknown {
            return "an operation's outcome is unknown, so the workspace is not a state to \
                    rebuild from"
                .to_string();
        }
        match self.spent_ceiling() {
            Some((code, detail)) => format!("{code} is spent ({detail})"),
            None => "the request ceiling leaves no room for another request".to_string(),
        }
    }
}

#[allow(clippy::too_many_arguments)]
pub(super) fn attempt_usage_row(
    request_id: &str,
    intent: RequestIntent,
    epoch_id: &str,
    prompt_tokens: u64,
    composition: Option<pet_context::ContextComposition>,
    usage: Usage,
    attempt: u32,
    outcome: Option<&ProviderOutcome>,
    reasoning_enabled: Option<bool>,
    tools_offered: Option<bool>,
    previous: Option<&RequestUsageRecord>,
) -> RequestUsageRecord {
    let request_kind = match intent {
        RequestIntent::ParentWrapUp | RequestIntent::Finalization | RequestIntent::Checkpoint => {
            RequestKind::Finalization
        }
        // The contract's own name for this row (`contracts/context.md` §8.1):
        // `compaction`. Until this build asked the model to write a summary, no row
        // carried it, because compaction issued no request at all.
        RequestIntent::Summary => RequestKind::Compaction,
        RequestIntent::Round => match outcome {
            Some(outcome) if outcome_delivers_body(outcome) => RequestKind::Answer,
            _ => RequestKind::Planner,
        },
    };
    // W8-BUDGET ①: the charge a missing report carries depends on whether the
    // endpoint ever answered. A request it *served* without usage is a real gap in
    // what this build knows, and its charge is an estimate. A request it never
    // answered has nothing to estimate: its charge is a reservation, kept in its own
    // number and its own list. Both are still charged against the token gate —
    // that is the whole reason the conservative charge exists.
    let mut estimated = None;
    let mut reserved = None;
    if !usage.is_measured() {
        let charge = usage::conservative_estimate(prompt_tokens, outcome);
        match usage::RequestAnswer::of(&usage) {
            usage::RequestAnswer::Served => estimated = Some(charge),
            usage::RequestAnswer::NoAnswer => reserved = Some(charge),
        }
    }
    let cache = CacheObservation::observe(previous, epoch_id, request_kind, &usage);
    let shape = RequestShape::observe(
        intent.wire_word(),
        request_kind.is_round(),
        reasoning_enabled,
        tools_offered,
        previous,
    );
    let mut row = RequestUsageRecord::for_request(
        request_id,
        request_kind,
        epoch_id,
        usage,
        attempt,
        estimated,
        cache,
    )
    .with_request_shape(shape);
    if let Some(reserved) = reserved {
        row = row.with_reserved(reserved);
    }
    // What this request's prompt was made of, when the caller stated it: an estimate split,
    // attaching the provider's own input as its own `measured` (never in place of it).
    if let Some(composition) = composition {
        row = row.with_context_composition(composition);
    }
    row
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::idle::tests::{test_policy, watch_for};
    use crate::idle::{drive_stream, IdlePhase, StreamActivity, StreamDrive};

    #[tokio::test(start_paused = true)]
    async fn metadata_without_content_keeps_the_thinking_allowance() {
        let activity = StreamActivity::new();
        let watch = watch_for(&activity, test_policy(), true);
        let mut revisions = DisplayRevisions::default();
        let mut sink = StreamingSink::new(
            watch.display.clone(),
            watch.identity.clone(),
            DisplayPurpose::Answer,
            &mut revisions,
            activity,
        );
        let drive = drive_stream(
            async {
                // Role/metadata JSON reports a wire event but supplies no delta.
                sink.on_wire_event();
                sink.on_text("");
                sink.on_reasoning("");
                sink.on_wire_event();
                sink.on_usage(Usage::reported(10, 0));
                std::future::pending().await
            },
            &watch,
        )
        .await;
        let StreamDrive::IdleTimeout(fact) = drive else {
            panic!("the silent thinker must eventually time out: {drive:?}");
        };
        assert_eq!(fact.phase, IdlePhase::LongThinking);
        assert_eq!(fact.threshold, Duration::from_millis(1_000));
        assert_eq!(fact.waited_grace, Duration::ZERO);
    }
}
