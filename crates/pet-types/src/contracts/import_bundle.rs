//! `import-bundle.schema.json` — the `manifest.json` shape of a legacy migration
//! bundle.
//!
//! The bundle is *generated* by `pet/assistant/harness_migration.py` in the product
//! tree and *verified* by `pet-harness import` (`crates/pet-harness/src/import.rs`).
//! Until this declaration existed the shape lived only in those two
//! implementations, and each was free to be the only one that knew about a member:
//! the generating side could add a field the reading side silently dropped, because
//! a `serde_json::Value` accessor says nothing about what it did not find.
//!
//! What this contract enforces, and what it deliberately leaves open:
//!
//! * The envelope is closed (`additionalProperties: false` at the root, on `source`,
//!   `identity`, `files`, `blobs` and one blob item). A member the reader does not
//!   know is a bundle written for a different migrator; the importer compiles this
//!   schema into the binary and refuses such a manifest (`manifest_schema_invalid`)
//!   instead of dropping the member.
//! * `required` names exactly what the importer reads, so a minimal but honest
//!   manifest stays valid and nothing optional is demanded of the migrator.
//! * The migrator's own tallies and prose (`counts`, `idMap`, `unknowns`, `layout`,
//!   `mapping`, `importer`, `rollback`) are typed but left open: they grow with the
//!   migrator and the importer never reads them, so a closed shape there would refuse
//!   an honest bundle over a field that cannot change an import decision.
//! * Byte-level integrity (record digests, bundle id, blob sizes and digests) is not
//!   a schema obligation — it is what `import.rs` recomputes from the bundle's bytes.
//!
//! `format`, `formatVersion` and `mappingVersion` describe their accepted values in
//! prose instead of freezing them with `const`: the accepted values are owned by
//! `pet_harness::import` (`BUNDLE_FORMAT` / `BUNDLE_VERSION` / `MAPPING_VERSION`) and
//! by `harness_migration.py`, and a copy here would be a third place that can
//! disagree with them. The refusal for a version this build does not read is a
//! machine check in the importer (`manifest_version` / `mapping_version`).
use crate::schema::*;

pub fn build() -> Node {
    document(
        "https://petcore.example/contracts/import-bundle.schema.json",
        "G3-1 legacy migration bundle manifest (manifest.json)",
        object([
            (
                "format",
                string().min_len(1).max_len(64).describe(
                    "Bundle format name. The importer accepts exactly \
                     `dsh-legacy-assistant-migration-bundle` and answers `manifest_format` \
                     for anything else.",
                ),
            ),
            (
                "formatVersion",
                integer().min(1).describe(
                    "Bundle format version. This build reads exactly 1 and refuses a higher \
                     value with `manifest_version`: a bundle is never read best-effort under \
                     an older reader, because that is how a field disappears.",
                ),
            ),
            (
                "bundleId",
                def_ref("digest").describe(
                    "Identity of the bundle: sha256 over `source.treeDigest` followed by every \
                     record digest, sorted. The importer re-derives it and refuses a mismatch \
                     (`bundle_id_mismatch`); it is also the idempotency key of a repeated \
                     import.",
                ),
            ),
            (
                "mappingVersion",
                string().min_len(1).max_len(128).describe(
                    "Version of the legacy-to-Harness mapping that produced the records. The \
                     importer accepts exactly `dsh-4.5-legacy-v1` and refuses the bundle with \
                     `mapping_version` otherwise.",
                ),
            ),
            (
                "label",
                string().describe("Operator-supplied label for this migration run; display only."),
            ),
            (
                "generatedAt",
                string().format("date-time").nullable().describe(
                    "Newest source mtime in UTC, or null when the source tree had no files. A \
                     bundle time is evidence about the source, so the importer carries it into \
                     the ledger instead of substituting its own clock.",
                ),
            ),
            (
                "generatedAtSource",
                string().min_len(1).describe(
                    "How `generatedAt` was derived (`max_source_mtime`, `no_source_files`).",
                ),
            ),
            (
                "source",
                object([
                    ("name", string().describe("Name of the legacy data directory; not a path.")),
                    (
                        "files",
                        integer().min(0).describe("Number of source files the migrator read."),
                    ),
                    (
                        "bytes",
                        integer().min(0).describe("Total bytes of those source files."),
                    ),
                    (
                        "treeDigest",
                        def_ref("digest").describe(
                            "Digest over `(relative path, size, mtime)` of every source file. It is \
                             the first input of `bundleId`, so two runs over the same tree produce \
                             the same bundle.",
                        ),
                    ),
                    (
                        "readOnly",
                        const_bool(true).describe(
                            "Always true: migration only ever reads the legacy tree. A bundle that \
                             claims otherwise is refused, because the migration's rollback story \
                             (\"delete this directory, the legacy data is untouched\") depends on it.",
                        ),
                    ),
                    (
                        "absolutePathRecorded",
                        const_bool(false).describe(
                            "Always false: the bundle never carries the user's absolute paths. It \
                             holds the directory name and digests only.",
                        ),
                    ),
                ])
                .required(["treeDigest"])
                .closed(),
            ),
            (
                "identity",
                object([
                    (
                        "profileId",
                        string().min_len(3).max_len(256).describe(
                            "Profile the imported events belong to. The importer refuses a bundle \
                             written for another profile (`profile_mismatch`) instead of \
                             reattaching its history.",
                        ),
                    ),
                    (
                        "backendId",
                        string().min_len(3).max_len(256).describe("Backend the events belong to."),
                    ),
                    (
                        "branchId",
                        string().min_len(3).max_len(256).describe(
                            "Branch every imported fact lands on. A legacy session has no branch \
                             concept, so the migrator states the one branch instead of inventing \
                             a fork.",
                        ),
                    ),
                    (
                        "instanceId",
                        string().min_len(1).describe(
                            "The importer mints `instanceId` and `instanceEpoch` from the store \
                             lease it holds, so a bundle is written with the sentinel \
                             `minted_by_importer` here. The value itself is not frozen as a \
                             constant in this schema on purpose: the check that refuses a bundle \
                             naming a real instance is the importer's, and it answers \
                             `identity_not_minted` — freezing a second copy here would mask that \
                             code with a generic schema refusal.",
                        ),
                    ),
                    (
                        "instanceEpoch",
                        string().min_len(1).describe("Sentinel, see `instanceId`."),
                    ),
                ])
                .required(["profileId", "backendId", "branchId"])
                .closed(),
            ),
            (
                "counts",
                object_bare().map_values(any_of(vec![integer().min(0), object_bare()])).describe(
                    "The migrator's own tallies: per domain (`session`, `journal`, `job`), per wire \
                     status, `records`, `rejects`, `recordsByKind`. Every value is a non-negative \
                     integer or a nested per-domain tally. Left open on purpose: a new tally is \
                     the migrator reporting more about the same run, and the importer reads none \
                     of it.",
                ),
            ),
            (
                "files",
                object([
                    (
                        "records.ndjson",
                        def_ref("bundleFile").describe(
                            "One migration record per line; the importer verifies the declared \
                             byte length and digest before reading a single record.",
                        ),
                    ),
                    (
                        "rejects.ndjson",
                        def_ref("bundleFile").describe(
                            "The migrator's refused rows. Kept verbatim in the ledger as notes: \
                             importing them as events would invent intent.",
                        ),
                    ),
                ])
                .required(["records.ndjson", "rejects.ndjson"])
                .closed()
                .describe(
                    "The two NDJSON files of the bundle, each with the byte length and digest the \
                     importer checks before parsing. Closed: an extra file entry is a bundle from \
                     a migrator this reader was not written for.",
                ),
            ),
            (
                "blobs",
                object([
                    (
                        "dir",
                        string().describe("Blob directory relative to the bundle root."),
                    ),
                    ("count", integer().min(0).describe("Number of listed blobs.")),
                    ("bytes", integer().min(0).describe("Total bytes of the listed blobs.")),
                    (
                        "items",
                        array_of(def_ref("blobItem")).describe(
                            "Every blob the bundle carries. The importer refuses a listed blob that \
                             is missing, has the wrong size or hashes to something else, and it \
                             refuses a file in `blobs/sha256/` that this list does not name.",
                        ),
                    ),
                ])
                .required(["items"])
                .closed(),
            ),
            (
                "idMap",
                object([(
                    "renamed",
                    array_of(object_bare()).describe(
                        "Legacy ids the migrator had to namespace (`prefix`, `legacy`, `harness`). \
                         Provenance for the ledger, never read by the importer.",
                    ),
                )])
                .describe("Id rewrites performed while mapping. Descriptive; left open."),
            ),
            (
                "unknowns",
                array_of(object_bare()).describe(
                    "Legacy facts the mapping had no home for, with the reason the migrator gave. \
                     Descriptive; left open.",
                ),
            ),
            (
                "layout",
                object([
                    (
                        "knownNotMigrated",
                        array_of(string()).describe("Known legacy entries the migration skips."),
                    ),
                    (
                        "unknownEntries",
                        array_of(string()).describe("Entries the migrator did not recognise."),
                    ),
                    (
                        "journalDerived",
                        array_of(object([("file", string()), ("reason", string())]))
                            .describe("Journal files treated as derived indexes."),
                    ),
                    (
                        "sidecars",
                        array_of(string()).describe("Recovery sidecars found next to the journal."),
                    ),
                ])
                .describe("What of the legacy layout was read, skipped or recognised. Descriptive; left open."),
            ),
            (
                "mapping",
                object([
                    ("version", string().describe("Mapping version, repeated for self-description.")),
                    (
                        "constants",
                        object_bare().describe("The identity constants every record carries."),
                    ),
                    (
                        "idPrefixes",
                        object_bare().describe("Legacy id kind to Harness namespace prefix."),
                    ),
                    (
                        "domains",
                        object_bare().describe(
                            "Per legacy domain: source file pattern, record kinds, Harness event \
                             categories it can produce.",
                        ),
                    ),
                    (
                        "notRepresentable",
                        array_of(object([("legacy", string()), ("reason", string())]))
                            .describe("Legacy facts with no Harness event, and why."),
                    ),
                ])
                .describe(
                    "The mapping this bundle was produced with, restated inside the bundle so an \
                     importer can explain it without the migrator's source. Descriptive; left open.",
                ),
            ),
            (
                "importer",
                object([
                    (
                        "preconditions",
                        array_of(string()).describe("What the importer must check before writing."),
                    ),
                    ("idempotencyKey", string().describe("Key a repeated import is deduplicated on.")),
                    ("repeatImport", string().describe("Behaviour of a second import of this bundle.")),
                    (
                        "mintedFields",
                        object_bare().describe(
                            "Fields the importer mints, and therefore may never appear in the bundle.",
                        ),
                    ),
                    (
                        "wireStatus",
                        object_bare().describe(
                            "Meaning of `mint` and `blocked` on a record's wire intents.",
                        ),
                    ),
                    ("content", object_bare().describe("Where content bytes live and how they are named.")),
                    (
                        "leftToHarness",
                        array_of(string()).describe(
                            "Decisions the migrator deliberately left open instead of inventing an \
                             answer for them.",
                        ),
                    ),
                ])
                .describe(
                    "The importer contract the migrator writes into every bundle. Descriptive; \
                     left open.",
                ),
            ),
            (
                "rollback",
                object([
                    ("action", string().describe("What not enabling the bundle means.")),
                    ("legacyData", string().describe("State of the legacy tree after a migration.")),
                    ("bundle", string().describe("How to discard the bundle.")),
                    ("note", string().describe("The rollback argument in one sentence.")),
                ])
                .describe("How to undo a migration that was never enabled. Descriptive; left open."),
            ),
        ])
        .required([
            "format",
            "formatVersion",
            "bundleId",
            "mappingVersion",
            "source",
            "identity",
            "files",
            "blobs",
        ])
        .closed()
        .describe(
            "A legacy migration bundle's `manifest.json`. The bundle directory also holds \
             `records.ndjson`, `rejects.ndjson` and `blobs/sha256/<hex>`; this document is the \
             only machine-readable statement of that layout shared by the migrator and the \
             importer. Unknown members are refused rather than ignored.",
        ),
        vec![
            (
                "digest",
                string().pattern("^sha256:[0-9a-f]{64}$").describe(
                    "A `sha256:` digest in the one spelling the store writes and checks.",
                ),
            ),
            (
                "blobItem",
                object([
                    (
                        "hex",
                        def_ref("blobHex").describe(
                            "Digest hex of the blob, which is also its file name.",
                        ),
                    ),
                    ("bytes", integer().min(0).describe("Byte length of the blob.")),
                ])
                .required(["hex", "bytes"])
                .closed(),
            ),
            (
                "bundleFile",
                object([
                    ("bytes", integer().min(0).describe("Byte length on disk.")),
                    ("digest", def_ref("digest").describe("Digest of those bytes.")),
                ])
                .required(["bytes", "digest"])
                .closed(),
            ),
            (
                "blobHex",
                string().pattern("^[0-9a-f]{64}$").describe(
                    "Lowercase hex of a blob digest without the `sha256:` prefix — the file name \
                     under `blobs/sha256/`. An uppercase or prefixed spelling is refused: it would \
                     name a file the importer never finds.",
                ),
            ),
        ],
    )
}
