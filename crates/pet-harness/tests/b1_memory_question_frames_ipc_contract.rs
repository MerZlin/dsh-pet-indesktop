//! B1 (memory/question half): the `memory.*` and `question.respond` frames a real harness
//! sends, checked against `contracts/ipc.schema.json`.
//!
//! None of these had a `resultUnion` branch, so every success frame they produced was — by
//! the published contract's own judgement — not a valid reply. The declared shapes come from
//! the handlers (`crates/pet-harness/src/memory_service.rs`), not from the store types, and
//! three details would be wrong if they had been guessed: `memory.query.truncated` is a
//! count, `memory.observeFiles.entries` is a list of entry ids, and `memory.mutate` has five
//! outcomes of which `refused` carries no entry.
//!
//! The real frames below cover the paths this process can reach without a model call. The
//! remaining `memory.mutate` outcomes are pinned at the shape level instead: reaching
//! `conflict` needs a compare-and-swap race and reaching `merged` needs two facts whose
//! normalised hashes collide, and a seed built to force either would be asserting the seed.

#![cfg(windows)]

use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};

use pet_harness::{Harness, HarnessConfig};

const PROFILE: &str = "profile:memframes";
const INSTANCE: &str = "instance:memframes";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-harness-mem-frames-{label}-{}-{}",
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

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn the_memory_replies_are_schema_valid() {
    let root = temp_root("main");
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

    // 1. An empty page: `entries: []`, `truncated: 0` (a count, not a flag), and no cursor.
    let query = client
        .call(
            "memory.query",
            json!({"scopes": ["user", "workspace", "persona", "session"]}),
        )
        .await;
    assert_frame_valid(&contract, &query, "memory.query on an empty memory");
    assert_eq!(query["result"]["kind"], json!("memoryQuery"), "{query}");
    assert_eq!(
        query["result"]["truncated"],
        json!(0),
        "on an empty page nothing is omitted, and the count says so: {query}"
    );
    assert_eq!(query["result"]["nextCursor"], Value::Null, "{query}");

    // 2. A read of an entry that does not exist: `entry: null`, not an error. "Not yours"
    //    and "not there" answer the same way on purpose.
    let read = client
        .call(
            "memory.read",
            json!({"entryId": "memory:000000000000000000000000"}),
        )
        .await;
    assert_frame_valid(&contract, &read, "memory.read of an unknown entry");
    assert_eq!(read["result"]["kind"], json!("memoryRead"), "{read}");
    assert_eq!(
        read["result"]["entry"],
        Value::Null,
        "an unknown entry is null, not a refusal: {read}"
    );

    // 3. The observation scanner reporting nothing. `entries` is a list of ids.
    let observe = client
        .call("memory.observeFiles", json!({"observations": []}))
        .await;
    assert_frame_valid(
        &contract,
        &observe,
        "memory.observeFiles with no observations",
    );
    assert_eq!(
        observe["result"]["kind"],
        json!("memoryObserve"),
        "the wire kind is `memoryObserve`, not the method name: {observe}"
    );
    assert_eq!(observe["result"]["marked"], json!(0), "{observe}");
    assert_eq!(observe["result"]["entries"], json!([]), "{observe}");

    let _ = std::fs::remove_dir_all(&root);
}

/// The `memory.mutate` outcomes this process cannot reach without staging a race are pinned
/// at the shape level: the declaration must accept each one and must refuse a shape that
/// would erase the difference between them.
#[test]
fn the_five_mutation_outcomes_are_five_shapes() {
    let contract = Contract::load();
    let entry = json!({
        "id": "memory:000000000000000000000001",
        "userProfileId": PROFILE,
        "scope": "user",
        "scopeId": "user:local",
        "kind": "fact",
        "text": "the sky is blue",
        "normalizedHash": "sha256:0000000000000000000000000000000000000000000000000000000000000000",
        "origin": "explicit_user",
        "sourceRefs": [{"engine": "test"}],
        "revision": 1,
        "status": "active",
        "pinned": false,
        "review": "fresh",
        "legacyHits": 0,
        "createdAt": "2026-11-18T00:00:00.000Z",
        "updatedAt": "2026-11-18T00:00:00.000Z",
    });
    let cases = [
        (
            "applied",
            json!({"kind": "memoryMutation", "outcome": "applied", "entry": entry}),
        ),
        (
            "merged",
            json!({"kind": "memoryMutation", "outcome": "merged", "entry": entry, "addedSource": true}),
        ),
        (
            "replayed",
            json!({"kind": "memoryMutation", "outcome": "replayed", "entry": entry}),
        ),
        (
            "conflict",
            json!({"kind": "memoryMutation", "outcome": "conflict", "currentRevision": 2, "entry": Value::Null}),
        ),
        (
            "refused",
            json!({"kind": "memoryMutation", "outcome": "refused", "reason": "scope_not_owned", "detail": "user:other"}),
        ),
    ];
    for (outcome, result) in &cases {
        // Reachable through the union, or a client could not dispatch it at all.
        let union_errors = errors_of(&contract.definition("resultUnion"), result);
        assert!(
            union_errors.is_empty(),
            "`{outcome}` must be a branch of the result union:\n{}\nresult: {result}",
            union_errors.join("\n")
        );
    }

    // The negative half: `refused` carries no entry, so a frame that adds one is a shape no
    // handler produces — a declaration that accepted it would be documenting a reply that
    // cannot happen.
    let invented = json!({
        "kind": "memoryMutation",
        "outcome": "refused",
        "reason": "scope_not_owned",
        "detail": "user:other",
        "entry": entry,
    });
    assert!(
        !errors_of(&contract.definition("memoryMutationRefused"), &invented).is_empty(),
        "`refused` declares no entry; accepting one would blur it with `applied`"
    );
}
