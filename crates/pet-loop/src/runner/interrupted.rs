use super::model::{attempt_usage_row, RequestIntent};
use crate::usage::{missing_usage_requests, previous_round_usage, RequestUsageRecord};
use pet_kernel::event::TurnUsage;
use pet_kernel::ports::{AttemptLedger, Usage, USAGE_MISSING_PROVIDER_DID_NOT_REPORT};
use pet_kernel::Identity;
use std::future::Future;
use std::sync::{Arc, Mutex};

/// Held by the hard deadline owner, not just by the turn it can drop. No disk I/O
/// in Drop: recovery persists the snapshot after the runner has stopped polling.
#[derive(Clone, Default)]
pub struct InterruptedUsage(Arc<Mutex<Snapshot>>);

#[derive(Default)]
struct Snapshot {
    identity: Option<Identity>,
    rows: Vec<RequestUsageRecord>,
}

tokio::task_local! {
    static CAPTURE: InterruptedUsage;
}

impl InterruptedUsage {
    pub async fn scope<T>(&self, future: impl Future<Output = T>) -> T {
        CAPTURE.scope(self.clone(), future).await
    }

    pub fn bind_current(identity: &Identity) {
        let _ = CAPTURE.try_with(|capture| {
            capture.0.lock().unwrap().identity = Some(identity.clone());
        });
    }

    pub fn terminal_usage(&self) -> Option<(Identity, TurnUsage)> {
        let snapshot = self.0.lock().unwrap();
        let identity = snapshot.identity.clone()?;
        let missing_request_ids = missing_usage_requests(&snapshot.rows);
        Some((
            identity,
            TurnUsage {
                requests: snapshot
                    .rows
                    .iter()
                    .map(RequestUsageRecord::to_event_block)
                    .collect(),
                usage_complete: missing_request_ids.is_empty(),
                missing_request_ids,
            },
        ))
    }
}

pub(super) fn booked(row: &RequestUsageRecord) {
    let _ = CAPTURE.try_with(|capture| capture.0.lock().unwrap().rows.push(row.clone()));
}

pub(super) fn track_request(
    request_id: &str,
    intent: RequestIntent,
    epoch: &str,
    prompt_tokens: u64,
    composition: Option<pet_context::ContextComposition>,
    ledger: AttemptLedger,
) -> Option<InFlightRequest> {
    CAPTURE
        .try_with(|capture| {
            let snapshot = capture.0.lock().unwrap();
            InFlightRequest {
                capture: capture.clone(),
                request_id: request_id.into(),
                intent,
                epoch: epoch.into(),
                prompt_tokens,
                composition,
                ledger,
                booked_before: snapshot.rows.len(),
            }
        })
        .ok()
}

pub(super) struct InFlightRequest {
    capture: InterruptedUsage,
    request_id: String,
    intent: RequestIntent,
    epoch: String,
    prompt_tokens: u64,
    composition: Option<pet_context::ContextComposition>,
    ledger: AttemptLedger,
    booked_before: usize,
}

impl Drop for InFlightRequest {
    fn drop(&mut self) {
        let sent = self.ledger.sent();
        let mut observed = self.ledger.observed_usage();
        let mut snapshot = self.capture.0.lock().unwrap();
        let already_booked = snapshot.rows.len() - self.booked_before;
        if sent.is_empty() && already_booked == 0 && self.ledger.invocation_started() {
            let row = attempt_usage_row(
                &self.request_id,
                self.intent,
                &self.epoch,
                self.prompt_tokens,
                self.composition.take(),
                observed
                    .take()
                    .unwrap_or_else(|| Usage::missing(USAGE_MISSING_PROVIDER_DID_NOT_REPORT)),
                1,
                None,
                None,
                None,
                previous_round_usage(&snapshot.rows),
            );
            snapshot.rows.push(row);
        }
        for (index, frame) in sent.iter().enumerate().skip(already_booked) {
            let usage = if index + 1 == sent.len() {
                observed.take()
            } else {
                None
            };
            let usage = usage.unwrap_or_else(|| {
                Usage::missing(
                    frame
                        .failure_stage
                        .map_or(USAGE_MISSING_PROVIDER_DID_NOT_REPORT, |stage| {
                            stage.usage_missing_reason()
                        }),
                )
            });
            let composition = self.composition.clone().map(|mut composition| {
                composition.charge_reviewed_slot(frame.delta);
                composition
            });
            let row = attempt_usage_row(
                &self.request_id,
                self.intent,
                &self.epoch,
                frame.prompt_tokens,
                composition,
                usage,
                index as u32 + 1,
                None,
                None,
                None,
                previous_round_usage(&snapshot.rows),
            );
            snapshot.rows.push(row);
        }
    }
}
