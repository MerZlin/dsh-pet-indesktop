//! The G1 contract gates, exercised through the real `xtask` binary on
//! throwaway trees.
//!
//! Every negative test starts from a tree that is proven green first, so a
//! failure can only come from the mutation it performs.

mod support;

use support::{stdout, TempTree};

fn generated_tree(label: &str) -> TempTree {
    let tree = TempTree::new(label);
    tree.copy_sources();
    let output = tree.xtask(&["generate"]);
    assert!(
        output.status.success(),
        "generate must succeed on a source-only tree: {}",
        stdout(&output)
    );
    assert_check_passes(&tree);
    tree
}

fn generated_tree_with_petcore(label: &str) -> TempTree {
    let tree = TempTree::new(label);
    tree.copy_sources();
    let output = tree.xtask_with_petcore(&["generate"]);
    assert!(
        output.status.success(),
        "generate must succeed on a source-only tree: {}",
        stdout(&output)
    );
    assert_check_passes_with_petcore(&tree);
    tree
}

fn assert_check_passes(tree: &TempTree) {
    let output = tree.xtask(&["check"]);
    assert!(
        output.status.success(),
        "check must pass: {}",
        stdout(&output)
    );
}

fn assert_check_passes_with_petcore(tree: &TempTree) {
    let output = tree.xtask_with_petcore(&["check"]);
    assert!(
        output.status.success(),
        "check must pass: {}",
        stdout(&output)
    );
}

fn assert_check_fails_with(tree: &TempTree, code: &str) {
    let output = tree.xtask(&["check"]);
    let text = stdout(&output);
    assert!(!output.status.success(), "check must fail, got: {text}");
    assert!(
        text.contains(code),
        "check must report {code:?}, got: {text}"
    );
}

fn assert_check_fails_with_petcore(tree: &TempTree, code: &str) {
    let output = tree.xtask_with_petcore(&["check"]);
    let text = stdout(&output);
    assert!(!output.status.success(), "check must fail, got: {text}");
    assert!(
        text.contains(code),
        "check must report {code:?}, got: {text}"
    );
}

#[test]
fn check_rejects_one_character_of_model_contract_drift() {
    let tree = generated_tree("model-contract-drift");
    let no_write = tree.xtask(&["snapshots"]);
    assert_eq!(no_write.status.code(), Some(2), "{}", stdout(&no_write));
    let write = tree.xtask(&["snapshots", "--write"]);
    assert!(
        write.status.success(),
        "explicit snapshot refresh: {}",
        stdout(&write)
    );
    assert_check_passes(&tree);

    let tools = "contracts/tool-schemas.expected.json";
    let original = tree.read(tools);
    let mut schemas: serde_json::Value = serde_json::from_str(&original).unwrap();
    let description = schemas[0]["description"].as_str().unwrap();
    schemas[0]["description"] = format!("{description}!").into();
    tree.write(
        tools,
        &format!("{}\n", serde_json::to_string_pretty(&schemas).unwrap()),
    );
    let name = schemas[0]["name"].as_str().unwrap();
    assert_check_fails_with(&tree, &format!("{name}/description"));
    let mut nested: serde_json::Value = serde_json::from_str(&original).unwrap();
    nested[0]["parameters"]["type"] = "array".into();
    tree.write(
        tools,
        &format!("{}\n", serde_json::to_string_pretty(&nested).unwrap()),
    );
    assert_check_fails_with(&tree, &format!("{name}/parameters/type"));
    tree.write(tools, "");
    assert_check_fails_with(&tree, "invalid tool snapshot");
    tree.write(tools, &original);

    let prompt = "contracts/system-prompt.expected.md";
    let original = tree.read(prompt);
    tree.write(
        prompt,
        &original.replacen("# Harness working rules", "# Harness working rule!", 1),
    );
    assert_check_fails_with(&tree, "system-prompt.expected.md:1");
    tree.write(prompt, &original);
    assert_check_passes(&tree);
}

#[test]
fn source_only_tree_generates_and_passes() {
    let tree = generated_tree("clean");
    let contracts = tree.generated_contracts();
    // One schema file per registered contract, plus the manifest — derived, never typed.
    // It was a literal `10` with the message "nine schemas plus the manifest", so when the
    // tenth contract (`config`, W14-CONFIG-WIRE) was registered this gate went red for a
    // reason that had nothing to do with the tree being wrong. Deriving the number keeps
    // the same strength: a *stray* extra artifact still breaks the equality below, and the
    // per-contract loop still proves every declared schema is really there.
    let expected = pet_types::all_contracts().len() + 1;
    assert_eq!(
        contracts.len(),
        expected,
        "expected one schema per registered contract plus the manifest ({expected}), got {contracts:?}"
    );
    for contract in pet_types::all_contracts() {
        assert!(
            contracts.contains(&contract.schema_file.to_string()),
            "{}: schema file missing",
            contract.id
        );
    }
    assert!(contracts.contains(&"schema-manifest.json".to_string()));
}

#[test]
fn the_contract_manifest_declares_the_import_bundle_contract() {
    // `generate` alone, not `generated_tree`: this asserts what the generation chain
    // emits for one contract, and stays meaningful whether or not the tree around it
    // is otherwise green.
    let tree = TempTree::new("import-bundle-declared");
    tree.copy_sources();
    let output = tree.xtask(&["generate"]);
    assert!(output.status.success(), "generate: {}", stdout(&output));

    let manifest: serde_json::Value =
        serde_json::from_str(&tree.read("contracts/schema-manifest.json"))
            .expect("schema-manifest.json parses");
    let entry = manifest["contracts"]
        .as_array()
        .expect("contracts is an array")
        .iter()
        .find(|entry| entry["id"] == "import-bundle")
        .expect("import-bundle must be registered in the contract manifest");
    assert_eq!(entry["schemaFile"], "import-bundle.schema.json");
    assert_eq!(
        entry["sourceFile"],
        "crates/pet-types/src/contracts/import_bundle.rs"
    );

    // The artifact itself: generated from the declaration, and closed, so an unknown
    // manifest member is a refusal rather than a field the importer drops.
    let schema: serde_json::Value =
        serde_json::from_str(&tree.read("contracts/import-bundle.schema.json"))
            .expect("import-bundle.schema.json parses");
    assert_eq!(
        schema["additionalProperties"],
        serde_json::Value::Bool(false),
        "the manifest envelope must be closed"
    );

    assert!(
        manifest["fixtures"]["byCategory"]["import-bundle"]
            .as_array()
            .is_some_and(|cases| !cases.is_empty()),
        "the contract ships the cases that prove each refusal"
    );
}

#[test]
fn deleted_artifacts_are_restored_byte_identically() {
    let tree = generated_tree("restore");
    let before: Vec<(String, String)> = tree
        .generated_contracts()
        .into_iter()
        .map(|name| {
            let text = tree.read(&format!("contracts/{name}"));
            (name, text)
        })
        .collect();

    for (name, _) in &before {
        std::fs::remove_file(tree.path(&format!("contracts/{name}"))).expect("remove artifact");
    }
    assert_check_fails_with(&tree, "artifact-missing");

    let output = tree.xtask(&["generate"]);
    assert!(output.status.success(), "regenerate: {}", stdout(&output));
    for (name, text) in &before {
        assert_eq!(
            &tree.read(&format!("contracts/{name}")),
            text,
            "regenerating {name} must reproduce the same bytes"
        );
    }
    assert_check_passes(&tree);
}

#[test]
fn hand_edited_schema_is_red() {
    let tree = generated_tree("hand-edit-schema");
    let path = "contracts/identity.schema.json";
    let original = tree.read(path);
    let edited = original.replacen("\"const\": \"accepted\"", "\"const\": \"accepted_typo\"", 1);
    assert_ne!(original, edited, "the edit must actually change the file");
    tree.write(path, &edited);
    assert_check_fails_with(&tree, "artifact-stale");
}

#[test]
fn semantically_neutral_hand_edit_is_still_red() {
    // Re-indenting a generated file changes no meaning, but the artifact is not
    // the generator's output any more, so the freshness gate must catch it.
    let tree = generated_tree("hand-edit-whitespace");
    let path = "contracts/verification.schema.json";
    let original = tree.read(path);
    tree.write(path, &original.replace("  ", "   "));
    assert_check_fails_with(&tree, "artifact-stale");
}

#[test]
fn hand_edited_python_stub_is_red() {
    let tree = generated_tree_with_petcore("hand-edit-stub");
    let path = tree
        .petcore
        .join("petcore")
        .join("harness_client")
        .join("types.py");
    let stub = std::fs::read_to_string(&path).expect("stub generated");
    std::fs::write(&path, format!("{stub}\n# hand edit\n")).expect("edit stub");
    assert_check_fails_with_petcore(&tree, "artifact-stale");
}

#[test]
fn deleted_python_stub_is_red() {
    let tree = generated_tree_with_petcore("deleted-stub");
    let path = tree
        .petcore
        .join("petcore")
        .join("harness_client")
        .join("types.py");
    std::fs::remove_file(&path).expect("remove stub");
    assert_check_fails_with_petcore(&tree, "artifact-missing");
}

#[test]
fn python_stub_is_regenerated_for_an_empty_harness_client_dir() {
    let tree = TempTree::new("empty-stub");
    tree.copy_sources();
    let client = tree.petcore.join("petcore").join("harness_client");
    assert_eq!(
        std::fs::read_dir(&client).expect("dir").count(),
        0,
        "the stub directory starts empty"
    );
    let output = tree.xtask_with_petcore(&["generate"]);
    assert!(output.status.success(), "generate: {}", stdout(&output));
    let mut names: Vec<String> = std::fs::read_dir(&client)
        .expect("dir")
        .filter_map(|entry| entry.ok())
        .map(|entry| entry.file_name().to_string_lossy().to_string())
        .collect();
    names.sort();
    assert_eq!(
        names,
        vec![
            "__init__.py".to_string(),
            "_generated_manifest.json".to_string(),
            "types.py".to_string()
        ]
    );
    let module = std::fs::read_to_string(client.join("types.py")).expect("types.py");
    assert!(
        module.contains("class IdentityAcceptanceReceipt(TypedDict):"),
        "stub must carry typed classes"
    );
    assert_check_passes_with_petcore(&tree);
}

#[test]
fn invalid_fixture_json_is_red() {
    let tree = generated_tree("bad-fixture");
    tree.write(
        "contracts/fixtures/identity/canonical-digests.json",
        "{ not json",
    );
    assert_check_fails_with(&tree, "fixture-parse");
}

#[test]
fn missing_fixture_file_is_red() {
    let tree = generated_tree("missing-fixture");
    std::fs::remove_file(tree.path("contracts/fixtures/identity/replay-same.json"))
        .expect("remove fixture");
    assert_check_fails_with(&tree, "artifact-stale");
}

#[test]
fn unregistered_contract_file_is_red() {
    let tree = generated_tree("extra-contract");
    tree.write("contracts/unregistered.schema.json", "{}\n");
    assert_check_fails_with(&tree, "contract-unregistered");
}

#[test]
fn unregistered_fixture_category_is_red() {
    let tree = generated_tree("extra-fixture-category");
    tree.write("contracts/fixtures/adhoc/one.json", "{}\n");
    assert_check_fails_with(&tree, "fixture-category-unregistered");
}

#[test]
fn missing_documented_contract_file_is_red() {
    let tree = generated_tree("missing-doc");
    std::fs::remove_file(tree.path("contracts/ipc-v1.md")).expect("remove doc");
    assert_check_fails_with(&tree, "doc-missing");
}

#[test]
fn forbidden_crate_dependency_is_red() {
    let tree = generated_tree("forbidden-edge");
    tree.write(
        "crates/pet-kernel/Cargo.toml",
        "[package]\nname = \"pet-kernel\"\nversion = \"0.1.0\"\nedition = \"2021\"\n\n[dependencies]\npet-types = { path = \"../pet-types\" }\npet-tools = { path = \"../pet-tools\" }\n",
    );
    tree.write(
        "crates/pet-tools/Cargo.toml",
        "[package]\nname = \"pet-tools\"\nversion = \"0.1.0\"\nedition = \"2021\"\n",
    );
    assert_check_fails_with(&tree, "dependency-forbidden");
}

#[test]
fn unregistered_crate_dependency_is_red() {
    let tree = generated_tree("unregistered-edge");
    tree.write(
        "crates/pet-loop/Cargo.toml",
        "[package]\nname = \"pet-loop\"\nversion = \"0.1.0\"\nedition = \"2021\"\n\n[dependencies]\npet-types = { path = \"../pet-types\" }\n",
    );
    assert_check_fails_with(&tree, "dependency-unregistered");
}

#[test]
fn declaration_that_embeds_json_is_red() {
    let tree = generated_tree("embedded-json");
    tree.write(
        "crates/pet-types/src/contracts/identity.rs",
        "pub fn build() -> crate::schema::Node {\n    let _raw = include_str!(\"../../../../contracts/identity.schema.json\");\n    crate::schema::Node::default()\n}\n",
    );
    assert_check_fails_with(&tree, "declaration-embeds-json");
}

#[test]
fn frozen_semantics_mismatch_is_red() {
    let tree = generated_tree("baseline");
    let path = "crates/pet-types/baseline/contracts-semantic-baseline.json";
    let text = tree.read(path);
    let edited = text.replacen("\"canonicalSha256\": \"", "\"canonicalSha256\": \"0000", 1);
    assert_ne!(text, edited);
    tree.write(path, &edited);
    assert_check_fails_with(&tree, "baseline-semantics-changed");
}

#[test]
fn generation_is_deterministic() {
    let tree = generated_tree("determinism");
    let first = tree.read("contracts/tool.schema.json");
    let output = tree.xtask(&["generate"]);
    assert!(output.status.success(), "regenerate: {}", stdout(&output));
    let second = tree.read("contracts/tool.schema.json");
    assert_eq!(first, second, "generation must be byte-stable");
}

#[test]
fn relocated_cwd_check_uses_current_tree() {
    let tree = generated_tree("relocated-cwd");
    tree.write("contracts/identity.schema.json", "{}\n");
    let output = std::process::Command::new(env!("CARGO_BIN_EXE_xtask"))
        .arg("check")
        .current_dir(&tree.root)
        .output()
        .expect("run xtask from relocated cwd");
    let text = stdout(&output);
    assert!(
        !output.status.success(),
        "stale current tree must fail: {text}"
    );
    assert!(text.contains("artifact-stale"), "wrong failure: {text}");
    assert!(
        text.contains(&tree.root.to_string_lossy().to_string()),
        "check must report the current tree path: {text}"
    );
}
