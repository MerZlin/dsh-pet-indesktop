use std::path::Path;

use pet_kernel::event::Category;

use super::{CriterionKind, GoalRecord, GoalService, GoalStatus};

pub(super) struct AttestationBasis {
    pub turn_id: String,
    pub workspace_digest: String,
}

impl AttestationBasis {
    pub const ATTEMPT: u64 = 1;
}

impl GoalService {
    /// Before a model goal has a runner attempt, the audited opening intent is its first
    /// attempt's turn. Its manual check is against the workspace the card offers now, not
    /// a claim about the historical contents of that workspace.
    ///
    /// This is the one place a card read walks the tree: it happens only for a model-created
    /// goal at revision 1 with no turn yet — the window between `goal.create` and the first
    /// attempt, where the card has no judged digest to read back.
    pub(super) fn initial_attestation_basis(
        &self,
        goal: &GoalRecord,
        workspace: &Path,
    ) -> Result<Option<AttestationBasis>, String> {
        if goal.created_by != Some(super::fold::GoalCreator::Model)
            || goal.revision != 1
            || goal.last_turn_id.is_some()
            || !goal.continuation_attempts.is_empty()
            || matches!(goal.status, GoalStatus::Completed | GoalStatus::Cancelled)
            || !goal.acceptance.criteria.iter().any(|criterion| {
                criterion.kind == CriterionKind::Manual
                    && !goal
                        .evidence
                        .iter()
                        .any(|proof| proof.criterion_id == criterion.id)
            })
        {
            return Ok(None);
        }
        let Some(event_id) = goal.basis_event_id.as_deref() else {
            return Ok(None);
        };
        let Some(turn_id) = self.basis_turn(event_id)? else {
            return Ok(None);
        };
        Ok(Some(AttestationBasis {
            turn_id,
            workspace_digest: self.workspace_state(workspace)?.digest,
        }))
    }

    pub(super) fn basis_turn(&self, event_id: &str) -> Result<Option<String>, String> {
        Ok(self
            .store
            .event_by_id(event_id)
            .map_err(|error| error.to_string())?
            .filter(|event| {
                event.category == Category::UserIntent
                    && event.payload["intentKind"] == "user_message"
            })
            .and_then(|event| event.identity.turn_id))
    }
}
