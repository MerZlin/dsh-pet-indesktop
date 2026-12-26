//! Manual and machine reconcile records publish through the branch publication gate.
//!
//! A reconcile record is one branch fact: the durable transition, the operation settlement
//! and its audit row land together, then the whole published batch is announced in sequence
//! order. A crash between the durable write and publication leaves the record durable but
//! unpublished; the retry has to recognise that record, publish it (or leave an already
//! published one alone), and repair a stale operation projection.

use std::path::{Path, PathBuf};
use std::sync::mpsc;
use std::sync::{Arc, Barrier, Mutex};
use std::thread;
use std::time::Duration;

use serde_json::json;

use pet_kernel::event::{
    Attestation, Category, EventEnvelope, OperationState, OperationTransitionPayload,
    ReconcileBlock, ReconcileMethod, ReconcileOwner, ResolvedState,
};
use pet_kernel::Identity;
use pet_store::{NewEvent, Store, StoreOptions};

const SESSION: &str = "session:reconcile-publish";
const BRANCH: &str = "branch:main";
const TURN: &str = "turn:reconcile-publish";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-reconcile-publish-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("root");
    root
}

fn open(root: &Path) -> Store {
    Store::open(StoreOptions::new(
        root.join("store"),
        "profile:reconcile",
        "instance:reconcile",
        1,
    ))
    .expect("store opens")
}

fn identity() -> Identity {
    Identity::new(
        "profile:reconcile",
        "instance:reconcile",
        1,
        "backend:local-harness",
        SESSION,
        BRANCH,
    )
    .with_turn(TURN)
}

fn seed_turn(store: &Store, operations: &[&str]) {
    let id = identity();
    store
        .record_turn_start(&id, TURN, None)
        .expect("turn start");
    store
        .record_turn_terminal(TURN, "failed", "event:seed-terminal")
        .expect("turn terminal");
    for operation in operations {
        store
            .set_operation_state(
                &id.with_operation(operation),
                operation,
                OperationState::Unknown,
                None,
            )
            .expect("operation row");
    }
}

fn request(operation: &str, resolved: ResolvedState) -> pet_loop::ReconcileRequest {
    pet_loop::ReconcileRequest {
        identity: identity().with_operation(operation),
        operation_id: operation.to_string(),
        resolved_state: resolved,
        note: Some("I checked the outside world myself".to_string()),
        evidence_ref: Some("workspace/out.txt".to_string()),
        reconcile_owner: ReconcileOwner::User,
        attestation: Attestation::UserAttested,
    }
}

fn manual_event(request: &pet_loop::ReconcileRequest) -> NewEvent {
    let event_id = format!(
        "event:reconcile-{}-{}",
        request.operation_id.replace(':', "-"),
        request.identity.instance_epoch
    );
    let payload = serde_json::to_value(OperationTransitionPayload {
        operation_id: request.operation_id.clone(),
        from_state: OperationState::Unknown,
        to_state: OperationState::Reconciled,
        intent_digest: None,
        authorization_digest: None,
        authorization_ref: None,
        reconcile: Some(ReconcileBlock {
            method: ReconcileMethod::ManualRequired,
            resolved_state: request.resolved_state,
            evidence_ref: request.evidence_ref.clone(),
            reconcile_owner: Some(request.reconcile_owner),
            attestation: Some(request.attestation),
            note: request.note.clone(),
        }),
    })
    .expect("payload");
    NewEvent::new(
        event_id,
        Category::OperationTransition,
        &request
            .identity
            .clone()
            .with_operation(&request.operation_id),
        payload,
    )
}

fn foreign_event() -> NewEvent {
    NewEvent::new(
        "event:foreign-unpublished",
        Category::Branch,
        &identity(),
        json!({
            "kind": "background_started",
            "taskId": "bg-foreign",
            "revision": 1,
            "program": "probe",
        }),
    )
}

fn recorder(store: &Store) -> Arc<Mutex<Vec<EventEnvelope>>> {
    let recorded = Arc::new(Mutex::new(Vec::new()));
    let sink = Arc::clone(&recorded);
    store.set_branch_published_notifier(Arc::new(move |event: &EventEnvelope| {
        sink.lock().expect("recorded").push(event.clone());
    }));
    recorded
}

fn recorded_ids(recorded: &Arc<Mutex<Vec<EventEnvelope>>>) -> Vec<String> {
    recorded
        .lock()
        .expect("recorded")
        .iter()
        .map(|event| event.event_id.clone())
        .collect()
}

fn replay_ids(store: &Store) -> Vec<String> {
    store
        .canonical_history(SESSION, BRANCH, 0)
        .expect("history")
        .events
        .into_iter()
        .map(|event| event.event_id)
        .collect()
}

#[test]
fn a_new_manual_reconcile_publishes_the_whole_batch_in_log_order() {
    let root = temp_root("new-batch");
    let store = open(&root);
    seed_turn(&store, &["operation:a", "operation:b"]);
    store
        .append_events(vec![foreign_event()])
        .expect("foreign row");
    let recorded = recorder(&store);
    let request_a = request("operation:a", ResolvedState::Committed);

    let outcome = pet_loop::reconcile_operation(&store, &request_a).expect("reconcile");
    assert!(!outcome.already_recorded);
    assert_eq!(
        recorded_ids(&recorded),
        vec![
            "event:foreign-unpublished".to_string(),
            outcome.event_id.clone()
        ],
        "the whole published batch is announced in sequence order"
    );
    assert_eq!(
        replay_ids(&store),
        recorded_ids(&recorded),
        "live fanout equals replay"
    );
    assert_eq!(
        store
            .operation("operation:a")
            .expect("row")
            .expect("exists")
            .state,
        OperationState::Reconciled,
        "the operation projection lands with the event"
    );
    assert_eq!(outcome.remaining_unknown, vec!["operation:b".to_string()]);
    let audits = store.audit_log(32).expect("audit log");
    assert!(
        audits.iter().any(|entry| {
            entry.kind == "operation_reconciled"
                && entry.detail["eventId"] == json!(outcome.event_id)
        }),
        "the audit row lands in the same settlement: {audits:?}"
    );

    let repeat = pet_loop::reconcile_operation(&store, &request_a).expect("repeat");
    assert!(repeat.already_recorded);
    assert_eq!(repeat.event_id, outcome.event_id);
    assert_eq!(repeat.remaining_unknown, vec!["operation:b".to_string()]);
    assert_eq!(
        recorded_ids(&recorded),
        vec![
            "event:foreign-unpublished".to_string(),
            outcome.event_id.clone()
        ],
        "a repeat publishes nothing twice"
    );
    let conflict =
        pet_loop::reconcile_operation(&store, &request("operation:a", ResolvedState::NotExecuted));
    assert!(
        matches!(conflict, Err(pet_loop::ReconcileError::Conflict(_))),
        "a different attestation is still a conflict: {conflict:?}"
    );
    drop(store);
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_retry_republishes_and_repairs_the_projection_of_a_durable_unpublished_record() {
    let root = temp_root("retry");
    let store = open(&root);
    seed_turn(&store, &["operation:a", "operation:b"]);
    let request = request("operation:a", ResolvedState::Committed);
    let own = manual_event(&request);
    let own_id = own.event_id.clone();
    let written = store
        .append_events(vec![foreign_event(), own])
        .expect("crash left the record durable and unpublished");
    assert!(
        written
            .iter()
            .all(|event| event.watermark.published_at.is_none()),
        "the fixture needs unpublished rows"
    );
    let recorded = recorder(&store);

    let outcome = pet_loop::reconcile_operation(&store, &request).expect("retry");
    assert!(outcome.already_recorded);
    assert_eq!(outcome.event_id, own_id);
    assert_eq!(
        store
            .operation("operation:a")
            .expect("row")
            .expect("exists")
            .state,
        OperationState::Reconciled,
        "the retry repairs the stale operation projection"
    );
    assert!(
        store
            .read_all_events(SESSION, BRANCH)
            .expect("events")
            .iter()
            .all(|event| event.watermark.published_at.is_some()),
        "the retry publishes the durable record"
    );
    assert_eq!(
        recorded_ids(&recorded),
        vec!["event:foreign-unpublished".to_string(), own_id.clone()],
        "the retry announces the whole published batch in order"
    );
    assert_eq!(
        replay_ids(&store),
        recorded_ids(&recorded),
        "live equals replay"
    );
    assert_eq!(outcome.remaining_unknown, vec!["operation:b".to_string()]);

    let again = pet_loop::reconcile_operation(&store, &request).expect("repeat");
    assert!(again.already_recorded);
    assert_eq!(again.event_id, own_id);
    assert_eq!(
        recorded_ids(&recorded),
        vec!["event:foreign-unpublished".to_string(), own_id],
        "a settled retry does not announce twice"
    );
    drop(store);
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_retry_after_another_publisher_does_not_announce_the_record_twice() {
    let root = temp_root("other-publisher");
    let store = open(&root);
    seed_turn(&store, &["operation:a"]);
    let request = request("operation:a", ResolvedState::Committed);
    let written = store
        .append_events(vec![foreign_event(), manual_event(&request)])
        .expect("durable unpublished");
    let through = written.last().expect("own event").sequence;
    // Another publisher publishes the branch first. Publication is a watermark, so this
    // makes the reconcile row visible together with its own row.
    store
        .publish_through(SESSION, BRANCH, through)
        .expect("other publisher");
    let recorded = recorder(&store);

    let outcome = pet_loop::reconcile_operation(&store, &request).expect("retry");
    assert!(outcome.already_recorded);
    assert_eq!(outcome.event_id, "event:reconcile-operation-a-1");
    assert_eq!(
        store
            .operation("operation:a")
            .expect("row")
            .expect("exists")
            .state,
        OperationState::Reconciled
    );
    assert!(
        recorded_ids(&recorded).is_empty(),
        "a row another publisher already announced is not announced again"
    );
    drop(store);
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn machine_evidence_reconcile_shares_the_gated_whole_batch_fanout() {
    let root = temp_root("evidence");
    let store = open(&root);
    seed_turn(&store, &["operation:a"]);
    store
        .append_events(vec![foreign_event()])
        .expect("foreign row");
    let recorded = recorder(&store);
    let evidence = pet_loop::evidence::Evidence {
        method: ReconcileMethod::FileVersionCheck,
        resolved_state: ResolvedState::NotExecuted,
        evidence_ref: "file:notes.txt".to_string(),
        detail: "the target still holds the recorded version".to_string(),
    };

    let outcome = pet_loop::reconcile_with_evidence(
        &store,
        &identity().with_operation("operation:a"),
        "operation:a",
        &evidence,
    )
    .expect("machine reconcile");
    assert_eq!(
        recorded_ids(&recorded),
        vec![
            "event:foreign-unpublished".to_string(),
            outcome.event_id.clone()
        ],
        "the machine path announces the whole batch in sequence order"
    );
    assert_eq!(
        replay_ids(&store),
        recorded_ids(&recorded),
        "live equals replay"
    );
    assert_eq!(
        store
            .operation("operation:a")
            .expect("row")
            .expect("exists")
            .state,
        OperationState::Reconciled
    );
    let audits = store.audit_log(32).expect("audit log");
    assert!(
        audits.iter().any(|entry| {
            entry.kind == "operation_reconciled_by_evidence"
                && entry.detail["eventId"] == json!(outcome.event_id)
        }),
        "the machine audit row lands with the settlement: {audits:?}"
    );

    let repeat = pet_loop::reconcile_with_evidence(
        &store,
        &identity().with_operation("operation:a"),
        "operation:a",
        &evidence,
    )
    .expect("repeat");
    assert_eq!(repeat.event_id, outcome.event_id);
    assert_eq!(
        recorded_ids(&recorded),
        vec!["event:foreign-unpublished".to_string(), outcome.event_id],
        "a repeat does not announce twice"
    );
    drop(store);
    let _ = std::fs::remove_dir_all(&root);
}

fn run_reconciles_while_the_gate_is_held(
    store: &Store,
    requests: Vec<pet_loop::ReconcileRequest>,
) -> Vec<Result<pet_loop::ReconcileOutcome, pet_loop::ReconcileError>> {
    let (held_tx, held_rx) = mpsc::channel();
    let (release_tx, release_rx) = mpsc::channel::<()>();
    let holder_store = store.clone();
    let holder = thread::spawn(move || {
        holder_store
            .with_branch_publish_lock(SESSION, BRANCH, |_| {
                held_tx.send(()).expect("gate held");
                release_rx
                    .recv_timeout(Duration::from_secs(10))
                    .expect("gate release");
                Ok(())
            })
            .expect("gate holder finishes");
    });
    held_rx
        .recv_timeout(Duration::from_secs(10))
        .expect("gate acquired by holder");
    let barrier = Arc::new(Barrier::new(requests.len() + 1));
    let outcomes = thread::scope(|scope| {
        let handles: Vec<_> = requests
            .into_iter()
            .map(|request| {
                let store = store.clone();
                let barrier = Arc::clone(&barrier);
                scope.spawn(move || {
                    barrier.wait();
                    pet_loop::reconcile_operation(&store, &request)
                })
            })
            .collect();
        barrier.wait();
        // Both threads finish their outside-the-gate pre-read and block on the gate before
        // it is released, which is the interleaving the recheck under the gate must handle.
        thread::sleep(Duration::from_millis(300));
        release_tx.send(()).expect("release gate");
        handles
            .into_iter()
            .map(|handle| handle.join().expect("reconcile joins"))
            .collect()
    });
    holder.join().expect("holder joins");
    outcomes
}

#[test]
fn concurrent_identical_reconciles_recheck_under_the_gate_and_finish_idempotently() {
    let root = temp_root("concurrent-identical");
    let store = open(&root);
    seed_turn(&store, &["operation:a"]);
    let recorded = recorder(&store);
    let request = request("operation:a", ResolvedState::Committed);

    let outcomes = run_reconciles_while_the_gate_is_held(&store, vec![request.clone(), request]);
    let mut event_ids: Vec<String> = outcomes
        .iter()
        .map(|outcome| {
            outcome
                .as_ref()
                .expect("an identical concurrent reconcile must finish, not conflict or fail")
                .event_id
                .clone()
        })
        .collect();
    event_ids.sort();
    event_ids.dedup();
    assert_eq!(event_ids.len(), 1, "one durable record: {outcomes:?}");
    let recorded_count = outcomes
        .iter()
        .filter(|outcome| {
            outcome
                .as_ref()
                .map(|outcome| !outcome.already_recorded)
                .unwrap_or(false)
        })
        .count();
    assert_eq!(recorded_count, 1, "exactly one call wrote the record");
    let transitions = store
        .read_all_events(SESSION, BRANCH)
        .expect("events")
        .into_iter()
        .filter(|event| event.category == Category::OperationTransition)
        .count();
    assert_eq!(
        transitions, 1,
        "no unique-key failure and no duplicate event"
    );
    assert_eq!(
        recorded_ids(&recorded),
        event_ids,
        "the batch is announced once"
    );
    drop(store);
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn concurrent_different_reconciles_conflict_instead_of_surfacing_a_store_error() {
    let root = temp_root("concurrent-conflict");
    let store = open(&root);
    seed_turn(&store, &["operation:a"]);
    let committed = request("operation:a", ResolvedState::Committed);
    let not_executed = request("operation:a", ResolvedState::NotExecuted);

    let outcomes = run_reconciles_while_the_gate_is_held(&store, vec![committed, not_executed]);
    let successes = outcomes.iter().filter(|outcome| outcome.is_ok()).count();
    let conflicts = outcomes
        .iter()
        .filter(|outcome| matches!(outcome, Err(pet_loop::ReconcileError::Conflict(_))))
        .count();
    assert_eq!(successes, 1, "one attestation wins: {outcomes:?}");
    assert_eq!(
        conflicts, 1,
        "a different attestation is a real conflict, not a store/unique-key error: {outcomes:?}"
    );
    let transitions = store
        .read_all_events(SESSION, BRANCH)
        .expect("events")
        .into_iter()
        .filter(|event| event.category == Category::OperationTransition)
        .count();
    assert_eq!(transitions, 1, "the conflict wrote no second record");
    drop(store);
    let _ = std::fs::remove_dir_all(&root);
}
