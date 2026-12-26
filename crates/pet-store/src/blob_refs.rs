//! The one place that answers "does this store still name a digest?".
//!
//! Blob collection may only delete bytes nothing durable refers to, so the liveness
//! predicate has to cover every persisted reference type:
//!
//! * `events.envelope` payloads (a [`pet_kernel::BlobRef`]-shaped object),
//! * `rewind_operations.document` entries,
//! * pending steering rows (`pending_steering.content_ref`, only while `pending`),
//! * live goal documents in `harness_goal` — the pinned rubric (`rubricRef`/`rubricSha`),
//!   recorded evidence (`evidence[].evidenceRef`), and the last independent review's
//!   evidence (`lastReview.evidenceRef`). `harness_goal_events` is revision history: it is
//!   not a live reference, which is what lets a replaced rubric be collected,
//! * settled `evaluator_bindings.evidence_ref` rows,
//! * `turn_review` audit rows (`reviewRef`/`reviewDigest`), which are how a restarted
//!   process finds the review evidence blob,
//! * blob documents named by those goal/binding/audit references, to a bounded depth: an
//!   evaluator evidence record names the child's evidence blob by `evaluatorEvidenceRef`,
//!   and a goal evidence result blob names the binding's evidence record the same way.
//!
//! `blob.read` visibility is deliberately narrower than collection liveness: the read
//! gate (`read_referenced_blob`) only checks the log-side references above. A goal
//! document is not opened to `blob.read` merely because retention must keep its bytes.
//!
//! Existing document projections are queried directly (`harness_goal.document`,
//! `evaluator_bindings`, `recovery_audit.detail`); no second reference table is
//! maintained, so a reference cannot drift away from the row that states it. The caller
//! runs the whole probe in one read transaction so every source is one snapshot.
//!
//! The nested scan is **fail-closed**: once a live reference names a parent blob, that
//! parent must be readable and inspectable. A missing or corrupt parent, a metadata or
//! read failure, an oversized document, an unparseable expected-JSON evidence document,
//! an exceeded document/depth bound, or an unexpandable reference at the depth boundary
//! is an error, never "not referenced" — the caller only deletes on a proven negative.
//! Free-form rubric text and the child's free-text evidence are safe to skip when they
//! are not JSON; expected JSON evidence records are not.

use std::collections::{BTreeMap, HashMap, VecDeque};

use pet_kernel::canonical::is_digest;
use rusqlite::Connection;
use serde_json::Value;

use crate::error::{classify_sqlite, StoreError};
use crate::BlobStore;

/// The audit kind a completed independent turn review is filed under.
const REVIEW_AUDIT_KIND: &str = "turn_review";

/// What kind of content a reference names, which decides whether a non-JSON content
/// failure is safe to skip or must fail closed.
///
/// Variant order is the merge order: when one digest is named in more than one way,
/// the strictest kind wins (`Evidence > MaybeEvidence > Text`).
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
enum BlobRefKind {
    /// Free-form text (`rubricRef`/`rubricSha` and nested rubric fields). Non-JSON
    /// bytes are expected and safe to skip; if valid JSON they are still scanned.
    Text,
    /// A field that may name either a JSON evidence document or free text
    /// (`evaluatorEvidenceRef`, `childResultRef`): JSON is scanned, plain text is safe.
    MaybeEvidence,
    /// An expected JSON evidence document (goal evidence/review refs, evaluator
    /// binding evidence, `turn_review` audit records). Unparseable bytes are an error.
    Evidence,
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct BlobRefEntry {
    digest: String,
    kind: BlobRefKind,
}

fn goal_field_kind(key: &str) -> Option<BlobRefKind> {
    match key {
        "rubricRef" | "rubricSha" | "rubric_ref" | "rubric_sha" => Some(BlobRefKind::Text),
        "evidenceRef" | "evidence_ref" => Some(BlobRefKind::Evidence),
        _ => None,
    }
}

fn review_field_kind(key: &str) -> Option<BlobRefKind> {
    matches!(
        key,
        "reviewRef" | "reviewDigest" | "review_ref" | "review_digest"
    )
    .then_some(BlobRefKind::Evidence)
}

fn nested_field_kind(key: &str) -> Option<BlobRefKind> {
    if let Some(kind) = goal_field_kind(key) {
        return Some(kind);
    }
    if let Some(kind) = review_field_kind(key) {
        return Some(kind);
    }
    matches!(
        key,
        "evaluatorEvidenceRef" | "childResultRef" | "evaluator_evidence_ref" | "child_result_ref"
    )
    .then_some(BlobRefKind::MaybeEvidence)
}

/// Bounds for following references inside persisted JSON blob documents. Reaching a
/// bound is reported as an error (which keeps the bytes) rather than answered as "not
/// referenced", the same rule the event scan applies.
const MAX_NESTED_REFERENCE_DOCUMENTS: usize = 256;
const MAX_NESTED_REFERENCE_DEPTH: usize = 3;
const MAX_NESTED_DOCUMENT_BYTES: u64 = 4 * 1024 * 1024;

/// A content address spelled either bare (`sha256:…`) or with the `blob:` prefix.
pub(crate) fn normalized_blob_digest(raw: &str) -> Option<&str> {
    let raw = raw.trim();
    let digest = raw.strip_prefix("blob:").unwrap_or(raw);
    is_digest(digest).then_some(digest)
}

/// Log-side references: what `blob.read` visibility and blob collection both accept.
pub(crate) fn log_references_digest(
    connection: &Connection,
    profile_id: &str,
    digest: &str,
) -> Result<bool, StoreError> {
    let mut statement = connection
        .prepare(
            "SELECT envelope, row_digest, published_at FROM events \
             WHERE instr(envelope, ?1) > 0 LIMIT ?2",
        )
        .map_err(|error| classify_sqlite(&error))?;
    let rows = statement
        .query_map(
            rusqlite::params![digest, crate::MAX_REFERENCE_SCAN_ROWS as i64],
            |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, String>(1)?,
                    row.get::<_, Option<String>>(2)?,
                ))
            },
        )
        .map_err(|error| classify_sqlite(&error))?
        .collect::<Result<Vec<_>, rusqlite::Error>>()
        .map_err(|error| classify_sqlite(&error))?;
    for (text, row_digest, published_at) in &rows {
        let event = crate::recovery::decode_envelope(text, row_digest, published_at.as_deref())?;
        if event.identity.profile_id == profile_id
            && crate::payload_references_digest(&event.payload, digest)
        {
            return Ok(true);
        }
    }
    if crate::rewind::references(connection, digest)? {
        return Ok(true);
    }
    if pending_steering_references_digest(connection, profile_id, digest)? {
        return Ok(true);
    }
    if rows.len() >= crate::MAX_REFERENCE_SCAN_ROWS {
        // Answering "no reference" after a truncated scan would be a made-up
        // negative, and a made-up negative here is a false refusal of real
        // content.
        return Err(StoreError::IllegalState(format!(
            "reference scan for {digest} hit the {}-row bound",
            crate::MAX_REFERENCE_SCAN_ROWS
        )));
    }
    Ok(false)
}

/// Persistent document references that must outlive event pruning: goal documents,
/// evaluator bindings, review audit rows, and the blob documents they name.
pub(crate) fn persistent_references_digest(
    connection: &Connection,
    blobs: &BlobStore,
    digest: &str,
) -> Result<bool, StoreError> {
    // 1. Direct fields in live documents, prefiltered by the digest text.
    let mut statement = connection
        .prepare("SELECT document FROM harness_goal WHERE instr(document, ?1) > 0")
        .map_err(|error| classify_sqlite(&error))?;
    let goal_rows = statement
        .query_map([digest], |row| row.get::<_, String>(0))
        .map_err(|error| classify_sqlite(&error))?
        .collect::<Result<Vec<_>, rusqlite::Error>>()
        .map_err(|error| classify_sqlite(&error))?;
    for text in &goal_rows {
        let document = parse_document(text, "goal document")?;
        if goal_document_entries(&document)
            .iter()
            .any(|entry| entry.digest == digest)
        {
            return Ok(true);
        }
    }

    let mut statement = connection
        .prepare(
            "SELECT evidence_ref FROM evaluator_bindings \
             WHERE evidence_ref IS NOT NULL AND instr(evidence_ref, ?1) > 0",
        )
        .map_err(|error| classify_sqlite(&error))?;
    let binding_rows = statement
        .query_map([digest], |row| row.get::<_, String>(0))
        .map_err(|error| classify_sqlite(&error))?
        .collect::<Result<Vec<_>, rusqlite::Error>>()
        .map_err(|error| classify_sqlite(&error))?;
    for text in &binding_rows {
        if normalized_blob_digest(text) == Some(digest) {
            return Ok(true);
        }
    }

    let mut statement = connection
        .prepare(
            "SELECT detail FROM recovery_audit \
             WHERE kind = ?1 AND instr(detail, ?2) > 0",
        )
        .map_err(|error| classify_sqlite(&error))?;
    let audit_rows = statement
        .query_map(rusqlite::params![REVIEW_AUDIT_KIND, digest], |row| {
            row.get::<_, String>(0)
        })
        .map_err(|error| classify_sqlite(&error))?
        .collect::<Result<Vec<_>, rusqlite::Error>>()
        .map_err(|error| classify_sqlite(&error))?;
    for text in &audit_rows {
        let detail = parse_document(text, "review audit detail")?;
        if audit_detail_entries(&detail)
            .iter()
            .any(|entry| entry.digest == digest)
        {
            return Ok(true);
        }
    }

    // 2. References nested inside live blob documents (goal evidence records, evaluator
    // evidence records). Only reached when no direct reference matched; the traversal is
    // fail-closed: any bound or read/parse failure for an expected evidence document is
    // an error rather than a made-up "not referenced".
    let mut parents: BTreeMap<String, BlobRefKind> = BTreeMap::new();
    collect_all_goal_refs(connection, &mut parents)?;
    collect_all_binding_refs(connection, &mut parents)?;
    collect_all_audit_refs(connection, &mut parents)?;
    if parents.is_empty() {
        return Ok(false);
    }
    let parents: Vec<(String, BlobRefKind)> = parents.into_iter().collect();
    nested_reference_digest(blobs, &parents, digest)
}

fn parse_document(text: &str, label: &str) -> Result<Value, StoreError> {
    serde_json::from_str(text)
        .map_err(|error| StoreError::IllegalState(format!("{label} does not parse: {error}")))
}

fn merge_parent(parents: &mut BTreeMap<String, BlobRefKind>, entry: BlobRefEntry) {
    match parents.get(&entry.digest) {
        Some(existing) if *existing >= entry.kind => {}
        _ => {
            parents.insert(entry.digest, entry.kind);
        }
    }
}

fn collect_all_goal_refs(
    connection: &Connection,
    out: &mut BTreeMap<String, BlobRefKind>,
) -> Result<(), StoreError> {
    let mut statement = connection
        .prepare("SELECT document FROM harness_goal")
        .map_err(|error| classify_sqlite(&error))?;
    let rows = statement
        .query_map([], |row| row.get::<_, String>(0))
        .map_err(|error| classify_sqlite(&error))?
        .collect::<Result<Vec<_>, rusqlite::Error>>()
        .map_err(|error| classify_sqlite(&error))?;
    for text in &rows {
        let document = parse_document(text, "goal document")?;
        for entry in goal_document_entries(&document) {
            merge_parent(out, entry);
        }
    }
    Ok(())
}

fn collect_all_binding_refs(
    connection: &Connection,
    out: &mut BTreeMap<String, BlobRefKind>,
) -> Result<(), StoreError> {
    let mut statement = connection
        .prepare("SELECT evidence_ref FROM evaluator_bindings WHERE evidence_ref IS NOT NULL")
        .map_err(|error| classify_sqlite(&error))?;
    let rows = statement
        .query_map([], |row| row.get::<_, String>(0))
        .map_err(|error| classify_sqlite(&error))?
        .collect::<Result<Vec<_>, rusqlite::Error>>()
        .map_err(|error| classify_sqlite(&error))?;
    for text in &rows {
        if let Some(digest) = normalized_blob_digest(text) {
            merge_parent(
                out,
                BlobRefEntry {
                    digest: digest.to_string(),
                    kind: BlobRefKind::Evidence,
                },
            );
        }
    }
    Ok(())
}

fn collect_all_audit_refs(
    connection: &Connection,
    out: &mut BTreeMap<String, BlobRefKind>,
) -> Result<(), StoreError> {
    let mut statement = connection
        .prepare("SELECT detail FROM recovery_audit WHERE kind = ?1")
        .map_err(|error| classify_sqlite(&error))?;
    let rows = statement
        .query_map([REVIEW_AUDIT_KIND], |row| row.get::<_, String>(0))
        .map_err(|error| classify_sqlite(&error))?
        .collect::<Result<Vec<_>, rusqlite::Error>>()
        .map_err(|error| classify_sqlite(&error))?;
    for text in &rows {
        let detail = parse_document(text, "review audit detail")?;
        for entry in audit_detail_entries(&detail) {
            merge_parent(out, entry);
        }
    }
    Ok(())
}

fn goal_document_entries(document: &Value) -> Vec<BlobRefEntry> {
    document_entries(document, &goal_field_kind)
}

fn audit_detail_entries(detail: &Value) -> Vec<BlobRefEntry> {
    document_entries(detail, &review_field_kind)
}

#[cfg(test)]
fn goal_document_refs(document: &Value) -> Vec<String> {
    sorted_digests(goal_document_entries(document))
}

#[cfg(test)]
fn audit_detail_refs(detail: &Value) -> Vec<String> {
    sorted_digests(audit_detail_entries(detail))
}

#[cfg(test)]
fn sorted_digests(entries: Vec<BlobRefEntry>) -> Vec<String> {
    let mut digests: Vec<String> = entries.into_iter().map(|entry| entry.digest).collect();
    digests.sort();
    digests.dedup();
    digests
}

fn document_entries(
    value: &Value,
    classify: &dyn Fn(&str) -> Option<BlobRefKind>,
) -> Vec<BlobRefEntry> {
    let mut entries = Vec::new();
    collect_named_entries(value, classify, &mut entries);
    collect_blob_ref_objects(value, &mut entries);
    entries.sort_by(|left, right| {
        left.digest
            .cmp(&right.digest)
            .then_with(|| left.kind.cmp(&right.kind))
    });
    entries.dedup();
    entries
}

fn collect_named_entries(
    value: &Value,
    classify: &dyn Fn(&str) -> Option<BlobRefKind>,
    out: &mut Vec<BlobRefEntry>,
) {
    match value {
        Value::Object(map) => {
            for (key, inner) in map {
                if let Some(kind) = classify(key) {
                    if let Some(raw) = inner.as_str() {
                        if let Some(digest) = normalized_blob_digest(raw) {
                            out.push(BlobRefEntry {
                                digest: digest.to_string(),
                                kind,
                            });
                        }
                    }
                }
                collect_named_entries(inner, classify, out);
            }
        }
        Value::Array(items) => {
            for item in items {
                collect_named_entries(item, classify, out);
            }
        }
        _ => {}
    }
}

fn collect_blob_ref_objects(value: &Value, out: &mut Vec<BlobRefEntry>) {
    match value {
        Value::Object(map) => {
            let digest = map.get("digest").and_then(Value::as_str);
            let blob_id = map.get("blobId").and_then(Value::as_str);
            if let (Some(digest), Some(blob_id)) = (digest, blob_id) {
                if let Some(normalized) = normalized_blob_digest(digest) {
                    if blob_id.strip_prefix("blob:") == Some(normalized) {
                        out.push(BlobRefEntry {
                            digest: normalized.to_string(),
                            kind: BlobRefKind::MaybeEvidence,
                        });
                    }
                }
            }
            for child in map.values() {
                collect_blob_ref_objects(child, out);
            }
        }
        Value::Array(items) => {
            for item in items {
                collect_blob_ref_objects(item, out);
            }
        }
        _ => {}
    }
}

fn looks_like_json_document(bytes: &[u8]) -> bool {
    bytes
        .iter()
        .find(|byte| !byte.is_ascii_whitespace())
        .is_some_and(|byte| matches!(byte, b'{' | b'['))
}

fn nested_reference_digest(
    blobs: &BlobStore,
    parents: &[(String, BlobRefKind)],
    digest: &str,
) -> Result<bool, StoreError> {
    let mut visited: HashMap<String, BlobRefKind> = HashMap::new();
    let mut queue: VecDeque<(String, usize, BlobRefKind)> = parents
        .iter()
        .map(|(digest, kind)| (digest.clone(), 0usize, *kind))
        .collect();
    let mut inspected = 0usize;
    while let Some((candidate, depth, kind)) = queue.pop_front() {
        if let Some(previous) = visited.get(&candidate) {
            if *previous >= kind {
                continue;
            }
        }
        visited.insert(candidate.clone(), kind);
        if kind != BlobRefKind::Text && depth >= MAX_NESTED_REFERENCE_DEPTH {
            return Err(StoreError::IllegalState(format!(
                "nested reference scan for {digest} cannot inspect {candidate} beyond the \
                 {MAX_NESTED_REFERENCE_DEPTH}-level depth bound"
            )));
        }
        let path = blobs.path_for(&candidate).map_err(|error| {
            StoreError::IllegalState(format!(
                "nested reference scan for {digest} cannot resolve live parent {candidate}: {error}"
            ))
        })?;
        let metadata = std::fs::metadata(&path).map_err(|error| {
            StoreError::IllegalState(format!(
                "nested reference scan for {digest} cannot read live parent {candidate} metadata: \
                 {error}"
            ))
        })?;
        if metadata.len() > MAX_NESTED_DOCUMENT_BYTES {
            return Err(StoreError::IllegalState(format!(
                "nested reference scan for {digest} cannot inspect live parent {candidate}: \
                 {} bytes exceeds the {MAX_NESTED_DOCUMENT_BYTES}-byte bound",
                metadata.len()
            )));
        }
        let bytes = blobs.get(&candidate).map_err(|error| {
            StoreError::IllegalState(format!(
                "nested reference scan for {digest} cannot read live parent {candidate}: {error}"
            ))
        })?;
        inspected += 1;
        if inspected > MAX_NESTED_REFERENCE_DOCUMENTS {
            return Err(StoreError::IllegalState(format!(
                "nested reference scan for {digest} hit the \
                 {MAX_NESTED_REFERENCE_DOCUMENTS}-document bound"
            )));
        }
        let value: Value = match serde_json::from_slice(&bytes) {
            Ok(value) => value,
            Err(error) => match kind {
                BlobRefKind::Text => continue,
                BlobRefKind::MaybeEvidence if !looks_like_json_document(&bytes) => continue,
                BlobRefKind::MaybeEvidence | BlobRefKind::Evidence => {
                    return Err(StoreError::IllegalState(format!(
                        "nested reference scan for {digest} cannot parse expected evidence \
                         document {candidate}: {error}"
                    )));
                }
            },
        };
        let entries = document_entries(&value, &nested_field_kind);
        if entries.iter().any(|entry| entry.digest == digest) {
            return Ok(true);
        }
        if entries.is_empty() {
            continue;
        }
        if depth >= MAX_NESTED_REFERENCE_DEPTH {
            return Err(StoreError::IllegalState(format!(
                "nested reference scan for {digest} hit the {MAX_NESTED_REFERENCE_DEPTH}-level \
                 depth bound at {candidate}"
            )));
        }
        let next_depth = depth + 1;
        for entry in entries {
            if entry.kind != BlobRefKind::Text && next_depth >= MAX_NESTED_REFERENCE_DEPTH {
                return Err(StoreError::IllegalState(format!(
                    "nested reference scan for {digest} hit the {MAX_NESTED_REFERENCE_DEPTH}-level \
                     depth bound while expanding {candidate}"
                )));
            }
            queue.push_back((entry.digest, next_depth, entry.kind));
        }
    }
    Ok(false)
}

/// Whether a `pending` steering row of `profile_id` names `digest` in its content ref.
///
/// Only the `pending` state is a live reference: once the row is drained or deferred
/// its text is already represented by the admitted intent (or an explicit deferred
/// receipt) in the log, so the blob must remain collectable when that later reference
/// is pruned.
fn pending_steering_references_digest(
    connection: &Connection,
    profile_id: &str,
    digest: &str,
) -> Result<bool, StoreError> {
    let mut statement = connection
        .prepare(
            "SELECT content_ref FROM pending_steering \
             WHERE profile_id = ?1 AND state = ?2 AND instr(content_ref, ?3) > 0",
        )
        .map_err(|error| classify_sqlite(&error))?;
    let rows = statement
        .query_map(
            rusqlite::params![profile_id, crate::PENDING_STEERING_PENDING, digest],
            |row| row.get::<_, String>(0),
        )
        .map_err(|error| classify_sqlite(&error))?
        .collect::<Result<Vec<_>, rusqlite::Error>>()
        .map_err(|error| classify_sqlite(&error))?;
    for text in rows {
        let Ok(value) = serde_json::from_str::<Value>(&text) else {
            continue;
        };
        if crate::payload_references_digest(&value, digest) {
            return Ok(true);
        }
    }
    Ok(false)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    const DIGEST: &str = "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";

    #[test]
    fn a_goal_document_names_its_rubric_evidence_and_review_blobs() {
        let document = json!({
            "acceptance": {"criteria": [{
                "kind": "rubric",
                "evidence": {"rubricRef": format!("blob:{DIGEST}"), "rubricSha": DIGEST}
            }]},
            "evidence": [{"evidenceRef": DIGEST}],
            "lastReview": {"evidenceRef": format!("blob:{DIGEST}")},
            "workspaceDigest": "sha256:ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff",
        });
        assert_eq!(goal_document_refs(&document), vec![DIGEST.to_string()]);
    }

    #[test]
    fn a_goal_document_classifies_rubric_text_and_evidence_documents_apart() {
        let rubric = "sha256:1111111111111111111111111111111111111111111111111111111111111111";
        let evidence = "sha256:2222222222222222222222222222222222222222222222222222222222222222";
        let document = json!({
            "acceptance": {"criteria": [{
                "kind": "rubric",
                "evidence": {"rubricRef": rubric, "rubricSha": rubric}
            }]},
            "evidence": [{"evidenceRef": evidence}],
        });
        let entries = goal_document_entries(&document);
        assert!(entries
            .iter()
            .any(|entry| entry.digest == rubric && entry.kind == BlobRefKind::Text));
        assert!(entries
            .iter()
            .any(|entry| entry.digest == evidence && entry.kind == BlobRefKind::Evidence));
    }

    #[test]
    fn unrelated_digest_fields_in_a_goal_document_are_not_blob_references() {
        let document = json!({
            "lastArtifactDigest": DIGEST,
            "lastActionDigest": DIGEST,
            "lastFactsDigest": DIGEST,
            "lastReview": {"workspaceDigest": DIGEST, "subjectDigest": DIGEST},
        });
        assert!(goal_document_refs(&document).is_empty());
    }

    #[test]
    fn a_review_audit_names_its_review_blob() {
        let detail = json!({
            "reviewId": "review:one",
            "reviewRef": format!("blob:{DIGEST}"),
            "reviewDigest": DIGEST,
            "materialDigest": "sha256:ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff",
        });
        assert_eq!(audit_detail_refs(&detail), vec![DIGEST.to_string()]);
    }

    #[test]
    fn nested_evaluator_evidence_is_a_maybe_document_while_evidence_ref_is_strict() {
        let detail = json!({
            "evidenceRef": DIGEST,
            "evaluatorEvidenceRef": DIGEST,
            "rubricRef": DIGEST,
        });
        let entries = document_entries(&detail, &nested_field_kind);
        assert!(entries
            .iter()
            .any(|entry| entry.kind == BlobRefKind::Evidence));
        assert!(entries
            .iter()
            .any(|entry| entry.kind == BlobRefKind::MaybeEvidence));
        assert!(entries.iter().any(|entry| entry.kind == BlobRefKind::Text));
    }

    #[test]
    fn blob_prefix_and_non_digest_placeholders_are_normalized() {
        assert_eq!(normalized_blob_digest(DIGEST), Some(DIGEST));
        assert_eq!(
            normalized_blob_digest(&format!("blob:{DIGEST}")),
            Some(DIGEST)
        );
        assert_eq!(normalized_blob_digest("blob:review"), None);
        assert_eq!(normalized_blob_digest("not-a-digest"), None);
    }
}
