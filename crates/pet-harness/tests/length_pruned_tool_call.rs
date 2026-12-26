//! A real output-limit cut on a tool call must not be mistaken for a reasoning-only
//! final answer, and a DeepSeek finalization reply that leaks tool-call markup as plain
//! text must not be accepted as the answer.
//!
//! Both shapes are reproduced from the wave4-template run
//! (`real-ds-20261215/wave4-template/run-01`): the planner emitted reasoning plus a
//! `fs_write` tool call whose JSON arguments were cut at the 8 192-token output ceiling;
//! the provider pruned the incomplete call, leaving only reasoning in the recorded blocks
//! while the reported usage still shows 5 435 non-reasoning output tokens. The loop
//! classified that as `reasoning_only_length`, spent its one finalization request on a
//! tools-withheld DeepSeek call, received `<｜｜DSML｜｜ calls>` markup as `content`, and
//! accepted that markup as recovered answer text. A later second length cut then had no
//! finalization left and ended `turn_output_truncated`.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

use pet_kernel::event::{Category, TerminalState};
use pet_kernel::ports::{
    CapabilityState, ModelCapabilities, ModelLimits, PermissionMode, Provider,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, LoopConfig, ProcessVerifier, ScriptedBroker, SharedSteering, TurnControl,
    TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::openai::{OpenAiCompatConfig, OpenAiCompatProvider, ReasoningDialect};
use pet_store::{Store, StoreOptions};

const OUTPUT_BUDGET: u64 = 8_192;

#[derive(Clone, Copy)]
enum Scenario {
    /// Cut tool call, then a complete tool call and final answer after the thinking-off retry.
    PrunedToolCallContinues,
    /// Cut tool call, then a second cut tool call after the one retry is spent.
    PrunedToolCallTwice,
    /// A text-bearing length cut that enters finalization, whose reply is only DSML markup.
    FinalizationDsmlOnly,
    /// Cut tool call, retry writes a file, then the two-request ceiling makes the budget
    /// wrap-up ask for words and the endpoint answers with DSML markup.
    BudgetWrapUpDsml,
    /// Reasoning-only length cut, retry with thinking off and tools kept, then a tool call
    /// and final answer.
    ReasoningOnlyRetryContinues,
    /// Reasoning-only length cut, then the one retry is still reasoning-only.
    ReasoningOnlyRetryStillExhausted,
    /// Reasoning-only length cut when tool calling is declared unsupported: no work retry.
    ReasoningOnlyToolCapabilityUnsupported,
    /// Provider reports reasoning_tokens greater than output_tokens: still reasoning-only.
    ReasoningOverOutputBudget,
    /// Provider omits reasoning_tokens and output stayed below the requested ceiling:
    /// the existing finalization path, not a work-round retry.
    ReasoningUnreportedShortLength,
    /// Preamble text plus an fs.write whose JSON arguments were cut and pruned by the adapter.
    PreamblePrunedWrite,
    /// Continuous preamble + pruned call under Length: bounded tools-attached continuations exhaust.
    ContinuousPreamblePrunedLength,
    /// One complete-looking accepted call plus one cut/pruned sibling under finish_reason=length.
    PartialBatchUnderLength,
    /// Partial/accepted batch under Length when tool calling is declared unsupported.
    PartialBatchWhenToolsUnsupported,
    /// Pure prose Length cut: existing no-tool finalize_length must keep recovering text.
    PureTextLengthThenRecovered,
}

struct Endpoint {
    base_url: String,
    bodies: Arc<Mutex<Vec<String>>>,
}

impl Endpoint {
    async fn start(scenario: Scenario) -> Endpoint {
        let listener = TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind loopback");
        let address = listener.local_addr().expect("local address");
        let bodies = Arc::new(Mutex::new(Vec::new()));
        let tools_requests = Arc::new(AtomicUsize::new(0));
        let captured = Arc::clone(&bodies);
        let counter = Arc::clone(&tools_requests);
        tokio::spawn(async move {
            loop {
                let Ok((stream, _)) = listener.accept().await else {
                    return;
                };
                let captured = Arc::clone(&captured);
                let counter = Arc::clone(&counter);
                tokio::spawn(async move {
                    let Some((mut stream, body)) = read_request(stream).await else {
                        return;
                    };
                    captured.lock().expect("bodies").push(body.clone());
                    let reply = reply_for(&body, scenario, &counter);
                    let response = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{reply}",
                        reply.len()
                    );
                    let _ = stream.write_all(response.as_bytes()).await;
                    let _ = stream.flush().await;
                    let _ = stream.shutdown().await;
                });
            }
        });
        Endpoint {
            base_url: format!("http://{address}"),
            bodies,
        }
    }

    fn bodies(&self) -> Vec<Value> {
        self.bodies
            .lock()
            .expect("bodies")
            .iter()
            .map(|body| {
                let start = body.find('{').unwrap_or(0);
                serde_json::from_str(&body[start..]).expect("request body is JSON")
            })
            .collect()
    }

    fn requests(&self) -> usize {
        self.bodies.lock().expect("bodies").len()
    }

    fn provider(&self) -> Arc<OpenAiCompatProvider> {
        self.provider_with_capabilities(ModelCapabilities::declared(
            ModelLimits {
                context_window: 1_048_576,
                max_output_tokens: 393_216,
            },
            CapabilityState::Unknown,
            CapabilityState::Unknown,
            CapabilityState::Unknown,
        ))
    }

    fn provider_with_capabilities(
        &self,
        capabilities: ModelCapabilities,
    ) -> Arc<OpenAiCompatProvider> {
        let limits = ModelLimits {
            context_window: 1_048_576,
            max_output_tokens: 393_216,
        };
        let mut config = OpenAiCompatConfig::new(&self.base_url, "deepseek-flash", limits);
        config.reasoning_dialect = ReasoningDialect::ThinkingType;
        config.capabilities = capabilities;
        Arc::new(
            OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider"),
        )
    }

    fn provider_without_tools(&self) -> Arc<OpenAiCompatProvider> {
        self.provider_with_capabilities(ModelCapabilities::declared(
            ModelLimits {
                context_window: 1_048_576,
                max_output_tokens: 393_216,
            },
            CapabilityState::Unknown,
            CapabilityState::Unsupported,
            CapabilityState::Unknown,
        ))
    }
}

fn reply_for(body: &str, scenario: Scenario, tools_requests: &AtomicUsize) -> String {
    let start = body.find('{').unwrap_or(0);
    let request: Value = serde_json::from_str(&body[start..]).unwrap_or(Value::Null);
    let has_tools = request
        .get("tools")
        .and_then(Value::as_array)
        .is_some_and(|tools| !tools.is_empty());
    if !has_tools {
        if matches!(scenario, Scenario::PureTextLengthThenRecovered) {
            return stop_text_body(" and part two");
        }
        if matches!(scenario, Scenario::PartialBatchWhenToolsUnsupported) {
            return partial_batch_length_body();
        }
        if matches!(
            scenario,
            Scenario::PreamblePrunedWrite
                | Scenario::ContinuousPreamblePrunedLength
                | Scenario::PartialBatchUnderLength
        ) {
            return stop_text_body("prose continuation pretending the work is done");
        }
        if matches!(scenario, Scenario::ReasoningOnlyToolCapabilityUnsupported) {
            return reasoning_only_length_body(OUTPUT_BUDGET, OUTPUT_BUDGET);
        }
        if matches!(scenario, Scenario::ReasoningUnreportedShortLength) {
            return stop_text_body("recovered after the finalization ask");
        }
        // What the real DeepSeek endpoint returned to the tools-withheld finalization
        // request: a complete DSML tool call in plain text with finish_reason=stop.
        return stop_text_body(DSML_TOOL_CALL);
    }
    let index = tools_requests.fetch_add(1, Ordering::SeqCst);
    match scenario {
        Scenario::FinalizationDsmlOnly => length_with_text_body("partial answer before the cut"),
        Scenario::ReasoningOnlyRetryContinues => match index {
            0 => reasoning_only_length_body(OUTPUT_BUDGET, OUTPUT_BUDGET),
            1 => complete_write_body("scoped.txt", "written after reasoning cut"),
            _ => stop_text_body("完成：已写入 scoped.txt。"),
        },
        Scenario::ReasoningOnlyRetryStillExhausted => {
            reasoning_only_length_body(OUTPUT_BUDGET, OUTPUT_BUDGET)
        }
        Scenario::ReasoningOnlyToolCapabilityUnsupported => {
            reasoning_only_length_body(OUTPUT_BUDGET, OUTPUT_BUDGET)
        }
        Scenario::ReasoningOverOutputBudget => match index {
            0 => reasoning_only_length_body(OUTPUT_BUDGET, OUTPUT_BUDGET + 256),
            1 => complete_write_body("scoped.txt", "written after reasoning over budget"),
            _ => stop_text_body("完成：已写入 scoped.txt。"),
        },
        Scenario::ReasoningUnreportedShortLength => reasoning_only_length_body_without_split(100),
        Scenario::PrunedToolCallContinues => match index {
            0 => truncated_tool_call_length_body(),
            1 => complete_write_body("scoped.txt", "written after the cut"),
            _ => stop_text_body("完成：已写入 scoped.txt。"),
        },
        Scenario::PrunedToolCallTwice => match index {
            0 => truncated_tool_call_length_body(),
            _ => truncated_tool_call_length_body_second(),
        },
        Scenario::BudgetWrapUpDsml => match index {
            0 => truncated_tool_call_length_body(),
            _ => complete_write_body("scoped.txt", "written after the cut"),
        },
        Scenario::PreamblePrunedWrite => match index {
            0 => preamble_pruned_write_body(),
            1 => complete_write_body("scoped.txt", "written after work continuation"),
            _ => stop_text_body("完成：已写入 scoped.txt。"),
        },
        Scenario::ContinuousPreamblePrunedLength => preamble_pruned_write_body(),
        Scenario::PartialBatchUnderLength => match index {
            0 => partial_batch_length_body(),
            1 => complete_write_body("scoped.txt", "complete call reissued after partial length"),
            _ => stop_text_body("完成：只执行了重发的完整调用。"),
        },
        Scenario::PartialBatchWhenToolsUnsupported => partial_batch_length_body(),
        Scenario::PureTextLengthThenRecovered => length_with_text_body("Draft answer part one"),
    }
}

const DSML_TOOL_CALL: &str = "\n\n<｜｜DSML｜｜ calls>\n<｜｜DSML｜｜ invoke name=\"fs_write\">\n<｜｜DSML｜｜ parameter name=\"path\" string=\"true\">scoped.txt</｜｜DSML｜｜ parameter>\n<｜｜DSML｜｜ parameter name=\"content\" string=\"true\">x</｜｜DSML｜｜ parameter>\n</｜｜DSML｜｜ invoke>\n</｜｜DSML｜｜ calls>";

fn sse(value: &Value) -> String {
    format!("data: {value}\n\n")
}

fn truncated_tool_call_length_body() -> String {
    let mut body = sse(&json!({
        "choices": [{"index": 0, "delta": {"role": "assistant", "reasoning_content": "I should write the build script now."}}]
    }));
    body.push_str(&sse(&json!({
        "choices": [{"index": 0, "delta": {"tool_calls": [{
            "index": 0,
            "id": "call_1",
            "type": "function",
            "function": {"name": "fs_write", "arguments": "{\"path\":\"scoped.txt\",\"content\":\""}
        }]}}]
    })));
    body.push_str(&sse(&json!({
        "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]
    })));
    body.push_str(&sse(&json!({
        "choices": [],
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": OUTPUT_BUDGET,
            "total_tokens": 100 + OUTPUT_BUDGET,
            "completion_tokens_details": {"reasoning_tokens": 2_757}
        }
    })));
    body.push_str("data: [DONE]\n\n");
    body
}

fn truncated_tool_call_length_body_second() -> String {
    let mut body = sse(&json!({
        "choices": [{"index": 0, "delta": {"role": "assistant", "reasoning_content": "Still writing the file; the call is cut again."}}]
    }));
    body.push_str(&sse(&json!({
        "choices": [{"index": 0, "delta": {"tool_calls": [{
            "index": 0,
            "id": "call_1b",
            "type": "function",
            "function": {"name": "fs_write", "arguments": "{\"path\":\"scoped.txt\",\"content\":\"second"}
        }]}}]
    })));
    body.push_str(&sse(&json!({
        "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]
    })));
    body.push_str(&sse(&json!({
        "choices": [],
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": OUTPUT_BUDGET,
            "total_tokens": 100 + OUTPUT_BUDGET,
            "completion_tokens_details": {"reasoning_tokens": 1_200}
        }
    })));
    body.push_str("data: [DONE]\n\n");
    body
}

fn length_with_text_body(text: &str) -> String {
    let mut body = sse(&json!({
        "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}}]
    }));
    body.push_str(&sse(&json!({
        "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]
    })));
    body.push_str(&sse(&json!({
        "choices": [],
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": OUTPUT_BUDGET,
            "total_tokens": 100 + OUTPUT_BUDGET,
            "completion_tokens_details": {"reasoning_tokens": 4_000}
        }
    })));
    body.push_str("data: [DONE]\n\n");
    body
}

fn preamble_pruned_write_body() -> String {
    let mut body = sse(&json!({
        "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Now I will write scoped.txt:"}}]
    }));
    body.push_str(&sse(&json!({
        "choices": [{"index": 0, "delta": {"tool_calls": [{
            "index": 0,
            "id": "call_cut_write",
            "type": "function",
            "function": {"name": "fs_write", "arguments": "{\"path\":\"scoped.txt\","}
        }]}}]
    })));
    body.push_str(&sse(&json!({
        "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]
    })));
    body.push_str(&sse(&json!({
        "choices": [],
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": OUTPUT_BUDGET,
            "total_tokens": 100 + OUTPUT_BUDGET,
            "completion_tokens_details": {"reasoning_tokens": 100}
        }
    })));
    body.push_str("data: [DONE]\n\n");
    body
}

fn partial_batch_length_body() -> String {
    let complete_args = json!({
        "path": "partial.txt",
        "content": "must never run from an incomplete Length batch"
    })
    .to_string();
    let mut body = sse(&json!({
        "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Writing two files:"}}]
    }));
    body.push_str(&sse(&json!({
        "choices": [{"index": 0, "delta": {"tool_calls": [{
            "index": 0,
            "id": "call_accepted",
            "type": "function",
            "function": {"name": "fs_write", "arguments": complete_args}
        }]}}]
    })));
    body.push_str(&sse(&json!({
        "choices": [{"index": 0, "delta": {"tool_calls": [{
            "index": 1,
            "id": "call_pruned",
            "type": "function",
            "function": {"name": "fs_write", "arguments": "{\"path\":\"second.txt\","}
        }]}}]
    })));
    body.push_str(&sse(&json!({
        "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]
    })));
    body.push_str(&sse(&json!({
        "choices": [],
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": OUTPUT_BUDGET,
            "total_tokens": 100 + OUTPUT_BUDGET,
            "completion_tokens_details": {"reasoning_tokens": 120}
        }
    })));
    body.push_str("data: [DONE]\n\n");
    body
}

fn assert_wire_tool_pairs_closed(messages: &[Value]) {
    let mut open: Vec<&str> = Vec::new();
    for message in messages {
        let role = message["role"].as_str().unwrap_or("");
        if role == "assistant" {
            assert!(
                open.is_empty(),
                "unanswered tool calls before next assistant: {open:?}"
            );
            if let Some(calls) = message["tool_calls"].as_array() {
                for call in calls {
                    open.push(call["id"].as_str().expect("tool call id"));
                }
            }
        } else if role == "tool" {
            let id = message["tool_call_id"].as_str().expect("tool_call_id");
            let position = open
                .iter()
                .position(|candidate| *candidate == id)
                .unwrap_or_else(|| panic!("dangling tool answer {id} in {messages:#?}"));
            open.remove(position);
        } else {
            assert!(
                open.is_empty(),
                "non-tool message while calls open: {open:?}"
            );
        }
    }
    assert!(
        open.is_empty(),
        "assistant tool_calls left unanswered on wire: {open:?}"
    );
}

fn reasoning_only_length_body_without_split(output: u64) -> String {
    let mut body = sse(&json!({
        "choices": [{"index": 0, "delta": {"role": "assistant", "reasoning_content": "thinking without a reported split"}}]
    }));
    body.push_str(&sse(&json!({
        "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]
    })));
    body.push_str(&sse(&json!({
        "choices": [],
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": output,
            "total_tokens": 100 + output
        }
    })));
    body.push_str("data: [DONE]\n\n");
    body
}

fn reasoning_only_length_body(output: u64, reasoning: u64) -> String {
    let mut body = sse(&json!({
        "choices": [{"index": 0, "delta": {"role": "assistant", "reasoning_content": "thinking without writing anything"}}]
    }));
    body.push_str(&sse(&json!({
        "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]
    })));
    body.push_str(&sse(&json!({
        "choices": [],
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": output,
            "total_tokens": 100 + output,
            "completion_tokens_details": {"reasoning_tokens": reasoning}
        }
    })));
    body.push_str("data: [DONE]\n\n");
    body
}

fn complete_write_body(path: &str, content: &str) -> String {
    let arguments = json!({"path": path, "content": content}).to_string();
    let mut body = sse(&json!({
        "choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [{
            "index": 0,
            "id": "call_2",
            "type": "function",
            "function": {"name": "fs_write", "arguments": arguments}
        }]}}]
    }));
    body.push_str(&sse(&json!({
        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]
    })));
    body.push_str(&sse(&json!({
        "choices": [],
        "usage": {"prompt_tokens": 100, "completion_tokens": 40, "total_tokens": 140}
    })));
    body.push_str("data: [DONE]\n\n");
    body
}

fn stop_text_body(text: &str) -> String {
    let mut body = sse(&json!({
        "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": "stop"}]
    }));
    body.push_str(&sse(&json!({
        "choices": [],
        "usage": {"prompt_tokens": 100, "completion_tokens": 30, "total_tokens": 130}
    })));
    body.push_str("data: [DONE]\n\n");
    body
}

async fn read_request(mut stream: TcpStream) -> Option<(TcpStream, String)> {
    let mut buffer = Vec::new();
    let mut chunk = [0u8; 4_096];
    let head_end = loop {
        match stream.read(&mut chunk).await {
            Ok(0) | Err(_) => return None,
            Ok(read) => buffer.extend_from_slice(&chunk[..read]),
        }
        if let Some(at) = buffer.windows(4).position(|window| window == b"\r\n\r\n") {
            break at + 4;
        }
        if buffer.len() > 1024 * 1024 {
            return None;
        }
    };
    let head = String::from_utf8_lossy(&buffer[..head_end]).to_ascii_lowercase();
    let declared: usize = head
        .lines()
        .find_map(|line| line.strip_prefix("content-length:"))
        .and_then(|value| value.trim().parse().ok())
        .unwrap_or(0);
    while buffer.len() < head_end + declared {
        match stream.read(&mut chunk).await {
            Ok(0) | Err(_) => break,
            Ok(read) => buffer.extend_from_slice(&chunk[..read]),
        }
    }
    Some((stream, String::from_utf8_lossy(&buffer).to_string()))
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

struct Turn {
    root: PathBuf,
    workspace: PathBuf,
    store: Store,
    identity: Identity,
}

impl Turn {
    fn new(label: &str) -> Turn {
        let root = std::env::temp_dir().join(format!(
            "pet-length-pruned-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        let store = Store::open(StoreOptions::new(
            root.join("store"),
            "profile:test",
            "instance:length-pruned",
            1,
        ))
        .expect("store opens");
        Turn {
            root,
            workspace,
            store,
            identity: Identity::new(
                "profile:test",
                "instance:length-pruned",
                1,
                "backend:local-harness",
                "session:s1",
                "branch:b1",
            )
            .with_turn("turn:length-pruned"),
        }
    }

    fn cleanup(&self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }

    fn request(&self) -> TurnRequest {
        let payload = json!({"text": "write scoped.txt and report", "verification": null});
        let submission_id = "submission:length-pruned";
        let dedup = DedupKey::from_identity(&self.identity, submission_id);
        let outcome = self
            .store
            .accept_submission(&dedup, &payload, "receipt:r1", None)
            .expect("accept");
        let receipt = outcome.receipt().clone();
        assert!(matches!(outcome, AcceptOutcome::New(_)));
        TurnRequest {
            identity: self.identity.clone(),
            submission_id: submission_id.to_string(),
            receipt,
            payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
            intent_kind: pet_kernel::IntentKind::UserMessage,
            source_kind: None,
            host_system: None,
            content: "write scoped.txt and report".to_string(),
            verification: None,
            attachments: Vec::new(),
        }
    }

    fn control(&self) -> TurnControl {
        TurnControl {
            cancel: CancelToken::new(),
            display: Arc::new(pet_loop::NullDisplay),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        }
    }

    fn runner(&self, provider: Arc<dyn Provider>) -> TurnRunner {
        self.runner_with_limit(provider, None)
    }

    fn runner_with_limit(
        &self,
        provider: Arc<dyn Provider>,
        max_model_requests: Option<u64>,
    ) -> TurnRunner {
        let policy = PolicyConfig::for_workspace(&display(&self.workspace), 1)
            .journal_root(&display(&self.root.join("store")));
        let mut config = LoopConfig {
            provider_id: provider.provider_id().to_string(),
            model_id: "deepseek-flash".to_string(),
            interactive: true,
            ui_available: true,
            mode: PermissionMode::Interactive,
            max_output_tokens: Some(OUTPUT_BUDGET),
            ..LoopConfig::default()
        };
        if let Some(limit) = max_model_requests {
            config.budget.max_model_requests = Some(limit);
        }
        TurnRunner::new(
            self.store.clone(),
            provider,
            pet_tools::registry(&self.workspace),
            policy,
            Arc::new(ProcessVerifier::new()),
            config,
        )
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn a_length_cut_tool_call_continues_without_thinking_and_finishes_inside_the_budget() {
    let endpoint = Endpoint::start(Scenario::PrunedToolCallContinues).await;
    let turn = Turn::new("continue");
    let report = turn
        .runner(endpoint.provider())
        .run_turn(turn.request(), turn.control())
        .await
        .expect("turn runs");

    assert!(
        report.answer.contains("完成"),
        "the turn must deliver the model's actual answer, got {:?}",
        report.answer
    );
    assert_eq!(
        std::fs::read_to_string(turn.workspace.join("scoped.txt")).expect("file written"),
        "written after the cut"
    );
    assert_eq!(
        report.finalization_attempts, 0,
        "a truncated tool call is work that can retry; it must not spend the turn's finalization: {:?}",
        report.reason_codes
    );
    let reasons: Vec<String> = report
        .reason_codes
        .iter()
        .map(|code| code.code.clone())
        .collect();
    assert!(
        !reasons.contains(&"length_limit_exhausted".to_string()),
        "{reasons:?}"
    );

    assert_eq!(
        turn.store
            .read_all_events("session:s1", "branch:b1")
            .expect("events")
            .iter()
            .filter(|event| event.category == Category::ToolCall)
            .count(),
        1,
        "only the complete retry call was dispatched; the truncated call never ran"
    );
    assert_eq!(
        endpoint.requests(),
        3,
        "round (cut), retry (tool call), final answer"
    );
    let bodies = endpoint.bodies();
    for body in &bodies {
        assert_eq!(
            body["max_tokens"],
            json!(OUTPUT_BUDGET),
            "the budget must stay where the caller put it: {body}"
        );
    }
    assert_eq!(
        bodies[1]["thinking"],
        json!({"type": "disabled"}),
        "the retry must turn thinking off for DeepSeek: {}",
        bodies[1]
    );
    assert!(
        bodies[1]["tools"]
            .as_array()
            .is_some_and(|tools| !tools.is_empty()),
        "the retry is still a work round and keeps the tool table: {}",
        bodies[1]
    );
    let carries_note = bodies[1]["messages"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(|message| message["content"].as_str())
        .any(|content| content.contains("output limit") && content.contains("tool call"));
    assert!(
        carries_note,
        "the retry tells the model what was cut: {}",
        bodies[1]["messages"]
    );
    turn.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_finalization_reply_of_dsml_tool_markup_is_not_recovered_answer_text() {
    let endpoint = Endpoint::start(Scenario::FinalizationDsmlOnly).await;
    let turn = Turn::new("dsml");
    let report = turn
        .runner(endpoint.provider())
        .run_turn(turn.request(), turn.control())
        .await
        .expect("turn runs");

    assert_eq!(
        report.terminal_state,
        TerminalState::Failed,
        "markup is not an answer: {:?}",
        report.reason_codes
    );
    let reasons: Vec<String> = report
        .reason_codes
        .iter()
        .map(|code| code.code.clone())
        .collect();
    assert!(
        reasons.contains(&"length_limit_exhausted".to_string()),
        "{reasons:?}"
    );
    assert!(
        !report.answer.contains("DSML"),
        "the tool markup must never be delivered as the answer: {:?}",
        report.answer
    );
    let bodies = endpoint.bodies();
    assert_eq!(
        bodies.len(),
        2,
        "a text-bearing length cut gets exactly one finalization request: {}",
        bodies.len()
    );
    assert_eq!(bodies[1]["max_tokens"], json!(OUTPUT_BUDGET));
    assert!(
        bodies[1].get("tools").is_none()
            || bodies[1]["tools"]
                .as_array()
                .is_some_and(|tools| tools.is_empty()),
        "the finalization request withholds tools: {}",
        bodies[1]
    );
    assert!(
        bodies[1]["messages"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|message| message["content"].as_str())
            .any(|content| content.contains("Continue the answer")),
        "the finalization request asks for the continuation: {}",
        bodies[1]["messages"]
    );
    let record = report
        .finalization_records
        .first()
        .expect("the attempt is recorded");
    let bytes = turn
        .store
        .get_blob(&record.digest)
        .expect("finalization record blob");
    let record: Value = serde_json::from_slice(&bytes).expect("record JSON");
    assert_eq!(
        record["finalization"]["outcome"],
        json!("failed_other"),
        "the record must not call tool markup a recovered answer: {record}"
    );
    turn.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_reasoning_only_length_cut_retries_with_thinking_off_and_tools_kept() {
    let endpoint = Endpoint::start(Scenario::ReasoningOnlyRetryContinues).await;
    let turn = Turn::new("reasoning-continue");
    let report = turn
        .runner(endpoint.provider())
        .run_turn(turn.request(), turn.control())
        .await
        .expect("turn runs");

    assert!(
        report.answer.contains("完成"),
        "the turn delivers the answer after the retry: {:?}",
        report.answer
    );
    assert_eq!(
        std::fs::read_to_string(turn.workspace.join("scoped.txt")).expect("file written"),
        "written after reasoning cut"
    );
    assert_eq!(report.finalization_attempts, 0);
    let reasons: Vec<String> = report
        .reason_codes
        .iter()
        .map(|code| code.code.clone())
        .collect();
    assert!(
        !reasons.contains(&"length_limit_exhausted".to_string()),
        "{reasons:?}"
    );
    assert_eq!(
        endpoint.requests(),
        3,
        "reasoning-only cut, thinking-off retry with a tool call, final answer"
    );
    let bodies = endpoint.bodies();
    for body in &bodies {
        assert_eq!(
            body["max_tokens"],
            json!(OUTPUT_BUDGET),
            "the budget stays where the caller put it: {body}"
        );
    }
    assert_eq!(
        bodies[1]["thinking"],
        json!({"type": "disabled"}),
        "the retry must turn thinking off: {}",
        bodies[1]
    );
    assert!(
        bodies[1]["tools"]
            .as_array()
            .is_some_and(|tools| !tools.is_empty()),
        "the retry keeps the tool table: {}",
        bodies[1]
    );
    assert!(
        bodies[1]["messages"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|message| message["content"].as_str())
            .any(|content| {
                content.contains("output limit")
                    && content.contains("tool call")
                    && content.contains("Reissue")
            }),
        "the retry tells the model to reissue a call or answer: {}",
        bodies[1]["messages"]
    );
    turn.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_second_reasoning_only_length_cut_fails_without_a_tools_withheld_finalization() {
    let endpoint = Endpoint::start(Scenario::ReasoningOnlyRetryStillExhausted).await;
    let turn = Turn::new("reasoning-still-exhausted");
    let report = turn
        .runner(endpoint.provider())
        .run_turn(turn.request(), turn.control())
        .await
        .expect("turn runs");

    assert_eq!(
        report.terminal_state,
        TerminalState::Failed,
        "{:?}",
        report.reason_codes
    );
    let reasons: Vec<String> = report
        .reason_codes
        .iter()
        .map(|code| code.code.clone())
        .collect();
    assert!(
        reasons.contains(&"length_limit_exhausted".to_string()),
        "{reasons:?}"
    );
    assert_eq!(
        report.finalization_attempts, 0,
        "no tools-withheld finalization is spent after the retry is also reasoning-only"
    );
    assert!(
        report.finalization_records.is_empty(),
        "no finalization record is written"
    );
    assert!(!report.answer.contains("DSML"), "{:?}", report.answer);
    assert_eq!(
        endpoint.requests(),
        2,
        "the reasoning-only round and its one thinking-off retry only"
    );
    for body in endpoint.bodies() {
        assert!(
            body["tools"]
                .as_array()
                .is_some_and(|tools| !tools.is_empty()),
            "every request of this turn keeps the tool table: {body}"
        );
    }
    assert_eq!(
        endpoint.bodies()[1]["thinking"],
        json!({"type": "disabled"})
    );
    turn.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn reasoning_only_length_does_not_retry_when_tool_calling_is_unsupported() {
    let endpoint = Endpoint::start(Scenario::ReasoningOnlyToolCapabilityUnsupported).await;
    let turn = Turn::new("reasoning-no-tools");
    let report = turn
        .runner(endpoint.provider_without_tools())
        .run_turn(turn.request(), turn.control())
        .await
        .expect("turn runs");

    assert_eq!(report.terminal_state, TerminalState::Failed);
    let reasons: Vec<String> = report
        .reason_codes
        .iter()
        .map(|code| code.code.clone())
        .collect();
    assert!(
        reasons.contains(&"length_limit_exhausted".to_string()),
        "{reasons:?}"
    );
    assert!(
        reasons.contains(&"reasoning_only_no_text".to_string()),
        "the existing reasoning-only finalization classification is kept: {reasons:?}"
    );
    assert_eq!(
        report.finalization_attempts, 3,
        "without tools the turn takes bounded no-tool continuations, not a work-round retry"
    );
    assert_eq!(report.finalization_records.len(), 3);
    assert_eq!(
        endpoint.requests(),
        4,
        "round + three bounded no-tool continuations"
    );
    let bodies = endpoint.bodies();
    for body in &bodies {
        assert!(
            body.get("tools").is_none()
                || body["tools"]
                    .as_array()
                    .is_some_and(|tools| tools.is_empty()),
            "no request offers tools when tool calling is unsupported: {body}"
        );
    }
    assert!(
        bodies[1]["messages"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|message| message["content"].as_str())
            .any(|content| content.contains("Do not think further")),
        "the second request is the finalization ask, not a work retry: {}",
        bodies[1]["messages"]
    );
    turn.cleanup();
}
#[tokio::test(flavor = "multi_thread")]
async fn a_second_cut_tool_call_fails_explicitly_without_a_tools_withheld_finalization() {
    let endpoint = Endpoint::start(Scenario::PrunedToolCallTwice).await;
    let turn = Turn::new("twice");
    let report = turn
        .runner(endpoint.provider())
        .run_turn(turn.request(), turn.control())
        .await
        .expect("turn runs");

    assert_eq!(
        report.terminal_state,
        TerminalState::Failed,
        "{:?}",
        report.reason_codes
    );
    let reasons: Vec<String> = report
        .reason_codes
        .iter()
        .map(|code| code.code.clone())
        .collect();
    assert!(
        reasons.contains(&"length_limit_exhausted".to_string()),
        "{reasons:?}"
    );
    assert_eq!(
        report.finalization_attempts, 0,
        "the second cut must not spend a finalization request: {:?}",
        report.reason_codes
    );
    assert_eq!(
        turn.store
            .read_all_events("session:s1", "branch:b1")
            .expect("events")
            .iter()
            .filter(|event| event.category == Category::ToolCall)
            .count(),
        0,
        "no truncated tool call was dispatched"
    );
    assert!(
        !turn.workspace.join("scoped.txt").exists(),
        "the cut-off write never executed"
    );
    let bodies = endpoint.bodies();
    assert_eq!(
        bodies.len(),
        2,
        "cut round and the one thinking-off retry only; no tools-withheld follow-up was sent: {}",
        bodies.len()
    );
    for body in &bodies {
        assert!(
            body["tools"]
                .as_array()
                .is_some_and(|tools| !tools.is_empty()),
            "every request of this turn still carries the tool table: {body}"
        );
    }
    assert_eq!(bodies[1]["thinking"], json!({"type": "disabled"}));
    turn.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_budget_wrap_up_does_not_recover_dsml_tool_markup_as_answer_text() {
    let endpoint = Endpoint::start(Scenario::BudgetWrapUpDsml).await;
    let turn = Turn::new("budget-dsml");
    let report = turn
        .runner_with_limit(endpoint.provider(), Some(2))
        .run_turn(turn.request(), turn.control())
        .await
        .expect("turn runs");

    assert!(
        !report.answer.contains("DSML"),
        "the budget wrap-up must not deliver tool markup as the answer: {:?}",
        report.answer
    );
    let record = report
        .finalization_records
        .first()
        .expect("the budget wrap-up attempt is recorded");
    let bytes = turn
        .store
        .get_blob(&record.digest)
        .expect("finalization record blob");
    let record: Value = serde_json::from_slice(&bytes).expect("record JSON");
    assert_eq!(
        record["finalization"]["trigger"],
        json!("budget_wrapup"),
        "{record}"
    );
    assert_eq!(
        record["finalization"]["outcome"],
        json!("failed_other"),
        "tool markup is not recovered answer text: {record}"
    );
    let bodies = endpoint.bodies();
    assert!(
        bodies.len() >= 3,
        "cut round, retry, and the one budget wrap-up request: {}",
        bodies.len()
    );
    let wrap_up = bodies.last().expect("wrap-up body");
    assert!(
        wrap_up.get("tools").is_none()
            || wrap_up["tools"]
                .as_array()
                .is_some_and(|tools| tools.is_empty()),
        "the wrap-up withholds tools: {wrap_up}"
    );
    turn.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn reasoning_tokens_above_output_tokens_still_trigger_the_one_work_retry() {
    let endpoint = Endpoint::start(Scenario::ReasoningOverOutputBudget).await;
    let turn = Turn::new("reasoning-over-budget");
    let report = turn
        .runner(endpoint.provider())
        .run_turn(turn.request(), turn.control())
        .await
        .expect("turn runs");

    assert!(
        report.answer.contains("完成"),
        "the retry produces the tool call and then the answer: {:?}",
        report.answer
    );
    assert_eq!(
        std::fs::read_to_string(turn.workspace.join("scoped.txt")).expect("file written"),
        "written after reasoning over budget"
    );
    assert_eq!(report.finalization_attempts, 0);
    assert_eq!(endpoint.requests(), 3);
    let bodies = endpoint.bodies();
    assert_eq!(
        bodies[1]["thinking"],
        json!({"type": "disabled"}),
        "reasoning_tokens > output_tokens is reasoning-only and turns thinking off: {}",
        bodies[1]
    );
    assert!(
        bodies[1]["tools"]
            .as_array()
            .is_some_and(|tools| !tools.is_empty()),
        "the work-retry keeps the tools: {}",
        bodies[1]
    );
    assert!(
        bodies[1]["messages"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|message| message["content"].as_str())
            .any(|content| content.contains("output limit") && content.contains("Reissue")),
        "the retry note tells the model to reissue after reasoning exhausted the budget: {}",
        bodies[1]["messages"]
    );
    turn.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn unreported_reasoning_below_the_output_budget_keeps_the_finalization_path() {
    let endpoint = Endpoint::start(Scenario::ReasoningUnreportedShortLength).await;
    let turn = Turn::new("reasoning-unreported-short");
    let report = turn
        .runner(endpoint.provider())
        .run_turn(turn.request(), turn.control())
        .await
        .expect("turn runs");

    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.answer, "recovered after the finalization ask");
    assert_eq!(
        report.finalization_attempts, 1,
        "without a reported split and below the requested ceiling, the existing finalization path runs"
    );
    assert_eq!(report.finalization_records.len(), 1);
    assert_eq!(
        endpoint.requests(),
        2,
        "one work round and one tools-withheld finalization; no work-round retry"
    );
    let bodies = endpoint.bodies();
    assert!(
        bodies[0]["tools"]
            .as_array()
            .is_some_and(|tools| !tools.is_empty()),
        "the first round offers tools: {}",
        bodies[0]
    );
    assert!(
        bodies[1].get("tools").is_none()
            || bodies[1]["tools"]
                .as_array()
                .is_some_and(|tools| tools.is_empty()),
        "the finalization request withholds tools: {}",
        bodies[1]
    );
    assert!(
        bodies[1]["messages"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|message| message["content"].as_str())
            .any(|content| content.contains("Do not think further")),
        "the second request is the finalization ask, not a work retry: {}",
        bodies[1]["messages"]
    );
    turn.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn preamble_and_pruned_write_continues_with_tools_and_executes_reissued_call() {
    let endpoint = Endpoint::start(Scenario::PreamblePrunedWrite).await;
    let turn = Turn::new("preamble-pruned");
    let report = turn
        .runner(endpoint.provider())
        .run_turn(turn.request(), turn.control())
        .await
        .expect("turn runs");

    assert_eq!(
        std::fs::read_to_string(turn.workspace.join("scoped.txt"))
            .expect("reissued complete write really executed"),
        "written after work continuation"
    );
    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "no verification spec declared: honest unverified delivery of the model's real answer: {:?}",
        report.reason_codes
    );
    assert_eq!(report.answer, "完成：已写入 scoped.txt。");
    assert_eq!(
        report.finalization_attempts, 0,
        "cut tool work must not spend no-tool prose finalization attempts"
    );
    assert!(
        report.finalization_records.is_empty(),
        "no finalization record should exist for a tools-attached work continuation"
    );
    assert_eq!(
        endpoint.requests(),
        3,
        "cut round, tools-attached work continuation that ran the reissued write, final answer"
    );
    let bodies = endpoint.bodies();
    assert!(
        bodies[1]["tools"]
            .as_array()
            .is_some_and(|tools| !tools.is_empty()),
        "continuation round keeps the full tool declarations: {}",
        bodies[1]
    );
    assert_wire_tool_pairs_closed(bodies[1]["messages"].as_array().expect("messages array"));
    assert_eq!(
        turn.store
            .read_all_events("session:s1", "branch:b1")
            .expect("events")
            .iter()
            .filter(|event| event.category == Category::ToolCall)
            .count(),
        1,
        "only the reissued complete tool call was dispatched; pruned call never became a tool_call"
    );
    turn.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn partial_accepted_calls_under_length_never_run_partial_batch_or_prose_finalization() {
    let endpoint = Endpoint::start(Scenario::PartialBatchUnderLength).await;
    let turn = Turn::new("partial-batch");
    let report = turn
        .runner(endpoint.provider())
        .run_turn(turn.request(), turn.control())
        .await
        .expect("turn runs");

    assert!(
        !turn.workspace.join("partial.txt").exists(),
        "an accepted-looking call from a Length-truncated batch must not execute"
    );
    assert_eq!(
        std::fs::read_to_string(turn.workspace.join("scoped.txt"))
            .expect("reissued complete write executed"),
        "complete call reissued after partial length"
    );
    assert_eq!(report.answer, "完成：只执行了重发的完整调用。");
    assert_eq!(report.finalization_attempts, 0);
    assert!(report.finalization_records.is_empty());
    assert_eq!(endpoint.requests(), 3);
    let bodies = endpoint.bodies();
    assert!(
        bodies[1]["tools"]
            .as_array()
            .is_some_and(|tools| !tools.is_empty()),
        "work continuation after partial batch keeps tools attached: {}",
        bodies[1]
    );
    assert_wire_tool_pairs_closed(bodies[1]["messages"].as_array().expect("messages array"));
    assert_eq!(
        turn.store
            .read_all_events("session:s1", "branch:b1")
            .expect("events")
            .iter()
            .filter(|event| event.category == Category::ToolCall)
            .count(),
        1,
        "only the reissued call became a durable tool_call"
    );
    turn.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn continuous_work_cut_length_exhausts_bounded_with_length_limit_exhausted() {
    let endpoint = Endpoint::start(Scenario::ContinuousPreamblePrunedLength).await;
    let turn = Turn::new("work-cut-exhausted");
    let report = turn
        .runner(endpoint.provider())
        .run_turn(turn.request(), turn.control())
        .await
        .expect("turn runs");

    assert_eq!(
        report.terminal_state,
        TerminalState::Failed,
        "exhausted length work recovery must be an honest failure: {:?}",
        report.reason_codes
    );
    assert!(
        report
            .reason_codes
            .iter()
            .any(|code| code.code == "length_limit_exhausted"),
        "terminal names length_limit_exhausted: {:?}",
        report.reason_codes
    );
    assert!(
        report.answer.is_empty(),
        "no partial preamble or fabricated prose delivered as the answer: {:?}",
        report.answer
    );
    assert_eq!(
        endpoint.requests(),
        4,
        "one cut round plus MAX_LENGTH_CONTINUATIONS (3) bounded tools-attached continuations"
    );
    assert_eq!(report.model_calls, 4);
    assert_eq!(report.finalization_attempts, 0);
    assert!(report.finalization_records.is_empty());
    assert!(!turn.workspace.join("scoped.txt").exists());
    for body in endpoint.bodies() {
        assert!(
            body["tools"]
                .as_array()
                .is_some_and(|tools| !tools.is_empty()),
            "every work continuation round keeps tools attached: {body}"
        );
    }
    turn.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn thinking_off_downgrade_applies_to_only_the_one_retry_round() {
    for (label, scenario) in [
        ("tool-call", Scenario::PrunedToolCallContinues),
        ("reasoning-only", Scenario::ReasoningOnlyRetryContinues),
    ] {
        let endpoint = Endpoint::start(scenario).await;
        let turn = Turn::new(&format!("thinking-scope-{label}"));
        let report = turn
            .runner(endpoint.provider())
            .run_turn(turn.request(), turn.control())
            .await
            .expect("turn runs");
        assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
        assert_eq!(endpoint.requests(), 3);
        let bodies = endpoint.bodies();
        assert_eq!(
            bodies[1]["thinking"],
            json!({"type": "disabled"}),
            "{label}: retry round turns thinking off"
        );
        assert_ne!(
            bodies[2].get("thinking"),
            Some(&json!({"type": "disabled"})),
            "{label}: after the retry succeeded with a tool call, later rounds must not stay thinking-disabled"
        );
        turn.cleanup();
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn pure_text_length_keeps_existing_no_tool_finalize_length() {
    let endpoint = Endpoint::start(Scenario::PureTextLengthThenRecovered).await;
    let turn = Turn::new("pure-text-length");
    let report = turn
        .runner(endpoint.provider())
        .run_turn(turn.request(), turn.control())
        .await
        .expect("turn runs");

    assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    assert_eq!(report.answer, "Draft answer part one and part two");
    assert_eq!(report.finalization_attempts, 1);
    assert_eq!(endpoint.requests(), 2);
    let bodies = endpoint.bodies();
    assert!(
        bodies[1].get("tools").is_none()
            || bodies[1]["tools"]
                .as_array()
                .is_some_and(|tools| tools.is_empty()),
        "pure-text length keeps its no-tool finalize_length request"
    );
    turn.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn length_with_partial_calls_when_tools_unsupported_offers_no_tools() {
    let endpoint = Endpoint::start(Scenario::PartialBatchWhenToolsUnsupported).await;
    let turn = Turn::new("partial-no-tools");
    let report = turn
        .runner(endpoint.provider_without_tools())
        .run_turn(turn.request(), turn.control())
        .await
        .expect("turn runs");

    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert!(report
        .reason_codes
        .iter()
        .any(|code| code.code == "length_limit_exhausted"));
    assert!(!turn.workspace.join("partial.txt").exists());
    assert_eq!(
        endpoint.requests(),
        1,
        "without tool capability the incomplete batch stops immediately without no-tool work loops"
    );
    for body in endpoint.bodies() {
        assert!(
            body.get("tools").is_none()
                || body["tools"]
                    .as_array()
                    .is_some_and(|tools| tools.is_empty()),
            "no request offers tools when capability is unsupported: {body}"
        );
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn work_continuation_respects_explicit_request_budget() {
    let endpoint = Endpoint::start(Scenario::PreamblePrunedWrite).await;
    let turn = Turn::new("work-budget");
    let report = turn
        .runner_with_limit(endpoint.provider(), Some(1))
        .run_turn(turn.request(), turn.control())
        .await
        .expect("turn runs");

    assert_eq!(
        report.terminal_state,
        TerminalState::BudgetExhausted,
        "explicit one-request budget stops after the first reply instead of spending continuation requests: {:?}",
        report.reason_codes
    );
    let tool_carrying_bodies = endpoint
        .bodies()
        .into_iter()
        .filter(|body| {
            body["tools"]
                .as_array()
                .is_some_and(|tools| !tools.is_empty())
        })
        .count();
    assert_eq!(
        tool_carrying_bodies, 1,
        "no tools-attached work continuation was spent after the one-request ceiling (budget wrap-up itself withholds tools)"
    );
    assert!(!turn.workspace.join("scoped.txt").exists());
    turn.cleanup();
}

struct CancelOnSecondProvider {
    inner: Arc<OpenAiCompatProvider>,
    calls: AtomicUsize,
    cancel: CancelToken,
}

impl Provider for CancelOnSecondProvider {
    fn provider_id(&self) -> &str {
        self.inner.provider_id()
    }

    fn default_model_id(&self) -> &str {
        self.inner.default_model_id()
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        self.inner.model_limits()
    }

    fn reasoning_downgrade_support(&self) -> CapabilityState {
        self.inner.reasoning_downgrade_support()
    }

    fn stream<'a>(
        &'a self,
        request: pet_kernel::ports::ProviderRequest,
        sink: &'a mut dyn pet_kernel::ports::ProviderSink,
        cancel: CancelToken,
    ) -> pet_kernel::ports::BoxFut<
        'a,
        Result<pet_kernel::ports::ProviderOutcome, pet_kernel::ports::ProviderError>,
    > {
        if self.calls.fetch_add(1, Ordering::SeqCst) == 1 {
            self.cancel
                .cancel("user_stop", &pet_kernel::time::now_rfc3339_millis());
        }
        self.inner.stream(request, sink, cancel)
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn work_continuation_respects_cancellation_without_executing_tools() {
    let endpoint = Endpoint::start(Scenario::PreamblePrunedWrite).await;
    let turn = Turn::new("work-cancel");
    let cancel = CancelToken::new();
    let provider = Arc::new(CancelOnSecondProvider {
        inner: endpoint.provider(),
        calls: AtomicUsize::new(0),
        cancel: cancel.clone(),
    });
    let runner = turn.runner(provider);
    let mut control = turn.control();
    control.cancel = cancel;
    let report = runner
        .run_turn(turn.request(), control)
        .await
        .expect("turn runs");

    assert_eq!(report.terminal_state, TerminalState::Cancelled);
    assert!(!turn.workspace.join("scoped.txt").exists());
    assert_eq!(
        endpoint.requests(),
        1,
        "cancel landed before continuation request went out"
    );
    turn.cleanup();
}
