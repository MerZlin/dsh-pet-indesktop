//! End-to-end tool output delivery and continuation over the real store, `recall`,
//! context assembly, and the OpenAI-compatible provider request encoder.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Barrier};
use std::time::Duration;

use pet_context::{assemble, BlobReader, ContextBudget, History};
use pet_harness::recall_source::StoreRecall;
use pet_kernel::event::{Category, ErrorClass, Outcome};
use pet_kernel::ports::{
    ChatMessage, ModelLimits, ProviderRequest, Role, Tool, ToolContext, ToolDeclaration,
};
use pet_kernel::{CancelToken, Identity};
use pet_providers::openai::{OpenAiCompatConfig, OpenAiCompatProvider};
use pet_store::{NewEvent, Store, StoreOptions};
use pet_tools::{Recall, RecallAnswer, RecallFault, RecallQuery, RecallScope, RecallSource};

const PROFILE: &str = "profile:task-b";
const INSTANCE: &str = "instance:task-b";
const SESSION: &str = "session:task-b";
const BRANCH: &str = "branch:main";
const TURN: &str = "turn:task-b";
const FIXTURE_TASK_READ: &str = include_str!("fixtures/task_read_long_summary.json");

struct TempDir(PathBuf);

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn temp_root(label: &str) -> TempDir {
    let root = std::env::temp_dir().join(format!(
        "pet-taskb-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("temp root");
    TempDir(root)
}

fn identity(turn: &str, operation: &str) -> Identity {
    Identity::new(
        PROFILE,
        INSTANCE,
        1,
        "backend:local-harness",
        SESSION,
        BRANCH,
    )
    .with_turn(turn)
    .with_operation(operation)
}

struct StoreBlobs(Store);

impl BlobReader for StoreBlobs {
    fn read_blob(&self, digest: &str) -> Option<Vec<u8>> {
        self.0.get_blob(digest).ok()
    }
}

fn context_budget() -> ContextBudget {
    ContextBudget {
        max_tokens: 200_000,
        reserved_output_tokens: 8_192,
        keep_recent_turns: 4,
        threshold_permille: 1000,
        retain_permille: 999,
        force_fold: false,
        cheap_layers: true,
    }
}

fn tool_context(turn: &str, operation: &str, workspace: &Path) -> ToolContext {
    ToolContext {
        identity: identity(turn, operation),
        workspace_root: workspace.to_path_buf(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    }
}

fn user_payload(text: &str, blob: &serde_json::Value) -> serde_json::Value {
    let mut content_ref = blob.clone();
    content_ref["preview"] = serde_json::json!(text);
    content_ref["durability"] = serde_json::json!("fsynced");
    content_ref["reachable"] = serde_json::json!(true);
    serde_json::json!({
        "submissionId": "submission:task-b",
        "acceptanceReceiptRef": "receipt:task-b",
        "intentKind": "user_message",
        "sourceKind": "cli",
        "payloadDigest": pet_kernel::canonical::payload_digest(&serde_json::json!({"text": text})).unwrap(),
        "canonicalizationVersion": "g1-cjson-v1",
        "contentRef": content_ref,
    })
}

fn tool_call_event(operation: &str, tool: &str, args_blob: &serde_json::Value) -> NewEvent {
    NewEvent::new(
        format!("event:call-{}", operation.replace(':', "-")),
        Category::ToolCall,
        &identity(TURN, operation),
        serde_json::json!({
            "operationId": operation,
            "toolName": tool,
            "toolImplementationVersion": "1",
            "argumentsDigest": args_blob["digest"],
            "argumentsRef": args_blob,
            "effectClass": "read",
            "target": {"normalizedTarget": "task:1797508089507-0002", "targetKind": "unknown"},
        }),
    )
}

fn append_and_publish(
    store: &Store,
    events: Vec<NewEvent>,
) -> Vec<pet_kernel::event::EventEnvelope> {
    let written = store.append_events(events).expect("append events");
    let through = written.last().map(|event| event.sequence).unwrap_or(0);
    if through > 0 {
        store
            .publish_through(SESSION, BRANCH, through)
            .expect("publish events");
    }
    written
}

fn encode_provider_body(
    provider: &OpenAiCompatProvider,
    messages: Vec<ChatMessage>,
    descriptor: &pet_kernel::ports::ToolDescriptor,
) -> serde_json::Value {
    let request = ProviderRequest {
        request_id: "request:wire".to_string(),
        provider_id: "provider:openai".to_string(),
        model_id: "model:wire".to_string(),
        messages,
        tools: vec![ToolDeclaration {
            name: descriptor.name.clone(),
            description: descriptor.description.clone(),
            parameters: descriptor.parameters.clone(),
        }],
        max_tokens: 8_192,
        reasoning_enabled: false,
        attempts_remaining: 1,
        deadline_ms: None,
    };
    provider.encode_body(&request)
}

fn wire_tool_texts(body: &serde_json::Value) -> Vec<&str> {
    body["messages"]
        .as_array()
        .expect("wire messages")
        .iter()
        .filter(|message| message["role"] == serde_json::json!("tool"))
        .map(|message| message["content"].as_str().expect("string tool content"))
        .collect()
}

fn recall_json_after(text: &str, prefix: &str) -> serde_json::Value {
    let at = text.find(prefix).unwrap_or_else(|| {
        panic!(
            "{prefix:?} missing in provider tool message:\n{}",
            &text[..text.len().min(1200)]
        )
    }) + prefix.len();
    assert!(
        text[at..].starts_with("{\"digest\":"),
        "expected JSON arguments after {prefix:?}: {}",
        &text[at..text.len().min(at + 120)]
    );
    let close = text[at..].find('}').expect("JSON object closes") + at;
    serde_json::from_str(&text[at..=close]).expect("valid recall arguments JSON")
}

async fn call_recall(
    tool: &Recall,
    ctx: &ToolContext,
    args: serde_json::Value,
    cancel: CancelToken,
) -> pet_kernel::ports::ToolExecution {
    let prepared = tool.prepare(&args, ctx).expect("prepare recall");
    tool.execute(&prepared, ctx.clone(), cancel).await
}

struct Round {
    state: pet_context::ContextState,
    wire_body: serde_json::Value,
}

impl Round {
    fn tool_texts(&self) -> Vec<&str> {
        wire_tool_texts(&self.wire_body)
    }

    fn wire_json_bytes(&self) -> usize {
        serde_json::to_vec(&self.wire_body)
            .map(|v| v.len())
            .unwrap_or(0)
    }
}

fn build_round(
    provider: &OpenAiCompatProvider,
    store: &Store,
    events: &[pet_kernel::event::EventEnvelope],
    recall: &Recall,
    prior: Option<&pet_context::ContextState>,
) -> Round {
    let state = assemble(
        "system prompt",
        History::of(events),
        prior,
        &context_budget(),
        &StoreBlobs(store.clone()),
        0,
    );
    let wire_body = encode_provider_body(provider, state.messages(), &recall.descriptor());
    Round { state, wire_body }
}

fn persist_recall_exchange(
    store: &Store,
    operation: &str,
    args: &serde_json::Value,
    execution: &pet_kernel::ports::ToolExecution,
) {
    let args_blob = store
        .put_blob(serde_json::to_string(args).unwrap().as_bytes())
        .expect("args blob");
    let mut batch = vec![
        tool_call_event(
            operation,
            "recall",
            &serde_json::to_value(&args_blob).unwrap(),
        ),
        NewEvent::new(
            format!("event:model-{}", operation.replace(':', "-")),
            Category::ModelMessage,
            &identity(TURN, operation),
            serde_json::json!({
                "requestId": format!("request:{operation}"),
                "providerId": "provider:openai",
                "modelId": "model:wire",
                "finishReason": "tool_use",
                "blocks": [{"kind": "text", "text": "读取省略部分"}],
            }),
        ),
    ];
    batch.reverse();
    let output_blob = store
        .put_blob(execution.output.as_deref().unwrap_or(&[]))
        .expect("output blob");
    batch.push(NewEvent::new(
        format!("event:result-{}", operation.replace(':', "-")),
        Category::ToolResult,
        &identity(TURN, operation),
        serde_json::json!({
            "operationId": operation,
            "outcome": "succeeded",
            "pairState": "paired",
            "outputRef": serde_json::to_value(&output_blob).unwrap(),
            "outputDigest": output_blob.digest,
            "summary": execution.summary,
            "truncated": execution.truncated,
        }),
    ));
    append_and_publish(store, batch);
}

fn visible_envelopes(store: &Store) -> Vec<pet_kernel::event::EventEnvelope> {
    store
        .read_visible_events(SESSION, BRANCH, 1, 1_000)
        .expect("visible events")
}

#[tokio::test]
async fn real_task_read_over_ceiling_is_bounded_and_recall_pages_recover_every_omitted_byte_in_next_requests(
) {
    let root = temp_root("roundtrip");
    let store = Store::open(StoreOptions::new(
        root.0.join("store"),
        PROFILE,
        INSTANCE,
        1,
    ))
    .expect("open store");
    let id = identity(TURN, "operation:initial");
    store
        .record_turn_start(&id, TURN, Some("submission:task-b"))
        .expect("turn start");

    let prompt = "汇总子代理给出的自行车参数与风险结论";
    let prompt_blob = store.put_blob(prompt.as_bytes()).expect("prompt blob");
    append_and_publish(
        &store,
        vec![NewEvent::new(
            "event:user-task-b",
            Category::UserIntent,
            &id,
            user_payload(prompt, &serde_json::to_value(&prompt_blob).unwrap()),
        )],
    );

    let raw = FIXTURE_TASK_READ.as_bytes();
    let raw_text = std::str::from_utf8(raw).expect("fixture is utf-8");
    let fixture_json: serde_json::Value = serde_json::from_slice(raw).expect("fixture json");
    assert_eq!(raw_text.chars().count(), 30_185);
    let task_args = serde_json::json!({"taskId": fixture_json["taskId"]});
    let args_blob = store
        .put_blob(serde_json::to_string(&task_args).unwrap().as_bytes())
        .unwrap();
    let out_blob = store.put_blob(raw).expect("task output blob");
    append_and_publish(
        &store,
        vec![
            tool_call_event(
                "operation:task-read",
                "task.read",
                &serde_json::to_value(&args_blob).unwrap(),
            ),
            NewEvent::new(
                "event:result-task",
                Category::ToolResult,
                &id,
                serde_json::json!({
                    "operationId": "operation:task-read",
                    "outcome": "succeeded",
                    "pairState": "paired",
                    "outputRef": serde_json::to_value(&out_blob).unwrap(),
                    "outputDigest": out_blob.digest,
                    "summary": "task task:1797508089507-0002: committed",
                    "truncated": false,
                }),
            ),
        ],
    );

    let recall = Recall::new(StoreRecall::new(store.clone()).into_source());
    let provider = OpenAiCompatProvider::with_key(
        OpenAiCompatConfig::new(
            "http://127.0.0.1:9/v1",
            "model:wire",
            ModelLimits::declared(200_000, 8_192).unwrap(),
        ),
        "test-key",
    )
    .expect("provider");

    let r1 = build_round(&provider, &store, &visible_envelopes(&store), &recall, None);
    let t1 = r1.tool_texts();
    assert_eq!(
        t1.len(),
        1,
        "one task.read tool result on the wire: {}",
        t1.len()
    );
    let req1_tool_chars = t1[0].chars().count();
    assert!(
        req1_tool_chars <= 24_000 + pet_context::DELIVERY_MARKER_CHARS,
        "request 1 tool text bounded: {req1_tool_chars}"
    );
    assert!(
        t1[0].contains("奶娃角色本体"),
        "request 1 keeps the final conclusions/risks tail that head-only clamp lost"
    );
    assert!(
        !t1[0].contains("digest=…"),
        "no placeholder ellipsis digest in request 1"
    );
    assert!(
        !t1[0].contains("## 2.8 挡泥板"),
        "the middle section is elided from request 1"
    );

    let call1 = recall_json_after(t1[0], "read omitted with recall ");
    assert_eq!(call1["digest"], serde_json::json!(out_blob.digest));
    let offset1 = call1["offset"].as_u64().expect("recall byte offset");
    let (first, last) = elided_range_of(t1[0]);
    let omitted_end_byte = byte_after_char(raw_text, last);
    assert_eq!(
        offset1,
        byte_before_char(raw_text, first - 1),
        "recall offset is the exact first omitted byte for unmodified JSON"
    );

    let ctx1 = tool_context(TURN, "operation:recall-1", &root.0);
    let reads0 = store.read_counts();
    let p1 = call_recall(&recall, &ctx1, call1.clone(), CancelToken::new()).await;
    let reads1 = store.read_counts();
    assert_eq!(p1.outcome, Outcome::Succeeded, "{}", p1.summary);
    let p1_bytes = p1.output.clone().unwrap();
    assert!(
        !t1[0].contains("## 2.8 挡泥板")
            && String::from_utf8_lossy(&p1_bytes).contains("## 2.8 挡泥板"),
        "recall page 1 brings back an omitted section absent from request 1"
    );
    persist_recall_exchange(&store, "operation:recall-1", &call1, &p1);

    let r2 = build_round(
        &provider,
        &store,
        &visible_envelopes(&store),
        &recall,
        Some(&r1.state),
    );
    let wire1 = r1.wire_body["messages"].as_array().unwrap();
    let wire2 = r2.wire_body["messages"].as_array().unwrap();
    assert_eq!(
        &wire2[..wire1.len()],
        &wire1[..],
        "every message the provider already saw stays byte-identical in request 2"
    );
    let t2 = r2.tool_texts();
    assert_eq!(t2.len(), 2);
    assert_eq!(
        t2[0], t1[0],
        "the original task.read message is frozen verbatim"
    );
    assert!(
        t2[1].contains("## 2.8 挡泥板") && t2[1].contains("## 2.9 坐垫"),
        "request 2's provider payload carries the recalled omitted content: {}",
        &t2[1][..t2[1].len().min(300)]
    );
    assert!(
        !t2[1].contains("digest=…"),
        "the recall continuation summary in request 2 names a real digest, not ellipsis: {}",
        t2[1].lines().next().unwrap_or("")
    );
    let call2 = recall_json_after(t2[1], "continue with recall ");
    assert_eq!(
        call2["digest"],
        serde_json::json!(out_blob.digest),
        "next call reuses the original blob digest"
    );

    let ctx2 = tool_context(TURN, "operation:recall-2", &root.0);
    let reads1b = store.read_counts();
    let p2 = call_recall(&recall, &ctx2, call2.clone(), CancelToken::new()).await;
    let reads2 = store.read_counts();
    assert_eq!(p2.outcome, Outcome::Succeeded, "{}", p2.summary);
    persist_recall_exchange(&store, "operation:recall-2", &call2, &p2);

    let r3 = build_round(
        &provider,
        &store,
        &visible_envelopes(&store),
        &recall,
        Some(&r2.state),
    );
    if let Ok(dir) = std::env::var("PET_TASKB_EVIDENCE_DIR") {
        let dir = PathBuf::from(dir);
        std::fs::create_dir_all(&dir).expect("evidence dir");
        std::fs::write(
            dir.join("request-1.json"),
            serde_json::to_vec_pretty(&r1.wire_body).unwrap(),
        )
        .unwrap();
        std::fs::write(
            dir.join("request-2.json"),
            serde_json::to_vec_pretty(&r2.wire_body).unwrap(),
        )
        .unwrap();
        std::fs::write(
            dir.join("request-3.json"),
            serde_json::to_vec_pretty(&r3.wire_body).unwrap(),
        )
        .unwrap();
        let prefix: String = raw_text.chars().take(24_000).collect();
        let before_tool =
            format!("{prefix}\n[tool output truncated: showed 24000 of 30185 characters]");
        std::fs::write(
            dir.join("before-request-1-tool-content.txt"),
            before_tool.as_bytes(),
        )
        .unwrap();
        std::fs::write(
            dir.join("after-request-1-tool-content.txt"),
            t1[0].as_bytes(),
        )
        .unwrap();
        std::fs::write(
            dir.join("after-request-2-recall-tool-content.txt"),
            t2[1].as_bytes(),
        )
        .unwrap();
    }
    let mut before_messages = r1.state.messages();
    let before_tool_content: String = raw_text.chars().take(24_000).collect();
    let before_tool_content =
        format!("{before_tool_content}\n[tool output truncated: showed 24000 of 30185 characters]");
    if let Some(message) = before_messages
        .iter_mut()
        .find(|message| message.role == Role::Tool)
    {
        message.text = before_tool_content;
    }
    let before_req1_estimated_tokens = pet_context::message_tokens(&before_messages);
    let t3 = r3.tool_texts();
    assert_eq!(t3.len(), 3);
    assert!(
        t3[2].contains("## 2.10 车篮") || t3[2].contains("## 2.11 自行车总装"),
        "request 3 carries the rest of the previously omitted span"
    );

    let mut reconstructed = Vec::new();
    reconstructed.extend_from_slice(&p1_bytes);
    reconstructed.extend_from_slice(p2.output.as_deref().unwrap_or(&[]));
    let want_len = (omitted_end_byte - offset1) as usize;
    assert!(
        reconstructed.len() >= want_len,
        "two pages cover the omitted byte span"
    );
    assert_eq!(
        &reconstructed[..want_len],
        &raw[offset1 as usize..omitted_end_byte as usize],
        "recall pages concatenate byte-for-byte to the exact omitted span of the recorded blob"
    );
    for text in &t3 {
        assert!(text.chars().count() <= 24_000 + pet_context::DELIVERY_MARKER_CHARS);
    }

    let metrics = serde_json::json!({
        "originalChars": raw_text.chars().count(),
        "originalBytes": raw.len(),
        "beforeReq1ToolChars": 24_058,
        "beforeReq1EstimatedTokens": before_req1_estimated_tokens,
        "req1ToolChars": req1_tool_chars,
        "req1EstimatedTokens": pet_context::message_tokens(&r1.state.messages()),
        "req2EstimatedTokens": pet_context::message_tokens(&r2.state.messages()),
        "req3EstimatedTokens": pet_context::message_tokens(&r3.state.messages()),
        "req1WireBytes": r1.wire_json_bytes(),
        "req2WireBytes": r2.wire_json_bytes(),
        "req3WireBytes": r3.wire_json_bytes(),
        "recallPagesToCoverOmittedSpan": 2,
        "omittedSpanBytes": want_len,
        "recallPage1Bytes": p1_bytes.len(),
        "recallPage2Bytes": p2.output.as_ref().map(Vec::len).unwrap_or(0),
        "recallPage1ToolCharsDelivered": t2[1].chars().count(),
        "recallPage1StoreBlobReads": reads1.blob_reads - reads0.blob_reads,
        "recallPage1StoreEventRows": reads1.event_rows - reads0.event_rows,
        "recallPage1StoreCoordinateQueries": reads1.coordinate_queries - reads0.coordinate_queries,
        "recallPage2StoreBlobReads": reads2.blob_reads - reads1b.blob_reads,
        "recallPage2StoreEventRows": reads2.event_rows - reads1b.event_rows,
        "recallPage2StoreCoordinateQueries": reads2.coordinate_queries - reads1b.coordinate_queries,
    });
    if let Ok(dir) = std::env::var("PET_TASKB_EVIDENCE_DIR") {
        std::fs::write(
            PathBuf::from(dir).join("metrics.json"),
            serde_json::to_vec_pretty(&metrics).unwrap(),
        )
        .unwrap();
    }
    println!("TASKB_METRICS {metrics}");
}

fn elided_range_of(text: &str) -> (usize, usize) {
    let at = text.find("..=").expect("marker names elided range");
    let start = text[..at]
        .char_indices()
        .rev()
        .find(|(_, ch)| !ch.is_ascii_digit())
        .map(|(i, ch)| i + ch.len_utf8())
        .unwrap_or(0);
    let first: usize = text[start..at].parse().unwrap();
    let last: usize = text[at + 3..]
        .chars()
        .take_while(char::is_ascii_digit)
        .collect::<String>()
        .parse()
        .unwrap();
    (first, last)
}

fn byte_before_char(text: &str, char_index: usize) -> u64 {
    text.char_indices()
        .nth(char_index)
        .map(|(i, _)| i as u64)
        .unwrap_or(text.len() as u64)
}

fn byte_after_char(text: &str, one_based_char: usize) -> u64 {
    text.char_indices()
        .nth(one_based_char)
        .map(|(i, _)| i as u64)
        .unwrap_or(text.len() as u64)
}

#[tokio::test]
async fn recall_output_page_summary_carries_a_real_digest_not_an_ellipsis() {
    let root = temp_root("summary");
    let store = Store::open(StoreOptions::new(
        root.0.join("store"),
        PROFILE,
        INSTANCE,
        1,
    ))
    .expect("open store");
    let body = "中文输出，用来测试字节边界与续读参数。".repeat(900);
    let blob = store.put_blob(body.as_bytes()).expect("blob");
    let id = identity(TURN, "operation:seed");
    append_and_publish(
        &store,
        vec![NewEvent::new(
            "event:result-big",
            Category::ToolResult,
            &id,
            serde_json::json!({
                "operationId": "operation:seed",
                "outcome": "succeeded",
                "pairState": "paired",
                "outputRef": serde_json::to_value(&blob).unwrap(),
                "outputDigest": blob.digest,
                "summary": "seed",
                "truncated": false,
            }),
        )],
    );
    let tool = Recall::new(StoreRecall::new(store.clone()).into_source());
    let ctx = tool_context(TURN, "operation:r", &root.0);
    let execution = call_recall(
        &tool,
        &ctx,
        serde_json::json!({"digest": blob.digest}),
        CancelToken::new(),
    )
    .await;
    assert_eq!(execution.outcome, Outcome::Succeeded);
    assert!(execution.truncated);
    assert!(
        !execution.summary.contains('…'),
        "summary must not print a placeholder digest: {}",
        execution.summary
    );
    assert!(
        execution.summary.contains(&blob.digest),
        "summary names the real digest: {}",
        execution.summary
    );
    let details = execution.details.unwrap();
    let next_offset = details["nextOffset"].as_u64().expect("next offset");
    let parsed = recall_json_after(&execution.summary, "continue with recall ");
    assert_eq!(parsed["digest"], serde_json::json!(blob.digest));
    assert_eq!(parsed["offset"], serde_json::json!(next_offset));

    let mid_char = call_recall(
        &tool,
        &ctx,
        serde_json::json!({"digest": blob.digest, "offset": 1}),
        CancelToken::new(),
    )
    .await;
    assert_ne!(
        mid_char.outcome,
        Outcome::Succeeded,
        "mid-UTF-8-character byte offset is refused"
    );
    let resumed = call_recall(&tool, &ctx, parsed, CancelToken::new()).await;
    assert_eq!(
        resumed.outcome,
        Outcome::Succeeded,
        "the stated nextOffset still reads on"
    );
    assert_eq!(
        resumed.output.as_deref().unwrap(),
        &body.as_bytes()[next_offset as usize..(next_offset as usize + 6_000).min(body.len())]
    );
}

struct CountingSource {
    inner: StoreRecall,
    calls: Arc<AtomicUsize>,
}

impl RecallSource for CountingSource {
    fn recall(
        &self,
        scope: &RecallScope,
        query: &RecallQuery,
    ) -> Result<RecallAnswer, RecallFault> {
        self.calls.fetch_add(1, Ordering::SeqCst);
        self.inner.recall(scope, query)
    }
}

#[tokio::test]
async fn cancelled_and_unreferenced_digest_reads_do_not_leak_bytes() {
    let root = temp_root("cancel");
    let store = Store::open(StoreOptions::new(
        root.0.join("store"),
        PROFILE,
        INSTANCE,
        1,
    ))
    .expect("open store");
    let secret = b"UNREFERENCED-SECRET-OUTPUT";
    let blob = store.put_blob(secret).expect("blob");
    let calls = Arc::new(AtomicUsize::new(0));
    let tool = Recall::new(Arc::new(CountingSource {
        inner: StoreRecall::new(store.clone()),
        calls: Arc::clone(&calls),
    }));
    let ctx = tool_context(TURN, "operation:cancelled", &root.0);
    let cancel = CancelToken::new();
    cancel.cancel("test stop", "2026-03-05T08:00:00.000Z");
    let cancelled = call_recall(
        &tool,
        &ctx,
        serde_json::json!({"digest": blob.digest}),
        cancel,
    )
    .await;
    assert_eq!(cancelled.error_class, Some(ErrorClass::Cancelled));
    assert_eq!(
        calls.load(Ordering::SeqCst),
        0,
        "cancelled before start does no store read"
    );

    let fresh = call_recall(
        &tool,
        &ctx,
        serde_json::json!({"digest": blob.digest}),
        CancelToken::new(),
    )
    .await;
    assert_ne!(fresh.outcome, Outcome::Succeeded);
    let out = fresh.output.unwrap_or_default();
    assert!(!String::from_utf8_lossy(&out).contains("UNREFERENCED-SECRET-OUTPUT"));
}

struct OverlapSource {
    inner: StoreRecall,
    barrier: Arc<Barrier>,
    overlap_count: Arc<AtomicUsize>,
}

impl RecallSource for OverlapSource {
    fn recall(
        &self,
        scope: &RecallScope,
        query: &RecallQuery,
    ) -> Result<RecallAnswer, RecallFault> {
        if matches!(query, RecallQuery::Output { .. }) {
            self.barrier.wait();
            self.overlap_count.fetch_add(1, Ordering::SeqCst);
        }
        self.inner.recall(scope, query)
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn concurrent_recall_pages_on_real_store_really_overlap_and_stay_isolated() {
    let root = temp_root("overlap");
    let store = Store::open(StoreOptions::new(
        root.0.join("store"),
        PROFILE,
        INSTANCE,
        1,
    ))
    .expect("open store");
    let raw: Vec<u8> = (0..30_000).map(|i| b'a' + (i % 26) as u8).collect();
    let blob = store.put_blob(&raw).expect("blob");
    let id = identity(TURN, "operation:overlap-seed");
    append_and_publish(
        &store,
        vec![NewEvent::new(
            "event:result-overlap",
            Category::ToolResult,
            &id,
            serde_json::json!({
                "operationId": "operation:overlap-seed",
                "outcome": "succeeded",
                "pairState": "paired",
                "outputRef": serde_json::to_value(&blob).unwrap(),
                "outputDigest": blob.digest,
                "summary": "seed",
            }),
        )],
    );
    let tool = Arc::new(Recall::new(Arc::new(OverlapSource {
        inner: StoreRecall::new(store.clone()),
        barrier: Arc::new(Barrier::new(2)),
        overlap_count: Arc::new(AtomicUsize::new(0)),
    })));
    let ctx_a = tool_context(TURN, "operation:oa", &root.0);
    let ctx_b = tool_context(TURN, "operation:ob", &root.0);
    let digest = blob.digest.clone();

    let both = tokio::time::timeout(Duration::from_secs(20), async {
        tokio::join!(
            tokio::spawn({
                let tool = Arc::clone(&tool);
                let digest = digest.clone();
                async move {
                    call_recall(
                        &tool,
                        &ctx_a,
                        serde_json::json!({"digest": digest, "offset": 0, "maxBytes": 4096}),
                        CancelToken::new(),
                    )
                    .await
                }
            }),
            tokio::spawn({
                let tool = Arc::clone(&tool);
                async move {
                    call_recall(
                        &tool,
                        &ctx_b,
                        serde_json::json!({"digest": digest, "offset": 4096, "maxBytes": 4096}),
                        CancelToken::new(),
                    )
                    .await
                }
            }),
        )
    })
    .await
    .expect("both concurrent recall calls enter the source together (no deadlock)");
    let a = both.0.expect("join a");
    let b = both.1.expect("join b");
    assert_eq!(a.output.as_deref().unwrap(), &raw[..4096]);
    assert_eq!(b.output.as_deref().unwrap(), &raw[4096..8192]);
}
