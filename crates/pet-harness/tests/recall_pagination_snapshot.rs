//! A `recall` pagination traversal reads one fixed visible snapshot, not a moving live tail.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use rusqlite::{params, Connection, OpenFlags};
use serde_json::{json, Value};

use pet_harness::recall_source::StoreRecall;
use pet_kernel::event::{Category, ErrorClass, Outcome};
use pet_kernel::ports::{Tool, ToolContext};
use pet_kernel::{CancelToken, Identity};
use pet_store::branch::BranchForkRequest;
use pet_store::{NewEvent, RetentionPolicy, Store, StoreOptions};
use pet_tools::{
    Recall, RecallAnswer, RecallFault, RecallQuery, RecallRecord, RecallScope, RecallSource,
};

const PROFILE: &str = "profile:recall-snap";
const INSTANCE: &str = "instance:recall-snap";
const SESSION: &str = "session:recall-snap";
const OTHER_SESSION: &str = "session:recall-snap-other";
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
        "pet-recall-snap-{label}-{}-{}-{nonce}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("temp root");
    TempDir(root)
}

fn identity(session: &str, branch: &str) -> Identity {
    Identity::new(
        PROFILE,
        INSTANCE,
        1,
        "backend:local-harness",
        session,
        branch,
    )
    .with_turn(TURN)
}

fn open_store(root: &Path) -> Store {
    Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).expect("store opens")
}

fn tool_context(session: &str, branch: &str) -> ToolContext {
    ToolContext {
        identity: identity(session, branch).with_operation("operation:recall-tool"),
        workspace_root: std::env::temp_dir(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    }
}

fn model_event(id: &str, event_identity: &Identity, text: &str) -> NewEvent {
    NewEvent::new(
        id,
        Category::ModelMessage,
        event_identity,
        json!({
            "requestId": "request:recall-snap",
            "providerId": "provider:recall-snap",
            "modelId": "model:recall-snap",
            "blocks": [{"kind": "text", "text": text}],
        }),
    )
}

fn tool_call_event(id: &str, event_identity: &Identity, operation: &str) -> NewEvent {
    NewEvent::new(
        id,
        Category::ToolCall,
        &event_identity.with_operation(operation),
        json!({
            "operationId": operation,
            "toolName": "recall",
            "toolImplementationVersion": "1",
            "argumentsDigest": pet_kernel::canonical::sha256_digest(b"{}"),
            "effectClass": "read",
            "target": {"targetKind": "unknown", "normalizedTarget": "recall:log"},
        }),
    )
}

fn result_event(id: &str, event_identity: &Identity, operation: &str) -> NewEvent {
    NewEvent::new(
        id,
        Category::ToolResult,
        &event_identity.with_operation(operation),
        json!({
            "operationId": operation,
            "outcome": "succeeded",
            "pairState": "paired",
            "summary": "recall result page",
        }),
    )
}

fn append_published(store: &Store, event_identity: &Identity, events: Vec<NewEvent>) -> u64 {
    let written = store.append_events(events).expect("append events");
    let last = written.last().expect("non-empty batch").sequence;
    store
        .publish_through(&event_identity.session_id, &event_identity.branch_id, last)
        .expect("publish events");
    last
}

fn append_recall_cycle(
    store: &Store,
    event_identity: &Identity,
    tag: &str,
    round: u64,
    count: u64,
) -> u64 {
    let id = identity(&event_identity.session_id, &event_identity.branch_id);
    let mut events = Vec::new();
    for index in 0..count {
        let serial = round * 100 + index;
        let operation = format!("operation:echo-{tag}-{serial}");
        let event_id = format!("event:echo-{tag}-{serial}");
        let event = match index % 3 {
            0 => model_event(
                &event_id,
                &id,
                "the model asks to read the next recall page of its own trace",
            ),
            1 => tool_call_event(&event_id, &id, &operation),
            // A result shares its call's operationId, as the engine pairs them.
            _ => result_event(
                &event_id,
                &id,
                &format!("operation:echo-{tag}-{}", serial - 1),
            ),
        };
        events.push(event);
    }
    append_published(store, &id, events)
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

fn records_of(execution: &pet_kernel::ports::ToolExecution) -> Vec<(u64, String, String)> {
    execution
        .details
        .as_ref()
        .and_then(|details| details["records"].as_array())
        .map(|records| {
            records
                .iter()
                .map(|record| {
                    (
                        record["sequence"].as_u64().expect("sequence"),
                        record["eventId"].as_str().expect("eventId").to_string(),
                        record["category"].as_str().expect("category").to_string(),
                    )
                })
                .collect()
        })
        .unwrap_or_default()
}

fn next_cursor(execution: &pet_kernel::ports::ToolExecution) -> Option<String> {
    execution
        .details
        .as_ref()
        .and_then(|details| details["nextCursor"].as_str())
        .map(str::to_string)
}

fn hit_sequences(execution: &pet_kernel::ports::ToolExecution) -> Vec<u64> {
    execution
        .details
        .as_ref()
        .and_then(|details| details["hits"].as_array())
        .map(|hits| {
            hits.iter()
                .map(|hit| hit["sequence"].as_u64().expect("sequence"))
                .collect()
        })
        .unwrap_or_default()
}

#[tokio::test]
async fn cursor_traversal_stops_at_first_page_snapshot_while_new_events_arrive() {
    let root = temp_root("cursor-snapshot");
    let store = open_store(&root.0);
    let main_id = identity(SESSION, MAIN);
    append_published(
        &store,
        &main_id,
        (1..=40)
            .map(|n| {
                model_event(
                    &format!("event:seed-{n}"),
                    &main_id,
                    &format!("seed record {n}"),
                )
            })
            .collect(),
    );
    // Recall records before the snapshot are legitimate history and must still be listed.
    append_published(
        &store,
        &main_id,
        vec![
            tool_call_event("event:seed-recall-call", &main_id, "operation:seed-recall"),
            result_event(
                "event:seed-recall-result",
                &main_id,
                "operation:seed-recall",
            ),
        ],
    );
    let snapshot_end = store.high_watermark(SESSION, MAIN).expect("high watermark");
    assert_eq!(snapshot_end, 42);

    let tool = recall_tool(&store);
    let ctx = tool_context(SESSION, MAIN);
    let mut page = call(&tool, &ctx, json!({"fromSequence": 30, "limit": 4})).await;
    assert_eq!(page.outcome, Outcome::Succeeded, "{}", page.summary);
    let mut seen = records_of(&page);
    let mut cursor = next_cursor(&page);
    assert!(
        cursor.is_some(),
        "page 1 has more records inside the snapshot"
    );

    let mut rounds = 0u64;
    while let Some(cursor_value) = cursor {
        rounds += 1;
        assert!(
            rounds <= 20,
            "cursor traversal never terminated: {cursor_value}"
        );
        append_recall_cycle(&store, &main_id, "cursor", rounds, 7);
        page = call(&tool, &ctx, json!({"cursor": cursor_value, "limit": 4})).await;
        assert_eq!(page.outcome, Outcome::Succeeded, "{}", page.summary);
        seen.extend(records_of(&page));
        cursor = next_cursor(&page);
    }

    let sequences: Vec<u64> = seen.iter().map(|(sequence, _, _)| *sequence).collect();
    assert_eq!(sequences, (30..=40).collect::<Vec<u64>>());
    assert!(
        seen.iter()
            .all(|(_, _, category)| category == "model_message"),
        "the default listing returns only model-visible, non-recall history: {seen:?}"
    );
    assert!(
        !seen
            .iter()
            .any(|(_, id, _)| id.starts_with("event:echo-cursor-")),
        "no post-snapshot recall cycle entered the traversal"
    );

    // The seeded recall call/result predate the snapshot and stay auditable through the
    // explicit handles and `search tool=recall`; the default listing no longer echoes them.
    let by_sequence = call(&tool, &ctx, json!({"sequence": 41})).await;
    assert_eq!(
        by_sequence.outcome,
        Outcome::Succeeded,
        "{}",
        by_sequence.summary
    );
    let explicit = by_sequence.details.as_ref().expect("details")["records"][0].clone();
    assert_eq!(explicit["eventId"], json!("event:seed-recall-call"));
    assert_eq!(explicit["category"], json!("tool_call"));
    assert_eq!(explicit["toolName"], json!("recall"));

    let by_id = call(&tool, &ctx, json!({"id": "event:seed-recall-result"})).await;
    assert_eq!(by_id.outcome, Outcome::Succeeded, "{}", by_id.summary);
    let explicit = by_id.details.as_ref().expect("details")["records"][0].clone();
    assert_eq!(explicit["eventId"], json!("event:seed-recall-result"));
    assert_eq!(explicit["category"], json!("tool_result"));
    assert_eq!(explicit["toolName"], json!("recall"));

    let audit = call(
        &tool,
        &ctx,
        json!({"about": "called recall", "tool": "recall", "limit": 10}),
    )
    .await;
    assert_eq!(audit.outcome, Outcome::Succeeded, "{}", audit.summary);
    let hits = audit.details.as_ref().expect("details")["hits"]
        .as_array()
        .cloned()
        .unwrap_or_default();
    assert!(
        hits.iter().any(|hit| hit["sequence"] == json!(41)),
        "tool=recall search reaches the seeded recall call: {hits:?}"
    );

    // New model-visible events are not hidden from a fresh read after the traversal; the
    // recall self rows in the same echo cycle stay out of the default listing.
    let fresh = call(&tool, &ctx, json!({"fromSequence": 43, "limit": 20})).await;
    let fresh_records = records_of(&fresh);
    assert!(
        fresh_records
            .iter()
            .any(|(_, id, category)| id.starts_with("event:echo-cursor-")
                && category == "model_message"),
        "a new recall query still sees newly published model-visible history: {fresh_records:?}"
    );
    assert!(
        fresh_records
            .iter()
            .all(|(_, _, category)| category != "tool_call" && category != "tool_result"),
        "recall self rows stay out of the default listing: {fresh_records:?}"
    );
}

#[tokio::test]
async fn short_terminal_page_declares_end_of_range() {
    let root = temp_root("short-terminal");
    let store = open_store(&root.0);
    let main_id = identity(SESSION, MAIN);
    append_published(
        &store,
        &main_id,
        (1..=10)
            .map(|n| model_event(&format!("event:seed-{n}"), &main_id, "seed"))
            .collect(),
    );
    let tool = recall_tool(&store);
    let ctx = tool_context(SESSION, MAIN);

    let page = call(&tool, &ctx, json!({"fromSequence": 6, "limit": 20})).await;
    assert_eq!(page.outcome, Outcome::Succeeded, "{}", page.summary);
    assert_eq!(records_of(&page).len(), 5, "short page at the live tail");
    assert_eq!(next_cursor(&page), None);
    let body = String::from_utf8(page.output.clone().expect("body")).expect("utf8");
    assert!(
        page.summary.contains("end of") && body.contains("end of"),
        "a short page that reached the snapshot end must say so explicitly, not read as an unexplained partial page: summary={} body={body}",
        page.summary
    );
}

#[tokio::test]
async fn search_cursor_keeps_one_snapshot_upper_bound_across_calls() {
    let root = temp_root("search-snapshot");
    let store = open_store(&root.0);
    let main_id = identity(SESSION, MAIN);
    let mut seed = vec![
        model_event("event:needle-1", &main_id, "quasar marker one"),
        model_event("event:needle-2", &main_id, "quasar marker two"),
    ];
    for n in 3..=60 {
        seed.push(model_event(
            &format!("event:filler-{n}"),
            &main_id,
            "ordinary filler without the query term",
        ));
    }
    append_published(&store, &main_id, seed);

    let tool = recall_tool(&store);
    let ctx = tool_context(SESSION, MAIN);
    let first = call(&tool, &ctx, json!({"about": "quasar", "limit": 1})).await;
    assert_eq!(first.outcome, Outcome::Succeeded, "{}", first.summary);
    assert_eq!(hit_sequences(&first), vec![1]);
    let cursor = next_cursor(&first).expect("search page continues");

    append_published(
        &store,
        &main_id,
        (61..=90)
            .map(|n| {
                model_event(
                    &format!("event:late-{n}"),
                    &main_id,
                    "quasar appended after page one",
                )
            })
            .collect(),
    );
    let second = call(
        &tool,
        &ctx,
        json!({"about": "quasar", "limit": 10, "cursor": cursor}),
    )
    .await;
    assert_eq!(second.outcome, Outcome::Succeeded, "{}", second.summary);
    assert_eq!(
        hit_sequences(&second),
        vec![2],
        "search continuation must not match events published after its first page"
    );
    assert_eq!(
        second.details.as_ref().unwrap()["complete"],
        json!(true),
        "the bounded snapshot scan reaches its end: {}",
        second.summary
    );

    // A fresh search does find the newly published matches.
    let fresh = call(&tool, &ctx, json!({"about": "quasar", "limit": 20})).await;
    assert!(hit_sequences(&fresh).contains(&61));
}

#[tokio::test]
async fn snapshot_upper_bound_respects_fork_scope_gaps_and_cancellation() {
    let root = temp_root("fork-scope-cancel");
    let store = open_store(&root.0);
    let main_id = identity(SESSION, MAIN);
    let other_id = identity(OTHER_SESSION, MAIN);
    let mut parent = Vec::new();
    for n in 1..=10 {
        if n == 6 {
            parent.push(NewEvent::new(
                format!("event:parent-{n}"),
                Category::UserIntent,
                &main_id,
                json!({
                    "submissionId": format!("submission:parent-{n}"),
                    "acceptanceReceiptRef": format!("receipt:parent-{n}"),
                    "intentKind": "user_message",
                    "sourceKind": "ui",
                    "payloadDigest": pet_kernel::canonical::payload_digest(&json!({"text": "anchor"}))
                        .expect("digest"),
                    "canonicalizationVersion": "g1-cjson-v1",
                }),
            ));
        } else {
            parent.push(model_event(
                &format!("event:parent-{n}"),
                &main_id,
                "parent record",
            ));
        }
    }
    append_published(&store, &main_id, parent);
    append_published(
        &store,
        &other_id,
        vec![model_event(
            "event:foreign-1",
            &other_id,
            "other session secret",
        )],
    );

    let anchor = store
        .read_visible_events(SESSION, MAIN, 6, 1)
        .expect("anchor row")[0]
        .event_id
        .clone();
    store
        .record_branch_fork(BranchForkRequest::recall(
            &main_id,
            "event:fork-snap",
            "branch:fork-snap",
            TURN,
            &anchor,
        ))
        .expect("fork recorded");

    let tool = recall_tool(&store);
    let fork_ctx = tool_context(SESSION, "branch:fork-snap");
    // Ancestor cut is raw 1..=5 (positions 1..=5); child has own events from local sequence 1.
    let child_id = identity(SESSION, "branch:fork-snap");
    append_published(
        &store,
        &child_id,
        (1..=4)
            .map(|n| model_event(&format!("event:child-{n}"), &child_id, "child local"))
            .collect(),
    );
    let canonical_end = store
        .canonical_history(SESSION, "branch:fork-snap", 0)
        .expect("canonical history")
        .events
        .last()
        .map(|event| event.sequence)
        .expect("non-empty lineage");

    let page1 = call(&tool, &fork_ctx, json!({"fromSequence": 1, "limit": 3})).await;
    let mut cursor = next_cursor(&page1);
    assert!(cursor.is_some());
    let mut ids: Vec<String> = records_of(&page1)
        .into_iter()
        .map(|(_, id, _)| id)
        .collect();

    // Post-cut parent writes and post-snapshot child writes are both outside this traversal.
    append_published(
        &store,
        &main_id,
        vec![model_event(
            "event:parent-after-cut",
            &main_id,
            "parent post-cut",
        )],
    );
    for round in 1..=6 {
        append_recall_cycle(&store, &child_id, "fork", round, 6);
        if let Some(current) = cursor {
            let page = call(&tool, &fork_ctx, json!({"cursor": current, "limit": 3})).await;
            assert_eq!(page.outcome, Outcome::Succeeded, "{}", page.summary);
            for (_, id, _) in records_of(&page) {
                assert_ne!(id, "event:parent-after-cut");
                ids.push(id);
            }
            cursor = next_cursor(&page);
        }
    }
    assert!(
        cursor.is_none(),
        "fork cursor walk terminates at its snapshot"
    );
    assert!(ids.contains(&"event:child-4".to_string()));
    assert!(ids.contains(&"event:parent-5".to_string()));
    assert!(
        !ids.iter().any(|id| id == &anchor),
        "the fork anchor itself sits at the cut"
    );
    assert!(!ids.iter().any(|id| id.starts_with("event:echo-fork-")));
    assert!(
        !ids.iter().any(|id| id == "event:foreign-1"),
        "another session's record is never visible"
    );

    let after_fork = store
        .canonical_history(SESSION, "branch:fork-snap", 0)
        .expect("canonical history after")
        .events
        .iter()
        .filter(|event| event.sequence <= canonical_end)
        .count();
    assert_eq!(
        ids.len(),
        after_fork,
        "no omission or duplicate inside snapshot"
    );

    // Pre-cancelled execution is still reported as cancelled, never as a partial page.
    let prepared = tool
        .prepare(&json!({"fromSequence": 1, "limit": 5}), &fork_ctx)
        .expect("prepare");
    let cancel = CancelToken::new();
    cancel.cancel("recall-snapshot-test", "2026-12-23T00:00:00.000Z");
    let cancelled = tool.execute(&prepared, fork_ctx, cancel).await;
    assert_eq!(cancelled.error_class, Some(ErrorClass::Cancelled));
}

#[tokio::test]
async fn snapshot_cursor_honours_retention_and_clear_between_pages() {
    let root = temp_root("retention-gap");
    let policy = RetentionPolicy::from_limits(1, 365 * 86_400).with_rows_per_pass(1_000);
    let store = Store::open(
        StoreOptions::new(root.0.join("store"), PROFILE, INSTANCE, 1).with_retention(policy),
    )
    .expect("store with retention opens");

    let t1 = identity(SESSION, MAIN).with_turn("turn:t1");
    store
        .record_turn_start(&t1, "turn:t1", Some("submission:t1"))
        .expect("turn t1");
    let t1_written = store
        .append_events(
            (1..=25)
                .map(|n| model_event(&format!("event:t1-{n}"), &t1, "old turn record"))
                .collect(),
        )
        .expect("t1 events");
    let t1_ids: Vec<String> = t1_written.iter().map(|e| e.event_id.clone()).collect();
    store
        .publish_through(SESSION, MAIN, t1_written.last().unwrap().sequence)
        .expect("publish t1");
    store
        .record_turn_terminal("turn:t1", "completed", "event:terminal-t1")
        .expect("settle t1");

    let t2 = identity(SESSION, MAIN).with_turn("turn:t2");
    store
        .record_turn_start(&t2, "turn:t2", Some("submission:t2"))
        .expect("turn t2");
    let t2_written = store
        .append_events(
            (1..=15)
                .map(|n| model_event(&format!("event:t2-{n}"), &t2, "surviving turn record"))
                .collect(),
        )
        .expect("t2 events");
    let t2_ids: Vec<String> = t2_written.iter().map(|e| e.event_id.clone()).collect();
    store
        .publish_through(SESSION, MAIN, t2_written.last().unwrap().sequence)
        .expect("publish t2");
    store
        .record_turn_terminal("turn:t2", "completed", "event:terminal-t2")
        .expect("settle t2");

    let tool = recall_tool(&store);
    let ctx = tool_context(SESSION, MAIN);
    let page1 = call(&tool, &ctx, json!({"fromSequence": 1, "limit": 5})).await;
    let mut cursor = next_cursor(&page1).expect("page 1 continues");

    store.prune().expect("retention prune between pages");

    let mut collected: Vec<String> = Vec::new();
    for _ in 0..30 {
        let page = call(&tool, &ctx, json!({"cursor": cursor})).await;
        assert_eq!(page.outcome, Outcome::Succeeded, "{}", page.summary);
        collected.extend(records_of(&page).into_iter().map(|(_, id, _)| id));
        match next_cursor(&page) {
            Some(next) => cursor = next,
            None => break,
        }
    }
    assert!(
        collected.iter().all(|id| !t1_ids.contains(id)),
        "pruned rows are not resurrected by a snapshot cursor: {collected:?}"
    );
    assert!(
        collected.iter().any(|id| t2_ids.contains(id)),
        "cursor still reads surviving rows above the retention floor: {collected:?}"
    );

    // A history clear between pages is likewise honoured, and fresh post-clear events remain visible.
    store
        .invalidate_history_memory(&t2, "clear")
        .expect("clear history");
    let cleared_page = call(&tool, &ctx, json!({"cursor": cursor})).await;
    assert_eq!(cleared_page.outcome, Outcome::Succeeded);
    assert!(
        records_of(&cleared_page).is_empty(),
        "snapshot cursor does not cross a clear boundary"
    );
    let fresh = call(&tool, &ctx, json!({"fromSequence": 1, "limit": 20})).await;
    assert!(
        records_of(&fresh).is_empty(),
        "cleared log is empty until new records arrive"
    );
    let after_clear = append_published(
        &store,
        &t2,
        vec![model_event(
            "event:after-clear",
            &t2,
            "post-clear fresh record",
        )],
    );
    let fresh = call(&tool, &ctx, json!({"sequence": after_clear})).await;
    assert_eq!(
        records_of(&fresh)
            .iter()
            .map(|(_, id, _)| id.as_str())
            .collect::<Vec<_>>(),
        vec!["event:after-clear"]
    );
}

/// Real `StoreRecall` wrapper that appends and publishes events between the first unbounded
/// `Range` read and any re-read the tool makes for budget fitting.
struct AppendAfterFirstRange {
    store: Store,
    inner: StoreRecall,
    appended_identity: Identity,
    appended_events: Vec<NewEvent>,
    state: Mutex<RangeProbeState>,
}

#[derive(Default)]
struct RangeProbeState {
    range_calls: usize,
    fired: bool,
}

impl RecallSource for AppendAfterFirstRange {
    fn recall(
        &self,
        scope: &RecallScope,
        query: &RecallQuery,
    ) -> Result<RecallAnswer, RecallFault> {
        let range_call = if matches!(query, RecallQuery::Range { .. }) {
            let mut state = self.state.lock().expect("probe state");
            state.range_calls += 1;
            state.range_calls
        } else {
            0
        };
        let answer = self.inner.recall(scope, query);
        if range_call == 1 {
            let written = self
                .store
                .append_events(self.appended_events.clone())
                .expect("append between fit reads");
            let through = written.last().expect("non-empty batch").sequence;
            self.store
                .publish_through(
                    &self.appended_identity.session_id,
                    &self.appended_identity.branch_id,
                    through,
                )
                .expect("publish between fit reads");
            self.state.lock().expect("probe state").fired = true;
        }
        answer
    }

    fn inherits(&self, scope: &RecallScope, record: &RecallRecord) -> Result<bool, RecallFault> {
        self.inner.inherits(scope, record)
    }

    fn snapshot_upper_bound(&self, scope: &RecallScope) -> Result<Option<u64>, RecallFault> {
        self.inner.snapshot_upper_bound(scope)
    }
}

fn wide_tool_pair(
    id: &str,
    event_identity: &Identity,
    operation: &str,
    tag: &str,
) -> Vec<NewEvent> {
    vec![
        NewEvent::new(
            format!("{id}-call"),
            Category::ToolCall,
            &event_identity.with_operation(operation),
            json!({
                "operationId": operation,
                "toolName": "fs.read",
                "toolImplementationVersion": "1",
                "argumentsDigest": pet_kernel::canonical::sha256_digest(b"{}"),
                "effectClass": "read",
                "target": {
                    "targetKind": "file",
                    "normalizedTarget": format!("{tag}-{}", "x".repeat(1800)),
                },
            }),
        ),
        NewEvent::new(
            format!("{id}-result"),
            Category::ToolResult,
            &event_identity.with_operation(operation),
            json!({
                "operationId": operation,
                "outcome": "succeeded",
                "pairState": "paired",
                "summary": "read complete",
            }),
        ),
    ]
}

async fn walk_from_first_page(
    tool: &Recall,
    ctx: &ToolContext,
    first: &pet_kernel::ports::ToolExecution,
) -> Vec<(u64, String, String)> {
    let mut all = records_of(first);
    let mut cursor = next_cursor(first);
    for _ in 0..50 {
        let Some(value) = cursor else {
            return all;
        };
        let page = call(tool, ctx, json!({"cursor": value, "limit": 20})).await;
        assert_eq!(page.outcome, Outcome::Succeeded, "{}", page.summary);
        all.extend(records_of(&page));
        cursor = next_cursor(&page);
    }
    panic!("cursor walk did not terminate: {cursor:?}");
}

#[tokio::test]
async fn fitted_requery_keeps_first_snapshot_bound_when_first_page_has_cursor() {
    let root = temp_root("fitted-next-some");
    let store = open_store(&root.0);
    let main_id = identity(SESSION, MAIN);
    append_published(
        &store,
        &main_id,
        (1..=40)
            .flat_map(|n| {
                wide_tool_pair(
                    &format!("event:seed-{n}"),
                    &main_id,
                    &format!("op:{n}"),
                    "seed",
                )
            })
            .collect(),
    );
    let appended: Vec<NewEvent> = (41..=52)
        .flat_map(|n| {
            wide_tool_pair(
                &format!("event:between-{n}"),
                &main_id,
                &format!("op:between-{n}"),
                "appended-between-fit-reads",
            )
        })
        .collect();
    let probe = Arc::new(AppendAfterFirstRange {
        store: store.clone(),
        inner: StoreRecall::new(store.clone()),
        appended_identity: main_id.clone(),
        appended_events: appended,
        state: Mutex::new(RangeProbeState::default()),
    });
    let tool = Recall::new(probe.clone());
    let ctx = tool_context(SESSION, MAIN);

    let first = call(&tool, &ctx, json!({"fromSequence": 1, "limit": 20})).await;
    assert_eq!(first.outcome, Outcome::Succeeded, "{}", first.summary);
    {
        let state = probe.state.lock().expect("probe state");
        assert!(state.fired, "events were appended between the two reads");
        assert_eq!(
            state.range_calls, 2,
            "fitted < first page record count must trigger exactly one narrowed Range read"
        );
    }
    let first_shown = records_of(&first).len();
    assert!(
        first_shown > 0 && first_shown < 20,
        "page was budget-fitted: {first_shown}"
    );

    let all = walk_from_first_page(&tool, &ctx, &first).await;
    let sequences: Vec<u64> = all.iter().map(|(sequence, _, _)| *sequence).collect();
    assert!(
        sequences.iter().all(|sequence| *sequence <= 80),
        "walk must stop at the first read's snapshot U1=80, not U2=104: last sequences {:?}",
        &sequences[sequences.len().saturating_sub(10)..]
    );
    assert_eq!(
        sequences,
        (1..=80).collect::<Vec<u64>>(),
        "fitted continuation covers the original snapshot without gaps or duplicates"
    );
    assert!(all.iter().all(|(_, id, _)| id.starts_with("event:seed-")));
}

#[tokio::test]
async fn fitted_requery_keeps_first_snapshot_bound_when_first_page_was_terminal() {
    let root = temp_root("fitted-terminal");
    let store = open_store(&root.0);
    let main_id = identity(SESSION, MAIN);
    append_published(
        &store,
        &main_id,
        (1..=20)
            .flat_map(|n| {
                wide_tool_pair(
                    &format!("event:seed-{n}"),
                    &main_id,
                    &format!("op:{n}"),
                    "seed",
                )
            })
            .collect(),
    );
    // The first Range read at from=21 sees only 21..=40 (20 rows forming ten pairs),
    // but the answer budget fits fewer than those twenty wide records.
    let appended: Vec<NewEvent> = (21..=32)
        .flat_map(|n| {
            wide_tool_pair(
                &format!("event:between-{n}"),
                &main_id,
                &format!("op:between-{n}"),
                "appended-after-terminal-short-page",
            )
        })
        .collect();
    let probe = Arc::new(AppendAfterFirstRange {
        store: store.clone(),
        inner: StoreRecall::new(store.clone()),
        appended_identity: main_id.clone(),
        appended_events: appended,
        state: Mutex::new(RangeProbeState::default()),
    });
    let tool = Recall::new(probe.clone());
    let ctx = tool_context(SESSION, MAIN);

    let first = call(&tool, &ctx, json!({"fromSequence": 21, "limit": 20})).await;
    assert_eq!(first.outcome, Outcome::Succeeded, "{}", first.summary);
    {
        let state = probe.state.lock().expect("probe state");
        assert!(state.fired);
        assert_eq!(
            state.range_calls, 2,
            "a terminal short page (next=None) with wide records still goes through with_limit; shown={} summary={}",
            records_of(&first).len(),
            first.summary
        );
    }
    let first_shown = records_of(&first).len();
    assert!(
        first_shown > 0 && first_shown < 20,
        "fitted count in (0,20): {first_shown}"
    );
    assert_eq!(
        next_cursor(&first),
        Some(format!("seq:{}..40", 21 + first_shown)),
        "cursor after budget-fitting must follow the last shown record and keep U1=40"
    );

    let all = walk_from_first_page(&tool, &ctx, &first).await;
    let sequences: Vec<u64> = all.iter().map(|(sequence, _, _)| *sequence).collect();
    assert!(
        sequences.iter().all(|sequence| *sequence <= 40),
        "terminal short page continuation must stay within original U1=40: {sequences:?}"
    );
    assert_eq!(
        sequences,
        (21..=40).collect::<Vec<u64>>(),
        "fitted continuation delivers the rest of the original 21..=40 snapshot range, not appended 41..=64"
    );
    assert!(all.iter().all(|(_, id, _)| id.starts_with("event:seed-")));
}

fn copy_dir_all(source: &Path, target: &Path) {
    std::fs::create_dir_all(target).expect("create target dir");
    for entry in std::fs::read_dir(source).expect("read source dir") {
        let entry = entry.expect("dir entry");
        let path = entry.path();
        let destination = target.join(entry.file_name());
        if path.is_dir() {
            copy_dir_all(&path, &destination);
        } else {
            std::fs::copy(&path, &destination).expect("copy file");
        }
    }
}

/// End-to-end over a consistent copy of the real `qualityfix-ds1214-fish-1` store.
///
/// Enabled by `PET_RECALL_REAL_STORE=<store directory>` so CI does not depend on one machine's
/// evidence path; the original database is opened read-only and `VACUUM INTO` writes the copy.
#[tokio::test]
async fn real_reviewer_store_pagination_does_not_read_its_own_appended_echo() {
    let Some(source_dir) = std::env::var_os("PET_RECALL_REAL_STORE").map(PathBuf::from) else {
        eprintln!("PET_RECALL_REAL_STORE not set; skipping real evidence store run");
        return;
    };
    let source_db = source_dir.join("harness.sqlite3");
    assert!(source_db.is_file(), "real store db exists at {source_db:?}");

    let root = temp_root("real-store");
    let store_dir = root.0.join("store");
    std::fs::create_dir_all(&store_dir).expect("store copy dir");
    {
        let read_only = Connection::open_with_flags(
            &source_db,
            OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
        )
        .expect("open real store read-only");
        let copy_db = store_dir.join("harness.sqlite3");
        let copy_db_str = copy_db.to_string_lossy().replace('\'', "''");
        read_only
            .execute_batch(&format!("VACUUM INTO '{copy_db_str}'"))
            .expect("snapshot real store into copy");
    }
    if source_dir.join("blobs").is_dir() {
        copy_dir_all(&source_dir.join("blobs"), &store_dir.join("blobs"));
    }
    if source_dir.join("store-format.json").is_file() {
        std::fs::copy(
            source_dir.join("store-format.json"),
            store_dir.join("store-format.json"),
        )
        .expect("copy store-format.json");
    }

    let (session, branch, turn, backend, profile_id, epoch) = {
        let connection = Connection::open(store_dir.join("harness.sqlite3")).expect("open copy");
        let (session, branch): (String, String) = connection
            .query_row(
                "SELECT session_id, branch_id FROM events \
                 WHERE category = 'tool_call' \
                   AND json_extract(envelope, '$.payload.toolName') = 'recall' \
                 GROUP BY session_id, branch_id ORDER BY COUNT(*) DESC LIMIT 1",
                [],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .expect("find reviewer session with most recall calls");
        let profile_id: String = connection
            .query_row(
                "SELECT value FROM meta WHERE key = 'profile_id'",
                [],
                |row| row.get(0),
            )
            .expect("profile_id");
        let epoch: u64 = connection
            .query_row(
                "SELECT CAST(value AS INTEGER) FROM meta WHERE key = 'instance_epoch'",
                [],
                |row| row.get(0),
            )
            .expect("instance_epoch");
        let envelope: String = connection
            .query_row(
                "SELECT envelope FROM events WHERE session_id = ?1 AND branch_id = ?2 LIMIT 1",
                params![session, branch],
                |row| row.get(0),
            )
            .expect("reviewer envelope");
        let value: Value = serde_json::from_str(&envelope).expect("parse envelope");
        let turn = value["identity"]["turnId"]
            .as_str()
            .expect("turnId")
            .to_string();
        let backend = value["identity"]["backendId"]
            .as_str()
            .expect("backendId")
            .to_string();
        (session, branch, turn, backend, profile_id, epoch)
    };

    // One real recall cycle from the trace: 199..=209 (model_message, tool_call recall, ..., tool_result).
    let cycle_templates: Vec<(Category, Identity, Value)> = {
        let connection = Connection::open(store_dir.join("harness.sqlite3")).expect("open copy");
        let mut statement = connection
            .prepare(
                "SELECT envelope FROM events WHERE session_id = ?1 AND branch_id = ?2 \
                 AND sequence BETWEEN 199 AND 209 ORDER BY sequence",
            )
            .expect("prepare cycle query");
        let rows = statement
            .query_map(params![session, branch], |row| row.get::<_, String>(0))
            .expect("query cycle");
        rows.map(|row| {
            let value: Value = serde_json::from_str(&row.expect("row")).expect("envelope json");
            (
                serde_json::from_value(value["category"].clone()).expect("category"),
                serde_json::from_value(value["identity"].clone()).expect("identity"),
                value["payload"].clone(),
            )
        })
        .collect()
    };
    assert_eq!(
        cycle_templates.len(),
        11,
        "one real echo cycle is 11 records"
    );
    // The recall call at sequence 210 (the `fromSequence: 205` page) carries the real
    // operation id its execution published before reading; a context bound to it must
    // anchor the readable history before that request rather than at the live tail.
    let echo_operation: String = {
        let connection = Connection::open(store_dir.join("harness.sqlite3")).expect("open copy");
        connection
            .query_row(
                "SELECT json_extract(envelope, '$.identity.operationId') FROM events \
                 WHERE session_id = ?1 AND branch_id = ?2 AND category = 'tool_call' \
                   AND sequence = 210",
                params![session, branch],
                |row| row.get(0),
            )
            .expect("sequence 210 recall operation")
    };

    let store = Store::open(StoreOptions::new(
        &store_dir,
        &profile_id,
        "instance:recall-real-store-e2e",
        epoch,
    ))
    .expect("open real store copy through Store");

    let snapshot_end = store
        .canonical_history(&session, &branch, 0)
        .expect("canonical history")
        .events
        .iter()
        .map(|event| event.sequence)
        .max()
        .expect("non-empty lineage");
    assert_eq!(snapshot_end, 484, "reviewer branch ends at sequence 484");

    let tool = recall_tool(&store);
    let ctx = ToolContext {
        identity: Identity::new(
            &profile_id,
            "instance:recall-real-store-e2e",
            epoch,
            &backend,
            &session,
            &branch,
        )
        .with_turn(&turn)
        .with_operation("operation:recall-real-store-e2e"),
        workspace_root: root.0.clone(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    };

    let mut page_count = 0usize;
    let mut returned_sequences = Vec::new();
    let mut byte_sizes = Vec::new();
    let mut cursor: Option<String> = None;
    loop {
        let args = match &cursor {
            Some(value) => json!({"cursor": value, "limit": 20}),
            None => json!({"fromSequence": 205, "limit": 20}),
        };
        let page = call(&tool, &ctx, args).await;
        assert_eq!(page.outcome, Outcome::Succeeded, "{}", page.summary);
        page_count += 1;
        let records = records_of(&page);
        for (sequence, id, _) in &records {
            assert!(
                !id.starts_with("event:real-echo-append-"),
                "traversal read its own newly appended recall cycle: id={id} sequence={sequence}"
            );
        }
        returned_sequences.extend(records.iter().map(|(sequence, _, _)| *sequence));
        byte_sizes.push(page.output.as_ref().map(|bytes| bytes.len()).unwrap_or(0));
        cursor = next_cursor(&page);
        if cursor.is_none() {
            break;
        }
        assert!(
            page_count < 60,
            "pagination still chasing live tail after 60 pages"
        );

        // Append and publish the exact 11-record recall cycle between pages, as the live turn did.
        let appended: Vec<NewEvent> = cycle_templates
            .iter()
            .enumerate()
            .map(|(index, (category, template_identity, payload))| {
                NewEvent::new(
                    format!("event:real-echo-append-{page_count}-{index}"),
                    *category,
                    template_identity,
                    payload.clone(),
                )
            })
            .collect();
        let last = store.append_events(appended).expect("append echo cycle");
        let through = last.last().expect("cycle").sequence;
        store
            .publish_through(&session, &branch, through)
            .expect("publish echo cycle");
    }

    assert!(
        returned_sequences.iter().all(|sequence| *sequence <= snapshot_end),
        "all records come from the first page's snapshot (max {}), max returned {returned_sequences:?}",
        returned_sequences.iter().max().copied().unwrap_or(0)
    );
    let long_identical_tail = byte_sizes
        .windows(26)
        .any(|window| window.iter().all(|b| *b == window[0]));
    assert!(
        !long_identical_tail,
        "the 26 identical-byte echo pages of the trace do not occur: {byte_sizes:?}"
    );

    // Bound to the real recall operation at sequence 210: the page that used to be ten
    // echo rows is now empty and says the history as of that request has ended.
    let echo_ctx = ToolContext {
        identity: Identity::new(
            &profile_id,
            "instance:recall-real-store-e2e",
            epoch,
            &backend,
            &session,
            &branch,
        )
        .with_turn(&turn)
        .with_operation(&echo_operation),
        workspace_root: root.0.clone(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    };
    let echo_page = call(&tool, &echo_ctx, json!({"fromSequence": 205, "limit": 20})).await;
    assert_eq!(
        echo_page.outcome,
        Outcome::Succeeded,
        "{}",
        echo_page.summary
    );
    assert!(
        records_of(&echo_page).is_empty(),
        "the echo call's own request/call result/plumbing are not history: {:?}",
        records_of(&echo_page)
    );
    assert_eq!(
        echo_page.details.as_ref().expect("details")["endOfHistory"],
        json!(true)
    );
    assert!(
        echo_page.summary.contains("no model-visible history"),
        "the empty anchored page states its end: {}",
        echo_page.summary
    );
    eprintln!(
        "real-store traversal: snapshot_end={snapshot_end}, pages={page_count}, returned={} records, max_seq={:?}",
        returned_sequences.len(),
        returned_sequences.iter().max()
    );
}

fn perf_fs_call(id: &str, event_identity: &Identity, operation: &str) -> NewEvent {
    NewEvent::new(
        id,
        Category::ToolCall,
        &event_identity.with_operation(operation),
        json!({
            "operationId": operation,
            "toolName": "fs.read",
            "toolImplementationVersion": "1",
            "argumentsDigest": pet_kernel::canonical::sha256_digest(b"{}"),
            "effectClass": "read",
            "target": {"targetKind": "file", "normalizedTarget": "perf-notes.md"},
        }),
    )
}

fn perf_fs_result(id: &str, event_identity: &Identity, operation: &str) -> NewEvent {
    NewEvent::new(
        id,
        Category::ToolResult,
        &event_identity.with_operation(operation),
        json!({
            "operationId": operation,
            "outcome": "succeeded",
            "pairState": "paired",
            "summary": "perf fs.read completed",
        }),
    )
}

/// Performance counterexample using real `Store::read_counts` and real tool `execute` calls
/// on 2000 model-visible records: 100 internal search pages must not recompute the snapshot
/// per page or decode fixed 64-row blocks per tool call, and must stay well inside the
/// descriptor's 5s timeout.
#[tokio::test]
async fn perf_recall_read_counts_and_latency_stay_bounded() {
    let root = temp_root("perf-read-counts");
    let id = identity(SESSION, MAIN);

    // 2000 model_message rows, with a real request anchor at the tail for the real-anchor case.
    let model_store = open_store(&root.0.join("model"));
    for batch in 0..10u64 {
        let events: Vec<NewEvent> = (0..200)
            .map(|i| {
                let n = batch * 200 + i;
                model_event(
                    &format!("event:perf-m-{n}"),
                    &id,
                    &format!("history message {n} body"),
                )
            })
            .collect();
        append_published(&model_store, &id, events);
    }
    append_published(
        &model_store,
        &id,
        vec![
            model_event("event:perf-m-req", &id, "request message"),
            perf_fs_call("event:perf-m-anchor", &id, "operation:perf-real-anchor"),
        ],
    );

    // 1000 call+result pairs (2000 rows) plus a real request anchor at the tail.
    let pair_store = open_store(&root.0.join("pairs"));
    for batch in 0..50u64 {
        let mut events = Vec::with_capacity(40);
        for i in 0..20u64 {
            let n = batch * 20 + i;
            let op = format!("operation:perf-pair-{n}");
            events.push(perf_fs_call(
                &format!("event:perf-c-{n}"),
                &id.with_operation(&op),
                &op,
            ));
            events.push(perf_fs_result(
                &format!("event:perf-r-{n}"),
                &id.with_operation(&op),
                &op,
            ));
        }
        append_published(&pair_store, &id, events);
    }
    append_published(
        &pair_store,
        &id,
        vec![
            model_event("event:perf-p-req", &id, "request message"),
            perf_fs_call("event:perf-p-anchor", &id, "operation:perf-real-anchor"),
        ],
    );

    struct Row {
        name: &'static str,
        event_rows: u64,
        coordinate_queries: u64,
        elapsed_ms: u128,
        ok: bool,
        limits: (u64, u64, u128),
    }
    let mut rows = Vec::new();

    for (label, store, real_anchor, listing) in [
        ("model-real-listing", &model_store, true, true),
        ("model-fallback-listing", &model_store, false, true),
        ("pairs-real-listing", &pair_store, true, true),
        ("pairs-fallback-listing", &pair_store, false, true),
        ("model-real-search", &model_store, true, false),
        ("model-fallback-search", &model_store, false, false),
        ("pairs-real-search", &pair_store, true, false),
        ("pairs-fallback-search", &pair_store, false, false),
    ] {
        let tool = recall_tool(store);
        let operation = if real_anchor {
            "operation:perf-real-anchor"
        } else {
            "operation:perf-missing-anchor-call"
        };
        let mut ctx = tool_context(SESSION, MAIN);
        ctx.identity = ctx.identity.with_operation(operation);
        let args = if listing {
            json!({"fromSequence": 1, "limit": 20})
        } else {
            json!({"about": "absent-needle-xyz"})
        };
        store.reset_read_counts();
        let started = std::time::Instant::now();
        let result = call(&tool, &ctx, args).await;
        let elapsed_ms = started.elapsed().as_millis();
        let counts = store.read_counts();
        let ok = result.outcome == Outcome::Succeeded;
        let limits = if listing {
            (1_500, 40, 1_000)
        } else {
            (15_000, 150, 3_000)
        };
        rows.push(Row {
            name: label,
            event_rows: counts.event_rows,
            coordinate_queries: counts.coordinate_queries,
            elapsed_ms,
            ok,
            limits,
        });
    }

    let mut lines = Vec::new();
    for row in &rows {
        lines.push(format!(
            "PERF|{}|event_rows={}|coordinate_queries={}|elapsed_ms={}|succeeded={}",
            row.name, row.event_rows, row.coordinate_queries, row.elapsed_ms, row.ok
        ));
    }
    eprintln!("{}", lines.join("\n"));

    let mut failures = Vec::new();
    for row in &rows {
        if !row.ok {
            failures.push(format!("{}: tool execution failed", row.name));
        }
        let (max_rows, max_queries, max_ms) = row.limits;
        if row.event_rows > max_rows
            || row.coordinate_queries > max_queries
            || row.elapsed_ms > max_ms
        {
            failures.push(format!(
                "{}: got rows={} queries={} ms={} budget rows<={max_rows} queries<={max_queries} ms<={max_ms}",
                row.name, row.event_rows, row.coordinate_queries, row.elapsed_ms
            ));
        }
    }
    assert!(failures.is_empty(), "{}", failures.join("\n"));
}

/// R4: fork lineage searches must reuse one `visibility_spans` per scanned page for `range`
/// and inheritance checks, keeping `coordinate_queries` inside the same budget as root
/// branches instead of doubling `branch_visibility` per page.
#[tokio::test]
async fn perf_fork_search_and_page_modes_keep_read_counts_bounded() {
    let root = temp_root("perf-fork-counts");
    let main_id = identity(SESSION, MAIN);

    // Fork 1: 1000 call+result pairs split 400 parent + 600 child, with a real child anchor.
    let pair_fork_store = open_store(&root.0.join("pair-fork"));
    for batch in 0..20u64 {
        let mut events = Vec::with_capacity(40);
        for i in 0..20u64 {
            let n = batch * 20 + i;
            let op = format!("operation:perf-fp-{n}");
            events.push(perf_fs_call(
                &format!("event:perf-fp-c-{n}"),
                &main_id.with_operation(&op),
                &op,
            ));
            events.push(perf_fs_result(
                &format!("event:perf-fp-r-{n}"),
                &main_id.with_operation(&op),
                &op,
            ));
        }
        append_published(&pair_fork_store, &main_id, events);
    }
    let anchor_seq = append_published(
        &pair_fork_store,
        &main_id,
        vec![perf_fork_user_event(
            &pair_fork_store,
            "event:perf-fork-a-user",
            &main_id,
        )],
    );
    let anchor_id = pair_fork_store
        .read_visible_events(SESSION, MAIN, anchor_seq, 1)
        .expect("anchor row")[0]
        .event_id
        .clone();
    let child_a = "branch:perf-fork-a";
    pair_fork_store
        .record_branch_fork(BranchForkRequest::recall(
            &main_id,
            "event:perf-fork-a",
            child_a,
            TURN,
            &anchor_id,
        ))
        .expect("fork recorded");
    let child_a_id = identity(SESSION, child_a);
    for batch in 0..30u64 {
        let mut events = Vec::with_capacity(40);
        for i in 0..20u64 {
            let n = 400 + batch * 20 + i;
            let op = format!("operation:perf-fp-{n}");
            events.push(perf_fs_call(
                &format!("event:perf-fp-c-{n}"),
                &child_a_id.with_operation(&op),
                &op,
            ));
            events.push(perf_fs_result(
                &format!("event:perf-fp-r-{n}"),
                &child_a_id.with_operation(&op),
                &op,
            ));
        }
        append_published(&pair_fork_store, &child_a_id, events);
    }
    append_published(
        &pair_fork_store,
        &child_a_id,
        vec![
            model_event("event:perf-fpa-req", &child_a_id, "child request"),
            perf_fs_call(
                "event:perf-fpa-anchor",
                &child_a_id,
                "operation:perf-fork-real",
            ),
        ],
    );

    // Fork 2: 2000 model_messages split 1200 parent + 800 child, fallback synthetic caller.
    let model_fork_store = open_store(&root.0.join("model-fork"));
    for batch in 0..6u64 {
        let events: Vec<NewEvent> = (0..200)
            .map(|i| {
                let n = batch * 200 + i;
                model_event(
                    &format!("event:perf-fm-p-{n}"),
                    &main_id,
                    &format!("parent history {n}"),
                )
            })
            .collect();
        append_published(&model_fork_store, &main_id, events);
    }
    let m_anchor_seq = append_published(
        &model_fork_store,
        &main_id,
        vec![perf_fork_user_event(
            &model_fork_store,
            "event:perf-fork-b-user",
            &main_id,
        )],
    );
    let m_anchor_id = model_fork_store
        .read_visible_events(SESSION, MAIN, m_anchor_seq, 1)
        .expect("anchor row")[0]
        .event_id
        .clone();
    let child_b = "branch:perf-fork-b";
    model_fork_store
        .record_branch_fork(BranchForkRequest::recall(
            &main_id,
            "event:perf-fork-b",
            child_b,
            TURN,
            &m_anchor_id,
        ))
        .expect("fork b recorded");
    let child_b_id = identity(SESSION, child_b);
    for batch in 0..4u64 {
        let events: Vec<NewEvent> = (0..200)
            .map(|i| {
                let n = 1200 + batch * 200 + i;
                model_event(
                    &format!("event:perf-fm-c-{n}"),
                    &child_b_id,
                    &format!("child history {n}"),
                )
            })
            .collect();
        append_published(&model_fork_store, &child_b_id, events);
    }

    struct Row {
        name: &'static str,
        event_rows: u64,
        coordinate_queries: u64,
        elapsed_ms: u128,
        scanned_through: u64,
        extra_ok: bool,
        limits: (u64, u64, u128),
    }
    let mut rows = Vec::new();

    macro_rules! push_search {
        ($name:expr, $store:expr, $branch:expr, $operation:expr, $to:expr, $limits:expr) => {{
            let tool = recall_tool($store);
            let mut ctx = tool_context(SESSION, $branch);
            ctx.identity = ctx.identity.with_operation($operation);
            let mut args = json!({"about": "absent-needle-xyz"});
            if let Some(to) = $to {
                args["toSequence"] = json!(to);
            }
            $store.reset_read_counts();
            let started = std::time::Instant::now();
            let result = call(&tool, &ctx, args).await;
            let elapsed_ms = started.elapsed().as_millis();
            let counts = $store.read_counts();
            let details = result.details.as_ref().expect("details");
            let scanned_through = details["scannedThrough"].as_u64().unwrap_or(0);
            let extra_ok = result.outcome == Outcome::Succeeded;
            rows.push(Row {
                name: $name,
                event_rows: counts.event_rows,
                coordinate_queries: counts.coordinate_queries,
                elapsed_ms,
                scanned_through,
                extra_ok,
                limits: $limits,
            });
        }};
    }

    push_search!(
        "fork-pairs-real-search",
        &pair_fork_store,
        child_a,
        "operation:perf-fork-real",
        None::<u64>,
        (15_000, 150, 3_000)
    );
    push_search!(
        "fork-model-fallback-search",
        &model_fork_store,
        child_b,
        "operation:perf-fork-missing",
        None::<u64>,
        (15_000, 150, 3_000)
    );
    push_search!(
        "fork-pairs-explicit-to-search",
        &pair_fork_store,
        child_a,
        "operation:perf-fork-real",
        Some(800u64),
        (10_000, 100, 3_000)
    );

    // Listing cursor continuation counters on root parent (one Page read per execute).
    {
        let tool = recall_tool(&pair_fork_store);
        let ctx = tool_context(SESSION, MAIN);
        let first = call(&tool, &ctx, json!({"fromSequence": 1, "limit": 20})).await;
        assert_eq!(first.outcome, Outcome::Succeeded, "{}", first.summary);
        let cursor = next_cursor(&first).expect("root listing cursor");
        pair_fork_store.reset_read_counts();
        let started = std::time::Instant::now();
        let page = call(&tool, &ctx, json!({"cursor": cursor, "limit": 20})).await;
        let elapsed_ms = started.elapsed().as_millis();
        let counts = pair_fork_store.read_counts();
        rows.push(Row {
            name: "cursor-continuation-listing",
            event_rows: counts.event_rows,
            coordinate_queries: counts.coordinate_queries,
            elapsed_ms,
            scanned_through: 0,
            extra_ok: page.outcome == Outcome::Succeeded && !records_of(&page).is_empty(),
            limits: (500, 15, 1_000),
        });
    }

    // Budget-fitted re-read listing counters (`with_limit` path) with wide tool targets.
    {
        let fit_store = open_store(&root.0.join("fitted"));
        for batch in 0..2u64 {
            let mut events = Vec::new();
            for i in 0..15u64 {
                let n = batch * 15 + i;
                let op = format!("operation:perf-fit-{n}");
                events.extend(wide_tool_pair(
                    &format!("event:perf-fit-{n}"),
                    &main_id.with_operation(&op),
                    &op,
                    &format!("tag-{n}"),
                ));
            }
            append_published(&fit_store, &main_id, events);
        }
        let tool = recall_tool(&fit_store);
        let mut ctx = tool_context(SESSION, MAIN);
        ctx.identity = ctx.identity.with_operation("operation:perf-fit-synthetic");
        fit_store.reset_read_counts();
        let started = std::time::Instant::now();
        let fitted = call(&tool, &ctx, json!({"fromSequence": 1, "limit": 20})).await;
        let elapsed = started.elapsed().as_millis();
        let counts = fit_store.read_counts();
        let shown = records_of(&fitted).len();
        let last_shown_seq = records_of(&fitted).last().map(|r| r.0).unwrap_or(0);
        let next = next_cursor(&fitted);
        let next_ok = if let Some(next) = &next {
            let next_page = call(&tool, &ctx, json!({"cursor": next, "limit": 20})).await;
            records_of(&next_page)
                .first()
                .is_some_and(|(seq, _, _)| *seq > last_shown_seq)
        } else {
            false
        };
        rows.push(Row {
            name: "fitted-reread-listing",
            event_rows: counts.event_rows,
            coordinate_queries: counts.coordinate_queries,
            elapsed_ms: elapsed,
            scanned_through: 0,
            extra_ok: fitted.outcome == Outcome::Succeeded
                && shown > 0
                && shown < 30
                && next.is_some()
                && next_ok,
            limits: (3_000, 10, 1_000),
        });
    }

    let mut lines = Vec::new();
    for row in &rows {
        lines.push(format!(
            "PERF|{}|event_rows={}|coordinate_queries={}|elapsed_ms={}|scanned_through={}|ok={}",
            row.name,
            row.event_rows,
            row.coordinate_queries,
            row.elapsed_ms,
            row.scanned_through,
            row.extra_ok
        ));
    }
    eprintln!("{}", lines.join("\n"));

    let mut failures = Vec::new();
    for row in &rows {
        let (max_rows, max_queries, max_ms) = row.limits;
        if !row.extra_ok
            || row.event_rows > max_rows
            || row.coordinate_queries > max_queries
            || row.elapsed_ms > max_ms
        {
            failures.push(format!(
                "{}: ok={} scanned={} rows={} queries={} ms={} budgets rows<={max_rows} queries<={max_queries} ms<={max_ms}",
                row.name, row.extra_ok, row.scanned_through, row.event_rows, row.coordinate_queries, row.elapsed_ms
            ));
        }
    }
    for name in ["fork-pairs-real-search", "fork-model-fallback-search"] {
        let row = rows.iter().find(|r| r.name == name).expect("row present");
        assert!(
            row.scanned_through >= 1_900,
            "{name} must scan ~2000 lineage records, got {}",
            row.scanned_through
        );
    }
    assert!(failures.is_empty(), "{}", failures.join("\n"));
}

fn perf_fork_user_event(store: &Store, id: &str, event_identity: &Identity) -> NewEvent {
    let blob = store.put_blob(b"fork anchor message").expect("user blob");
    NewEvent::new(
        id,
        Category::UserIntent,
        event_identity,
        json!({
            "submissionId": format!("submission:{id}"),
            "acceptanceReceiptRef": format!("receipt:{id}"),
            "intentKind": "user_message",
            "sourceKind": "ui",
            "payloadDigest": pet_kernel::canonical::payload_digest(&json!({"text": "fork anchor message"}))
                .expect("digest"),
            "canonicalizationVersion": "g1-cjson-v1",
            "contentRef": {
                "blobId": format!("blob:{}", blob.digest),
                "digest": blob.digest,
                "totalBytes": blob.total_bytes,
                "preview": "fork anchor message",
                "durability": "fsynced",
                "reachable": true,
            },
        }),
    )
}
