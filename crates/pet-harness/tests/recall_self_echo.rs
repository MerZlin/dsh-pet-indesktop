//! Default `recall` listings/search read model-visible history before the caller's request:
//! no caller-operation rows, no engine plumbing, no empty model messages, no recall self-echo.
//! Explicit handles (`id`, `sequence`, `digest`+`offset`) and `search tool=recall` stay auditable.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

use serde_json::{json, Value};

use pet_harness::recall_source::StoreRecall;
use pet_kernel::event::{Category, Outcome};
use pet_kernel::ports::{Tool, ToolContext};
use pet_kernel::{CancelToken, Identity};
use pet_store::{NewEvent, Store, StoreOptions};
use pet_tools::Recall;

const PROFILE: &str = "profile:recall-echo";
const INSTANCE: &str = "instance:recall-echo";
const BACKEND: &str = "backend:local-harness";
const SESSION: &str = "session:recall-echo";
const MAIN: &str = "branch:main";
const TURN: &str = "turn:main";

static NEXT_TEMP: AtomicU64 = AtomicU64::new(0);

struct TempDir(PathBuf);

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn temp_root(label: &str) -> TempDir {
    let nonce = NEXT_TEMP.fetch_add(1, Ordering::Relaxed);
    let root = std::env::temp_dir().join(format!(
        "pet-recall-echo-{label}-{}-{}-{nonce}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("temp root");
    TempDir(root)
}

fn identity() -> Identity {
    Identity::new(PROFILE, INSTANCE, 1, BACKEND, SESSION, MAIN).with_turn(TURN)
}

fn open_store(root: &Path) -> Store {
    Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).expect("store opens")
}

fn context(operation: &str) -> ToolContext {
    ToolContext {
        identity: identity().with_operation(operation),
        workspace_root: std::env::temp_dir(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    }
}

fn recall_tool(store: &Store) -> Recall {
    Recall::new(StoreRecall::new(store.clone()).into_source())
}

async fn call(
    tool: &Recall,
    ctx: &ToolContext,
    arguments: Value,
) -> pet_kernel::ports::ToolExecution {
    let prepared = tool.prepare(&arguments, ctx).expect("prepare recall");
    tool.execute(&prepared, ctx.clone(), CancelToken::new())
        .await
}

fn append_published(store: &Store, events: Vec<NewEvent>) -> Vec<pet_kernel::event::EventEnvelope> {
    let written = store.append_events(events).expect("append events");
    let last = written.last().expect("non-empty batch").sequence;
    store
        .publish_through(SESSION, MAIN, last)
        .expect("publish events");
    written
}

fn append_one(store: &Store, event: NewEvent) -> pet_kernel::event::EventEnvelope {
    append_published(store, vec![event])
        .pop()
        .expect("one event")
}

fn model_event(id: &str, text: &str) -> NewEvent {
    NewEvent::new(
        id,
        Category::ModelMessage,
        &identity(),
        json!({
            "requestId": "request:recall-echo",
            "providerId": "provider:recall-echo",
            "modelId": "model:recall-echo",
            "blocks": [{"kind": "text", "text": text}],
        }),
    )
}

fn empty_model_event(id: &str) -> NewEvent {
    NewEvent::new(
        id,
        Category::ModelMessage,
        &identity(),
        json!({
            "requestId": "request:recall-echo",
            "providerId": "provider:recall-echo",
            "modelId": "model:recall-echo",
            "finishReason": "tool_use",
            "blocks": [{"kind": "text", "text": ""}],
        }),
    )
}

fn user_event(store: &Store, id: &str, text: &str) -> NewEvent {
    let blob = store.put_blob(text.as_bytes()).expect("user blob");
    NewEvent::new(
        id,
        Category::UserIntent,
        &identity(),
        json!({
            "submissionId": format!("submission:{id}"),
            "acceptanceReceiptRef": format!("receipt:{id}"),
            "intentKind": "user_message",
            "sourceKind": "ui",
            "payloadDigest": pet_kernel::canonical::payload_digest(&json!({"text": text}))
                .expect("digest"),
            "canonicalizationVersion": "g1-cjson-v1",
            "contentRef": {
                "blobId": format!("blob:{}", blob.digest),
                "digest": blob.digest,
                "totalBytes": blob.total_bytes,
                "preview": text,
                "durability": "fsynced",
                "reachable": true,
            },
        }),
    )
}

fn tool_call_event(id: &str, operation: &str, tool: &str) -> NewEvent {
    NewEvent::new(
        id,
        Category::ToolCall,
        &identity().with_operation(operation),
        json!({
            "operationId": operation,
            "toolName": tool,
            "toolImplementationVersion": "1",
            "argumentsDigest": pet_kernel::canonical::sha256_digest(b"{}"),
            "effectClass": "read",
            "target": {"targetKind": "file", "normalizedTarget": "notes.md"},
        }),
    )
}

fn tool_result_event(
    store: &Store,
    id: &str,
    operation: &str,
    summary: &str,
    output: Option<&[u8]>,
) -> NewEvent {
    let mut payload = json!({
        "operationId": operation,
        "outcome": "succeeded",
        "pairState": "paired",
        "summary": summary,
    });
    if let Some(bytes) = output {
        let blob = store.put_blob(bytes).expect("output blob");
        payload["outputDigest"] = json!(blob.digest);
        payload["outputRef"] = serde_json::to_value(&blob).expect("blobref");
    }
    NewEvent::new(
        id,
        Category::ToolResult,
        &identity().with_operation(operation),
        payload,
    )
}

fn transition_event(id: &str, operation: &str, from: &str, to: &str) -> NewEvent {
    NewEvent::new(
        id,
        Category::OperationTransition,
        &identity().with_operation(operation),
        json!({"operationId": operation, "fromState": from, "toState": to}),
    )
}

fn permission_event(id: &str, operation: &str) -> NewEvent {
    NewEvent::new(
        id,
        Category::PermissionDecision,
        &identity().with_operation(operation),
        json!({
            "requestId": format!("request:perm-{operation}"),
            "operationId": operation,
            "decision": "allow",
            "decisionReason": "config_allow",
            "ruleSource": "mode_yolo",
            "permissionRevision": 1,
            "hardGuard": {"evaluated": true, "verdict": "allow", "ruleIds": []},
            "targetBinding": {
                "normalizedTarget": "recall:session:recall-echo/branch:main",
                "toolImplementationVersion": "1",
                "operationId": operation,
            },
        }),
    )
}

fn context_projection_event(id: &str) -> NewEvent {
    NewEvent::new(
        id,
        Category::ContextProjection,
        &identity(),
        json!({
            "epochId": "epoch:recall-echo",
            "projection": {"epochId": "epoch:recall-echo", "projectionId": "projection:recall-echo"},
            "baselineSource": "process",
            "driftGeneration": 0,
        }),
    )
}

/// The rows the engine writes and publishes before a tool executes (tool_call.rs:2476-2513,
/// 3106-3150): the request, the call, intent/permission/authorized/started.
fn publish_pre_execute_cycle(store: &Store, tag: &str, operation: &str) -> Vec<String> {
    let written = append_published(
        store,
        vec![
            empty_model_event(&format!("event:{tag}-request")),
            tool_call_event(&format!("event:{tag}-call"), operation, "recall"),
            transition_event(&format!("event:{tag}-intent"), operation, "none", "intent"),
            permission_event(&format!("event:{tag}-permission"), operation),
            transition_event(
                &format!("event:{tag}-authorized"),
                operation,
                "intent",
                "authorized",
            ),
            transition_event(
                &format!("event:{tag}-started"),
                operation,
                "authorized",
                "started",
            ),
        ],
    );
    written.into_iter().map(|event| event.event_id).collect()
}

/// The rows written after the tool returns: result, observed/committed transitions,
/// context projection, and the empty tool_use model message of the next round.
fn publish_post_execute_cycle(store: &Store, tag: &str, operation: &str) -> Vec<String> {
    let written = append_published(
        store,
        vec![
            tool_result_event(
                store,
                &format!("event:{tag}-result"),
                operation,
                "a tool result: succeeded",
                None,
            ),
            transition_event(
                &format!("event:{tag}-observed"),
                operation,
                "started",
                "observed",
            ),
            transition_event(
                &format!("event:{tag}-committed"),
                operation,
                "observed",
                "committed",
            ),
            context_projection_event(&format!("event:{tag}-projection")),
            empty_model_event(&format!("event:{tag}-next-request")),
        ],
    );
    written.into_iter().map(|event| event.event_id).collect()
}

fn record_values(execution: &pet_kernel::ports::ToolExecution) -> Vec<Value> {
    execution
        .details
        .as_ref()
        .and_then(|details| details["records"].as_array())
        .cloned()
        .unwrap_or_default()
}

fn record_sequences(execution: &pet_kernel::ports::ToolExecution) -> Vec<u64> {
    record_values(execution)
        .iter()
        .map(|record| record["sequence"].as_u64().expect("sequence"))
        .collect()
}

fn record_ids(execution: &pet_kernel::ports::ToolExecution) -> Vec<String> {
    record_values(execution)
        .iter()
        .map(|record| record["eventId"].as_str().expect("eventId").to_string())
        .collect()
}

fn next_cursor(execution: &pet_kernel::ports::ToolExecution) -> Option<String> {
    execution
        .details
        .as_ref()
        .and_then(|details| details["nextCursor"].as_str())
        .map(str::to_string)
}

fn body(execution: &pet_kernel::ports::ToolExecution) -> String {
    String::from_utf8_lossy(execution.output.as_deref().unwrap_or_default()).into_owned()
}

fn assert_end_semantics(execution: &pet_kernel::ports::ToolExecution) {
    assert_eq!(next_cursor(execution), None, "{}", execution.summary);
    let details = execution.details.as_ref().expect("details");
    assert_eq!(
        details["endOfHistory"],
        json!(true),
        "an empty/boundary page states the end of history: {details}"
    );
    let summary = execution.summary.to_lowercase();
    let body = body(execution).to_lowercase();
    assert!(
        summary.contains("end of") || summary.contains("no model-visible"),
        "summary must state the end: {}",
        execution.summary
    );
    assert!(
        body.contains("end of") || body.contains("no model-visible"),
        "body must state the end: {body}"
    );
}

/// The listing of one call excludes its own operation, engine plumbing, empty model
/// messages and recall self-echo, and says the history as of this request has ended.
#[tokio::test]
async fn listing_excludes_caller_operation_plumbing_and_empty_messages() {
    let root = temp_root("own-operation");
    let store = open_store(&root.0);

    let user = append_one(&store, user_event(&store, "event:user", "original goal"));
    let answer = append_one(&store, model_event("event:answer", "read the notes"));
    let read_call = append_one(
        &store,
        tool_call_event("event:call-read", "operation:read", "fs.read"),
    );
    let read_result = append_one(
        &store,
        tool_result_event(
            &store,
            "event:result-read",
            "operation:read",
            "read notes.md",
            None,
        ),
    );

    let own_ids = publish_pre_execute_cycle(&store, "own", "operation:recall-own");
    let tool = recall_tool(&store);
    let ctx = context("operation:recall-own");
    let page = call(&tool, &ctx, json!({"fromSequence": 1, "limit": 20})).await;
    assert_eq!(page.outcome, Outcome::Succeeded, "{}", page.summary);

    assert_eq!(
        record_sequences(&page),
        vec![
            user.sequence,
            answer.sequence,
            read_call.sequence,
            read_result.sequence
        ],
        "default listing is the model-visible history before this request: {}",
        page.summary
    );
    for record in record_values(&page) {
        let category = record["category"].as_str().expect("category");
        assert!(
            matches!(
                category,
                "user_intent" | "model_message" | "tool_call" | "tool_result"
            ),
            "engine plumbing leaked into the listing: {record}"
        );
        assert_ne!(
            record["eventId"].as_str().unwrap_or_default(),
            "",
            "record has an id"
        );
        assert!(
            !own_ids.contains(&record["eventId"].as_str().unwrap_or_default().to_string()),
            "the caller's own operation leaked: {record}"
        );
        if category == "model_message" {
            assert!(
                record["text"].as_str().is_some_and(|text| !text.is_empty()),
                "empty model_message leaked: {record}"
            );
        }
        assert_ne!(
            record["toolName"],
            json!("recall"),
            "recall self-echo leaked into the default listing: {record}"
        );
    }
    assert_end_semantics(&page);
}

/// Filtering happens before the page is filled: a limit of 2 reaches the second legitimate
/// record across any amount of plumbing rather than stopping at the intervening rows.
#[tokio::test]
async fn limit_is_counted_after_filtering_without_skipping_content() {
    let root = temp_root("filter-limit");
    let store = open_store(&root.0);

    let user = append_one(&store, user_event(&store, "event:user", "goal"));
    for index in 0..6 {
        append_one(
            &store,
            transition_event(
                &format!("event:gap-a-{index}"),
                "operation:gap-a",
                "none",
                "intent",
            ),
        );
    }
    let first = append_one(&store, model_event("event:first", "first content"));
    for index in 0..5 {
        append_one(
            &store,
            permission_event(&format!("event:gap-b-{index}"), "operation:gap-b"),
        );
    }
    let second = append_one(&store, model_event("event:second", "second content"));

    let tool = recall_tool(&store);
    // Synthetic operation: no matching tool_call row, so the source keeps its live-end fallback.
    let ctx = context("operation:recall-synthetic");
    let page = call(&tool, &ctx, json!({"fromSequence": 1, "limit": 2})).await;
    assert_eq!(page.outcome, Outcome::Succeeded, "{}", page.summary);
    assert_eq!(
        record_sequences(&page),
        vec![user.sequence, first.sequence],
        "the page must be filled with qualifying records, not raw rows: {}",
        page.summary
    );
    let cursor = next_cursor(&page).expect("second qualifying record exists beyond the page");
    assert_eq!(
        cursor,
        format!("seq:{}..{}:s", first.sequence + 1, second.sequence)
    );

    let next = call(&tool, &ctx, json!({"cursor": cursor, "limit": 2})).await;
    assert_eq!(next.outcome, Outcome::Succeeded, "{}", next.summary);
    assert_eq!(record_sequences(&next), vec![second.sequence]);
    assert_end_semantics(&next);
}

/// A fresh `fromSequence` each round must not re-anchor onto a live tail that includes the
/// caller's own published rows. Driving the real engine write order round after round produces
/// empty, terminal pages while the original content stays readable.
#[tokio::test]
async fn fresh_from_sequence_never_reanchors_onto_own_output() {
    let root = temp_root("fresh-anchor");
    let store = open_store(&root.0);

    let user = append_one(&store, user_event(&store, "event:user", "original goal"));
    let answer = append_one(&store, model_event("event:answer", "the original evidence"));
    let mut last = answer.sequence;

    let tool = recall_tool(&store);
    for round in 0..6 {
        let tag = format!("loop-{round}");
        let operation = format!("operation:recall-loop-{round}");
        let own_ids = publish_pre_execute_cycle(&store, &tag, &operation);
        let ctx = context(&operation);
        let page = call(&tool, &ctx, json!({"fromSequence": last + 1, "limit": 20})).await;
        assert_eq!(page.outcome, Outcome::Succeeded, "{}", page.summary);
        assert!(
            record_values(&page).is_empty(),
            "round {round}: a fresh fromSequence must not read its own rows; got {:?}",
            record_ids(&page)
        );
        for id in &own_ids {
            assert!(
                !record_ids(&page).contains(id),
                "own row {id} leaked in round {round}"
            );
        }
        assert_end_semantics(&page);

        let post_ids = publish_post_execute_cycle(&store, &tag, &operation);
        last = store.high_watermark(SESSION, MAIN).expect("high watermark");
        assert!(!post_ids.is_empty());
    }

    // The whole history before the request is still reachable through the same caller context.
    let final_ctx = context("operation:recall-loop-5");
    let listed = call(&tool, &final_ctx, json!({"fromSequence": 1, "limit": 20})).await;
    assert_eq!(listed.outcome, Outcome::Succeeded, "{}", listed.summary);
    assert_eq!(
        record_sequences(&listed),
        vec![user.sequence, answer.sequence],
        "real history stays readable: {}",
        listed.summary
    );
    assert_end_semantics(&listed);
}

/// Default search excludes recall self-echo; `search tool=recall` and explicit
/// `sequence`/`id`/`digest` handles remain the audit paths.
#[tokio::test]
async fn explicit_handles_and_recall_audit_search_stay_available() {
    let root = temp_root("audit-paths");
    let store = open_store(&root.0);

    append_one(&store, user_event(&store, "event:user", "goal"));
    append_one(&store, model_event("event:m1", "alpha evidence"));
    let old_call = append_one(
        &store,
        tool_call_event("event:old-recall-call", "operation:old-recall", "recall"),
    );
    let old_result = append_one(
        &store,
        tool_result_event(
            &store,
            "event:old-recall-result",
            "operation:old-recall",
            "a tool result: succeeded",
            Some(b"recall audit needle body"),
        ),
    );
    append_one(&store, model_event("event:m2", "beta evidence"));
    publish_pre_execute_cycle(&store, "current", "operation:current-recall");

    let tool = recall_tool(&store);
    let ctx = context("operation:current-recall");

    // Default listing excludes the historical recall call/result (self-echo).
    let listed = call(&tool, &ctx, json!({"fromSequence": 1, "limit": 20})).await;
    assert_eq!(listed.outcome, Outcome::Succeeded, "{}", listed.summary);
    let listed_ids = record_ids(&listed);
    assert!(!listed_ids.contains(&old_call.event_id));
    assert!(!listed_ids.contains(&old_result.event_id));
    assert_eq!(
        record_sequences(&listed).len(),
        3,
        "user + two model messages: {listed_ids:?}"
    );
    assert_end_semantics(&listed);

    // Explicit handles still open the historical recall records.
    let by_sequence = call(&tool, &ctx, json!({"sequence": old_call.sequence})).await;
    assert_eq!(
        by_sequence.outcome,
        Outcome::Succeeded,
        "{}",
        by_sequence.summary
    );
    let found = record_values(&by_sequence);
    assert_eq!(found.len(), 1);
    assert_eq!(found[0]["eventId"], json!(old_call.event_id));
    assert_eq!(found[0]["category"], json!("tool_call"));
    assert_eq!(found[0]["toolName"], json!("recall"));

    let by_id = call(&tool, &ctx, json!({"id": old_result.event_id})).await;
    assert_eq!(by_id.outcome, Outcome::Succeeded, "{}", by_id.summary);
    let found = record_values(&by_id);
    assert_eq!(found.len(), 1);
    assert_eq!(found[0]["eventId"], json!(old_result.event_id));
    assert_eq!(found[0]["category"], json!("tool_result"));
    assert_eq!(found[0]["toolName"], json!("recall"));

    // Digest + offset reads the recorded output of that result.
    let digest = found[0]["outputDigest"]
        .as_str()
        .expect("digest")
        .to_string();
    let output = call(
        &tool,
        &ctx,
        json!({"digest": digest, "offset": 0, "maxBytes": 64}),
    )
    .await;
    assert_eq!(output.outcome, Outcome::Succeeded, "{}", output.summary);
    assert_eq!(body(&output), "recall audit needle body");

    // Search with tool=recall is the audit path and finds the call and the output hit.
    let audit_call = call(
        &tool,
        &ctx,
        json!({"about": "called recall", "tool": "recall", "limit": 10}),
    )
    .await;
    assert_eq!(
        audit_call.outcome,
        Outcome::Succeeded,
        "{}",
        audit_call.summary
    );
    let hit_sequences: Vec<u64> = audit_call
        .details
        .as_ref()
        .and_then(|details| details["hits"].as_array())
        .map(|hits| {
            hits.iter()
                .map(|hit| hit["sequence"].as_u64().expect("sequence"))
                .collect()
        })
        .unwrap_or_default();
    assert!(
        hit_sequences.contains(&old_call.sequence),
        "tool=recall search must find the historical recall call: {hit_sequences:?}"
    );

    let audit_output = call(
        &tool,
        &ctx,
        json!({"about": "audit", "tool": "recall", "limit": 10}),
    )
    .await;
    assert_eq!(
        audit_output.outcome,
        Outcome::Succeeded,
        "{}",
        audit_output.summary
    );
    let hit_sequences: Vec<u64> = audit_output
        .details
        .as_ref()
        .and_then(|details| details["hits"].as_array())
        .map(|hits| {
            hits.iter()
                .map(|hit| hit["sequence"].as_u64().expect("sequence"))
                .collect()
        })
        .unwrap_or_default();
    assert!(
        hit_sequences.contains(&old_result.sequence),
        "tool=recall search must find the historical recall result output: {hit_sequences:?}"
    );

    // Default search does not return the recall self-echo.
    let default_search = call(&tool, &ctx, json!({"about": "audit", "limit": 10})).await;
    assert_eq!(
        default_search.outcome,
        Outcome::Succeeded,
        "{}",
        default_search.summary
    );
    let default_hits = default_search
        .details
        .as_ref()
        .and_then(|details| details["hits"].as_array())
        .map(Vec::len)
        .unwrap_or(0);
    assert_eq!(
        default_hits, 0,
        "default search must not hit the recall result: {}",
        default_search.summary
    );
}

#[tokio::test]
async fn default_history_matches_prompt_pairing_and_audits_synthetic_recall_refusals() {
    let root = temp_root("prompt-pairing");
    let store = open_store(&root.0);
    let first = append_one(&store, model_event("event:first", "before tools"));
    let good_call = append_one(
        &store,
        tool_call_event("event:good-call", "operation:good", "fs.read"),
    );
    let good_result = append_one(
        &store,
        tool_result_event(
            &store,
            "event:good-result",
            "operation:good",
            "a real answer",
            None,
        ),
    );

    for (tag, outcome, pair_state, extra) in [
        ("audit", "succeeded", "audit_only", json!({})),
        (
            "late",
            "succeeded",
            "audit_only",
            json!({"lateNotice": true}),
        ),
        ("unknown", "outcome_unknown", "audit_only", json!({})),
    ] {
        let operation = format!("operation:{tag}");
        append_one(
            &store,
            tool_call_event(&format!("event:{tag}-call"), &operation, "fs.read"),
        );
        let mut payload = json!({
            "operationId": operation,
            "outcome": outcome,
            "pairState": pair_state,
            "summary": format!("{tag} must not reach the model"),
        });
        payload
            .as_object_mut()
            .expect("payload")
            .extend(extra.as_object().expect("extra").clone());
        append_one(
            &store,
            NewEvent::new(
                format!("event:{tag}-result"),
                Category::ToolResult,
                &identity().with_operation(&operation),
                payload,
            ),
        );
    }
    append_one(
        &store,
        tool_call_event("event:dangling-call", "operation:dangling", "fs.read"),
    );
    let synthetic_output = store
        .put_blob(b"recall refusal audit needle")
        .expect("output");
    let synthetic_ref = serde_json::to_value(&synthetic_output).expect("blobref");
    let synthetic = append_one(
        &store,
        NewEvent::new(
            "event:synthetic-recall-refusal",
            Category::ToolResult,
            &identity().with_operation("operation:synthetic-recall"),
            json!({
                "operationId": "operation:synthetic-recall",
                "toolName": "recall",
                "outcome": "not_started",
                "pairState": "unpaired_synthetic",
                "errorClass": "invalid_input",
                "summary": "refused before dispatch",
                "outputRef": synthetic_ref,
                "outputDigest": synthetic_output.digest,
            }),
        ),
    );
    let last = append_one(&store, model_event("event:last", "after tools"));
    publish_pre_execute_cycle(&store, "current-pairing", "operation:current-pairing");

    let tool = recall_tool(&store);
    let ctx = context("operation:current-pairing");
    let listed = call(&tool, &ctx, json!({"fromSequence": 1, "limit": 20})).await;
    assert_eq!(listed.outcome, Outcome::Succeeded, "{}", listed.summary);
    assert_eq!(
        record_ids(&listed),
        vec![
            first.event_id.clone(),
            good_call.event_id.clone(),
            good_result.event_id.clone(),
            last.event_id.clone(),
        ],
        "the default view must contain exactly what prompt projection can replay: {}",
        listed.summary,
    );

    let first_page = call(&tool, &ctx, json!({"fromSequence": 1, "limit": 2})).await;
    assert_eq!(
        record_ids(&first_page),
        vec![first.event_id, good_call.event_id],
        "{}",
        first_page.summary,
    );
    let cursor = next_cursor(&first_page).expect("the paired result has a later page");
    let second_page = call(&tool, &ctx, json!({"cursor": cursor, "limit": 2})).await;
    assert_eq!(
        record_ids(&second_page),
        vec![good_result.event_id, last.event_id],
        "a page boundary may split the pair without inventing a dangling call: {}",
        second_page.summary,
    );

    let by_id = call(&tool, &ctx, json!({"id": synthetic.event_id})).await;
    assert_eq!(by_id.outcome, Outcome::Succeeded, "{}", by_id.summary);
    assert_eq!(record_values(&by_id)[0]["toolName"], json!("recall"));
    let audit = call(
        &tool,
        &ctx,
        json!({"about": "refusal audit needle", "tool": "recall"}),
    )
    .await;
    assert_eq!(audit.outcome, Outcome::Succeeded, "{}", audit.summary);
    assert!(
        audit.details.as_ref().is_some_and(|details| {
            details["hits"]
                .as_array()
                .is_some_and(|hits| hits.iter().any(|hit| hit["eventId"] == synthetic.event_id))
        }),
        "tool=recall must audit its real synthetic refusal: {}",
        audit.summary,
    );
}

fn hit_sequences(execution: &pet_kernel::ports::ToolExecution) -> Vec<u64> {
    execution.details.as_ref().expect("details")["hits"]
        .as_array()
        .expect("hits")
        .iter()
        .map(|hit| hit["sequence"].as_u64().expect("sequence"))
        .collect()
}

/// A call inside an explicit `toSequence` range is paired against the snapshot, not cut off
/// by the display bound: its allowed result may sit past `toSequence` and still make the call
/// prompt-visible inside the requested range.
#[tokio::test]
async fn a_call_cut_by_to_sequence_is_paired_against_the_snapshot() {
    let root = temp_root("cut-to-pair");
    let store = open_store(&root.0);
    let events = append_published(
        &store,
        vec![
            model_event("event:p12-m1", "alpha intro"),
            tool_call_event("event:p12-call", "operation:p12-op", "fs.read"),
            tool_result_event(
                &store,
                "event:p12-result",
                "operation:p12-op",
                "a tool result: succeeded",
                None,
            ),
            model_event("event:p12-m2", "beta outro"),
        ],
    );
    let tool = recall_tool(&store);
    let ctx = context("operation:p12-synthetic");

    let cut = call(
        &tool,
        &ctx,
        json!({"fromSequence": 1, "toSequence": 2, "limit": 20}),
    )
    .await;
    assert_eq!(cut.outcome, Outcome::Succeeded, "{}", cut.summary);
    assert_eq!(
        record_sequences(&cut),
        vec![1, 2],
        "the call at #2 is inside toSequence=2 and answered by #3: {}",
        cut.summary
    );
    assert_eq!(
        cut.details.as_ref().unwrap()["endOfHistory"],
        serde_json::json!(false)
    );

    let full_pair = call(
        &tool,
        &ctx,
        json!({"fromSequence": 1, "toSequence": 3, "limit": 20}),
    )
    .await;
    assert_eq!(record_sequences(&full_pair), vec![1, 2, 3]);

    let result_only = call(
        &tool,
        &ctx,
        json!({"fromSequence": 3, "toSequence": 3, "limit": 20}),
    )
    .await;
    assert_eq!(record_sequences(&result_only), vec![3]);

    let found = call(&tool, &ctx, json!({"about": "fs.read", "toSequence": 2})).await;
    assert_eq!(found.outcome, Outcome::Succeeded, "{}", found.summary);
    assert_eq!(
        hit_sequences(&found),
        vec![2],
        "search under toSequence=2 must still pair #2 with #3: {}",
        found.summary
    );
    assert_eq!(
        events.len(),
        4,
        "fixture sequences are 1..=4 for the sequence assertions above"
    );
}

/// Only the first allowed result for an operation in a round enters model history; duplicate
/// allowed results are filtered in listings, in search, and when a page starts on the duplicate.
#[tokio::test]
async fn duplicate_allowed_results_are_filtered_like_the_prompt_projection() {
    let root = temp_root("dup-allowed");
    let store = open_store(&root.0);
    append_published(
        &store,
        vec![
            model_event("event:p21-m1", "dup intro"),
            tool_call_event("event:p21-call", "operation:dup-op", "fs.read"),
            tool_result_event(
                &store,
                "event:p21-r1",
                "operation:dup-op",
                "first answer",
                Some(b"needle shared alpha"),
            ),
            tool_result_event(
                &store,
                "event:p21-r2",
                "operation:dup-op",
                "second answer",
                Some(b"needle duponly beta"),
            ),
            model_event("event:p21-m2", "dup outro"),
        ],
    );
    let tool = recall_tool(&store);
    let ctx = context("operation:p21-synthetic");

    let listed = call(&tool, &ctx, json!({"fromSequence": 1, "limit": 20})).await;
    assert_eq!(listed.outcome, Outcome::Succeeded, "{}", listed.summary);
    assert_eq!(record_sequences(&listed), vec![1, 2, 3, 5]);

    let from_dup = call(&tool, &ctx, json!({"fromSequence": 4, "limit": 20})).await;
    assert_eq!(record_sequences(&from_dup), vec![5]);

    let page1 = call(&tool, &ctx, json!({"fromSequence": 1, "limit": 3})).await;
    assert_eq!(record_sequences(&page1), vec![1, 2, 3]);
    let cursor = next_cursor(&page1).expect("page 2 exists");
    let page2 = call(&tool, &ctx, json!({"cursor": cursor, "limit": 20})).await;
    assert_eq!(
        record_sequences(&page2),
        vec![5],
        "cross-page cursor must not surface #4"
    );

    let first_hit = call(&tool, &ctx, json!({"about": "needle shared"})).await;
    assert_eq!(hit_sequences(&first_hit), vec![3], "{}", first_hit.summary);
    let dup_only = call(&tool, &ctx, json!({"about": "duponly"})).await;
    assert_eq!(
        hit_sequences(&dup_only),
        Vec::<u64>::new(),
        "{}",
        dup_only.summary
    );
}

/// A listing cursor records whether its upper bound came from the caller's `toSequence` or
/// from the first request's snapshot. Continuing on a later request whose anchor grew must
/// keep snapshot semantics (`endOfHistory: true`), and an unmarked legacy cursor whose origin
/// is ambiguous must not invent a `requested range` label.
#[tokio::test]
async fn listing_cursor_origin_survives_anchor_growth_on_a_later_request() {
    let root = temp_root("cursor-origin");
    let store = open_store(&root.0);
    append_published(
        &store,
        (1..=10)
            .map(|n| model_event(&format!("event:p13-m{n}"), "history message"))
            .collect(),
    );
    let tool = recall_tool(&store);
    let op1 = "operation:p13-r1";
    publish_pre_execute_cycle(&store, "p13-r1", op1);
    let ctx1 = context(op1);

    let first = call(&tool, &ctx1, json!({"fromSequence": 1, "limit": 3})).await;
    assert_eq!(record_sequences(&first), vec![1, 2, 3]);
    let snap_cursor = next_cursor(&first).expect("snapshot cursor");

    let ranged = call(
        &tool,
        &ctx1,
        json!({"fromSequence": 1, "toSequence": 5, "limit": 3}),
    )
    .await;
    assert_eq!(record_sequences(&ranged), vec![1, 2, 3]);
    let range_cursor = next_cursor(&ranged).expect("range cursor");

    append_published(
        &store,
        (0..5)
            .map(|n| model_event(&format!("event:p13-later-{n}"), "later history"))
            .collect(),
    );
    let op2 = "operation:p13-r2";
    publish_pre_execute_cycle(&store, "p13-r2", op2);
    let ctx2 = context(op2);

    let snap_next = call(&tool, &ctx2, json!({"cursor": snap_cursor, "limit": 20})).await;
    assert_eq!(
        snap_next.outcome,
        Outcome::Succeeded,
        "{}",
        snap_next.summary
    );
    assert_eq!(record_sequences(&snap_next), (4..=10).collect::<Vec<_>>());
    assert_eq!(next_cursor(&snap_next), None);
    let details = snap_next.details.as_ref().expect("details");
    let text = format!(
        "{}\n{}",
        snap_next.summary,
        String::from_utf8_lossy(snap_next.output.as_deref().unwrap_or_default())
    );
    assert_eq!(
        details["endOfHistory"],
        serde_json::json!(true),
        "plain snapshot continuation at its pinned bound is not a requested range: {text}"
    );
    assert!(!text.contains("requested range"), "{text}");

    let range_next = call(&tool, &ctx2, json!({"cursor": range_cursor, "limit": 20})).await;
    assert_eq!(record_sequences(&range_next), vec![4, 5]);
    let details = range_next.details.as_ref().expect("details");
    assert_eq!(details["endOfHistory"], serde_json::json!(false));
    assert!(
        range_next.summary.contains("requested range"),
        "{}",
        range_next.summary
    );

    let legacy = call(&tool, &ctx2, json!({"cursor": "seq:4..10", "limit": 20})).await;
    assert_eq!(record_sequences(&legacy), (4..=10).collect::<Vec<_>>());
    let details = legacy.details.as_ref().expect("details");
    let legacy_text = format!(
        "{}\n{}",
        legacy.summary,
        String::from_utf8_lossy(legacy.output.as_deref().unwrap_or_default())
    );
    assert!(
        !legacy_text.contains("requested range"),
        "legacy cursor origin is unknown and must not be labelled requested range: {legacy_text}"
    );
    assert_ne!(
        details["endOfHistory"],
        serde_json::json!(false),
        "legacy cursor must not report endOfHistory=false from a guessed range origin: {details}"
    );
    assert_ne!(
        details["endOfHistory"],
        serde_json::json!(true),
        "legacy cursor at #10 cannot prove current history ended while newer history exists: {details}"
    );
}

/// R2: `:s` snapshot cursors must pair continuation calls against the cursor's pinned
/// snapshot bound, not the current request's grown live-end fallback.
#[tokio::test]
async fn a_snapshot_cursor_continuation_does_not_pair_with_post_snapshot_results() {
    let root = temp_root("r2-snapshot-cursor");
    let store = open_store(&root.0);
    append_published(
        &store,
        vec![
            model_event("event:r2s-m1", "m1"),
            model_event("event:r2s-m2", "m2"),
            tool_call_event("event:r2s-call", "operation:r2s-pair", "fs.read"),
            transition_event("event:r2s-spacer", "operation:r2s-pair", "none", "intent"),
        ],
    );
    let tool = recall_tool(&store);
    let ctx = context("operation:r2s-synthetic-caller");

    let first = call(&tool, &ctx, json!({"fromSequence": 1, "limit": 1})).await;
    assert_eq!(record_sequences(&first), vec![1]);
    let cursor = next_cursor(&first).expect("continuation cursor");
    assert!(cursor.ends_with(":s"), "snapshot origin cursor: {cursor}");

    append_published(
        &store,
        vec![tool_result_event(
            &store,
            "event:r2s-late-result",
            "operation:r2s-pair",
            "allowed result after snapshot",
            None,
        )],
    );

    let second = call(&tool, &ctx, json!({"cursor": cursor, "limit": 20})).await;
    assert_eq!(second.outcome, Outcome::Succeeded, "{}", second.summary);
    assert_eq!(
        record_sequences(&second),
        vec![2],
        "the appended result is after the pinned snapshot and must not flip #3 visible"
    );
}

/// R2: `:r` cursors persist the first snapshot bound separately from `toSequence` and use it
/// for pairing (neither the display `to` nor a later request's grown bound).
#[tokio::test]
async fn a_range_capped_cursor_continuation_pairs_with_its_persisted_snapshot_bound() {
    let root = temp_root("r2-range-cursor");
    let store = open_store(&root.0);
    append_published(
        &store,
        vec![
            model_event("event:r2r-m1", "m1"),
            model_event("event:r2r-m2", "m2"),
            tool_call_event("event:r2r-call", "operation:r2r-pair", "fs.read"),
            transition_event("event:r2r-spacer", "operation:r2r-pair", "none", "intent"),
        ],
    );
    let tool = recall_tool(&store);
    let ctx = context("operation:r2r-synthetic-caller");

    let first = call(
        &tool,
        &ctx,
        json!({"fromSequence": 1, "toSequence": 3, "limit": 1}),
    )
    .await;
    assert_eq!(record_sequences(&first), vec![1]);
    let cursor = next_cursor(&first).expect("continuation cursor");
    assert!(
        cursor.ends_with(":r:4"),
        ":r cursor must persist the first snapshot bound 4: {cursor}"
    );

    append_published(
        &store,
        vec![tool_result_event(
            &store,
            "event:r2r-after-result",
            "operation:r2r-pair",
            "allowed result after snapshot",
            None,
        )],
    );

    let second = call(&tool, &ctx, json!({"cursor": cursor, "limit": 20})).await;
    assert_eq!(second.outcome, Outcome::Succeeded, "{}", second.summary);
    assert_eq!(
        record_sequences(&second),
        vec![2],
        "persisted snapshot bound 4 (not current bound 5) governs pairing: {}",
        second.summary
    );

    // Positive control: an answer that already sat inside the snapshot (seq 4) but beyond the
    // caller's display toSequence=2 still pairs the call on its continuation page.
    let root2 = temp_root("r2-range-positive");
    let store2 = open_store(&root2.0);
    append_published(
        &store2,
        vec![
            model_event("event:r2p-m1", "m1"),
            tool_call_event("event:r2p-call", "operation:r2p-pair", "fs.read"),
            transition_event("event:r2p-spacer", "operation:r2p-pair", "none", "intent"),
            tool_result_event(
                &store2,
                "event:r2p-result",
                "operation:r2p-pair",
                "answer within snapshot",
                None,
            ),
        ],
    );
    let tool2 = recall_tool(&store2);
    let ctx2 = context("operation:r2p-synthetic-caller");
    let first2 = call(
        &tool2,
        &ctx2,
        json!({"fromSequence": 1, "toSequence": 2, "limit": 1}),
    )
    .await;
    assert_eq!(record_sequences(&first2), vec![1]);
    let cursor2 = next_cursor(&first2).expect("positive continuation cursor");
    let second2 = call(&tool2, &ctx2, json!({"cursor": cursor2})).await;
    assert_eq!(second2.outcome, Outcome::Succeeded, "{}", second2.summary);
    assert_eq!(
        record_sequences(&second2),
        vec![2],
        "answer #4 is inside snapshot bound 4 even though display toSequence is 2"
    );
}

/// R2: search continuation pages must pass the cursor's pinned snapshot bound to `range`,
/// not the current request's bound (`current_bound`).
#[tokio::test]
async fn a_search_continuation_does_not_pair_with_post_snapshot_results() {
    let root = temp_root("r2-search");
    let store = open_store(&root.0);
    append_published(
        &store,
        vec![
            model_event("event:r2q-m1", "fs.read one"),
            model_event("event:r2q-m2", "fs.read two"),
            tool_call_event("event:r2q-call", "operation:r2q-pair", "fs.read"),
            transition_event("event:r2q-s4", "operation:r2q-pair", "none", "intent"),
            transition_event("event:r2q-s5", "operation:r2q-pair", "none", "intent"),
        ],
    );
    // Synthetic caller operation -> live_end fallback bound B1 = 5. toSequence=4 < 5 gives
    // range_capped = Some(true) with scan_to = 4 while the snapshot pairing bound is 5.
    let ctx = context("operation:r2q-synthetic-caller");
    let tool = recall_tool(&store);

    let first = call(
        &tool,
        &ctx,
        json!({"about": "fs.read", "toSequence": 4, "limit": 1}),
    )
    .await;
    assert_eq!(first.outcome, Outcome::Succeeded, "{}", first.summary);
    assert_eq!(hit_sequences(&first), vec![1]);
    let cursor = next_cursor(&first).expect("search cursor for second match");

    // Append the call's allowed result at sequence 6, after the first snapshot bound 5 and
    // with no ModelMessage round boundary in between.
    append_published(
        &store,
        vec![tool_result_event(
            &store,
            "event:r2q-after-result",
            "operation:r2q-pair",
            "allowed result after snapshot",
            None,
        )],
    );

    let second = call(
        &tool,
        &ctx,
        json!({"about": "fs.read", "toSequence": 4, "cursor": cursor}),
    )
    .await;
    assert_eq!(second.outcome, Outcome::Succeeded, "{}", second.summary);
    assert_eq!(
        hit_sequences(&second),
        vec![2],
        "search continuation must not pair #3 with post-snapshot #6: {}",
        second.summary
    );
}
