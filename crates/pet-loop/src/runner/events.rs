use super::TurnSession;
use crate::LoopError;
use pet_kernel::canonical::payload_digest;
use pet_kernel::event::{Category, EventEnvelope};
use pet_kernel::{AcceptOutcome, DedupKey, Identity};
use pet_store::NewEvent;
use serde_json::{json, Value};

impl TurnSession<'_> {
    fn next_event_id(&mut self) -> String {
        self.event_counter += 1;
        format!("event:{}-{}", self.turn_suffix, self.event_counter)
    }

    pub(super) async fn emit(
        &mut self,
        category: Category,
        identity: &Identity,
        payload: Value,
    ) -> Result<EventEnvelope, LoopError> {
        let mut events = self
            .emit_batch(vec![(category, identity.clone(), payload)])
            .await?;
        // One written event in, one envelope matched by that written event's id out. The
        // number of rows *this* publish call happened to mark is not the answer: another
        // writer may already have published the row while keeping its notification ordered.
        events
            .pop()
            .ok_or_else(|| LoopError::Internal("an emit produced no event".to_string()))
    }

    /// Writes a batch in one transaction, then publishes it as its own step and
    /// notifies the transport. A subscriber therefore never sees an unpublished
    /// record, and a batch is either entirely durable or entirely absent.
    pub(super) async fn emit_batch(
        &mut self,
        entries: Vec<(Category, Identity, Value)>,
    ) -> Result<Vec<EventEnvelope>, LoopError> {
        self.emit_with_operation_projection(entries, None)
    }

    pub(super) fn emit_with_operation_projection(
        &mut self,
        entries: Vec<(Category, Identity, Value)>,
        projection: Option<(String, pet_kernel::event::OperationState)>,
    ) -> Result<Vec<EventEnvelope>, LoopError> {
        if entries.is_empty() {
            return Ok(Vec::new());
        }
        let new_events = self.prepare_events(entries);
        self.write_and_publish(move |gate| match projection {
            Some(projection) => gate.append_operation_settlement(new_events, vec![projection]),
            None => gate.append_events(new_events),
        })
    }

    pub(super) fn prepare_events(
        &mut self,
        entries: Vec<(Category, Identity, Value)>,
    ) -> Vec<NewEvent> {
        entries
            .into_iter()
            .map(|(category, identity, payload)| {
                NewEvent::new(self.next_event_id(), category, &identity, payload)
            })
            .collect()
    }

    pub(super) fn emit_intent(&mut self, payload: Value) -> Result<EventEnvelope, LoopError> {
        let event_id = self.next_event_id();
        let identity = self.identity.clone();
        let written = self.write_and_publish(move |gate| {
            gate.append_admitted_intent(NewEvent::new(
                event_id,
                Category::UserIntent,
                &identity,
                payload,
            ))
        })?;
        written
            .into_iter()
            .next()
            .ok_or_else(|| LoopError::Internal("missing intent".into()))
    }

    /// Appends prepared events and publishes them inside one per-branch gate, returning the
    /// published envelope for every written event id.
    pub(super) fn append_events_published(
        &mut self,
        entries: Vec<NewEvent>,
    ) -> Result<Vec<EventEnvelope>, LoopError> {
        self.write_and_publish(move |gate| gate.append_events(entries))
    }

    fn write_and_publish(
        &mut self,
        append: impl FnOnce(
            &pet_store::BranchPublish<'_>,
        ) -> Result<Vec<EventEnvelope>, pet_store::StoreError>,
    ) -> Result<Vec<EventEnvelope>, LoopError> {
        let session = self.identity.session_id.clone();
        let branch = self.identity.branch_id.clone();
        let store = self.store().clone();
        let display = self.control.display.clone();
        let (returned, published_count) =
            store.with_branch_publish_lock(&session, &branch, |gate| {
                let written = append(gate)?;
                if written.is_empty() {
                    return Ok((Vec::new(), 0u64));
                }
                pet_kernel::failpoint::hit(pet_kernel::failpoint::EMIT_AFTER_APPEND);
                let max_sequence = written
                    .iter()
                    .map(|event| event.sequence)
                    .max()
                    .unwrap_or(0);
                let published = gate.publish_through(&session, &branch, max_sequence)?;
                for event in &published {
                    display.durable(event);
                }
                let mut returned = Vec::with_capacity(written.len());
                for original in &written {
                    if let Some(found) = published
                        .iter()
                        .find(|event| event.event_id == original.event_id)
                    {
                        returned.push(found.clone());
                        continue;
                    }
                    // The row was written by this batch but another publisher (`publish_through`
                    // also takes this gate, so only a direct pre-publish can do this) had already
                    // marked it published. Still answer for the written id, and require the
                    // durable row to show it really is published.
                    let stored = gate.event_by_id(&original.event_id)?.ok_or_else(|| {
                        pet_store::StoreError::IllegalState(format!(
                            "event {} disappeared after append",
                            original.event_id
                        ))
                    })?;
                    if stored.watermark.published_at.is_none() {
                        return Err(pet_store::StoreError::IllegalState(format!(
                            "event {} was written but is not published",
                            original.event_id
                        )));
                    }
                    returned.push(stored);
                }
                let written_count = returned.len() as u64;
                Ok((returned, written_count))
            })?;
        self.events_written += published_count;
        Ok(returned)
    }

    /// The turn's transport, as the contract names it.
    ///
    /// The submission's own statement wins; the process default is only what a submitter
    /// that said nothing falls back to.
    pub(super) fn source_kind_name(&self) -> &'static str {
        // The turn's own transport when its submitter said so, the process default
        // otherwise. The spelling lives in one place (`SourceKind::as_str`), so the record,
        // the payload parser that accepts a name and the refusal message that lists the
        // names cannot disagree about what `island` is called.
        self.request
            .source_kind
            .unwrap_or(self.runner.config.source_kind)
            .as_str()
    }

    /// Accepts and admits one machine-authored note into the turn's own history.
    ///
    /// Accepted and admitted like any other submission — its own submission id, its own
    /// receipt — so the record shows the turn continued because something was accepted,
    /// not because the loop talked to itself.
    pub(super) async fn write_note(
        &mut self,
        marker: &str,
        ordinal: u32,
        text: String,
    ) -> Result<(), LoopError> {
        let submission_id = format!("submission:{}-{marker}-{ordinal}", self.turn_suffix);
        let receipt_id = format!("receipt:{}-{marker}-{ordinal}", self.turn_suffix);
        // The note's bytes are this pass's, so the claim lasts until the intent that names
        // them is published below.
        let content = self.store().put_blob_owned(text.as_bytes())?;
        let payload = json!({"text": text});
        let dedup = DedupKey::from_identity(&self.identity, &submission_id);
        let receipt = match self
            .store()
            .accept_submission(&dedup, &payload, &receipt_id, None)?
        {
            AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
            AcceptOutcome::Conflict { .. } => {
                return Err(LoopError::Internal(format!(
                    "{submission_id} was already accepted with a different payload"
                )));
            }
        };
        let payload_digest = payload_digest(&payload)
            .map_err(|error| LoopError::Internal(format!("note digest: {error}")))?;
        // Machine notes are loop-injected steering-class records, not human CLI input.
        // Reuse existing schema enum values (`steering` / `integration`, same pair the
        // checkpoint machine path already writes) plus `applicationSource.machine` so
        // store readers, history recall and summary task pinning all distinguish them
        // without changing the wire contract. `write_note` emits no user steering
        // submission and expects no `SteeringReceipt` pairing for these internal notes.
        let intent_payload = json!({
            "submissionId": submission_id,
            "acceptanceReceiptRef": receipt.receipt_id,
            "intentKind": "steering",
            "sourceKind": "integration",
            "payloadDigest": payload_digest,
            "canonicalizationVersion": "g1-cjson-v1",
            "applicationSource": {"machine": {"source": "harness", "subtype": marker}},
            "contentRef": content.reference().clone(),
        });
        self.emit_intent(intent_payload)?;
        content.adopt();
        Ok(())
    }
}
