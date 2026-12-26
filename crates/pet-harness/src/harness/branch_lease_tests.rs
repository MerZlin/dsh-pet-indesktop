//! D4.5-A6: a branch is not released until the execution behind its terminal is proven
//! gone.
//!
//! `turn_terminal` publishing used to be the whole gate: `settle()` marked the claim
//! takeable, so a submission arriving right after a *cancelled* turn could start while the
//! killed child was still alive (`ToolExecution::execution_quiescent == false`). The
//! contract says a conflicting resource lease is not released before quiescence, so the
//! claim now stays held and the next submission is refused with an actionable state
//! (`quiescencePending=true` + hint) instead of running concurrently with a process nobody
//! accounted for.
//!
//! The state machine is asserted directly (same crate, so the private claim is visible);
//! the RPC refusal reads exactly these two flags, and the reads it must not block
//! (`session.attach`, `event.fetch`, `usage.query`, `session.list`) never take this lock.

use std::sync::Arc;

use crate::settlement::RunningTurn;
use crate::{Harness, HarnessConfig};
use pet_kernel::event::{Attestation, Category, OperationState, ReconcileOwner, ResolvedState};
use pet_kernel::Identity;
use pet_store::{NewEvent, Store};
use serde_json::json;

fn temp_root(label: &str) -> std::path::PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-lease-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("root");
    root
}

fn identity() -> Identity {
    Identity::new(
        "profile:test",
        "instance:lease",
        1,
        "backend:local-harness",
        "session:s1",
        "branch:b1",
    )
    .with_turn("turn:t1")
}

fn harness_config(root: &std::path::Path, instance: &str) -> HarnessConfig {
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let mut config = HarnessConfig::new(root.join("store"), workspace);
    config.profile_id = "profile:test".to_string();
    config.instance_id = instance.to_string();
    config
}

/// Whether the claim is takeable and whether it awaits quiescence evidence.
fn flags(harness: &Arc<Harness>) -> (bool, bool) {
    let takeable = harness.branch_takeable_for_tests("session:s1", "branch:b1");
    let pending = harness.quiescence_pending_for_tests("session:s1", "branch:b1");
    (takeable, pending)
}

#[test]
fn a_terminal_whose_execution_was_not_proven_stopped_keeps_the_branch_held() {
    let root = temp_root("hold");
    let config = harness_config(&root, "instance:lease");
    let harness = Arc::new(Harness::open(config).expect("harness opens"));
    // A claim exists only while a turn runs; `begin_claim_for_tests` installs one the way
    // `start_turn` does, without needing a provider or a scripted model.
    harness.begin_claim_for_tests(&identity());
    assert_eq!(
        flags(&harness),
        (false, false),
        "a fresh claim is not takeable"
    );

    // The terminal is out and says the process tree was not proven gone.
    harness.settle_for_tests(&identity(), Some(false), Some(true));
    let (takeable, pending) = flags(&harness);
    assert!(!takeable, "an unproven execution must not free the branch");
    assert!(pending, "the claim must record why it is still held");

    // Real owner evidence (a later record proving the tree gone) releases it …
    assert!(
        harness.note_execution_quiescent(&identity()),
        "quiescence evidence must release the held claim"
    );
    assert_eq!(
        flags(&harness),
        (true, false),
        "the branch is takeable again"
    );
    let _ = harness;
}

#[test]
fn a_terminal_that_proves_quiescence_settles_immediately() {
    let root = temp_root("settle");
    let config = harness_config(&root, "instance:lease2");
    let harness = Arc::new(Harness::open(config).expect("harness opens"));
    harness.begin_claim_for_tests(&identity());
    harness.settle_for_tests(&identity(), Some(true), Some(false));
    assert_eq!(flags(&harness), (true, false));
    // A turn that starts no process at all (`None`) behaves like the proven case.
    let other = identity();
    harness.begin_claim_for_tests(&other);
    harness.settle_for_tests(&other, None, None);
    assert_eq!(flags(&harness), (true, false));
}

/// The hold exists for an obligation this process can name, not for every "not attested"
/// terminal (B1).
///
/// Three arms, one rule (`Settlement::settle`):
/// * a stop this process accepted, a terminal that says "not quiescent" for a fact outside
///   the operation ledger, and no unknown side effect → **not held**: there is nothing to
///   reconcile and nothing to wait for, and holding it left a branch no client could free;
/// * the same terminal *with* an unknown side effect → held: a local effect nobody named;
/// * an owner that could not attest (`owner_destroy`) → held, because the contract hands
///   that turn to the next start (`turn-lifecycle.md` §4.2).
#[test]
fn only_an_obligation_this_process_can_name_holds_the_branch() {
    let (root, harness) = harness_for("gate");

    let user = identity().with_turn("turn:user");
    harness.begin_claim_with_stop_for_tests(&user, "user_stop");
    harness.settle_for_tests(&user, Some(false), Some(false));
    assert_eq!(
        flags(&harness),
        (true, false),
        "a provider/owner fact is not a local lease: nothing here can ever be reconciled"
    );

    let unknown_effect = identity().with_turn("turn:effect");
    harness.begin_claim_with_stop_for_tests(&unknown_effect, "user_stop");
    harness.settle_for_tests(&unknown_effect, Some(false), Some(true));
    assert_eq!(
        flags(&harness),
        (false, true),
        "an unknown side effect is held even when no operation names it"
    );

    let owner_gone = identity().with_turn("turn:owner");
    harness.begin_claim_with_stop_for_tests(&owner_gone, "owner_destroy");
    harness.settle_for_tests(&owner_gone, Some(false), Some(false));
    assert_eq!(
        flags(&harness),
        (false, true),
        "owner_destroy hands the turn to the next start (turn-lifecycle.md §4.2)"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn evidence_cannot_release_someone_elses_claim() {
    let root = temp_root("other");
    let config = harness_config(&root, "instance:lease3");
    let harness = Arc::new(Harness::open(config).expect("harness opens"));
    harness.begin_claim_for_tests(&identity());
    harness.settle_for_tests(&identity(), Some(false), Some(true));
    let other = identity().with_turn("turn:t2");
    assert!(
        !harness.note_execution_quiescent(&other),
        "a turn may not release a claim it does not own"
    );
    assert_eq!(flags(&harness), (false, true));
}

impl Harness {
    /// Installs a branch claim the way `start_turn` does, without a provider.
    #[cfg(test)]
    fn begin_claim_for_tests(&self, identity: &Identity) {
        let key = format!("{}:{}", identity.session_id, identity.branch_id);
        let mut running = self.inner.settlement.branch(&key);
        running.install(RunningTurn::new(
            identity.turn_id.clone().unwrap(),
            pet_kernel::CancelToken::new(),
            None,
            None,
        ));
    }

    /// Drives the production `settle` for a claim installed above.
    #[cfg(test)]
    fn settle_for_tests(
        &self,
        identity: &Identity,
        execution_quiescent: Option<bool>,
        side_effect_unknown: Option<bool>,
    ) {
        self.inner.settlement.settle(
            &self.inner.store,
            identity,
            execution_quiescent,
            side_effect_unknown,
        );
    }

    /// Installs a claim the way `start_turn` does, with a stop this process accepted.
    #[cfg(test)]
    fn begin_claim_with_stop_for_tests(&self, identity: &Identity, reason: &str) {
        let key = format!("{}:{}", identity.session_id, identity.branch_id);
        let token = pet_kernel::CancelToken::new();
        token.cancel(reason, "2026-01-01T00:00:00.000Z");
        let mut running = self.inner.settlement.branch(&key);
        running.install(RunningTurn::new(
            identity.turn_id.clone().unwrap(),
            token,
            None,
            None,
        ));
    }

    /// Whether this claim allows a new turn to take the branch.
    #[cfg(test)]
    fn branch_takeable_for_tests(&self, session: &str, branch: &str) -> bool {
        let key = format!("{session}:{branch}");
        self.inner
            .settlement
            .branch(&key)
            .current()
            .map(|turn| turn.takeable())
            .unwrap_or(false)
    }

    /// Whether the held claim is waiting on quiescence evidence.
    #[cfg(test)]
    fn quiescence_pending_for_tests(&self, session: &str, branch: &str) -> bool {
        let key = format!("{session}:{branch}");
        self.inner
            .settlement
            .branch(&key)
            .current()
            .map(|turn| turn.pending())
            .unwrap_or(false)
    }
}

/// Seeds a **settled** turn whose operations are `unknown`, the shape a cancelled
/// turn or a restart leaves behind.
fn seed_unknown_turn(store: &Store, turn_id: &str, operations: &[&str]) {
    let identity = identity().with_turn(turn_id);
    store
        .record_turn_start(&identity, turn_id, Some("submission:seed"))
        .expect("turn start");
    let mut events = Vec::new();
    for operation in operations {
        let payload = json!({
            "operationId": operation,
            "fromState": "authorized",
            "toState": "started",
        });
        events.push(NewEvent::new(
            format!("event:seed-{}-started", operation.replace(':', "-")),
            Category::OperationTransition,
            &identity,
            payload,
        ));
        let unknown = json!({
            "operationId": operation,
            "fromState": "started",
            "toState": "unknown",
            "reconcile": {
                "method": "manual_required",
                "resolvedState": "unknown",
                "reconcileOwner": "next_start",
                "note": "the process died while this operation was running",
            },
        });
        events.push(NewEvent::new(
            format!("event:seed-{}-unknown", operation.replace(':', "-")),
            Category::OperationTransition,
            &identity,
            unknown,
        ));
    }
    store.append_events(events).expect("seed events");
    for operation in operations {
        store
            .set_operation_state(&identity, operation, OperationState::Unknown, None)
            .expect("operation state");
    }
    store
        .record_turn_terminal(turn_id, "failed", "event:seed-terminal")
        .expect("turn terminal");
}

fn request_for(
    turn_id: &str,
    operation: &str,
    resolved: ResolvedState,
) -> pet_loop::ReconcileRequest {
    pet_loop::ReconcileRequest {
        identity: identity().with_turn(turn_id),
        operation_id: operation.to_string(),
        resolved_state: resolved,
        note: Some("I checked the outside world myself".to_string()),
        evidence_ref: None,
        reconcile_owner: ReconcileOwner::User,
        attestation: Attestation::UserAttested,
    }
}

fn harness_for(label: &str) -> (std::path::PathBuf, Arc<Harness>) {
    let root = temp_root(label);
    let config = harness_config(&root, "instance:lease");
    let harness = Arc::new(Harness::open(config).expect("harness opens"));
    (root, harness)
}

#[test]
fn a_manual_reconcile_releases_the_claim_the_cancel_kept() {
    let (root, harness) = harness_for("lease");
    seed_unknown_turn(harness.store(), "turn:t1", &["operation:a", "operation:b"]);
    // The cancel published the terminal but nobody proved the process stopped.
    harness.begin_claim_for_tests(&identity().with_turn("turn:t1"));
    harness.settle_for_tests(&identity().with_turn("turn:t1"), Some(false), Some(true));
    assert!(
        harness.quiescence_pending_for_tests("session:s1", "branch:b1"),
        "the claim is held before anyone reconciles"
    );

    assert!(
        !harness.note_execution_quiescent(&identity()),
        "owner stopped, operations still unknown"
    );

    // One of two unknowns closed: still held (a second process may still be out there).
    let first = harness
        .reconcile_operation(&request_for(
            "turn:t1",
            "operation:a",
            ResolvedState::Committed,
        ))
        .expect("first reconcile");
    assert_eq!(
        first.outcome.remaining_unknown,
        vec!["operation:b".to_string()]
    );
    assert!(
        !first.claim_released,
        "an unknown operation remains: the branch stays held"
    );
    assert!(harness.quiescence_pending_for_tests("session:s1", "branch:b1"));

    // The last one closed by hand: the claim goes back, and only because of that.
    let second = harness
        .reconcile_operation(&request_for(
            "turn:t1",
            "operation:b",
            ResolvedState::NotExecuted,
        ))
        .expect("second reconcile");
    assert!(second.outcome.remaining_unknown.is_empty());
    assert!(
        second.claim_released,
        "a manual reconcile is the second legal release (A6/A1)"
    );
    assert!(!harness.quiescence_pending_for_tests("session:s1", "branch:b1"));
    assert!(
        harness.branch_takeable_for_tests("session:s1", "branch:b1"),
        "the branch may take new work again"
    );

    // Repeating the same attestation is idempotent and releases nothing twice.
    let again = harness
        .reconcile_operation(&request_for(
            "turn:t1",
            "operation:b",
            ResolvedState::NotExecuted,
        ))
        .expect("repeat");
    assert!(again.outcome.already_recorded, "one operation, one record");
    assert!(!again.claim_released, "there is no claim left to release");

    // A different statement for the same operation is a conflict, not an update.
    let conflict = harness.reconcile_operation(&request_for(
        "turn:t1",
        "operation:b",
        ResolvedState::Committed,
    ));
    assert!(
        matches!(conflict, Err(pet_loop::ReconcileError::Conflict(_))),
        "a closed attestation cannot be rewritten: {conflict:?}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_retry_repairs_the_projection_before_it_can_release_the_claim() {
    let (root, harness) = harness_for("retry-claim");
    seed_unknown_turn(harness.store(), "turn:t1", &["operation:a"]);
    let turn = identity().with_turn("turn:t1");
    harness.begin_claim_for_tests(&turn);
    harness.settle_for_tests(&turn, Some(false), Some(true));
    assert!(harness.quiescence_pending_for_tests("session:s1", "branch:b1"));
    assert!(
        !harness.note_execution_quiescent(&identity()),
        "owner stopped, the operation is still unknown"
    );

    // A crash after the durable reconcile event but before its projection: the event is
    // durable and unpublished, the operation row is still unknown.
    let operation = turn.with_operation("operation:a");
    let existing = NewEvent::new(
        "event:reconcile-crash",
        Category::OperationTransition,
        &operation,
        json!({
            "operationId": "operation:a",
            "fromState": "unknown",
            "toState": "reconciled",
            "reconcile": {
                "method": "manual_required",
                "resolvedState": "committed",
                "reconcileOwner": "user",
                "attestation": "user_attested",
                "note": "I checked the outside world myself",
            },
        }),
    );
    let written = harness
        .store()
        .append_events(vec![existing])
        .expect("the durable reconcile event");
    assert!(written[0].watermark.published_at.is_none());

    let report = harness
        .reconcile_operation(&request_for(
            "turn:t1",
            "operation:a",
            ResolvedState::Committed,
        ))
        .expect("the retry closes the crashed attempt");
    assert!(report.outcome.already_recorded, "one operation, one record");
    assert_eq!(report.outcome.event_id, "event:reconcile-crash");
    assert!(report.outcome.remaining_unknown.is_empty());
    assert!(
        report.claim_released,
        "repairing the projection lets the retry release the claim: {report:?}"
    );
    assert_eq!(
        harness
            .store()
            .operation("operation:a")
            .expect("row")
            .expect("exists")
            .state,
        OperationState::Reconciled
    );
    assert!(
        harness
            .store()
            .read_all_events("session:s1", "branch:b1")
            .expect("events")
            .iter()
            .find(|event| event.event_id == "event:reconcile-crash")
            .is_some_and(|event| event.watermark.published_at.is_some()),
        "the retry publishes the durable record"
    );
    assert!(!harness.quiescence_pending_for_tests("session:s1", "branch:b1"));
    assert!(harness.branch_takeable_for_tests("session:s1", "branch:b1"));
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn an_old_card_cannot_release_a_newer_turns_claim() {
    let (root, harness) = harness_for("old-card");
    seed_unknown_turn(harness.store(), "turn:t1", &["operation:a"]);
    // The claim belongs to the *next* turn.
    harness.begin_claim_for_tests(&identity().with_turn("turn:t2"));
    harness.settle_for_tests(&identity().with_turn("turn:t2"), Some(false), Some(true));

    let report = harness
        .reconcile_operation(&request_for(
            "turn:t1",
            "operation:a",
            ResolvedState::Committed,
        ))
        .expect("the old turn's operation is still closable");
    assert!(
        !report.claim_released,
        "a reconcile of turn:t1 must not free turn:t2's claim"
    );
    assert!(
        harness.quiescence_pending_for_tests("session:s1", "branch:b1"),
        "the newer turn keeps its hold"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn an_operation_that_never_went_unknown_is_not_closable_by_hand() {
    let (root, harness) = harness_for("not-unknown");
    // A committed operation: nothing needs a person here.
    seed_unknown_turn(harness.store(), "turn:t1", &["operation:done"]);
    harness
        .store()
        .set_operation_state(
            &identity().with_turn("turn:t1"),
            "operation:done",
            OperationState::Committed,
            None,
        )
        .expect("state");
    let refused = harness.reconcile_operation(&request_for(
        "turn:t1",
        "operation:done",
        ResolvedState::Committed,
    ));
    assert!(
        matches!(
            refused,
            Err(pet_loop::ReconcileError::NotReconcilable { .. })
        ),
        "a committed operation is not a person's question: {refused:?}"
    );

    // Another turn's operation id is not owned by this identity.
    let wrong_turn = harness.reconcile_operation(&request_for(
        "turn:not-this-one",
        "operation:done",
        ResolvedState::Committed,
    ));
    assert!(
        matches!(wrong_turn, Err(pet_loop::ReconcileError::NotOwned(_))),
        "{wrong_turn:?}"
    );
    let _ = std::fs::remove_dir_all(&root);
}
