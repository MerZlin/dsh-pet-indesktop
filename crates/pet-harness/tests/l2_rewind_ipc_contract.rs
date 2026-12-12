//! L2: the `rewind.read` frames a real harness sends, checked against
//! `contracts/ipc.schema.json`.
//!
//! Same reason as `l1_background_ipc_contract.rs`, and the audit named it explicitly as a
//! remaining gap: a declaration and a handler drift in a way no unit test of either one can
//! see. The schema says one shape, the handler answers another, and every such frame is a
//! *success* a strict client cannot decode — nothing on the server side looks wrong.
//!
//! So this gate does not test the declaration or the view. It opens a real harness, writes a
//! real rewind ledger into its store, serves it over the real IPC transport, and validates the
//! **whole** `rpcSuccess` frame that comes back: a right result inside a wrong envelope is
//! still a frame a client cannot read.
//!
//! Two cases, because they are the two shapes a page has to render: a turn that has a rewind
//! ledger, and a turn that has none.

#![cfg(windows)]

use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};

use pet_harness::{Harness, HarnessConfig};
use pet_kernel::canonical::sha256_digest;
use pet_kernel::Identity;

const PROFILE: &str = "profile:rewind";
const INSTANCE: &str = "instance:rewind";
const SESSION: &str = "session:rewind";
const BRANCH: &str = "branch:rewind";
const TURN: &str = "turn:rewind-1";
const EMPTY_TURN: &str = "turn:rewind-empty";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-harness-rewind-contract-{label}-{}-{}",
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

/// The shipped `contracts/ipc.schema.json` — the file `xtask generate` writes and `xtask check`
/// compares — plus validators derived from it.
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

fn result_def(kind: &str) -> Option<&'static str> {
    match kind {
        "rewindRead" => Some("rewindReadResult"),
        "rewindRestore" => Some("rewindRestoreResult"),
        _ => None,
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
    let detail = frame["result"]["kind"]
        .as_str()
        .and_then(result_def)
        .map(|name| {
            (
                name,
                errors_of(&contract.definition(name), &frame["result"]),
            )
        })
        .filter(|(_, errors)| !errors.is_empty())
        .map(|(name, errors)| format!("\n{name} rejects the result:\n{}", errors.join("\n")))
        .unwrap_or_default();
    panic!(
        "{what} is not a valid ipcSuccess frame:\n{}{detail}\nframe: {}",
        errors.join("\n"),
        serde_json::to_string_pretty(frame).unwrap_or_default()
    );
}

fn identity(turn: &str) -> Identity {
    Identity::new(
        PROFILE,
        INSTANCE,
        1,
        "backend:local-harness",
        SESSION,
        BRANCH,
    )
    .with_turn(turn)
}

fn harness_with(root: &std::path::Path) -> Arc<Harness> {
    let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.profile_id = PROFILE.to_string();
    config.instance_id = INSTANCE.to_string();
    config.instance_epoch = 1;
    Arc::new(Harness::open(config).expect("the harness opens"))
}

fn blob_ref(bytes: &[u8]) -> Value {
    serde_json::to_value(pet_kernel::BlobRef::from_digest(
        &sha256_digest(bytes),
        bytes.len() as u64,
        None,
    ))
    .expect("blob ref")
}

/// A real prepared ledger: one turn, one changed file, with its before-copy in the store.
///
/// Written through the store's own API rather than by faking a view, because the frame under
/// test is the one a real `rewind.read` handler produces from exactly this data.
fn seed_ledger(harness: &Harness, root: &std::path::Path) {
    let store = harness.store();
    let id = identity(TURN);
    store
        .record_turn_start(&id, TURN, None)
        .expect("turn start");
    let path = pet_kernel::paths::display_path(&root.join("workspace").join("note.txt"));
    let mut row = id.clone();
    row.operation_id = Some("operation:rewind-1".to_string());
    store
        .rewind_prepare(
            row.clone(),
            json!({
                "identity": row,
                "status": "prepared",
                "entries": [{
                    "target": {"normalized": path, "versionState": "present"},
                    "status": "prepared",
                    "before": blob_ref(b"the bytes before the write"),
                }],
            }),
            vec![b"the bytes before the write".to_vec()],
        )
        .expect("prepare the ledger");
    store
        .record_turn_terminal(TURN, "completed", "event:rewind-1")
        .expect("terminal");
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
async fn the_rewind_replies_a_real_harness_sends_are_schema_valid() {
    let root = temp_root("read");
    let harness = harness_with(&root);
    seed_ledger(&harness, &root);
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

    // 1. A turn that has a ledger. This is the shape a page renders: the entries, each with its
    //    own status, plus the turn-level verdict the reader keys off.
    let read = client
        .call(
            "rewind.read",
            json!({"identity": identity(TURN).to_value(), "turnId": TURN}),
        )
        .await;
    assert_frame_valid(&contract, &read, "rewind.read on a recorded turn");
    assert_eq!(read["result"]["kind"], json!("rewindRead"), "{read}");
    assert!(
        read["result"]["availability"].is_string(),
        "the verdict has to travel with the entries, or a reader cannot tell `no_effect` from \
         `uncertain`: {read}"
    );

    // 2. A turn that has no ledger at all. Different shape, and the one a fresh page hits first
    //    — an empty entries array here means "nothing was recorded", never "nothing changed".
    let none = client
        .call(
            "rewind.read",
            json!({"identity": identity(EMPTY_TURN).to_value(), "turnId": EMPTY_TURN}),
        )
        .await;
    assert_frame_valid(&contract, &none, "rewind.read on a turn with no record");
    assert_eq!(none["result"]["kind"], json!("rewindRead"), "{none}");
    assert_eq!(
        none["result"]["availability"],
        json!("no_record"),
        "a turn this store never recorded is `no_record`, not `no_effect`: {none}"
    );
    assert_eq!(none["result"]["entries"], json!([]), "{none}");

    let _ = std::fs::remove_dir_all(&root);
}

/// The gate is not decoration: the same validator refuses a result with the verdict removed.
///
/// A schema check that passes on everything is indistinguishable from no check, which is why
/// `l1_background_ipc_contract.rs` had to prove its own teeth and this one does too. The
/// `rewindReadResult` definition requires `availability`, and that is not a formality: it is
/// the field that separates `no_effect` from `uncertain`, so a frame without it is one a page
/// would have to guess about.
#[test]
fn the_gate_refuses_a_result_without_its_verdict() {
    let contract = Contract::load();
    let broken = json!({
        "kind": "rewindRead",
        "turnId": TURN,
        "owner": {"sessionId": SESSION, "branchId": BRANCH},
        "entries": [],
        "revision": 1,
    });
    let errors = errors_of(&contract.definition("rewindReadResult"), &broken);
    assert!(
        !errors.is_empty(),
        "a rewindRead result with no `availability` must not validate, or this gate proves \
         nothing about the frames it just accepted"
    );
    assert!(
        errors.iter().any(|error| error.contains("availability")),
        "the refusal has to name the missing key: {errors:?}"
    );
}
