#![allow(dead_code)]
//! Shared fixtures for the C4 source-refusal test targets.
//!
//! Every helper drives the real SQLite store; a proof is obtained the way a client obtains
//! it — the paged source read — then used as the send-side row it really is.

use std::path::{Path, PathBuf};

use pet_kernel::event::Category;
use pet_kernel::ids::Identity;
use pet_kernel::time::now_epoch_millis;
use pet_store::{
    ApplicationVerdict, HistoryPage, NewEvent, RetentionPolicy, Store, StoreOptions,
    C4_SOURCE_REVOCATION_KIND,
};
use serde_json::{json, Value};

pub(crate) const PROFILE: &str = "profile:c4";
pub(crate) const INSTANCE: &str = "instance:c4";
pub(crate) const BACKEND: &str = "backend:local-harness";
pub(crate) const SESSION: &str = "session:c4-source";
pub(crate) const BRANCH: &str = "branch:main";
pub(crate) const WORKSPACE: &str = "workspace:c4";
pub(crate) const PERSONA: &str = "assistant";

pub(crate) fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-c4-source-{label}-{}-{}",
        std::process::id(),
        now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("temp root");
    root
}

pub(crate) fn open(root: &Path, retention: Option<RetentionPolicy>) -> Store {
    let mut options = StoreOptions::new(root, PROFILE, INSTANCE, 1);
    options.retention = retention;
    Store::open(options).expect("store opens")
}

pub(crate) fn identity(turn: &str) -> Identity {
    Identity::new(PROFILE, INSTANCE, 1, BACKEND, SESSION, BRANCH).with_turn(turn)
}

pub(crate) fn intent(store: &Store, identity: &Identity, name: &str, text: &str) -> String {
    let blob = store.put_blob(text.as_bytes()).expect("blob lands");
    let digest = blob.digest.clone();
    let event = NewEvent::new(
        format!("event:{name}"),
        Category::UserIntent,
        identity,
        json!({
            "submissionId": format!("submission:{name}"),
            "acceptanceReceiptRef": format!("receipt:{name}"),
            "intentKind": "user_message",
            "sourceKind": "ui",
            "payloadDigest": pet_kernel::canonical::payload_digest(&json!({"text": text}))
                .expect("payload digest"),
            "canonicalizationVersion": "g1-cjson-v1",
            "contentRef": blob.clone(),
            "userTextRef": blob,
            "userTextVersion": 1,
            "workspaceId": WORKSPACE,
            "personaId": PERSONA,
        }),
    );
    store.append_events(vec![event]).expect("event appends");
    digest
}

pub(crate) fn publish(store: &Store, through: u64) {
    store
        .publish_through(SESSION, BRANCH, through)
        .expect("events publish");
}

pub(crate) fn page(store: &Store, identity: &Identity) -> Value {
    store
        .history_memory_sources(
            identity,
            WORKSPACE,
            PERSONA,
            Some(HistoryPage {
                before: None,
                limit: None,
            }),
        )
        .expect("paged sources")
}

pub(crate) fn source<'a>(reply: &'a Value, event: &str) -> Option<&'a Value> {
    reply["sources"]
        .as_array()?
        .iter()
        .find(|source| source["eventId"] == event)
}

pub(crate) fn point(store: &Store, identity: &Identity, event: &str) -> Value {
    store
        .history_memory_source(identity, WORKSPACE, PERSONA, event, None)
        .expect("exact source")
}

pub(crate) fn rejected(reply: &Value) -> Vec<Value> {
    reply["authority"]["rejectedSources"]
        .as_array()
        .cloned()
        .expect("a source reply names its refusals")
}

pub(crate) fn row(source: &Value, text: &str, state: &str) -> Value {
    json!({
        "key": source["eventId"].as_str().expect("source key"),
        "text": text,
        "sourceState": state,
        "sourceProof": source["sourceProof"].as_str().expect("source proof"),
    })
}

pub(crate) fn replay(event: &str, text: &str, state: &str, proof: &str) -> Value {
    json!({"key": event, "text": text, "sourceState": state, "sourceProof": proof})
}

pub(crate) fn verdicts(
    store: &Store,
    identity: &Identity,
    rows: &[Value],
) -> Vec<ApplicationVerdict> {
    store
        .c4_application_eligible(identity, WORKSPACE, PERSONA, rows)
        .expect("authority answers")
}

pub(crate) fn raw(root: &Path) -> rusqlite::Connection {
    rusqlite::Connection::open_with_flags(
        pet_store::schema::db_path(root),
        rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY,
    )
    .expect("raw reader")
}

pub(crate) fn revoked_rows(root: &Path) -> Vec<i64> {
    let db = raw(root);
    let mut statement = db
        .prepare(
            "SELECT json_extract(detail,'$.sourceRowId') FROM recovery_audit \
             WHERE kind=?1 ORDER BY audit_id",
        )
        .expect("revocation query");
    statement
        .query_map([C4_SOURCE_REVOCATION_KIND], |row| row.get::<_, i64>(0))
        .expect("revocation rows")
        .collect::<Result<Vec<_>, _>>()
        .expect("revocation values")
}

pub(crate) fn revocation_details(root: &Path) -> Vec<Value> {
    let db = raw(root);
    let mut statement = db
        .prepare("SELECT detail FROM recovery_audit WHERE kind=?1 ORDER BY audit_id")
        .expect("detail query");
    statement
        .query_map([C4_SOURCE_REVOCATION_KIND], |row| row.get::<_, String>(0))
        .expect("detail rows")
        .collect::<Result<Vec<_>, _>>()
        .expect("detail values")
        .into_iter()
        .map(|detail| serde_json::from_str(&detail).expect("detail json"))
        .collect()
}

pub(crate) fn event_row(root: &Path, event: &str) -> Option<i64> {
    raw(root)
        .query_row(
            "SELECT row_id FROM events WHERE event_id=?1",
            [event],
            |row| row.get(0),
        )
        .ok()
}

pub(crate) fn retention_floor(root: &Path) -> i64 {
    raw(root)
        .query_row(
            "SELECT COALESCE(MAX(floor_sequence),0) FROM retention_floors WHERE session_id=?1",
            [SESSION],
            |row| row.get(0),
        )
        .expect("retention floor")
}

pub(crate) fn blob_path(store: &Store, digest: &str) -> PathBuf {
    store.blobs().path_for(digest).expect("digest path")
}

pub(crate) fn corrupt_same_length(store: &Store, digest: &str) {
    let path = blob_path(store, digest);
    let mut bytes = std::fs::read(&path).expect("original bytes");
    bytes[0] ^= 0x01;
    std::fs::write(&path, bytes).expect("same-length damage");
}

pub(crate) fn restore(store: &Store, digest: &str, text: &str) {
    std::fs::write(blob_path(store, digest), text.as_bytes()).expect("restore bytes");
}
