//! The protocol engine: handshake, method dispatch, subscription fan-out,
//! atomic attach and the three outbound lanes.
//!
//! Lanes are accounted separately because they fail differently:
//! - `control` (responses, cancel acks, approvals, notices) is small and must not
//!   queue behind a replay; if it overflows the connection closes.
//! - `reliable` (durable events) is never dropped; if it overflows the connection
//!   closes with `backpressure` and the client resyncs. Dropping one durable frame
//!   would be forging history.
//! - `droppable` (display, diagnostics) coalesces: the newest update per stream
//!   wins, and the next frame carries the full text as a snapshot, so a dropped
//!   delta can never leave a hole in the answer. The lane holds at most
//!   `droppableBytes` of those snapshots — the budget bounds the queue, not the
//!   lifetime total — and a snapshot past `maxDisplaySnapshotBytes` is refused.

use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex as StdMutex};
use std::time::Duration;

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use tokio::io::{AsyncRead, AsyncWrite, AsyncWriteExt};
use tokio::sync::{mpsc, oneshot, Notify};

use pet_kernel::event::EventEnvelope;
use pet_kernel::ports::{AcceptOutcome, BoxFut};
use pet_kernel::{AcceptanceReceipt, Identity};

use crate::envelope::{
    notification, success, RpcCode, RpcFault, JSONRPC_VERSION, METHODS, PROTOCOL_VERSION,
};
use crate::framing::{encode_frame, FrameError, FrameLimits, FrameReader};
use crate::limits::Limits;

// ---------------------------------------------------------------------------
// Service description
// ---------------------------------------------------------------------------

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "kebab-case")]
pub enum EndpointMode {
    WindowsNamedPipe,
    UnixSocket,
    Stdio,
}

impl EndpointMode {
    pub fn as_wire(self) -> &'static str {
        match self {
            EndpointMode::WindowsNamedPipe => "windows-named-pipe",
            EndpointMode::UnixSocket => "unix-socket",
            // The schema's enum has no stdio member; stdio is reported as the
            // pipe mode it emulates so no unknown value crosses the wire.
            EndpointMode::Stdio => "windows-named-pipe",
        }
    }
}

#[derive(Clone, Debug)]
pub struct ServiceInfo {
    pub instance_id: String,
    pub instance_epoch: u64,
    pub profile_id: String,
    pub endpoint_id: String,
    pub endpoint_mode: EndpointMode,
    pub limits: Limits,
    pub features: Vec<String>,
    pub server_started_at: String,
    /// Where this process's data lives (`--root`), as it sees it.
    ///
    /// The pipe name is derived from `profile_id` alone, so a client that connects to
    /// `<sha256(profile)>` learns nothing about *which* store answered. Reporting these
    /// facts is what lets a client refuse a connection to another root's instance instead
    /// of writing a turn into it (H0-W75-G5-LEGACY-14: three requests went to a real
    /// upstream from an orphan instance whose root was somewhere else entirely).
    pub store_root: String,
    /// The workspace root (`--workspace`), canonicalized by `pet_kernel::paths::display_path`.
    pub workspace_root: String,
    /// The registered workspace id (`--workspace-id`); empty when none was declared.
    pub workspace_id: String,
    pub backend_id: String,
    /// The host's connection id (`--connection-id`), when this process was given one.
    pub connection_id: Option<String>,
    /// The OS process id: the one fact a human needs to point at an orphan and kill it.
    pub server_pid: u64,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CancelOutcome {
    pub turn_id: String,
    pub ack_sequence: u64,
    // The ack never carries a quiescence claim: quiescence is reported by the terminal
    // record after the tool is reaped, and the wire's `quiescent: false` is a constant of
    // the method rather than state a backend could set. It used to be a struct field that
    // every implementation wrote as `false` and no reader ever consulted, which is a dead
    // switch wearing a fact's clothes (D4.5-A6).
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DiagnosticsCounters {
    pub connections: u64,
    pub sessions: u64,
    pub subscriptions: u64,
    pub queued_frames: u64,
    pub queued_bytes: u64,
    pub dropped_diagnostics: u64,
    pub damaged_subscriptions: u64,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ApprovalRespondRequest {
    pub identity: Identity,
    pub request_id: String,
    pub decision: String,
    pub approval_revision: u64,
    pub target_digest: String,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ApprovalOutcome {
    pub request_id: String,
    pub resolved: bool,
    pub late: bool,
    pub turn_ended: bool,
    pub audit_only: bool,
}

/// The most recent published `turn_terminal` of a branch.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SessionTerminalData {
    pub turn_id: String,
    pub terminal_state: String,
    pub recorded_at: String,
}

/// The quiescence facts a recall answer carries.
///
/// Three numbers, because "we asked it to stop", "it is proven stopped" and "how long that
/// took" are three different facts, and a caller that cannot tell them apart will resend into a
/// turn whose execution is still alive.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RecallQuiescenceData {
    pub cancel_requested: bool,
    pub execution_quiescent: bool,
    pub waited_ms: u64,
}

/// The user record a recall was anchored at, as the product needs it to refill the composer.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RecallAnchorData {
    pub event_id: String,
    pub sequence: u64,
    pub turn_id: String,
    /// The blob the recalled message references; the caller reads it with `blob.read`.
    pub content_digest: Option<String>,
}

/// Why a recall produced no branch.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RecallRefusalData {
    pub reason: String,
    pub detail: String,
}

/// One recall's answer: a branch and the cut it made, or the reason nothing was written.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RecallData {
    pub status: String,
    pub turn_id: String,
    pub quiescence: RecallQuiescenceData,
    pub branch_id: Option<String>,
    pub parent_branch_id: Option<String>,
    pub from_turn_id: Option<String>,
    pub forked_at_sequence: Option<u64>,
    #[serde(skip)]
    pub declaration_sequence: Option<u64>,
    pub anchor: Option<RecallAnchorData>,
    pub refusal: Option<RecallRefusalData>,
}

impl RecallData {
    /// The answer for a branch the switch was really appended to.
    pub fn forked(turn_id: &str, quiescence: RecallQuiescenceData) -> RecallData {
        RecallData {
            status: "forked".to_string(),
            turn_id: turn_id.to_string(),
            quiescence,
            branch_id: None,
            parent_branch_id: None,
            from_turn_id: None,
            forked_at_sequence: None,
            declaration_sequence: None,
            anchor: None,
            refusal: None,
        }
    }

    /// The answer for a recall that wrote nothing.
    ///
    /// The status is derived from the quiescence fact rather than passed in: a refusal that
    /// calls itself `not_quiescent` while reporting a proven-stopped execution would be the
    /// kind of contradiction this contract exists to prevent.
    pub fn refused(
        turn_id: &str,
        quiescence: RecallQuiescenceData,
        reason: impl Into<String>,
        detail: impl Into<String>,
    ) -> RecallData {
        RecallData {
            status: if quiescence.execution_quiescent {
                "anchor_unrecoverable".to_string()
            } else {
                "not_quiescent".to_string()
            },
            turn_id: turn_id.to_string(),
            quiescence,
            branch_id: None,
            parent_branch_id: None,
            from_turn_id: None,
            forked_at_sequence: None,
            declaration_sequence: None,
            anchor: None,
            refusal: Some(RecallRefusalData {
                reason: reason.into(),
                detail: detail.into(),
            }),
        }
    }
}

/// One discovered branch. `terminal` is `None` when the branch has not finished a
/// published turn, which is not the same as having completed one.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SessionSummaryData {
    pub session_id: String,
    pub branch_id: String,
    pub updated_at: String,
    pub last_sequence: u64,
    pub last_published_sequence: u64,
    pub event_count: u64,
    pub terminal: Option<SessionTerminalData>,
}

// ---------------------------------------------------------------------------
// Backend port (implemented by the harness binary)
// ---------------------------------------------------------------------------

#[path = "schedule_host.rs"]
pub mod schedule_host;

/// How many `/btw` side questions one connection may have in flight at once.
///
/// Side questions run concurrently with the connection loop so control frames can
/// cancel them, which means they bypass the loop's single in-flight request slot. This
/// explicit bound replaces that slot for them: above it the connection answers
/// `-32020 backpressure` (`data.reason = "side_question_backpressure"`) without
/// registering the request, and the main turn is unaffected.
pub const MAX_SIDE_QUESTIONS_PER_CONNECTION: usize = 4;

/// Stable `data.reason` for both connection- and harness-level side-question
/// backpressure refusals.
pub const SIDE_QUESTION_BACKPRESSURE_REASON: &str = "side_question_backpressure";

/// Builds the `-32020 backpressure` fault for a full side-question budget.
pub fn side_question_backpressure_fault(scope: &str, limit: usize, active: usize) -> RpcFault {
    RpcFault::new(
        RpcCode::Backpressure,
        "side question concurrency limit reached",
    )
    .with_data(json!({
        "reason": SIDE_QUESTION_BACKPRESSURE_REASON,
        "scope": scope,
        "limit": limit,
        "active": active,
    }))
}

/// One prepared side question: its registered id/branch, registration generation and
/// the boxed run.
pub struct SideQuestionStart {
    pub session_id: String,
    pub branch_id: String,
    pub side_question_id: String,
    /// Per-process registration generation; connection teardown cancels by this identity
    /// so a reused visible id can never be hit by a stale connection.
    pub registration_id: u64,
    pub run: BoxFut<'static, Result<Value, RpcFault>>,
}

pub trait Backend: Send + Sync + 'static {
    fn service(&self) -> ServiceInfo;
    fn accept(
        &self,
        identity: &Identity,
        submission_id: &str,
        payload: &Value,
        client_digest: Option<&str>,
    ) -> Result<AcceptOutcome, RpcFault>;
    /// Idempotent: starting the same submission twice must not run two turns.
    ///
    /// Returns the turn that owns this submission once it is running (steering a
    /// running turn answers the turn being steered). `None` means "accepted, but
    /// no turn takes it yet" — the receipt then carries no `turnId`, and the
    /// client must not invent one.
    fn start_turn(
        &self,
        identity: &Identity,
        receipt: &AcceptanceReceipt,
        submission_id: &str,
        payload: &Value,
    ) -> Result<Option<String>, RpcFault>;
    fn start_turn_receipt(
        &self,
        identity: &Identity,
        mut receipt: AcceptanceReceipt,
        submission_id: &str,
        payload: &Value,
    ) -> Result<AcceptanceReceipt, RpcFault> {
        let turn = self.start_turn(identity, &receipt, submission_id, payload)?;
        if turn.is_none() {
            receipt = self
                .accept(identity, submission_id, payload, None)?
                .receipt()
                .clone();
        }
        Ok(receipt_with_turn(receipt, turn))
    }
    fn start_submitted_turn(
        &self,
        identity: &Identity,
        receipt: AcceptanceReceipt,
        submission_id: &str,
        payload: &Value,
        _bind_schedule_host: Option<&mut schedule_host::BindScheduleHost<'_>>,
    ) -> Result<AcceptanceReceipt, RpcFault> {
        self.start_turn_receipt(identity, receipt, submission_id, payload)
    }
    fn high_watermark(&self, session: &str, branch: &str) -> Result<u64, RpcFault>;
    fn oldest_available(&self, session: &str, branch: &str) -> Result<u64, RpcFault>;
    fn read_events(
        &self,
        session: &str,
        branch: &str,
        from: u64,
        limit: u32,
    ) -> Result<Vec<EventEnvelope>, RpcFault>;
    /// Stops the turn the caller means.
    ///
    /// `expected_turn` is the turn the stop names (`identity.turnId`), never a lookup
    /// the caller did first: the check and the stop must happen inside one critical
    /// section, or a turn inserted between them receives a stop meant for its
    /// predecessor (D4.5-A2). `None` keeps the older "whatever is running here"
    /// semantics for callers that do not name a turn.
    fn cancel(
        &self,
        identity: &Identity,
        expected_turn: Option<&str>,
        reason: &str,
    ) -> Result<CancelOutcome, RpcFault>;
    /// Takes one user message back: stop the turn if it is still running, wait for **proven**
    /// quiescence, then append the branch switch and answer with the new branch.
    ///
    /// A port of its own rather than `cancel` followed by store calls in the protocol layer:
    /// the three steps are one decision, the claim that says "this execution is gone" lives
    /// inside this backend, and a client allowed to compose them itself could fork a branch
    /// while the process behind it was still alive.
    ///
    /// The default answers "this backend has no recall port" instead of pretending: a server
    /// whose backend cannot prove quiescence must not offer the verb.
    fn recall(
        &self,
        identity: &Identity,
        anchor_event_id: &str,
    ) -> BoxFut<'_, Result<RecallData, RpcFault>> {
        let _ = (identity, anchor_event_id);
        Box::pin(async move {
            Err(RpcFault::new(
                RpcCode::InternalError,
                "this backend has no recall port",
            ))
        })
    }

    fn history_memory(
        &self,
        identity: &Identity,
        mode: Option<&str>,
        before: Option<u64>,
        limit: Option<usize>,
        event: Option<&str>,
        candidate: Option<&Value>,
    ) -> Result<Value, RpcFault> {
        let _ = (identity, mode, before, limit, event, candidate);
        Err(RpcFault::new(
            RpcCode::MethodNotFound,
            "history memory is unavailable",
        ))
    }

    fn recall_history_version(
        &self,
        _identity: &Identity,
        _sequence: u64,
    ) -> Result<u64, RpcFault> {
        Ok(0)
    }

    fn fact_notification_context(
        &self,
        _mutation: &str,
    ) -> Result<(Option<u64>, Option<String>), RpcFault> {
        Ok((None, None))
    }

    fn history_snapshot(
        &self,
        identity: &Identity,
        from: u64,
        limit: u32,
    ) -> Result<(Vec<EventEnvelope>, u64, u64, u64), RpcFault> {
        let high = self.high_watermark(&identity.session_id, &identity.branch_id)?;
        let events = self.read_events(&identity.session_id, &identity.branch_id, from, limit)?;
        Ok((events, high, 0, 0))
    }

    fn current_history_page(
        &self,
        _identity: &Identity,
        _before: Option<u64>,
        _limit: u32,
    ) -> Result<(Vec<EventEnvelope>, bool, u64, u64), RpcFault> {
        Err(RpcFault::new(
            RpcCode::MethodNotFound,
            "canonical history is unavailable",
        ))
    }

    fn running_turn(&self, session: &str, branch: &str) -> Option<String>;
    fn display_snapshot(&self, session: &str, branch: &str) -> Option<Value>;
    fn respond_approval(
        &self,
        request: &ApprovalRespondRequest,
    ) -> Result<ApprovalOutcome, RpcFault>;
    /// Branches this profile wrote under `backend_id`, ordered by
    /// `(sessionId, branchId)`, strictly after `after`, at most `limit` rows.
    ///
    /// The port is deliberately narrower than the store: no cursor arithmetic and
    /// no `hasMore`, so the protocol layer owns paging and the backend only has to
    /// honour an ordering it can prove.
    fn list_sessions(
        &self,
        profile_id: &str,
        backend_id: &str,
        after: Option<(&str, &str)>,
        limit: u32,
    ) -> Result<Vec<SessionSummaryData>, RpcFault>;
    /// Runs one manual compaction for an explicit session/branch as a structured
    /// `SessionCompactResult`. The default says the backend does not serve it.
    fn compact_session<'a>(
        &'a self,
        session_id: &'a str,
        branch_id: Option<&'a str>,
    ) -> BoxFut<'a, Result<Value, RpcFault>> {
        let _ = (session_id, branch_id);
        Box::pin(async move {
            Err(RpcFault::new(
                RpcCode::MethodNotFound,
                "this backend does not serve compaction",
            ))
        })
    }
    /// Prepares one `/btw` side question synchronously (validation, branch resolution,
    /// independent cancel-token registration) and returns the boxed run.
    ///
    /// The default says the backend does not serve side questions.
    fn begin_side_question(
        &self,
        session_id: &str,
        branch_id: Option<&str>,
        question: &str,
        _requested_id: Option<&str>,
    ) -> Result<SideQuestionStart, RpcFault> {
        let _ = (session_id, branch_id, question);
        Err(RpcFault::new(
            RpcCode::MethodNotFound,
            "this backend does not serve side questions",
        ))
    }
    fn begin_side_conversation(
        &self,
        session_id: &str,
        branch_id: Option<&str>,
        question: &str,
        _requested_id: Option<&str>,
        _resume: bool,
    ) -> Result<SideQuestionStart, RpcFault> {
        let _ = (session_id, branch_id, question);
        Err(RpcFault::new(
            RpcCode::MethodNotFound,
            "this backend does not serve side conversations",
        ))
    }

    /// Cancels one in-flight `/btw` side question by id with strict ownership checks.
    fn side_question_cancel(
        &self,
        _session_id: &str,
        _side_question_id: &str,
        _branch_id: Option<&str>,
    ) -> Result<Value, RpcFault> {
        Err(RpcFault::new(
            RpcCode::MethodNotFound,
            "this backend does not serve side question cancellation",
        ))
    }
    /// Cancels only the side-question registration named by `registration_id`.
    ///
    /// Connection teardown uses this: the visible id can be reused after the bounded
    /// finished ledger evicts it, so a stale connection must prove it owns this exact
    /// registration before touching the token.
    fn side_question_cancel_registration(
        &self,
        _session_id: &str,
        _side_question_id: &str,
        _branch_id: Option<&str>,
        _registration_id: u64,
    ) -> Result<(), RpcFault> {
        Err(RpcFault::new(
            RpcCode::MethodNotFound,
            "this backend does not serve side question cancellation",
        ))
    }
    /// The bytes of a digest this profile's log references, or `None` when nothing
    /// references it any more.
    ///
    /// One port method rather than "is it referenced?" plus "give me the bytes":
    /// retention deletes the referencing record and then collects the bytes, so two
    /// calls leave a window in which a client that was told "yes" gets a
    /// `blob_missing` fault. The backend answers under a read lease the collector
    /// has to wait for, which makes the order deterministic in both directions.
    fn read_referenced_blob(
        &self,
        profile_id: &str,
        digest: &str,
    ) -> Result<Option<Vec<u8>>, RpcFault>;
    /// One turn's per-request usage ledger, as the turn recorded it.
    ///
    /// The port is narrow on purpose: the backend answers with the rows the loop
    /// already booked and the completeness statement it already derived, so the
    /// protocol layer never re-implements `context.md` L6/L9 and there is no second
    /// ledger to keep in step. `turn_id = None` means the branch's newest terminal.
    ///
    /// A turn that is still running has no terminal yet and therefore no ledger:
    /// `Ok(None)` is the honest answer, not an empty row set.
    fn turn_usage(
        &self,
        session: &str,
        branch: &str,
        turn_id: Option<&str>,
        limit_rows: u32,
    ) -> Result<Option<TurnUsageData>, RpcFault>;
    /// Closes one unknown operation with a person's attestation (D4.5-A1).
    ///
    /// The protocol layer checks the wire shape and the closed vocabulary; the
    /// backend owns the facts (does this operation belong to that turn, is it still
    /// unknown, was it already closed the same way). Keeping that split is what makes
    /// the refusals honest: `-32042` means "this identity does not own the operation",
    /// not "the client spelled a field wrong".
    fn reconcile_operation(
        &self,
        request: &pet_loop::ReconcileRequest,
    ) -> Result<ReconcileReply, RpcFault>;
    /// The configuration port, when this backend owns configuration.
    ///
    /// A backend that does not (a remote-lease reader, an RPC test stub) answers
    /// `None`, and the `config.*` methods then say so instead of fabricating a
    /// document. Configuration is a *store* fact, so in practice only the harness
    /// binary serves it.
    fn config_port(&self) -> Option<Arc<dyn ConfigPort>> {
        None
    }
    /// The memory port, when this backend owns memory.
    ///
    /// Same rule as configuration: a backend that does not own it answers `None`, and
    /// the `memory.*` methods then say so (`-32601` + `implementedIn`) instead of
    /// fabricating an empty result. "There is no memory" and "I cannot read it" must
    /// never look alike to a client that is deciding what the assistant knows.
    fn memory_port(&self) -> Option<Arc<dyn MemoryPort>> {
        None
    }
    fn bind_schedule_receipt(
        &self,
        _identity: &Identity,
        _deadline: &str,
        _arguments: &Value,
    ) -> Option<String> {
        None
    }
    fn record_schedule_cancel_dispatch(&self, _identity: &Identity, _task: &str) -> Option<String> {
        None
    }
    fn discard_schedule_cancel_dispatch(&self, _proof: &str) -> Result<(), RpcFault> {
        Ok(())
    }
    fn publish_schedule_receipt(&self, _params: &Value) -> Result<Value, RpcFault> {
        Err(RpcFault::new(
            RpcCode::MethodNotFound,
            "schedule projection unavailable",
        ))
    }
    fn maintain_schedule_projection(&self) -> Result<Value, RpcFault> {
        Err(RpcFault::new(
            RpcCode::MethodNotFound,
            "schedule projection unavailable",
        ))
    }
    /// The goal port, when this backend owns goals. `None` is answered as
    /// `method_not_found` + `implementedIn`, never as an empty list.
    fn goal_port(&self) -> Option<Arc<dyn GoalPort>> {
        None
    }
    /// The child-task port, when this backend runs subtasks.
    ///
    /// Same rule as every other port: a backend without one answers `-32601` +
    /// `implementedIn` instead of fabricating "there are no children", because "subtasks are
    /// off" and "I cannot see them" must not look alike to a view that offers a stop button.
    fn task_port(&self) -> Option<Arc<dyn TaskPort>> {
        None
    }
    /// The background-service port, when this backend runs long-lived processes.
    ///
    /// `None` is answered as `-32601` + `implementedIn`, never as an empty list: a page that
    /// offers "stop" has to know whether it is looking at a deployment with nothing running or
    /// at a backend that cannot see what runs.
    fn background_port(&self) -> Option<Arc<dyn BackgroundPort>> {
        None
    }
    fn rewind_restore(&self, _identity: &Identity, _params: &Value) -> Result<Value, RpcFault> {
        Err(RpcFault::new(
            RpcCode::MethodNotFound,
            "this backend does not restore files",
        ))
    }
    fn rewind_read(&self, _identity: &Identity, _turn: &str) -> Result<Value, RpcFault> {
        Err(RpcFault::new(
            RpcCode::MethodNotFound,
            "this backend does not serve rewind",
        ))
    }
    fn shutdown(&self);
}

/// The narrow surface the `task.*` methods need — the **product's** view of child tasks.
///
/// Three methods and no more:
///
/// * `task.read` — one child's phase, its resolved time bounds and **its own tool calls**;
/// * `task.cancel` — stop one child, never the turn;
/// * `task.resume` — continue one **terminal** child on its own identity.
///
/// They are not the model's `task.*` tools. The tools answer inside a turn (and the parent's
/// context pays for every word); these answer a *client* that is drawing a row, so the child's
/// per-call log travels here and never through the parent's event stream.
///
/// A **refusal is a result**: "this child already settled" and "nobody knows this id" come back
/// as ordinary replies with a reason, because a UI has to show them and a client must not retry
/// them. Only a caller that is not the child's parent turn gets a fault (`-32042`), since that
/// is not a fact about the child but a claim about who the caller is. A child that cannot be
/// continued at all — still running, `unknown`, or from an earlier process — is `-32602` with
/// `data.reason=not_resumable`: the id names something real, the *operation* is what cannot
/// apply, and an internal error there would send a client looking for a harness fault.
pub trait TaskPort: Send + Sync + 'static {
    /// Every child of one parent turn, as the backend already holds them.
    ///
    /// Read-only and **whole-tree**: a page that draws the task list asks once for the turn and
    /// gets what exists, whether or not the model ever called `task.*` inside that turn. The
    /// port computes nothing — the backend answers with the projection it already keeps, so
    /// there is no second place where "what phase is this child in" is decided.
    ///
    /// `params.identity.turnId` is the parent turn. The protocol layer refuses a request without
    /// it (an unscoped list cannot be ownership-checked) and a request that also carries
    /// `taskId` (that is `task.read`'s shape, and a list must not be able to smuggle one).
    fn list(&self, params: &Value) -> Result<Value, RpcFault>;
    fn read(&self, params: &Value) -> Result<Value, RpcFault>;
    fn cancel<'a>(
        &'a self,
        params: &'a Value,
    ) -> pet_kernel::ports::BoxFut<'a, Result<Value, RpcFault>>;
    /// Continue **one** terminal child on the session/role/model it was spawned with.
    ///
    /// The protocol layer has already refused a claim that names no turn, no child or no
    /// instruction. Whether the child *can* be continued is the backend's fact, because the task
    /// record is the backend's — and so is the "one job must not run twice" decision, which
    /// needs the live slot this port does not own.
    fn resume<'a>(
        &'a self,
        params: &'a Value,
    ) -> pet_kernel::ports::BoxFut<'a, Result<Value, RpcFault>>;
}

/// The narrow surface the `background.*` methods need — the **product's** view of the services
/// this deployment is running.
///
/// Four methods and no more:
///
/// * `list` — what is running under this session, with who holds it;
/// * `read` — one service, its state and its ordered log chunks;
/// * `retain` — keep one running until the user stops it, the session ends or the product exits;
/// * `stop` — stop one, tree and all.
///
/// They are not the model's `exec.*` tools and they carry no turn: a page can be reopened long
/// after the turn that started a service, and reading it must cost zero model requests. None of
/// them takes a turn identifier, which is exactly why a caller cannot claim to be inside a turn.
///
/// A **refusal is a result** for the state questions ("this is not running", "the log has no
/// chunks yet"), and an identity-scope refusal is a fault (`-32042`), because that one is a
/// claim about who the caller is rather than a fact about the service.
pub trait BackgroundPort: Send + Sync + 'static {
    fn list(&self, identity: &Identity) -> Result<Value, RpcFault>;
    fn read(&self, identity: &Identity, task_id: &str) -> Result<Value, RpcFault>;
    /// Idempotent: retaining an already-retained service answers the same receipt.
    fn retain(
        &self,
        identity: &Identity,
        task_id: &str,
        expected_revision: Option<u64>,
    ) -> Result<Value, RpcFault>;
    /// Idempotent: stopping an already-stopped service answers the same receipt.
    fn stop(
        &self,
        identity: &Identity,
        task_id: &str,
        expected_revision: Option<u64>,
    ) -> Result<Value, RpcFault>;
}

/// The narrow surface the `memory.*` methods need.
///
/// The rows themselves are typed in `pet-store::memory`; this trait carries them as
/// `Value` for the same reason [`ConfigPort`] does — `pet-rpc` must not depend on the
/// crate that implements the port.
///
/// A **refusal is a result**, not a fault: the credential and authorization gates are
/// the service answering the question, so they arrive as `outcome: "refused"` with the
/// pattern name and never as an error a client would retry.
pub trait MemoryPort: Send + Sync + 'static {
    fn query(&self, params: &Value) -> Result<Value, RpcFault>;
    fn read(&self, params: &Value) -> Result<Value, RpcFault>;
    fn mutate(&self, params: &Value) -> Result<Value, RpcFault>;
    fn lookup_scheduled(&self, _params: &Value) -> Result<Value, RpcFault> {
        Err(RpcFault::new(
            RpcCode::MethodNotFound,
            "scheduled memory lookup unavailable",
        ))
    }
    fn import(&self, params: &Value) -> Result<Value, RpcFault>;
    fn observe_files(&self, params: &Value) -> Result<Value, RpcFault>;
}

/// The narrow surface the `goal.*` methods need.
///
/// Same rule as [`MemoryPort`]: a backend that does not own goals answers `None` and the
/// `goal.*` methods say so, because "there are no goals" and "I cannot read goals" must not
/// look alike to a page that is deciding whether to offer the switch at all.
///
/// A **refusal is a result**: `goal.create` without the user's explicit action, a stale
/// revision, or a goal whose budget is spent all come back as ordinary replies with the
/// reason, never as an error a client would retry.
pub trait GoalPort: Send + Sync + 'static {
    fn submit_window<'a>(
        &'a self,
        _params: &'a Value,
    ) -> pet_kernel::ports::BoxFut<'a, Result<Value, RpcFault>> {
        Box::pin(async {
            Err(RpcFault::new(
                RpcCode::MethodNotFound,
                "goal window submit not assembled",
            ))
        })
    }
    fn attest_manual(&self, _params: &Value) -> Result<Value, RpcFault> {
        Err(RpcFault::new(
            RpcCode::MethodNotFound,
            "manual attestation not assembled",
        ))
    }
    fn list(&self, params: &Value) -> Result<Value, RpcFault>;
    fn read(&self, params: &Value) -> Result<Value, RpcFault>;
    fn create(&self, params: &Value) -> Result<Value, RpcFault>;
    fn update(&self, params: &Value) -> Result<Value, RpcFault>;
    fn pause(&self, params: &Value) -> Result<Value, RpcFault>;
    fn resume(&self, params: &Value) -> Result<Value, RpcFault>;
}

/// The narrow surface the `config.*` / `runtime.describe` methods need.
///
/// The documents themselves are typed in `pet-harness::config_service` and declared
/// in `pet-types`; this trait carries them as `Value` for the same reason
/// `display_snapshot` does — `pet-rpc` must not depend on the crate that implements
/// the port, or the dependency edge would run the wrong way.
pub trait ConfigPort: Send + Sync + 'static {
    fn schema(&self) -> Result<Value, RpcFault>;
    fn get(&self, namespace: &str) -> Result<Option<Value>, RpcFault>;
    fn validate(&self, namespace: &str, document: &Value) -> Result<Value, RpcFault>;
    /// `params` is the wire request: `namespace`, `expectedRevision`, `patch`,
    /// `mutationId`. The reply is either a commit or a conflict, both as results:
    /// losing a compare-and-swap is not a protocol error.
    fn patch(&self, params: &Value) -> Result<Value, RpcFault>;
    fn describe(&self, session_id: Option<&str>) -> Result<Value, RpcFault>;
}

/// What the backend recorded for one manual reconcile.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ReconcileReply {
    pub outcome: pet_loop::ReconcileOutcome,
    /// True only when this call handed a held branch claim back.
    pub claim_released: bool,
}

/// One turn's usage ledger, already bounded by `limit_rows`.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TurnUsageData {
    pub turn_id: String,
    pub requests: Vec<Value>,
    pub usage_complete: bool,
    pub missing_request_ids: Vec<String>,
    pub truncated: bool,
}

// ---------------------------------------------------------------------------
// Fanout (the loop's transport handle)
// ---------------------------------------------------------------------------

#[derive(Clone, Debug)]
pub struct ApprovalFanoutRequest {
    pub delegation: Option<pet_loop::ApprovalDelegation>,
    pub identity: Identity,
    pub request_id: String,
    pub operation_id: String,
    pub approval_revision: u64,
    pub expires_at: String,
    pub target_digest: String,
    pub summary: String,
    pub tool_name: String,
    pub normalized_target: String,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ApprovalFanoutDecision {
    Allow,
    Deny,
    Expired,
    Cancelled,
    /// `maxPendingApprovals` had no room, so nobody could be asked (§9.1). The turn
    /// fails closed, and the attribution is the endpoint's (`policy`), not a user's.
    QuotaExceeded,
}

#[derive(Clone, Debug)]
pub struct ApprovalFanoutReply {
    pub reason: Option<String>,
    pub responder_connection_id: Option<u64>,
    pub decision: ApprovalFanoutDecision,
    pub responded_at: String,
}

pub trait Fanout: Send + Sync {
    fn durable(&self, event: &EventEnvelope);
    fn display(&self, update: crate::DisplayFanout);
    fn diagnostic(&self, identity: &Identity, kind: &str, note: &str);
    fn request_approval<'a>(
        &'a self,
        request: ApprovalFanoutRequest,
    ) -> pet_kernel::ports::BoxFut<'a, ApprovalFanoutReply>;
    /// Puts the model's question to whoever is attached, and reports what came back.
    ///
    /// Separate from [`Fanout::request_approval`] on purpose: an approval is a gate whose
    /// absence fails an operation closed, while a question is a turn continuing with the
    /// default it declared. A transport that answered one with the other would turn "what do
    /// you prefer?" into "may I?".
    ///
    /// The default implementation is "nobody can be asked", so a fan-out that predates this
    /// method keeps compiling and an unattended endpoint is honest rather than silent.
    fn request_question<'a>(
        &'a self,
        _request: QuestionFanoutRequest,
    ) -> pet_kernel::ports::BoxFut<'a, QuestionFanoutReply> {
        Box::pin(async move {
            QuestionFanoutReply {
                status: QuestionFanoutStatus::Unavailable,
                text: None,
                answered_at: pet_kernel::time::now_rfc3339_millis(),
                reason: Some("this endpoint cannot ask a person".to_string()),
            }
        })
    }
}

/// One question on its way to a client, and the answer on its way back.
#[derive(Clone, Debug)]
pub struct QuestionFanoutRequest {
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

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum QuestionFanoutStatus {
    Answered,
    Unavailable,
    Expired,
    Cancelled,
}

#[derive(Clone, Debug)]
pub struct QuestionFanoutReply {
    pub status: QuestionFanoutStatus,
    /// The person's own words, verbatim. Only [`QuestionFanoutStatus::Answered`] carries any.
    pub text: Option<String>,
    pub answered_at: String,
    pub reason: Option<String>,
}

// ---------------------------------------------------------------------------
// Outbound lanes
// ---------------------------------------------------------------------------

struct Outgoing {
    bytes: Vec<u8>,
    queue: Arc<QueueStats>,
}

impl Outgoing {
    fn new(bytes: Vec<u8>, queue: &Arc<QueueStats>) -> Self {
        queue.enqueued(bytes.len());
        Self {
            bytes,
            queue: Arc::clone(queue),
        }
    }
}

impl Drop for Outgoing {
    fn drop(&mut self) {
        self.queue.written(self.bytes.len());
    }
}

struct PendingDisplay {
    identity: Identity,
    stream: String,
    /// The wire name of [`crate::DisplayPurpose`], decided once when the update is queued:
    /// a coalesced snapshot and a delta must state the same purpose, and the frame writer
    /// must not have to remember which update produced the entry it is draining.
    purpose: String,
    revision: u64,
    replace: bool,
    delta: String,
    full_text: String,
    complete: bool,
    dropped: u64,
}

/// Non-text bytes a queued display frame costs beyond its own strings: identity,
/// revision, flags and the map key's share. Charged per entry so the lane's account
/// is the memory it actually holds, not an estimate of the wire frame.
const PENDING_DISPLAY_OVERHEAD: u64 = 256;

impl PendingDisplay {
    /// Bytes this entry occupies while it waits in the lane.
    fn byte_size(&self) -> u64 {
        (self.stream.len() + self.delta.len() + self.full_text.len()) as u64
            + PENDING_DISPLAY_OVERHEAD
    }
}

fn pending_display_bytes(pending: &BTreeMap<String, PendingDisplay>) -> u64 {
    pending.values().map(PendingDisplay::byte_size).sum()
}

struct DisplayLane {
    pending: StdMutex<BTreeMap<String, PendingDisplay>>,
    notify: Notify,
    /// Bytes of the snapshots `pending` holds *now*. Recomputed from the entries on
    /// every mutation, so it is a queue depth and never a lifetime total.
    bytes: AtomicU64,
    frames: AtomicU64,
    dropped: AtomicU64,
    /// `droppableBytes`: the whole lane's queue budget.
    limit_bytes: u64,
    /// `maxDisplaySnapshotBytes`: the largest single snapshot the lane will queue at
    /// all. Past it the contract stops snapshotting and the client rebuilds from the
    /// durable events (`contracts/ipc-v1.md` §9.1).
    frame_limit_bytes: u64,
}

impl DisplayLane {
    fn new(limit_bytes: u64, frame_limit_bytes: u64) -> DisplayLane {
        DisplayLane {
            pending: StdMutex::new(BTreeMap::new()),
            notify: Notify::new(),
            bytes: AtomicU64::new(0),
            frames: AtomicU64::new(0),
            dropped: AtomicU64::new(0),
            limit_bytes,
            frame_limit_bytes: frame_limit_bytes.min(limit_bytes),
        }
    }

    /// The account the lane keeps: the bytes of the snapshots it is holding now.
    #[cfg(test)]
    fn accounted_bytes(&self) -> u64 {
        self.bytes.load(Ordering::SeqCst)
    }

    /// Queues the newest snapshot for `key`, or refuses it.
    ///
    /// The budget is charged for what the lane actually holds. A replacement refunds
    /// the entry it supersedes *before* the new one is measured, so updating one key
    /// cannot grow the account; a refused update leaves the last admissible snapshot
    /// in place, flagged, so the client is told those revisions were lost instead of
    /// being handed text the lane never agreed to hold. Either way the account is
    /// recomputed from `pending` rather than incremented blindly.
    fn push(&self, key: &str, update: PendingDisplay) -> bool {
        let mut pending = self.pending.lock().expect("display lock");
        let (previous_size, previous_dropped) = match pending.get(key) {
            Some(entry) => (entry.byte_size(), Some(entry.dropped)),
            None => (0, None),
        };
        let mut effective = update;
        if let Some(dropped) = previous_dropped {
            // Coalesce: the superseded revision never reached the wire, so the
            // replacement must go out as a snapshot.
            effective.dropped = dropped + 1;
            self.dropped.fetch_add(1, Ordering::SeqCst);
        }
        let size = effective.byte_size();
        let used = self
            .bytes
            .load(Ordering::SeqCst)
            .saturating_sub(previous_size);
        if size > self.frame_limit_bytes || used + size > self.limit_bytes {
            self.dropped.fetch_add(1, Ordering::SeqCst);
            if let Some(entry) = pending.get_mut(key) {
                entry.dropped += 1;
            }
            self.store_bytes(&pending);
            return false;
        }
        pending.insert(key.to_string(), effective);
        self.frames.fetch_add(1, Ordering::SeqCst);
        self.store_bytes(&pending);
        drop(pending);
        self.notify.notify_one();
        true
    }

    fn store_bytes(&self, pending: &BTreeMap<String, PendingDisplay>) {
        self.bytes
            .store(pending_display_bytes(pending), Ordering::SeqCst);
    }

    fn take_all(&self) -> Vec<(String, PendingDisplay)> {
        let mut pending = self.pending.lock().expect("display lock");
        let drained: Vec<(String, PendingDisplay)> = pending
            .iter()
            .map(|(key, value)| (key.clone(), value.clone()))
            .collect();
        pending.clear();
        self.bytes.store(0, Ordering::SeqCst);
        drained
    }
}

impl Clone for PendingDisplay {
    fn clone(&self) -> PendingDisplay {
        PendingDisplay {
            identity: self.identity.clone(),
            stream: self.stream.clone(),
            purpose: self.purpose.clone(),
            revision: self.revision,
            replace: self.replace,
            delta: self.delta.clone(),
            full_text: self.full_text.clone(),
            complete: self.complete,
            dropped: self.dropped,
        }
    }
}

#[cfg(test)]
mod display_lane_tests {
    use super::*;

    /// The lane budget: small enough to fill in a test, large enough that one chunk of
    /// text is not the whole story. The per-frame ceiling is the same number here so a
    /// test that overflows the lane is exercising the queue bound, not the frame bound.
    const LANE_LIMIT: u64 = 8 * 1024;
    const KEY: &str = "subscription:s1:assistant_text";

    fn identity() -> Identity {
        Identity::new(
            "profile:p",
            "instance:i",
            1,
            "backend:b",
            "session:s",
            "branch:b",
        )
        .with_turn("turn:t")
    }

    fn display_lane() -> DisplayLane {
        DisplayLane::new(LANE_LIMIT, LANE_LIMIT)
    }

    fn update(revision: u64, delta: &str, full_text: &str, complete: bool) -> PendingDisplay {
        PendingDisplay {
            identity: identity(),
            stream: "assistant_text".to_string(),
            purpose: "answer".to_string(),
            revision,
            replace: false,
            delta: delta.to_string(),
            full_text: full_text.to_string(),
            complete,
            dropped: 0,
        }
    }

    /// Bytes the lane is really holding, summed from the entries rather than from
    /// its own counter — the whole point is that the two must agree.
    fn retained(lane: &DisplayLane) -> u64 {
        let pending = lane.pending.lock().expect("display lock");
        pending.values().map(PendingDisplay::byte_size).sum()
    }

    fn assert_account_matches_retained(lane: &DisplayLane, context: &str) {
        let held = retained(lane);
        assert_eq!(
            lane.accounted_bytes(),
            held,
            "{context}: the lane accounts {} bytes but holds {held}",
            lane.accounted_bytes()
        );
        assert!(
            held <= LANE_LIMIT,
            "{context}: the lane holds {held} bytes, budget {LANE_LIMIT}"
        );
    }

    /// A streaming display subscription replaces the same key every revision. The
    /// account must follow the *replacement*, not accumulate: `droppableBytes` is a
    /// queue bound, not a lifetime total.
    #[test]
    fn replacing_one_key_keeps_the_account_at_what_is_retained() {
        let lane = display_lane();
        let mut full_text = String::new();
        for revision in 1..=32u64 {
            let chunk = format!("chunk-{revision}-{};", "x".repeat(512));
            full_text.push_str(&chunk);
            lane.push(KEY, update(revision, &chunk, &full_text, revision == 32));
            assert_account_matches_retained(&lane, &format!("after revision {revision}"));
        }
        assert!(
            retained(&lane) > 0,
            "the lane must keep the newest admissible snapshot, not throw everything away"
        );
    }

    /// A full snapshot that alone exceeds the budget can never be queued: admitting it
    /// would put more than `droppableBytes` in the lane in one step.
    #[test]
    fn a_snapshot_larger_than_the_budget_is_not_queued() {
        let lane = display_lane();
        let oversize = "y".repeat(LANE_LIMIT as usize + 1);
        let accepted = lane.push(KEY, update(1, &oversize, &oversize, false));
        assert!(!accepted, "an oversize snapshot must be refused");
        assert_eq!(accounted_or_retained(&lane), 0, "nothing may be queued");
        assert!(lane.take_all().is_empty(), "nothing to take");
    }

    /// `maxDisplaySnapshotBytes` is the per-frame ceiling from §9.1: a single snapshot
    /// over it stops snapshotting so the client rebuilds from durable, even when the
    /// lane as a whole still has room.
    #[test]
    fn a_frame_over_the_per_frame_ceiling_is_not_queued() {
        let lane = DisplayLane::new(8 * 1024, 2 * 1024);
        let over_frame = "z".repeat(4 * 1024);
        assert!(
            !lane.push(KEY, update(1, &over_frame, &over_frame, false)),
            "a snapshot past maxDisplaySnapshotBytes must be refused"
        );
        assert_eq!(retained(&lane), 0);
        let small = "s".repeat(512);
        assert!(lane.push(KEY, update(2, &small, &small, false)));
        assert!(
            retained(&lane) <= 2 * 1024,
            "the lane kept {} bytes past a 2 KiB frame ceiling",
            retained(&lane)
        );
    }

    /// The overflow path has to leave the lane in a state a client can recover from:
    /// the last admissible snapshot stays, flagged so the next frame is a snapshot.
    #[test]
    fn an_oversized_update_keeps_the_last_admissible_snapshot_and_flags_the_drop() {
        let lane = display_lane();
        let small = "a".repeat(1024);
        assert!(lane.push(KEY, update(1, &small, &small, false)));
        let oversize = "b".repeat(LANE_LIMIT as usize * 2);
        assert!(!lane.push(KEY, update(2, &oversize, &oversize, true)));
        assert_account_matches_retained(&lane, "after the refused snapshot");
        let drained = lane.take_all();
        assert_eq!(drained.len(), 1, "one key, one retained snapshot");
        let (_, entry) = &drained[0];
        assert_eq!(
            entry.revision, 1,
            "the newest *admissible* snapshot is kept"
        );
        assert!(
            entry.dropped >= 1,
            "the loss must surface as droppedSinceLast so the frame is a snapshot"
        );
        assert_eq!(lane.accounted_bytes(), 0, "take_all drains the account");
    }

    /// Two snapshots on one key are charged once: the second replaces the first.
    #[test]
    fn a_same_key_swap_charges_only_the_snapshot_it_keeps() {
        let lane = display_lane();
        let first = "f".repeat(2048);
        assert!(lane.push(KEY, update(1, &first, &first, false)));
        let second = "s".repeat(2048);
        assert!(lane.push(KEY, update(2, &second, &second, false)));
        let held = retained(&lane);
        assert_eq!(
            lane.accounted_bytes(),
            held,
            "replacing a key must refund the old entry before charging the new one"
        );
        assert!(
            held < LANE_LIMIT,
            "two 2 KiB snapshots were charged twice: {held} bytes, budget {LANE_LIMIT}"
        );
    }

    /// Coalescing is the normal path and must survive the fix: a superseded entry was
    /// never written, so the replacement has to go out as a snapshot.
    #[test]
    fn coalescing_still_marks_the_next_frame_as_a_snapshot() {
        let lane = display_lane();
        let first = "a".repeat(256);
        let second = "b".repeat(256);
        assert!(lane.push(KEY, update(1, &first, &first, false)));
        assert!(lane.push(KEY, update(2, &second, &first, false)));
        let drained = lane.take_all();
        assert_eq!(drained.len(), 1);
        assert_eq!(drained[0].1.revision, 2, "the newest revision wins");
        assert!(
            drained[0].1.dropped >= 1,
            "a coalesced revision must be counted so the frame is a snapshot"
        );
    }

    /// Draining the lane zeroes the account; a second take finds nothing.
    #[test]
    fn taking_the_lane_zeroes_the_account() {
        let lane = display_lane();
        for key in ["k1", "k2", "k3"] {
            let text = "c".repeat(512);
            assert!(lane.push(key, update(1, &text, &text, false)));
        }
        let drained = lane.take_all();
        assert_eq!(drained.len(), 3);
        assert_eq!(lane.accounted_bytes(), 0);
        assert_eq!(retained(&lane), 0);
        assert!(lane.take_all().is_empty());
    }

    fn accounted_or_retained(lane: &DisplayLane) -> u64 {
        let held = retained(lane);
        assert_eq!(
            lane.accounted_bytes(),
            held,
            "account and retained bytes must agree even when nothing is queued"
        );
        held
    }
}

/// Outbound queue depth across every connection of this server: the `queuedFrames`
/// and `queuedBytes` counters in `diagnostics.query`. Incremented when a frame is
/// queued, decremented once it is written, so the number is a live depth and not a
/// lifetime total.
#[derive(Debug, Default)]
struct QueueStats {
    frames: AtomicU64,
    bytes: AtomicU64,
}

impl QueueStats {
    fn enqueued(&self, bytes: usize) {
        self.frames.fetch_add(1, Ordering::SeqCst);
        self.bytes.fetch_add(bytes as u64, Ordering::SeqCst);
    }

    fn written(&self, bytes: usize) {
        // Saturating: a frame dropped together with its connection must not make
        // the counter wrap.
        let _ = self
            .frames
            .fetch_update(Ordering::SeqCst, Ordering::SeqCst, |value| {
                Some(value.saturating_sub(1))
            });
        let _ = self
            .bytes
            .fetch_update(Ordering::SeqCst, Ordering::SeqCst, |value| {
                Some(value.saturating_sub(bytes as u64))
            });
    }

    fn snapshot(&self) -> (u64, u64) {
        (
            self.frames.load(Ordering::SeqCst),
            self.bytes.load(Ordering::SeqCst),
        )
    }
}

/// The teardown signal shared by every handle to one connection's lanes: it wakes
/// the read loop on a forced disconnect and records that the connection loop ended,
/// so spawned requests can no longer enqueue frames while the writer drains.
struct DisconnectSignal {
    closed: AtomicBool,
    notify: Notify,
}

impl Default for DisconnectSignal {
    fn default() -> Self {
        DisconnectSignal {
            closed: AtomicBool::new(false),
            notify: Notify::new(),
        }
    }
}

impl DisconnectSignal {
    fn notify_one(&self) {
        self.notify.notify_one();
    }

    fn close(&self) {
        self.closed.store(true, Ordering::SeqCst);
    }

    fn is_closed(&self) -> bool {
        self.closed.load(Ordering::SeqCst)
    }

    async fn notified(&self) {
        self.notify.notified().await;
    }
}

#[derive(Clone)]
struct ConnectionLanes {
    /// The connection that owns these lanes; a subscription may only be detached
    /// by the connection that registered it.
    connection_id: u64,
    control: mpsc::Sender<Outgoing>,
    reliable: mpsc::Sender<Outgoing>,
    display: Arc<DisplayLane>,
    labels: Arc<StdMutex<HashMap<String, SubscriptionLabel>>>,
    queue: Arc<QueueStats>,
    disconnect: Arc<DisconnectSignal>,
}

#[derive(Clone, Debug)]
struct SubscriptionLabel {
    scope: Identity,
    subscription_id: String,
    session_id: String,
    branch_id: String,
    streams: Vec<String>,
    want_display: bool,
    want_diagnostics: bool,
}

// ---------------------------------------------------------------------------
// Server
// ---------------------------------------------------------------------------

struct Subscription {
    label: SubscriptionLabel,
    replay_through: u64,
    connection_id: u64,
    lanes: ConnectionLanes,
}

pub struct Server {
    control_only: bool,
    info: ServiceInfo,
    backend: Arc<dyn Backend>,
    /// Held while publishing (to push to subscriptions) and while attaching (to
    /// read H and register). That is what makes the handover atomic.
    publish_gate: StdMutex<()>,
    subscriptions: StdMutex<HashMap<String, Subscription>>,
    /// Subscription ids are globally monotonic for the life of the process. A count
    /// goes *down* on detach, and the next attach then minted an id that a live
    /// subscription on another connection still held; `HashMap::insert` replaced it and
    /// that connection silently stopped receiving frames.
    subscription_seq: AtomicU64,
    connections: AtomicU64,
    /// Distinct sessions this endpoint knows about (from attach or submit). The
    /// contract's `sessions` counter is a session count, not a turn count.
    sessions: StdMutex<HashMap<String, String>>,
    /// Connections that submitted a turn for a session and branch.
    ///
    /// This is the audience for a refusal no subscription can carry. A client that
    /// only calls `session.submit` never attaches, so routing the `-32026` refusal
    /// exactly like `approval.request` left it with silence: the turn failed closed
    /// in the store and the client that caused it was never told. The entry names the
    /// connection that submitted, which exists by construction and is already the
    /// connection that client is reading; it is dropped when the connection goes
    /// away, so the map cannot outlive its clients.
    turn_origins: StdMutex<HashMap<(String, String), BTreeMap<u64, ConnectionLanes>>>,
    queue: Arc<QueueStats>,
    /// Pending approvals, keyed by `requestId`.
    ///
    /// A plain mutex on purpose: every access is a short insert/remove with no
    /// `.await` inside, which is what lets [`PendingApprovalGuard`] release an entry
    /// from `Drop`. While this was a tokio mutex, a future dropped mid-wait (the
    /// loop's cancel branch) left its entry behind, and 32 such cancels exhausted the
    /// quota so that every later approval was denied without being asked.
    pending_approvals: StdMutex<HashMap<String, PendingApproval>>,
    /// Questions the model asked, keyed by `questionId`.
    ///
    /// A plain mutex for the same reason as `pending_approvals`: every access is a short
    /// insert/remove with no `.await` inside, so the guard can release an entry from `Drop`.
    /// Unlike an approval, a question is **not** released when its audience disconnects —
    /// the person comes back to the same card, which is the whole point of the durable
    /// record — and the bound is `expiresAt`, after which the turn takes its declared
    /// default.
    pending_questions: StdMutex<HashMap<String, PendingQuestion>>,
    schedule_host: StdMutex<schedule_host::Registry>,
    dropped_diagnostics: AtomicU64,
    damaged_subscriptions: AtomicU64,
    shutdown: tokio::sync::Notify,
}

struct PendingQuestion {
    request: QuestionFanoutRequest,
    reply: oneshot::Sender<QuestionFanoutReply>,
    /// Connections the `question.request` frame was delivered to. Recorded so a question
    /// nobody is looking at can say so in diagnostics; it is **not** a release trigger.
    delivered_to: std::collections::BTreeSet<u64>,
}

/// Removes its question from the registry however the waiting future ends, so a cancelled
/// turn, a timeout, an encoding failure and the reply path all leave the same state behind.
struct PendingQuestionGuard<'a> {
    owner: &'a Server,
    question_id: String,
}

impl Drop for PendingQuestionGuard<'_> {
    fn drop(&mut self) {
        let _ = self.owner.take_question(&self.question_id);
    }
}

struct PendingApproval {
    request: ApprovalFanoutRequest,
    reply: oneshot::Sender<ApprovalFanoutReply>,
    /// Connections the `approval.request` frame was actually delivered to. When the
    /// last of them goes away nobody can answer any more, so the entry is released
    /// instead of waiting out `expiresAt`.
    delivered_to: std::collections::BTreeSet<u64>,
    /// Whether the delivery above has been recorded yet. Between the insert and that
    /// recording the set is still empty, and sweeping on an empty set would cancel an
    /// approval that was just handed to somebody — so the sweep only looks at entries
    /// that reached the delivery step.
    delivered: bool,
}

/// Removes its approval from the registry however the waiting future ends.
///
/// Cancellation, a dropped future, an encoding failure, the reply path and the timeout
/// path all leave through this guard, so "the turn ended, so the approval is over" is
/// structural instead of a list of `remove` calls somebody has to remember. The reply
/// sender leaves with the entry, which is what turns a late `approval.respond` into
/// `-32043` instead of resolving an approval nobody is waiting for.
struct PendingApprovalGuard<'a> {
    owner: &'a Server,
    request_id: String,
}

impl Drop for PendingApprovalGuard<'_> {
    fn drop(&mut self) {
        let _ = self.owner.take_pending(&self.request_id);
    }
}

impl Server {
    pub fn new(backend: Arc<dyn Backend>) -> Arc<Server> {
        Self::with_control_only(backend, false)
    }

    pub fn with_control_only(backend: Arc<dyn Backend>, control_only: bool) -> Arc<Server> {
        let info = backend.service();
        Arc::new(Server {
            control_only,
            info,
            backend,
            publish_gate: StdMutex::new(()),
            subscriptions: StdMutex::new(HashMap::new()),
            subscription_seq: AtomicU64::new(0),
            connections: AtomicU64::new(0),
            sessions: StdMutex::new(HashMap::new()),
            turn_origins: StdMutex::new(HashMap::new()),
            queue: Arc::new(QueueStats::default()),
            pending_approvals: StdMutex::new(HashMap::new()),
            pending_questions: StdMutex::new(HashMap::new()),
            schedule_host: StdMutex::default(),
            dropped_diagnostics: AtomicU64::new(0),
            damaged_subscriptions: AtomicU64::new(0),
            shutdown: tokio::sync::Notify::new(),
        })
    }

    pub fn info(&self) -> &ServiceInfo {
        &self.info
    }

    pub fn limits(&self) -> &Limits {
        &self.info.limits
    }

    pub fn fanout(self: &Arc<Self>) -> Arc<dyn Fanout> {
        Arc::clone(self) as Arc<dyn Fanout>
    }

    pub fn shutdown_signal(&self) -> &tokio::sync::Notify {
        &self.shutdown
    }

    fn session_count(&self) -> u64 {
        self.sessions
            .lock()
            .map(|sessions| sessions.len() as u64)
            .unwrap_or(0)
    }

    fn live_connections(&self) -> u64 {
        self.connections.load(Ordering::SeqCst)
    }

    fn next_subscription_seq(&self) -> u64 {
        self.subscription_seq.fetch_add(1, Ordering::SeqCst) + 1
    }

    fn subscription_count(&self) -> u64 {
        self.subscriptions
            .lock()
            .map(|subscriptions| subscriptions.len() as u64)
            .unwrap_or(0)
    }

    fn subscription_count_for(&self, session: &str) -> u64 {
        self.subscriptions
            .lock()
            .map(|subscriptions| {
                subscriptions
                    .values()
                    .filter(|subscription| subscription.label.session_id == session)
                    .count() as u64
            })
            .unwrap_or(0)
    }

    fn take_pending(&self, request_id: &str) -> Option<PendingApproval> {
        self.pending_approvals
            .lock()
            .ok()
            .and_then(|mut pending| pending.remove(request_id))
    }

    fn take_question(&self, question_id: &str) -> Option<PendingQuestion> {
        self.pending_questions
            .lock()
            .ok()
            .and_then(|mut pending| pending.remove(question_id))
    }

    /// How many questions are waiting for an answer. Diagnostics and tests only.
    pub fn pending_question_count(&self) -> u64 {
        self.pending_questions
            .lock()
            .map(|pending| pending.len() as u64)
            .unwrap_or(0)
    }

    /// Re-announces every pending question of one session and branch to a connection that
    /// just attached.
    ///
    /// This is what "a reconnected window rebuilds the same card" means in transport terms:
    /// the card's identity (`questionId`) and its revision are the pending entry's, so the
    /// client recognises the card it already had instead of being handed a second question.
    /// The durable record is the authority; this only saves the client a read.
    fn replay_questions_to(&self, identity: &Identity, lanes: &ConnectionLanes) {
        let Ok(mut pending) = self.pending_questions.lock() else {
            return;
        };
        for entry in pending.values_mut() {
            if entry.request.identity.session_id != identity.session_id
                || entry.request.identity.branch_id != identity.branch_id
            {
                continue;
            }
            let frame = question_frame(&entry.request);
            if let Ok(bytes) = encode_frame(&frame, self.info.limits.max_frame_bytes as usize) {
                if self.push_control(lanes, bytes) {
                    entry.delivered_to.insert(lanes.connection_id);
                }
            }
        }
    }

    /// Records that this connection submitted a turn for a session and branch, so a
    /// refusal with no subscriber still has an audience (see `turn_origins`).
    fn note_turn_origin(&self, identity: &Identity, lanes: ConnectionLanes) {
        let Ok(mut origins) = self.turn_origins.lock() else {
            return;
        };
        origins
            .entry((identity.session_id.clone(), identity.branch_id.clone()))
            .or_default()
            .insert(lanes.connection_id, lanes);
    }

    /// Drops a closed connection from every session it submitted for.
    fn release_turn_origins(&self, connection_id: u64) {
        let Ok(mut origins) = self.turn_origins.lock() else {
            return;
        };
        origins.retain(|_, connections| {
            connections.remove(&connection_id);
            !connections.is_empty()
        });
    }

    /// Releases every pending approval that can no longer be answered because its only
    /// audience was this connection.
    ///
    /// A turn whose approval was asked on connection X cannot be answered once X is
    /// gone; the entry used to sit there until `expiresAt` (120 s) and count against the
    /// quota. If another live subscription also received the frame, the entry stays —
    /// that client can still answer.
    fn release_approvals_for_connection(&self, connection_id: u64) {
        let Ok(mut pending) = self.pending_approvals.lock() else {
            return;
        };
        let mut orphaned: Vec<String> = Vec::new();
        for (request_id, entry) in pending.iter_mut() {
            if !entry.delivered {
                // Still between insert and delivery: the requester owns the outcome.
                continue;
            }
            entry.delivered_to.remove(&connection_id);
            if entry.delivered_to.is_empty() {
                orphaned.push(request_id.clone());
            }
        }
        for request_id in orphaned {
            if let Some(entry) = pending.remove(&request_id) {
                // Answer the waiting turn now instead of letting it time out: nobody
                // can answer any more, and `cancelled` is the honest answer.
                let _ = entry.reply.send(ApprovalFanoutReply {
                    reason: Some("approval_receiver_disconnected".into()),
                    responder_connection_id: None,
                    decision: ApprovalFanoutDecision::Cancelled,
                    responded_at: pet_kernel::time::now_rfc3339_millis(),
                });
            }
        }
    }

    /// How many approvals are waiting for an answer. Diagnostics and tests only: the
    /// wire counters are fixed by the `diagnostics.query` schema.
    pub fn pending_approval_count(&self) -> u64 {
        self.pending_approvals
            .lock()
            .map(|pending| pending.len() as u64)
            .unwrap_or(0)
    }

    // Enqueue at most one metadata-only boundary per subscribed session/branch.
    // publish_gate orders the boundary before any newer live durable event.
    fn notify_history_boundary_locked(&self, identity: &Identity, mode: &str, cutoffs: &Value) {
        let Ok(subscriptions) = self.subscriptions.lock() else {
            return;
        };
        let mut sent = std::collections::HashSet::new();
        for sub in subscriptions.values() {
            if sub.label.scope.profile_id != identity.profile_id
                || sub.label.scope.backend_id != identity.backend_id
                || sub.label.session_id != identity.session_id
                || (mode == "recall" && sub.label.branch_id != identity.branch_id)
                || !sent.insert((sub.connection_id, sub.label.branch_id.as_str()))
            {
                continue;
            }
            let scoped = Identity {
                branch_id: sub.label.branch_id.clone(),
                turn_id: None,
                ..identity.clone()
            };
            let coordinate = &cutoffs[&scoped.branch_id];
            let high = coordinate["visibleThroughSequence"].as_u64().unwrap_or(0);
            let revision = coordinate["historyVersion"].as_u64().unwrap_or(0);
            let frame = notification(
                "server.notice",
                json!({
                    "kind":"history_invalidated", "version":1, "mode":mode,
                    "identity":scoped.to_value(), "subscriptionId":sub.label.subscription_id,
                    "throughSequence":high, "historyVersion":revision, "detail":"Visible history authority changed",
                }),
            );
            self.send_history_notice(&sub.lanes, frame);
        }
    }

    fn notify_fact_invalidation(&self, entry: &Value, mode: &str, mutation: &str) {
        let scope = entry["scope"].as_str().unwrap_or_default();
        let scope_id = entry["scopeId"].as_str().unwrap_or_default();
        let (revision, persona) = self
            .backend
            .fact_notification_context(mutation)
            .unwrap_or_default();
        let _gate = self.publish_gate.lock().expect("publish gate");
        let Ok(subscriptions) = self.subscriptions.lock() else {
            return;
        };
        let mut sent = std::collections::HashSet::new();
        for sub in subscriptions.values() {
            if sub.label.scope.profile_id != self.info.profile_id {
                continue;
            }
            let identity = &sub.label.scope;
            let matches = match scope {
                "user" => true,
                "session" => scope_id == identity.session_id,
                "workspace" => {
                    !self.info.workspace_id.is_empty() && scope_id == self.info.workspace_id
                }
                "persona" => persona.as_deref() == Some(scope_id),
                _ => false,
            };
            if revision.is_none()
                || scope_id.is_empty()
                || !matches!(scope, "user" | "session" | "workspace" | "persona")
                || (scope == "persona" && persona.is_none())
            {
                sub.lanes.disconnect.notify_one();
                continue;
            }
            if !matches
                || !sent.insert((
                    sub.connection_id,
                    sub.label.branch_id.as_str(),
                    sub.label.session_id.as_str(),
                ))
            {
                continue;
            }
            let frame = notification(
                "server.notice",
                json!({"kind":"history_invalidated", "version":1,
                "mode":mode,"identity":identity.to_value(), "subscriptionId":sub.label.subscription_id,
                "throughSequence":0,"factScope":{"kind":scope,"id":scope_id},
                "factRevision":revision,"detail":"Fact-memory eligibility changed"}),
            );
            self.send_history_notice(&sub.lanes, frame);
        }
    }

    fn send_history_notice(&self, lanes: &ConnectionLanes, frame: Value) {
        if let Ok(bytes) = encode_frame(&frame, self.info.limits.max_frame_bytes as usize) {
            if self.push_reliable(lanes, bytes) {
                return;
            }
        }
        trace_rpc(&format!(
            "history authority requires reconnect on connection {}",
            lanes.connection_id
        ));
        lanes.disconnect.notify_one();
    }

    fn push_control(&self, lanes: &ConnectionLanes, bytes: Vec<u8>) -> bool {
        if lanes.disconnect.is_closed() {
            return false;
        }
        lanes
            .control
            .try_send(Outgoing::new(bytes, &lanes.queue))
            .is_ok()
    }

    /// Sends one control frame (a response or error) on any live connection's lanes.
    /// Used by tasks that outlive a single dispatch (side questions, compactions) and
    /// by `Connection::send`.
    ///
    /// A response that does not fit one frame is answered with a `-32030
    /// frame_too_large` error **carrying the original request id**: the caller is
    /// waiting on that id, and degrading to an anonymous `server.notice` left it
    /// waiting forever on a request that had in fact been served. Only notifications
    /// — frames nobody correlates — still degrade to the notice.
    fn send_frame_on_lanes(&self, lanes: &ConnectionLanes, frame: Value) {
        if lanes.disconnect.is_closed() {
            return;
        }
        let max_frame_bytes = self.info.limits.max_frame_bytes as usize;
        let bytes = match encode_frame(&frame, max_frame_bytes) {
            Ok(bytes) => bytes,
            Err(_) => match frame.get("id").filter(|id| !id.is_null()) {
                Some(id) => {
                    let fault = RpcFault::new(
                        RpcCode::FrameTooLarge,
                        "the result does not fit in one frame",
                    )
                    .with_data(json!({
                        "reason": "result_exceeds_frame",
                        "maxFrameBytes": self.info.limits.max_frame_bytes,
                    }));
                    match encode_frame(&fault.to_value(Some(id)), max_frame_bytes) {
                        Ok(bytes) => bytes,
                        // A request id large enough to sink even the error reply is
                        // the caller's own frame problem; the notice says what happened.
                        Err(_) => self.oversize_notice_bytes(),
                    }
                }
                None => self.oversize_notice_bytes(),
            },
        };
        if !self.push_control(lanes, bytes) {
            if let Ok(notice) = encode_frame(
                &notification(
                    "server.notice",
                    json!({
                        "kind": "control_overflow",
                        "detail": "the control lane is full",
                        "closeAfter": true,
                        "resync": "full_required",
                    }),
                ),
                self.info.limits.max_frame_bytes as usize,
            ) {
                let _ = self.push_reliable(lanes, notice);
            }
            lanes.disconnect.notify_one();
        }
    }

    /// The last-resort notice for an outbound frame that cannot be sent and carries
    /// no request id to answer: the connection is told what happened and closed.
    fn oversize_notice_bytes(&self) -> Vec<u8> {
        let fallback = json!({
            "jsonrpc": JSONRPC_VERSION,
            "method": "server.notice",
            "params": {
                "kind": "durable_overflow",
                "detail": "an outbound frame exceeded maxFrameBytes and was not sent",
                "closeAfter": true,
                "resync": "full_required",
            }
        });
        encode_frame(&fallback, self.info.limits.max_frame_bytes as usize).unwrap_or_default()
    }

    fn push_reliable(&self, lanes: &ConnectionLanes, bytes: Vec<u8>) -> bool {
        if lanes.disconnect.is_closed() {
            return false;
        }
        lanes
            .reliable
            .try_send(Outgoing::new(bytes, &lanes.queue))
            .is_ok()
    }
}

impl Fanout for Server {
    fn durable(&self, event: &EventEnvelope) {
        let _gate = self.publish_gate.lock().expect("publish gate");
        let Ok(subscriptions) = self.subscriptions.lock() else {
            return;
        };
        for subscription in subscriptions.values() {
            if subscription.label.session_id != event.identity.session_id
                || subscription.label.branch_id != event.identity.branch_id
                || event.sequence <= subscription.replay_through
            {
                continue;
            }
            let params = durable_params(event, &subscription.label.subscription_id, "live");
            let frame = notification("event", params);
            match encode_frame(&frame, self.info.limits.max_frame_bytes as usize) {
                Ok(bytes) => {
                    if !self.push_reliable(&subscription.lanes, bytes) {
                        // Durable overflow: close rather than drop history.
                        let notice = notification(
                            "server.notice",
                            json!({
                                "kind": "durable_overflow",
                                "identity": event.identity.to_value(),
                                "subscriptionId": subscription.label.subscription_id,
                                "detail": "the reliable lane is full; resync is required",
                                "closeAfter": true,
                                "resync": "full_required",
                            }),
                        );
                        if let Ok(bytes) =
                            encode_frame(&notice, self.info.limits.max_frame_bytes as usize)
                        {
                            let _ = self.push_control(&subscription.lanes, bytes);
                        }
                    }
                }
                Err(_) => {
                    self.dropped_diagnostics.fetch_add(1, Ordering::SeqCst);
                }
            }
        }
    }

    fn display(&self, update: crate::DisplayFanout) {
        let Ok(subscriptions) = self.subscriptions.lock() else {
            return;
        };
        let stream = display_stream_name(update.stream);
        for subscription in subscriptions.values() {
            if subscription.label.session_id != update.identity.session_id
                || subscription.label.branch_id != update.identity.branch_id
                || !subscription.label.want_display
                || !subscription
                    .label
                    .streams
                    .iter()
                    .any(|wanted| wanted == stream)
            {
                continue;
            }
            let key = format!("{}:{stream}", subscription.label.subscription_id);
            subscription.lanes.display.push(
                &key,
                PendingDisplay {
                    identity: update.identity.clone(),
                    stream: stream.to_string(),
                    purpose: display_purpose_name(update.purpose).to_string(),
                    revision: update.revision,
                    replace: update.replace,
                    delta: update.delta.to_string(),
                    full_text: update.full_text.to_string(),
                    complete: update.complete,
                    dropped: 0,
                },
            );
        }
    }

    fn diagnostic(&self, identity: &Identity, kind: &str, note: &str) {
        let Ok(subscriptions) = self.subscriptions.lock() else {
            return;
        };
        for subscription in subscriptions.values() {
            if subscription.label.session_id != identity.session_id
                || subscription.label.branch_id != identity.branch_id
                || !subscription.label.want_diagnostics
            {
                continue;
            }
            let frame = notification(
                "event",
                json!({
                    "class": "diagnostic",
                    "identity": identity.to_value(),
                    "kind": kind,
                    "level": "info",
                    "percent": null,
                    "droppedSinceLast": 0,
                    "note": note,
                }),
            );
            if let Ok(bytes) = encode_frame(&frame, self.info.limits.max_frame_bytes as usize) {
                if !self.push_control(&subscription.lanes, bytes) {
                    self.dropped_diagnostics.fetch_add(1, Ordering::SeqCst);
                }
            }
        }
    }

    fn request_approval<'a>(
        &'a self,
        request: ApprovalFanoutRequest,
    ) -> pet_kernel::ports::BoxFut<'a, ApprovalFanoutReply> {
        Box::pin(async move {
            let notification_id = format!("notification:{}", request.request_id.replace(':', "-"));
            let (tx, rx) = oneshot::channel();
            {
                let Ok(mut pending) = self.pending_approvals.lock() else {
                    return ApprovalFanoutReply {
                        reason: None,
                        responder_connection_id: None,
                        decision: ApprovalFanoutDecision::Deny,
                        responded_at: pet_kernel::time::now_rfc3339_millis(),
                    };
                };
                if pending.len() as u64 >= self.info.limits.max_pending_approvals {
                    let waiting = pending.len() as u64;
                    drop(pending);
                    // Over the cap is a fail-closed refusal for this turn, but it is
                    // not a `deny`: nobody was asked (§9.1, B9 — each quota has its
                    // own code). Saying so on the wire is what lets a client tell
                    // "the human refused" from "the endpoint had no room to ask".
                    self.refuse_approval(&request, waiting);
                    return ApprovalFanoutReply {
                        reason: None,
                        responder_connection_id: None,
                        decision: ApprovalFanoutDecision::QuotaExceeded,
                        responded_at: pet_kernel::time::now_rfc3339_millis(),
                    };
                }
                pending.insert(
                    request.request_id.clone(),
                    PendingApproval {
                        request: request.clone(),
                        reply: tx,
                        delivered_to: std::collections::BTreeSet::new(),
                        delivered: false,
                    },
                );
            }
            // From here on every exit releases the entry: the reply path, the timeout,
            // the no-audience path, an encoding failure, or this future being dropped
            // (the loop cancels the wait, or the connection goes away under it).
            let _guard = PendingApprovalGuard {
                owner: self,
                request_id: request.request_id.clone(),
            };

            let frame = notification(
                "approval.request",
                json!({
                    "identity": request.identity.to_value(),
                    "delegation": request.delegation.as_ref().map(|value|value.to_value()),
                    "requestId": request.request_id,
                    "approvalRevision": request.approval_revision,
                    "expiresAt": request.expires_at,
                    "targetDigest": request.target_digest,
                    "summary": format!("{}: {}", request.tool_name, request.summary),
                    "options": ["allow", "deny"],
                    "notificationId": notification_id,
                    // The scope is not complete without the operation: a responder must
                    // be able to name the exact approval, not just its session/branch
                    // (D4.5-A2).
                    "operationId": request.operation_id,
                }),
            );
            let Ok(bytes) = encode_frame(&frame, self.info.limits.max_frame_bytes as usize) else {
                return ApprovalFanoutReply {
                    reason: None,
                    responder_connection_id: None,
                    decision: ApprovalFanoutDecision::Cancelled,
                    responded_at: pet_kernel::time::now_rfc3339_millis(),
                };
            };
            let delivered_to: Vec<u64> = match self.subscriptions.lock() {
                Err(_) => Vec::new(),
                Ok(subscriptions) => {
                    let mut delivered = Vec::new();
                    for subscription in subscriptions.values() {
                        let route = request
                            .delegation
                            .as_ref()
                            .map(|delegation| &delegation.parent_identity)
                            .unwrap_or(&request.identity);
                        if subscription.label.session_id == route.session_id
                            && subscription.label.branch_id == route.branch_id
                            && self.push_control(&subscription.lanes, bytes.clone())
                        {
                            delivered.push(subscription.connection_id);
                        }
                    }
                    delivered
                }
            };
            if delivered_to.is_empty() {
                // Nobody attached: the approval cannot be answered, so it is denied now
                // instead of waiting for a client that is not there.
                return ApprovalFanoutReply {
                    reason: Some("approval_receiver_unavailable".into()),
                    responder_connection_id: None,
                    decision: ApprovalFanoutDecision::Deny,
                    responded_at: pet_kernel::time::now_rfc3339_millis(),
                };
            }
            if let Ok(mut pending) = self.pending_approvals.lock() {
                if let Some(entry) = pending.get_mut(&request.request_id) {
                    entry.delivered_to.extend(delivered_to);
                    entry.delivered = true;
                }
            }

            let timeout = approval_timeout(&request.expires_at);
            let valid = request.delegation.clone();
            let invalid = async move {
                loop {
                    if valid.as_ref().is_some_and(|value| !value.valid()) {
                        break;
                    }
                    tokio::time::sleep(std::time::Duration::from_millis(10)).await;
                }
            };
            tokio::select! {
            _=invalid => ApprovalFanoutReply {reason:Some("parent_delegation_unavailable".into()),responder_connection_id:None,decision:ApprovalFanoutDecision::Cancelled,responded_at:pet_kernel::time::now_rfc3339_millis()},
            result=tokio::time::timeout(timeout,rx) => match result {
                Ok(Ok(reply)) => reply,
                _ => ApprovalFanoutReply { reason:None,responder_connection_id:None, decision: ApprovalFanoutDecision::Expired,
                    responded_at: pet_kernel::time::now_rfc3339_millis(),
                },
            }
            }
        })
    }

    fn request_question<'a>(
        &'a self,
        request: QuestionFanoutRequest,
    ) -> pet_kernel::ports::BoxFut<'a, QuestionFanoutReply> {
        Box::pin(async move {
            let (tx, rx) = oneshot::channel();
            {
                let Ok(mut pending) = self.pending_questions.lock() else {
                    return QuestionFanoutReply {
                        status: QuestionFanoutStatus::Unavailable,
                        text: None,
                        answered_at: pet_kernel::time::now_rfc3339_millis(),
                        reason: Some("the question registry is unavailable".to_string()),
                    };
                };
                if pending.contains_key(&request.question_id) {
                    // One id, one waiter. A second ask with the same id is a caller bug, and
                    // pretending to ask again would leave one of the two turns waiting for an
                    // answer that only one of them can receive.
                    return QuestionFanoutReply {
                        status: QuestionFanoutStatus::Unavailable,
                        text: None,
                        answered_at: pet_kernel::time::now_rfc3339_millis(),
                        reason: Some(format!("{} is already being asked", request.question_id)),
                    };
                }
                pending.insert(
                    request.question_id.clone(),
                    PendingQuestion {
                        request: request.clone(),
                        reply: tx,
                        delivered_to: std::collections::BTreeSet::new(),
                    },
                );
            }
            // Every exit releases the entry: the reply path, the timeout, an encoding
            // failure, the loop cancelling the wait, or this future being dropped.
            let _guard = PendingQuestionGuard {
                owner: self,
                question_id: request.question_id.clone(),
            };

            let frame = question_frame(&request);
            let Ok(bytes) = encode_frame(&frame, self.info.limits.max_frame_bytes as usize) else {
                return QuestionFanoutReply {
                    status: QuestionFanoutStatus::Unavailable,
                    text: None,
                    answered_at: pet_kernel::time::now_rfc3339_millis(),
                    reason: Some("the question frame did not fit the control lane".to_string()),
                };
            };
            let delivered = if let Ok(mut pending) = self.pending_questions.lock() {
                if let Some(entry) = pending.get_mut(&request.question_id) {
                    if let Ok(subscriptions) = self.subscriptions.lock() {
                        for subscription in subscriptions.values() {
                            if subscription.label.session_id == request.identity.session_id
                                && subscription.label.branch_id == request.identity.branch_id
                                && !entry.delivered_to.contains(&subscription.connection_id)
                                && self.push_control(&subscription.lanes, bytes.clone())
                            {
                                entry.delivered_to.insert(subscription.connection_id);
                            }
                        }
                    }
                    !entry.delivered_to.is_empty()
                } else {
                    // An attach replay may already have delivered and resolved it.
                    true
                }
            } else {
                false
            };
            if !delivered {
                // Nobody attached: nobody can be asked, so the turn is told so at once and
                // continues with its declared default. This is the "unattended" path, and it
                // is deliberately the same answer a headless turn gets without asking at all.
                return QuestionFanoutReply {
                    status: QuestionFanoutStatus::Unavailable,
                    text: None,
                    answered_at: pet_kernel::time::now_rfc3339_millis(),
                    reason: Some(
                        "no client is attached to this session, so nobody could be asked"
                            .to_string(),
                    ),
                };
            }

            // A question waits for its own deadline, not the transport's: a person who closes
            // the window is expected back, and the card is re-delivered on re-attach. The
            // expiry is what keeps that from being an unbounded wait.
            let timeout = approval_timeout(&request.expires_at);
            match tokio::time::timeout(timeout, rx).await {
                Ok(Ok(reply)) => reply,
                _ => QuestionFanoutReply {
                    status: QuestionFanoutStatus::Expired,
                    text: None,
                    answered_at: pet_kernel::time::now_rfc3339_millis(),
                    reason: Some("nobody answered before the question expired".to_string()),
                },
            }
        })
    }
}

/// The frame a client draws a card from. One shape in both places it is sent (first ask and
/// re-attach replay), so a reconnected window rebuilds the same card instead of a look-alike.
///
/// `identity` carries the request too, not just session/branch/turn/operation. The answer is
/// checked against five dimensions by [`question_scope_fault`], and a card that published
/// four of them asked every client to know that the fifth lived beside `identity` — the
/// obvious client (echo the card back) was refused `-32042 not_attached` while the error
/// listed the request id as what it expected (real-work eval F5, 2026-12-12). Publishing it
/// here widens nothing: the frame already carries the same id in `params.requestId`, and the
/// answer is still only accepted from the connection the card was delivered to, for exactly
/// this session/branch/turn/operation/request.
fn question_frame(request: &QuestionFanoutRequest) -> Value {
    let identity = request.identity.with_request(&request.request_id);
    notification(
        "question.request",
        json!({
            "identity": identity.to_value(),
            "questionId": request.question_id,
            "questionRevision": request.question_revision,
            "requestId": request.request_id,
            "operationId": request.operation_id,
            "expiresAt": request.expires_at,
            "question": request.text,
            "options": request.options,
            "defaultAnswer": request.default_answer,
            // The card's own id for dedup on the client side, stable across re-delivery.
            "notificationId": format!(
                "notification:{}",
                request.question_id.replace(':', "-")
            ),
        }),
    )
}

impl Server {
    /// Names the `maxPendingApprovals` refusal on the wire (`-32026`, §9.1).
    ///
    /// The error is connection-level (`id: null`) because no request is in flight: the
    /// approval the client would have been asked about was never asked. §9.1 keeps the
    /// connection open after this code, so this is a refusal, not a disconnect; the
    /// `data.identity` names the turn it refused so a client attributes it to the turn
    /// instead of to the transport.
    ///
    /// The audience is "every connection that could have been asked": the session's
    /// subscribers, plus the connections that submitted a turn for this session and
    /// branch. Without the second half, a client that only calls `session.submit` —
    /// no `session.attach`, so no subscription for anything to be routed to — caused
    /// the refusal and never heard about it.
    fn refuse_approval(&self, request: &ApprovalFanoutRequest, waiting: u64) {
        let fault = RpcFault::new(
            RpcCode::ApprovalQuotaExceeded,
            "this endpoint already holds the maximum number of pending approvals",
        )
        .with_data(json!({
            "reason": "approval_quota_exceeded",
            "identity": request.identity.to_value(),
            "requestId": request.request_id,
            "toolName": request.tool_name,
            "pendingApprovals": waiting,
            "maxPendingApprovals": self.info.limits.max_pending_approvals,
            "turnOutcome": "fail_closed",
        }));
        let Ok(bytes) = encode_frame(
            &fault.to_value(Some(&Value::Null)),
            self.info.limits.max_frame_bytes as usize,
        ) else {
            return;
        };
        // One frame per connection: a connection that both subscribed and submitted
        // for this session must not be told twice, and two subscriptions on one
        // connection are still one audience.
        let mut delivered: BTreeSet<u64> = BTreeSet::new();
        if let Ok(subscriptions) = self.subscriptions.lock() {
            for subscription in subscriptions.values() {
                if subscription.label.session_id != request.identity.session_id
                    || subscription.label.branch_id != request.identity.branch_id
                    || delivered.contains(&subscription.connection_id)
                {
                    continue;
                }
                if self.push_control(&subscription.lanes, bytes.clone()) {
                    delivered.insert(subscription.connection_id);
                }
            }
        }
        let Ok(origins) = self.turn_origins.lock() else {
            return;
        };
        let key = (
            request.identity.session_id.clone(),
            request.identity.branch_id.clone(),
        );
        if let Some(connections) = origins.get(&key) {
            for (connection_id, lanes) in connections {
                if !delivered.contains(connection_id) {
                    self.push_control(lanes, bytes.clone());
                }
            }
        }
    }
}

/// The receipt that answers a submission, plus the turn that took it.
///
/// The store's receipt is written before any turn exists (`pet-rpc` accepts, then
/// starts), so the turn id is filled in here and only here — a client that reads
/// `receipt.turnId` is therefore reading the answer to "which turn is mine",
/// which is the one fact it cannot derive from a branching event stream (D1.5-3).
fn project_receipt(mut receipt: AcceptanceReceipt, plan_revision_supported: bool) -> Value {
    if !plan_revision_supported {
        receipt.delivery_status = None;
        receipt.plan_revision = None;
    } else if receipt.delivery_status.is_none() {
        receipt.delivery_status = Some(json!({"status":"accepted","reason":null}));
    }
    serde_json::to_value(receipt).expect("receipt serializes")
}

fn receipt_with_turn(mut receipt: AcceptanceReceipt, turn_id: Option<String>) -> AcceptanceReceipt {
    if let Some(turn_id) = turn_id {
        receipt.turn_id = Some(turn_id);
    }
    receipt
}

fn approval_timeout(expires_at: &str) -> Duration {
    let now = pet_kernel::time::now_epoch_millis();
    match pet_kernel::time::parse_rfc3339_millis(expires_at) {
        Some(deadline) if deadline > now => Duration::from_millis((deadline - now) as u64),
        _ => Duration::from_millis(1),
    }
}

fn display_stream_name(stream: crate::DisplayStream) -> &'static str {
    match stream {
        crate::DisplayStream::AssistantText => "assistant_text",
        crate::DisplayStream::AssistantReasoning => "assistant_reasoning",
        crate::DisplayStream::ToolOutput => "tool_output",
    }
}

/// The wire spelling of [`crate::DisplayPurpose`] (`ipc.schema.json::displayEventFrameParams`).
///
/// `Answer` is also the schema's declared default, so an older frame without the field and
/// a current frame both read as an answer on the client — a summary is the only value that
/// has to be stated, and nothing is ever assumed to be one.
fn display_purpose_name(purpose: crate::DisplayPurpose) -> &'static str {
    match purpose {
        crate::DisplayPurpose::Answer => "answer",
        crate::DisplayPurpose::CompactionSummary => "compactionSummary",
    }
}

// ---------------------------------------------------------------------------
// Connection handling
// ---------------------------------------------------------------------------

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Phase {
    AwaitingHello,
    Ready,
}

/// What one read attempt answered, flattened so both wait modes are one future type.
enum Wait {
    /// A frame, a clean end, or a framing fault.
    Frame(Result<Option<Value>, FrameError>),
    /// The `hello` window ran out with nothing received.
    Silence,
}

/// Waits for the next frame, applying a deadline only when the caller names one.
///
/// `wait_ms` is the pre-handshake **silence** budget and nothing else: after
/// `hello` the F8 deadline lives inside [`FrameReader`], because only the reader
/// can tell a half frame sitting in its buffer from an empty one.
async fn wait_for_frame<R: AsyncRead + Unpin>(
    reader: &mut FrameReader<R>,
    wait_ms: Option<u64>,
) -> Wait {
    match wait_ms {
        Some(wait_ms) => {
            match tokio::time::timeout(Duration::from_millis(wait_ms), reader.next_frame()).await {
                Ok(next) => Wait::Frame(next),
                Err(_) => Wait::Silence,
            }
        }
        None => Wait::Frame(reader.next_frame().await),
    }
}

pub struct Connection {
    server: Arc<Server>,
    lanes: ConnectionLanes,
    phase: Phase,
    schedule_supported: bool,
    plan_revision_supported: bool,
    schedule_submit_reply: Option<Arc<tokio::sync::Notify>>,
    inflight: BTreeMap<String, ()>,
    subscriptions: Vec<String>,
    /// Active side-question bindings this connection started. Shared with each spawned
    /// task so a finished (or panicked) run removes its own binding; teardown drains
    /// what is left and cancels by registration generation.
    side_questions: Arc<StdMutex<Vec<SideQuestionBinding>>>,
    /// Compactions this connection started. Dispatch reaps finished entries so the
    /// list tracks live runs; teardown aborts what is left, because a compact that
    /// outlives its connection is a detached model call nobody can cancel and nobody
    /// receives the answer of.
    compacts: Vec<tokio::task::JoinHandle<()>>,
    limits: Limits,
}

#[derive(Clone, Debug)]
struct SideQuestionBinding {
    session_id: String,
    branch_id: String,
    side_question_id: String,
    registration_id: u64,
}

/// Removes one side-question binding when its task ends, including on panic.
struct SideQuestionBindingGuard {
    bindings: Arc<StdMutex<Vec<SideQuestionBinding>>>,
    registration_id: u64,
}

impl SideQuestionBindingGuard {
    fn new(bindings: Arc<StdMutex<Vec<SideQuestionBinding>>>, registration_id: u64) -> Self {
        SideQuestionBindingGuard {
            bindings,
            registration_id,
        }
    }
}

impl Drop for SideQuestionBindingGuard {
    fn drop(&mut self) {
        let mut bindings = self
            .bindings
            .lock()
            .unwrap_or_else(|poison| poison.into_inner());
        bindings.retain(|binding| binding.registration_id != self.registration_id);
    }
}

impl Connection {
    /// Entry point for transports outside this module (stdio, tests).
    pub async fn run_public<R, W>(server: Arc<Server>, reader: R, writer: W) -> std::io::Result<()>
    where
        R: AsyncRead + Unpin + Send + 'static,
        W: AsyncWrite + Unpin + Send + 'static,
    {
        Connection::run(server, reader, writer).await
    }

    async fn run<R, W>(server: Arc<Server>, reader: R, writer: W) -> std::io::Result<()>
    where
        R: AsyncRead + Unpin + Send + 'static,
        W: AsyncWrite + Unpin + Send + 'static,
    {
        let limits = server.info.limits.clone();
        let connection_id = server.connections.fetch_add(1, Ordering::SeqCst) + 1;
        let (control_tx, control_rx) = mpsc::channel::<Outgoing>(64);
        let (reliable_tx, reliable_rx) =
            mpsc::channel::<Outgoing>((limits.reliable_queue_frames as usize).max(1));
        let display = Arc::new(DisplayLane::new(
            limits.droppable_bytes,
            limits.max_display_snapshot_bytes,
        ));
        let labels: Arc<StdMutex<HashMap<String, SubscriptionLabel>>> =
            Arc::new(StdMutex::new(HashMap::new()));
        let lanes = ConnectionLanes {
            connection_id,
            control: control_tx,
            reliable: reliable_tx,
            display: display.clone(),
            labels: labels.clone(),
            queue: Arc::clone(&server.queue),
            disconnect: Arc::new(DisconnectSignal::default()),
        };
        let disconnect = Arc::clone(&lanes.disconnect);
        let writer_task = tokio::spawn(writer_loop(
            writer,
            control_rx,
            reliable_rx,
            display,
            limits.max_frame_bytes as usize,
        ));
        let mut connection = Connection {
            server: Arc::clone(&server),
            lanes,
            phase: Phase::AwaitingHello,
            schedule_supported: false,
            plan_revision_supported: false,
            schedule_submit_reply: None,
            inflight: BTreeMap::new(),
            subscriptions: Vec::new(),
            side_questions: Arc::new(StdMutex::new(Vec::new())),
            compacts: Vec::new(),
            limits,
        };
        let mut reader = FrameReader::new(
            reader,
            FrameLimits {
                max_frame_bytes: connection.limits.max_frame_bytes as usize,
                max_parse_depth: connection.limits.max_parse_depth as usize,
            },
        )
        .with_partial_frame_timeout(Duration::from_millis(
            connection.limits.partial_frame_timeout_ms,
        ));
        trace_rpc(&format!("run: connection {connection_id} opened"));
        loop {
            // Before `hello` the contract's deadline is on **silence** (`helloTimeoutMs`:
            // a connection that never greets is reaped). After it, the only deadline is
            // F8's, which the reader arms itself and only while a half frame is buffered:
            // a client that is thinking sends nothing at all, and that is not a framing
            // condition. Ending that connection killed running turns with no terminal
            // (SERVE-INCIDENT-20261212).
            let hello_wait_ms = (connection.phase == Phase::AwaitingHello)
                .then_some(connection.limits.hello_timeout_ms);
            let next = tokio::select! {
                biased;
                _ = disconnect.notified() => break,
                next = wait_for_frame(&mut reader, hello_wait_ms) => next,
            };
            let frame = match next {
                Wait::Frame(Ok(Some(frame))) => frame,
                Wait::Frame(Ok(None)) => {
                    trace_rpc(&format!("run: connection {connection_id} eof"));
                    break;
                }
                Wait::Frame(Err(error)) => {
                    trace_rpc(&format!(
                        "run: connection {connection_id} frame error {error}"
                    ));
                    connection.report_frame_error(&error);
                    break;
                }
                Wait::Silence => {
                    trace_rpc(&format!(
                        "run: connection {connection_id} no hello after {hello_wait_ms:?} ms"
                    ));
                    connection.report_timeout();
                    break;
                }
            };
            let close = connection.dispatch(frame).await;
            if close {
                trace_rpc(&format!(
                    "run: connection {connection_id} closed by dispatch"
                ));
                break;
            }
        }
        connection.cleanup().await;
        server.connections.fetch_sub(1, Ordering::SeqCst);
        // Give the writer a moment to flush what is queued (including the error
        // frame that explains why this connection is ending).
        tokio::time::sleep(Duration::from_millis(20)).await;
        writer_task.abort();
        let _ = writer_task.await;
        trace_rpc(&format!("run: connection {connection_id} returning"));
        Ok(())
    }
    fn report_frame_error(&self, error: &FrameError) {
        let (code, message, closes) = match error {
            FrameError::TooLarge { .. } => (RpcCode::FrameTooLarge, error.to_string(), true),
            FrameError::DepthExceeded { .. } => {
                (RpcCode::ParseDepthExceeded, error.to_string(), true)
            }
            FrameError::Encoding(_)
            | FrameError::Incomplete { .. }
            | FrameError::PartialFrameTimeout { .. }
            | FrameError::Io(_) => (RpcCode::FramingError, error.to_string(), true),
            FrameError::InvalidJson(_) => (RpcCode::ParseError, error.to_string(), true),
            FrameError::NotAnObject => (RpcCode::InvalidRequest, error.to_string(), true),
        };
        let fault = RpcFault {
            code,
            message,
            data: Some(json!({"framingCode": error.code()})),
            closes,
        };
        self.send_error(Value::Null, &fault);
    }

    fn report_timeout(&self) {
        // H1/`helloTimeoutMs`: the connection never greeted, so there is no half frame
        // and no turn to preserve. It carries F8's code because the client's own
        // framing rule is the one it failed to start (`ipc-v1.md` §9.1, `helloTimeoutMs`
        // → "无响应断链").
        let fault = RpcFault::closing(RpcCode::FramingError, "no complete frame arrived in time")
            .with_data(json!({"framingCode": crate::framing::FRAMING_INCOMPLETE}));
        self.send_error(Value::Null, &fault);
    }

    fn send(&self, frame: Value) {
        self.server.send_frame_on_lanes(&self.lanes, frame);
    }

    fn send_error(&self, id: Value, fault: &RpcFault) {
        self.send(fault.to_value(Some(&id)));
    }

    fn send_result(&self, id: &Value, result: Value) {
        self.send(success(id, result));
    }

    async fn cleanup(&mut self) {
        // Nothing spawned by this connection may enqueue another frame once the read
        // loop is gone; queued frames already in the lanes still flush to the writer.
        self.lanes.disconnect.close();
        {
            let mut subscriptions = self
                .server
                .subscriptions
                .lock()
                .expect("subscription registry");
            for id in &self.subscriptions {
                subscriptions.remove(id);
            }
        }
        self.subscriptions.clear();
        // The connection is gone, so it is no longer an audience for anything.
        self.server.release_turn_origins(self.lanes.connection_id);
        if self.schedule_supported {
            if let Ok(mut registry) = self.server.schedule_host.lock() {
                registry.release_connection(self.lanes.connection_id);
            }
        }
        // A turn waiting for an approval on this connection cannot be answered any
        // more. Release those entries now instead of holding them until `expiresAt`
        // and counting them against the quota; approvals another live connection also
        // received are left alone.
        self.server
            .release_approvals_for_connection(self.lanes.connection_id);
        if let Ok(mut pending) = self.server.pending_questions.lock() {
            for entry in pending.values_mut() {
                entry.delivered_to.remove(&self.lanes.connection_id);
            }
        }
        // A connection that goes away can no longer receive its side-question answers:
        // cancel only the exact registrations it started (by registration generation,
        // never the reusable visible id). Main turns and other connections' side
        // questions are untouched.
        let side_questions: Vec<SideQuestionBinding> = {
            let mut bindings = self
                .side_questions
                .lock()
                .unwrap_or_else(|poison| poison.into_inner());
            bindings.drain(..).collect()
        };
        for binding in side_questions {
            let _ = self.server.backend.side_question_cancel_registration(
                &binding.session_id,
                &binding.side_question_id,
                Some(&binding.branch_id),
                binding.registration_id,
            );
        }
        // A compaction still running when the connection ends is aborted, not left
        // detached: there is no `session.compactCancel` method, so dropping the
        // backend future is the cancellation this operation has. Awaiting the
        // handles is what makes "no detached model call" a fact at teardown instead
        // of a scheduling hope.
        for join in self.compacts.drain(..) {
            join.abort();
            let _ = join.await;
        }
    }

    async fn dispatch(&mut self, frame: Value) -> bool {
        let object = match frame.as_object() {
            Some(object) => object,
            None => return true,
        };
        let method = object.get("method").and_then(|value| value.as_str());
        let id = object.get("id").cloned();
        let params = object.get("params").cloned().unwrap_or_else(|| json!({}));

        let Some(method) = method else {
            // A response frame from the client: there is no request it can answer
            // in this protocol, so it is audited and ignored (F10).
            return false;
        };
        if object.get("jsonrpc").and_then(|value| value.as_str()) != Some(JSONRPC_VERSION) {
            let fault = RpcFault::new(RpcCode::InvalidRequest, "jsonrpc must be \"2.0\"");
            if let Some(id) = id {
                self.send_error(id, &fault);
                return false;
            }
            return true;
        }
        let Some(id) = id else {
            // Notifications from a client are not part of ipc/1's method set.
            return false;
        };
        if !METHODS.contains(&method) {
            let fault = RpcFault::new(RpcCode::MethodNotFound, format!("unknown method {method}"));
            self.send_error(id, &fault);
            return false;
        }
        if self.phase == Phase::AwaitingHello && method != "hello" {
            let fault = RpcFault::closing(RpcCode::HelloRequired, "the first frame must be hello");
            self.send_error(id, &fault);
            return true;
        }
        // A compaction is a long model call for the same reason a side question is,
        // so it runs off the read loop the same way: while it runs, this loop keeps
        // reading cancels, further requests and the client's EOF. Per-branch overlap
        // stays the backend's decision (`alreadyRunning`); teardown aborts whatever
        // this connection started in `cleanup`, so "concurrent" never becomes
        // "detached".
        if method == "session.compact" {
            if self.server.control_only {
                let fault = RpcFault::new(RpcCode::MethodNotFound, "not a schedule control method");
                self.send_error(id, &fault);
                return false;
            }
            let parsed = match parse_compact_request(&params) {
                Ok(parsed) => parsed,
                Err(fault) => {
                    let closes = fault.closes;
                    self.send_error(id, &fault);
                    return closes;
                }
            };
            self.compacts.retain(|join| !join.is_finished());
            let backend = Arc::clone(&self.server.backend);
            let server = Arc::clone(&self.server);
            let lanes = self.lanes.clone();
            let request_id = id.clone();
            let session_id = parsed.session_id.to_string();
            let branch_id = parsed.branch_id.map(str::to_string);
            let join = tokio::spawn(async move {
                let outcome = backend
                    .compact_session(&session_id, branch_id.as_deref())
                    .await;
                let frame = match outcome {
                    Ok(result) => success(&request_id, result),
                    Err(fault) => fault.to_value(Some(&request_id)),
                };
                server.send_frame_on_lanes(&lanes, frame);
            });
            self.compacts.push(join);
            return false;
        }
        // `/btw` side questions run concurrently with the connection loop so that
        // `session.sideQuestionCancel` (and other control requests) can be read and
        // handled while the model request is still in flight. Registration happens
        // synchronously inside `begin_side_question`, before this frame returns,
        // so an immediate cancel always finds the active entry.
        if matches!(method, "session.sideQuestion" | "session.sideConversation") {
            if self.server.control_only {
                let fault = RpcFault::new(RpcCode::MethodNotFound, "not a schedule control method");
                self.send_error(id, &fault);
                return false;
            }
            let conversation = method == "session.sideConversation";
            let parsed = match if conversation {
                parse_side_conversation_request(&params)
            } else {
                parse_side_question_request(&params)
            } {
                Ok(parsed) => parsed,
                Err(fault) => {
                    let closes = fault.closes;
                    self.send_error(id, &fault);
                    return closes;
                }
            };
            let active = self
                .side_questions
                .lock()
                .unwrap_or_else(|poison| poison.into_inner())
                .len();
            if active >= MAX_SIDE_QUESTIONS_PER_CONNECTION {
                let fault = side_question_backpressure_fault(
                    "connection",
                    MAX_SIDE_QUESTIONS_PER_CONNECTION,
                    active,
                );
                let closes = fault.closes;
                self.send_error(id, &fault);
                return closes;
            }
            match if conversation {
                self.server.backend.begin_side_conversation(
                    parsed.session_id,
                    parsed.branch_id,
                    parsed.question,
                    parsed.side_question_id,
                    parsed.resume,
                )
            } else {
                self.server.backend.begin_side_question(
                    parsed.session_id,
                    parsed.branch_id,
                    parsed.question,
                    parsed.side_question_id,
                )
            } {
                Ok(start) => {
                    let registration_id = start.registration_id;
                    self.side_questions
                        .lock()
                        .unwrap_or_else(|poison| poison.into_inner())
                        .push(SideQuestionBinding {
                            session_id: start.session_id.clone(),
                            branch_id: start.branch_id.clone(),
                            side_question_id: start.side_question_id.clone(),
                            registration_id,
                        });
                    let server = Arc::clone(&self.server);
                    let lanes = self.lanes.clone();
                    let bindings = Arc::clone(&self.side_questions);
                    let request_id = id.clone();
                    tokio::spawn(async move {
                        let binding_guard =
                            SideQuestionBindingGuard::new(bindings, registration_id);
                        let outcome = start.run.await;
                        drop(binding_guard);
                        let frame = match outcome {
                            Ok(result) => success(&request_id, result),
                            Err(fault) => fault.to_value(Some(&request_id)),
                        };
                        server.send_frame_on_lanes(&lanes, frame);
                    });
                }
                Err(fault) => {
                    let closes = fault.closes;
                    self.send_error(id, &fault);
                    return closes;
                }
            }
            return false;
        }
        let key = id.to_string();
        self.inflight.insert(key.clone(), ());
        // Structural assertion, not an advertised budget: this loop reads one frame,
        // awaits its handler and writes the result, so a second request cannot be in
        // flight on the same connection. If that ever stops being true, the invariant
        // fires here instead of the connection quietly serving two turns at once.
        debug_assert!(
            self.inflight.len() <= crate::limits::MAX_INFLIGHT_PER_CONNECTION,
            "one connection may have at most one request in flight"
        );
        let outcome = self.handle(method, &id, &params).await;
        self.inflight.remove(&key);
        match outcome {
            Ok((result, close)) => {
                self.send_result(&id, result);
                if let Some(reply) = self.schedule_submit_reply.take() {
                    reply.notify_one();
                }
                close
            }
            Err(fault) => {
                self.schedule_submit_reply = None;
                let closes = fault.closes;
                self.send_error(id, &fault);
                closes
            }
        }
    }

    async fn handle(
        &mut self,
        method: &str,
        id: &Value,
        params: &Value,
    ) -> Result<(Value, bool), RpcFault> {
        let _ = id;
        if self.server.control_only
            && !matches!(
                method,
                "hello"
                    | "ping"
                    | "memory.mutate"
                    | "memory.lookupScheduled"
                    | "scheduleHost.publishReceipt"
                    | "scheduleHost.maintainProjection"
            )
        {
            return Err(RpcFault::new(
                RpcCode::MethodNotFound,
                "not a schedule control method",
            ));
        }
        if self.server.control_only
            && method == "memory.mutate"
            && (params["operation"] != "add"
                || !params["mutationId"]
                    .as_str()
                    .is_some_and(|id| id.starts_with("schedule-memory:"))
                || !params["scheduleBinding"].is_object())
        {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                "not a control-only workspace addition",
            ));
        }
        match method {
            "hello" => self.handle_hello(params),
            "session.submit" => self.handle_submit(params),
            "session.attach" => self.handle_attach(params),
            "session.detach" => self.handle_detach(params),
            "session.list" => self.handle_session_list(params),
            "session.sideQuestionCancel" => self.handle_side_question_cancel(params),
            "history.memorySources" | "history.invalidate" => {
                let identity = parse_identity(params)?;
                let mode = if method == "history.invalidate" {
                    Some(
                        params["mode"]
                            .as_str()
                            .filter(|mode| matches!(*mode, "clear" | "delete"))
                            .ok_or_else(|| {
                                RpcFault::new(
                                    RpcCode::InvalidParams,
                                    "mode must be clear or delete",
                                )
                            })?,
                    )
                } else {
                    None
                };
                let positive = |key: &str| -> Result<Option<u64>, RpcFault> {
                    params
                        .get(key)
                        .map(|value| {
                            value
                                .as_u64()
                                .filter(|n| *n > 0 && *n <= i64::MAX as u64)
                                .ok_or_else(|| {
                                    RpcFault::new(RpcCode::InvalidParams, format!("invalid {key}"))
                                })
                        })
                        .transpose()
                };
                let before = positive("beforeSequence")?;
                let maximum =
                    positive("maxSources")?.map(|value| value.min(usize::MAX as u64) as usize);
                let event = match params.get("eventId") {
                    None => None,
                    Some(value) => Some(
                        value
                            .as_str()
                            .filter(|id| pet_kernel::ids::is_namespaced_id(id))
                            .ok_or_else(|| {
                                RpcFault::new(RpcCode::InvalidParams, "invalid eventId")
                            })?,
                    ),
                };
                if event.is_some() && (before.is_some() || maximum.is_some()) {
                    return Err(RpcFault::new(
                        RpcCode::InvalidParams,
                        "eventId cannot be combined with beforeSequence or maxSources",
                    ));
                }
                let candidate = params.get("sourceCandidate");
                if candidate.is_some() && event.is_none() {
                    return Err(RpcFault::new(
                        RpcCode::InvalidParams,
                        "sourceCandidate requires eventId",
                    ));
                }
                if let Some(candidate) = candidate {
                    let valid = candidate.as_object().is_some_and(|candidate| {
                        candidate.len() == 4
                            && candidate
                                .get("sequence")
                                .and_then(Value::as_u64)
                                .is_some_and(|value| value > 0)
                            && candidate
                                .get("sourceBranch")
                                .and_then(Value::as_str)
                                .is_some_and(pet_kernel::ids::is_namespaced_id)
                            && candidate
                                .get("text")
                                .and_then(Value::as_str)
                                .is_some_and(|value| !value.is_empty() && value.len() <= 387)
                            && candidate
                                .get("sourceProof")
                                .and_then(Value::as_str)
                                .is_some_and(|value| !value.is_empty() && value.len() <= 180)
                    });
                    if !valid {
                        return Err(RpcFault::new(
                            RpcCode::InvalidParams,
                            "invalid sourceCandidate",
                        ));
                    }
                }
                if let Some(mode) = mode {
                    let _gate = self.server.publish_gate.lock().expect("publish gate");
                    let mut answer = self.server.backend.history_memory(
                        &identity,
                        Some(mode),
                        before,
                        maximum,
                        event,
                        candidate,
                    )?;
                    let cutoffs = answer
                        .as_object_mut()
                        .and_then(|body| body.remove("branchCoordinates"));
                    if answer["invalidated"] == true {
                        if let Some(cutoffs) = cutoffs {
                            self.server
                                .notify_history_boundary_locked(&identity, mode, &cutoffs);
                        }
                    }
                    Ok((answer, false))
                } else {
                    Ok((
                        self.server
                            .backend
                            .history_memory(&identity, None, before, maximum, event, candidate)?,
                        false,
                    ))
                }
            }
            "blob.read" => self.handle_blob_read(params),
            "event.fetch" => self.handle_fetch(params),
            "turn.cancel" => self.handle_cancel(params),
            "turn.recall" => self.handle_recall(params).await,
            "rewind.restore" => {
                let identity = parse_identity(params)?;
                {
                    let _gate = self.server.publish_gate.lock().expect("publish gate");
                    self.admit_session(&identity)?;
                }
                // Like submit, acknowledge admission before waiting for any approval.
                // The responder sends its answer over this same connection.
                self.server.note_turn_origin(&identity, self.lanes.clone());
                let accepted = self.server.backend.rewind_restore(&identity, params)?;
                self.note_session(&identity);
                Ok((accepted, false))
            }
            "rewind.read" => {
                let identity = parse_identity(params)?;
                let turn = params
                    .get("turnId")
                    .and_then(Value::as_str)
                    .ok_or_else(|| RpcFault::new(RpcCode::InvalidParams, "turnId required"))?;
                Ok((self.server.backend.rewind_read(&identity, turn)?, false))
            }
            "task.list" => {
                task_list_scope(params)?;
                reject_unknown_params(params, &["identity"])?;
                self.handle_task(|port| port.list(params))
            }
            "task.read" => {
                task_scope(params, "task.read")?;
                self.handle_task(|port| port.read(params))
            }
            "task.cancel" => {
                task_scope(params, "task.cancel")?;
                let port = self.task_port()?;
                Ok((port.cancel(params).await?, false))
            }
            "task.resume" => {
                task_scope(params, "task.resume")?;
                resume_prompt(params)?;
                let port = self.task_port()?;
                Ok((port.resume(params).await?, false))
            }
            "background.list" => {
                reject_unknown_params(params, &["identity"])?;
                let identity = parse_identity(params)?;
                let port = self.background_port()?;
                Ok((port.list(&identity)?, false))
            }
            "background.read" => {
                reject_unknown_params(params, &["identity", "taskId"])?;
                let identity = parse_identity(params)?;
                let task_id = background_task_id(params, "background.read")?;
                let port = self.background_port()?;
                Ok((port.read(&identity, &task_id)?, false))
            }
            "background.retain" => {
                reject_unknown_params(params, &["identity", "taskId", "expectedRevision"])?;
                let identity = parse_identity(params)?;
                let task_id = background_task_id(params, "background.retain")?;
                let expected = expected_revision(params)?;
                let port = self.background_port()?;
                Ok((port.retain(&identity, &task_id, expected)?, false))
            }
            "background.stop" => {
                reject_unknown_params(params, &["identity", "taskId", "expectedRevision"])?;
                let identity = parse_identity(params)?;
                let task_id = background_task_id(params, "background.stop")?;
                let expected = expected_revision(params)?;
                let port = self.background_port()?;
                Ok((port.stop(&identity, &task_id, expected)?, false))
            }
            "usage.query" => self.handle_usage(params),
            "config.schema" => self.handle_config_schema(),
            "config.get" => self.handle_config_get(params),
            "config.validate" => self.handle_config_validate(params),
            "config.patch" => self.handle_config_patch(params),
            "runtime.describe" => self.handle_runtime_describe(params),
            "memory.query" => self.handle_memory(|port| port.query(params)),
            "memory.read" => self.handle_memory(|port| port.read(params)),
            "memory.mutate" => {
                let answer = self.handle_memory(|port| port.mutate(params))?;
                let mode = params["operation"].as_str().unwrap_or_default();
                if matches!(mode, "forget" | "purge") && answer.0["outcome"] == "applied" {
                    self.server.notify_fact_invalidation(
                        &answer.0["entry"],
                        mode,
                        params["mutationId"].as_str().unwrap_or_default(),
                    );
                }
                Ok(answer)
            }
            "memory.lookupScheduled" => self.handle_memory(|port| port.lookup_scheduled(params)),
            "scheduleHost.publishReceipt" => {
                Ok((self.server.backend.publish_schedule_receipt(params)?, false))
            }
            "scheduleHost.maintainProjection" => {
                self.handle_schedule_projection_maintenance(params)
            }
            "memory.import" => self.handle_memory(|port| port.import(params)),
            "memory.observeFiles" => self.handle_memory(|port| port.observe_files(params)),
            "goal.list" => self.handle_goal(|port| port.list(params)),
            "goal.read" => self.handle_goal(|port| port.read(params)),
            "goal.create" => self.handle_goal(|port| port.create(params)),
            "goal.update" => self.handle_goal(|port| port.update(params)),
            "goal.pause" => self.handle_goal(|port| port.pause(params)),
            "goal.resume" => self.handle_goal(|port| port.resume(params)),
            "goal.attestManual" => {
                let _identity = parse_identity(params)?;
                self.handle_goal(|port| port.attest_manual(params))
            }
            "goal.submitWindow" => {
                let port = self.goal_port()?;
                Ok((port.submit_window(params).await?, false))
            }
            "approval.respond" => self.handle_approval_respond(params).await,
            "question.respond" => self.handle_question_respond(params),
            "scheduleHost.respond" => self.handle_schedule_host_respond(params),
            "operation.reconcile" => self.handle_operation_reconcile(params),
            "ping" => Ok((
                json!({
                    "kind": "ping",
                    "serverTime": pet_kernel::time::now_rfc3339_millis(),
                    "instanceEpoch": self.server.info.instance_epoch,
                    "nonce": params.get("nonce").cloned().unwrap_or_else(|| json!("ping")),
                }),
                false,
            )),
            "diagnostics.query" => {
                let (queued_frames, queued_bytes) = self.server.queue.snapshot();
                Ok((
                    json!({
                        "kind": "diagnostics",
                        "generatedAt": pet_kernel::time::now_rfc3339_millis(),
                        "counters": {
                            "connections": self.server.live_connections(),
                            "sessions": self.server.session_count(),
                            "subscriptions": self.server.subscription_count(),
                            "queuedFrames": queued_frames,
                            "queuedBytes": queued_bytes,
                            "droppedDiagnostics": self
                                .server
                                .dropped_diagnostics
                                .load(Ordering::SeqCst),
                            "damagedSubscriptions": self
                                .server
                                .damaged_subscriptions
                                .load(Ordering::SeqCst),
                        },
                    }),
                    false,
                ))
            }
            "server.shutdown" => {
                self.server.backend.shutdown();
                self.server.shutdown.notify_waiters();
                Ok((
                    json!({"kind": "shutdown", "accepted": true, "settled": false}),
                    true,
                ))
            }
            "lease.acquire" | "lease.renew" | "lease.release" | "lease.status" => {
                // The remote-lease surface belongs to R2; the methods exist in the
                // directory, so an honest "not implemented in this slice" beats a
                // fabricated result.
                Err(RpcFault::new(
                    RpcCode::MethodNotFound,
                    format!("{method} is not implemented in the R1 harness"),
                )
                .with_data(json!({"implementedIn": "r2"})))
            }
            other => Err(RpcFault::new(
                RpcCode::MethodNotFound,
                format!("unhandled method {other}"),
            )),
        }
    }

    fn handle_hello(&mut self, params: &Value) -> Result<(Value, bool), RpcFault> {
        if self.phase == Phase::Ready {
            return Err(RpcFault::closing(
                RpcCode::HelloAlreadyDone,
                "hello was already answered on this connection",
            ));
        }
        let info = &self.server.info;
        let protocol = params
            .get("protocolVersion")
            .and_then(|value| value.as_str())
            .unwrap_or_default();
        let min = params
            .get("minProtocolVersion")
            .and_then(|value| value.as_str())
            .unwrap_or_default();
        let major = |version: &str| -> Option<u64> {
            version
                .strip_prefix("ipc/")
                .and_then(|rest| rest.parse::<u64>().ok())
        };
        let (Some(client_major), Some(client_min)) = (major(protocol), major(min)) else {
            return Err(RpcFault::closing(
                RpcCode::VersionMismatch,
                "protocolVersion and minProtocolVersion must look like ipc/<major>",
            )
            .with_data(json!({"server": PROTOCOL_VERSION, "min": PROTOCOL_VERSION})));
        };
        if client_min > 1 || client_major < 1 {
            return Err(RpcFault::closing(
                RpcCode::VersionMismatch,
                "no common protocol version",
            )
            .with_data(json!({"client": {"min": min, "version": protocol}, "server": {"min": "ipc/1", "version": "ipc/1"}})));
        }
        if let Some(expect) = params.get("expectInstance") {
            if !expect.is_null() {
                let expected_instance = expect
                    .get("instanceId")
                    .and_then(|value| value.as_str())
                    .unwrap_or_default();
                let expected_epoch = expect
                    .get("instanceEpoch")
                    .and_then(|value| value.as_u64())
                    .unwrap_or(0);
                if expected_instance != info.instance_id {
                    return Err(RpcFault::closing(
                        RpcCode::InstanceMismatch,
                        "this endpoint belongs to another instance",
                    )
                    .with_data(json!({
                        "expected": expected_instance,
                        "actual": info.instance_id,
                    })));
                }
                if expected_epoch != info.instance_epoch {
                    return Err(RpcFault::closing(
                        RpcCode::EpochChanged,
                        "the instance epoch changed; resync from scratch",
                    )
                    .with_data(json!({
                        "expected": expected_epoch,
                        "actual": info.instance_epoch,
                    })));
                }
            }
        }
        let mut accepted = Vec::new();
        let mut rejected = Vec::new();
        if let Some(features) = params.get("features").and_then(|value| value.as_array()) {
            for feature in features {
                let name = feature
                    .get("name")
                    .and_then(|value| value.as_str())
                    .unwrap_or_default();
                let required = feature
                    .get("required")
                    .and_then(|value| value.as_bool())
                    .unwrap_or(false);
                if info.features.iter().any(|known| known == name) {
                    accepted.push(json!(name));
                } else if required {
                    return Err(RpcFault::closing(
                        RpcCode::FeatureUnsupported,
                        format!("required feature {name} is not implemented"),
                    )
                    .with_data(json!({"feature": name})));
                } else {
                    rejected.push(json!({
                        "name": name,
                        "reason": "not implemented in this build",
                        "wasRequired": false,
                    }));
                }
            }
        }
        self.schedule_supported = accepted
            .iter()
            .any(|feature| feature == schedule_host::FEATURE);
        self.plan_revision_supported = accepted.iter().any(|feature| feature == "plan-revision-v1");
        self.phase = Phase::Ready;
        Ok((
            json!({
                "kind": "hello",
                "protocolVersion": PROTOCOL_VERSION,
                "minProtocolVersion": PROTOCOL_VERSION,
                "maxProtocolVersion": PROTOCOL_VERSION,
                "instanceId": info.instance_id,
                "instanceEpoch": info.instance_epoch,
                "profileId": info.profile_id,
                "endpointId": info.endpoint_id,
                "endpointMode": info.endpoint_mode.as_wire(),
                "featuresAccepted": accepted,
                "featuresRejected": rejected,
                "limits": serde_json::to_value(&info.limits).expect("limits serialize"),
                "serverStartedAt": info.server_started_at,
                // Where this instance lives. The pipe name now hashes both the profile id
                // and the normalized store root, so parallel roots no longer share one
                // endpoint; these keys still state the identity the client reached so it
                // can verify that this is the root/workspace it asked for rather than
                // writing into whatever store answered (H0-W75-G5-LEGACY-14). They are
                // identity, not credentials — same rule as `instanceId` (ipc-v1.md H12).
                "storeRoot": info.store_root,
                "workspaceRoot": info.workspace_root,
                "workspaceId": info.workspace_id,
                "backendId": info.backend_id,
                "connectionId": info.connection_id,
                "serverPid": info.server_pid,
            }),
            false,
        ))
    }

    fn handle_submit(&mut self, params: &Value) -> Result<(Value, bool), RpcFault> {
        let identity = parse_identity(params)?;
        let submission = params
            .get("submission")
            .ok_or_else(|| RpcFault::new(RpcCode::InvalidParams, "submission is required"))?;
        let submission_id = submission
            .get("submissionId")
            .and_then(|value| value.as_str())
            .ok_or_else(|| RpcFault::new(RpcCode::InvalidParams, "submission.submissionId"))?;
        let payload = submission
            .get("payload")
            .cloned()
            .ok_or_else(|| RpcFault::new(RpcCode::InvalidParams, "submission.payload"))?;
        if !payload.is_object() {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                "submission.payload must be an object",
            ));
        }
        let client_digest = submission
            .get("payloadDigest")
            .and_then(|value| value.as_str());
        // Admission before the turn exists: a session over the cap must not be
        // accepted, started, and only then refused. Taking the publish gate keeps the
        // check and the subscription registration in `session.attach` on one another's
        // view, so two clients cannot both be admitted into the last slot.
        {
            let gate = self.server.publish_gate.lock().expect("publish gate");
            let admitted = self.admit_session(&identity);
            drop(gate);
            admitted?;
        }
        let backend = Arc::clone(&self.server.backend);
        let outcome = backend.accept(&identity, submission_id, &payload, client_digest)?;
        // The submitting connection becomes an audience for this session's refusals
        // before the turn can ask for anything. Registering after `start_turn` would
        // leave a window in which the turn's first approval is refused with nobody to
        // send the refusal to — the exact silence this audience exists to end.
        self.server.note_turn_origin(&identity, self.lanes.clone());
        // The host accepted `scheduleHost.v1`: bind the host for this turn even when the
        // session has no workspace. The host owns scope enforcement, so an empty identity
        // can propose only global notify reminders; the engine never widens that.
        let schedule_supported = self.schedule_supported;
        let mut bind = |turn: &Identity| {
            let reply = Arc::new(tokio::sync::Notify::new());
            let host =
                schedule_host::ScheduleHost::bind(&self.server, turn, &self.lanes, reply.clone())?;
            self.schedule_submit_reply = Some(reply);
            Some(host)
        };
        let bind_schedule_host =
            schedule_supported.then_some(&mut bind as &mut schedule_host::BindScheduleHost<'_>);
        match outcome {
            AcceptOutcome::New(receipt) => {
                let receipt = backend.start_submitted_turn(
                    &identity,
                    receipt,
                    submission_id,
                    &payload,
                    bind_schedule_host,
                )?;
                self.note_session(&identity);
                Ok((
                    json!({
                        "kind": "submit",
                        "receipt": project_receipt(receipt, self.plan_revision_supported),
                        "duplicateOf": null,
                    }),
                    false,
                ))
            }
            AcceptOutcome::Duplicate(receipt) => {
                // "Duplicate" is a statement about the payload (the dedup key already
                // exists), not about the work: `resultRef` is the only field that says
                // a turn really took this submission (`Store::admit_submission` fills
                // it when the turn's first event lands). A receipt without one is a
                // submission whose earlier attempt was refused between acceptance and
                // `start_turn` — answering `duplicateOf` and doing nothing left it
                // un-runnable for good, because every later resend looked the same.
                // A steering duplicate also asks the backend for its durable receipt state:
                // the admission may be archived while its latest delivery status is deferred
                // or drained, and the stored acceptance row alone does not carry that state.
                let steering_duplicate =
                    payload.get("intentKind").and_then(Value::as_str) == Some("steering");
                if receipt.result_ref.is_none() || steering_duplicate {
                    let freshest = match backend.start_submitted_turn(
                        &identity,
                        receipt.clone(),
                        submission_id,
                        &payload,
                        bind_schedule_host,
                    ) {
                        Ok(receipt) => receipt,
                        // Retain the accepted receipt on a busy branch. Only the backend
                        // may decide whether this submission is already attached there.
                        Err(fault)
                            if fault.code == RpcCode::ProtocolViolation
                                && fault
                                    .data
                                    .as_ref()
                                    .is_some_and(|data| data.get("runningTurnId").is_some()) =>
                        {
                            receipt.clone()
                        }
                        Err(fault) => return Err(fault),
                    };
                    self.note_session(&identity);
                    let answered = json!({
                        "kind": "submit",
                        "receipt": project_receipt(freshest, self.plan_revision_supported),
                        "duplicateOf": receipt.receipt_id
                    });
                    return Ok((answered, false));
                }
                let duplicate_of = receipt.receipt_id.clone();
                Ok((
                    json!({
                        "kind": "submit",
                        "receipt": project_receipt(receipt, self.plan_revision_supported),
                        "duplicateOf": duplicate_of
                    }),
                    false,
                ))
            }
            AcceptOutcome::Conflict {
                dedup_key,
                stored_digest,
                offered_digest,
                receipt,
            } => Err(RpcFault::new(
                RpcCode::InvalidParams,
                "submission_conflict: this dedup key already holds a different payload",
            )
            .with_data(json!({
                "error": "submission_conflict",
                "dedupKey": dedup_key.to_value(),
                "storedDigest": stored_digest,
                "offeredDigest": offered_digest,
                "originalReceiptId": receipt.receipt_id,
            }))),
        }
    }

    fn note_session(&self, identity: &Identity) {
        if let Ok(mut sessions) = self.server.sessions.lock() {
            sessions
                .entry(identity.session_id.clone())
                .or_insert_with(|| identity.branch_id.clone());
        }
    }

    /// Admits one session against the instance-wide `maxSessions` cap (§9.1).
    ///
    /// A session *holds a slot* while the endpoint is serving it: it has at least one
    /// live subscription, or a turn in flight. That set is the account, not the
    /// `sessions` diagnostics registry — that one never shrinks, and capping on it
    /// would refuse the seventeenth session a long-running endpoint is ever asked for,
    /// which is not what "16 sessions" can mean.
    ///
    /// Repeating a session that already holds a slot costs nothing, so a re-attach is
    /// never refused by the cap.
    fn admit_session(&self, identity: &Identity) -> Result<(), RpcFault> {
        let mut live: BTreeSet<String> = BTreeSet::new();
        {
            let subscriptions = self.server.subscriptions.lock().map_err(|_| {
                RpcFault::new(RpcCode::InternalError, "subscription registry poisoned")
            })?;
            for subscription in subscriptions.values() {
                live.insert(subscription.label.session_id.clone());
            }
        }
        if self
            .server
            .backend
            .running_turn(&identity.session_id, &identity.branch_id)
            .is_some()
        {
            live.insert(identity.session_id.clone());
        }
        if live.contains(&identity.session_id) {
            return Ok(());
        }
        if live.len() as u64 >= self.limits.max_sessions {
            return Err(RpcFault::new(
                RpcCode::SessionQuotaExceeded,
                "this endpoint already holds the maximum number of sessions",
            ));
        }
        Ok(())
    }

    fn handle_attach(&mut self, params: &Value) -> Result<(Value, bool), RpcFault> {
        reject_unknown_params(params, &["identity", "cursor", "subscription", "guard"])?;
        let identity = parse_identity(params)?;
        let cursor = params
            .get("cursor")
            .ok_or_else(|| RpcFault::new(RpcCode::InvalidParams, "cursor is required"))?;
        reject_unknown_params(cursor, &["mode", "instanceId", "instanceEpoch", "sequence"])?;
        let mode = required_str(cursor, "mode")?;
        if !matches!(mode.as_str(), "resume" | "from_sequence" | "live_only") {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                format!("cursor.mode is not resume, from_sequence or live_only: {mode}"),
            ));
        }
        let cursor_instance = required_str(cursor, "instanceId")?;
        if !pet_kernel::ids::is_namespaced_id(&cursor_instance) {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                "cursor.instanceId is not a namespaced id",
            ));
        }
        let cursor_epoch = required_u64(cursor, "instanceEpoch")?;
        if cursor_epoch == 0 {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                "cursor.instanceEpoch must be at least 1",
            ));
        }
        let cursor_sequence = required_u64(cursor, "sequence")?;
        let subscription = params
            .get("subscription")
            .ok_or_else(|| RpcFault::new(RpcCode::InvalidParams, "subscription is required"))?;
        reject_unknown_params(subscription, &["wantDisplay", "streams", "wantDiagnostics"])?;
        let want_display = required_bool(subscription, "wantDisplay")?;
        let want_diagnostics = match subscription.get("wantDiagnostics") {
            None => false,
            Some(Value::Bool(value)) => *value,
            Some(other) => {
                return Err(RpcFault::new(
                    RpcCode::InvalidParams,
                    format!("subscription.wantDiagnostics must be a boolean: {other}"),
                ));
            }
        };
        let raw_streams = subscription
            .get("streams")
            .and_then(|value| value.as_array())
            .ok_or_else(|| {
                RpcFault::new(
                    RpcCode::InvalidParams,
                    "subscription.streams must be an array",
                )
            })?;
        if raw_streams.len() > 3 {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                "subscription.streams accepts at most 3 entries",
            ));
        }
        let streams: Vec<String> = raw_streams
            .iter()
            .map(|value| match value.as_str() {
                Some("assistant_text") => Ok("assistant_text".to_string()),
                Some("assistant_reasoning") => Ok("assistant_reasoning".to_string()),
                Some("tool_output") => Ok("tool_output".to_string()),
                Some(other) => Err(RpcFault::new(
                    RpcCode::InvalidParams,
                    format!("subscription.streams contains an unknown stream: {other}"),
                )),
                None => Err(RpcFault::new(
                    RpcCode::InvalidParams,
                    "subscription.streams entries must be strings",
                )),
            })
            .collect::<Result<_, _>>()?;
        if let Some(guard) = params.get("guard") {
            reject_unknown_params(guard, &["replayLimitEvents", "replayLimitBytes"])?;
            for key in ["replayLimitEvents", "replayLimitBytes"] {
                if guard.get(key).is_some() {
                    required_u64(guard, key)?;
                }
            }
        }
        let guard_events = params
            .get("guard")
            .and_then(|guard| guard.get("replayLimitEvents"))
            .and_then(|value| value.as_u64());
        let guard_bytes = params
            .get("guard")
            .and_then(|guard| guard.get("replayLimitBytes"))
            .and_then(|value| value.as_u64());

        if cursor_epoch != 0 && cursor_epoch != self.server.info.instance_epoch {
            return Err(RpcFault::new(
                RpcCode::EpochChanged,
                "the cursor belongs to an earlier instance epoch",
            )
            .with_data(json!({
                "cursorEpoch": cursor_epoch,
                "instanceEpoch": self.server.info.instance_epoch,
            })));
        }
        if !cursor_instance.is_empty() && cursor_instance != self.server.info.instance_id {
            return Err(RpcFault::new(
                RpcCode::InstanceMismatch,
                "the cursor belongs to another instance",
            )
            .with_data(json!({"cursorInstance": cursor_instance})));
        }
        let session = identity.session_id.clone();
        let branch = identity.branch_id.clone();
        let backend = Arc::clone(&self.server.backend);
        let oldest = backend.oldest_available(&session, &branch)?;
        let gate = self.server.publish_gate.lock().expect("publish gate");
        let existing = self.server.subscription_count_for(&session);
        let previous = self
            .lanes
            .labels
            .lock()
            .map_err(|_| RpcFault::new(RpcCode::InternalError, "subscription labels poisoned"))?
            .values()
            .find(|label| {
                label.scope.profile_id == identity.profile_id
                    && label.scope.backend_id == identity.backend_id
                    && label.session_id == session
                    && label.branch_id == branch
            })
            .map(|label| label.subscription_id.clone());
        if existing >= self.limits.max_subscriptions_per_session && previous.is_none() {
            return Err(RpcFault::new(
                RpcCode::SubscriptionQuotaExceeded,
                "this session already has the maximum number of subscriptions",
            ));
        }
        let limit = self
            .limits
            .attach_replay_events
            .min(guard_events.unwrap_or(u64::MAX))
            .min(2_000) as u32;
        let (events, high_watermark, visible_through, history_version) =
            backend.history_snapshot(&identity, cursor_sequence.saturating_add(1), limit)?;
        if mode != "live_only" && cursor_sequence > high_watermark {
            drop(gate);
            return Err(RpcFault::new(
                RpcCode::CursorFromFuture,
                "the cursor is ahead of the published high watermark",
            )
            .with_data(json!({"highWatermark": high_watermark})));
        }
        let from_sequence = match mode.as_str() {
            "live_only" => high_watermark + 1,
            _ => {
                if (cursor_sequence + 1).max(visible_through.saturating_add(1)) < oldest {
                    drop(gate);
                    return Err(RpcFault::new(
                        RpcCode::CursorExpired,
                        "the cursor is older than the retention floor",
                    )
                    .with_data(json!({
                        "oldestAvailableSequence": oldest,
                        // ipc-v1 §8 U1: the refusal carries the policy that produced the
                        // floor, so a client can tell an age window from a cleanup and
                        // can tell the user how much was lost.
                        "retention": {
                            "retentionEvents": self.limits.retention_events,
                            "retentionSeconds": self.limits.retention_seconds,
                            "prunedThroughSequence": oldest.saturating_sub(1),
                        },
                        "resync": "full_required",
                    })));
                }
                (cursor_sequence + 1).max(visible_through.saturating_add(1))
            }
        };
        // Admitted before the subscription exists: the refusal must not leave a
        // subscription behind for a session the endpoint just said it will not serve.
        if let Err(refusal) = self.admit_session(&identity) {
            drop(gate);
            return Err(refusal);
        }
        let mut replay_events = Vec::new();
        let mut replay_bytes = 0u64;
        let mut truncated: Option<Value> = None;
        if from_sequence <= high_watermark {
            for event in events
                .into_iter()
                .filter(|event| event.sequence >= from_sequence && event.sequence <= high_watermark)
            {
                let size = serde_json::to_vec(&event)
                    .map(|bytes| bytes.len() as u64)
                    .unwrap_or(0);
                if replay_bytes + size > self.limits.attach_replay_bytes
                    || guard_bytes.is_some_and(|guard| replay_bytes + size > guard)
                {
                    truncated = Some(json!({
                        "reason": "byte_budget",
                        "continueFromSequence": event.sequence,
                        "oldestAvailableSequence": oldest,
                    }));
                    break;
                }
                replay_bytes += size;
                replay_events.push(event);
            }
            let covered_to = replay_events
                .last()
                .map(|event: &EventEnvelope| event.sequence)
                .unwrap_or(from_sequence.saturating_sub(1));
            if covered_to < high_watermark && truncated.is_none() {
                truncated = Some(json!({
                    "reason": "client_limit",
                    "continueFromSequence": covered_to + 1,
                    "oldestAvailableSequence": oldest,
                }));
            }
        }
        // Unique for the life of the process: the id is an identity, not a slot
        // number. Deriving it from the live count let a detach free a suffix that a
        // live subscription on another connection still held.
        let subscription_id = format!(
            "subscription:{}-{}",
            identity.session_id.replace(':', "-"),
            self.server.next_subscription_seq()
        );
        let label = SubscriptionLabel {
            scope: identity.clone(),
            subscription_id: subscription_id.clone(),
            session_id: session.clone(),
            branch_id: branch.clone(),
            streams: streams.clone(),
            want_display,
            want_diagnostics,
        };
        {
            let mut subscriptions = self.server.subscriptions.lock().map_err(|_| {
                RpcFault::new(RpcCode::InternalError, "subscription registry poisoned")
            })?;
            if subscriptions.contains_key(&subscription_id) {
                // Cannot happen while the id is monotonic; refusing beats replacing a
                // live subscription if that invariant is ever broken.
                return Err(RpcFault::new(
                    RpcCode::InternalError,
                    "subscription id collision; refusing to replace a live subscription",
                ));
            }
            if let Some(previous) = &previous {
                subscriptions.remove(previous);
            }
            subscriptions.insert(
                subscription_id.clone(),
                Subscription {
                    label: label.clone(),
                    replay_through: high_watermark,
                    connection_id: self.lanes.connection_id,
                    lanes: self.lanes.clone(),
                },
            );
        }
        if let Ok(mut labels) = self.lanes.labels.lock() {
            if let Some(previous) = &previous {
                labels.remove(previous);
                self.subscriptions.retain(|id| id != previous);
            }
            labels.insert(subscription_id.clone(), label);
        }
        self.subscriptions.push(subscription_id.clone());
        self.note_session(&identity);
        drop(gate);

        // A question the turn is still waiting on is re-announced to this connection, with
        // the same `questionId` and revision it had: the card the person already saw is the
        // card they get back. This is a convenience over the durable record (the client can
        // also read `question_pending` from the replay), and it is what makes reconnecting
        // feel like coming back rather than like being asked a second time.
        self.server.replay_questions_to(&identity, &self.lanes);

        let replay_from = replay_events
            .first()
            .map(|event| event.sequence)
            .unwrap_or(from_sequence);
        let replay_to = replay_events
            .last()
            .map(|event| event.sequence)
            .unwrap_or(from_sequence.saturating_sub(1));
        for event in &replay_events {
            let params = durable_params(event, &subscription_id, "replay");
            if let Ok(bytes) = encode_frame(
                &notification("event", params),
                self.limits.max_frame_bytes as usize,
            ) {
                // Replay goes through the reliable lane so it cannot be dropped;
                // if it does not fit, the connection fails fast and the client
                // falls back to event.fetch.
                if !self.server.push_reliable(&self.lanes, bytes) {
                    return Err(RpcFault::closing(
                        RpcCode::Backpressure,
                        "the replay does not fit the reliable lane",
                    )
                    .with_data(json!({"reason": "buffer_overflow", "resync": "full_required"})));
                }
            }
        }
        Ok((
            json!({
                "kind": "attach",
                "subscriptionId": subscription_id,
                "instanceId": self.server.info.instance_id,
                "instanceEpoch": self.server.info.instance_epoch,
                "highWatermark": high_watermark,
                "visibleThroughSequence": visible_through,
                "historyVersion": history_version,
                "replay": {
                    "fromSequence": replay_from,
                    "toSequence": replay_to,
                    "events": replay_events
                        .iter()
                        .map(|event| durable_params(event, "", "replay"))
                        .collect::<Vec<_>>(),
                    "truncated": truncated,
                },
                "resumeFrom": high_watermark + 1,
                "displaySnapshot": if want_display {
                    self.server.backend.display_snapshot(&session, &branch)
                } else {
                    None
                },
                "bufferedBytes": replay_bytes,
            }),
            false,
        ))
    }

    /// `detachParams` is `{subscriptionId, reason}` — there is no identity in it,
    /// so the scope is resolved from the subscription record. A subscription may
    /// only be detached by the connection that registered it.
    fn handle_detach(&mut self, params: &Value) -> Result<(Value, bool), RpcFault> {
        let subscription_id = params
            .get("subscriptionId")
            .and_then(|value| value.as_str())
            .ok_or_else(|| RpcFault::new(RpcCode::InvalidParams, "subscriptionId is required"))?;
        if !pet_kernel::is_namespaced_id(subscription_id) {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                "subscriptionId must be a namespaced id",
            ));
        }
        let reason = params
            .get("reason")
            .and_then(|value| value.as_str())
            .unwrap_or_default();
        if !matches!(reason, "client_switch" | "idle" | "error") {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                "reason must be client_switch, idle or error",
            ));
        }
        let mut subscriptions =
            self.server.subscriptions.lock().map_err(|_| {
                RpcFault::new(RpcCode::InternalError, "subscription registry poisoned")
            })?;
        match subscriptions.get(subscription_id) {
            None => Err(RpcFault::new(
                RpcCode::NotAttached,
                "this subscription is not attached to this endpoint",
            )
            .with_data(json!({"subscriptionId": subscription_id}))),
            Some(subscription) if subscription.connection_id != self.lanes.connection_id => {
                Err(RpcFault::new(
                    RpcCode::Unauthorized,
                    "another connection owns this subscription",
                )
                .with_data(json!({"subscriptionId": subscription_id})))
            }
            Some(_) => {
                subscriptions.remove(subscription_id);
                drop(subscriptions);
                if let Ok(mut labels) = self.lanes.labels.lock() {
                    labels.remove(subscription_id);
                }
                self.subscriptions
                    .retain(|existing| existing != subscription_id);
                Ok((
                    json!({
                        "kind": "detach",
                        "subscriptionId": subscription_id,
                        "detached": true,
                    }),
                    false,
                ))
            }
        }
    }

    /// Enumerates branches of one profile+backend. Paging lives here, not in the
    /// backend: the cursor is the last pair of the previous page, so a listing
    /// never repeats an entry even while a turn appends rows.
    fn handle_session_list(&mut self, params: &Value) -> Result<(Value, bool), RpcFault> {
        reject_unknown_params(params, &["scope", "cursor", "limit"])?;
        let (profile_id, backend_id) = parse_session_scope(params, &self.server.info.profile_id)?;
        let limit = match params.get("limit") {
            None | Some(Value::Null) => SESSION_LIST_DEFAULT_LIMIT,
            Some(value) => {
                let limit = value.as_u64().ok_or_else(|| {
                    RpcFault::new(RpcCode::InvalidParams, "limit must be an integer")
                })?;
                if limit < 1 || limit > u64::from(SESSION_LIST_MAX_LIMIT) {
                    return Err(RpcFault::new(
                        RpcCode::InvalidParams,
                        format!("limit must be 1..={SESSION_LIST_MAX_LIMIT}"),
                    )
                    .with_data(json!({"reason": "limit_out_of_range"})));
                }
                limit as u32
            }
        };
        let cursor = match params.get("cursor") {
            None | Some(Value::Null) => None,
            Some(value) => Some(parse_session_cursor(value)?),
        };
        let backend = Arc::clone(&self.server.backend);
        // One row past the page is what answers hasMore without a second query.
        let mut sessions = backend.list_sessions(
            &profile_id,
            &backend_id,
            cursor
                .as_ref()
                .map(|(session, branch)| (session.as_str(), branch.as_str())),
            limit.saturating_add(1),
        )?;
        let has_more = sessions.len() > limit as usize;
        if has_more {
            sessions.truncate(limit as usize);
        }
        let next_cursor = if has_more {
            sessions
                .last()
                .map(|row| format!("{}|{}", row.session_id, row.branch_id))
        } else {
            None
        };
        Ok((
            json!({
                "kind": "sessionList",
                "scope": {"profileId": profile_id, "backendId": backend_id},
                "sessions": sessions,
                "nextCursor": next_cursor,
                "hasMore": has_more,
            }),
            false,
        ))
    }

    /// Reads bytes of a content address that this profile's log already
    /// references. The reference check is what keeps this from being a file read;
    /// the store hashes the bytes before they are returned.
    fn handle_blob_read(&mut self, params: &Value) -> Result<(Value, bool), RpcFault> {
        reject_unknown_params(
            params,
            &["scope", "digest", "offset", "maxBytes", "encoding"],
        )?;
        let profile_id = parse_profile_scope(params, &self.server.info.profile_id)?;
        let digest = params
            .get("digest")
            .and_then(Value::as_str)
            .ok_or_else(|| RpcFault::new(RpcCode::InvalidParams, "digest is required"))?;
        if !pet_kernel::canonical::is_digest(digest) {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                "digest must be sha256:<64 lowercase hex>",
            ));
        }
        let offset = match params.get("offset") {
            None | Some(Value::Null) => 0,
            Some(value) => value
                .as_u64()
                .ok_or_else(|| RpcFault::new(RpcCode::InvalidParams, "offset must be >= 0"))?,
        };
        let max_bytes = match params.get("maxBytes") {
            None | Some(Value::Null) => BLOB_READ_DEFAULT_MAX_BYTES,
            Some(value) => {
                let max_bytes = value.as_u64().ok_or_else(|| {
                    RpcFault::new(RpcCode::InvalidParams, "maxBytes must be an integer")
                })?;
                if !(1..=BLOB_READ_MAX_BYTES).contains(&max_bytes) {
                    return Err(RpcFault::new(
                        RpcCode::InvalidParams,
                        format!("maxBytes must be 1..={BLOB_READ_MAX_BYTES}"),
                    )
                    .with_data(json!({"reason": "max_bytes_out_of_range"})));
                }
                max_bytes
            }
        };
        let encoding = match params.get("encoding") {
            None | Some(Value::Null) => "utf8",
            Some(value) => match value.as_str() {
                Some(name @ ("utf8" | "base64")) => name,
                _ => {
                    return Err(RpcFault::new(
                        RpcCode::InvalidParams,
                        "encoding must be utf8 or base64",
                    ));
                }
            },
        };
        let backend = Arc::clone(&self.server.backend);
        // One call: the reference check and the bytes are one decision, leased
        // against the collector. `None` means the log no longer references the
        // digest — a refusal, not a storage fault.
        let Some(bytes) = backend.read_referenced_blob(&profile_id, digest)? else {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                "no event of this profile references that digest",
            )
            .with_data(json!({"reason": "blob_not_referenced"})));
        };
        let total_bytes = bytes.len() as u64;
        // A read past the end is a legal request (the caller may hold a stale
        // offset after the content shrank), so it answers with an empty, complete
        // chunk instead of an error a client would retry forever.
        let start = offset.min(total_bytes) as usize;
        let mut end = (start as u64 + max_bytes).min(total_bytes) as usize;
        let mut trimmed = false;
        let mut text = Value::Null;
        if encoding == "utf8" {
            if std::str::from_utf8(&bytes).is_err() {
                return Err(RpcFault::new(
                    RpcCode::InvalidParams,
                    "this content is not UTF-8; read it with encoding=base64",
                )
                .with_data(json!({
                    "reason": "blob_not_utf8",
                    "hint": "retry with encoding=base64",
                })));
            }
            if start < bytes.len() && (bytes[start] & 0xC0) == 0x80 {
                return Err(RpcFault::new(
                    RpcCode::InvalidParams,
                    "offset is inside a multi-byte character",
                )
                .with_data(json!({"reason": "offset_not_a_char_boundary"})));
            }
            // Cut back to the previous character boundary: a page of text must not
            // end in half a character, and nextOffset says where to continue so no
            // byte is lost.
            while end > start && end < bytes.len() && (bytes[end] & 0xC0) == 0x80 {
                end -= 1;
                trimmed = true;
            }
            if end == start && start < bytes.len() {
                return Err(RpcFault::new(
                    RpcCode::InvalidParams,
                    "maxBytes is too small to carry one character; ask for at least 4",
                )
                .with_data(json!({"reason": "max_bytes_too_small"})));
            }
            let slice = std::str::from_utf8(&bytes[start..end]).map_err(|error| {
                RpcFault::new(
                    RpcCode::InternalError,
                    format!("verified bytes are not UTF-8: {error}"),
                )
            })?;
            text = Value::String(slice.to_string());
        }
        let base64 = if encoding == "base64" {
            Value::String(base64_encode(&bytes[start..end]))
        } else {
            Value::Null
        };
        let complete = end == bytes.len();
        let next_offset = if complete {
            Value::Null
        } else {
            json!(end as u64)
        };
        let response = json!({
            "kind": "blob",
            "blobId": format!("blob:{digest}"),
            "digest": digest,
            "totalBytes": total_bytes,
            "offset": offset,
            "bytesReturned": (end - start) as u64,
            "complete": complete,
            "nextOffset": next_offset,
            "encoding": encoding,
            "text": text,
            "base64": base64,
            "hashVerified": true,
            "utf8BoundaryTrimmed": trimmed,
        });
        // Serialising here is what proves the answer fits one frame: the request
        // was legal, but a response larger than maxFrameBytes cannot be sent at
        // all, and a client should learn the ceiling instead of a silent drop.
        let encoded = serde_json::to_vec(&response)
            .map_err(|error| RpcFault::new(RpcCode::InternalError, error.to_string()))?;
        let budget = self.limits.max_frame_bytes as usize;
        if encoded.len() + FRAME_ENVELOPE_MARGIN > budget {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                "this read does not fit in one frame; retry with a smaller maxBytes",
            )
            .with_data(json!({
                "reason": "max_bytes_exceeds_frame",
                "requiredBytes": encoded.len() + FRAME_ENVELOPE_MARGIN,
                "maxFrameBytes": budget,
            })));
        }
        Ok((response, false))
    }

    fn handle_fetch(&mut self, params: &Value) -> Result<(Value, bool), RpcFault> {
        let identity = parse_identity(params)?;
        let canonical = params
            .get("canonical")
            .map(|_| required_bool(params, "canonical"))
            .transpose()?
            .unwrap_or(false);
        if (canonical
            && (params.get("fromSequence").is_some() || params.get("toSequence").is_some()))
            || (!canonical && params.get("beforeSequence").is_some())
        {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                "event.fetch coordinate modes must not be mixed",
            ));
        }
        let from = params
            .get("fromSequence")
            .and_then(|value| value.as_u64())
            .unwrap_or(1);
        let limit = params
            .get("limitEvents")
            .and_then(|value| value.as_u64())
            .unwrap_or(100)
            .min(1000) as u32;
        let instance = params.get("instance").cloned().unwrap_or(Value::Null);
        if let Some(epoch) = instance
            .get("instanceEpoch")
            .and_then(|value| value.as_u64())
        {
            if epoch != self.server.info.instance_epoch {
                return Err(RpcFault::new(
                    RpcCode::EpochChanged,
                    "the fetch instance epoch is not the current one",
                ));
            }
        }
        let backend = Arc::clone(&self.server.backend);
        if canonical {
            let before = params
                .get("beforeSequence")
                .map(|_| required_u64(params, "beforeSequence"))
                .transpose()?;
            if limit == 0 || before == Some(0) {
                return Err(RpcFault::new(
                    RpcCode::InvalidParams,
                    "canonical fetch needs a positive limit and cursor",
                ));
            }
            let (events, mut more, visible_through, history_version) =
                backend.current_history_page(&identity, before, limit)?;
            let mut rows = Vec::new();
            let mut remaining =
                (self.limits.max_frame_bytes as usize).saturating_sub(FRAME_ENVELOPE_MARGIN);
            let mut cursor = None;
            for event in events.iter().rev() {
                let row = durable_params(event, "", "replay");
                let size = serde_json::to_vec(&row)
                    .map_err(|error| RpcFault::new(RpcCode::InternalError, error.to_string()))?
                    .len()
                    + 1;
                if size > remaining {
                    if rows.is_empty() {
                        return Err(RpcFault::new(
                            RpcCode::InvalidParams,
                            "canonical history event exceeds frame limit",
                        ));
                    }
                    more = true;
                    break;
                }
                remaining -= size;
                cursor = Some(event.sequence);
                rows.push(row);
            }
            rows.reverse();
            return Ok((
                json!({"kind": "canonicalHistory", "events": rows,
                "nextBeforeSequence": cursor.filter(|_| more),
                "visibleThroughSequence": visible_through, "historyVersion": history_version}),
                false,
            ));
        }
        let (events, high_watermark, visible_through, history_version) =
            backend.history_snapshot(&identity, from, limit)?;
        let mut rows = Vec::new();
        let mut remaining =
            (self.limits.max_frame_bytes as usize).saturating_sub(FRAME_ENVELOPE_MARGIN);
        let mut next_sequence = from;
        let mut truncated = false;
        for event in &events {
            let row = durable_params(event, "", "replay");
            let size = serde_json::to_vec(&row)
                .map_err(|error| RpcFault::new(RpcCode::InternalError, error.to_string()))?
                .len()
                + 1;
            if size > remaining {
                if rows.is_empty() {
                    return Err(RpcFault::new(
                        RpcCode::InvalidParams,
                        "history event exceeds frame limit",
                    ));
                }
                truncated = true;
                break;
            }
            remaining -= size;
            next_sequence = event.sequence + 1;
            rows.push(row);
        }
        let exhausted = !truncated && events.len() < limit as usize;
        Ok((
            json!({
                "kind": "fetch",
                "events": rows,
                "nextSequence": next_sequence,
                "highWatermark": high_watermark,
                "visibleThroughSequence": visible_through,
                "historyVersion": history_version,
                "exhausted": exhausted,
            }),
            false,
        ))
    }

    /// `usage.query`: one turn's per-request ledger, read-only and bounded.
    ///
    /// Authorisation is the identity the client already sent for every other method:
    /// the answer is scoped to `(sessionId, branchId)` from *this* identity, and a
    /// `turnId` that names a turn of another branch or session is refused rather than
    /// silently answered with that other turn's rows. The rows themselves come from the
    /// backend's own ledger — the same rows the turn's `turn_terminal` carries — so this
    /// method can never disagree with what the turn actually spent.
    ///
    /// Two honest failures instead of a plausible empty answer:
    /// * a turn that has no terminal yet (still running) has no ledger;
    /// * a turn whose terminal aged out under the retention window is gone, and the
    ///   refusal says so with the floor the client can resync from.
    fn handle_usage(&mut self, params: &Value) -> Result<(Value, bool), RpcFault> {
        let identity = parse_identity(params)?;
        let turn_id = params
            .get("turnId")
            .and_then(|value| value.as_str())
            .map(str::to_string);
        let limit = params
            .get("limitRows")
            .and_then(|value| value.as_u64())
            .unwrap_or(u64::from(USAGE_QUERY_DEFAULT_ROWS))
            .clamp(1, u64::from(USAGE_QUERY_MAX_ROWS)) as u32;
        let backend = Arc::clone(&self.server.backend);
        let usage = backend.turn_usage(
            &identity.session_id,
            &identity.branch_id,
            turn_id.as_deref(),
            limit,
        )?;
        let Some(usage) = usage else {
            // Distinguish "not finished" from "aged out": a client that resyncs on a
            // running turn would throw away a projection it still needs.
            let running = backend.running_turn(&identity.session_id, &identity.branch_id);
            let oldest = backend.oldest_available(&identity.session_id, &identity.branch_id)?;
            let mut data = json!({
                "oldestAvailableSequence": oldest,
                "resync": "none",
            });
            if let Some(turn) = running {
                data["runningTurnId"] = json!(turn);
            }
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                "this turn has no usage ledger: it has not reached a terminal, or its record was pruned",
            )
            .with_data(data));
        };
        Ok((
            json!({
                "kind": "usage",
                "turnId": usage.turn_id,
                "requests": usage.requests,
                "usageComplete": usage.usage_complete,
                "missingRequestIds": usage.missing_request_ids,
                "truncated": usage.truncated,
            }),
            false,
        ))
    }

    fn handle_config_schema(&mut self) -> Result<(Value, bool), RpcFault> {
        let port = self.config_port()?;
        let mut schema = port.schema()?;
        schema["kind"] = json!("config.schema");
        Ok((schema, false))
    }

    fn handle_config_get(&mut self, params: &Value) -> Result<(Value, bool), RpcFault> {
        let namespace = required_str(params, "namespace")?;
        let port = self.config_port()?;
        let document = port.get(&namespace)?;
        Ok((
            match document {
                Some(document) => json!({
                    "kind": "config.get",
                    "namespace": namespace,
                    "revision": document.get("revision").cloned().unwrap_or(json!(0)),
                    "document": document.get("document").cloned().unwrap_or(Value::Null),
                    "updatedAt": document.get("updatedAt").cloned().unwrap_or(Value::Null),
                    "present": true,
                }),
                // A namespace nobody has saved yet is absent, not empty: a panel that
                // gets `{}` back cannot tell "never configured" from "configured blank".
                None => json!({
                    "kind": "config.get",
                    "namespace": namespace,
                    "revision": 0,
                    "document": Value::Null,
                    "present": false,
                }),
            },
            false,
        ))
    }

    fn handle_config_validate(&mut self, params: &Value) -> Result<(Value, bool), RpcFault> {
        let namespace = required_str(params, "namespace")?;
        let document = params
            .get("document")
            .cloned()
            .ok_or_else(|| RpcFault::new(RpcCode::InvalidParams, "document is required"))?;
        let port = self.config_port()?;
        let mut reply = port.validate(&namespace, &document)?;
        reply["kind"] = json!("config.validate");
        Ok((reply, false))
    }

    fn handle_config_patch(&mut self, params: &Value) -> Result<(Value, bool), RpcFault> {
        for key in ["namespace", "patch", "mutationId"] {
            if params.get(key).is_none() {
                return Err(RpcFault::new(
                    RpcCode::InvalidParams,
                    format!("{key} is required"),
                ));
            }
        }
        if let Some(expected) = params.get("expectedRevision") {
            if !expected.is_null() && expected.as_u64().is_none() {
                return Err(RpcFault::new(
                    RpcCode::InvalidParams,
                    "expectedRevision is a whole number or null",
                ));
            }
        }
        let port = self.config_port()?;
        Ok((port.patch(params)?, false))
    }

    fn handle_runtime_describe(&mut self, params: &Value) -> Result<(Value, bool), RpcFault> {
        let session_id = params
            .get("sessionId")
            .and_then(|value| value.as_str())
            .map(str::to_string);
        let port = self.config_port()?;
        let mut snapshot = port.describe(session_id.as_deref())?;
        snapshot["kind"] = json!("runtime.describe");
        Ok((snapshot, false))
    }

    /// One `memory.*` call, or the honest reason there is no memory port.
    ///
    /// The five methods are in the directory even for a backend that does not own
    /// memory, so a client never has to guess from `method_not_found` that the protocol
    /// predates memory. What it must never get is an empty *result*: "no memory" and
    /// "cannot read memory" are different facts.
    fn handle_memory<F>(&mut self, call: F) -> Result<(Value, bool), RpcFault>
    where
        F: FnOnce(&dyn MemoryPort) -> Result<Value, RpcFault>,
    {
        let port = self.memory_port()?;
        Ok((call(port.as_ref())?, false))
    }

    /// One `goal.*` call, or the honest reason there is no goal port.
    fn handle_goal<F>(&mut self, call: F) -> Result<(Value, bool), RpcFault>
    where
        F: FnOnce(&dyn GoalPort) -> Result<Value, RpcFault>,
    {
        let port = self.goal_port()?;
        Ok((call(port.as_ref())?, false))
    }

    fn goal_port(&self) -> Result<Arc<dyn GoalPort>, RpcFault> {
        self.server.backend.goal_port().ok_or_else(|| {
            RpcFault::new(RpcCode::MethodNotFound, "this backend does not serve goals")
                .with_data(json!({"implementedIn": "pet-harness"}))
        })
    }

    fn handle_task<F>(&mut self, call: F) -> Result<(Value, bool), RpcFault>
    where
        F: FnOnce(&dyn TaskPort) -> Result<Value, RpcFault>,
    {
        let port = self.task_port()?;
        Ok((call(port.as_ref())?, false))
    }

    fn task_port(&self) -> Result<Arc<dyn TaskPort>, RpcFault> {
        self.server.backend.task_port().ok_or_else(|| {
            RpcFault::new(
                RpcCode::MethodNotFound,
                "this backend does not serve child tasks",
            )
            .with_data(json!({"implementedIn": "pet-harness"}))
        })
    }

    fn background_port(&self) -> Result<Arc<dyn BackgroundPort>, RpcFault> {
        self.server.backend.background_port().ok_or_else(|| {
            RpcFault::new(
                RpcCode::MethodNotFound,
                "this backend does not serve background services",
            )
            .with_data(json!({"implementedIn": "pet-harness"}))
        })
    }

    fn memory_port(&self) -> Result<Arc<dyn MemoryPort>, RpcFault> {
        self.server.backend.memory_port().ok_or_else(|| {
            RpcFault::new(
                RpcCode::MethodNotFound,
                "this backend does not serve memory",
            )
            .with_data(json!({"implementedIn": "pet-harness"}))
        })
    }

    /// The configuration port, or the honest reason there is none.
    ///
    /// The methods are in the directory even for a backend that does not serve
    /// configuration, so a client never has to guess from a `method_not_found` that
    /// the protocol predates settings.
    fn config_port(&self) -> Result<Arc<dyn ConfigPort>, RpcFault> {
        self.server.backend.config_port().ok_or_else(|| {
            RpcFault::new(
                RpcCode::MethodNotFound,
                "this backend does not serve configuration",
            )
            .with_data(json!({"implementedIn": "pet-harness"}))
        })
    }

    fn handle_side_question_cancel(&mut self, params: &Value) -> Result<(Value, bool), RpcFault> {
        if !params.is_object() {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                "session.sideQuestionCancel params must be an object",
            ));
        }
        reject_unknown_params(params, &["sessionId", "sideQuestionId", "branchId"])?;
        let session_id = params
            .get("sessionId")
            .and_then(Value::as_str)
            .filter(|value| pet_kernel::is_namespaced_id(value))
            .ok_or_else(|| {
                RpcFault::new(
                    RpcCode::InvalidParams,
                    "session.sideQuestionCancel requires a namespaced sessionId",
                )
                .with_data(json!({"reason": "invalid_session_id"}))
            })?;
        let side_question_id = params
            .get("sideQuestionId")
            .and_then(Value::as_str)
            .filter(|value| pet_kernel::is_namespaced_id(value))
            .ok_or_else(|| {
                RpcFault::new(
                    RpcCode::InvalidParams,
                    "session.sideQuestionCancel requires a namespaced sideQuestionId",
                )
                .with_data(json!({"reason": "invalid_side_question_id"}))
            })?;
        let branch_id = match params.get("branchId") {
            None => None,
            Some(Value::String(value)) if pet_kernel::is_namespaced_id(value) => {
                Some(value.as_str())
            }
            Some(_) => {
                return Err(RpcFault::new(
                    RpcCode::InvalidParams,
                    "session.sideQuestionCancel branchId must be a namespaced id",
                )
                .with_data(json!({"reason": "invalid_branch_id"})));
            }
        };
        let result =
            self.server
                .backend
                .side_question_cancel(session_id, side_question_id, branch_id)?;
        Ok((result, false))
    }

    fn handle_cancel(&mut self, params: &Value) -> Result<(Value, bool), RpcFault> {
        let identity = parse_identity(params)?;
        let reason = params
            .get("reason")
            .and_then(|value| value.as_str())
            .unwrap_or("user_stop");
        // A stop may name the turn it means (`identity.turnId`). The comparison is the
        // **backend's**, inside the same critical section that takes the running turn
        // (D4.5-A2): checking `runningTurn` here first and cancelling afterwards is two
        // lock acquisitions, and a turn inserted between them receives a stop meant for
        // its predecessor.
        let outcome = self
            .server
            .backend
            .cancel(&identity, identity.turn_id.as_deref(), reason)?;
        Ok((
            json!({
                "kind": "cancel",
                "turnId": outcome.turn_id,
                "cancelRequested": true,
                "ackSequence": outcome.ack_sequence.max(1),
                // The ack never claims the execution stopped: that is reported by
                // the terminal record, after the tool has been reaped.
                "quiescent": false,
            }),
            false,
        ))
    }

    /// Takes one user message back.
    ///
    /// The identity check is the protocol layer's, because it is about the **request** and not
    /// about the world: a recall that names no turn cannot be ownership-checked, so it is
    /// refused before any stop or fork happens (`-32602`, `data.reason=identity_turn_missing`).
    /// Which branch the anchor lives on, and whether the cut is still in the log, are the
    /// backend's facts and travel in the result.
    async fn handle_recall(&mut self, params: &Value) -> Result<(Value, bool), RpcFault> {
        let identity = parse_identity(params)?;
        if identity.turn_id.as_deref().unwrap_or_default().is_empty() {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                "turn.recall requires identity.turnId: a recall that names no turn cannot be \
                 ownership-checked",
            )
            .with_data(json!({"reason": "identity_turn_missing"})));
        }
        let anchor = params
            .get("anchorEventId")
            .and_then(Value::as_str)
            .unwrap_or_default()
            .to_string();
        if anchor.is_empty() {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                "turn.recall requires anchorEventId: the cut is defined by the user record it \
                 sits in front of",
            )
            .with_data(json!({"reason": "anchor_missing"})));
        }
        let data = self.server.backend.recall(&identity, &anchor).await?;
        if let Some(sequence) = data
            .declaration_sequence
            .filter(|_| data.status == "forked")
        {
            let revision = self
                .server
                .backend
                .recall_history_version(&identity, sequence)?;
            let _gate = self.server.publish_gate.lock().expect("publish gate");
            self.server.notify_history_boundary_locked(&identity, "recall",
                &json!({(identity.branch_id.clone()): {"visibleThroughSequence":sequence,"historyVersion":revision}}));
        }
        let mut value = serde_json::to_value(&data)
            .map_err(|error| RpcFault::new(RpcCode::InternalError, error.to_string()))?;
        value["kind"] = json!("recall");
        Ok((value, false))
    }

    async fn handle_approval_respond(&mut self, params: &Value) -> Result<(Value, bool), RpcFault> {
        let identity = parse_identity(params)?;
        let request_id = params
            .get("requestId")
            .and_then(|value| value.as_str())
            .ok_or_else(|| RpcFault::new(RpcCode::InvalidParams, "requestId is required"))?;
        let decision = params
            .get("decision")
            .and_then(|value| value.as_str())
            .ok_or_else(|| RpcFault::new(RpcCode::InvalidParams, "decision is required"))?;
        if decision != "allow" && decision != "deny" {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                "decision must be allow or deny",
            ));
        }
        let approval_revision = params
            .get("approvalRevision")
            .and_then(|value| value.as_u64())
            .unwrap_or(1);
        let target_digest = params
            .get("targetDigest")
            .and_then(|value| value.as_str())
            .unwrap_or_default()
            .to_string();
        let mut pending = self
            .server
            .pending_approvals
            .lock()
            .map_err(|_| RpcFault::new(RpcCode::InternalError, "approval registry poisoned"))?;
        let Some(entry) = pending.get(request_id) else {
            return Err(RpcFault::new(
                RpcCode::ApprovalAlreadyResolved,
                "this approval is not pending",
            ));
        };
        // The pending entry is the authority on *which* approval this is: session,
        // branch, turn and operation. A response that names another scope is refused
        // **without** consuming the entry — a stale card must not be able to cancel
        // the approval the live turn is waiting for (D4.5-A2). The `requestId` alone is
        // not an authorisation: ids are stable across the 120 s pending window.
        if let Some(fault) = approval_scope_fault(&entry.request, &identity) {
            return Err(fault);
        }
        if !entry.delivered_to.contains(&self.lanes.connection_id)
            || entry
                .request
                .delegation
                .as_ref()
                .is_some_and(|value| !value.valid())
        {
            return Err(RpcFault::new(
                RpcCode::NotAttached,
                "approval responder connection or parent delegation is not active",
            ));
        }
        let Some(entry) = pending.remove(request_id) else {
            return Err(RpcFault::new(
                RpcCode::ApprovalAlreadyResolved,
                "this approval is not pending",
            ));
        };
        let requested_at = entry.request.expires_at.clone();
        let now = pet_kernel::time::now_rfc3339_millis();
        let expired = pet_kernel::time::parse_rfc3339_millis(&requested_at)
            .zip(pet_kernel::time::parse_rfc3339_millis(&now))
            .map(|(expires, now)| now >= expires)
            .unwrap_or(false);
        let decision_kind = if expired {
            ApprovalFanoutDecision::Expired
        } else if target_digest != entry.request.target_digest {
            // A response for a different target is not an authorisation for this
            // one; it is denied rather than silently matched.
            ApprovalFanoutDecision::Deny
        } else if approval_revision < entry.request.approval_revision {
            ApprovalFanoutDecision::Deny
        } else if decision == "allow" {
            ApprovalFanoutDecision::Allow
        } else {
            ApprovalFanoutDecision::Deny
        };
        let _ = entry.reply.send(ApprovalFanoutReply {
            reason: None,
            responder_connection_id: Some(self.lanes.connection_id),
            decision: decision_kind,
            responded_at: now.clone(),
        });
        drop(pending);
        let _ = identity;
        let mut outcome = ApprovalOutcome {
            request_id: request_id.to_string(),
            resolved: true,
            late: expired,
            turn_ended: false,
            audit_only: false,
        };
        if expired {
            outcome.resolved = false;
            outcome.late = true;
            outcome.audit_only = true;
        }
        let mut payload = serde_json::to_value(&outcome).expect("approval outcome serializes");
        // The wire result carries its kind, like every other result in the
        // directory (R6: the kind must match the method).
        payload["kind"] = json!("approval");
        Ok((payload, false))
    }

    /// The answer a person gave to the model's question.
    ///
    /// The scope rule is the one `approval.respond` already follows, for the same reason: the
    /// pending entry — not the request — is the authority on *which* question this is, and a
    /// response that names another session, branch, turn or call is refused **without
    /// consuming** the entry, so a stale card in another window cannot answer the question a
    /// live turn is waiting for. `questionId` alone is not an authorization either: ids are
    /// stable for the whole pending window, which is exactly how long a wrong window could
    /// keep one.
    ///
    /// `questionRevision` is a compare-and-swap on the card: an answer that names a revision
    /// which is not the pending one is not an answer to this card, and it is refused with the
    /// current revision in `data` rather than accepted.
    ///
    /// A refusal is a refusal: nothing is written, and the person's text is never stored
    /// anywhere it could be read later as if it had been the answer.
    fn handle_question_respond(&mut self, params: &Value) -> Result<(Value, bool), RpcFault> {
        let identity = parse_identity(params)?;
        let question_id = params
            .get("questionId")
            .and_then(|value| value.as_str())
            .ok_or_else(|| RpcFault::new(RpcCode::InvalidParams, "questionId is required"))?;
        let answer = params
            .get("answer")
            .and_then(|value| value.as_str())
            .ok_or_else(|| RpcFault::new(RpcCode::InvalidParams, "answer is required"))?;
        if answer.chars().count() > QUESTION_ANSWER_MAX_CHARS {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                format!("answer must be at most {QUESTION_ANSWER_MAX_CHARS} characters"),
            )
            .with_data(json!({"reason": "answer_too_long"})));
        }
        let revision = params
            .get("questionRevision")
            .and_then(|value| value.as_u64())
            .ok_or_else(|| {
                RpcFault::new(
                    RpcCode::InvalidParams,
                    "questionRevision is required: it says which card this answer belongs to",
                )
            })?;
        let mut pending = self
            .server
            .pending_questions
            .lock()
            .map_err(|_| RpcFault::new(RpcCode::InternalError, "question registry poisoned"))?;
        let Some(entry) = pending.get(question_id) else {
            return Err(RpcFault::new(
                RpcCode::ApprovalAlreadyResolved,
                "this question is not pending: it was answered, the turn ended, or the answer \
                 arrived after the timeout",
            )
            .with_data(json!({"reason": "question_not_pending"})));
        };
        if !entry.delivered_to.contains(&self.lanes.connection_id) {
            return Err(RpcFault::new(
                RpcCode::NotAttached,
                "this connection was not sent the question",
            ));
        }
        if let Some(fault) = question_scope_fault(&entry.request, &identity) {
            return Err(fault);
        }
        if revision != entry.request.question_revision {
            return Err(RpcFault::new(
                RpcCode::ProtocolViolation,
                "this answer names another revision of the question",
            )
            .with_data(json!({
                "reason": "stale_question_revision",
                "currentRevision": entry.request.question_revision,
            })));
        }
        let Some(entry) = pending.remove(question_id) else {
            return Err(RpcFault::new(
                RpcCode::ApprovalAlreadyResolved,
                "this question is not pending",
            ));
        };
        drop(pending);
        let answered_at = pet_kernel::time::now_rfc3339_millis();
        let expired = pet_kernel::time::parse_rfc3339_millis(&entry.request.expires_at)
            .zip(pet_kernel::time::parse_rfc3339_millis(&answered_at))
            .map(|(expires, now)| now >= expires)
            .unwrap_or(false);
        let reply = if expired {
            QuestionFanoutReply {
                status: QuestionFanoutStatus::Expired,
                text: None,
                answered_at: answered_at.clone(),
                reason: Some("the answer arrived after the question expired".to_string()),
            }
        } else {
            QuestionFanoutReply {
                status: QuestionFanoutStatus::Answered,
                text: Some(answer.to_string()),
                answered_at: answered_at.clone(),
                reason: None,
            }
        };
        let resolved = reply.status == QuestionFanoutStatus::Answered;
        let _ = entry.reply.send(reply);
        Ok((
            json!({
                "kind": "question",
                "questionId": question_id,
                "questionRevision": entry.request.question_revision,
                "resolved": resolved,
                "late": !resolved,
                "answeredAt": answered_at,
            }),
            false,
        ))
    }

    /// D4.5-A1: the one write entry a person's confirmation goes through.
    ///
    /// The wire shape is closed here (vocabulary, bounds, required identity
    /// dimensions); whether the operation belongs to that turn, is still unknown and
    /// has not already been closed the same way is the backend's answer. Refusals are
    /// typed so a caller can tell "wrong scope" from "nothing to close":
    ///
    /// * `-32042 not_attached` — the identity does not name this operation's
    ///   turn/branch/session (an old card cannot unfreeze a newer turn);
    /// * `-32002 protocol_violation` — the operation is not in a state a person may
    ///   close (`data.reason` says which), or it was already closed with a different
    ///   attestation;
    /// * `-32602 invalid_params` — the attestation itself is not a person's
    ///   (`data.reason="attestation_required"`), the owner is a machine, the resolved
    ///   state is outside the closed vocabulary, or there is no note and no evidence.
    fn handle_operation_reconcile(&mut self, params: &Value) -> Result<(Value, bool), RpcFault> {
        let identity = parse_identity(params)?;
        if identity.turn_id.is_none() {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                "identity.turnId is required: a manual reconcile closes one turn's operation",
            )
            .with_data(json!({"reason": "turn_required"})));
        }
        let operation_id = identity.operation_id.clone().unwrap_or_default();
        if operation_id.trim().is_empty() {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                "identity.operationId is required: a manual reconcile closes one operation",
            )
            .with_data(json!({"reason": "operation_required"})));
        }
        let resolved_state = match params
            .get("resolvedState")
            .and_then(|value| value.as_str())
            .unwrap_or_default()
        {
            "committed" => pet_kernel::event::ResolvedState::Committed,
            "not_executed" => pet_kernel::event::ResolvedState::NotExecuted,
            "unknown" => pet_kernel::event::ResolvedState::Unknown,
            other => {
                return Err(RpcFault::new(
                    RpcCode::InvalidParams,
                    format!("resolvedState {other:?} is not committed|not_executed|unknown"),
                )
                .with_data(json!({"reason": "resolved_state_invalid"})));
            }
        };
        // A machine cannot attest for a person, and this entry exists only for the
        // person: both halves are constants of the method, not options.
        let attestation = match params.get("attestation").and_then(|value| value.as_str()) {
            Some("user_attested") => pet_kernel::event::Attestation::UserAttested,
            _ => {
                return Err(RpcFault::new(
                    RpcCode::InvalidParams,
                    "attestation=user_attested is required: only the user can confirm this",
                )
                .with_data(json!({"reason": "attestation_required"})));
            }
        };
        let reconcile_owner = match params
            .get("reconcileOwner")
            .and_then(|value| value.as_str())
        {
            Some("user") => pet_kernel::event::ReconcileOwner::User,
            Some(other) => {
                return Err(RpcFault::new(
                    RpcCode::InvalidParams,
                    format!("reconcileOwner {other:?} may not attest; this entry is the user's"),
                )
                .with_data(json!({"reason": "reconcile_owner_not_user"})));
            }
            None => {
                return Err(RpcFault::new(
                    RpcCode::InvalidParams,
                    "reconcileOwner=user is required",
                )
                .with_data(json!({"reason": "reconcile_owner_required"})));
            }
        };
        let note = params
            .get("note")
            .and_then(|value| value.as_str())
            .map(str::trim)
            .filter(|text| !text.is_empty())
            .map(str::to_string);
        let evidence_ref = params
            .get("evidenceRef")
            .and_then(|value| value.as_str())
            .map(str::trim)
            .filter(|text| !text.is_empty())
            .map(str::to_string);
        if note.as_ref().map(|text| text.chars().count()).unwrap_or(0) > 1024
            || evidence_ref
                .as_ref()
                .map(|text| text.chars().count())
                .unwrap_or(0)
                > 512
        {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                "note/evidenceRef exceed the record bound (1024/512 characters)",
            ));
        }
        if note.is_none() && evidence_ref.is_none() {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                "a manual reconcile must say what was checked (note or evidenceRef)",
            )
            .with_data(json!({"reason": "evidence_required"})));
        }
        let request = pet_loop::ReconcileRequest {
            identity: identity.clone(),
            operation_id,
            resolved_state,
            note,
            evidence_ref,
            reconcile_owner,
            attestation,
        };
        let reply = self.server.backend.reconcile_operation(&request)?;
        let outcome = reply.outcome;
        Ok((
            json!({
                "kind": "reconcile",
                "turnId": outcome.turn_id,
                "operationId": outcome.operation_id,
                "resolvedState": outcome.resolved_state,
                "reconcileOwner": outcome.reconcile_owner,
                "attestation": outcome.attestation,
                "eventId": outcome.event_id,
                "sequence": outcome.sequence,
                "alreadyRecorded": outcome.already_recorded,
                // What still owes a person, and whether this call handed the branch
                // back. Both are facts about the record, not about intent.
                "remainingUnknown": outcome.remaining_unknown,
                "unfrozen": outcome.remaining_unknown.is_empty(),
                "claimReleased": reply.claim_released,
            }),
            false,
        ))
    }
}

/// Page size defaults and ceilings for `session.list`. The ceiling is part of the
/// contract (P2): a listing must never be able to produce a response larger than
/// one frame.
const SESSION_LIST_DEFAULT_LIMIT: u32 = 50;
const SESSION_LIST_MAX_LIMIT: u32 = 200;

/// Row defaults and ceilings for `usage.query`. The default stays 64 for existing
/// clients; the ceiling lets a client read a long turn's whole ledger (up to the
/// contract's 4096 rows) while still bounding one reply.
const USAGE_QUERY_DEFAULT_ROWS: u32 = 64;
const USAGE_QUERY_MAX_ROWS: u32 = 4096;

/// Bounds for one `blob.read` body. `BLOB_READ_MAX_BYTES` matches the schema and
/// the default matches what a chat view needs for one screen of text.
const BLOB_READ_DEFAULT_MAX_BYTES: u64 = 262_144;
const BLOB_READ_MAX_BYTES: u64 = 1_048_576;

/// Room reserved in a frame for the JSON-RPC envelope around a result: the id, the
/// `jsonrpc` field and the key names. It only has to be an upper bound, so it is
/// deliberately generous rather than computed.
const FRAME_ENVELOPE_MARGIN: usize = 512;

/// The scope a listing or a content read may touch: the profile this endpoint
/// serves. Asking for another profile is refused with `-32041` rather than
/// answered with an empty page, because "empty" would claim that profile has no
/// history.
fn parse_profile_scope(params: &Value, served_profile: &str) -> Result<String, RpcFault> {
    let scope = params
        .get("scope")
        .and_then(Value::as_object)
        .ok_or_else(|| RpcFault::new(RpcCode::InvalidParams, "scope is required"))?;
    if let Some(extra) = scope
        .keys()
        .find(|key| !matches!(key.as_str(), "profileId" | "backendId"))
    {
        return Err(RpcFault::new(
            RpcCode::InvalidParams,
            format!("scope has no field {extra:?}"),
        ));
    }
    let profile_id = scope
        .get("profileId")
        .and_then(Value::as_str)
        .ok_or_else(|| RpcFault::new(RpcCode::InvalidParams, "scope.profileId is required"))?;
    if !pet_kernel::is_namespaced_id(profile_id) {
        return Err(RpcFault::new(
            RpcCode::InvalidParams,
            "scope.profileId must be a namespaced id",
        ));
    }
    if profile_id != served_profile {
        return Err(RpcFault::new(
            RpcCode::Unauthorized,
            "this endpoint serves a different profile",
        )
        .with_data(json!({"reason": "profile_scope_denied"})));
    }
    Ok(profile_id.to_string())
}

fn parse_session_scope(params: &Value, served_profile: &str) -> Result<(String, String), RpcFault> {
    let profile_id = parse_profile_scope(params, served_profile)?;
    let backend_id = params["scope"]
        .get("backendId")
        .and_then(Value::as_str)
        .ok_or_else(|| RpcFault::new(RpcCode::InvalidParams, "scope.backendId is required"))?;
    if !pet_kernel::is_namespaced_id(backend_id) {
        return Err(RpcFault::new(
            RpcCode::InvalidParams,
            "scope.backendId must be a namespaced id",
        ));
    }
    Ok((profile_id, backend_id.to_string()))
}

/// `sessionId|branchId` of the last entry the previous page returned. Both parts
/// must be namespaced ids, and a namespaced id never contains `|`, so the split is
/// unambiguous. A forged cursor can only move the window inside the caller's own
/// scope, never widen it.
fn parse_session_cursor(value: &Value) -> Result<(String, String), RpcFault> {
    let text = value.as_str().ok_or_else(|| {
        RpcFault::new(RpcCode::InvalidParams, "cursor must be a string")
            .with_data(json!({"reason": "bad_cursor"}))
    })?;
    let mut parts = text.split('|');
    let (Some(session_id), Some(branch_id), None) = (parts.next(), parts.next(), parts.next())
    else {
        return Err(
            RpcFault::new(RpcCode::InvalidParams, "cursor must be sessionId|branchId")
                .with_data(json!({"reason": "bad_cursor"})),
        );
    };
    if !pet_kernel::is_namespaced_id(session_id) || !pet_kernel::is_namespaced_id(branch_id) {
        return Err(RpcFault::new(
            RpcCode::InvalidParams,
            "cursor must be sessionId|branchId with both namespaced",
        )
        .with_data(json!({"reason": "bad_cursor"})));
    }
    Ok((session_id.to_string(), branch_id.to_string()))
}

struct ParsedSideQuestionRequest<'a> {
    session_id: &'a str,
    branch_id: Option<&'a str>,
    side_question_id: Option<&'a str>,
    question: &'a str,
    resume: bool,
}

struct ParsedCompactRequest<'a> {
    session_id: &'a str,
    branch_id: Option<&'a str>,
}

/// Parses and validates one `session.compact` params object without touching the
/// backend, so the connection can enforce its own concurrency bound before spawning.
fn parse_compact_request(params: &Value) -> Result<ParsedCompactRequest<'_>, RpcFault> {
    if !params.is_object() {
        return Err(RpcFault::new(
            RpcCode::InvalidParams,
            "session.compact params must be an object",
        ));
    }
    reject_unknown_params(params, &["sessionId", "branchId"])?;
    let session_id = params
        .get("sessionId")
        .and_then(Value::as_str)
        .filter(|value| pet_kernel::is_namespaced_id(value))
        .ok_or_else(|| {
            RpcFault::new(
                RpcCode::InvalidParams,
                "session.compact requires a namespaced sessionId",
            )
            .with_data(json!({"reason": "invalid_session_id"}))
        })?;
    let branch_id = match params.get("branchId") {
        None => None,
        Some(Value::String(value)) if pet_kernel::is_namespaced_id(value) => Some(value.as_str()),
        Some(_) => {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                "session.compact branchId must be a namespaced id",
            )
            .with_data(json!({"reason": "invalid_branch_id"})));
        }
    };
    Ok(ParsedCompactRequest {
        session_id,
        branch_id,
    })
}

/// Parses and validates one `session.sideQuestion` params object without touching the
/// backend, so the connection can enforce its own concurrency bound before registering.
fn parse_side_question_request(params: &Value) -> Result<ParsedSideQuestionRequest<'_>, RpcFault> {
    parse_side_question_request_inner(params, false)
}

fn parse_side_conversation_request(
    params: &Value,
) -> Result<ParsedSideQuestionRequest<'_>, RpcFault> {
    parse_side_question_request_inner(params, true)
}

fn parse_side_question_request_inner(
    params: &Value,
    allow_resume: bool,
) -> Result<ParsedSideQuestionRequest<'_>, RpcFault> {
    if !params.is_object() {
        return Err(RpcFault::new(
            RpcCode::InvalidParams,
            "session.sideQuestion params must be an object",
        ));
    }
    reject_unknown_params(
        params,
        if allow_resume {
            &[
                "sessionId",
                "branchId",
                "question",
                "sideQuestionId",
                "resume",
            ]
        } else {
            &["sessionId", "branchId", "question", "sideQuestionId"]
        },
    )?;
    let session_id = params
        .get("sessionId")
        .and_then(Value::as_str)
        .filter(|value| pet_kernel::is_namespaced_id(value))
        .ok_or_else(|| {
            RpcFault::new(
                RpcCode::InvalidParams,
                "session.sideQuestion requires a namespaced sessionId",
            )
            .with_data(json!({"reason": "invalid_session_id"}))
        })?;
    let branch_id = match params.get("branchId") {
        None => None,
        Some(Value::String(value)) if pet_kernel::is_namespaced_id(value) => Some(value.as_str()),
        Some(_) => {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                "session.sideQuestion branchId must be a namespaced id",
            )
            .with_data(json!({"reason": "invalid_branch_id"})));
        }
    };
    let side_question_id = match params.get("sideQuestionId") {
        None => None,
        Some(Value::String(value)) if pet_kernel::is_namespaced_id(value) => Some(value.as_str()),
        Some(_) => {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                "session.sideQuestion sideQuestionId must be a namespaced id",
            )
            .with_data(json!({"reason": "invalid_side_question_id"})));
        }
    };
    let question = params
        .get("question")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|value| !value.is_empty())
        .ok_or_else(|| {
            RpcFault::new(
                RpcCode::InvalidParams,
                "session.sideQuestion requires a non-empty question",
            )
            .with_data(json!({"reason": "empty_question"}))
        })?;
    let resume = match params.get("resume") {
        None => false,
        Some(Value::Bool(value)) if allow_resume => *value,
        Some(_) => {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                "session.sideConversation resume must be a boolean",
            ));
        }
    };
    Ok(ParsedSideQuestionRequest {
        session_id,
        branch_id,
        side_question_id,
        question,
        resume,
    })
}

fn reject_unknown_params(params: &Value, allowed: &[&str]) -> Result<(), RpcFault> {
    let Some(object) = params.as_object() else {
        return Err(RpcFault::new(
            RpcCode::InvalidParams,
            "params must be an object",
        ));
    };
    if let Some(extra) = object
        .keys()
        .find(|key| !allowed.iter().any(|allowed| allowed == key))
    {
        return Err(RpcFault::new(
            RpcCode::InvalidParams,
            format!("params has no field {extra:?}"),
        ));
    }
    Ok(())
}

/// Standard base64 (RFC 4648 §4) with padding, written out rather than pulled in as
/// a dependency: the wire needs exactly one encoding and a test pins the alphabet
/// against the RFC vectors.
fn base64_encode(bytes: &[u8]) -> String {
    const ALPHABET: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(bytes.len().div_ceil(3) * 4);
    for chunk in bytes.chunks(3) {
        let first = chunk[0];
        let second = *chunk.get(1).unwrap_or(&0);
        let third = *chunk.get(2).unwrap_or(&0);
        out.push(ALPHABET[(first >> 2) as usize] as char);
        out.push(ALPHABET[(((first & 0x03) << 4) | (second >> 4)) as usize] as char);
        if chunk.len() > 1 {
            out.push(ALPHABET[(((second & 0x0F) << 2) | (third >> 6)) as usize] as char);
        } else {
            out.push('=');
        }
        if chunk.len() > 2 {
            out.push(ALPHABET[(third & 0x3F) as usize] as char);
        } else {
            out.push('=');
        }
    }
    out
}

/// One required string parameter.
fn required_str(params: &Value, key: &str) -> Result<String, RpcFault> {
    params
        .get(key)
        .and_then(|value| value.as_str())
        .map(str::to_string)
        .ok_or_else(|| RpcFault::new(RpcCode::InvalidParams, format!("{key} is required")))
}

fn required_bool(params: &Value, key: &str) -> Result<bool, RpcFault> {
    params
        .get(key)
        .and_then(|value| value.as_bool())
        .ok_or_else(|| RpcFault::new(RpcCode::InvalidParams, format!("{key} must be a boolean")))
}

fn required_u64(params: &Value, key: &str) -> Result<u64, RpcFault> {
    params
        .get(key)
        .and_then(|value| value.as_u64())
        .ok_or_else(|| RpcFault::new(RpcCode::InvalidParams, format!("{key} must be an integer")))
}

/// The scope a `task.list` is about: **one parent turn**, and nothing else.
///
/// Two refusals, both before the backend is asked:
///
/// * an identity with no `turnId` names no parent, and a list that names no parent cannot be
///   ownership-checked — answering it would mean answering for "some turn";
/// * a request carrying `taskId` is asking for one child. That is `task.read`'s shape, and a
///   list that quietly ignored the extra field would let a client believe it had scoped to one
///   child when it had been handed the whole tree.
fn task_list_scope(params: &Value) -> Result<String, RpcFault> {
    let identity = parse_identity(params)?;
    if params.get("taskId").is_some() {
        return Err(RpcFault::new(
            RpcCode::InvalidParams,
            "task.list takes no taskId: it answers one parent turn's children, and a single child is `task.read`",
        )
        .with_data(json!({"reason": "task_id_not_allowed", "method": "task.list"})));
    }
    let turn = identity
        .turn_id
        .clone()
        .filter(|turn| !turn.trim().is_empty());
    let Some(turn) = turn else {
        return Err(
            RpcFault::new(RpcCode::InvalidParams, "task.list needs identity.turnId")
                .with_data(json!({"reason": "identity_turn_missing", "method": "task.list"})),
        );
    };
    Ok(turn)
}

/// The scope a `task.*` method is about, or the reason it cannot be answered.
///
/// `task.read`, `task.cancel` and `task.resume` all name **one child** and the **parent turn that
/// owns it**. The protocol layer checks the shape of that claim (an identity that names no turn
/// cannot be ownership-checked, and a request without `taskId` names nothing); whether the claim
/// is *true* is the backend's question, because the task record is the backend's fact.
fn task_scope(params: &Value, method: &str) -> Result<(String, String), RpcFault> {
    let identity = parse_identity(params)?;
    let turn = identity
        .turn_id
        .clone()
        .filter(|turn| !turn.trim().is_empty());
    let Some(turn) = turn else {
        return Err(RpcFault::new(
            RpcCode::InvalidParams,
            format!("{method} needs identity.turnId"),
        )
        .with_data(json!({"reason": "identity_turn_missing", "method": method})));
    };
    let task_id = params
        .get("taskId")
        .and_then(|value| value.as_str())
        .map(str::trim)
        .filter(|task_id| !task_id.is_empty())
        .ok_or_else(|| {
            RpcFault::new(RpcCode::InvalidParams, format!("{method} needs taskId"))
                .with_data(json!({"reason": "task_id_missing", "method": method}))
        })?;
    if !pet_kernel::ids::is_namespaced_id(task_id) {
        return Err(
            RpcFault::new(RpcCode::InvalidParams, "taskId is not a namespaced id")
                .with_data(json!({"reason": "task_id_shape", "taskId": task_id})),
        );
    }
    Ok((turn, task_id.to_string()))
}

/// The instruction a `task.resume` carries.
///
/// The one field a resume adds to `task.read`'s claim, and the reason it is required: continuing
/// a child with nothing new to do is the same job run a second time, which is exactly what the
/// "one job must not run twice" rule exists to prevent. Blank is not a prompt — a presence check
/// alone would accept `"  "` and then refuse it deeper in, where the caller could no longer tell
/// a bad call from a broken child.
fn resume_prompt(params: &Value) -> Result<String, RpcFault> {
    params
        .get("prompt")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|prompt| !prompt.is_empty())
        .map(str::to_string)
        .ok_or_else(|| {
            RpcFault::new(
                RpcCode::InvalidParams,
                "task.resume needs a non-empty prompt: it is what the child should do next",
            )
            .with_data(json!({"reason": "prompt_missing", "method": "task.resume"}))
        })
}

/// The background task id one `background.*` method names.
///
/// A background id is the tool's own `bg-1` shape, not a namespaced id: it belongs to the
/// registry that minted it, and `exec.start` is what hands it out. The shape is checked here so a
/// client that invents an id gets one refusal with a reason, not a lookup of something that
/// cannot exist.
///
/// The match is exact — `bg-` and 1–12 digits, nothing trimmed — because the declared shape is
/// exact: `" bg-1"`, `"bg-1 "` and `"bg-1x"` are not ids this deployment ever minted, and quietly
/// mapping them onto one would answer about a service the caller did not name. The check runs
/// before any lookup, so a malformed id never reaches the registry's table.
fn background_task_id(params: &Value, method: &str) -> Result<String, RpcFault> {
    let task_id = params
        .get("taskId")
        .and_then(|value| value.as_str())
        .filter(|task_id| !task_id.is_empty())
        .ok_or_else(|| {
            RpcFault::new(RpcCode::InvalidParams, format!("{method} needs taskId"))
                .with_data(json!({"reason": "task_id_missing", "method": method}))
        })?;
    let valid = task_id.strip_prefix("bg-").is_some_and(|digits| {
        !digits.is_empty() && digits.len() <= 12 && digits.bytes().all(|byte| byte.is_ascii_digit())
    });
    if !valid {
        return Err(RpcFault::new(
            RpcCode::InvalidParams,
            "taskId must be a bg-<1..12 digits> id",
        )
        .with_data(json!({"reason": "task_id_shape", "taskId": task_id})));
    }
    Ok(task_id.to_string())
}

/// The owner revision a decision names, when it names one.
///
/// Optional on purpose: a view that has just read the service sends the revision it read, and a
/// view that does not care ("stop whatever is there") omits it. What is *not* allowed is a value
/// the declaration cannot describe — a non-number, or `0`, which the declared `minimum: 1` rules
/// out. Both are refused here rather than carried into the business layer, where `0` would read
/// as "some revision" instead of "no revision".
fn expected_revision(params: &Value) -> Result<Option<u64>, RpcFault> {
    match params.get("expectedRevision") {
        None | Some(Value::Null) => Ok(None),
        Some(value) => value
            .as_u64()
            .filter(|revision| *revision >= 1)
            .map(Some)
            .ok_or_else(|| {
                RpcFault::new(
                    RpcCode::InvalidParams,
                    "expectedRevision must be an integer >= 1",
                )
                .with_data(json!({"reason": "expected_revision_shape"}))
            }),
    }
}

fn parse_identity(params: &Value) -> Result<Identity, RpcFault> {
    let value = params
        .get("identity")
        .cloned()
        .ok_or_else(|| RpcFault::new(RpcCode::InvalidParams, "identity is required"))?;
    let identity: Identity = serde_json::from_value(value).map_err(|error| {
        RpcFault::new(RpcCode::InvalidParams, format!("identity shape: {error}"))
    })?;
    identity
        .validate()
        .map_err(|error| RpcFault::new(RpcCode::InvalidParams, error))?;
    Ok(identity)
}

pub fn durable_params(event: &EventEnvelope, subscription_id: &str, delivery: &str) -> Value {
    let mut params = json!({
        "class": "durable",
        "identity": event.identity.to_value(),
        "sequence": event.sequence,
        "delivery": delivery,
        "envelope": serde_json::to_value(event).unwrap_or(Value::Null),
    });
    if !subscription_id.is_empty() {
        params["subscriptionId"] = json!(subscription_id);
    }
    params
}

// ---------------------------------------------------------------------------
// Writer
// ---------------------------------------------------------------------------

async fn writer_loop<W: AsyncWrite + Unpin + Send + 'static>(
    mut writer: W,
    mut control: mpsc::Receiver<Outgoing>,
    mut reliable: mpsc::Receiver<Outgoing>,
    display: Arc<DisplayLane>,
    max_frame_bytes: usize,
) {
    let _ = sender_loop(
        &mut writer,
        &mut control,
        &mut reliable,
        &display,
        max_frame_bytes,
    )
    .await;
}

async fn sender_loop<W: AsyncWrite + Unpin>(
    writer: &mut W,
    control: &mut mpsc::Receiver<Outgoing>,
    reliable: &mut mpsc::Receiver<Outgoing>,
    display: &Arc<DisplayLane>,
    max_frame_bytes: usize,
) -> Result<(), ()> {
    let mut control_streak = 0u32;
    loop {
        tokio::select! {
            biased;
            Some(frame) = control.recv() => {
                if write_frame(writer, frame).await.is_err() {
                    return Err(());
                }
                control_streak += 1;
                if control_streak >= 32 {
                    // Fairness (K6): a client that only sends requests must still
                    // receive its durable frames.
                    control_streak = 0;
                    if let Ok(frame) = reliable.try_recv() {
                        if write_frame(writer, frame).await.is_err() {
                            return Err(());
                        }
                    }
                }
            }
            Some(frame) = reliable.recv() => {
                if write_frame(writer, frame).await.is_err() {
                    return Err(());
                }
            }
            _ = display.notify.notified() => {
                for (_key, pending) in display.take_all() {
                    let mode = if pending.replace || pending.dropped > 0 { "snapshot" } else { "delta" };
                    // A snapshot carries the current draft after a replacement or coalescing.
                    // A delta carries only what this revision added.
                    let text = if mode == "snapshot" {
                        pending.full_text.clone()
                    } else {
                        pending.delta.clone()
                    };
                    let frame = notification(
                        "event",
                        json!({
                            "class": "display",
                            "identity": pending.identity.to_value(),
                            "stream": pending.stream,
                            "purpose": pending.purpose,
                            "mode": mode,
                            "revision": pending.revision,
                            "coversFromRevision": if mode == "snapshot" { 1 } else { pending.revision },
                            "text": text,
                            "textDigest": pet_kernel::canonical::sha256_digest(text.as_bytes()),
                            "complete": pending.complete,
                            "droppedSinceLast": pending.dropped,
                        }),
                    );
                    match encode_frame(&frame, max_frame_bytes) {
                        Ok(bytes) => {
                            if writer.write_all(&bytes).await.is_err() {
                                return Err(());
                            }
                        }
                        Err(_) => continue,
                    }
                }
                if writer.flush().await.is_err() {
                    return Err(());
                }
            }
            else => return Ok(()),
        }
    }
}

async fn write_frame<W: AsyncWrite + Unpin>(
    writer: &mut W,
    frame: Outgoing,
) -> std::io::Result<()> {
    writer.write_all(&frame.bytes).await?;
    writer.flush().await
}

// ---------------------------------------------------------------------------
// Server loop for an established stream
// ---------------------------------------------------------------------------

pub async fn serve_stream<S>(server: Arc<Server>, stream: S) -> std::io::Result<()>
where
    S: AsyncRead + AsyncWrite + Unpin + Send + 'static,
{
    if server.connections.load(Ordering::SeqCst) >= server.info.limits.max_connections {
        // Accept, answer with the contract's quota error, then close. A silent
        // close is indistinguishable from a crash, and the client could not tell
        // "at capacity" from "broken".
        let mut stream = stream;
        let fault = RpcFault::closing(
            RpcCode::ConnectionQuotaExceeded,
            "this endpoint is at maxConnections",
        )
        .with_data(json!({"maxConnections": server.info.limits.max_connections}));
        if let Ok(bytes) = encode_frame(
            &fault.to_value(None),
            server.info.limits.max_frame_bytes as usize,
        ) {
            let _ = stream.write_all(&bytes).await;
            let _ = stream.flush().await;
        }
        return Ok(());
    }
    let (reader, writer) = tokio::io::split(stream);
    Connection::run(server, reader, writer).await
}

/// Parses a complete request from a string, for tests and tooling.
pub fn parse_request(text: &str) -> Result<Value, FrameError> {
    let limits = FrameLimits::default();
    let mut reader = FrameReader::new(text.as_bytes(), limits);
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .map_err(|error| FrameError::Io(error.to_string()))?;
    runtime.block_on(async {
        reader
            .next_frame()
            .await?
            .ok_or(FrameError::Incomplete { bytes: 0 })
    })
}

/// Diagnostic-only tracing of one connection's frame loop, off unless
/// `PET_RPC_TRACE` is set. Used to answer "who ended this connection, and when".
fn trace_rpc(message: &str) {
    if std::env::var_os("PET_RPC_TRACE").is_some() {
        eprintln!("pet-rpc-trace: {message}");
    }
}

/// Whether a response's `identity` names **exactly** the approval that is pending.
///
/// Scope is the five-field tuple the pending entry carries: session, branch, turn,
/// operation and request. Every dimension is required: a client that omits one cannot
/// prove it is answering *this* approval, and accepting "the ones you named" is how an
/// older turn's view answered a newer operation through the 120 s pending window
/// (D4.5-A2). The product client sends all five (`ApprovalRequest.identity.turnId` and
/// the new `operationId`); `ipc/1` and the schema now say so too, so this is a contract
/// change with its own schema/fixture/test updates rather than a silent tightening.
/// Characters of an answer one card may carry.
///
/// A person's answer is quoted whole — a cut answer is a different answer — so a longer one is
/// refused with a named reason instead of being silently trimmed.
const QUESTION_ANSWER_MAX_CHARS: usize = 16_000;

/// Whether this answer names the question it claims to answer.
///
/// All five dimensions, and "I did not say" is a mismatch: a turn-scoped question always
/// names its turn, its call and its request, so an answer that leaves one out cannot be read
/// as naming the right one. The refusal never consumes the pending entry — that is what lets
/// a stale card in a second window be refused while the live card keeps waiting.
fn question_scope_fault(request: &QuestionFanoutRequest, identity: &Identity) -> Option<RpcFault> {
    let pending_turn = request.identity.turn_id.as_deref();
    let scope_mismatch = request.identity.session_id != identity.session_id
        || request.identity.branch_id != identity.branch_id
        || pending_turn.is_none()
        || identity.turn_id.as_deref() != pending_turn
        || identity.operation_id.as_deref() != Some(request.operation_id.as_str())
        || identity.request_id.as_deref() != Some(request.request_id.as_str());
    if !scope_mismatch {
        return None;
    }
    Some(
        RpcFault::new(
            RpcCode::NotAttached,
            "this question belongs to another session/branch/turn/operation/request",
        )
        .with_data(json!({
            "questionId": request.question_id,
            "expected": {
                "sessionId": request.identity.session_id,
                "branchId": request.identity.branch_id,
                "turnId": pending_turn,
                "operationId": request.operation_id,
                "requestId": request.request_id,
            },
            "requested": {
                "sessionId": identity.session_id,
                "branchId": identity.branch_id,
                "turnId": identity.turn_id,
                "operationId": identity.operation_id,
                "requestId": identity.request_id,
            },
        })),
    )
}

fn approval_scope_fault(request: &ApprovalFanoutRequest, identity: &Identity) -> Option<RpcFault> {
    let pending_turn = request.identity.turn_id.as_deref();
    let requested_turn = identity.turn_id.as_deref();
    let requested_operation = identity.operation_id.as_deref();
    // `identity.turnId` / `identity.operationId` are optional in `ipc/1`: a client that
    // names neither keeps the pre-existing shape (the `requestId` is the scope it knows),
    // while a client that **does** name one must name the right one. Refusing every
    // unnamed answer would break every ipc/1 client that never sent a turn id, which is a
    // contract change this batch does not get to make.
    // Every dimension is required and every dimension must match. `None` on either side
    // is a mismatch: a turn-scoped approval always names its turn, so "I did not say"
    // cannot be read as "it is the one you mean".
    let scope_mismatch = request.identity.session_id != identity.session_id
        || request.identity.branch_id != identity.branch_id
        || pending_turn.is_none()
        || requested_turn != pending_turn
        || requested_operation != Some(request.operation_id.as_str())
        || identity.request_id.as_deref() != Some(request.request_id.as_str());
    if !scope_mismatch {
        return None;
    }
    Some(
        RpcFault::new(
            RpcCode::NotAttached,
            "this approval belongs to another session/branch/turn/operation",
        )
        .with_data(json!({
            "requestId": request.request_id,
            "expected": {
                "sessionId": request.identity.session_id,
                "branchId": request.identity.branch_id,
                "turnId": pending_turn,
                "operationId": request.operation_id,
            },
            "requested": {
                "sessionId": identity.session_id,
                "branchId": identity.branch_id,
                "turnId": requested_turn,
                "operationId": requested_operation,
            },
        })),
    )
}
