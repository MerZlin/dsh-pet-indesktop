//! `pet-harness import`: verification, transactionality, idempotency and the
//! honest treatment of `blocked` intents.
//!
//! The fixtures here are built in Rust because these tests are about the
//! importer's own rules. The bundle format itself is exercised end to end against
//! a real bundle from `pet/assistant/harness_migration.py` by the cross-language
//! run recorded in `evidence/g2/r2-import-report.md`.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

use serde_json::{json, Value};

use pet_harness::import::{self, ImportOptions};
use pet_kernel::canonical::{is_digest, sha256_digest};
use pet_kernel::Identity;
use pet_store::{Store, StoreOptions};

const PROFILE: &str = "profile:r2-import";
const BRANCH: &str = "branch:main";
const SESSION: &str = "session:legacy-1";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-import-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("root");
    root
}

struct Fixture {
    bundle: PathBuf,
    store_root: PathBuf,
}

impl Fixture {
    fn new(label: &str) -> Fixture {
        let root = temp_root(label);
        Fixture {
            bundle: root.join("bundle"),
            store_root: root.join("store"),
        }
    }

    fn open_store(&self) -> Store {
        Store::open(StoreOptions::new(
            &self.store_root,
            PROFILE,
            "instance:import",
            1,
        ))
        .expect("store opens")
    }

    fn instance(&self, store: &Store) -> Identity {
        Identity::new(
            PROFILE,
            "instance:import",
            store.instance_epoch(),
            "backend:local-harness",
            SESSION,
            BRANCH,
        )
    }

    fn import(
        &self,
        store: &Store,
        options: ImportOptions,
    ) -> Result<import::ImportReport, import::ImportError> {
        let instance = self.instance(store);
        import::import_bundle(store, &instance, &self.bundle, options)
    }
}

/// A tiny bundle writer: blobs, records, manifest with the same digest rules the
/// Python migrator uses (record digest over the record minus `digest`, bundle id
/// over `treeDigest` + sorted record digests).
struct BundleBuilder {
    root: PathBuf,
    profile: String,
    blobs: BTreeMap<String, Vec<u8>>,
    records: Vec<Value>,
}

impl BundleBuilder {
    fn new(root: PathBuf) -> BundleBuilder {
        BundleBuilder {
            root,
            profile: PROFILE.to_string(),
            blobs: BTreeMap::new(),
            records: Vec::new(),
        }
    }

    fn blob(&mut self, bytes: &[u8]) -> Value {
        let digest = sha256_digest(bytes);
        let hex = digest[7..].to_string();
        self.blobs.insert(hex.clone(), bytes.to_vec());
        json!({
            "blobId": format!("blob:{digest}"),
            "digest": digest,
            "totalBytes": bytes.len(),
            "durability": "fsynced",
        })
    }

    fn record(&mut self, mut record: Value) {
        let body = record.as_object().expect("record object").clone();
        let text = serde_json::to_string(&Value::Object(body)).expect("canonical body");
        let digest = sha256_digest(text.as_bytes());
        record["digest"] = json!(digest);
        self.records.push(record);
    }

    fn write(self) -> PathBuf {
        let root = self.root;
        let blob_dir = root.join("blobs").join("sha256");
        std::fs::create_dir_all(&blob_dir).expect("blob dir");
        let mut items: Vec<Value> = Vec::new();
        let mut total_bytes = 0u64;
        for (hex, bytes) in &self.blobs {
            std::fs::write(blob_dir.join(hex), bytes).expect("blob");
            total_bytes += bytes.len() as u64;
            items.push(json!({"hex": hex, "bytes": bytes.len()}));
        }
        let mut lines = String::new();
        for record in &self.records {
            lines.push_str(&serde_json::to_string(record).expect("record"));
            lines.push('\n');
        }
        let records_bytes = lines.into_bytes();
        std::fs::write(root.join("records.ndjson"), &records_bytes).expect("records");
        let rejects_bytes = b"".to_vec();
        std::fs::write(root.join("rejects.ndjson"), &rejects_bytes).expect("rejects");
        let tree_digest = sha256_digest(b"test-source-tree");
        let mut digests: Vec<String> = self
            .records
            .iter()
            .filter_map(|record| record.get("digest").and_then(|value| value.as_str()))
            .map(str::to_string)
            .collect();
        digests.sort();
        let mut material = tree_digest.clone();
        for digest in &digests {
            material.push('\n');
            material.push_str(digest);
        }
        let bundle_id = sha256_digest(material.as_bytes());
        let manifest = json!({
            "format": import::BUNDLE_FORMAT,
            "formatVersion": import::BUNDLE_VERSION,
            "mappingVersion": import::MAPPING_VERSION,
            "bundleId": bundle_id,
            "generatedAt": null,
            "identity": {
                "profileId": self.profile,
                "backendId": "backend:local-harness",
                "branchId": BRANCH,
                "instanceId": "minted_by_importer",
                "instanceEpoch": "minted_by_importer",
            },
            "source": {"name": "assistant", "files": 3, "bytes": 12, "treeDigest": tree_digest},
            "files": {
                "records.ndjson": {"bytes": records_bytes.len(), "digest": sha256_digest(&records_bytes)},
                "rejects.ndjson": {"bytes": rejects_bytes.len(), "digest": sha256_digest(&rejects_bytes)},
            },
            "blobs": {"dir": "blobs/sha256", "count": items.len(), "bytes": total_bytes, "items": items},
            "counts": {"records": self.records.len()},
        });
        std::fs::write(
            root.join("manifest.json"),
            serde_json::to_string_pretty(&manifest).expect("manifest"),
        )
        .expect("manifest");
        root
    }
}

fn record_identity(session: &str) -> Value {
    json!({
        "profileId": PROFILE,
        "backendId": "backend:local-harness",
        "sessionId": session,
        "branchId": BRANCH,
    })
}

fn wire_mint(category: &str, payload: Value) -> Value {
    json!({
        "category": category,
        "status": "mint",
        "payloadDraft": payload,
        "mint": ["eventId", "sequence", "watermark", "identity.instanceId", "identity.instanceEpoch"],
        "missing": [],
    })
}

fn wire_blocked(category: &str, payload: Value, missing: &[&str], reason: &str) -> Value {
    json!({
        "category": category,
        "status": "blocked",
        "payloadDraft": payload,
        "mint": ["eventId", "sequence", "watermark", "identity.instanceId", "identity.instanceEpoch"],
        "missing": missing,
        "reason": reason,
    })
}

/// A bundle shaped like the real one: one session record, one message record with
/// a blocked intent plus a minted delivery, one journal turn with a minted tool
/// result and a cancelled terminal.
fn sample_bundle(fixture: &Fixture) {
    let mut builder = BundleBuilder::new(fixture.bundle.clone());
    let content_ref = builder.blob(b"legacy answer");
    builder.record(json!({
        "kind": "session",
        "recordId": "legacy-session:legacy-1",
        "identity": record_identity(SESSION),
        "createdAt": "2026-11-10T05:55:02.241698Z",
        "source": {"file": "legacy-1.json", "digest": sha256_digest(b"{}")},
        "wire": [],
        "unmapped": [{"reason": "harness_has_no_session_metadata_event"}],
    }));
    builder.record(json!({
        "kind": "message",
        "recordId": "legacy-message:legacy-1:0",
        "identity": record_identity(SESSION),
        "createdAt": "2026-11-10T05:55:02.241721Z",
        "role": "user",
        "source": {"file": "legacy-1.json", "digest": sha256_digest(b"{}")},
        "wire": [wire_blocked(
            "user_intent",
            json!({"submissionId": "submission:legacy-x", "canonicalizationVersion": "g1-cjson-v1"}),
            &["payload.acceptanceReceiptRef"],
            "legacy_message_was_never_accepted_by_harness",
        )],
    }));
    builder.record(json!({
        "kind": "message",
        "recordId": "legacy-message:legacy-1:1",
        "identity": record_identity(SESSION),
        "createdAt": "2026-11-10T05:55:03.000000Z",
        "role": "assistant",
        "source": {"file": "legacy-1.json", "digest": sha256_digest(b"{}")},
        "wire": [
            wire_blocked(
                "model_message",
                json!({"requestId": "request:legacy-1", "providerId": "deepseek", "blocks": [{"kind": "text", "text": ""}]}),
                &["payload.modelId"],
                "legacy_session_records_no_model_id",
            ),
            wire_mint("delivery", json!({
                "deliveryId": "delivery:legacy-1",
                "contentRef": content_ref,
                "contentDigest": content_ref["digest"],
                "partial": true,
            })),
        ],
    }));
    builder.record(json!({
        "kind": "journal_turn",
        "recordId": "legacy-journal:legacy-1:turn-1",
        "identity": record_identity(SESSION),
        "createdAt": "2026-11-10T05:55:04.000000Z",
        "source": {"file": "journal/legacy-1/turn-1.json", "digest": sha256_digest(b"{}")},
        "wire": [
            wire_blocked(
                "tool_call",
                json!({"operationId": "operation:legacy-1", "toolName": "fs_write"}),
                &["payload.argumentsDigest", "payload.effectClass", "payload.toolImplementationVersion"],
                "legacy_journal_records_no_arguments",
            ),
            wire_mint("tool_result", json!({
                "operationId": "operation:legacy-1",
                "outcome": "succeeded",
                "pairState": "unpaired_synthetic",
            })),
            wire_mint("turn_terminal", json!({
                "turnId": "turn:legacy-1",
                "terminalState": "cancelled",
                "reasonCodes": [{"code": "legacy_turn_terminal_code_missing"}],
                "finalizationAttempts": 0,
            })),
        ],
    }));
    builder.write();
}

#[test]
fn import_writes_history_ledger_and_source_map_in_one_go() {
    let fixture = Fixture::new("happy");
    sample_bundle(&fixture);
    let store = fixture.open_store();
    let report = fixture
        .import(&store, ImportOptions::default())
        .expect("import succeeds");

    assert!(is_digest(&report.bundle_id), "{}", report.bundle_id);
    assert!(!report.already_imported);
    assert_eq!(report.records_seen, 4);
    assert_eq!(report.records_imported, 2, "message + journal_turn");
    assert_eq!(
        report.records_blocked, 1,
        "the user_intent-only message record"
    );
    assert_eq!(report.records_not_representable, 1, "the session record");
    assert_eq!(report.wires_mint, 3);
    assert_eq!(report.wires_blocked, 3);
    assert_eq!(report.events_written, 3);
    assert_eq!(report.blobs_verified, 1);
    assert_eq!(report.blobs_landed, 1);
    assert_eq!(report.model_calls, 0);
    assert_eq!(report.tool_reruns, 0);

    // Blocked intents never became events.
    let events = store.read_all_events(SESSION, BRANCH).expect("events");
    assert_eq!(events.len(), 3);
    let categories: Vec<pet_kernel::Category> = events.iter().map(|event| event.category).collect();
    assert_eq!(
        categories,
        vec![
            pet_kernel::Category::Delivery,
            pet_kernel::Category::ToolResult,
            pet_kernel::Category::TurnTerminal,
        ]
    );
    assert_eq!(
        events
            .iter()
            .map(|event| event.sequence)
            .collect::<Vec<_>>(),
        vec![1, 2, 3],
        "sequences are assigned by the store, from 1"
    );
    for event in &events {
        assert_eq!(event.watermark.stage, pet_kernel::Stage::Published);
        assert_eq!(event.identity.profile_id, PROFILE);
        assert!(is_digest(&event.event_id) || event.event_id.starts_with("event:import-"));
        assert_eq!(event.identity.session_id, SESSION);
    }

    // The ledger keeps every record, including the ones that produced nothing.
    let ledger = store.imported_records(&report.bundle_id).expect("ledger");
    assert_eq!(ledger.len(), 4);
    let dispositions: Vec<&str> = ledger.iter().map(|row| row.disposition.as_str()).collect();
    assert!(dispositions.contains(&"imported"));
    assert!(dispositions.contains(&"blocked"));
    assert!(dispositions.contains(&"not_representable"));

    // Provenance: record id + wire index -> event id, sequence and source file.
    let map = store.imported_event_map(&report.bundle_id).expect("map");
    assert_eq!(map.len(), 3);
    for row in &map {
        let event = store
            .event_by_id(&row.event_id)
            .expect("lookup")
            .expect("event exists");
        assert_eq!(event.sequence, row.sequence);
        assert!(row.record_id.starts_with("legacy-"));
        assert!(row.source_file.is_some());
    }
    let bundle_row = store
        .imported_bundle(&report.bundle_id)
        .expect("bundle row")
        .expect("row exists");
    assert_eq!(bundle_row.events_written, 3);
    assert_eq!(bundle_row.mapping_version, import::MAPPING_VERSION);
}

#[test]
fn reimporting_the_same_bundle_writes_nothing_and_consumes_no_sequence() {
    let fixture = Fixture::new("idempotent");
    sample_bundle(&fixture);
    let store = fixture.open_store();
    let first = fixture
        .import(&store, ImportOptions::default())
        .expect("first import");
    let events_after_first = store
        .read_all_events(SESSION, BRANCH)
        .expect("events")
        .len();

    let second = fixture
        .import(&store, ImportOptions::default())
        .expect("second import");
    assert!(second.already_imported);
    assert_eq!(second.events_written, 0);
    assert!(second.sequences.is_empty());
    assert_eq!(
        store
            .read_all_events(SESSION, BRANCH)
            .expect("events")
            .len(),
        events_after_first
    );
    assert_eq!(
        second.bundle_id, first.bundle_id,
        "the same bytes must map to the same bundle id"
    );
}

#[test]
fn a_tampered_record_aborts_without_writing_anything() {
    let fixture = Fixture::new("tamper");
    sample_bundle(&fixture);
    let records_path = fixture.bundle.join("records.ndjson");
    let text = std::fs::read_to_string(&records_path).expect("records");
    let tampered = text.replacen(
        "\"turnId\":\"turn:legacy-1\"",
        "\"turnId\":\"turn:legacy-2\"",
        1,
    );
    assert_ne!(text, tampered);
    std::fs::write(&records_path, &tampered).expect("tamper");
    // Even if the attacker also fixes the file digest, the record digest and the
    // bundle id catch it.
    fix_manifest_file_digest(&fixture.bundle, "records.ndjson", tampered.as_bytes());

    let store = fixture.open_store();
    let error = fixture
        .import(&store, ImportOptions::default())
        .expect_err("tampering must be refused");
    assert!(
        error.code == "record_digest_mismatch" || error.code == "bundle_id_mismatch",
        "unexpected code {}: {}",
        error.code,
        error.message
    );
    assert!(
        store
            .read_all_events(SESSION, BRANCH)
            .expect("events")
            .is_empty(),
        "a refused import must not leave events behind"
    );
}

/// Rewrites a written bundle's manifest. The importer hashes the manifest bytes itself,
/// so an edit here is exactly the shape of "a bundle this build was not written for".
fn edit_manifest(bundle: &Path, edit: impl FnOnce(&mut Value)) {
    let path = bundle.join("manifest.json");
    let mut manifest: Value =
        serde_json::from_str(&std::fs::read_to_string(&path).expect("manifest")).expect("json");
    edit(&mut manifest);
    std::fs::write(
        &path,
        serde_json::to_string_pretty(&manifest).expect("manifest"),
    )
    .expect("write manifest");
}

fn fix_manifest_file_digest(bundle: &Path, name: &str, bytes: &[u8]) {
    let digest = sha256_digest(bytes);
    let length = bytes.len();
    edit_manifest(bundle, move |manifest| {
        manifest["files"][name] = json!({"bytes": length, "digest": digest});
    });
}

#[test]
fn a_missing_blob_aborts_the_import() {
    let fixture = Fixture::new("missing-blob");
    sample_bundle(&fixture);
    let blob_dir = fixture.bundle.join("blobs").join("sha256");
    for entry in std::fs::read_dir(&blob_dir).expect("blob dir") {
        std::fs::remove_file(entry.expect("entry").path()).expect("remove blob");
    }
    let store = fixture.open_store();
    let error = fixture
        .import(&store, ImportOptions::default())
        .expect_err("a missing blob must be refused");
    assert_eq!(error.code, "blob_missing");
    assert!(store
        .read_all_events(SESSION, BRANCH)
        .expect("events")
        .is_empty());
}

#[test]
fn a_completed_terminal_without_verification_is_refused() {
    let fixture = Fixture::new("completed");
    let mut builder = BundleBuilder::new(fixture.bundle.clone());
    builder.record(json!({
        "kind": "journal_turn",
        "recordId": "legacy-journal:legacy-1:turn-9",
        "identity": record_identity(SESSION),
        "createdAt": "2026-11-10T05:55:04.000000Z",
        "source": {"file": "journal/legacy-1/turn-9.json", "digest": sha256_digest(b"{}")},
        "wire": [wire_mint("turn_terminal", json!({
            "turnId": "turn:legacy-9",
            "terminalState": "completed",
            "reasonCodes": [{"code": "completed_verified"}],
            "finalizationAttempts": 0,
        }))],
    }));
    builder.write();

    let store = fixture.open_store();
    let error = fixture
        .import(&store, ImportOptions::default())
        .expect_err("a legacy completed turn has no verification");
    assert!(
        error.code == "completed_without_verification" || error.code == "event_schema_invalid",
        "unexpected code {}: {}",
        error.code,
        error.message
    );
    assert!(store
        .read_all_events(SESSION, BRANCH)
        .expect("events")
        .is_empty());
}

#[test]
fn an_imported_bundle_may_not_carry_verification_evidence() {
    let fixture = Fixture::new("verification");
    let mut builder = BundleBuilder::new(fixture.bundle.clone());
    builder.record(json!({
        "kind": "journal_turn",
        "recordId": "legacy-journal:legacy-1:turn-8",
        "identity": record_identity(SESSION),
        "source": {"file": "journal/legacy-1/turn-8.json", "digest": sha256_digest(b"{}")},
        "wire": [wire_mint("verification_evidence", json!({
            "verificationId": "verification:legacy",
            "verificationResultRef": "blob:sha256:00",
            "verificationResultDigest": sha256_digest(b"x"),
            "verdict": "verified",
            "verifierIndependence": "separate_process",
        }))],
    }));
    builder.write();
    let store = fixture.open_store();
    let error = fixture
        .import(&store, ImportOptions::default())
        .expect_err("verification evidence cannot come from a bundle");
    assert_eq!(error.code, "verification_evidence_refused");
    assert!(store
        .read_all_events(SESSION, BRANCH)
        .expect("events")
        .is_empty());
}

#[test]
fn a_bundle_for_another_profile_is_refused() {
    let fixture = Fixture::new("profile");
    let mut builder = BundleBuilder::new(fixture.bundle.clone());
    builder.profile = "profile:someone-else".to_string();
    builder.record(json!({
        "kind": "message",
        "recordId": "legacy-message:legacy-1:0",
        "identity": json!({
            "profileId": "profile:someone-else",
            "backendId": "backend:local-harness",
            "sessionId": SESSION,
            "branchId": BRANCH,
        }),
        "source": {"file": "legacy-1.json", "digest": sha256_digest(b"{}")},
        "wire": [wire_mint("tool_result", json!({
            "operationId": "operation:legacy-1",
            "outcome": "succeeded",
            "pairState": "unpaired_synthetic",
        }))],
    }));
    builder.write();
    let store = fixture.open_store();
    let error = fixture
        .import(&store, ImportOptions::default())
        .expect_err("a foreign profile must be refused");
    assert_eq!(error.code, "profile_mismatch");
}

#[test]
fn a_dry_run_verifies_everything_and_writes_nothing() {
    let fixture = Fixture::new("dry-run");
    sample_bundle(&fixture);
    let store = fixture.open_store();
    let report = fixture
        .import(&store, ImportOptions { dry_run: true })
        .expect("dry run");
    assert!(report.dry_run);
    assert_eq!(report.events_written, 3, "the plan still counts events");
    assert_eq!(report.blobs_landed, 0);
    assert_eq!(report.sequences, Vec::new());
    assert!(store
        .read_all_events(SESSION, BRANCH)
        .expect("events")
        .is_empty());
    assert!(store
        .imported_bundle(&report.bundle_id)
        .expect("bundle row")
        .is_none());
}

#[test]
fn the_cli_import_reports_and_the_lease_keeps_second_writers_out() {
    let fixture = Fixture::new("cli");
    sample_bundle(&fixture);
    let store = fixture.open_store();
    let binary = env!("CARGO_BIN_EXE_pet-harness");
    // While this process holds the store, a second `import` must fail on the lease
    // rather than write a second copy of the history.
    let blocked = std::process::Command::new(binary)
        .arg("import")
        .arg("--root")
        .arg(&fixture.store_root)
        .arg("--profile")
        .arg(PROFILE)
        .arg("--bundle")
        .arg(&fixture.bundle)
        .output()
        .expect("run import");
    assert_eq!(blocked.status.code(), Some(3), "lease conflict exit code");
    let text = String::from_utf8_lossy(&blocked.stdout);
    assert!(text.contains("lease_held"), "{text}");
    drop(store);

    let allowed = std::process::Command::new(binary)
        .arg("import")
        .arg("--root")
        .arg(&fixture.store_root)
        .arg("--profile")
        .arg(PROFILE)
        .arg("--bundle")
        .arg(&fixture.bundle)
        .output()
        .expect("run import");
    assert_eq!(
        allowed.status.code(),
        Some(0),
        "{}",
        String::from_utf8_lossy(&allowed.stdout)
    );
    let parsed: Value =
        serde_json::from_slice(&allowed.stdout).expect("import prints a JSON report");
    assert_eq!(parsed["ok"], true);
    assert_eq!(parsed["report"]["eventsWritten"], 3);
    assert_eq!(parsed["report"]["modelCalls"], 0);
    assert_eq!(parsed["report"]["toolReruns"], 0);
}

// ---------------------------------------------------------------------------
// The import-bundle contract boundary
//
// `contracts/import-bundle.schema.json` — declared in
// `crates/pet-types/src/contracts/import_bundle.rs`, generated by `xtask generate` and
// compiled into this binary — is checked before a single manifest member is read.
// What it cannot express (which format and version this build reads) is checked right
// after it. Every case below asserts the refusal code *and* that nothing was written.
// ---------------------------------------------------------------------------

fn refused_after_manifest_edit(label: &str, edit: impl FnOnce(&mut Value), code: &str) {
    let fixture = Fixture::new(label);
    sample_bundle(&fixture);
    edit_manifest(&fixture.bundle, edit);
    let store = fixture.open_store();
    let error = fixture
        .import(&store, ImportOptions::default())
        .expect_err("a bundle outside its contract must be refused");
    assert_eq!(error.code, code, "{}", error.message);
    assert!(
        store
            .read_all_events(SESSION, BRANCH)
            .expect("events")
            .is_empty(),
        "a refused import must not leave events behind"
    );
}

#[test]
fn a_manifest_member_the_contract_does_not_describe_is_refused() {
    refused_after_manifest_edit(
        "unknown-manifest-member",
        |manifest| manifest["futureMember"] = json!({"addedBy": "a newer migrator"}),
        "manifest_schema_invalid",
    );
}

#[test]
fn an_unknown_member_on_the_identity_object_is_refused() {
    refused_after_manifest_edit(
        "unknown-identity-member",
        |manifest| manifest["identity"]["futureInstanceToken"] = json!("abc"),
        "manifest_schema_invalid",
    );
}

#[test]
fn a_manifest_with_a_digest_in_an_unaccepted_spelling_is_refused() {
    refused_after_manifest_edit(
        "malformed-digest",
        |manifest| manifest["bundleId"] = json!(format!("sha256:{}", "Z".repeat(64))),
        "manifest_schema_invalid",
    );
}

#[test]
fn a_bundle_from_a_newer_format_version_is_refused() {
    refused_after_manifest_edit(
        "newer-version",
        |manifest| manifest["formatVersion"] = json!(import::BUNDLE_VERSION + 1),
        "manifest_version",
    );
}

#[test]
fn a_manifest_that_names_a_foreign_format_is_refused() {
    refused_after_manifest_edit(
        "foreign-format",
        |manifest| manifest["format"] = json!("dsh-legacy-assistant-migration-bundle-next"),
        "manifest_format",
    );
}

#[test]
fn a_bundle_without_a_manifest_is_refused() {
    let fixture = Fixture::new("no-manifest");
    sample_bundle(&fixture);
    std::fs::remove_file(fixture.bundle.join("manifest.json")).expect("remove manifest");
    let store = fixture.open_store();
    let error = fixture
        .import(&store, ImportOptions::default())
        .expect_err("a bundle without a manifest was never completed");
    assert_eq!(error.code, "manifest_missing");
    assert!(store
        .read_all_events(SESSION, BRANCH)
        .expect("events")
        .is_empty());
}

#[test]
fn a_truncated_records_file_is_refused() {
    let fixture = Fixture::new("truncated-records");
    sample_bundle(&fixture);
    let path = fixture.bundle.join("records.ndjson");
    let bytes = std::fs::read(&path).expect("records");
    std::fs::write(&path, &bytes[..bytes.len() / 2]).expect("truncate");
    let store = fixture.open_store();
    let error = fixture
        .import(&store, ImportOptions::default())
        .expect_err("a half-written records file must be refused");
    assert!(
        error.code == "records_size_mismatch" || error.code == "records_digest_mismatch",
        "unexpected code {}: {}",
        error.code,
        error.message
    );
    assert!(store
        .read_all_events(SESSION, BRANCH)
        .expect("events")
        .is_empty());
}
