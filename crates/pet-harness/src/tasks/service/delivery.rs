use super::{ChildSlot, ResultKind, TaskResult};

/// Whether a child in this state still holds the parent's delivery join.
///
/// One predicate for both the live slot and the durable row: a child that did not detach and has
/// not reached a terminal state must be joined before the parent delivers. A detached child runs
/// past the parent's normal end by contract, so it never adds a join dependency.
pub(crate) fn must_join_before_delivery(detached: bool, state: &str) -> bool {
    !detached
        && matches!(
            state,
            "spawned" | "queued" | "running" | pet_store::tasks::PENDING_PUBLICATION_STATE
        )
}

/// Whether a durable child row records a complete settlement: a terminal phase whose result
/// lane is published. `pending_publication` is a terminal database row whose projected state
/// is deliberately non-terminal until its result is visible, so it is not complete here.
///
/// The closing wait, `merge_readiness` and the delivery merge all read this one fact so a
/// settlement published in the store cannot look closed to one reader and pending to another
/// while the in-memory slot is still being finished.
pub(crate) fn settlement_complete(state: &str) -> bool {
    matches!(state, "settled" | "unknown")
}

/// The existing phase vocabulary a durable row projects to on a reader surface.
///
/// A terminal row whose result lane is unpublished projects `pending_publication` in the store;
/// the model/IPC phase enum has no such member, and the child still owes its result, so it is
/// reported as the existing non-terminal phase `running`.
pub(crate) fn wire_phase(state: &str) -> &str {
    if state == pet_store::tasks::PENDING_PUBLICATION_STATE {
        "running"
    } else {
        state
    }
}

impl ChildSlot {
    pub(super) fn must_join_before_delivery(&self) -> bool {
        must_join_before_delivery(self.detached, self.state.phase.as_str())
    }

    /// The result this child contributes to the parent's merge, if any: settled, write-capable,
    /// unconsumed, and carrying a result kind the merge can reconcile.
    pub(super) fn merge_candidate(&self) -> Option<&TaskResult> {
        if !self.state.phase.is_terminal()
            || self.consumed
            || !self.state.workspace_mode.may_write()
        {
            return None;
        }
        self.state
            .result
            .as_ref()
            .filter(|result| matches!(result.kind, ResultKind::Committed | ResultKind::Conflict))
    }
}
