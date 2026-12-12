//! Emission invariants for the pet-types declarations.

use pet_types::{all_contracts, canonicalize, emit, schema_artifacts, types_module};

/// Runs the assertions on a worker with 8 MiB of stack.
///
/// The published `ipc` declaration grew from 22 result branches to 57 across the 2026-11-18
/// batches, and emitting / canonicalising the whole document recurses with the schema's own
/// shape. Measured: libtest's default 2 MiB worker overflows, **4 MiB passes**, and the main
/// thread (8 MiB) — which is what runs `xtask generate` — has room to spare, so nothing in
/// production is at risk. Raising the worker's stack here keeps these invariants checked
/// instead of dropping them; a test that cannot run is a test that was deleted with extra
/// steps.
fn on_worker(assertions: impl FnOnce() + Send + 'static) {
    std::thread::Builder::new()
        .stack_size(8 * 1024 * 1024)
        .spawn(assertions)
        .expect("spawn the assertion worker")
        .join()
        .expect("the assertions ran to completion");
}

#[test]
fn every_contract_declares_identity_and_defs() {
    on_worker(|| {
        for contract in all_contracts() {
            let node = (contract.build)();
            let id = node.id.clone().unwrap_or_default();
            assert!(
                id.ends_with(contract.schema_file),
                "{}: $id {id:?} must name {}",
                contract.id,
                contract.schema_file
            );
            assert!(
                node.title.as_deref().is_some_and(|title| !title.is_empty()),
                "{}: needs a title",
                contract.id
            );
            assert!(
                node.defs.as_ref().is_some_and(|defs| !defs.is_empty()),
                "{}: needs $defs",
                contract.id
            );
            assert!(
                node.schema_uri.as_deref() == Some(pet_types::schema::JSON_SCHEMA_2020_12),
                "{}: must declare draft 2020-12",
                contract.id
            );
        }
    });
}

#[test]
fn emitted_documents_are_valid_json_with_stable_semantics() {
    on_worker(|| {
        for (file, text) in schema_artifacts() {
            let parsed: serde_json::Value =
                serde_json::from_str(&text).unwrap_or_else(|error| panic!("{file}: {error}"));
            assert!(parsed.is_object(), "{file}: root must be an object");
            assert!(text.ends_with('\n'), "{file}: needs a trailing newline");
            assert!(!text.contains('\r'), "{file}: must use LF line endings");
        }
    });
}

#[test]
fn emission_is_byte_stable_across_runs() {
    on_worker(|| {
        let first = schema_artifacts();
        let second = schema_artifacts();
        assert_eq!(first, second, "two emissions must be identical");
        assert_eq!(types_module(), types_module());
    });
}

#[test]
fn canonical_form_ignores_whitespace() {
    on_worker(|| {
        for contract in all_contracts() {
            let node = (contract.build)();
            let text = emit(&node);
            let parsed: serde_json::Value = serde_json::from_str(&text).unwrap();
            let from_file = pet_types::canonicalize_value(&parsed);
            assert_eq!(
                canonicalize(&node),
                from_file,
                "{}: canonical form must round-trip",
                contract.id
            );
        }
    });
}

#[test]
fn typed_stub_covers_every_contract() {
    on_worker(|| {
        let module = types_module();
        for contract in all_contracts() {
            assert!(
                module.contains(&format!("# --- {}: ", contract.id)),
                "{}: stub section missing",
                contract.id
            );
            let prefix = pet_types::emit_python::pascal(contract.id);
            assert!(
                module.contains(&format!("{prefix}Root: TypeAlias"))
                    || module.contains(&format!("class {prefix}Root(TypedDict)")),
                "{}: root type missing",
                contract.id
            );
        }
        assert!(!module.contains("TODO"), "stub must not ship placeholders");
    });
}
