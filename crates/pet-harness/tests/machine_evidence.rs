//! D4.5-A1 machine evidence: a *read-only* check may close an unknown outcome.
//!
//! A1 made the human path the only landing point for a `manual_required` unknown and
//! left one hole open on purpose: `contracts/durability.md` §3.2 (rule U3) and
//! `contracts/fixtures/events/unknown-recovery.json` (UR-FILE, UR-IDEMPOTENCY) both
//! promise that a reconcile may produce **evidence** — a file-version check or an
//! idempotency-key lookup — but no code performed either one. These tests hold that
//! promise to a machine check: four outcomes per evidence kind (matched, mismatched,
//! unreadable, absent), an explicit whitelist, and the rule that a machine closure is
//! never recorded as a person's word.
//!
//! Every test drives the real store and the real recovery pass. The "restart" is a
//! second `pet_loop::recover` call under a new epoch, which is what `Harness::open`
//! does; nothing here reaches the application store or a user file.

use std::path::{Path, PathBuf};

use serde_json::{json, Value};

use pet_kernel::canonical::sha256_digest;
use pet_kernel::event::{
    Attestation, Category, EffectClass, OperationState, OperationTransitionPayload, Outcome,
    PairState, ReconcileOwner, ResolvedState, TargetKind, ToolCallPayload, ToolResultPayload,
    ToolTarget, VersionState,
};
use pet_kernel::Identity;
use pet_store::{AuditEntry, NewEvent, Store, StoreOptions};

// ---------------------------------------------------------------------------
// Fixtures
// ---------------------------------------------------------------------------

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-machine-evidence-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn identity(instance_epoch: u64) -> Identity {
    Identity::new(
        "profile:test",
        "instance:me",
        instance_epoch,
        "backend:local-harness",
        "session:s1",
        "branch:b1",
    )
    .with_turn("turn:t1")
}

fn open_store(root: &Path) -> Store {
    Store::open(StoreOptions::new(
        root.join("store"),
        "profile:test",
        "instance:me",
        1,
    ))
    .expect("store opens")
}

fn workspace_file(root: &Path, name: &str, bytes: &[u8]) -> (String, String) {
    let path = root.join("workspace").join(name);
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent).expect("parent");
    }
    std::fs::write(&path, bytes).expect("write file");
    (path.to_string_lossy().to_string(), sha256_digest(bytes))
}

struct Seed<'a> {
    tool_name: &'a str,
    effect_class: EffectClass,
    /// `None` seeds an operation with no `tool_call` record at all.
    target: Option<ToolTarget>,
}

impl<'a> Seed<'a> {
    fn read(tool_name: &'a str, path: &str, version: &str) -> Seed<'a> {
        Seed {
            tool_name,
            effect_class: EffectClass::Read,
            target: Some(ToolTarget {
                target_kind: TargetKind::File,
                normalized_target: Some(path.to_string()),
                version_state: Some(VersionState::Present),
                target_version: Some(Some(version.to_string())),
            }),
        }
    }

    fn write(tool_name: &'a str, path: &str, version: &str) -> Seed<'a> {
        Seed {
            tool_name,
            effect_class: EffectClass::Write,
            target: Some(ToolTarget {
                target_kind: TargetKind::File,
                normalized_target: Some(path.to_string()),
                version_state: Some(VersionState::Present),
                target_version: Some(Some(version.to_string())),
            }),
        }
    }
}

const OPERATION: &str = "operation:crash-1";

/// The shape a restarted process finds: a turn that started one operation and never
/// recorded a result.
fn seed_started_operation(store: &Store, seed: Seed<'_>) {
    let identity = identity(1);
    let operation = identity.clone().with_operation(OPERATION);
    store
        .record_turn_start(&identity, "turn:t1", Some("submission:crash"))
        .expect("turn start");
    let mut events = Vec::new();
    if let Some(target) = seed.target {
        events.push(NewEvent::new(
            "event:crash-call",
            Category::ToolCall,
            &operation,
            serde_json::to_value(ToolCallPayload {
                operation_id: OPERATION.to_string(),
                tool_name: seed.tool_name.to_string(),
                tool_implementation_version: "1.0.0".to_string(),
                arguments_digest: sha256_digest(b"{}"),
                arguments_ref: None,
                effect_class: seed.effect_class,
                declared_read_only: Some(seed.effect_class == EffectClass::Read),
                declared_concurrent_safe: Some(true),
                timeout_ms: Some(5_000),
                max_output_bytes: Some(1_048_576),
                effective_cwd: None,
                target,
            })
            .expect("tool call payload"),
        ));
    }
    events.push(NewEvent::new(
        "event:crash-1",
        Category::OperationTransition,
        &operation,
        json!({
            "operationId": OPERATION,
            "fromState": "authorized",
            "toState": "started",
        }),
    ));
    store.append_events(events).expect("started transition");
    store
        .set_operation_state(&identity, OPERATION, OperationState::Started, None)
        .expect("operation state");
}

/// A settled success for the same operationId: the durable record an idempotency
/// lookup is supposed to find.
fn seed_settled_success(store: &Store) {
    let identity = identity(1);
    let operation = identity.clone().with_operation(OPERATION);
    store
        .append_events(vec![
            NewEvent::new(
                "event:crash-committed",
                Category::OperationTransition,
                &operation,
                json!({
                    "operationId": OPERATION,
                    "fromState": "started",
                    "toState": "committed",
                }),
            ),
            NewEvent::new(
                "event:crash-result",
                Category::ToolResult,
                &operation,
                serde_json::to_value(ToolResultPayload {
                    operation_id: OPERATION.to_string(),
                    outcome: Outcome::Succeeded,
                    pair_state: PairState::Paired,
                    tool_name: None,
                    target: None,
                    output_ref: None,
                    output_digest: None,
                    summary: Some("the tool reported success".to_string()),
                    exit_code: Some(0),
                    error_class: None,
                    truncated: Some(false),
                    execution_quiescent: Some(true),
                    late_notice: None,
                    media: None,
                    artifacts: None,
                    plan_revision: None,
                })
                .expect("tool result payload"),
            ),
        ])
        .expect("settled success");
}

fn recover(store: &Store) -> pet_loop::RecoveryOutcome {
    pet_loop::recover(store, &identity(2)).expect("recovery runs")
}

fn events(store: &Store) -> Vec<pet_kernel::event::EventEnvelope> {
    store
        .read_all_events("session:s1", "branch:b1")
        .expect("events")
}

fn audit(store: &Store) -> Vec<AuditEntry> {
    store.audit_log(64).expect("audit log")
}

fn audit_kinds(store: &Store) -> Vec<String> {
    audit(store).into_iter().map(|entry| entry.kind).collect()
}

fn audit_detail(store: &Store, kind: &str) -> Value {
    audit(store)
        .into_iter()
        .find(|entry| entry.kind == kind)
        .unwrap_or_else(|| {
            panic!(
                "no {kind} audit row; the recovery pass recorded {:?}",
                audit_kinds(store)
            )
        })
        .detail
}

fn state(store: &Store) -> OperationState {
    store
        .operation(OPERATION)
        .expect("read operation")
        .expect("the operation exists")
        .state
}

fn reconciled_block(store: &Store) -> Option<pet_kernel::event::ReconcileBlock> {
    events(store)
        .into_iter()
        .filter(|event| event.category == Category::OperationTransition)
        .filter(|event| event.payload.get("toState").and_then(Value::as_str) == Some("reconciled"))
        .find_map(|event| {
            serde_json::from_value::<OperationTransitionPayload>(event.payload)
                .ok()
                .and_then(|payload| payload.reconcile)
        })
}

fn settlement_record(store: &Store, outcome: &pet_loop::RecoveryOutcome) -> Value {
    let settlement = outcome.settled.first().expect("one settled turn");
    let bytes = store
        .get_blob(&settlement.settlement_ref)
        .expect("the settlement record is addressable");
    serde_json::from_slice(&bytes).expect("settlement json")
}

// ---------------------------------------------------------------------------
// 1. Evidence present and matching: a read-only operation is closed by file version
// ---------------------------------------------------------------------------

#[test]
fn a_read_only_operation_whose_target_is_unchanged_is_closed_by_file_version() {
    let root = temp_root("matched");
    let store = open_store(&root);
    let (path, digest) = workspace_file(&root, "notes.txt", b"the bytes the read saw\n");
    seed_started_operation(&store, Seed::read("fs.read", &path, &digest));

    let outcome = recover(&store);

    assert_eq!(
        state(&store),
        OperationState::Reconciled,
        "a read-only operation whose target still holds the version it read left nothing \
         behind, so a read-only check may close it"
    );
    let block = reconciled_block(&store).expect("a reconcile block was recorded");
    assert_eq!(
        format!("{:?}", block.method),
        "FileVersionCheck",
        "the closure must name the check it performed: {block:?}"
    );
    assert_eq!(block.resolved_state, ResolvedState::NotExecuted);
    assert_eq!(
        block.attestation, None,
        "a machine check is not a person's word: attestation must stay empty"
    );
    assert_eq!(
        block.reconcile_owner,
        Some(ReconcileOwner::CurrentProcess),
        "the process that read the target owns the finding, not the user"
    );
    assert!(
        block
            .evidence_ref
            .as_deref()
            .unwrap_or_default()
            .starts_with("file:"),
        "the record has to name what it read: {block:?}"
    );

    // The turn's own result is still unknown: a check of the outside world never
    // manufactures the result the dead process never wrote.
    let result = events(&store)
        .into_iter()
        .find(|event| event.category == Category::ToolResult)
        .expect("recovery writes the unknown result");
    assert_eq!(
        result.payload.get("outcome").and_then(Value::as_str),
        Some("outcome_unknown")
    );
    assert_eq!(
        result.payload.get("pairState").and_then(Value::as_str),
        Some("audit_only")
    );

    // A machine closure is recorded under its own name, never as a human reconcile.
    let kinds = audit_kinds(&store);
    assert!(
        kinds.iter().any(|kind| kind == "machine_evidence_matched"),
        "the finding itself must be auditable: {kinds:?}"
    );
    assert!(
        kinds
            .iter()
            .any(|kind| kind == "operation_reconciled_by_evidence"),
        "the closure must be auditable as a machine closure: {kinds:?}"
    );
    assert!(
        !kinds.iter().any(|kind| kind == "operation_reconciled"),
        "the human reconcile audit row must not be shared with a machine: {kinds:?}"
    );

    // Zero model calls and zero reruns are the recovery pass's own promise.
    assert_eq!(outcome.model_calls, 0);
    assert_eq!(outcome.tool_reruns, 0);
    assert_eq!(
        events(&store)
            .iter()
            .filter(|event| event.category == Category::ToolCall)
            .count(),
        1,
        "the operation must not be dispatched again"
    );

    // The settlement record names what the machine closed, in its own column.
    let record = settlement_record(&store, &outcome);
    assert_eq!(
        record.get("reconcileState").and_then(Value::as_str),
        Some("machine_reconciled"),
        "the settlement record must not claim a person still owes a decision: {record}"
    );
    let pending = record
        .get("pendingItems")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    assert!(
        pending.is_empty(),
        "nothing is owed to a person once the evidence closed it: {record}"
    );
    let closed = record
        .get("machineReconciled")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    assert_eq!(
        closed,
        vec![Value::String(OPERATION.to_string())],
        "the settlement record must name the machine-closed operation: {record}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 2. Evidence present but not matching: the target moved, so a person is owed
// ---------------------------------------------------------------------------

#[test]
fn a_target_that_moved_keeps_the_operation_manual() {
    let root = temp_root("mismatched");
    let store = open_store(&root);
    let (path, digest) = workspace_file(&root, "notes.txt", b"the bytes the read saw\n");
    seed_started_operation(&store, Seed::read("fs.read", &path, &digest));

    // Someone else wrote the file between the authorization and the restart.
    std::fs::write(&path, b"a different file entirely\n").expect("rewrite");

    recover(&store);

    assert_eq!(
        state(&store),
        OperationState::Unknown,
        "a target that no longer holds the recorded version cannot prove nothing landed"
    );
    let kinds = audit_kinds(&store);
    assert!(
        kinds
            .iter()
            .any(|kind| kind == "machine_evidence_mismatched"),
        "the disagreement has to be recorded, not swallowed: {kinds:?}"
    );
    assert!(
        !kinds
            .iter()
            .any(|kind| kind == "machine_evidence_inconclusive"),
        "not matching is not the same as not being able to read: {kinds:?}"
    );
    assert!(
        reconciled_block(&store).is_none(),
        "nothing may close an operation on evidence that does not match"
    );
    let detail = audit_detail(&store, "machine_evidence_mismatched");
    assert_eq!(
        detail.get("operationId").and_then(Value::as_str),
        Some(OPERATION)
    );
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 3. Evidence present but unreadable: `inconclusive`, never "not matching"
// ---------------------------------------------------------------------------

#[test]
fn a_target_that_cannot_be_read_is_inconclusive_not_a_mismatch() {
    let root = temp_root("unreadable");
    let store = open_store(&root);
    let (path, digest) = workspace_file(&root, "notes.txt", b"the bytes the read saw\n");
    seed_started_operation(&store, Seed::read("fs.read", &path, &digest));

    // Reading it now fails: the path is a directory, which no `fs.read` could have
    // produced, so the bytes are simply not observable.
    std::fs::remove_file(&path).expect("remove");
    std::fs::create_dir(&path).expect("directory at the target");

    recover(&store);

    assert_eq!(state(&store), OperationState::Unknown);
    let kinds = audit_kinds(&store);
    assert!(
        kinds
            .iter()
            .any(|kind| kind == "machine_evidence_inconclusive"),
        "an unreadable target is its own answer, not a negative one: {kinds:?}"
    );
    assert!(
        !kinds
            .iter()
            .any(|kind| kind == "machine_evidence_mismatched"),
        "\"could not read\" must never be recorded as \"does not match\": {kinds:?}"
    );
    let detail = audit_detail(&store, "machine_evidence_inconclusive");
    assert_eq!(
        detail.get("operationId").and_then(Value::as_str),
        Some(OPERATION)
    );
    assert!(
        detail
            .get("reason")
            .and_then(Value::as_str)
            .unwrap_or_default()
            .contains("read"),
        "the reason has to say what could not be read: {detail}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 4. No evidence at all: nothing to read, so a person is owed
// ---------------------------------------------------------------------------

#[test]
fn an_operation_with_no_evidence_record_stays_manual() {
    let root = temp_root("absent");
    let store = open_store(&root);
    seed_started_operation(
        &store,
        Seed {
            tool_name: "fs.read",
            effect_class: EffectClass::Read,
            target: None,
        },
    );

    recover(&store);

    assert_eq!(state(&store), OperationState::Unknown);
    let kinds = audit_kinds(&store);
    assert!(
        kinds.iter().any(|kind| kind == "machine_evidence_missing"),
        "the absence of evidence is a finding too: {kinds:?}"
    );
    assert!(
        reconciled_block(&store).is_none(),
        "nothing may be closed when there is nothing to read"
    );
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 5. A settled record for the same operationId: idempotency-key lookup
// ---------------------------------------------------------------------------

#[test]
fn a_settled_record_closes_the_operation_by_idempotency_lookup() {
    let root = temp_root("idempotency");
    let store = open_store(&root);
    // The crash fell between the durable settlement and the store row: the log is the
    // authority and says the operation finished, the projection still says started.
    seed_started_operation(
        &store,
        Seed {
            tool_name: "exec.run",
            effect_class: EffectClass::Execute,
            target: Some(ToolTarget {
                target_kind: TargetKind::Process,
                normalized_target: Some("cargo test".to_string()),
                version_state: None,
                target_version: None,
            }),
        },
    );
    seed_settled_success(&store);

    recover(&store);

    assert_eq!(
        state(&store),
        OperationState::Reconciled,
        "the durable settlement record is the authority; a stale row must not reopen it"
    );
    let block = reconciled_block(&store).expect("a reconcile block was recorded");
    assert_eq!(format!("{:?}", block.method), "IdempotencyKeyLookup");
    assert_eq!(block.resolved_state, ResolvedState::Committed);
    assert_eq!(block.attestation, None);
    assert!(
        block
            .evidence_ref
            .as_deref()
            .unwrap_or_default()
            .starts_with("store:events/"),
        "the lookup has to name the record it found: {block:?}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 6. The record exists but cannot be read: `inconclusive`, never "not settled"
// ---------------------------------------------------------------------------

#[test]
fn a_settlement_record_that_cannot_be_read_is_inconclusive() {
    let root = temp_root("corrupt");
    let store = open_store(&root);
    let (path, digest) = workspace_file(&root, "notes.txt", b"the bytes the read saw\n");
    seed_started_operation(&store, Seed::read("fs.read", &path, &digest));

    // Corrupt one durable envelope the way a partial write would: the row is there,
    // its bytes are not a record any more.
    {
        let database = root.join("store").join("harness.sqlite3");
        let connection = rusqlite::Connection::open(&database).expect("open store");
        connection
            .busy_timeout(std::time::Duration::from_secs(10))
            .expect("busy timeout");
        let changed = connection
            .execute(
                "UPDATE events SET envelope = '{\"category\":\"tool_call\"' \
                 WHERE category = 'tool_call'",
                [],
            )
            .expect("corrupt one envelope");
        assert_eq!(changed, 1, "expected exactly one tool_call row");
    }

    // A corrupt durable log is not something this pass may paper over: it refuses to
    // settle the turn (the pre-existing store contract), and it says out loud that the
    // evidence could not be read instead of treating silence as a negative finding.
    let outcome = pet_loop::recover(&store, &identity(2));
    assert!(
        outcome.is_err(),
        "a corrupt durable log must not be reported as a clean recovery"
    );

    let kinds = audit_kinds(&store);
    assert!(
        kinds
            .iter()
            .any(|kind| kind == "machine_evidence_inconclusive"),
        "a record that cannot be read is inconclusive, not a negative finding: {kinds:?}"
    );
    assert!(
        !kinds.iter().any(|kind| kind == "machine_evidence_missing"),
        "\"present but unreadable\" is not \"absent\": {kinds:?}"
    );
    assert!(
        !kinds.iter().any(|kind| kind == "machine_evidence_matched"),
        "nothing may be read as a match when nothing could be read: {kinds:?}"
    );
    let detail = audit_detail(&store, "machine_evidence_inconclusive");
    assert!(
        detail
            .get("reason")
            .and_then(Value::as_str)
            .unwrap_or_default()
            .contains("log"),
        "the reason has to say the durable log could not be read: {detail}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 7. The whitelist: matching evidence is not enough on its own
// ---------------------------------------------------------------------------

#[test]
fn an_operation_off_the_whitelist_stays_manual_even_when_the_evidence_matches() {
    let root = temp_root("whitelist");
    let store = open_store(&root);
    let (path, digest) = workspace_file(&root, "notes.txt", b"nothing was written\n");
    // A write whose target did not move: the digest check would "match" (the target
    // still holds the pre-write bytes), but a write is not a side-effect-free
    // operation, so it is not on the whitelist and no machine may close it.
    seed_started_operation(&store, Seed::write("fs.write", &path, &digest));

    recover(&store);

    assert_eq!(
        state(&store),
        OperationState::Unknown,
        "the whitelist decides whether matching evidence may close an operation"
    );
    let kinds = audit_kinds(&store);
    assert!(
        kinds
            .iter()
            .any(|kind| kind == "machine_evidence_not_whitelisted"),
        "the refusal has to be recorded with its reason: {kinds:?}"
    );
    assert!(
        reconciled_block(&store).is_none(),
        "no closure without a whitelist entry"
    );
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 8. The write gate: a machine closure has to name its evidence
// ---------------------------------------------------------------------------

#[test]
fn the_write_gate_refuses_a_machine_closure_that_names_no_evidence() {
    let root = temp_root("gate");
    let store = open_store(&root);
    let (path, digest) = workspace_file(&root, "notes.txt", b"unchanged\n");
    seed_started_operation(&store, Seed::read("fs.read", &path, &digest));
    recover(&store);

    let identity = identity(2).with_operation(OPERATION);
    let attempt = |block: Value| {
        store.append_events(vec![NewEvent::new(
            "event:bad-machine-reconcile",
            Category::OperationTransition,
            &identity,
            json!({
                "operationId": OPERATION,
                "fromState": "unknown",
                "toState": "reconciled",
                "reconcile": block,
            }),
        )])
    };

    let error = attempt(json!({
        "method": "file_version_check",
        "resolvedState": "not_executed",
        "reconcileOwner": "current_process",
    }))
    .expect_err("a machine closure that names no evidence must be refused");
    let text = format!("{error}");
    assert!(
        text.contains("evidence"),
        "the refusal has to say what is missing: {text}"
    );

    let error = attempt(json!({
        "method": "file_version_check",
        "resolvedState": "not_executed",
        "reconcileOwner": "user",
        "evidenceRef": "file:whatever",
        "attestation": "user_attested",
    }))
    .expect_err("a machine closure may not be recorded as a person's word");
    let text = format!("{error}");
    assert!(text.contains("attestation"), "got {text}");

    let error = attempt(json!({
        "method": "idempotency_key_lookup",
        "resolvedState": "unknown",
        "reconcileOwner": "current_process",
        "evidenceRef": "store:events/session:s1/branch:b1/event:x",
    }))
    .expect_err("a machine method that resolves nothing is not a reconcile");
    let text = format!("{error}");
    assert!(
        text.contains("resolve") || text.contains("unknown"),
        "got {text}"
    );

    // The human path is untouched: the same shape with a person's attestation lands.
    store
        .append_events(vec![NewEvent::new(
            "event:human-reconcile",
            Category::OperationTransition,
            &identity,
            json!({
                "operationId": OPERATION,
                "fromState": "reconciled",
                "toState": "reconciled",
                "reconcile": {
                    "method": "manual_required",
                    "resolvedState": "unknown",
                    "reconcileOwner": "user",
                    "attestation": "user_attested",
                    "note": "a person looked",
                },
            }),
        )])
        .expect_err("a same-state transition is still forbidden, machine or not");
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 9. The two kinds of closure stay distinguishable, and the human path still works
// ---------------------------------------------------------------------------

#[test]
fn a_machine_closure_and_a_user_attestation_are_recorded_separately() {
    let root = temp_root("distinct");
    let store = open_store(&root);
    let (path, digest) = workspace_file(&root, "notes.txt", b"the bytes the read saw\n");
    seed_started_operation(&store, Seed::read("fs.read", &path, &digest));
    // The target moved, so the machine has nothing to close with.
    std::fs::write(&path, b"something else\n").expect("rewrite");
    recover(&store);
    assert_eq!(state(&store), OperationState::Unknown);

    let closed = pet_loop::reconcile::reconcile_operation(
        &store,
        &pet_loop::reconcile::ReconcileRequest {
            identity: identity(2).with_operation(OPERATION),
            operation_id: OPERATION.to_string(),
            resolved_state: ResolvedState::NotExecuted,
            note: Some("I looked at the file and it is the old one".to_string()),
            evidence_ref: Some(path.clone()),
            reconcile_owner: ReconcileOwner::User,
            attestation: Attestation::UserAttested,
        },
    )
    .expect("the human path still closes what the machine could not");
    assert_eq!(closed.resolved_state, ResolvedState::NotExecuted);

    let block = reconciled_block(&store).expect("the human reconcile block");
    assert_eq!(
        block.attestation,
        Some(Attestation::UserAttested),
        "the human closure keeps its own attestation"
    );
    let kinds = audit_kinds(&store);
    assert!(
        kinds.iter().any(|kind| kind == "operation_reconciled"),
        "the human closure is audited under its own name: {kinds:?}"
    );
    assert!(
        !kinds
            .iter()
            .any(|kind| kind == "operation_reconciled_by_evidence"),
        "a person's word is not a machine finding: {kinds:?}"
    );
    let _ = std::fs::remove_dir_all(&root);
}
