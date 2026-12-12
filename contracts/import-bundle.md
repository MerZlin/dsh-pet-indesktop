# import-bundle — legacy migration bundle (format version 1)

The one-shot migration of a legacy assistant tree into the Harness store produces a
**bundle**: a directory the importer verifies byte for byte before it writes anything.
Two processes with two languages sit on this boundary, so the format has exactly one
owner per direction:

| Direction | Owner |
|---|---|
| writing the bundle (`manifest.json`, `records.ndjson`, `rejects.ndjson`, `blobs/sha256/<hex>`) | `pet/assistant/harness_migration.py` (product tree) |
| verifying and importing it | `crates/pet-harness/src/import.rs` (`pet-harness import`) |
| the **shape** of `manifest.json` | `contracts/import-bundle.schema.json`, generated from `crates/pet-types/src/contracts/import_bundle.rs` |

The schema is not documentation of the reader: `import.rs` compiles it into the binary
(`include_str!` + `jsonschema`) and validates every manifest against it **before** it
reads a single member. A generated artifact that is missing is therefore a compile
error, and a manifest the schema does not describe is refused at runtime — not read
best-effort.

## Layout

```
<bundle>/
  manifest.json          # this contract: identity, counts, file digests, blob list, mapping, rollback
  records.ndjson         # one migration record per line; digest over the line minus its `digest` member
  rejects.ndjson         # rows the migrator refused; historical notes, never imported as events
  blobs/sha256/<hex>     # content bytes, named by their digest hex
```

`manifest.json` is written last, so a bundle that has no manifest was never completed.

## Fail-closed rules

Every row below is a rejection: the importer writes nothing and leaves the bundle
untouched. The code in the last column is the `code` field of the JSON refusal the CLI
prints.

| Condition | Where it is caught | `code` |
|---|---|---|
| the bundle directory or `manifest.json` is missing | importer | `bundle_missing` / `manifest_missing` |
| `manifest.json` is not JSON, or is not an object | importer | `bundle_unreadable` / `manifest_schema_invalid` |
| the manifest does not match this contract — **including any member the schema does not declare**, a wrong type, a required member missing, a digest or blob hex in an unaccepted spelling | importer, against this schema | `manifest_schema_invalid` |
| `format` is not `dsh-legacy-assistant-migration-bundle` | importer | `manifest_format` |
| `formatVersion` is not the one this build reads (1) | importer | `manifest_version` |
| `mappingVersion` is not the one this build reads (`dsh-4.5-legacy-v1`) | importer | `mapping_version` |
| the bundle names an instance or epoch instead of `minted_by_importer` | importer | `identity_not_minted` |
| the bundle belongs to another profile | importer | `profile_mismatch` |
| `records.ndjson` / `rejects.ndjson` is a different size than declared | importer | `records_size_mismatch` / `rejects_digest_mismatch` |
| a record's own digest does not match its bytes | importer | `record_digest_mismatch` |
| `bundleId` does not match the record set | importer | `bundle_id_mismatch` |
| a listed blob is unreadable, has the wrong size, or hashes to something else | importer | `blob_missing` / `blob_size_mismatch` / `blob_digest_mismatch` |
| `blobs/sha256/` holds a file the manifest does not list | importer | `blob_unlisted` |
| a wire claims `mint` but carries `verification_evidence`, or a `completed` terminal without a `verificationId` | importer | `verification_evidence_refused` / `completed_without_verification` |

The first three rows are the ones this contract exists for. The rest are the byte-level
integrity the importer recomputes; they are not schema obligations, because a schema
says nothing about whether a digest matches the bytes on disk.

## What the contract deliberately does not freeze

- **`format` / `formatVersion` / `mappingVersion` values.** The schema states their
  shape (a non-empty string; an integer ≥ 1). The accepted values are owned by
  `pet_harness::import::{BUNDLE_FORMAT, BUNDLE_VERSION, MAPPING_VERSION}` and by
  `harness_migration.py`; a `const` here would be a third place to disagree with them.
  A version this build does not read is still fail-closed — by the importer's version
  gate above, which runs immediately after the schema gate.
- **The migrator's own tallies and prose**: `counts`, `idMap`, `unknowns`, `layout`,
  `mapping`, `importer`, `rollback`. They are typed (a tally is a non-negative integer
  or a per-domain object of them; the layouts that name files are strings) but they are
  **not** closed. They grow with the migrator, and the importer reads none of them, so
  refusing a bundle over one of them would trade a real import for a cosmetic one.
  What *is* closed is the envelope: the root, `source`, `identity`, `files`, `blobs` and
  one blob item.
- **`required` lists exactly what the importer reads**, nothing more. A minimal but
  honest manifest (the bundles the Rust tests build by hand) stays valid; a manifest
  that omits one of those members is refused.

## Compatibility

Format version 1 is unchanged by this contract: the migrator writes no member that the
schema does not declare, so every bundle produced before this contract existed is
accepted exactly as before (see `fixtures/import-bundle/accept-full-bundle.json`, which
is that shape). What is new is the refusal of members **outside** the contract, which
previously disappeared silently.

A future format is a new `formatVersion` plus a symmetric change in both the
declaration here and the migrator; it is never a silent addition to version 1.

## Verification

- `contracts/fixtures/import-bundle/*.json` — one case per rule above. Each file carries
  `case`, `schema` (`accept` / `reject`), `why`, and the `manifest` under test; a case
  refused by the importer's version gate instead of the schema carries the expected
  `importer` code.
- `crates/pet-harness/tests/import_bundle_schema.rs` — validates every fixture against
  the compiled schema and asserts the declared outcome.
- `crates/pet-harness/tests/import_bundle.rs` — drives `import_bundle` end to end: an
  unknown member, an unsupported version, a foreign format, a missing manifest and a
  truncated records file are each refused without writing an event.
- `cargo run -p xtask -- check` — the schema file itself must exist and match its
  declaration (`artifact-missing` / `artifact-stale`), and `contracts/schema-manifest.json`
  must declare this contract.
