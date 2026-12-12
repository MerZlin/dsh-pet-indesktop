use std::collections::HashSet;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;

use pet_kernel::{CancelToken, DedupKey};
use pet_loop::SharedSteering;

#[derive(Clone)]
pub(crate) struct ActiveTurn {
    pub(crate) turn_id: String,
    pub(crate) cancel: CancelToken,
    pub(crate) ended: Arc<AtomicBool>,
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum Recovery {
    Idle,
    Working,
    Quarantined,
}

pub(crate) struct Attempt {
    pub(crate) active: ActiveTurn,
    pub(super) sealed: bool,
    pub(super) stop_cascaded: bool,
    pub(super) recovery: Recovery,
    pub(super) cancelled_batch: Option<Vec<pet_store::NewEvent>>,
    pub(crate) steering: Option<Arc<SharedSteering>>,
    pub(crate) submission: Option<DedupKey>,
    pub(crate) unproven: HashSet<String>,
    pub(crate) stopped: HashSet<String>,
    pub(super) outcome_unknown: HashSet<String>,
    pub(super) journal_unreadable: bool,
    pub(crate) unattributed: bool,
    pub(crate) goal_held: bool,
}

impl Attempt {
    pub(crate) fn new(
        turn_id: String,
        cancel: CancelToken,
        steering: Option<Arc<SharedSteering>>,
        submission: Option<DedupKey>,
    ) -> Self {
        Self {
            active: ActiveTurn {
                turn_id,
                cancel,
                ended: Arc::new(AtomicBool::new(false)),
            },
            sealed: false,
            stop_cascaded: false,
            recovery: Recovery::Idle,
            cancelled_batch: None,
            steering,
            submission,
            unproven: HashSet::new(),
            stopped: HashSet::new(),
            outcome_unknown: HashSet::new(),
            journal_unreadable: false,
            unattributed: false,
            goal_held: false,
        }
    }

    pub(crate) fn active(&self) -> bool {
        !self.active.ended.load(Ordering::SeqCst)
    }

    pub(crate) fn open(&self) -> bool {
        self.active() && !self.sealed
    }

    pub(crate) fn pending(&self) -> bool {
        self.unattributed
            || self.journal_unreadable
            || !self.unproven.is_empty()
            || !self.outcome_unknown.is_empty()
    }

    pub(crate) fn takeable(&self) -> bool {
        !self.goal_held && !self.active() && !self.pending()
    }
}

impl Attempt {
    pub(crate) fn refusal(&self, identity: &pet_kernel::Identity) -> Option<pet_rpc::RpcFault> {
        if self.takeable() {
            return None;
        }
        let pending = self.pending();
        let mut unknown: Vec<String> = self.outcome_unknown.iter().cloned().collect();
        unknown.sort();
        let mut data = serde_json::json!({"sessionId":identity.session_id,"branchId":identity.branch_id,"runningTurnId":self.active.turn_id,"quiescencePending":pending});
        let message = if pending {
            // The way out is the operations this turn left open, when there are any. A hold
            // with nothing named is not something a client can close, so the refusal does
            // not pretend it is: it says what is true and stops there.
            if unknown.is_empty() {
                data["hint"] = serde_json::json!(
                    "the execution this turn started is not yet proven stopped; reads and replays keep working"
                );
            } else {
                data["unknownOperations"] = serde_json::json!(unknown);
                data["hint"] = serde_json::json!(
                    "reconcile these operations (operation.reconcile) or wait for real quiescence evidence; reads and replays keep working"
                );
            }
            "the previous turn's execution is not proven stopped; this branch stays held until it is"
        } else {
            "a turn is already running for this session/branch"
        };
        Some(pet_rpc::RpcFault::new(pet_rpc::RpcCode::ProtocolViolation, message).with_data(data))
    }
}
