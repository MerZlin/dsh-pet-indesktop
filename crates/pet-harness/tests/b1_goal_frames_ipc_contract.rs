//! B1 (goal half): the `goal.*` frames a real harness sends, checked against
//! `contracts/ipc.schema.json`.
//!
//! Nine methods, and the shapes are not uniform: `goal.read` carries the card **without**
//! `accepted` because a read is not an admission, the five yes/no methods carry it, and each
//! of `update` / `pause` / `resume` splits into accepted / refused / revision-conflict — where
//! the conflict shape is its own because the caller needs `storedRevision` to retry.
//!
//! The real frame below is `goal.list`, which a fresh store answers immediately. The rest are
//! pinned at the shape level: reaching `goal.create`'s acceptance needs a model turn to
//! produce the goal, and a seed written straight into the store would be the test asserting
//! its own fixture rather than the handler's output.

#![cfg(windows)]

use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};

use pet_harness::{Harness, HarnessConfig};

const PROFILE: &str = "profile:goalframes";
const INSTANCE: &str = "instance:goalframes";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-harness-goal-frames-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn contracts_dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .and_then(|path| path.parent())
        .expect("workspace root")
        .join("contracts")
}

struct Contract {
    schema: Value,
    frame: jsonschema::Validator,
}

impl Contract {
    fn load() -> Contract {
        let path = contracts_dir().join("ipc.schema.json");
        let text = std::fs::read_to_string(&path)
            .unwrap_or_else(|error| panic!("cannot read {}: {error}", path.display()));
        let schema: Value = serde_json::from_str(&text)
            .unwrap_or_else(|error| panic!("{} is not JSON: {error}", path.display()));
        let frame = jsonschema::validator_for(&schema).expect("the ipc schema compiles");
        Contract { schema, frame }
    }

    fn definition(&self, name: &str) -> jsonschema::Validator {
        let wrapper = json!({
            "$schema": self.schema["$schema"],
            "$defs": self.schema["$defs"],
            "$ref": format!("#/$defs/{name}"),
        });
        jsonschema::validator_for(&wrapper)
            .unwrap_or_else(|error| panic!("{name} does not compile: {error}"))
    }
}

fn errors_of(validator: &jsonschema::Validator, instance: &Value) -> Vec<String> {
    validator
        .iter_errors(instance)
        .map(|error| format!("{error} at {}", error.instance_path))
        .collect()
}

fn assert_frame_valid(contract: &Contract, frame: &Value, what: &str) {
    assert!(
        frame.get("error").is_none(),
        "{what} was refused, so there is no success frame to check: {frame}"
    );
    let errors = errors_of(&contract.frame, frame);
    assert!(
        errors.is_empty(),
        "{what} is not a valid ipcSuccess frame:\n{}\nframe: {}",
        errors.join("\n"),
        serde_json::to_string_pretty(frame).unwrap_or_default()
    );
}

fn harness_with(root: &std::path::Path) -> Arc<Harness> {
    let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.profile_id = PROFILE.to_string();
    config.instance_id = INSTANCE.to_string();
    config.instance_epoch = 1;
    Arc::new(Harness::open(config).expect("the harness opens"))
}

struct Client {
    stream: tokio::io::DuplexStream,
    buffer: Vec<u8>,
    next_id: u64,
}

impl Client {
    fn new(stream: tokio::io::DuplexStream) -> Client {
        Client {
            stream,
            buffer: Vec::new(),
            next_id: 1,
        }
    }

    async fn call(&mut self, method: &str, params: Value) -> Value {
        let id = self.next_id;
        self.next_id += 1;
        let frame = json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params});
        let mut text = serde_json::to_vec(&frame).expect("frame");
        text.push(b'\n');
        self.stream.write_all(&text).await.expect("write frame");
        self.stream.flush().await.expect("flush");
        loop {
            if let Some(position) = self.buffer.iter().position(|byte| *byte == b'\n') {
                let line: Vec<u8> = self.buffer.drain(..=position).collect();
                let text = String::from_utf8_lossy(&line[..line.len() - 1]).to_string();
                if text.trim().is_empty() {
                    continue;
                }
                let value: Value = serde_json::from_str(&text).expect("frame json");
                if value.get("id").and_then(Value::as_u64) == Some(id) {
                    return value;
                }
                continue;
            }
            let mut chunk = [0u8; 8192];
            let read = tokio::time::timeout(Duration::from_secs(30), self.stream.read(&mut chunk))
                .await
                .expect("no timeout waiting for a frame")
                .expect("read a frame");
            assert!(read > 0, "the server closed before answering {method}");
            self.buffer.extend_from_slice(&chunk[..read]);
        }
    }
}

/// One complete card body, as `goals::rpc::card` builds it.
///
/// Written out in full on purpose: a partial card would let a required field go missing from
/// the declaration and still pass, which is the one thing this gate exists to prevent.
fn card_body() -> Value {
    json!({
        "goalId": "goal:000000000000000000000001",
        "revision": 2,
        "storedRevision": 1,
        "workspaceDigest": Value::Null,
        "objective": "get the parser split into two modules",
        "status": "active",
        "decision": "continue",
        "nextAction": "run the verifier",
        "budget": {"maxContinuations": 8, "maxWorkRequests": 24, "maxActiveMs": 600000},
        "budgetSpent": {"continuations": 1, "workRequests": 3, "activeMs": 42000},
        "uncovered": ["c1"],
        "uncoveredFacts": [{
            "criterionId": "c1",
            "attempt": 0,
            "turnId": "turn:000000000000000000000002",
            "workspaceDigest": "sha256:0000000000000000000000000000000000000000000000000000000000000000",
        }],
        "completionProposals": 0,
        "consumedTurns": 1,
        "deliveredWindows": ["window:1"],
        "acceptance": {
            "mode": "all",
            "criteria": [{
                "id": "c1",
                "statement": "the verifier passes",
                "required": true,
                "kind": "check",
                "evidence": {"command": "python -B -m pytest -q"},
                "independence": "machine",
            }],
        },
        "evidence": [],
    })
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn the_goal_list_reply_is_schema_valid() {
    let root = temp_root("list");
    let harness = harness_with(&root);
    let contract = Contract::load();

    let server = harness.server();
    let (server_side, client_side) = tokio::io::duplex(256 * 1024);
    tokio::spawn(async move {
        let _ = pet_rpc::serve_stream(server, server_side).await;
    });
    let mut client = Client::new(client_side);
    let hello = client
        .call(
            "hello",
            json!({
                "protocolVersion": "ipc/1",
                "minProtocolVersion": "ipc/1",
                "clientKind": "test",
                "clientVersion": "1",
                "features": [{"name": "durable-stream", "required": true}],
                "transport": "in-process-duplex",
            }),
        )
        .await;
    assert!(
        hello.get("error").is_none(),
        "the handshake must succeed: {hello}"
    );

    let list = client.call("goal.list", json!({})).await;
    assert_frame_valid(&contract, &list, "goal.list on a fresh store");
    assert_eq!(list["result"]["kind"], json!("goal.list"), "{list}");
    assert_eq!(
        list["result"]["goals"],
        json!([]),
        "a store that never created a goal lists none: {list}"
    );
    assert!(
        list["result"]["workspaceId"].is_string(),
        "the list names the workspace it is about, so a page cannot show another one's goals: \
         {list}"
    );

    let _ = std::fs::remove_dir_all(&root);
}

/// Every goal result shape is a branch of the union, and `goal.read` is not an admission.
#[test]
fn every_goal_result_shape_is_a_branch() {
    let contract = Contract::load();
    let body = card_body();

    let with_body = |kind: &str, extra: Value| {
        let mut frame = body.clone();
        let object = frame.as_object_mut().expect("an object");
        object.insert("kind".to_string(), json!(kind));
        for (key, value) in extra.as_object().expect("extra is an object") {
            object.insert(key.clone(), value.clone());
        }
        Value::Object(object.clone())
    };

    let cases = vec![
        ("goal.read", with_body("goal.read", json!({}))),
        (
            "goal.create accepted",
            with_body("goal.create", json!({"accepted": true})),
        ),
        (
            "goal.create refused",
            json!({"kind": "goal.create", "accepted": false, "reason": "no_criteria"}),
        ),
        (
            "goal.update accepted",
            with_body("goal.update", json!({"accepted": true})),
        ),
        (
            "goal.update conflict",
            json!({
                "kind": "goal.update",
                "accepted": false,
                "reason": "revision_conflict",
                "storedRevision": 4,
            }),
        ),
        (
            "goal.pause accepted",
            with_body("goal.pause", json!({"accepted": true})),
        ),
        (
            "goal.pause refused",
            json!({"kind": "goal.pause", "accepted": false, "reason": "goal_not_active"}),
        ),
        (
            "goal.resume accepted",
            with_body("goal.resume", json!({"accepted": true})),
        ),
        (
            "goal.attestManual accepted",
            with_body("goal.attestManual", json!({"accepted": true})),
        ),
        (
            "goal.attestManual refused",
            json!({"kind": "goal.attestManual", "accepted": false, "reason": "no_facts"}),
        ),
        (
            "goal.submitWindow delivered",
            json!({
                "kind": "goal.submitWindow",
                "accepted": true,
                "delivery": "already_accepted",
                "replayed": true,
            }),
        ),
        (
            "goal.submitWindow accepted",
            json!({
                "kind": "goal.submitWindow",
                "accepted": true,
                "delivery": "accepted",
                "status": "active",
            }),
        ),
        (
            "goal.submitWindow refused",
            json!({
                "kind": "goal.submitWindow",
                "accepted": false,
                "reason": "goal_not_active",
            }),
        ),
    ];

    for (label, result) in &cases {
        let errors = errors_of(&contract.definition("resultUnion"), result);
        assert!(
            errors.is_empty(),
            "`{label}` must be a branch of the result union:\n{}\nresult: {}",
            errors.join("\n"),
            serde_json::to_string_pretty(result).unwrap_or_default()
        );
    }

    // `goal.card` is an **element** of `goal.list`'s array, not a frame of its own, so it is
    // checked against its own definition rather than the union — a card can never be a reply.
    let mut card = body.clone();
    card["kind"] = json!("goal.card");
    let card_errors = errors_of(&contract.definition("goalCard"), &card);
    assert!(
        card_errors.is_empty(),
        "the card a list puts in its array must validate:\n{}\ncard: {}",
        card_errors.join("\n"),
        serde_json::to_string_pretty(&card).unwrap_or_default()
    );
    assert!(
        !errors_of(&contract.definition("resultUnion"), &card).is_empty(),
        "a bare card must NOT be a frame result: it has no method that answers with one"
    );

    // The composed card shapes are not `closed()` — JSON Schema's `additionalProperties:
    // false` does not compose (each `allOf` branch would see the other's keys as additional),
    // so a widened card body necessarily tolerates unknown keys. The refusal branches *are*
    // closed, which is the fact this asserts: a refusal with no reason is a shape no handler
    // produces.
    //
    // One overlap is known and deliberately not "fixed": `goal.update`'s refusal takes an open
    // `reason` (it carries `RubricTextRefusal` codes, which grow), so a `revision_conflict`
    // frame that lost its `storedRevision` would be accepted as an ordinary refusal. The
    // handler always writes `storedRevision` on that path (`goals/rpc.rs:505`, `:586`), and a
    // declaration narrow enough to reject the self-contradictory variant would have to freeze
    // a reason list that is open by design.
    let no_reason = json!({"kind": "goal.create", "accepted": false});
    assert!(
        !errors_of(&contract.definition("resultUnion"), &no_reason).is_empty(),
        "a refusal without a `reason` is not a reply any handler writes"
    );
}
