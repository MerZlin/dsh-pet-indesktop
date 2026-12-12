//! B1 (config/runtime half): the `config.*` and `runtime.describe` frames a real harness
//! sends, checked against `contracts/ipc.schema.json`.
//!
//! The gap this closes: `resultUnion` had no branch for any of these six methods, so every
//! success frame they produced was — by the published contract's own judgement — not a valid
//! reply. Nothing on the server looked wrong; a strict client simply could not dispatch on it.
//!
//! Their shapes were already declared in `config.schema.json` with the same `kind` constants
//! the handlers emit, so the ipc union now references those definitions instead of restating
//! them: one truth, no copy to drift.
//!
//! The present branch is here on purpose. `getPresent.updatedAt` is declared `string` with a
//! date-time format while the handler falls back to `null` when the stored document carries no
//! timestamp — a real save always writes one, so the fallback is unreachable in practice, and
//! this case is what would notice if that ever stopped being true.

#![cfg(windows)]

use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};

use pet_harness::{Harness, HarnessConfig};

const PROFILE: &str = "profile:cfgframes";
const INSTANCE: &str = "instance:cfgframes";
fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-harness-cfg-frames-{label}-{}-{}",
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
        Contract { frame }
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
    if errors.is_empty() {
        return;
    }
    let kind = frame["result"]["kind"].as_str().unwrap_or("<no kind>");
    panic!(
        "{what} is not a valid ipcSuccess frame (kind {kind}):\n{}\nframe: {}",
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
async fn the_config_and_runtime_replies_are_schema_valid() {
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

    // 1. `config.schema` — the whole catalog a settings page is built from.
    let schema = client.call("config.schema", json!({})).await;
    assert_frame_valid(&contract, &schema, "config.schema");
    assert_eq!(schema["result"]["kind"], json!("config.schema"), "{schema}");

    // 2. `config.get` on a namespace the catalog names but nothing has saved.
    //
    //    A *completely* unknown namespace is refused with `config.unknown_namespace`: the
    //    catalog is the authority on which namespaces exist, so `present: false` can only ever
    //    mean "known and not saved". Probing with a made-up name would exercise the refusal,
    //    not the shape this branch declares.
    let namespace = schema["result"]["namespaces"][0]["id"]
        .as_str()
        .expect("the catalog names at least one namespace")
        .to_string();
    let fetched = client
        .call("config.get", json!({"namespace": namespace}))
        .await;
    assert_frame_valid(&contract, &fetched, "config.get on a known namespace");
    assert_eq!(fetched["result"]["kind"], json!("config.get"), "{fetched}");
    if fetched["result"]["present"] == json!(false) {
        assert_eq!(
            fetched["result"]["document"],
            Value::Null,
            "an unsaved namespace answers null, not an empty object — a panel that got `{{}}` \
             back could not tell \"never configured\" from \"configured blank\": {fetched}"
        );
    } else {
        assert!(
            fetched["result"]["updatedAt"].is_string(),
            "a saved document must carry when it was committed: `getPresent.updatedAt` is \
             declared `string`, while the handler falls back to `null` when the stored record \
             has no timestamp: {fetched}"
        );
    }

    // 3. `runtime.describe` — the frame that carries `permissionMode`, and the one this batch
    //    also had to fix: the declaration used to allow a spelling no frame can carry and omit
    //    `auto` entirely.
    let describe = client.call("runtime.describe", json!({})).await;
    assert_frame_valid(&contract, &describe, "runtime.describe");
    assert_eq!(
        describe["result"]["kind"],
        json!("runtime.describe"),
        "{describe}"
    );
    let mode = describe["result"]["permissionMode"]
        .as_str()
        .unwrap_or("<absent>");
    assert!(
        ["interactive", "non_interactive", "auto", "yolo"].contains(&mode),
        "the dispatch emits one of its own four modes; `{mode}` is not one of them: {describe}"
    );

    let _ = std::fs::remove_dir_all(&root);
}
