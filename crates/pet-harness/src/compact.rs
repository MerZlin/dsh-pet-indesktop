//! The harness boundary for manual `/compact`.
//!
//! It owns the per-branch operation registry (manual compactions and recall/fork declarations
//! share it with turn admission), the main-turn busy refusal, branch resolution and the
//! structured result. The actual cut selection, summary request, budget, durable record and
//! the pre-publish head/watermark revalidation live in `pet_loop::TurnRunner::compact_session`,
//! which reuses the turn loop's one compaction path. A branch that was forked while the summary
//! was in flight is not the active history head anymore: the compaction returns the explicit
//! `branch_changed`/`stale` fault and writes no cut.

use std::collections::HashMap;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use pet_kernel::ports::BoxFut;
use pet_kernel::{CancelToken, Identity};
use pet_rpc::{RpcCode, RpcFault};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use crate::Harness;

pub const STATUS_COMPLETED: &str = "completed";
pub const STATUS_ALREADY_RUNNING: &str = "alreadyRunning";
pub const STATUS_EMPTY: &str = "empty";
pub const STATUS_CANCELLED: &str = "cancelled";

static COMPACTION_ORDINAL: AtomicU64 = AtomicU64::new(0);

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SessionCompactRange {
    pub from_sequence: u64,
    pub to_sequence: u64,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SessionCompactResult {
    pub session_id: String,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub branch_id: Option<String>,
    pub status: String,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub summary_ref: Option<pet_kernel::BlobRef>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub event_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub sequence: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub context_revision: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub reason: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub event_range: Option<SessionCompactRange>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub summary_source: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub summary_fallback: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub detail: Option<String>,
}

impl SessionCompactResult {
    fn simple(
        session_id: &str,
        branch_id: Option<&str>,
        status: &str,
        detail: Option<String>,
    ) -> SessionCompactResult {
        SessionCompactResult {
            session_id: session_id.to_string(),
            branch_id: branch_id.map(str::to_string),
            status: status.to_string(),
            summary_ref: None,
            event_id: None,
            sequence: None,
            context_revision: None,
            reason: None,
            event_range: None,
            summary_source: None,
            summary_fallback: None,
            detail,
        }
    }
}

/// Releases one branch's manual-compaction lock however the operation ends.
struct CompactionGuard {
    harness: Harness,
    key: String,
    operation_id: String,
}

impl Drop for CompactionGuard {
    fn drop(&mut self) {
        remove_operation(&self.harness, &self.key, &self.operation_id);
    }
}

/// Releases one recall/fork operation's branch registration however the operation ends.
pub(crate) struct RecallOperationGuard {
    harness: Harness,
    key: String,
    operation_id: String,
}

impl Drop for RecallOperationGuard {
    fn drop(&mut self) {
        remove_operation(&self.harness, &self.key, &self.operation_id);
    }
}

fn remove_operation(harness: &Harness, key: &str, operation_id: &str) {
    let removed = {
        let Ok(mut active) = harness.inner.compacting.state() else {
            return;
        };
        if active.get(key).is_some_and(|id| id == operation_id) {
            active.remove(key);
            true
        } else {
            false
        }
    };
    if removed {
        harness.inner.compacting.notify_changed();
    }
}

/// The registry key a recall/fork operation holds for one branch.
///
/// Namespaced ids carry exactly one `:`; this key carries a NUL and therefore cannot collide
/// with the `session:branch` key a manual compaction uses.
fn recall_operation_key(branch_key: &str) -> String {
    format!("{branch_key}\0recall")
}

fn next_operation_id(kind: &str) -> String {
    let ordinal = COMPACTION_ORDINAL.fetch_add(1, Ordering::SeqCst) + 1;
    format!(
        "operation:{kind}-{}-{ordinal}",
        pet_kernel::time::now_epoch_millis()
    )
}

/// Reserves the branch for a recall/fork's final head check and declaration.
///
/// The caller may hold the settlement branch guard; this takes only the operation registry
/// mutex, which keeps the running -> registry ordering every turn admission uses. `None`
/// means another recall/fork already holds the reservation; the caller waits and retries.
/// A manual compaction may be active at the same time: the fork is allowed to win, and the
/// compaction's pre-publish head check makes it report `branch_changed` instead of writing a
/// stale cut.
pub(crate) fn try_reserve_recall(
    harness: &Harness,
    branch_key: &str,
) -> Result<Option<RecallOperationGuard>, RpcFault> {
    let key = recall_operation_key(branch_key);
    let inserted = {
        let mut active = harness.inner.compacting.state().map_err(|_| {
            RpcFault::new(
                RpcCode::InternalError,
                "branch operation registry is poisoned",
            )
        })?;
        if active.contains_key(&key) {
            return Ok(None);
        }
        let operation_id = next_operation_id("recall");
        active.insert(key.clone(), operation_id.clone());
        operation_id
    };
    harness.inner.compacting.notify_changed();
    Ok(Some(RecallOperationGuard {
        harness: harness.clone(),
        key,
        operation_id: inserted,
    }))
}

pub(crate) fn submission_refusal(harness: &Harness, identity: &Identity) -> Option<RpcFault> {
    let key = format!("{}:{}", identity.session_id, identity.branch_id);
    let active = harness.inner.compacting.state().ok()?;
    if let Some(operation_id) = active.get(&key) {
        return Some(
            RpcFault::new(
                RpcCode::ProtocolViolation,
                "a manual compaction is already running for this session/branch",
            )
            .with_data(json!({
                "reason": "compaction_running",
                "sessionId": identity.session_id,
                "branchId": identity.branch_id,
                "operationId": operation_id,
            })),
        );
    }
    let operation_id = active.get(&recall_operation_key(&key))?;
    Some(
        RpcFault::new(
            RpcCode::ProtocolViolation,
            "a branch operation (recall/fork) is already running for this session/branch",
        )
        .with_data(json!({
            "reason": "branch_operation_running",
            "sessionId": identity.session_id,
            "branchId": identity.branch_id,
            "operationId": operation_id,
        })),
    )
}

fn compaction_stale_fault(session_id: &str, branch_id: &str, detail: &str) -> RpcFault {
    let mut message = format!(
        "manual compaction is stale: {detail}; no cut was recorded for the superseded branch"
    );
    if message.chars().count() > 256 {
        message = message.chars().take(253).collect::<String>();
        message.push_str("...");
    }
    RpcFault::new(RpcCode::ProtocolViolation, message).with_data(json!({
        "reason": "branch_changed",
        "stale": true,
        "sessionId": session_id,
        "branchId": branch_id,
        "detail": detail,
    }))
}

fn branch_head_stale_fault(
    session_id: &str,
    branch_id: &str,
    current_head: Option<&str>,
) -> RpcFault {
    compaction_stale_fault(
        session_id,
        branch_id,
        &format!(
            "branch {branch_id} is no longer the active history head (current head: {})",
            current_head.unwrap_or("<none>")
        ),
    )
}

fn cancelled_result(session_id: &str, branch_id: &str) -> SessionCompactResult {
    SessionCompactResult::simple(
        session_id,
        Some(branch_id),
        STATUS_CANCELLED,
        Some("the compaction was cancelled before a cut was recorded".to_string()),
    )
}

/// A test-only handle that holds one recall/fork branch registration. Dropping it releases the
/// registration and performs the same state notification a finished recall/fork does.
#[doc(hidden)]
pub struct RecallReservationForTests {
    _guard: RecallOperationGuard,
}

#[doc(hidden)]
impl Harness {
    pub fn reserve_recall_for_tests(
        &self,
        session_id: &str,
        branch_id: &str,
    ) -> Option<RecallReservationForTests> {
        let key = format!("{session_id}:{branch_id}");
        try_reserve_recall(self, &key)
            .ok()
            .flatten()
            .map(|guard| RecallReservationForTests { _guard: guard })
    }

    /// Performs the same branch-change notification a committed fork issues, for tests that
    /// change the head directly without running a recall task.
    pub fn notify_branch_changed_for_tests(&self) {
        self.inner.compacting.notify_branch_changed();
    }
}

impl Harness {
    /// Runs one manual compaction for an explicitly named session/branch.
    ///
    /// The operation reuses the turn loop's compaction path and never creates a turn. A
    /// running turn (or a branch still held by an unsettled one) is refused with the same
    /// `-32002` claim error a conflicting submission would get; a second compaction on the
    /// same branch answers `alreadyRunning` instead of queueing. `cancel` stops only this
    /// operation, before any cut record is written.
    pub async fn compact_session(
        &self,
        session_id: &str,
        branch_id: Option<&str>,
        cancel: CancelToken,
    ) -> Result<SessionCompactResult, RpcFault> {
        if !pet_kernel::is_namespaced_id(session_id) {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                "session.compact requires a namespaced sessionId",
            )
            .with_data(json!({"reason": "invalid_session_id"})));
        }
        if let Some(branch) = branch_id {
            if !pet_kernel::is_namespaced_id(branch) {
                return Err(RpcFault::new(
                    RpcCode::InvalidParams,
                    "session.compact branchId must be a namespaced id",
                )
                .with_data(json!({"reason": "invalid_branch_id"})));
            }
        }
        let resolved_branch = crate::branch_resolution::resolve_branch(
            self,
            session_id,
            branch_id,
            "compact one branch",
        )?;
        let Some(branch) = resolved_branch else {
            return Ok(SessionCompactResult::simple(
                session_id,
                None,
                STATUS_EMPTY,
                Some("no conversation history exists for this session/branch".to_string()),
            ));
        };
        let key = format!("{session_id}:{branch}");
        let mut identity = Identity::new(
            &self.inner.config.profile_id,
            &self.inner.config.instance_id,
            self.inner.config.instance_epoch,
            &self.inner.config.backend_id,
            session_id,
            &branch,
        );
        let operation_id = loop {
            // Subscribe before reading any wait condition. Every mutation (operation release,
            // registration change, fork branch-change notification) bumps the watch version
            // after updating the state, so a notification that lands before the first await
            // or before this check is observed either in the state itself or through the
            // stored unseen version. No timer and no polling are involved.
            let mut changed = self.inner.compacting.subscribe();
            if cancel.is_cancelled() {
                return Ok(cancelled_result(session_id, &branch));
            }
            let current_head = self
                .inner
                .store
                .current_history_head(&identity)
                .map_err(crate::store_error)?;
            if current_head.as_deref() != Some(branch.as_str()) {
                return Err(branch_head_stale_fault(
                    session_id,
                    &branch,
                    current_head.as_deref(),
                ));
            }
            enum Claim {
                Ready(String),
                AlreadyRunning,
                WaitForRecall,
            }
            let claim = {
                // Same order as turn admission: settlement branch guard, then the operation
                // registry. The branch guard keeps "no turn" and "registered compaction" one
                // ordered pair; the registry only protects the two lookups and the insert.
                let running = self.inner.settlement.branch(&key);
                let refusal = running.current().and_then(|turn| turn.refusal(&identity));
                if let Some(fault) = refusal {
                    return Err(fault);
                }
                let mut active = self.inner.compacting.state().map_err(|_| {
                    RpcFault::new(RpcCode::InternalError, "compaction registry is poisoned")
                })?;
                if active.contains_key(&key) {
                    Claim::AlreadyRunning
                } else if active.contains_key(&recall_operation_key(&key)) {
                    Claim::WaitForRecall
                } else {
                    let operation_id = next_operation_id("compact");
                    active.insert(key.clone(), operation_id.clone());
                    Claim::Ready(operation_id)
                }
            };
            match claim {
                Claim::Ready(operation_id) => {
                    self.inner.compacting.notify_changed();
                    break operation_id;
                }
                Claim::AlreadyRunning => {
                    return Ok(SessionCompactResult::simple(
                        session_id,
                        Some(&branch),
                        STATUS_ALREADY_RUNNING,
                        Some(
                            "a manual compaction is already running for this session/branch"
                                .to_string(),
                        ),
                    ))
                }
                Claim::WaitForRecall => {
                    pet_kernel::failpoint::hit("compact.wait.after_check_before_wait");
                    if cancel.is_cancelled() {
                        return Ok(cancelled_result(session_id, &branch));
                    }
                    tokio::select! {
                        biased;
                        _ = cancel.cancelled() => {
                            return Ok(cancelled_result(session_id, &branch));
                        }
                        result = changed.changed() => {
                            if result.is_err() {
                                return Err(RpcFault::new(
                                    RpcCode::InternalError,
                                    "branch operation registry notification closed",
                                ));
                            }
                        }
                    }
                }
            }
        };
        let _guard = CompactionGuard {
            harness: self.clone(),
            key,
            operation_id: operation_id.clone(),
        };
        identity.operation_id = Some(operation_id);
        let current_head = self
            .inner
            .store
            .current_history_head(&identity)
            .map_err(crate::store_error)?;
        if current_head.as_deref() != Some(branch.as_str()) {
            return Err(branch_head_stale_fault(
                session_id,
                &branch,
                current_head.as_deref(),
            ));
        }
        let display: Arc<dyn pet_loop::DisplaySink> = Arc::new(crate::FanoutDisplay {
            harness: self.clone(),
            goal_attempt: false,
        });
        let outcome = self
            .inner
            .runner
            .compact_session(&identity, cancel, display)
            .await
            .map_err(|error| match error {
                pet_loop::LoopError::Store(error) => crate::store_error(error),
                other => RpcFault::new(RpcCode::InternalError, other.to_string()),
            })?;
        match outcome {
            pet_loop::SessionCompaction::Completed(record) => Ok(SessionCompactResult {
                session_id: session_id.to_string(),
                branch_id: Some(branch),
                status: STATUS_COMPLETED.to_string(),
                summary_ref: Some(record.summary_ref),
                event_id: Some(record.event_id),
                sequence: Some(record.sequence),
                context_revision: Some(record.context_revision),
                reason: Some(record.reason.as_str().to_string()),
                event_range: Some(SessionCompactRange {
                    from_sequence: record.from_sequence,
                    to_sequence: record.to_sequence,
                }),
                summary_source: Some(record.summary_source.as_str().to_string()),
                summary_fallback: record.summary_fallback,
                detail: None,
            }),
            pet_loop::SessionCompaction::Empty { detail } => Ok(SessionCompactResult::simple(
                session_id,
                Some(&branch),
                STATUS_EMPTY,
                Some(empty_detail(detail.as_deref())),
            )),
            pet_loop::SessionCompaction::Cancelled => Ok(cancelled_result(session_id, &branch)),
            pet_loop::SessionCompaction::Stale { detail } => {
                Err(compaction_stale_fault(session_id, &branch, &detail))
            }
        }
    }
}

fn empty_detail(reason: Option<&str>) -> String {
    match reason {
        Some("no_history") | None => {
            "no conversation history exists for this session/branch".to_string()
        }
        Some("no_boundary") => "there is no legal earlier boundary to compact yet".to_string(),
        Some("would_split_pair") => {
            "every candidate boundary would split a tool call from its result".to_string()
        }
        Some("cut_would_not_advance") => {
            "no earlier records remain to fold beyond the existing summary".to_string()
        }
        Some(other) => other.to_string(),
    }
}

/// The backend port behind `session.compact`.
pub(crate) fn rpc_compact<'a>(
    harness: &'a Harness,
    session_id: &'a str,
    branch_id: Option<&'a str>,
) -> BoxFut<'a, Result<Value, RpcFault>> {
    Box::pin(async move {
        let result = harness
            .compact_session(session_id, branch_id, CancelToken::new())
            .await?;
        let mut value = serde_json::to_value(&result)
            .map_err(|error| RpcFault::new(RpcCode::InternalError, error.to_string()))?;
        value["kind"] = json!("sessionCompact");
        Ok(value)
    })
}

/// The branch operation registry type carried by `HarnessInner`.
///
/// The compact entry is keyed by `session:branch`; a recall/fork reservation uses a separate
/// NUL-delimited key for the same branch, so both can overlap safely while turn admission
/// refuses new turns on either. Every mutation bumps a `watch` version (the state is updated
/// first) so waiters wake from an explicit notification rather than a timer. Branch mutation
/// itself is serialized by the store's per-branch publication gate and the compact pre-publish
/// generation check.
pub(crate) struct CompactionTable {
    active: Mutex<HashMap<String, String>>,
    changed: tokio::sync::watch::Sender<u64>,
}

impl CompactionTable {
    pub(crate) fn new() -> CompactionTable {
        let (changed, _initial_receiver) = tokio::sync::watch::channel(0);
        CompactionTable {
            active: Mutex::new(HashMap::new()),
            changed,
        }
    }

    fn state(&self) -> std::sync::LockResult<std::sync::MutexGuard<'_, HashMap<String, String>>> {
        self.active.lock()
    }

    pub(crate) fn subscribe(&self) -> tokio::sync::watch::Receiver<u64> {
        self.changed.subscribe()
    }

    fn notify_changed(&self) {
        self.changed
            .send_modify(|version| *version = version.wrapping_add(1));
    }

    /// Announces that the branch head/history changed so waiters re-check their head condition
    /// instead of waiting for the registration release alone.
    pub(crate) fn notify_branch_changed(&self) {
        self.notify_changed();
    }
}
