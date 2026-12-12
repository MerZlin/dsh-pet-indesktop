#[path = "support/c4_revocation.rs"]
mod c4_revocation_support;
use c4_revocation_support::*;

use pet_store::{ApplicationVerdict, HistoryPage, RetentionPolicy};
use serde_json::json;

#[test]
fn a_mismatched_registered_original_is_refused_once_and_survives_repair() {
    let root = temp_root("refused-once");
    let store = open(&root, None);
    let first = identity("turn:a");
    intent(&store, &first, "a", "ALPHA_ORIGINAL_WITNESS");
    intent(&store, &first, "b", "BETA_ORIGINAL_WITNESS");
    publish(&store, 2);
    let reply = page(&store, &first);
    let alpha = source(&reply, "event:a")
        .cloned()
        .expect("alpha is signed while intact");
    let row_id = event_row(&root, "event:a").expect("alpha row");
    let digest = alpha["userTextRef"]["digest"]
        .as_str()
        .expect("digest")
        .to_owned();

    corrupt_same_length(&store, &digest);
    assert_eq!(
        verdicts(
            &store,
            &first,
            &[row(&alpha, "ALPHA_ORIGINAL_WITNESS", "original")]
        ),
        vec![ApplicationVerdict::Deny]
    );
    assert_eq!(
        revoked_rows(&root),
        vec![row_id],
        "one row, keyed by the real row id"
    );
    let details = revocation_details(&root);
    let keys: Vec<String> = details[0]
        .as_object()
        .expect("detail object")
        .keys()
        .cloned()
        .collect();
    assert_eq!(
        keys,
        vec![
            "backendId".to_string(),
            "branch".to_string(),
            "eventId".to_string(),
            "profileId".to_string(),
            "sequence".to_string(),
            "sessionId".to_string(),
            "sourceRowId".to_string(),
        ],
        "the refusal names the source and its scope, and carries no text, digest, proof or bad bytes"
    );

    // Repeated observation (send and paging) does not grow the record.
    assert_eq!(
        verdicts(
            &store,
            &first,
            &[row(&alpha, "ALPHA_ORIGINAL_WITNESS", "original")]
        ),
        vec![ApplicationVerdict::Deny]
    );
    restore(&store, &digest, "ALPHA_ORIGINAL_WITNESS");
    assert_eq!(
        verdicts(
            &store,
            &first,
            &[row(&alpha, "ALPHA_ORIGINAL_WITNESS", "original")]
        ),
        vec![ApplicationVerdict::Deny],
        "repairing the original does not revoke the refusal"
    );
    let after = page(&store, &first);
    assert!(
        source(&after, "event:a").is_none(),
        "a refused source is never signed again"
    );
    assert!(
        source(&after, "event:b").is_some(),
        "the healthy peer is still signed"
    );
    assert_eq!(revoked_rows(&root), vec![row_id]);
    drop(store);
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn an_unreadable_original_is_unavailable_and_recovers_without_a_refusal() {
    let root = temp_root("unavailable");
    let store = open(&root, None);
    let identity = identity("turn:a");
    let digest = intent(&store, &identity, "a", "ALPHA_ORIGINAL_WITNESS");
    publish(&store, 1);
    let reply = page(&store, &identity);
    let alpha = source(&reply, "event:a").cloned().expect("signed");

    let path = blob_path(&store, &digest);
    let away = path.with_extension("unavailable");
    std::fs::rename(&path, &away).expect("move bytes aside");
    assert_eq!(
        verdicts(
            &store,
            &identity,
            &[row(&alpha, "ALPHA_ORIGINAL_WITNESS", "original")]
        ),
        vec![ApplicationVerdict::Unavailable]
    );
    assert!(
        revoked_rows(&root).is_empty(),
        "a missing file is not byte evidence"
    );
    assert!(source(&page(&store, &identity), "event:a").is_none());

    std::fs::rename(&away, &path).expect("restore bytes");
    assert_eq!(
        verdicts(
            &store,
            &identity,
            &[row(&alpha, "ALPHA_ORIGINAL_WITNESS", "original")]
        ),
        vec![ApplicationVerdict::Allow],
        "the same source can answer again after the read recovers"
    );
    assert!(source(&page(&store, &identity), "event:a").is_some());
    assert!(revoked_rows(&root).is_empty());
    drop(store);
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn a_paged_read_records_the_refusal_before_it_can_sign_the_row() {
    let root = temp_root("paged-observation");
    let store = open(&root, None);
    let identity = identity("turn:a");
    let digest = intent(&store, &identity, "a", "ALPHA_ORIGINAL_WITNESS");
    intent(&store, &identity, "b", "BETA_ORIGINAL_WITNESS");
    publish(&store, 2);
    let before = page(&store, &identity);
    let alpha = source(&before, "event:a").cloned().expect("signed");
    let row_id = event_row(&root, "event:a").expect("row");
    corrupt_same_length(&store, &digest);

    let after = page(&store, &identity);
    assert!(
        source(&after, "event:a").is_none(),
        "the damaged source is not signed"
    );
    assert!(
        source(&after, "event:b").is_some(),
        "the healthy peer is signed"
    );
    assert_eq!(revoked_rows(&root), vec![row_id]);
    // The old proof still fails at send, and no second record is added.
    assert_eq!(
        verdicts(
            &store,
            &identity,
            &[row(&alpha, "ALPHA_ORIGINAL_WITNESS", "original")]
        ),
        vec![ApplicationVerdict::Deny]
    );
    assert_eq!(revoked_rows(&root), vec![row_id]);
    drop(store);
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn two_paged_readers_produce_one_refusal() {
    let root = temp_root("two-readers");
    let store = open(&root, None);
    let identity = identity("turn:a");
    let digest = intent(&store, &identity, "a", "ALPHA_ORIGINAL_WITNESS");
    intent(&store, &identity, "b", "BETA_ORIGINAL_WITNESS");
    publish(&store, 2);
    let row_id = event_row(&root, "event:a").expect("row");
    corrupt_same_length(&store, &digest);

    let readers: Vec<_> = (0..2)
        .map(|_| {
            let store = store.clone();
            let identity = identity.clone();
            std::thread::spawn(move || page(&store, &identity))
        })
        .collect();
    for reader in readers {
        let reply = reader.join().expect("reader");
        assert!(source(&reply, "event:a").is_none());
        assert!(source(&reply, "event:b").is_some());
    }
    assert_eq!(
        revoked_rows(&root),
        vec![row_id],
        "two observations, one record"
    );
    drop(store);
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn a_truncated_original_is_a_hard_mismatch() {
    let root = temp_root("truncated");
    let store = open(&root, None);
    let identity = identity("turn:a");
    let digest = intent(&store, &identity, "a", "ALPHA_ORIGINAL_WITNESS");
    publish(&store, 1);
    let reply = page(&store, &identity);
    let alpha = source(&reply, "event:a").cloned().expect("signed");
    let row_id = event_row(&root, "event:a").expect("row");
    let path = blob_path(&store, &digest);
    let bytes = std::fs::read(&path).expect("bytes");
    std::fs::write(&path, &bytes[..bytes.len() - 1]).expect("truncate");

    assert_eq!(
        verdicts(
            &store,
            &identity,
            &[row(&alpha, "ALPHA_ORIGINAL_WITNESS", "original")]
        ),
        vec![ApplicationVerdict::Deny]
    );
    assert_eq!(revoked_rows(&root), vec![row_id]);
    drop(store);
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn pruning_first_leaves_no_refusal_and_a_pruned_retained_row_still_sends() {
    let root = temp_root("prune-first");
    let store = open(
        &root,
        Some(RetentionPolicy::from_limits(1, 365 * 24 * 3600)),
    );
    let identity = identity("turn:a");
    intent(&store, &identity, "a", "PRUNED_UNTOUCHED");
    intent(&store, &identity, "b", "KEPT_AFTER_PRUNE");
    publish(&store, 2);
    let reply = page(&store, &identity);
    let pruned = source(&reply, "event:a")
        .cloned()
        .expect("signed before prune");
    let proof = pruned["sourceProof"].as_str().expect("proof").to_owned();
    let sequence = pruned["sequence"].as_u64().expect("sequence");

    let outcome = store.prune().expect("prune");
    assert!(outcome.pruned_rows >= 1);
    assert!(
        event_row(&root, "event:a").is_none(),
        "the registered row is gone"
    );
    assert!(retention_floor(&root) >= sequence as i64);
    assert!(
        revoked_rows(&root).is_empty(),
        "absence is not evidence of damage"
    );

    assert_eq!(
        verdicts(
            &store,
            &identity,
            &[replay(
                "event:a",
                "PRUNED_UNTOUCHED",
                "past-retention",
                &proof
            )]
        ),
        vec![ApplicationVerdict::Allow],
        "a legitimately retained source is still offered"
    );
    assert_eq!(
        verdicts(
            &store,
            &identity,
            &[row(
                &source(&reply, "event:b").cloned().expect("b"),
                "KEPT_AFTER_PRUNE",
                "original"
            )]
        ),
        vec![ApplicationVerdict::Allow]
    );
    drop(store);
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn a_refused_source_stays_refused_past_prune_and_does_not_taint_its_retained_peer() {
    let root = temp_root("refused-prune");
    let store = open(
        &root,
        Some(RetentionPolicy::from_limits(1, 365 * 24 * 3600)),
    );
    let identity = identity("turn:a");
    let alpha_digest = intent(&store, &identity, "a", "REFUSED_SOURCE");
    intent(&store, &identity, "b", "HEALTHY_RETAINED");
    intent(&store, &identity, "c", "HEALTHY_ORIGINAL");
    publish(&store, 3);
    let reply = page(&store, &identity);
    let alpha = source(&reply, "event:a").cloned().expect("alpha");
    let beta = source(&reply, "event:b").cloned().expect("beta");
    let gamma = source(&reply, "event:c").cloned().expect("gamma");
    let alpha_row = event_row(&root, "event:a").expect("alpha row");

    corrupt_same_length(&store, &alpha_digest);
    assert_eq!(
        verdicts(
            &store,
            &identity,
            &[row(&alpha, "REFUSED_SOURCE", "original")]
        ),
        vec![ApplicationVerdict::Deny]
    );
    assert_eq!(revoked_rows(&root), vec![alpha_row]);

    store.prune().expect("prune");
    assert!(event_row(&root, "event:a").is_none());
    assert!(event_row(&root, "event:b").is_none());
    assert!(retention_floor(&root) >= 2);

    let alpha_past = replay(
        "event:a",
        "REFUSED_SOURCE",
        "past-retention",
        alpha["sourceProof"].as_str().expect("alpha proof"),
    );
    let beta_past = replay(
        "event:b",
        "HEALTHY_RETAINED",
        "past-retention",
        beta["sourceProof"].as_str().expect("beta proof"),
    );
    assert_eq!(
        verdicts(&store, &identity, &[alpha_past, beta_past]),
        vec![ApplicationVerdict::Deny, ApplicationVerdict::Allow],
        "the refusal follows the row across prune; a healthy retained peer still sends"
    );
    assert_eq!(
        verdicts(
            &store,
            &identity,
            &[row(&gamma, "HEALTHY_ORIGINAL", "original")]
        ),
        vec![ApplicationVerdict::Allow]
    );
    drop(store);
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn forged_altered_and_transplanted_proofs_never_write_a_refusal() {
    let root = temp_root("forged");
    let store = open(&root, None);
    let identity = identity("turn:a");
    intent(&store, &identity, "a", "ALPHA_ORIGINAL_WITNESS");
    intent(&store, &identity, "b", "BETA_ORIGINAL_WITNESS");
    publish(&store, 2);
    let reply = page(&store, &identity);
    let alpha = source(&reply, "event:a").cloned().expect("alpha");
    let beta = source(&reply, "event:b").cloned().expect("beta");
    let proof = alpha["sourceProof"].as_str().expect("proof");

    let mut forged = proof.to_owned();
    let last = forged.pop().expect("tag");
    forged.push(if last == '0' { '1' } else { '0' });
    let transplants = beta["sourceProof"].as_str().expect("beta proof");
    let rows = [
        replay("event:a", "ALPHA_ORIGINAL_WITNESS", "original", &forged),
        replay(
            "event:a",
            "ALPHA_ORIGINAL_WITNESS plus changed text",
            "original",
            proof,
        ),
        replay("event:a", "ALPHA_ORIGINAL_WITNESS", "original", transplants),
    ];
    assert_eq!(
        verdicts(&store, &identity, &rows),
        vec![
            ApplicationVerdict::Deny,
            ApplicationVerdict::Deny,
            ApplicationVerdict::Deny
        ]
    );
    assert!(
        revoked_rows(&root).is_empty(),
        "input alone never manufactures a refusal"
    );
    assert_eq!(
        verdicts(
            &store,
            &identity,
            &[row(&alpha, "ALPHA_ORIGINAL_WITNESS", "original")]
        ),
        vec![ApplicationVerdict::Allow],
        "the real source is still sendable"
    );
    drop(store);
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn the_same_text_on_a_new_row_is_not_tainted_by_an_older_refusal() {
    let root = temp_root("same-text");
    let store = open(&root, None);
    let identity = identity("turn:a");
    let digest = intent(&store, &identity, "a", "SHARED_TEXT");
    publish(&store, 1);
    let reply = page(&store, &identity);
    let alpha = source(&reply, "event:a").cloned().expect("alpha");
    corrupt_same_length(&store, &digest);
    assert_eq!(
        verdicts(&store, &identity, &[row(&alpha, "SHARED_TEXT", "original")]),
        vec![ApplicationVerdict::Deny]
    );
    assert_eq!(
        revoked_rows(&root),
        vec![event_row(&root, "event:a").expect("row")]
    );

    restore(&store, &digest, "SHARED_TEXT");
    intent(&store, &identity, "b", "SHARED_TEXT");
    publish(&store, 2);
    let reply = page(&store, &identity);
    let beta = source(&reply, "event:b").expect("new row is signed");
    assert_eq!(
        verdicts(&store, &identity, &[row(beta, "SHARED_TEXT", "original")]),
        vec![ApplicationVerdict::Allow],
        "a new event is a new row, even when the digest is identical"
    );
    assert_eq!(
        verdicts(&store, &identity, &[row(&alpha, "SHARED_TEXT", "original")]),
        vec![ApplicationVerdict::Deny]
    );
    drop(store);
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn cleanup_needs_a_floor_that_really_passed_the_refused_row() {
    let root = temp_root("cleanup");
    let store = open(
        &root,
        Some(RetentionPolicy::from_limits(1000, 365 * 24 * 3600)),
    );
    let identity = identity("turn:a");
    intent(&store, &identity, "a", "FIRST_ROW");
    publish(&store, 1);
    store
        .invalidate_history_memory(&identity, "clear")
        .expect("first clear");

    let digest = intent(&store, &identity, "b", "SECOND_ROW");
    publish(&store, 2);
    let reply = page(&store, &identity);
    let beta = source(&reply, "event:b").cloned().expect("beta");
    let beta_row = event_row(&root, "event:b").expect("beta row");
    corrupt_same_length(&store, &digest);
    assert_eq!(
        verdicts(&store, &identity, &[row(&beta, "SECOND_ROW", "original")]),
        vec![ApplicationVerdict::Deny]
    );
    assert_eq!(revoked_rows(&root), vec![beta_row]);

    // The floor from the first clear is below this row, so a periodic pass must keep it.
    store.prune().expect("prune");
    assert_eq!(
        revoked_rows(&root),
        vec![beta_row],
        "a floor that did not pass the row keeps it"
    );
    assert_eq!(
        verdicts(&store, &identity, &[row(&beta, "SECOND_ROW", "original")]),
        vec![ApplicationVerdict::Deny]
    );

    // A clear whose watermark really covers the row removes the refusal; the old proof
    // still cannot be replayed, because the floor (not the audit row) is what excludes it.
    store
        .invalidate_history_memory(&identity, "clear")
        .expect("second clear");
    assert!(revoked_rows(&root).is_empty());
    for state in ["original", "past-retention"] {
        assert_eq!(
            verdicts(
                &store,
                &identity,
                &[replay(
                    "event:b",
                    "SECOND_ROW",
                    state,
                    beta["sourceProof"].as_str().expect("proof")
                )]
            ),
            vec![ApplicationVerdict::Deny],
            "the old proof is excluded by the floor, not by the deleted audit row ({state})"
        );
    }

    // A new event after the clear is signable and sendable.
    intent(&store, &identity, "c", "AFTER_CLEAR");
    publish(&store, 3);
    let reply = page(&store, &identity);
    let gamma = source(&reply, "event:c").expect("new row is signed");
    assert_eq!(
        verdicts(&store, &identity, &[row(gamma, "AFTER_CLEAR", "original")]),
        vec![ApplicationVerdict::Allow]
    );
    drop(store);
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn a_failure_dense_page_is_bounded_and_resumes_without_skipping_a_candidate() {
    let root = temp_root("dense-page");
    let store = open(&root, None);
    let identity = identity("turn:a");
    let mut digests = Vec::new();
    for index in 0..80 {
        digests.push(intent(
            &store,
            &identity,
            &format!("dense-{index}"),
            &format!("DENSE_ORIGINAL_{index}"),
        ));
    }
    publish(&store, 80);
    for digest in &digests {
        corrupt_same_length(&store, digest);
    }

    let first = store
        .history_memory_sources(
            &identity,
            WORKSPACE,
            PERSONA,
            Some(HistoryPage {
                before: None,
                limit: Some(48),
            }),
        )
        .expect("first page");
    assert!(first["sources"].as_array().expect("sources").is_empty());
    assert_eq!(
        revoked_rows(&root).len(),
        64,
        "the page examines at most MAX_PAGE_EXAMINED candidates"
    );
    assert_eq!(
        first["nextBeforeSequence"].as_u64(),
        Some(17),
        "the cursor stops at the last processed row, not at a window bound past it"
    );

    let second = store
        .history_memory_sources(
            &identity,
            WORKSPACE,
            PERSONA,
            Some(HistoryPage {
                before: Some(17),
                limit: Some(48),
            }),
        )
        .expect("second page");
    assert!(second["sources"].as_array().expect("sources").is_empty());
    assert_eq!(revoked_rows(&root).len(), 80, "no candidate is skipped");
    assert_eq!(second["nextBeforeSequence"].as_u64(), None);
    drop(store);
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn a_send_block_over_the_source_cap_is_an_error() {
    let root = temp_root("send-cap");
    let store = open(&root, None);
    let identity = identity("turn:a");
    let rows: Vec<serde_json::Value> = (0..49)
        .map(|index| {
            json!({"key": format!("event:{index}"), "text": "x",
                            "sourceState": "original", "sourceProof": "proof"})
        })
        .collect();
    let error = store
        .c4_application_eligible(&identity, WORKSPACE, PERSONA, &rows)
        .expect_err("a block over the source cap is refused as a whole");
    assert!(error.to_string().contains("at most 48"), "{error}");
    drop(store);
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn exact_id_reads_name_refusals_beyond_the_global_page_after_prune() {
    let root = temp_root("deep-refusal");
    let store = open(
        &root,
        Some(RetentionPolicy::from_limits(1, 365 * 24 * 3600)),
    );
    let identity = identity("turn:deep-refusal");
    let mut denied = Vec::new();
    for index in 0..70 {
        let key = format!("event:deep-{index:02}");
        let text = format!("REFUSED_ORIGINAL_{index:02}");
        let digest = intent(&store, &identity, &format!("deep-{index:02}"), &text);
        denied.push((key, digest, text));
    }
    intent(&store, &identity, "deep-healthy", "HEALTHY_RETAINED");
    publish(&store, 71);

    let mut proofs = Vec::new();
    for (key, digest, text) in &denied {
        let reply = point(&store, &identity, key);
        let source = source(&reply, key)
            .cloned()
            .expect("source is signed before refusal");
        corrupt_same_length(&store, digest);
        assert_eq!(
            verdicts(&store, &identity, &[row(&source, text, "original")]),
            vec![pet_store::ApplicationVerdict::Deny],
            "{key} is refused from H's own read"
        );
        proofs.push((key.clone(), source));
    }
    let healthy = source(
        &point(&store, &identity, "event:deep-healthy"),
        "event:deep-healthy",
    )
    .cloned()
    .expect("healthy peer has a proof");
    store.prune().expect("natural retention prune");
    assert!(
        event_row(&root, &denied[69].0).is_none(),
        "the deep event row is pruned"
    );
    assert!(
        event_row(&root, "event:deep-healthy").is_some(),
        "healthy peer is retained"
    );

    for index in [64, 69] {
        let (key, source) = &proofs[index];
        let candidate = json!({
            "sequence": source["sequence"],
            "sourceBranch": source["sourceBranch"],
            "text": denied[index].2,
            "sourceProof": source["sourceProof"],
        });
        let reply = store
            .history_memory_source(&identity, WORKSPACE, PERSONA, key, Some(&candidate))
            .expect("exact point read");
        assert_eq!(
            reply["authority"]["sourceRefusalCheck"]["eventId"].as_str(),
            Some(key.as_str())
        );
        assert_eq!(
            reply["authority"]["sourceRefusalCheck"]["status"],
            "refused"
        );
        for answer in [point(&store, &identity, key), reply] {
            assert!(answer["sources"].as_array().unwrap().is_empty());
            assert_eq!(
                rejected(&answer)
                    .first()
                    .and_then(|entry| entry["eventId"].as_str()),
                Some(key.as_str()),
                "exact point read must name {key} first even when the refusal list page is full"
            );
            assert!(
                rejected(&answer).len() <= 64,
                "wire refusal list remains bounded"
            );
        }
    }
    let healthy_candidate = json!({
        "sequence": healthy["sequence"],
        "sourceBranch": healthy["sourceBranch"],
        "text": "HEALTHY_RETAINED",
        "sourceProof": healthy["sourceProof"],
    });
    let healthy_check = store
        .history_memory_source(
            &identity,
            WORKSPACE,
            PERSONA,
            "event:deep-healthy",
            Some(&healthy_candidate),
        )
        .expect("healthy exact point read");
    assert_eq!(
        healthy_check["authority"]["sourceRefusalCheck"]["status"],
        "clear"
    );
    let invalid_candidate = json!({
        "sequence": healthy["sequence"],
        "sourceBranch": healthy["sourceBranch"],
        "text": "TAMPERED_EXCERPT",
        "sourceProof": healthy["sourceProof"],
    });
    let invalid_check = store
        .history_memory_source(
            &identity,
            WORKSPACE,
            PERSONA,
            "event:deep-healthy",
            Some(&invalid_candidate),
        )
        .expect("malformed proof is an unknown refusal check");
    assert_eq!(
        invalid_check["authority"]["sourceRefusalCheck"]["status"],
        "unknown"
    );
    assert_eq!(
        verdicts(
            &store,
            &identity,
            &[row(&healthy, "HEALTHY_RETAINED", "original")]
        ),
        vec![pet_store::ApplicationVerdict::Allow],
        "a healthy retained peer is not tainted by deep refusal lookup"
    );
    drop(store);
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn a_committed_refusal_survives_a_store_restart() {
    let root = temp_root("restart");
    let store = open(&root, None);
    let identity = identity("turn:a");
    let digest = intent(&store, &identity, "a", "ALPHA_ORIGINAL_WITNESS");
    publish(&store, 1);
    let reply = page(&store, &identity);
    let alpha = source(&reply, "event:a").cloned().expect("signed");
    let row_id = event_row(&root, "event:a").expect("row");
    corrupt_same_length(&store, &digest);
    assert_eq!(
        verdicts(
            &store,
            &identity,
            &[row(&alpha, "ALPHA_ORIGINAL_WITNESS", "original")]
        ),
        vec![ApplicationVerdict::Deny]
    );
    drop(store);

    // A new store (new writer, new reader, lease re-acquired) reads the committed row.
    let reopened = open(&root, None);
    assert_eq!(revoked_rows(&root), vec![row_id]);
    assert_eq!(
        verdicts(
            &reopened,
            &identity,
            &[row(&alpha, "ALPHA_ORIGINAL_WITNESS", "original")]
        ),
        vec![ApplicationVerdict::Deny],
        "a restart must not forget a committed refusal"
    );
    restore(&reopened, &digest, "ALPHA_ORIGINAL_WITNESS");
    assert!(source(&page(&reopened, &identity), "event:a").is_none());
    drop(reopened);
    let _ = std::fs::remove_dir_all(root);
}

// ------------------------------------------- exact-id reads (deep tail)

fn exact_identity(session: &str, branch: &str, turn: &str) -> pet_kernel::Identity {
    pet_kernel::Identity::new(PROFILE, INSTANCE, 1, BACKEND, session, branch).with_turn(turn)
}

#[test]
fn an_exact_id_read_reaches_a_source_outside_the_head_page() {
    let root = temp_root("point-deep");
    let store = open(&root, None);
    let identity = identity("turn:a");
    for index in 0..60 {
        intent(
            &store,
            &identity,
            &format!("s{index:02}"),
            &format!("TEXT_{index:02}"),
        );
    }
    publish(&store, 60);

    let head = store
        .history_memory_sources(
            &identity,
            WORKSPACE,
            PERSONA,
            Some(HistoryPage {
                before: None,
                limit: Some(4),
            }),
        )
        .expect("head page");
    assert!(
        source(&head, "event:s00").is_none(),
        "the oldest source is outside the head page"
    );

    let reply = point(&store, &identity, "event:s00");
    let deep = source(&reply, "event:s00").expect("the exact id is readable without a page walk");
    assert_eq!(deep["sequence"], 1);
    assert_eq!(deep["sourceBranch"], BRANCH);

    let continuation = store
        .history_memory_sources(
            &identity,
            WORKSPACE,
            PERSONA,
            Some(HistoryPage {
                before: Some(2),
                limit: Some(1),
            }),
        )
        .expect("continuation page");
    let peer = source(&continuation, "event:s00").expect("the continuation page holds it");
    assert_eq!(
        deep["userTextRef"], peer["userTextRef"],
        "same original reference"
    );
    assert_eq!(
        deep["sourceProof"], peer["sourceProof"],
        "same signed excerpt"
    );
    drop(store);
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn an_exact_id_read_fails_closed_for_an_unknown_foreign_or_superseded_coordinate() {
    let root = temp_root("point-closed");
    let store = open(&root, None);
    let identity = identity("turn:a");
    intent(&store, &identity, "a", "ALPHA_ORIGINAL_WITNESS");
    publish(&store, 1);

    let unknown = point(&store, &identity, "event:no-such-key");
    assert!(source(&unknown, "event:no-such-key").is_none());
    assert_eq!(
        unknown["authority"]["available"], true,
        "an unknown id is still a scoped snapshot"
    );

    let foreign_session = exact_identity("session:other", BRANCH, "turn:x");
    let foreign = point(&store, &foreign_session, "event:a");
    assert!(
        source(&foreign, "event:a").is_none(),
        "another session never answers"
    );

    let foreign_branch = exact_identity(SESSION, "branch:other", "turn:x");
    let other = point(&store, &foreign_branch, "event:a");
    assert!(
        source(&other, "event:a").is_none(),
        "a sibling branch never answers"
    );

    // A replaced branch answers as superseded, not as an empty healthy history.
    intent(&store, &identity, "b", "BETA_ORIGINAL_WITNESS");
    publish(&store, 2);
    let fork = store
        .record_branch_fork(pet_store::branch::BranchForkRequest::recall(
            &identity,
            "event:fork",
            "branch:child",
            "turn:a",
            "event:b",
        ))
        .expect("fork declaration");
    assert!(fork.declaration_sequence >= 1);
    let superseded = point(&store, &identity, "event:a");
    assert!(source(&superseded, "event:a").is_none());
    assert_eq!(superseded["authority"]["available"], false);
    assert_eq!(superseded["authority"]["superseded"], true);
    drop(store);
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn an_exact_id_read_records_one_refusal_and_never_signs_the_damaged_source_again() {
    let root = temp_root("point-mismatch");
    let store = open(&root, None);
    let identity = identity("turn:a");
    let digest = intent(&store, &identity, "a", "ALPHA_ORIGINAL_WITNESS");
    publish(&store, 1);
    let row_id = event_row(&root, "event:a").expect("row");
    corrupt_same_length(&store, &digest);

    let denied = point(&store, &identity, "event:a");
    assert!(source(&denied, "event:a").is_none());
    assert_eq!(
        rejected(&denied),
        vec![json!({"eventId":"event:a","sequence":1,"branch":BRANCH,
                    "reason":"original-mismatch"})]
    );
    assert_eq!(revoked_rows(&root), vec![row_id]);

    restore(&store, &digest, "ALPHA_ORIGINAL_WITNESS");
    let repaired = point(&store, &identity, "event:a");
    assert!(
        source(&repaired, "event:a").is_none(),
        "repair never revokes a refusal"
    );
    assert_eq!(revoked_rows(&root), vec![row_id], "one source, one refusal");
    drop(store);
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn an_unreadable_exact_source_is_withheld_without_a_refusal() {
    let root = temp_root("point-unavailable");
    let store = open(&root, None);
    let identity = identity("turn:a");
    let digest = intent(&store, &identity, "a", "ALPHA_ORIGINAL_WITNESS");
    publish(&store, 1);
    let path = blob_path(&store, &digest);
    let away = path.with_extension("away");
    std::fs::rename(&path, &away).expect("move bytes aside");

    let withheld = point(&store, &identity, "event:a");
    assert!(source(&withheld, "event:a").is_none());
    assert!(
        rejected(&withheld).is_empty(),
        "a missing file is not byte evidence"
    );
    assert!(revoked_rows(&root).is_empty());

    std::fs::rename(&away, &path).expect("restore bytes");
    let restored = point(&store, &identity, "event:a");
    assert!(source(&restored, "event:a").is_some());
    drop(store);
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn an_exact_id_read_uses_the_lineage_position_on_a_forked_branch() {
    let root = temp_root("point-fork");
    let store = open(&root, None);
    let parent = exact_identity(SESSION, "branch:parent", "turn:parent");
    for index in 1..=3 {
        intent(
            &store,
            &parent,
            &format!("p{index}"),
            &format!("PARENT_{index}"),
        );
    }
    store
        .publish_through(SESSION, "branch:parent", 3)
        .expect("parent publishes");
    store
        .record_branch_fork(pet_store::branch::BranchForkRequest::recall(
            &parent,
            "event:fork",
            "branch:child",
            "turn:parent",
            "event:p3",
        ))
        .expect("fork declaration");
    let child = exact_identity(SESSION, "branch:child", "turn:child");
    intent(&store, &child, "c1", "CHILD_1");
    store
        .publish_through(SESSION, "branch:child", 1)
        .expect("child publishes");

    let inherited = point(&store, &child, "event:p2");
    let p2 = source(&inherited, "event:p2").unwrap_or_else(|| panic!("{inherited}"));
    assert_eq!(
        p2["sequence"], 2,
        "the cut is stated at its lineage position"
    );
    assert_eq!(p2["sourceBranch"], "branch:parent");

    let above_cut = point(&store, &child, "event:p3");
    assert!(
        source(&above_cut, "event:p3").is_none(),
        "a parent record above the fork cut is not in this branch's history"
    );

    let own = point(&store, &child, "event:c1");
    let c1 = source(&own, "event:c1").expect("the child's own source");
    assert_eq!(
        c1["sequence"], 3,
        "child sequence 1 follows the parent's two records"
    );
    assert_eq!(c1["sourceBranch"], "branch:child");
    drop(store);
    let _ = std::fs::remove_dir_all(root);
}
