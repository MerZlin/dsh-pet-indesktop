//! D4.5-A6: the cancel resolution a **client** can read.
//!
//! The ruling for this batch (`evidence/45/D4.5-A6-FINAL-BOUNDARIES-2026-11-14.md` §2)
//! is that the record the harness writes must be readable by a `serve` client through
//! the existing turn event stream — the same 19 fields, associated with the turn, not a
//! second summary and not a field hung off `SessionTerminalData`. These tests therefore
//! drive the real stdio server (real store, real approvals, real scripted provider),
//! cancel a real turn, and read the record back over the wire:
//!
//! 1. a cancelled turn publishes exactly one `cancel_resolution` record, its payload is
//!    the durable record (validated against `turn-lifecycle.schema.json`), it is
//!    associated with the turn, and the facts it states are recomputable from the
//!    durable `tool_result` rows the same stream carries;
//! 2. a turn that was never cancelled publishes none — and "none" is established by a
//!    successful full read, never by a failed one (`不可读不等于无问题`);
//! 3. an `owner_destroy` cancel keeps `quiescenceAttested=false` and
//!    `executionQuiescent=false`, so a client that trusts the record does not project a
//!    stop that nobody attested.
//!
//! No test sleeps to reach a state: the cancel lands after the tool's own `tool_call`
//! record appears in the stream (a record barrier), and every read is bounded.

use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, ChildStdout, Command, Stdio};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use pet_kernel::canonical::payload_digest;

const CANCEL_RESOLUTION: &str = "cancel_resolution";
const CANCEL_PAYLOAD_KEYS: [&str; 19] = [
    "cancelReason",
    "requestedBy",
    "requestedAt",
    "ackAt",
    "summaryKind",
    "modelCallsAfterCancel",
    "finalizationAttemptsAfterCancel",
    "toolResolutions",
    "partialResultsDigest",
    "partialResultsRef",
    "logicalResultSettled",
    "executionQuiescent",
    "sideEffectUnknown",
    "gracefulWindowMs",
    "forcedTermination",
    "cascadedChildTurns",
    "reconcileOwner",
    "partialFacts",
    "quiescenceAttested",
];

// ---------------------------------------------------------------------------
// Fixture: a real `pet-harness serve --stdio` process
// ---------------------------------------------------------------------------

struct ServerProcess {
    child: Child,
}

impl Drop for ServerProcess {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-serve-cancel-{label}-{}-{}",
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

fn spawn(root: &Path, script: &Path) -> (ServerProcess, Client) {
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
        // The turn under test hangs in `test.sleep`, which the production registry does
        // not carry (H0-B14): a cancel has to land while a *tool* is in flight.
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

struct Client {
    stdin: ChildStdin,
    reader: BufReader<ChildStdout>,
    pending: Option<Value>,
    next_id: u64,
    /// Every durable envelope this connection saw, in arrival order.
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

    fn hello_and_attach(&mut self, session: &str) {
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
                "identity": self.identity(session),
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

    fn identity(&self, session: &str) -> Value {
        json!({
            "profileId": self.profile,
            "instanceId": self.scope["instanceId"],
            "instanceEpoch": self.scope["instanceEpoch"],
            "backendId": "backend:local-harness",
            "sessionId": session,
            "branchId": "branch:main",
        })
    }

    /// Submits one turn and returns its turn id (the receipt names it).
    fn submit(&mut self, session: &str, text: &str) -> String {
        let response = self.call(
            "session.submit",
            json!({
                "identity": self.identity(session),
                "submission": {
                    "submissionId": "submission:serve-cancel-1",
                    "payload": {"text": text},
                },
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

    /// Waits for a durable record the client can see, using the stream itself as the
    /// barrier (no clock, no guess).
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
                "the stream never carried {what}; categories seen: {:?}",
                self.events
                    .iter()
                    .map(|event| event["category"].as_str().unwrap_or("").to_string())
                    .collect::<Vec<_>>()
            );
            let frame = match self.read_frame(remaining.min(Duration::from_millis(250))) {
                Some(frame) => frame,
                None => continue,
            };
            if frame["method"] == "event" && frame["params"]["class"] == "durable" {
                self.events.push(frame["params"]["envelope"].clone());
            }
        }
    }

    fn wait_for_sleep_started(&mut self) {
        let call = self.wait_for_durable(
            "the long tool's tool_call",
            |event| {
                event["category"] == json!("tool_call")
                    && event["payload"]["toolName"] == json!("test.sleep")
            },
            Duration::from_secs(60),
        );
        let operation = call["payload"]["operationId"].clone();
        self.wait_for_durable(
            "the long tool's started transition",
            |event| {
                event["category"] == json!("operation_transition")
                    && event["payload"]["operationId"] == operation
                    && event["payload"]["toState"] == json!("started")
            },
            Duration::from_secs(60),
        );
    }

    fn wait_for_cancel_resolution(&mut self, turn_id: &str) {
        self.wait_for_durable(
            "the cancelled turn's resolution after its terminal",
            |event| event["category"] == json!(CANCEL_RESOLUTION) && turn_of(event) == turn_id,
            Duration::from_secs(120),
        );
    }

    fn cancel(&mut self, session: &str, turn_id: &str, reason: &str) -> Value {
        let mut identity = self.identity(session);
        identity["turnId"] = json!(turn_id);
        let response = self.call(
            "turn.cancel",
            json!({"identity": identity, "reason": reason}),
            Duration::from_secs(30),
        );
        assert_eq!(response["result"]["kind"], "cancel", "{response}");
        response
    }

    /// A full read of the branch's durable log over the public `event.fetch` path.
    ///
    /// This is how a client that attached late reads the turn: it must succeed, and it
    /// must return the same envelopes the live stream carried.
    fn fetch_all(&mut self, session: &str) -> Vec<Value> {
        let mut collected: Vec<Value> = Vec::new();
        let mut from = 1u64;
        for _ in 0..16 {
            let response = self.call(
                "event.fetch",
                json!({
                    "identity": self.identity(session),
                    "fromSequence": from,
                    "limitEvents": 200,
                    "instance": self.scope,
                }),
                Duration::from_secs(30),
            );
            let result = &response["result"];
            assert_eq!(result["kind"], "fetch", "{response}");
            let batch = result["events"].as_array().cloned().unwrap_or_default();
            for frame in &batch {
                collected.push(frame["envelope"].clone());
            }
            if result["exhausted"] == json!(true) {
                return collected;
            }
            let next = result["nextSequence"].as_u64().unwrap_or(from);
            assert!(next > from, "a fetch that makes no progress: {response}");
            from = next;
        }
        panic!("the branch did not fit in 16 bounded fetch pages");
    }

    fn shutdown(&mut self) {
        let _ = self.call(
            "server.shutdown",
            json!({"owner": true}),
            Duration::from_secs(10),
        );
    }
}

// ---------------------------------------------------------------------------
// Helpers over the envelopes a client can see
// ---------------------------------------------------------------------------

fn records(events: &[Value], category: &str) -> Vec<Value> {
    events
        .iter()
        .filter(|event| event["category"] == json!(category))
        .map(|event| event["payload"].clone())
        .collect()
}

fn turn_of(event: &Value) -> &str {
    event["identity"]["turnId"].as_str().unwrap_or_default()
}

/// The facts the record states, recomputed from the durable `tool_result` rows that the
/// same stream carries: a committed success named by its own record digest.
fn facts_from_durable(events: &[Value], turn: &str) -> Vec<String> {
    let committed: Vec<String> = events
        .iter()
        .filter(|event| event["category"] == json!("operation_transition"))
        .filter(|event| event["payload"]["toState"] == json!("committed"))
        .filter(|event| turn_of(event) == turn)
        .filter_map(|event| event["payload"]["operationId"].as_str().map(str::to_string))
        .collect();
    let mut facts: Vec<String> = events
        .iter()
        .filter(|event| event["category"] == json!("tool_result"))
        .filter(|event| event["payload"]["outcome"] == json!("succeeded"))
        .filter(|event| turn_of(event) == turn)
        .filter_map(|event| {
            let operation = event["payload"]["operationId"].as_str()?;
            if !committed.iter().any(|id| id == operation) {
                return None;
            }
            let digest = payload_digest(&event["payload"]).expect("payload digest");
            Some(format!("operation:{operation}:succeeded:{digest}"))
        })
        .collect();
    facts.sort_by(|left, right| left.as_bytes().cmp(right.as_bytes()));
    facts.dedup();
    facts
}

fn contracts_dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .and_then(|path| path.parent())
        .expect("workspace root")
        .join("contracts")
}

fn turn_lifecycle_validator() -> jsonschema::Validator {
    let path = contracts_dir().join("turn-lifecycle.schema.json");
    let text = std::fs::read_to_string(&path)
        .unwrap_or_else(|error| panic!("cannot read {}: {error}", path.display()));
    let schema: Value = serde_json::from_str(&text).expect("turn-lifecycle schema parses");
    jsonschema::validator_for(&schema).expect("turn-lifecycle schema compiles")
}

/// The record the client read, wrapped the way the contract document is shaped, must be
/// schema-valid: identity and time come from the envelope the record rode in on.
fn assert_record_is_contract_valid(event: &Value) {
    let record = json!({
        "recordKind": "cancel_resolution",
        "schemaVersion": "g1-turn-lifecycle-v1",
        "recordId": format!("cancel:{}", turn_of(event).replace(':', "-")),
        "turnId": turn_of(event),
        "identity": event["identity"].clone(),
        "recordedAt": event["recordedAt"].clone(),
        "cancel": event["payload"].clone(),
    });
    let validator = turn_lifecycle_validator();
    let errors: Vec<String> = validator
        .iter_errors(&record)
        .map(|error| format!("{error} at {}", error.instance_path))
        .collect();
    assert!(
        errors.is_empty(),
        "the record a client reads is not the contract's record:\n{}\nrecord: {}",
        errors.join("\n"),
        serde_json::to_string_pretty(&record).unwrap_or_default()
    );
}

/// The turn that starts with a read and then hangs in `test.sleep`, so a cancel lands
/// with one committed operation and one cooperative tool in flight.
fn read_then_sleep_turn(workspace: &Path) -> Value {
    let note = workspace.join("note.txt");
    std::fs::write(&note, b"the read succeeds before the cancel\n").expect("note");
    json!([
        {
            "toolCalls": [
                {"name": "fs.read", "arguments": {"path": display(&note)}},
                {"name": "test.sleep", "arguments": {"ms": 30000}},
            ],
            "finishReason": "tool_use",
        },
        {"text": "the cancel ends the turn", "finishReason": "stop"},
    ])
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

/// The whole point of the batch: after a cancel, a client reads the cancel resolution
/// over `event.fetch`, associated with its turn, holding the contract's 19 fields and a
/// fact list that reproduces from the durable rows the client can also read.
#[test]
fn a_client_reads_the_same_cancel_resolution_the_turn_wrote() {
    let root = temp_root("read-back");
    let script = write_script(&root, read_then_sleep_turn(&root.join("workspace")));
    let (_server, mut client) = spawn(&root, &script);
    client.hello_and_attach("session:serve-cancel");
    let turn = client.submit(
        "session:serve-cancel",
        "read the note, then run a long probe",
    );

    client.wait_for_sleep_started();
    let ack = client.cancel("session:serve-cancel", &turn, "user_stop");
    assert_eq!(ack["result"]["cancelRequested"], json!(true), "{ack}");
    client.wait_for_durable(
        "the turn terminal",
        |event| event["category"] == json!("turn_terminal"),
        Duration::from_secs(120),
    );

    client.wait_for_cancel_resolution(&turn);
    let events = client.fetch_all("session:serve-cancel");
    let published = records(&events, CANCEL_RESOLUTION);
    assert_eq!(
        published.len(),
        1,
        "a cancelled turn publishes exactly one cancel resolution; categories: {:?}",
        events
            .iter()
            .map(|event| event["category"].as_str().unwrap_or("").to_string())
            .collect::<Vec<_>>()
    );
    let record_event = events
        .iter()
        .find(|event| event["category"] == json!(CANCEL_RESOLUTION))
        .expect("the record event");
    assert_eq!(
        turn_of(record_event),
        turn,
        "the record is associated with the turn it resolves"
    );
    assert_record_is_contract_valid(record_event);

    let cancel = &record_event["payload"];
    for key in CANCEL_PAYLOAD_KEYS {
        assert!(
            cancel.get(key).is_some(),
            "the client-visible record is missing {key}: {cancel}"
        );
    }
    assert_eq!(cancel["cancelReason"], json!("user_stop"));
    assert_eq!(cancel["logicalResultSettled"], json!(true));
    assert_eq!(cancel["modelCallsAfterCancel"], json!(0));
    assert_eq!(
        cancel["executionQuiescent"],
        json!(true),
        "both tools are attested stopped: the read committed, the sleep honoured the token"
    );
    assert_eq!(cancel["sideEffectUnknown"], json!(false));
    assert_eq!(cancel["quiescenceAttested"], json!(true));

    // The facts are the durable projection, recomputed from the same stream.
    let expected = facts_from_durable(&events, &turn);
    let facts: Vec<String> = cancel["partialFacts"]
        .as_array()
        .expect("partialFacts")
        .iter()
        .map(|fact| fact.as_str().expect("fact").to_string())
        .collect();
    assert_eq!(facts, expected, "the record's facts are the durable ones");
    assert_eq!(
        facts.len(),
        1,
        "the read committed; the sleep did not: {facts:?}"
    );

    let recomputed = payload_digest(&json!({
        "turnId": turn,
        "partialFacts": facts.clone(),
    }))
    .expect("digest");
    assert_eq!(
        cancel["partialResultsDigest"],
        json!(recomputed),
        "a client can recompute the digest from what the record states"
    );

    // The terminal the client already trusts agrees with the record it just read.
    let terminal = records(&events, "turn_terminal")
        .into_iter()
        .next()
        .expect("terminal");
    assert_eq!(
        terminal["quiescence"]["executionQuiescent"], cancel["executionQuiescent"],
        "the terminal and the record may not disagree about quiescence"
    );

    client.shutdown();
}

/// A turn that was never cancelled publishes no cancel resolution — and the absence is
/// established by a *successful* full read, so a failed read can never read as "no
/// problem".
#[test]
fn a_turn_that_was_not_cancelled_publishes_no_cancel_resolution() {
    let root = temp_root("no-cancel");
    let script = write_script(
        &root,
        json!([{"text": "nothing to stop here", "finishReason": "stop"}]),
    );
    let (_server, mut client) = spawn(&root, &script);
    client.hello_and_attach("session:serve-nocancel");
    let turn = client.submit("session:serve-nocancel", "answer without tools");
    let terminal = client.wait_for_durable(
        "the turn terminal",
        |event| event["category"] == json!("turn_terminal"),
        Duration::from_secs(120),
    );
    assert_eq!(turn_of(&terminal), turn, "the terminal is this turn's");

    let events = client.fetch_all("session:serve-nocancel");
    assert!(
        !events.is_empty() && !records(&events, "turn_terminal").is_empty(),
        "the read has to have succeeded before an absence means anything"
    );
    assert!(
        records(&events, CANCEL_RESOLUTION).is_empty(),
        "a turn that was not cancelled has no cancel resolution"
    );

    client.close_session("session:serve-nocancel");
}

impl Client {
    fn close_session(&mut self, session: &str) {
        let response = self.call(
            "session.detach",
            json!({"identity": self.identity(session), "subscriptionId": "", "reason": "idle"}),
            Duration::from_secs(30),
        );
        // Detaching a subscription that never had an id is refused; what matters is the
        // connection still answers, which the ping proves.
        let _ = response;
        let ping = self.call("ping", json!({"nonce": "after"}), Duration::from_secs(30));
        assert_eq!(ping["result"]["kind"], json!("ping"), "{ping}");
        self.shutdown();
    }
}

/// `owner_destroy` is the one reason that cannot attest a stop. A client that reads the
/// record must not project quiescence it does not have.
#[test]
fn an_owner_destroy_record_does_not_project_quiescence() {
    let root = temp_root("owner-destroy");
    let script = write_script(&root, read_then_sleep_turn(&root.join("workspace")));
    let (_server, mut client) = spawn(&root, &script);
    client.hello_and_attach("session:serve-owner-destroy");
    let turn = client.submit("session:serve-owner-destroy", "read the note, then probe");

    client.wait_for_sleep_started();
    client.cancel("session:serve-owner-destroy", &turn, "owner_destroy");
    client.wait_for_durable(
        "the turn terminal",
        |event| event["category"] == json!("turn_terminal"),
        Duration::from_secs(120),
    );

    client.wait_for_cancel_resolution(&turn);
    let events = client.fetch_all("session:serve-owner-destroy");
    let published = records(&events, CANCEL_RESOLUTION);
    assert_eq!(published.len(), 1, "one record for the destroyed owner");
    let record_event = events
        .iter()
        .find(|event| event["category"] == json!(CANCEL_RESOLUTION))
        .expect("the record event");
    assert_record_is_contract_valid(record_event);
    let cancel = &record_event["payload"];
    assert_eq!(cancel["cancelReason"], json!("owner_destroy"));
    assert_eq!(cancel["requestedBy"], json!("owner_process"));
    assert_eq!(
        cancel["quiescenceAttested"],
        json!(false),
        "the process that had to attest is the one going away"
    );
    assert_eq!(
        cancel["executionQuiescent"],
        json!(false),
        "a client must not project a stop nobody attested"
    );
    assert_eq!(cancel["reconcileOwner"], json!("next_start"));

    let terminal = records(&events, "turn_terminal")
        .into_iter()
        .next()
        .expect("terminal");
    assert_eq!(
        terminal["quiescence"]["executionQuiescent"],
        json!(false),
        "the terminal agrees: unattested is not stopped"
    );

    client.shutdown();
}
