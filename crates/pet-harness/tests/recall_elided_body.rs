//! An elided async-input body must be readable back, in full, through `recall`.
//!
//! The async-input page bounds what one request carries, and a message too large for the page
//! is shortened. A shortened body is only bounded rather than *dropped* if the page names a
//! handle the model can actually open — so these tests do what a model would do: render the
//! page, take the `recall` call it prints, run the real tool over the real store, and follow
//! the continuation the answer hands back until the record's text ends.
//!
//! Three things are pinned:
//!
//! * the record the page names holds the body (a `task_guidance` / `task_response` record is
//!   text a reader can open, exactly like a user message or a model answer);
//! * a body longer than one answer page is read in pages, and the pages concatenate to the
//!   body — the tail of a long message is reachable, not merely its first screen;
//! * a branch inherits the records of the branch it was forked from, so a message written
//!   before the fork cut is readable on the fork, while a record outside that lineage is
//!   still refused.

use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};

use serde_json::{json, Value};

use pet_harness::async_inputs::AsyncInputs;
use pet_harness::output_blob::StoreOutputBlob;
use pet_harness::recall_source::StoreRecall;
use pet_harness::task_messages::{read_task_branch, ResponseRecord, TaskMessages};
use pet_harness::tasks::{ChildRunner, TaskConfig, TaskRunnerParts, TaskService, TurnChildRunner};
use pet_kernel::event::{Category, ErrorClass, Outcome};
use pet_kernel::ports::{ChildResultSource, ChildTurnScope, Tool, ToolContext};
use pet_kernel::{CancelToken, Identity};
use pet_store::branch::BranchForkRequest;
use pet_store::{NewEvent, Store, StoreOptions};
use pet_tools::background::BackgroundProcesses;
use pet_tools::Recall;

const PROFILE: &str = "profile:recall-body";
const SESSION: &str = "session:recall-body";
const BRANCH: &str = "branch:main";
const TURN: &str = "turn:parent";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-recall-body-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("temp root");
    root
}

fn open_store(root: &Path) -> Store {
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        PROFILE,
        "instance:recall-body",
        1,
    ))
    .expect("store opens");
    store
        .record_turn_start(&identity(BRANCH, TURN), TURN, None)
        .expect("the parent turn is recorded");
    store
}

fn identity(branch: &str, turn: &str) -> Identity {
    Identity::new(
        PROFILE,
        "instance:recall-body",
        1,
        "backend:local-harness",
        SESSION,
        branch,
    )
    .with_turn(turn)
}

fn scope(branch: &str) -> ChildTurnScope {
    ChildTurnScope {
        session_id: SESSION.to_string(),
        branch_id: branch.to_string(),
        turn_id: TURN.to_string(),
    }
}

fn tool_context(branch: &str) -> ToolContext {
    ToolContext {
        identity: identity(branch, TURN).with_operation("operation:recall"),
        workspace_root: std::env::temp_dir(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    }
}

fn inputs_for(root: &Path, store: &Store) -> AsyncInputs {
    let holder: Arc<Mutex<Option<TaskRunnerParts>>> = Arc::new(Mutex::new(None));
    let runner = Arc::new(TurnChildRunner::new(holder));
    let tasks = TaskService::new(
        TaskConfig::new(0),
        runner as Arc<dyn ChildRunner>,
        root.join("tasks"),
    )
    .with_store(store.clone());
    let background = Arc::new(BackgroundProcesses::new());
    background.set_output_blob(Arc::new(StoreOutputBlob(store.clone())));
    AsyncInputs::new(store.clone(), tasks, background)
}

/// A child response whose body is longer than one `recall` page and ends in a marker only the
/// tail carries.
fn response_body(tag: &str) -> String {
    format!("BODY-START-{tag} {} TAIL-MARKER-{tag}", "r".repeat(7_000))
}

fn record_response(store: &Store, branch: &str, turn: &str, task_id: &str, tag: &str, body: &str) {
    let identity = identity(branch, turn);
    TaskMessages::new(store.clone())
        .response(&ResponseRecord {
            sender: identity.clone(),
            identity,
            task_id: task_id.to_string(),
            run_generation: 1,
            response_kind: "finding".to_string(),
            summary: format!("finding {tag}"),
            message: body.to_string(),
            parent_turn_id: turn.to_string(),
            operation_id: Some(format!("op:{tag}")),
        })
        .expect("the response is recorded");
}

/// The durable record id a page named: the one handle the model is given.
fn hint_id(page: &str) -> String {
    let start = page
        .find("{\"id\":\"")
        .unwrap_or_else(|| panic!("the elided page names no record to read it back from: {page}"))
        + "{\"id\":\"".len();
    let rest = &page[start..];
    let end = rest
        .find('"')
        .unwrap_or_else(|| panic!("the named record id is not closed: {page}"));
    rest[..end].to_string()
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
    String::from_utf8(execution.output.clone().unwrap_or_default()).expect("utf8 answer")
}

/// The text one answer carried, and the byte the reader must continue at.
///
/// Both are read from the answer body — the surface the model actually sees — so a page whose
/// printed continuation disagrees with the record it read cannot pass.
fn text_page(execution: &pet_kernel::ports::ToolExecution) -> (String, Option<u64>) {
    let body = body_of(execution);
    let (head, trailer) = match body.rfind("\n[record text: ") {
        Some(at) => (&body[..at], Some(&body[at..])),
        None => panic!("a record read states how much of it it carried: {body}"),
    };
    let text = match head.split_once('\n') {
        Some((_locator, rest)) => rest.to_string(),
        None => panic!("a record read names the record first: {body}"),
    };
    let next = trailer.and_then(|trailer| {
        trailer
            .split_once("\"offset\":")
            .map(|(_, rest)| {
                rest.chars()
                    .take_while(char::is_ascii_digit)
                    .collect::<String>()
                    .parse::<u64>()
                    .expect("the printed continuation carries a byte offset")
            })
            .filter(|_| trailer.contains("read on with"))
    });
    (text, next)
}

/// Reads the whole record the page named, following only the handles the answers print.
async fn read_named_record(tool: &Recall, ctx: &ToolContext, event_id: &str) -> String {
    let mut seen = String::new();
    let mut next = Some(0u64);
    let mut pages = 0usize;
    while let Some(offset) = next {
        pages += 1;
        assert!(pages < 30, "the continuation never ends: {seen}");
        let arguments = if offset == 0 {
            json!({ "id": event_id })
        } else {
            json!({ "id": event_id, "offset": offset })
        };
        let answer = call(tool, ctx, arguments).await;
        assert_eq!(
            answer.outcome,
            Outcome::Succeeded,
            "page {pages} of the named record failed: {}",
            answer.summary
        );
        let (chunk, following) = text_page(&answer);
        assert_eq!(
            seen.len() as u64,
            offset,
            "page {pages} must start at the byte the previous one stopped on"
        );
        seen.push_str(&chunk);
        next = following;
    }
    seen
}

#[tokio::test]
async fn an_elided_child_response_is_read_back_whole_through_the_named_record() {
    let root = temp_root("direct");
    let store = open_store(&root);
    let body = response_body("direct");
    record_response(&store, BRANCH, TURN, "task:msg-00", "direct", &body);

    let inputs = inputs_for(&root, &store);
    let page = inputs
        .adopted_for_turn(&scope(BRANCH))
        .expect("the unread response is offered");
    assert!(
        !page.text.contains("TAIL-MARKER-direct"),
        "the page is meant to be bounded for this test to mean anything: {}",
        page.text
    );
    let event_id = hint_id(&page.text);

    let tool = Recall::new(StoreRecall::new(store.clone()).into_source());
    let ctx = tool_context(BRANCH);
    let read = read_named_record(&tool, &ctx, &event_id).await;
    assert_eq!(
        read, body,
        "the record the page named holds the body the page elided, tail included"
    );
    assert!(
        read.ends_with("TAIL-MARKER-direct"),
        "the end of the body is the part the page could not carry"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test]
async fn a_record_text_is_read_in_pages_that_concatenate_to_the_whole_body() {
    let root = temp_root("pages");
    let store = open_store(&root);
    let body = response_body("pages");
    record_response(&store, BRANCH, TURN, "task:msg-01", "pages", &body);

    let tool = Recall::new(StoreRecall::new(store.clone()).into_source());
    let ctx = tool_context(BRANCH);
    let event_id = read_task_branch(&store, SESSION, BRANCH)
        .expect("the message lane")
        .responses[0]
        .event_id
        .clone();

    let first = call(&tool, &ctx, json!({ "id": event_id })).await;
    assert_eq!(first.outcome, Outcome::Succeeded, "{}", first.summary);
    let (served, next) = text_page(&first);
    let next = next.expect("a body this long cannot be one answer page");
    assert!(
        body_of(&first).len() <= pet_kernel::tool_delivery::TOOL_PAGE_PAYLOAD_CONSERVATIVE_BYTES,
        "an answer that ignores its own page is a page the context layer elides"
    );
    assert!(
        !body_of(&first).contains("TAIL-MARKER"),
        "the first page must not claim the whole body"
    );
    assert_eq!(
        &body[..served.len()],
        served.as_str(),
        "the first page is the head of the body, cut on a character boundary"
    );
    assert_eq!(
        next,
        served.len() as u64,
        "the continuation starts where the page stopped"
    );

    let read = read_named_record(&tool, &ctx, &event_id).await;
    assert_eq!(read, body, "the pages concatenate to exactly the body");
    let _ = std::fs::remove_dir_all(&root);
}

/// A fork inherits the messages written before its cut; the page on the fork names a record on
/// the parent branch, and that record must still be readable from the fork.
#[tokio::test]
async fn a_forked_branch_reads_the_message_its_page_named_on_the_parent() {
    let root = temp_root("fork");
    let store = open_store(&root);
    let main = identity(BRANCH, TURN);

    // The anchor a fork needs is a published user message with history before it.
    let seed_user = |label: &str, text: &str| {
        let blob = store.put_blob(text.as_bytes()).expect("blob");
        let written = store
            .append_events(vec![NewEvent::new(
                format!("event:{label}-user"),
                Category::UserIntent,
                &main,
                json!({
                    "submissionId": format!("submission:{label}"),
                    "acceptanceReceiptRef": format!("receipt:{label}"),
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
            .expect("user message");
        store
            .publish_through(SESSION, BRANCH, written[0].sequence)
            .expect("publish");
        written[0].event_id.clone()
    };
    seed_user("first", "the turn the fork starts from");
    // The message is written **before** the cut, so the fork inherits it: the cut is the
    // anchor's sequence, and a record above it belongs to the parent's later history only.
    let body = response_body("fork");
    record_response(&store, BRANCH, TURN, "task:msg-02", "fork", &body);
    let anchor = seed_user("fork-anchor", "the work before the fork");
    store
        .record_branch_fork(BranchForkRequest::recall(
            &main,
            "event:fork-record",
            "branch:forked",
            TURN,
            &anchor,
        ))
        .expect("fork recorded");

    // The fork inherits the pre-cut response, and its page names the parent's record.
    let inputs = inputs_for(&root, &store);
    let page = inputs
        .adopted_for_turn(&scope("branch:forked"))
        .expect("the inherited response is offered on the fork");
    assert!(
        page.text.contains("finding fork"),
        "the inherited response is shown: {}",
        page.text
    );
    let event_id = hint_id(&page.text);
    let facts = read_task_branch(&store, SESSION, "branch:forked").expect("fork lane");
    assert_eq!(
        facts.responses[0].event_id, event_id,
        "the page named the record the lane holds"
    );
    assert_eq!(
        facts.responses[0].identity.branch_id, BRANCH,
        "a pre-cut message is stored on the branch that wrote it, not on the fork"
    );

    let tool = Recall::new(StoreRecall::new(store.clone()).into_source());
    let read = read_named_record(&tool, &tool_context("branch:forked"), &event_id).await;
    assert_eq!(
        read, body,
        "the fork reads the parent's record it was shown, tail included"
    );

    // A record outside the lineage stays refused: the fork does not inherit records written
    // after its cut.
    record_response(
        &store,
        BRANCH,
        TURN,
        "task:msg-03",
        "post-cut",
        "a message the fork never saw",
    );
    let after_cut = read_task_branch(&store, SESSION, BRANCH)
        .expect("main lane")
        .responses
        .iter()
        .find(|fact| fact.task_id == "task:msg-03")
        .expect("the post-cut response")
        .event_id
        .clone();
    let refused = call(
        &tool,
        &tool_context("branch:forked"),
        json!({ "id": after_cut }),
    )
    .await;
    assert_ne!(
        refused.outcome,
        Outcome::Succeeded,
        "a record above the fork cut is not this branch's history: {:?}",
        refused.details
    );
    assert_eq!(refused.error_class, Some(ErrorClass::ExternalError));
    assert!(
        !body_of(&refused).contains("the fork never saw"),
        "a refused record is not partly reported"
    );
    let _ = std::fs::remove_dir_all(&root);
}
