//! Manual `/compact`: a real `session.compact` RPC over the durable compaction path.
//!
//! The first tests in this file were written before `session.compact` existed: on that
//! build every call was `-32601 method_not_found`, so they pin the missing capability and
//! the schema/result shape instead of a stub.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::sync::Semaphore;

use pet_harness::{Harness, HarnessConfig};
use pet_kernel::event::{Category, EventEnvelope};
use pet_kernel::ports::{
    BoxFut, FinishReason, ModelLimits, Provider, ProviderError, ProviderErrorClass,
    ProviderOutcome, ProviderRequest, ProviderSink, Usage,
};
use pet_kernel::{CancelToken, Identity};
use pet_loop::{ApprovalDecision, NullDisplay, ScriptedBroker, SharedSteering, TurnControl};
use pet_store::{NewEvent, Store};

const PROFILE: &str = "profile:compact";
const INSTANCE: &str = "instance:compact";
const BACKEND: &str = "backend:local-harness";
const SESSION: &str = "session:compact";
const BRANCH: &str = "branch:main";
const EPOCH: u64 = 1;

const SUMMARY_ANSWER: &str =
    r#"{"unfinished":["the final check was not run"],"facts":[],"decisions":[]}"#;

struct ProbeProvider {
    requests: Mutex<Vec<ProviderRequest>>,
    summary_calls: AtomicUsize,
    main_calls: AtomicUsize,
    summary_answer: Mutex<String>,
    summary_failure: Mutex<Option<String>>,
    summary_hold: Mutex<Option<Arc<Semaphore>>>,
    main_hold: Mutex<Option<Arc<Semaphore>>>,
}

impl ProbeProvider {
    fn new() -> ProbeProvider {
        ProbeProvider {
            requests: Mutex::new(Vec::new()),
            summary_calls: AtomicUsize::new(0),
            main_calls: AtomicUsize::new(0),
            summary_answer: Mutex::new(SUMMARY_ANSWER.to_string()),
            summary_failure: Mutex::new(None),
            summary_hold: Mutex::new(None),
            main_hold: Mutex::new(None),
        }
    }

    fn hold_summary(&self, gate: Arc<Semaphore>) {
        *self.summary_hold.lock().expect("summary hold") = Some(gate);
    }

    fn release_summary(&self) {
        *self.summary_hold.lock().expect("summary hold") = None;
    }

    fn hold_main(&self, gate: Arc<Semaphore>) {
        *self.main_hold.lock().expect("main hold") = Some(gate);
    }

    fn fail_summary(&self, message: &str) {
        *self.summary_failure.lock().expect("summary failure") = Some(message.to_string());
    }

    fn requests(&self) -> Vec<ProviderRequest> {
        self.requests.lock().expect("requests").clone()
    }

    fn summary_requests(&self) -> usize {
        self.summary_calls.load(Ordering::SeqCst)
    }

    fn main_requests(&self) -> usize {
        self.main_calls.load(Ordering::SeqCst)
    }

    fn summary_request_snapshot(&self) -> Vec<ProviderRequest> {
        self.requests()
            .into_iter()
            .filter(is_summary_request)
            .collect()
    }
}

fn is_summary_request(request: &ProviderRequest) -> bool {
    request
        .messages
        .iter()
        .any(|message| message.text.starts_with(pet_context::SUMMARY_REQUEST_RULE))
}

impl Provider for ProbeProvider {
    fn provider_id(&self) -> &str {
        "provider:compact-probe"
    }

    fn default_model_id(&self) -> &str {
        "model:compact-probe"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(ModelLimits {
            context_window: 60_000,
            max_output_tokens: 2_000,
        })
    }

    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        let summary = is_summary_request(&request);
        self.requests.lock().expect("requests").push(request);
        if summary {
            self.summary_calls.fetch_add(1, Ordering::SeqCst);
        } else {
            self.main_calls.fetch_add(1, Ordering::SeqCst);
        }
        let hold = if summary {
            self.summary_hold.lock().expect("summary hold").clone()
        } else {
            self.main_hold.lock().expect("main hold").clone()
        };
        let summary_answer = self.summary_answer.lock().expect("summary answer").clone();
        let summary_failure = self
            .summary_failure
            .lock()
            .expect("summary failure")
            .clone();
        Box::pin(async move {
            if let Some(gate) = hold {
                tokio::select! {
                    biased;
                    _ = cancel.cancelled() => return Err(ProviderError::cancelled()),
                    permit = gate.acquire() => {
                        if let Ok(permit) = permit {
                            permit.forget();
                        }
                    }
                }
            }
            if cancel.is_cancelled() {
                return Err(ProviderError::cancelled());
            }
            if summary {
                if let Some(message) = summary_failure {
                    return Err(ProviderError::new(ProviderErrorClass::Internal, message));
                }
                let usage = Usage::reported(40, 8);
                sink.on_text(&summary_answer);
                sink.on_usage(usage.clone());
                return Ok(ProviderOutcome {
                    finish_reason: FinishReason::Stop,
                    usage,
                    text: summary_answer,
                    reasoning: String::new(),
                    tool_calls: Vec::new(),
                    attempts: 1,
                });
            }
            let answer = "main answer";
            let usage = Usage::reported(20, 4);
            sink.on_text(answer);
            sink.on_usage(usage.clone());
            Ok(ProviderOutcome {
                finish_reason: FinishReason::Stop,
                usage,
                text: answer.to_string(),
                reasoning: String::new(),
                tool_calls: Vec::new(),
                attempts: 1,
            })
        })
    }
}

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-session-compact-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn harness_with(root: &Path, provider: Arc<ProbeProvider>) -> Arc<Harness> {
    harness_with_epoch(root, provider, EPOCH)
}

fn harness_with_epoch(root: &Path, provider: Arc<ProbeProvider>, epoch: u64) -> Arc<Harness> {
    let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.profile_id = PROFILE.to_string();
    config.instance_id = INSTANCE.to_string();
    config.instance_epoch = epoch;
    config.backend_id = BACKEND.to_string();
    let harness = Harness::open(config)
        .expect("harness opens")
        .with_provider(provider);
    Arc::new(harness)
}

fn identity(session: &str, branch: &str, epoch: u64) -> Identity {
    Identity::new(PROFILE, INSTANCE, epoch, BACKEND, session, branch)
}

fn digest(seed: char) -> String {
    format!("sha256:{}", seed.to_string().repeat(64))
}

fn reference(seed: char, preview: &str) -> Value {
    let digest = digest(seed);
    json!({
        "blobId": format!("blob:{digest}"),
        "digest": digest,
        "totalBytes": preview.len(),
        "preview": preview,
        "durability": "fsynced",
        "reachable": true,
    })
}

fn seeded_body(label: &str, seed: u64) -> String {
    format!("{label} {seed} {}", "x".repeat(1_200))
}

/// Writes complete turns the way the loop writes them: durable and published.
fn seed_turns(store: &Store, session: &str, branch: &str, turns: u64) -> Vec<EventEnvelope> {
    let label: String = format!("{session}-{branch}")
        .chars()
        .map(|character| {
            if character.is_ascii_alphanumeric() || character == '-' || character == '_' {
                character
            } else {
                '-'
            }
        })
        .collect();
    let mut events = Vec::new();
    for turn in 0..turns {
        let turn_id = format!("turn:seed{}", turn + 1);
        let identity = identity(session, branch, EPOCH).with_turn(&turn_id);
        let task = seeded_body("seeded task", turn + 1);
        events.push(NewEvent::new(
            format!("event:{label}-seed{}-user", turn + 1),
            Category::UserIntent,
            &identity,
            json!({
                "submissionId": format!("submission:seed{}", turn + 1),
                "acceptanceReceiptRef": format!("receipt:seed{}", turn + 1),
                "intentKind": "user_message",
                "sourceKind": "cli",
                "payloadDigest": digest('a'),
                "canonicalizationVersion": "g1-cjson-v1",
                "contentRef": reference('b', &task),
            }),
        ));
        events.push(NewEvent::new(
            format!("event:{label}-seed{}-answer", turn + 1),
            Category::ModelMessage,
            &identity,
            json!({
                "requestId": format!("request:seed{}", turn + 1),
                "providerId": "test-scripted",
                "modelId": "test-model",
                "finishReason": "stop",
                "blocks": [{"kind": "text", "text": seeded_body("seeded answer", turn + 1)}],
            }),
        ));
    }
    let written = store.append_events(events).expect("seed events");
    let last = written
        .iter()
        .map(|event| event.sequence)
        .max()
        .unwrap_or(0);
    store
        .publish_through(session, branch, last)
        .expect("publish the seed");
    store
        .read_all_events(session, branch)
        .expect("seeded events readable")
}

fn events_of(harness: &Harness, session: &str, branch: &str) -> Vec<EventEnvelope> {
    harness
        .store()
        .read_all_events(session, branch)
        .expect("events readable")
}

fn compactions_of(harness: &Harness, session: &str, branch: &str) -> Vec<EventEnvelope> {
    events_of(harness, session, branch)
        .into_iter()
        .filter(|event| event.category == Category::ContextCompaction)
        .collect()
}

fn user_event(harness: &Harness, session: &str, branch: &str, turn_id: &str) -> EventEnvelope {
    events_of(harness, session, branch)
        .into_iter()
        .find(|event| {
            event.category == Category::UserIntent
                && event.identity.turn_id.as_deref() == Some(turn_id)
        })
        .unwrap_or_else(|| panic!("no user intent for {turn_id} on {session}/{branch}"))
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
    events: jsonschema::Validator,
}

impl Contract {
    fn load() -> Contract {
        let load = |name: &str| {
            let path = contracts_dir().join(name);
            let text = std::fs::read_to_string(&path)
                .unwrap_or_else(|error| panic!("cannot read {}: {error}", path.display()));
            let schema: Value = serde_json::from_str(&text)
                .unwrap_or_else(|error| panic!("{} is not JSON: {error}", path.display()));
            jsonschema::validator_for(&schema).expect("schema compiles")
        };
        Contract {
            frame: load("ipc.schema.json"),
            events: load("events.schema.json"),
        }
    }

    fn assert_frame(&self, frame: &Value, what: &str) {
        let errors: Vec<String> = self
            .frame
            .iter_errors(frame)
            .map(|error| format!("{error} at {}", error.instance_path))
            .collect();
        assert!(
            errors.is_empty(),
            "{what} is not schema-valid:\n{}\nframe: {}",
            errors.join("\n"),
            serde_json::to_string_pretty(frame).unwrap_or_default()
        );
    }

    fn assert_frame_rejected(&self, frame: &Value, what: &str) {
        let errors: Vec<String> = self
            .frame
            .iter_errors(frame)
            .map(|error| format!("{error} at {}", error.instance_path))
            .collect();
        assert!(
            !errors.is_empty(),
            "{what} must be refused by the ipc schema, but validated:\n{}",
            serde_json::to_string_pretty(frame).unwrap_or_default()
        );
    }

    fn assert_event(&self, event: &EventEnvelope, what: &str) {
        let value = serde_json::to_value(event).expect("event serializes");
        let errors: Vec<String> = self
            .events
            .iter_errors(&value)
            .map(|error| format!("{error} at {}", error.instance_path))
            .collect();
        assert!(
            errors.is_empty(),
            "{what} is not schema-valid:\n{}\nevent: {}",
            errors.join("\n"),
            serde_json::to_string_pretty(&value).unwrap_or_default()
        );
    }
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

async fn connected_client(harness: &Arc<Harness>) -> Client {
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
    assert!(hello.get("error").is_none(), "hello must succeed: {hello}");
    client
}

async fn run_main_turn(
    harness: &Arc<Harness>,
    session: &str,
    branch: &str,
    turn: &str,
    text: &str,
) {
    let identity = identity(session, branch, EPOCH).with_turn(turn);
    let submission = format!("submission:{}", turn.replace(':', "-"));
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    };
    harness
        .run_once(identity, &submission, &json!({"text": text}), control)
        .await
        .expect("main turn completes");
}

async fn wait_until(label: &str, mut ready: impl FnMut() -> bool) {
    let deadline = tokio::time::Instant::now() + Duration::from_secs(10);
    while !ready() {
        assert!(
            tokio::time::Instant::now() < deadline,
            "timed out waiting for {label}"
        );
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
}

// ---------------------------------------------------------------------------
// Red-baseline tests: these failed on the build before `session.compact` existed
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn manual_compaction_rpc_completes_records_event_and_leaves_transcript_alone() {
    let root = temp_root("completed");
    let provider = Arc::new(ProbeProvider::new());
    let harness = harness_with(&root, provider.clone());
    let seeded = seed_turns(harness.store(), SESSION, BRANCH, 8);
    let before = seeded.len();
    let contract = Contract::load();
    let mut client = connected_client(&harness).await;

    let frame = client
        .call(
            "session.compact",
            json!({"sessionId": SESSION, "branchId": BRANCH}),
        )
        .await;
    contract.assert_frame(&frame, "session.compact success");
    assert!(
        frame.get("error").is_none(),
        "session.compact must be a real method, not method_not_found: {frame}"
    );
    let result = &frame["result"];
    assert_eq!(result["kind"], json!("sessionCompact"));
    assert_eq!(result["sessionId"], json!(SESSION));
    assert_eq!(result["branchId"], json!(BRANCH));
    assert_eq!(result["status"], json!("completed"));
    assert_eq!(result["reason"], json!("manual"));
    assert!(result["summaryRef"]["digest"]
        .as_str()
        .is_some_and(|digest| digest.starts_with("sha256:")));
    assert!(result["eventId"]
        .as_str()
        .is_some_and(|id| id.starts_with("event:")));
    assert_eq!(result["contextRevision"], json!(1));

    let after = events_of(&harness, SESSION, BRANCH);
    let compactions = compactions_of(&harness, SESSION, BRANCH);
    assert_eq!(compactions.len(), 1, "one cut, one durable record");
    assert_eq!(
        after.len(),
        before + 1,
        "only the compaction record was added"
    );
    let compaction = &compactions[0];
    contract.assert_event(compaction, "manual context_compaction");
    assert_eq!(compaction.event_id, result["eventId"]);
    assert_eq!(compaction.sequence, result["sequence"]);
    assert_eq!(compaction.payload["reason"], json!("manual"));
    assert_eq!(
        compaction.payload["summaryRef"]["digest"],
        result["summaryRef"]["digest"]
    );
    assert_eq!(compaction.identity.turn_id, None);
    assert!(
        compaction.identity.operation_id.is_some(),
        "a manual cut is attributed to its compaction operation, not a turn"
    );

    assert!(
        !after.iter().any(|event| matches!(
            event.category,
            Category::UserIntent | Category::ModelMessage | Category::TurnTerminal
        ) && event.event_id.starts_with("event:compact")),
        "manual compaction must not write a user/model message or a terminal"
    );
    assert!(harness
        .store()
        .turn("turn:compact")
        .expect("turn lookup")
        .is_none());
    let summary_digest = result["summaryRef"]["digest"]
        .as_str()
        .expect("summary digest");
    let blob = harness
        .store()
        .get_blob(summary_digest)
        .expect("summary blob is durable");
    let document: Value = serde_json::from_slice(&blob).expect("summary document JSON");
    assert_eq!(document["kind"], json!("context_compaction_summary"));
    assert!(provider.summary_requests() >= 1, "the summariser was asked");
    let summary_request = provider
        .summary_request_snapshot()
        .pop()
        .expect("summary request recorded");
    assert!(
        summary_request.tools.is_empty(),
        "the summary request offers no tools"
    );

    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn manual_compaction_on_empty_history_is_empty_not_error() {
    let root = temp_root("empty");
    let provider = Arc::new(ProbeProvider::new());
    let harness = harness_with(&root, provider.clone());
    let contract = Contract::load();
    let mut client = connected_client(&harness).await;

    let frame = client
        .call(
            "session.compact",
            json!({"sessionId": SESSION, "branchId": BRANCH}),
        )
        .await;
    contract.assert_frame(&frame, "session.compact empty");
    assert!(frame.get("error").is_none(), "empty is a result: {frame}");
    let result = &frame["result"];
    assert_eq!(result["kind"], json!("sessionCompact"));
    assert_eq!(result["sessionId"], json!(SESSION));
    assert_eq!(result["status"], json!("empty"));
    assert!(result.get("summaryRef").is_none());
    assert!(result.get("eventId").is_none());
    assert_eq!(
        provider.summary_requests(),
        0,
        "empty history never asks the model"
    );
    assert!(events_of(&harness, SESSION, BRANCH).is_empty());
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn manual_compaction_invalid_params_are_invalid_params() {
    let root = temp_root("params");
    let provider = Arc::new(ProbeProvider::new());
    let harness = harness_with(&root, provider);
    let contract = Contract::load();
    let mut client = connected_client(&harness).await;

    let bad_session = client
        .call(
            "session.compact",
            json!({"sessionId": "not-a-namespaced-id"}),
        )
        .await;
    contract.assert_frame(&bad_session, "session.compact invalid_session_id");
    assert_eq!(bad_session["error"]["code"], json!(-32602), "{bad_session}");
    assert_eq!(
        bad_session["error"]["data"]["reason"],
        json!("invalid_session_id")
    );
    assert_eq!(bad_session["error"]["errorName"], json!("invalid_params"));

    let bad_branch = client
        .call(
            "session.compact",
            json!({"sessionId": SESSION, "branchId": "not-a-namespaced-id"}),
        )
        .await;
    contract.assert_frame(&bad_branch, "session.compact invalid_branch_id");
    assert_eq!(bad_branch["error"]["code"], json!(-32602), "{bad_branch}");
    assert_eq!(
        bad_branch["error"]["data"]["reason"],
        json!("invalid_branch_id")
    );

    let unknown = client
        .call(
            "session.compact",
            json!({"sessionId": SESSION, "extra": "not-allowed"}),
        )
        .await;
    contract.assert_frame(&unknown, "session.compact unknown param");
    assert_eq!(unknown["error"]["code"], json!(-32602), "{unknown}");
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn an_ordinary_rpc_error_frame_validates_and_error_name_is_required() {
    let root = temp_root("ordinary-error");
    let provider = Arc::new(ProbeProvider::new());
    let harness = harness_with(&root, provider);
    let contract = Contract::load();
    let mut client = connected_client(&harness).await;

    let frame = client.call("session.explode", json!({})).await;
    contract.assert_frame(&frame, "ordinary error frame");
    assert_eq!(frame["error"]["code"], json!(-32601), "{frame}");
    assert_eq!(frame["error"]["errorName"], json!("method_not_found"));

    let mut missing_name = frame.clone();
    missing_name["error"]
        .as_object_mut()
        .expect("error object")
        .remove("errorName");
    contract.assert_frame_rejected(&missing_name, "error frame without errorName");

    let mut wrong_pair = frame.clone();
    wrong_pair["error"]["errorName"] = json!("invalid_params");
    contract.assert_frame_rejected(&wrong_pair, "code and errorName mismatch");

    let mut unknown_name = frame.clone();
    unknown_name["error"]["errorName"] = json!("not_a_registered_name");
    contract.assert_frame_rejected(&unknown_name, "unknown errorName");

    let mut extra_field = frame.clone();
    extra_field["error"]["hint"] = json!("should not be accepted");
    contract.assert_frame_rejected(&extra_field, "extra field in error object");

    let mut bad_data = frame.clone();
    bad_data["error"]["data"] = json!("data must be an object");
    contract.assert_frame_rejected(&bad_data, "non-object error data");
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn single_branch_resolves_without_branch_id_and_multiple_branches_refuse_to_guess() {
    let root = temp_root("branches");
    let provider = Arc::new(ProbeProvider::new());
    let harness = harness_with(&root, provider.clone());
    let contract = Contract::load();

    // An empty session with no branch at all is still explicit `empty`, not an error.
    let mut client = connected_client(&harness).await;
    let empty = client
        .call("session.compact", json!({"sessionId": SESSION}))
        .await;
    contract.assert_frame(&empty, "empty without branch");
    assert_eq!(empty["result"]["status"], json!("empty"));
    assert!(empty["result"].get("branchId").is_none());

    seed_turns(harness.store(), SESSION, BRANCH, 6);
    let frame = client
        .call("session.compact", json!({"sessionId": SESSION}))
        .await;
    contract.assert_frame(&frame, "single branch resolved");
    assert_eq!(frame["result"]["status"], json!("completed"));
    assert_eq!(frame["result"]["branchId"], json!(BRANCH));

    // A second branch makes the omitted branch ambiguous: refuse and touch neither.
    let other = "branch:alt";
    seed_turns(harness.store(), SESSION, other, 6);
    let before_main = compactions_of(&harness, SESSION, BRANCH).len();
    let before_alt = compactions_of(&harness, SESSION, other).len();
    let refused = client
        .call("session.compact", json!({"sessionId": SESSION}))
        .await;
    assert_eq!(refused["error"]["code"], json!(-32602), "{refused}");
    assert_eq!(refused["error"]["data"]["reason"], json!("branch_required"));
    let branches: Vec<&str> = refused["error"]["data"]["branches"]
        .as_array()
        .expect("branches listed")
        .iter()
        .filter_map(Value::as_str)
        .collect();
    assert!(branches.contains(&BRANCH) && branches.contains(&other));
    assert_eq!(compactions_of(&harness, SESSION, BRANCH).len(), before_main);
    assert_eq!(compactions_of(&harness, SESSION, other).len(), before_alt);

    // Naming the branch compacts exactly that branch, never its sibling.
    let targeted = client
        .call(
            "session.compact",
            json!({"sessionId": SESSION, "branchId": other}),
        )
        .await;
    contract.assert_frame(&targeted, "targeted branch");
    assert_eq!(targeted["result"]["status"], json!("completed"));
    assert_eq!(targeted["result"]["branchId"], json!(other));
    assert_eq!(compactions_of(&harness, SESSION, BRANCH).len(), before_main);
    assert_eq!(
        compactions_of(&harness, SESSION, other).len(),
        before_alt + 1
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn summary_provider_failure_keeps_a_real_cut_and_states_the_fallback() {
    let root = temp_root("fallback");
    let provider = Arc::new(ProbeProvider::new());
    provider.fail_summary("summary endpoint is down");
    let harness = harness_with(&root, provider.clone());
    seed_turns(harness.store(), SESSION, BRANCH, 8);
    let contract = Contract::load();
    let mut client = connected_client(&harness).await;

    let frame = client
        .call("session.compact", json!({"sessionId": SESSION}))
        .await;
    contract.assert_frame(&frame, "fallback compaction");
    assert!(frame.get("error").is_none(), "{frame}");
    let result = &frame["result"];
    assert_eq!(result["status"], json!("completed"));
    assert_eq!(result["reason"], json!("manual"));
    assert_eq!(result["summarySource"], json!("mechanical"));
    assert!(
        result["summaryFallback"]
            .as_str()
            .is_some_and(|reason| reason.contains("summary request failed")),
        "a mechanical fallback must say why: {result}"
    );
    let compactions = compactions_of(&harness, SESSION, BRANCH);
    assert_eq!(compactions.len(), 1);
    contract.assert_event(&compactions[0], "fallback compaction event");
    let digest = result["summaryRef"]["digest"]
        .as_str()
        .expect("summary digest");
    let blob = harness.store().get_blob(digest).expect("summary blob");
    let document: Value = serde_json::from_slice(&blob).expect("summary document");
    assert_eq!(document["summarySource"], json!("mechanical"));
    assert!(document["summaryFallback"]
        .as_str()
        .is_some_and(|reason| reason.contains("summary request failed")));
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn one_turn_without_a_legal_boundary_is_empty_and_writes_no_cut() {
    let root = temp_root("no-boundary");
    let provider = Arc::new(ProbeProvider::new());
    let harness = harness_with(&root, provider.clone());
    seed_turns(harness.store(), SESSION, BRANCH, 1);
    let contract = Contract::load();
    let mut client = connected_client(&harness).await;

    let frame = client
        .call(
            "session.compact",
            json!({"sessionId": SESSION, "branchId": BRANCH}),
        )
        .await;
    contract.assert_frame(&frame, "single-turn empty");
    assert!(frame.get("error").is_none(), "{frame}");
    assert_eq!(frame["result"]["status"], json!("empty"));
    assert!(frame["result"].get("summaryRef").is_none());
    assert_eq!(
        provider.summary_requests(),
        0,
        "no boundary means no summary request"
    );
    assert!(compactions_of(&harness, SESSION, BRANCH).is_empty());
    for event in events_of(&harness, SESSION, BRANCH) {
        contract.assert_event(&event, "single-turn events");
    }
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn main_turn_busy_refuses_without_queueing_and_a_later_call_compacts() {
    let root = temp_root("busy");
    let provider = Arc::new(ProbeProvider::new());
    let harness = harness_with(&root, provider.clone());
    seed_turns(harness.store(), SESSION, BRANCH, 8);
    let gate = Arc::new(Semaphore::new(0));
    provider.hold_main(gate.clone());
    let contract = Contract::load();
    let mut client = connected_client(&harness).await;

    let main_harness = Arc::clone(&harness);
    let main_task = tokio::spawn(async move {
        run_main_turn(
            &main_harness,
            SESSION,
            BRANCH,
            "turn:busy-main",
            "the running task",
        )
        .await;
    });
    wait_until("main request in flight", || provider.main_requests() >= 1).await;

    let busy = client
        .call(
            "session.compact",
            json!({"sessionId": SESSION, "branchId": BRANCH}),
        )
        .await;
    contract.assert_frame(&busy, "main-turn busy error frame");
    assert_eq!(busy["error"]["code"], json!(-32002), "{busy}");
    assert_eq!(busy["error"]["errorName"], json!("protocol_violation"));
    assert_eq!(
        busy["error"]["data"]["runningTurnId"],
        json!("turn:busy-main")
    );
    let mut missing_name = busy.clone();
    missing_name["error"]
        .as_object_mut()
        .expect("error object")
        .remove("errorName");
    contract.assert_frame_rejected(&missing_name, "busy frame without errorName");
    let mut wrong_name = busy.clone();
    wrong_name["error"]["errorName"] = json!("invalid_params");
    contract.assert_frame_rejected(&wrong_name, "busy frame with mismatched errorName");
    let mut extra_field = busy.clone();
    extra_field["error"]["detail"] = json!("not a declared error field");
    contract.assert_frame_rejected(&extra_field, "busy frame with extra error field");
    assert_eq!(
        provider.summary_requests(),
        0,
        "a busy refusal does not reach the summary provider"
    );
    assert!(
        compactions_of(&harness, SESSION, BRANCH).is_empty(),
        "a busy refusal writes no compaction record"
    );

    gate.add_permits(1);
    main_task.await.expect("main task joins");
    let after = client
        .call(
            "session.compact",
            json!({"sessionId": SESSION, "branchId": BRANCH}),
        )
        .await;
    contract.assert_frame(&after, "compaction after main turn");
    assert!(after.get("error").is_none(), "{after}");
    assert_eq!(after["result"]["status"], json!("completed"));
    assert_eq!(compactions_of(&harness, SESSION, BRANCH).len(), 1);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn concurrent_call_is_already_running_blocks_new_turns_and_releases_after_completion() {
    let root = temp_root("already-running");
    let provider = Arc::new(ProbeProvider::new());
    let harness = harness_with(&root, provider.clone());
    seed_turns(harness.store(), SESSION, BRANCH, 8);
    let gate = Arc::new(Semaphore::new(0));
    provider.hold_summary(gate.clone());

    let first_harness = Arc::clone(&harness);
    let first = tokio::spawn(async move {
        first_harness
            .compact_session(SESSION, Some(BRANCH), CancelToken::new())
            .await
    });
    wait_until("summary request in flight", || {
        provider.summary_requests() == 1
    })
    .await;

    let second = harness
        .compact_session(SESSION, Some(BRANCH), CancelToken::new())
        .await
        .expect("alreadyRunning is a result, not an error");
    assert_eq!(second.status, "alreadyRunning");
    assert_eq!(second.branch_id.as_deref(), Some(BRANCH));
    assert!(second.summary_ref.is_none());
    assert!(second
        .detail
        .as_deref()
        .is_some_and(|detail| detail.contains("already running")));
    assert_eq!(
        provider.summary_requests(),
        1,
        "the second call must not reach the provider"
    );

    let blocked_turn = {
        let identity = identity(SESSION, BRANCH, EPOCH).with_turn("turn:during-compact");
        let control = TurnControl {
            cancel: CancelToken::new(),
            display: Arc::new(NullDisplay),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        };
        harness
            .run_once(
                identity,
                "submission:during-compact",
                &json!({"text": "must not start during compaction"}),
                control,
            )
            .await
    };
    let error = blocked_turn.expect_err("a new turn must not start while compacting");
    assert!(
        error.contains("compaction"),
        "the refusal names the compaction: {error}"
    );

    gate.add_permits(1);
    let first = first
        .await
        .expect("first compaction joins")
        .expect("first compaction succeeds");
    assert_eq!(first.status, "completed");
    assert_eq!(compactions_of(&harness, SESSION, BRANCH).len(), 1);

    provider.release_summary();
    let after = harness
        .compact_session(SESSION, Some(BRANCH), CancelToken::new())
        .await
        .expect("lock released after completion");
    assert_ne!(after.status, "alreadyRunning");
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cancelling_manual_compaction_stops_only_this_operation_and_writes_nothing() {
    let root = temp_root("cancel");
    let provider = Arc::new(ProbeProvider::new());
    let harness = harness_with(&root, provider.clone());
    let seeded = seed_turns(harness.store(), SESSION, BRANCH, 8);
    let before = seeded.len();
    let gate = Arc::new(Semaphore::new(0));
    provider.hold_summary(gate.clone());

    let cancel = CancelToken::new();
    let cancel_clone = cancel.clone();
    let task_harness = Arc::clone(&harness);
    let task = tokio::spawn(async move {
        task_harness
            .compact_session(SESSION, Some(BRANCH), cancel_clone)
            .await
    });
    wait_until("summary request waiting", || {
        provider.summary_requests() == 1
    })
    .await;
    cancel.cancel("user_dismissed", "2026-12-21T00:00:00.000Z");
    let cancelled = task
        .await
        .expect("cancelled compaction joins")
        .expect("cancellation is a result");
    assert_eq!(cancelled.status, "cancelled");
    assert!(cancelled.summary_ref.is_none());
    assert!(cancelled.event_id.is_none());
    assert_eq!(
        events_of(&harness, SESSION, BRANCH).len(),
        before,
        "a cancelled compaction writes no event of any kind"
    );
    assert!(compactions_of(&harness, SESSION, BRANCH).is_empty());

    provider.release_summary();
    let completed = harness
        .compact_session(SESSION, Some(BRANCH), CancelToken::new())
        .await
        .expect("a cancelled attempt leaves the branch usable");
    assert_eq!(completed.status, "completed");
    assert_eq!(compactions_of(&harness, SESSION, BRANCH).len(), 1);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn the_next_turn_reads_the_manual_cut_through_the_existing_projection() {
    let root = temp_root("projection");
    let provider = Arc::new(ProbeProvider::new());
    let harness = harness_with(&root, provider.clone());
    seed_turns(harness.store(), SESSION, BRANCH, 7);
    run_main_turn(
        &harness,
        SESSION,
        BRANCH,
        "turn:before-cut",
        "one real turn",
    )
    .await;
    let mut client = connected_client(&harness).await;
    let frame = client
        .call(
            "session.compact",
            json!({"sessionId": SESSION, "branchId": BRANCH}),
        )
        .await;
    assert!(frame.get("error").is_none(), "{frame}");
    assert_eq!(frame["result"]["status"], json!("completed"));

    let main_before = provider.main_requests();
    run_main_turn(&harness, SESSION, BRANCH, "turn:after-cut", "what next?").await;
    let main_requests: Vec<ProviderRequest> = provider
        .requests()
        .into_iter()
        .filter(|request| !is_summary_request(request))
        .collect();
    assert_eq!(main_requests.len(), main_before + 1);
    let next = main_requests.last().expect("next turn request");
    assert!(
        next.messages.iter().any(|message| {
            message.role == pet_kernel::ports::Role::User
                && message.text.starts_with(pet_context::SUMMARY_MARKER)
        }),
        "the next turn's request carries the durable cut summary: {:?}",
        next.messages
            .iter()
            .map(|message| message.text.chars().take(80).collect::<String>())
            .collect::<Vec<_>>()
    );
    assert!(
        !next
            .messages
            .iter()
            .any(|message| message.text == seeded_body("seeded task", 1)),
        "the folded first ask is no longer sent verbatim"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// Old red: while a manual compaction waits for its summary answer, a recall/fork completes on
/// the same branch. The compaction must not later publish a cut for the parent it no longer owns.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn fork_completed_during_summary_wait_makes_compaction_stale_without_a_cut() {
    let root = temp_root("stale-after-fork");
    let provider = Arc::new(ProbeProvider::new());
    let harness = harness_with(&root, provider.clone());
    seed_turns(harness.store(), SESSION, BRANCH, 8);
    run_main_turn(
        &harness,
        SESSION,
        BRANCH,
        "turn:race-anchor",
        "take this back",
    )
    .await;
    let anchor = events_of(&harness, SESSION, BRANCH)
        .into_iter()
        .find(|event| {
            event.category == Category::UserIntent
                && event.identity.turn_id.as_deref() == Some("turn:race-anchor")
        })
        .expect("the anchor user intent is durable");
    assert_eq!(anchor.identity.branch_id, BRANCH);

    let gate = Arc::new(Semaphore::new(0));
    provider.hold_summary(gate.clone());
    let compact_harness = Arc::clone(&harness);
    let compact = tokio::spawn(async move {
        compact_harness
            .compact_session(SESSION, Some(BRANCH), CancelToken::new())
            .await
    });
    wait_until("summary request in flight", || {
        provider.summary_requests() == 1
    })
    .await;

    let recall_identity = identity(SESSION, BRANCH, EPOCH).with_turn("turn:race-anchor");
    let recall = harness
        .recall_message(&recall_identity, &anchor.event_id)
        .await
        .expect("recall is a result");
    assert_eq!(recall.status, "forked", "{recall:?}");
    let child = recall.branch_id.clone().expect("forked branch id");

    gate.add_permits(1);
    let outcome = compact.await.expect("compaction task joins");
    let error = outcome.expect_err(
        "a compaction whose parent branch was forked during its summary wait is stale, \
         never a completed cut for the old parent",
    );
    assert_eq!(error.code, pet_rpc::RpcCode::ProtocolViolation);
    let data = error.data.as_ref().expect("stale error carries data");
    assert_eq!(data["reason"], json!("branch_changed"), "{error:?}");
    assert_eq!(data["stale"], json!(true), "{error:?}");
    let contract = Contract::load();
    contract.assert_frame(
        &error.to_value(Some(&json!(1))),
        "stale compaction error frame",
    );
    assert!(
        compactions_of(&harness, SESSION, BRANCH).is_empty(),
        "no context_compaction record may be written on the superseded parent"
    );
    assert!(
        compactions_of(&harness, SESSION, &child).is_empty(),
        "the stale attempt wrote nothing the child could inherit"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// A fork on another branch is independent history: a main-branch compaction waiting for its
/// summary must not block it, and the main branch's cut stays valid.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn fork_on_another_branch_is_not_blocked_by_compaction_summary_wait() {
    let root = temp_root("other-branch-fork");
    let provider = Arc::new(ProbeProvider::new());
    let harness = harness_with(&root, provider.clone());
    seed_turns(harness.store(), SESSION, BRANCH, 8);
    let other = "branch:alt";
    seed_turns(harness.store(), SESSION, other, 6);
    run_main_turn(&harness, SESSION, other, "turn:alt-anchor", "alt message").await;
    let anchor = user_event(&harness, SESSION, other, "turn:alt-anchor");

    let gate = Arc::new(Semaphore::new(0));
    provider.hold_summary(gate.clone());
    let compact_harness = Arc::clone(&harness);
    let compact = tokio::spawn(async move {
        compact_harness
            .compact_session(SESSION, Some(BRANCH), CancelToken::new())
            .await
    });
    wait_until("main-branch summary in flight", || {
        provider.summary_requests() == 1
    })
    .await;

    run_main_turn(
        &harness,
        SESSION,
        other,
        "turn:alt-during",
        "another branch keeps working",
    )
    .await;

    let recall_identity = identity(SESSION, other, EPOCH).with_turn("turn:alt-anchor");
    let recall = tokio::time::timeout(
        Duration::from_secs(3),
        harness.recall_message(&recall_identity, &anchor.event_id),
    )
    .await
    .expect("a fork on another branch must not wait for the main compaction")
    .expect("recall is a result");
    assert_eq!(recall.status, "forked", "{recall:?}");
    assert_eq!(recall.parent_branch_id.as_deref(), Some(other));

    gate.add_permits(1);
    let compact = compact
        .await
        .expect("main compaction joins")
        .expect("main compaction is still valid");
    assert_eq!(compact.status, "completed");
    assert_eq!(compactions_of(&harness, SESSION, BRANCH).len(), 1);
    assert!(compactions_of(&harness, SESSION, other).is_empty());
    let _ = std::fs::remove_dir_all(&root);
}

/// A fork whose cut sits at or after a completed compaction's event inherits that cut: the
/// child's history is whatever event positions say, not a flag copied at fork time.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn fork_after_completed_compaction_inherits_the_cut_by_event_position() {
    let root = temp_root("inherit-cut");
    let provider = Arc::new(ProbeProvider::new());
    let harness = harness_with(&root, provider.clone());
    seed_turns(harness.store(), SESSION, BRANCH, 8);
    let cut = harness
        .compact_session(SESSION, Some(BRANCH), CancelToken::new())
        .await
        .expect("compaction completes");
    assert_eq!(cut.status, "completed");
    let cut_event_id = cut.event_id.clone().expect("cut event id");
    let cut_sequence = cut.sequence.expect("cut sequence");

    run_main_turn(
        &harness,
        SESSION,
        BRANCH,
        "turn:after-cut",
        "the next message",
    )
    .await;
    let anchor = user_event(&harness, SESSION, BRANCH, "turn:after-cut");
    assert!(
        anchor.sequence > cut_sequence,
        "the anchor is recorded after the cut event"
    );
    let recall_identity = identity(SESSION, BRANCH, EPOCH).with_turn("turn:after-cut");
    let recall = harness
        .recall_message(&recall_identity, &anchor.event_id)
        .await
        .expect("recall is a result");
    assert_eq!(recall.status, "forked", "{recall:?}");
    let child = recall.branch_id.expect("child branch");
    let history = harness
        .store()
        .canonical_history(SESSION, &child, 0)
        .expect("child canonical history");
    assert!(
        history.events.iter().any(|event| {
            event.category == Category::ContextCompaction && event.event_id == cut_event_id
        }),
        "a cut below the fork cut is inherited through the canonical history"
    );
    assert!(
        !history
            .events
            .iter()
            .any(|event| event.event_id == anchor.event_id),
        "the recalled message and everything after it are not part of the child"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// A fork below a later completed compaction excludes that cut: the summary event sits above
/// the fork cut, while the parent's raw records below the cut are reconstructible.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn fork_below_a_completed_compaction_does_not_inherit_that_cut() {
    let root = temp_root("exclude-cut");
    let provider = Arc::new(ProbeProvider::new());
    let harness = harness_with(&root, provider.clone());
    seed_turns(harness.store(), SESSION, BRANCH, 8);
    run_main_turn(
        &harness,
        SESSION,
        BRANCH,
        "turn:before-cut",
        "early message",
    )
    .await;
    let anchor = user_event(&harness, SESSION, BRANCH, "turn:before-cut");
    let cut = harness
        .compact_session(SESSION, Some(BRANCH), CancelToken::new())
        .await
        .expect("compaction completes");
    assert_eq!(cut.status, "completed");
    let cut_event_id = cut.event_id.expect("cut event id");
    let cut_sequence = cut.sequence.expect("cut sequence");
    assert!(
        anchor.sequence < cut_sequence,
        "the compaction event is written after the earlier message"
    );
    let recall_identity = identity(SESSION, BRANCH, EPOCH).with_turn("turn:before-cut");
    let recall = harness
        .recall_message(&recall_identity, &anchor.event_id)
        .await
        .expect("recall is a result");
    assert_eq!(recall.status, "forked", "{recall:?}");
    let child = recall.branch_id.expect("child branch");
    let history = harness
        .store()
        .canonical_history(SESSION, &child, 0)
        .expect("child canonical history");
    assert!(
        !history
            .events
            .iter()
            .any(|event| event.event_id == cut_event_id),
        "the compaction event is above the fork cut and must not be inherited"
    );
    assert!(
        !history
            .events
            .iter()
            .any(|event| event.event_id == anchor.event_id),
        "the recalled message is still excluded"
    );
    assert!(
        history
            .events
            .iter()
            .any(|event| event.category == Category::UserIntent),
        "the parent's raw records below the cut remain the child's history"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// Completed cuts are durable and readable after a restart; an interrupted attempt leaves no
/// record and no lock behind, so a fresh process can compact again.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn restart_recovers_durable_cuts_and_clears_an_interrupted_compaction() {
    let root = temp_root("restart");
    let provider = Arc::new(ProbeProvider::new());
    let harness = harness_with(&root, provider);
    seed_turns(harness.store(), SESSION, BRANCH, 8);
    let first = harness
        .compact_session(SESSION, Some(BRANCH), CancelToken::new())
        .await
        .expect("first compaction completes");
    assert_eq!(first.status, "completed");
    let cut_event_id = first.event_id.clone().expect("cut event id");
    drop(harness);

    let provider = Arc::new(ProbeProvider::new());
    let reopened = harness_with_epoch(&root, provider.clone(), 2);
    let durable = compactions_of(&reopened, SESSION, BRANCH);
    assert_eq!(durable.len(), 1);
    assert_eq!(durable[0].event_id, cut_event_id);
    run_main_turn(
        &reopened,
        SESSION,
        BRANCH,
        "turn:after-restart",
        "what happens after restart?",
    )
    .await;
    let main_request = provider
        .requests()
        .into_iter()
        .rfind(|request| !is_summary_request(request))
        .expect("the restarted turn sent a request");
    assert!(
        main_request.messages.iter().any(|message| {
            message.role == pet_kernel::ports::Role::User
                && message.text.starts_with(pet_context::SUMMARY_MARKER)
        }),
        "the restarted turn reads the durable summary"
    );

    let gate = Arc::new(Semaphore::new(0));
    provider.hold_summary(gate);
    let compact_harness = Arc::clone(&reopened);
    let interrupted = tokio::spawn(async move {
        compact_harness
            .compact_session(SESSION, Some(BRANCH), CancelToken::new())
            .await
    });
    wait_until("interrupted summary in flight", || {
        provider.summary_requests() == 1
    })
    .await;
    interrupted.abort();
    let _ = interrupted.await;
    assert_eq!(
        compactions_of(&reopened, SESSION, BRANCH).len(),
        1,
        "an aborted compaction writes no cut event"
    );
    drop(reopened);

    let provider = Arc::new(ProbeProvider::new());
    let reopened = harness_with_epoch(&root, provider, 3);
    assert_eq!(compactions_of(&reopened, SESSION, BRANCH).len(), 1);
    let after = reopened
        .compact_session(SESSION, Some(BRANCH), CancelToken::new())
        .await
        .expect("a restarted process is not left holding the dead compaction");
    assert_ne!(after.status, "alreadyRunning");
    let _ = std::fs::remove_dir_all(&root);
}

/// Cancellation wins over the stale check: a compaction whose summary was cancelled after a
/// concurrent fork reports `cancelled`, writes nothing anywhere, and leaves no lock behind.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cancelling_a_compaction_after_a_fork_writes_no_cut_and_releases_the_branch() {
    let root = temp_root("cancel-after-fork");
    let provider = Arc::new(ProbeProvider::new());
    let harness = harness_with(&root, provider.clone());
    seed_turns(harness.store(), SESSION, BRANCH, 8);
    run_main_turn(
        &harness,
        SESSION,
        BRANCH,
        "turn:cancel-anchor",
        "take this back",
    )
    .await;
    let anchor = user_event(&harness, SESSION, BRANCH, "turn:cancel-anchor");

    let gate = Arc::new(Semaphore::new(0));
    provider.hold_summary(gate.clone());
    let cancel = CancelToken::new();
    let cancel_clone = cancel.clone();
    let compact_harness = Arc::clone(&harness);
    let compact = tokio::spawn(async move {
        compact_harness
            .compact_session(SESSION, Some(BRANCH), cancel_clone)
            .await
    });
    wait_until("summary request in flight", || {
        provider.summary_requests() == 1
    })
    .await;
    let recall_identity = identity(SESSION, BRANCH, EPOCH).with_turn("turn:cancel-anchor");
    let recall = harness
        .recall_message(&recall_identity, &anchor.event_id)
        .await
        .expect("recall is a result");
    assert_eq!(recall.status, "forked", "{recall:?}");
    let child = recall.branch_id.expect("child branch");

    cancel.cancel("user_dismissed", "2026-12-21T00:00:00.000Z");
    gate.add_permits(1);
    let outcome = compact
        .await
        .expect("compaction task joins")
        .expect("cancellation is a result");
    assert_eq!(outcome.status, "cancelled");
    assert!(compactions_of(&harness, SESSION, BRANCH).is_empty());
    assert!(compactions_of(&harness, SESSION, &child).is_empty());

    provider.release_summary();
    let parent = harness
        .compact_session(SESSION, Some(BRANCH), CancelToken::new())
        .await
        .expect_err("the superseded parent refuses a later stale compaction");
    assert_eq!(parent.code, pet_rpc::RpcCode::ProtocolViolation);
    assert_eq!(
        parent.data.as_ref().expect("stale data")["reason"],
        json!("branch_changed")
    );
    let _ = std::fs::remove_dir_all(&root);
}
