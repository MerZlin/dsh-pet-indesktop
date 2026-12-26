//! Persistent blob references outside the event log must keep their bytes alive.
//!
//! Retention collects a digest only when `Store::blob_is_referenced` says nothing
//! durable names it any more. Goal documents (`rubricRef`/`rubricSha`, evidence and
//! last-review refs), settled evaluator bindings (`evidence_ref`), and `turn_review`
//! audit rows are durable references too: a live goal's rubric must survive the prune
//! of the old event that happened to share its digest, while `blob.read` visibility
//! stays exactly as narrow as it was.

use std::path::{Path, PathBuf};

use pet_kernel::canonical::sha256_digest;
use pet_kernel::event::Category;
use pet_kernel::ids::Identity;
use pet_kernel::time::now_epoch_millis;
use pet_kernel::BlobRef;
use pet_store::schema;
use pet_store::tasks::{EvaluatorBinding, EvaluatorSettleOutcome, EvaluatorSettlement};
use pet_store::{NewEvent, ReferencedBlob, RetentionPolicy, Store, StoreOptions};
use serde_json::{json, Value};

const PROFILE: &str = "profile:test";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-blob-reference-liveness-{label}-{}-{}",
        std::process::id(),
        now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("create temp root");
    root
}

fn open_with_policy(root: &Path, label: &str) -> Store {
    let policy = RetentionPolicy::from_limits(1, 365 * 86_400).with_rows_per_pass(1);
    let mut options = StoreOptions::new(root, PROFILE, &format!("instance:{label}"), 1);
    options.retention = Some(policy);
    Store::open(options).expect("store opens")
}

fn reopen_with_policy(root: &Path, label: &str) -> Store {
    let policy = RetentionPolicy::from_limits(1, 365 * 86_400).with_rows_per_pass(1);
    let mut options = StoreOptions::new(root, PROFILE, &format!("instance:{label}"), 2);
    options.retention = Some(policy);
    Store::open(options).expect("store reopens")
}

fn identity(session: &str, branch: &str, turn: &str) -> Identity {
    Identity::new(
        PROFILE,
        "instance:writer",
        1,
        "backend:local-harness",
        session,
        branch,
    )
    .with_turn(turn)
}

fn plain_event(event_identity: &Identity, name: &str) -> NewEvent {
    NewEvent::new(
        format!("event:{name}"),
        Category::UserIntent,
        event_identity,
        json!({
            "submissionId": "submission:old",
            "acceptanceReceiptRef": "receipt:old",
            "intentKind": "user_message",
            "sourceKind": "cli",
            "payloadDigest": "sha256:0000000000000000000000000000000000000000000000000000000000000000",
            "canonicalizationVersion": "g1-cjson-v1",
        }),
    )
}

/// A settled branch whose two records are the overflow of a one-record window: the
/// first record names `blob`, the second is plain, and one prune pass removes the
/// first record (the only event reference to the digest).
fn seed_branch_naming_blob(store: &Store, session: &str, branch: &str, turn: &str, blob: &BlobRef) {
    let event_identity = identity(session, branch, turn);
    store
        .record_turn_start(&event_identity, turn, Some("submission:old"))
        .expect("turn start");
    let slug = turn.replace(':', "-");
    let mut with_blob = plain_event(&event_identity, &format!("{slug}-with-blob"));
    with_blob.payload["outputRef"] = serde_json::to_value(blob).expect("blob ref");
    let written = store
        .append_events(vec![
            with_blob,
            plain_event(&event_identity, &format!("{slug}-plain")),
        ])
        .expect("append old turn");
    let through = written.last().expect("written").sequence;
    store
        .publish_through(session, branch, through)
        .expect("publish old turn");
    store
        .record_turn_terminal(turn, "completed", &format!("event:terminal-{slug}"))
        .expect("settle old turn");
}

fn goal_document(
    goal_id: &str,
    rubric_ref: Option<&str>,
    rubric_sha: Option<&str>,
    evidence_ref: Option<&str>,
    review_ref: Option<&str>,
) -> Value {
    let mut criteria = Vec::new();
    if let Some(reference) = rubric_ref {
        criteria.push(json!({
            "id": "quality",
            "statement": "the rubric is judged",
            "required": true,
            "kind": "rubric",
            "evidence": {
                "judgeRef": "judge:test",
                "rubricRef": reference,
                "rubricSha": rubric_sha.unwrap_or(reference),
            },
            "independence": "machine",
        }));
    }
    let mut document = json!({
        "goalId": goal_id,
        "objective": "deliver the report",
        "workspaceId": "workspace:test",
        "configRef": "config:test",
        "status": "active",
        "revision": 1,
        "budgetSpent": {"continuations": 0, "workRequests": 0, "activeMs": 0},
        "nextAction": "continue",
        "acceptance": {"mode": "all", "criteria": criteria},
        "evidence": [],
    });
    if let Some(reference) = evidence_ref {
        document["evidence"] = json!([{
            "criterionId": "quality",
            "goalRevision": 1,
            "workspaceDigest": "sha256:1111111111111111111111111111111111111111111111111111111111111111",
            "attempt": 1,
            "evidenceRef": reference,
            "independence": "machine",
            "passed": true,
        }]);
    }
    if let Some(reference) = review_ref {
        document["lastReview"] = json!({
            "parentTurnId": "turn:review",
            "goalRevision": 1,
            "workspaceDigest": "sha256:1111111111111111111111111111111111111111111111111111111111111111",
            "verdict": "done",
            "evidenceRef": reference,
        });
    }
    document
}

fn binding(task_id: &str) -> EvaluatorBinding {
    EvaluatorBinding {
        task_id: task_id.to_string(),
        parent_turn_id: "turn:parent".to_string(),
        goal_id: "goal:binding".to_string(),
        goal_revision: 1,
        criterion_revision: 1,
        workspace_digest: "sha256:2222222222222222222222222222222222222222222222222222222222222222"
            .to_string(),
        artifact_refs: Vec::new(),
    }
}

fn settle_binding(store: &Store, binding: &EvaluatorBinding, evidence_ref: &str) {
    store
        .task_record_evaluator_binding(binding.clone())
        .expect("record binding");
    let outcome = store
        .task_settle_evaluator(EvaluatorSettlement {
            task_id: binding.task_id.clone(),
            parent_turn_id: binding.parent_turn_id.clone(),
            goal_id: binding.goal_id.clone(),
            goal_revision: binding.goal_revision,
            criterion_revision: binding.criterion_revision,
            workspace_digest: binding.workspace_digest.clone(),
            artifact_refs: binding.artifact_refs.clone(),
            verdict: "done".to_string(),
            evidence_ref: evidence_ref.to_string(),
        })
        .expect("settle binding");
    assert_eq!(outcome, EvaluatorSettleOutcome::Written);
}

fn delete_rows(root: &Path, statement: &str, params: impl rusqlite::Params) {
    let connection = rusqlite::Connection::open(schema::db_path(root)).expect("raw connection");
    connection.execute(statement, params).expect("delete row");
}

/// A valid digest no event, goal, binding or audit row names.
fn unrelated_probe() -> String {
    sha256_digest(b"probe digest that no record names")
}

#[test]
fn a_live_goal_rubric_keeps_its_blob_after_the_old_event_reference_is_pruned() {
    let root = temp_root("rubric-live");
    let store = open_with_policy(&root, "writer");
    let text = b"the rubric text a goal pins by digest";
    let put = store.put_blob_owned(text).expect("land rubric");
    let digest = put.digest().to_string();
    let reference = put.reference().clone();
    seed_branch_naming_blob(&store, "session:old", "branch:gc1", "turn:old1", &reference);
    assert!(store
        .goal_save(
            "goal:rubric",
            None,
            "mutation:create",
            goal_document("goal:rubric", Some(&digest), Some(&digest), None, None),
        )
        .expect("save goal"));
    put.adopt();

    assert!(store
        .blob_is_referenced(PROFILE, &digest)
        .expect("reference probe"));
    let outcome = store.prune().expect("prune");
    assert_eq!(outcome.pruned_rows, 1, "{outcome:?}");
    assert_eq!(
        outcome.pruned_blobs, 0,
        "the live goal rubric keeps it: {outcome:?}"
    );
    assert!(outcome.kept_blobs >= 1, "{outcome:?}");
    assert!(
        store.blobs().exists(&digest),
        "the rubric blob must survive"
    );
    assert_eq!(store.get_blob(&digest).expect("read rubric"), text);

    // The reference is retained, but `blob.read` visibility is unchanged: the
    // goal document is not a log record, so the read gate still refuses it.
    assert!(matches!(
        store
            .read_referenced_blob(PROFILE, &digest)
            .expect("read probe"),
        ReferencedBlob::Unreferenced
    ));
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_live_goal_rubric_still_holds_after_a_restart_and_another_pass() {
    let root = temp_root("rubric-restart");
    let text = b"rubric bytes that outlive a reopen";
    let digest = {
        let store = open_with_policy(&root, "writer");
        let put = store.put_blob_owned(text).expect("land rubric");
        let digest = put.digest().to_string();
        store
            .goal_save(
                "goal:restart",
                None,
                "mutation:create",
                goal_document("goal:restart", Some(&digest), Some(&digest), None, None),
            )
            .expect("save goal");
        put.adopt();
        drop(store);
        digest
    };
    let store = reopen_with_policy(&root, "reopened");
    let stored = store
        .goal_read("goal:restart")
        .expect("read goal")
        .expect("goal");
    assert_eq!(
        stored.document["acceptance"]["criteria"][0]["evidence"]["rubricRef"],
        json!(digest)
    );
    let reference = BlobRef::from_digest(&digest, text.len() as u64, None);
    seed_branch_naming_blob(&store, "session:old", "branch:gc1", "turn:old1", &reference);
    assert!(store
        .blob_is_referenced(PROFILE, &digest)
        .expect("reference probe after reopen"));
    let outcome = store.prune().expect("prune after reopen");
    assert_eq!(outcome.pruned_rows, 1, "{outcome:?}");
    assert_eq!(outcome.pruned_blobs, 0, "{outcome:?}");
    assert!(store.blobs().exists(&digest));
    assert_eq!(store.get_blob(&digest).expect("rubric bytes"), text);
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn replacing_a_goal_rubric_releases_the_old_blob_but_keeps_the_new_one() {
    let root = temp_root("rubric-replace");
    let store = open_with_policy(&root, "writer");
    let old_text = b"old rubric bytes";
    let new_text = b"new rubric bytes";
    let old_put = store.put_blob_owned(old_text).expect("land old rubric");
    let old_digest = old_put.digest().to_string();
    let old_reference = old_put.reference().clone();
    let new_put = store.put_blob_owned(new_text).expect("land new rubric");
    let new_digest = new_put.digest().to_string();

    seed_branch_naming_blob(
        &store,
        "session:old",
        "branch:gc1",
        "turn:old1",
        &old_reference,
    );
    store
        .goal_save(
            "goal:rubric",
            None,
            "mutation:create",
            goal_document(
                "goal:rubric",
                Some(&old_digest),
                Some(&old_digest),
                None,
                None,
            ),
        )
        .expect("save goal");
    old_put.adopt();

    let first = store.prune().expect("first prune");
    assert_eq!(first.pruned_rows, 1, "{first:?}");
    assert_eq!(
        first.pruned_blobs, 0,
        "goal still pins old rubric: {first:?}"
    );
    assert!(store.blobs().exists(&old_digest));

    assert!(store
        .goal_save(
            "goal:rubric",
            Some(1),
            "mutation:update",
            goal_document(
                "goal:rubric",
                Some(&new_digest),
                Some(&new_digest),
                None,
                None
            ),
        )
        .expect("update goal"));
    new_put.adopt();
    let history = store.goal_events("goal:rubric").expect("goal history");
    assert_eq!(history.len(), 2);
    assert!(
        serde_json::to_string(&history[0].document)
            .expect("history text")
            .contains(&old_digest),
        "the old revision stays in goal history, which must not pin its bytes"
    );
    assert!(
        !store
            .blob_is_referenced(PROFILE, &old_digest)
            .expect("old rubric probe"),
        "a replaced rubric is no longer a live reference"
    );
    assert!(store
        .blob_is_referenced(PROFILE, &new_digest)
        .expect("new rubric probe"));

    seed_branch_naming_blob(
        &store,
        "session:old",
        "branch:gc2",
        "turn:old2",
        &old_reference,
    );
    let second = store.prune().expect("second prune");
    assert_eq!(second.pruned_rows, 1, "{second:?}");
    assert!(
        second.pruned_blobs >= 1,
        "old rubric must be collectable: {second:?}"
    );
    assert!(!store.blobs().exists(&old_digest));
    assert_eq!(
        store
            .get_blob(&old_digest)
            .expect_err("old rubric gone")
            .code(),
        "blob_missing"
    );
    assert!(store.blobs().exists(&new_digest));
    assert_eq!(store.get_blob(&new_digest).expect("new rubric"), new_text);
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn removing_a_goal_releases_its_rubric_evidence_and_review_blobs() {
    let root = temp_root("goal-removed");
    let store = open_with_policy(&root, "writer");
    let rubric = store.put_blob_owned(b"rubric bytes").expect("rubric");
    let evidence = store.put_blob_owned(b"evidence bytes").expect("evidence");
    let review = store.put_blob_owned(b"review bytes").expect("review");
    let rubric_digest = rubric.digest().to_string();
    let evidence_digest = evidence.digest().to_string();
    let review_digest = review.digest().to_string();
    let rubric_ref = rubric.reference().clone();
    let evidence_ref = evidence.reference().clone();
    let review_ref = review.reference().clone();

    seed_branch_naming_blob(
        &store,
        "session:old",
        "branch:gc1",
        "turn:old1",
        &rubric_ref,
    );
    seed_branch_naming_blob(
        &store,
        "session:old",
        "branch:gc2",
        "turn:old2",
        &evidence_ref,
    );
    seed_branch_naming_blob(
        &store,
        "session:old",
        "branch:gc3",
        "turn:old3",
        &review_ref,
    );
    store
        .goal_save(
            "goal:gone",
            None,
            "mutation:create",
            goal_document(
                "goal:gone",
                Some(&format!("blob:{rubric_digest}")),
                Some(&rubric_digest),
                Some(&format!("blob:{evidence_digest}")),
                Some(&review_digest),
            ),
        )
        .expect("save goal");
    rubric.adopt();
    evidence.adopt();
    review.adopt();

    for pass in 0..3 {
        let outcome = store.prune().expect("prune while goal lives");
        assert_eq!(outcome.pruned_rows, 1, "pass {pass}: {outcome:?}");
        assert_eq!(
            outcome.pruned_blobs, 0,
            "the live goal pins all three blobs (pass {pass}): {outcome:?}"
        );
    }
    for digest in [&rubric_digest, &evidence_digest, &review_digest] {
        assert!(store.blobs().exists(digest), "{digest} must survive");
        assert!(store.blob_is_referenced(PROFILE, digest).expect("probe"));
    }

    drop(store);
    delete_rows(
        &root,
        "DELETE FROM harness_goal WHERE goal_id = ?1",
        ["goal:gone"],
    );
    let store = reopen_with_policy(&root, "reopened");
    assert!(store.goal_read("goal:gone").expect("read").is_none());
    assert_eq!(store.goal_events("goal:gone").expect("history").len(), 1);
    for digest in [&rubric_digest, &evidence_digest, &review_digest] {
        assert!(
            !store.blob_is_referenced(PROFILE, digest).expect("probe"),
            "a deleted goal releases {digest}"
        );
    }

    seed_branch_naming_blob(
        &store,
        "session:old",
        "branch:gc4",
        "turn:old4",
        &rubric_ref,
    );
    seed_branch_naming_blob(
        &store,
        "session:old",
        "branch:gc5",
        "turn:old5",
        &evidence_ref,
    );
    seed_branch_naming_blob(
        &store,
        "session:old",
        "branch:gc6",
        "turn:old6",
        &review_ref,
    );
    for pass in 0..3 {
        let outcome = store.prune().expect("prune after goal removal");
        assert_eq!(outcome.pruned_rows, 1, "pass {pass}: {outcome:?}");
        assert!(
            outcome.pruned_blobs >= 1,
            "the orphaned blob is collected (pass {pass}): {outcome:?}"
        );
    }
    for digest in [&rubric_digest, &evidence_digest, &review_digest] {
        assert!(!store.blobs().exists(digest), "{digest} must be collected");
        assert_eq!(
            store.get_blob(digest).expect_err("collected").code(),
            "blob_missing"
        );
    }
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn an_evaluator_binding_evidence_ref_keeps_its_blob_live_until_the_row_is_gone() {
    let root = temp_root("binding-live");
    let store = open_with_policy(&root, "writer");
    let evidence = store
        .put_blob_owned(b"evaluator record bytes")
        .expect("evidence");
    let digest = evidence.digest().to_string();
    let reference = evidence.reference().clone();
    seed_branch_naming_blob(&store, "session:old", "branch:gc1", "turn:old1", &reference);
    let binding = binding("evaluator:binding-1");
    settle_binding(&store, &binding, &digest);
    evidence.adopt();

    assert!(store
        .blob_is_referenced(PROFILE, &digest)
        .expect("binding probe"));
    let first = store.prune().expect("prune while binding lives");
    assert_eq!(first.pruned_rows, 1, "{first:?}");
    assert_eq!(first.pruned_blobs, 0, "the binding row keeps it: {first:?}");
    assert!(store.blobs().exists(&digest));
    let rows = store
        .task_evaluator_bindings("turn:parent")
        .expect("binding rows");
    assert_eq!(rows[0].evidence_ref.as_deref(), Some(digest.as_str()));

    drop(store);
    delete_rows(
        &root,
        "DELETE FROM evaluator_bindings WHERE task_id = ?1",
        [binding.task_id.as_str()],
    );
    let store = reopen_with_policy(&root, "reopened");
    assert!(!store
        .blob_is_referenced(PROFILE, &digest)
        .expect("binding gone probe"));
    seed_branch_naming_blob(&store, "session:old", "branch:gc2", "turn:old2", &reference);
    let second = store.prune().expect("prune after binding removal");
    assert_eq!(second.pruned_rows, 1, "{second:?}");
    assert!(second.pruned_blobs >= 1, "{second:?}");
    assert!(!store.blobs().exists(&digest));
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_turn_review_audit_ref_keeps_its_blob_live_until_the_row_is_gone() {
    let root = temp_root("review-audit");
    let store = open_with_policy(&root, "writer");
    let review = store.put_blob_owned(b"turn review record").expect("review");
    let digest = review.digest().to_string();
    let reference = review.reference().clone();
    seed_branch_naming_blob(&store, "session:old", "branch:gc1", "turn:old1", &reference);
    store
        .audit(
            "turn_review",
            json!({
                "reviewId": "review:one",
                "turnId": "turn:one",
                "reviewRef": format!("blob:{digest}"),
                "reviewDigest": digest,
            }),
        )
        .expect("audit review");
    review.adopt();

    assert!(store
        .blob_is_referenced(PROFILE, &digest)
        .expect("audit probe"));
    let first = store.prune().expect("prune while audit lives");
    assert_eq!(first.pruned_rows, 1, "{first:?}");
    assert_eq!(
        first.pruned_blobs, 0,
        "the review audit keeps it: {first:?}"
    );
    assert!(store.blobs().exists(&digest));

    drop(store);
    delete_rows(
        &root,
        "DELETE FROM recovery_audit WHERE kind = 'turn_review'",
        [],
    );
    let store = reopen_with_policy(&root, "reopened");
    assert!(!store
        .blob_is_referenced(PROFILE, &digest)
        .expect("audit gone probe"));
    seed_branch_naming_blob(&store, "session:old", "branch:gc2", "turn:old2", &reference);
    let second = store.prune().expect("prune after audit removal");
    assert_eq!(second.pruned_rows, 1, "{second:?}");
    assert!(second.pruned_blobs >= 1, "{second:?}");
    assert!(!store.blobs().exists(&digest));
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_nested_evaluator_evidence_reference_keeps_the_child_blob_live() {
    let root = temp_root("nested-binding");
    let store = open_with_policy(&root, "writer");
    let child = store
        .put_blob_owned(b"reviewer child evidence")
        .expect("child");
    let child_digest = child.digest().to_string();
    let record_bytes = serde_json::to_vec(&json!({
        "goalId": "goal:binding",
        "goalRevision": 1,
        "verdict": "done",
        "evaluatorEvidenceRef": child_digest,
    }))
    .expect("record json");
    let record = store.put_blob_owned(&record_bytes).expect("record");
    let record_digest = record.digest().to_string();
    let child_reference = child.reference().clone();
    seed_branch_naming_blob(
        &store,
        "session:old",
        "branch:gc1",
        "turn:old1",
        &child_reference,
    );
    let binding = binding("evaluator:binding-nested");
    settle_binding(&store, &binding, &record_digest);
    record.adopt();
    child.adopt();

    assert!(store
        .blob_is_referenced(PROFILE, &child_digest)
        .expect("nested probe"));
    let first = store.prune().expect("prune while binding lives");
    assert_eq!(first.pruned_rows, 1, "{first:?}");
    assert_eq!(
        first.pruned_blobs, 0,
        "the binding record names the child evidence: {first:?}"
    );
    assert!(store.blobs().exists(&child_digest));

    drop(store);
    delete_rows(
        &root,
        "DELETE FROM evaluator_bindings WHERE task_id = ?1",
        [binding.task_id.as_str()],
    );
    let store = reopen_with_policy(&root, "reopened");
    assert!(!store
        .blob_is_referenced(PROFILE, &child_digest)
        .expect("binding gone probe"));
    seed_branch_naming_blob(
        &store,
        "session:old",
        "branch:gc2",
        "turn:old2",
        &child_reference,
    );
    let second = store.prune().expect("prune after binding removal");
    assert_eq!(second.pruned_rows, 1, "{second:?}");
    assert!(second.pruned_blobs >= 1, "{second:?}");
    assert!(!store.blobs().exists(&child_digest));
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// Fail-closed nested scan: a live parent that cannot be inspected must keep the
// candidate, never authorise its deletion.
// ---------------------------------------------------------------------------

/// A candidate blob whose only event reference is about to be pruned, plus a live
/// goal whose evidence chain points at `parent`. Returns the candidate digest.
fn candidate_with_goal_parent(root: &Path, parent_digest: &str) -> (Store, String) {
    let store = open_with_policy(root, "writer");
    let candidate = store
        .put_blob(b"candidate blob named only by a prunable event")
        .expect("candidate");
    let candidate_digest = candidate.digest.clone();
    seed_branch_naming_blob(&store, "session:old", "branch:gc1", "turn:old1", &candidate);
    store
        .goal_save(
            "goal:fail-closed",
            None,
            "mutation:create",
            goal_document("goal:fail-closed", None, None, Some(parent_digest), None),
        )
        .expect("save goal");
    (store, candidate_digest)
}

#[test]
fn a_missing_live_parent_fails_closed_and_keeps_the_candidate() {
    let root = temp_root("missing-parent");
    let missing = sha256_digest(b"a parent evidence blob that was never landed");
    let (store, candidate) = candidate_with_goal_parent(&root, &missing);
    let error = store
        .blob_is_referenced(PROFILE, &unrelated_probe())
        .expect_err("a missing live parent cannot be proven not to name the candidate");
    assert_eq!(error.code(), "illegal_state", "{error}");
    let outcome = store.prune().expect("prune");
    assert_eq!(outcome.pruned_rows, 1, "{outcome:?}");
    assert_eq!(outcome.pruned_blobs, 0, "fail-closed keeps it: {outcome:?}");
    assert!(outcome.kept_blobs >= 1, "{outcome:?}");
    assert!(store.blobs().exists(&candidate));
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_corrupt_live_parent_fails_closed_and_keeps_the_candidate() {
    let root = temp_root("corrupt-parent");
    let store = open_with_policy(&root, "writer");
    let parent = store
        .put_blob(br#"{"evidenceRef":"sha256:none"}"#)
        .expect("parent");
    let parent_digest = parent.digest.clone();
    let parent_path = store.blobs().path_for(&parent_digest).expect("parent path");
    std::fs::write(
        &parent_path,
        b"tampered bytes that no longer match the address",
    )
    .expect("tamper parent");
    let candidate = store
        .put_blob(b"candidate blob named only by a prunable event")
        .expect("candidate");
    let candidate_digest = candidate.digest.clone();
    seed_branch_naming_blob(&store, "session:old", "branch:gc1", "turn:old1", &candidate);
    store
        .goal_save(
            "goal:fail-closed",
            None,
            "mutation:create",
            goal_document("goal:fail-closed", None, None, Some(&parent_digest), None),
        )
        .expect("save goal");
    let error = store
        .blob_is_referenced(PROFILE, &unrelated_probe())
        .expect_err("a corrupt live parent cannot be inspected");
    assert_eq!(error.code(), "illegal_state", "{error}");
    let outcome = store.prune().expect("prune");
    assert_eq!(outcome.pruned_rows, 1, "{outcome:?}");
    assert_eq!(outcome.pruned_blobs, 0, "fail-closed keeps it: {outcome:?}");
    assert!(store.blobs().exists(&candidate_digest));
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn an_oversized_live_parent_fails_closed_and_keeps_the_candidate() {
    let root = temp_root("oversized-parent");
    let store = open_with_policy(&root, "writer");
    let oversized = vec![b' '; 4 * 1024 * 1024 + 1];
    let parent = store.put_blob(&oversized).expect("oversized parent");
    let candidate = store
        .put_blob(b"candidate blob named only by a prunable event")
        .expect("candidate");
    let candidate_digest = candidate.digest.clone();
    seed_branch_naming_blob(&store, "session:old", "branch:gc1", "turn:old1", &candidate);
    store
        .goal_save(
            "goal:fail-closed",
            None,
            "mutation:create",
            goal_document("goal:fail-closed", None, None, Some(&parent.digest), None),
        )
        .expect("save goal");
    let error = store
        .blob_is_referenced(PROFILE, &unrelated_probe())
        .expect_err("an oversized live parent cannot be fully inspected");
    assert_eq!(error.code(), "illegal_state", "{error}");
    let outcome = store.prune().expect("prune");
    assert_eq!(outcome.pruned_rows, 1, "{outcome:?}");
    assert_eq!(outcome.pruned_blobs, 0, "fail-closed keeps it: {outcome:?}");
    assert!(store.blobs().exists(&candidate_digest));
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn an_expected_evidence_parent_with_invalid_json_fails_closed() {
    let root = temp_root("invalid-json-evidence");
    let store = open_with_policy(&root, "writer");
    let parent = store
        .put_blob(b"{this is not valid json evidence")
        .expect("bad parent");
    let candidate = store
        .put_blob(b"candidate blob named only by a prunable event")
        .expect("candidate");
    let candidate_digest = candidate.digest.clone();
    seed_branch_naming_blob(&store, "session:old", "branch:gc1", "turn:old1", &candidate);
    store
        .goal_save(
            "goal:fail-closed",
            None,
            "mutation:create",
            goal_document("goal:fail-closed", None, None, Some(&parent.digest), None),
        )
        .expect("save goal");
    let error = store
        .blob_is_referenced(PROFILE, &unrelated_probe())
        .expect_err("an expected JSON evidence parent that cannot parse fails closed");
    assert_eq!(error.code(), "illegal_state", "{error}");
    let outcome = store.prune().expect("prune");
    assert_eq!(outcome.pruned_rows, 1, "{outcome:?}");
    assert_eq!(outcome.pruned_blobs, 0, "fail-closed keeps it: {outcome:?}");
    assert!(store.blobs().exists(&candidate_digest));
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn binding_and_review_expected_json_parents_fail_closed_on_parse_error() {
    let root = temp_root("invalid-json-binding-audit");
    let store = open_with_policy(&root, "writer");
    let binding_parent = store
        .put_blob(b"{not json in a binding evidence record")
        .expect("binding parent");
    let binding_candidate = store
        .put_blob(b"candidate behind a binding parent")
        .expect("candidate");
    let binding_candidate_digest = binding_candidate.digest.clone();
    seed_branch_naming_blob(
        &store,
        "session:old",
        "branch:gc1",
        "turn:old1",
        &binding_candidate,
    );
    let binding = binding("evaluator:binding-bad-json");
    settle_binding(&store, &binding, &binding_parent.digest);

    let audit_parent = store
        .put_blob(b"{not json in a review audit record")
        .expect("audit parent");
    let audit_candidate = store
        .put_blob(b"candidate behind a review audit parent")
        .expect("candidate");
    let audit_candidate_digest = audit_candidate.digest.clone();
    seed_branch_naming_blob(
        &store,
        "session:old",
        "branch:gc2",
        "turn:old2",
        &audit_candidate,
    );
    store
        .audit(
            "turn_review",
            json!({
                "reviewId": "review:bad-json",
                "reviewRef": format!("blob:{}", audit_parent.digest),
                "reviewDigest": audit_parent.digest,
            }),
        )
        .expect("audit");

    let error = store
        .blob_is_referenced(PROFILE, &unrelated_probe())
        .expect_err("expected JSON evidence parent parse failure must fail closed");
    assert_eq!(error.code(), "illegal_state", "{error}");
    for pass in 0..2 {
        let outcome = store.prune().expect("prune");
        assert_eq!(outcome.pruned_rows, 1, "pass {pass}: {outcome:?}");
        assert_eq!(
            outcome.pruned_blobs, 0,
            "fail-closed keeps both candidates (pass {pass}): {outcome:?}"
        );
    }
    assert!(store.blobs().exists(&binding_candidate_digest));
    assert!(store.blobs().exists(&audit_candidate_digest));
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_chain_deeper_than_the_depth_bound_fails_closed() {
    let root = temp_root("deep-chain");
    let store = open_with_policy(&root, "writer");
    let candidate = store
        .put_blob(b"candidate hidden beyond the depth bound")
        .expect("candidate");
    let candidate_digest = candidate.digest.clone();
    seed_branch_naming_blob(&store, "session:old", "branch:gc1", "turn:old1", &candidate);
    let leaf = store
        .put_blob(
            serde_json::to_string(&json!({"evidenceRef": candidate_digest}))
                .unwrap()
                .as_bytes(),
        )
        .expect("leaf parent");
    let level2 = store
        .put_blob(
            serde_json::to_string(&json!({"evidenceRef": leaf.digest}))
                .unwrap()
                .as_bytes(),
        )
        .expect("level 2 parent");
    let level1 = store
        .put_blob(
            serde_json::to_string(&json!({"evidenceRef": level2.digest}))
                .unwrap()
                .as_bytes(),
        )
        .expect("level 1 parent");
    let root_parent = store
        .put_blob(
            serde_json::to_string(&json!({"evidenceRef": level1.digest}))
                .unwrap()
                .as_bytes(),
        )
        .expect("root parent");
    store
        .goal_save(
            "goal:fail-closed",
            None,
            "mutation:create",
            goal_document(
                "goal:fail-closed",
                None,
                None,
                Some(&root_parent.digest),
                None,
            ),
        )
        .expect("save goal");
    let error = store
        .blob_is_referenced(PROFILE, &unrelated_probe())
        .expect_err("a chain beyond the depth bound cannot be proven empty");
    assert_eq!(error.code(), "illegal_state", "{error}");
    let outcome = store.prune().expect("prune");
    assert_eq!(outcome.pruned_rows, 1, "{outcome:?}");
    assert_eq!(outcome.pruned_blobs, 0, "fail-closed keeps it: {outcome:?}");
    assert!(store.blobs().exists(&candidate_digest));
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_document_count_over_the_bound_fails_closed() {
    let root = temp_root("too-many-documents");
    let store = open_with_policy(&root, "writer");
    let candidate = store
        .put_blob(b"candidate behind too many live parents")
        .expect("candidate");
    let candidate_digest = candidate.digest.clone();
    seed_branch_naming_blob(&store, "session:old", "branch:gc1", "turn:old1", &candidate);
    let mut evidence = Vec::new();
    for index in 0..257 {
        let parent = store
            .put_blob(format!("{{\"n\":{index}}}").as_bytes())
            .expect("parent");
        evidence.push(json!({
            "criterionId": format!("c{index}"),
            "goalRevision": 1,
            "workspaceDigest": "sha256:1111111111111111111111111111111111111111111111111111111111111111",
            "attempt": 1,
            "evidenceRef": parent.digest,
            "independence": "machine",
            "passed": true,
        }));
    }
    store
        .goal_save(
            "goal:many-parents",
            None,
            "mutation:create",
            json!({
                "goalId": "goal:many-parents",
                "objective": "too many live parents",
                "acceptance": {"mode": "all", "criteria": []},
                "evidence": evidence,
            }),
        )
        .expect("save goal");
    let error = store
        .blob_is_referenced(PROFILE, &unrelated_probe())
        .expect_err("exceeding the document bound cannot be answered as not referenced");
    assert_eq!(error.code(), "illegal_state", "{error}");
    let outcome = store.prune().expect("prune");
    assert_eq!(outcome.pruned_rows, 1, "{outcome:?}");
    assert_eq!(outcome.pruned_blobs, 0, "fail-closed keeps it: {outcome:?}");
    assert!(store.blobs().exists(&candidate_digest));
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn non_json_rubric_text_is_safely_skipped() {
    let root = temp_root("rubric-text-skip");
    let store = open_with_policy(&root, "writer");
    let rubric = store
        .put_blob(b"1. the report states its conclusion\n2. it cites measured data\n")
        .expect("rubric");
    let candidate = store
        .put_blob(b"candidate whose only event reference is pruned")
        .expect("candidate");
    let candidate_digest = candidate.digest.clone();
    seed_branch_naming_blob(&store, "session:old", "branch:gc1", "turn:old1", &candidate);
    store
        .goal_save(
            "goal:rubric-text",
            None,
            "mutation:create",
            goal_document(
                "goal:rubric-text",
                Some(&rubric.digest),
                Some(&rubric.digest),
                None,
                None,
            ),
        )
        .expect("save goal");
    assert!(
        !store
            .blob_is_referenced(PROFILE, &unrelated_probe())
            .expect("non-JSON rubric text is not an expected JSON evidence document"),
        "plain rubric text must not make every probe an error"
    );
    let outcome = store.prune().expect("prune");
    assert_eq!(outcome.pruned_rows, 1, "{outcome:?}");
    assert_eq!(outcome.pruned_blobs, 1, "{outcome:?}");
    assert!(!store.blobs().exists(&candidate_digest));
    assert!(store.blobs().exists(&rubric.digest));
    assert!(store
        .blob_is_referenced(PROFILE, &rubric.digest)
        .expect("rubric is referenced"));
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn non_json_child_evidence_text_is_safely_skipped() {
    let root = temp_root("child-text-skip");
    let store = open_with_policy(&root, "writer");
    let child = store
        .put_blob(b"reviewer child evidence: plain text, not JSON")
        .expect("child evidence");
    let record_bytes = serde_json::to_vec(&json!({
        "goalId": "goal:binding",
        "goalRevision": 1,
        "verdict": "done",
        "evaluatorEvidenceRef": child.digest,
    }))
    .expect("record json");
    let record = store.put_blob(&record_bytes).expect("record");
    let binding = binding("evaluator:binding-text-child");
    settle_binding(&store, &binding, &record.digest);
    let candidate = store
        .put_blob(b"candidate whose only event reference is pruned")
        .expect("candidate");
    let candidate_digest = candidate.digest.clone();
    seed_branch_naming_blob(&store, "session:old", "branch:gc1", "turn:old1", &candidate);
    assert!(store
        .blob_is_referenced(PROFILE, &child.digest)
        .expect("child evidence is referenced"));
    assert!(
        !store
            .blob_is_referenced(PROFILE, &unrelated_probe())
            .expect("non-JSON child evidence is a leaf, not a parse failure"),
        "plain child evidence text must not fail unrelated probes"
    );
    let outcome = store.prune().expect("prune");
    assert_eq!(outcome.pruned_rows, 1, "{outcome:?}");
    assert_eq!(outcome.pruned_blobs, 1, "{outcome:?}");
    assert!(!store.blobs().exists(&candidate_digest));
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn nested_evaluator_evidence_with_invalid_json_document_fails_closed() {
    let root = temp_root("child-json-parse-failure");
    let store = open_with_policy(&root, "writer");
    let broken_child = store
        .put_blob(b"{broken json child evidence document")
        .expect("broken child evidence");
    let record_bytes = serde_json::to_vec(&json!({
        "goalId": "goal:binding",
        "goalRevision": 1,
        "verdict": "done",
        "evaluatorEvidenceRef": broken_child.digest,
    }))
    .expect("record json");
    let record = store.put_blob(&record_bytes).expect("record");
    let binding = binding("evaluator:binding-broken-child");
    settle_binding(&store, &binding, &record.digest);
    let candidate = store
        .put_blob(b"candidate whose only event reference is pruned")
        .expect("candidate");
    let candidate_digest = candidate.digest.clone();
    seed_branch_naming_blob(&store, "session:old", "branch:gc1", "turn:old1", &candidate);
    let error = store
        .blob_is_referenced(PROFILE, &unrelated_probe())
        .expect_err(
            "a nested field that looks like JSON evidence must fail closed when it does not parse",
        );
    assert_eq!(error.code(), "illegal_state", "{error}");
    let outcome = store.prune().expect("prune");
    assert_eq!(outcome.pruned_rows, 1, "{outcome:?}");
    assert_eq!(outcome.pruned_blobs, 0, "fail-closed keeps it: {outcome:?}");
    assert!(store.blobs().exists(&candidate_digest));
    let _ = std::fs::remove_dir_all(&root);
}
