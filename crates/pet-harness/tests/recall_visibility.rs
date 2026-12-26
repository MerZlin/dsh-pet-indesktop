//! `recall` answers only from visible history in the caller's scope.
//!
//! The matrix below exercises every entry point of the tool — id, sequence, range, cursor,
//! full-text search, tool-name pairing and recorded-output digests — across the visibility
//! boundaries history has: publication, clear, forks (including a second fork), another
//! session and retention.

use std::path::{Path, PathBuf};

use serde_json::{json, Value};

use pet_harness::recall_source::StoreRecall;
use pet_kernel::event::{Category, ErrorClass, Outcome};
use pet_kernel::ports::{Tool, ToolContext};
use pet_kernel::{CancelToken, Identity};
use pet_store::branch::BranchForkRequest;
use pet_store::{NewEvent, RetentionPolicy, Store, StoreOptions};
use pet_tools::Recall;

const PROFILE: &str = "profile:recall-vis";
const INSTANCE: &str = "instance:recall-vis";
const SESSION: &str = "session:recall-vis";
const OTHER_SESSION: &str = "session:recall-vis-other";
const MAIN: &str = "branch:main";
const TURN: &str = "turn:main";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-recall-vis-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("temp root");
    root
}

fn identity(session: &str, branch: &str, turn: &str) -> Identity {
    Identity::new(
        PROFILE,
        INSTANCE,
        1,
        "backend:local-harness",
        session,
        branch,
    )
    .with_turn(turn)
}

fn open_store(root: &Path) -> Store {
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1))
        .expect("store opens");
    store
        .record_turn_start(&identity(SESSION, MAIN, TURN), TURN, None)
        .expect("turn recorded");
    store
}

fn open_store_with_retention(root: &Path, policy: RetentionPolicy) -> Store {
    let mut options = StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1);
    options.retention = Some(policy);
    Store::open(options).expect("store opens")
}

fn tool_context(session: &str, branch: &str) -> ToolContext {
    ToolContext {
        identity: identity(session, branch, TURN).with_operation("operation:recall"),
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

fn body_of(execution: &pet_kernel::ports::ToolExecution) -> String {
    String::from_utf8(execution.output.clone().unwrap_or_default()).unwrap_or_default()
}

fn model_event(id: &str, event_identity: &Identity, text: &str) -> NewEvent {
    NewEvent::new(
        id,
        Category::ModelMessage,
        event_identity,
        json!({
            "requestId": "request:recall-vis",
            "providerId": "provider:recall-vis",
            "modelId": "model:recall-vis",
            "blocks": [{"kind": "text", "text": text}],
        }),
    )
}

fn user_event(store: &Store, id: &str, event_identity: &Identity, text: &str) -> (String, u64) {
    let blob = store.put_blob(text.as_bytes()).expect("blob");
    let written = store
        .append_events(vec![NewEvent::new(
            id.to_string(),
            Category::UserIntent,
            event_identity,
            json!({
                "submissionId": format!("submission:{id}"),
                "acceptanceReceiptRef": format!("receipt:{id}"),
                "intentKind": "user_message",
                "sourceKind": "ui",
                "payloadDigest": pet_kernel::canonical::payload_digest(
                    &json!({"text": text})
                )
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
        )])
        .expect("user event");
    (written[0].event_id.clone(), written[0].sequence)
}

fn output_event(
    store: &Store,
    id: &str,
    event_identity: &Identity,
    operation: &str,
    bytes: &[u8],
) -> (String, u64, String) {
    let blob = store.put_blob(bytes).expect("output blob");
    let digest = blob.digest.clone();
    let reference = serde_json::to_value(&blob).expect("blobref");
    let written = store
        .append_events(vec![NewEvent::new(
            id.to_string(),
            Category::ToolResult,
            &event_identity.with_operation(operation),
            json!({
                "operationId": operation,
                "outcome": "succeeded",
                "pairState": "paired",
                "outputRef": reference,
                "outputDigest": digest,
                "summary": format!("result {id}"),
            }),
        )])
        .expect("output event");
    (written[0].event_id.clone(), written[0].sequence, digest)
}

fn tool_call_event(id: &str, event_identity: &Identity, operation: &str, tool: &str) -> NewEvent {
    NewEvent::new(
        id.to_string(),
        Category::ToolCall,
        &event_identity.with_operation(operation),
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

fn result_event(id: &str, event_identity: &Identity, operation: &str, summary: &str) -> NewEvent {
    NewEvent::new(
        id.to_string(),
        Category::ToolResult,
        &event_identity.with_operation(operation),
        json!({
            "operationId": operation,
            "outcome": "succeeded",
            "pairState": "paired",
            "summary": summary,
        }),
    )
}

fn record_ids(execution: &pet_kernel::ports::ToolExecution) -> Vec<String> {
    execution
        .details
        .as_ref()
        .and_then(|details| details["records"].as_array())
        .map(|records| {
            records
                .iter()
                .filter_map(|record| record["eventId"].as_str().map(str::to_string))
                .collect()
        })
        .unwrap_or_default()
}

fn hit_sequences(execution: &pet_kernel::ports::ToolExecution) -> Vec<u64> {
    execution
        .details
        .as_ref()
        .and_then(|details| details["hits"].as_array())
        .map(|hits| {
            hits.iter()
                .filter_map(|hit| hit["sequence"].as_u64())
                .collect()
        })
        .unwrap_or_default()
}

fn record_sequences(execution: &pet_kernel::ports::ToolExecution) -> Vec<u64> {
    execution
        .details
        .as_ref()
        .and_then(|details| details["records"].as_array())
        .map(|records| {
            records
                .iter()
                .filter_map(|record| record["sequence"].as_u64())
                .collect()
        })
        .unwrap_or_default()
}

fn hit_event_ids(execution: &pet_kernel::ports::ToolExecution) -> Vec<String> {
    execution
        .details
        .as_ref()
        .and_then(|details| details["hits"].as_array())
        .map(|hits| {
            hits.iter()
                .filter_map(|hit| hit["eventId"].as_str().map(str::to_string))
                .collect()
        })
        .unwrap_or_default()
}

fn append_published(store: &Store, event_identity: &Identity, event: NewEvent) -> (String, u64) {
    let written = store.append_events(vec![event]).expect("append event");
    let sequence = written[0].sequence;
    store
        .publish_through(
            &event_identity.session_id,
            &event_identity.branch_id,
            sequence,
        )
        .expect("publish event");
    (written[0].event_id.clone(), sequence)
}

fn canonical_pairs(store: &Store, branch: &str) -> Vec<(String, u64)> {
    store
        .canonical_history(SESSION, branch, 0)
        .expect("canonical history")
        .events
        .iter()
        .map(|event| (event.event_id.clone(), event.sequence))
        .collect()
}

#[tokio::test]
async fn publish_and_clear_gate_id_sequence_range_and_search() {
    let root = temp_root("clear");
    let store = open_store(&root);
    let main_id = identity(SESSION, MAIN, TURN);

    let (unpublished_id, unpublished_seq) = {
        let event = model_event("event:unpublished", &main_id, "amber unpublished body");
        let written = store.append_events(vec![event]).expect("append");
        (written[0].event_id.clone(), written[0].sequence)
    };
    let tool = recall_tool(&store);
    let ctx = tool_context(SESSION, MAIN);

    let before_publish = call(&tool, &ctx, json!({"id": unpublished_id})).await;
    assert_ne!(
        before_publish.outcome,
        Outcome::Succeeded,
        "an unpublished record is not history"
    );
    assert!(!body_of(&before_publish).contains("amber unpublished body"));
    let seq_before_publish = call(&tool, &ctx, json!({"sequence": unpublished_seq})).await;
    assert_ne!(seq_before_publish.outcome, Outcome::Succeeded);

    store
        .publish_through(SESSION, MAIN, unpublished_seq)
        .expect("publish");
    let after_publish = call(&tool, &ctx, json!({"id": unpublished_id})).await;
    assert_eq!(
        after_publish.outcome,
        Outcome::Succeeded,
        "{}",
        after_publish.summary
    );
    assert!(body_of(&after_publish).contains("amber unpublished body"));
    let seq_after_publish = call(&tool, &ctx, json!({"sequence": unpublished_seq})).await;
    assert_eq!(seq_after_publish.outcome, Outcome::Succeeded);

    let (cleared_id, cleared_seq) = {
        let event = model_event("event:cleared", &main_id, "sealed clear-secret body");
        let written = store.append_events(vec![event]).expect("append");
        store
            .publish_through(SESSION, MAIN, written[0].sequence)
            .expect("publish");
        (written[0].event_id.clone(), written[0].sequence)
    };
    let seen = call(&tool, &ctx, json!({"id": cleared_id})).await;
    assert_eq!(seen.outcome, Outcome::Succeeded);
    let search_before = call(&tool, &ctx, json!({"about": "clear-secret"})).await;
    assert_eq!(hit_sequences(&search_before), [cleared_seq]);

    store
        .invalidate_history_memory(&main_id, "clear")
        .expect("clear");

    for query in [json!({"id": cleared_id}), json!({"sequence": cleared_seq})] {
        let refused = call(&tool, &ctx, query.clone()).await;
        assert_ne!(
            refused.outcome,
            Outcome::Succeeded,
            "cleared record must not be readable through {query}: {}",
            refused.summary
        );
        assert!(!body_of(&refused).contains("clear-secret"));
    }
    let range = call(&tool, &ctx, json!({"fromSequence": 1, "limit": 20})).await;
    assert_eq!(range.outcome, Outcome::Succeeded);
    assert!(
        record_ids(&range).is_empty(),
        "a cleared branch lists no records: {:?}",
        record_ids(&range)
    );
    let search = call(&tool, &ctx, json!({"about": "clear-secret"})).await;
    assert_eq!(search.outcome, Outcome::Succeeded);
    assert!(
        hit_sequences(&search).is_empty(),
        "search must not find cleared history: {:?}",
        hit_sequences(&search)
    );
    assert!(!body_of(&search).contains("clear-secret"));

    let (fresh_id, fresh_seq) = {
        let event = model_event("event:fresh", &main_id, "fresh after clear");
        let written = store.append_events(vec![event]).expect("append");
        store
            .publish_through(SESSION, MAIN, written[0].sequence)
            .expect("publish");
        (written[0].event_id.clone(), written[0].sequence)
    };
    let fresh = call(&tool, &ctx, json!({"id": fresh_id})).await;
    assert_eq!(fresh.outcome, Outcome::Succeeded, "{}", fresh.summary);
    let listed = call(&tool, &ctx, json!({"fromSequence": 1, "limit": 20})).await;
    assert_eq!(record_ids(&listed), vec![fresh_id]);
    assert_eq!(
        fresh_seq,
        listed.details.as_ref().unwrap()["records"][0]["sequence"]
            .as_u64()
            .unwrap()
    );

    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test]
async fn tool_name_pairing_does_not_reach_across_a_clear() {
    let root = temp_root("tool-name");
    let store = open_store(&root);
    let main_id = identity(SESSION, MAIN, TURN);

    let old_call = tool_call_event("event:old-call", &main_id, "operation:stale", "fs.read");
    let written = store.append_events(vec![old_call]).expect("append call");
    store
        .publish_through(SESSION, MAIN, written[0].sequence)
        .expect("publish");
    store
        .invalidate_history_memory(&main_id, "clear")
        .expect("clear");

    let new_result = result_event(
        "event:new-result",
        &main_id,
        "operation:stale",
        "amber compiled after clear",
    );
    let written = store
        .append_events(vec![new_result])
        .expect("append result");
    store
        .publish_through(SESSION, MAIN, written[0].sequence)
        .expect("publish");

    let tool = recall_tool(&store);
    let ctx = tool_context(SESSION, MAIN);
    let listed = call(&tool, &ctx, json!({"fromSequence": 1, "limit": 20})).await;
    assert_eq!(listed.outcome, Outcome::Succeeded, "{}", listed.summary);
    let records = listed.details.as_ref().unwrap()["records"]
        .as_array()
        .expect("records");
    assert!(
        records.is_empty(),
        "without its cleared call the result is explicit-handle audit data, not prompt history: {records:?}"
    );
    let by_id = call(&tool, &ctx, json!({"id": "event:new-result"})).await;
    assert_eq!(by_id.outcome, Outcome::Succeeded);
    assert!(by_id.details.as_ref().unwrap()["records"][0]["toolName"].is_null());
    let search = call(
        &tool,
        &ctx,
        json!({"about": "amber compiled", "tool": "fs.read"}),
    )
    .await;
    assert_eq!(search.outcome, Outcome::Succeeded);
    assert!(
        hit_sequences(&search).is_empty(),
        "a cleared call cannot make a result searchable under its tool: {:?}",
        hit_sequences(&search)
    );

    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test]
async fn forks_and_second_fork_inherit_only_visible_records_through_their_cuts() {
    let root = temp_root("fork");
    let store = open_store(&root);
    let main_id = identity(SESSION, MAIN, TURN);

    let (_, anchor_one) = user_event(&store, "event:anchor-one", &main_id, "first anchor");
    store
        .publish_through(SESSION, MAIN, anchor_one)
        .expect("publish anchor");
    let (pre_id, pre_seq, pre_digest) = output_event(
        &store,
        "event:pre-cut",
        &main_id,
        "operation:pre",
        b"pre-cut output body",
    );
    store
        .publish_through(SESSION, MAIN, pre_seq)
        .expect("publish pre");
    let (_, anchor_two) = user_event(&store, "event:anchor-two", &main_id, "fork anchor");
    store
        .publish_through(SESSION, MAIN, anchor_two)
        .expect("publish anchor two");
    let (post_id, post_seq, post_digest) = output_event(
        &store,
        "event:post-cut",
        &main_id,
        "operation:post",
        b"post-cut output body",
    );
    store
        .publish_through(SESSION, MAIN, post_seq)
        .expect("publish post");
    assert_eq!(pre_seq, 2);
    assert_eq!(anchor_two, 3);
    assert_eq!(post_seq, 4);

    store
        .record_branch_fork(BranchForkRequest::recall(
            &main_id,
            "event:fork-one",
            "branch:fork-one",
            TURN,
            "event:anchor-two",
        ))
        .expect("fork one recorded");

    let tool = recall_tool(&store);
    let main_ctx = tool_context(SESSION, MAIN);
    let fork_ctx = tool_context(SESSION, "branch:fork-one");

    let inherited = call(&tool, &fork_ctx, json!({"id": pre_id})).await;
    assert_eq!(
        inherited.outcome,
        Outcome::Succeeded,
        "a pre-cut parent record is inherited: {}",
        inherited.summary
    );
    assert!(body_of(&inherited).contains(&pre_id) || !body_of(&inherited).is_empty());

    let post_cut = call(&tool, &fork_ctx, json!({"id": post_id})).await;
    assert_ne!(
        post_cut.outcome,
        Outcome::Succeeded,
        "a parent record above the cut is not inherited"
    );
    assert_eq!(
        post_cut.error_class,
        Some(ErrorClass::ExternalError),
        "an out-of-lineage record is refused by the scope gate"
    );
    assert!(!body_of(&post_cut).contains("post-cut"));

    let pre_digest_answer = call(&tool, &fork_ctx, json!({"digest": pre_digest})).await;
    assert_eq!(
        pre_digest_answer.outcome,
        Outcome::Succeeded,
        "a digest referenced before the cut is readable: {}",
        pre_digest_answer.summary
    );
    assert_eq!(body_of(&pre_digest_answer), "pre-cut output body");

    let post_digest_answer = call(&tool, &fork_ctx, json!({"digest": post_digest})).await;
    assert_ne!(
        post_digest_answer.outcome,
        Outcome::Succeeded,
        "only a cut-after reference must not make the digest readable"
    );
    assert!(body_of(&post_digest_answer).is_empty());

    let fork_id = identity(SESSION, "branch:fork-one", TURN);
    let (_, child_anchor) = user_event(&store, "event:child-anchor", &fork_id, "child anchor");
    store
        .publish_through(SESSION, "branch:fork-one", child_anchor)
        .expect("publish child anchor");
    let (child_own_id, child_own_seq, _child_own_digest) = output_event(
        &store,
        "event:child-own",
        &fork_id,
        "operation:child",
        b"child only output",
    );
    store
        .publish_through(SESSION, "branch:fork-one", child_own_seq)
        .expect("publish child own");

    store
        .record_branch_fork(BranchForkRequest::recall(
            &fork_id,
            "event:fork-two",
            "branch:fork-two",
            TURN,
            "event:child-anchor",
        ))
        .expect("fork two recorded");

    let second_ctx = tool_context(SESSION, "branch:fork-two");
    let second_list = call(&tool, &second_ctx, json!({"fromSequence": 1, "limit": 20})).await;
    assert_eq!(
        second_list.outcome,
        Outcome::Succeeded,
        "{}",
        second_list.summary
    );
    assert_eq!(
        record_ids(&second_list),
        vec!["event:anchor-one".to_string()],
        "the inherited user record remains, while a result without its call is not prompt history"
    );
    assert_eq!(record_sequences(&second_list), vec![1]);
    let cut_zero_sequence = call(&tool, &second_ctx, json!({"sequence": 3})).await;
    assert_ne!(
        cut_zero_sequence.outcome,
        Outcome::Succeeded,
        "the higher branch's cut=0 own records do not occupy lineage positions"
    );
    let cut_zero_search = call(&tool, &second_ctx, json!({"about": "first anchor"})).await;
    assert_eq!(
        cut_zero_search.outcome,
        Outcome::Succeeded,
        "{}",
        cut_zero_search.summary
    );
    assert_eq!(hit_sequences(&cut_zero_search), vec![1]);
    let inherited_twice = call(&tool, &second_ctx, json!({"id": pre_id})).await;
    assert_eq!(
        inherited_twice.outcome,
        Outcome::Succeeded,
        "the grandparent's pre-cut record survives two cuts: {}",
        inherited_twice.summary
    );
    let grandparent_post = call(&tool, &second_ctx, json!({"id": post_id})).await;
    assert_ne!(grandparent_post.outcome, Outcome::Succeeded);
    let child_late = call(&tool, &second_ctx, json!({"id": child_own_id})).await;
    assert_ne!(
        child_late.outcome,
        Outcome::Succeeded,
        "the intermediate parent's after-cut record is not inherited"
    );
    let digest_twice = call(&tool, &second_ctx, json!({"digest": pre_digest})).await;
    assert_eq!(digest_twice.outcome, Outcome::Succeeded);
    assert_eq!(body_of(&digest_twice), "pre-cut output body");
    let second_post_digest = call(&tool, &second_ctx, json!({"digest": post_digest})).await;
    assert_ne!(second_post_digest.outcome, Outcome::Succeeded);

    // The main branch still reads its own post-cut record and output.
    let main_post = call(&tool, &main_ctx, json!({"id": post_id})).await;
    assert_eq!(main_post.outcome, Outcome::Succeeded);
    let main_digest = call(&tool, &main_ctx, json!({"digest": post_digest})).await;
    assert_eq!(main_digest.outcome, Outcome::Succeeded);

    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test]
async fn clear_hides_inherited_records_and_digests_from_a_fork() {
    let root = temp_root("fork-clear");
    let store = open_store(&root);
    let main_id = identity(SESSION, MAIN, TURN);

    let (_, anchor_one) = user_event(&store, "event:anchor-one", &main_id, "anchor one");
    store
        .publish_through(SESSION, MAIN, anchor_one)
        .expect("publish anchor one");
    let (pre_id, pre_seq, pre_digest) = output_event(
        &store,
        "event:pre-clear",
        &main_id,
        "operation:pre",
        b"cleared inherited body",
    );
    store
        .publish_through(SESSION, MAIN, pre_seq)
        .expect("publish pre");
    let (_, anchor_two) = user_event(&store, "event:anchor-two", &main_id, "anchor two");
    store
        .publish_through(SESSION, MAIN, anchor_two)
        .expect("publish anchor two");
    store
        .record_branch_fork(BranchForkRequest::recall(
            &main_id,
            "event:fork-clear",
            "branch:fork-clear",
            TURN,
            "event:anchor-two",
        ))
        .expect("fork recorded");

    let tool = recall_tool(&store);
    let main_ctx = tool_context(SESSION, MAIN);
    let fork_ctx = tool_context(SESSION, "branch:fork-clear");
    assert_eq!(
        call(&tool, &fork_ctx, json!({"id": pre_id})).await.outcome,
        Outcome::Succeeded
    );
    assert_eq!(
        call(&tool, &fork_ctx, json!({"digest": pre_digest}))
            .await
            .outcome,
        Outcome::Succeeded
    );

    store
        .invalidate_history_memory(&main_id, "clear")
        .expect("clear");

    for ctx in [&main_ctx, &fork_ctx] {
        let by_id = call(&tool, ctx, json!({"id": pre_id})).await;
        assert_ne!(
            by_id.outcome,
            Outcome::Succeeded,
            "a cleared ancestor record is not inherited: {}",
            by_id.summary
        );
        let by_digest = call(&tool, ctx, json!({"digest": pre_digest})).await;
        assert_ne!(
            by_digest.outcome,
            Outcome::Succeeded,
            "a digest whose only reference was cleared is not readable: {}",
            by_digest.summary
        );
        let search = call(&tool, ctx, json!({"about": "cleared inherited"})).await;
        assert_eq!(search.outcome, Outcome::Succeeded);
        assert!(hit_sequences(&search).is_empty());
    }

    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test]
async fn another_session_reference_does_not_open_a_digest_or_record() {
    let root = temp_root("other-session");
    let store = open_store(&root);
    let other_id = identity(OTHER_SESSION, MAIN, "turn:other");
    let (_, anchor_seq) = user_event(&store, "event:other-anchor", &other_id, "other anchor");
    store
        .publish_through(OTHER_SESSION, MAIN, anchor_seq)
        .expect("publish other anchor");
    let (other_event, other_seq, other_digest) = output_event(
        &store,
        "event:other-output",
        &other_id,
        "operation:other",
        b"other session secret",
    );
    store
        .publish_through(OTHER_SESSION, MAIN, other_seq)
        .expect("publish other output");

    let tool = recall_tool(&store);
    let ctx = tool_context(SESSION, MAIN);
    let by_id = call(&tool, &ctx, json!({"id": other_event})).await;
    assert_ne!(
        by_id.outcome,
        Outcome::Succeeded,
        "another session's event id must be refused: {}",
        by_id.summary
    );
    assert!(!body_of(&by_id).contains("other session secret"));
    let by_digest = call(&tool, &ctx, json!({"digest": other_digest})).await;
    assert_ne!(
        by_digest.outcome,
        Outcome::Succeeded,
        "a digest referenced only in another session must be refused: {}",
        by_digest.summary
    );
    let range = call(&tool, &ctx, json!({"fromSequence": 1, "limit": 20})).await;
    assert_eq!(range.outcome, Outcome::Succeeded);
    assert!(record_ids(&range).is_empty());

    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test]
async fn a_shared_digest_stays_readable_while_one_valid_reference_remains() {
    let root = temp_root("shared-digest");
    let store = open_store(&root);
    let main_id = identity(SESSION, MAIN, TURN);

    let (_, anchor_one) = user_event(&store, "event:anchor-one", &main_id, "anchor one");

    store
        .publish_through(SESSION, MAIN, anchor_one)
        .expect("publish anchor one");
    let (pre_id, pre_seq, shared_digest) = output_event(
        &store,
        "event:pre-shared",
        &main_id,
        "operation:pre",
        b"shared body",
    );
    store
        .publish_through(SESSION, MAIN, pre_seq)
        .expect("publish pre");
    let (_, anchor_two) = user_event(&store, "event:anchor-two", &main_id, "anchor two");
    store
        .publish_through(SESSION, MAIN, anchor_two)
        .expect("publish anchor two");
    let (post_id, post_seq, _) = output_event(
        &store,
        "event:post-shared",
        &main_id,
        "operation:post",
        b"shared body",
    );
    store
        .publish_through(SESSION, MAIN, post_seq)
        .expect("publish post");
    assert_eq!(pre_id, "event:pre-shared");
    assert_eq!(post_id, "event:post-shared");

    // Clear hides the first reference; the second, written after the clear, remains valid.
    store
        .invalidate_history_memory(&main_id, "clear")
        .expect("clear");
    let (_, fresh_anchor) = user_event(&store, "event:anchor-three", &main_id, "anchor three");
    store
        .publish_through(SESSION, MAIN, fresh_anchor)
        .expect("publish fresh anchor");
    let (fresh_id, fresh_seq, fresh_digest) = output_event(
        &store,
        "event:fresh-shared",
        &main_id,
        "operation:fresh",
        b"shared body",
    );
    store
        .publish_through(SESSION, MAIN, fresh_seq)
        .expect("publish fresh");
    assert_eq!(fresh_id, "event:fresh-shared");
    assert_eq!(fresh_digest, shared_digest);

    let tool = recall_tool(&store);
    let ctx = tool_context(SESSION, MAIN);
    let answer = call(&tool, &ctx, json!({"digest": shared_digest})).await;
    assert_eq!(
        answer.outcome,
        Outcome::Succeeded,
        "a valid reference after clear keeps the shared digest readable: {}",
        answer.summary
    );
    assert_eq!(body_of(&answer), "shared body");

    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test]
async fn retention_hides_pruned_records_and_keeps_a_shared_digest_readable() {
    let root = temp_root("retention");
    let policy = RetentionPolicy::from_limits(1, 365 * 86_400).with_rows_per_pass(1_000);
    let store = open_store_with_retention(&root, policy);

    let first = identity(SESSION, MAIN, "turn:t1");
    store
        .record_turn_start(&first, "turn:t1", Some("submission:t1"))
        .expect("turn t1");
    let shared_blob = store
        .put_blob(b"surviving shared body")
        .expect("shared blob");
    let doomed_blob = store.put_blob(b"pruned only body").expect("doomed blob");
    let mut shared_old = user_event_payload("event:t1-shared", &first, "shared old");
    shared_old.payload["outputRef"] = serde_json::to_value(&shared_blob).expect("ref");
    let mut doomed = user_event_payload("event:t1-doomed", &first, "doomed");
    doomed.payload["outputRef"] = serde_json::to_value(&doomed_blob).expect("ref");
    let written = store
        .append_events(vec![shared_old, doomed])
        .expect("append t1");
    let old_event_ids: Vec<String> = written.iter().map(|event| event.event_id.clone()).collect();
    store
        .publish_through(SESSION, MAIN, written.last().unwrap().sequence)
        .expect("publish t1");
    store
        .record_turn_terminal("turn:t1", "completed", "event:terminal-t1")
        .expect("settle t1");

    let second = identity(SESSION, MAIN, "turn:t2");
    store
        .record_turn_start(&second, "turn:t2", Some("submission:t2"))
        .expect("turn t2");
    let mut shared_new = user_event_payload("event:t2-shared", &second, "shared new");
    shared_new.payload["outputRef"] = serde_json::to_value(&shared_blob).expect("ref");
    let written = store.append_events(vec![shared_new]).expect("append t2");
    let kept_id = written[0].event_id.clone();
    store
        .publish_through(SESSION, MAIN, written[0].sequence)
        .expect("publish t2");
    store
        .record_turn_terminal("turn:t2", "completed", "event:terminal-t2")
        .expect("settle t2");

    let tool = recall_tool(&store);
    let ctx = tool_context(SESSION, MAIN);
    let before = call(&tool, &ctx, json!({"digest": doomed_blob.digest})).await;
    assert_eq!(before.outcome, Outcome::Succeeded);

    let outcome = store.prune().expect("prune");
    assert_eq!(outcome.pruned_blobs, 1, "{outcome:?}");
    assert!(!store.blobs().exists(&doomed_blob.digest));

    for old_id in old_event_ids {
        let refused = call(&tool, &ctx, json!({"id": old_id})).await;
        assert_ne!(
            refused.outcome,
            Outcome::Succeeded,
            "a pruned record is not history: {refused:?}"
        );
    }
    let kept = call(&tool, &ctx, json!({"id": kept_id})).await;
    assert_eq!(kept.outcome, Outcome::Succeeded, "{}", kept.summary);
    let shared = call(&tool, &ctx, json!({"digest": shared_blob.digest})).await;
    assert_eq!(
        shared.outcome,
        Outcome::Succeeded,
        "a shared digest with a surviving reference stays readable: {}",
        shared.summary
    );
    assert_eq!(body_of(&shared), "surviving shared body");
    let doomed = call(&tool, &ctx, json!({"digest": doomed_blob.digest})).await;
    assert_ne!(
        doomed.outcome,
        Outcome::Succeeded,
        "a digest whose only reference was pruned is refused"
    );

    let _ = std::fs::remove_dir_all(&root);
}

fn user_event_payload(id: &str, event_identity: &Identity, text: &str) -> NewEvent {
    NewEvent::new(
        id.to_string(),
        Category::UserIntent,
        event_identity,
        json!({
            "submissionId": format!("submission:{id}"),
            "acceptanceReceiptRef": format!("receipt:{id}"),
            "intentKind": "user_message",
            "sourceKind": "ui",
            "payloadDigest": pet_kernel::canonical::payload_digest(&json!({"text": text}))
                .expect("digest"),
            "canonicalizationVersion": "g1-cjson-v1",
        }),
    )
}

fn publish_user(store: &Store, id: &str, event_identity: &Identity, text: &str) -> (String, u64) {
    let written = user_event(store, id, event_identity, text);
    store
        .publish_through(
            &event_identity.session_id,
            &event_identity.branch_id,
            written.1,
        )
        .expect("publish user");
    written
}

fn publish_output(
    store: &Store,
    id: &str,
    event_identity: &Identity,
    operation: &str,
    bytes: &[u8],
) -> (String, u64, String) {
    let written = output_event(store, id, event_identity, operation, bytes);
    store
        .publish_through(
            &event_identity.session_id,
            &event_identity.branch_id,
            written.1,
        )
        .expect("publish output");
    written
}

#[tokio::test]
async fn fork_range_sequence_boundaries_and_search_follow_canonical_lineage_positions() {
    let root = temp_root("fork-lineage");
    let store = open_store(&root);
    let main_id = identity(SESSION, MAIN, TURN);

    let (a_user_1, seq) = publish_user(
        &store,
        "event:a-user-1",
        &main_id,
        "alpha inherited user marker",
    );
    assert_eq!(seq, 1);
    let (a_answer_1, seq) = append_published(
        &store,
        &main_id,
        model_event("event:a-answer-1", &main_id, "amber inherited model marker"),
    );
    assert_eq!(seq, 2);
    let (a_call_1, seq) = append_published(
        &store,
        &main_id,
        tool_call_event("event:a-call-1", &main_id, "operation:a-read", "fs.read"),
    );
    assert_eq!(seq, 3);
    let (a_output_1, seq, a_output_digest) = publish_output(
        &store,
        "event:a-output-1",
        &main_id,
        "operation:a-read",
        b"cobalt inherited output marker",
    );
    assert_eq!(seq, 4);
    let (a_user_2, seq) = publish_user(
        &store,
        "event:a-user-2",
        &main_id,
        "alpha fork anchor excluded",
    );
    assert_eq!(seq, 5);
    let (a_answer_2, seq) = append_published(
        &store,
        &main_id,
        model_event("event:a-answer-2", &main_id, "amber post-cut excluded"),
    );
    assert_eq!(seq, 6);
    let (a_output_2, seq, _) = publish_output(
        &store,
        "event:a-output-2",
        &main_id,
        "operation:a-post",
        b"cobalt post-cut output excluded",
    );
    assert_eq!(seq, 7);

    store
        .record_branch_fork(BranchForkRequest::recall(
            &main_id,
            "event:fork-a-b",
            "branch:fork-b",
            TURN,
            &a_user_2,
        ))
        .expect("fork recorded");

    let fork_id = identity(SESSION, "branch:fork-b", TURN);
    let (b_user_1, seq) = publish_user(
        &store,
        "event:b-user-1",
        &fork_id,
        "daffron local user marker",
    );
    assert_eq!(seq, 1);
    let (b_answer_1, seq) = append_published(
        &store,
        &fork_id,
        model_event("event:b-answer-1", &fork_id, "emerald local model marker"),
    );
    assert_eq!(seq, 2);
    let (b_call_1, seq) = append_published(
        &store,
        &fork_id,
        tool_call_event("event:b-call-1", &fork_id, "operation:b-read", "fs.read"),
    );
    assert_eq!(seq, 3);
    let (b_output_1, seq, b_output_digest) = publish_output(
        &store,
        "event:b-output-1",
        &fork_id,
        "operation:b-read",
        b"saffron local output marker",
    );
    assert_eq!(seq, 4);

    let expected = vec![
        (a_user_1.clone(), 1),
        (a_answer_1.clone(), 2),
        (a_call_1.clone(), 3),
        (a_output_1.clone(), 4),
        (b_user_1.clone(), 5),
        (b_answer_1.clone(), 6),
        (b_call_1.clone(), 7),
        (b_output_1.clone(), 8),
    ];
    assert_eq!(
        canonical_pairs(&store, "branch:fork-b"),
        expected,
        "the canonical lineage numbers the parent's pre-cut records then the leaf's own"
    );

    let tool = recall_tool(&store);
    let fork_ctx = tool_context(SESSION, "branch:fork-b");
    let listed = call(&tool, &fork_ctx, json!({"fromSequence": 1, "limit": 20})).await;
    assert_eq!(listed.outcome, Outcome::Succeeded, "{}", listed.summary);
    assert_eq!(
        record_ids(&listed),
        expected
            .iter()
            .map(|(id, _)| id.clone())
            .collect::<Vec<_>>(),
        "range lists inherited pre-cut records and the fork's own, in lineage order"
    );
    assert_eq!(
        record_sequences(&listed),
        expected
            .iter()
            .map(|(_, sequence)| *sequence)
            .collect::<Vec<_>>(),
        "range reports canonical lineage positions"
    );
    assert_eq!(listed.details.as_ref().unwrap()["nextCursor"], Value::Null);
    let listed_body = body_of(&listed);
    for needle in [
        "alpha inherited user marker",
        "amber inherited model marker",
        "daffron local user marker",
        "emerald local model marker",
    ] {
        assert!(
            listed_body.contains(needle),
            "missing {needle}: {listed_body}"
        );
    }
    let records = listed.details.as_ref().unwrap()["records"]
        .as_array()
        .expect("records");
    assert_eq!(records[2]["toolName"], json!("fs.read"));
    assert_eq!(records[3]["toolName"], json!("fs.read"));
    assert_eq!(records[3]["outputDigest"], json!(a_output_digest));
    assert_eq!(records[7]["toolName"], json!("fs.read"));
    assert_eq!(records[7]["outputDigest"], json!(b_output_digest));

    for (event_id, position) in &expected {
        let answer = call(&tool, &fork_ctx, json!({"sequence": position})).await;
        assert_eq!(
            answer.outcome,
            Outcome::Succeeded,
            "sequence {position}: {}",
            answer.summary
        );
        let found = answer.details.as_ref().unwrap()["records"]
            .as_array()
            .expect("records");
        assert_eq!(found.len(), 1);
        assert_eq!(found[0]["eventId"], json!(event_id));
        assert_eq!(found[0]["sequence"], json!(position));
    }

    let by_id = call(&tool, &fork_ctx, json!({"id": &a_output_1})).await;
    assert_eq!(by_id.outcome, Outcome::Succeeded, "{}", by_id.summary);
    assert_eq!(
        by_id.details.as_ref().unwrap()["records"][0]["sequence"],
        json!(4)
    );
    let local_by_id = call(&tool, &fork_ctx, json!({"id": &b_user_1})).await;
    assert_eq!(
        local_by_id.outcome,
        Outcome::Succeeded,
        "{}",
        local_by_id.summary
    );
    assert_eq!(
        local_by_id.details.as_ref().unwrap()["records"][0]["sequence"],
        json!(5),
        "id reports the same lineage position as range and sequence"
    );
    for excluded in [&a_user_2, &a_answer_2, &a_output_2] {
        let refused = call(&tool, &fork_ctx, json!({"id": excluded})).await;
        assert_ne!(
            refused.outcome,
            Outcome::Succeeded,
            "a post-cut parent record must not be readable on the fork: {excluded}"
        );
    }

    let cut_only = call(
        &tool,
        &fork_ctx,
        json!({"fromSequence": 1, "toSequence": 4, "limit": 20}),
    )
    .await;
    assert_eq!(
        record_sequences(&cut_only),
        vec![1, 2, 3, 4],
        "toSequence stops at the fork cut"
    );
    let local_only = call(
        &tool,
        &fork_ctx,
        json!({"fromSequence": 5, "toSequence": 8, "limit": 20}),
    )
    .await;
    assert_eq!(
        record_sequences(&local_only),
        vec![5, 6, 7, 8],
        "fromSequence starts at the leaf's first lineage position"
    );
    let single_boundary = call(
        &tool,
        &fork_ctx,
        json!({"fromSequence": 4, "toSequence": 4}),
    )
    .await;
    assert_eq!(record_sequences(&single_boundary), vec![4]);
    assert_eq!(record_ids(&single_boundary), vec![a_output_1.clone()]);

    let cross_first = call(
        &tool,
        &fork_ctx,
        json!({"fromSequence": 3, "toSequence": 6, "limit": 2}),
    )
    .await;
    assert_eq!(record_sequences(&cross_first), vec![3, 4]);
    assert_eq!(
        cross_first.details.as_ref().unwrap()["nextCursor"],
        json!("seq:5..6:r:8")
    );
    let cross_second = call(&tool, &fork_ctx, json!({"cursor": "seq:5..6", "limit": 2})).await;
    assert_eq!(record_sequences(&cross_second), vec![5, 6]);
    assert_eq!(
        cross_second.details.as_ref().unwrap()["nextCursor"],
        Value::Null
    );

    let p1 = call(&tool, &fork_ctx, json!({"fromSequence": 1, "limit": 3})).await;
    assert_eq!(record_sequences(&p1), vec![1, 2, 3]);
    assert_eq!(
        p1.details.as_ref().unwrap()["nextCursor"],
        json!("seq:4..8:s")
    );
    let p2 = call(&tool, &fork_ctx, json!({"cursor": "seq:4..8", "limit": 3})).await;
    assert_eq!(record_sequences(&p2), vec![4, 5, 6]);
    assert_eq!(
        p2.details.as_ref().unwrap()["nextCursor"],
        json!("seq:7..8")
    );
    let p3 = call(&tool, &fork_ctx, json!({"cursor": "seq:7..8", "limit": 3})).await;
    assert_eq!(record_sequences(&p3), vec![7, 8]);
    assert_eq!(p3.details.as_ref().unwrap()["nextCursor"], Value::Null);
    let paged: Vec<String> = [&p1, &p2, &p3].into_iter().flat_map(record_ids).collect();
    assert_eq!(
        paged,
        expected
            .iter()
            .map(|(id, _)| id.clone())
            .collect::<Vec<_>>(),
        "pagination across the cut has no duplicate and no omission"
    );

    let from_last = call(&tool, &fork_ctx, json!({"fromSequence": 8})).await;
    assert_eq!(record_ids(&from_last), vec![b_output_1.clone()]);
    let past_end = call(
        &tool,
        &fork_ctx,
        json!({"fromSequence": 9, "toSequence": 12}),
    )
    .await;
    assert_eq!(past_end.outcome, Outcome::Succeeded);
    assert!(record_ids(&past_end).is_empty());

    for (query, sequences, ids) in [
        (json!({"about": "alpha"}), vec![1], vec![a_user_1.clone()]),
        (json!({"about": "amber"}), vec![2], vec![a_answer_1.clone()]),
        (
            json!({"about": "cobalt"}),
            vec![4],
            vec![a_output_1.clone()],
        ),
        (json!({"about": "daffron"}), vec![5], vec![b_user_1.clone()]),
        (
            json!({"about": "emerald"}),
            vec![6],
            vec![b_answer_1.clone()],
        ),
        (
            json!({"about": "saffron"}),
            vec![8],
            vec![b_output_1.clone()],
        ),
        (
            json!({"about": "marker", "tool": "fs.read"}),
            vec![4, 8],
            vec![a_output_1.clone(), b_output_1.clone()],
        ),
        (
            json!({"about": "marker", "tool": "fs.read", "toSequence": 4}),
            vec![4],
            vec![a_output_1.clone()],
        ),
    ] {
        let found = call(&tool, &fork_ctx, query.clone()).await;
        assert_eq!(
            found.outcome,
            Outcome::Succeeded,
            "{query}: {}",
            found.summary
        );
        assert_eq!(
            hit_sequences(&found),
            sequences,
            "{query} hits: {}",
            found.summary
        );
        assert_eq!(
            hit_event_ids(&found),
            ids,
            "{query} hit ids: {}",
            found.summary
        );
    }
    let inherited_hit = call(&tool, &fork_ctx, json!({"about": "alpha"})).await;
    let hits = inherited_hit.details.as_ref().unwrap()["hits"]
        .as_array()
        .expect("hits");
    assert_eq!(hits[0]["turn"], json!(1));
    assert_eq!(hits[0]["turnSequence"], json!(1));
    let local_hit = call(&tool, &fork_ctx, json!({"about": "daffron"})).await;
    let hits = local_hit.details.as_ref().unwrap()["hits"]
        .as_array()
        .expect("hits");
    assert_eq!(hits[0]["turn"], json!(2));
    assert_eq!(hits[0]["turnSequence"], json!(5));

    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test]
async fn a_second_fork_inherits_each_segment_at_canonical_positions() {
    let root = temp_root("second-fork");
    let store = open_store(&root);
    let main_id = identity(SESSION, MAIN, TURN);

    let (a_user_1, seq) = publish_user(&store, "event:a-user-1", &main_id, "alpha root marker");
    assert_eq!(seq, 1);
    let (a_answer_1, seq) = append_published(
        &store,
        &main_id,
        model_event("event:a-answer-1", &main_id, "amber root marker"),
    );
    assert_eq!(seq, 2);
    let (a_user_2, seq) =
        publish_user(&store, "event:a-user-2", &main_id, "a fork anchor excluded");
    assert_eq!(seq, 3);
    let (a_answer_2, seq) = append_published(
        &store,
        &main_id,
        model_event("event:a-answer-2", &main_id, "amber post-root excluded"),
    );
    assert_eq!(seq, 4);
    store
        .record_branch_fork(BranchForkRequest::recall(
            &main_id,
            "event:fork-a-b",
            "branch:fork-b",
            TURN,
            &a_user_2,
        ))
        .expect("first fork recorded");

    let b_id = identity(SESSION, "branch:fork-b", TURN);
    let (b_user_1, seq) =
        publish_user(&store, "event:b-user-1", &b_id, "beta parent branch marker");
    assert_eq!(seq, 1);
    let (b_answer_1, seq) = append_published(
        &store,
        &b_id,
        model_event("event:b-answer-1", &b_id, "gamma parent branch marker"),
    );
    assert_eq!(seq, 2);
    let (b_user_2, seq) = publish_user(&store, "event:b-user-2", &b_id, "b fork anchor excluded");
    assert_eq!(seq, 3);
    let (b_answer_2, seq) = append_published(
        &store,
        &b_id,
        model_event("event:b-answer-2", &b_id, "gamma post-b excluded"),
    );
    assert_eq!(seq, 4);
    store
        .record_branch_fork(BranchForkRequest::recall(
            &b_id,
            "event:fork-b-c",
            "branch:fork-c",
            TURN,
            &b_user_2,
        ))
        .expect("second fork recorded");

    let c_id = identity(SESSION, "branch:fork-c", TURN);
    let (c_user_1, seq) = publish_user(&store, "event:c-user-1", &c_id, "delta c local marker");
    assert_eq!(seq, 1);
    let (c_answer_1, seq) = append_published(
        &store,
        &c_id,
        model_event("event:c-answer-1", &c_id, "epsilon c local marker"),
    );
    assert_eq!(seq, 2);

    let expected = vec![
        (a_user_1.clone(), 1),
        (a_answer_1.clone(), 2),
        (b_user_1.clone(), 3),
        (b_answer_1.clone(), 4),
        (c_user_1.clone(), 5),
        (c_answer_1.clone(), 6),
    ];
    let canonical = store
        .canonical_history(SESSION, "branch:fork-c", 0)
        .expect("canonical history");
    assert_eq!(
        canonical
            .events
            .iter()
            .map(|event| (event.event_id.clone(), event.sequence))
            .collect::<Vec<_>>(),
        expected,
        "each ancestor segment is shifted by the sequence span of those before it"
    );
    for excluded in [&a_user_2, &a_answer_2, &b_user_2, &b_answer_2] {
        assert!(
            !canonical
                .events
                .iter()
                .any(|event| &event.event_id == excluded),
            "{} must stay above its cut",
            excluded
        );
    }

    let tool = recall_tool(&store);
    let c_ctx = tool_context(SESSION, "branch:fork-c");
    let listing = call(&tool, &c_ctx, json!({"fromSequence": 1, "limit": 20})).await;
    assert_eq!(listing.outcome, Outcome::Succeeded, "{}", listing.summary);
    assert_eq!(
        record_ids(&listing),
        expected
            .iter()
            .map(|(id, _)| id.clone())
            .collect::<Vec<_>>()
    );
    assert_eq!(
        record_sequences(&listing),
        expected
            .iter()
            .map(|(_, sequence)| *sequence)
            .collect::<Vec<_>>()
    );

    let page1 = call(&tool, &c_ctx, json!({"fromSequence": 1, "limit": 2})).await;
    assert_eq!(record_sequences(&page1), vec![1, 2]);
    assert_eq!(
        page1.details.as_ref().unwrap()["nextCursor"],
        json!("seq:3..6:s")
    );
    let page2 = call(&tool, &c_ctx, json!({"cursor": "seq:3..6", "limit": 2})).await;
    assert_eq!(record_sequences(&page2), vec![3, 4]);
    assert_eq!(
        page2.details.as_ref().unwrap()["nextCursor"],
        json!("seq:5..6")
    );
    let page3 = call(&tool, &c_ctx, json!({"cursor": "seq:5..6", "limit": 2})).await;
    assert_eq!(record_sequences(&page3), vec![5, 6]);
    assert_eq!(page3.details.as_ref().unwrap()["nextCursor"], Value::Null);
    let paged: Vec<String> = [&page1, &page2, &page3]
        .into_iter()
        .flat_map(record_ids)
        .collect();
    assert_eq!(
        paged,
        expected
            .iter()
            .map(|(id, _)| id.clone())
            .collect::<Vec<_>>(),
        "pages must not repeat or omit across two cuts"
    );

    for (event_id, position) in &expected {
        let found = call(&tool, &c_ctx, json!({"sequence": position})).await;
        assert_eq!(
            found.outcome,
            Outcome::Succeeded,
            "sequence {position}: {}",
            found.summary
        );
        assert_eq!(
            found.details.as_ref().unwrap()["records"][0]["eventId"],
            json!(event_id)
        );
        assert_eq!(
            found.details.as_ref().unwrap()["records"][0]["sequence"],
            json!(position)
        );
    }
    let inherited_by_id = call(&tool, &c_ctx, json!({"id": &b_user_1})).await;
    assert_eq!(
        inherited_by_id.outcome,
        Outcome::Succeeded,
        "{}",
        inherited_by_id.summary
    );
    assert_eq!(
        inherited_by_id.details.as_ref().unwrap()["records"][0]["sequence"],
        json!(3),
        "an intermediate segment's record is reported by its lineage position"
    );

    let b_only = call(&tool, &c_ctx, json!({"fromSequence": 3, "toSequence": 4})).await;
    assert_eq!(
        record_ids(&b_only),
        vec![b_user_1.clone(), b_answer_1.clone()]
    );
    let cross = call(&tool, &c_ctx, json!({"fromSequence": 2, "toSequence": 3})).await;
    assert_eq!(
        record_ids(&cross),
        vec![a_answer_1.clone(), b_user_1.clone()]
    );

    for (query, sequences, ids) in [
        (json!({"about": "alpha"}), vec![1], vec![a_user_1.clone()]),
        (json!({"about": "beta"}), vec![3], vec![b_user_1.clone()]),
        (json!({"about": "gamma"}), vec![4], vec![b_answer_1.clone()]),
        (json!({"about": "delta"}), vec![5], vec![c_user_1.clone()]),
        (
            json!({"about": "epsilon"}),
            vec![6],
            vec![c_answer_1.clone()],
        ),
        (
            json!({"about": "marker", "toSequence": 2}),
            vec![1, 2],
            vec![a_user_1.clone(), a_answer_1.clone()],
        ),
        (
            json!({"about": "marker"}),
            vec![1, 2, 3, 4, 5, 6],
            vec![
                a_user_1.clone(),
                a_answer_1.clone(),
                b_user_1.clone(),
                b_answer_1.clone(),
                c_user_1.clone(),
                c_answer_1.clone(),
            ],
        ),
    ] {
        let found = call(&tool, &c_ctx, query.clone()).await;
        assert_eq!(
            found.outcome,
            Outcome::Succeeded,
            "{query}: {}",
            found.summary
        );
        assert_eq!(
            hit_sequences(&found),
            sequences,
            "{query} hits: {}",
            found.summary
        );
        assert_eq!(
            hit_event_ids(&found),
            ids,
            "{query} hit ids: {}",
            found.summary
        );
    }

    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test]
async fn an_inherited_anchor_fork_keeps_only_its_prefix_and_hides_target_and_later_segments() {
    let root = temp_root("inherited-anchor-fork");
    let store = open_store(&root);
    let main_id = identity(SESSION, MAIN, TURN);

    let (a1, seq) = publish_user(&store, "event:a1", &main_id, "alpha keep marker");
    assert_eq!(seq, 1);
    let (a1_answer, seq) = append_published(
        &store,
        &main_id,
        model_event("event:a1-answer", &main_id, "amber keep marker"),
    );
    assert_eq!(seq, 2);
    let (target, seq) = publish_user(
        &store,
        "event:a2-target",
        &main_id,
        "target recalled marker",
    );
    assert_eq!(seq, 3);
    let (target_answer, seq) = append_published(
        &store,
        &main_id,
        model_event("event:a2-answer", &main_id, "amber target answer marker"),
    );
    assert_eq!(seq, 4);
    let (late_call, seq) = append_published(
        &store,
        &main_id,
        tool_call_event("event:late-call", &main_id, "operation:late", "fs.read"),
    );
    assert_eq!(seq, 5);
    let (late_result, late_seq, late_digest) = output_event(
        &store,
        "event:late-result",
        &main_id,
        "operation:late",
        b"late output marker",
    );
    assert_eq!(late_seq, 6);
    let (trigger, seq) = publish_user(&store, "event:a3-trigger", &main_id, "third trigger marker");
    assert_eq!(seq, 7);

    store
        .record_branch_fork(BranchForkRequest::recall(
            &main_id,
            "event:fork-a-b",
            "branch:b",
            TURN,
            &trigger,
        ))
        .expect("first fork recorded");
    let b_id = identity(SESSION, "branch:b", TURN);
    let (b_local, seq) = publish_user(&store, "event:b-local", &b_id, "beta intermediate marker");
    assert_eq!(seq, 1);
    store
        .record_branch_fork(BranchForkRequest::recall(
            &b_id,
            "event:fork-b-c",
            "branch:c",
            TURN,
            &target,
        ))
        .expect("inherited anchor fork recorded");
    let c_id = identity(SESSION, "branch:c", TURN);
    let (c_local, seq) = publish_user(&store, "event:c-local", &c_id, "delta new input marker");
    assert_eq!(seq, 1);

    let expected = vec![
        (a1.clone(), 1u64),
        (a1_answer.clone(), 2u64),
        (c_local.clone(), 3u64),
    ];
    assert_eq!(
        canonical_pairs(&store, "branch:c"),
        expected,
        "the inherited prefix is followed by the new input at its lineage position"
    );
    for hidden in [
        &target,
        &target_answer,
        &late_call,
        &late_result,
        &trigger,
        &b_local,
    ] {
        assert!(
            !canonical_pairs(&store, "branch:c")
                .iter()
                .any(|(event, _)| event == hidden),
            "{hidden} is at or after the inherited cut"
        );
    }

    let tool = recall_tool(&store);
    let ctx = tool_context(SESSION, "branch:c");
    let listing = call(&tool, &ctx, json!({"fromSequence": 1, "limit": 20})).await;
    assert_eq!(listing.outcome, Outcome::Succeeded, "{}", listing.summary);
    assert_eq!(
        record_ids(&listing),
        expected
            .iter()
            .map(|(event, _)| event.clone())
            .collect::<Vec<_>>()
    );
    assert_eq!(
        record_sequences(&listing),
        expected
            .iter()
            .map(|(_, sequence)| *sequence)
            .collect::<Vec<_>>()
    );
    let search = call(&tool, &ctx, json!({"about": "marker"})).await;
    assert_eq!(search.outcome, Outcome::Succeeded, "{}", search.summary);
    assert_eq!(
        hit_sequences(&search),
        vec![1, 2, 3],
        "only the visible prefix and new input are searchable: {}",
        search.summary
    );
    assert_eq!(
        hit_event_ids(&search),
        vec![a1.clone(), a1_answer.clone(), c_local.clone()]
    );
    for hidden_query in ["target recalled", "late output", "beta intermediate"] {
        let hidden = call(&tool, &ctx, json!({"about": hidden_query})).await;
        assert_eq!(hidden.outcome, Outcome::Succeeded);
        assert!(
            hit_event_ids(&hidden).is_empty(),
            "{hidden_query} was leaked: {}",
            hidden.summary
        );
    }
    for hidden_id in [&target, &target_answer, &late_result, &b_local] {
        let by_id = call(&tool, &ctx, json!({"id": hidden_id})).await;
        assert_ne!(
            by_id.outcome,
            Outcome::Succeeded,
            "an out-of-lineage id must not be served: {hidden_id} {}",
            by_id.summary
        );
    }
    let hidden_digest = call(&tool, &ctx, json!({"digest": late_digest})).await;
    assert_ne!(hidden_digest.outcome, Outcome::Succeeded);
    let above_head = call(&tool, &ctx, json!({"sequence": 4})).await;
    assert_ne!(above_head.outcome, Outcome::Succeeded);

    store
        .invalidate_history_memory(&c_id, "clear")
        .expect("clear commits on the inherited head");
    let cleared = call(&tool, &ctx, json!({"fromSequence": 1, "limit": 20})).await;
    assert_eq!(cleared.outcome, Outcome::Succeeded, "{}", cleared.summary);
    assert!(
        record_ids(&cleared).is_empty(),
        "clear hides the inherited prefix and the new input"
    );
    let cleared_search = call(&tool, &ctx, json!({"about": "marker"})).await;
    assert_eq!(cleared_search.outcome, Outcome::Succeeded);
    assert!(hit_event_ids(&cleared_search).is_empty());

    drop(store);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test]
async fn empty_branches_and_bad_inputs_stay_bounded_and_fail_closed() {
    let root = temp_root("empty-branch");
    let store = open_store(&root);
    let main_id = identity(SESSION, MAIN, TURN);

    let (a_user_1, seq) = publish_user(
        &store,
        "event:a-user-1",
        &main_id,
        "empty parent first marker",
    );
    assert_eq!(seq, 1);
    let (a_answer_1, seq) = append_published(
        &store,
        &main_id,
        model_event("event:a-answer-1", &main_id, "empty parent answer marker"),
    );
    assert_eq!(seq, 2);
    let (a_user_2, seq) = publish_user(&store, "event:a-user-2", &main_id, "empty fork anchor");
    assert_eq!(seq, 3);

    store
        .record_branch_fork(BranchForkRequest::recall(
            &main_id,
            "event:fork-empty",
            "branch:fork-empty",
            TURN,
            &a_user_2,
        ))
        .expect("fork recorded");
    let fork_id = identity(SESSION, "branch:fork-empty", TURN);
    let tool = recall_tool(&store);
    let fork_ctx = tool_context(SESSION, "branch:fork-empty");

    let empty_list = call(&tool, &fork_ctx, json!({"fromSequence": 1, "limit": 20})).await;
    assert_eq!(
        empty_list.outcome,
        Outcome::Succeeded,
        "{}",
        empty_list.summary
    );
    assert_eq!(
        record_ids(&empty_list),
        vec![a_user_1.clone(), a_answer_1.clone()]
    );
    assert_eq!(record_sequences(&empty_list), vec![1, 2]);
    assert_eq!(
        empty_list.details.as_ref().unwrap()["nextCursor"],
        Value::Null
    );
    let empty_search = call(&tool, &fork_ctx, json!({"about": "first"})).await;
    assert_eq!(
        empty_search.outcome,
        Outcome::Succeeded,
        "{}",
        empty_search.summary
    );
    assert_eq!(hit_sequences(&empty_search), vec![1]);
    assert_eq!(hit_event_ids(&empty_search), vec![a_user_1.clone()]);
    let anchor_by_id = call(&tool, &fork_ctx, json!({"id": &a_user_2})).await;
    assert_ne!(
        anchor_by_id.outcome,
        Outcome::Succeeded,
        "the anchor sits above the cut and is not inherited"
    );
    let missing_position = call(&tool, &fork_ctx, json!({"sequence": 3})).await;
    assert_ne!(missing_position.outcome, Outcome::Succeeded);
    assert_eq!(missing_position.error_class, Some(ErrorClass::NotFound));
    let empty_tail = call(&tool, &fork_ctx, json!({"fromSequence": 3})).await;
    assert_eq!(empty_tail.outcome, Outcome::Succeeded);
    assert!(record_ids(&empty_tail).is_empty());

    let (b_local, seq) = publish_user(
        &store,
        "event:b-local",
        &fork_id,
        "local after empty marker",
    );
    assert_eq!(seq, 1);
    let now_list = call(&tool, &fork_ctx, json!({"fromSequence": 1, "limit": 20})).await;
    assert_eq!(
        record_ids(&now_list),
        vec![a_user_1.clone(), a_answer_1.clone(), b_local.clone()]
    );
    assert_eq!(record_sequences(&now_list), vec![1, 2, 3]);
    let now_seq = call(&tool, &fork_ctx, json!({"sequence": 3})).await;
    assert_eq!(now_seq.outcome, Outcome::Succeeded, "{}", now_seq.summary);
    assert_eq!(
        now_seq.details.as_ref().unwrap()["records"][0]["eventId"],
        json!(b_local)
    );
    let now_search = call(&tool, &fork_ctx, json!({"about": "local after"})).await;
    assert_eq!(
        now_search.outcome,
        Outcome::Succeeded,
        "{}",
        now_search.summary
    );
    assert_eq!(hit_sequences(&now_search), vec![3]);
    let past = call(&tool, &fork_ctx, json!({"sequence": 4})).await;
    assert_ne!(past.outcome, Outcome::Succeeded);
    assert_eq!(past.error_class, Some(ErrorClass::NotFound));

    let never_ctx = tool_context(SESSION, "branch:never-written");
    let never_list = call(&tool, &never_ctx, json!({"fromSequence": 1, "limit": 20})).await;
    assert_eq!(
        never_list.outcome,
        Outcome::Succeeded,
        "{}",
        never_list.summary
    );
    assert!(record_ids(&never_list).is_empty());
    let never_seq = call(&tool, &never_ctx, json!({"sequence": 1})).await;
    assert_ne!(never_seq.outcome, Outcome::Succeeded);
    assert_eq!(never_seq.error_class, Some(ErrorClass::NotFound));
    let never_id = call(&tool, &never_ctx, json!({"id": &a_user_1})).await;
    assert_ne!(never_id.outcome, Outcome::Succeeded);
    assert_eq!(never_id.error_class, Some(ErrorClass::ExternalError));
    let never_search = call(&tool, &never_ctx, json!({"about": "first"})).await;
    assert_eq!(
        never_search.outcome,
        Outcome::Succeeded,
        "{}",
        never_search.summary
    );
    assert!(hit_sequences(&never_search).is_empty());
    assert_eq!(
        never_search.details.as_ref().unwrap()["complete"],
        json!(true)
    );

    for arguments in [
        json!({"sequence": 0}),
        json!({"fromSequence": 0}),
        json!({"fromSequence": 5, "toSequence": 2}),
        json!({"fromSequence": 1, "limit": 0}),
        json!({"fromSequence": 1, "limit": 21}),
        json!({"id": "event:a-user-1", "sequence": 1}),
        json!({"id": ""}),
        json!({"id": "not-namespaced"}),
        json!({"about": "first", "sequence": 1}),
        json!({"about": "", "fromSequence": 1}),
        json!({"about": "first", "limit": 0}),
    ] {
        assert!(
            tool.prepare(&arguments, &never_ctx).is_err(),
            "invalid arguments must be refused before reading: {arguments}"
        );
    }
    for cursor in ["seq:0", "bogus", "seq:5..2"] {
        let refused = call(&tool, &fork_ctx, json!({"cursor": cursor})).await;
        assert_ne!(
            refused.outcome,
            Outcome::Succeeded,
            "invalid cursor {cursor} must not be treated as an empty page"
        );
        assert_eq!(refused.error_class, Some(ErrorClass::InvalidInput));
    }

    let _ = std::fs::remove_dir_all(&root);
}
