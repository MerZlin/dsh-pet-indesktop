//! `task.cancel` over the real wire, validated against the shipped schema.
//!
//! The contract declares `taskCancelResult` with `additionalProperties: false`, so a field the
//! service sends but the schema does not name is a hard protocol failure — and one that only a
//! real response can prove. These cases therefore drive the real endpoint (`Harness` + the real
//! `TaskService` + `pet_rpc::serve_stream`) and hand the body to a JSON Schema validator built
//! from `contracts/ipc.schema.json`:
//!
//! * an accepted stop of a running child;
//! * a stop of a child that had already settled (a business refusal, `accepted=false`);
//! * a stop naming an id that does not exist — a **result** (`reason=unknown_task`), not a fault;
//! * a child owned by another turn — a **fault** (`-32042`), because that is a claim about the
//!   caller.
//!
//! The `pending` field exists because the service really can refuse to publish a settlement; it
//! is in the schema for that reason, and this file is what keeps the two from drifting again.

use std::path::PathBuf;
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};

use pet_harness::tasks::{ParentScope, SpawnRequest, TaskBudget, WorkspaceMode};
use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::ports::{
    BoxFut, FinishReason, ModelCapabilities, ModelLimits, Provider, ProviderOutcome,
    ProviderRequest, ProviderSink, Role, ToolCallDraft, Usage,
};
use pet_kernel::{CancelToken, Identity};

const PROFILE: &str = "profile:cancel-contract";
const INSTANCE: &str = "instance:cancel-contract";
const SESSION: &str = "session:cancel-contract";
const BRANCH: &str = "branch:main";
const TURN: &str = "turn:cancel-contract";

/// A child that starts a long `test.sleep`: it is running, so a stop has something to stop.
struct SleepingChild;

impl Provider for SleepingChild {
    fn provider_id(&self) -> &str {
        "openai"
    }

    fn default_model_id(&self) -> &str {
        "scripted-model"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(ModelLimits {
            context_window: 131_072,
            max_output_tokens: 8_192,
        })
    }

    fn model_capabilities(&self) -> Option<ModelCapabilities> {
        None
    }

    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        _sink: &'a mut dyn ProviderSink,
        _cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, pet_kernel::ports::ProviderError>> {
        Box::pin(async move {
            let answered_a_tool = request
                .messages
                .iter()
                .any(|message| message.role == Role::Tool);
            let (text, finish_reason, tool_calls) = if answered_a_tool {
                (
                    "the child finished after its probe".to_string(),
                    FinishReason::Stop,
                    Vec::new(),
                )
            } else {
                (
                    String::new(),
                    FinishReason::ToolUse,
                    vec![ToolCallDraft {
                        call_index: 0,
                        tool_name: "test.sleep".to_string(),
                        arguments: json!({"ms": 30_000}),
                    }],
                )
            };
            Ok(ProviderOutcome {
                finish_reason,
                usage: Usage::default(),
                text,
                reasoning: String::new(),
                tool_calls,
                attempts: 1,
            })
        })
    }
}

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-cancel-contract-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn identity(session: &str, turn: &str) -> Identity {
    Identity::new(
        PROFILE,
        INSTANCE,
        1,
        "backend:local-harness",
        session,
        BRANCH,
    )
    .with_turn(turn)
}

/// The shipped `taskCancelResult` definition, as a standalone schema.
fn cancel_result_schema() -> Value {
    let text = std::fs::read_to_string(concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../contracts/ipc.schema.json"
    ))
    .expect("the shipped ipc schema is readable");
    let document: Value = serde_json::from_str(&text).expect("the scheme is JSON");
    json!({
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$defs": document["$defs"].clone(),
        "$ref": "#/$defs/taskCancelResult",
    })
}

fn assert_valid_cancel(validator: &jsonschema::Validator, result: &Value, what: &str) {
    let errors: Vec<String> = validator
        .iter_errors(result)
        .map(|error| format!("{error} at {}", error.instance_path))
        .collect();
    assert!(
        errors.is_empty(),
        "{what} is not a taskCancelResult: {errors:#?}\n{result}"
    );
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

    async fn send(&mut self, frame: &Value) {
        let mut text = serde_json::to_vec(frame).expect("frame");
        text.push(b'\n');
        self.stream.write_all(&text).await.expect("write frame");
        self.stream.flush().await.expect("flush");
    }

    async fn read_frame(&mut self) -> Option<Value> {
        loop {
            if let Some(position) = self.buffer.iter().position(|byte| *byte == b'\n') {
                let line: Vec<u8> = self.buffer.drain(..=position).collect();
                let text = String::from_utf8_lossy(&line[..line.len() - 1]).to_string();
                if text.trim().is_empty() {
                    continue;
                }
                return serde_json::from_str(&text).ok();
            }
            let mut chunk = [0u8; 8192];
            match tokio::time::timeout(Duration::from_secs(10), self.stream.read(&mut chunk)).await
            {
                Ok(Ok(0)) => return None,
                Ok(Ok(read)) => self.buffer.extend_from_slice(&chunk[..read]),
                Ok(Err(_)) | Err(_) => return None,
            }
        }
    }

    async fn call(&mut self, method: &str, params: Value) -> Value {
        let id = self.next_id;
        self.next_id += 1;
        self.send(&json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params}))
            .await;
        let deadline = Instant::now() + Duration::from_secs(20);
        while Instant::now() < deadline {
            let Some(frame) = self.read_frame().await else {
                panic!("the server closed before answering {method}");
            };
            if frame.get("id") == Some(&json!(id)) {
                return frame;
            }
        }
        panic!("no answer to {method}");
    }

    async fn hello(&mut self) {
        let answer = self
            .call(
                "hello",
                json!({
                    "protocolVersion": "ipc/1",
                    "minProtocolVersion": "ipc/1",
                    "clientKind": "test",
                    "clientVersion": "1",
                    "features": [],
                    "transport": "windows-named-pipe",
                }),
            )
            .await;
        assert_eq!(answer["result"]["kind"], "hello", "{answer}");
    }
}

struct Fixture {
    root: PathBuf,
    harness: Arc<Harness>,
    client: Client,
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

impl Fixture {
    async fn start(label: &str) -> Fixture {
        let root = temp_root(label);
        let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
        config.profile_id = PROFILE.to_string();
        config.instance_id = INSTANCE.to_string();
        config.instance_epoch = 1;
        config.loop_config.model_id = "scripted-model".to_string();
        config.loop_config.max_output_tokens = Some(512);
        config.loop_config.budget.max_model_requests = Some(6);
        config.test_tools = true;
        let harness = Arc::new(
            Harness::open(config)
                .expect("the harness opens")
                .with_workflow(ApprovalPolicy::Allow)
                .with_provider(Arc::new(SleepingChild)),
        );
        let store = harness.store();
        store
            .record_turn_start(&identity(SESSION, TURN), TURN, None)
            .expect("the parent turn is recorded");
        Fixture {
            root,
            harness,
            client: Client::new(tokio::io::duplex(1).1),
        }
    }

    async fn connect(&mut self) {
        let server = self.harness.server();
        let (server_side, client_side) = tokio::io::duplex(256 * 1024);
        tokio::spawn(async move {
            let _ = pet_rpc::serve_stream(server, server_side).await;
        });
        self.client = Client::new(client_side);
        self.client.hello().await;
    }

    /// Starts one child of the parent turn and returns its task id.
    async fn spawn_child(&self, instruction: &str) -> String {
        let receipt = self
            .harness
            .tasks()
            .spawn(
                &ParentScope::turn(TURN, SESSION, self.root.join("workspace"), 32),
                SpawnRequest {
                    task: instruction.to_string(),
                    workspace_mode: WorkspaceMode::ReadOnly,
                    allowed_paths: Vec::new(),
                    budget: TaskBudget::requests(2),
                    deadline_ms: None,
                    role_id: None,
                    detach: false,
                    origin: Default::default(),
                },
            )
            .await
            .expect("the child spawns");
        receipt.task_id
    }

    /// Waits until the child is really running: a stop then has something to stop.
    async fn wait_running(&self, task_id: &str) {
        let deadline = Instant::now() + Duration::from_secs(20);
        loop {
            let phase = self
                .harness
                .tasks()
                .child(task_id)
                .map(|child| child.phase.as_str().to_string());
            if phase.as_deref() == Some("running") {
                return;
            }
            assert!(
                Instant::now() < deadline,
                "the child never started running: {phase:?}"
            );
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    }

    async fn wait_settled(&self, task_id: &str) {
        let deadline = Instant::now() + Duration::from_secs(20);
        loop {
            let phase = self
                .harness
                .tasks()
                .child(task_id)
                .map(|child| child.phase.as_str().to_string());
            if matches!(phase.as_deref(), Some("settled") | Some("unknown")) {
                return;
            }
            assert!(
                Instant::now() < deadline,
                "the child never settled: {phase:?}"
            );
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    }

    /// Settles the child through the service, without the wire: the setup for "already
    /// settled", which must not depend on the case under test.
    async fn tasks_cancel_directly(&self, task_id: &str) {
        let outcome = self
            .harness
            .tasks()
            .cancel_child(TURN, SESSION, task_id, "user_stop")
            .await
            .expect("the direct stop answers");
        assert!(outcome.accepted, "the direct stop is accepted: {outcome:?}");
    }

    async fn cancel(&mut self, identity: Identity, task_id: &str) -> Value {
        let mut params = json!({
            "identity": identity.to_value(),
            "taskId": task_id,
            "reason": "user_stop",
        });
        if params["identity"].get("turnId").is_none() {
            params["identity"]["turnId"] = json!(TURN);
        }
        self.client.call("task.cancel", params).await
    }
}

/// An accepted stop answers a `taskCancelResult` — `pending` included.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_real_task_cancel_of_a_running_child_validates_against_the_shipped_schema() {
    let mut fixture = Fixture::start("running").await;
    let task_id = fixture.spawn_child("hold a probe open").await;
    fixture.wait_running(&task_id).await;
    fixture.connect().await;
    let answer = fixture.cancel(identity(SESSION, TURN), &task_id).await;
    assert!(answer.get("error").is_none(), "{answer}");
    let result = &answer["result"];
    let validator = jsonschema::validator_for(&cancel_result_schema()).expect("the schema builds");
    assert_valid_cancel(&validator, result, "a real accepted task.cancel");
    // The validator is strict about undeclared properties — that is what makes the check above
    // meaningful rather than decorative. `pending` used to be such a field.
    let mut undeclared = result.clone();
    undeclared["someFieldTheSchemaDoesNotDeclare"] = json!(true);
    assert!(
        !validator.is_valid(&undeclared),
        "the schema must reject a field it does not declare: {undeclared}"
    );
    assert_eq!(result["kind"], "taskCancel", "{answer}");
    assert_eq!(result["accepted"], json!(true), "{answer}");
    assert_eq!(result["reason"], "cancel_requested", "{answer}");
    assert_eq!(result["pending"], json!(false), "{answer}");
    assert_eq!(result["quiescent"], json!(true), "{answer}");
    assert_eq!(result["phase"], "settled", "{answer}");
}

/// Stopping a child that already settled is a business answer, and it too is a
/// `taskCancelResult` (the strict consumer must not have to special-case it).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_real_task_cancel_of_a_settled_child_validates_against_the_shipped_schema() {
    let mut fixture = Fixture::start("settled").await;
    let task_id = fixture
        .spawn_child("settle through a stop, then ask again")
        .await;
    fixture.wait_running(&task_id).await;
    // A real settled run, produced by a real stop: the case a UI hits when the row is clicked
    // twice.
    fixture.tasks_cancel_directly(&task_id).await;
    fixture.wait_settled(&task_id).await;
    fixture.connect().await;
    let answer = fixture.cancel(identity(SESSION, TURN), &task_id).await;
    assert!(answer.get("error").is_none(), "{answer}");
    let result = &answer["result"];
    let validator = jsonschema::validator_for(&cancel_result_schema()).expect("the schema builds");
    assert_valid_cancel(
        &validator,
        result,
        "a real refused (already settled) task.cancel",
    );
    assert_eq!(result["accepted"], json!(false), "{answer}");
    assert_eq!(result["reason"], "already_settled", "{answer}");
    assert_eq!(result["settled"], json!(true), "{answer}");
}

/// An id that names nothing is answered, not faulted: `accepted=false` + `reason=unknown_task`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn an_unknown_task_cancel_is_a_business_result_not_a_fault() {
    let mut fixture = Fixture::start("unknown").await;
    fixture.connect().await;
    let answer = fixture
        .cancel(identity(SESSION, TURN), "task:does-not-exist")
        .await;
    assert!(
        answer.get("error").is_none(),
        "no fault for an unknown id: {answer}"
    );
    let result = &answer["result"];
    let validator = jsonschema::validator_for(&cancel_result_schema()).expect("the schema builds");
    assert_valid_cancel(&validator, result, "an unknown_task task.cancel");
    assert_eq!(result["kind"], "taskCancel", "{answer}");
    assert_eq!(result["accepted"], json!(false), "{answer}");
    assert_eq!(result["reason"], "unknown_task", "{answer}");
    assert_eq!(result["taskId"], "task:does-not-exist", "{answer}");
    assert_eq!(result["settled"], json!(false), "{answer}");
    assert_eq!(result["quiescent"], json!(false), "{answer}");
    assert_eq!(result["pending"], json!(false), "{answer}");
}

/// Ownership is a claim about the caller, so it stays a fault: another turn may not stop this
/// child, and the answer names the refusal rather than pretending the id is unknown.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_cancel_from_another_turn_is_still_a_fault() {
    let mut fixture = Fixture::start("foreign").await;
    let task_id = fixture.spawn_child("hold a probe open").await;
    fixture.wait_running(&task_id).await;
    fixture.connect().await;
    let answer = fixture
        .cancel(identity(SESSION, "turn:somebody-else"), &task_id)
        .await;
    let error = answer
        .get("error")
        .expect("a foreign turn is refused at the fault level");
    assert_eq!(error["code"], json!(-32042), "{answer}");
    assert_eq!(error["data"]["reason"], "not_your_child", "{answer}");
}
