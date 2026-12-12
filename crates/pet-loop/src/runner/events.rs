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
        let written = match projection {
            Some(projection) => self
                .store()
                .append_operation_settlement(new_events, vec![projection])?,
            None => self.store().append_events(new_events)?,
        };
        self.publish_written(&written)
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
        let written = self.store().append_admitted_intent(NewEvent::new(
            event_id,
            Category::UserIntent,
            &self.identity,
            payload,
        ))?;
        self.publish_written(&written)?;
        written
            .into_iter()
            .next()
            .ok_or_else(|| LoopError::Internal("missing intent".into()))
    }

    pub(super) fn publish_written(
        &mut self,
        written: &[EventEnvelope],
    ) -> Result<Vec<EventEnvelope>, LoopError> {
        let max_sequence = written
            .iter()
            .map(|event| event.sequence)
            .max()
            .unwrap_or(0);
        let session = self.identity.session_id.clone();
        let branch = self.identity.branch_id.clone();
        let published = self
            .store()
            .publish_through(&session, &branch, max_sequence)?;
        for event in &published {
            self.control.display.durable(event);
        }
        self.events_written += published.len() as u64;
        Ok(published)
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
        let content_ref = self.store().put_blob(text.as_bytes())?;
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
        let intent_payload = json!({
            "submissionId": submission_id,
            "acceptanceReceiptRef": receipt.receipt_id,
            "intentKind": "user_message",
            "sourceKind": self.source_kind_name(),
            "payloadDigest": payload_digest,
            "canonicalizationVersion": "g1-cjson-v1",
            "contentRef": content_ref,
        });
        self.emit_intent(intent_payload)?;
        Ok(())
    }
}
