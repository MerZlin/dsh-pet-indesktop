//! The `background.list` / `background.read` frames a real harness sends, checked against
//! `contracts/ipc.schema.json`.
//!
//! A declaration and a handler drift in a way no unit test of either one can see: the schema
//! says `{kind: "backgroundService", service: {...}}` and the handler answers the view itself;
//! the view is a closed object and the handler adds a key the schema never declared; a slot is
//! declared "absent or an object" and the handler writes `null`. Every one of those is a
//! *success* the client cannot decode, so nothing on the server side looks wrong.
//!
//! So this gate does not test the declaration or the view. It opens a real harness, serves it
//! over the IPC transport, starts a **real** process in the registry the harness itself reads
//! (`Harness::background`), and validates the bytes that come back — the whole `rpcSuccess`
//! frame, not just `result`, because a right result inside a wrong envelope is still a frame a
//! client cannot read.
//!
//! The four replies are the four shapes the audit found broken: an empty list, a list holding a
//! running service (which is where `lifetimeEnforced`/`cancelArmed` are emitted), a read of a
//! running service (where the stream's `blobRef` is `null`, because the log is still being
//! written), and a read of the same service after it was stopped.

#![cfg(windows)]

use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};

use pet_harness::{Harness, HarnessConfig};
use pet_kernel::ports::{Tool, ToolContext};
use pet_kernel::{CancelToken, Identity};
use pet_tools::background::{BackgroundProcesses, ExecStart};

const PROFILE: &str = "profile:bg";
const INSTANCE: &str = "instance:bg";
const SESSION: &str = "session:bg";
const BRANCH: &str = "branch:bg";
/// A session that owns nothing: the empty-list case needs one, and it must not be the session
/// the service was started in — otherwise "empty" would only mean "the service stopped".
const EMPTY_SESSION: &str = "session:bg-empty";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-harness-bg-contract-{label}-{}-{}",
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
///
/// Validating the whole frame is the gate. The per-definition validator is only the *diagnosis*:
/// a `oneOf` over the result union reports "not valid under any of the schemas", which says where
/// but never why, and a gate whose failure message does not name the offending key is a gate
/// somebody switches off.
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

    /// One `$defs` entry, as a schema of its own. The definitions are self-contained
    /// (`#/$defs/...` only), so carrying them across is the whole of the wiring.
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

/// The result definition a frame's own `result.kind` names, for the diagnosis below.
fn result_def(kind: &str) -> Option<&'static str> {
    match kind {
        "backgroundList" => Some("backgroundListResult"),
        "backgroundService" => Some("backgroundReadResult"),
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

fn identity(session: &str, turn: Option<&str>) -> Identity {
    let identity = Identity::new(
        PROFILE,
        INSTANCE,
        1,
        "backend:local-harness",
        session,
        BRANCH,
    );
    match turn {
        Some(turn) => identity.with_turn(turn),
        None => identity,
    }
}

fn harness_with(root: &std::path::Path) -> Arc<Harness> {
    let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.profile_id = PROFILE.to_string();
    config.instance_id = INSTANCE.to_string();
    config.instance_epoch = 1;
    Arc::new(Harness::open(config).expect("the harness opens"))
}

/// One real process in the registry the harness's own `background.*` port reads.
///
/// The tool is the product's own `exec.start`: starting the process any other way would prove
/// something about a registry the server does not consult.
async fn start_real_service(
    background: &Arc<BackgroundProcesses>,
    root: &std::path::Path,
) -> String {
    let ctx = ToolContext {
        identity: identity(SESSION, Some("turn:bg-1")).with_operation("operation:bg-1"),
        workspace_root: root.join("workspace"),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    };
    let tool = ExecStart::new(Arc::clone(background));
    let prepared = tool
        .prepare(
            &json!({"program": "ping", "args": ["-n", "60", "127.0.0.1"]}),
            &ctx,
        )
        .expect("prepare exec.start");
    let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
    assert_eq!(
        execution.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "the service must really be running for the non-empty case: {}",
        execution.summary
    );
    execution.details.expect("details")["taskId"]
        .as_str()
        .expect("taskId")
        .to_string()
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
async fn the_background_replies_a_real_harness_sends_are_schema_valid() {
    let root = temp_root("view");
    let harness = harness_with(&root);
    let background = harness.background();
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

    // 1. An empty list. `processes` is required and may be empty, and the quota fields are what
    //    a page sizes its preview with, so this case is a shape of its own.
    let empty = client
        .call(
            "background.list",
            json!({"identity": identity(EMPTY_SESSION, None).to_value()}),
        )
        .await;
    assert_frame_valid(&contract, &empty, "background.list with no service");
    assert_eq!(empty["result"]["kind"], "backgroundList");
    assert_eq!(
        empty["result"]["processes"],
        json!([]),
        "a session that started nothing sees nothing: {empty}"
    );
    assert_eq!(empty["result"]["quiescent"], true, "{empty}");

    // 1b. The read half of the empty case: there is no service, so there is no success frame to
    //     be shaped wrongly — the answer must be the refusal, not an invented `{kind, service}`.
    let nothing = client
        .call(
            "background.read",
            json!({"identity": identity(EMPTY_SESSION, None).to_value(), "taskId": "bg-1"}),
        )
        .await;
    assert_eq!(nothing["error"]["code"], -32602, "{nothing}");
    assert_eq!(
        nothing["error"]["data"]["reason"], "unknown_task",
        "a read of a service this session never had is refused, not answered: {nothing}"
    );

    // 2. A list holding one really running service. This is the shape the audit found refused:
    //    the view carries `lifetimeEnforced` and `cancelArmed`, and the closed object did not
    //    declare them.
    let task_id = start_real_service(&background, &root).await;
    let listed = client
        .call(
            "background.list",
            json!({"identity": identity(SESSION, None).to_value()}),
        )
        .await;
    assert_frame_valid(&contract, &listed, "background.list with a running service");
    let processes = listed["result"]["processes"]
        .as_array()
        .expect("processes is an array");
    assert_eq!(processes.len(), 1, "{listed}");
    assert_eq!(processes[0]["taskId"], json!(task_id));
    assert_eq!(processes[0]["state"], "running", "{listed}");
    assert_eq!(
        processes[0]["lifetimeEnforced"],
        json!(false),
        "a turn-owned service without an explicit lifetime has no wall-clock timer armed: {listed}"
    );
    assert_eq!(
        processes[0]["cancelArmed"],
        json!(true),
        "a turn-owned service still answers the turn's cancel: {listed}"
    );

    // 3. A read of that running service: the envelope is `{kind, service}`, and the stream's
    //    `blobRef` is `null` precisely because the log is still being written.
    let read = client
        .call(
            "background.read",
            json!({"identity": identity(SESSION, None).to_value(), "taskId": task_id}),
        )
        .await;
    assert_frame_valid(&contract, &read, "background.read of a running service");
    assert_eq!(read["result"]["kind"], "backgroundService", "{read}");
    let service = &read["result"]["service"];
    assert_eq!(service["taskId"], json!(task_id), "{read}");
    assert_eq!(service["state"], "running", "{read}");
    assert_eq!(
        service["stdout"]["blobRef"],
        Value::Null,
        "a log that has not ended has no complete reference yet, and that is `null`, not a \
         missing key: {read}"
    );

    // 4. The same read after the user retained it: the two facts that make "kept running" mean
    //    something flip, and the view has to say so. A retain that arrives without them would
    //    leave a page unable to tell a kept service from one about to be killed.
    let retained = client
        .call(
            "background.retain",
            json!({"identity": identity(SESSION, None).to_value(), "taskId": task_id}),
        )
        .await;
    assert!(
        retained.get("error").is_none(),
        "the retain is what puts the service in the session's hands: {retained}"
    );
    let kept = client
        .call(
            "background.read",
            json!({"identity": identity(SESSION, None).to_value(), "taskId": task_id}),
        )
        .await;
    assert_frame_valid(&contract, &kept, "background.read of a retained service");
    assert_eq!(kept["result"]["service"]["ownerScope"], "session", "{kept}");
    assert_eq!(
        kept["result"]["service"]["cancelArmed"],
        json!(false),
        "a retained service no longer answers the turn's cancel: {kept}"
    );
    assert_eq!(
        kept["result"]["service"]["lifetimeEnforced"],
        json!(false),
        "a retain lifts the implicit lifetime: {kept}"
    );

    // 5. And the same read once it is stopped: `state`, `stopReason` and a finished log are all
    //    one more shape of the same view.
    let stopped = client
        .call(
            "background.stop",
            json!({"identity": identity(SESSION, None).to_value(), "taskId": task_id}),
        )
        .await;
    assert!(
        stopped.get("error").is_none(),
        "the stop is how the last shape is reached: {stopped}"
    );
    let after = client
        .call(
            "background.read",
            json!({"identity": identity(SESSION, None).to_value(), "taskId": task_id}),
        )
        .await;
    assert_frame_valid(&contract, &after, "background.read of a stopped service");
    assert_eq!(after["result"]["service"]["state"], "stopped", "{after}");
    assert!(
        after["result"]["service"]["stopReason"].is_string(),
        "a stopped service says why: {after}"
    );

    let _ = client.call("server.shutdown", json!({"owner": true})).await;
    let _ = std::fs::remove_dir_all(&root);
}
