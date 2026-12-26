//! `/btw` side questions: one-shot, tool-denying model requests that reuse the latest
//! cache-safe main request snapshot and never touch the conversation transcript.
//!
//! The boundary lives here (in the harness, beside the store and the provider) because it
//! needs all three: the provider, the durable store (for observability events) and the
//! captured request snapshot. It deliberately does **not** go through the turn loop: no
//! user intent, no model message, no terminal, no compaction, no goal or review record is
//! written. Side-question events are their own categories so every reader of the
//! conversation can ignore them.

use std::any::Any;
use std::collections::{BTreeSet, HashMap, VecDeque};
use std::future::Future;
use std::pin::Pin;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::task::{Context, Poll};
use std::time::Instant;

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use pet_kernel::event::Category;
use pet_kernel::ports::{
    ChatMessage, ProviderErrorClass, ProviderRequest, RecordingSink, Role, ToolDeclaration, Usage,
};
use pet_kernel::{CancelToken, Identity};
use pet_rpc::{RpcCode, RpcFault};
use pet_store::NewEvent;

use crate::Harness;

/// Stable error code reported when the model tries to call a tool during a side question.
///
/// Every tool call is refused with this reason; no tool is ever dispatched and no
/// permission prompt is ever shown.
pub const SIDE_QUESTION_TOOLS_DENIED: &str = "side_question_tools_denied";

/// The provider-visible English reminder appended with the user's question.
///
/// Centralised so tests can assert the wording keeps denying actions.
pub const SIDE_QUESTION_SYSTEM_REMINDER: &str = "This is a side question from the user. \
Answer directly in one response, normally in one or two sentences. Do not repeat the question, \
restate these instructions, or add unrequested background, exceptions, or bullet lists. The \
main agent is not interrupted and continues its own work. Use only the context already visible \
in this conversation. Do not call tools, do not promise actions, and do not modify anything. If \
the answer is not known from the visible context, say so.";

pub const STATUS_COMPLETED: &str = "completed";
pub const STATUS_FAILED: &str = "failed";
pub const STATUS_CANCELLED: &str = "cancelled";

/// Business statuses of `session.sideQuestionCancel`.
pub const CANCEL_STATUS_REQUESTED: &str = "cancel_requested";
pub const CANCEL_STATUS_ALREADY_FINISHED: &str = "already_finished";
pub const CANCEL_STATUS_NOT_FOUND: &str = "not_found";

/// Stable cancellation reason recorded on a side question's own token.
pub const SIDE_QUESTION_CANCELLED_REASON: &str = "side_question_cancelled";

/// Backpressure reason shared with the RPC layer's `-32020` refusal.
pub use pet_rpc::server::SIDE_QUESTION_BACKPRESSURE_REASON;

/// Harness-wide ceiling on concurrently active side questions.
///
/// Side questions are independent one-shot requests and do not occupy the main turn's
/// in-flight slot, so they need their own explicit bound. Beyond it registration is
/// refused with `-32020 backpressure` (`data.reason = "side_question_backpressure"`,
/// `data.scope = "harness"`); the main turn is never blocked by a full side-question
/// budget.
pub const MAX_ACTIVE_SIDE_QUESTIONS: usize = 8;

/// How many cache-safe request snapshots are retained for one session's branches.
pub const SNAPSHOT_PER_SESSION_LIMIT: usize = 4;

/// Total cache-safe request snapshots retained across all sessions.
pub const SNAPSHOT_CACHE_LIMIT: usize = 64;

/// Maximum number of pre-cancel tombstones retained for ids that were cancelled before
/// their request reached the registry.
pub const PRECANCEL_TOMBSTONE_LIMIT: usize = 64;

/// Failpoint seam reached after the authoritative terminal status is decided and before
/// the final side-question event is published.
pub const SIDE_QUESTION_AFTER_FINALIZE_DECISION: &str = "side_question.after_finalize_decision";

/// Failpoint seam reached after the provider returned (or failed) and before the terminal
/// status is decided.
pub const SIDE_QUESTION_BEFORE_SETTLE: &str = "side_question.before_settle";

/// Prefix of the failpoint seam reached after the cheap capacity precheck and before branch
/// resolution; the caller-supplied id (or `generated`) completes the name.
pub const SIDE_QUESTION_AFTER_CAPACITY_PRECHECK: &str = "side_question.after_capacity_precheck";

const FINISHED_LEDGER_LIMIT: usize = 256;

const EVENT_PREVIEW_CHARS: usize = 512;

static SIDE_QUESTION_COUNTER: AtomicU64 = AtomicU64::new(0);
static SIDE_EVENT_COUNTER: AtomicU64 = AtomicU64::new(0);
static SIDE_QUESTION_REGISTRATION_COUNTER: AtomicU64 = AtomicU64::new(0);

fn next_registration_id() -> u64 {
    SIDE_QUESTION_REGISTRATION_COUNTER.fetch_add(1, Ordering::SeqCst) + 1
}

#[derive(Clone, Debug)]
struct ActiveSideQuestion {
    session_id: String,
    branch_id: String,
    /// Per-process registration generation: connection teardown cancels by this identity
    /// so it can never hit a newer request that reuses the same visible id.
    registration_id: u64,
    token: CancelToken,
    /// `None` while running; `Some(status)` from the single authoritative terminal
    /// decision (finalizing) until the active entry moves into the finished ledger.
    final_status: Option<String>,
}

#[derive(Clone, Debug)]
struct FinishedSideQuestion {
    side_question_id: String,
    session_id: String,
    branch_id: String,
    registration_id: u64,
    status: String,
}

/// A cancel that arrived before its request was registered.
///
/// `branch_id = None` means the cancel did not know the branch; it then matches any
/// branch of the same session/id. A tombstone is consumed by the first matching
/// registration and evicted FIFO past [`PRECANCEL_TOMBSTONE_LIMIT`], so it can never
/// affect a later re-registration of the same visible id.
#[derive(Clone, Debug)]
struct PreCancelTombstone {
    session_id: String,
    branch_id: Option<String>,
    side_question_id: String,
}

#[derive(Clone, Debug)]
pub(crate) struct ReservedSideQuestion {
    side_question_id: String,
    registration_id: u64,
    pre_cancelled: bool,
    cleanup_epoch: u64,
}

/// Serialises store history cleanup against side-question terminal decisions and event
/// publication. A cleanup holds it across the store invalidation and the registry epoch
/// bump; a terminal decision/event holds it across the matching check/append. Both settle
/// in one registration order: whichever takes this gate first is the earlier fact.
#[derive(Default)]
pub(crate) struct HistoryGate {
    inner: Mutex<()>,
}

pub(crate) type HistoryGateHandle = Arc<HistoryGate>;

fn history_gate_lock(harness: &Harness) -> std::sync::MutexGuard<'_, ()> {
    harness
        .inner
        .side_history
        .inner
        .lock()
        .unwrap_or_else(|poison| poison.into_inner())
}

/// A failpoint seam name for the capacity precheck, scoped by the caller-supplied id.
fn capacity_precheck_seam(requested_id: Option<&str>) -> String {
    format!(
        "{SIDE_QUESTION_AFTER_CAPACITY_PRECHECK}:{}",
        requested_id.unwrap_or("generated")
    )
}

/// In-memory registry of in-flight side questions plus a bounded finished ledger.
///
/// One entry per sideQuestionId: an independent [`CancelToken`], its exact
/// `(session_id, branch_id)` ownership and its registration generation. A side question
/// moves through one authority: `Running` (cancel may still change it) → `Finalizing`
/// (the terminal status is decided once, and cancel now answers `already_finished`) →
/// `Finished` (the active entry is removed and the status recorded in the bounded
/// ledger). A cancel for a not-yet-registered id records a bounded pre-cancel tombstone
/// so the later matching registration settles `cancelled` without occupying active.
/// A process restart begins with an empty registry.
#[derive(Default)]
pub(crate) struct Registry {
    active: HashMap<String, ActiveSideQuestion>,
    finished: VecDeque<FinishedSideQuestion>,
    pre_cancelled: VecDeque<PreCancelTombstone>,
    /// Per-session history cleanup generation, bumped by every committed clear/delete.
    /// A registration remembers the epoch it was prepared in; events for a registration
    /// whose epoch is stale are suppressed because they would cross the cleanup watermark.
    cleanup_epochs: HashMap<String, u64>,
}

impl Registry {
    fn cleanup_epoch(&self, session_id: &str) -> u64 {
        self.cleanup_epochs.get(session_id).copied().unwrap_or(0)
    }

    pub(crate) fn record_history_cleanup(&mut self, session_id: &str) {
        let epoch = self
            .cleanup_epochs
            .entry(session_id.to_string())
            .or_insert(0);
        *epoch = epoch.wrapping_add(1);
        for active in self.active.values() {
            if active.session_id == session_id
                && active.final_status.is_none()
                && !active.token.is_cancelled()
            {
                active.token.cancel(
                    SIDE_QUESTION_CANCELLED_REASON,
                    &pet_kernel::time::now_rfc3339_millis(),
                );
            }
        }
    }

    fn remove_pre_cancel(
        &mut self,
        session_id: &str,
        side_question_id: &str,
        branch_id: Option<&str>,
    ) {
        self.pre_cancelled.retain(|entry| {
            !(entry.session_id == session_id
                && entry.side_question_id == side_question_id
                && entry.branch_id.as_deref() == branch_id)
        });
    }

    fn precheck_capacity(
        &self,
        session_id: &str,
        branch_id: Option<&str>,
        requested_id: Option<&str>,
    ) -> Result<(), RpcFault> {
        if self.active.len() < MAX_ACTIVE_SIDE_QUESTIONS {
            return Ok(());
        }
        if let Some(id) = requested_id {
            let pre_cancelled = match branch_id {
                Some(branch) => self.matches_pre_cancel(session_id, branch, id),
                None => self
                    .pre_cancelled
                    .iter()
                    .any(|entry| entry.session_id == session_id && entry.side_question_id == id),
            };
            if pre_cancelled {
                return Ok(());
            }
        }
        Err(pet_rpc::server::side_question_backpressure_fault(
            "harness",
            MAX_ACTIVE_SIDE_QUESTIONS,
            self.active.len(),
        ))
    }

    fn override_terminal_status(
        &mut self,
        side_question_id: &str,
        registration_id: u64,
        status: &str,
    ) {
        if let Some(active) = self.active.get_mut(side_question_id) {
            if active.registration_id == registration_id {
                active.final_status = Some(status.to_string());
                return;
            }
        }
        if let Some(finished) = self.finished.iter_mut().rev().find(|entry| {
            entry.side_question_id == side_question_id && entry.registration_id == registration_id
        }) {
            finished.status = status.to_string();
        }
    }
    fn reserves(&self, side_question_id: &str) -> bool {
        self.active.contains_key(side_question_id)
            || self
                .finished
                .iter()
                .any(|entry| entry.side_question_id == side_question_id)
    }

    fn matches_pre_cancel(
        &self,
        session_id: &str,
        branch_id: &str,
        side_question_id: &str,
    ) -> bool {
        self.pre_cancelled.iter().any(|entry| {
            entry.session_id == session_id
                && entry.side_question_id == side_question_id
                && entry
                    .branch_id
                    .as_deref()
                    .is_none_or(|branch| branch == branch_id)
        })
    }

    fn record_pre_cancel(
        &mut self,
        session_id: &str,
        side_question_id: &str,
        branch_id: Option<&str>,
    ) {
        if let Some(position) = self.pre_cancelled.iter().position(|entry| {
            entry.session_id == session_id
                && entry.side_question_id == side_question_id
                && entry.branch_id.as_deref() == branch_id
        }) {
            if let Some(entry) = self.pre_cancelled.remove(position) {
                self.pre_cancelled.push_back(entry);
            }
            return;
        }
        self.pre_cancelled.push_back(PreCancelTombstone {
            session_id: session_id.to_string(),
            branch_id: branch_id.map(str::to_string),
            side_question_id: side_question_id.to_string(),
        });
        while self.pre_cancelled.len() > PRECANCEL_TOMBSTONE_LIMIT {
            self.pre_cancelled.pop_front();
        }
    }

    fn take_pre_cancel(
        &mut self,
        session_id: &str,
        branch_id: &str,
        side_question_id: &str,
    ) -> bool {
        let before = self.pre_cancelled.len();
        self.pre_cancelled.retain(|entry| {
            !(entry.session_id == session_id
                && entry.side_question_id == side_question_id
                && entry
                    .branch_id
                    .as_deref()
                    .is_none_or(|branch| branch == branch_id))
        });
        self.pre_cancelled.len() != before
    }

    #[cfg(test)]
    fn reserve(
        &mut self,
        session_id: &str,
        branch_id: &str,
        token: CancelToken,
        requested_id: Option<&str>,
    ) -> Result<ReservedSideQuestion, RpcFault> {
        self.reserve_with(
            session_id,
            branch_id,
            token,
            requested_id,
            &mut |_| Ok(false),
            false,
        )
    }

    pub(crate) fn reserve_with(
        &mut self,
        session_id: &str,
        branch_id: &str,
        token: CancelToken,
        requested_id: Option<&str>,
        persisted: &mut dyn FnMut(&str) -> Result<bool, pet_store::StoreError>,
        allow_finished: bool,
    ) -> Result<ReservedSideQuestion, RpcFault> {
        let cleanup_epoch = self.cleanup_epoch(session_id);
        let conflict = |id: &str| {
            RpcFault::new(
                RpcCode::InvalidParams,
                "this sideQuestionId is already active or recently finished",
            )
            .with_data(json!({
                "reason": "side_question_conflict",
                "sideQuestionId": id,
            }))
        };
        let side_question_id = match requested_id {
            Some(id) => {
                if !pet_kernel::is_namespaced_id(id) {
                    return Err(RpcFault::new(
                        RpcCode::InvalidParams,
                        "sideQuestionId must be a namespaced id",
                    )
                    .with_data(json!({"reason": "invalid_side_question_id"})));
                }
                if self.active.contains_key(id)
                    || (!allow_finished
                        && (self.reserves(id) || persisted(id).map_err(crate::store_error)?))
                {
                    return Err(conflict(id));
                }
                id.to_string()
            }
            None => loop {
                let candidate = next_side_question_id();
                if !self.reserves(&candidate)
                    && !self.matches_pre_cancel(session_id, branch_id, &candidate)
                    && !persisted(&candidate).map_err(crate::store_error)?
                {
                    break candidate;
                }
            },
        };
        if self.take_pre_cancel(session_id, branch_id, &side_question_id) {
            let registration_id = next_registration_id();
            // The pre-cancelled request never enters `active` and never runs a provider
            // call; it still occupies the finished ledger under its id so an immediate
            // duplicate conflicts exactly like a normal cancelled request.
            self.push_finished(FinishedSideQuestion {
                side_question_id: side_question_id.clone(),
                session_id: session_id.to_string(),
                branch_id: branch_id.to_string(),
                registration_id,
                status: STATUS_CANCELLED.to_string(),
            });
            return Ok(ReservedSideQuestion {
                side_question_id,
                registration_id,
                pre_cancelled: true,
                cleanup_epoch,
            });
        }
        if self.active.len() >= MAX_ACTIVE_SIDE_QUESTIONS {
            return Err(pet_rpc::server::side_question_backpressure_fault(
                "harness",
                MAX_ACTIVE_SIDE_QUESTIONS,
                self.active.len(),
            ));
        }
        let registration_id = next_registration_id();
        self.active.insert(
            side_question_id.clone(),
            ActiveSideQuestion {
                session_id: session_id.to_string(),
                branch_id: branch_id.to_string(),
                registration_id,
                token,
                final_status: None,
            },
        );
        Ok(ReservedSideQuestion {
            side_question_id,
            registration_id,
            pre_cancelled: false,
            cleanup_epoch,
        })
    }

    /// Makes the single authoritative terminal decision for one registration.
    ///
    /// Cancellation can only win while the request is still running (no decision yet);
    /// once this returns and stores `final_status`, a later cancel answers
    /// `already_finished` with this exact status.
    fn decide_final(
        &mut self,
        side_question_id: &str,
        registration_id: u64,
        candidate: &str,
    ) -> String {
        let Some(active) = self.active.get_mut(side_question_id) else {
            return candidate.to_string();
        };
        if active.registration_id != registration_id {
            return candidate.to_string();
        }
        if let Some(decided) = &active.final_status {
            return decided.clone();
        }
        let decided = if active.token.is_cancelled() {
            STATUS_CANCELLED
        } else {
            candidate
        }
        .to_string();
        active.final_status = Some(decided.clone());
        decided
    }

    fn cancel(
        &mut self,
        session_id: &str,
        side_question_id: &str,
        branch_id: Option<&str>,
    ) -> Result<SideQuestionCancelResult, RpcFault> {
        if let Some(active) = self.active.get(side_question_id) {
            if active.session_id != session_id
                || branch_id.is_some_and(|branch| branch != active.branch_id)
            {
                return Err(ownership_refusal(session_id, side_question_id, branch_id));
            }
            if let Some(final_status) = &active.final_status {
                return Ok(SideQuestionCancelResult {
                    session_id: session_id.to_string(),
                    side_question_id: side_question_id.to_string(),
                    branch_id: Some(active.branch_id.clone()),
                    status: CANCEL_STATUS_ALREADY_FINISHED.to_string(),
                    cancel_requested: false,
                    already_requested: false,
                    final_status: Some(final_status.clone()),
                });
            }
            let already = active.token.is_cancelled();
            if !already {
                active.token.cancel(
                    SIDE_QUESTION_CANCELLED_REASON,
                    &pet_kernel::time::now_rfc3339_millis(),
                );
            }
            return Ok(SideQuestionCancelResult {
                session_id: session_id.to_string(),
                side_question_id: side_question_id.to_string(),
                branch_id: Some(active.branch_id.clone()),
                status: CANCEL_STATUS_REQUESTED.to_string(),
                cancel_requested: true,
                already_requested: already,
                final_status: None,
            });
        }
        if let Some(done) = self
            .finished
            .iter()
            .rev()
            .find(|entry| entry.side_question_id == side_question_id)
        {
            if done.session_id != session_id
                || branch_id.is_some_and(|branch| branch != done.branch_id)
            {
                return Err(ownership_refusal(session_id, side_question_id, branch_id));
            }
            return Ok(SideQuestionCancelResult {
                session_id: session_id.to_string(),
                side_question_id: side_question_id.to_string(),
                branch_id: Some(done.branch_id.clone()),
                status: CANCEL_STATUS_ALREADY_FINISHED.to_string(),
                cancel_requested: false,
                already_requested: false,
                final_status: Some(done.status.clone()),
            });
        }
        // Unknown id: keep the truthful `not_found` receipt, but remember the cancel fact
        // so a request for this exact identity that has not reached the registry yet
        // settles as cancelled instead of running later.
        self.record_pre_cancel(session_id, side_question_id, branch_id);
        Ok(SideQuestionCancelResult {
            session_id: session_id.to_string(),
            side_question_id: side_question_id.to_string(),
            branch_id: branch_id.map(str::to_string),
            status: CANCEL_STATUS_NOT_FOUND.to_string(),
            cancel_requested: false,
            already_requested: false,
            final_status: None,
        })
    }

    /// Cancels only the exact registration named by `registration_id`.
    ///
    /// Connection teardown uses this. A visible id reused by a newer registration has a
    /// different generation, so the stale cleanup is a harmless no-op.
    fn cancel_registration(
        &mut self,
        session_id: &str,
        side_question_id: &str,
        branch_id: Option<&str>,
        registration_id: u64,
    ) -> bool {
        let Some(active) = self.active.get(side_question_id) else {
            return false;
        };
        if active.registration_id != registration_id {
            return false;
        }
        if active.session_id != session_id
            || branch_id.is_some_and(|branch| branch != active.branch_id)
        {
            return false;
        }
        if active.final_status.is_none() && !active.token.is_cancelled() {
            active.token.cancel(
                SIDE_QUESTION_CANCELLED_REASON,
                &pet_kernel::time::now_rfc3339_millis(),
            );
        }
        true
    }

    fn finish(&mut self, side_question_id: &str, registration_id: u64, status: &str) {
        let Some(active) = self.active.get(side_question_id) else {
            return;
        };
        if active.registration_id != registration_id {
            return;
        }
        let finished = FinishedSideQuestion {
            side_question_id: side_question_id.to_string(),
            session_id: active.session_id.clone(),
            branch_id: active.branch_id.clone(),
            registration_id: active.registration_id,
            status: status.to_string(),
        };
        self.active.remove(side_question_id);
        self.push_finished(finished);
    }

    /// Releases a registration whose run ended unexpectedly (a panic) without leaking the
    /// active slot or losing the already-decided terminal status.
    fn abort(&mut self, side_question_id: &str, registration_id: u64) {
        let Some(active) = self.active.get(side_question_id) else {
            return;
        };
        if active.registration_id != registration_id {
            return;
        }
        let status = active.final_status.clone().unwrap_or_else(|| {
            if active.token.is_cancelled() {
                STATUS_CANCELLED.to_string()
            } else {
                STATUS_FAILED.to_string()
            }
        });
        let finished = FinishedSideQuestion {
            side_question_id: side_question_id.to_string(),
            session_id: active.session_id.clone(),
            branch_id: active.branch_id.clone(),
            registration_id: active.registration_id,
            status,
        };
        self.active.remove(side_question_id);
        self.push_finished(finished);
    }

    fn push_finished(&mut self, finished: FinishedSideQuestion) {
        self.finished.push_back(finished);
        while self.finished.len() > FINISHED_LEDGER_LIMIT {
            self.finished.pop_front();
        }
    }
}

pub(crate) type RegistryHandle = Arc<Mutex<Registry>>;

/// A side question prepared on the GUI/RPC boundary: registered and ready to run.
///
/// `claim` owns the cleanup responsibility for a normal active registration while this
/// value is merely held (for example inside a `SideQuestionStart` whose boxed run has
/// not been polled yet). Dropping it releases the registration. Polling the run
/// transfers the claim to [`SideQuestionGuard`] by registration generation, so a start
/// that is dropped unpolled cannot leak an active slot and a started run finishes once.
pub(crate) struct PreparedSideQuestion {
    pub side_question_id: String,
    pub session_id: String,
    pub branch_id: String,
    pub question: String,
    pub token: CancelToken,
    pub registration_id: u64,
    pub(crate) pre_cancelled: bool,
    pub(crate) cleanup_epoch: u64,
    claim: Option<RegistrationClaim>,
}

/// Structured outcome of a cancel attempt.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SideQuestionCancelResult {
    pub session_id: String,
    pub side_question_id: String,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub branch_id: Option<String>,
    pub status: String,
    pub cancel_requested: bool,
    pub already_requested: bool,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub final_status: Option<String>,
}

fn ownership_refusal(
    session_id: &str,
    side_question_id: &str,
    branch_id: Option<&str>,
) -> RpcFault {
    RpcFault::new(
        RpcCode::InvalidParams,
        "the side question does not belong to this session/branch",
    )
    .with_data(json!({
        "reason": "side_question_mismatch",
        "sessionId": session_id,
        "sideQuestionId": side_question_id,
        "branchId": branch_id,
    }))
}

/// The latest cache-safe main model request, copied at the boundary that hands the request
/// to the provider (before mutable turn state can advance).
///
/// `history_floor`/`history_deleted` are the session's history boundary when the snapshot
/// was captured. A lookup compares them with the current persistent boundary, so a clear
/// or delete always forces an explicit fresh context build instead of reusing a prefix
/// that the cleanup watermark has already hidden.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ModelRequestSnapshot {
    pub provider_id: String,
    pub model_id: String,
    pub messages: Vec<ChatMessage>,
    pub tools: Vec<ToolDeclaration>,
    pub max_tokens: u64,
    pub reasoning_enabled: bool,
    pub source_turn_id: Option<String>,
    pub identity: Identity,
    pub captured_at: String,
    pub history_floor: u64,
    pub history_deleted: bool,
}

/// Bounded, per-session LRU of cache-safe request snapshots.
///
/// Each `(session, branch)` pair holds at most one snapshot; one session keeps at most
/// [`SNAPSHOT_PER_SESSION_LIMIT`] branches and the whole cache at most
/// [`SNAPSHOT_CACHE_LIMIT`] entries. Eviction only drops entries: a missing snapshot
/// yields an explicit fresh context build, never a snapshot from another branch.
/// Entries are shared as `Arc` values so a lookup clones a pointer, not the request
/// prefix, under the cache lock; LRU order and bounds are unchanged.
#[derive(Default)]
pub struct SnapshotCache {
    entries: HashMap<(String, String), Arc<ModelRequestSnapshot>>,
    order: VecDeque<(String, String)>,
}

impl SnapshotCache {
    pub fn new() -> SnapshotCache {
        SnapshotCache::default()
    }

    fn touch(&mut self, key: &(String, String)) {
        if let Some(position) = self.order.iter().position(|existing| existing == key) {
            self.order.remove(position);
        }
        self.order.push_back(key.clone());
    }

    pub fn insert(&mut self, key: (String, String), snapshot: ModelRequestSnapshot) {
        self.entries.insert(key.clone(), Arc::new(snapshot));
        self.touch(&key);
        let session = key.0.clone();
        while self
            .entries
            .keys()
            .filter(|existing| existing.0 == session)
            .count()
            > SNAPSHOT_PER_SESSION_LIMIT
        {
            let Some(position) = self.order.iter().position(|existing| existing.0 == session)
            else {
                break;
            };
            if let Some(oldest) = self.order.remove(position) {
                self.entries.remove(&oldest);
            }
        }
        while self.entries.len() > SNAPSHOT_CACHE_LIMIT {
            let Some(oldest) = self.order.pop_front() else {
                break;
            };
            self.entries.remove(&oldest);
        }
    }

    pub fn get(&mut self, key: &(String, String)) -> Option<&Arc<ModelRequestSnapshot>> {
        if !self.entries.contains_key(key) {
            return None;
        }
        self.touch(key);
        self.entries.get(key)
    }

    pub fn remove(&mut self, key: &(String, String)) {
        self.entries.remove(key);
        if let Some(position) = self.order.iter().position(|existing| existing == key) {
            self.order.remove(position);
        }
    }

    /// Removes `key` only when it still holds `expected`; a newer capture inserted under
    /// the same key after a stale lookup is left intact.
    pub fn remove_if_same(&mut self, key: &(String, String), expected: &Arc<ModelRequestSnapshot>) {
        if self
            .entries
            .get(key)
            .is_some_and(|current| Arc::ptr_eq(current, expected))
        {
            self.remove(key);
        }
    }

    pub fn len(&self) -> usize {
        self.entries.len()
    }

    pub fn is_empty(&self) -> bool {
        self.entries.is_empty()
    }
}

/// Per-(session, branch) snapshot store shared with every runner the harness builds.
pub type SnapshotStore = Arc<Mutex<SnapshotCache>>;

/// Wires `pet-loop`'s request observer to the harness's snapshot store.
pub struct SnapshotObserver {
    snapshots: SnapshotStore,
    store: pet_store::Store,
}

impl SnapshotObserver {
    pub fn into_observer(
        snapshots: SnapshotStore,
        store: pet_store::Store,
    ) -> Arc<dyn pet_loop::RequestObserver> {
        Arc::new(SnapshotObserver { snapshots, store })
    }
}

impl pet_loop::RequestObserver for SnapshotObserver {
    fn observe(
        &self,
        identity: &Identity,
        intent: pet_loop::RequestIntent,
        request: &ProviderRequest,
    ) {
        // Only the main conversation round is a cache-safe prefix: finalization, summary
        // and checkpoint requests withhold tools and would not be the right schema.
        if intent != pet_loop::RequestIntent::Round {
            return;
        }
        // No durable boundary, no labelled snapshot: inserting (0, false) after a failed
        // read would let a cleared prefix look current.
        let Ok((floor, deleted)) = self.store.history_boundary(identity) else {
            return;
        };
        let snapshot = ModelRequestSnapshot {
            provider_id: request.provider_id.clone(),
            model_id: request.model_id.clone(),
            messages: strip_unfinished_tail(&request.messages),
            tools: request.tools.clone(),
            max_tokens: request.max_tokens,
            reasoning_enabled: request.reasoning_enabled,
            source_turn_id: identity.turn_id.clone(),
            identity: identity.clone(),
            captured_at: pet_kernel::time::now_rfc3339_millis(),
            history_floor: floor.max(0) as u64,
            history_deleted: deleted,
        };
        if let Ok(mut cache) = self.snapshots.lock() {
            cache.insert(
                (identity.session_id.clone(), identity.branch_id.clone()),
                snapshot,
            );
        }
    }
}

/// Looks up a snapshot for exactly `(session_id, branch_id)`.
///
/// A snapshot whose copied identity names another session or branch is never returned:
/// the lookup is by pair *and* the identity is checked again, so a branch switch can only
/// produce an explicit fresh fallback, never a cross-branch prefix. A snapshot taken
/// before a history clear/delete is also refused: its captured boundary no longer equals
/// the store's persistent boundary. Mismatched entries are removed rather than kept.
pub(crate) fn lookup_snapshot(
    store: &pet_store::Store,
    snapshots: &SnapshotStore,
    session_id: &str,
    branch_id: &str,
) -> Option<Arc<ModelRequestSnapshot>> {
    let key = (session_id.to_string(), branch_id.to_string());
    let snapshot = {
        let mut cache = snapshots.lock().ok()?;
        Arc::clone(cache.get(&key)?)
    };
    if snapshot.identity.session_id != session_id || snapshot.identity.branch_id != branch_id {
        if let Ok(mut cache) = snapshots.lock() {
            cache.remove_if_same(&key, &snapshot);
        }
        return None;
    }
    let Ok((floor, deleted)) = store.history_boundary(&snapshot.identity) else {
        return None;
    };
    if floor.max(0) as u64 != snapshot.history_floor || deleted != snapshot.history_deleted {
        if let Ok(mut cache) = snapshots.lock() {
            cache.remove_if_same(&key, &snapshot);
        }
        return None;
    }
    Some(snapshot)
}

/// Strips an in-progress assistant tail or an unsettled tool-call group from a request copy.
///
/// A request snapshot must end on a settled boundary (system/user message, or a complete
/// tool-result group answering every call of the assistant message it follows). A partial
/// result group (one result for a multi-call assistant message) is removed as a whole,
/// including the call message, so it can never become a cache prefix.
fn strip_unfinished_tail(messages: &[ChatMessage]) -> Vec<ChatMessage> {
    let mut out = messages.to_vec();
    loop {
        match out.last().map(|message| message.role) {
            Some(Role::Assistant) => {
                out.pop();
            }
            Some(Role::Tool) => {
                let mut tool_start = out.len();
                while tool_start > 0 && out[tool_start - 1].role == Role::Tool {
                    tool_start -= 1;
                }
                let owner = tool_start.checked_sub(1).and_then(|index| {
                    out.get(index).filter(|message| {
                        message.role == Role::Assistant && !message.tool_calls.is_empty()
                    })
                });
                let Some(owner) = owner else {
                    out.truncate(tool_start);
                    continue;
                };
                let calls: BTreeSet<&str> = owner
                    .tool_calls
                    .iter()
                    .map(|call| call.id.as_str())
                    .collect();
                let results: BTreeSet<&str> = out[tool_start..]
                    .iter()
                    .map(|message| message.tool_call_id.as_str())
                    .collect();
                if calls == results {
                    break;
                }
                out.truncate(tool_start - 1);
            }
            Some(Role::System | Role::User) | None => break,
        }
    }
    out
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SideQuestionCache {
    pub used_snapshot: bool,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub source_turn_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub cache_read_tokens: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub cache_write_tokens: Option<u64>,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SideQuestionResult {
    pub side_question_id: String,
    pub status: String,
    pub question: String,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub answer: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub error: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub usage: Option<Usage>,
    pub cache: SideQuestionCache,
}

fn next_side_question_id() -> String {
    let count = SIDE_QUESTION_COUNTER.fetch_add(1, Ordering::SeqCst);
    format!("side:{}-{count}", pet_kernel::time::now_epoch_millis())
}

fn next_event_id() -> String {
    let count = SIDE_EVENT_COUNTER.fetch_add(1, Ordering::SeqCst);
    format!(
        "event:side-{}-{count}",
        pet_kernel::time::now_epoch_millis()
    )
}

fn preview(text: &str) -> String {
    text.chars().take(EVENT_PREVIEW_CHARS).collect()
}

/// The single user message the side request appends to the copied prefix.
pub fn side_prompt(question: &str) -> String {
    format!(
        "{SIDE_QUESTION_SYSTEM_REMINDER}\n\nQuestion: {}",
        question.trim()
    )
}

pub(crate) fn event_identity(harness: &Harness, session_id: &str, branch_id: &str) -> Identity {
    let mut identity = harness.instance_identity();
    // Events always belong to the target branch, never to whichever branch the reused
    // snapshot happened to come from.
    identity.session_id = session_id.to_string();
    identity.branch_id = branch_id.to_string();
    // Side-question events are not turn events: the source turn lives in the payload.
    identity.turn_id = None;
    identity.request_id = None;
    identity.operation_id = None;
    identity
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum EventEmission {
    Published,
    /// The registration predates a committed history cleanup; publishing now would cross
    /// the cleanup watermark and re-expose its question/answer, so the event is skipped.
    Suppressed,
}

/// Publishes one side-question event under the shared history gate.
///
/// A write failure is returned to the caller instead of being logged and swallowed: the
/// caller turns it into a failed structured result and settles the registration as failed.
pub(crate) fn emit_event(
    harness: &Harness,
    cleanup_epoch: u64,
    side_question_id: &str,
    identity: &Identity,
    category: Category,
    payload: Value,
) -> Result<EventEmission, String> {
    let _gate = history_gate_lock(harness);
    if registry_lock_recovering(harness).cleanup_epoch(&identity.session_id) != cleanup_epoch {
        return Ok(EventEmission::Suppressed);
    }
    if matches!(
        category,
        Category::SideQuestionCompleted
            | Category::SideQuestionFailed
            | Category::SideQuestionCancelled
    ) {
        let (floor, deleted) = harness
            .inner
            .store
            .history_boundary(identity)
            .map_err(|error| error.to_string())?;
        if deleted {
            return Ok(EventEmission::Suppressed);
        }
        let floor = floor.max(0) as u64;
        if floor > 0 {
            let records = harness
                .inner
                .store
                .side_question_events_in_branch(identity, side_question_id)
                .map_err(|error| error.to_string())?;
            if records.iter().any(|record| record.row_id <= floor) {
                return Ok(EventEmission::Suppressed);
            }
        }
    }
    let event = NewEvent::new(next_event_id(), category, identity, payload);
    let session = identity.session_id.clone();
    let branch = identity.branch_id.clone();
    let published = harness
        .inner
        .store
        .with_branch_publish_lock(&session, &branch, |gate| {
            let written = gate.append_events(vec![event])?;
            let through = written
                .iter()
                .map(|event| event.sequence)
                .max()
                .filter(|through| *through > 0)
                .ok_or_else(|| {
                    pet_store::StoreError::IllegalState(
                        "side question event append wrote no row".to_string(),
                    )
                })?;
            gate.publish_through(&session, &branch, through)
        })
        .map_err(|error| error.to_string())?;
    if let Some(fanout) = harness.fanout() {
        for event in &published {
            fanout.durable(event);
        }
    }
    Ok(EventEmission::Published)
}

fn result_payload(result: &SideQuestionResult, duration_ms: u64) -> Value {
    let mut payload = json!({
        "sideQuestionId": result.side_question_id,
        "questionPreview": preview(&result.question),
        "status": result.status,
        "cache": {
            "usedSnapshot": result.cache.used_snapshot,
            "sourceTurnId": result.cache.source_turn_id,
            "cacheReadTokens": result.cache.cache_read_tokens,
            "cacheWriteTokens": result.cache.cache_write_tokens,
        },
        "durationMs": duration_ms,
    });
    if let Some(answer) = &result.answer {
        payload["answerPreview"] = json!(preview(answer));
    }
    if let Some(error) = &result.error {
        payload["error"] = json!(error);
    }
    if let Some(usage) = &result.usage {
        payload["usage"] = serde_json::to_value(usage).unwrap_or(Value::Null);
    }
    payload
}

fn started_payload(side_question_id: &str, question: &str, cache: &SideQuestionCache) -> Value {
    json!({
        "sideQuestionId": side_question_id,
        "questionPreview": preview(question),
        "status": "started",
        "cache": {
            "usedSnapshot": cache.used_snapshot,
            "sourceTurnId": cache.source_turn_id,
            "cacheReadTokens": Value::Null,
            "cacheWriteTokens": Value::Null,
        },
        "durationMs": 0,
    })
}

pub(crate) fn category_for_status(status: &str) -> Category {
    match status {
        STATUS_COMPLETED => Category::SideQuestionCompleted,
        STATUS_CANCELLED => Category::SideQuestionCancelled,
        _ => Category::SideQuestionFailed,
    }
}

fn side_question_request_id(side_question_id: &str) -> String {
    let digest = pet_kernel::canonical::sha256_digest(side_question_id.as_bytes());
    let hex = digest.strip_prefix("sha256:").unwrap_or(&digest);
    format!("request:side-{hex}")
}

pub(crate) fn build_request(
    harness: &Harness,
    snapshot: Option<&ModelRequestSnapshot>,
    question: &str,
    side_question_id: &str,
) -> ProviderRequest {
    let request_id = side_question_request_id(side_question_id);
    match snapshot {
        Some(snapshot) => {
            let mut messages = snapshot.messages.clone();
            messages.push(ChatMessage::new(Role::User, side_prompt(question)));
            ProviderRequest {
                request_id,
                provider_id: snapshot.provider_id.clone(),
                model_id: snapshot.model_id.clone(),
                messages,
                tools: snapshot.tools.clone(),
                max_tokens: snapshot.max_tokens,
                reasoning_enabled: snapshot.reasoning_enabled,
                attempts_remaining: 1,
                deadline_ms: None,
            }
        }
        None => {
            let provider = &harness.inner.provider;
            let configured = harness.inner.config.loop_config.model_id.trim();
            let model_id = if configured.is_empty() {
                provider.default_model_id().trim().to_string()
            } else {
                configured.to_string()
            };
            let max_tokens = harness
                .inner
                .config
                .loop_config
                .max_output_tokens
                .or_else(|| {
                    provider
                        .model_limits()
                        .map(|limits| limits.max_output_tokens)
                })
                .unwrap_or(1024)
                .max(1);
            let system = crate::system_prompt_for(&pet_kernel::paths::display_path(
                &harness.inner.config.workspace,
            ));
            let messages = vec![
                ChatMessage::new(Role::System, system),
                ChatMessage::new(Role::User, side_prompt(question)),
            ];
            ProviderRequest {
                request_id,
                provider_id: provider.provider_id().to_string(),
                model_id,
                messages,
                // No snapshot: the fresh build offers no tools at all, which makes side
                // effects impossible by construction.
                tools: Vec::new(),
                max_tokens,
                reasoning_enabled: false,
                attempts_remaining: 1,
                deadline_ms: None,
            }
        }
    }
}

fn chosen_usage(outcome: &Usage, sink: &Usage) -> Option<Usage> {
    if outcome.is_measured() {
        Some(outcome.clone())
    } else if sink.is_measured() {
        Some(sink.clone())
    } else {
        None
    }
}

/// Cheap global-capacity precheck that runs before any branch resolution.
pub(crate) fn precheck_capacity(
    harness: &Harness,
    session_id: &str,
    branch_id: Option<&str>,
    requested_id: Option<&str>,
) -> Result<(), RpcFault> {
    let registry =
        harness.inner.side_questions.lock().map_err(|_| {
            RpcFault::new(RpcCode::InternalError, "side question registry is poisoned")
        })?;
    let result = registry.precheck_capacity(session_id, branch_id, requested_id);
    drop(registry);
    result?;
    pet_kernel::failpoint::hit(&capacity_precheck_seam(requested_id));
    Ok(())
}

/// Serialises a committed history clear/delete with side-question terminal decisions and
/// event publication. When the store commit succeeds, the session cleanup epoch advances
/// and still-running side questions are cancelled before the gate releases.
pub(crate) fn coordinate_history_cleanup<T>(
    harness: &Harness,
    session_id: &str,
    commit: impl FnOnce() -> Result<T, pet_store::StoreError>,
) -> Result<T, pet_store::StoreError> {
    let _gate = history_gate_lock(harness);
    let committed = commit()?;
    registry_lock_recovering(harness).record_history_cleanup(session_id);
    Ok(committed)
}

/// Registers an in-flight side question under `side_question_id` (caller-supplied when
/// `requested_id` is given, generated otherwise) and returns the prepared run.
pub(crate) fn prepare_side_question(
    harness: &Harness,
    session_id: &str,
    branch_id: &str,
    question: &str,
    token: CancelToken,
    requested_id: Option<&str>,
) -> Result<PreparedSideQuestion, RpcFault> {
    let question = question.trim().to_string();
    let scope = event_identity(harness, session_id, branch_id);
    let mut registry =
        harness.inner.side_questions.lock().map_err(|_| {
            RpcFault::new(RpcCode::InternalError, "side question registry is poisoned")
        })?;
    let reservation = registry.reserve_with(
        session_id,
        branch_id,
        token.clone(),
        requested_id,
        &mut |candidate| {
            harness
                .inner
                .store
                .side_question_scope_has_event(&scope, candidate)
        },
        false,
    )?;
    drop(registry);
    let side_question_id = reservation.side_question_id;
    let registration_id = reservation.registration_id;
    let pre_cancelled = reservation.pre_cancelled;
    let cleanup_epoch = reservation.cleanup_epoch;
    let claim = if pre_cancelled {
        None
    } else {
        Some(RegistrationClaim::new(
            harness,
            &side_question_id,
            registration_id,
        ))
    };
    Ok(PreparedSideQuestion {
        side_question_id,
        session_id: session_id.to_string(),
        branch_id: branch_id.to_string(),
        question,
        token,
        registration_id,
        pre_cancelled,
        cleanup_epoch,
        claim,
    })
}

pub(crate) fn prepare_side_conversation(
    harness: &Harness,
    session_id: &str,
    branch_id: &str,
    question: &str,
    token: CancelToken,
    requested_id: Option<&str>,
    resume: bool,
) -> Result<PreparedSideQuestion, RpcFault> {
    if question.trim().is_empty() {
        return Err(RpcFault::new(
            RpcCode::InvalidParams,
            "side conversation question must not be empty",
        ));
    }
    if resume && requested_id.is_none() {
        return Err(RpcFault::new(
            RpcCode::InvalidParams,
            "a side conversation resume needs its id",
        ));
    }
    let scope = event_identity(harness, session_id, branch_id);
    let mut registry =
        harness.inner.side_questions.lock().map_err(|_| {
            RpcFault::new(RpcCode::InternalError, "side question registry is poisoned")
        })?;
    let reservation = registry.reserve_with(
        session_id,
        branch_id,
        token.clone(),
        requested_id,
        &mut |candidate| {
            harness
                .inner
                .store
                .side_question_scope_has_event(&scope, candidate)
        },
        resume,
    )?;
    drop(registry);
    let claim = if reservation.pre_cancelled {
        None
    } else {
        Some(RegistrationClaim::new(
            harness,
            &reservation.side_question_id,
            reservation.registration_id,
        ))
    };
    Ok(PreparedSideQuestion {
        side_question_id: reservation.side_question_id,
        session_id: session_id.to_string(),
        branch_id: branch_id.to_string(),
        question: question.trim().to_string(),
        token,
        registration_id: reservation.registration_id,
        pre_cancelled: reservation.pre_cancelled,
        cleanup_epoch: reservation.cleanup_epoch,
        claim,
    })
}

fn registry_lock_recovering(harness: &Harness) -> std::sync::MutexGuard<'_, Registry> {
    harness
        .inner
        .side_questions
        .lock()
        .unwrap_or_else(|poison| poison.into_inner())
}

pub(crate) fn decide_final_status(
    harness: &Harness,
    side_question_id: &str,
    registration_id: u64,
    candidate: &str,
) -> String {
    let _gate = history_gate_lock(harness);
    registry_lock_recovering(harness).decide_final(side_question_id, registration_id, candidate)
}

pub(crate) fn force_final_status(
    harness: &Harness,
    side_question_id: &str,
    registration_id: u64,
    status: &str,
) {
    let _gate = history_gate_lock(harness);
    registry_lock_recovering(harness).override_terminal_status(
        side_question_id,
        registration_id,
        status,
    );
}

fn failed_result(
    side_question_id: String,
    question: String,
    error: String,
    usage: Option<Usage>,
    cache: SideQuestionCache,
) -> SideQuestionResult {
    SideQuestionResult {
        side_question_id,
        status: STATUS_FAILED.to_string(),
        question,
        answer: None,
        error: Some(error),
        usage,
        cache,
    }
}

fn finish_registration(
    harness: &Harness,
    side_question_id: &str,
    registration_id: u64,
    status: &str,
) {
    registry_lock_recovering(harness).finish(side_question_id, registration_id, status);
}

fn abort_registration(harness: &Harness, side_question_id: &str, registration_id: u64) {
    registry_lock_recovering(harness).abort(side_question_id, registration_id);
}

/// Clears the active registration however `run_side_question` ends, including a panic.
pub(crate) struct SideQuestionGuard {
    harness: Harness,
    side_question_id: String,
    registration_id: u64,
    completed: bool,
}

impl SideQuestionGuard {
    pub(crate) fn complete(&mut self, status: &str) {
        finish_registration(
            &self.harness,
            &self.side_question_id,
            self.registration_id,
            status,
        );
        self.completed = true;
    }
}

impl Drop for SideQuestionGuard {
    fn drop(&mut self) {
        if !self.completed {
            abort_registration(&self.harness, &self.side_question_id, self.registration_id);
        }
    }
}

/// Owns the cleanup responsibility for one active registration while a prepared value
/// or an unpolled run future is merely held. Polling the run transfers this claim into
/// [`SideQuestionGuard`] keyed by the same registration generation; dropping the
/// prepared value first releases the active slot instead of leaking it.
struct RegistrationClaim {
    harness: Harness,
    side_question_id: String,
    registration_id: u64,
    armed: bool,
}

impl RegistrationClaim {
    fn new(harness: &Harness, side_question_id: &str, registration_id: u64) -> Self {
        RegistrationClaim {
            harness: harness.clone(),
            side_question_id: side_question_id.to_string(),
            registration_id,
            armed: true,
        }
    }

    fn transfer(&mut self) -> SideQuestionGuard {
        self.armed = false;
        SideQuestionGuard {
            harness: self.harness.clone(),
            side_question_id: self.side_question_id.clone(),
            registration_id: self.registration_id,
            completed: false,
        }
    }
}

impl Drop for RegistrationClaim {
    fn drop(&mut self) {
        if self.armed {
            abort_registration(&self.harness, &self.side_question_id, self.registration_id);
        }
    }
}

impl PreparedSideQuestion {
    pub(crate) fn take_run_guard(&mut self, harness: &Harness) -> SideQuestionGuard {
        match self.claim.as_mut() {
            Some(claim) => claim.transfer(),
            None => SideQuestionGuard {
                harness: harness.clone(),
                side_question_id: self.side_question_id.clone(),
                registration_id: self.registration_id,
                completed: false,
            },
        }
    }
}

/// Runs one prepared side question and always clears its active registration.
///
/// Ownership of the active registration transfers from the prepared value to the async
/// guard on the first poll, keyed by registration generation, so dropping an unpolled
/// run cleans up through the prepared claim and a polled run finishes exactly once.
pub(crate) async fn run_side_question(
    harness: &Harness,
    mut prepared: PreparedSideQuestion,
) -> SideQuestionResult {
    let mut guard = prepared.take_run_guard(harness);
    let result = execute_side_question(harness, &prepared).await;
    guard.complete(&result.status);
    result
}

/// Runs one side question against the latest cache-safe snapshot for `(session_id, branch_id)`.
///
/// Never writes a user or assistant message to the main conversation. Emits its own
/// `side_question_*` events (best effort) on the target branch and returns the structured
/// result. A missing or mismatched snapshot falls back to a fresh context build.
pub(crate) async fn ask_side_question(
    harness: &Harness,
    session_id: &str,
    branch_id: &str,
    question: &str,
    cancel: CancelToken,
) -> SideQuestionResult {
    match prepare_side_question(harness, session_id, branch_id, question, cancel, None) {
        Ok(prepared) => run_side_question(harness, prepared).await,
        Err(fault) => SideQuestionResult {
            side_question_id: next_side_question_id(),
            status: STATUS_FAILED.to_string(),
            question: question.trim().to_string(),
            answer: None,
            error: Some(fault.message),
            usage: None,
            cache: SideQuestionCache {
                used_snapshot: false,
                source_turn_id: None,
                cache_read_tokens: None,
                cache_write_tokens: None,
            },
        },
    }
}

/// Cancels one in-flight side question by id, verifying its session/branch ownership.
///
/// Unknown ids and finished requests are real business statuses (`not_found` /
/// `already_finished`), never a fake success. A mismatch between the named
/// session/branch and the registered owner is refused with `-32602`
/// (`data.reason = "side_question_mismatch"`).
pub(crate) fn cancel_side_question(
    harness: &Harness,
    session_id: &str,
    side_question_id: &str,
    branch_id: Option<&str>,
) -> Result<SideQuestionCancelResult, RpcFault> {
    let mut registry =
        harness.inner.side_questions.lock().map_err(|_| {
            RpcFault::new(RpcCode::InternalError, "side question registry is poisoned")
        })?;
    let result = registry.cancel(session_id, side_question_id, branch_id)?;
    if result.status != CANCEL_STATUS_NOT_FOUND {
        return Ok(result);
    }
    // Unknown to the in-memory registry (evicted, or after a restart): persistent events
    // tell whether this identity already finished. A finished request answers with its
    // durable terminal status instead of leaving a tombstone that a later request in
    // another scope would consume; even a started-only leftover must not be tombstoned
    // into killing a new request, so the tombstone recorded above is withdrawn.
    let identity = event_identity(
        harness,
        session_id,
        branch_id.unwrap_or(crate::branch_resolution::DEFAULT_BRANCH),
    );
    let records = match branch_id {
        Some(_) => harness
            .inner
            .store
            .side_question_events_in_branch(&identity, side_question_id),
        None => harness
            .inner
            .store
            .side_question_events_in_session(&identity, side_question_id),
    };
    let records = match records {
        Ok(records) => records,
        Err(error) => {
            registry.remove_pre_cancel(session_id, side_question_id, branch_id);
            return Err(crate::store_error(error));
        }
    };
    if records.is_empty() {
        return Ok(result);
    }
    registry.remove_pre_cancel(session_id, side_question_id, branch_id);
    let terminal = records.iter().rev().find(|record| {
        matches!(
            record.status.as_str(),
            STATUS_COMPLETED | STATUS_FAILED | STATUS_CANCELLED
        )
    });
    match terminal {
        Some(record) => Ok(SideQuestionCancelResult {
            session_id: session_id.to_string(),
            side_question_id: side_question_id.to_string(),
            branch_id: Some(record.branch_id.clone()),
            status: CANCEL_STATUS_ALREADY_FINISHED.to_string(),
            cancel_requested: false,
            already_requested: false,
            final_status: Some(record.status.clone()),
        }),
        None => Ok(result),
    }
}

/// Cancels one exact registration by its per-process generation.
///
/// Used by connection teardown: the visible `sideQuestionId` alone cannot identify the
/// request because a finished id can later be reused; only the generation can.
pub(crate) fn cancel_side_question_registration(
    harness: &Harness,
    session_id: &str,
    side_question_id: &str,
    branch_id: Option<&str>,
    registration_id: u64,
) -> bool {
    registry_lock_recovering(harness).cancel_registration(
        session_id,
        side_question_id,
        branch_id,
        registration_id,
    )
}

/// Wraps a future so an unwind escaping one poll becomes a returned panic payload instead
/// of aborting the caller task. No new dependency is needed: std's `catch_unwind` around
/// `Future::poll` is enough because the future is dropped after the panic.
struct CatchUnwind<F> {
    future: F,
}

impl<F: Future + Unpin> Future for CatchUnwind<F> {
    type Output = Result<F::Output, Box<dyn Any + Send>>;

    fn poll(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Self::Output> {
        let future = Pin::new(&mut self.future);
        match std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| future.poll(cx))) {
            Ok(Poll::Pending) => Poll::Pending,
            Ok(Poll::Ready(output)) => Poll::Ready(Ok(output)),
            Err(payload) => Poll::Ready(Err(payload)),
        }
    }
}

fn panic_payload_text(payload: Box<dyn Any + Send>) -> String {
    if let Some(text) = payload.downcast_ref::<&str>() {
        (*text).to_string()
    } else if let Some(text) = payload.downcast_ref::<String>() {
        text.clone()
    } else {
        "non-string panic payload".to_string()
    }
}

async fn execute_side_question(
    harness: &Harness,
    prepared: &PreparedSideQuestion,
) -> SideQuestionResult {
    let question = prepared.question.clone();
    let side_question_id = prepared.side_question_id.clone();
    let started = Instant::now();
    let empty = question.is_empty();
    let pre_cancelled = prepared.pre_cancelled || prepared.token.is_cancelled();
    // A pre-cancelled request never reads the snapshot cache (no lock, no LRU touch).
    let snapshot = if pre_cancelled {
        None
    } else {
        lookup_snapshot(
            &harness.inner.store,
            &harness.inner.side_snapshots,
            &prepared.session_id,
            &prepared.branch_id,
        )
    };
    let identity = event_identity(harness, &prepared.session_id, &prepared.branch_id);
    let mut cache = SideQuestionCache {
        used_snapshot: snapshot.is_some(),
        source_turn_id: snapshot
            .as_ref()
            .and_then(|snapshot| snapshot.source_turn_id.clone()),
        cache_read_tokens: None,
        cache_write_tokens: None,
    };

    if !empty {
        if let Err(error) = emit_event(
            harness,
            prepared.cleanup_epoch,
            &side_question_id,
            &identity,
            Category::SideQuestionStarted,
            started_payload(&side_question_id, &question, &cache),
        ) {
            force_final_status(
                harness,
                &side_question_id,
                prepared.registration_id,
                STATUS_FAILED,
            );
            return failed_result(
                side_question_id,
                question,
                format!("side_question_event_write_failed: {error}"),
                None,
                cache,
            );
        }
    }
    let (candidate_status, candidate_answer, candidate_error, candidate_usage): (
        String,
        Option<String>,
        Option<String>,
        Option<Usage>,
    ) = if pre_cancelled {
        (
            STATUS_CANCELLED.to_string(),
            None,
            Some("cancelled".to_string()),
            None,
        )
    } else if empty {
        (
            STATUS_FAILED.to_string(),
            None,
            Some("side_question_empty_question".to_string()),
            None,
        )
    } else {
        let request = build_request(harness, snapshot.as_deref(), &question, &side_question_id);
        let provider = Arc::clone(&harness.inner.provider);
        let mut sink = RecordingSink::default();
        let cancel = prepared.token.clone();
        let child = cancel.child();
        // The provider owns the child token and honours cancellation itself (contract:
        // callers stop the request rather than dropping the stream). Awaiting it keeps the
        // adapter's own cancellation/cleanup path in the loop. A provider panic is caught
        // and converted to one failed structured result instead of unwinding the RPC task.
        let outcome = CatchUnwind {
            future: provider.stream(request, &mut sink, child),
        }
        .await;
        match outcome {
            Err(payload) => (
                STATUS_FAILED.to_string(),
                None,
                Some(format!("provider_panic: {}", panic_payload_text(payload))),
                None,
            ),
            Ok(Err(error)) => {
                let usage = sink.usage.is_measured().then(|| sink.usage.clone());
                if cancel.is_cancelled() || matches!(error.class, ProviderErrorClass::Cancelled) {
                    (
                        STATUS_CANCELLED.to_string(),
                        None,
                        Some("cancelled".to_string()),
                        usage,
                    )
                } else {
                    (
                        STATUS_FAILED.to_string(),
                        None,
                        Some(format!("{:?}: {}", error.class, error.message)),
                        usage,
                    )
                }
            }
            Ok(Ok(outcome)) => {
                let usage = chosen_usage(&outcome.usage, &sink.usage);
                if cancel.is_cancelled() {
                    (
                        STATUS_CANCELLED.to_string(),
                        None,
                        Some("cancelled".to_string()),
                        usage,
                    )
                } else if !outcome.tool_calls.is_empty() || !sink.tool_calls.is_empty() {
                    (
                        STATUS_FAILED.to_string(),
                        None,
                        Some(SIDE_QUESTION_TOOLS_DENIED.to_string()),
                        usage,
                    )
                } else {
                    let text = if sink.text.is_empty() {
                        outcome.text.clone()
                    } else {
                        sink.text.clone()
                    };
                    if text.trim().is_empty() {
                        (
                            STATUS_FAILED.to_string(),
                            None,
                            Some("empty_answer".to_string()),
                            usage,
                        )
                    } else {
                        (STATUS_COMPLETED.to_string(), Some(text), None, usage)
                    }
                }
            }
        }
    };

    pet_kernel::failpoint::hit(&format!("{SIDE_QUESTION_BEFORE_SETTLE}:{side_question_id}"));
    // One authoritative terminal decision: a cancel that won the registry before this
    // point forces `cancelled`; once finalized, a later cancel can only observe it.
    let authoritative = decide_final_status(
        harness,
        &side_question_id,
        prepared.registration_id,
        &candidate_status,
    );
    let (status, answer, error, usage) = if authoritative == candidate_status {
        (
            candidate_status,
            candidate_answer,
            candidate_error,
            candidate_usage,
        )
    } else {
        let error = if authoritative == STATUS_CANCELLED {
            "cancelled".to_string()
        } else {
            authoritative.clone()
        };
        (authoritative, None, Some(error), candidate_usage)
    };

    if let Some(usage) = &usage {
        cache.cache_read_tokens = usage.cached_input_tokens;
        cache.cache_write_tokens = usage.cache_write_tokens;
    }

    let result = SideQuestionResult {
        side_question_id,
        status,
        question,
        answer,
        error,
        usage,
        cache,
    };
    pet_kernel::failpoint::hit(SIDE_QUESTION_AFTER_FINALIZE_DECISION);
    pet_kernel::failpoint::hit(&format!(
        "{SIDE_QUESTION_AFTER_FINALIZE_DECISION}:{}",
        result.side_question_id
    ));
    let duration_ms = started.elapsed().as_millis() as u64;
    match emit_event(
        harness,
        prepared.cleanup_epoch,
        &result.side_question_id,
        &identity,
        category_for_status(&result.status),
        result_payload(&result, duration_ms),
    ) {
        Ok(_) => result,
        Err(error) => {
            let failure_error = format!("side_question_event_write_failed: {error}");
            force_final_status(
                harness,
                &result.side_question_id,
                prepared.registration_id,
                STATUS_FAILED,
            );
            let failed = failed_result(
                result.side_question_id.clone(),
                result.question.clone(),
                failure_error,
                result.usage.clone(),
                result.cache.clone(),
            );
            // Best effort: record the authoritative failure as its own terminal event.
            // Even if this second append is refused too, the caller gets the failed result.
            let _ = emit_event(
                harness,
                prepared.cleanup_epoch,
                &failed.side_question_id,
                &identity,
                Category::SideQuestionFailed,
                result_payload(&failed, duration_ms),
            );
            failed
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn message(role: Role, text: &str) -> ChatMessage {
        ChatMessage::new(role, text)
    }

    #[test]
    fn the_side_prompt_denies_tools_and_promises_nothing() {
        let prompt = side_prompt("what does idempotent mean?");
        assert!(prompt.contains("side question"));
        assert!(prompt.contains("one response"));
        assert!(prompt.contains("not interrupted"));
        assert!(prompt.contains("already visible"));
        assert!(prompt.contains("Do not call tools"));
        assert!(prompt.contains("say so"));
        assert!(prompt.contains("what does idempotent mean?"));
    }

    #[test]
    fn unfinished_tails_are_stripped_but_settled_tool_pairs_stay() {
        let mut call = ChatMessage::new(Role::Assistant, "").with_tool_calls(vec![
            pet_kernel::ports::WireToolCall {
                id: "call:1".to_string(),
                name: "fs.write".to_string(),
                arguments: "{}".to_string(),
            },
        ]);
        call.text = "calling".to_string();
        let messages = vec![
            message(Role::System, "system"),
            message(Role::User, "hello"),
            call.clone(),
            message(Role::Tool, "ok").answering("call:1"),
        ];
        let settled = strip_unfinished_tail(&messages);
        assert_eq!(settled.len(), 4, "a paired tool result is a settled tail");

        let mut trailing_assistant = messages.clone();
        trailing_assistant.push(message(Role::Assistant, "in progress"));
        assert_eq!(strip_unfinished_tail(&trailing_assistant).len(), 4);

        let unpaired = vec![
            message(Role::System, "system"),
            message(Role::User, "hello"),
            call,
            message(Role::Tool, "orphan").answering("call:missing"),
        ];
        assert_eq!(strip_unfinished_tail(&unpaired).len(), 2);
    }

    #[test]
    fn a_partial_multi_tool_result_tail_is_removed_as_one_unsettled_group() {
        let call = ChatMessage::new(Role::Assistant, "calling two").with_tool_calls(vec![
            pet_kernel::ports::WireToolCall {
                id: "call:a".to_string(),
                name: "fs.read".to_string(),
                arguments: "{}".to_string(),
            },
            pet_kernel::ports::WireToolCall {
                id: "call:b".to_string(),
                name: "fs.read".to_string(),
                arguments: "{}".to_string(),
            },
        ]);
        let partial = vec![
            message(Role::System, "system"),
            message(Role::User, "hello"),
            call.clone(),
            message(Role::Tool, "only a").answering("call:a"),
        ];
        assert_eq!(
            strip_unfinished_tail(&partial).len(),
            2,
            "one result for a two-call group leaves the whole group unsettled"
        );

        let complete = vec![
            message(Role::System, "system"),
            message(Role::User, "hello"),
            call,
            message(Role::Tool, "a").answering("call:a"),
            message(Role::Tool, "b").answering("call:b"),
        ];
        assert_eq!(
            strip_unfinished_tail(&complete).len(),
            5,
            "a fully answered multi-call group is a settled boundary"
        );

        let partial_after_settled = vec![
            message(Role::System, "system"),
            message(Role::User, "hello"),
            message(Role::Assistant, "earlier answer"),
            message(Role::User, "follow up"),
            MessageWithCalls::call(),
            message(Role::Tool, "only first").answering("call:a"),
        ];
        assert_eq!(
            strip_unfinished_tail(&partial_after_settled).len(),
            4,
            "only the unsettled trailing group is removed"
        );
    }

    struct MessageWithCalls;
    impl MessageWithCalls {
        fn call() -> ChatMessage {
            ChatMessage::new(Role::Assistant, "calling two").with_tool_calls(vec![
                pet_kernel::ports::WireToolCall {
                    id: "call:a".to_string(),
                    name: "fs.read".to_string(),
                    arguments: "{}".to_string(),
                },
                pet_kernel::ports::WireToolCall {
                    id: "call:b".to_string(),
                    name: "fs.read".to_string(),
                    arguments: "{}".to_string(),
                },
            ])
        }
    }

    fn snapshot_for(session: &str, branch: &str) -> ModelRequestSnapshot {
        ModelRequestSnapshot {
            provider_id: "test".to_string(),
            model_id: "test-model".to_string(),
            messages: vec![message(Role::User, &format!("{branch} context"))],
            tools: Vec::new(),
            max_tokens: 100,
            reasoning_enabled: false,
            source_turn_id: Some(format!("turn:{branch}")),
            identity: Identity::new(
                "profile:test",
                "instance:test",
                1,
                "backend:local-harness",
                session,
                branch,
            ),
            captured_at: pet_kernel::time::now_rfc3339_millis(),
            history_floor: 0,
            history_deleted: false,
        }
    }

    #[test]
    fn a_snapshot_from_another_branch_is_never_returned() {
        let root = std::env::temp_dir().join(format!(
            "pet-side-snapshot-unit-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let durable = pet_store::Store::open(pet_store::StoreOptions::new(
            &root,
            "profile:test",
            "instance:test",
            1,
        ))
        .expect("durable store opens");
        let store: SnapshotStore = Arc::new(Mutex::new(SnapshotCache::new()));
        let snapshot = snapshot_for("session:test", "branch:alpha");
        // Stored under alpha's key: alpha finds it, beta never does.
        store.lock().expect("store lock").insert(
            ("session:test".to_string(), "branch:alpha".to_string()),
            snapshot.clone(),
        );
        assert!(lookup_snapshot(&durable, &store, "session:test", "branch:alpha").is_some());
        assert!(lookup_snapshot(&durable, &store, "session:test", "branch:beta").is_none());

        // Even a corrupt entry keyed for beta but carrying alpha's identity is refused and
        // removed rather than kept in the bounded cache.
        store.lock().expect("store lock").insert(
            ("session:test".to_string(), "branch:beta".to_string()),
            snapshot,
        );
        assert!(
            lookup_snapshot(&durable, &store, "session:test", "branch:beta").is_none(),
            "a snapshot whose identity names another branch must never be reused"
        );
        let mut cache = store.lock().expect("store lock");
        assert!(
            cache
                .get(&("session:test".to_string(), "branch:beta".to_string()))
                .is_none(),
            "a mismatched snapshot is evicted, not left cached"
        );
        assert_eq!(cache.len(), 1);
        drop(cache);
        drop(durable);
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn snapshot_cache_evicts_oldest_for_one_session_and_tracks_recent_use() {
        let mut cache = SnapshotCache::new();
        let key = |branch: &str| ("session:lru".to_string(), branch.to_string());
        for index in 0..SNAPSHOT_PER_SESSION_LIMIT {
            let branch = format!("branch:b{index}");
            cache.insert(key(&branch), snapshot_for("session:lru", &branch));
        }
        assert_eq!(cache.len(), SNAPSHOT_PER_SESSION_LIMIT);

        // A lookup refreshes the entry, so the next eviction takes the next-oldest branch.
        assert!(cache.get(&key("branch:b0")).is_some());
        cache.insert(key("branch:b4"), snapshot_for("session:lru", "branch:b4"));
        assert_eq!(cache.len(), SNAPSHOT_PER_SESSION_LIMIT);
        assert!(
            cache.get(&key("branch:b1")).is_none(),
            "the least recently used branch is evicted first"
        );
        for branch in ["branch:b0", "branch:b2", "branch:b3", "branch:b4"] {
            assert!(cache.get(&key(branch)).is_some(), "{branch} stays cached");
        }

        // Another session has its own per-session budget.
        let other = ("session:other".to_string(), "branch:x".to_string());
        cache.insert(other.clone(), snapshot_for("session:other", "branch:x"));
        assert_eq!(cache.len(), SNAPSHOT_PER_SESSION_LIMIT + 1);
        assert!(cache.get(&other).is_some());
    }

    #[test]
    fn snapshot_cache_bounds_total_entries_across_sessions() {
        let mut cache = SnapshotCache::new();
        let sessions = SNAPSHOT_CACHE_LIMIT / SNAPSHOT_PER_SESSION_LIMIT + 1;
        for session in 0..sessions {
            let session_id = format!("session:g{session}");
            for branch in 0..SNAPSHOT_PER_SESSION_LIMIT {
                let branch_id = format!("branch:b{branch}");
                cache.insert(
                    (session_id.clone(), branch_id.clone()),
                    snapshot_for(&session_id, &branch_id),
                );
            }
        }
        assert_eq!(cache.len(), SNAPSHOT_CACHE_LIMIT);
        assert!(
            cache
                .get(&("session:g0".to_string(), "branch:b0".to_string()))
                .is_none(),
            "global LRU evicted the oldest session's entries"
        );
        assert!(cache
            .get(&("session:g0".to_string(), "branch:b3".to_string()))
            .is_none());
        assert!(cache
            .get(&(
                format!("session:g{}", sessions - 1),
                format!("branch:b{}", SNAPSHOT_PER_SESSION_LIMIT - 1),
            ))
            .is_some());
    }

    #[test]
    fn side_question_request_id_is_namespaced_deterministic_and_distinct() {
        let short_c = side_question_request_id("ab:c");
        let short_d = side_question_request_id("ab:d");
        let long = side_question_request_id("side:caller-supplied");
        for (id, request_id) in [
            ("ab:c", &short_c),
            ("ab:d", &short_d),
            ("side:caller-supplied", &long),
        ] {
            assert!(
                pet_kernel::is_namespaced_id(request_id),
                "{id} produced an invalid request id: {request_id}"
            );
        }
        assert_eq!(short_c, side_question_request_id("ab:c"));
        assert_ne!(short_c, short_d);
        assert_ne!(short_c, long);
    }

    #[test]
    fn registry_finalization_is_the_single_terminal_decision() {
        let mut registry = Registry::default();

        // Finalize first, then cancel: cancel observes the decided status and never
        // signals the token.
        let token = CancelToken::new();
        let reserved = registry
            .reserve("session:s", "branch:b", token.clone(), Some("side:final"))
            .expect("reserve");
        let id = reserved.side_question_id;
        let registration = reserved.registration_id;
        assert_eq!(
            registry.decide_final(&id, registration, STATUS_COMPLETED),
            STATUS_COMPLETED
        );
        let cancel = registry
            .cancel("session:s", &id, Some("branch:b"))
            .expect("cancel while finalizing");
        assert_eq!(cancel.status, CANCEL_STATUS_ALREADY_FINISHED);
        assert!(!cancel.cancel_requested);
        assert!(!cancel.already_requested);
        assert_eq!(cancel.final_status.as_deref(), Some(STATUS_COMPLETED));
        assert!(
            !token.is_cancelled(),
            "finalizing token must not be cancelled"
        );
        assert_eq!(
            registry.decide_final(&id, registration, STATUS_FAILED),
            STATUS_COMPLETED,
            "the recorded terminal decision is idempotent"
        );
        registry.finish(&id, registration, STATUS_COMPLETED);
        let late = registry
            .cancel("session:s", &id, None)
            .expect("late cancel");
        assert_eq!(late.status, CANCEL_STATUS_ALREADY_FINISHED);
        assert_eq!(late.final_status.as_deref(), Some(STATUS_COMPLETED));

        // Cancel first (while running), then finalize: cancellation is authoritative even
        // though the provider produced a completed candidate.
        let token = CancelToken::new();
        let reserved = registry
            .reserve(
                "session:s",
                "branch:b",
                token.clone(),
                Some("side:cancel-first"),
            )
            .expect("reserve");
        let id = reserved.side_question_id;
        let registration = reserved.registration_id;
        let cancel = registry
            .cancel("session:s", &id, Some("branch:b"))
            .expect("cancel");
        assert_eq!(cancel.status, CANCEL_STATUS_REQUESTED);
        assert!(cancel.cancel_requested);
        assert!(!cancel.already_requested);
        let repeated = registry
            .cancel("session:s", &id, Some("branch:b"))
            .expect("repeat");
        assert_eq!(repeated.status, CANCEL_STATUS_REQUESTED);
        assert!(repeated.already_requested);
        assert_eq!(
            registry.decide_final(&id, registration, STATUS_COMPLETED),
            STATUS_CANCELLED,
            "a cancel that won before finalization forces cancelled"
        );
        assert_eq!(
            registry.decide_final(&id, registration, STATUS_COMPLETED),
            STATUS_CANCELLED
        );
        let after = registry
            .cancel("session:s", &id, None)
            .expect("cancel after finalize");
        assert_eq!(after.status, CANCEL_STATUS_ALREADY_FINISHED);
        assert_eq!(after.final_status.as_deref(), Some(STATUS_CANCELLED));
        registry.finish(&id, registration, STATUS_CANCELLED);
    }

    #[test]
    fn registry_registration_generation_blocks_stale_connection_cancel() {
        let mut registry = Registry::default();
        let first_token = CancelToken::new();
        let first_reserved = registry
            .reserve("session:s", "branch:b", first_token, Some("side:reuse"))
            .expect("first reserve");
        let id = first_reserved.side_question_id;
        let first_registration = first_reserved.registration_id;
        registry.finish(&id, first_registration, STATUS_COMPLETED);
        // Simulate the bounded finished ledger evicting the id so it becomes reusable.
        registry.finished.clear();

        let second_token = CancelToken::new();
        let second_reserved = registry
            .reserve(
                "session:s",
                "branch:b",
                second_token.clone(),
                Some("side:reuse"),
            )
            .expect("reused reserve");
        let second_id = second_reserved.side_question_id;
        let second_registration = second_reserved.registration_id;
        assert_eq!(second_id, id);
        assert_ne!(first_registration, second_registration);
        assert!(
            !registry.cancel_registration("session:s", &id, Some("branch:b"), first_registration),
            "an old registration generation must not match the reused id"
        );
        assert!(!second_token.is_cancelled());
        assert!(
            !registry.cancel_registration(
                "session:s",
                &id,
                Some("branch:b"),
                second_registration + 10_000
            ),
            "an unknown generation is a no-op"
        );
        assert!(registry.cancel_registration(
            "session:s",
            &id,
            Some("branch:b"),
            second_registration
        ));
        assert!(
            second_token.is_cancelled(),
            "the current registration's own connection can still cancel it"
        );
        registry.finish(&id, second_registration, STATUS_CANCELLED);
    }

    #[test]
    fn registry_enforces_global_active_limit_and_releases_slots() {
        let mut registry = Registry::default();
        let mut registrations = Vec::new();
        for index in 0..MAX_ACTIVE_SIDE_QUESTIONS {
            let token = CancelToken::new();
            let side_question_id = format!("side:limit-{index}");
            let reserved = registry
                .reserve(
                    "session:s",
                    "branch:b",
                    token.clone(),
                    Some(&side_question_id),
                )
                .expect("within the global limit");
            registrations.push((reserved.side_question_id, reserved.registration_id, token));
        }
        let overflow = registry
            .reserve(
                "session:s",
                "branch:b",
                CancelToken::new(),
                Some("side:limit-over"),
            )
            .expect_err("over the global limit must be refused");
        assert_eq!(overflow.code, RpcCode::Backpressure);
        assert_eq!(
            overflow
                .data
                .as_ref()
                .and_then(|data| data.get("reason"))
                .and_then(Value::as_str),
            Some(SIDE_QUESTION_BACKPRESSURE_REASON)
        );
        assert_eq!(
            overflow
                .data
                .as_ref()
                .and_then(|data| data.get("scope"))
                .and_then(Value::as_str),
            Some("harness")
        );
        assert_eq!(
            overflow
                .data
                .as_ref()
                .and_then(|data| data.get("limit"))
                .and_then(Value::as_u64),
            Some(MAX_ACTIVE_SIDE_QUESTIONS as u64)
        );
        let generated_overflow = registry
            .reserve("session:s", "branch:b", CancelToken::new(), None)
            .expect_err("generated ids are bounded by the same limit");
        assert_eq!(generated_overflow.code, RpcCode::Backpressure);
        assert_eq!(registry.active.len(), MAX_ACTIVE_SIDE_QUESTIONS);

        // Cancelling the token alone keeps the slot until the run finishes.
        let first_id = registrations[0].0.clone();
        let first_registration = registrations[0].1;
        let cancel = registry
            .cancel("session:s", &first_id, Some("branch:b"))
            .expect("cancel first");
        assert_eq!(cancel.status, CANCEL_STATUS_REQUESTED);
        assert!(registrations[0].2.is_cancelled());
        let still_full = registry
            .reserve(
                "session:s",
                "branch:b",
                CancelToken::new(),
                Some("side:limit-wait"),
            )
            .expect_err("a cancelled but unfinished request still holds its slot");
        assert_eq!(still_full.code, RpcCode::Backpressure);

        registry.finish(&first_id, first_registration, STATUS_CANCELLED);
        let released = registry
            .reserve(
                "session:s",
                "branch:b",
                CancelToken::new(),
                Some("side:limit-released"),
            )
            .expect("finishing a request frees its global slot");
        assert_eq!(released.side_question_id, "side:limit-released");
        assert_eq!(registry.active.len(), MAX_ACTIVE_SIDE_QUESTIONS);
    }

    #[test]
    fn registry_pre_cancel_tombstones_cancel_once_and_are_scoped_bounded() {
        let mut registry = Registry::default();

        // Unknown id: not_found receipt plus a tombstone; the matching registration
        // settles pre-cancelled without entering active.
        let result = registry
            .cancel("session:s", "side:pre", Some("branch:b"))
            .expect("cancel unknown");
        assert_eq!(result.status, CANCEL_STATUS_NOT_FOUND);
        assert!(!result.cancel_requested);
        let reserved = registry
            .reserve(
                "session:s",
                "branch:b",
                CancelToken::new(),
                Some("side:pre"),
            )
            .expect("pre-cancelled reserve");
        assert!(reserved.pre_cancelled);
        assert!(!registry.active.contains_key("side:pre"));
        assert!(
            registry.pre_cancelled.is_empty(),
            "tombstone is consumed once"
        );
        let late = registry
            .cancel("session:s", "side:pre", Some("branch:b"))
            .expect("late cancel");
        assert_eq!(late.status, CANCEL_STATUS_ALREADY_FINISHED);
        assert_eq!(late.final_status.as_deref(), Some(STATUS_CANCELLED));
        let conflict = registry
            .reserve(
                "session:s",
                "branch:b",
                CancelToken::new(),
                Some("side:pre"),
            )
            .expect_err("a pre-cancelled registration still reserves its id");
        assert_eq!(conflict.code, RpcCode::InvalidParams);

        // The consumed tombstone must not cancel a later registration of the reused id.
        registry.finished.clear();
        let reused = registry
            .reserve(
                "session:s",
                "branch:b",
                CancelToken::new(),
                Some("side:pre"),
            )
            .expect("reuse after ledger eviction");
        assert!(!reused.pre_cancelled);
        assert!(registry.active.contains_key("side:pre"));
        registry.finish(
            &reused.side_question_id,
            reused.registration_id,
            STATUS_COMPLETED,
        );

        // Different branch is a different identity; branch-unknown cancel is a wildcard.
        assert_eq!(
            registry
                .cancel("session:s", "side:scope", Some("branch:a"))
                .expect("cancel scoped")
                .status,
            CANCEL_STATUS_NOT_FOUND
        );
        let other_branch = registry
            .reserve(
                "session:s",
                "branch:b",
                CancelToken::new(),
                Some("side:scope"),
            )
            .expect("other branch reserve");
        assert!(!other_branch.pre_cancelled);
        registry.finish(
            &other_branch.side_question_id,
            other_branch.registration_id,
            STATUS_COMPLETED,
        );

        assert_eq!(
            registry
                .cancel("session:s", "side:wild", None)
                .expect("cancel wildcard")
                .status,
            CANCEL_STATUS_NOT_FOUND
        );
        let wild = registry
            .reserve(
                "session:s",
                "branch:a",
                CancelToken::new(),
                Some("side:wild"),
            )
            .expect("wildcard reserve");
        assert!(wild.pre_cancelled);

        // Bounded FIFO eviction: the oldest tombstone no longer cancels a later ask.
        let mut registry = Registry::default();
        for index in 0..=PRECANCEL_TOMBSTONE_LIMIT {
            assert_eq!(
                registry
                    .cancel("session:s", &format!("side:t-{index}"), Some("branch:b"))
                    .expect("cancel unknown")
                    .status,
                CANCEL_STATUS_NOT_FOUND
            );
        }
        assert_eq!(registry.pre_cancelled.len(), PRECANCEL_TOMBSTONE_LIMIT);
        let evicted = registry
            .reserve(
                "session:s",
                "branch:b",
                CancelToken::new(),
                Some("side:t-0"),
            )
            .expect("evicted id reserve");
        assert!(!evicted.pre_cancelled);
        registry.finish(
            &evicted.side_question_id,
            evicted.registration_id,
            STATUS_COMPLETED,
        );
        let live = registry
            .reserve(
                "session:s",
                "branch:b",
                CancelToken::new(),
                Some(&format!("side:t-{PRECANCEL_TOMBSTONE_LIMIT}")),
            )
            .expect("live tombstone reserve");
        assert!(live.pre_cancelled);
    }

    #[test]
    fn registry_pre_cancel_consumption_removes_all_matching_and_keeps_other_branches() {
        let mut registry = Registry::default();

        // Explicit A + wildcard: one A registration consumes both.
        registry.record_pre_cancel("session:s", "side:both", Some("branch:a"));
        registry.record_pre_cancel("session:s", "side:both", None);
        let both = registry
            .reserve(
                "session:s",
                "branch:a",
                CancelToken::new(),
                Some("side:both"),
            )
            .expect("reserve side:both");
        assert!(both.pre_cancelled);
        assert!(
            registry.pre_cancelled.is_empty(),
            "one registration consumes every tombstone matching its session/id/branch"
        );

        // Reverse order (wildcard then explicit A) is consumed the same way.
        registry.record_pre_cancel("session:s", "side:rev", None);
        registry.record_pre_cancel("session:s", "side:rev", Some("branch:a"));
        let rev = registry
            .reserve(
                "session:s",
                "branch:a",
                CancelToken::new(),
                Some("side:rev"),
            )
            .expect("reserve side:rev");
        assert!(rev.pre_cancelled);
        assert!(registry.pre_cancelled.is_empty());

        // Explicit B + wildcard: registering A consumes only the wildcard and leaves B.
        registry.record_pre_cancel("session:s", "side:keep", Some("branch:b"));
        registry.record_pre_cancel("session:s", "side:keep", None);
        let on_a = registry
            .reserve(
                "session:s",
                "branch:a",
                CancelToken::new(),
                Some("side:keep"),
            )
            .expect("reserve side:keep on A");
        assert!(on_a.pre_cancelled);
        assert_eq!(
            registry.pre_cancelled.len(),
            1,
            "an explicit tombstone for another branch must be preserved"
        );
        assert_eq!(
            registry.pre_cancelled[0].branch_id.as_deref(),
            Some("branch:b")
        );

        registry.finished.clear();
        let on_b = registry
            .reserve(
                "session:s",
                "branch:b",
                CancelToken::new(),
                Some("side:keep"),
            )
            .expect("reserve side:keep on B");
        assert!(
            on_b.pre_cancelled,
            "the preserved branch B tombstone cancels branch B once"
        );
        assert!(registry.pre_cancelled.is_empty());
    }
}
