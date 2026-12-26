//! `pet-harness import`: one-shot, offline projection of a legacy migration bundle.
//!
//! What this module does: verify the bundle byte for byte, validate every `mint`
//! intent against the frozen event contract, copy the referenced blobs into the
//! store, and write the whole batch in one transaction with new identities and
//! sequences. What it never does: call a model, run a tool, or invent verification
//! evidence — the importer has no provider, no tool registry and no verifier in
//! scope, and a bundle that claims verification is refused.
//!
//! The bundle format is written by `pet/assistant/harness_migration.py` in the product
//! tree (`manifest.json`, `records.ndjson`, `rejects.ndjson`, `blobs/sha256/<hex>`), and
//! its *shape* is the generated contract `contracts/import-bundle.schema.json`
//! (declared in `crates/pet-types/src/contracts/import_bundle.rs`). This module
//! re-implements only the *verification* of that format, never the conversion: a
//! `blocked` intent stays blocked, and the honest gaps the migrator declared are
//! preserved in the ledger. The manifest is validated against the compiled schema
//! before a single member is read, so a member this build does not know is a refusal
//! rather than a field that silently disappears.

use std::collections::{BTreeMap, BTreeSet};
use std::path::Path;
use std::sync::OnceLock;

use serde::{Deserialize, Serialize};
use serde_json::Value;

use pet_kernel::canonical::sha256_digest;
use pet_kernel::event::{Category, EventEnvelope, FsyncScope};
use pet_kernel::time::now_rfc3339_millis;
use pet_kernel::Identity;
use pet_store::import::{
    ImportBatch, ImportDisposition, ImportEventSpec, ImportOutcome, ImportRecordSpec,
    ImportSequence,
};
use pet_store::{Store, StoreError};

pub const BUNDLE_FORMAT: &str = "dsh-legacy-assistant-migration-bundle";
pub const BUNDLE_VERSION: i64 = 1;
pub const MAPPING_VERSION: &str = "dsh-4.5-legacy-v1";
pub const MANIFEST_NAME: &str = "manifest.json";
pub const RECORDS_NAME: &str = "records.ndjson";
pub const REJECTS_NAME: &str = "rejects.ndjson";
pub const BLOBS_DIR: &str = "blobs/sha256";
/// The bundle must not name these: the importer mints them.
const MINTED_IDENTITY_FIELDS: [&str; 2] = ["instanceId", "instanceEpoch"];

/// The frozen event contract, compiled into the binary so the gate cannot drift
/// from the contracts that were accepted with this build.
const EVENTS_SCHEMA: &str = include_str!("../../../contracts/events.schema.json");

/// The frozen import-bundle manifest contract, compiled in for the same reason: the
/// manifest gate is the accepted schema, not a second hand-written rule that could
/// drift from it. `include_str!` also makes a missing generated artifact a compile
/// error instead of a runtime surprise.
pub const IMPORT_BUNDLE_SCHEMA: &str = include_str!("../../../contracts/import-bundle.schema.json");

fn events_validator() -> &'static jsonschema::Validator {
    static VALIDATOR: OnceLock<jsonschema::Validator> = OnceLock::new();
    VALIDATOR.get_or_init(|| {
        let schema: Value =
            serde_json::from_str(EVENTS_SCHEMA).expect("the embedded events schema is valid JSON");
        jsonschema::validator_for(&schema).expect("the embedded events schema compiles")
    })
}

fn bundle_manifest_validator() -> &'static jsonschema::Validator {
    static VALIDATOR: OnceLock<jsonschema::Validator> = OnceLock::new();
    VALIDATOR.get_or_init(|| {
        let schema: Value = serde_json::from_str(IMPORT_BUNDLE_SCHEMA)
            .expect("the embedded import-bundle schema is valid JSON");
        jsonschema::validator_for(&schema).expect("the embedded import-bundle schema compiles")
    })
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ImportError {
    pub code: &'static str,
    pub message: String,
}

impl ImportError {
    fn new(code: &'static str, message: impl Into<String>) -> ImportError {
        ImportError {
            code,
            message: message.into(),
        }
    }

    fn at(code: &'static str, context: &str, message: impl Into<String>) -> ImportError {
        ImportError::new(code, format!("{context}: {}", message.into()))
    }
}

impl std::fmt::Display for ImportError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(formatter, "{}: {}", self.code, self.message)
    }
}

impl std::error::Error for ImportError {}

impl From<StoreError> for ImportError {
    fn from(error: StoreError) -> ImportError {
        let code = match error {
            StoreError::LeaseHeld { .. } => "lease_held",
            StoreError::IllegalState(_) => "import_conflict",
            StoreError::StorageFull(_) => "storage_full",
            _ => "store_error",
        };
        ImportError::new(code, error.to_string())
    }
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct ImportOptions {
    pub dry_run: bool,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct BlockedWire {
    pub record_id: String,
    pub category: String,
    pub missing: Vec<String>,
    pub reason: Option<String>,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ImportReport {
    pub bundle_id: String,
    pub manifest_digest: String,
    pub tree_digest: String,
    pub format: String,
    pub format_version: i64,
    pub mapping_version: String,
    pub generated_at: Option<String>,
    pub source_name: Option<String>,
    pub source_files: u64,
    pub already_imported: bool,
    pub dry_run: bool,
    pub records_seen: u64,
    pub records_imported: u64,
    pub records_blocked: u64,
    pub records_not_representable: u64,
    pub wires_mint: u64,
    pub wires_blocked: u64,
    pub blobs_verified: u64,
    pub blobs_landed: u64,
    pub events_written: u64,
    pub sequences: Vec<ImportSequence>,
    pub blocked: Vec<BlockedWire>,
    /// Always zero: this module has no provider and no tool registry.
    pub model_calls: u64,
    /// Always zero: imported history is never executed.
    pub tool_reruns: u64,
}

// ---------------------------------------------------------------------------
// Byte-exact record digest verification
// ---------------------------------------------------------------------------

/// Returns the object text with one top-level member removed.
///
/// The migrator writes `records.ndjson` as the canonical serialization of each
/// record (`sort_keys`, compact separators) and computes `digest` over that same
/// serialization minus the `digest` member. Removing the member from the *raw bytes*
/// therefore reproduces the hashed bytes exactly.
///
/// Re-serializing the parsed value would not: parsing `1794290102.3423355` yields a
/// different `f64` in serde_json than in Python (one ULP), so a canonicalizer-based
/// check rejects honest bundles. This is why the check below never touches numbers.
pub fn strip_top_level_member(line: &[u8], target: &str) -> Result<Vec<u8>, ImportError> {
    let text = std::str::from_utf8(line)
        .map_err(|_| ImportError::new("records_unreadable", "record is not valid UTF-8"))?;
    let bytes = line;
    let mut index = 0usize;
    skip_whitespace(bytes, &mut index);
    if bytes.get(index) != Some(&b'{') {
        return Err(ImportError::new(
            "records_unreadable",
            "a record line is not a JSON object",
        ));
    }
    index += 1;
    let mut members: Vec<(String, usize, usize)> = Vec::new();
    loop {
        skip_whitespace(bytes, &mut index);
        match bytes.get(index) {
            Some(b'}') => {
                index += 1;
                break;
            }
            Some(b'"') => {}
            _ => {
                return Err(ImportError::new(
                    "records_unreadable",
                    "malformed record object",
                ));
            }
        }
        let key_start = index;
        let key_end = skip_json_string(bytes, index)?;
        let key = unescape_json_string(&text[key_start..key_end])?;
        index = key_end;
        skip_whitespace(bytes, &mut index);
        if bytes.get(index) != Some(&b':') {
            return Err(ImportError::new(
                "records_unreadable",
                "malformed record member",
            ));
        }
        index += 1;
        skip_whitespace(bytes, &mut index);
        let value_end = skip_json_value(bytes, index)?;
        members.push((key, key_start, value_end));
        index = value_end;
        skip_whitespace(bytes, &mut index);
        match bytes.get(index) {
            Some(b',') => {
                index += 1;
            }
            Some(b'}') => {
                index += 1;
                break;
            }
            _ => {
                return Err(ImportError::new(
                    "records_unreadable",
                    "malformed record object",
                ));
            }
        }
    }
    skip_whitespace(bytes, &mut index);
    if index != bytes.len() {
        return Err(ImportError::new(
            "records_unreadable",
            "trailing content after a record object",
        ));
    }
    let mut matches = members.iter().filter(|(key, _, _)| key == target);
    let Some((_, _, _)) = matches.next() else {
        return Err(ImportError::new(
            "records_unreadable",
            format!("a record has no top-level {target:?} member"),
        ));
    };
    if matches.next().is_some() {
        return Err(ImportError::new(
            "records_unreadable",
            format!("a record has more than one top-level {target:?} member"),
        ));
    }
    let mut out = String::with_capacity(text.len());
    out.push('{');
    let mut emitted = 0usize;
    for (key, member_start, member_end) in &members {
        if key == target {
            continue;
        }
        if emitted > 0 {
            out.push(',');
        }
        out.push_str(&text[*member_start..*member_end]);
        emitted += 1;
    }
    out.push('}');
    Ok(out.into_bytes())
}

fn skip_whitespace(bytes: &[u8], index: &mut usize) {
    while matches!(bytes.get(*index), Some(b' ' | b'\t' | b'\n' | b'\r')) {
        *index += 1;
    }
}

/// Returns the index just past the closing quote of the string starting at `index`.
fn skip_json_string(bytes: &[u8], mut index: usize) -> Result<usize, ImportError> {
    if bytes.get(index) != Some(&b'"') {
        return Err(ImportError::new("records_unreadable", "expected a string"));
    }
    index += 1;
    loop {
        match bytes.get(index) {
            None => {
                return Err(ImportError::new(
                    "records_unreadable",
                    "unterminated string in a record",
                ));
            }
            Some(b'"') => return Ok(index + 1),
            Some(b'\\') => {
                index += 2;
                if index > bytes.len() {
                    return Err(ImportError::new(
                        "records_unreadable",
                        "truncated escape in a record",
                    ));
                }
            }
            Some(_) => index += 1,
        }
    }
}

fn skip_json_value(bytes: &[u8], index: usize) -> Result<usize, ImportError> {
    match bytes.get(index) {
        Some(b'"') => skip_json_string(bytes, index),
        Some(b'{') | Some(b'[') => {
            let mut depth = 0usize;
            let mut cursor = index;
            loop {
                match bytes.get(cursor) {
                    None => {
                        return Err(ImportError::new(
                            "records_unreadable",
                            "unterminated container in a record",
                        ));
                    }
                    Some(b'"') => {
                        cursor = skip_json_string(bytes, cursor)?;
                        continue;
                    }
                    Some(b'{') | Some(b'[') => depth += 1,
                    Some(b'}') | Some(b']') => {
                        depth -= 1;
                        if depth == 0 {
                            return Ok(cursor + 1);
                        }
                    }
                    _ => {}
                }
                cursor += 1;
            }
        }
        Some(_) => {
            let mut cursor = index;
            while let Some(byte) = bytes.get(cursor) {
                if matches!(byte, b',' | b'}' | b']' | b' ' | b'\t' | b'\n' | b'\r') {
                    break;
                }
                cursor += 1;
            }
            if cursor == index {
                return Err(ImportError::new(
                    "records_unreadable",
                    "empty value in a record",
                ));
            }
            Ok(cursor)
        }
        None => Err(ImportError::new(
            "records_unreadable",
            "record ends before its value",
        )),
    }
}

fn unescape_json_string(raw: &str) -> Result<String, ImportError> {
    serde_json::from_str(raw)
        .map_err(|error| ImportError::new("records_unreadable", format!("record key: {error}")))
}

// ---------------------------------------------------------------------------
// Bundle reading + verification
// ---------------------------------------------------------------------------

#[derive(Clone, Debug)]
struct BundleFile {
    bytes: u64,
    digest: String,
}

#[derive(Clone, Debug)]
struct Bundle {
    manifest_digest: String,
    bundle_id: String,
    tree_digest: String,
    mapping_version: String,
    format_version: i64,
    generated_at: Option<String>,
    source_name: Option<String>,
    source_files: u64,
    profile_id: String,
    backend_id: String,
    branch_id: String,
    records: Vec<Value>,
    blobs: BTreeMap<String, Vec<u8>>,
}

fn read_json(path: &Path) -> Result<Value, ImportError> {
    let text = std::fs::read_to_string(path).map_err(|error| {
        ImportError::at(
            "bundle_unreadable",
            &path.display().to_string(),
            error.to_string(),
        )
    })?;
    serde_json::from_str(&text).map_err(|error| {
        ImportError::at(
            "bundle_unreadable",
            &path.display().to_string(),
            format!("invalid JSON: {error}"),
        )
    })
}

fn string_at<'a>(value: &'a Value, path: &[&str]) -> Option<&'a str> {
    let mut cursor = value;
    for segment in path {
        cursor = cursor.get(*segment)?;
    }
    cursor.as_str()
}

fn u64_at(value: &Value, path: &[&str]) -> Option<u64> {
    let mut cursor = value;
    for segment in path {
        cursor = cursor.get(*segment)?;
    }
    cursor.as_u64()
}

/// Reads and fully verifies a bundle. Every check here is a rejection point: the
/// returned `Bundle` is the only thing the importer will trust.
fn load_bundle(root: &Path) -> Result<Bundle, ImportError> {
    if !root.is_dir() {
        return Err(ImportError::new(
            "bundle_missing",
            format!("{} is not a directory", root.display()),
        ));
    }
    let manifest_path = root.join(MANIFEST_NAME);
    if !manifest_path.is_file() {
        return Err(ImportError::new(
            "manifest_missing",
            format!("{} does not exist", manifest_path.display()),
        ));
    }
    let manifest_bytes = std::fs::read(&manifest_path).map_err(|error| {
        ImportError::at(
            "bundle_unreadable",
            &manifest_path.display().to_string(),
            error.to_string(),
        )
    })?;
    let manifest = read_json(&manifest_path)?;
    // Shape first: a manifest the accepted contract does not describe is refused
    // before any member is read, so an unknown field cannot be dropped silently and a
    // mis-typed one cannot be reinterpreted. The version gates below then refuse the
    // versions this build does not read, with codes that name the actual problem.
    let shape_errors: Vec<String> = bundle_manifest_validator()
        .iter_errors(&manifest)
        .map(|error| format!("{error} at {}", error.instance_path))
        .collect();
    if !shape_errors.is_empty() {
        return Err(ImportError::new(
            "manifest_schema_invalid",
            format!(
                "{} does not match the import-bundle contract: {}",
                manifest_path.display(),
                shape_errors.join("; ")
            ),
        ));
    }
    let format = string_at(&manifest, &["format"]).unwrap_or_default();
    if format != BUNDLE_FORMAT {
        return Err(ImportError::new(
            "manifest_format",
            format!("bundle format {format:?} is not {BUNDLE_FORMAT:?}"),
        ));
    }
    let format_version = manifest
        .get("formatVersion")
        .and_then(|value| value.as_i64())
        .unwrap_or_default();
    if format_version != BUNDLE_VERSION {
        return Err(ImportError::new(
            "manifest_version",
            format!("bundle formatVersion {format_version} is not {BUNDLE_VERSION}"),
        ));
    }
    let mapping_version = string_at(&manifest, &["mappingVersion"]).unwrap_or_default();
    if mapping_version != MAPPING_VERSION {
        return Err(ImportError::new(
            "mapping_version",
            format!("mappingVersion {mapping_version:?} is not {MAPPING_VERSION:?}"),
        ));
    }
    let bundle_id = string_at(&manifest, &["bundleId"])
        .ok_or_else(|| ImportError::new("manifest_field", "bundleId is required"))?
        .to_string();
    if !pet_kernel::canonical::is_digest(&bundle_id) {
        return Err(ImportError::new(
            "manifest_field",
            format!("bundleId {bundle_id:?} is not a sha256 digest"),
        ));
    }
    let tree_digest = string_at(&manifest, &["source", "treeDigest"])
        .ok_or_else(|| ImportError::new("manifest_field", "source.treeDigest is required"))?
        .to_string();

    // The bundle must not claim the fields the importer mints.
    for field in MINTED_IDENTITY_FIELDS {
        if let Some(value) = manifest.get("identity").and_then(|value| value.get(field)) {
            if value.as_str() != Some("minted_by_importer") {
                return Err(ImportError::new(
                    "identity_not_minted",
                    format!("identity.{field} must be \"minted_by_importer\", got {value}"),
                ));
            }
        }
    }
    let profile_id = string_at(&manifest, &["identity", "profileId"])
        .ok_or_else(|| ImportError::new("manifest_field", "identity.profileId is required"))?
        .to_string();
    let backend_id = string_at(&manifest, &["identity", "backendId"])
        .ok_or_else(|| ImportError::new("manifest_field", "identity.backendId is required"))?
        .to_string();
    let branch_id = string_at(&manifest, &["identity", "branchId"])
        .ok_or_else(|| ImportError::new("manifest_field", "identity.branchId is required"))?
        .to_string();

    // records.ndjson / rejects.ndjson: byte length and digest from the manifest.
    let records_file = bundle_file(&manifest, RECORDS_NAME)?;
    let rejects_file = bundle_file(&manifest, REJECTS_NAME)?;
    let records_bytes = std::fs::read(root.join(RECORDS_NAME))
        .map_err(|error| ImportError::at("bundle_unreadable", RECORDS_NAME, error.to_string()))?;
    if records_bytes.len() as u64 != records_file.bytes {
        return Err(ImportError::new(
            "records_size_mismatch",
            format!(
                "{RECORDS_NAME} is {} bytes, manifest says {}",
                records_bytes.len(),
                records_file.bytes
            ),
        ));
    }
    if sha256_digest(&records_bytes) != records_file.digest {
        return Err(ImportError::new(
            "records_digest_mismatch",
            format!("{RECORDS_NAME} does not match its manifest digest"),
        ));
    }
    let rejects_bytes = std::fs::read(root.join(REJECTS_NAME))
        .map_err(|error| ImportError::at("bundle_unreadable", REJECTS_NAME, error.to_string()))?;
    if rejects_bytes.len() as u64 != rejects_file.bytes
        || sha256_digest(&rejects_bytes) != rejects_file.digest
    {
        return Err(ImportError::new(
            "rejects_digest_mismatch",
            format!("{REJECTS_NAME} does not match its manifest digest"),
        ));
    }
    // Rejects are read so a malformed ledger is caught, but they are historical
    // notes: importing them as events would invent intent.
    for line in rejects_bytes.split(|byte| *byte == b'\n') {
        if line.iter().all(|byte| byte.is_ascii_whitespace()) {
            continue;
        }
        let value: Value = serde_json::from_slice(line).map_err(|error| {
            ImportError::new("rejects_unreadable", format!("reject line: {error}"))
        })?;
        if value.get("kind").and_then(|kind| kind.as_str()) != Some("reject") {
            return Err(ImportError::new(
                "rejects_unreadable",
                "a rejects.ndjson line is not a reject record",
            ));
        }
    }

    // Records: parse, verify each record digest against the raw line bytes, and
    // re-derive bundleId from the declared record digests.
    let mut records = Vec::new();
    for (index, line) in records_bytes.split(|byte| *byte == b'\n').enumerate() {
        if line.iter().all(|byte| byte.is_ascii_whitespace()) {
            continue;
        }
        let value: Value = serde_json::from_slice(line).map_err(|error| {
            ImportError::new("records_unreadable", format!("record {index}: {error}"))
        })?;
        verify_record_digest(line, &value, index)?;
        records.push(value);
    }
    let mut digests: Vec<String> = records
        .iter()
        .filter_map(|record| record.get("digest").and_then(|value| value.as_str()))
        .map(str::to_string)
        .collect();
    digests.sort();
    let mut material = String::new();
    material.push_str(&tree_digest);
    for digest in &digests {
        material.push('\n');
        material.push_str(digest);
    }
    let derived_bundle_id = sha256_digest(material.as_bytes());
    if derived_bundle_id != bundle_id {
        return Err(ImportError::new(
            "bundle_id_mismatch",
            format!("bundleId {bundle_id} does not match the record set ({derived_bundle_id})"),
        ));
    }

    // Blobs: every listed item must exist with the right size and digest, and the
    // directory must not contain anything the manifest does not list.
    let mut blobs: BTreeMap<String, Vec<u8>> = BTreeMap::new();
    let blob_items = manifest
        .get("blobs")
        .and_then(|value| value.get("items"))
        .and_then(|value| value.as_array())
        .ok_or_else(|| ImportError::new("manifest_field", "blobs.items is required"))?;
    let mut listed_total = 0u64;
    for item in blob_items {
        let hex = item
            .get("hex")
            .and_then(|value| value.as_str())
            .ok_or_else(|| ImportError::new("manifest_field", "blobs.items[].hex"))?;
        let bytes = item
            .get("bytes")
            .and_then(|value| value.as_u64())
            .ok_or_else(|| ImportError::new("manifest_field", "blobs.items[].bytes"))?;
        let path = root.join(BLOBS_DIR).join(hex);
        let data = std::fs::read(&path).map_err(|error| {
            ImportError::new(
                "blob_missing",
                format!("blob {hex} is listed but unreadable: {error}"),
            )
        })?;
        if data.len() as u64 != bytes {
            return Err(ImportError::new(
                "blob_size_mismatch",
                format!("blob {hex} is {} bytes, manifest says {bytes}", data.len()),
            ));
        }
        let digest = sha256_digest(&data);
        if digest != format!("sha256:{hex}") {
            return Err(ImportError::new(
                "blob_digest_mismatch",
                format!("blob {hex} hashes to {digest}"),
            ));
        }
        listed_total += bytes;
        blobs.insert(hex.to_string(), data);
    }
    if let Some(count) = u64_at(&manifest, &["blobs", "count"]) {
        if count != blobs.len() as u64 {
            return Err(ImportError::new(
                "blob_count_mismatch",
                format!("blobs.count {count} != {} listed items", blobs.len()),
            ));
        }
    }
    if let Some(total) = u64_at(&manifest, &["blobs", "bytes"]) {
        if total != listed_total {
            return Err(ImportError::new(
                "blob_count_mismatch",
                format!("blobs.bytes {total} != {listed_total} listed bytes"),
            ));
        }
    }
    let blob_dir = root.join(BLOBS_DIR);
    if blob_dir.is_dir() {
        let listed: BTreeSet<&String> = blobs.keys().collect();
        for entry in std::fs::read_dir(&blob_dir).map_err(|error| {
            ImportError::at(
                "bundle_unreadable",
                &blob_dir.display().to_string(),
                error.to_string(),
            )
        })? {
            let entry = entry.map_err(|error| {
                ImportError::at(
                    "bundle_unreadable",
                    &blob_dir.display().to_string(),
                    error.to_string(),
                )
            })?;
            let name = entry.file_name().to_string_lossy().to_string();
            if !listed.contains(&name) {
                return Err(ImportError::new(
                    "blob_unlisted",
                    format!("blobs/ contains {name}, which the manifest does not list"),
                ));
            }
        }
    }

    Ok(Bundle {
        manifest_digest: sha256_digest(&manifest_bytes),
        bundle_id,
        tree_digest,
        mapping_version: mapping_version.to_string(),
        format_version,
        generated_at: string_at(&manifest, &["generatedAt"]).map(str::to_string),
        source_name: string_at(&manifest, &["source", "name"]).map(str::to_string),
        source_files: u64_at(&manifest, &["source", "files"]).unwrap_or(0),
        profile_id,
        backend_id,
        branch_id,
        records,
        blobs,
    })
}

fn bundle_file(manifest: &Value, name: &str) -> Result<BundleFile, ImportError> {
    let entry = manifest
        .get("files")
        .and_then(|value| value.get(name))
        .ok_or_else(|| ImportError::new("manifest_field", format!("files.{name} is required")))?;
    Ok(BundleFile {
        bytes: entry
            .get("bytes")
            .and_then(|value| value.as_u64())
            .ok_or_else(|| ImportError::new("manifest_field", format!("files.{name}.bytes")))?,
        digest: entry
            .get("digest")
            .and_then(|value| value.as_str())
            .ok_or_else(|| ImportError::new("manifest_field", format!("files.{name}.digest")))?
            .to_string(),
    })
}

fn verify_record_digest(line: &[u8], record: &Value, index: usize) -> Result<(), ImportError> {
    let declared = record
        .get("digest")
        .and_then(|value| value.as_str())
        .ok_or_else(|| {
            ImportError::new(
                "records_unreadable",
                format!("record {index} has no digest"),
            )
        })?;
    let hashed = strip_top_level_member(line, "digest")?;
    let computed = sha256_digest(&hashed);
    if computed != declared {
        return Err(ImportError::new(
            "record_digest_mismatch",
            format!("record {index} declares {declared} but its bytes hash to {computed}"),
        ));
    }
    Ok(())
}

// ---------------------------------------------------------------------------
// Planning
// ---------------------------------------------------------------------------

#[derive(Clone, Debug)]
struct Wire {
    category: String,
    status: String,
    payload: Value,
    missing: Vec<String>,
    reason: Option<String>,
}

fn wires_of(record: &Value) -> Result<Vec<Wire>, ImportError> {
    let Some(items) = record.get("wire").and_then(|value| value.as_array()) else {
        return Ok(Vec::new());
    };
    let mut wires = Vec::with_capacity(items.len());
    for (index, item) in items.iter().enumerate() {
        let category = item
            .get("category")
            .and_then(|value| value.as_str())
            .ok_or_else(|| {
                ImportError::new(
                    "records_unreadable",
                    format!("wire {index} has no category"),
                )
            })?
            .to_string();
        let status = item
            .get("status")
            .and_then(|value| value.as_str())
            .ok_or_else(|| {
                ImportError::new("records_unreadable", format!("wire {index} has no status"))
            })?
            .to_string();
        if status != "mint" && status != "blocked" {
            return Err(ImportError::new(
                "wire_status_unknown",
                format!("wire {index} status {status:?} is not mint/blocked"),
            ));
        }
        let missing: Vec<String> = item
            .get("missing")
            .and_then(|value| value.as_array())
            .map(|items| {
                items
                    .iter()
                    .filter_map(|item| item.as_str().map(str::to_string))
                    .collect()
            })
            .unwrap_or_default();
        if status == "mint" && !missing.is_empty() {
            return Err(ImportError::new(
                "wire_status_contradiction",
                format!("wire {index} claims mint but lists missing fields {missing:?}"),
            ));
        }
        let payload = item.get("payloadDraft").cloned().ok_or_else(|| {
            ImportError::new(
                "records_unreadable",
                format!("wire {index} has no payloadDraft"),
            )
        })?;
        if !payload.is_object() {
            return Err(ImportError::new(
                "records_unreadable",
                format!("wire {index} payloadDraft is not an object"),
            ));
        }
        for minted in ["eventId", "sequence", "watermark", "recordedAt"] {
            if payload.get(minted).is_some() && minted != "recordedAt" {
                return Err(ImportError::new(
                    "wire_claims_minted_fields",
                    format!("wire {index} payload carries {minted:?}, which the importer mints"),
                ));
            }
        }
        wires.push(Wire {
            category,
            status,
            payload,
            missing,
            reason: item
                .get("reason")
                .and_then(|value| value.as_str())
                .map(str::to_string),
        });
    }
    Ok(wires)
}

fn category_of(name: &str) -> Option<Category> {
    Some(match name {
        "user_intent" => Category::UserIntent,
        "model_message" => Category::ModelMessage,
        "tool_call" => Category::ToolCall,
        "tool_result" => Category::ToolResult,
        "operation_transition" => Category::OperationTransition,
        "permission_decision" => Category::PermissionDecision,
        "context_compaction" => Category::ContextCompaction,
        "branch" => Category::Branch,
        "verification_evidence" => Category::VerificationEvidence,
        "delivery" => Category::Delivery,
        "turn_terminal" => Category::TurnTerminal,
        _ => return None,
    })
}

/// Parses the bundle's ISO-8601 timestamps into the millisecond form the event
/// contract uses.
///
/// Accepts `Z`, `+00:00` and any explicit `±HH:MM` offset (converted to UTC). A
/// *naive* timestamp (no offset at all) returns `None` on purpose: guessing the
/// zone would change when the event claims to have happened.
fn normalize_timestamp(raw: &str) -> Option<String> {
    let (date_time, offset_seconds) = if let Some(head) = raw.strip_suffix('Z') {
        (head, 0i64)
    } else if let Some((head, offset)) = raw.rsplit_once(['+', '-']) {
        // `rsplit_once` on a date separator would also match the date, so only
        // treat it as an offset when it comes after the clock.
        if !head.contains('T') {
            return None;
        }
        let sign = if raw[..head.len() + 1].ends_with('+') {
            1i64
        } else {
            -1i64
        };
        let (hours, minutes) = offset.split_once(':')?;
        let hours: i64 = hours.parse().ok()?;
        let minutes: i64 = minutes.parse().ok()?;
        if hours > 23 || minutes > 59 {
            return None;
        }
        (head, sign * (hours * 3_600 + minutes * 60))
    } else {
        return None;
    };
    let (date, time) = date_time.split_once('T')?;
    let mut parts = date.split('-');
    let year: i64 = parts.next()?.parse().ok()?;
    let month: i64 = parts.next()?.parse().ok()?;
    let day: i64 = parts.next()?.parse().ok()?;
    if parts.next().is_some() {
        return None;
    }
    let (clock, fraction) = match time.split_once('.') {
        Some((clock, fraction)) => (clock, Some(fraction)),
        None => (time, None),
    };
    let mut clock_parts = clock.split(':');
    let hour: i64 = clock_parts.next()?.parse().ok()?;
    let minute: i64 = clock_parts.next()?.parse().ok()?;
    let second: i64 = clock_parts.next()?.parse().ok()?;
    if clock_parts.next().is_some() || hour > 23 || minute > 59 || second > 60 {
        return None;
    }
    let millis: u128 = match fraction {
        Some(fraction) => {
            if fraction.is_empty()
                || fraction.len() > 9
                || !fraction.bytes().all(|byte| byte.is_ascii_digit())
            {
                return None;
            }
            let mut padded = fraction.to_string();
            while padded.len() < 3 {
                padded.push('0');
            }
            padded[..3].parse().ok()?
        }
        None => 0,
    };
    let days = days_from_civil(year, month, day)?;
    let seconds = days * 86_400 + hour * 3_600 + minute * 60 + second - offset_seconds;
    if seconds < 0 {
        return None;
    }
    Some(pet_kernel::time::format_rfc3339_millis(
        seconds as u128 * 1000 + millis,
    ))
}

fn days_from_civil(year: i64, month: i64, day: i64) -> Option<i64> {
    if !(1..=12).contains(&month) || !(1..=31).contains(&day) {
        return None;
    }
    let year = if month <= 2 { year - 1 } else { year };
    let era = year.div_euclid(400);
    let yoe = year - era * 400;
    let mp = if month > 2 { month - 3 } else { month + 9 };
    let doy = (153 * mp + 2) / 5 + day - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    Some(era * 146_097 + doe - 719_468)
}

fn record_identity(
    record: &Value,
    bundle: &Bundle,
    store_identity: &Identity,
) -> Result<Identity, ImportError> {
    let identity = record
        .get("identity")
        .and_then(|value| value.as_object())
        .ok_or_else(|| ImportError::new("record_identity", "record has no identity object"))?;
    let profile_id = identity
        .get("profileId")
        .and_then(|value| value.as_str())
        .unwrap_or_default();
    if profile_id != bundle.profile_id {
        return Err(ImportError::new(
            "record_identity",
            format!("record profile {profile_id:?} differs from the bundle profile"),
        ));
    }
    if profile_id != store_identity.profile_id {
        return Err(ImportError::new(
            "profile_mismatch",
            format!(
                "bundle profile {profile_id:?} does not match this store's profile {:?}",
                store_identity.profile_id
            ),
        ));
    }
    let session_id = identity
        .get("sessionId")
        .and_then(|value| value.as_str())
        .ok_or_else(|| ImportError::new("record_identity", "record identity.sessionId"))?;
    let branch_id = identity
        .get("branchId")
        .and_then(|value| value.as_str())
        .unwrap_or(&bundle.branch_id);
    if branch_id != bundle.branch_id {
        return Err(ImportError::new(
            "record_identity",
            format!("record branch {branch_id:?} differs from the bundle branch"),
        ));
    }
    let backend_id = identity
        .get("backendId")
        .and_then(|value| value.as_str())
        .unwrap_or(&bundle.backend_id);
    Ok(Identity {
        profile_id: store_identity.profile_id.clone(),
        instance_id: store_identity.instance_id.clone(),
        instance_epoch: store_identity.instance_epoch,
        backend_id: backend_id.to_string(),
        session_id: session_id.to_string(),
        branch_id: branch_id.to_string(),
        turn_id: None,
        request_id: None,
        operation_id: None,
    })
}

fn referenced_blobs(payload: &Value, out: &mut BTreeSet<String>) {
    match payload {
        Value::Object(map) => {
            if let (Some(digest), Some(_)) = (
                map.get("digest").and_then(|value| value.as_str()),
                map.get("blobId"),
            ) {
                if let Some(hex) = digest.strip_prefix("sha256:") {
                    out.insert(hex.to_string());
                }
            }
            for value in map.values() {
                referenced_blobs(value, out);
            }
        }
        Value::Array(items) => {
            for item in items {
                referenced_blobs(item, out);
            }
        }
        _ => {}
    }
}

fn event_id_for(bundle_id: &str, record_id: &str, wire_index: usize) -> String {
    let material = format!("{bundle_id}\u{1f}{record_id}\u{1f}{wire_index}");
    format!(
        "event:import-{}",
        &sha256_digest(material.as_bytes())[7..31]
    )
}

fn import_time() -> String {
    now_rfc3339_millis()
}

/// Assembles the envelope for one `mint` wire and validates it against the frozen
/// event contract. A `mint` that cannot be imported honestly aborts the import:
/// silently dropping it would hide an event the bundle claims is importable.
fn assemble_event(
    bundle: &Bundle,
    record: &Value,
    wire: &Wire,
    wire_index: usize,
    store_identity: &Identity,
    recorded_at: &str,
) -> Result<ImportEventSpec, ImportError> {
    let record_id = record
        .get("recordId")
        .and_then(|value| value.as_str())
        .unwrap_or_default();
    let category_name = wire.category.as_str();
    let category = category_of(category_name).ok_or_else(|| {
        ImportError::new(
            "wire_category_unknown",
            format!("record {record_id} wire {wire_index}: unknown category {category_name:?}"),
        )
    })?;
    if category == Category::VerificationEvidence {
        // A legacy bundle has no independent verification; importing one would
        // fabricate the closure a completed turn needs.
        return Err(ImportError::new(
            "verification_evidence_refused",
            format!("record {record_id} wire {wire_index} carries verification evidence"),
        ));
    }
    if category == Category::TurnTerminal {
        let terminal = wire
            .payload
            .get("terminalState")
            .and_then(|value| value.as_str())
            .unwrap_or_default();
        let verified = wire
            .payload
            .get("verificationId")
            .map(|value| !value.is_null())
            .unwrap_or(false);
        if terminal == "completed" && !verified {
            return Err(ImportError::new(
                "completed_without_verification",
                format!("record {record_id} imports a completed terminal without a verificationId"),
            ));
        }
    }

    let mut identity = record_identity(record, bundle, store_identity)?;
    // Carry the references the payload names, so the imported history keeps its
    // own cross-links instead of losing them at the boundary.
    if let Some(turn_id) = wire
        .payload
        .get("turnId")
        .and_then(|value| value.as_str())
        .filter(|value| pet_kernel::is_namespaced_id(value))
    {
        identity.turn_id = Some(turn_id.to_string());
    }
    if let Some(operation_id) = wire
        .payload
        .get("operationId")
        .and_then(|value| value.as_str())
        .filter(|value| pet_kernel::is_namespaced_id(value))
    {
        identity.operation_id = Some(operation_id.to_string());
    }
    if let Some(request_id) = wire
        .payload
        .get("requestId")
        .and_then(|value| value.as_str())
        .filter(|value| pet_kernel::is_namespaced_id(value))
    {
        identity.request_id = Some(request_id.to_string());
    }

    let envelope = EventEnvelope {
        event_id: event_id_for(&bundle.bundle_id, record_id, wire_index),
        schema_version: pet_kernel::event::EVENTS_SCHEMA_VERSION.to_string(),
        category,
        identity,
        sequence: 1,
        watermark: pet_kernel::Watermark::durable(recorded_at, "import", FsyncScope::ProcessKill),
        recorded_at: recorded_at.to_string(),
        payload: wire.payload.clone(),
    };
    let value = serde_json::to_value(&envelope)
        .map_err(|error| ImportError::new("envelope_unserializable", error.to_string()))?;
    let errors: Vec<String> = events_validator()
        .iter_errors(&value)
        .map(|error| format!("{error} at {}", error.instance_path))
        .collect();
    if !errors.is_empty() {
        return Err(ImportError::new(
            "event_schema_invalid",
            format!(
                "record {record_id} wire {wire_index} ({category_name}) does not validate: {}",
                errors.join("; ")
            ),
        ));
    }
    Ok(ImportEventSpec {
        event_id: envelope.event_id,
        category,
        identity: envelope.identity,
        payload: envelope.payload,
        recorded_at: envelope.recorded_at,
    })
}

struct ImportPlan {
    batch: ImportBatch,
    blocked: Vec<BlockedWire>,
    wires_mint: u64,
    wires_blocked: u64,
    needed_blobs: BTreeSet<String>,
}

fn plan_batch(bundle: &Bundle, store_identity: &Identity) -> Result<ImportPlan, ImportError> {
    let mut records = Vec::with_capacity(bundle.records.len());
    let mut blocked_wires = Vec::new();
    let mut wires_mint = 0u64;
    let mut wires_blocked = 0u64;
    let mut needed_blobs: BTreeSet<String> = BTreeSet::new();
    let fallback_time = import_time();

    for record in &bundle.records {
        let record_id = record
            .get("recordId")
            .and_then(|value| value.as_str())
            .ok_or_else(|| ImportError::new("record_identity", "record has no recordId"))?
            .to_string();
        // A recordId is bundle-local provenance, not a Harness id: the migrator
        // uses colon-separated composite keys (`legacy-message:<session>:<index>`),
        // which are deliberately not namespaced ids. Only reject shapes the ledger
        // could not carry safely.
        if record_id.is_empty()
            || record_id.len() > 256
            || record_id
                .chars()
                .any(|ch| ch.is_control() || ch.is_whitespace())
        {
            return Err(ImportError::new(
                "record_identity",
                format!("recordId {record_id:?} is not usable as provenance"),
            ));
        }
        let kind = record
            .get("kind")
            .and_then(|value| value.as_str())
            .unwrap_or("unknown")
            .to_string();
        let wires = wires_of(record)?;
        let recorded_at = record
            .get("createdAt")
            .and_then(|value| value.as_str())
            .and_then(normalize_timestamp)
            .unwrap_or_else(|| fallback_time.clone());
        let mut events = Vec::new();
        let mut first_block_reason: Option<String> = None;
        for (wire_index, wire) in wires.iter().enumerate() {
            if wire.status == "mint" {
                let spec = assemble_event(
                    bundle,
                    record,
                    wire,
                    wire_index,
                    store_identity,
                    &recorded_at,
                )?;
                referenced_blobs(&spec.payload, &mut needed_blobs);
                events.push((wire_index as u32, spec));
                wires_mint += 1;
            } else {
                wires_blocked += 1;
                if first_block_reason.is_none() {
                    first_block_reason = Some(
                        wire.reason
                            .clone()
                            .unwrap_or_else(|| "blocked_without_reason".to_string()),
                    );
                }
                blocked_wires.push(BlockedWire {
                    record_id: record_id.clone(),
                    category: wire.category.clone(),
                    missing: wire.missing.clone(),
                    reason: wire.reason.clone(),
                });
            }
        }
        let (disposition, reason) = if !events.is_empty() {
            (ImportDisposition::Imported, None)
        } else if !wires.is_empty() {
            (ImportDisposition::Blocked, first_block_reason)
        } else {
            // Session metadata and job rows have no harness event; the reason is
            // the migrator's own, kept verbatim.
            let reason = record
                .get("unmapped")
                .and_then(|value| value.as_array())
                .and_then(|items| items.first())
                .and_then(|item| item.get("reason"))
                .and_then(|value| value.as_str())
                .map(str::to_string)
                .or_else(|| Some("legacy_record_has_no_harness_event".to_string()));
            (ImportDisposition::NotRepresentable, reason)
        };
        let source = record.get("source");
        records.push(ImportRecordSpec {
            record_id,
            kind,
            disposition,
            reason,
            wire_count: wires.len() as u64,
            source_file: source
                .and_then(|value| value.get("file"))
                .and_then(|value| value.as_str())
                .map(str::to_string),
            source_digest: source
                .and_then(|value| value.get("digest"))
                .and_then(|value| value.as_str())
                .map(str::to_string),
            events,
        });
    }

    let batch = ImportBatch {
        bundle_id: bundle.bundle_id.clone(),
        manifest_digest: bundle.manifest_digest.clone(),
        tree_digest: bundle.tree_digest.clone(),
        mapping_version: bundle.mapping_version.clone(),
        format_version: bundle.format_version,
        source_name: bundle.source_name.clone(),
        generated_at: bundle.generated_at.clone(),
        records,
    };
    Ok(ImportPlan {
        batch,
        blocked: blocked_wires,
        wires_mint,
        wires_blocked,
        needed_blobs,
    })
}

/// Runs the import. `store` must already be open (that is the single-writer lease).
pub fn import_bundle(
    store: &Store,
    instance: &Identity,
    bundle_dir: &Path,
    options: ImportOptions,
) -> Result<ImportReport, ImportError> {
    let bundle = load_bundle(bundle_dir)?;
    let store_identity = store_identity(store, instance);
    let plan = plan_batch(&bundle, &store_identity)?;
    let ImportPlan {
        batch,
        blocked,
        wires_mint,
        wires_blocked,
        needed_blobs,
    } = plan;

    // A payload may only reference a blob that the verified bundle actually has.
    for hex in &needed_blobs {
        if !bundle.blobs.contains_key(hex) {
            return Err(ImportError::new(
                "blob_missing",
                format!("a payload references blob sha256:{hex}, which the bundle does not list"),
            ));
        }
    }
    // Landing the bytes is not optional: a committed reference to bytes that were
    // never fsynced is exactly the dangling-blob shape the durability contract
    // forbids. Verified above, so this is a copy.
    //
    // Each landed blob keeps its claim until the records that name them are written by
    // `import_bundle` below: the bundle's payloads are the references, and a collection that
    // ran between the landing and that commit would leave them pointing at nothing.
    let mut blobs_landed = 0u64;
    let mut landed: Vec<pet_store::BlobPut> = Vec::new();
    if !options.dry_run {
        for data in bundle.blobs.values() {
            let put = store.put_blob_owned(data)?;
            let digest = put.digest().to_string();
            if !bundle.blobs.contains_key(&digest[7..]) {
                return Err(ImportError::new(
                    "blob_digest_mismatch",
                    format!("landed blob {digest} is not the bundle's digest"),
                ));
            }
            blobs_landed += 1;
            landed.push(put);
        }
    }

    let records_seen = batch.records.len() as u64;
    let records_blocked = batch
        .records
        .iter()
        .filter(|record| record.disposition == ImportDisposition::Blocked)
        .count() as u64;
    let records_not_representable = batch
        .records
        .iter()
        .filter(|record| record.disposition == ImportDisposition::NotRepresentable)
        .count() as u64;

    let outcome: ImportOutcome = if options.dry_run {
        ImportOutcome {
            already_imported: false,
            records_imported: batch
                .records
                .iter()
                .filter(|record| record.disposition == ImportDisposition::Imported)
                .count() as u64,
            records_blocked,
            records_not_representable,
            events_written: batch
                .records
                .iter()
                .map(|record| record.events.len() as u64)
                .sum(),
            events: Vec::new(),
            sequences: Vec::new(),
        }
    } else {
        store.import_bundle(batch)?
    };
    // The imported records are durable and they are what names these digests.
    for put in landed {
        put.adopt();
    }

    Ok(ImportReport {
        bundle_id: bundle.bundle_id.clone(),
        manifest_digest: bundle.manifest_digest.clone(),
        tree_digest: bundle.tree_digest.clone(),
        format: BUNDLE_FORMAT.to_string(),
        format_version: bundle.format_version,
        mapping_version: bundle.mapping_version.clone(),
        generated_at: bundle.generated_at.clone(),
        source_name: bundle.source_name.clone(),
        source_files: bundle.source_files,
        already_imported: outcome.already_imported,
        dry_run: options.dry_run,
        records_seen,
        records_imported: outcome.records_imported,
        records_blocked: outcome.records_blocked,
        records_not_representable: outcome.records_not_representable,
        wires_mint,
        wires_blocked,
        blobs_verified: bundle.blobs.len() as u64,
        blobs_landed,
        events_written: outcome.events_written,
        sequences: outcome.sequences,
        blocked,
        model_calls: 0,
        tool_reruns: 0,
    })
}

fn store_identity(store: &Store, instance: &Identity) -> Identity {
    // The import runs as this process: the store's profile and the process's
    // instance identity are the only ones the events may carry, no matter what
    // the bundle says.
    Identity::new(
        store.profile_id(),
        &instance.instance_id,
        store.instance_epoch(),
        "backend:local-harness",
        "session:import",
        "branch:main",
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn removing_a_top_level_member_reproduces_the_hashed_bytes() {
        let line = br#"{"a":1,"b":2,"digest":"sha256:xx"}"#;
        assert_eq!(
            String::from_utf8(strip_top_level_member(line, "digest").unwrap()).unwrap(),
            r#"{"a":1,"b":2}"#
        );
        let first = br#"{"digest":"sha256:xx","kind":"message"}"#;
        assert_eq!(
            String::from_utf8(strip_top_level_member(first, "digest").unwrap()).unwrap(),
            r#"{"kind":"message"}"#
        );
        let only = br#"{"digest":"sha256:xx"}"#;
        assert_eq!(
            String::from_utf8(strip_top_level_member(only, "digest").unwrap()).unwrap(),
            "{}"
        );
    }

    #[test]
    fn a_nested_digest_member_is_not_removed() {
        let line = br#"{"digest":"sha256:top","source":{"digest":"sha256:nested"}}"#;
        assert_eq!(
            String::from_utf8(strip_top_level_member(line, "digest").unwrap()).unwrap(),
            r#"{"source":{"digest":"sha256:nested"}}"#
        );
    }

    #[test]
    fn numbers_are_never_reinterpreted_by_the_digest_check() {
        // serde_json parses this decimal to a different f64 than Python does; the
        // byte-level check must not care.
        let line = br#"{"created":1794290102.3423355,"digest":"sha256:xx"}"#;
        assert_eq!(
            String::from_utf8(strip_top_level_member(line, "digest").unwrap()).unwrap(),
            r#"{"created":1794290102.3423355}"#
        );
    }

    #[test]
    fn a_record_without_the_member_is_an_error() {
        let line = br#"{"a":1}"#;
        assert_eq!(
            strip_top_level_member(line, "digest").unwrap_err().code,
            "records_unreadable"
        );
    }

    #[test]
    fn timestamps_normalize_to_the_contract_form() {
        assert_eq!(
            normalize_timestamp("2026-11-10T05:55:02.241698Z").as_deref(),
            Some("2026-11-10T05:55:02.241Z")
        );
        assert_eq!(
            normalize_timestamp("2026-11-10T05:55:02Z").as_deref(),
            Some("2026-11-10T05:55:02.000Z")
        );
        assert_eq!(
            normalize_timestamp("2026-11-10T13:55:02+08:00").as_deref(),
            Some("2026-11-10T05:55:02.000Z")
        );
        // A naive timestamp is not reinterpreted in some assumed zone.
        assert_eq!(normalize_timestamp("2026-11-10T05:55:02"), None);
    }
}
