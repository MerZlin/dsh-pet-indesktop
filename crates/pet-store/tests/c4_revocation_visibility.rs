//! The refusal is durable, but it is also *nameable*: every paged authority snapshot
//! reports which sources it permanently refuses, with the identity a client needs to drop
//! its candidate. These tests pin the four boundaries that matter — visibility on every
//! page, silence for a temporary read failure, no refusal from client input, and a name
//! that survives the event row itself being pruned.

#[path = "support/c4_revocation.rs"]
mod c4_revocation_support;
use c4_revocation_support::*;

use pet_store::{HistoryPage, RetentionPolicy};
use serde_json::{json, Value};

fn page_before(
    store: &pet_store::Store,
    identity: &pet_kernel::Identity,
    before: u64,
    limit: usize,
) -> Value {
    store
        .history_memory_sources(
            identity,
            WORKSPACE,
            PERSONA,
            Some(HistoryPage {
                before: Some(before),
                limit: Some(limit),
            }),
        )
        .expect("paged sources")
}

fn rejected(reply: &Value) -> Vec<Value> {
    reply["authority"]["rejectedSources"]
        .as_array()
        .cloned()
        .expect("a paged reply names its refusals")
}

#[test]
fn a_refused_source_is_named_by_every_page_and_never_signed() {
    let root = temp_root("visible");
    let store = open(&root, None);
    let identity = identity("turn:a");
    let alpha_digest = intent(&store, &identity, "a", "ALPHA_ORIGINAL_WITNESS");
    intent(&store, &identity, "b", "BETA_ORIGINAL_WITNESS");
    publish(&store, 2);
    let before = page(&store, &identity);
    assert!(
        source(&before, "event:a").is_some(),
        "intact sources are signed"
    );
    assert!(rejected(&before).is_empty(), "nothing refused yet");

    corrupt_same_length(&store, &alpha_digest);
    let full = page(&store, &identity);
    assert!(
        source(&full, "event:a").is_none(),
        "the damaged source is not signed"
    );
    assert!(
        source(&full, "event:b").is_some(),
        "the healthy peer is signed"
    );
    assert_eq!(
        rejected(&full),
        vec![json!({
            "eventId": "event:a",
            "sequence": 1,
            "branch": BRANCH,
            "reason": "original-mismatch",
        })],
        "the refusal names the source without text, digest or proof"
    );
    let named = rejected(&full);
    let entry = named[0].as_object().expect("entry object");
    let mut keys: Vec<&str> = entry.keys().map(String::as_str).collect();
    keys.sort_unstable();
    assert_eq!(keys, vec!["branch", "eventId", "reason", "sequence"]);

    // The head page never examines the old row, and still names it: a client learns about
    // the refusal from whichever page it happens to read.
    let head = page_before(&store, &identity, 3, 1);
    assert_eq!(head["sources"].as_array().expect("sources").len(), 1);
    assert!(source(&head, "event:b").is_some());
    assert_eq!(rejected(&head), rejected(&full));

    // A continuation page that starts at the refused row names it too, and signs nothing.
    let continuation = page_before(&store, &identity, 1, 1);
    assert!(continuation["sources"]
        .as_array()
        .expect("sources")
        .is_empty());
    assert_eq!(rejected(&continuation), rejected(&full));
    drop(store);
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn an_unavailable_source_is_withheld_but_never_named_as_refused() {
    let root = temp_root("unavailable");
    let store = open(&root, None);
    let identity = identity("turn:a");
    let alpha_digest = intent(&store, &identity, "a", "ALPHA_ORIGINAL_WITNESS");
    publish(&store, 1);
    assert!(source(&page(&store, &identity), "event:a").is_some());

    let path = blob_path(&store, &alpha_digest);
    let away = path.with_extension("away");
    std::fs::rename(&path, &away).expect("move bytes aside");
    let withheld = page(&store, &identity);
    assert!(
        source(&withheld, "event:a").is_none(),
        "unreadable is not usable"
    );
    assert!(
        rejected(&withheld).is_empty(),
        "a missing file is not a collision"
    );

    std::fs::rename(&away, &path).expect("restore bytes");
    let restored = page(&store, &identity);
    assert!(
        source(&restored, "event:a").is_some(),
        "the same source answers again"
    );
    assert!(rejected(&restored).is_empty());
    drop(store);
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn client_input_never_becomes_a_refusal() {
    let root = temp_root("forged");
    let store = open(&root, None);
    let identity = identity("turn:a");
    let alpha_digest = intent(&store, &identity, "a", "ALPHA_ORIGINAL_WITNESS");
    intent(&store, &identity, "b", "BETA_ORIGINAL_WITNESS");
    publish(&store, 2);
    let reply = page(&store, &identity);
    let alpha = source(&reply, "event:a").cloned().expect("alpha");
    let beta = source(&reply, "event:b").cloned().expect("beta");
    let alpha_proof = alpha["sourceProof"]
        .as_str()
        .expect("alpha proof")
        .to_owned();
    let beta_proof = beta["sourceProof"].as_str().expect("beta proof").to_owned();

    let forged = [
        // A real proof of another source.
        replay("event:a", "ALPHA_ORIGINAL_WITNESS", "original", &beta_proof),
        // A proof that names the row but not the text.
        replay("event:a", "TAMPERED_TEXT", "original", &alpha_proof),
        // A real original proof claimed to be retained.
        replay(
            "event:a",
            "ALPHA_ORIGINAL_WITNESS",
            "past-retention",
            &alpha_proof,
        ),
        // A fabricated proof.
        replay(
            "event:a",
            "ALPHA_ORIGINAL_WITNESS",
            "original",
            "v1:not-a-proof",
        ),
    ];
    for row in &forged {
        assert_eq!(
            verdicts(&store, &identity, std::slice::from_ref(row)),
            vec![pet_store::ApplicationVerdict::Deny],
            "{row}"
        );
    }
    assert!(revoked_rows(&root).is_empty(), "no input created a refusal");
    assert!(rejected(&page(&store, &identity)).is_empty());
    assert!(
        source(&page(&store, &identity), "event:a").is_some(),
        "the real source still works"
    );

    // Only H's own bounded read of the registered bytes creates the record.
    corrupt_same_length(&store, &alpha_digest);
    assert_eq!(
        verdicts(
            &store,
            &identity,
            &[row(&alpha, "ALPHA_ORIGINAL_WITNESS", "original")]
        ),
        vec![pet_store::ApplicationVerdict::Deny]
    );
    assert_eq!(
        revoked_rows(&root),
        vec![event_row(&root, "event:a").expect("row")]
    );
    assert_eq!(rejected(&page(&store, &identity)).len(), 1);
    drop(store);
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn a_refusal_can_still_be_named_after_retention_pruned_the_event_row() {
    let root = temp_root("named-after-prune");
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
    let alpha_proof = alpha["sourceProof"].as_str().expect("proof").to_owned();

    corrupt_same_length(&store, &alpha_digest);
    assert_eq!(
        verdicts(
            &store,
            &identity,
            &[row(&alpha, "REFUSED_SOURCE", "original")]
        ),
        vec![pet_store::ApplicationVerdict::Deny]
    );
    store.prune().expect("prune");
    assert!(
        event_row(&root, "event:a").is_none(),
        "the event row is gone"
    );

    let after = page(&store, &identity);
    assert_eq!(
        rejected(&after),
        vec![json!({
            "eventId": "event:a",
            "sequence": 1,
            "branch": BRANCH,
            "reason": "original-mismatch",
        })],
        "the record itself still names the pruned source"
    );
    assert!(source(&after, "event:a").is_none());
    assert!(
        source(&after, "event:c").is_some(),
        "the healthy original is still signed"
    );
    assert_eq!(
        verdicts(
            &store,
            &identity,
            &[replay(
                "event:a",
                "REFUSED_SOURCE",
                "past-retention",
                &alpha_proof
            )]
        ),
        vec![pet_store::ApplicationVerdict::Deny],
        "and the pruned source is still refused at send"
    );
    drop(store);
    let _ = std::fs::remove_dir_all(root);
}
