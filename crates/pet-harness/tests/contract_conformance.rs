//! Contract conformance: the events the harness actually writes are validated
//! against the shipped schemas with a real JSON Schema engine.
//!
//! This is the check that keeps the implementation honest about the wire format:
//! `contracts/events.schema.json`, `contracts/verification.schema.json` and
//! `contracts/ipc.schema.json` are the files the G1 work froze, and they are used
//! here unmodified.

use std::collections::BTreeSet;
use std::path::{Path, PathBuf};
use std::sync::Arc;

use serde_json::{json, Value};

use pet_kernel::canonical::sha256_digest;
use pet_kernel::ports::PermissionMode;
use pet_kernel::{CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, LoopConfig, ProcessVerifier, ScriptedBroker, SharedSteering, TurnControl,
    TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_store::{Store, StoreOptions};

fn contracts_dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .and_then(|path| path.parent())
        .expect("workspace root")
        .join("contracts")
}

fn load_schema(name: &str) -> Value {
    let path = contracts_dir().join(name);
    let text = std::fs::read_to_string(&path)
        .unwrap_or_else(|error| panic!("cannot read {}: {error}", path.display()));
    serde_json::from_str(&text).unwrap_or_else(|error| panic!("{}: {error}", path.display()))
}

fn validator(schema: Value) -> jsonschema::Validator {
    jsonschema::validator_for(&schema)
        .unwrap_or_else(|error| panic!("schema does not compile: {error}"))
}

fn assert_valid(validator: &jsonschema::Validator, instance: &Value, what: &str) {
    let errors: Vec<String> = validator
        .iter_errors(instance)
        .map(|error| format!("{} at {}", error, error.instance_path))
        .collect();
    assert!(
        errors.is_empty(),
        "{what} is not schema-valid:\n{}\ninstance: {}",
        errors.join("\n"),
        serde_json::to_string_pretty(instance).unwrap_or_default()
    );
}

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-conformance-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

#[tokio::test(flavor = "multi_thread")]
async fn every_emitted_event_validates_against_the_events_schema() {
    let root = temp_root("events");
    let workspace = root.join("workspace");
    let file = workspace.join("conformance.txt");
    let content = "conformance content";
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:conformance",
        "instance:conformance",
        1,
    ))
    .expect("store opens");
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.write".to_string(),
            arguments: json!({"path": display(&file), "content": content}),
            delay_ms: None,
        }]),
        ScriptedTurn::text("wrote and verified the file"),
    ])));
    let policy = PolicyConfig::for_workspace(&display(&workspace), 1);
    let runner = TurnRunner::new(
        store.clone(),
        provider,
        pet_tools::registry(&workspace),
        policy,
        Arc::new(ProcessVerifier::new()),
        LoopConfig {
            provider_id: "test-scripted".to_string(),
            model_id: "test-model".to_string(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            ..LoopConfig::default()
        },
    );
    let identity = Identity::new(
        "profile:conformance",
        "instance:conformance",
        1,
        "backend:local-harness",
        "session:conformance",
        "branch:main",
    )
    .with_turn("turn:conformance");
    let payload = json!({"text": "write the file"});
    let dedup = DedupKey::from_identity(&identity, "submission:conformance-1");
    let receipt = match store
        .accept_submission(&dedup, &payload, "receipt:conformance-1", None)
        .expect("accept")
    {
        pet_kernel::AcceptOutcome::New(receipt) => receipt,
        other => panic!("unexpected acceptance: {other:?}"),
    };
    let request = pet_loop::TurnRequest {
        identity: identity.clone(),
        submission_id: "submission:conformance-1".to_string(),
        receipt,
        payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
        intent_kind: pet_kernel::IntentKind::UserMessage,
        source_kind: None,
        host_system: None,
        content: "write the file".to_string(),
        attachments: Vec::new(),
        verification: Some(pet_kernel::VerifySpec {
            mode: pet_kernel::VerifyMode::Command,
            command: vec![
                "cmd".to_string(),
                "/c".to_string(),
                "type".to_string(),
                pet_kernel::paths::native_path(&display(&file)),
            ],
            cwd: workspace.clone(),
            expect_exit_code: 0,
            expect_file: Some(file.clone()),
            expect_digest: Some(sha256_digest(content.as_bytes())),
            artifacts: Vec::new(),
        }),
    };
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(pet_loop::NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    };
    let report = runner.run_turn(request, control).await.expect("turn runs");
    assert_eq!(
        report.terminal_state,
        pet_kernel::TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );

    let events_validator = validator(load_schema("events.schema.json"));
    let events = store
        .read_all_events("session:conformance", "branch:main")
        .expect("events");
    assert!(
        events.len() >= 10,
        "expected a full turn, got {}",
        events.len()
    );
    for event in &events {
        // The published projection is what a subscriber receives, so that is the
        // shape the schema must accept.
        let value = serde_json::to_value(event).expect("event serializes");
        assert_valid(
            &events_validator,
            &value,
            &format!("event {} ({:?})", event.event_id, event.category),
        );
    }

    // The verification record is a separate contract with its own schema.
    let verification_validator = validator(load_schema("verification.schema.json"));
    let verification_event = events
        .iter()
        .find(|event| event.category == pet_kernel::Category::VerificationEvidence)
        .expect("verification evidence");
    let digest = verification_event.payload["verificationResultDigest"]
        .as_str()
        .expect("digest");
    let blob = store.get_blob(digest).expect("verification result blob");
    let result: Value = serde_json::from_slice(&blob).expect("verification result JSON");
    assert_valid(&verification_validator, &result, "verification result");
    assert_eq!(result["verdict"], "verified");
    assert_eq!(result["selfReportUsedAsEvidence"], false);
    assert_eq!(result["verifier"]["independence"], "separate_process");

    let _ = std::fs::remove_dir_all(&root);
}

/// A picture that had to be scaled is still a schema-valid tool result.
///
/// The `media` item is closed (`additionalProperties: false`), so a fact that grows a field
/// without the contract growing with it is a durable event the frozen schema **rejects**.
/// This is the check that keeps "the record says what the copy was" (W21) from being three
/// fields nothing validates: the event below really carries `wireWidth`/`wireHeight` and a
/// `reencode` block, and the schema must accept it.
#[tokio::test]
async fn a_scaled_picture_is_a_schema_valid_tool_result() {
    let root = temp_root("media");
    let workspace = root.join("workspace");
    // 2400×900: past the 2048 edge budget, so the fact is produced by the scaling path.
    let picture = {
        use image::codecs::png::{CompressionType, FilterType, PngEncoder};
        use image::ImageEncoder;
        let mut image = image::RgbImage::new(2400, 900);
        for (x, y, pixel) in image.enumerate_pixels_mut() {
            let band = ((y / 61) ^ (x / 512)) as u8;
            *pixel = image::Rgb([
                band.wrapping_mul(37),
                ((y % 251) as u8).wrapping_add(band),
                (x % 256) as u8 ^ band,
            ]);
        }
        let dynamic = image::DynamicImage::ImageRgb8(image);
        let mut encoded = Vec::new();
        PngEncoder::new_with_quality(&mut encoded, CompressionType::Default, FilterType::Sub)
            .write_image(
                dynamic.as_bytes(),
                dynamic.width(),
                dynamic.height(),
                dynamic.color().into(),
            )
            .expect("encode fixture");
        encoded
    };
    std::fs::write(workspace.join("shot.png"), &picture).expect("picture on disk");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:conformance",
        "instance:conformance",
        1,
    ))
    .expect("store opens");
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.read".to_string(),
            arguments: json!({"path": "shot.png"}),
            delay_ms: None,
        }]),
        ScriptedTurn::text("read the picture"),
    ])));
    let policy = PolicyConfig::for_workspace(&display(&workspace), 1);
    let runner = TurnRunner::new(
        store.clone(),
        provider,
        pet_tools::registry(&workspace),
        policy,
        Arc::new(ProcessVerifier::new()),
        LoopConfig {
            provider_id: "test-scripted".to_string(),
            model_id: "test-model".to_string(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            ..LoopConfig::default()
        },
    );
    let identity = Identity::new(
        "profile:conformance",
        "instance:conformance",
        1,
        "backend:local-harness",
        "session:conformance",
        "branch:main",
    )
    .with_turn("turn:media");
    let payload = json!({"text": "read the picture"});
    let dedup = DedupKey::from_identity(&identity, "submission:conformance-media");
    let receipt = match store
        .accept_submission(&dedup, &payload, "receipt:conformance-media", None)
        .expect("accept")
    {
        pet_kernel::AcceptOutcome::New(receipt) => receipt,
        other => panic!("unexpected acceptance: {other:?}"),
    };
    let argv: Vec<String> = if cfg!(windows) {
        ["cmd", "/c", "exit 0"]
    } else {
        ["sh", "-c", "exit 0"]
    }
    .iter()
    .map(|part| part.to_string())
    .collect();
    let request = pet_loop::TurnRequest {
        identity: identity.clone(),
        submission_id: "submission:conformance-media".to_string(),
        receipt,
        payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
        intent_kind: pet_kernel::IntentKind::UserMessage,
        source_kind: None,
        host_system: None,
        content: "read the picture".to_string(),
        attachments: Vec::new(),
        verification: Some(pet_kernel::VerifySpec {
            mode: pet_kernel::VerifyMode::Command,
            command: argv,
            cwd: workspace.clone(),
            expect_exit_code: 0,
            expect_file: None,
            expect_digest: None,
            artifacts: Vec::new(),
        }),
    };
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(pet_loop::NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    };
    runner.run_turn(request, control).await.expect("turn runs");

    let events_validator = validator(load_schema("events.schema.json"));
    let events = store
        .read_all_events("session:conformance", "branch:main")
        .expect("events");
    for event in &events {
        let value = serde_json::to_value(event).expect("event serializes");
        assert_valid(
            &events_validator,
            &value,
            &format!("event {} ({:?})", event.event_id, event.category),
        );
    }
    // And the fact really is the scaling one — otherwise the validation above would be
    // checking the old shape and proving nothing about the new fields.
    let fact = events
        .iter()
        .find_map(|event| {
            event.payload["media"]
                .as_array()
                .and_then(|media| media.first())
                .cloned()
        })
        .expect("a media fact was recorded");
    assert_eq!(fact["reencode"]["sourceWidth"], json!(2400), "{fact}");
    assert_eq!(fact["reencode"]["sourceHeight"], json!(900), "{fact}");
    assert_eq!(fact["reencode"]["sentWidth"], json!(2048), "{fact}");
    assert_eq!(fact["reencode"]["sentHeight"], json!(768), "{fact}");
    assert_eq!(fact["reencode"]["sourceMime"], json!("image/png"), "{fact}");
    assert!(
        fact["reencode"].get("jpegQuality").is_none(),
        "a scaled PNG that still fits as PNG spends no quality: {fact}"
    );
    assert_eq!(fact["wireWidth"], json!(2048), "{fact}");
    assert_eq!(fact["wireHeight"], json!(768), "{fact}");
    assert_ne!(
        fact["wireSha256"], fact["sha256"],
        "the copy is not the file: {fact}"
    );
    assert!(
        fact.get("dataBase64").is_none(),
        "the durable record holds no bytes: {fact}"
    );

    // The other direction: a fact written before W21 taught the record to state what the
    // copy was must stay valid. `media` is closed, so "the three fields are optional" is a
    // claim the schema has to accept, not one the writer keeps by accident — this is the
    // same event with the pre-W21 item shape, and an older store's records look exactly
    // like it.
    let older_event = events
        .iter()
        .find(|event| event.payload["media"].is_array())
        .expect("the event that recorded the picture");
    let mut older = serde_json::to_value(older_event).expect("event serializes");
    let older_item = older["payload"]["media"][0]
        .as_object_mut()
        .expect("a media item is an object");
    for key in ["wireWidth", "wireHeight", "reencode"] {
        older_item.remove(key);
    }
    assert_valid(
        &events_validator,
        &older,
        "a media fact written before the scaling fields existed",
    );
    // And the closed object is still closed: the three fields being optional is not the
    // same as the item accepting anything. Without this the assertion above would pass
    // just as well under a schema that had been widened instead of declared.
    let mut widened = older.clone();
    widened["payload"]["media"][0]["unstated"] = json!(1);
    assert!(
        !events_validator.is_valid(&widened),
        "a media item that grows a field the contract does not declare must be rejected: {widened}"
    );

    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn the_ipc_result_shapes_validate_against_the_ipc_schema() {
    let schema = load_schema("ipc.schema.json");
    let defs = schema["$defs"].clone();
    let wrap = |reference: &str| {
        json!({
            "$ref": format!("#/$defs/{reference}"),
            "$defs": defs,
        })
    };

    let hello = validator(wrap("helloResult"));
    assert_valid(
        &hello,
        &json!({
            "kind": "hello",
            "protocolVersion": "ipc/1",
            "minProtocolVersion": "ipc/1",
            "maxProtocolVersion": "ipc/1",
            "instanceId": "instance:harness",
            "instanceEpoch": 3,
            "profileId": "profile:local",
            "endpointId": "endpoint:abc",
            "endpointMode": "windows-named-pipe",
            "featuresAccepted": ["durable-stream", "attach-atomic"],
            "featuresRejected": [{"name": "lease", "reason": "not implemented in R1", "wasRequired": false}],
            "limits": serde_json::to_value(pet_rpc::Limits::default()).expect("limits"),
            "serverStartedAt": "2026-01-01T00:00:00.000Z",
            "storeRoot": "D:/harness/store",
            "workspaceRoot": "D:/workspace/report",
            "workspaceId": "ws:9b1f",
            "backendId": "backend:local-harness",
            "connectionId": null,
            "serverPid": 4242,
        }),
        "helloResult",
    );

    let attach = validator(wrap("attachResult"));
    assert_valid(
        &attach,
        &json!({
            "kind": "attach",
            "subscriptionId": "subscription:s1-1",
            "instanceId": "instance:harness",
            "instanceEpoch": 3,
            "highWatermark": 4,
            "replay": {"fromSequence": 1, "toSequence": 4, "events": [], "truncated": null},
            "resumeFrom": 5,
            "displaySnapshot": null,
            "bufferedBytes": 0,
        }),
        "attachResult",
    );

    let cancel = validator(wrap("cancelResult"));
    assert_valid(
        &cancel,
        &json!({
            "kind": "cancel",
            "turnId": "turn:t1",
            "cancelRequested": true,
            "ackSequence": 3,
            "quiescent": false,
        }),
        "cancelResult",
    );

    // A cancel ack that claims quiescence must be rejected by the schema itself.
    let errors: Vec<String> = cancel
        .iter_errors(&json!({
            "kind": "cancel",
            "turnId": "turn:t1",
            "cancelRequested": true,
            "ackSequence": 3,
            "quiescent": true,
        }))
        .map(|error| error.to_string())
        .collect();
    assert!(!errors.is_empty(), "quiescent=true must not validate");

    let submit = validator(wrap("submitResult"));
    assert_valid(
        &submit,
        &json!({
            "kind": "submit",
            "receipt": {
                "receiptId": "receipt:sub1",
                "acceptedSequence": 1,
                "acceptedAt": "2026-01-01T00:00:00.000Z",
                "payloadDigest": sha256_digest(b"payload"),
                "status": "accepted",
            },
            "duplicateOf": null,
        }),
        "submitResult",
    );

    let event_frame = validator(wrap("durableEventFrameParams"));
    assert_valid(
        &event_frame,
        &json!({
            "class": "durable",
            "identity": {
                "profileId": "profile:local",
                "instanceId": "instance:harness",
                "instanceEpoch": 3,
                "backendId": "backend:local-harness",
                "sessionId": "session:s1",
                "branchId": "branch:main",
            },
            "sequence": 1,
            "delivery": "live",
            "envelope": {},
        }),
        "durableEventFrameParams",
    );

    let display = validator(wrap("displayEventFrameParams"));
    assert_valid(
        &display,
        &json!({
            "class": "display",
            "identity": {
                "profileId": "profile:local",
                "instanceId": "instance:harness",
                "instanceEpoch": 3,
                "backendId": "backend:local-harness",
                "sessionId": "session:s1",
                "branchId": "branch:main",
            },
            "stream": "assistant_text",
            "mode": "snapshot",
            "revision": 3,
            "coversFromRevision": 1,
            "text": "hello",
            "textDigest": sha256_digest(b"hello"),
            "complete": true,
            "droppedSinceLast": 2,
        }),
        "displayEventFrameParams",
    );

    let diagnostic = validator(wrap("diagnosticEventFrameParams"));
    assert_valid(
        &diagnostic,
        &json!({
            "class": "diagnostic",
            "identity": {
                "profileId": "profile:local",
                "instanceId": "instance:harness",
                "instanceEpoch": 3,
                "backendId": "backend:local-harness",
                "sessionId": "session:s1",
                "branchId": "branch:main",
            },
            "kind": "progress",
            "percent": 40,
            "droppedSinceLast": 0,
        }),
        "diagnosticEventFrameParams",
    );

    // A diagnostic frame carrying body text must be impossible: that is what makes
    // dropping one unable to lose characters.
    let errors: Vec<String> = diagnostic
        .iter_errors(&json!({
            "class": "diagnostic",
            "identity": {
                "profileId": "profile:local",
                "instanceId": "instance:harness",
                "instanceEpoch": 3,
                "backendId": "backend:local-harness",
                "sessionId": "session:s1",
                "branchId": "branch:main",
            },
            "kind": "log",
            "droppedSinceLast": 0,
            "text": "should not be allowed",
        }))
        .map(|error| error.to_string())
        .collect();
    assert!(!errors.is_empty(), "a diagnostic frame must not carry text");
}

#[test]
fn exact_history_memory_sources_rejects_pagination_fields() {
    let validator = validator(load_schema("ipc.schema.json"));
    let mut frame = json!({
        "jsonrpc": "2.0", "id": "request:memory", "method": "history.memorySources",
        "params": {"identity": {
            "profileId": "profile:test", "backendId": "backend:test",
            "sessionId": "session:test", "branchId": "branch:test",
            "instanceId": "instance:test", "instanceEpoch": 1
        }, "eventId": "event:test"}
    });
    assert_valid(&validator, &frame, "exact read");
    for field in ["beforeSequence", "maxSources"] {
        frame["params"][field] = json!(1);
        assert!(!validator.is_valid(&frame), "eventId must exclude {field}");
        frame["params"].as_object_mut().unwrap().remove(field);
    }
    frame["params"].as_object_mut().unwrap().remove("eventId");
    assert_valid(&validator, &frame, "unpaginated head read");
    frame["params"]["beforeSequence"] = json!(2);
    frame["params"]["maxSources"] = json!(1);
    assert_valid(&validator, &frame, "paged read");
    frame["params"]
        .as_object_mut()
        .unwrap()
        .remove("beforeSequence");
    frame["params"]
        .as_object_mut()
        .unwrap()
        .remove("maxSources");
    frame["params"]["eventId"] = json!("event:retained");
    frame["params"]["sourceCandidate"] = json!({
        "sequence": 70,
        "sourceBranch": "branch:test",
        "text": "SIGNED EXCERPT…",
        "sourceProof": format!("1.70.sha256:{}.{}", "a".repeat(64), "b".repeat(64))
    });
    assert_valid(&validator, &frame, "proof-backed exact read");
    frame["params"].as_object_mut().unwrap().remove("eventId");
    assert!(
        !validator.is_valid(&frame),
        "sourceCandidate requires eventId"
    );
}

/// `task.resume` is on the wire, and its shapes are the ones the shipped schema declares: the
/// parent turn's identity, the child's id and the **new instruction**; the receipt names the
/// child's own session, which is what makes it the same child continued rather than a new one.
///
/// A resume with no prompt would re-run the same job with nothing new to do, so the schema
/// requires it — and it is closed, so a field nobody declared (`model`, say) is refused rather
/// than silently dropped.
#[test]
fn a_task_resume_request_and_receipt_match_the_ipc_schema() {
    let validator = validator(load_schema("ipc.schema.json"));
    let identity = json!({
        "profileId": "profile:test", "instanceId": "instance:test", "instanceEpoch": 1,
        "backendId": "backend:test", "sessionId": "session:test", "branchId": "branch:main",
        "turnId": "turn:test"
    });
    let request = json!({
        "jsonrpc": "2.0", "id": "request:resume", "method": "task.resume",
        "params": {"identity": identity, "taskId": "task:1000-1", "prompt": "把结论写成两行"}
    });
    assert_valid(&validator, &request, "task.resume request");

    let mut without_prompt = request.clone();
    without_prompt["params"]
        .as_object_mut()
        .expect("params")
        .remove("prompt");
    assert!(
        !validator.is_valid(&without_prompt),
        "a resume without a new instruction is refused by the schema"
    );

    let mut undeclared = request.clone();
    undeclared["params"]["model"] = json!("gpt-x");
    assert!(
        !validator.is_valid(&undeclared),
        "a model is not a resume argument: the child's model comes from the row it was spawned with"
    );

    // The round-trip a client sees: `queued` and `status` say the same thing in two spellings,
    // so a view that reads one and a trace that reads the other cannot disagree.
    let mut receipt = json!({
        "kind": "taskResume",
        "taskId": "task:1000-1",
        "parentTurnId": "turn:test",
        "childSessionId": "session:child",
        "status": "queued",
        "queued": true,
    });
    let frame = json!({"jsonrpc": "2.0", "id": "request:resume", "result": receipt.clone()});
    assert_valid(&validator, &frame, "task.resume receipt");
    receipt["status"] = json!("running");
    receipt["queued"] = json!(false);
    let frame = json!({"jsonrpc": "2.0", "id": "request:resume", "result": receipt});
    assert_valid(&validator, &frame, "a running resume's receipt");
}

/// The Harness IPC error frame has one producer (`RpcFault::to_value`) and one schema
/// declaration. Every real frame carries `errorName`; the schema must require it, keep
/// the error object closed, and pair each code with its exact name from the §12 table.
/// This test checks the full field set and the complete code/name table, not one sample.
#[test]
fn the_rpc_error_schema_requires_error_name_and_pairs_it_with_the_code_table() {
    let schema = load_schema("ipc.schema.json");
    let error = &schema["$defs"]["rpcError"]["properties"]["error"];
    assert_eq!(
        error["additionalProperties"],
        json!(false),
        "the error object stays closed; errorName is declared, not an open bag"
    );
    let properties: BTreeSet<&str> = error["properties"]
        .as_object()
        .expect("error properties")
        .keys()
        .map(String::as_str)
        .collect();
    assert_eq!(
        properties,
        BTreeSet::from(["code", "errorName", "message", "data"]),
        "the error frame carries exactly code/errorName/message and optional data"
    );
    let required: BTreeSet<&str> = error["required"]
        .as_array()
        .expect("error required")
        .iter()
        .filter_map(Value::as_str)
        .collect();
    assert_eq!(
        required,
        BTreeSet::from(["code", "errorName", "message"]),
        "errorName is required on every error frame, just like code and message"
    );

    let names: BTreeSet<String> = schema["$defs"]["errorName"]["enum"]
        .as_array()
        .expect("errorName enum")
        .iter()
        .filter_map(Value::as_str)
        .map(str::to_string)
        .collect();
    let codes: BTreeSet<i64> = schema["$defs"]["errorCode"]["enum"]
        .as_array()
        .expect("errorCode enum")
        .iter()
        .filter_map(Value::as_i64)
        .collect();
    assert_eq!(names.len(), codes.len());

    let doc = std::fs::read_to_string(contracts_dir().join("ipc-v1.md"))
        .expect("read contracts/ipc-v1.md");
    let section = doc
        .split("## 12. 错误码")
        .nth(1)
        .expect("§12 error table")
        .split("## 13.")
        .next()
        .expect("§12 ends before §13");
    let mut doc_pairs: Vec<(i64, String)> = Vec::new();
    for line in section.lines() {
        let line = line.trim();
        if !line.starts_with('|') {
            continue;
        }
        let cells: Vec<&str> = line.trim_matches('|').split('|').map(str::trim).collect();
        if cells.len() != 4 {
            continue;
        }
        let Ok(code) = cells[0].trim_matches('`').parse::<i64>() else {
            continue;
        };
        let name = cells[1].trim_matches('`').to_string();
        doc_pairs.push((code, name));
    }
    assert_eq!(
        doc_pairs.len(),
        codes.len(),
        "§12 table and errorCode enum must list the same set of codes"
    );
    let doc_codes: BTreeSet<i64> = doc_pairs.iter().map(|(code, _)| *code).collect();
    let doc_names: BTreeSet<String> = doc_pairs.iter().map(|(_, name)| name.clone()).collect();
    assert_eq!(doc_codes, codes);
    assert_eq!(doc_names, names);

    let pairing: Vec<(i64, String)> = error["allOf"]
        .as_array()
        .expect("code -> errorName pairing")
        .iter()
        .map(|branch| {
            let code = branch["if"]["properties"]["code"]["const"]
                .as_i64()
                .expect("pairing code");
            let name = branch["then"]["properties"]["errorName"]["const"]
                .as_str()
                .expect("pairing name")
                .to_string();
            (code, name)
        })
        .collect();
    let expected: BTreeSet<(i64, String)> = doc_pairs.iter().cloned().collect();
    let actual: BTreeSet<(i64, String)> = pairing.into_iter().collect();
    assert_eq!(
        actual, expected,
        "every error code pairs with its own §12 errorName in the schema"
    );
}

/// The history fixture is the evidence file for `session.list` and `blob.read`, so
/// its frames are checked against the shipped schema rather than trusted: every
/// valid frame must validate as a whole frame, and every invalid frame must be
/// refused for the reason the fixture states.
#[test]
fn the_history_fixture_frames_match_the_ipc_schema() {
    let schema_validator = validator(load_schema("ipc.schema.json"));
    let path = contracts_dir()
        .join("fixtures")
        .join("ipc")
        .join("history-api.json");
    let text = std::fs::read_to_string(&path)
        .unwrap_or_else(|error| panic!("cannot read {}: {error}", path.display()));
    let fixture: Value =
        serde_json::from_str(&text).unwrap_or_else(|error| panic!("{}: {error}", path.display()));

    let valid = fixture["validFrames"]
        .as_array()
        .expect("validFrames must be an array");
    assert!(
        valid.len() >= 8,
        "the fixture lost coverage: {}",
        valid.len()
    );
    for entry in valid {
        assert_valid(
            &schema_validator,
            &entry["frame"],
            entry["caseId"].as_str().unwrap_or("a valid frame"),
        );
    }

    let invalid = fixture["invalidFrames"]
        .as_array()
        .expect("invalidFrames must be an array");
    assert!(
        invalid.len() >= 14,
        "the fixture lost coverage: {}",
        invalid.len()
    );
    for entry in invalid {
        let errors: Vec<String> = schema_validator
            .iter_errors(&entry["frame"])
            .map(|error| error.to_string())
            .collect();
        assert!(
            !errors.is_empty(),
            "{} must be refused by the schema but validated:\n{}",
            entry["caseId"].as_str().unwrap_or("an invalid frame"),
            serde_json::to_string_pretty(&entry["frame"]).unwrap_or_default()
        );
    }
}

/// The execution-usability fixture is the evidence file for "an answered ask runs" and
/// "a shell is asked for its capability, not its directory", so its cases are checked
/// against the shipped permission-case schema rather than trusted. The `invalidCases` are
/// rule-level counter-examples (the schema cannot express "this decided-but-executed
/// nothing"), so they only have to be well-formed and to name the rule they violate.
#[test]
fn the_exec_usability_fixture_matches_the_permission_schema() {
    let schema = load_schema("tool.schema.json");
    let defs = schema["$defs"].clone();
    let case_schema = json!({
        "$ref": "#/$defs/permissionCase",
        "$defs": defs,
    });
    let case_validator = validator(case_schema);
    let path = contracts_dir()
        .join("fixtures")
        .join("permissions")
        .join("exec-usability.json");
    let text = std::fs::read_to_string(&path)
        .unwrap_or_else(|error| panic!("cannot read {}: {error}", path.display()));
    let fixture: Value =
        serde_json::from_str(&text).unwrap_or_else(|error| panic!("{}: {error}", path.display()));

    let valid = fixture["validCases"]
        .as_array()
        .expect("validCases must be an array");
    assert!(
        valid.len() >= 5,
        "the fixture lost coverage: {}",
        valid.len()
    );
    for entry in valid {
        assert_valid(&case_validator, entry, "a valid execution case");
    }

    let invalid = fixture["invalidCases"]
        .as_array()
        .expect("invalidCases must be an array");
    assert!(
        !invalid.is_empty(),
        "the counter-examples that keep this from regressing are missing"
    );
    for entry in invalid {
        assert!(
            entry["ruleId"].as_str().unwrap_or("").starts_with('P'),
            "a counter-example must name the rule it violates: {entry}"
        );
        assert!(
            entry["case"].is_object(),
            "a counter-example must carry the case it rejects: {entry}"
        );
    }
    assert_eq!(
        fixture["execMusts"]["cwd"]["default"], "the turn's workspace",
        "the default working directory is part of the contract"
    );
}

/// Every `PermissionMode` the dispatch can be in must be a value the declaration allows.
/// The declaration used to read `[interactive, yolo, noninteractive]`: `noninteractive` is a
/// spelling no frame can carry, and `auto` was missing entirely — so a non-interactive or auto
/// turn's own `runtime.describe` reply failed the very contract it was built from. The fixture
/// exercised only `interactive`, which is why nothing caught it.
///
/// Driving the enum rather than a hand-written list is the part that matters: the next variant
/// somebody adds fails here until the declaration learns it, instead of shipping and being
/// discovered by a client that could not parse its own runtime.
#[test]
fn every_permission_mode_is_a_declared_value() {
    let schema = load_schema("config.schema.json");
    let allowed: Vec<String> = schema["$defs"]["runtimeDescribe"]["properties"]["permissionMode"]
        ["enum"]
        .as_array()
        .expect("permissionMode is an enum")
        .iter()
        .filter_map(Value::as_str)
        .map(str::to_string)
        .collect();
    for mode in [
        PermissionMode::Interactive,
        PermissionMode::NonInteractive,
        PermissionMode::Auto,
        PermissionMode::Yolo,
    ] {
        let wire = serde_json::to_value(mode).expect("the mode serialises");
        let wire = wire.as_str().expect("a mode is a string on the wire");
        assert!(
            allowed.iter().any(|value| value == wire),
            "the dispatch can be in `{wire}`, and the declaration does not allow it: {allowed:?}"
        );
    }
}

/// Every published schema compiles **on its own**, with no resolver and no network.
///
/// A cross-file `$ref` still generates fine and still passes `xtask check` — the digest only
/// looks at bytes — but a plain JSON Schema validator refuses to load the document at all
/// (`Unretrievable`), so the file a client was told to validate against becomes unusable. That
/// is exactly what `ipc.schema.json` had briefly, and what
/// `external-agent-backend.schema.json` carried unnoticed since G1-4 because nothing had ever
/// validated it. Compiling each schema is the only check that notices.
#[test]
fn every_published_schema_compiles_without_a_resolver() {
    let mut checked = 0usize;
    for entry in std::fs::read_dir(contracts_dir())
        .expect("contracts dir")
        .flatten()
    {
        let path = entry.path();
        let name = path
            .file_name()
            .and_then(|name| name.to_str())
            .unwrap_or_default()
            .to_string();
        if !name.ends_with(".schema.json") {
            continue;
        }
        let text = std::fs::read_to_string(&path)
            .unwrap_or_else(|error| panic!("cannot read {name}: {error}"));
        let schema: Value = serde_json::from_str(&text)
            .unwrap_or_else(|error| panic!("{name} is not JSON: {error}"));
        jsonschema::validator_for(&schema).unwrap_or_else(|error| {
            panic!(
                "{name} does not compile on its own — a cross-file `$ref` makes it unusable \
                 for any client that is not on the network: {error}"
            )
        });
        checked += 1;
    }
    assert!(
        checked >= 10,
        "expected every published schema to be checked; only saw {checked}"
    );
}

/// A `history_invalidated` notice is only actionable when its mode's facts are present.
///
/// The schema used to require only `kind` and `detail`, so a notice that named a mode but
/// omitted the coordinate (or the fact revision) validated and then had to be rejected by
/// the client as malformed. These cases pin the conditional requirements in both
/// directions: each mode's real shape validates, and a shape missing one required fact is
/// refused. A notice of another kind keeps its previous minimal shape.
#[test]
fn a_history_notice_states_the_fields_its_mode_needs() {
    let schema = load_schema("ipc.schema.json");
    let defs = schema["$defs"].clone();
    let notice = validator(json!({"$ref": "#/$defs/serverNoticeNotification", "$defs": defs}));
    let identity = json!({
        "profileId": "profile:local",
        "instanceId": "instance:harness",
        "instanceEpoch": 3,
        "backendId": "backend:local-harness",
        "sessionId": "session:s1",
        "branchId": "branch:main",
    });
    let frame =
        |params: Value| json!({"jsonrpc": "2.0", "method": "server.notice", "params": params});
    let history = |mode: &str| {
        let mut params = json!({
            "kind": "history_invalidated", "version": 1, "mode": mode,
            "identity": identity, "subscriptionId": "subscription:s1-1",
            "detail": "Visible history authority changed",
        });
        params["throughSequence"] = json!(4);
        params["historyVersion"] = json!(7);
        params
    };
    let fact = |mode: &str| {
        json!({
            "kind": "history_invalidated", "version": 1, "mode": mode,
            "identity": identity, "subscriptionId": "subscription:s1-1",
            "throughSequence": 0, "factRevision": 3,
            "factScope": {"kind": "session", "id": "session:s1"},
            "detail": "Fact-memory eligibility changed",
        })
    };
    let rejected = |params: Value, what: &str| {
        let errors: Vec<String> = notice
            .iter_errors(&frame(params))
            .map(|e| e.to_string())
            .collect();
        assert!(!errors.is_empty(), "{what} must be refused by the schema");
    };

    for mode in ["clear", "delete", "recall"] {
        assert_valid(&notice, &frame(history(mode)), &format!("history {mode}"));
    }
    for mode in ["forget", "purge"] {
        assert_valid(&notice, &frame(fact(mode)), &format!("fact {mode}"));
    }
    assert_valid(
        &notice,
        &frame(json!({"kind": "draining", "detail": "server is draining", "closeAfter": true})),
        "a non-history notice keeps its minimal shape",
    );

    // The mode itself is required once the kind is a history boundary.
    let mut no_mode = history("clear");
    no_mode.as_object_mut().expect("params").remove("mode");
    rejected(no_mode, "history_invalidated without mode");

    // clear/delete/recall move the visible coordinate: both ends of it are required.
    let mut no_version = history("clear");
    no_version
        .as_object_mut()
        .expect("params")
        .remove("historyVersion");
    rejected(no_version, "clear without historyVersion");
    let mut no_through = history("recall");
    no_through
        .as_object_mut()
        .expect("params")
        .remove("throughSequence");
    rejected(no_through, "recall without throughSequence");
    let mut no_identity = history("delete");
    no_identity
        .as_object_mut()
        .expect("params")
        .remove("identity");
    rejected(no_identity, "delete without identity");

    // forget/purge change fact eligibility: revision and scope are both required, and the
    // notice must not claim a retired history prefix.
    let mut no_revision = fact("forget");
    no_revision
        .as_object_mut()
        .expect("params")
        .remove("factRevision");
    rejected(no_revision, "forget without factRevision");
    let mut no_scope = fact("purge");
    no_scope
        .as_object_mut()
        .expect("params")
        .remove("factScope");
    rejected(no_scope, "purge without factScope");
    let mut moved_prefix = fact("forget");
    moved_prefix["throughSequence"] = json!(9);
    rejected(moved_prefix, "forget with a retired history prefix");
}

/// A goal card states one acceptance mode, and the schema states the same one.
///
/// The engine has always judged conjunction; a mode it cannot honour is not a value a client
/// may send, so the generated contract must not offer it. This is the wire half of
/// `h0_w35`'s `acceptance_mode_has_one_value_the_engine_and_the_contract_both_state`.
#[test]
fn the_goal_card_declares_only_the_acceptance_mode_the_engine_judges() {
    let schema = load_schema("ipc.schema.json");
    let defs = schema["$defs"].clone();
    let card = validator(json!({"$ref": "#/$defs/goalCard", "$defs": defs}));

    let body = |mode: &str| {
        json!({
            "kind": "goal.card",
            "goalId": "goal:000000000000000000000001",
            "revision": 1,
            "storedRevision": 1,
            "workspaceDigest": null,
            "objective": "get the parser split into two modules",
            "status": "active",
            "decision": "continue",
            "nextAction": "run the verifier",
            "budget": {
                "maxContinuations": 18446744073709551615u64,
                "maxWorkRequests": 18446744073709551615u64,
                "maxActiveMs": 18446744073709551615u64,
            },
            "budgetSpent": {"continuations": 0, "workRequests": 0, "activeMs": 0},
            "uncovered": [],
            "uncoveredFacts": [],
            "completionProposals": 0,
            "consumedTurns": 0,
            "deliveredWindows": [],
            "acceptance": {
                "mode": mode,
                "judge": "local",
                "criteria": [{
                    "id": "check:output",
                    "statement": "the verifier passes",
                    "required": true,
                    "kind": "check",
                    "evidence": {"command": ["checker"], "cwd": ".", "timeoutMs": 1000,
                                 "maxOutputBytes": 4096, "expectedExit": 0},
                    "independence": "machine",
                }],
            },
            "evidence": [],
        })
    };

    let mut local = body("all");
    assert_valid(&card, &local, "goalCard(local)");
    local["acceptance"]["judge"] = json!("evaluator");
    assert_valid(&card, &local, "goalCard(evaluator)");
    local["acceptance"]["judge"] = json!("unknown");
    let errors: Vec<String> = card
        .iter_errors(&local)
        .map(|error| error.to_string())
        .collect();
    assert!(!errors.is_empty(), "unknown judge values must be rejected");
    let errors: Vec<String> = card
        .iter_errors(&body("any"))
        .map(|error| error.to_string())
        .collect();
    assert!(
        !errors.is_empty(),
        "mode `any` must not validate against the declared contract"
    );
}

/// A refused call's `unpaired_synthetic` result is schema-valid with its optional identity
/// fields, and still carries no `tool_call` record or forged `effectClass`.
#[tokio::test(flavor = "multi_thread")]
async fn a_refused_call_result_with_identity_validates_against_the_events_schema() {
    let root = temp_root("refused-identity");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:conformance",
        "instance:conformance",
        1,
    ))
    .expect("store opens");
    let overlong_tool = "x".repeat(200);
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![
            ScriptedToolCall {
                name: "fs.write".to_string(),
                // Missing content: refused at prepare, before a tool_call exists.
                arguments: json!({"path": "src/refused.txt"}),
                delay_ms: None,
            },
            ScriptedToolCall {
                name: overlong_tool.clone(),
                // An unknown tool with an overlong name: the record must truncate it
                // to the schema's 128-char bound instead of failing validation.
                arguments: json!({}),
                delay_ms: None,
            },
        ]),
        ScriptedTurn::text("answered after the refusal"),
    ])));
    let policy = PolicyConfig::for_workspace(&display(&workspace), 1);
    let runner = TurnRunner::new(
        store.clone(),
        provider,
        pet_tools::registry(&workspace),
        policy,
        Arc::new(ProcessVerifier::new()),
        LoopConfig {
            provider_id: "test-scripted".to_string(),
            model_id: "test-model".to_string(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            ..LoopConfig::default()
        },
    );
    let identity = Identity::new(
        "profile:conformance",
        "instance:conformance",
        1,
        "backend:local-harness",
        "session:conformance",
        "branch:main",
    )
    .with_turn("turn:conformance");
    let payload = json!({"text": "write the file"});
    let dedup = DedupKey::from_identity(&identity, "submission:conformance-refused");
    let receipt = match store
        .accept_submission(&dedup, &payload, "receipt:conformance-refused", None)
        .expect("accept")
    {
        pet_kernel::AcceptOutcome::New(receipt) => receipt,
        other => panic!("unexpected acceptance: {other:?}"),
    };
    let request = pet_loop::TurnRequest {
        identity: identity.clone(),
        submission_id: "submission:conformance-refused".to_string(),
        receipt,
        payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
        intent_kind: pet_kernel::IntentKind::UserMessage,
        source_kind: None,
        host_system: None,
        content: "write the file".to_string(),
        attachments: Vec::new(),
        verification: None,
    };
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(pet_loop::NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    };
    runner.run_turn(request, control).await.expect("turn runs");

    let events_validator = validator(load_schema("events.schema.json"));
    let events = store
        .read_all_events("session:conformance", "branch:main")
        .expect("events");
    let results: Vec<_> = events
        .iter()
        .filter(|event| event.category == pet_kernel::Category::ToolResult)
        .collect();
    assert_eq!(results.len(), 2, "two refused calls, two synthetic results");
    let result = &results[0];
    assert_eq!(result.payload["pairState"], json!("unpaired_synthetic"));
    assert_eq!(result.payload["outcome"], json!("not_started"));
    assert_eq!(result.payload["errorClass"], json!("invalid_input"));
    assert_eq!(result.payload["toolName"], json!("fs.write"));
    assert_eq!(result.payload["target"]["targetKind"], json!("file"));
    assert_eq!(
        result.payload["target"]["normalizedTarget"],
        json!("src/refused.txt")
    );
    let overlong = &results[1];
    assert_eq!(overlong.payload["pairState"], json!("unpaired_synthetic"));
    assert_eq!(overlong.payload["outcome"], json!("not_started"));
    assert_eq!(overlong.payload["errorClass"], json!("invalid_input"));
    assert_eq!(
        overlong.payload["toolName"]
            .as_str()
            .map(str::chars)
            .map(Iterator::count),
        Some(128),
        "an overlong tool name is char-safe truncated to the schema limit: {}",
        overlong.payload["toolName"]
    );
    assert!(overlong.payload.get("target").is_none());
    assert!(
        !events
            .iter()
            .any(|event| event.category == pet_kernel::Category::ToolCall),
        "a refused call writes no tool_call record"
    );
    for event in &events {
        let value = serde_json::to_value(event).expect("event serializes");
        assert_valid(
            &events_validator,
            &value,
            &format!("event {} ({:?})", event.event_id, event.category),
        );
    }
    let _ = std::fs::remove_dir_all(&root);
}
