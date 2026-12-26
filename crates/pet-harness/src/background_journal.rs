//! Durable exec facts in the existing branch event log.
//!
//! `exec.start` writes a `background_started` lane record and the supervisor writes one
//! `background_ended` record; receipt acceptance writes `background_accepted`. All three live
//! under the existing `Category::Branch` lane, published like every other durable fact, with
//! deterministic event ids so a repeated terminal/acceptance notification is idempotent.
//!
//! `AsyncInputs` reads a branch's canonical lineage through the narrow branch-lane query in
//! [`read_exec_branch`], so a fork cut excludes parent events written after the cut, an
//! inherited start whose terminal lies after the cut is projected as explicit `unknown` (never
//! as a live process), and a restart recovers unconsumed terminals from the same log task
//! results use. Publication runs under the store's per-branch gate, with append and publish
//! judged separately and live fanout notified once in sequence order.

use std::collections::{BTreeMap, BTreeSet};
use std::sync::Arc;

use pet_kernel::canonical::sha256_digest;
use pet_kernel::event::{BlobRef, Category, EventEnvelope, ASYNC_CONSUMED_EVENT_KIND};
use pet_kernel::Identity;
use pet_store::{BranchPublish, NewEvent, Store};
use pet_tools::background::{
    exec_receipt, BackgroundJournal, BranchExecProjectedFact, BranchExecProjection,
    ExecAcceptedRecord, ExecEndedRecord, ExecOutputRecord, ExecStartRecord, JournalError,
    StartFact,
};
use serde_json::{json, Value};

/// The lane kinds the background journey writes.
pub const BACKGROUND_EVENT_KINDS: &[&str] = &[
    "background_started",
    "background_ended",
    "background_output_finalized",
    "background_accepted",
];

pub type PublishedNotifier = Arc<dyn Fn(&EventEnvelope) + Send + Sync>;

pub struct StoreBackgroundJournal {
    store: Store,
    published: Option<PublishedNotifier>,
}

impl StoreBackgroundJournal {
    pub fn new(store: Store) -> StoreBackgroundJournal {
        StoreBackgroundJournal {
            store,
            published: None,
        }
    }

    /// A journal whose newly published facts are delivered to the live durable fanout once,
    /// in sequence order, while the branch publication gate is still held.
    pub fn with_notifier(store: Store, notifier: PublishedNotifier) -> StoreBackgroundJournal {
        StoreBackgroundJournal {
            store,
            published: Some(notifier),
        }
    }

    fn append_published(
        &self,
        event: NewEvent,
        event_id: &str,
        revision: u64,
    ) -> Result<String, JournalError> {
        append_published_structured(&self.store, event, event_id, self.published.as_deref())
            .map_err(|failure| failure.into_error(revision))
    }

    /// Whether this write's row sits behind an unpublished row of the same branch.
    ///
    /// The row this write made durable is at some sequence; the branch's published watermark says
    /// which rows below it are still invisible. A gap of more than one row is another producer's
    /// unpublished fact, not this write's own refusal.
    fn behind_earlier_unpublished(
        &self,
        identity: &Identity,
        event_id: &str,
    ) -> Result<bool, JournalError> {
        let unreadable = |error: String| JournalError::Unavailable {
            message: error,
            durable: None,
        };
        let Some(row) = self
            .store
            .event_by_id(event_id)
            .map_err(|error| unreadable(error.to_string()))?
        else {
            return Ok(false);
        };
        let watermark = self
            .store
            .high_watermark(&identity.session_id, &identity.branch_id)
            .map_err(|error| unreadable(error.to_string()))?;
        Ok(watermark.saturating_add(1) < row.sequence)
    }
}

/// Why one durable write did not complete, as the writer knows it.
///
/// The four cases are separate facts, and the caller's next step depends on which one it got:
/// nothing durable exists, the row exists and is merely invisible, the id already names
/// somebody else's fact, or a read the write depends on failed so it cannot say whether its
/// row exists at all.
struct WriteFailure {
    message: String,
    /// The row is already in the log (the append committed, the publish was refused).
    durable: bool,
    /// The deterministic id already names a different fact.
    conflict: bool,
    /// The write could not tell whether its row exists: a read it depends on failed.
    unknown: bool,
}

impl WriteFailure {
    fn absent(message: impl Into<String>) -> WriteFailure {
        WriteFailure {
            message: message.into(),
            durable: false,
            conflict: false,
            unknown: false,
        }
    }

    fn unpublished(message: impl Into<String>) -> WriteFailure {
        WriteFailure {
            message: message.into(),
            durable: true,
            conflict: false,
            unknown: false,
        }
    }

    fn conflict(message: impl Into<String>) -> WriteFailure {
        WriteFailure {
            message: message.into(),
            durable: false,
            conflict: true,
            unknown: false,
        }
    }

    /// A read the write depends on failed: the row may or may not be in the log.
    fn unknown(message: impl Into<String>) -> WriteFailure {
        WriteFailure {
            message: message.into(),
            durable: false,
            conflict: false,
            unknown: true,
        }
    }

    fn into_error(self, revision: u64) -> JournalError {
        if self.conflict {
            JournalError::Conflict(self.message)
        } else {
            JournalError::Unavailable {
                message: self.message,
                durable: self.durable.then_some(revision),
            }
        }
    }
}

/// What one branch-lane write completed as, as far as the writer can tell.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum BranchWrite {
    /// The row is durable and its own publish step made it visible.
    Published,
    /// The row is durable and not visible yet; the branch's next publish will publish it.
    Durable,
    /// The write could not tell whether its row exists: a read it depends on failed.
    Unknown,
}

/// One branch-lane write, plus the store's own words when it did not simply publish.
pub(crate) struct BranchWriteReport {
    pub state: BranchWrite,
    /// Empty for `Published`; the store's words for the other two.
    pub detail: String,
}

fn is_published(event: &EventEnvelope) -> bool {
    event.watermark.published_at.is_some()
}

fn notify_published(
    notifier: Option<&(dyn Fn(&EventEnvelope) + Send + Sync)>,
    published: &[EventEnvelope],
) {
    let Some(notifier) = notifier else {
        return;
    };
    for event in published {
        notifier(event);
    }
}

fn append_locked(
    gate: &BranchPublish<'_>,
    event: NewEvent,
    event_id: &str,
    notifier: Option<&(dyn Fn(&EventEnvelope) + Send + Sync)>,
) -> Result<String, WriteFailure> {
    let session_id = event.identity.session_id.clone();
    let branch_id = event.identity.branch_id.clone();
    let sequence = match gate.event_by_id(event_id).map_err(|error| {
        WriteFailure::unknown(format!(
            "the write could not read whether `{event_id}` already exists: {error}"
        ))
    })? {
        Some(existing) => {
            // The id is derived from (session, branch, task, revision[, stream]), so two
            // attempts that reach it name the same run. A payload that differs underneath it is
            // a competing fact about that run — replaying it would replace a real terminal with
            // an invented one, and answering `Ok` would hide that.
            if existing.payload != event.payload {
                return Err(WriteFailure::conflict(format!(
                    "the deterministic id `{event_id}` already names a different fact, so this \
                     write is refused instead of replacing it"
                )));
            }
            if is_published(&existing) {
                // A retry of a fact that is already visible: nothing to publish and nothing to
                // announce. Announcing it again would duplicate a notification the first pass
                // (or the pass that published it) already delivered.
                return Ok(event_id.to_string());
            }
            existing.sequence
        }
        None => {
            let written = gate
                .append_events(vec![event])
                .map_err(|error| WriteFailure::absent(error.to_string()))?;
            let Some(envelope) = written.first() else {
                return Err(WriteFailure::absent(
                    "the branch fact produced no event".to_string(),
                ));
            };
            envelope.sequence
        }
    };
    let published = gate
        .publish_through(&session_id, &branch_id, sequence)
        .map_err(|error| {
            WriteFailure::unpublished(format!(
                "the branch fact `{event_id}` is durable but its publish failed: {error}"
            ))
        })?;
    // The batch `publish_through` returns is what this step made visible, verified envelopes
    // included. It is announced as it is: reading a row back to confirm the publish would put a
    // step that can fail between the commit and the notification, and a retry would then find
    // the fact published and say nothing — one lost notification per failed read.
    notify_published(notifier, &published);
    if published.iter().any(|event| event.event_id == event_id) {
        return Ok(event_id.to_string());
    }
    Err(WriteFailure::unpublished(format!(
        "the branch fact `{event_id}` was not made visible by its own publish step"
    )))
}

/// Appends one durable branch fact and publishes it under the branch publication gate.
///
/// Append and publish are judged separately: an append that commits but whose publish fails
/// returns an error (the row stays durable for an idempotent retry). The notification is driven
/// by the batch the publish step returns, so every row this step made visible is announced once,
/// in sequence order, and an already published fact is not notified a second time.
fn append_published_structured(
    store: &Store,
    event: NewEvent,
    event_id: &str,
    notifier: Option<&(dyn Fn(&EventEnvelope) + Send + Sync)>,
) -> Result<String, WriteFailure> {
    let session_id = event.identity.session_id.clone();
    let branch_id = event.identity.branch_id.clone();
    store
        .with_branch_publish_lock(&session_id, &branch_id, |gate| {
            Ok(append_locked(gate, event, event_id, notifier))
        })
        .map_err(|error| WriteFailure::absent(error.to_string()))?
}

/// Appends one durable branch fact and reports how far the write got.
///
/// Append and publish are judged separately, and the caller gets both facts: a write whose row
/// is durable but whose publish was refused is `Durable` (a later publish of the same branch
/// makes it visible, and the deterministic id makes a retry a no-op), a read the write depends
/// on failing is `Unknown` (the row may exist), and only a write that produced no row at all is
/// an `Err`. The notification is driven by the batch the publish step returns, so every row
/// this step made visible is announced once, in sequence order, and an already published fact
/// is not notified a second time.
pub(crate) fn append_published_branch_outcome(
    store: &Store,
    event: NewEvent,
    event_id: &str,
    notifier: Option<&(dyn Fn(&EventEnvelope) + Send + Sync)>,
) -> Result<BranchWriteReport, String> {
    match append_published_structured(store, event, event_id, notifier) {
        Ok(_) => Ok(BranchWriteReport {
            state: BranchWrite::Published,
            detail: String::new(),
        }),
        Err(failure) if failure.durable => Ok(BranchWriteReport {
            state: BranchWrite::Durable,
            detail: failure.message,
        }),
        Err(failure) if failure.unknown => Ok(BranchWriteReport {
            state: BranchWrite::Unknown,
            detail: failure.message,
        }),
        Err(failure) => Err(failure.message),
    }
}

pub(crate) fn short_digest(text: &str) -> String {
    let digest = sha256_digest(text.as_bytes());
    digest
        .trim_start_matches("sha256:")
        .chars()
        .take(32)
        .collect()
}

fn fact_event_id(prefix: &str, identity: &Identity, task_id: &str, revision: u64) -> String {
    format!(
        "event:{prefix}-{}",
        short_digest(&format!(
            "{}|{}|{}|{}|{}",
            identity.profile_id, identity.session_id, identity.branch_id, task_id, revision
        ))
    )
}

fn payload_task(payload: &Value) -> Option<(&str, u64, &str)> {
    let task_id = payload.get("taskId")?.as_str()?;
    let revision = payload.get("revision")?.as_u64()?;
    let kind = payload.get("kind")?.as_str()?;
    Some((task_id, revision, kind))
}

fn max_revision_for(store: &Store, identity: &Identity, task_id: &str) -> Result<u64, String> {
    let events = store
        .branch_lane_events_in_lineage(
            &identity.session_id,
            &identity.branch_id,
            BACKGROUND_EVENT_KINDS,
        )
        .map_err(|error| error.to_string())?;
    let mut max = 0u64;
    for event in events {
        if event.category != Category::Branch {
            continue;
        }
        let Some((seen_task, revision, _)) = payload_task(&event.payload) else {
            continue;
        };
        if seen_task == task_id {
            max = max.max(revision);
        }
    }
    Ok(max)
}

fn output_event_id(identity: &Identity, task_id: &str, revision: u64, stream: &str) -> String {
    format!(
        "event:background-output-{}",
        short_digest(&format!(
            "{}|{}|{}|{}|{}|{}",
            identity.profile_id, identity.session_id, identity.branch_id, task_id, revision, stream
        ))
    )
}

impl BackgroundJournal for StoreBackgroundJournal {
    fn next_task_id(&self) -> Result<Option<String>, String> {
        self.store
            .allocate_background_task_id()
            .map(Some)
            .map_err(|error| error.to_string())
    }

    fn started(&self, record: &ExecStartRecord) -> Result<StartFact, JournalError> {
        let revision = match max_revision_for(&self.store, &record.identity, &record.task_id) {
            Ok(max) => max + 1,
            Err(message) => {
                return Err(JournalError::Unavailable {
                    message,
                    durable: None,
                })
            }
        };
        let event_id = fact_event_id(
            "background-started",
            &record.identity,
            &record.task_id,
            revision,
        );
        let event = NewEvent::new(
            event_id.clone(),
            Category::Branch,
            &record.identity,
            json!({
                "kind": "background_started",
                "taskId": record.task_id,
                "revision": revision,
                "program": record.program,
            }),
        );
        match self.append_published(event, &event_id, revision) {
            Ok(_) => Ok(StartFact {
                revision,
                published: true,
            }),
            // A publish step is a watermark: when it is refused, every row it tried to publish
            // stays invisible — including rows other producers left behind. A start row queued
            // behind such a row is durable and becomes visible with that tail; only a start row
            // that was already the oldest unpublished row is a start whose own fact could not be
            // published, and that one must not be handed to the model as a running task.
            Err(error) if error.durable().is_some() => {
                pet_kernel::failpoint::hit(pet_tools::background::START_DURABLE_READ_SEAM);
                match self.behind_earlier_unpublished(&record.identity, &event_id) {
                    Ok(true) => Ok(StartFact {
                        revision,
                        published: false,
                    }),
                    Ok(false) => Err(error),
                    // The append committed and the publish was refused, so the revision is a
                    // known durable fact. A follow-up read that fails must not turn it back
                    // into "unknown": the caller still owes a terminal for that revision.
                    Err(read_error) => Err(JournalError::Unavailable {
                        message: format!(
                            "{}; whether the durable row is behind an earlier unpublished row \
                             could not be read: {read_error}",
                            error.message()
                        ),
                        durable: error.durable().or(Some(revision)),
                    }),
                }
            }
            Err(error) => Err(error),
        }
    }

    fn ended(&self, record: &ExecEndedRecord) -> Result<String, JournalError> {
        let event_id = fact_event_id(
            "background-ended",
            &record.identity,
            &record.task_id,
            record.revision,
        );
        let event = NewEvent::new(
            event_id.clone(),
            Category::Branch,
            &record.identity,
            json!({
                "kind": "background_ended",
                "taskId": record.task_id,
                "revision": record.revision,
                "program": record.program,
                "status": record.status,
                "exitCode": record.exit_code,
                "stopReason": record.stop_reason,
                "stdoutRef": record.stdout_ref,
                "stderrRef": record.stderr_ref,
            }),
        );
        self.append_published(event, &event_id, record.revision)
    }

    fn output_finalized(&self, record: &ExecOutputRecord) -> Result<String, JournalError> {
        let event_id = output_event_id(
            &record.identity,
            &record.task_id,
            record.revision,
            record.stream,
        );
        let event = NewEvent::new(
            event_id.clone(),
            Category::Branch,
            &record.identity,
            json!({
                "kind": "background_output_finalized",
                "taskId": record.task_id,
                "revision": record.revision,
                "stream": record.stream,
                "blobRef": record.blob,
                "complete": record.complete,
                "error": record.error,
            }),
        );
        self.append_published(event, &event_id, record.revision)
    }

    fn accepted(&self, record: &ExecAcceptedRecord) -> Result<String, JournalError> {
        let event_id = fact_event_id(
            "background-accepted",
            &record.identity,
            &record.task_id,
            record.revision,
        );
        let event = NewEvent::new(
            event_id.clone(),
            Category::Branch,
            &record.identity,
            json!({
                "kind": "background_accepted",
                "taskId": record.task_id,
                "revision": record.revision,
            }),
        );
        self.append_published(event, &event_id, record.revision)
    }

    fn branch_state(&self, identity: &Identity) -> Result<Option<BranchExecProjection>, String> {
        let state = read_exec_branch(&self.store, &identity.session_id, &identity.branch_id)?;
        let consumed = state.consumed;
        Ok(Some(BranchExecProjection {
            running: state.running,
            facts: state
                .facts
                .into_iter()
                .map(|fact| {
                    let accepted = exec_fact_consumed(&fact, &consumed);
                    BranchExecProjectedFact {
                        task_id: fact.task_id,
                        revision: fact.revision,
                        status: fact.status,
                        exit_code: fact.exit_code,
                        stop_reason: fact.stop_reason,
                        program: fact.program,
                        stdout_ref: fact.stdout_ref,
                        stderr_ref: fact.stderr_ref,
                        accepted,
                        orphaned: fact.orphaned,
                    }
                })
                .collect(),
        }))
    }
}

/// One terminal fact projected from the branch log.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ExecReceiptFact {
    pub task_id: String,
    pub revision: u64,
    pub receipt: String,
    pub status: String,
    pub exit_code: Option<i64>,
    pub stop_reason: Option<String>,
    pub program: String,
    pub stdout_ref: Option<BlobRef>,
    pub stderr_ref: Option<BlobRef>,
    pub identity: Identity,
    pub accepted: bool,
    pub order: u64,
    /// True for an inherited ancestor start with no inherited terminal: projected as an
    /// explicit `unknown` on this branch, never as a live process.
    pub orphaned: bool,
}

/// Effective consumption of one exec terminal fact.
///
/// The raw facts stay separate and traceable in the branch log and in [`ExecBranchState`]:
/// [`ExecReceiptFact::accepted`] is the legacy `background_accepted` event, while
/// [`ExecBranchState::consumed`] is the replayable receipt set written by `async_consumed`.
/// Every outward-facing projection (`exec.list`, wait and adoption) answers consumption
/// through this one predicate so the two truths cannot drift.
pub fn exec_fact_consumed(fact: &ExecReceiptFact, consumed: &BTreeSet<String>) -> bool {
    fact.accepted || consumed.contains(&fact.receipt)
}

/// The exec state one branch's canonical history carries.
#[derive(Clone, Debug, Default)]
pub struct ExecBranchState {
    /// Open started facts, keyed by task id with their highest open revision.
    pub running: BTreeMap<String, u64>,
    /// Ended facts in canonical order.
    pub facts: Vec<ExecReceiptFact>,
    /// Receipt identities a served reply already consumed on this branch lineage. This is
    /// the replayable consumption fact; `accepted` stays the legacy index event.
    pub consumed: BTreeSet<String>,
}

struct Builder {
    program: String,
    identity: Identity,
    started: bool,
    started_owned: bool,
    start_order: Option<u64>,
    ended: bool,
    status: String,
    exit_code: Option<i64>,
    stop_reason: Option<String>,
    stdout_ref: Option<BlobRef>,
    stderr_ref: Option<BlobRef>,
    accepted: bool,
    order: u64,
}

impl Builder {
    fn empty(identity: Identity) -> Builder {
        Builder {
            program: String::new(),
            identity,
            started: false,
            started_owned: false,
            start_order: None,
            ended: false,
            status: String::new(),
            exit_code: None,
            stop_reason: None,
            stdout_ref: None,
            stderr_ref: None,
            accepted: false,
            order: 0,
        }
    }
}

/// The terminal projection of an ancestor start that this branch inherited without an
/// inheritable terminal: the outcome on this branch is unknown and it is not a live process.
const ORPHANED_ANCESTOR_REASON: &str = "the process was started on an ancestor branch and has \
     no terminal fact on this branch; its outcome is unknown, it cannot be resumed or waited \
     on here, and the current process registry may have no record of it";

fn parse_blob(value: &Value) -> Option<BlobRef> {
    if value.is_null() {
        return None;
    }
    serde_json::from_value::<BlobRef>(value.clone()).ok()
}

/// Reads the durable exec state a branch really has, respecting fork cuts and retention.
///
/// Uses the narrow branch-lane query instead of decoding the whole conversation history. An
/// ancestor start whose terminal was written after this branch's fork cut is projected as an
/// explicit `unknown` fact; only a start owned by this branch can be live (`running`).
pub fn read_exec_branch(
    store: &Store,
    session_id: &str,
    branch_id: &str,
) -> Result<ExecBranchState, String> {
    let mut kinds = BACKGROUND_EVENT_KINDS.to_vec();
    kinds.push(ASYNC_CONSUMED_EVENT_KIND);
    let events = store
        .branch_lane_events_in_lineage(session_id, branch_id, &kinds)
        .map_err(|error| error.to_string())?;
    let consumed = pet_store::tasks::consumed_receipts(&events);
    let mut builders: BTreeMap<(String, u64), Builder> = BTreeMap::new();
    let mut order = 0u64;
    for event in events {
        if event.category != Category::Branch {
            continue;
        }
        let Some(kind) = event.payload.get("kind").and_then(Value::as_str) else {
            continue;
        };
        let Some((task_id, revision, _)) = payload_task(&event.payload) else {
            continue;
        };
        let owned =
            event.identity.session_id == session_id && event.identity.branch_id == branch_id;
        match kind {
            "background_started" => {
                let entry = builders
                    .entry((task_id.to_string(), revision))
                    .or_insert_with(|| Builder::empty(event.identity.clone()));
                entry.started = true;
                entry.started_owned |= owned;
                if entry.start_order.is_none() {
                    entry.start_order = Some(order);
                }
                entry.program = event.payload["program"]
                    .as_str()
                    .unwrap_or_default()
                    .to_string();
                entry.identity = event.identity.clone();
                order += 1;
            }
            "background_ended" => {
                let status = event.payload["status"]
                    .as_str()
                    .unwrap_or("unknown")
                    .to_string();
                let exit_code = event.payload["exitCode"].as_i64();
                let stop_reason = event.payload["stopReason"].as_str().map(str::to_string);
                let stdout_ref = parse_blob(&event.payload["stdoutRef"]);
                let stderr_ref = parse_blob(&event.payload["stderrRef"]);
                let program = event.payload["program"]
                    .as_str()
                    .unwrap_or_default()
                    .to_string();
                let entry = builders
                    .entry((task_id.to_string(), revision))
                    .or_insert_with(|| {
                        let mut builder = Builder::empty(event.identity.clone());
                        builder.program = program.clone();
                        builder
                    });
                entry.ended = true;
                entry.status = status;
                entry.exit_code = exit_code;
                entry.stop_reason = stop_reason;
                // A reference already folded in from a later `background_output_finalized` is
                // the same run's log and is not erased by a terminal that was written before
                // the reader finished: the terminal is immutable, the reference is not lost.
                if stdout_ref.is_some() {
                    entry.stdout_ref = stdout_ref;
                }
                if stderr_ref.is_some() {
                    entry.stderr_ref = stderr_ref;
                }
                if entry.program.is_empty() {
                    entry.program = program;
                }
                entry.identity = event.identity.clone();
                entry.order = order;
                order += 1;
            }
            "background_output_finalized" => {
                let Some(blob) = parse_blob(&event.payload["blobRef"]) else {
                    continue;
                };
                let Some(entry) = builders.get_mut(&(task_id.to_string(), revision)) else {
                    // The reference names a run this lineage never started: it is not a fact
                    // about anything here.
                    continue;
                };
                match event.payload["stream"].as_str() {
                    Some("stdout") => entry.stdout_ref = Some(blob),
                    Some("stderr") => entry.stderr_ref = Some(blob),
                    _ => {}
                }
            }
            "background_accepted" => {
                if let Some(entry) = builders.get_mut(&(task_id.to_string(), revision)) {
                    entry.accepted = true;
                }
            }
            _ => {}
        }
    }
    let mut state = ExecBranchState::default();
    for ((task_id, revision), builder) in builders {
        if builder.ended {
            state.facts.push(ExecReceiptFact {
                receipt: exec_receipt(&task_id, revision),
                task_id,
                revision,
                status: builder.status,
                exit_code: builder.exit_code,
                stop_reason: builder.stop_reason,
                program: builder.program,
                stdout_ref: builder.stdout_ref,
                stderr_ref: builder.stderr_ref,
                identity: builder.identity,
                accepted: builder.accepted,
                order: builder.order,
                orphaned: false,
            });
        } else if builder.started {
            if builder.started_owned {
                state
                    .running
                    .entry(task_id)
                    .and_modify(|current| *current = (*current).max(revision))
                    .or_insert(revision);
            } else {
                state.facts.push(ExecReceiptFact {
                    receipt: exec_receipt(&task_id, revision),
                    task_id,
                    revision,
                    status: "unknown".to_string(),
                    exit_code: None,
                    stop_reason: Some(ORPHANED_ANCESTOR_REASON.to_string()),
                    program: builder.program,
                    stdout_ref: None,
                    stderr_ref: None,
                    identity: builder.identity,
                    accepted: builder.accepted,
                    order: builder.start_order.unwrap_or(0),
                    orphaned: true,
                });
            }
        }
    }
    state.facts.sort_by_key(|fact| fact.order);
    state.consumed = consumed;
    Ok(state)
}

/// A consuming identity for an acceptance event: the terminal fact supplies the
/// profile/instance/backend, the consuming scope supplies the branch and turn.
pub fn consuming_identity(
    fact: &ExecReceiptFact,
    session_id: &str,
    branch_id: &str,
    turn_id: &str,
) -> Identity {
    let mut identity = fact.identity.clone();
    identity.session_id = session_id.to_string();
    identity.branch_id = branch_id.to_string();
    identity.turn_id = (!turn_id.trim().is_empty()).then(|| turn_id.to_string());
    identity.request_id = None;
    identity.operation_id = None;
    identity
}

/// The identity a recovered terminal is written under: this Store's current instance identity
/// and the target branch's history-domain backend, keeping the source start's target scope and
/// provenance fields.
fn recovery_terminal_identity(store: &Store, source: &Identity) -> Result<Identity, String> {
    let epoch = store.instance_epoch();
    let backend =
        crate::task_messages::target_backend(store, &source.session_id, &source.branch_id)?;
    Ok(Identity {
        profile_id: store.profile_id().to_string(),
        instance_id: format!("instance:{epoch}"),
        instance_epoch: epoch,
        backend_id: backend,
        ..source.clone()
    })
}

/// Settles every started fact without an ended fact as explicit `unknown`.
///
/// The pass is idempotent by deterministic event id and never marks a live process as
/// unknown when `is_live` says the current process still owns it.
pub fn recover_open_execs_except(
    store: &Store,
    is_live: &dyn Fn(&str, &str, &str) -> bool,
) -> Result<Vec<String>, String> {
    let branch_events = store
        .read_events_of_category(Category::Branch)
        .map_err(|error| error.to_string())?;
    // One branch and the last sequence it wrote, so the pass can publish exactly that far.
    // `publish_through` compares sequences as a signed integer, so the water mark this pass
    // asks for is the branch's own durable tail rather than an unbounded one.
    let mut branches: BTreeMap<(String, String), u64> = BTreeMap::new();
    for event in branch_events {
        if let Some(kind) = event.payload.get("kind").and_then(Value::as_str) {
            if matches!(kind, "background_started" | "background_ended") {
                let key = (
                    event.identity.session_id.clone(),
                    event.identity.branch_id.clone(),
                );
                let tail = branches.entry(key).or_insert(0);
                *tail = (*tail).max(event.sequence);
            }
        }
    }
    struct Open {
        identity: Identity,
        task_id: String,
        revision: u64,
        program: String,
        order: usize,
    }
    let journal = StoreBackgroundJournal::new(store.clone());
    let mut recovered = Vec::new();
    for ((session_id, branch_id), tail) in &branches {
        // The durable tail is published before the history is judged. A terminal that was
        // appended and whose publish was refused is still a terminal: judging its run as an
        // orphan first would attempt a competing `unknown` under the same id, and the log
        // would refuse it as a conflict while the real terminal stayed invisible.
        store
            .publish_through(session_id, branch_id, *tail)
            .map_err(|error| error.to_string())?;
        let events = store
            .branch_lane_events_in_lineage(
                session_id,
                branch_id,
                &["background_started", "background_ended"],
            )
            .map_err(|error| error.to_string())?;
        let mut open: BTreeMap<(String, u64), Open> = BTreeMap::new();
        for (order, event) in events.iter().enumerate() {
            if event.category != Category::Branch
                || event.identity.session_id != *session_id
                || event.identity.branch_id != *branch_id
            {
                continue;
            }
            let Some(kind) = event.payload.get("kind").and_then(Value::as_str) else {
                continue;
            };
            let Some((task_id, revision, _)) = payload_task(&event.payload) else {
                continue;
            };
            match kind {
                "background_started" => {
                    open.insert(
                        (task_id.to_string(), revision),
                        Open {
                            identity: event.identity.clone(),
                            task_id: task_id.to_string(),
                            revision,
                            program: event.payload["program"]
                                .as_str()
                                .unwrap_or_default()
                                .to_string(),
                            order,
                        },
                    );
                }
                "background_ended" => {
                    open.remove(&(task_id.to_string(), revision));
                }
                _ => {}
            }
        }
        let mut items: Vec<Open> = open.into_values().collect();
        items.sort_by_key(|item| item.order);
        for item in items {
            if is_live(session_id, branch_id, &item.task_id) {
                continue;
            }
            let record = ExecEndedRecord {
                identity: recovery_terminal_identity(store, &item.identity)?,
                task_id: item.task_id.clone(),
                revision: item.revision,
                program: item.program,
                status: "unknown",
                exit_code: None,
                stop_reason: Some(
                    "the owner process ended before the terminal fact was recorded; state is unknown"
                        .to_string(),
                ),
                stdout_ref: None,
                stderr_ref: None,
            };
            journal.ended(&record).map_err(|error| error.to_string())?;
            recovered.push(format!("{}@{}", item.task_id, item.revision));
        }
    }
    Ok(recovered)
}

/// The startup pass over all branches: no live process exists before the owner builds one.
pub fn recover_open_execs(store: &Store) -> Result<Vec<String>, String> {
    recover_open_execs_except(store, &|_, _, _| false)
}
