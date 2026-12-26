use super::{Arc, Duration, SettlementPublish, TaskId, TaskService};
use std::sync::Weak;

impl TaskService {
    /// Schedules one automatic retry loop for a frozen pending settlement.
    ///
    /// The key is `(task, generation)`: the same frozen record observed as `Retryable` by
    /// several paths still gets exactly one loop, while a later generation of the same child
    /// can schedule its own.
    pub(super) fn schedule_settlement_retry(
        self: &Arc<Self>,
        turn: &str,
        task_id: &TaskId,
        generation: u64,
    ) {
        let Ok(handle) = tokio::runtime::Handle::try_current() else {
            return;
        };
        {
            let mut retrying = self.retrying.lock().expect("settlement retries");
            if !retrying.insert((task_id.clone(), generation)) {
                return;
            }
        }
        let service = Arc::downgrade(self);
        let turn = turn.to_string();
        let task = task_id.clone();
        handle.spawn(async move {
            Self::retry_after_run(service, turn, task, generation).await;
        });
    }

    /// Replays a pending settlement until the store accepts it.
    ///
    /// The pending record itself is the reason to retry: it does not depend on a queued child or
    /// on dispatch being open, and a queued child has no runner to own the loop. The runner
    /// owns the retry while its pending settlement keeps the turn's books open, and the Weak
    /// reference keeps the service (and the store lease) from being held alive across sleeps on
    /// a persistent fault. A generation conflict is not a transient refusal — the same frozen
    /// record cannot win against another run, so automatic retries stop and leave the pending
    /// record for an explicit retry.
    pub(super) async fn retry_after_run(
        service: Weak<Self>,
        _turn: String,
        task: TaskId,
        generation: u64,
    ) {
        struct Release {
            service: Weak<TaskService>,
            key: (TaskId, u64),
        }
        impl Drop for Release {
            fn drop(&mut self) {
                if let Some(service) = self.service.upgrade() {
                    if let Ok(mut retrying) = service.retrying.lock() {
                        retrying.remove(&self.key);
                    }
                }
            }
        }
        let _release = Release {
            service: service.clone(),
            key: (task.clone(), generation),
        };
        let mut delay = Duration::from_millis(100);
        loop {
            tokio::time::sleep(delay).await;
            let Some(service) = service.upgrade() else {
                return;
            };
            if !service.settlement_pending_for(&task, generation) {
                return;
            }
            match service.retry_settlement(&task) {
                SettlementPublish::Retryable => {}
                SettlementPublish::Published
                | SettlementPublish::Conflict
                | SettlementPublish::Inactive => return,
            }
            delay = (delay * 2).min(Duration::from_secs(5));
        }
    }

    fn retry_settlement(self: &Arc<Self>, task_id: &TaskId) -> SettlementPublish {
        let Some((turn, pool, pending)) = self.claim_pending_settlement(task_id) else {
            let still_pending = self.settlement_pending(task_id);
            return if still_pending {
                SettlementPublish::Retryable
            } else {
                SettlementPublish::Inactive
            };
        };
        let durable = self.write_settlement(task_id, &pending);
        let outcome = self.publish_settlement(task_id, &turn, &pool, pending, durable);
        if outcome == SettlementPublish::Published {
            self.admit_next(&turn);
        }
        outcome
    }

    fn settlement_pending(&self, task_id: &TaskId) -> bool {
        self.parents
            .lock()
            .expect("task state")
            .values()
            .any(|state| {
                state
                    .children
                    .get(task_id)
                    .is_some_and(|slot| slot.pending_settle.is_some() || slot.settle_in_flight)
            })
    }

    fn settlement_pending_for(&self, task_id: &TaskId, generation: u64) -> bool {
        self.parents
            .lock()
            .expect("task state")
            .values()
            .any(|state| {
                state.children.get(task_id).is_some_and(|slot| {
                    slot.pending_settle
                        .as_ref()
                        .is_some_and(|pending| pending.generation == generation)
                        || (slot.settle_in_flight && slot.run_generation == generation)
                })
            })
    }

    fn pending_settlement_generation(&self, task_id: &TaskId) -> Option<u64> {
        self.parents
            .lock()
            .expect("task state")
            .values()
            .find_map(|state| {
                state.children.get(task_id).and_then(|slot| {
                    slot.pending_settle
                        .as_ref()
                        .map(|pending| pending.generation)
                        .or_else(|| slot.settle_in_flight.then_some(slot.run_generation))
                })
            })
    }

    /// Retry only the records already decided, including after a cancel. The
    /// reservation and liveness claim stay held until publication succeeds. A record still
    /// refused here enters the same automatic retry path every other settlement uses.
    pub fn retry_pending_settlements(self: &Arc<Self>, parent_turn_id: &str) -> usize {
        let ids: Vec<TaskId> = {
            let parents = self.parents.lock().expect("task state");
            parents
                .get(parent_turn_id)
                .map(|state| {
                    state
                        .children
                        .iter()
                        .filter(|(_, slot)| slot.pending_settle.is_some() && !slot.settle_in_flight)
                        .map(|(task_id, _)| task_id.clone())
                        .collect()
                })
                .unwrap_or_default()
        };
        let mut published = 0;
        for id in ids {
            let generation = self.pending_settlement_generation(&id);
            match self.retry_settlement(&id) {
                SettlementPublish::Published => published += 1,
                SettlementPublish::Retryable => {
                    if let Some(generation) = generation {
                        self.schedule_settlement_retry(parent_turn_id, &id, generation);
                    }
                }
                SettlementPublish::Conflict | SettlementPublish::Inactive => {}
            }
        }
        published
    }
}
