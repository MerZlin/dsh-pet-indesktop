//! Contract manifest: the machine-readable inventory that `xtask check`
//! cross-checks against the filesystem (contracts, fixtures, documents).

use serde_json::{json, Map, Value};

use crate::schema::JSON_SCHEMA_2020_12;

pub const MANIFEST_FILE: &str = "schema-manifest.json";

pub struct ContractArtifact {
    pub id: &'static str,
    pub schema_file: &'static str,
    pub title: String,
    pub schema_sha256: String,
    pub canonical_sha256: String,
    pub fixture_categories: Vec<&'static str>,
    pub docs: Vec<&'static str>,
    pub source_file: &'static str,
}

/// Renders `contracts/schema-manifest.json`.
///
/// `fixtures` is `(category, sorted file names)` for every category found on
/// disk; `docs` is the accepted markdown documents present in `contracts/`.
pub fn render(
    artifacts: &[ContractArtifact],
    fixtures: &[(String, Vec<String>)],
    docs: &[String],
) -> String {
    let mut contracts = Vec::new();
    for artifact in artifacts {
        contracts.push(json!({
            "id": artifact.id,
            "schemaFile": artifact.schema_file,
            "title": artifact.title,
            "sourceFile": artifact.source_file,
            "schemaSha256": artifact.schema_sha256,
            "canonicalSha256": artifact.canonical_sha256,
            "fixtureCategories": artifact.fixture_categories,
            "docs": artifact.docs,
        }));
    }

    let mut by_category = Map::new();
    let mut total = 0usize;
    for (category, files) in fixtures {
        total += files.len();
        by_category.insert(category.clone(), json!(files));
    }

    let document = json!({
        "generator": "cargo run -p xtask -- generate",
        "schemaDialect": JSON_SCHEMA_2020_12,
        "contracts": contracts,
        "fixtures": {
            "totalFiles": total,
            "byCategory": Value::Object(by_category),
        },
        "docs": docs,
    });

    let mut text = serde_json::to_string_pretty(&document).expect("manifest serializes");
    text.push('\n');
    text
}
