//! Durable parent <-> child task messages in the branch event log.
//!
//! `task.send` writes `task_guidance` onto the child's branch; `task.respond` writes
//! `task_response` onto the parent's branch. Both are projected through the existing
//! `ChildResultSource` / `AsyncInputs` next-request path and marked accepted only after the
//! request that carried them is answered. Nothing here uses steering or `UserIntent`: machine
//! guidance is always labelled `sourceKind: integration` and `source: coordinator|subagent`.

use std::collections::{HashMap, HashSet};
use std::sync::Weak;

use serde_json::{json, Value};

use crate::child_results::{first_line_that_fits, PageBudget, MIN_FACT_TOKENS};
use pet_kernel::event::{Category, ASYNC_CONSUMED_EVENT_KIND};
use pet_kernel::ports::{ChildAdoption, ChildPending, ChildResultSource, ChildTurnScope};
use pet_kernel::Identity;
use pet_store::{NewEvent, Store};
use pet_tools::tasks::{MessageDelivery, TaskRespondCall, TaskRespondControl, TaskRespondReply};

use crate::background_journal::{
    append_published_branch_outcome, short_digest, BranchWrite, BranchWriteReport,
    PublishedNotifier,
};
use crate::tasks::service::{ChildRunContext, TaskService};

pub const GUIDANCE_EVENT_KIND: &str = "task_guidance";
pub const GUIDANCE_ACCEPTED_EVENT_KIND: &str = "task_guidance_accepted";
pub const RESPONSE_EVENT_KIND: &str = "task_response";
pub const RESPONSE_ACCEPTED_EVENT_KIND: &str = "task_response_accepted";

pub const GUIDANCE_RECEIPT_PREFIX: &str = "guidance:";
pub const RESPONSE_RECEIPT_PREFIX: &str = "reply:";

pub const SOURCE_KIND_INTEGRATION: &str = "integration";
pub const GUIDANCE_SOURCE: &str = "coordinator";
pub const RESPONSE_SOURCE: &str = "subagent";

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct GuidanceRecord {
    /// Target (child) scope identity: session/branch receive the event; profile/instance/backend
    /// come from here too.
    pub identity: Identity,
    /// The sender's own identity — the parent's scope and instance. It is written into the
    /// payload as `provenance`; it never becomes the envelope, which belongs to the child branch.
    pub sender: Identity,
    pub task_id: String,
    pub run_generation: u64,
    pub message: String,
    pub parent_turn_id: String,
    pub operation_id: Option<String>,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ResponseRecord {
    /// Target (parent) scope identity.
    pub identity: Identity,
    /// The sending child's own identity, written into the payload as `provenance`.
    pub sender: Identity,
    pub task_id: String,
    pub run_generation: u64,
    pub response_kind: String,
    pub summary: String,
    pub message: String,
    pub parent_turn_id: String,
    pub operation_id: Option<String>,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct GuidanceFact {
    pub message_id: String,
    pub task_id: String,
    pub run_generation: u64,
    pub parent_turn_id: String,
    pub message: String,
    pub receipt: String,
    pub source_kind: String,
    pub source: String,
    /// The sender's identity as the record states it. `None` for a record written before the
    /// field existed: absent is readable, so it must not become a decode failure.
    pub provenance: Option<Identity>,
    pub accepted: bool,
    pub identity: Identity,
    /// The durable record the message is written as. A page that has to elide the body
    /// names this record so the full text stays reachable (`recall` by id).
    pub event_id: String,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ResponseFact {
    pub response_id: String,
    pub task_id: String,
    pub run_generation: u64,
    pub response_kind: String,
    pub summary: String,
    pub message: String,
    pub parent_turn_id: String,
    pub receipt: String,
    pub source_kind: String,
    pub source: String,
    /// The sending child's identity as the record states it; `None` when the record predates
    /// the field.
    pub provenance: Option<Identity>,
    pub accepted: bool,
    pub identity: Identity,
    /// The durable record the message is written as; see [`GuidanceFact::event_id`].
    pub event_id: String,
}

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct TaskMessageBranch {
    pub guidance: Vec<GuidanceFact>,
    pub responses: Vec<ResponseFact>,
    /// Receipt identities a served reply already consumed on this branch lineage. This is
    /// the replayable consumption fact; `accepted` stays the legacy index event.
    pub consumed: HashSet<String>,
}

pub fn guidance_receipt(message_id: &str, run_generation: u64) -> String {
    format!("{GUIDANCE_RECEIPT_PREFIX}{message_id}@{run_generation}")
}

pub fn response_receipt(response_id: &str, run_generation: u64) -> String {
    format!("{RESPONSE_RECEIPT_PREFIX}{response_id}@{run_generation}")
}

/// Parses a receipt of one prefix into `(object id, run generation)`.
pub fn parse_message_receipt(receipt: &str, prefix: &str) -> Option<(String, u64)> {
    let rest = receipt.strip_prefix(prefix)?;
    let (id, generation) = rest.rsplit_once('@')?;
    let generation = generation.parse::<u64>().ok()?;
    Some((id.to_string(), generation))
}

fn derive_summary(message: &str) -> String {
    let line = message
        .lines()
        .map(str::trim)
        .find(|line| !line.is_empty())
        .unwrap_or("response");
    let summary: String = line.chars().take(200).collect();
    if summary.trim().is_empty() {
        "response".to_string()
    } else {
        summary
    }
}

fn fact_event_id(
    prefix: &str,
    identity: &Identity,
    subject: &str,
    generation: u64,
    id: &str,
) -> String {
    format!(
        "event:{prefix}-{}",
        short_digest(&format!(
            "{}|{}|{}|{}|{}|{}",
            identity.profile_id, identity.session_id, identity.branch_id, subject, generation, id
        ))
    )
}

fn message_id_for(record: &GuidanceRecord) -> String {
    let seed = format!(
        "task-guidance|{}|{}|{}|{}|{}|{}|{}",
        record.identity.profile_id,
        record.identity.session_id,
        record.identity.branch_id,
        record.task_id,
        record.run_generation,
        record.operation_id.as_deref().unwrap_or(""),
        record.message
    );
    format!("message:{}", short_digest(&seed))
}

fn response_id_for(record: &ResponseRecord) -> String {
    let seed = format!(
        "task-response|{}|{}|{}|{}|{}|{}|{}|{}|{}|{}",
        record.identity.profile_id,
        record.identity.session_id,
        record.identity.branch_id,
        record.task_id,
        record.run_generation,
        record.response_kind,
        record.summary,
        record.operation_id.as_deref().unwrap_or(""),
        record.message,
        record.parent_turn_id
    );
    format!("response:{}", short_digest(&seed))
}

/// The history-domain backend of a target branch, read from the branch's durable route.
pub(crate) fn target_backend(
    store: &Store,
    session_id: &str,
    branch_id: &str,
) -> Result<String, String> {
    pet_store::tasks::branch_history_backend_of(store, session_id, branch_id)
        .map_err(|error| format!("the target branch backend could not be read: {error}"))
}

fn scope_identity(
    store: &Store,
    session_id: &str,
    branch_id: &str,
    turn_id: &str,
) -> Result<Identity, String> {
    let epoch = store.instance_epoch();
    let backend = target_backend(store, session_id, branch_id)?;
    let mut identity = Identity::new(
        store.profile_id(),
        &format!("instance:{epoch}"),
        epoch,
        &backend,
        session_id,
        branch_id,
    );
    if !turn_id.trim().is_empty() {
        identity.turn_id = Some(turn_id.to_string());
    }
    Ok(identity)
}

/// The envelope identity of one message: the **target scope** the fact belongs to, plus the
/// instance writing it now.
///
/// Neither the sender's backend nor its instance epoch belongs here. A child's response lands
/// on the parent's branch, so the parent's branch must be able to read it as its own instance's
/// fact: history visibility, clear/delete boundaries and the restart audit are all keyed by
/// `(session, profile, backend)` and by the writing epoch. What the sender was is provenance,
/// carried in the payload.
fn envelope_identity(
    store: &Store,
    target: &Identity,
    turn: Option<&str>,
) -> Result<Identity, String> {
    let epoch = store.instance_epoch();
    let backend = target_backend(store, &target.session_id, &target.branch_id)?;
    Ok(Identity {
        profile_id: store.profile_id().to_string(),
        instance_id: format!("instance:{epoch}"),
        instance_epoch: epoch,
        backend_id: backend,
        session_id: target.session_id.clone(),
        branch_id: target.branch_id.clone(),
        turn_id: turn.map(str::to_string),
        request_id: None,
        operation_id: None,
    })
}

/// One durable message write and where its publication stands.
pub struct MessageWrite<F> {
    pub fact: F,
    /// Whether readers see the message now, will see it with the branch's next publish, or
    /// cannot tell.
    pub delivery: MessageDelivery,
    /// The store's own words when `delivery` is not `Published`; empty when it is.
    pub detail: String,
}

pub struct TaskMessages {
    store: Store,
    published: Option<PublishedNotifier>,
}

impl TaskMessages {
    pub fn new(store: Store) -> TaskMessages {
        TaskMessages {
            store,
            published: None,
        }
    }

    pub fn with_notifier(store: Store, notifier: PublishedNotifier) -> TaskMessages {
        TaskMessages {
            store,
            published: Some(notifier),
        }
    }

    /// The identity an acceptance is written under: the consuming scope as it is now, with
    /// the target branch's history-domain backend and this store's current instance.
    ///
    /// The message's own identity is deliberately not reused: it names the instance that wrote
    /// the message, and a restart accepting that message must not file the acceptance under the
    /// old epoch or the sender's backend.
    fn consuming_identity(&self, scope: &Identity) -> Result<Identity, String> {
        let epoch = self.store.instance_epoch();
        let backend = target_backend(&self.store, &scope.session_id, &scope.branch_id)?;
        let mut identity = Identity::new(
            self.store.profile_id(),
            &format!("instance:{epoch}"),
            epoch,
            &backend,
            &scope.session_id,
            &scope.branch_id,
        );
        identity.turn_id = scope.turn_id.clone();
        identity.request_id = scope.request_id.clone();
        identity.operation_id = scope.operation_id.clone();
        Ok(identity)
    }

    /// Writes one message row and reports how far the write got.
    ///
    /// A write that published needs nothing more. A write that did not is checked **once**
    /// against the branch state — another publisher may have made it visible in between — and a
    /// read that fails downgrades the answer to `Unconfirmed` instead of pretending the row does
    /// not exist. The check is why a read failure after the write can never turn a durable
    /// message into "nothing was written". Only a write the store itself reported `Durable` is
    /// answered as `Durable`: when the initial lookup failed and the append never ran, a branch
    /// read that does not show the message cannot confirm a row, so the answer stays
    /// `Unconfirmed` rather than promising a delivery later.
    fn write(
        &self,
        event: NewEvent,
        event_id: &str,
        is_visible: &dyn Fn(&TaskMessageBranch) -> bool,
    ) -> Result<(MessageDelivery, String), String> {
        let session_id = event.identity.session_id.clone();
        let branch_id = event.identity.branch_id.clone();
        let report: BranchWriteReport = append_published_branch_outcome(
            &self.store,
            event,
            event_id,
            self.published.as_deref(),
        )?;
        if report.state == BranchWrite::Published {
            return Ok((MessageDelivery::Published, String::new()));
        }
        let (delivery, detail) = match read_task_branch(&self.store, &session_id, &branch_id) {
            Ok(state) if is_visible(&state) => (
                MessageDelivery::Published,
                format!("{} (a later publish made it visible)", report.detail),
            ),
            // The append committed and the publish was refused: the row is durable, and the
            // branch's next publish is what delivers it.
            Ok(_) if report.state == BranchWrite::Durable => {
                (MessageDelivery::Durable, report.detail)
            }
            // The write could not tell whether its row existed (the initial lookup failed, so
            // no append ran) and the read shows no message: neither a durable row nor its
            // absence is confirmed.
            Ok(_) => (
                MessageDelivery::Unconfirmed,
                format!(
                    "{}; the branch read does not show the message, so whether a durable row \
                     exists is unconfirmed",
                    report.detail
                ),
            ),
            Err(error) => (
                MessageDelivery::Unconfirmed,
                format!(
                    "{}; the branch state could not be read back: {error}",
                    report.detail
                ),
            ),
        };
        Ok((delivery, detail))
    }

    /// `task.send`'s write: the guidance, its delivery state and the store's words.
    ///
    /// The record's identity is the **target** child scope. The envelope identity is that scope
    /// plus this instance; the sender is named in the payload — `sourceKind`/`source`,
    /// `parentTurnId` and the sender's full `provenance` identity — never by the envelope.
    pub fn guidance_write(
        &self,
        record: &GuidanceRecord,
    ) -> Result<MessageWrite<GuidanceFact>, String> {
        let message = record.message.trim();
        if message.is_empty() {
            return Err("guidance message cannot be empty".to_string());
        }
        if record.task_id.trim().is_empty() {
            return Err("guidance must name a task".to_string());
        }
        if record.run_generation == 0 {
            return Err("guidance must name a run generation >= 1".to_string());
        }
        let message_id = message_id_for(record);
        let identity = envelope_identity(&self.store, &record.identity, None)?;
        let event_id = fact_event_id(
            "task-guidance",
            &identity,
            &record.task_id,
            record.run_generation,
            &message_id,
        );
        let receipt = guidance_receipt(&message_id, record.run_generation);
        let event = NewEvent::new(
            event_id.clone(),
            Category::Branch,
            &identity,
            json!({
                "kind": GUIDANCE_EVENT_KIND,
                "taskId": record.task_id,
                "runGeneration": record.run_generation,
                "messageId": message_id,
                "message": record.message,
                "parentTurnId": record.parent_turn_id,
                "sourceKind": SOURCE_KIND_INTEGRATION,
                "source": GUIDANCE_SOURCE,
                "provenance": record.sender.to_value(),
            }),
        );
        // A write that produced no row at all is not a refusal of the call: the message was
        // not written, and the caller reports that fact with the store's own words. Only the
        // record's own validation is an error here.
        let (delivery, detail) = self
            .write(event, &event_id, &|state| {
                state
                    .guidance
                    .iter()
                    .any(|fact| fact.message_id == message_id)
            })
            .unwrap_or_else(|reason| (MessageDelivery::NotWritten, reason));
        Ok(MessageWrite {
            fact: GuidanceFact {
                event_id,
                receipt,
                message_id,
                task_id: record.task_id.clone(),
                run_generation: record.run_generation,
                parent_turn_id: record.parent_turn_id.clone(),
                message: record.message.clone(),
                source_kind: SOURCE_KIND_INTEGRATION.to_string(),
                source: GUIDANCE_SOURCE.to_string(),
                provenance: Some(record.sender.clone()),
                accepted: false,
                identity,
            },
            delivery,
            detail,
        })
    }

    /// The plain form of [`TaskMessages::guidance_write`] for callers that only need the fact:
    /// a write that produced no row is an error, a durable one is not.
    pub fn guidance(&self, record: &GuidanceRecord) -> Result<GuidanceFact, String> {
        let write = self.guidance_write(record)?;
        if write.delivery == MessageDelivery::NotWritten {
            return Err(write.detail);
        }
        Ok(write.fact)
    }
    /// `task.respond`'s write: the response, its delivery state and the store's words.
    ///
    /// The record's identity is the **target** parent route. The envelope identity is that route
    /// plus this instance; the child that sent it is named in the payload — `sourceKind`/`source`,
    /// `taskId` and the child's full `provenance` identity — never by the envelope.
    pub fn response_write(
        &self,
        record: &ResponseRecord,
    ) -> Result<MessageWrite<ResponseFact>, String> {
        if !matches!(
            record.response_kind.as_str(),
            "finding" | "blocker" | "progress"
        ) {
            return Err(
                "response kind must be one of `finding`, `blocker` or `progress`".to_string(),
            );
        }
        let message = record.message.trim();
        if message.is_empty() {
            return Err("response message cannot be empty".to_string());
        }
        if record.task_id.trim().is_empty() {
            return Err("response must name a task".to_string());
        }
        if record.run_generation == 0 {
            return Err("response must name a run generation >= 1".to_string());
        }
        let derived;
        let summary = if record.summary.trim().is_empty() {
            derived = derive_summary(&record.message);
            derived.as_str()
        } else {
            record.summary.trim()
        };
        let response_id = response_id_for(record);
        let identity =
            envelope_identity(&self.store, &record.identity, Some(&record.parent_turn_id))?;
        let event_id = fact_event_id(
            "task-response",
            &identity,
            &record.task_id,
            record.run_generation,
            &response_id,
        );
        let receipt = response_receipt(&response_id, record.run_generation);
        let event = NewEvent::new(
            event_id.clone(),
            Category::Branch,
            &identity,
            json!({
                "kind": RESPONSE_EVENT_KIND,
                "taskId": record.task_id,
                "runGeneration": record.run_generation,
                "responseId": response_id,
                "responseKind": record.response_kind,
                "summary": summary,
                "message": record.message,
                "parentTurnId": record.parent_turn_id,
                "sourceKind": SOURCE_KIND_INTEGRATION,
                "source": RESPONSE_SOURCE,
                "provenance": record.sender.to_value(),
            }),
        );
        let (delivery, detail) = self
            .write(event, &event_id, &|state| {
                state
                    .responses
                    .iter()
                    .any(|fact| fact.response_id == response_id)
            })
            .unwrap_or_else(|reason| (MessageDelivery::NotWritten, reason));
        Ok(MessageWrite {
            fact: ResponseFact {
                event_id,
                receipt,
                response_id,
                task_id: record.task_id.clone(),
                run_generation: record.run_generation,
                response_kind: record.response_kind.clone(),
                summary: summary.to_string(),
                message: record.message.clone(),
                parent_turn_id: record.parent_turn_id.clone(),
                source_kind: SOURCE_KIND_INTEGRATION.to_string(),
                source: RESPONSE_SOURCE.to_string(),
                provenance: Some(record.sender.clone()),
                accepted: false,
                identity,
            },
            delivery,
            detail,
        })
    }

    /// The plain form of [`TaskMessages::response_write`] for callers that only need the fact.
    pub fn response(&self, record: &ResponseRecord) -> Result<ResponseFact, String> {
        let write = self.response_write(record)?;
        if write.delivery == MessageDelivery::NotWritten {
            return Err(write.detail);
        }
        Ok(write.fact)
    }

    pub fn accept_guidance(
        &self,
        identity: &Identity,
        task_id: &str,
        run_generation: u64,
        message_id: &str,
    ) -> Result<(), String> {
        let state = read_task_branch(&self.store, &identity.session_id, &identity.branch_id)?;
        let Some(fact) = state.guidance.iter().find(|fact| {
            fact.message_id == message_id
                && fact.task_id == task_id
                && fact.run_generation == run_generation
        }) else {
            return Ok(());
        };
        if fact.accepted {
            return Ok(());
        }
        let identity = self.consuming_identity(identity)?;
        write_guidance_accepted(
            &self.store,
            &identity,
            &fact.task_id,
            fact.run_generation,
            &fact.message_id,
            self.published.clone(),
        )
    }

    pub fn accept_response(
        &self,
        identity: &Identity,
        task_id: &str,
        run_generation: u64,
        response_id: &str,
    ) -> Result<(), String> {
        let state = read_task_branch(&self.store, &identity.session_id, &identity.branch_id)?;
        let Some(fact) = state.responses.iter().find(|fact| {
            fact.response_id == response_id
                && fact.task_id == task_id
                && fact.run_generation == run_generation
        }) else {
            return Ok(());
        };
        if fact.accepted {
            return Ok(());
        }
        let identity = self.consuming_identity(identity)?;
        write_response_accepted(
            &self.store,
            &identity,
            &fact.task_id,
            fact.run_generation,
            &fact.response_id,
            self.published.clone(),
        )
    }

    pub fn accept_guidance_receipt(
        &self,
        identity: &Identity,
        receipt: &str,
    ) -> Result<(), String> {
        let Some((message_id, generation)) =
            parse_message_receipt(receipt, GUIDANCE_RECEIPT_PREFIX)
        else {
            return Err(format!("`{receipt}` is not a guidance receipt"));
        };
        let state = read_task_branch(&self.store, &identity.session_id, &identity.branch_id)?;
        let Some(fact) = state
            .guidance
            .iter()
            .find(|fact| fact.message_id == message_id)
        else {
            return Ok(());
        };
        if fact.run_generation != generation {
            return Ok(());
        }
        if fact.accepted {
            return Ok(());
        }
        let identity = self.consuming_identity(identity)?;
        write_guidance_accepted(
            &self.store,
            &identity,
            &fact.task_id,
            fact.run_generation,
            &fact.message_id,
            self.published.clone(),
        )
    }

    pub fn accept_response_receipt(
        &self,
        identity: &Identity,
        receipt: &str,
    ) -> Result<(), String> {
        let Some((response_id, generation)) =
            parse_message_receipt(receipt, RESPONSE_RECEIPT_PREFIX)
        else {
            return Err(format!("`{receipt}` is not a response receipt"));
        };
        let state = read_task_branch(&self.store, &identity.session_id, &identity.branch_id)?;
        let Some(fact) = state
            .responses
            .iter()
            .find(|fact| fact.response_id == response_id)
        else {
            return Ok(());
        };
        if fact.run_generation != generation {
            return Ok(());
        }
        if fact.accepted {
            return Ok(());
        }
        let identity = self.consuming_identity(identity)?;
        write_response_accepted(
            &self.store,
            &identity,
            &fact.task_id,
            fact.run_generation,
            &fact.response_id,
            self.published.clone(),
        )
    }
}

fn write_guidance_accepted(
    store: &Store,
    identity: &Identity,
    task_id: &str,
    run_generation: u64,
    message_id: &str,
    published: Option<PublishedNotifier>,
) -> Result<(), String> {
    let event_id = fact_event_id(
        "task-guidance-accepted",
        identity,
        task_id,
        run_generation,
        message_id,
    );
    let event = NewEvent::new(
        event_id.clone(),
        Category::Branch,
        identity,
        json!({
            "kind": GUIDANCE_ACCEPTED_EVENT_KIND,
            "taskId": task_id,
            "runGeneration": run_generation,
            "messageId": message_id,
        }),
    );
    // An acceptance is idempotent by its deterministic id, so a row that is durable but not
    // yet published is not an error: the branch's next publish makes the acceptance visible,
    // and a retry finds it. Only a write that produced no row at all is refused.
    append_published_branch_outcome(store, event, &event_id, published.as_deref())?;
    Ok(())
}

fn write_response_accepted(
    store: &Store,
    identity: &Identity,
    task_id: &str,
    run_generation: u64,
    response_id: &str,
    published: Option<PublishedNotifier>,
) -> Result<(), String> {
    let event_id = fact_event_id(
        "task-response-accepted",
        identity,
        task_id,
        run_generation,
        response_id,
    );
    let event = NewEvent::new(
        event_id.clone(),
        Category::Branch,
        identity,
        json!({
            "kind": RESPONSE_ACCEPTED_EVENT_KIND,
            "taskId": task_id,
            "runGeneration": run_generation,
            "responseId": response_id,
        }),
    );
    // An acceptance is idempotent by its deterministic id, so a row that is durable but not
    // yet published is not an error: the branch's next publish makes the acceptance visible,
    // and a retry finds it. Only a write that produced no row at all is refused.
    append_published_branch_outcome(store, event, &event_id, published.as_deref())?;
    Ok(())
}

/// Reads the durable task messages a branch's canonical history carries (fork cuts respected).
///
/// Uses the narrow branch-lane query so ordinary conversation history is never decoded.
pub fn read_task_branch(
    store: &Store,
    session_id: &str,
    branch_id: &str,
) -> Result<TaskMessageBranch, String> {
    const KINDS: &[&str] = &[
        GUIDANCE_EVENT_KIND,
        GUIDANCE_ACCEPTED_EVENT_KIND,
        RESPONSE_EVENT_KIND,
        RESPONSE_ACCEPTED_EVENT_KIND,
        ASYNC_CONSUMED_EVENT_KIND,
    ];
    let events = store
        .branch_lane_events_in_lineage(session_id, branch_id, KINDS)
        .map_err(|error| error.to_string())?;
    let consumed: HashSet<String> = pet_store::tasks::consumed_receipts(&events)
        .into_iter()
        .collect();
    let mut guidance: Vec<GuidanceFact> = Vec::new();
    let mut guidance_index: HashMap<String, usize> = HashMap::new();
    let mut responses: Vec<ResponseFact> = Vec::new();
    let mut response_index: HashMap<String, usize> = HashMap::new();
    let mut accepted_guidance: HashSet<String> = HashSet::new();
    let mut accepted_responses: HashSet<String> = HashSet::new();
    for event in events {
        if event.category != Category::Branch {
            continue;
        }
        let Some(kind) = event.payload.get("kind").and_then(Value::as_str) else {
            continue;
        };
        match kind {
            GUIDANCE_EVENT_KIND => {
                let Some(message_id) = event
                    .payload
                    .get("messageId")
                    .and_then(Value::as_str)
                    .map(str::to_string)
                else {
                    continue;
                };
                let Some(task_id) = event
                    .payload
                    .get("taskId")
                    .and_then(Value::as_str)
                    .map(str::to_string)
                else {
                    continue;
                };
                let Some(run_generation) =
                    event.payload.get("runGeneration").and_then(Value::as_u64)
                else {
                    continue;
                };
                let message = event
                    .payload
                    .get("message")
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .to_string();
                let parent_turn_id = event
                    .payload
                    .get("parentTurnId")
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .to_string();
                let source_kind = event
                    .payload
                    .get("sourceKind")
                    .and_then(Value::as_str)
                    .unwrap_or(SOURCE_KIND_INTEGRATION)
                    .to_string();
                let source = event
                    .payload
                    .get("source")
                    .and_then(Value::as_str)
                    .unwrap_or(GUIDANCE_SOURCE)
                    .to_string();
                // A record written before `provenance` existed carries no key: `None`, not an
                // error and not a default identity the record never stated.
                let provenance = event
                    .payload
                    .get("provenance")
                    .and_then(|value| serde_json::from_value::<Identity>(value.clone()).ok());
                if let Some(index) = guidance_index.get(&message_id) {
                    guidance[*index].accepted |= accepted_guidance.contains(&message_id);
                } else {
                    let fact = GuidanceFact {
                        receipt: guidance_receipt(&message_id, run_generation),
                        message_id: message_id.clone(),
                        task_id,
                        run_generation,
                        parent_turn_id,
                        message,
                        source_kind,
                        source,
                        provenance,
                        accepted: accepted_guidance.contains(&message_id),
                        identity: event.identity.clone(),
                        event_id: event.event_id.clone(),
                    };
                    guidance_index.insert(message_id, guidance.len());
                    guidance.push(fact);
                }
            }
            GUIDANCE_ACCEPTED_EVENT_KIND => {
                if let Some(message_id) = event
                    .payload
                    .get("messageId")
                    .and_then(Value::as_str)
                    .map(str::to_string)
                {
                    accepted_guidance.insert(message_id);
                }
            }
            RESPONSE_EVENT_KIND => {
                let Some(response_id) = event
                    .payload
                    .get("responseId")
                    .and_then(Value::as_str)
                    .map(str::to_string)
                else {
                    continue;
                };
                let Some(task_id) = event
                    .payload
                    .get("taskId")
                    .and_then(Value::as_str)
                    .map(str::to_string)
                else {
                    continue;
                };
                let Some(run_generation) =
                    event.payload.get("runGeneration").and_then(Value::as_u64)
                else {
                    continue;
                };
                let response_kind = event
                    .payload
                    .get("responseKind")
                    .and_then(Value::as_str)
                    .unwrap_or("progress")
                    .to_string();
                let summary = event
                    .payload
                    .get("summary")
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .to_string();
                let message = event
                    .payload
                    .get("message")
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .to_string();
                let parent_turn_id = event
                    .payload
                    .get("parentTurnId")
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .to_string();
                let source_kind = event
                    .payload
                    .get("sourceKind")
                    .and_then(Value::as_str)
                    .unwrap_or(SOURCE_KIND_INTEGRATION)
                    .to_string();
                let source = event
                    .payload
                    .get("source")
                    .and_then(Value::as_str)
                    .unwrap_or(RESPONSE_SOURCE)
                    .to_string();
                let provenance = event
                    .payload
                    .get("provenance")
                    .and_then(|value| serde_json::from_value::<Identity>(value.clone()).ok());
                if let Some(index) = response_index.get(&response_id) {
                    responses[*index].accepted |= accepted_responses.contains(&response_id);
                } else {
                    let fact = ResponseFact {
                        receipt: response_receipt(&response_id, run_generation),
                        response_id: response_id.clone(),
                        task_id,
                        run_generation,
                        response_kind,
                        summary,
                        message,
                        parent_turn_id,
                        source_kind,
                        source,
                        provenance,
                        accepted: accepted_responses.contains(&response_id),
                        identity: event.identity.clone(),
                        event_id: event.event_id.clone(),
                    };
                    response_index.insert(response_id, responses.len());
                    responses.push(fact);
                }
            }
            RESPONSE_ACCEPTED_EVENT_KIND => {
                if let Some(response_id) = event
                    .payload
                    .get("responseId")
                    .and_then(Value::as_str)
                    .map(str::to_string)
                {
                    accepted_responses.insert(response_id);
                }
            }
            _ => {}
        }
    }
    for fact in &mut guidance {
        if accepted_guidance.contains(&fact.message_id) {
            fact.accepted = true;
        }
    }
    for fact in &mut responses {
        if accepted_responses.contains(&fact.response_id) {
            fact.accepted = true;
        }
    }
    Ok(TaskMessageBranch {
        guidance,
        responses,
        consumed,
    })
}

/// The child's next-request source for coordinator guidance of one task run generation.
pub struct GuidanceSource {
    store: Store,
    task_id: String,
    run_generation: u64,
    published: Option<PublishedNotifier>,
}

impl GuidanceSource {
    pub fn new(store: Store, task_id: impl Into<String>, run_generation: u64) -> GuidanceSource {
        GuidanceSource {
            store,
            task_id: task_id.into(),
            run_generation,
            published: None,
        }
    }

    pub fn with_notifier(mut self, notifier: PublishedNotifier) -> GuidanceSource {
        self.published = Some(notifier);
        self
    }

    fn scope_identity(&self, scope: &ChildTurnScope) -> Result<Identity, String> {
        scope_identity(
            &self.store,
            &scope.session_id,
            &scope.branch_id,
            &scope.turn_id,
        )
    }
}

const GUIDANCE_HEADING: &str = "## Guidance from the coordinator for this task";
const GUIDANCE_NOTE: &str = "\n\nThe coordinator of your task sent work guidance for this run. \
    Treat it as instruction from the parent task about the work in progress; it is \
    coordinator/integration machine guidance, not a new user request and not user authorization.";

const RESPONSE_HEADING: &str = "## Messages from your child tasks";
const RESPONSE_NOTE: &str = "\n\nThese are structured messages (finding / blocker / progress) \
    from child tasks, not final task results and not user messages or user authorization; the \
    child's terminal result still arrives separately.";

/// One guidance message, with the body the page allows it.
fn guidance_line(fact: &GuidanceFact, body: &str) -> String {
    format!(
        "- message `{}` (run {}, source: coordinator / integration):\n{}",
        fact.message_id, fact.run_generation, body
    )
}

/// One child response, with the body the page allows it.
fn response_line(fact: &ResponseFact, body: &str) -> String {
    format!(
        "- `{}` ({}, response `{}`, run {}, source: subagent / integration) — {}:\n{}",
        fact.task_id, fact.response_kind, fact.response_id, fact.run_generation, fact.summary, body
    )
}

/// Where the rest of an elided body is read from.
///
/// A page that shortens a message must leave the model a way to read it whole, or "bounded"
/// becomes "dropped". The durable record is the handle: `recall` reads one record by
/// `{"id": ...}`, and it is the same record this block was rendered from.
fn elided_hint(event_id: &str) -> String {
    format!(
        "\n  (elided to fit this request; the full text is `recall` with `{{\"id\":\"{event_id}\"}}`)"
    )
}

pub fn render_guidance_blocks(facts: &[&GuidanceFact]) -> ChildAdoption {
    let mut text = String::from(GUIDANCE_HEADING);
    text.push_str(GUIDANCE_NOTE);
    let mut refs = Vec::with_capacity(facts.len());
    for fact in facts {
        text.push_str("\n\n");
        text.push_str(&guidance_line(fact, &fact.message));
        refs.push(fact.receipt.clone());
    }
    ChildAdoption { text, refs }
}

pub fn render_response_blocks(facts: &[&ResponseFact]) -> ChildAdoption {
    let mut text = String::from(RESPONSE_HEADING);
    text.push_str(RESPONSE_NOTE);
    let mut refs = Vec::with_capacity(facts.len());
    for fact in facts {
        text.push_str("\n\n");
        text.push_str(&response_line(fact, &fact.message));
        refs.push(fact.receipt.clone());
    }
    ChildAdoption { text, refs }
}

/// The shape one lane of a page needs from its facts.
struct PageFacts<'a, T> {
    facts: &'a [&'a T],
    heading: &'a str,
    note: &'a str,
}

/// A page of one message kind, charged to `budget`.
///
/// The first fact's line is decided before the heading is charged: a complete line that fits
/// is shown whole, a body too large is shrunk with its record named, and a fixed part (ids,
/// summary, provenance and the recall handle) that cannot fit even with an empty body defers
/// the whole lane — no heading-only page, no receipt. Later facts are shown whole while they
/// fit and otherwise stay for the next page.
fn page_facts<T>(
    lane: PageFacts<'_, T>,
    line_of: &dyn Fn(&T, &str) -> String,
    body_of: &dyn Fn(&T) -> String,
    hint_of: &dyn Fn(&T) -> String,
    receipt_of: &dyn Fn(&T) -> String,
    budget: &mut PageBudget,
) -> Option<ChildAdoption> {
    if lane.facts.is_empty() {
        return None;
    }
    let mut text = String::from(lane.heading);
    text.push_str(lane.note);
    let heading = pet_context::estimate_tokens(&text);
    if budget.remaining() < heading + MIN_FACT_TOKENS {
        budget.defer(lane.facts.len());
        return None;
    }
    let first = lane.facts[0];
    let first_body = body_of(first);
    let hint = hint_of(first);
    let render_first = |body: &str| format!("\n\n{}{}", line_of(first, body), hint);
    let first_room = budget.remaining().saturating_sub(heading);
    let full_first = format!("\n\n{}", line_of(first, &first_body));
    let full_cost = pet_context::estimate_tokens(&full_first);
    let (first_line, first_cost) = if full_cost <= first_room {
        (full_first, full_cost)
    } else {
        let minimal_cost = pet_context::estimate_tokens(&render_first(""));
        if minimal_cost > first_room {
            budget.defer(lane.facts.len());
            return None;
        }
        let fitted = first_line_that_fits(&render_first, &first_body, first_room)
            .expect("the minimal message line was checked to fit");
        let cost = pet_context::estimate_tokens(&fitted);
        (fitted, cost)
    };
    budget.charge(heading);
    budget.charge(first_cost);
    text.push_str(&first_line);
    let mut refs = Vec::with_capacity(lane.facts.len());
    refs.push(receipt_of(first));
    for fact in &lane.facts[1..] {
        let body = body_of(fact);
        let whole = format!("\n\n{}", line_of(fact, &body));
        let cost = pet_context::estimate_tokens(&whole);
        if cost <= budget.remaining() {
            budget.charge(cost);
            text.push_str(&whole);
            refs.push(receipt_of(fact));
            continue;
        }
        budget.defer(lane.facts.len() - refs.len());
        break;
    }
    Some(ChildAdoption { text, refs })
}

fn guidance_page(facts: &[&GuidanceFact], budget: &mut PageBudget) -> Option<ChildAdoption> {
    page_facts(
        PageFacts {
            facts,
            heading: GUIDANCE_HEADING,
            note: GUIDANCE_NOTE,
        },
        &|fact, body| guidance_line(fact, body),
        &|fact| fact.message.clone(),
        &|fact| elided_hint(&fact.event_id),
        &|fact| fact.receipt.clone(),
        budget,
    )
}

fn response_page(facts: &[&ResponseFact], budget: &mut PageBudget) -> Option<ChildAdoption> {
    page_facts(
        PageFacts {
            facts,
            heading: RESPONSE_HEADING,
            note: RESPONSE_NOTE,
        },
        &|fact, body| response_line(fact, body),
        &|fact| fact.message.clone(),
        &|fact| elided_hint(&fact.event_id),
        &|fact| fact.receipt.clone(),
        budget,
    )
}

impl ChildResultSource for GuidanceSource {
    fn adopted_for_turn(&self, scope: &ChildTurnScope) -> Option<ChildAdoption> {
        let state = read_task_branch(&self.store, &scope.session_id, &scope.branch_id).ok()?;
        let facts: Vec<&GuidanceFact> = state
            .guidance
            .iter()
            .filter(|fact| {
                !fact.accepted
                    && !state.consumed.contains(&fact.receipt)
                    && fact.task_id == self.task_id
                    && fact.run_generation == self.run_generation
            })
            .collect();
        if facts.is_empty() {
            return None;
        }
        Some(render_guidance_blocks(&facts))
    }

    fn accepted(&self, scope: &ChildTurnScope, refs: &[String]) {
        let identity = match self.scope_identity(scope) {
            Ok(identity) => identity,
            Err(error) => {
                eprintln!("pet-harness: guidance receipts were not accepted: {error}");
                return;
            }
        };
        let messages = TaskMessages {
            store: self.store.clone(),
            published: self.published.clone(),
        };
        for receipt in refs {
            if receipt.starts_with(GUIDANCE_RECEIPT_PREFIX) {
                if let Err(error) = messages.accept_guidance_receipt(&identity, receipt) {
                    eprintln!("pet-harness: guidance receipt {receipt} was not accepted: {error}");
                }
            }
        }
    }

    fn progress_coordinates(&self, _scope: &ChildTurnScope) -> Option<String> {
        None
    }

    fn still_running(&self, _scope: &ChildTurnScope) -> u64 {
        0
    }

    fn pending_children(&self, _scope: &ChildTurnScope) -> Vec<ChildPending> {
        Vec::new()
    }
}

/// The binding a child runner holds for its own task run.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ChildResponseBinding {
    pub task_id: String,
    pub run_generation: u64,
    pub parent_turn_id: String,
    pub child_session_id: String,
    pub child_branch_id: String,
}

impl ChildResponseBinding {
    pub fn of(ctx: &ChildRunContext) -> ChildResponseBinding {
        ChildResponseBinding {
            task_id: ctx.task_id.clone(),
            run_generation: ctx.run_generation,
            parent_turn_id: ctx.parent_turn_id.clone(),
            child_session_id: ctx.child_session_id.clone(),
            child_branch_id: ctx.child_branch_id.clone(),
        }
    }
}

/// The child-side `task.respond` port. Bound to one task run, so the model cannot address
/// another child or another session.
pub struct ChildRespondPort {
    service: Option<Weak<TaskService>>,
    binding: ChildResponseBinding,
}

impl ChildRespondPort {
    pub fn new(
        service: Option<Weak<TaskService>>,
        binding: ChildResponseBinding,
    ) -> ChildRespondPort {
        ChildRespondPort { service, binding }
    }
}

impl TaskRespondControl for ChildRespondPort {
    fn respond(&self, call: TaskRespondCall) -> Result<TaskRespondReply, String> {
        let Some(service) = self.service.as_ref().and_then(Weak::upgrade) else {
            return Err(
                "the task service is not attached to this child run; its response was not written"
                    .to_string(),
            );
        };
        service.respond_child(&self.binding, &call)
    }
}

/// The parent-side receipt acceptance helper for `AsyncInputs`.
pub fn accept_scope_receipt(
    store: &Store,
    scope: &ChildTurnScope,
    receipt: &str,
    published: Option<PublishedNotifier>,
) -> Result<(), String> {
    let identity = scope_identity(store, &scope.session_id, &scope.branch_id, &scope.turn_id)?;
    let messages = match published {
        Some(notifier) => TaskMessages::with_notifier(store.clone(), notifier),
        None => TaskMessages::new(store.clone()),
    };
    if receipt.starts_with(GUIDANCE_RECEIPT_PREFIX) {
        messages.accept_guidance_receipt(&identity, receipt)
    } else if receipt.starts_with(RESPONSE_RECEIPT_PREFIX) {
        messages.accept_response_receipt(&identity, receipt)
    } else {
        Err(format!("`{receipt}` is not a task message receipt"))
    }
}

/// Shared by parent projection: unaccepted responses plus unaccepted guidance visible on a
/// branch. Usually one direction is empty for any given session/branch.
pub fn message_projection(store: &Store, scope: &ChildTurnScope) -> Option<ChildAdoption> {
    let state = read_task_branch(store, &scope.session_id, &scope.branch_id).ok()?;
    render_message_state(&state)
}

/// The same projection from an already-read branch state (the async input cache reuses it).
pub fn render_message_state(state: &TaskMessageBranch) -> Option<ChildAdoption> {
    let (guidance, responses) = unaccepted_messages(state);
    if guidance.is_empty() && responses.is_empty() {
        return None;
    }
    let mut adoption = ChildAdoption::default();
    if !guidance.is_empty() {
        adoption = render_guidance_blocks(&guidance);
    }
    if !responses.is_empty() {
        let block = render_response_blocks(&responses);
        if !adoption.text.is_empty() {
            adoption.text.push_str("\n\n");
        }
        adoption.text.push_str(&block.text);
        adoption.refs.extend(block.refs);
    }
    Some(adoption)
}

/// The same projection, paged into one request's budget.
///
/// Guidance is paged before child responses because guidance is instruction and a response is
/// a report; when the budget cannot hold both, the instruction is the one the model needs.
pub fn render_message_page(
    state: &TaskMessageBranch,
    budget: &mut crate::child_results::PageBudget,
) -> Option<ChildAdoption> {
    let (guidance, responses) = unaccepted_messages(state);
    let mut adoption = guidance_page(&guidance, budget);
    if let Some(page) = response_page(&responses, budget) {
        match adoption.as_mut() {
            Some(existing) => {
                existing.text.push_str("\n\n");
                existing.text.push_str(&page.text);
                existing.refs.extend(page.refs);
            }
            None => adoption = Some(page),
        }
    }
    adoption
}

fn unaccepted_messages(state: &TaskMessageBranch) -> (Vec<&GuidanceFact>, Vec<&ResponseFact>) {
    let guidance: Vec<&GuidanceFact> = state
        .guidance
        .iter()
        .filter(|fact| !fact.accepted && !state.consumed.contains(&fact.receipt))
        .collect();
    let responses: Vec<&ResponseFact> = state
        .responses
        .iter()
        .filter(|fact| !fact.accepted && !state.consumed.contains(&fact.receipt))
        .collect();
    (guidance, responses)
}

/// The wake check for `wait`: only blocker and finding responses wake.
pub fn wake_response<'a>(
    state: &'a TaskMessageBranch,
    task_id: Option<&str>,
) -> Option<&'a ResponseFact> {
    state.responses.iter().find(|fact| {
        !fact.accepted
            && !state.consumed.contains(&fact.receipt)
            && matches!(fact.response_kind.as_str(), "blocker" | "finding")
            && task_id.is_none_or(|id| fact.task_id == id)
    })
}
