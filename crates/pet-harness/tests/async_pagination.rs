//! Unread async inputs are paged into one request at a time, within a token budget.
//!
//! Everything a request carries is spent from the same window, so "all unread child, exec and
//! message text goes into the next request" is not a policy that can survive a busy session:
//! the day the unread set is larger than the window, every request is too large and the turn
//! makes no progress at all — the same block arrives again, nothing is ever answered, nothing
//! is ever accepted, and the queue never drains.
//!
//! The rules asserted here:
//!
//! * a page is bounded by a real token budget, measured with the same estimator the prompt
//!   assembler uses — including a lane whose fixed fields (a long id, a Chinese summary) are
//!   most of a line;
//! * a page names exactly the receipts it showed: a receipt never travels for a fact the page
//!   did not put in front of the model, and the fact is not carried past the budget to pay for
//!   it;
//! * pages arrive in durable order, none twice, none skipped, and the queue drains in a
//!   bounded number of requests — compared against receipts read from the durable log, never
//!   against whatever the page happened to print;
//! * a body too long for the budget is elided with the record it lives in named, so bounding
//!   the block never turns into dropping the fact;
//! * the user's own message is never the thing that gives way;
//! * a turn that stops at once, a request that fails, and a restart in the middle of a queue
//!   each leave the ledger honest: exactly the answered requests consume their pages.

use std::collections::BTreeSet;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};

use serde_json::{json, Value};

use pet_harness::async_inputs::AsyncInputs;
use pet_harness::child_results::{PageBudget, ASYNC_ADOPTION_TOKEN_BUDGET};
use pet_harness::output_blob::StoreOutputBlob;
use pet_harness::task_messages::{
    read_task_branch, render_message_page, GuidanceRecord, ResponseFact, ResponseRecord,
    TaskMessages,
};
use pet_harness::tasks::{ChildRunner, TaskConfig, TaskRunnerParts, TaskService, TurnChildRunner};
use pet_kernel::event::Category;
use pet_kernel::ports::{ChildAdoption, ChildResultSource, ChildTurnScope};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering,
    TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_store::{NewEvent, Store, StoreOptions, TaskResultRow};
use pet_tools::background::BackgroundProcesses;

const SESSION: &str = "session:paging";
const BRANCH: &str = "branch:main";
const TURN: &str = "turn:parent";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-async-pagination-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("temp root");
    root
}

fn parent_identity(turn: &str) -> Identity {
    Identity::new(
        "profile:paging",
        "instance:paging",
        1,
        "backend:local-harness",
        SESSION,
        BRANCH,
    )
    .with_turn(turn)
}

fn open_store(root: &Path, label: &str) -> Store {
    let store = Store::open(StoreOptions::new(
        root.join(format!("store-{label}")),
        "profile:paging",
        "instance:paging",
        1,
    ))
    .expect("store opens");
    let identity = parent_identity(TURN);
    store
        .record_turn_start(&identity, TURN, None)
        .expect("the parent turn is recorded");
    store
}

fn scope() -> ChildTurnScope {
    ChildTurnScope {
        session_id: SESSION.to_string(),
        branch_id: BRANCH.to_string(),
        turn_id: TURN.to_string(),
    }
}

fn result_row(task_id: &str, summary: &str) -> TaskResultRow {
    TaskResultRow {
        task_id: task_id.to_string(),
        parent_turn_id: TURN.to_string(),
        result_revision: 1,
        kind: "committed".to_string(),
        summary: summary.to_string(),
        result_ref: format!("task-result://{task_id}/1"),
        artifact_refs: "[]".to_string(),
        verification_state: "verified".to_string(),
        base_digest: "blake3:base".to_string(),
        changed_paths: "[]".to_string(),
        requests_used: 2,
        recorded_at: "2026-11-18T00:01:00.000Z".to_string(),
        consumed_at: None,
        merge_committed_at: None,
        merge_claim_at: None,
    }
}

/// A `TaskService` and background registry the `AsyncInputs` fixture needs; no child runs.
fn task_parts(root: &Path, store: &Store) -> (Arc<TaskService>, Arc<BackgroundProcesses>) {
    let holder: Arc<Mutex<Option<TaskRunnerParts>>> = Arc::new(Mutex::new(None));
    let runner = Arc::new(TurnChildRunner::new(Arc::clone(&holder)));
    let tasks = TaskService::new(
        TaskConfig::new(0),
        runner as Arc<dyn ChildRunner>,
        root.join("tasks"),
    )
    .with_store(store.clone());
    let background = Arc::new(BackgroundProcesses::new());
    background.set_output_blob(Arc::new(StoreOutputBlob(store.clone())));
    (tasks, background)
}

fn inputs_for(root: &Path, store: &Store, budget: u64) -> AsyncInputs {
    let (tasks, background) = task_parts(root, store);
    AsyncInputs::new(store.clone(), tasks, background).with_token_budget(budget)
}

fn response(store: &Store, index: usize, body: &str) {
    let identity = parent_identity(TURN);
    TaskMessages::new(store.clone())
        .response(&ResponseRecord {
            sender: identity.clone(),
            identity,
            task_id: format!("task:msg-{index:02}"),
            run_generation: 1,
            response_kind: "finding".to_string(),
            summary: format!("finding {index}"),
            message: body.to_string(),
            parent_turn_id: TURN.to_string(),
            operation_id: None,
        })
        .expect("a child response is recorded");
}

/// Big enough that the unread set cannot fit one bounded page, small enough to render fast.
const RESULTS: usize = 24;
const MESSAGES: usize = 10;

fn seed(store: &Store) {
    for index in 0..RESULTS {
        let task_id = format!("task:res-{index:02}");
        store
            .task_record_result(result_row(
                &task_id,
                &format!("RESULT-{index:02} {}", "r".repeat(2_000)),
            ))
            .expect("result recorded");
    }
    for index in 0..MESSAGES {
        response(
            store,
            index,
            &format!("MESSAGE-{index:02} {}", "m".repeat(2_000)),
        );
    }
}

/// The receipts the durable log says are owed, per lane and in the order the lane renders.
///
/// Read from the log rather than from a page: a receipt a page prints that the log does not
/// owe, or a log fact a page never prints, must both be visible to the test. The two lanes are
/// kept apart because they are paged independently — a page shows a prefix of each, results
/// before messages.
struct Owed {
    results: Vec<String>,
    responses: Vec<String>,
}

impl Owed {
    fn all(&self) -> Vec<String> {
        self.results
            .iter()
            .chain(self.responses.iter())
            .cloned()
            .collect()
    }
}

fn owed(store: &Store) -> Owed {
    let history = store
        .canonical_history(SESSION, BRANCH, 0)
        .expect("the branch history");
    let mut results: Vec<String> = Vec::new();
    let mut responses: Vec<String> = Vec::new();
    for event in &history.events {
        match event.payload.get("kind").and_then(Value::as_str) {
            Some(pet_store::tasks::TASK_RESULT_EVENT_KIND) => {
                let receipt = pet_store::tasks::result_receipt(
                    event.payload["taskId"].as_str().expect("taskId"),
                    event.payload["resultRevision"]
                        .as_u64()
                        .expect("resultRevision"),
                );
                if !results.contains(&receipt) {
                    results.push(receipt);
                }
            }
            Some("task_response") => {
                responses.push(format!(
                    "reply:{}@{}",
                    event.payload["responseId"].as_str().expect("responseId"),
                    event.payload["runGeneration"]
                        .as_u64()
                        .expect("runGeneration")
                ));
            }
            _ => {}
        }
    }
    Owed { results, responses }
}

/// The receipts of the `task_response` records, computed from the payloads the log holds.
fn durable_response_receipts(store: &Store) -> Vec<String> {
    owed(store).responses
}

/// The receipt one page marker names, resolved through the ledger.
fn receipt_for_marker(store: &Store, marker: &str) -> String {
    if let Some(index) = marker.strip_prefix("RESULT-") {
        return format!("task:res-{index}@1");
    }
    let task_id = format!(
        "task:msg-{}",
        marker.strip_prefix("MESSAGE-").expect("a message marker")
    );
    for event in store
        .canonical_history(SESSION, BRANCH, 0)
        .expect("the branch history")
        .events
    {
        if event.payload.get("kind").and_then(Value::as_str) == Some("task_response")
            && event.payload["taskId"].as_str() == Some(task_id.as_str())
        {
            return format!(
                "reply:{}@{}",
                event.payload["responseId"].as_str().expect("responseId"),
                event.payload["runGeneration"]
                    .as_u64()
                    .expect("runGeneration")
            );
        }
    }
    panic!("the ledger holds no response from {task_id}");
}

/// The record a receipt names, as a page would print it.
///
/// A result names its task id; a reply names its `response:<digest>`. A page that carries the
/// receipt but not the name showed the model nothing it can act on.
fn named_by(receipt: &str) -> &str {
    match receipt.strip_prefix("reply:") {
        Some(rest) => rest.rsplit_once('@').map(|(id, _)| id).expect("reply id"),
        None => receipt.rsplit_once('@').map(|(id, _)| id).expect("task id"),
    }
}

fn block_tokens(adoption: &ChildAdoption) -> u64 {
    pet_context::estimate_tokens(&adoption.text)
}

fn block_of(request: &pet_kernel::ports::ProviderRequest) -> String {
    request
        .messages
        .iter()
        .map(|message| message.text.as_str())
        .collect::<Vec<_>>()
        .join("\n")
}

const ASYNC_HEADINGS: &[&str] = &[
    "## Results from the subtasks",
    "## Messages from your child tasks",
    "## Guidance from the coordinator",
    "## Background processes that finished",
    "## Async inputs temporarily unavailable",
    "## Subtask results temporarily unavailable",
    "## Subtasks in flight",
];

/// The async-input block(s) one request carries, apart from the system prompt and conversation
/// around them.
fn async_block(request: &pet_kernel::ports::ProviderRequest) -> String {
    request
        .messages
        .iter()
        .filter(|message| {
            let text = message.text.trim_start();
            ASYNC_HEADINGS
                .iter()
                .any(|heading| text.starts_with(heading))
        })
        .map(|message| message.text.as_str())
        .collect::<Vec<_>>()
        .join("\n")
}

/// Every page in order, each checked against the ledger before it is consumed.
///
/// The rules are checked per page, not on a deduplicated union at the end: a page that shows
/// the same fact twice, or that hands back a receipt for a line it elided past the budget,
/// would disappear in a set comparison. `start` is how much of each lane an earlier source
/// already consumed — a restart continues the queue rather than replaying it.
fn drain(
    inputs: &AsyncInputs,
    store: &Store,
    budget: u64,
    start: (usize, usize),
) -> Vec<ChildAdoption> {
    let expected = owed(store);
    let scope = scope();
    let mut pages: Vec<ChildAdoption> = Vec::new();
    let (mut results_seen, mut responses_seen) = start;
    while let Some(adoption) = inputs.adopted_for_turn(&scope) {
        assert!(
            pages.len() < 200,
            "the queue never drains after {} pages; still owed: {} result(s), {} response(s)",
            pages.len(),
            expected.results.len() - results_seen,
            expected.responses.len() - responses_seen
        );
        let tokens = block_tokens(&adoption);
        assert!(
            tokens <= budget,
            "page {} carries {tokens} tokens against a {budget}-token budget: {}",
            pages.len() + 1,
            adoption.text
        );
        assert!(
            !adoption.refs.is_empty(),
            "a page that shows nothing must not be offered: {}",
            adoption.text
        );
        // A receipt is a claim that the fact was shown. The claim is checked against the page
        // itself and against the lane's ledger order.
        let mut results_in_page = 0usize;
        let mut replies_in_page = 0usize;
        for reference in &adoption.refs {
            assert!(
                adoption.text.contains(named_by(reference)),
                "the page confirms `{reference}` without showing it: {}",
                adoption.text
            );
            if reference.starts_with("reply:") {
                let next = expected.responses.get(responses_seen).unwrap_or_else(|| {
                    panic!("the page names `{reference}`, which the ledger does not owe")
                });
                assert_eq!(
                    reference,
                    next,
                    "page {} named `{reference}` where the message lane's next receipt is `{next}`",
                    pages.len() + 1
                );
                responses_seen += 1;
                replies_in_page += 1;
            } else {
                let next = expected.results.get(results_seen).unwrap_or_else(|| {
                    panic!("the page names `{reference}`, which the ledger does not owe")
                });
                assert_eq!(
                    reference,
                    next,
                    "page {} named `{reference}` where the result lane's next receipt is `{next}`",
                    pages.len() + 1
                );
                results_seen += 1;
                results_in_page += 1;
            }
        }
        // Rendered results first, messages second: a page that put a child's report above the
        // result it reports on showed the model the wrong order.
        if results_in_page > 0 && replies_in_page > 0 {
            let first_reply = adoption
                .refs
                .iter()
                .position(|reference| reference.starts_with("reply:"))
                .expect("a reply receipt");
            assert!(
                adoption.refs[first_reply..]
                    .iter()
                    .all(|reference| reference.starts_with("reply:")),
                "the page's lanes are out of order: {:?}",
                adoption.refs
            );
        }
        inputs.accepted(&scope, &adoption.refs);
        pages.push(adoption);
    }
    assert_eq!(
        results_seen,
        expected.results.len(),
        "every owed result arrived"
    );
    assert_eq!(
        responses_seen,
        expected.responses.len(),
        "every owed message arrived"
    );
    pages
}

/// Every page fits the budget, names exactly what it showed, and the queue drains once.
#[test]
fn pages_are_budgeted_ordered_and_drained_without_loss_or_duplication() {
    let root = temp_root("drain");
    let store = open_store(&root, "drain");
    seed(&store);
    let budget = ASYNC_ADOPTION_TOKEN_BUDGET;
    let inputs = inputs_for(&root, &store, budget);

    let pages = drain(&inputs, &store, budget, (0, 0));
    assert!(
        pages.len() >= 3,
        "a set this much larger than the budget cannot be one page: {}",
        pages.len()
    );
    assert!(
        pages
            .iter()
            .any(|page| page.text.contains("more") && page.text.contains("pending")),
        "a paged block has to tell the model that more is on its way, or it reads the page as \
         the whole truth"
    );

    // Nothing was decoded that the page did not need, and every fact the pages showed is
    // marked read in the store's own ledger.
    let counts = store.read_counts();
    assert_eq!(
        counts.full_log_rows, 0,
        "the projection decoded the whole branch log: {counts:?}"
    );
    assert!(
        inputs.adopted_for_turn(&scope()).is_none(),
        "the queue drains"
    );
    assert!(
        store
            .task_results_unaccepted_in_scope(SESSION, BRANCH)
            .expect("unaccepted read")
            .is_empty(),
        "every result the pages showed is accepted"
    );

    // Order is the ledger's, not the page's: re-seeding one more result appends it after all
    // earlier receipts, so a later page never jumps back in front of an earlier one.
    store
        .task_record_result(result_row("task:res-99", "LATE"))
        .expect("late result");
    let adoption = inputs.adopted_for_turn(&scope()).expect("the late result");
    assert_eq!(adoption.refs, vec!["task:res-99@1".to_string()]);
    let _ = std::fs::remove_dir_all(&root);
}

/// A mixed set of lanes whose *fixed* fields are most of a line.
///
/// A lane whose first fact is shown no matter what spends budget it does not have: the page
/// overruns the request, and the receipt it hands back is consumed for text the model never
/// got to read. The rule is that a fact is shown only when its smallest readable form fits —
/// its own line plus the handle that opens the rest.
#[test]
fn a_page_never_confirms_a_fact_it_could_not_show() {
    let root = temp_root("mixed");
    let store = open_store(&root, "mixed");
    // Long ids and a Chinese summary: the fixed part of one line is what used to overflow.
    for index in 0..6 {
        let task_id = format!("task:mixed-{index:02}-{}", "i".repeat(40));
        store
            .task_record_result(result_row(
                &task_id,
                &format!("任务摘要{} {}", "摘要内容".repeat(40), "s".repeat(400)),
            ))
            .expect("result recorded");
    }
    for index in 0..3 {
        response(
            &store,
            90 + index,
            &format!("MIXED-MESSAGE-{index:02} {}", "m".repeat(2_000)),
        );
    }
    let budget = 420;
    let inputs = inputs_for(&root, &store, budget);
    let pages = drain(&inputs, &store, budget, (0, 0));
    assert!(
        pages.len() >= 3,
        "a mixed set this size cannot be one page: {}",
        pages.len()
    );
    // The message lane is rendered last, so at least one page has to defer facts it did not
    // carry — and the page must say so rather than read as the whole queue.
    assert!(
        pages.iter().any(|page| page.text.contains("more")),
        "a page that left facts behind says so: {:?}",
        pages
            .iter()
            .map(|page| page.text.as_str())
            .collect::<Vec<_>>()
    );
    // The elided message page still names the record the full body is read from.
    let message_page = pages
        .iter()
        .find(|page| page.text.contains("MIXED-MESSAGE"))
        .expect("the message lane is shown");
    assert!(
        message_page.text.contains("recall") && message_page.text.contains("event:task-response-"),
        "an elided body names the durable record it lives in: {}",
        message_page.text
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// A response whose fixed fields are legal but large: long task id, the full 200-character
/// Chinese summary, and a body long enough that a bounded page must elide it.
fn long_id_response(store: &Store, index: usize) -> ResponseFact {
    let identity = parent_identity(TURN);
    TaskMessages::new(store.clone())
        .response(&ResponseRecord {
            sender: identity.clone(),
            identity,
            task_id: format!("task:paged-{index:02}-{}", "i".repeat(180)),
            run_generation: 1,
            response_kind: "finding".to_string(),
            summary: "响".repeat(200),
            message: format!(
                "RESPONSE-{index:02}-BODY {} RESPONSE-{index:02}-TAIL",
                "m".repeat(2_000)
            ),
            parent_turn_id: TURN.to_string(),
            operation_id: Some(format!("op:paged-{index}")),
        })
        .expect("long response recorded")
}

/// A preceding result lane leaves only a little of the shared budget; the message lane's first
/// fixed line does not fit that leftover. The lane is deferred whole — no heading-only page and
/// no receipt — then delivered in ledger order on later pages, each inside the shared budget.
#[test]
fn a_shared_budget_defers_the_message_lane_before_delivering_it_in_order() {
    for budget in [480u64, 500, 520, 560, 620] {
        let label = format!("shared-message-{budget}");
        let root = temp_root(&label);
        let store = open_store(&root, &label);
        store
            .task_record_result(result_row(
                "task:prior",
                &format!("PRIOR {}", "r".repeat(300)),
            ))
            .expect("prior result recorded");
        let first = long_id_response(&store, 0);
        let second = long_id_response(&store, 1);
        let inputs = inputs_for(&root, &store, budget);

        let pages = drain(&inputs, &store, budget, (0, 0));
        assert_eq!(
            pages.len(),
            3,
            "result, then one message per page at budget {budget}"
        );

        let first_page = &pages[0];
        assert_eq!(first_page.refs, vec!["task:prior@1".to_string()]);
        assert!(
            !first_page
                .text
                .contains("## Messages from your child tasks"),
            "a deferred message lane leaves no heading-only page: {}",
            first_page.text
        );
        assert!(
            !first_page.text.contains(&first.task_id) && !first_page.text.contains(&second.task_id),
            "a deferred message never appears in the page: {}",
            first_page.text
        );
        assert!(
            first_page.text.contains("more") && first_page.text.contains("pending"),
            "the page says the deferred messages are still pending: {}",
            first_page.text
        );

        let reply_pages = &pages[1..];
        let reply_refs: Vec<String> = reply_pages
            .iter()
            .flat_map(|page| page.refs.iter().cloned())
            .collect();
        assert_eq!(
            reply_refs,
            vec![first.receipt.clone(), second.receipt.clone()],
            "messages are delivered in ledger order, once each"
        );
        for (page, fact) in reply_pages.iter().zip([&first, &second]) {
            assert!(
                pet_context::estimate_tokens(&page.text) <= budget,
                "page over budget {budget}: {}",
                page.text
            );
            assert_eq!(page.refs, vec![fact.receipt.clone()]);
            assert!(page.text.contains(&fact.task_id), "{}", page.text);
            assert!(page.text.contains(&fact.summary), "{}", page.text);
            assert!(
                page.text.contains("source: subagent / integration")
                    && page.text.contains("run 1")
                    && page.text.contains(
                        fact.receipt
                            .strip_prefix("reply:")
                            .unwrap()
                            .rsplit_once('@')
                            .unwrap()
                            .0
                    ),
                "provenance stays complete on the elided line: {}",
                page.text
            );
            assert!(
                page.text.contains("elided to fit this request")
                    && page.text.contains("recall")
                    && page
                        .text
                        .contains(&format!("{{\"id\":\"{}\"}}", fact.event_id)),
                "an elided body keeps its recall handle: {}",
                page.text
            );
            assert!(
                !page.text.contains("-TAIL"),
                "the tail of the body must be elided, not copied past the page: {}",
                page.text
            );
        }

        let ledger = owed(&store);
        let shown_refs: Vec<String> = pages
            .iter()
            .flat_map(|page| page.refs.iter().cloned())
            .collect();
        assert_eq!(shown_refs.len(), ledger.all().len());
        for receipt in ledger.all() {
            assert_eq!(
                shown_refs.iter().filter(|shown| *shown == &receipt).count(),
                1,
                "`{receipt}` is consumed exactly once: {shown_refs:?}"
            );
        }
        assert!(
            store
                .task_results_unaccepted_in_scope(SESSION, BRANCH)
                .expect("unaccepted read")
                .is_empty(),
            "the result consumed by the first page is accepted"
        );
        let messages = read_task_branch(&store, SESSION, BRANCH).expect("message lane");
        assert_eq!(messages.responses.len(), 2);
        assert!(
            messages.responses.iter().all(|fact| fact.accepted),
            "both messages are accepted: {:?}",
            messages.responses
        );
        let _ = std::fs::remove_dir_all(&root);
    }
}

/// The response lane's first line is decided against the real remaining budget: below the
/// minimal fixed line (fixed fields plus its recall hint) the lane is deferred whole without
/// charging a heading, and once the line fits the page stays inside the budget.
#[test]
fn a_response_first_line_never_crosses_the_page_budget_at_the_boundary() {
    let root = temp_root("response-boundary");
    let store = open_store(&root, "response-boundary");
    long_id_response(&store, 0);
    let state = read_task_branch(&store, SESSION, BRANCH).expect("the message lane");
    assert_eq!(state.responses.len(), 1);
    let fact = state.responses[0].clone();
    let response_id = fact
        .receipt
        .strip_prefix("reply:")
        .and_then(|rest| rest.rsplit_once('@'))
        .map(|(id, _)| id.to_string())
        .expect("response id in receipt");

    let mut first_fit = None;
    for room in 0..=700u64 {
        let mut budget = PageBudget::new(room);
        match render_message_page(&state, &mut budget) {
            Some(page) => {
                let cost = pet_context::estimate_tokens(&page.text);
                assert!(
                    cost <= room,
                    "a page of {cost} tokens against {room} remaining: {}",
                    page.text
                );
                assert_eq!(page.refs, vec![fact.receipt.clone()]);
                assert_eq!(budget.deferred(), 0);
                assert!(page.text.contains(&fact.task_id), "{}", page.text);
                assert!(page.text.contains(&fact.summary), "{}", page.text);
                assert!(page.text.contains(&response_id), "{}", page.text);
                assert!(
                    page.text.contains("source: subagent / integration")
                        && page.text.contains("run 1"),
                    "provenance stays complete: {}",
                    page.text
                );
                assert!(
                    page.text.contains("recall")
                        && page
                            .text
                            .contains(&format!("{{\"id\":\"{}\"}}", fact.event_id)),
                    "the recall handle names the durable record: {}",
                    page.text
                );
                first_fit.get_or_insert(room);
            }
            None => {
                assert!(
                    first_fit.is_none(),
                    "room {room} fits after a smaller room already did not"
                );
                assert_eq!(budget.deferred(), 1, "the deferred fact is counted");
                assert_eq!(
                    budget.remaining(),
                    room,
                    "a deferred lane must not charge its heading"
                );
            }
        }
    }
    let threshold = first_fit.expect("some remaining budget fits the response");
    assert!(
        threshold > 24,
        "the boundary is the minimal fixed line, not the generic minimum fact"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// The guidance lane obeys the same boundary: its first fixed line is checked before the
/// heading is charged, and a room too small for it defers the whole lane.
#[test]
fn a_guidance_first_line_never_crosses_the_page_budget_at_the_boundary() {
    let root = temp_root("guidance-boundary");
    let store = open_store(&root, "guidance-boundary");
    let identity = parent_identity(TURN);
    TaskMessages::new(store.clone())
        .guidance(&GuidanceRecord {
            sender: identity.clone(),
            identity,
            task_id: "task:child".to_string(),
            run_generation: 1,
            message: format!("GUIDANCE-BODY {}", "g".repeat(2_000)),
            parent_turn_id: TURN.to_string(),
            operation_id: Some("op:guidance-boundary".to_string()),
        })
        .expect("guidance recorded");
    let state = read_task_branch(&store, SESSION, BRANCH).expect("the message lane");
    assert_eq!(state.guidance.len(), 1);
    let fact = state.guidance[0].clone();

    let mut first_fit = None;
    for room in 0..=300u64 {
        let mut budget = PageBudget::new(room);
        match render_message_page(&state, &mut budget) {
            Some(page) => {
                let cost = pet_context::estimate_tokens(&page.text);
                assert!(
                    cost <= room,
                    "a page of {cost} tokens against {room} remaining: {}",
                    page.text
                );
                assert_eq!(page.refs, vec![fact.receipt.clone()]);
                assert!(page.text.contains(&fact.message_id), "{}", page.text);
                assert!(
                    page.text.contains("source: coordinator / integration"),
                    "provenance stays complete: {}",
                    page.text
                );
                assert!(
                    page.text.contains("recall")
                        && page
                            .text
                            .contains(&format!("{{\"id\":\"{}\"}}", fact.event_id)),
                    "the recall handle names the durable record: {}",
                    page.text
                );
                first_fit.get_or_insert(room);
            }
            None => {
                assert!(first_fit.is_none());
                assert_eq!(budget.deferred(), 1);
                assert_eq!(budget.remaining(), room);
            }
        }
    }
    first_fit.expect("some remaining budget fits the guidance");
    let _ = std::fs::remove_dir_all(&root);
}

/// A lane whose first fact cannot fit even its fixed part (id, source, and the `task.read`
/// handle) is deferred whole: the page stays inside the budget, hands back no receipt for it,
/// and the remaining budget still serves the next lane. A later budget that fits the fixed
/// line shows the fact with its recall handle.
#[test]
fn a_fact_whose_minimal_line_does_not_fit_is_deferred_before_any_ref() {
    let root = temp_root("minimal-line");
    let store = open_store(&root, "minimal-line");
    let task_id = format!("task:long-{}", "x".repeat(600));
    store
        .task_record_result(result_row(
            &task_id,
            &format!("LONG-RESULT {}", "s".repeat(400)),
        ))
        .expect("result recorded");
    response(&store, 0, "compact reply");
    let budget = 300;
    let inputs = inputs_for(&root, &store, budget);
    let scope = scope();

    let adoption = inputs
        .adopted_for_turn(&scope)
        .expect("the message lane still fits the remaining budget");
    assert!(
        block_tokens(&adoption) <= budget,
        "the page stayed inside the budget: {} against {budget}",
        block_tokens(&adoption)
    );
    assert!(
        !adoption.refs.is_empty() && adoption.refs.iter().all(|r| r.starts_with("reply:")),
        "only the message lane may be confirmed: {:?}",
        adoption.refs
    );
    assert!(
        !adoption.text.contains(&task_id) && !adoption.text.contains(&format!("{task_id}@1")),
        "the deferred result never appears in the page: {}",
        adoption.text
    );
    assert!(
        adoption.text.contains("compact reply"),
        "the message lane still travels: {}",
        adoption.text
    );
    assert!(
        adoption.text.contains("more") && adoption.text.contains("pending"),
        "the page says the deferred result is still pending: {}",
        adoption.text
    );
    inputs.accepted(&scope, &adoption.refs);

    assert!(
        inputs.adopted_for_turn(&scope).is_none(),
        "with the message lane drained, an unreadable fixed line offers no over-budget page"
    );

    // A later request with enough room shows the same fact in its compact readable form: the
    // fixed part plus the recall handle is still a fact the model can act on and read back.
    let larger = inputs_for(&root, &store, 800);
    let child = larger
        .adopted_for_turn(&scope)
        .expect("the compact result still travels");
    assert!(
        block_tokens(&child) <= 800,
        "the page fits the larger budget"
    );
    assert_eq!(child.refs, vec![format!("{task_id}@1")]);
    assert!(
        child.text.contains(&task_id),
        "the fact is named: {}",
        child.text
    );
    assert!(
        child.text.contains("task.read")
            && child.text.contains(&format!("task-result://{task_id}/1")),
        "the compact form keeps the recall handle: {}",
        child.text
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// A body larger than the whole budget is elided and referenced, never dropped.
#[test]
fn an_oversized_body_is_elided_with_a_followable_reference() {
    let root = temp_root("oversized");
    let store = open_store(&root, "oversized");
    store
        .task_record_result(result_row(
            "task:huge",
            &format!("HUGE-RESULT {}", "h".repeat(40_000)),
        ))
        .expect("result recorded");
    response(&store, 0, &format!("HUGE-MESSAGE {}", "g".repeat(40_000)));
    let budget = 400;
    let inputs = inputs_for(&root, &store, budget);
    let scope = scope();

    let ledger = owed(&store);
    assert_eq!(
        ledger.all(),
        vec![
            "task:huge@1".to_string(),
            durable_response_receipts(&store)[0].clone()
        ],
        "the log owes exactly one result and one reply"
    );
    let expected: BTreeSet<String> = ledger.all().into_iter().collect();

    let mut pages = 0usize;
    let mut refs: Vec<String> = Vec::new();
    while let Some(adoption) = inputs.adopted_for_turn(&scope) {
        pages += 1;
        assert!(pages < 10, "two oversized bodies cannot need ten pages");
        assert!(
            block_tokens(&adoption) <= budget,
            "an oversized body must not be copied past the page: {} tokens against {budget}",
            block_tokens(&adoption)
        );
        assert!(
            !adoption.refs.is_empty(),
            "an elided body is still a shown fact, and its receipt is still confirmed"
        );
        assert!(
            adoption.text.contains("HUGE-RESULT") || adoption.text.contains("HUGE-MESSAGE"),
            "the elided page still names what it is about: {}",
            adoption.text
        );
        for reference in &adoption.refs {
            assert!(
                adoption.text.contains(named_by(reference)),
                "the page confirms `{reference}` without showing it: {}",
                adoption.text
            );
            assert!(
                !refs.contains(reference),
                "`{reference}` was confirmed twice"
            );
            refs.push(reference.clone());
        }
        inputs.accepted(&scope, &adoption.refs);
    }
    assert_eq!(
        refs.iter().cloned().collect::<BTreeSet<_>>(),
        expected,
        "exactly the two oversized facts, each once: {refs:?}"
    );
    assert_eq!(refs.len(), expected.len(), "no receipt travelled twice");
    assert!(
        inputs.adopted_for_turn(&scope).is_none(),
        "the oversized queue drains"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// A restart between two pages is a new source over the same ledger: the queue continues where
/// it stopped, without losing or repeating a receipt.
#[test]
fn a_restart_between_pages_continues_the_same_queue() {
    let root = temp_root("restart");
    let store = open_store(&root, "restart");
    seed(&store);
    let budget = ASYNC_ADOPTION_TOKEN_BUDGET;
    let scope = scope();
    let expected = owed(&store);

    let first_run = inputs_for(&root, &store, budget);
    let first = first_run
        .adopted_for_turn(&scope)
        .expect("the first page is offered");
    first_run.accepted(&scope, &first.refs);
    let first_page = first.refs.clone();
    let first_result_refs: Vec<String> = first_page
        .iter()
        .filter(|reference| !reference.starts_with("reply:"))
        .cloned()
        .collect();
    let first_response_refs: Vec<String> = first_page
        .iter()
        .filter(|reference| reference.starts_with("reply:"))
        .cloned()
        .collect();
    let first_results = first_result_refs.len();
    let first_responses = first_response_refs.len();
    assert_eq!(
        first_result_refs,
        expected.results[..first_results],
        "the first page takes the result lane from the front"
    );
    assert_eq!(
        first_response_refs,
        expected.responses[..first_responses],
        "the first page takes the message lane from the front"
    );
    assert!(
        first_results < expected.results.len() || first_responses < expected.responses.len(),
        "the fixture has to leave something for the restarted source"
    );
    drop(first_run);

    // A new process: no memory of the page, only the ledger and its acceptance facts.
    let second_run = inputs_for(&root, &store, budget);
    let rest = drain(
        &second_run,
        &store,
        budget,
        (first_results, first_responses),
    );
    assert_eq!(
        rest.iter()
            .flat_map(|page| page.refs.iter())
            .filter(|reference| first_page.contains(reference))
            .count(),
        0,
        "no page after the restart re-offers a receipt the first page consumed"
    );
    // The lanes are paged and restarted independently: each lane's continuation is its own
    // ledger suffix, even though the pages interleave the two lanes.
    let mut resumed_results: Vec<String> = Vec::new();
    let mut resumed_responses: Vec<String> = Vec::new();
    for page in &rest {
        for reference in &page.refs {
            if reference.starts_with("reply:") {
                resumed_responses.push(reference.clone());
            } else {
                resumed_results.push(reference.clone());
            }
        }
    }
    assert_eq!(
        resumed_results,
        expected.results[first_results..].to_vec(),
        "a restart continues the result lane where it stopped"
    );
    assert_eq!(
        resumed_responses,
        expected.responses[first_responses..].to_vec(),
        "a restart continues the message lane where it stopped"
    );
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// end to end: a turn over a window that the whole pending set does not fit
// ---------------------------------------------------------------------------

/// What the scripted provider does with one request.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Reply {
    /// Keep working while the block says more is pending: every answered request accepts its
    /// page.
    ProgressWhilePending,
    /// End the turn at once, without a tool call and without reading further.
    StopAtOnce,
    /// Fail the request: nothing it carried may be accepted.
    Fail,
}

struct TurnProvider {
    script: Mutex<Vec<Reply>>,
    requests: Mutex<Vec<pet_kernel::ports::ProviderRequest>>,
}

impl TurnProvider {
    fn new(script: Vec<Reply>) -> Arc<TurnProvider> {
        Arc::new(TurnProvider {
            script: Mutex::new(script),
            requests: Mutex::new(Vec::new()),
        })
    }

    fn requests(&self) -> Vec<pet_kernel::ports::ProviderRequest> {
        self.requests.lock().expect("requests").clone()
    }

    /// The reply for this request: the script's next entry, or the last one for ever.
    fn reply(&self) -> Reply {
        let mut script = self.script.lock().expect("script");
        if script.len() > 1 {
            script.remove(0)
        } else {
            script
                .first()
                .copied()
                .unwrap_or(Reply::ProgressWhilePending)
        }
    }
}

impl pet_kernel::ports::Provider for TurnProvider {
    fn provider_id(&self) -> &str {
        "provider:paging"
    }

    fn default_model_id(&self) -> &str {
        "model:paging"
    }

    fn model_limits(&self) -> Option<pet_kernel::ports::ModelLimits> {
        Some(pet_kernel::ports::ModelLimits::declared(8_192, 1_024).expect("limits"))
    }

    fn model_capabilities(&self) -> Option<pet_kernel::ports::ModelCapabilities> {
        Some(pet_kernel::ports::ModelCapabilities::declared(
            self.model_limits().expect("limits"),
            pet_kernel::ports::CapabilityState::Supported,
            pet_kernel::ports::CapabilityState::Supported,
            pet_kernel::ports::CapabilityState::Unknown,
        ))
    }

    fn stream<'a>(
        &'a self,
        request: pet_kernel::ports::ProviderRequest,
        sink: &'a mut dyn pet_kernel::ports::ProviderSink,
        _cancel: CancelToken,
    ) -> pet_kernel::ports::BoxFut<
        'a,
        Result<pet_kernel::ports::ProviderOutcome, pet_kernel::ports::ProviderError>,
    > {
        self.requests
            .lock()
            .expect("requests")
            .push(request.clone());
        let reply = self.reply();
        Box::pin(async move {
            match reply {
                Reply::Fail => {
                    sink.on_usage(pet_kernel::ports::Usage::reported(10, 5));
                    Ok(pet_kernel::ports::ProviderOutcome {
                        finish_reason: pet_kernel::ports::FinishReason::Error,
                        usage: pet_kernel::ports::Usage::reported(10, 5),
                        text: String::new(),
                        reasoning: String::new(),
                        tool_calls: Vec::new(),
                        attempts: 1,
                    })
                }
                Reply::StopAtOnce => {
                    sink.on_text("stopped at once");
                    sink.on_usage(pet_kernel::ports::Usage::reported(10, 5));
                    Ok(pet_kernel::ports::ProviderOutcome {
                        finish_reason: pet_kernel::ports::FinishReason::Stop,
                        usage: pet_kernel::ports::Usage::reported(10, 5),
                        text: "stopped at once".to_string(),
                        reasoning: String::new(),
                        tool_calls: Vec::new(),
                        attempts: 1,
                    })
                }
                Reply::ProgressWhilePending => {
                    let joined = block_of(&request);
                    if joined.contains("pending") && joined.contains("later request") {
                        let draft = pet_kernel::ports::ToolCallDraft {
                            call_index: 0,
                            tool_name: "fs.read".to_string(),
                            arguments: serde_json::json!({ "path": "note.txt" }),
                        };
                        sink.on_tool_call(draft.clone());
                        sink.on_usage(pet_kernel::ports::Usage::reported(10, 5));
                        return Ok(pet_kernel::ports::ProviderOutcome {
                            finish_reason: pet_kernel::ports::FinishReason::ToolUse,
                            usage: pet_kernel::ports::Usage::reported(10, 5),
                            text: String::new(),
                            reasoning: String::new(),
                            tool_calls: vec![draft],
                            attempts: 1,
                        });
                    }
                    sink.on_text("drained");
                    sink.on_usage(pet_kernel::ports::Usage::reported(10, 5));
                    Ok(pet_kernel::ports::ProviderOutcome {
                        finish_reason: pet_kernel::ports::FinishReason::Stop,
                        usage: pet_kernel::ports::Usage::reported(10, 5),
                        text: "drained".to_string(),
                        reasoning: String::new(),
                        tool_calls: Vec::new(),
                        attempts: 1,
                    })
                }
            }
        })
    }
}

fn request(store: &Store, label: &str, turn: &str, text: &str) -> TurnRequest {
    let identity = parent_identity(turn);
    let payload = serde_json::json!({ "text": text });
    let dedup = DedupKey::from_identity(&identity, &format!("submission:{label}"));
    let receipt = match store
        .accept_submission(&dedup, &payload, &format!("receipt:{label}"), None)
        .expect("accept")
    {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        AcceptOutcome::Conflict { .. } => panic!("conflict"),
    };
    TurnRequest {
        identity,
        submission_id: format!("submission:{label}"),
        receipt,
        payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
        intent_kind: pet_kernel::IntentKind::UserMessage,
        source_kind: None,
        host_system: None,
        content: text.to_string(),
        verification: None,
        attachments: Vec::new(),
    }
}

/// One turn over the fixture, with the given provider script.
async fn run_turn(
    workspace: &Path,
    store: &Store,
    inputs: &Arc<AsyncInputs>,
    provider: Arc<TurnProvider>,
    label: &str,
    turn: &str,
    text: &str,
) -> pet_loop::TurnReport {
    store
        .record_turn_start(&parent_identity(turn), turn, None)
        .or_else(|error| match error {
            pet_store::StoreError::IllegalState(_) => Ok(()),
            other => Err(other),
        })
        .expect("the turn is recorded");
    let mut config = LoopConfig {
        provider_id: "provider:paging".to_string(),
        model_id: "model:paging".to_string(),
        interactive: true,
        ui_available: true,
        max_output_tokens: Some(1_024),
        system_prompt: format!("Workspace root: {}", workspace.display()),
        ..LoopConfig::default()
    };
    config.budget.max_model_requests = Some(60);
    config.budget.max_wall_clock_ms = 120_000;
    config.wall_clock_explicit = true;
    let runner = TurnRunner::new(
        store.clone(),
        provider,
        pet_tools::registry(workspace),
        PolicyConfig::for_workspace(&pet_kernel::paths::display_path(workspace), 1),
        Arc::new(ProcessVerifier::new()),
        config,
    )
    .with_child_results(inputs.child_results())
    .with_async_inputs(inputs.async_inputs());
    runner
        .run_turn(
            request(store, label, turn, text),
            TurnControl {
                cancel: CancelToken::new(),
                display: Arc::new(NullDisplay),
                approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
                steering: Arc::new(SharedSteering::new()),
            },
        )
        .await
        .expect("the turn runs")
}

/// The facts one request's async block showed, as the markers its text carries.
fn markers(block: &str) -> Vec<String> {
    let mut found: Vec<String> = Vec::new();
    for line in block.lines() {
        let mut rest = line;
        while let Some(at) = rest.find("RESULT-").or_else(|| rest.find("MESSAGE-")) {
            let tail = &rest[at..];
            let marker: String = tail
                .chars()
                .take_while(|c| c.is_ascii_alphanumeric() || *c == '-' || *c == '_')
                .collect();
            let width = marker.len().min(tail.len());
            if !found.contains(&marker) {
                found.push(marker);
            }
            rest = &tail[width..];
        }
    }
    found
}

/// The receipts the branch's `async_consumed` lane states, in order, with the request that
/// consumed each one.
fn consumed_by_request(store: &Store) -> Vec<(String, String)> {
    store
        .canonical_history(SESSION, BRANCH, 0)
        .expect("the branch history")
        .events
        .iter()
        .filter(|event| event.payload.get("kind").and_then(Value::as_str) == Some("async_consumed"))
        .map(|event| {
            (
                event.payload["requestId"]
                    .as_str()
                    .expect("requestId")
                    .to_string(),
                event.payload["receipt"]
                    .as_str()
                    .expect("receipt")
                    .to_string(),
            )
        })
        .collect()
}

fn consumed(store: &Store) -> Vec<String> {
    consumed_by_request(store)
        .into_iter()
        .map(|(_, receipt)| receipt)
        .collect()
}

fn consumed_for(consumed: &[(String, String)], request_id: &str) -> Vec<String> {
    consumed
        .iter()
        .filter(|(id, _)| id == request_id)
        .map(|(_, receipt)| receipt.clone())
        .collect()
}

fn page_sequence(page: &PageReceipts) -> Vec<String> {
    page.results
        .iter()
        .chain(page.responses.iter())
        .cloned()
        .collect()
}

/// The `async_consumed` facts drain each lane once, in that lane's ledger order.
fn assert_consumed_drains_each_lane_once(consumed: &[String], owed: &Owed) {
    let results: Vec<String> = consumed
        .iter()
        .filter(|receipt| !receipt.starts_with("reply:"))
        .cloned()
        .collect();
    let responses: Vec<String> = consumed
        .iter()
        .filter(|receipt| receipt.starts_with("reply:"))
        .cloned()
        .collect();
    assert_eq!(
        results, owed.results,
        "the result lane was consumed out of order or incompletely"
    );
    assert_eq!(
        responses, owed.responses,
        "the message lane was consumed out of order or incompletely"
    );
}

fn fixture(label: &str) -> (PathBuf, PathBuf, Store) {
    let root = temp_root(label);
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    std::fs::write(workspace.join("note.txt"), "the note\n").expect("note");
    let store = open_store(&root, label);
    seed(&store);
    (root, workspace, store)
}

/// The receipts one request's page carried, in the order the page rendered them.
///
/// The block is split per lane because the two lanes are paged independently: this request's
/// results continue the result lane, this request's replies continue the message lane.
struct PageReceipts {
    results: Vec<String>,
    responses: Vec<String>,
}

impl PageReceipts {
    fn len(&self) -> usize {
        self.results.len() + self.responses.len()
    }
}

fn page_receipts(store: &Store, markers: &[String]) -> PageReceipts {
    let mut page = PageReceipts {
        results: Vec::new(),
        responses: Vec::new(),
    };
    for marker in markers {
        let receipt = receipt_for_marker(store, marker);
        if receipt.starts_with("reply:") {
            page.responses.push(receipt);
        } else {
            page.results.push(receipt);
        }
    }
    page
}

/// The page one request's block carries, checked against the ledger and against the pages
/// before it: a request that re-showed a fact would consume it twice, and a request that
/// skipped one would leave it owed after a Stop.
fn check_page(
    index: usize,
    block: &str,
    page: &PageReceipts,
    owed: &Owed,
    seen: &mut (usize, usize),
    shown_markers: &mut Vec<String>,
) {
    assert!(
        pet_context::estimate_tokens(block) <= ASYNC_ADOPTION_TOKEN_BUDGET,
        "request {index} carried {} tokens of async inputs against a {}-token budget",
        pet_context::estimate_tokens(block),
        ASYNC_ADOPTION_TOKEN_BUDGET
    );
    assert!(
        page.len() > 0,
        "request {index} carried no async fact: {block}"
    );
    for marker in markers(block) {
        assert!(
            !shown_markers.contains(&marker),
            "request {index} re-showed {marker}"
        );
        shown_markers.push(marker);
    }
    let results = &owed.results[seen.0..seen.0 + page.results.len()];
    assert_eq!(
        page.results.as_slice(),
        results,
        "request {index} carried results out of ledger order: {:?}",
        page.results
    );
    let responses = &owed.responses[seen.1..seen.1 + page.responses.len()];
    assert_eq!(
        page.responses.as_slice(),
        responses,
        "request {index} carried replies out of ledger order: {:?}",
        page.responses
    );
    seen.0 += page.results.len();
    seen.1 += page.responses.len();
}

/// A pending set larger than the window still drains, one answered request per page — and the
/// provider is free to end the turn on every request, because the loop reopens for input it
/// has not delivered yet instead of needing a fabricated tool call to make progress.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_pending_set_larger_than_the_window_drains_over_successive_requests() {
    let (root, workspace, store) = fixture("over-window");
    let inputs = Arc::new(inputs_for(&root, &store, ASYNC_ADOPTION_TOKEN_BUDGET));
    let provider = TurnProvider::new(vec![Reply::StopAtOnce]);
    let report = run_turn(
        &workspace,
        &store,
        &inputs,
        provider.clone(),
        "work",
        TURN,
        "ORIGINAL-USER-GOAL do the work",
    )
    .await;
    assert_eq!(
        report.answer, "stopped at once",
        "the turn finished instead of failing on an oversized prompt: {:?} {:?}",
        report.terminal_state, report.reason_codes
    );
    assert_eq!(
        report.tool_executions, 0,
        "no tool call was needed to advance the pages"
    );

    let requests = provider.requests();
    assert!(
        requests.len() >= 3,
        "a pending set larger than the window needs several requests: {}",
        requests.len()
    );
    assert_eq!(
        report.model_calls as usize,
        requests.len(),
        "one request per page, no hidden retries"
    );
    let ledger = owed(&store);
    let consumed_facts = consumed_by_request(&store);
    let mut seen = (0usize, 0usize);
    let mut shown_markers: Vec<String> = Vec::new();
    for (index, request) in requests.iter().enumerate() {
        let joined = block_of(request);
        assert!(
            joined.contains("ORIGINAL-USER-GOAL"),
            "request {index} dropped the user's own message: {joined}"
        );
        let block = async_block(request);
        let page = page_receipts(&store, &markers(&block));
        check_page(index, &block, &page, &ledger, &mut seen, &mut shown_markers);
        assert_eq!(
            consumed_for(&consumed_facts, &request.request_id),
            page_sequence(&page),
            "request {index} consumed exactly the page it carried, in order"
        );
    }
    assert_eq!(
        seen,
        (ledger.results.len(), ledger.responses.len()),
        "every owed fact reached a request"
    );
    assert_consumed_drains_each_lane_once(&consumed(&store), &ledger);
    assert!(
        store
            .task_results_unaccepted_in_scope(SESSION, BRANCH)
            .expect("unaccepted read")
            .is_empty(),
        "the turn drained the queue: nothing is left unaccepted"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// A request the provider ended at once, without reading further, still consumes the page it
/// was shown — and nothing else.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_request_ended_at_once_consumes_only_the_page_it_carried() {
    let (root, workspace, store) = fixture("direct-stop");
    let inputs = Arc::new(inputs_for(&root, &store, ASYNC_ADOPTION_TOKEN_BUDGET));
    let provider = TurnProvider::new(vec![Reply::StopAtOnce]);
    let report = run_turn(
        &workspace,
        &store,
        &inputs,
        provider.clone(),
        "stop",
        TURN,
        "ORIGINAL-USER-GOAL stop early",
    )
    .await;
    assert_eq!(report.answer, "stopped at once");

    let requests = provider.requests();
    let first_block = async_block(&requests[0]);
    let first_page = page_receipts(&store, &markers(&first_block));
    assert!(
        first_page.len() > 0 && first_page.len() < RESULTS + MESSAGES,
        "the first request carries one page, not the whole queue: {} facts",
        first_page.len()
    );
    assert!(
        requests.len() > 1,
        "a page smaller than the queue needs more than one request"
    );

    // Every answered request consumed exactly the page it carried, in its own lanes' ledger
    // order, once; and nothing beyond them.
    let ledger = owed(&store);
    let consumed_facts = consumed_by_request(&store);
    let mut seen = (0usize, 0usize);
    let mut shown_markers: Vec<String> = Vec::new();
    for (index, request) in requests.iter().enumerate() {
        let block = async_block(request);
        let page = page_receipts(&store, &markers(&block));
        check_page(index, &block, &page, &ledger, &mut seen, &mut shown_markers);
        assert_eq!(
            consumed_for(&consumed_facts, &request.request_id),
            page_sequence(&page),
            "request {index} consumed exactly the page it carried, in order"
        );
    }
    assert_eq!(
        seen,
        (ledger.results.len(), ledger.responses.len()),
        "the turn drained the whole queue"
    );
    let consumed_now = consumed(&store);
    assert_consumed_drains_each_lane_once(&consumed_now, &ledger);

    // A fresh turn on the drained queue offers no async fact and consumes nothing more.
    let second = TurnProvider::new(vec![Reply::StopAtOnce]);
    let report = run_turn(
        &workspace,
        &store,
        &inputs,
        second.clone(),
        "continue",
        "turn:parent-2",
        "ORIGINAL-USER-GOAL continue",
    )
    .await;
    assert_eq!(report.answer, "stopped at once");
    for request in second.requests().iter() {
        assert!(
            markers(&async_block(request)).is_empty(),
            "a drained queue offers no async fact: {}",
            async_block(request)
        );
    }
    assert_eq!(
        consumed(&store),
        consumed_now,
        "the drained queue was consumed exactly once"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// A failed request taught the model nothing, so the page it carried is offered again — and
/// nothing was consumed by the failure.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_failed_request_consumes_nothing_and_its_page_returns() {
    let (root, workspace, store) = fixture("failure");
    let inputs = Arc::new(inputs_for(&root, &store, ASYNC_ADOPTION_TOKEN_BUDGET));
    let provider = TurnProvider::new(vec![Reply::Fail]);
    let report = run_turn(
        &workspace,
        &store,
        &inputs,
        provider.clone(),
        "fail",
        TURN,
        "ORIGINAL-USER-GOAL fail once",
    )
    .await;
    assert_ne!(
        report.terminal_state,
        pet_kernel::event::TerminalState::Completed,
        "a failed request does not end the turn as completed: {:?}",
        report.terminal_state
    );
    let failed_block = async_block(provider.requests().last().expect("the failed request"));
    let shown = markers(&failed_block);
    assert!(!shown.is_empty(), "the failed request carried a page");
    assert!(
        pet_context::estimate_tokens(&failed_block) <= ASYNC_ADOPTION_TOKEN_BUDGET,
        "the failed request's page still fits the async-input budget"
    );
    assert!(
        consumed(&store).is_empty(),
        "a request that failed consumed nothing: {:?}",
        consumed(&store)
    );
    assert_eq!(
        store
            .task_results_unaccepted_in_scope(SESSION, BRANCH)
            .expect("unaccepted read")
            .len(),
        RESULTS,
        "every result is still owed after a failed request"
    );

    // The next turn offers the same page first: the failure lost no fact and skipped none.
    let second = TurnProvider::new(vec![Reply::StopAtOnce]);
    let report = run_turn(
        &workspace,
        &store,
        &inputs,
        second.clone(),
        "recover",
        "turn:parent-2",
        "ORIGINAL-USER-GOAL recover",
    )
    .await;
    // No verification spec was declared, so the delivered answer is unverified by contract.
    assert_eq!(
        report.terminal_state,
        pet_kernel::event::TerminalState::DeliveredUnverified,
        "{:?} {:?}",
        report.terminal_state,
        report.reason_codes
    );
    let recovered = async_block(second.requests().first().expect("the first request"));
    assert_eq!(
        markers(&recovered),
        shown,
        "the page the failed request carried is the page the next one carries"
    );

    // Every recovered request consumes exactly its own page, and the pages drain both lanes
    // from the front once.
    let ledger = owed(&store);
    let consumed_facts = consumed_by_request(&store);
    let mut seen = (0usize, 0usize);
    let mut shown_markers: Vec<String> = Vec::new();
    for (index, request) in second.requests().iter().enumerate() {
        let block = async_block(request);
        let page = page_receipts(&store, &markers(&block));
        check_page(index, &block, &page, &ledger, &mut seen, &mut shown_markers);
        assert_eq!(
            consumed_for(&consumed_facts, &request.request_id),
            page_sequence(&page),
            "recovered request {index} consumed exactly the page it carried, in order"
        );
    }
    assert_eq!(
        seen,
        (ledger.results.len(), ledger.responses.len()),
        "the recovered turn drains the whole queue"
    );
    assert_consumed_drains_each_lane_once(&consumed(&store), &ledger);
    let _ = std::fs::remove_dir_all(&root);
}

fn seed_exec_terminal(store: &Store, task_id: &str, program: &str) {
    let identity = parent_identity(TURN);
    let event = NewEvent::new(
        format!(
            "event:exec-ended-{}",
            task_id.chars().take(24).collect::<String>()
        ),
        Category::Branch,
        &identity,
        json!({
            "kind": "background_ended",
            "taskId": task_id,
            "revision": 1,
            "program": program,
            "status": "completed",
            "exitCode": 0,
            "stopReason": null,
            "stdoutRef": null,
            "stderrRef": null,
        }),
    );
    let written = store.append_events(vec![event]).expect("exec ended event");
    let through = written
        .iter()
        .map(|event| event.sequence)
        .max()
        .unwrap_or(0);
    store
        .publish_through(SESSION, BRANCH, through)
        .expect("exec ended published");
}

/// The exec lane's first fact is shown only when its minimal readable form fits. A long id
/// whose fixed line crosses the remaining budget is deferred whole, with no receipt, while the
/// later message lane still travels; a larger budget shows the same fact inside the bound.
#[test]
fn exec_first_minimal_line_over_budget_is_deferred_without_ref() {
    let root = temp_root("exec-minimal");
    let store = open_store(&root, "exec-minimal");
    let task_id = format!("bg-{}", "x".repeat(4_000));
    seed_exec_terminal(&store, &task_id, "worker");
    response(&store, 77, "compact reply");
    let scope = scope();
    let mut saw_message_without_exec = false;
    for budget in (108..=400).step_by(4) {
        let inputs = inputs_for(&root, &store, budget);
        let Some(adoption) = inputs.adopted_for_turn(&scope) else {
            continue;
        };
        assert!(
            block_tokens(&adoption) <= budget,
            "budget {budget}: page overran with {} tokens: {}",
            block_tokens(&adoption),
            adoption.text
        );
        assert!(
            !adoption
                .refs
                .iter()
                .any(|reference| reference.starts_with("exec:")),
            "budget {budget}: an exec receipt was confirmed without showing its fact: {:?}",
            adoption.refs
        );
        assert!(
            !adoption.text.contains(&task_id),
            "budget {budget}: the deferred exec fact leaked into the page"
        );
        if adoption
            .refs
            .iter()
            .any(|reference| reference.starts_with("reply:"))
        {
            assert!(
                adoption.text.contains("more") && adoption.text.contains("pending"),
                "budget {budget}: the deferred exec fact is named as pending: {}",
                adoption.text
            );
            saw_message_without_exec = true;
        }
    }
    assert!(
        saw_message_without_exec,
        "a later lane must still be served while the exec lane is deferred"
    );

    let larger = inputs_for(&root, &store, 2_000);
    let adoption = larger
        .adopted_for_turn(&scope)
        .expect("a budget that fits the exec fact shows it");
    assert!(
        block_tokens(&adoption) <= 2_000,
        "the larger page stays inside its budget"
    );
    assert!(
        adoption
            .refs
            .iter()
            .any(|reference| reference.starts_with("exec:")),
        "the exec fact is confirmed once it is shown: {:?}",
        adoption.refs
    );
    assert!(
        adoption.text.contains(&task_id),
        "the shown exec fact names its task"
    );
    let _ = std::fs::remove_dir_all(&root);
}
