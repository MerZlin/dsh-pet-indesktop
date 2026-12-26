use std::collections::VecDeque;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

static NEXT_ROOT: AtomicU64 = AtomicU64::new(0);

use pet_harness::{Harness, HarnessConfig};
use pet_kernel::event::Category;
use pet_kernel::ports::{
    BoxFut, FinishReason, ModelLimits, Provider, ProviderError, ProviderOutcome, ProviderRequest,
    ProviderSink, ToolCallDraft, Usage,
};
use pet_kernel::{CancelToken, Identity};
use pet_loop::{ApprovalDecision, NullDisplay, ScriptedBroker, SharedSteering, TurnControl};
use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};

struct ScriptedProvider {
    requests: Mutex<Vec<ProviderRequest>>,
    outcomes: Mutex<VecDeque<ProviderOutcome>>,
}

impl ScriptedProvider {
    fn new(outcomes: Vec<ProviderOutcome>) -> Self {
        Self {
            requests: Mutex::new(Vec::new()),
            outcomes: Mutex::new(outcomes.into()),
        }
    }
}

impl Provider for ScriptedProvider {
    fn provider_id(&self) -> &str {
        "test-side-conversation"
    }

    fn default_model_id(&self) -> &str {
        "test-model"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(ModelLimits {
            context_window: 131_072,
            max_output_tokens: 8_192,
        })
    }

    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            self.requests.lock().expect("requests").push(request);
            let Some(outcome) = self.outcomes.lock().expect("outcomes").pop_front() else {
                cancel.cancelled().await;
                return Err(ProviderError::cancelled());
            };
            if !outcome.text.is_empty() {
                sink.on_text(&outcome.text);
            }
            for call in &outcome.tool_calls {
                sink.on_tool_call(call.clone());
            }
            Ok(outcome)
        })
    }
}

fn answer(text: &str) -> ProviderOutcome {
    ProviderOutcome {
        text: text.to_string(),
        tool_calls: Vec::new(),
        finish_reason: FinishReason::Stop,
        usage: Usage::reported(80, 12).with_cached(Some(32)),
        reasoning: String::new(),
        attempts: 1,
    }
}

fn root() -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-side-conversation-{}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis(),
        NEXT_ROOT.fetch_add(1, Ordering::Relaxed)
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn harness(root: &Path, provider: Arc<ScriptedProvider>) -> Arc<Harness> {
    let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.profile_id = "profile:side-conversation".into();
    config.instance_id = "instance:side-conversation".into();
    config.instance_epoch = 1;
    Arc::new(
        Harness::open(config)
            .expect("harness opens")
            .with_provider(provider),
    )
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_side_conversation_reads_and_continues_without_touching_the_main_transcript() {
    let root = root();
    std::fs::write(root.join("workspace/fact.txt"), "blue-42").expect("fact fixture");
    let provider = Arc::new(ScriptedProvider::new(vec![
        answer("main answer"),
        ProviderOutcome {
            text: String::new(),
            tool_calls: vec![ToolCallDraft {
                call_index: 0,
                tool_name: "fs.read".into(),
                arguments: json!({"path": "fact.txt"}),
            }],
            finish_reason: FinishReason::ToolUse,
            usage: Usage::reported(80, 12).with_cached(Some(32)),
            reasoning: String::new(),
            attempts: 1,
        },
        answer("the value is blue-42"),
        answer("I still remember blue-42"),
    ]));
    let harness = harness(&root, provider.clone());
    let identity = Identity::new(
        "profile:side-conversation",
        "instance:side-conversation",
        1,
        "backend:local-harness",
        "session:main",
        "branch:main",
    )
    .with_turn("turn:main");
    harness
        .run_once(
            identity,
            "submission:main",
            &json!({"text": "main task"}),
            TurnControl {
                cancel: CancelToken::new(),
                display: Arc::new(NullDisplay),
                approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
                steering: Arc::new(SharedSteering::new()),
            },
        )
        .await
        .expect("main turn");

    let first = harness
        .begin_side_conversation(
            "session:main",
            Some("branch:main"),
            "read the fact",
            Some("side:continuous"),
            false,
        )
        .expect("first side conversation")
        .run
        .await
        .expect("first side answer");
    assert_eq!(first["status"], "completed", "{first}");
    assert_eq!(first["answer"], "the value is blue-42");

    let second = harness
        .begin_side_conversation(
            "session:main",
            Some("branch:main"),
            "what value did you read?",
            Some("side:continuous"),
            true,
        )
        .expect("follow up")
        .run
        .await
        .expect("follow-up answer");
    assert_eq!(second["answer"], "I still remember blue-42");
    assert_eq!(second["history"].as_array().map(Vec::len), Some(2));
    assert_eq!(
        second["sideSessionId"].as_str(),
        first["sideSessionId"].as_str(),
        "a follow-up keeps one independent side session"
    );

    let requests = provider.requests.lock().expect("requests").clone();
    let first_side = &requests[1];
    assert_eq!(first_side.messages[0].role, pet_kernel::ports::Role::System);
    assert_eq!(first_side.messages[1..2], requests[0].messages[1..2]);
    assert!(
        !first_side.messages[0].text.contains("exec.run"),
        "{}",
        first_side.messages[0].text
    );
    assert!(!first_side.messages[0].text.contains("fs.write"));
    assert!(!first_side.tools.iter().any(|tool| {
        matches!(
            tool.name.as_str(),
            "fs.write" | "fs.edit" | "exec.run" | "exec.start"
        )
    }));
    let follow_up = requests.last().expect("follow-up request");
    assert!(follow_up.messages.iter().any(|message| {
        message.role == pet_kernel::ports::Role::Tool && message.text.contains("blue-42")
    }));
    assert_eq!(
        std::fs::read_to_string(root.join("workspace/fact.txt")).unwrap(),
        "blue-42"
    );

    let listed = harness
        .store()
        .list_sessions(
            "profile:side-conversation",
            "backend:local-harness",
            None,
            100,
        )
        .unwrap();
    assert!(listed.iter().any(|row| row.session_id == "session:main"));
    assert!(
        !listed
            .iter()
            .any(|row| row.session_id == second["sideSessionId"]),
        "internal side sessions must stay out of the user-facing session library"
    );
    let main = harness
        .store()
        .read_all_events("session:main", "branch:main")
        .unwrap();
    assert!(main.iter().all(|event| {
        !matches!(
            event.category,
            Category::UserIntent | Category::ModelMessage
        ) || !serde_json::to_string(&event.payload)
            .unwrap_or_default()
            .contains("what value did you read")
    }));
    let side_session = second["sideSessionId"].as_str().expect("side session id");
    let side_branch = second["sideBranchId"].as_str().expect("side branch id");
    assert!(harness
        .store()
        .read_all_events(side_session, side_branch)
        .unwrap()
        .iter()
        .any(|event| event.category == Category::ToolResult));
    let _ = std::fs::remove_dir_all(root);
}

fn assert_events_schema_valid(harness: &Harness, session: &str, branch: &str) {
    let path = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../contracts/events.schema.json");
    let schema: serde_json::Value =
        serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap();
    let validator = jsonschema::validator_for(&schema).unwrap();
    for event in harness.store().read_all_events(session, branch).unwrap() {
        let value = serde_json::to_value(&event).unwrap();
        let errors: Vec<String> = validator
            .iter_errors(&value)
            .map(|error| format!("{error} at {}", error.instance_path))
            .collect();
        assert!(errors.is_empty(), "{event:?}: {errors:?}\n{value}");
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_side_conversation_resumes_its_durable_history_after_restart() {
    let root = root();
    let provider = Arc::new(ScriptedProvider::new(vec![
        answer("fresh side answer"),
        answer("continued after restart"),
    ]));
    let first_harness = harness(&root, provider.clone());
    let first = first_harness
        .begin_side_conversation(
            "session:main",
            Some("branch:main"),
            "start without a main snapshot",
            Some("side:restart"),
            false,
        )
        .unwrap()
        .run
        .await
        .unwrap();
    assert_eq!(first["status"], "completed", "{first}");
    assert_eq!(first["cache"]["usedSnapshot"], false);
    let session = first["sideSessionId"].as_str().unwrap().to_string();
    let branch = first["sideBranchId"].as_str().unwrap().to_string();
    assert_events_schema_valid(&first_harness, "session:main", "branch:main");
    drop(first_harness);

    let second_harness = harness(&root, provider.clone());
    let second = second_harness
        .begin_side_conversation(
            "session:main",
            Some("branch:main"),
            "continue",
            Some("side:restart"),
            true,
        )
        .unwrap()
        .run
        .await
        .unwrap();
    assert_eq!(second["answer"], "continued after restart", "{second}");
    assert_eq!(second["sideSessionId"], session);
    assert_eq!(second["sideBranchId"], branch);
    assert_eq!(second["history"].as_array().unwrap().len(), 2);
    let requests = provider.requests.lock().unwrap();
    assert!(requests[1]
        .messages
        .iter()
        .any(|message| message.text.contains("start without a main snapshot")));
    assert!(requests[1]
        .messages
        .iter()
        .any(|message| message.text.contains("fresh side answer")));
    drop(requests);
    assert!(second_harness
        .begin_side_conversation(
            "session:main",
            Some("branch:main"),
            "accidental duplicate",
            Some("side:restart"),
            false,
        )
        .is_err());
    let _ = std::fs::remove_dir_all(root);
}

async fn rpc_call(
    stream: &mut tokio::io::DuplexStream,
    id: u64,
    method: &str,
    params: Value,
) -> Value {
    let request = json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params});
    let mut bytes = serde_json::to_vec(&request).unwrap();
    bytes.push(b'\n');
    stream.write_all(&bytes).await.unwrap();
    stream.flush().await.unwrap();
    let mut received = Vec::new();
    let mut chunk = [0_u8; 8192];
    loop {
        let read =
            tokio::time::timeout(std::time::Duration::from_secs(30), stream.read(&mut chunk))
                .await
                .expect("RPC response timeout")
                .unwrap();
        assert!(read > 0, "RPC closed before answering {method}");
        received.extend_from_slice(&chunk[..read]);
        let Some(newline) = received.iter().position(|byte| *byte == b'\n') else {
            continue;
        };
        let frame: Value = serde_json::from_slice(&received[..newline]).unwrap();
        if frame.get("id").and_then(Value::as_u64) == Some(id) {
            return frame;
        }
        received.drain(..=newline);
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn side_conversation_rpc_preserves_the_follow_up_contract() {
    let root = root();
    let provider = Arc::new(ScriptedProvider::new(vec![
        answer("first over RPC"),
        answer("second over RPC"),
    ]));
    let harness = harness(&root, provider);
    let server = harness.server();
    let (server_side, mut client) = tokio::io::duplex(128 * 1024);
    tokio::spawn(async move {
        let _ = pet_rpc::serve_stream(server, server_side).await;
    });
    let hello = rpc_call(
        &mut client,
        1,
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
    assert!(hello.get("error").is_none(), "{hello}");

    let first = rpc_call(
        &mut client,
        2,
        "session.sideConversation",
        json!({
            "sessionId": "session:main",
            "branchId": "branch:main",
            "sideQuestionId": "side:rpc",
            "question": "first",
            "resume": false,
        }),
    )
    .await;
    assert_eq!(first["result"]["answer"], "first over RPC", "{first}");
    let second = rpc_call(
        &mut client,
        3,
        "session.sideConversation",
        json!({
            "sessionId": "session:main",
            "branchId": "branch:main",
            "sideQuestionId": "side:rpc",
            "question": "second",
            "resume": true,
        }),
    )
    .await;
    assert_eq!(second["result"]["answer"], "second over RPC", "{second}");
    assert_eq!(second["result"]["history"].as_array().unwrap().len(), 2);
    assert_eq!(
        second["result"]["sideSessionId"],
        first["result"]["sideSessionId"]
    );
    let schema: Value = serde_json::from_str(
        &std::fs::read_to_string(
            Path::new(env!("CARGO_MANIFEST_DIR")).join("../../contracts/ipc.schema.json"),
        )
        .unwrap(),
    )
    .unwrap();
    let validator = jsonschema::validator_for(&schema).unwrap();
    let errors: Vec<String> = validator
        .iter_errors(&second)
        .map(|error| error.to_string())
        .collect();
    assert!(errors.is_empty(), "{errors:?}\n{second}");
    let invalid = rpc_call(
        &mut client,
        4,
        "session.sideConversation",
        json!({
            "sessionId": "session:main",
            "question": "not a boolean",
            "resume": "true",
        }),
    )
    .await;
    assert!(invalid.get("error").is_some(), "{invalid}");
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_write_request_cannot_touch_the_workspace() {
    let root = root();
    let provider = Arc::new(ScriptedProvider::new(vec![
        ProviderOutcome {
            text: String::new(),
            tool_calls: vec![ToolCallDraft {
                call_index: 0,
                tool_name: "fs.write".into(),
                arguments: json!({"path": "must-not-exist.txt", "content": "not allowed"}),
            }],
            finish_reason: FinishReason::ToolUse,
            usage: Usage::reported(10, 4),
            reasoning: String::new(),
            attempts: 1,
        },
        answer("I cannot write files in this side conversation"),
    ]));
    let harness = harness(&root, provider);
    let result = harness
        .begin_side_conversation(
            "session:main",
            Some("branch:main"),
            "try to write",
            Some("side:write-refusal"),
            false,
        )
        .unwrap()
        .run
        .await
        .unwrap();
    assert_eq!(result["status"], "completed", "{result}");
    assert!(!root.join("workspace/must-not-exist.txt").exists());
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn cancelling_a_side_conversation_stops_its_own_request() {
    let root = root();
    let provider = Arc::new(ScriptedProvider::new(Vec::new()));
    let harness = harness(&root, provider.clone());
    let start = harness
        .begin_side_conversation(
            "session:main",
            Some("branch:main"),
            "wait here",
            Some("side:cancel"),
            false,
        )
        .unwrap();
    let running = tokio::spawn(start.run);
    tokio::time::timeout(std::time::Duration::from_secs(5), async {
        while provider.requests.lock().unwrap().is_empty() {
            tokio::task::yield_now().await;
        }
    })
    .await
    .expect("provider did not receive the side request");
    let cancelled = harness
        .cancel_side_question("session:main", "side:cancel", Some("branch:main"))
        .unwrap();
    assert_eq!(cancelled.status, "cancel_requested");
    let result = tokio::time::timeout(std::time::Duration::from_secs(5), running)
        .await
        .expect("the side conversation must settle after cancellation")
        .unwrap()
        .unwrap();
    assert_eq!(result["status"], "cancelled", "{result}");
    assert_eq!(result["answer"], Value::Null);
    assert!(harness
        .store()
        .read_all_events("session:main", "branch:main")
        .unwrap()
        .iter()
        .any(|event| event.category == Category::SideQuestionCancelled));
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn resuming_a_pre_cancelled_side_conversation_is_a_parameter_error_not_an_internal_failure() {
    let root = root();
    let provider = Arc::new(ScriptedProvider::new(Vec::new()));
    let harness = harness(&root, Arc::clone(&provider));
    harness
        .cancel_side_question("session:main", "side:pre-cancelled", Some("branch:main"))
        .unwrap();
    let first = harness
        .begin_side_conversation(
            "session:main",
            Some("branch:main"),
            "cancel before the first request",
            Some("side:pre-cancelled"),
            false,
        )
        .unwrap()
        .run
        .await
        .unwrap();
    assert_eq!(first["status"], "cancelled", "{first}");
    let error = match harness.begin_side_conversation(
        "session:main",
        Some("branch:main"),
        "continue after cancellation",
        Some("side:pre-cancelled"),
        true,
    ) {
        Err(error) => error,
        Ok(_) => panic!("a cancelled side conversation must not resume"),
    };
    assert_eq!(error.code, pet_rpc::RpcCode::InvalidParams, "{error:?}");
    assert!(provider.requests.lock().unwrap().is_empty());
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_continuous_conversation_cannot_reuse_a_one_shot_side_id() {
    let root = root();
    let provider = Arc::new(ScriptedProvider::new(vec![answer("one-shot answer")]));
    let harness = harness(&root, Arc::clone(&provider));
    let first = harness
        .begin_side_question(
            "session:main",
            Some("branch:main"),
            "one-shot question",
            Some("side:shared"),
        )
        .unwrap()
        .run
        .await
        .unwrap();
    assert_eq!(first["status"], "completed");
    let error = match harness.begin_side_conversation(
        "session:main",
        Some("branch:main"),
        "must not reuse the one-shot id",
        Some("side:shared"),
        false,
    ) {
        Err(error) => error,
        Ok(start) => {
            drop(start.run);
            panic!("a continuous conversation must not reuse a one-shot side id");
        }
    };
    assert_eq!(error.code, pet_rpc::RpcCode::InvalidParams, "{error:?}");
    assert_eq!(provider.requests.lock().unwrap().len(), 1);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_cancelled_follow_up_can_be_resumed_with_a_fresh_revision() {
    let root = root();
    let provider = Arc::new(ScriptedProvider::new(vec![answer("first answer")]));
    let harness = harness(&root, Arc::clone(&provider));
    let first = harness
        .begin_side_conversation(
            "session:main",
            Some("branch:main"),
            "first question",
            Some("side:recover-revision"),
            false,
        )
        .unwrap()
        .run
        .await
        .unwrap();
    assert_eq!(first["status"], "completed");
    let second = harness
        .begin_side_conversation(
            "session:main",
            Some("branch:main"),
            "cancel this follow-up",
            Some("side:recover-revision"),
            true,
        )
        .unwrap();
    let running = tokio::spawn(second.run);
    tokio::time::timeout(std::time::Duration::from_secs(5), async {
        while provider.requests.lock().unwrap().len() < 2 {
            tokio::task::yield_now().await;
        }
    })
    .await
    .expect("the follow-up must reach the provider");
    harness
        .cancel_side_question("session:main", "side:recover-revision", Some("branch:main"))
        .unwrap();
    let cancelled = tokio::time::timeout(std::time::Duration::from_secs(5), running)
        .await
        .expect("the cancelled follow-up must settle")
        .unwrap()
        .unwrap();
    assert_eq!(cancelled["status"], "cancelled");
    provider
        .outcomes
        .lock()
        .unwrap()
        .push_back(answer("recovered answer"));
    let third = harness
        .begin_side_conversation(
            "session:main",
            Some("branch:main"),
            "continue after cancellation with a different question",
            Some("side:recover-revision"),
            true,
        )
        .unwrap()
        .run
        .await
        .unwrap();
    assert_eq!(third["status"], "completed", "{third}");
    assert_eq!(third["answer"], "recovered answer");
    assert_eq!(third["history"].as_array().map(Vec::len), Some(2));
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_one_shot_side_id_stays_occupied_after_a_process_restart() {
    let root = root();
    let provider = Arc::new(ScriptedProvider::new(vec![answer("one-shot answer")]));
    let harness = harness(&root, Arc::clone(&provider));
    let first = harness
        .begin_side_question(
            "session:main",
            Some("branch:main"),
            "one-shot question",
            Some("side:restart-shared"),
        )
        .unwrap()
        .run
        .await
        .unwrap();
    assert_eq!(first["status"], "completed");
    drop(harness);
    let reopened = crate::harness(&root, Arc::clone(&provider));
    let error = match reopened.begin_side_conversation(
        "session:main",
        Some("branch:main"),
        "must not reuse the persisted one-shot id",
        Some("side:restart-shared"),
        false,
    ) {
        Err(error) => error,
        Ok(start) => {
            drop(start.run);
            panic!("a persisted one-shot id must stay occupied after restart");
        }
    };
    assert_eq!(error.code, pet_rpc::RpcCode::InvalidParams, "{error:?}");
    assert_eq!(provider.requests.lock().unwrap().len(), 1);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_same_external_id_on_two_main_sessions_cannot_cross_side_histories() {
    let root = root();
    let provider = Arc::new(ScriptedProvider::new(vec![answer("first main answer")]));
    let harness = harness(&root, Arc::clone(&provider));
    let first = harness
        .begin_side_conversation(
            "session:main-one",
            Some("branch:main"),
            "first main question",
            Some("side:shared-across-mains"),
            false,
        )
        .unwrap()
        .run
        .await
        .unwrap();
    assert_eq!(first["status"], "completed", "{first}");
    let error = match harness.begin_side_conversation(
        "session:main-two",
        Some("branch:main"),
        "second main question",
        Some("side:shared-across-mains"),
        false,
    ) {
        Err(error) => error,
        Ok(start) => {
            drop(start.run);
            panic!("the same external id must not cross two main sessions");
        }
    };
    assert_eq!(error.code, pet_rpc::RpcCode::InvalidParams, "{error:?}");
    assert_eq!(provider.requests.lock().unwrap().len(), 1);
    let _ = std::fs::remove_dir_all(root);
}
