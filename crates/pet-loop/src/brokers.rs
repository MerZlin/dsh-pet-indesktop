use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use pet_kernel::event::RespondedBy;
use pet_kernel::ports::AcceptanceReceipt;
use pet_kernel::question::QuestionStatus;
use pet_kernel::time::{now_epoch_millis, now_rfc3339_millis};
use pet_kernel::{CancelToken, Identity};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

#[derive(Clone)]
pub struct ApprovalDelegation {
    pub parent_identity: Identity,
    pub task_id: String,
    pub expires_at: String,
    pub parent_cancel: CancelToken,
    pub active: Arc<std::sync::atomic::AtomicBool>,
    pub parent_ended: Arc<std::sync::atomic::AtomicBool>,
}
impl std::fmt::Debug for ApprovalDelegation {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("ApprovalDelegation")
            .field("parent_identity", &self.parent_identity)
            .field("task_id", &self.task_id)
            .finish()
    }
}
impl ApprovalDelegation {
    pub fn new(parent_identity: Identity, task_id: String, parent_cancel: CancelToken) -> Self {
        Self {
            parent_identity,
            task_id,
            expires_at: in_millis(120_000),
            parent_cancel,
            active: Arc::new(std::sync::atomic::AtomicBool::new(true)),
            parent_ended: Arc::new(std::sync::atomic::AtomicBool::new(false)),
        }
    }
    pub fn valid(&self) -> bool {
        self.active.load(Ordering::SeqCst)
            && !self.parent_ended.load(Ordering::SeqCst)
            && !self.parent_cancel.is_cancelled()
            && pet_kernel::time::parse_rfc3339_millis(&self.expires_at)
                .is_some_and(|end| now_epoch_millis() < end)
    }
    pub fn to_value(&self) -> Value {
        json!({"parentIdentity":self.parent_identity,"taskId":self.task_id,"expiresAt":self.expires_at})
    }
}

#[derive(Clone, Debug)]
pub struct ApprovalRequest {
    pub identity: Identity,
    pub request_id: String,
    pub operation_id: String,
    pub approval_revision: u64,
    pub expires_at: String,
    pub target_digest: String,
    pub summary: String,
    pub notification_id: String,
    pub tool_name: String,
    pub normalized_target: String,
    pub delegation: Option<ApprovalDelegation>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ApprovalDecision {
    Allow,
    Deny,
    Expired,
    Cancelled,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ApprovalReply {
    pub reason: Option<String>,
    pub responder_connection_id: Option<u64>,
    pub decision: ApprovalDecision,
    pub responded_at: String,
    pub responded_by: RespondedBy,
}

pub trait ApprovalBroker: Send + Sync {
    fn request<'a>(
        &'a self,
        request: ApprovalRequest,
    ) -> pet_kernel::ports::BoxFut<'a, ApprovalReply>;
}

/// The default: nobody can answer, so the request is denied immediately rather
/// than parked until it expires (P29).
#[derive(Clone, Debug)]
pub struct RefusingBroker;

impl ApprovalBroker for RefusingBroker {
    fn request<'a>(
        &'a self,
        _request: ApprovalRequest,
    ) -> pet_kernel::ports::BoxFut<'a, ApprovalReply> {
        Box::pin(async move {
            ApprovalReply {
                reason: None,
                responder_connection_id: None,
                decision: ApprovalDecision::Deny,
                responded_at: now_rfc3339_millis(),
                responded_by: RespondedBy::Policy,
            }
        })
    }
}

/// Test broker: answers every request the same way after a short delay.
#[derive(Clone, Debug)]
pub struct ScriptedBroker {
    pub decision: ApprovalDecision,
    pub delay_ms: u64,
    pub answered: Arc<AtomicU64>,
}

impl ScriptedBroker {
    pub fn new(decision: ApprovalDecision) -> ScriptedBroker {
        ScriptedBroker {
            decision,
            delay_ms: 0,
            answered: Arc::new(AtomicU64::new(0)),
        }
    }

    pub fn with_delay(mut self, delay_ms: u64) -> ScriptedBroker {
        self.delay_ms = delay_ms;
        self
    }

    pub fn answered(&self) -> u64 {
        self.answered.load(Ordering::SeqCst)
    }
}

impl ApprovalBroker for ScriptedBroker {
    fn request<'a>(
        &'a self,
        _request: ApprovalRequest,
    ) -> pet_kernel::ports::BoxFut<'a, ApprovalReply> {
        Box::pin(async move {
            if self.delay_ms > 0 {
                tokio::time::sleep(Duration::from_millis(self.delay_ms)).await;
            }
            self.answered.fetch_add(1, Ordering::SeqCst);
            ApprovalReply {
                reason: None,
                responder_connection_id: None,
                decision: self.decision,
                responded_at: now_rfc3339_millis(),
                responded_by: RespondedBy::User,
            }
        })
    }
}

// ---------------------------------------------------------------------------
// Questions to the person
// ---------------------------------------------------------------------------
//
// The approval broker above answers "may this run?"; this one answers "what does the person
// want?". They are separate ports on purpose. An approval is a gate (its absence fails the
// operation closed), a question is a turn continuing (its absence falls back to the default
// the model declared). Putting them in one channel would let an answer to a question be read
// as an answer to a gate — which is exactly the confusion
// `pet_kernel::question::NOT_A_PERMISSION` exists to prevent.

/// One question the loop is about to put to a person.
///
/// The identity is the loop's, not the user's: session, branch, turn and the call it belongs
/// to. `question_revision` is what an answer is checked against, so a card from an older
/// asking cannot resolve a newer one.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct QuestionRequest {
    pub identity: Identity,
    pub question_id: String,
    pub request_id: String,
    pub operation_id: String,
    pub question_revision: u64,
    pub expires_at: String,
    pub text: String,
    pub options: Vec<String>,
    pub default_answer: String,
}

/// What came back. `text` is the person's own words, and only `Answered` carries any.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct QuestionReply {
    pub status: QuestionStatus,
    pub text: Option<String>,
    pub answered_at: String,
    pub reason: Option<String>,
}

impl QuestionReply {
    /// Nobody could be asked. The attribution of this answer is the policy's: no person
    /// said anything, and the record must not suggest one did.
    pub fn unavailable(answered_at: impl Into<String>, reason: impl Into<String>) -> QuestionReply {
        QuestionReply {
            status: QuestionStatus::Unavailable,
            text: None,
            answered_at: answered_at.into(),
            reason: Some(reason.into()),
        }
    }

    pub fn expired(answered_at: impl Into<String>, reason: impl Into<String>) -> QuestionReply {
        QuestionReply {
            status: QuestionStatus::Expired,
            text: None,
            answered_at: answered_at.into(),
            reason: Some(reason.into()),
        }
    }

    pub fn cancelled(answered_at: impl Into<String>, reason: impl Into<String>) -> QuestionReply {
        QuestionReply {
            status: QuestionStatus::Cancelled,
            text: None,
            answered_at: answered_at.into(),
            reason: Some(reason.into()),
        }
    }
}

/// Who can put a question to a person.
///
/// The implementation lives with the transport (`pet-harness` bridges this to the JSON-RPC
/// fan-out), because "who is attached right now" is a transport fact. The loop only knows
/// how to ask and what to do with each answer.
pub trait QuestionBroker: Send + Sync {
    fn ask<'a>(&'a self, request: QuestionRequest) -> pet_kernel::ports::BoxFut<'a, QuestionReply>;
}

/// The default: nobody can be asked, so the turn is told so at once and continues with its
/// declared default. Parking here instead would be a turn that silently never ends.
#[derive(Clone, Debug, Default)]
pub struct UnavailableBroker;

impl QuestionBroker for UnavailableBroker {
    fn ask<'a>(
        &'a self,
        _request: QuestionRequest,
    ) -> pet_kernel::ports::BoxFut<'a, QuestionReply> {
        Box::pin(async move {
            QuestionReply::unavailable(
                now_rfc3339_millis(),
                "no interface is attached to this turn, so nobody can be asked",
            )
        })
    }
}

/// Test broker: answers every question the same way, and remembers what it was asked.
#[derive(Clone, Debug, Default)]
pub struct ScriptedQuestionBroker {
    pub answer: Option<String>,
    pub delay_ms: u64,
    pub asked: Arc<std::sync::atomic::AtomicU64>,
    pub last: Arc<std::sync::Mutex<Option<QuestionRequest>>>,
}

impl ScriptedQuestionBroker {
    pub fn answering(answer: impl Into<String>) -> ScriptedQuestionBroker {
        ScriptedQuestionBroker {
            answer: Some(answer.into()),
            ..ScriptedQuestionBroker::default()
        }
    }

    pub fn silent() -> ScriptedQuestionBroker {
        ScriptedQuestionBroker::default()
    }

    pub fn with_delay(mut self, delay_ms: u64) -> ScriptedQuestionBroker {
        self.delay_ms = delay_ms;
        self
    }

    pub fn asked(&self) -> u64 {
        self.asked.load(Ordering::SeqCst)
    }

    pub fn last(&self) -> Option<QuestionRequest> {
        self.last.lock().ok().and_then(|last| last.clone())
    }
}

impl QuestionBroker for ScriptedQuestionBroker {
    fn ask<'a>(&'a self, request: QuestionRequest) -> pet_kernel::ports::BoxFut<'a, QuestionReply> {
        Box::pin(async move {
            if let Ok(mut last) = self.last.lock() {
                *last = Some(request);
            }
            if self.delay_ms > 0 {
                tokio::time::sleep(Duration::from_millis(self.delay_ms)).await;
            }
            self.asked.fetch_add(1, Ordering::SeqCst);
            match &self.answer {
                Some(answer) => QuestionReply {
                    status: QuestionStatus::Answered,
                    text: Some(answer.clone()),
                    answered_at: now_rfc3339_millis(),
                    reason: None,
                },
                None => QuestionReply::unavailable(
                    now_rfc3339_millis(),
                    "the scripted broker had no answer",
                ),
            }
        })
    }
}

// ---------------------------------------------------------------------------
// Steering
// ---------------------------------------------------------------------------

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SteeringStatus {
    Accepted,
    Drained,
    Deferred,
    Undelivered,
}

impl SteeringStatus {
    pub fn as_str(&self) -> &'static str {
        match self {
            SteeringStatus::Accepted => "accepted",
            SteeringStatus::Drained => "drained",
            SteeringStatus::Deferred => "deferred",
            SteeringStatus::Undelivered => "undelivered",
        }
    }

    /// The inverse of [`SteeringStatus::as_str`]. The status vocabulary lives here, so
    /// a durable record is decoded against the same list that writes it.
    pub fn parse(value: &str) -> Option<SteeringStatus> {
        match value {
            "accepted" => Some(SteeringStatus::Accepted),
            "drained" => Some(SteeringStatus::Drained),
            "deferred" => Some(SteeringStatus::Deferred),
            "undelivered" => Some(SteeringStatus::Undelivered),
            _ => None,
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SteeringReceipt {
    pub submission_id: String,
    pub accepted_at: String,
    pub target_turn_id: Option<String>,
    pub status: SteeringStatus,
    pub reason: Option<String>,
}

impl SteeringReceipt {
    pub fn accepted(input: &SteeringInput) -> SteeringReceipt {
        SteeringReceipt {
            submission_id: input.submission_id.clone(),
            accepted_at: input.receipt.accepted_at.clone(),
            target_turn_id: input.receipt.turn_id.clone(),
            status: SteeringStatus::Accepted,
            reason: None,
        }
    }

    /// The receipt as the log holds it.
    ///
    /// A retry answers with this and never with a freshly built receipt: two answers
    /// for one submission would make "did it land?" depend on which call replied.
    /// `None` means the durable payload does not decode against the status vocabulary,
    /// which is a broken record rather than a state to guess at.
    pub fn from_durable(record: &pet_store::SteeringReceiptRecord) -> Option<SteeringReceipt> {
        Some(SteeringReceipt {
            submission_id: record.submission_id.clone(),
            accepted_at: record.accepted_at.clone()?,
            target_turn_id: record.target_turn_id.clone(),
            status: SteeringStatus::parse(&record.status)?,
            reason: record.reason.clone(),
        })
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum MachineSteeringKind {
    Checkpoint,
    Review,
    WrapUp,
    Other,
}

impl MachineSteeringKind {
    pub fn as_str(self) -> &'static str {
        match self {
            MachineSteeringKind::Checkpoint => "checkpoint",
            MachineSteeringKind::Review => "review",
            MachineSteeringKind::WrapUp => "wrap-up",
            MachineSteeringKind::Other => "machine",
        }
    }

    pub fn parse(value: &str) -> MachineSteeringKind {
        match value {
            "checkpoint" => MachineSteeringKind::Checkpoint,
            "review" => MachineSteeringKind::Review,
            "wrap-up" => MachineSteeringKind::WrapUp,
            _ => MachineSteeringKind::Other,
        }
    }
}

/// Who authored a steering submission.
///
/// The distinction is durable, not just an in-memory label: a machine continuation is
/// persisted with its own source/subtype, so a replay after restart still knows it is
/// not a person's correction.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum SteeringOrigin {
    User,
    Machine(MachineSteeringKind),
}

impl SteeringOrigin {
    pub fn is_user(self) -> bool {
        matches!(self, SteeringOrigin::User)
    }

    pub fn is_machine(self) -> bool {
        !self.is_user()
    }

    pub fn source_kind(self) -> &'static str {
        match self {
            SteeringOrigin::User => "ui",
            SteeringOrigin::Machine(_) => "integration",
        }
    }

    pub fn machine_subtype(self) -> Option<&'static str> {
        match self {
            SteeringOrigin::User => None,
            SteeringOrigin::Machine(kind) => Some(kind.as_str()),
        }
    }

    /// Classifies a submission from its id and its intent payload.
    ///
    /// Machine markers are explicit: the checkpoint/wrap-up/review submission suffixes
    /// and the persisted machine source/subtype. Everything else is the submitter's own
    /// steering; a user text that merely contains the word "review" is not a machine
    /// instruction.
    pub fn classify(submission_id: &str, payload: Option<&Value>) -> SteeringOrigin {
        let id = submission_id.to_ascii_lowercase();
        if id.contains("-progress-warning-") || id.starts_with("submission:progress-warning") {
            return SteeringOrigin::Machine(MachineSteeringKind::Other);
        }
        if let Some(payload) = payload {
            if let Some(subtype) = payload
                .pointer("/applicationSource/machine/subtype")
                .and_then(Value::as_str)
            {
                return SteeringOrigin::Machine(MachineSteeringKind::parse(subtype));
            }
            if payload.get("sourceKind").and_then(Value::as_str) == Some("integration") {
                return SteeringOrigin::Machine(
                    kind_from_submission_id(submission_id).unwrap_or(MachineSteeringKind::Other),
                );
            }
        }
        match kind_from_submission_id(submission_id) {
            Some(kind) => SteeringOrigin::Machine(kind),
            None => SteeringOrigin::User,
        }
    }

    pub fn from_persisted(
        submission_id: &str,
        source_kind: &str,
        machine_subtype: Option<&str>,
    ) -> SteeringOrigin {
        let id = submission_id.to_ascii_lowercase();
        if id.contains("-progress-warning-") || id.starts_with("submission:progress-warning") {
            return SteeringOrigin::Machine(MachineSteeringKind::Other);
        }
        if let Some(subtype) = machine_subtype {
            return SteeringOrigin::Machine(MachineSteeringKind::parse(subtype));
        }
        if source_kind == "integration" {
            return SteeringOrigin::Machine(
                kind_from_submission_id(submission_id).unwrap_or(MachineSteeringKind::Other),
            );
        }
        match kind_from_submission_id(submission_id) {
            Some(kind) => SteeringOrigin::Machine(kind),
            None => SteeringOrigin::User,
        }
    }
}

fn kind_from_submission_id(submission_id: &str) -> Option<MachineSteeringKind> {
    let id = submission_id.to_ascii_lowercase();
    // Events written before applicationSource was persisted need the same machine-note
    // classification as their newly marked counterparts.
    if [
        "-near-request-limit-",
        "-output-limit-tool-call-",
        "-output-limit-reasoning-only-",
        "-malformed-tool-call-",
        "-verification-followup-",
    ]
    .into_iter()
    .any(|marker| id.contains(marker))
    {
        return Some(MachineSteeringKind::Other);
    }
    if id.contains("-checkpoint-")
        || id.starts_with("submission:checkpoint")
        || id.ends_with("-checkpoint")
    {
        return Some(MachineSteeringKind::Checkpoint);
    }
    if id.contains("-wrap-up") || id.ends_with("-wrap-up") {
        return Some(MachineSteeringKind::WrapUp);
    }
    if id.contains("-fish-review-") || id.contains("-auto-review-") {
        return Some(MachineSteeringKind::Review);
    }
    None
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct SteeringInput {
    pub submission_id: String,
    pub receipt: AcceptanceReceipt,
    pub text: String,
    pub steering_receipt: SteeringReceipt,
}

pub trait SteeringQueue: Send + Sync {
    fn drain(&self) -> Vec<SteeringInput>;
    fn push(&self, input: SteeringInput);
    fn offer_continuation(
        &self,
        admit: &mut dyn FnMut() -> Result<SteeringInput, crate::LoopError>,
    ) -> Result<bool, crate::LoopError>;
    fn is_empty(&self) -> bool;
    /// Confirms the generations actually adopted since the previous confirmation.
    ///
    /// The adopted-generation check and callback share one queue critical section. The callback
    /// receives `Some(generation)` for a new adopted generation, or `None` when the queue is
    /// confirmed empty without a new adopted user generation. A newer input still pending in the
    /// queue is not confirmed by this call; an observer that arrives after its generation was
    /// confirmed is stale and must not recreate pending input.
    fn confirm_drained(&self, confirm: &mut dyn FnMut(Option<u64>)) -> bool;
    fn close_if_empty(&self) -> bool {
        self.is_empty()
    }
    fn queued(&self, close: bool) -> Vec<SteeringInput>;
    fn admitted(&self, submission_id: &str);
    /// Takes an entry whose durable receipt already says the model replayed it.
    ///
    /// It is not the next turn's, so it must not reach [`SteeringQueue::deferred_at_close`]
    /// — otherwise a close that lost a race to a drain would name a correction the log
    /// says was delivered. The default is correct for a queue that keeps no such list.
    fn delivered(&self, submission_id: &str) {
        self.admitted(submission_id);
    }
    fn reopen(&self);
    /// What this queue admitted after it closed for the turn, in admission order.
    ///
    /// A closing turn admits corrections it will never show the model: they belong to
    /// the next turn, and its terminal is the only record that says so. The queue is
    /// where that fact survives — a settlement that runs after a failed closing step
    /// asks it instead of reporting an empty list.
    fn deferred_at_close(&self) -> Vec<String> {
        Vec::new()
    }

    /// Registers a callback fired when a real steering input is offered to this turn.
    ///
    /// Machine continuations (`offer_continuation`) do not fire it: only user steering ends a
    /// blocking `wait`. The generation argument was assigned inside the same queue critical
    /// section as the enqueue, so it orders this offer against every other offer and every
    /// confirmation. The returned value is the highest user generation already pending at
    /// registration, read under the same critical section, so an initial view can be seeded
    /// without guessing whether an offer landed before or after registration.
    fn observe_offers_with_generation(
        &self,
        _observer: Arc<dyn Fn(u64) + Send + Sync>,
    ) -> Option<u64> {
        None
    }

    /// Takes one submission out of the queue as adopted.
    ///
    /// `generation` is the durable user generation when the caller knows it; `None` keeps
    /// the generation the queue assigned to the offer. A submission that came from its
    /// durable row without ever entering the queue is recorded as seen, so a later offer of
    /// the same submission is a duplicate rather than a new arrival.
    fn adopt(
        &self,
        submission_id: &str,
        _generation: Option<u64>,
        _origin: SteeringOrigin,
        deferred: bool,
    ) {
        if deferred {
            self.admitted(submission_id);
        } else {
            self.delivered(submission_id);
        }
    }

    /// Who authored the steering submission, as the durable fact states.
    fn steering_origin(&self, _submission_id: &str) -> SteeringOrigin {
        SteeringOrigin::User
    }
}

type SteeringObserver = Arc<dyn Fn(u64) + Send + Sync>;

#[derive(Default)]
struct SteeringState {
    closed: bool,
    /// Admissions that passed the open check and are committing their durable row.
    /// Closing waits for these before it reads the last pending rows.
    accepting: usize,
    pending: Vec<SteeringInput>,
    submissions: std::collections::HashSet<String>,
    origins: std::collections::HashMap<String, SteeringOrigin>,
    deferred: Vec<String>,
    next_generation: u64,
    pending_generations: std::collections::HashMap<String, u64>,
    adopted_generation: u64,
    confirmed_generation: u64,
    observers: Vec<SteeringObserver>,
}

impl std::fmt::Debug for SteeringState {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter
            .debug_struct("SteeringState")
            .field("closed", &self.closed)
            .field("pending", &self.pending)
            .field("submissions", &self.submissions)
            .field("origins", &self.origins)
            .field("deferred", &self.deferred)
            .field("next_generation", &self.next_generation)
            .field("pending_generations", &self.pending_generations)
            .field("adopted_generation", &self.adopted_generation)
            .field("confirmed_generation", &self.confirmed_generation)
            .finish()
    }
}

impl SteeringState {
    fn adopt_generation(&mut self, submission_id: &str, generation: Option<u64>) {
        let queued = self.pending_generations.remove(submission_id);
        if let Some(generation) = generation.or(queued) {
            self.adopted_generation = self.adopted_generation.max(generation);
            self.next_generation = self.next_generation.max(generation);
        }
    }

    fn drain_all(&mut self) -> Vec<SteeringInput> {
        let pending = std::mem::take(&mut self.pending);
        for input in &pending {
            self.adopt_generation(&input.submission_id, None);
        }
        pending
    }

    fn take(
        &mut self,
        submission_id: &str,
        deferred: bool,
        generation: Option<u64>,
        origin: Option<SteeringOrigin>,
    ) {
        for input in &mut self.pending {
            if input.submission_id == submission_id {
                input.steering_receipt.status = if deferred {
                    SteeringStatus::Deferred
                } else {
                    SteeringStatus::Drained
                };
            }
        }
        self.pending
            .retain(|input| input.submission_id != submission_id);
        let origin = origin
            .or_else(|| self.origins.get(submission_id).copied())
            .unwrap_or(SteeringOrigin::User);
        self.origins.insert(submission_id.to_owned(), origin);
        self.submissions.insert(submission_id.to_owned());
        if origin.is_user() {
            self.adopt_generation(submission_id, generation);
        } else {
            self.pending_generations.remove(submission_id);
        }
        // Admitted after the close: the turn stopped asking the model, so this entry
        // is the next turn's and the terminal has to name it.
        if deferred && self.closed && !self.deferred.iter().any(|id| id == submission_id) {
            self.deferred.push(submission_id.to_owned());
        }
    }
}

#[derive(Clone)]
pub struct SharedSteering {
    queue: Arc<Mutex<SteeringState>>,
    accepting_changed: Arc<std::sync::Condvar>,
}

impl Default for SharedSteering {
    fn default() -> SharedSteering {
        SharedSteering {
            queue: Arc::new(Mutex::new(SteeringState::default())),
            accepting_changed: Arc::new(std::sync::Condvar::new()),
        }
    }
}

impl std::fmt::Debug for SharedSteering {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter
            .debug_struct("SharedSteering")
            .field("queue", &self.queue)
            .finish()
    }
}

enum OfferOutcome {
    Duplicate,
    Rejected,
    Enqueued {
        generation: u64,
        observers: Vec<SteeringObserver>,
    },
}

impl OfferOutcome {
    fn complete(self) -> bool {
        match self {
            OfferOutcome::Duplicate => true,
            OfferOutcome::Rejected => false,
            OfferOutcome::Enqueued {
                generation,
                observers,
            } => {
                for observer in observers {
                    observer(generation);
                }
                true
            }
        }
    }
}

fn offer_locked(
    queue: &mut SteeringState,
    input: SteeringInput,
    generation: Option<u64>,
    origin: SteeringOrigin,
) -> OfferOutcome {
    if queue.submissions.contains(&input.submission_id) {
        return OfferOutcome::Duplicate;
    }
    if queue.closed {
        return OfferOutcome::Rejected;
    }
    queue.origins.insert(input.submission_id.clone(), origin);
    queue.submissions.insert(input.submission_id.clone());
    let generation = match generation {
        Some(generation) => {
            queue.next_generation = queue.next_generation.max(generation);
            generation
        }
        None => {
            queue.next_generation = queue.next_generation.saturating_add(1);
            queue.next_generation
        }
    };
    if origin.is_user() {
        queue
            .pending_generations
            .insert(input.submission_id.clone(), generation);
    }
    queue.pending.push(input);
    let observers = if origin.is_user() {
        queue.observers.clone()
    } else {
        Vec::new()
    };
    OfferOutcome::Enqueued {
        generation,
        observers,
    }
}

impl SharedSteering {
    pub fn new() -> SharedSteering {
        SharedSteering::default()
    }

    pub fn offer(&self, input: SteeringInput) -> bool {
        self.offer_inner(input, None, SteeringOrigin::User)
    }

    /// Reserves one steering admission against the closing gate.
    ///
    /// The caller commits its durable pending row while holding this reservation; a closing
    /// pass sets `closed` and waits for in-flight reservations to finish before it reads the
    /// last pending rows. That makes the durable row and the queue's refusal one ordered pair:
    /// either the submission is queued before close, or it is persisted before close and the
    /// closing pass materializes it, or it starts after close and never persists.
    pub fn reserve_admission(&self) -> bool {
        let mut queue = self.queue.lock().expect("steering lock");
        if queue.closed {
            return false;
        }
        queue.accepting = queue.accepting.saturating_add(1);
        true
    }

    /// Releases an admission reservation after the durable row was committed, enqueueing the
    /// submission when the queue is still open.
    ///
    /// `false` means the queue closed while this admission was in flight. The caller must not
    /// report success; the closing pass reads the committed row from the store as pending.
    pub fn offer_reserved(
        &self,
        input: SteeringInput,
        generation: u64,
        origin: SteeringOrigin,
    ) -> bool {
        let mut queue = self.queue.lock().expect("steering lock");
        queue.accepting = queue.accepting.saturating_sub(1);
        if queue.accepting == 0 {
            self.accepting_changed.notify_all();
        }
        let outcome = offer_locked(&mut queue, input, Some(generation), origin);
        drop(queue);
        outcome.complete()
    }

    /// Releases an admission reservation that never reached `offer_reserved`.
    pub fn release_admission(&self) {
        let mut queue = self.queue.lock().expect("steering lock");
        queue.accepting = queue.accepting.saturating_sub(1);
        if queue.accepting == 0 {
            self.accepting_changed.notify_all();
        }
    }

    fn offer_inner(
        &self,
        input: SteeringInput,
        generation: Option<u64>,
        origin: SteeringOrigin,
    ) -> bool {
        let mut queue = self.queue.lock().expect("steering lock");
        let outcome = offer_locked(&mut queue, input, generation, origin);
        drop(queue);
        outcome.complete()
    }

    pub fn observe_offers_with_generation(&self, observer: SteeringObserver) -> Option<u64> {
        let mut queue = self.queue.lock().expect("steering lock");
        queue.observers.push(observer);
        queue
            .pending
            .iter()
            .filter(|input| {
                queue
                    .origins
                    .get(&input.submission_id)
                    .copied()
                    .unwrap_or(SteeringOrigin::User)
                    .is_user()
            })
            .filter_map(|input| queue.pending_generations.get(&input.submission_id).copied())
            .max()
    }
}

impl SteeringQueue for SharedSteering {
    fn drain(&self) -> Vec<SteeringInput> {
        let mut queue = self.queue.lock().expect("steering lock");
        queue.drain_all()
    }

    fn push(&self, input: SteeringInput) {
        let _ = self.offer(input);
    }

    fn offer_continuation(
        &self,
        admit: &mut dyn FnMut() -> Result<SteeringInput, crate::LoopError>,
    ) -> Result<bool, crate::LoopError> {
        let mut queue = self.queue.lock().expect("steering lock");
        if !queue.pending.is_empty() {
            return Ok(false);
        }
        let input = admit()?;
        queue.closed = false;
        queue.origins.insert(
            input.submission_id.clone(),
            SteeringOrigin::Machine(MachineSteeringKind::Checkpoint),
        );
        if queue.submissions.contains(&input.submission_id) {
            return Ok(true);
        }
        queue.submissions.insert(input.submission_id.clone());
        queue.pending.push(input);
        Ok(true)
    }

    fn is_empty(&self) -> bool {
        self.queue.lock().expect("steering lock").pending.is_empty()
    }

    fn confirm_drained(&self, confirm: &mut dyn FnMut(Option<u64>)) -> bool {
        let mut queue = self.queue.lock().expect("steering lock");
        let pending_empty = queue.pending.is_empty();
        let adopted = queue.adopted_generation;
        if adopted > queue.confirmed_generation {
            queue.confirmed_generation = adopted;
            confirm(Some(adopted));
        } else if pending_empty {
            confirm(None);
        }
        pending_empty
    }

    fn close_if_empty(&self) -> bool {
        let mut state = self.queue.lock().expect("steering lock");
        if !state.pending.is_empty() {
            return false;
        }
        state.closed = true;
        true
    }

    fn queued(&self, close: bool) -> Vec<SteeringInput> {
        let mut queue = self.queue.lock().expect("steering lock");
        if close {
            queue.closed = true;
            while queue.accepting > 0 {
                queue = self
                    .accepting_changed
                    .wait(queue)
                    .unwrap_or_else(|poison| poison.into_inner());
            }
        }
        queue.pending.clone()
    }

    fn admitted(&self, submission_id: &str) {
        let mut queue = self.queue.lock().expect("steering lock");
        let closed = queue.closed;
        queue.take(submission_id, closed, None, None);
    }

    fn delivered(&self, submission_id: &str) {
        self.queue
            .lock()
            .expect("steering lock")
            .take(submission_id, false, None, None);
    }

    fn adopt(
        &self,
        submission_id: &str,
        generation: Option<u64>,
        origin: SteeringOrigin,
        deferred: bool,
    ) {
        self.queue.lock().expect("steering lock").take(
            submission_id,
            deferred,
            generation,
            Some(origin),
        );
    }

    fn reopen(&self) {
        self.queue.lock().expect("steering lock").closed = false;
    }

    fn deferred_at_close(&self) -> Vec<String> {
        self.queue.lock().expect("steering lock").deferred.clone()
    }

    fn observe_offers_with_generation(&self, observer: SteeringObserver) -> Option<u64> {
        SharedSteering::observe_offers_with_generation(self, observer)
    }

    fn steering_origin(&self, submission_id: &str) -> SteeringOrigin {
        self.queue
            .lock()
            .expect("steering lock")
            .origins
            .get(submission_id)
            .copied()
            .unwrap_or(SteeringOrigin::User)
    }
}

pub(super) fn in_millis(after_ms: u64) -> String {
    pet_kernel::time::format_rfc3339_millis(now_epoch_millis() + after_ms as u128)
}
