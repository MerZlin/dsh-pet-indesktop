//! End-to-end goal rubric liveness over the RPC port.
//!
//! `goal.create` / `goal.update` materialize rubric text with `put_blob_owned`, save the
//! goal document that names `rubricRef`/`rubricSha`, and only then adopt the put. A
//! retention pass that removes an old event sharing the rubric's digest must keep the
//! bytes while the goal names them — through the adopt boundary, a process restart, and
//! rubric replacement — without widening `blob.read` visibility.

use std::path::{Path, PathBuf};

use pet_harness::goals::HarnessGoalPort;
use pet_kernel::event::Category;
use pet_kernel::ids::Identity;
use pet_kernel::time::now_epoch_millis;
use pet_kernel::BlobRef;
use pet_rpc::GoalPort;
use pet_store::{NewEvent, ReferencedBlob, RetentionPolicy, Store, StoreOptions};
use serde_json::{json, Value};

const PROFILE: &str = "profile:goal-liveness";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-goal-blob-liveness-{label}-{}-{}",
        std::process::id(),
        now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("create temp root");
    root
}

fn open_store(root: &Path, instance: &str, epoch: u64) -> Store {
    let policy = RetentionPolicy::from_limits(1, 365 * 86_400).with_rows_per_pass(1);
    let mut options = StoreOptions::new(root, PROFILE, &format!("instance:{instance}"), epoch);
    options.retention = Some(policy);
    Store::open(options).expect("store opens")
}

fn host_identity(instance: &str, epoch: u64) -> Identity {
    Identity::new(
        PROFILE,
        &format!("instance:{instance}"),
        epoch,
        "backend:test",
        "session:test",
        "branch:test",
    )
}

fn rubric_acceptance(text: &str) -> Value {
    json!({
        "mode": "all",
        "criteria": [{
            "id": "quality",
            "statement": "the report follows the pinned rubric",
            "required": true,
            "kind": "rubric",
            "evidence": {"judgeRef": "judge:independent", "rubricText": text},
            "independence": "machine",
        }],
    })
}

fn create_goal(port: &HarnessGoalPort, goal_id: &str, identity: &Identity, text: &str) -> Value {
    let card = port
        .create(&json!({
            "objective": "write the report",
            "goalId": goal_id,
            "acceptance": rubric_acceptance(text),
            "confirmedBy": "user_clicked_continue_until_done",
            "mutationId": format!("mutation:create:{goal_id}"),
            "identity": identity.to_value(),
        }))
        .expect("goal.create");
    assert_eq!(card["accepted"], json!(true), "{card}");
    card
}

fn rubric_ref(card: &Value) -> String {
    card["acceptance"]["criteria"][0]["evidence"]["rubricRef"]
        .as_str()
        .expect("rubricRef")
        .to_string()
}

fn plain_event(identity: &Identity, name: &str) -> NewEvent {
    NewEvent::new(
        format!("event:{name}"),
        Category::UserIntent,
        identity,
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

/// A settled branch with one record naming `digest` plus a plain record; the one-record
/// retention window makes the naming record the first (and only) row a pass removes.
fn seed_branch_naming(store: &Store, instance: &str, branch: &str, turn: &str, digest: &str) {
    let session = "session:old";
    let identity = Identity::new(
        PROFILE,
        &format!("instance:{instance}"),
        1,
        "backend:test",
        session,
        branch,
    )
    .with_turn(turn);
    store
        .record_turn_start(&identity, turn, Some("submission:old"))
        .expect("turn start");
    let slug = turn.replace(':', "-");
    let mut with_blob = plain_event(&identity, &format!("{slug}-with-blob"));
    with_blob.payload["outputRef"] =
        serde_json::to_value(BlobRef::from_digest(digest, 1, None)).expect("blob ref");
    let written = store
        .append_events(vec![
            with_blob,
            plain_event(&identity, &format!("{slug}-plain")),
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

#[test]
fn a_materialized_rubric_survives_prune_adopt_and_restart() {
    let root = temp_root("create-restart");
    let text = "1. the report states the measured numbers\n2. it names the reproduction command\n";
    let digest = {
        let store = open_store(&root, "writer", 1);
        let port = HarnessGoalPort::new(store.clone(), "workspace:test", "config:test");
        let identity = host_identity("writer", 1);
        let card = create_goal(&port, "goal:rubric-live", &identity, text);
        let reference = rubric_ref(&card);
        assert_eq!(
            card["acceptance"]["criteria"][0]["evidence"]["rubricSha"],
            json!(reference)
        );
        assert_eq!(
            store.get_blob(&reference).expect("rubric bytes"),
            text.as_bytes()
        );
        seed_branch_naming(&store, "writer", "branch:gc1", "turn:old1", &reference);

        assert!(store
            .blob_is_referenced(PROFILE, &reference)
            .expect("reference probe"));
        let outcome = store.prune().expect("prune");
        assert_eq!(outcome.pruned_rows, 1, "{outcome:?}");
        assert_eq!(
            outcome.pruned_blobs, 0,
            "the goal record returned by goal.create keeps its rubric: {outcome:?}"
        );
        assert!(outcome.kept_blobs >= 1, "{outcome:?}");
        assert_eq!(
            store.get_blob(&reference).expect("rubric bytes"),
            text.as_bytes()
        );
        assert!(matches!(
            store
                .read_referenced_blob(PROFILE, &reference)
                .expect("read probe"),
            ReferencedBlob::Unreferenced
        ));
        drop(port);
        drop(store);
        reference
    };

    let store = open_store(&root, "reopened", 2);
    let row = store
        .goal_read("goal:rubric-live")
        .expect("read goal")
        .expect("goal exists");
    assert_eq!(
        row.document["acceptance"]["criteria"][0]["evidence"]["rubricRef"],
        json!(digest)
    );
    assert!(store
        .blob_is_referenced(PROFILE, &digest)
        .expect("reference probe after reopen"));
    assert_eq!(
        store.get_blob(&digest).expect("rubric bytes"),
        text.as_bytes()
    );
    seed_branch_naming(&store, "reopened", "branch:gc2", "turn:old2", &digest);
    let outcome = store.prune().expect("prune after reopen");
    assert_eq!(outcome.pruned_rows, 1, "{outcome:?}");
    assert_eq!(outcome.pruned_blobs, 0, "{outcome:?}");
    assert_eq!(
        store.get_blob(&digest).expect("rubric bytes"),
        text.as_bytes()
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn updating_the_rubric_over_rpc_releases_the_old_text_and_keeps_the_new() {
    let root = temp_root("update-replace");
    let store = open_store(&root, "writer", 1);
    let port = HarnessGoalPort::new(store.clone(), "workspace:test", "config:test");
    let identity = host_identity("writer", 1);
    let old_text = "old rubric: report has a title";
    let new_text = "new rubric: report has a title and a measured number";
    let first = create_goal(&port, "goal:rubric-update", &identity, old_text);
    let old_ref = rubric_ref(&first);
    seed_branch_naming(&store, "writer", "branch:gc1", "turn:old1", &old_ref);
    let first_prune = store.prune().expect("prune while old rubric is live");
    assert_eq!(first_prune.pruned_rows, 1, "{first_prune:?}");
    assert_eq!(first_prune.pruned_blobs, 0, "{first_prune:?}");
    assert_eq!(
        store.get_blob(&old_ref).expect("old rubric"),
        old_text.as_bytes()
    );

    let updated = port
        .update(&json!({
            "goalId": "goal:rubric-update",
            "expectedRevision": 1,
            "acceptance": rubric_acceptance(new_text),
            "mutationId": "mutation:update",
            "identity": identity.to_value(),
        }))
        .expect("goal.update");
    assert_eq!(updated["accepted"], json!(true), "{updated}");
    let new_ref = rubric_ref(&updated);
    assert_ne!(new_ref, old_ref);
    assert_eq!(
        store.get_blob(&new_ref).expect("new rubric"),
        new_text.as_bytes()
    );
    assert!(
        !store
            .blob_is_referenced(PROFILE, &old_ref)
            .expect("old rubric probe"),
        "the replaced rubric is not a live reference"
    );
    assert!(store
        .blob_is_referenced(PROFILE, &new_ref)
        .expect("new rubric probe"));

    seed_branch_naming(&store, "writer", "branch:gc2", "turn:old2", &old_ref);
    let second_prune = store.prune().expect("prune after rubric replacement");
    assert_eq!(second_prune.pruned_rows, 1, "{second_prune:?}");
    assert!(second_prune.pruned_blobs >= 1, "{second_prune:?}");
    assert!(!store.blobs().exists(&old_ref));
    assert_eq!(
        store.get_blob(&new_ref).expect("new rubric"),
        new_text.as_bytes()
    );
    let _ = std::fs::remove_dir_all(&root);
}
