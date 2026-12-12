//! Taking one user message back: stop the turn, prove it stopped, append the branch switch.
//!
//! The whole sequence lives here rather than in the protocol layer because the three steps are
//! one decision and only this process can prove the middle one:
//!
//! 1. **Stop** — the target turn is asked to stop through the existing atomic entry point
//!    (`Backend::cancel`), when a claim for that turn is still held. A turn that already
//!    finished is not asked to stop.
//! 2. **Prove quiescence** — the answer is `turn_terminal`'s own `executionQuiescent` when the
//!    claim is gone, and "settled and not waiting on quiescence evidence" while it is held.
//!    Nothing is written to the log until one of those says *yes*: a fork whose execution is
//!    still alive is exactly the state the design forbids ("未静止不得 fork、不得重发").
//! 3. **Fork** — [`pet_store::Store::record_branch_fork`] appends the switch to the parent's
//!    log (append-only, the old records stay as audit). The new branch's history is then
//!    whatever the one canonical reader says it is; nothing here re-states history.
//!
//! Two facts this module deliberately does **not** invent:
//!
//! * a **branch id**: it is a function of `(session, parent branch, anchor, turn)`, so asking
//!   twice names the same branch and a repeated click cannot fork twice (the store's own
//!   declaration is then returned unchanged);
//! * a **draft**: the answer carries the anchor record and the digest of the text blob. The
//!   product reads the text back with `blob.read` and owns the composer — this layer never
//!   writes a draft, and it never touches files on disk (a message recall is not a file undo).
//!
//! What it refuses, and why each refusal is a *business* answer rather than a fault:
//!
//! * the turn is not proven stopped inside the window → `not_quiescent`, nothing written;
//! * the store cannot rebuild the cut (pruned records, a competing head) → `anchor_unrecoverable`
//!   with the store's own machine token. Guessing a nearby cut is how a recall would silently
//!   send the wrong history.

use std::time::{Duration, Instant};

use pet_kernel::event::Category;
use pet_kernel::{event::BranchReason, event::ForkActor, Identity};
use pet_rpc::{
    RecallAnchorData, RecallData, RecallQuiescenceData, RecallRefusalData, RpcCode, RpcFault,
};
use pet_store::{BranchForkRequest, StoreError};

use crate::Harness;

/// How long a recall waits for the turn it stopped to be *proven* stopped.
///
/// Five seconds is generous for a reaped process and short enough that a person clicking
/// "撤回并编辑" is not left waiting on a machine that cannot answer. A window that expires is
/// reported, never rounded up to success.
pub const DEFAULT_RECALL_QUIESCENCE_WINDOW_MS: u64 = 5_000;

/// The poll interval while waiting. The claim is a few atomics; 10 ms costs nothing and keeps
/// the answer within ~10 ms of the truth.
const QUIESCENCE_POLL: Duration = Duration::from_millis(10);

impl Harness {
    /// Takes `anchor_event_id` (a `user_intent` of `identity.turn_id`) back out of the branch.
    ///
    /// The identity's `turnId` is required: a recall that names no turn cannot be
    /// ownership-checked, and "whatever turn is running" is the wrong answer to a person who
    /// clicked on one specific message.
    pub async fn recall_message(
        &self,
        identity: &Identity,
        anchor_event_id: &str,
    ) -> Result<RecallData, RpcFault> {
        let turn_id = identity
            .turn_id
            .clone()
            .filter(|turn| !turn.is_empty())
            .ok_or_else(|| {
                RpcFault::new(
                    RpcCode::InvalidParams,
                    "turn.recall requires identity.turnId",
                )
                .with_data(serde_json::json!({"reason": "identity_turn_missing"}))
            })?;
        let session = identity.session_id.clone();
        let branch = identity.branch_id.clone();

        // The anchor is checked **before** the stop: a request that names a message this branch
        // does not have must not stop a running turn on its way to being refused.
        let anchor = self.recall_anchor(&session, &branch, &turn_id, anchor_event_id)?;
        let visible = self
            .inner
            .store
            .read_visible_events(&session, &branch, anchor.sequence, 1)
            .map_err(store_fault)?;
        if !visible
            .iter()
            .any(|event| event.event_id == anchor_event_id)
        {
            return Err(RpcFault::new(
                RpcCode::NotAttached,
                "recall anchor has been cleared or deleted",
            ));
        }

        let started = Instant::now();
        let mut cancel_requested = false;
        let (mut quiescent, running_here) = self.quiescence_now(&session, &branch, &turn_id)?;
        if !quiescent && running_here {
            // The existing entry point, not a second cancel path: it is the one that also
            // closes the turn's children and records the intent atomically.
            pet_rpc::Backend::cancel(self, identity, Some(turn_id.as_str()), "user_stop")?;
            cancel_requested = true;
        }
        if !quiescent {
            let window =
                Duration::from_millis(self.inner.config.recall_quiescence_window_ms.max(1));
            let deadline = started + window;
            while Instant::now() < deadline {
                tokio::time::sleep(QUIESCENCE_POLL).await;
                let (still_quiescent, _) = self.quiescence_now(&session, &branch, &turn_id)?;
                if still_quiescent {
                    quiescent = true;
                    break;
                }
            }
        }
        let waited_ms = started.elapsed().as_millis().min(u64::MAX as u128) as u64;
        let facts = RecallQuiescenceData {
            cancel_requested,
            execution_quiescent: quiescent,
            waited_ms,
        };
        if !quiescent {
            let (reason, detail) =
                self.quiescence_refusal(&session, &branch, &turn_id, waited_ms)?;
            return Ok(RecallData::refused(&turn_id, facts, reason, detail));
        }

        // Appended only now: the switch is the last step, so a refused recall leaves no record.
        let suffix = recall_suffix(&session, &branch, anchor_event_id, &turn_id);
        let request = BranchForkRequest {
            event_id: format!("event:fork-{suffix}"),
            identity: Identity {
                // The record is written into the **parent** branch, after the cut.
                turn_id: Some(turn_id.clone()),
                ..identity.clone()
            },
            branch_id: format!("branch:recall-{suffix}"),
            from_turn_id: turn_id.clone(),
            anchor_event_id: anchor_event_id.to_string(),
            reason: BranchReason::Undo,
            actor: ForkActor::User,
            recorded_at: None,
        };
        let key = format!("{session}:{branch}");
        let claim = self.inner.settlement.branch(&key);
        let head = self
            .inner
            .store
            .current_history_head(identity)
            .map_err(store_fault)?;
        if head.is_none() {
            return Ok(RecallData::refused(
                &turn_id,
                facts,
                "history_unavailable",
                "the active head cannot be established; refusing to fall back to the default branch",
            ));
        }
        if claim.current().is_some_and(|turn| !turn.takeable()) {
            return Ok(RecallData::refused(
                &turn_id,
                RecallQuiescenceData {
                    execution_quiescent: false,
                    ..facts
                },
                "new_claim",
                "the parent branch is no longer quiescent",
            ));
        }
        let visible = self
            .inner
            .store
            .read_visible_events(&session, &branch, anchor.sequence, 1)
            .map_err(store_fault)?;
        if !visible
            .iter()
            .any(|event| event.event_id == anchor_event_id)
        {
            return Err(RpcFault::new(
                RpcCode::NotAttached,
                "recall anchor has been cleared or deleted",
            ));
        }
        if !matches!(head.as_deref(), Some(current) if current == branch || current == request.branch_id)
        {
            return Ok(RecallData::refused(
                &turn_id,
                facts,
                "head_replaced",
                "the session is deleted or the parent is no longer the active head",
            ));
        }
        match self.inner.store.record_branch_fork(request) {
            Ok(fork) => Ok(RecallData {
                status: "forked".to_string(),
                turn_id: turn_id.clone(),
                quiescence: facts,
                branch_id: Some(fork.branch_id),
                parent_branch_id: Some(fork.parent_branch_id),
                from_turn_id: Some(fork.from_turn_id),
                forked_at_sequence: Some(fork.forked_at_sequence),
                declaration_sequence: Some(fork.declaration_sequence),
                anchor: Some(anchor),
                refusal: None,
            }),
            Err(StoreError::BranchUnrecoverable { reason, detail, .. }) => Ok(RecallData {
                status: "anchor_unrecoverable".to_string(),
                turn_id: turn_id.clone(),
                quiescence: facts,
                branch_id: None,
                parent_branch_id: None,
                from_turn_id: None,
                forked_at_sequence: None,
                declaration_sequence: None,
                anchor: None,
                refusal: Some(RecallRefusalData {
                    reason: reason.to_string(),
                    detail,
                }),
            }),
            Err(error) => Err(store_fault(error)),
        }
    }

    /// The user record the cut is anchored in front of, checked the way this layer can prove
    /// it: it exists, it is a user message, it belongs to this branch, and it is the turn the
    /// caller named.
    fn recall_anchor(
        &self,
        session: &str,
        branch: &str,
        turn_id: &str,
        anchor_event_id: &str,
    ) -> Result<RecallAnchorData, RpcFault> {
        let anchor = self
            .inner
            .store
            .event_by_id(anchor_event_id)
            .map_err(store_fault)?;
        let Some(anchor) = anchor else {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                format!(
                    "no record {anchor_event_id} in this store, so there is no message to take back"
                ),
            )
            .with_data(serde_json::json!({"reason": "anchor_missing"})));
        };
        // Ownership, stated as the two scopes the caller cannot fake: the record is this
        // session's and this branch's. A recall that names another branch's message is about
        // somebody else's conversation.
        if anchor.identity.session_id != session || anchor.identity.branch_id != branch {
            return Err(RpcFault::new(
                RpcCode::NotAttached,
                format!(
                    "record {anchor_event_id} belongs to {} ({}), not to this session/branch",
                    anchor.identity.branch_id, anchor.identity.session_id
                ),
            )
            .with_data(serde_json::json!({
                "reason": "anchor_foreign",
                "anchorBranchId": anchor.identity.branch_id,
                "anchorSessionId": anchor.identity.session_id,
            })));
        }
        if anchor.category != Category::UserIntent {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                format!(
                    "record {anchor_event_id} is not a user message; taking a message back is \
                     defined by the message, not by the answer it produced"
                ),
            )
            .with_data(serde_json::json!({"reason": "anchor_not_a_user_message"})));
        }
        let anchor_turn = anchor.identity.turn_id.clone().unwrap_or_default();
        if !anchor_turn.is_empty() && anchor_turn != turn_id {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                format!(
                    "record {anchor_event_id} belongs to turn {anchor_turn}, but this recall \
                     names {turn_id}"
                ),
            )
            .with_data(serde_json::json!({
                "reason": "anchor_turn_mismatch",
                "anchorTurnId": anchor_turn,
            })));
        }
        Ok(RecallAnchorData {
            event_id: anchor.event_id.clone(),
            sequence: anchor.sequence,
            turn_id: anchor_turn,
            content_digest: anchor
                .payload
                .pointer("/contentRef/digest")
                .and_then(serde_json::Value::as_str)
                .map(str::to_string),
        })
    }

    /// `(proven stopped?, is this process holding a claim on that very turn?)`.
    ///
    /// The claim is the process's own evidence; after a restart there is none, and the durable
    /// `turn_terminal` is the fact that survives. Both answers come from records this build
    /// already writes — no new state, no second truth.
    fn quiescence_now(
        &self,
        session: &str,
        branch: &str,
        turn_id: &str,
    ) -> Result<(bool, bool), RpcFault> {
        if let Some(settled) = self
            .inner
            .settlement
            .claim_quiescence(session, branch, turn_id)
        {
            return Ok((settled, true));
        }
        let terminal = self
            .inner
            .store
            .read_turn_terminal(session, branch, Some(turn_id))
            .map_err(store_fault)?;
        Ok((terminal_quiescent(terminal.as_ref()), false))
    }

    /// Why a turn was not proven stopped, in the words a caller can act on.
    fn quiescence_refusal(
        &self,
        session: &str,
        branch: &str,
        turn_id: &str,
        waited_ms: u64,
    ) -> Result<(&'static str, String), RpcFault> {
        let terminal = self
            .inner
            .store
            .read_turn_terminal(session, branch, Some(turn_id))
            .map_err(store_fault)?;
        Ok(match terminal {
            Some(terminal) if !terminal_quiescent(Some(&terminal)) => (
                "execution_quiescent_unproven",
                format!(
                    "turn {turn_id} ended but its execution was never proven stopped, so the \
                     branch is not free: nothing was written and the message must not be resent \
                     yet"
                ),
            ),
            Some(_) => (
                "not_quiescent",
                format!(
                    "turn {turn_id} was asked to stop and did not settle within {waited_ms} ms: \
                     nothing was written and the message must not be resent yet"
                ),
            ),
            None => (
                "turn_not_settled",
                format!(
                    "this process holds no claim on turn {turn_id} and the log has no terminal \
                     for it, so nothing proves its execution stopped: nothing was written"
                ),
            ),
        })
    }
}

/// Whether a `turn_terminal` record says the execution behind the turn is gone.
///
/// The field is required by the schema, so a record that lost it reads as "not proven" rather
/// than as a yes: the honest answer to a malformed fact is "no".
fn terminal_quiescent(terminal: Option<&pet_kernel::event::EventEnvelope>) -> bool {
    terminal
        .and_then(|event| event.payload.pointer("/quiescence/executionQuiescent"))
        .and_then(serde_json::Value::as_bool)
        .unwrap_or(false)
}

/// The branch id and record id one recall produces: a function of the four facts that define
/// it, so a repeated request names the same branch instead of forking twice.
fn recall_suffix(session: &str, branch: &str, anchor_event_id: &str, turn_id: &str) -> String {
    let material = format!("{session}\u{1f}{branch}\u{1f}{anchor_event_id}\u{1f}{turn_id}");
    pet_kernel::canonical::sha256_hex(material.as_bytes())
        .chars()
        .take(16)
        .collect()
}

/// A store failure as an RPC fault, using the same mapping the rest of the harness uses.
fn store_fault(error: StoreError) -> RpcFault {
    crate::store_error(error)
}
