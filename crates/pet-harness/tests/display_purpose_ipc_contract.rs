//! The `purpose` field a display frame carries, checked against `contracts/ipc.schema.json`.
//!
//! The gap it closes: `stream` says which half of a model reply the bytes are, never whose
//! words they are. A turn that compacts its history asks the model to summarise the cut, and
//! that summary arrived as `assistant_text` like any answer — so a client accumulating
//! `assistant_text` deltas into the assistant body showed the summariser's words as the
//! agent's own, and then compared that draft with the durable body (which never contained a
//! summary) and reported a mismatch on every turn that compacted.
//!
//! Two properties are pinned here, and the second is the one that matters for old data:
//!
//! 1. both values are valid frames and any other value is not (the enum is closed, so a
//!    client can key on it without a fallback guess);
//! 2. a frame **without** the field is still valid, and the contract states that absent
//!    means `answer`. A field that defaulted to `compactionSummary` would make every frame
//!    recorded before it existed drop real body text — a silent loss, worse than the leak it
//!    fixes.

use std::path::PathBuf;

use serde_json::{json, Value};

fn contracts_dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .and_then(|path| path.parent())
        .expect("workspace root")
        .join("contracts")
}

fn ipc_schema() -> Value {
    let path = contracts_dir().join("ipc.schema.json");
    let text = std::fs::read_to_string(&path)
        .unwrap_or_else(|error| panic!("cannot read {}: {error}", path.display()));
    serde_json::from_str(&text)
        .unwrap_or_else(|error| panic!("{} is not JSON: {error}", path.display()))
}

/// The frame `pet-rpc` writes for one display update (`server.rs`, the display lane writer).
fn display_frame(purpose: Option<&str>) -> Value {
    let text = "The report is regenerated and the test suite passes.";
    let mut params = json!({
        "class": "display",
        "identity": {
            "profileId": "profile:p1",
            "instanceId": "instance:i1",
            "instanceEpoch": 7,
            "backendId": "backend:local-harness",
            "sessionId": "session:s1",
            "branchId": "branch:b1",
            "turnId": "turn:t1"
        },
        "stream": "assistant_text",
        "mode": "delta",
        "revision": 1,
        "coversFromRevision": 1,
        "text": text,
        "textDigest": Value::String(pet_kernel::canonical::sha256_digest(text.as_bytes())),
        "complete": false,
        "droppedSinceLast": 0,
    });
    if let Some(purpose) = purpose {
        params["purpose"] = json!(purpose);
    }
    json!({"jsonrpc": "2.0", "method": "event", "params": params})
}

fn errors_of(validator: &jsonschema::Validator, frame: &Value) -> Vec<String> {
    validator
        .iter_errors(frame)
        .map(|error| format!("{error} at {}", error.instance_path))
        .collect()
}

#[test]
fn a_display_frame_states_its_purpose_and_an_older_frame_still_reads_as_an_answer() {
    let schema = ipc_schema();
    let validator = jsonschema::validator_for(&schema).expect("the ipc schema compiles");

    for purpose in ["answer", "compactionSummary"] {
        let frame = display_frame(Some(purpose));
        let errors = errors_of(&validator, &frame);
        assert!(
            errors.is_empty(),
            "a {purpose} display frame is refused by the published contract: {errors:?}"
        );
    }

    // The declaration, not just the frames: which values exist, which is the default, and
    // whether an old frame is still legal.
    let def = &schema["$defs"]["displayEventFrameParams"];
    let properties = def["properties"]
        .as_object()
        .unwrap_or_else(|| panic!("displayEventFrameParams has no properties: {def}"));
    let purpose = properties
        .get("purpose")
        .unwrap_or_else(|| panic!("a display frame declares no purpose: {def}"));
    assert_eq!(
        purpose["enum"],
        json!(["answer", "compactionSummary"]),
        "the purpose enum is what a client keys on, so it is closed and exactly these two"
    );
    assert_eq!(
        purpose["default"],
        json!("answer"),
        "absent must mean `answer`: reading an old frame as a summary drops real body text"
    );
    let required: Vec<&str> = def["required"]
        .as_array()
        .expect("required list")
        .iter()
        .filter_map(Value::as_str)
        .collect();
    assert!(
        !required.contains(&"purpose"),
        "requiring the field would invalidate every frame recorded before it existed: {required:?}"
    );
    let old = display_frame(None);
    let errors = errors_of(&validator, &old);
    assert!(
        errors.is_empty(),
        "a frame without the field must stay valid, or old logs stop being readable: {errors:?}"
    );
}

#[test]
fn an_unknown_purpose_is_not_a_display_frame() {
    let validator = jsonschema::validator_for(&ipc_schema()).expect("the ipc schema compiles");
    for unknown in ["summary", "Answer", "assistant_text"] {
        let frame = display_frame(Some(unknown));
        assert!(
            !errors_of(&validator, &frame).is_empty(),
            "{unknown:?} is not one of the declared purposes, so the contract must refuse it \
             rather than let a client guess what it means: {frame}"
        );
    }
}
