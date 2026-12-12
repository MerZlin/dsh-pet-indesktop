//! Configuration documents: the one owner, compare-and-swap, and the idempotent
//! mutation ledger.
//!
//! These drive the real SQLite store. "Two settings processes saving at once" is
//! modelled as two threads over one `Store` on purpose: the profile has exactly
//! one writer thread and exactly one lease, so two *processes* cannot both hold
//! the store — the second is a client of the first. What has to be true is that
//! the CAS is decided inside one transaction, not by whoever read last.

use std::path::{Path, PathBuf};
use std::sync::{Arc, Barrier};

use pet_store::{config, Store, StoreError, StoreOptions};
use serde_json::json;

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-store-config-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("create temp root");
    root
}

fn open(root: &Path) -> Store {
    Store::open(StoreOptions::new(
        root,
        "profile:test",
        "instance:writer",
        1,
    ))
    .expect("store opens")
}

fn document(model: &str) -> serde_json::Value {
    json!({"namespace": "harness.execution", "model": model})
}

const NS: &str = "harness.execution";

#[test]
fn namespace_is_absent_until_it_is_created() {
    let root = temp_root("absent");
    let store = open(&root);
    assert!(store.config_get(NS).expect("read").is_none());
}

#[test]
fn first_patch_creates_revision_one() {
    let root = temp_root("first");
    let store = open(&root);
    let outcome = store
        .config_patch(config::ConfigPatchRequest {
            namespace: NS.to_string(),
            expected_revision: None,
            fingerprint: json!({"document": "m0"}),
            document: document("m0"),
            mutation_id: "mutation:1".to_string(),
            activation: config::Activation::Applied,
        })
        .expect("patch");
    match outcome {
        config::ConfigPatchOutcome::Applied(row) => {
            assert_eq!(row.revision, 1);
            assert_eq!(row.document, document("m0"));
        }
        other => panic!("expected applied, got {other:?}"),
    }
    let read = store.config_get(NS).expect("read").expect("present");
    assert_eq!(read.revision, 1);
    assert_eq!(read.document, document("m0"));
}

#[test]
fn stale_expected_revision_conflicts_and_leaves_the_document_alone() {
    let root = temp_root("conflict");
    let store = open(&root);
    store
        .config_patch(config::ConfigPatchRequest {
            namespace: NS.to_string(),
            expected_revision: None,
            fingerprint: json!({"document": "m0"}),
            document: document("m0"),
            mutation_id: "mutation:1".to_string(),
            activation: config::Activation::Applied,
        })
        .expect("patch");

    let outcome = store
        .config_patch(config::ConfigPatchRequest {
            namespace: NS.to_string(),
            expected_revision: Some(0),
            fingerprint: json!({"document": "stale"}),
            document: document("stale"),
            mutation_id: "mutation:stale".to_string(),
            activation: config::Activation::Applied,
        })
        .expect("patch");
    match outcome {
        config::ConfigPatchOutcome::Conflict {
            current_revision,
            current_document,
        } => {
            assert_eq!(current_revision, 1);
            // The loser is told what won so the panel can show a real diff.
            assert_eq!(current_document, document("m0"));
        }
        other => panic!("expected conflict, got {other:?}"),
    }
    let read = store.config_get(NS).expect("read").expect("present");
    assert_eq!(read.revision, 1);
    assert_eq!(read.document, document("m0"));
}

#[test]
fn a_replayed_mutation_returns_its_own_result_not_the_current_document() {
    let root = temp_root("replay");
    let store = open(&root);
    // The receipt for this call is "lost": the client never saw it.
    let first = store
        .config_patch(config::ConfigPatchRequest {
            namespace: NS.to_string(),
            expected_revision: None,
            fingerprint: json!({"document": "m0"}),
            document: document("m0"),
            mutation_id: "mutation:lost".to_string(),
            activation: config::Activation::NextTurn,
        })
        .expect("patch");
    assert!(matches!(first, config::ConfigPatchOutcome::Applied(_)));

    // Meanwhile somebody else moved the document forward.
    store
        .config_patch(config::ConfigPatchRequest {
            namespace: NS.to_string(),
            expected_revision: Some(1),
            fingerprint: json!({"document": "m1"}),
            document: document("m1"),
            mutation_id: "mutation:other".to_string(),
            activation: config::Activation::Applied,
        })
        .expect("patch");

    // The client retries with the same mutation id. It must get back *its own*
    // original answer — revision 1 / m0 — and must not apply anything.
    let replay = store
        .config_patch(config::ConfigPatchRequest {
            namespace: NS.to_string(),
            expected_revision: None,
            fingerprint: json!({"document": "m0"}),
            document: document("m0"),
            mutation_id: "mutation:lost".to_string(),
            activation: config::Activation::NextTurn,
        })
        .expect("patch");
    match replay {
        config::ConfigPatchOutcome::Replayed {
            record,
            document: doc,
        } => {
            assert_eq!(record.mutation_id, "mutation:lost");
            assert_eq!(record.applied_revision, 1);
            assert_eq!(record.activation, config::Activation::NextTurn);
            assert_eq!(doc.revision, 2);
            assert_eq!(doc.document, document("m1"));
        }
        other => panic!("expected replayed, got {other:?}"),
    }
    let read = store.config_get(NS).expect("read").expect("present");
    assert_eq!(read.revision, 2, "a replay must not write a new revision");
}

#[test]
fn reusing_a_mutation_id_for_a_different_document_is_refused() {
    let root = temp_root("reuse");
    let store = open(&root);
    store
        .config_patch(config::ConfigPatchRequest {
            namespace: NS.to_string(),
            expected_revision: None,
            fingerprint: json!({"document": "m0"}),
            document: document("m0"),
            mutation_id: "mutation:same".to_string(),
            activation: config::Activation::Applied,
        })
        .expect("patch");

    let error = store
        .config_patch(config::ConfigPatchRequest {
            namespace: NS.to_string(),
            expected_revision: Some(1),
            fingerprint: json!({"document": "different"}),
            document: document("different"),
            mutation_id: "mutation:same".to_string(),
            activation: config::Activation::Applied,
        })
        .expect_err("a reused mutation id with different content must be refused");
    assert!(
        matches!(error, StoreError::IllegalState(_)),
        "expected IllegalState, got {error:?}"
    );
    let read = store.config_get(NS).expect("read").expect("present");
    assert_eq!(read.revision, 1);
    assert_eq!(read.document, document("m0"));
}

#[test]
fn concurrent_saves_against_the_same_revision_commit_exactly_one() {
    let root = temp_root("race");
    let store = open(&root);
    store
        .config_patch(config::ConfigPatchRequest {
            namespace: NS.to_string(),
            expected_revision: None,
            fingerprint: json!({"document": "m0"}),
            document: document("m0"),
            mutation_id: "mutation:seed".to_string(),
            activation: config::Activation::Applied,
        })
        .expect("patch");

    let barrier = Arc::new(Barrier::new(2));
    let mut handles = Vec::new();
    for index in 0..2 {
        let store = store.clone();
        let barrier = Arc::clone(&barrier);
        handles.push(std::thread::spawn(move || {
            barrier.wait();
            store
                .config_patch(config::ConfigPatchRequest {
                    namespace: NS.to_string(),
                    expected_revision: Some(1),
                    fingerprint: json!({"document": format!("writer{index}")}),
                    document: document(&format!("writer{index}")),
                    mutation_id: format!("mutation:writer{index}"),
                    activation: config::Activation::Applied,
                })
                .expect("patch")
        }));
    }
    let outcomes: Vec<config::ConfigPatchOutcome> = handles
        .into_iter()
        .map(|handle| handle.join().expect("join"))
        .collect();
    let applied = outcomes
        .iter()
        .filter(|outcome| matches!(outcome, config::ConfigPatchOutcome::Applied(_)))
        .count();
    let conflicted = outcomes
        .iter()
        .filter(|outcome| matches!(outcome, config::ConfigPatchOutcome::Conflict { .. }))
        .count();
    assert_eq!(applied, 1, "exactly one save may win the CAS");
    assert_eq!(conflicted, 1, "the other save must be told it lost");
    let read = store.config_get(NS).expect("read").expect("present");
    assert_eq!(read.revision, 2);
}

#[test]
fn revision_and_mutation_ledger_survive_a_restart() {
    let root = temp_root("restart");
    {
        let store = open(&root);
        store
            .config_patch(config::ConfigPatchRequest {
                namespace: NS.to_string(),
                expected_revision: None,
                fingerprint: json!({"document": "m0"}),
                document: document("m0"),
                mutation_id: "mutation:durable".to_string(),
                activation: config::Activation::RestartRequired,
            })
            .expect("patch");
    }
    let store = open(&root);
    let read = store.config_get(NS).expect("read").expect("present");
    assert_eq!(read.revision, 1);
    assert_eq!(read.document, document("m0"));

    // The retry after a restart still finds the original receipt.
    let replay = store
        .config_patch(config::ConfigPatchRequest {
            namespace: NS.to_string(),
            expected_revision: None,
            fingerprint: json!({"document": "m0"}),
            document: document("m0"),
            mutation_id: "mutation:durable".to_string(),
            activation: config::Activation::RestartRequired,
        })
        .expect("patch");
    match replay {
        config::ConfigPatchOutcome::Replayed { record, .. } => {
            assert_eq!(record.applied_revision, 1);
            assert_eq!(record.activation, config::Activation::RestartRequired);
        }
        other => panic!("expected replayed, got {other:?}"),
    }
    assert_eq!(
        store
            .config_get(NS)
            .expect("read")
            .expect("present")
            .revision,
        1
    );
}

#[test]
fn an_unreadable_stored_document_is_reported_not_silently_dropped() {
    let root = temp_root("unreadable");
    let store = open(&root);
    store
        .config_patch(config::ConfigPatchRequest {
            namespace: NS.to_string(),
            expected_revision: None,
            fingerprint: json!({"document": "m0"}),
            document: document("m0"),
            mutation_id: "mutation:1".to_string(),
            activation: config::Activation::Applied,
        })
        .expect("patch");
    // Damage the stored text the way a hand edit would.
    {
        let path = pet_store::schema::db_path(&root);
        let connection = rusqlite::Connection::open(&path).expect("open raw");
        connection
            .execute(
                "UPDATE config_documents SET document = '{not json' WHERE namespace = ?1",
                [NS],
            )
            .expect("damage");
    }
    let error = store
        .config_get(NS)
        .expect_err("an unparseable document must be an error, not `None`");
    assert!(
        matches!(error, StoreError::IllegalState(_)),
        "expected IllegalState, got {error:?}"
    );
}
