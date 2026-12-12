//! D4.5-A1: an unknown side effect is closed by a person, not by the recovery pass.
//!
//! The ruling (`evidence/45/D4.5-ASTRA-DECISIONS-2026-11-13.md` §A1) is exact:
//!
//! * recovery converges to `unknown` + `manual_required` and **never** writes
//!   `reconciled` on its own;
//! * a new write entry binds the operation to its turn/branch/session and records
//!   `resolvedState` + the human's note/evidence + `reconcileOwner` +
//!   `attestation=user_attested`;
//! * a user attestation never becomes `committed` or `verified`, and the original
//!   operation is never replayed;
//! * a plain new message must not unfreeze the old operation.
//!
//! These tests drive the real store and the real `serve --stdio` process. The crash
//! is a real kill of a real child: the tool has started (the durable `started`
//! transition is the barrier) and its result never lands. The restart is a second
//! real process, so the recovery pass under test is the one a user actually gets.

use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, ChildStdout, Command, Stdio};
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use pet_kernel::event::{
    Attestation, Category, OperationState, ReasonCode, ReconcileOwner, ResolvedState, TerminalState,
};
use pet_kernel::event::{
    Quiescence, TerminalState as _TerminalState, TurnTerminalPayload, EVENTS_SCHEMA_VERSION,
};
use pet_kernel::{Identity, Watermark};
use pet_store::{NewEvent, Store, StoreOptions};

// ---------------------------------------------------------------------------
// Store fixtures
// ---------------------------------------------------------------------------

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-manual-reconcile-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn identity() -> Identity {
    Identity::new(
        "profile:test",
        "instance:mr",
        1,
        "backend:local-harness",
        "session:s1",
        "branch:b1",
    )
    .with_turn("turn:t1")
}

fn open_store(root: &Path) -> Store {
    Store::open(StoreOptions::new(
        root.join("store"),
        "profile:test",
        "instance:mr",
        1,
    ))
    .expect("store opens")
}

fn transition(from: &str, to: &str, reconcile: Option<Value>) -> Value {
    let mut payload = json!({
        "operationId": "operation:crash-1",
        "fromState": from,
        "toState": to,
    });
    if let Some(block) = reconcile {
        payload["reconcile"] = block;
    }
    payload
}

/// The crash shape a restarted process finds: a turn that started one operation
/// and never recorded a result.
fn seed_started_operation(store: &Store) {
    let identity = identity();
    store
        .record_turn_start(&identity, "turn:t1", Some("submission:crash"))
        .expect("turn start");
    store
        .append_events(vec![NewEvent::new(
            "event:crash-1",
            Category::OperationTransition,
            &identity,
            transition("authorized", "started", None),
        )])
        .expect("started transition");
    store
        .set_operation_state(
            &identity,
            "operation:crash-1",
            OperationState::Started,
            None,
        )
        .expect("operation state");
}

fn events(store: &Store) -> Vec<pet_kernel::event::EventEnvelope> {
    store
        .read_all_events("session:s1", "branch:b1")
        .expect("events")
}

// ---------------------------------------------------------------------------
// 1. Recovery converges to unknown/manual_required and never reconciles
// ---------------------------------------------------------------------------

#[test]
fn recovery_declares_manual_required_and_leaves_the_operation_unknown() {
    let root = temp_root("recovery");
    let store = open_store(&root);
    seed_started_operation(&store);

    let recovery_identity = Identity::new(
        "profile:test",
        "instance:mr",
        2,
        "backend:local-harness",
        "session:s1",
        "branch:b1",
    );
    let outcome = pet_loop::recover(&store, &recovery_identity).expect("recovery");
    assert_eq!(outcome.settled.len(), 1);
    assert_eq!(outcome.model_calls, 0, "recovery never calls a model");
    assert_eq!(outcome.tool_reruns, 0, "recovery never re-runs a tool");

    let after = events(&store);
    let reconciled: Vec<_> = after
        .iter()
        .filter(|event| {
            event.category == Category::OperationTransition
                && event.payload["toState"] == "reconciled"
        })
        .collect();
    assert!(
        reconciled.is_empty(),
        "recovery must not close the unknown itself: {reconciled:?}"
    );

    let unknown = after
        .iter()
        .find(|event| {
            event.category == Category::OperationTransition && event.payload["toState"] == "unknown"
        })
        .expect("started -> unknown transition");
    assert_eq!(unknown.payload["fromState"], "started");
    assert_eq!(
        unknown.payload["reconcile"]["method"], "manual_required",
        "the unknown state itself has to say a person is required: {}",
        unknown.payload
    );
    assert_eq!(unknown.payload["reconcile"]["resolvedState"], "unknown");
    assert_eq!(
        unknown.payload["reconcile"]["reconcileOwner"], "next_start",
        "nobody has attested anything yet: the owner is the next start, not a user"
    );

    let row = store
        .operation("operation:crash-1")
        .expect("row")
        .expect("exists");
    assert_eq!(
        row.state,
        OperationState::Unknown,
        "the operation must stay open until a person closes it"
    );

    let terminal = after
        .iter()
        .find(|event| event.category == Category::TurnTerminal)
        .expect("terminal");
    assert_eq!(terminal.payload["terminalState"], "failed");
    assert_eq!(terminal.payload["quiescence"]["sideEffectUnknown"], true);
    assert_eq!(
        terminal.payload["quiescence"]["executionQuiescent"], false,
        "the dead process cannot attest that the operation stopped"
    );
    let pending: Vec<String> = terminal.payload["pendingItems"]
        .as_array()
        .expect("pending items")
        .iter()
        .map(|item| item.as_str().unwrap_or_default().to_string())
        .collect();
    assert!(
        pending
            .iter()
            .any(|item| item.contains("operation:crash-1")),
        "the terminal has to name the operation a person must check: {pending:?}"
    );

    // A second start must not settle the same turn again (one recovery pass).
    let second = pet_loop::recover(&store, &recovery_identity).expect("second recovery");
    assert!(
        second.settled.is_empty(),
        "one pass per start, not one per call"
    );
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 2. A plain new message never unfreezes the old operation
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_new_turn_does_not_reconcile_the_previous_unknown_operation() {
    use pet_loop::{LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering};
    use pet_permission::PolicyConfig;
    use pet_providers::{Script, ScriptedProvider, ScriptedTurn};

    let root = temp_root("new-turn");
    let store = open_store(&root);
    seed_started_operation(&store);
    let recovery_identity = Identity::new(
        "profile:test",
        "instance:mr",
        2,
        "backend:local-harness",
        "session:s1",
        "branch:b1",
    );
    pet_loop::recover(&store, &recovery_identity).expect("recovery");

    // A brand-new turn on the same session/branch is a new submission, not a
    // reconcile: it must not touch the old operation row or its records.
    let workspace = root.join("workspace");
    let script = Script::new(vec![ScriptedTurn::text("a new answer")]);
    let provider = Arc::new(ScriptedProvider::new(script));
    let policy = PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&workspace), 1)
        .journal_root(&pet_kernel::paths::display_path(&root.join("store")));
    let runner = pet_loop::TurnRunner::new(
        store.clone(),
        provider.clone(),
        pet_tools::registry(&workspace),
        policy,
        Arc::new(ProcessVerifier::new()),
        LoopConfig {
            provider_id: provider.script().provider_id.clone(),
            model_id: provider.script().model_id.clone(),
            interactive: false,
            ui_available: false,
            ..LoopConfig::default()
        },
    );
    let turn_identity = recovery_identity.clone().with_turn("turn:t2");
    let payload = json!({"text": "do the next thing"});
    let dedup = pet_kernel::DedupKey::from_identity(&turn_identity, "submission:next");
    let accepted = store
        .accept_submission(&dedup, &payload, "receipt:next", None)
        .expect("accept");
    let receipt = accepted.receipt();
    store
        .record_turn_start(&turn_identity, "turn:t2", Some("submission:next"))
        .expect("turn start");
    let report = runner
        .run_turn(
            pet_loop::TurnRequest {
                identity: turn_identity.clone(),
                submission_id: "submission:next".to_string(),
                receipt: receipt.clone(),
                payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
                intent_kind: pet_kernel::IntentKind::UserMessage,
                source_kind: None,
                host_system: None,
                content: "do the next thing".to_string(),
                verification: None,
                attachments: Vec::new(),
            },
            pet_loop::TurnControl {
                cancel: pet_kernel::CancelToken::new(),
                display: Arc::new(NullDisplay),
                approvals: Arc::new(ScriptedBroker::new(pet_loop::ApprovalDecision::Allow)),
                steering: Arc::new(SharedSteering::new()),
            },
        )
        .await
        .expect("new turn runs");
    assert_eq!(provider.call_count(), 1, "only the new turn asks the model");

    let row = store
        .operation("operation:crash-1")
        .expect("row")
        .expect("exists");
    assert_eq!(
        row.state,
        OperationState::Unknown,
        "a new message is not a reconcile: the old operation stays open"
    );
    let reconciled = events(&store)
        .into_iter()
        .filter(|event| {
            event.category == Category::OperationTransition
                && event.payload["operationId"] == "operation:crash-1"
                && event.payload["toState"] == "reconciled"
        })
        .count();
    assert_eq!(reconciled, 0, "nothing reconciled the old operation");
    assert_ne!(
        report.terminal_state,
        TerminalState::Completed,
        "{report:?}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// Real `serve --stdio` processes: kill, restart, reconcile over the wire
// ---------------------------------------------------------------------------

const SESSION: &str = "session:s1";

struct ServerProcess {
    child: Child,
}

impl Drop for ServerProcess {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

fn profile_for(root: &Path) -> String {
    let name = root
        .file_name()
        .map(|name| name.to_string_lossy().to_string())
        .unwrap_or_else(|| "default".to_string());
    format!("profile:{}", name.replace(['-', '.'], "_"))
}

fn write_script(root: &Path, turns: Value) -> PathBuf {
    let path = root.join("script.json");
    let body = json!({
        "providerId": "test-scripted",
        "modelId": "test-model",
        "limits": {"contextWindow": 131072, "maxOutputTokens": 8192},
        "turns": turns,
    });
    std::fs::write(
        &path,
        serde_json::to_string_pretty(&body).expect("script json"),
    )
    .expect("script file");
    path
}

fn spawn_with(root: &Path, script: &Path, extra: &[&str]) -> (ServerProcess, Client) {
    let profile = profile_for(root);
    let mut child = Command::new(PathBuf::from(env!("CARGO_BIN_EXE_pet-harness")))
        .arg("serve")
        .arg("--root")
        .arg(root.join("store"))
        .arg("--workspace")
        .arg(root.join("workspace"))
        .arg("--profile")
        .arg(&profile)
        .arg("--script")
        .arg(script)
        .arg("--stdio")
        .arg("--approval")
        .arg("allow")
        .args(extra)
        // The wire-entry script drives a turn held open by `test.sleep`, which the
        // production registry does not carry (H0-B14).
        .arg("--test-tools")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::from(
            std::fs::File::create(root.join("server.err")).expect("stderr file"),
        ))
        .spawn()
        .expect("spawn pet-harness --stdio");
    let stdin = child.stdin.take().expect("stdin");
    let stdout = child.stdout.take().expect("stdout");
    (
        ServerProcess { child },
        Client {
            stdin,
            reader: BufReader::new(stdout),
            pending: None,
            next_id: 1,
            events: Vec::new(),
            profile,
            scope: Value::Null,
        },
    )
}

fn spawn(root: &Path, script: &Path) -> (ServerProcess, Client) {
    spawn_with(root, script, &[])
}

struct Client {
    stdin: ChildStdin,
    reader: BufReader<ChildStdout>,
    pending: Option<Value>,
    next_id: u64,
    events: Vec<Value>,
    profile: String,
    scope: Value,
}

impl Client {
    fn send(&mut self, frame: &Value) {
        let mut text = serde_json::to_vec(frame).expect("frame");
        text.push(b'\n');
        self.stdin.write_all(&text).expect("write frame");
        self.stdin.flush().expect("flush");
    }

    fn next_id(&mut self) -> u64 {
        self.next_id += 1;
        self.next_id
    }

    fn read_frame(&mut self, timeout: Duration) -> Option<Value> {
        if let Some(frame) = self.pending.take() {
            return Some(frame);
        }
        let deadline = Instant::now() + timeout;
        loop {
            let mut line = String::new();
            if self.reader.read_line(&mut line).unwrap_or(0) == 0 {
                return None;
            }
            if Instant::now() > deadline {
                // Consumed bytes are data, not a timeout. A timeout only means
                // no frame arrived within this window; keep it for the next read.
                self.pending = serde_json::from_str(line.trim()).ok();
                return None;
            }
            let text = line.trim();
            if text.is_empty() {
                continue;
            }
            if let Ok(value) = serde_json::from_str::<Value>(text) {
                return Some(value);
            }
        }
    }

    fn call(&mut self, method: &str, params: Value, timeout: Duration) -> Value {
        let id = self.next_id();
        self.send(&json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params}));
        let deadline = Instant::now() + timeout;
        loop {
            let frame = match self.read_frame(deadline.saturating_duration_since(Instant::now())) {
                Some(frame) => frame,
                None => panic!("no response to {method} within {timeout:?}"),
            };
            if frame["method"] == "event" && frame["params"]["class"] == "durable" {
                self.events.push(frame["params"]["envelope"].clone());
            }
            if frame.get("id") == Some(&json!(id)) {
                return frame;
            }
        }
    }

    fn hello_and_attach(&mut self) {
        let hello = self.call(
            "hello",
            json!({
                "protocolVersion": "ipc/1",
                "minProtocolVersion": "ipc/1",
                "clientKind": "test",
                "clientVersion": "1",
                "features": [{"name": "durable-stream", "required": true}],
                "transport": "windows-named-pipe",
            }),
            Duration::from_secs(30),
        );
        assert_eq!(hello["result"]["kind"], "hello", "{hello}");
        let instance = hello["result"]["instanceId"]
            .as_str()
            .expect("instance")
            .to_string();
        let epoch = hello["result"]["instanceEpoch"].as_u64().expect("epoch");
        self.scope = json!({"instanceId": instance, "instanceEpoch": epoch});
        let attach = self.call(
            "session.attach",
            json!({
                "identity": self.identity(),
                "cursor": {
                    "mode": "live_only",
                    "instanceId": self.scope["instanceId"],
                    "instanceEpoch": self.scope["instanceEpoch"],
                    "sequence": 0
                },
                "subscription": {"wantDisplay": false, "streams": [], "wantDiagnostics": false},
            }),
            Duration::from_secs(30),
        );
        assert_eq!(attach["result"]["kind"], "attach", "{attach}");
    }

    fn identity(&self) -> Value {
        json!({
            "profileId": self.profile,
            "instanceId": self.scope["instanceId"],
            "instanceEpoch": self.scope["instanceEpoch"],
            "backendId": "backend:local-harness",
            "sessionId": SESSION,
            "branchId": "branch:main",
        })
    }

    fn with_operation(&self, turn_id: &str, operation_id: &str) -> Value {
        let mut wire = self.identity();
        wire["turnId"] = json!(turn_id);
        wire["operationId"] = json!(operation_id);
        wire
    }

    fn submit(&mut self, text: &str, submission: &str) -> String {
        let response = self.call(
            "session.submit",
            json!({
                "identity": self.identity(),
                "submission": {"submissionId": submission, "payload": {"text": text}},
            }),
            Duration::from_secs(30),
        );
        assert_eq!(
            response["result"]["receipt"]["status"], "accepted",
            "{response}"
        );
        response["result"]["receipt"]["turnId"]
            .as_str()
            .map(str::to_string)
            .filter(|turn| !turn.is_empty())
            .unwrap_or_else(|| panic!("the receipt names the turn: {response}"))
    }

    /// The durable event stream is the barrier: no clock, no guess.
    fn wait_for_durable(
        &mut self,
        what: &str,
        mut matches: impl FnMut(&Value) -> bool,
        timeout: Duration,
    ) -> Value {
        let deadline = Instant::now() + timeout;
        loop {
            if let Some(found) = self.events.iter().find(|event| matches(event)) {
                return found.clone();
            }
            let remaining = deadline.saturating_duration_since(Instant::now());
            assert!(
                !remaining.is_zero(),
                "the stream never carried {what}; saw: {:?}",
                self.events
                    .iter()
                    .map(|event| format!(
                        "{} {}",
                        event["category"].as_str().unwrap_or(""),
                        serde_json::to_string(&event["payload"]).unwrap_or_default()
                    ))
                    .collect::<Vec<_>>()
            );
            if let Some(frame) = self.read_frame(remaining.min(Duration::from_millis(500))) {
                if frame["method"] == "event" && frame["params"]["class"] == "durable" {
                    self.events.push(frame["params"]["envelope"].clone());
                }
            }
        }
    }
}

/// Kills a turn after its tool has started and before any result is durable, then
/// restarts the harness on the same store. Returns `(root, turn, operation)`.
fn crash_after_start(label: &str) -> (PathBuf, String, String) {
    let root = temp_root(label);
    let script = write_script(
        &root,
        json!([
            {"toolCalls": [{"name": "test.sleep", "arguments": {"ms": 8000}}],
             "finishReason": "tool_use"},
            {"text": "this must never be requested", "finishReason": "stop"}
        ]),
    );
    let (mut server, mut client) = spawn(&root, &script);
    client.hello_and_attach();
    let turn = client.submit("sleep, then be killed", "submission:crash-1");
    let started = client.wait_for_durable(
        "a started operation",
        |event| {
            event["category"] == "operation_transition" && event["payload"]["toState"] == "started"
        },
        Duration::from_secs(30),
    );
    let operation = started["payload"]["operationId"]
        .as_str()
        .expect("operation id")
        .to_string();
    server.child.kill().expect("kill the harness");
    let _ = server.child.wait();
    drop(client);
    // Give the OS a moment to release the store lease; the restart below retries
    // by opening at all, so a lost race fails loudly instead of silently.
    std::thread::sleep(Duration::from_millis(300));
    (root, turn, operation)
}

/// Restarts on the same store and reads the recovery result back over the wire.
fn restart(root: &Path, script: &Path) -> (ServerProcess, Client) {
    let (server, mut client) = spawn(root, script);
    client.hello_and_attach();
    (server, client)
}

impl Client {
    /// The whole branch log, as `event.fetch` returns it (bounded on purpose).
    fn fetch_all(&mut self) -> Vec<Value> {
        let fetch = self.call(
            "event.fetch",
            json!({"identity": self.identity(), "fromSequence": 1, "limitEvents": 1000}),
            Duration::from_secs(30),
        );
        assert_eq!(fetch["result"]["kind"], "fetch", "{fetch}");
        fetch["result"]["events"]
            .as_array()
            .expect("events")
            .iter()
            .map(|frame| frame["envelope"].clone())
            .collect()
    }
}

#[test]
fn the_wire_entry_records_a_user_attested_reconcile() {
    let (root, turn, operation) = crash_after_start("wire");
    let script = root.join("script.json");
    {
        let (_server, mut client) = restart(&root, &script);
        // The recovery pass ran before this connection attached, so the record is
        // read back from the log (live-only would legitimately miss it).
        let recovered = client.fetch_all();
        let unknown = recovered
            .iter()
            .find(|event| {
                event["category"] == "operation_transition"
                    && event["payload"]["toState"] == "unknown"
            })
            .unwrap_or_else(|| panic!("no recovery record in the log: {recovered:?}"));
        assert_eq!(unknown["payload"]["reconcile"]["method"], "manual_required");
        let epoch_after_restart = unknown["identity"]["instanceEpoch"].clone();

        let response = client.call(
            "operation.reconcile",
            json!({
                "identity": client.with_operation(&turn, &operation),
                "resolvedState": "committed",
                "note": "I checked the file the tool writes; it is there",
                "evidenceRef": "workspace/out.txt byte size 12",
                "reconcileOwner": "user",
                "attestation": "user_attested",
            }),
            Duration::from_secs(30),
        );
        assert_eq!(
            response["result"]["kind"], "reconcile",
            "the manual reconcile entry must answer with its own kind: {response}"
        );
        let result = response["result"].clone();
        assert_eq!(result["turnId"], json!(turn), "{result}");
        assert_eq!(result["operationId"], json!(operation), "{result}");
        assert_eq!(result["resolvedState"], "committed", "{result}");
        assert_eq!(result["attestation"], "user_attested", "{result}");
        assert_eq!(result["reconcileOwner"], "user", "{result}");
        assert_eq!(
            result["remainingUnknown"],
            json!([]),
            "the only unknown operation is now checked: {result}"
        );

        // Read the record back from the durable stream: the write entry is only
        // worth something if the event is the record (not a response-only claim).
        let envelopes = client.fetch_all();
        let reconciled: Vec<_> = envelopes
            .iter()
            .filter(|event| {
                event["category"] == "operation_transition"
                    && event["payload"]["toState"] == "reconciled"
                    && event["payload"]["operationId"] == json!(operation)
            })
            .collect();
        assert_eq!(reconciled.len(), 1, "exactly one reconcile record");
        let block = &reconciled[0]["payload"]["reconcile"];
        assert_eq!(block["method"], "manual_required");
        assert_eq!(block["resolvedState"], "committed");
        assert_eq!(block["reconcileOwner"], "user");
        assert_eq!(block["attestation"], "user_attested");
        assert_eq!(
            block["note"],
            "I checked the file the tool writes; it is there"
        );
        assert_eq!(block["evidenceRef"], "workspace/out.txt byte size 12");
        assert_eq!(
            reconciled[0]["payload"]["fromState"], "unknown",
            "the transition starts from unknown, never from started"
        );

        // The tool result never changes: a user's word is not a tool outcome.
        let audit_only = envelopes
            .iter()
            .filter(|event| {
                event["category"] == "tool_result"
                    && event["payload"]["operationId"] == json!(operation)
            })
            .collect::<Vec<_>>();
        assert_eq!(audit_only.len(), 1, "the audit result is not rewritten");
        assert_eq!(audit_only[0]["payload"]["outcome"], "outcome_unknown");
        assert_eq!(audit_only[0]["payload"]["pairState"], "audit_only");

        // No model request happened in the restarted process: reconciling is not
        // a resume and certainly not a replay.
        let model_calls_after_restart = envelopes
            .iter()
            .filter(|event| {
                event["category"] == "model_message"
                    && event["identity"]["instanceEpoch"] == epoch_after_restart
            })
            .count();
        assert_eq!(
            model_calls_after_restart, 0,
            "the manual path must not ask the model anything"
        );
        // Nothing re-dispatched the original operation.
        let started_after = envelopes
            .iter()
            .filter(|event| {
                event["category"] == "tool_call"
                    && event["payload"]["operationId"] == json!(operation)
            })
            .count();
        assert_eq!(started_after, 1, "the operation is never dispatched twice");
    }
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn the_wire_entry_refuses_a_scope_that_does_not_own_the_operation() {
    let (root, turn, operation) = crash_after_start("scope");
    let script = root.join("script.json");
    {
        let (_server, mut client) = restart(&root, &script);
        let recovered = client.fetch_all();
        assert!(
            recovered.iter().any(|event| {
                event["category"] == "operation_transition"
                    && event["payload"]["toState"] == "unknown"
            }),
            "the restart left the operation unknown: {recovered:?}"
        );
        let good_identity = client.with_operation(&turn, &operation);

        let cases: Vec<(&str, Value)> = vec![
            (
                "another turn",
                json!({"identity": client.with_operation("turn:not-this-one", &operation),
                       "resolvedState": "committed", "note": "n", "reconcileOwner": "user",
                       "attestation": "user_attested"}),
            ),
            (
                "another operation",
                json!({"identity": client.with_operation(&turn, "operation:not-this-one"),
                       "resolvedState": "committed", "note": "n", "reconcileOwner": "user",
                       "attestation": "user_attested"}),
            ),
            (
                "no attestation",
                json!({"identity": good_identity, "resolvedState": "committed",
                       "note": "n", "reconcileOwner": "user"}),
            ),
            (
                "a machine owner",
                json!({"identity": good_identity, "resolvedState": "committed", "note": "n",
                       "reconcileOwner": "next_start", "attestation": "user_attested"}),
            ),
            (
                "an unknown resolved state",
                json!({"identity": good_identity, "resolvedState": "maybe",
                       "note": "n", "reconcileOwner": "user",
                       "attestation": "user_attested"}),
            ),
            (
                "no evidence at all",
                json!({"identity": good_identity, "resolvedState": "committed",
                       "reconcileOwner": "user", "attestation": "user_attested"}),
            ),
        ];
        for (label, params) in cases {
            let response = client.call("operation.reconcile", params, Duration::from_secs(30));
            assert!(
                response.get("error").is_some(),
                "{label}: a wrong scope/attestation must be refused, got {response}"
            );
            assert_ne!(
                response["error"]["code"],
                json!(-32601),
                "{label}: the entry has to exist to refuse anything: {response}"
            );
        }

        // Nothing was recorded by any of the refusals.
        let reconciled = client
            .fetch_all()
            .iter()
            .filter(|event| {
                event["category"] == "operation_transition"
                    && event["payload"]["toState"] == "reconciled"
            })
            .count();
        assert_eq!(reconciled, 0, "a refused request writes nothing");

        // …and the right one is accepted afterwards, so the refusals were about
        // the scope, not about a broken entry.
        let accepted = client.call(
            "operation.reconcile",
            json!({
                "identity": good_identity,
                "resolvedState": "unknown",
                "note": "the file is not there; I cannot tell whether it ever was",
                "reconcileOwner": "user",
                "attestation": "user_attested",
            }),
            Duration::from_secs(30),
        );
        assert_eq!(accepted["result"]["kind"], "reconcile", "{accepted}");
        assert_eq!(accepted["result"]["resolvedState"], "unknown", "{accepted}");

        // Repeating the same attestation is idempotent, not a second record.
        let repeated = client.call(
            "operation.reconcile",
            json!({
                "identity": client.with_operation(&turn, &operation),
                "resolvedState": "unknown",
                "note": "the file is not there; I cannot tell whether it ever was",
                "reconcileOwner": "user",
                "attestation": "user_attested",
            }),
            Duration::from_secs(30),
        );
        assert_eq!(
            repeated["result"]["kind"], "reconcile",
            "a retry of the same attestation answers with the record it wrote: {repeated}"
        );
        let count = client
            .fetch_all()
            .iter()
            .filter(|event| {
                event["category"] == "operation_transition"
                    && event["payload"]["toState"] == "reconciled"
            })
            .count();
        assert_eq!(count, 1, "one operation, one reconcile record");
    }
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// Facts the store has to carry for the terminal record
// ---------------------------------------------------------------------------

#[test]
fn a_terminal_record_can_name_the_pending_operations_it_leaves_behind() {
    // Guards the shape the product reads (`pendingItems`): these are the records a
    // restarted turn leaves, and the reconcile card has to be able to name them.
    let payload = TurnTerminalPayload {
        turn_id: "turn:t1".into(),
        terminal_state: _TerminalState::Failed,
        reason_codes: vec![ReasonCode::new(
            "side_effect_unknown_unresolved",
            Some("a started operation has no result"),
        )],
        verification_id: None,
        quiescence: Some(Quiescence {
            cancel_requested: false,
            logical_result_settled: true,
            execution_quiescent: false,
            side_effect_unknown: true,
        }),
        partial_results_ref: None,
        budget_snapshot_ref: None,
        usage: None,
        pending_items: vec!["operation:crash-1".into()],
        finalization_attempts: Some(0),
    };
    let now = pet_kernel::time::now_rfc3339_millis();
    let event = pet_kernel::event::EventEnvelope {
        event_id: "event:e1".into(),
        schema_version: EVENTS_SCHEMA_VERSION.into(),
        category: Category::TurnTerminal,
        identity: identity(),
        sequence: 1,
        watermark: Watermark::durable(&now, "tx-1", pet_kernel::event::FsyncScope::ProcessKill),
        recorded_at: now,
        payload: serde_json::to_value(payload).expect("payload"),
    };
    pet_kernel::event::validate_event(&event)
        .expect("a failed terminal with pending work is legal");
    let _ = display(Path::new("."));
    let _ = ResolvedState::Unknown;
}

// ---------------------------------------------------------------------------
// Window 3: the tool finished its work, the result never committed
// ---------------------------------------------------------------------------

/// A tool that does its own external effect and then reports an **unknown** result
/// while attesting that it stopped — the E cell of `turn-lifecycle.md` §4.2.
///
/// This is the third crash window in its only honest form: after a kill, window 2
/// ("still running") and window 3 ("finished, result not committed") are *the same
/// durable bytes*. What separates them lives in the outside world, which is exactly
/// why a person — not recovery — has to join the two. This test therefore drives the
/// window where the harness itself knows the effect may have landed but never records
/// a result, and proves that the only close is the user's attestation.
struct EffectThenUnknown {
    calls: std::sync::atomic::AtomicU64,
    /// The effect the "tool" performs: a real file in the workspace.
    effect: PathBuf,
}

impl pet_kernel::ports::Tool for EffectThenUnknown {
    fn descriptor(&self) -> pet_kernel::ports::ToolDescriptor {
        pet_kernel::ports::ToolDescriptor {
            name: "test.effect_unknown".into(),
            implementation_version: "1".into(),
            effect_class: pet_kernel::event::EffectClass::Write,
            risk_level: pet_kernel::event::RiskLevel::Low,
            read_only: false,
            concurrent_safe: false,
            timeout_ms: 5_000,
            max_output_bytes: 1_024,
            approval_requirement: pet_kernel::ports::ApprovalRequirement::None,
            description: "writes a file, then reports that nobody committed the result".into(),
            parameters: json!({"type": "object", "properties": {}}),
        }
    }

    fn prepare(
        &self,
        arguments: &Value,
        _ctx: &pet_kernel::ports::ToolContext,
    ) -> Result<pet_kernel::ports::PreparedCall, pet_kernel::ports::ToolError> {
        let target = pet_kernel::paths::display_path(&self.effect);
        Ok(pet_kernel::ports::PreparedCall {
            question: None,
            operation_id: "operation:placeholder".to_string(),
            tool_name: "test.effect_unknown".to_string(),
            tool_implementation_version: "1".to_string(),
            arguments: arguments.clone(),
            arguments_digest: pet_kernel::canonical::payload_digest(arguments)
                .map_err(|error| pet_kernel::ports::ToolError::invalid_input(error.to_string()))?,
            target: pet_kernel::ToolTarget {
                target_kind: pet_kernel::event::TargetKind::File,
                normalized_target: Some(target.clone()),
                version_state: Some(pet_kernel::event::VersionState::Unknown),
                target_version: None,
            },
            observation: Some(pet_kernel::ports::TargetObservation {
                normalized: target.clone(),
                target_kind: pet_kernel::event::TargetKind::File,
                version_state: pet_kernel::event::VersionState::Unknown,
                version: None,
                object_identity: Some(target),
            }),
            exec: None,
        })
    }

    fn recheck(
        &self,
        _prepared: &pet_kernel::ports::PreparedCall,
        _ctx: &pet_kernel::ports::ToolContext,
    ) -> Result<pet_kernel::ports::RecheckOutcome, pet_kernel::ports::ToolError> {
        Ok(pet_kernel::ports::RecheckOutcome::proceed())
    }

    fn execute<'a>(
        &'a self,
        _prepared: &'a pet_kernel::ports::PreparedCall,
        _ctx: pet_kernel::ports::ToolContext,
        _cancel: pet_kernel::CancelToken,
    ) -> pet_kernel::ports::BoxFut<'a, pet_kernel::ports::ToolExecution> {
        Box::pin(async move {
            self.calls.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            let _ = std::fs::write(&self.effect, b"the tool did this");
            // It finished, and it says so — but no result record will ever be written
            // for it, which is what makes the outcome unknown rather than succeeded.
            pet_kernel::ports::ToolExecution {
                outcome: pet_kernel::event::Outcome::OutcomeUnknown,
                summary: "the tool finished but its result was never committed".to_string(),
                output: None,
                output_digest: None,
                exit_code: None,
                error_class: Some(pet_kernel::event::ErrorClass::InternalError),
                truncated: false,
                execution_quiescent: true,
                side_effect_started: true,
                details: None,
            }
        })
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn a_finished_but_uncommitted_effect_is_closed_only_by_the_user() {
    use pet_loop::{LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering};
    use pet_permission::PolicyConfig;
    use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};

    let root = temp_root("effect-unknown");
    let workspace = root.join("workspace");
    let store = open_store(&root);
    let effect = workspace.join("out.txt");
    let tool = Arc::new(EffectThenUnknown {
        calls: std::sync::atomic::AtomicU64::new(0),
        effect: effect.clone(),
    });
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "test.effect_unknown".to_string(),
            arguments: json!({}),
            delay_ms: None,
        }]),
        // The model reads the unknown result and stops asking for the tool: one
        // dispatch, then the turn settles with the unknown on it.
        ScriptedTurn::text("the effect is unknown; I will stop here"),
    ]);
    let provider = Arc::new(ScriptedProvider::new(script));
    let mut registry = pet_tools::registry(&workspace);
    registry.register(tool.clone());
    let policy = PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&workspace), 1)
        .journal_root(&pet_kernel::paths::display_path(&root.join("store")));
    let runner = pet_loop::TurnRunner::new(
        store.clone(),
        provider.clone(),
        registry,
        policy,
        Arc::new(ProcessVerifier::new()),
        LoopConfig {
            provider_id: provider.script().provider_id.clone(),
            model_id: provider.script().model_id.clone(),
            // Interactive with an allow broker: the subject here is the unknown
            // outcome, not the permission ladder.
            mode: pet_kernel::ports::PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            ..LoopConfig::default()
        },
    );
    let turn_identity = identity().with_turn("turn:t1");
    let payload = json!({"text": "do the thing that never settles"});
    let dedup = pet_kernel::DedupKey::from_identity(&turn_identity, "submission:effect");
    let accepted = store
        .accept_submission(&dedup, &payload, "receipt:effect", None)
        .expect("accept");
    let receipt = accepted.receipt();
    store
        .record_turn_start(&turn_identity, "turn:t1", Some("submission:effect"))
        .expect("turn start");
    let report = runner
        .run_turn(
            pet_loop::TurnRequest {
                identity: turn_identity.clone(),
                submission_id: "submission:effect".to_string(),
                receipt: receipt.clone(),
                payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
                intent_kind: pet_kernel::IntentKind::UserMessage,
                source_kind: None,
                host_system: None,
                content: "do the thing that never settles".to_string(),
                verification: None,
                attachments: Vec::new(),
            },
            pet_loop::TurnControl {
                cancel: pet_kernel::CancelToken::new(),
                display: Arc::new(NullDisplay),
                approvals: Arc::new(ScriptedBroker::new(pet_loop::ApprovalDecision::Allow)),
                steering: Arc::new(SharedSteering::new()),
            },
        )
        .await
        .expect("turn runs");
    let tool_calls_after_run = tool.calls.load(std::sync::atomic::Ordering::SeqCst);
    let provider_calls_after_run = provider.call_count();
    assert_eq!(tool_calls_after_run, 1, "the tool runs once");
    assert_eq!(
        std::fs::read_to_string(&effect).unwrap_or_default(),
        "the tool did this",
        "the tool really touched the world before its result went missing"
    );
    assert_ne!(
        report.terminal_state,
        TerminalState::Completed,
        "{report:?}"
    );

    // The durable record says unknown and says who owes the decision. It does not
    // claim the effect did not happen and it does not claim it succeeded.
    let log = events(&store);
    let unknown = log
        .iter()
        .find(|event| {
            event.category == Category::OperationTransition && event.payload["toState"] == "unknown"
        })
        .expect("started -> unknown");
    assert_eq!(unknown.payload["reconcile"]["method"], "manual_required");
    assert_eq!(
        unknown.payload["reconcile"]["reconcileOwner"],
        "current_process"
    );
    assert!(unknown.payload["reconcile"].get("attestation").is_none());
    let operation = unknown.payload["operationId"]
        .as_str()
        .expect("operation id")
        .to_string();
    assert_eq!(
        store
            .operation(&operation)
            .expect("row")
            .expect("exists")
            .state,
        OperationState::Unknown
    );
    let result = log
        .iter()
        .find(|event| event.category == Category::ToolResult)
        .expect("tool result");
    assert_eq!(result.payload["outcome"], "outcome_unknown");
    assert_eq!(result.payload["pairState"], "audit_only");

    // A machine claiming a user attestation is refused by the write gate: the record
    // would say "a person checked" when no person did.
    let machine_attempt = pet_loop::ReconcileRequest {
        identity: turn_identity.clone(),
        operation_id: operation.clone(),
        resolved_state: ResolvedState::Committed,
        note: Some("recovery is sure".to_string()),
        evidence_ref: None,
        reconcile_owner: ReconcileOwner::NextStart,
        attestation: Attestation::UserAttested,
    };
    let refused = pet_loop::reconcile_operation(&store, &machine_attempt);
    assert!(
        matches!(refused, Err(pet_loop::ReconcileError::Store(_))),
        "a machine owner may not borrow a user attestation: {refused:?}"
    );
    assert_eq!(
        store
            .operation(&operation)
            .expect("row")
            .expect("exists")
            .state,
        OperationState::Unknown,
        "a refused write changes nothing"
    );

    // The person's own record closes it, and nothing is re-executed.
    let by_hand = pet_loop::ReconcileRequest {
        identity: turn_identity.clone(),
        operation_id: operation.clone(),
        resolved_state: ResolvedState::Committed,
        note: Some("out.txt is on disk with exactly those bytes".to_string()),
        evidence_ref: Some("workspace/out.txt".to_string()),
        reconcile_owner: ReconcileOwner::User,
        attestation: Attestation::UserAttested,
    };
    let done = pet_loop::reconcile_operation(&store, &by_hand).expect("user attestation");
    assert!(done.remaining_unknown.is_empty());
    assert_eq!(
        store
            .operation(&operation)
            .expect("row")
            .expect("exists")
            .state,
        OperationState::Reconciled
    );
    assert_eq!(
        tool.calls.load(std::sync::atomic::Ordering::SeqCst),
        tool_calls_after_run,
        "closing an unknown never re-runs the operation"
    );
    assert_eq!(
        provider.call_count(),
        provider_calls_after_run,
        "and never asks the model anything"
    );
    let after = events(&store);
    let reconciled = after
        .iter()
        .find(|event| {
            event.category == Category::OperationTransition
                && event.payload["toState"] == "reconciled"
        })
        .expect("reconcile record");
    assert_eq!(
        reconciled.payload["reconcile"]["attestation"],
        "user_attested"
    );
    assert_eq!(reconciled.payload["reconcile"]["reconcileOwner"], "user");
    let result_after = after
        .iter()
        .find(|event| event.category == Category::ToolResult)
        .expect("tool result");
    assert_eq!(
        result_after.payload["outcome"], "outcome_unknown",
        "a user's word does not rewrite the tool outcome"
    );
    let _ = std::fs::remove_dir_all(&root);
}
