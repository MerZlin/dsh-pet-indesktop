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
    fn is_empty(&self) -> bool;
    fn close_if_empty(&self) -> bool {
        self.is_empty()
    }
    fn queued(&self, close: bool) -> Vec<SteeringInput>;
    fn admitted(&self, submission_id: &str);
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
}

#[derive(Debug, Default)]
struct SteeringState {
    closed: bool,
    pending: Vec<SteeringInput>,
    submissions: std::collections::HashSet<String>,
    deferred: Vec<String>,
}

#[derive(Clone, Debug, Default)]
pub struct SharedSteering {
    queue: Arc<Mutex<SteeringState>>,
}

impl SharedSteering {
    pub fn new() -> SharedSteering {
        SharedSteering::default()
    }

    pub fn offer(&self, input: SteeringInput) -> bool {
        let mut queue = self.queue.lock().expect("steering lock");
        if queue.submissions.contains(&input.submission_id) {
            return true;
        }
        if queue.closed {
            return false;
        }
        queue.submissions.insert(input.submission_id.clone());
        queue.pending.push(input);
        true
    }
}

impl SteeringQueue for SharedSteering {
    fn drain(&self) -> Vec<SteeringInput> {
        let mut queue = self.queue.lock().expect("steering lock");
        std::mem::take(&mut queue.pending)
    }

    fn push(&self, input: SteeringInput) {
        let _ = self.offer(input);
    }

    fn is_empty(&self) -> bool {
        self.queue.lock().expect("steering lock").pending.is_empty()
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
        queue.closed |= close;
        queue.pending.clone()
    }

    fn admitted(&self, submission_id: &str) {
        let mut queue = self.queue.lock().expect("steering lock");
        let closed = queue.closed;
        for input in &mut queue.pending {
            if input.submission_id == submission_id {
                input.steering_receipt.status = if closed {
                    SteeringStatus::Deferred
                } else {
                    SteeringStatus::Drained
                };
            }
        }
        queue
            .pending
            .retain(|input| input.submission_id != submission_id);
        // Admitted after the close: the turn stopped asking the model, so this entry
        // is the next turn's and the terminal has to name it.
        if queue.closed && !queue.deferred.iter().any(|id| id == submission_id) {
            queue.deferred.push(submission_id.to_owned());
        }
    }

    fn reopen(&self) {
        self.queue.lock().expect("steering lock").closed = false;
    }

    fn deferred_at_close(&self) -> Vec<String> {
        self.queue.lock().expect("steering lock").deferred.clone()
    }
}

pub(super) fn in_millis(after_ms: u64) -> String {
    pet_kernel::time::format_rfc3339_millis(now_epoch_millis() + after_ms as u128)
}
