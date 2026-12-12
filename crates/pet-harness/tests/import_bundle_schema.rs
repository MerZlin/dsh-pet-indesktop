//! The `import-bundle` contract, exercised through the fixtures it ships with.
//!
//! The validated schema is the artifact the importer compiles into the binary
//! (`pet_harness::import::IMPORT_BUNDLE_SCHEMA`), not a copy of it: a fixture that
//! drifts from the contract fails here, and so does a contract that stops refusing
//! what it used to refuse. This is the machine check behind the fail-closed rules in
//! `contracts/import-bundle.md`: unknown members, unaccepted spellings and corrupt
//! shapes are refused by the schema, while a version this build does not read is
//! refused by the importer's version gate (covered in `tests/import_bundle.rs`).

use std::path::{Path, PathBuf};

use serde_json::Value;

fn fixtures_dir() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("..")
        .join("..")
        .join("contracts")
        .join("fixtures")
        .join("import-bundle")
}

fn schema() -> Value {
    serde_json::from_str(pet_harness::import::IMPORT_BUNDLE_SCHEMA)
        .expect("the generated import-bundle schema is valid JSON")
}

fn validator() -> jsonschema::Validator {
    jsonschema::validator_for(&schema()).expect("the generated import-bundle schema compiles")
}

fn fixture_paths() -> Vec<PathBuf> {
    let dir = fixtures_dir();
    let mut paths: Vec<PathBuf> = std::fs::read_dir(&dir)
        .unwrap_or_else(|error| panic!("{}: {error}", dir.display()))
        .filter_map(Result::ok)
        .map(|entry| entry.path())
        .filter(|path| path.extension().and_then(|extension| extension.to_str()) == Some("json"))
        .collect();
    paths.sort();
    paths
}

#[test]
fn every_import_bundle_fixture_matches_its_declared_outcome() {
    let paths = fixture_paths();
    assert!(
        paths.len() >= 10,
        "the contract ships one case per fail-closed rule, found {}",
        paths.len()
    );

    let validator = validator();
    let mut accepted = 0;
    let mut refused = 0;
    for path in paths {
        let text = std::fs::read_to_string(&path)
            .unwrap_or_else(|error| panic!("{}: {error}", path.display()));
        let case: Value = serde_json::from_str(&text)
            .unwrap_or_else(|error| panic!("{}: {error}", path.display()));
        let expected = case
            .get("schema")
            .and_then(Value::as_str)
            .unwrap_or_else(|| panic!("{}: no `schema` outcome", path.display()));
        let manifest = case
            .get("manifest")
            .unwrap_or_else(|| panic!("{}: no `manifest` to validate", path.display()));
        let errors: Vec<String> = validator
            .iter_errors(manifest)
            .map(|error| format!("{error} at {}", error.instance_path))
            .collect();
        match expected {
            "accept" => {
                assert!(
                    errors.is_empty(),
                    "{}: the contract must accept this manifest, got {errors:?}",
                    path.display()
                );
                accepted += 1;
            }
            "reject" => {
                assert!(
                    !errors.is_empty(),
                    "{}: the contract must refuse this manifest, but it validated",
                    path.display()
                );
                refused += 1;
            }
            other => panic!("{}: unknown outcome {other:?}", path.display()),
        }
    }
    assert!(accepted >= 3, "accepting cases: {accepted}");
    assert!(refused >= 6, "refusing cases: {refused}");
}

#[test]
fn the_manifest_contract_closes_its_envelope_and_requires_what_the_importer_reads() {
    let schema = schema();
    assert_eq!(
        schema["additionalProperties"],
        Value::Bool(false),
        "an unknown root member must be refused, not dropped"
    );
    let required: Vec<&str> = schema["required"]
        .as_array()
        .expect("the contract declares required members")
        .iter()
        .filter_map(Value::as_str)
        .collect();
    for member in [
        "format",
        "formatVersion",
        "bundleId",
        "mappingVersion",
        "source",
        "identity",
        "files",
        "blobs",
    ] {
        assert!(
            required.contains(&member),
            "the contract must require {member}: the importer reads it"
        );
    }
    for closed in ["source", "identity", "files", "blobs"] {
        assert_eq!(
            schema["properties"][closed]["additionalProperties"],
            Value::Bool(false),
            "{closed} must be closed: it decides which profile and which bytes an import uses"
        );
    }
    assert!(
        schema["properties"]["counts"].get("additionalProperties") != Some(&Value::Bool(false)),
        "the migrator's own tallies stay open: the importer reads none of them"
    );
}
