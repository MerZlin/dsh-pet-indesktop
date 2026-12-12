//! Scope and process-identity regressions found by the black-box acceptance run.
//!
//! 1. the same `submissionId` in another (session, branch) is an independent
//!    acceptance, never a storage failure;
//! 2. `instanceId` is per process (never reused) and the persisted
//!    `instanceEpoch` strictly increases across restarts.

use std::path::{Path, PathBuf};

use serde_json::{json, Value};

use pet_harness::{Harness, HarnessConfig};
use pet_kernel::{AcceptOutcome, Identity};
use pet_rpc::Backend;

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-harness-scope-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn config(root: &Path) -> HarnessConfig {
    let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.profile_id = "profile:scope-test".to_string();
    // The caller's own ceiling for one answer, narrowed against the model's
    // declaration rather than replacing it.
    config.loop_config.max_output_tokens = Some(64);
    config
}

fn identity_for(session: &str, branch: &str) -> Identity {
    Identity::new(
        "profile:scope-test",
        "instance:client",
        1,
        "backend:local-harness",
        session,
        branch,
    )
    .with_turn("turn:t1")
}

#[test]
fn the_same_submission_id_in_another_scope_gets_its_own_receipt() {
    let root = temp_root("receipts");
    let harness = Harness::open(config(&root)).expect("harness opens");
    let payload = json!({"text": "same content, three scopes"});
    let scopes = [
        ("session:one", "branch:one"),
        ("session:two", "branch:one"),
        ("session:one", "branch:two"),
    ];
    let mut receipts = Vec::new();
    for (session, branch) in scopes {
        let identity = identity_for(session, branch);
        let outcome = harness
            .accept(&identity, "submission:shared", &payload, None)
            .unwrap_or_else(|fault| {
                panic!(
                    "accepting {session}/{branch} must not fail: {:?} {}",
                    fault.code, fault.message
                )
            });
        match outcome {
            AcceptOutcome::New(receipt) => receipts.push(receipt),
            other => panic!("{session}/{branch}: expected a new acceptance, got {other:?}"),
        }
    }
    let mut ids: Vec<String> = receipts
        .iter()
        .map(|receipt| receipt.receipt_id.clone())
        .collect();
    ids.sort();
    ids.dedup();
    assert_eq!(
        ids.len(),
        3,
        "each (session, branch) needs its own receipt id: {:?}",
        receipts
            .iter()
            .map(|receipt| receipt.receipt_id.clone())
            .collect::<Vec<_>>()
    );
    let mut sequences: Vec<u64> = receipts
        .iter()
        .map(|receipt| receipt.accepted_sequence)
        .collect();
    sequences.sort_unstable();
    assert_eq!(
        sequences,
        vec![1, 2, 3],
        "acceptedSequence stays store-scoped"
    );

    // Within one scope the contract still holds: same key + same payload is
    // idempotent, same key + different payload is a conflict.
    let scope = identity_for("session:one", "branch:one");
    let duplicate = harness
        .accept(&scope, "submission:shared", &payload, None)
        .expect("resend");
    assert!(
        matches!(duplicate, AcceptOutcome::Duplicate(_)),
        "resend inside a scope must be idempotent: {duplicate:?}"
    );
    let conflict = harness
        .accept(&scope, "submission:shared", &json!({"text": "other"}), None)
        .expect("conflict is an outcome");
    assert!(
        matches!(conflict, AcceptOutcome::Conflict { .. }),
        "same key with other content must conflict: {conflict:?}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_restart_gets_a_new_instance_id_and_a_higher_epoch() {
    let root = temp_root("instance");
    let first = Harness::open(config(&root)).expect("first open");
    let first_info = first.service();
    let first_epoch = first_info.instance_epoch;
    let first_id = first_info.instance_id.clone();
    assert!(
        pet_kernel::is_namespaced_id(&first_id),
        "instanceId must be namespaced: {first_id}"
    );
    // `hello` reports where the process lives so a client can refuse a connection to
    // another root's instance; these are the same facts, read from the backend.
    assert_eq!(
        first_info.store_root,
        pet_kernel::paths::display_path(&root.join("store"))
    );
    assert_eq!(
        first_info.workspace_root,
        pet_kernel::paths::display_path(&root.join("workspace"))
    );
    assert_eq!(first_info.backend_id, "backend:local-harness");
    assert_eq!(first_info.connection_id, None);
    assert_eq!(first_info.server_pid, std::process::id() as u64);
    drop(first);

    let second = Harness::open(config(&root)).expect("second open");
    let second_info = second.service();
    assert_ne!(
        second_info.instance_id, first_id,
        "instanceId is the process instance identity and must never be reused"
    );
    assert!(
        second_info.instance_epoch > first_epoch,
        "instanceEpoch must increase across restarts: {first_epoch} -> {}",
        second_info.instance_epoch
    );
    // The identity the harness files events under must be the same one it
    // advertises, otherwise epoch checks would compare different numbers.
    assert_eq!(
        second.instance_identity().instance_epoch,
        second_info.instance_epoch
    );
    assert_eq!(
        second.instance_identity().instance_id,
        second_info.instance_id
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn two_harnesses_created_back_to_back_do_not_share_an_instance_id() {
    // Same process, two configurations: the generator must not hand out the same
    // id twice even before either opens a store.
    let first = HarnessConfig::new("ignored/store-a", "ignored/ws-a");
    let second = HarnessConfig::new("ignored/store-b", "ignored/ws-b");
    assert_ne!(first.instance_id, second.instance_id);
    assert!(pet_kernel::is_namespaced_id(&first.instance_id));
    let _: Value = json!(first.instance_id);
}
