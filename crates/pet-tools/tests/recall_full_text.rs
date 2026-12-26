//! Full-text recall over the branch's own durable record.
//!
//! What is pinned here is the property the turn index exists for: a fact recorded twenty
//! rounds ago can be located by the words it was said in, and the answer says *where* — turn,
//! sequence, fragment — instead of asking the model to page forward until it recognises
//! something. The tests are grouped by the question each one answers:
//!
//! * the index is a fold over durable records, and folding in one slice or page by page
//!   produces the same bytes (a restart rebuilds it, it is not state kept elsewhere);
//! * a hit names its turn and sequence, and a miss is an empty success, never an error;
//! * paging telescopes: the pages of one query concatenate to exactly one full answer;
//! * a page cut by the delivery budget still carries a cursor, and following it loses nothing;
//! * a scan that stopped at its own bound says so and continues from there;
//! * cancellation and concurrent callers never produce a torn answer.

use std::collections::HashMap;
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};

use pet_kernel::event::{ErrorClass, Outcome};
use pet_kernel::ports::{Tool, ToolContext, ToolExecution};
use pet_kernel::{CancelToken, Identity};
use pet_tools::{
    Recall, RecallAnswer, RecallFault, RecallQuery, RecallRecord, RecallScope, RecallSource,
    SearchCursor, SearchRequest, TurnIndex, RECALL_MAX_RECORDS,
    RECALL_SEARCH_OUTPUT_SCAN_MAX_BYTES, RECALL_SEARCH_SCAN_MAX_RECORDS,
};
use serde_json::{json, Value};

// ---------------------------------------------------------------------------
// A log to search
// ---------------------------------------------------------------------------

const SESSION: &str = "session:recall";
const BRANCH: &str = "branch:main";

fn identity() -> Identity {
    Identity::new(
        "profile:recall",
        "instance:recall",
        1,
        "backend:local",
        SESSION,
        BRANCH,
    )
    .with_turn("turn:recall")
    .with_operation("operation:recall")
}

fn context() -> ToolContext {
    ToolContext {
        identity: identity(),
        workspace_root: std::env::temp_dir(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    }
}

fn record(sequence: u64, category: &str, summary: &str) -> RecallRecord {
    RecallRecord {
        event_id: format!("event:rec-{sequence}"),
        sequence,
        category: category.to_string(),
        session_id: SESSION.to_string(),
        branch_id: BRANCH.to_string(),
        summary: summary.to_string(),
        text: None,
        tool_name: None,
        output_digest: None,
    }
}

fn record_with_text(sequence: u64, category: &str, summary: &str, text: &str) -> RecallRecord {
    RecallRecord {
        text: Some(text.to_string()),
        ..record(sequence, category, summary)
    }
}

fn tool_record(sequence: u64, tool: &str, target: &str) -> RecallRecord {
    RecallRecord {
        tool_name: Some(tool.to_string()),
        ..record(sequence, "tool_call", &format!("called {tool} on {target}"))
    }
}

/// Three turns, each opened by a user message, with answers, calls and results inside them.
fn three_turns() -> Vec<RecallRecord> {
    let mut records = vec![
        record_with_text(
            1,
            "user_intent",
            "the user sent a user_message",
            "read the plan",
        ),
        record_with_text(
            2,
            "model_message",
            "the model answered (1 block(s))",
            "I will read the plan first.",
        ),
        tool_record(3, "fs.read", "plan.md"),
        record_with_text(
            4,
            "user_intent",
            "the user sent a user_message",
            "now trim the retention policy",
        ),
        record_with_text(
            5,
            "model_message",
            "the model answered (1 block(s))",
            "The retention policy lives in config.toml; the default is thirty days.",
        ),
        tool_record(6, "exec.run", "cargo test"),
        record_with_text(
            7,
            "user_intent",
            "the user sent a user_message",
            "缓存失效策略是什么",
        ),
        record_with_text(
            8,
            "model_message",
            "the model answered (1 block(s))",
            "缓存失效策略：写入后三十天过期，命中失败的条目重新取回。",
        ),
        record(9, "turn_terminal", "the turn ended succeeded"),
    ];
    records.sort_by_key(|record| record.sequence);
    records
}

struct Log {
    records: Vec<RecallRecord>,
    /// Bodies a record's `output_digest` addresses, and the bytes served so far: the second
    /// lets a test prove the search reads a body in bounded windows instead of whole.
    outputs: HashMap<String, Vec<u8>>,
    bytes_served: AtomicU64,
    largest_window: AtomicU64,
    calls: AtomicUsize,
    cancel_after_first_page: Option<CancelToken>,
    /// The snapshot bound this source reports; `None` keeps the trait's unbounded default.
    bound: Option<u64>,
    /// Page a valid UTF-8 body the way the store does: cut back to a character boundary and
    /// return an empty page when the remaining budget cannot carry one character.
    utf8_output: bool,
}

impl Log {
    fn new(records: Vec<RecallRecord>) -> Arc<Log> {
        Log::build(records, HashMap::new(), None, None, false)
    }

    fn with_outputs(records: Vec<RecallRecord>, outputs: HashMap<String, Vec<u8>>) -> Arc<Log> {
        Log::build(records, outputs, None, None, false)
    }

    fn with_bound(records: Vec<RecallRecord>, bound: Option<u64>) -> Arc<Log> {
        Log::build(records, HashMap::new(), None, bound, false)
    }

    fn with_utf8_outputs(
        records: Vec<RecallRecord>,
        outputs: HashMap<String, Vec<u8>>,
    ) -> Arc<Log> {
        Log::build(records, outputs, None, None, true)
    }

    fn cancelling(records: Vec<RecallRecord>, token: CancelToken) -> Arc<Log> {
        Log::build(records, HashMap::new(), Some(token), None, false)
    }

    fn build(
        records: Vec<RecallRecord>,
        outputs: HashMap<String, Vec<u8>>,
        cancel_after_first_page: Option<CancelToken>,
        bound: Option<u64>,
        utf8_output: bool,
    ) -> Arc<Log> {
        Arc::new(Log {
            records,
            outputs,
            bytes_served: AtomicU64::new(0),
            largest_window: AtomicU64::new(0),
            calls: AtomicUsize::new(0),
            cancel_after_first_page,
            bound,
            utf8_output,
        })
    }
}

impl RecallSource for Log {
    fn snapshot_upper_bound(&self, _scope: &RecallScope) -> Result<Option<u64>, RecallFault> {
        Ok(self.bound)
    }

    fn recall(
        &self,
        _scope: &RecallScope,
        query: &RecallQuery,
    ) -> Result<RecallAnswer, RecallFault> {
        self.calls.fetch_add(1, Ordering::SeqCst);
        // A real store's page is a read; this one also models the turn being cancelled while
        // the scan is between pages, which no unit test can produce from outside the tool.
        if let Some(token) = &self.cancel_after_first_page {
            token.cancel("test", "test");
        }
        match query {
            RecallQuery::Range { from, to, limit } => {
                let records = self
                    .records
                    .iter()
                    .filter(|record| record.sequence >= *from)
                    .filter(|record| to.is_none_or(|to| record.sequence <= to))
                    .take(*limit as usize)
                    .cloned()
                    .collect();
                Ok(RecallAnswer::Records {
                    records,
                    next: None,
                    total: Some(self.records.len() as u64),
                })
            }
            RecallQuery::Output {
                digest,
                offset,
                max_bytes,
            } => {
                let Some(body) = self.outputs.get(digest) else {
                    return Err(RecallFault::not_found(format!(
                        "no record references {digest}"
                    )));
                };
                let total_bytes = body.len() as u64;
                let start = (*offset).min(total_bytes) as usize;
                let mut end = (start as u64 + max_bytes).min(total_bytes) as usize;
                if self.utf8_output {
                    if let Ok(text) = std::str::from_utf8(body) {
                        if !text.is_char_boundary(start) {
                            return Err(RecallFault::invalid(
                                "recall: offset is inside a UTF-8 character",
                            ));
                        }
                        end = text.floor_char_boundary(end);
                    }
                }
                let bytes = body[start..end].to_vec();
                self.bytes_served
                    .fetch_add(bytes.len() as u64, Ordering::SeqCst);
                self.largest_window
                    .fetch_max(bytes.len() as u64, Ordering::SeqCst);
                Ok(RecallAnswer::Output {
                    bytes,
                    total_bytes,
                    offset: start as u64,
                })
            }
            RecallQuery::Id(id) => {
                let found = self
                    .records
                    .iter()
                    .find(|record| &record.event_id == id)
                    .cloned();
                match found {
                    Some(record) => Ok(RecallAnswer::Records {
                        records: vec![record],
                        next: None,
                        total: Some(1),
                    }),
                    None => Err(RecallFault::not_found(format!("no record with id {id}"))),
                }
            }
            RecallQuery::Sequence(sequence) => {
                let found = self
                    .records
                    .iter()
                    .find(|record| record.sequence == *sequence)
                    .cloned();
                match found {
                    Some(record) => Ok(RecallAnswer::Records {
                        records: vec![record],
                        next: None,
                        total: Some(self.records.len() as u64),
                    }),
                    None => Err(RecallFault::not_found(format!(
                        "no record at sequence {sequence}"
                    ))),
                }
            }
            other => Err(RecallFault::invalid(format!(
                "the test log pages ranges and ids only (asked {other:?})"
            ))),
        }
    }
}

async fn call(
    tool: &Recall,
    ctx: &ToolContext,
    arguments: Value,
) -> pet_kernel::ports::ToolExecution {
    let prepared = tool.prepare(&arguments, ctx).expect("prepare");
    tool.execute(&prepared, ctx.clone(), CancelToken::new())
        .await
}

async fn call_with(
    tool: &Recall,
    ctx: &ToolContext,
    arguments: Value,
    cancel: CancelToken,
) -> pet_kernel::ports::ToolExecution {
    let prepared = tool.prepare(&arguments, ctx).expect("prepare");
    tool.execute(&prepared, ctx.clone(), cancel).await
}

fn hits(execution: &pet_kernel::ports::ToolExecution) -> Vec<Value> {
    execution
        .details
        .as_ref()
        .and_then(|details| details["hits"].as_array())
        .cloned()
        .unwrap_or_else(|| panic!("no hits in {:?}", execution.details))
}

fn hit_sequences(execution: &pet_kernel::ports::ToolExecution) -> Vec<u64> {
    hits(execution)
        .iter()
        .map(|hit| hit["sequence"].as_u64().expect("sequence"))
        .collect()
}

fn next_cursor(execution: &pet_kernel::ports::ToolExecution) -> Option<String> {
    execution
        .details
        .as_ref()
        .and_then(|details| details["nextCursor"].as_str())
        .map(str::to_string)
}

// ---------------------------------------------------------------------------
// The index is a fold over durable records
// ---------------------------------------------------------------------------

/// A restart is a new tool over the same durable records: the answer must be identical,
/// because there is no index kept anywhere else for the restart to lose.
#[tokio::test]
async fn a_restart_rebuilds_the_same_answer_from_the_durable_records() {
    let ctx = context();
    let arguments = json!({"about": "retention policy"});
    let first = {
        let tool = Recall::new(Log::new(three_turns()));
        call(&tool, &ctx, arguments.clone()).await
    };
    let second = {
        let tool = Recall::new(Log::new(three_turns()));
        call(&tool, &ctx, arguments).await
    };
    assert_eq!(first.output, second.output);
    assert_eq!(first.details, second.details);
    assert_eq!(first.summary, second.summary);
}

/// Folding all records at once and folding them page by page are the same index — the same
/// bytes, not merely the same answers. That is the whole reason a restart loses nothing: there
/// is no index to persist, only records to fold.
#[test]
fn the_index_rebuilds_to_the_same_bytes_it_folds_when_records_arrive() {
    let records = three_turns();
    let mut whole = TurnIndex::new();
    whole.extend(&records);
    let whole_bytes = serde_json::to_vec(&whole).expect("serialize");

    for page in [1usize, 2, 4, 7] {
        let mut paged = TurnIndex::new();
        for chunk in records.chunks(page) {
            paged.extend(chunk);
        }
        assert_eq!(
            serde_json::to_vec(&paged).expect("serialize"),
            whole_bytes,
            "page size {page} must fold to the same index"
        );
    }

    // A second fold of the same records is byte-identical: nothing time- or run-dependent
    // leaks into what a search reads.
    let mut again = TurnIndex::new();
    again.extend(&records);
    assert_eq!(serde_json::to_vec(&again).expect("serialize"), whole_bytes);

    // Reading a page twice (a retried read) cannot grow the index.
    let mut retried = TurnIndex::new();
    retried.extend(&records[..4]);
    retried.extend(&records[..4]);
    retried.extend(&records[4..]);
    assert_eq!(
        serde_json::to_vec(&retried).expect("serialize"),
        whole_bytes
    );
}

/// Turn numbers are the segmentation a reader uses: the user message that opened the turn.
#[test]
fn a_turn_span_names_the_record_that_opened_it() {
    let records = three_turns();
    let mut index = TurnIndex::new();
    index.extend(&records);
    let spans: Vec<(u32, u64, u64, u64)> = index
        .spans()
        .iter()
        .map(|span| {
            (
                span.turn,
                span.opener_sequence,
                span.first_sequence,
                span.last_sequence,
            )
        })
        .collect();
    assert_eq!(spans, [(1, 1, 1, 3), (2, 4, 4, 6), (3, 7, 7, 9)]);

    // A scan resumed mid-branch, seeded with the turn in force and its opener, numbers the
    // rest the same way a fold from the first record would — including `turnSequence`.
    let mut resumed = TurnIndex::resumed(2, 4);
    resumed.extend(&records[4..]);
    assert_eq!(
        resumed
            .spans()
            .iter()
            .map(|span| span.turn)
            .collect::<Vec<_>>(),
        [2, 3]
    );
    assert_eq!(resumed.spans()[0].first_sequence, 5);
    assert_eq!(resumed.spans()[1].opener_sequence, 7);
    assert_eq!(
        resumed.entry(5).map(|entry| entry.turn_sequence),
        Some(4),
        "a resumed page names the opener it was seeded with, not its own first record"
    );
}

// ---------------------------------------------------------------------------
// A hit says where it is; a miss says there is none
// ---------------------------------------------------------------------------

#[tokio::test]
async fn a_hit_carries_its_turn_sequence_and_fragment() {
    let source = Log::new(three_turns());
    let tool = Recall::new(source);
    let execution = call(&tool, &context(), json!({"about": "thirty days"})).await;
    assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
    let located = hits(&execution);
    assert_eq!(located.len(), 1, "{located:?}");
    let hit = &located[0];
    assert_eq!(hit["sequence"], json!(5));
    assert_eq!(hit["turn"], json!(2));
    assert_eq!(
        hit["turnSequence"],
        json!(4),
        "the user message that opened turn 2"
    );
    assert_eq!(hit["category"], json!("model_message"));
    assert!(
        hit["preview"]
            .as_str()
            .expect("preview")
            .contains("thirty days"),
        "{hit}"
    );
    assert_eq!(
        hit["eventId"],
        json!("event:rec-5"),
        "a hit is openable by the id it prints"
    );
    let body = String::from_utf8(execution.output.clone().expect("body")).expect("utf8");
    assert!(body.contains("T2 #5 model_message"), "{body}");
    assert!(
        body.contains("scanned #1–#9, the whole branch"),
        "the answer states its coverage: {body}"
    );
    assert_eq!(
        execution.details.as_ref().expect("details")["complete"],
        json!(true)
    );
    let details = execution.details.clone().expect("details");
    assert_eq!(
        details["turns"].as_array().map(Vec::len),
        Some(3),
        "the answer carries the turn spans it folded: {details}"
    );
    assert_eq!(details["turns"][1]["turn"], json!(2));
    assert_eq!(details["turns"][1]["openerSequence"], json!(4));
    assert_eq!(details["turns"][1]["lastSequence"], json!(6));

    // The user's own message is a hit too, with the same turn and its own sequence.
    let by_user_text = call(&tool, &context(), json!({"about": "retention policy"})).await;
    let sequences = hit_sequences(&by_user_text);
    assert_eq!(sequences, [4, 5], "the question and the answer both match");
    let user_hit = hits(&by_user_text)
        .into_iter()
        .find(|hit| hit["sequence"] == json!(4))
        .expect("the user's message");
    assert_eq!(user_hit["turn"], json!(2));
    assert_eq!(user_hit["turnSequence"], json!(4));
    assert_eq!(user_hit["category"], json!("user_intent"));
}

#[tokio::test]
async fn a_query_with_no_match_is_an_empty_success_not_an_error() {
    let source = Log::new(three_turns());
    let tool = Recall::new(source);
    let execution = call(
        &tool,
        &context(),
        json!({"about": "kubernetes admission controller"}),
    )
    .await;
    assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
    assert_eq!(execution.error_class, None);
    assert!(hits(&execution).is_empty());
    assert!(
        execution.summary.contains("no record") && execution.summary.contains("matches"),
        "{}",
        execution.summary
    );
    assert!(
        execution
            .summary
            .contains("scanned #1–#9, the whole branch"),
        "a miss still says how far it looked: {}",
        execution.summary
    );
    let details = execution.details.expect("details");
    assert_eq!(details["hits"], json!([]));
    assert_eq!(details["complete"], json!(true));
    assert_eq!(details["nextCursor"], json!(null));
}

/// The plan's cases: a user's words, a model's answer, a tool name, Chinese text and case.
#[tokio::test]
async fn every_kind_of_record_text_is_searchable_case_insensitively() {
    let source = Log::new(three_turns());
    let tool = Recall::new(source);
    let ctx = context();

    let sentence = call(&tool, &ctx, json!({"about": "trim the retention"})).await;
    assert_eq!(hit_sequences(&sentence), [4], "the user's own words");

    let uppercase = call(&tool, &ctx, json!({"about": "THIRTY DAYS"})).await;
    assert_eq!(hit_sequences(&uppercase), [5], "case does not matter");

    let tool_name = call(&tool, &ctx, json!({"about": "cargo test"})).await;
    assert_eq!(hit_sequences(&tool_name), [6], "a call's target is text");

    let filtered = call(&tool, &ctx, json!({"about": "cargo", "tool": "exec.run"})).await;
    assert_eq!(hit_sequences(&filtered), [6]);
    let other_tool = call(&tool, &ctx, json!({"about": "cargo", "tool": "fs.read"})).await;
    assert!(
        hits(&other_tool).is_empty(),
        "the tool filter narrows to a tool, not to a word"
    );

    let chinese = call(&tool, &ctx, json!({"about": "缓存失效策略"})).await;
    assert_eq!(
        hit_sequences(&chinese),
        [7, 8],
        "a CJK phrase matches without a segmenter"
    );
    let by_turn = call(&tool, &ctx, json!({"about": "缓存", "turn": 2})).await;
    assert!(
        hits(&by_turn).is_empty(),
        "turn 2 does not hold the Chinese exchange"
    );
    let quoted = call(&tool, &ctx, json!({"about": "\"thirty days\""})).await;
    assert_eq!(hit_sequences(&quoted), [5]);
}

// ---------------------------------------------------------------------------
// Pages telescope
// ---------------------------------------------------------------------------

fn many_matching(count: u64) -> Vec<RecallRecord> {
    let mut records = vec![record_with_text(
        1,
        "user_intent",
        "the user sent a user_message",
        "find them all",
    )];
    for sequence in 2..=count + 1 {
        records.push(record_with_text(
            sequence,
            "tool_result",
            &format!("a tool result: succeeded (#{sequence})"),
            &format!("the needle is in result {sequence}"),
        ));
    }
    records
}

/// One query read to its end at one page size, returning every hit object in order.
async fn search_pages(tool: &Recall, ctx: &ToolContext, about: &str, limit: u64) -> Vec<Value> {
    let mut all = Vec::new();
    let mut cursor = None;
    let mut pages = 0usize;
    loop {
        let mut arguments = json!({"about": about, "limit": limit});
        if let Some(cursor) = &cursor {
            arguments["cursor"] = json!(cursor);
        }
        let execution = call(tool, ctx, arguments).await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        all.extend(hits(&execution));
        cursor = next_cursor(&execution);
        pages += 1;
        assert!(
            cursor.is_some() || !all.is_empty(),
            "a walk that ends with nothing found is a walk that lost the hits"
        );
        assert!(pages < 10_000, "the cursor must make progress");
        if cursor.is_none() {
            break;
        }
    }
    all
}

/// Every page size is the same walk: concatenating the pages of one query equals one full
/// answer, with no hit repeated, none skipped, and the hit objects themselves identical — a
/// page boundary may not change a turn number, an opener or a fragment.
#[tokio::test]
async fn pages_of_a_search_concatenate_to_one_full_answer() {
    let count = 45;
    let source = Log::new(many_matching(count));
    let tool = Recall::new(source);
    let ctx = context();

    let mut walks = Vec::new();
    for page_size in [1, 2, 5, RECALL_MAX_RECORDS] {
        walks.push((
            page_size,
            search_pages(&tool, &ctx, "needle", page_size).await,
        ));
    }
    let expected: Vec<u64> = (2..=count + 1).collect();
    for (page_size, walk) in &walks {
        let sequences: Vec<u64> = walk
            .iter()
            .map(|hit| hit["sequence"].as_u64().expect("sequence"))
            .collect();
        assert_eq!(
            sequences, expected,
            "limit={page_size} lost or reordered a hit"
        );
        assert_eq!(
            walk, &walks[0].1,
            "limit={page_size} must deliver the same hit objects as limit=1"
        );
    }
}

/// The regression the review named: hits sit both inside one scanned page and past the scan
/// bound, and a small `limit` delivers only the first. The cursor must continue at the first
/// hit the reader was not shown — continuing at the end of the scan would step over #1999.
#[tokio::test]
async fn a_sparse_hit_inside_a_scanned_page_is_never_stepped_over() {
    let count = 4_000;
    let hits_at = [2u64, 1_999, 2_010, 3_999];
    let mut records = vec![record_with_text(
        1,
        "user_intent",
        "the user sent a user_message",
        "look through the branch",
    )];
    for sequence in 2..=count {
        let text = if hits_at.contains(&sequence) {
            "the needle is here"
        } else {
            "ordinary record text"
        };
        records.push(record_with_text(
            sequence,
            "tool_result",
            &format!("a tool result: succeeded (#{sequence})"),
            text,
        ));
    }
    let tool = Recall::new(Log::new(records));
    let ctx = context();

    let first = call(&tool, &ctx, json!({"about": "needle", "limit": 1})).await;
    assert_eq!(
        hit_sequences(&first),
        [2],
        "the first page carries the first hit"
    );
    let cursor = next_cursor(&first).expect("more hits remain");
    let parsed = SearchCursor::parse(&cursor).expect("a search cursor");
    assert_eq!(
        parsed.after, 2,
        "the last delivered hit is stated, not the scan end"
    );
    assert_eq!(
        parsed.from, 3,
        "the next page rescans right after the delivered hit, so #1999 is not skipped"
    );

    let mut walks = Vec::new();
    for page_size in [1, 2, 5, RECALL_MAX_RECORDS] {
        walks.push((
            page_size,
            search_pages(&tool, &ctx, "needle", page_size).await,
        ));
    }
    for (page_size, walk) in &walks {
        let sequences: Vec<u64> = walk
            .iter()
            .map(|hit| hit["sequence"].as_u64().expect("sequence"))
            .collect();
        assert_eq!(
            sequences,
            hits_at.to_vec(),
            "limit={page_size} must deliver every hit across the scan bound"
        );
        assert_eq!(
            walk, &walks[0].1,
            "limit={page_size} must deliver the same hit objects as limit=1"
        );
    }
}

/// The delivery budget cuts a page; the cursor that comes with the cut continues at the first
/// hit the reader was not shown. This is the shape the older listings got wrong.
#[tokio::test]
async fn a_page_cut_by_the_answer_budget_still_hands_back_a_cursor() {
    let count = 30;
    let mut records = many_matching(count);
    for record in records.iter_mut().skip(1) {
        if let Some(text) = &mut record.text {
            // Long enough that twenty hits cannot fit one 6000-character answer.
            text.push(' ');
            text.push_str(&"z".repeat(400));
        }
    }
    let source = Log::new(records);
    let tool = Recall::new(source);
    let ctx = context();

    let mut seen = Vec::new();
    let mut cursor = None;
    let mut pages = 0;
    loop {
        let mut arguments = json!({"about": "needle", "limit": RECALL_MAX_RECORDS});
        if let Some(cursor) = &cursor {
            arguments["cursor"] = json!(cursor);
        }
        let execution = call(&tool, &ctx, arguments).await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        pages += 1;
        let body = String::from_utf8(execution.output.clone().expect("body")).expect("utf8");
        assert!(
            body.len() <= pet_kernel::tool_delivery::TOOL_PAGE_PAYLOAD_CONSERVATIVE_BYTES,
            "a page that ignores the budget is a page the model cannot read whole"
        );
        let page = hit_sequences(&execution);
        assert!(!page.is_empty(), "a cut page still carries a hit: {body}");
        cursor = next_cursor(&execution);
        assert!(
            cursor.is_some() || seen.len() + page.len() == count as usize,
            "the last page is the one with nothing after it"
        );
        if let Some(cursor) = &cursor {
            assert!(
                body.contains(cursor),
                "a cut page says how to continue: {body}"
            );
            assert!(execution.truncated, "a cut page is marked truncated");
        }
        seen.extend(page);
        if cursor.is_none() {
            break;
        }
    }
    assert!(
        pages > 1,
        "the budget must have cut at least one page for this test to mean anything"
    );
    let expected: Vec<u64> = (2..=count + 1).collect();
    assert_eq!(seen, expected, "no hit was lost or repeated across the cut");
}

/// A scan that stops at its own bound says so — and the cursor continues from the record after
/// the last one it read, so a match beyond the bound is still found.
#[tokio::test]
async fn a_scan_that_hits_its_bound_reports_incomplete_and_continues() {
    let mut records = vec![record_with_text(
        1,
        "user_intent",
        "the user sent a user_message",
        "long branch",
    )];
    for sequence in 2..=RECALL_SEARCH_SCAN_MAX_RECORDS + 20 {
        let text = if sequence == 2 || sequence == RECALL_SEARCH_SCAN_MAX_RECORDS + 10 {
            "the needle is here".to_string()
        } else {
            format!("ordinary record {sequence}")
        };
        records.push(record_with_text(
            sequence,
            "tool_result",
            &format!("a tool result: succeeded (#{sequence})"),
            &text,
        ));
    }
    let source = Log::new(records);
    let tool = Recall::new(source);
    let ctx = context();

    let first = call(&tool, &ctx, json!({"about": "needle"})).await;
    assert_eq!(first.outcome, Outcome::Succeeded, "{first:?}");
    let details = first.details.clone().expect("details");
    assert_eq!(details["complete"], json!(false));
    assert_eq!(details["indexSource"], json!("scan"));
    assert_eq!(
        details["scannedThrough"],
        json!(RECALL_SEARCH_SCAN_MAX_RECORDS),
        "the scan states the last record it read"
    );
    assert_eq!(hit_sequences(&first), [2], "the hit inside the bound");
    let cursor = next_cursor(&first).expect("an incomplete scan continues");
    let body = String::from_utf8(first.output.clone().expect("body")).expect("utf8");
    assert!(
        body.contains("stopped at its bound"),
        "an incomplete answer does not claim the whole branch: {body}"
    );

    let second = call(&tool, &ctx, json!({"about": "needle", "cursor": cursor})).await;
    assert_eq!(second.outcome, Outcome::Succeeded, "{second:?}");
    assert_eq!(
        hit_sequences(&second),
        [RECALL_SEARCH_SCAN_MAX_RECORDS + 10],
        "the match past the bound is found by continuing"
    );
    assert_eq!(
        second.details.as_ref().expect("details")["complete"],
        json!(true)
    );
    assert_eq!(next_cursor(&second), None);
}

// ---------------------------------------------------------------------------
// A tool result's body is text the search reads, not a digest it points at
// ---------------------------------------------------------------------------

fn tool_output_record(sequence: u64, tool: &str, digest: &str) -> RecallRecord {
    RecallRecord {
        tool_name: Some(tool.to_string()),
        output_digest: Some(digest.to_string()),
        ..record(
            sequence,
            "tool_result",
            &format!("a tool result: succeeded from {tool}"),
        )
    }
}

/// The fact is in the tool's *body*, which no record's own text holds. The search reads it
/// through the digest gate in a bounded window and keeps the offset and an excerpt — never
/// the body, which is what "search the full text" has to mean without blowing up the index.
#[tokio::test]
async fn a_tool_results_body_is_searchable_without_copying_it_into_the_index() {
    let body = format!(
        "{}needle in the recorded body{}",
        "x".repeat(4_000),
        "y".repeat(4_000)
    );
    let digest = pet_kernel::canonical::sha256_digest(body.as_bytes());
    let mut outputs = HashMap::new();
    outputs.insert(digest.clone(), body.clone().into_bytes());
    let records = vec![
        record_with_text(
            1,
            "user_intent",
            "the user sent a user_message",
            "run the job",
        ),
        tool_output_record(2, "exec.run", &digest),
    ];
    let source = Log::with_outputs(records, outputs);
    let tool = Recall::new(source.clone());
    let execution = call(&tool, &context(), json!({"about": "needle"})).await;
    assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");

    let located = hits(&execution);
    assert_eq!(located.len(), 1, "{located:?}");
    assert_eq!(located[0]["sequence"], json!(2));
    assert_eq!(located[0]["outputDigest"], json!(digest));
    assert_eq!(
        located[0]["outputOffset"],
        json!(4_000),
        "the hit names the exact byte where the words start"
    );
    let preview = located[0]["preview"].as_str().expect("preview");
    assert!(preview.contains("needle"), "{preview}");
    assert!(
        preview.chars().count() <= 402,
        "the index keeps one bounded excerpt, not the body: {}",
        preview.chars().count()
    );
    let answer = String::from_utf8(execution.output.clone().expect("body")).expect("utf8");
    assert!(
        answer.len() < 2_000,
        "a hit is a locator and a fragment, not the recorded output: {} bytes",
        answer.len()
    );
    assert_eq!(
        source.largest_window.load(Ordering::SeqCst),
        body.len() as u64,
        "a body inside the output budget is read once, whole, and dropped"
    );
    assert_eq!(execution.details.expect("details")["complete"], json!(true));
}

/// A hit inside a recorded body names the exact byte where the matched words start — not the
/// start of the scan window that read them — so the digest read printed with the hit lands on
/// the matched line in one call instead of re-reading the body from its beginning.
#[tokio::test]
async fn a_hit_in_a_recorded_body_names_the_exact_byte_offset_and_following_it_reaches_the_line() {
    let mut body = String::new();
    for line in 0..400u32 {
        body.push_str(&format!(
            "{line:04}→record {line:04}: an ordinary recorded line\r\n"
        ));
    }
    let marker = "record 0400: the unique token KITE-4821 was recorded\r\n";
    let token_at = (body.len() + marker.find("KITE-4821").expect("marker token")) as u64;
    body.push_str(marker);
    for line in 401..520u32 {
        body.push_str(&format!(
            "{line:04}→record {line:04}: an ordinary recorded line\r\n"
        ));
    }
    let body = body.into_bytes();
    assert!(
        token_at > 6_000,
        "the match sits past a default digest page"
    );
    let digest = pet_kernel::canonical::sha256_digest(&body);
    let mut outputs = HashMap::new();
    outputs.insert(digest.clone(), body);
    let records = vec![
        record_with_text(
            1,
            "user_intent",
            "the user sent a user_message",
            "read the ledger",
        ),
        tool_output_record(2, "fs.read", &digest),
    ];
    let tool = Recall::new(Log::with_outputs(records, outputs));
    let ctx = context();

    let search = call(&tool, &ctx, json!({"about": "KITE-4821"})).await;
    assert_eq!(search.outcome, Outcome::Succeeded, "{}", search.summary);
    let located = hits(&search);
    assert_eq!(hit_sequences(&search), [2], "{located:?}");
    assert_eq!(
        located[0]["outputOffset"],
        json!(token_at),
        "the hit locates the matched bytes, not the scan window that read them: {located:?}"
    );
    let text = String::from_utf8(search.output.clone().expect("body")).expect("utf8");
    let printed = format!("(recall digest={digest} offset={token_at})");
    assert!(
        text.contains(&printed),
        "the answer prints the exact digest read the hit needs: {text}"
    );

    let first_page = call(
        &tool,
        &ctx,
        json!({"digest": digest, "offset": 0, "maxBytes": 6_000}),
    )
    .await;
    let first_page = String::from_utf8(first_page.output.clone().expect("page")).expect("utf8");
    assert!(
        !first_page.contains("KITE-4821"),
        "reading from offset 0 cannot reach a match past the first page"
    );
    let read = call(
        &tool,
        &ctx,
        json!({"digest": digest, "offset": token_at, "maxBytes": 600}),
    )
    .await;
    assert_eq!(read.outcome, Outcome::Succeeded, "{}", read.summary);
    let page = String::from_utf8(read.output.clone().expect("page")).expect("utf8");
    assert!(
        page.contains("KITE-4821 was recorded"),
        "one read at the named offset carries the matched words: {page}"
    );
}

/// A term the record's own summary already satisfied can still occur at byte 0 of the body.
/// The hit's offset and preview must point at the term the body scan actually contributed —
/// the bytes the caller still needs to read — never at that already-satisfied word.
#[tokio::test]
async fn a_hit_names_the_newly_found_term_not_an_already_satisfied_one() {
    let mut body = String::from("ledger export header\n");
    let filler = "ordinary row 台账 reconciliation entry\n";
    while body.len() < 13_000 {
        body.push_str(filler);
    }
    let needle_at = body.len() as u64;
    body.push_str(
        "audit seal AUDIT-QCYB-64NU-U8RL-4DUY issued for quarterly ledger reconciliation\r\n",
    );
    body.push_str(&filler.repeat(80));
    let digest = pet_kernel::canonical::sha256_digest(body.as_bytes());
    let mut outputs = HashMap::new();
    outputs.insert(digest.clone(), body.clone().into_bytes());
    let record = RecallRecord {
        summary: "ledger fs.read result".to_string(),
        ..tool_output_record(2, "fs.read", &digest)
    };
    let records = vec![
        record_with_text(
            1,
            "user_intent",
            "the user sent a user_message",
            "find the seal",
        ),
        record,
    ];
    let tool = Recall::new(Log::with_utf8_outputs(records, outputs));
    let ctx = context();

    let search = call(&tool, &ctx, json!({"about": "ledger \"audit seal\""})).await;
    assert_eq!(search.outcome, Outcome::Succeeded, "{}", search.summary);
    assert_eq!(hit_sequences(&search), [2]);
    let located = hits(&search);
    assert_eq!(
        located[0]["outputOffset"],
        json!(needle_at),
        "the offset must name the phrase found in the body, not `ledger` at byte 0: {located:?}"
    );
    assert!(
        located[0]["preview"]
            .as_str()
            .expect("preview")
            .contains("AUDIT-QCYB-64NU-U8RL-4DUY"),
        "the preview shows the same match the offset points at: {located:?}"
    );
    let offset = located[0]["outputOffset"].as_u64().expect("offset");
    let read = call(
        &tool,
        &ctx,
        json!({"digest": digest, "offset": offset, "maxBytes": 600}),
    )
    .await;
    assert_eq!(read.outcome, Outcome::Succeeded, "{}", read.summary);
    let page = String::from_utf8(read.output.clone().expect("page")).expect("utf8");
    assert!(
        page.starts_with("audit seal AUDIT-QCYB-64NU-U8RL-4DUY"),
        "one read from the hit's offset lands on the matched line: {page:?}"
    );

    let by_sequence = call(&tool, &ctx, json!({"sequence": 2})).await;
    assert_eq!(
        by_sequence.outcome,
        Outcome::Succeeded,
        "{}",
        by_sequence.summary
    );
    assert_eq!(
        by_sequence.details.as_ref().expect("details")["records"][0]["eventId"],
        json!("event:rec-2")
    );
    let by_id = call(&tool, &ctx, json!({"id": "event:rec-2"})).await;
    assert_eq!(by_id.outcome, Outcome::Succeeded, "{}", by_id.summary);
    assert_eq!(
        by_id.details.as_ref().expect("details")["records"][0]["sequence"],
        json!(2)
    );
    let default_page = call(&tool, &ctx, json!({"digest": digest, "offset": offset})).await;
    assert_eq!(
        default_page.outcome,
        Outcome::Succeeded,
        "{}",
        default_page.summary
    );
    let details = default_page.details.as_ref().expect("details");
    assert_eq!(details["offset"], json!(offset));
    assert_eq!(details["nextOffset"], Value::Null);
    assert_eq!(details["eof"], json!(true));
    let full_tail = String::from_utf8(default_page.output.clone().expect("page")).expect("utf8");
    assert!(full_tail.contains("AUDIT-QCYB-64NU-U8RL-4DUY"));
}

/// When the AND completes on a later search page, an earlier term that also appears near the
/// start of the resuming window must not pull `outputOffset` (or the preview) away from the term
/// this window actually found.
#[tokio::test]
async fn a_multi_page_hit_offsets_to_the_term_found_in_the_resuming_window() {
    let window = RECALL_SEARCH_OUTPUT_SCAN_MAX_BYTES as usize;
    let mut body = vec![b'x'; window * 3];
    let repeated_at = window * 2 + 10;
    for (term, at) in [
        ("alpha", 400_000usize),
        ("alpha", repeated_at),
        ("bravo", 1_400_000),
        ("charlie", 2_400_000),
    ] {
        body[at..at + term.len()].copy_from_slice(term.as_bytes());
    }
    let digest = pet_kernel::canonical::sha256_digest(&body);
    let mut outputs = HashMap::new();
    outputs.insert(digest.clone(), body.clone());
    let records = vec![
        record_with_text(1, "user_intent", "the user sent a user_message", "run it"),
        tool_output_record(2, "exec.run", &digest),
    ];
    let source = Log::with_utf8_outputs(records, outputs);
    let tool = Recall::new(source);
    let ctx = context();

    let mut cursor = None;
    let mut final_page = None;
    for _ in 0..4 {
        let mut arguments = json!({"about": "alpha bravo charlie", "limit": 1});
        if let Some(cursor) = &cursor {
            arguments["cursor"] = json!(cursor);
        }
        let page = call(&tool, &ctx, arguments).await;
        assert_eq!(page.outcome, Outcome::Succeeded, "{}", page.summary);
        if !hits(&page).is_empty() {
            final_page = Some(page);
            break;
        }
        cursor = Some(next_cursor(&page).expect("an unfinished body scan continues"));
    }
    let final_page = final_page.expect("the third window completes the AND");
    let located = hits(&final_page);
    assert_eq!(
        located[0]["outputOffset"],
        json!(2_400_000),
        "the offset names `charlie` in this window, not the earlier `alpha` also in it: {located:?}"
    );
    assert!(
        located[0]["preview"]
            .as_str()
            .expect("preview")
            .contains("charlie"),
        "{located:?}"
    );
    let read = call(
        &tool,
        &ctx,
        json!({"digest": digest, "offset": located[0]["outputOffset"]}),
    )
    .await;
    assert_eq!(read.outcome, Outcome::Succeeded, "{}", read.summary);
    let page = String::from_utf8(read.output.clone().expect("page")).expect("utf8");
    assert!(page.starts_with("charlie"), "{page:?}");
}

/// Unicode lowercasing can shrink one character (`K` 3→1 bytes) and grow others (`İ` 2→3 bytes)
/// by exactly compensating amounts: the lowered string has the same total byte length as the
/// original while positions after the shrinking character shift. `outputOffset` must never be
/// a byte index borrowed from that shifted copy — here `token_at - 2` lands inside `中`, which
/// the store's digest gate refuses as a non-boundary offset.
#[tokio::test]
async fn a_hit_offset_stays_exact_when_case_mapping_lengths_compensate() {
    let mut text = String::from("K");
    text.push_str(&"x".repeat(5_000 - text.len()));
    text.push('中');
    let token_at = text.len() as u64;
    text.push_str("NeedleToken");
    text.push_str(&"y".repeat(2_000));
    text.push_str("İİ");
    let lowered = text.to_lowercase();
    assert_eq!(
        lowered.len(),
        text.len(),
        "the fixture must reproduce equal total length with shifted local offsets"
    );
    assert_eq!(lowered.find("needletoken").unwrap() as u64, token_at - 2);
    assert_eq!(
        &text.as_bytes()[(token_at - 3) as usize..token_at as usize],
        "中".as_bytes()
    );

    let digest = pet_kernel::canonical::sha256_digest(text.as_bytes());
    let total_bytes = text.len() as u64;
    let mut outputs = HashMap::new();
    outputs.insert(digest.clone(), text.clone().into_bytes());
    let records = vec![
        record_with_text(
            1,
            "user_intent",
            "the user sent a user_message",
            "find token",
        ),
        tool_output_record(2, "fs.read", &digest),
    ];
    let tool = Recall::new(Log::with_utf8_outputs(records, outputs));
    let ctx = context();

    let search = call(&tool, &ctx, json!({"about": "needletoken"})).await;
    assert_eq!(search.outcome, Outcome::Succeeded, "{}", search.summary);
    assert_eq!(hit_sequences(&search), [2], "{}", search.summary);
    let located = hits(&search);
    let offset = located[0]["outputOffset"].as_u64().expect("offset");
    assert!(
        text.is_char_boundary(offset as usize),
        "offset {offset} must land on a UTF-8 boundary of the original body, never inside a character: {located:?}"
    );
    let read = call(&tool, &ctx, json!({"digest": digest, "offset": offset})).await;
    assert_eq!(
        read.outcome,
        Outcome::Succeeded,
        "the printed digest read must be accepted by the store: {}",
        read.summary
    );
    let page = String::from_utf8(read.output.clone().expect("page")).expect("utf8");
    assert!(
        page.contains("NeedleToken"),
        "the page from {offset} (of {total_bytes} bytes) reaches the matched token: {page:?}"
    );
}

/// A query whose words are split between the record's own text and its recorded body is still
/// an AND over the record: the body scan only asks for the terms the text does not hold.
#[tokio::test]
async fn words_split_between_record_text_and_body_still_match() {
    let body = format!("{}thirty days{}", "a".repeat(200), "b".repeat(200));
    let digest = pet_kernel::canonical::sha256_digest(body.as_bytes());
    let mut outputs = HashMap::new();
    outputs.insert(digest.clone(), body.into_bytes());
    let records = vec![
        record_with_text(1, "user_intent", "the user sent a user_message", "check it"),
        RecallRecord {
            output_digest: Some(digest.clone()),
            tool_name: Some("exec.run".to_string()),
            ..record(2, "tool_result", "the retention policy was checked")
        },
    ];
    let tool = Recall::new(Log::with_outputs(records, outputs));
    let execution = call(&tool, &context(), json!({"about": "retention thirty"})).await;
    assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
    let located = hits(&execution);
    assert_eq!(hit_sequences(&execution), [2], "{located:?}");
    assert_eq!(located[0]["outputDigest"], json!(digest));
    assert!(
        located[0]["preview"]
            .as_str()
            .expect("preview")
            .contains("thirty"),
        "the fragment comes from the body the term was found in: {located:?}"
    );
}

/// A body larger than one call's output budget is read in bounded windows; the words at its
/// tail are found by continuing at the exact byte the first page stopped on, and the answer
/// says the scan was cut (one page never reads a whole multi-megabyte body).
#[tokio::test]
async fn a_deep_body_is_found_by_continuing_past_the_output_budget() {
    let filler = "x".repeat(RECALL_SEARCH_OUTPUT_SCAN_MAX_BYTES as usize);
    let body = format!("{filler}needle at the tail");
    let digest = pet_kernel::canonical::sha256_digest(body.as_bytes());
    let mut outputs = HashMap::new();
    outputs.insert(digest.clone(), body.into_bytes());
    let records = vec![
        record_with_text(1, "user_intent", "the user sent a user_message", "run it"),
        tool_output_record(2, "exec.run", &digest),
    ];
    let source = Log::with_outputs(records, outputs);
    let tool = Recall::new(source.clone());
    let ctx = context();

    let first = call(&tool, &ctx, json!({"about": "needle"})).await;
    assert_eq!(first.outcome, Outcome::Succeeded, "{first:?}");
    assert!(
        hits(&first).is_empty(),
        "the words are beyond what one page may read, and the page says so instead of guessing"
    );
    assert_eq!(
        first.details.as_ref().expect("details")["complete"],
        json!(false)
    );
    assert_eq!(
        first.details.as_ref().expect("details")["outputGaps"],
        json!(0),
        "a cut read is not an unreadable one"
    );
    assert!(
        source.bytes_served.load(Ordering::SeqCst) <= RECALL_SEARCH_OUTPUT_SCAN_MAX_BYTES,
        "one call reads at most its output budget"
    );
    let cursor = next_cursor(&first).expect("a cut output read continues");

    let second = call(&tool, &ctx, json!({"about": "needle", "cursor": cursor})).await;
    assert_eq!(second.outcome, Outcome::Succeeded, "{second:?}");
    let located = hits(&second);
    assert_eq!(hit_sequences(&second), [2]);
    assert_eq!(
        located[0]["outputOffset"],
        json!(RECALL_SEARCH_OUTPUT_SCAN_MAX_BYTES),
        "the hit names the exact byte where the words start, at the continuation boundary"
    );
    assert!(
        located[0]["preview"]
            .as_str()
            .expect("preview")
            .contains("needle"),
        "{located:?}"
    );
    assert_eq!(
        second.details.as_ref().expect("details")["complete"],
        json!(true)
    );
}

/// A body the output budget cuts several times: the terms are an AND over the whole body, so a
/// term found before a cut must not be demanded again after it. The cursor carries the flags.
#[tokio::test]
async fn terms_found_in_earlier_windows_still_match_after_the_body_read_resumes() {
    let window = RECALL_SEARCH_OUTPUT_SCAN_MAX_BYTES as usize;
    let mut body = vec![b'x'; window * 3];
    for (term, at) in [
        ("alpha", 400_000usize),
        ("bravo", 1_400_000),
        ("charlie", 2_400_000),
    ] {
        body[at..at + term.len()].copy_from_slice(term.as_bytes());
    }
    let digest = pet_kernel::canonical::sha256_digest(&body);
    let mut outputs = HashMap::new();
    outputs.insert(digest.clone(), body.clone());
    let records = vec![
        record_with_text(1, "user_intent", "the user sent a user_message", "run it"),
        tool_output_record(2, "exec.run", &digest),
    ];
    let source = Log::with_outputs(records, outputs);
    let tool = Recall::new(source.clone());
    let ctx = context();
    let about = "alpha bravo charlie";
    let second_window = window as u64;
    let last_window = (window * 2) as u64;

    let first = call(&tool, &ctx, json!({"about": about, "limit": 1})).await;
    assert_eq!(first.outcome, Outcome::Succeeded, "{first:?}");
    assert!(
        hits(&first).is_empty(),
        "the last term is past what one page may read"
    );
    let cursor = next_cursor(&first).expect("a cut body read continues");
    let parsed = SearchCursor::parse(&cursor).expect("a search cursor");
    assert_eq!(
        (parsed.from, parsed.output_offset),
        (2, second_window),
        "the continuation resumes at the byte the first page stopped on"
    );
    assert_eq!(
        parsed.output_seen,
        [true, false, false],
        "the terms the first window found travel in the cursor"
    );

    let second = call(&tool, &ctx, json!({"about": about, "cursor": cursor})).await;
    assert_eq!(second.outcome, Outcome::Succeeded, "{second:?}");
    assert!(hits(&second).is_empty());
    let cursor = next_cursor(&second).expect("the second cut continues");
    let parsed = SearchCursor::parse(&cursor).expect("a search cursor");
    assert_eq!((parsed.from, parsed.output_offset), (2, last_window));
    assert_eq!(
        parsed.output_seen,
        [true, true, false],
        "a term found only in the second window is not forgotten by the third"
    );

    let third = call(&tool, &ctx, json!({"about": about, "cursor": cursor})).await;
    assert_eq!(third.outcome, Outcome::Succeeded, "{third:?}");
    let located = hits(&third);
    assert_eq!(
        hit_sequences(&third),
        [2],
        "the AND completes once the last window is read: {located:?}"
    );
    assert_eq!(
        located[0]["outputOffset"],
        json!(2_400_000),
        "the hit names the exact byte where the last required term was found"
    );
    assert_eq!(
        third.details.as_ref().expect("details")["complete"],
        json!(true)
    );
    assert_eq!(next_cursor(&third), None);
    assert_eq!(
        source.bytes_served.load(Ordering::SeqCst),
        body.len() as u64,
        "every byte is read once: the continuation does not rescan from the start"
    );
}

/// The other half of the same rule: a term that is nowhere is reported missing after the whole
/// body was read, no matter how many cuts the budget made on the way.
#[tokio::test]
async fn a_term_that_is_nowhere_is_reported_missing_after_the_body_is_fully_read() {
    let window = RECALL_SEARCH_OUTPUT_SCAN_MAX_BYTES as usize;
    let mut body = vec![b'x'; window * 3];
    for (term, at) in [("alpha", 400_000usize), ("bravo", 1_400_000)] {
        body[at..at + term.len()].copy_from_slice(term.as_bytes());
    }
    let digest = pet_kernel::canonical::sha256_digest(&body);
    let mut outputs = HashMap::new();
    outputs.insert(digest.clone(), body.clone());
    let records = vec![
        record_with_text(1, "user_intent", "the user sent a user_message", "run it"),
        tool_output_record(2, "exec.run", &digest),
    ];
    let source = Log::with_outputs(records, outputs);
    let tool = Recall::new(source.clone());
    let ctx = context();
    let about = "alpha bravo charlie";

    let mut cursor = None;
    let mut pages = 0usize;
    loop {
        let mut arguments = json!({"about": about});
        if let Some(cursor) = &cursor {
            arguments["cursor"] = json!(cursor);
        }
        let execution = call(&tool, &ctx, arguments).await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        pages += 1;
        assert!(
            hits(&execution).is_empty(),
            "two of three terms are not a match: {:?}",
            hits(&execution)
        );
        cursor = next_cursor(&execution);
        if cursor.is_none() {
            let details = execution.details.clone().expect("details");
            assert_eq!(details["complete"], json!(true));
            assert_eq!(details["outputGaps"], json!(0));
            assert!(
                execution.summary.contains("no record") && execution.summary.contains("matches"),
                "{}",
                execution.summary
            );
            break;
        }
        assert!(pages < 10, "the cursor must make progress");
    }
    assert_eq!(
        pages, 3,
        "the body was cut twice, and the miss is stated only once it was read whole"
    );
    assert_eq!(
        source.bytes_served.load(Ordering::SeqCst),
        body.len() as u64
    );
}

/// Bytes retention has taken are not "no match": the answer counts them and says the search
/// could not read them, so a model never concludes the branch is empty from a partial read.
#[tokio::test]
async fn an_output_that_cannot_be_read_is_reported_instead_of_silently_missed() {
    let digest = format!("sha256:{}", "0".repeat(64));
    let records = vec![
        record_with_text(1, "user_intent", "the user sent a user_message", "run it"),
        tool_output_record(2, "exec.run", &digest),
    ];
    let tool = Recall::new(Log::new(records));
    let execution = call(&tool, &context(), json!({"about": "needle"})).await;
    assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
    assert!(hits(&execution).is_empty());
    let details = execution.details.clone().expect("details");
    assert_eq!(details["complete"], json!(false));
    assert_eq!(details["outputGaps"], json!(1));
    assert!(
        execution.summary.contains("could not be read"),
        "the answer names the gap: {}",
        execution.summary
    );
    assert!(execution.truncated);
}

// ---------------------------------------------------------------------------
// Cancellation, concurrency, and the cursor's identity
// ---------------------------------------------------------------------------

/// A search cancelled between pages produces no answer at all — not an empty one.
#[tokio::test]
async fn a_search_cancelled_mid_scan_reports_cancelled_and_no_hits() {
    let records = many_matching(60);
    let cancel = CancelToken::new();
    let source = Log::cancelling(records, cancel.clone());
    let tool = Recall::new(source);
    let execution = call_with(&tool, &context(), json!({"about": "needle"}), cancel).await;
    assert_eq!(
        execution.outcome,
        Outcome::CancelledQuiescent,
        "{execution:?}"
    );
    assert_eq!(execution.error_class, Some(ErrorClass::Cancelled));
    assert!(
        execution.output.is_none(),
        "a cancelled read carries no page"
    );
    assert!(execution.details.is_none());
    assert!(execution.execution_quiescent);
    assert!(!execution.side_effect_started);
}

/// The index holds no shared mutable state, so concurrent readers fold the same bytes; and the
/// tool itself is callable concurrently without one call's page bleeding into another's.
#[tokio::test]
async fn concurrent_callers_get_the_same_index_and_the_same_page() {
    let records = three_turns();
    let expected = {
        let mut index = TurnIndex::new();
        index.extend(&records);
        serde_json::to_vec(&index).expect("serialize")
    };
    let shared = Arc::new(records.clone());
    let handles: Vec<_> = (0..8)
        .map(|_| {
            let shared = Arc::clone(&shared);
            std::thread::spawn(move || {
                let mut index = TurnIndex::new();
                index.extend(&shared);
                serde_json::to_vec(&index).expect("serialize")
            })
        })
        .collect();
    for handle in handles {
        assert_eq!(handle.join().expect("thread"), expected);
    }

    let tool = Recall::new(Log::new(records));
    let ctx = context();
    let prepared = tool
        .prepare(&json!({"about": "thirty days"}), &ctx)
        .expect("prepare");
    let (first, second, third) = tokio::join!(
        tool.execute(&prepared, ctx.clone(), CancelToken::new()),
        tool.execute(&prepared, ctx.clone(), CancelToken::new()),
        tool.execute(&prepared, ctx.clone(), CancelToken::new()),
    );
    assert_eq!(first, second);
    assert_eq!(second, third);
    assert_eq!(hit_sequences(&first), [5]);
}

/// A cursor is tied to the query that issued it, so a page cannot be continued under other
/// words and spliced into one answer.
#[tokio::test]
async fn a_cursor_cannot_be_continued_under_a_different_query() {
    let request = SearchRequest::parse("retention", None, None, None).expect("parse");
    assert_eq!(request.digest().len(), 12);
    assert_eq!(
        request.digest(),
        SearchRequest::parse(" retention ", None, None, None)
            .expect("parse")
            .digest(),
        "surrounding space is a term boundary, not part of the word"
    );
    assert_ne!(
        request.digest(),
        SearchRequest::parse("retentio", None, None, None)
            .expect("parse")
            .digest()
    );
    assert_ne!(
        request.digest(),
        SearchRequest::parse("retention", Some("exec.run"), None, None)
            .expect("parse")
            .digest()
    );

    let source = Log::new(three_turns());
    let tool = Recall::new(source);
    let ctx = context();
    let one_match: u64 = 1;
    let execution = call(
        &tool,
        &ctx,
        json!({"about": "retention", "limit": one_match}),
    )
    .await;
    let cursor = next_cursor(&execution).unwrap_or_else(|| {
        // One match fits one page; make the cursor by hand from the shape the tool prints.
        let details = execution.details.clone().expect("details");
        let hit = &details["hits"][0];
        let sequence = hit["sequence"].as_u64().expect("sequence");
        format!(
            "srch:{}:{}:0:{}:{}:{}",
            SearchRequest::parse("retention", None, None, None)
                .expect("parse")
                .digest(),
            sequence + 1,
            sequence,
            hit["turn"].as_u64().expect("turn"),
            hit["turnSequence"].as_u64().expect("turn sequence")
        )
    });
    let error = tool
        .prepare(&json!({"about": "caching", "cursor": cursor}), &ctx)
        .expect_err("a cursor belongs to its query");
    assert_eq!(error.class, ErrorClass::InvalidInput, "{error:?}");
    assert!(
        error.message.contains("different search"),
        "{}",
        error.message
    );

    // And the selectors stay one question.
    let error = tool
        .prepare(&json!({"about": "retention", "sequence": 5}), &ctx)
        .expect_err("two selectors");
    assert_eq!(error.class, ErrorClass::InvalidInput, "{error:?}");
    assert!(error.message.contains("sequence"), "{}", error.message);
    assert!(tool
        .prepare(
            &json!({"about": "x", "limit": RECALL_MAX_RECORDS + 1}),
            &ctx
        )
        .is_err());
    assert!(tool.prepare(&json!({"about": "   "}), &ctx).is_err());
    assert!(tool
        .prepare(&json!({"about": "\"open phrase"}), &ctx)
        .is_err());
}

// ---------------------------------------------------------------------------
// A tool result's tool is attribution, not text
// ---------------------------------------------------------------------------

fn named_output_record(sequence: u64, tool: &str, digest: &str) -> RecallRecord {
    RecallRecord {
        tool_name: Some(tool.to_string()),
        output_digest: Some(digest.to_string()),
        ..record(sequence, "tool_result", "a tool result: succeeded")
    }
}

/// The source resolves a tool result's tool from the call that dispatched it, and the index
/// uses that name for exactly two things: narrowing `tool=` and labelling the hit line. It is
/// not text the record says, so a query without `tool` still matches the words it always did.
#[tokio::test]
async fn a_results_tool_name_narrows_without_becoming_searchable_text() {
    let body = "the amber compass points north";
    let digest = pet_kernel::canonical::sha256_digest(body.as_bytes());
    let run_body = "amber compass, from another tool";
    let run_digest = pet_kernel::canonical::sha256_digest(run_body.as_bytes());
    let mut outputs = HashMap::new();
    outputs.insert(digest.clone(), body.as_bytes().to_vec());
    outputs.insert(run_digest.clone(), run_body.as_bytes().to_vec());
    let records = vec![
        record_with_text(1, "user_intent", "the user sent a user_message", "read it"),
        named_output_record(2, "fs.read", &digest),
        named_output_record(3, "exec.run", &run_digest),
    ];
    let tool = Recall::new(Log::with_outputs(records, outputs));
    let ctx = context();

    let read = call(&tool, &ctx, json!({"about": "amber", "tool": "fs.read"})).await;
    assert_eq!(hit_sequences(&read), [2], "{}", read.summary);
    assert_eq!(hits(&read)[0]["toolName"], json!("fs.read"));
    let other = call(&tool, &ctx, json!({"about": "amber", "tool": "exec.run"})).await;
    assert_eq!(hit_sequences(&other), [3], "{}", other.summary);

    let unfiltered = call(&tool, &ctx, json!({"about": "amber"})).await;
    assert_eq!(
        hit_sequences(&unfiltered),
        [2, 3],
        "a query without `tool` matches every output that holds the words: {}",
        unfiltered.summary
    );

    let by_name = call(&tool, &ctx, json!({"about": "\"fs.read\""})).await;
    assert!(
        hit_sequences(&by_name).is_empty(),
        "a result's name is attribution, not a word the record says: {}",
        by_name.summary
    );
}

// ---------------------------------------------------------------------------
// Range bounds, snapshot bounds, and the history they do and do not end
// ---------------------------------------------------------------------------

fn listed_pairs(execution: &ToolExecution) -> Vec<(u64, String)> {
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
                    )
                })
                .collect()
        })
        .unwrap_or_default()
}

fn listed_sequences(execution: &ToolExecution) -> Vec<u64> {
    listed_pairs(execution)
        .into_iter()
        .map(|(sequence, _)| sequence)
        .collect()
}

fn records_one_to(count: u64) -> Vec<RecallRecord> {
    (1..=count)
        .map(|sequence| {
            record_with_text(
                sequence,
                "user_intent",
                &format!("record {sequence}"),
                &format!("body {sequence}"),
            )
        })
        .collect()
}

async fn walk_listing(
    tool: &Recall,
    ctx: &ToolContext,
    first: ToolExecution,
) -> Vec<(u64, String)> {
    let mut all = listed_pairs(&first);
    let mut cursor = next_cursor(&first);
    let mut pages = 0;
    while let Some(value) = cursor {
        pages += 1;
        assert!(pages < 50, "the cursor walk must terminate");
        let page = call(tool, ctx, json!({"cursor": value, "limit": 20})).await;
        assert_eq!(page.outcome, Outcome::Succeeded, "{}", page.summary);
        all.extend(listed_pairs(&page));
        cursor = next_cursor(&page);
    }
    all
}

/// An explicit `toSequence` ends the requested range. It does not say the branch's history
/// ends there, and the page must not claim it does.
#[tokio::test]
async fn a_bounded_listing_reports_the_range_end_not_the_end_of_history() {
    let tool = Recall::new(Log::with_bound(records_one_to(8), Some(8)));
    let ctx = context();

    let cut = call(
        &tool,
        &ctx,
        json!({"fromSequence": 1, "toSequence": 4, "limit": 20}),
    )
    .await;
    assert_eq!(cut.outcome, Outcome::Succeeded, "{}", cut.summary);
    assert_eq!(listed_sequences(&cut), [1, 2, 3, 4]);
    let details = cut.details.clone().expect("details");
    assert_eq!(details["endOfRange"], json!(true));
    assert_eq!(
        details["endOfHistory"],
        json!(false),
        "the requested range ended before the snapshot did: {details}"
    );
    let body = String::from_utf8(cut.output.clone().expect("body")).expect("utf8");
    let text = format!("{}\n{body}", cut.summary);
    assert!(text.contains("requested range"), "{text}");
    assert!(
        !text.contains("no further model-visible history"),
        "a range end must not claim history ended: {text}"
    );

    let rest = call(
        &tool,
        &ctx,
        json!({"fromSequence": 5, "toSequence": 8, "limit": 20}),
    )
    .await;
    assert_eq!(listed_sequences(&rest), [5, 6, 7, 8]);
    let details = rest.details.clone().expect("details");
    assert_eq!(
        details["endOfHistory"],
        json!(true),
        "the snapshot ends at #8: {details}"
    );
    let body = String::from_utf8(rest.output.clone().expect("body")).expect("utf8");
    let text = format!("{}\n{body}", rest.summary);
    assert!(
        text.contains("no further model-visible history as of this request"),
        "{text}"
    );
}

/// An empty page inside a requested range that stops before the snapshot says only that the
/// range is empty; an empty page past the snapshot end says the history as of the request
/// has ended.
#[tokio::test]
async fn an_empty_listing_range_does_not_claim_the_history_ended() {
    let records = vec![
        record_with_text(1, "user_intent", "record 1", "body 1"),
        record_with_text(2, "user_intent", "record 2", "body 2"),
        record_with_text(3, "user_intent", "record 3", "body 3"),
        record_with_text(4, "user_intent", "record 4", "body 4"),
        record_with_text(7, "user_intent", "record 7", "body 7"),
        record_with_text(8, "user_intent", "record 8", "body 8"),
    ];
    let tool = Recall::new(Log::with_bound(records, Some(8)));
    let ctx = context();

    let empty_range = call(
        &tool,
        &ctx,
        json!({"fromSequence": 5, "toSequence": 6, "limit": 20}),
    )
    .await;
    assert_eq!(
        empty_range.outcome,
        Outcome::Succeeded,
        "{}",
        empty_range.summary
    );
    assert!(listed_sequences(&empty_range).is_empty());
    let details = empty_range.details.clone().expect("details");
    assert_eq!(details["endOfHistory"], json!(false), "{details}");
    assert!(
        empty_range.summary.contains("requested range"),
        "{}",
        empty_range.summary
    );
    assert!(
        !empty_range
            .summary
            .contains("no further model-visible history"),
        "{}",
        empty_range.summary
    );

    let past_snapshot = call(&tool, &ctx, json!({"fromSequence": 9, "limit": 20})).await;
    assert_eq!(
        past_snapshot.outcome,
        Outcome::Succeeded,
        "{}",
        past_snapshot.summary
    );
    assert!(listed_sequences(&past_snapshot).is_empty());
    let details = past_snapshot.details.clone().expect("details");
    assert_eq!(details["endOfHistory"], json!(true), "{details}");
    assert!(
        past_snapshot
            .summary
            .contains("no model-visible history in this range as of this request"),
        "{}",
        past_snapshot.summary
    );
}

/// A search bounded by `toSequence` ends at a requested range, not at the end of history: it
/// is not complete relative to the branch, and its coverage says so. A bound beyond the
/// snapshot stops at the snapshot end and is complete; the scan bound is stated explicitly.
#[tokio::test]
async fn a_search_bounded_by_to_sequence_says_range_not_whole_branch() {
    let records = vec![
        record_with_text(1, "user_intent", "opened", "intro"),
        record_with_text(
            4,
            "model_message",
            "marker in the middle",
            "the marker sits here",
        ),
        record_with_text(8, "model_message", "marker later", "the marker sits later"),
    ];
    let tool = Recall::new(Log::with_bound(records, Some(8)));
    let ctx = context();

    let bounded = call(&tool, &ctx, json!({"about": "marker", "toSequence": 4})).await;
    assert_eq!(bounded.outcome, Outcome::Succeeded, "{}", bounded.summary);
    assert_eq!(hit_sequences(&bounded), [4]);
    let details = bounded.details.clone().expect("details");
    assert_eq!(
        details["complete"],
        json!(false),
        "a requested range end is not a complete scan of history: {details}"
    );
    assert_eq!(details["scanTo"], json!(4));
    let body = String::from_utf8(bounded.output.clone().expect("body")).expect("utf8");
    assert!(
        bounded.summary.contains("requested range"),
        "{}",
        bounded.summary
    );
    assert!(body.contains("requested range"), "{body}");
    assert!(
        !body.contains("whole branch"),
        "a bounded search must not claim the whole branch: {body}"
    );

    let snapshot = call(&tool, &ctx, json!({"about": "marker", "toSequence": 100})).await;
    assert_eq!(snapshot.outcome, Outcome::Succeeded, "{}", snapshot.summary);
    assert_eq!(hit_sequences(&snapshot), [4, 8]);
    let details = snapshot.details.clone().expect("details");
    assert_eq!(details["complete"], json!(true), "{details}");
    assert_eq!(details["scanTo"], json!(8));
    let body = String::from_utf8(snapshot.output.clone().expect("body")).expect("utf8");
    assert!(
        body.contains("this request's snapshot"),
        "the coverage names the snapshot end: {body}"
    );
    assert!(!body.contains("requested range"), "{body}");
}

/// A continuation page with no new hits says there are no further matches after the hits
/// already delivered, instead of claiming nothing in the branch matched.
#[tokio::test]
async fn a_continuation_page_with_no_new_hits_does_not_say_nothing_matched() {
    let mut records = vec![record_with_text(
        1,
        "user_intent",
        "the user sent a user_message",
        "long walk",
    )];
    for sequence in 2..=RECALL_SEARCH_SCAN_MAX_RECORDS + 50 {
        let text = if sequence == 2 {
            "the needle is here".to_string()
        } else {
            format!("filler {sequence}")
        };
        records.push(record_with_text(
            sequence,
            "tool_result",
            &format!("result {sequence}"),
            &text,
        ));
    }
    let tool = Recall::new(Log::new(records));
    let ctx = context();
    let first = call(&tool, &ctx, json!({"about": "needle"})).await;
    assert_eq!(first.outcome, Outcome::Succeeded, "{}", first.summary);
    assert_eq!(hit_sequences(&first), [2]);
    let cursor = next_cursor(&first).expect("the scan stopped at its bound");
    let second = call(&tool, &ctx, json!({"about": "needle", "cursor": cursor})).await;
    assert_eq!(second.outcome, Outcome::Succeeded, "{}", second.summary);
    assert!(hit_sequences(&second).is_empty());
    assert!(
        second.summary.contains("no further record"),
        "{}",
        second.summary
    );
    assert!(
        !second.summary.contains("no record in"),
        "{}",
        second.summary
    );
}

// ---------------------------------------------------------------------------
// Snapshot bounds are pinned for fitted re-reads and legacy cursors
// ---------------------------------------------------------------------------

struct PagingLog {
    records: Mutex<Vec<RecallRecord>>,
    append_after_first_range: Mutex<Option<Vec<RecallRecord>>>,
    reads: AtomicUsize,
    range_calls: AtomicUsize,
    page_calls: AtomicUsize,
}

impl PagingLog {
    fn new(records: Vec<RecallRecord>, appended: Vec<RecallRecord>) -> Arc<PagingLog> {
        Arc::new(PagingLog {
            records: Mutex::new(records),
            append_after_first_range: Mutex::new(Some(appended)),
            reads: AtomicUsize::new(0),
            range_calls: AtomicUsize::new(0),
            page_calls: AtomicUsize::new(0),
        })
    }

    fn append_after_first_read(&self, read_index: usize) {
        if read_index == 1 {
            if let Some(appended) = self.append_after_first_range.lock().expect("append").take() {
                self.records.lock().expect("records").extend(appended);
            }
        }
    }

    fn answer(records: &[RecallRecord], from: u64, to: Option<u64>, limit: u64) -> RecallAnswer {
        let bound = records.last().map(|record| record.sequence).unwrap_or(0);
        let upper = to.map_or(bound, |to| to.min(bound));
        let mut matching: Vec<RecallRecord> = records
            .iter()
            .filter(|record| record.sequence >= from && record.sequence <= upper)
            .cloned()
            .collect();
        let more = matching.len() as u64 > limit;
        let mut next = None;
        if more {
            matching.truncate(limit as usize);
            let last = matching
                .last()
                .map(|record| record.sequence)
                .unwrap_or(from);
            next = Some(format!("seq:{}..{upper}", last + 1));
        }
        RecallAnswer::Records {
            records: matching,
            next,
            total: None,
        }
    }
}

impl RecallSource for PagingLog {
    fn snapshot_upper_bound(&self, _scope: &RecallScope) -> Result<Option<u64>, RecallFault> {
        let records = self.records.lock().expect("records");
        Ok(records.last().map(|record| record.sequence))
    }

    fn recall(
        &self,
        _scope: &RecallScope,
        query: &RecallQuery,
    ) -> Result<RecallAnswer, RecallFault> {
        match query {
            RecallQuery::Range { from, to, limit } => {
                self.range_calls.fetch_add(1, Ordering::SeqCst);
                let read_index = self.reads.fetch_add(1, Ordering::SeqCst) + 1;
                let answer = {
                    let records = self.records.lock().expect("records");
                    Self::answer(&records, *from, *to, *limit)
                };
                self.append_after_first_read(read_index);
                Ok(answer)
            }
            RecallQuery::Page { cursor, limit } => {
                self.page_calls.fetch_add(1, Ordering::SeqCst);
                let read_index = self.reads.fetch_add(1, Ordering::SeqCst) + 1;
                let rest = cursor
                    .strip_prefix("seq:")
                    .ok_or_else(|| RecallFault::invalid("test cursor"))?;
                let (from, to) = match rest.split_once("..") {
                    Some((from, to)) => (
                        from.parse::<u64>()
                            .map_err(|_| RecallFault::invalid("test cursor"))?,
                        Some(
                            to.parse::<u64>()
                                .map_err(|_| RecallFault::invalid("test cursor"))?,
                        ),
                    ),
                    None => (
                        rest.parse::<u64>()
                            .map_err(|_| RecallFault::invalid("test cursor"))?,
                        None,
                    ),
                };
                let answer = {
                    let records = self.records.lock().expect("records");
                    Self::answer(&records, from, to, *limit)
                };
                self.append_after_first_read(read_index);
                Ok(answer)
            }
            other => Err(RecallFault::invalid(format!(
                "the paging test log does not serve {other:?}"
            ))),
        }
    }
}

fn wide_record(sequence: u64, id: &str) -> RecallRecord {
    RecallRecord {
        event_id: id.to_string(),
        text: Some("w".repeat(400)),
        ..record(sequence, "tool_result", &format!("result {sequence}"))
    }
}

/// An explicit `toSequence` beyond the first read's snapshot is pinned at the first read:
/// neither the budget-fitted re-read nor the pages that follow may reach events appended
/// after that snapshot.
#[tokio::test]
async fn a_fitted_reread_keeps_the_pinned_snapshot_for_an_explicit_to_sequence() {
    let initial: Vec<RecallRecord> = (1..=40)
        .map(|sequence| wide_record(sequence, &format!("event:seed-{sequence}")))
        .collect();
    let appended: Vec<RecallRecord> = (41..=52)
        .map(|sequence| wide_record(sequence, &format!("event:between-{sequence}")))
        .collect();
    let source = PagingLog::new(initial, appended);
    let tool = Recall::new(source.clone());
    let ctx = context();

    let first = call(
        &tool,
        &ctx,
        json!({"fromSequence": 1, "toSequence": 100, "limit": 20}),
    )
    .await;
    assert_eq!(first.outcome, Outcome::Succeeded, "{}", first.summary);
    assert_eq!(
        source.range_calls.load(Ordering::SeqCst),
        2,
        "the page was budget-fitted and re-read once"
    );
    let details = first.details.clone().expect("details");
    let shown = listed_sequences(&first).len();
    assert!(
        shown > 0 && shown < 20,
        "the page must be budget-fitted: {shown}"
    );
    assert_eq!(
        details["nextCursor"],
        json!(format!("seq:{}..40", shown as u64 + 1)),
        "the continuation stays inside the first read's snapshot: {details}"
    );

    let all = walk_listing(&tool, &ctx, first).await;
    let sequences: Vec<u64> = all.iter().map(|(sequence, _)| *sequence).collect();
    assert_eq!(
        sequences,
        (1..=40).collect::<Vec<u64>>(),
        "the pinned snapshot is read whole with no appended event"
    );
    assert!(
        all.iter().all(|(_, id)| id.starts_with("event:seed-")),
        "events appended after the first read leaked into the snapshot: {all:?}"
    );
}

/// A legacy cursor with no upper bound is normalized to the first read's snapshot before the
/// fitted re-read, so a concurrent append cannot widen the cursor into later events.
#[tokio::test]
async fn a_fitted_reread_keeps_a_legacy_cursor_within_the_first_snapshot() {
    let initial: Vec<RecallRecord> = (1..=40)
        .map(|sequence| wide_record(sequence, &format!("event:seed-{sequence}")))
        .collect();
    let appended: Vec<RecallRecord> = (41..=52)
        .map(|sequence| wide_record(sequence, &format!("event:between-{sequence}")))
        .collect();
    let source = PagingLog::new(initial, appended);
    let tool = Recall::new(source.clone());
    let ctx = context();

    let first = call(&tool, &ctx, json!({"cursor": "seq:5", "limit": 20})).await;
    assert_eq!(first.outcome, Outcome::Succeeded, "{}", first.summary);
    assert_eq!(
        source.page_calls.load(Ordering::SeqCst),
        2,
        "the page was budget-fitted and re-read once"
    );
    let details = first.details.clone().expect("details");
    let shown = listed_sequences(&first).len();
    assert!(
        shown > 0 && shown < 20,
        "the page must be budget-fitted: {shown}"
    );
    assert_eq!(
        details["nextCursor"],
        json!(format!("seq:{}..40", 5 + shown as u64)),
        "the legacy cursor is pinned to the first snapshot: {details}"
    );

    let all = walk_listing(&tool, &ctx, first).await;
    let sequences: Vec<u64> = all.iter().map(|(sequence, _)| *sequence).collect();
    assert_eq!(sequences, (5..=40).collect::<Vec<u64>>());
    assert!(
        all.iter().all(|(_, id)| id.starts_with("event:seed-")),
        "events appended after the first read leaked into the snapshot: {all:?}"
    );
}

// ---------------------------------------------------------------------------
// Output scan boundaries
// ---------------------------------------------------------------------------

/// A term split across the 1 MiB output budget boundary is carried in the search cursor,
/// so the continuation still finds it instead of concluding the body holds nothing.
#[tokio::test]
async fn a_term_straddling_the_output_budget_boundary_is_carried_into_the_cursor() {
    let boundary = RECALL_SEARCH_OUTPUT_SCAN_MAX_BYTES as usize;
    let mut body = vec![b'x'; boundary - 1];
    body.extend_from_slice(b"abc");
    body.extend_from_slice(&vec![b'y'; 2_000]);
    let digest = pet_kernel::canonical::sha256_digest(&body);
    let mut outputs = HashMap::new();
    outputs.insert(digest.clone(), body.clone());
    let records = vec![
        record_with_text(1, "user_intent", "the user sent a user_message", "run it"),
        tool_output_record(2, "exec.run", &digest),
    ];
    let source = Log::with_outputs(records, outputs);
    let tool = Recall::new(source.clone());
    let ctx = context();

    let first = call(&tool, &ctx, json!({"about": "abc"})).await;
    assert_eq!(first.outcome, Outcome::Succeeded, "{}", first.summary);
    assert!(
        hit_sequences(&first).is_empty(),
        "the word is split across the cut: {first:?}"
    );
    let details = first.details.clone().expect("details");
    assert_eq!(details["complete"], json!(false));
    assert_eq!(details["outputGaps"], json!(0));
    let cursor = next_cursor(&first).expect("a cut body read continues");
    let parsed = SearchCursor::parse(&cursor).expect("search cursor");
    assert_eq!(parsed.output_offset, RECALL_SEARCH_OUTPUT_SCAN_MAX_BYTES);

    let second = call(&tool, &ctx, json!({"about": "abc", "cursor": cursor})).await;
    assert_eq!(second.outcome, Outcome::Succeeded, "{}", second.summary);
    assert_eq!(
        hit_sequences(&second),
        [2],
        "the term straddling the boundary is found on the next page: {}",
        second.summary
    );
    let located = hits(&second);
    assert_eq!(
        located[0]["outputOffset"],
        json!(RECALL_SEARCH_OUTPUT_SCAN_MAX_BYTES - 1),
        "the straddling term starts one byte before the cut"
    );
    assert!(
        located[0]["preview"]
            .as_str()
            .expect("preview")
            .contains("abc"),
        "{located:?}"
    );
    assert_eq!(
        second.details.as_ref().expect("details")["complete"],
        json!(true)
    );
    assert_eq!(
        source.bytes_served.load(Ordering::SeqCst),
        body.len() as u64,
        "each byte is read once"
    );
}

/// A zero-byte window before the body's end is the output budget's character-boundary cut,
/// not an unreadable output: it hands back a cursor that resumes at that byte.
#[tokio::test]
async fn a_zero_byte_window_before_the_end_is_a_budget_cut_not_a_miss() {
    let mut body = "界".repeat(349_527).into_bytes();
    let cut_at = RECALL_SEARCH_OUTPUT_SCAN_MAX_BYTES - 1;
    let needle_at = body.len() as u64;
    body.extend_from_slice(b"needle at the tail");
    let digest = pet_kernel::canonical::sha256_digest(&body);
    let mut outputs = HashMap::new();
    outputs.insert(digest.clone(), body.clone());
    let records = vec![
        record_with_text(1, "user_intent", "the user sent a user_message", "run it"),
        tool_output_record(2, "exec.run", &digest),
    ];
    let source = Log::with_utf8_outputs(records, outputs);
    let tool = Recall::new(source.clone());
    let ctx = context();

    let first = call(&tool, &ctx, json!({"about": "needle"})).await;
    assert_eq!(first.outcome, Outcome::Succeeded, "{}", first.summary);
    assert!(hit_sequences(&first).is_empty());
    let details = first.details.clone().expect("details");
    assert_eq!(
        details["complete"],
        json!(false),
        "a cut window is not a complete scan: {details}"
    );
    assert_eq!(
        details["outputGaps"],
        json!(0),
        "a budget cut is not an unreadable output: {details}"
    );
    let cursor = next_cursor(&first).expect("the cut continues at the same byte");
    let parsed = SearchCursor::parse(&cursor).expect("search cursor");
    assert_eq!(parsed.output_offset, cut_at);

    let second = call(&tool, &ctx, json!({"about": "needle", "cursor": cursor})).await;
    assert_eq!(second.outcome, Outcome::Succeeded, "{}", second.summary);
    assert_eq!(hit_sequences(&second), [2], "{}", second.summary);
    let located = hits(&second);
    assert_eq!(located[0]["outputOffset"], json!(needle_at));
    assert!(
        located[0]["preview"]
            .as_str()
            .expect("preview")
            .contains("needle"),
        "{located:?}"
    );
    assert_eq!(
        second.details.as_ref().expect("details")["complete"],
        json!(true)
    );
    assert_eq!(
        source.bytes_served.load(Ordering::SeqCst),
        body.len() as u64,
        "each byte is read once"
    );
}

/// A phrase in mixed case with multi-byte characters around the 1 MiB cut: the carried tail
/// holds whole UTF-8 characters and the continuation still names the phrase's first byte.
#[tokio::test]
async fn a_multibyte_case_insensitive_phrase_straddling_the_cut_reports_its_first_byte() {
    let boundary = RECALL_SEARCH_OUTPUT_SCAN_MAX_BYTES as usize;
    let start = boundary - 5;
    let mut body = String::new();
    while body.len() + 3 <= start {
        body.push('界');
    }
    while body.len() < start {
        body.push('x');
    }
    assert_eq!(body.len(), start);
    body.push_str("AUDIT 台账 SEAL");
    body.push_str(&"y".repeat(2_000));
    let phrase_at = start as u64;
    let digest = pet_kernel::canonical::sha256_digest(body.as_bytes());
    let mut outputs = HashMap::new();
    outputs.insert(digest.clone(), body.clone().into_bytes());
    let records = vec![
        record_with_text(
            1,
            "user_intent",
            "the user sent a user_message",
            "find phrase",
        ),
        tool_output_record(2, "exec.run", &digest),
    ];
    let source = Log::with_utf8_outputs(records, outputs);
    let tool = Recall::new(source.clone());
    let ctx = context();

    let about = "\"audit 台账 seal\"";
    let first = call(&tool, &ctx, json!({"about": about})).await;
    assert_eq!(first.outcome, Outcome::Succeeded, "{}", first.summary);
    assert!(
        hits(&first).is_empty(),
        "the phrase is split across the cut"
    );
    let cursor = next_cursor(&first).expect("a cut body read continues");

    let second = call(&tool, &ctx, json!({"about": about, "cursor": cursor})).await;
    assert_eq!(second.outcome, Outcome::Succeeded, "{}", second.summary);
    assert_eq!(hit_sequences(&second), [2]);
    let located = hits(&second);
    assert_eq!(located[0]["outputOffset"], json!(phrase_at), "{located:?}");
    assert!(located[0]["preview"].as_str().unwrap().contains("台账"));
    assert_eq!(
        source.bytes_served.load(Ordering::SeqCst),
        body.len() as u64,
        "the search reads each byte once across the cursor pages"
    );
    let read = call(
        &tool,
        &ctx,
        json!({"digest": digest, "offset": located[0]["outputOffset"], "maxBytes": 64}),
    )
    .await;
    assert_eq!(read.outcome, Outcome::Succeeded, "{}", read.summary);
    let page = String::from_utf8(read.output.clone().expect("page")).expect("utf8");
    assert!(page.starts_with("AUDIT 台账 SEAL"), "{page:?}");
}

// ---------------------------------------------------------------------------
// Argument validation
// ---------------------------------------------------------------------------

#[test]
fn a_search_rejects_to_sequence_zero() {
    let tool = Recall::new(Log::new(three_turns()));
    let error = tool
        .prepare(&json!({"about": "needle", "toSequence": 0}), &context())
        .expect_err("toSequence starts at 1");
    assert_eq!(error.class, ErrorClass::InvalidInput, "{error:?}");
    assert!(error.message.contains("toSequence"), "{}", error.message);
    assert!(SearchRequest::parse("needle", None, None, Some(0)).is_err());
    assert!(SearchRequest::parse("needle", None, None, Some(1)).is_ok());
}

#[test]
fn a_record_query_refuses_search_narrowing_instead_of_ignoring_it() {
    let tool = Recall::new(Log::new(three_turns()));
    let ctx = context();
    for arguments in [
        json!({"fromSequence": 1, "tool": "recall"}),
        json!({"fromSequence": 1, "turn": 2}),
        json!({"sequence": 1, "tool": "fs.read"}),
        json!({"id": "event:rec-1", "turn": 1}),
    ] {
        let error = tool
            .prepare(&arguments, &ctx)
            .expect_err("a record read does not take search narrowing");
        assert_eq!(
            error.class,
            ErrorClass::InvalidInput,
            "{arguments}: {error:?}"
        );
    }
    let error = pet_tools::recall_query(&json!({"sequence": 1, "about": "retention"}))
        .expect_err("about is search-only for a record query");
    assert_eq!(error.class, ErrorClass::InvalidInput, "{error:?}");
    assert!(error.message.contains("about"), "{}", error.message);

    // Null is absent, not a narrowing argument.
    assert!(tool
        .prepare(
            &json!({"fromSequence": 1, "tool": null, "turn": null, "about": null}),
            &ctx
        )
        .is_ok());

    // Search keeps refusing record parameters.
    for arguments in [
        json!({"about": "retention", "fromSequence": 1}),
        json!({"about": "retention", "id": "event:rec-1"}),
        json!({"about": "retention", "sequence": 1}),
        json!({
            "about": "retention",
            "digest": format!("sha256:{}", "0".repeat(64))
        }),
    ] {
        let error = tool
            .prepare(&arguments, &ctx)
            .expect_err("a search does not take record selectors");
        assert_eq!(
            error.class,
            ErrorClass::InvalidInput,
            "{arguments}: {error:?}"
        );
    }
}

// ---------------------------------------------------------------------------
// Search cursor integrity with the output carry
// ---------------------------------------------------------------------------

#[test]
fn a_search_cursor_round_trips_the_output_carry_and_keeps_its_checks() {
    let request = SearchRequest::parse("needle", None, None, Some(9)).expect("parse");
    let cursor = SearchCursor {
        digest: request.digest(),
        from: 3,
        output_offset: 1_048_576,
        after: 2,
        turn_before: 1,
        opener_before: 1,
        output_seen: vec![true],
        scan_to: Some(40),
        output_carry: "前缀a".to_string(),
        range_capped: Some(true),
        snapshot_bound: Some(42),
    };
    let formatted = cursor.format();
    assert_eq!(SearchCursor::parse(&formatted).expect("round trip"), cursor);

    // A cursor issued before the carry and range flag existed keeps its old fields.
    let legacy = format!("srch:{}:3:0:2:1:1", request.digest());
    let parsed = SearchCursor::parse(&legacy).expect("legacy six-field cursor");
    assert_eq!(parsed.from, 3);
    assert_eq!(parsed.output_carry, "");
    assert_eq!(parsed.range_capped, None);
    let eight = format!("srch:{}:3:1048576:2:1:1:10:40", request.digest());
    let parsed = SearchCursor::parse(&eight).expect("eight-field cursor");
    assert_eq!(parsed.output_seen, vec![true, false]);
    assert_eq!(parsed.scan_to, Some(40));
    assert_eq!(parsed.output_carry, "");
    assert_eq!(parsed.range_capped, None);

    // Malformed trailing fields are rejected, not ignored.
    let invalid_utf8 = pet_kernel::base64::encode(&[0xff, 0xfe]);
    for bad in [
        format!("srch:{}:3:0:2:1:1:10:40:!!!:1", request.digest()),
        format!("srch:{}:3:0:2:1:1:10:40:{invalid_utf8}:1", request.digest()),
        format!("srch:{}:3:0:2:1:1:10:40::2", request.digest()),
        format!("srch:{}:3:0:2:1:1:10:40::0:extra", request.digest()),
    ] {
        assert!(SearchCursor::parse(&bad).is_err(), "accepted {bad}");
    }
    let mut too_long = cursor.clone();
    too_long.output_carry = "x".repeat(pet_tools::RECALL_SEARCH_QUERY_MAX_CHARS + 1);
    assert!(SearchCursor::parse(&too_long.format()).is_err());

    // The raised cursor limit carries a bounded output tail, while the query digest and the
    // per-term flag count are still checked.
    let tool = Recall::new(Log::new(three_turns()));
    let ctx = context();
    let mut wide_carry = cursor.clone();
    wide_carry.output_carry = "x".repeat(pet_tools::RECALL_SEARCH_QUERY_MAX_CHARS);
    let wide = wide_carry.format();
    assert!(
        wide.chars().count() > 512,
        "the cursor must exercise the wider limit"
    );
    assert!(tool
        .prepare(
            &json!({"about": "needle", "toSequence": 9, "cursor": wide}),
            &ctx
        )
        .is_ok());

    let mismatched = SearchRequest::parse("other", None, None, Some(9)).expect("parse");
    let mut wrong_digest = cursor.clone();
    wrong_digest.digest = mismatched.digest();
    let error = tool
        .prepare(
            &json!({"about": "needle", "toSequence": 9, "cursor": wrong_digest.format()}),
            &ctx,
        )
        .expect_err("a cursor belongs to its query");
    assert_eq!(error.class, ErrorClass::InvalidInput, "{error:?}");
    assert!(
        error.message.contains("different search"),
        "{}",
        error.message
    );

    let mut wrong_seen = cursor.clone();
    wrong_seen.output_seen = vec![true, false];
    let error = tool
        .prepare(
            &json!({"about": "needle", "toSequence": 9, "cursor": wrong_seen.format()}),
            &ctx,
        )
        .expect_err("one flag per term");
    assert_eq!(error.class, ErrorClass::InvalidInput, "{error:?}");
    assert!(
        error.message.contains("one flag per term"),
        "{}",
        error.message
    );
}

struct MutableBoundSource {
    inner: Arc<Log>,
    bound: std::sync::Mutex<Option<u64>>,
}

impl RecallSource for MutableBoundSource {
    fn snapshot_upper_bound(&self, _scope: &RecallScope) -> Result<Option<u64>, RecallFault> {
        Ok(*self.bound.lock().expect("bound"))
    }

    fn recall(
        &self,
        scope: &RecallScope,
        query: &RecallQuery,
    ) -> Result<RecallAnswer, RecallFault> {
        self.inner.recall(scope, query)
    }
}

/// A legacy `range_capped: None` search cursor must not recompute whether the caller's
/// `toSequence` capped the range by comparing it with the *current* request's grown bound.
#[tokio::test]
async fn a_legacy_search_cursor_without_range_flag_does_not_guess_from_grown_bound() {
    let records: Vec<RecallRecord> = (1..=10)
        .map(|n| record_with_text(n, "model_message", "needle note", &format!("needle {n}")))
        .collect();
    let request = SearchRequest::parse("needle", None, None, Some(5)).expect("parse");
    let digest = request.digest();

    // Case 1: cursor scan_to == toSequence == 5, while the later request's bound grew to 10.
    // Whether 5 was a requested range or the first snapshot is unrecorded; do not label it range.
    let source = Arc::new(MutableBoundSource {
        inner: Log::with_bound(records.clone(), Some(5)),
        bound: std::sync::Mutex::new(Some(5)),
    });
    let ambiguous = format!("srch:{digest}:6:0:4:1:1:0:5");
    let parsed = SearchCursor::parse(&ambiguous).expect("legacy 8-field cursor parses");
    assert_eq!(parsed.range_capped, None);
    *source.bound.lock().expect("bound") = Some(10);

    let tool = Recall::new(source.clone());
    let ctx = context();
    let first = call(
        &tool,
        &ctx,
        json!({"about": "needle", "toSequence": 5, "cursor": ambiguous}),
    )
    .await;
    assert_eq!(first.outcome, Outcome::Succeeded, "{}", first.summary);
    let body = String::from_utf8(first.output.clone().expect("body")).expect("utf8");
    assert!(
        !first.summary.contains("requested range") && !body.contains("requested range"),
        "ambiguous legacy cursor origin must not be relabelled as requested range: {}\n{body}",
        first.summary
    );

    // Case 2: cursor scan_to=4 is strictly below toSequence=5, so the cursor itself proves
    // the original snapshot bound stopped the scan, whatever the current bound is.
    let capped_by_snapshot = format!("srch:{digest}:6:0:4:1:1:0:4");
    let second = call(
        &tool,
        &ctx,
        json!({"about": "needle", "toSequence": 5, "cursor": capped_by_snapshot}),
    )
    .await;
    assert_eq!(second.outcome, Outcome::Succeeded, "{}", second.summary);
    let body2 = String::from_utf8(second.output.clone().expect("body")).expect("utf8");
    assert!(
        !body2.contains("requested range")
            && second.details.as_ref().unwrap()["complete"] == json!(true),
        "scan_to below toSequence proves the pinned snapshot stopped the scan: {}\n{body2}",
        second.summary
    );
}

#[test]
fn a_search_cursor_with_unrecorded_range_origin_keeps_its_output_carry() {
    let request = SearchRequest::parse("abc", None, None, Some(2)).expect("parse");
    let legacy = format!("srch:{}:3:0:2:1:1:10:2", request.digest());
    let mut cursor = SearchCursor::parse(&legacy).expect("legacy 8-field cursor");
    assert_eq!(cursor.range_capped, None);
    cursor.output_carry = "尾ab界".to_string();

    let formatted = cursor.format();
    assert!(
        formatted.chars().count() <= pet_tools::RECALL_SEARCH_QUERY_MAX_CHARS * 4,
        "cursor stays bounded: {} chars",
        formatted.chars().count()
    );
    let reparsed = SearchCursor::parse(&formatted).expect("round trip parses");
    assert_eq!(
        reparsed.output_carry, "尾ab界",
        "output_carry must not be dropped when range_capped is None"
    );
    assert_eq!(reparsed.range_capped, None);

    // Legacy 6- and 8-field cursors still parse to empty carry and None range_capped.
    for text in [
        format!("srch:{}:3:0:2:1:1", request.digest()),
        legacy.clone(),
    ] {
        let parsed = SearchCursor::parse(&text).expect("legacy cursor");
        assert_eq!(parsed.output_carry, "");
        assert_eq!(parsed.range_capped, None);
    }

    // Explicit unknown flag still enforces carry encoding/length and rejects junk/extra fields.
    let prefix_with_bad_carry = format!("srch:{}:3:0:2:1:1:10:2:!!!:n", request.digest());
    assert!(SearchCursor::parse(&prefix_with_bad_carry).is_err());
    let too_long_carry = pet_kernel::base64::encode(
        &"x".repeat(pet_tools::RECALL_SEARCH_QUERY_MAX_CHARS + 1)
            .into_bytes(),
    );
    assert!(SearchCursor::parse(&format!(
        "srch:{}:3:0:2:1:1:10:2:{too_long_carry}:n",
        request.digest()
    ))
    .is_err());
}

/// A legacy 8-field search cursor (`range_capped = None`) that hits the 1 MiB output budget
/// cut must carry the cut tail into its `Blocked` continuation cursor so the next page finds
/// a word straddling the byte boundary.
#[tokio::test]
async fn a_legacy_cursor_blocked_output_carries_the_straddling_term() {
    let boundary = RECALL_SEARCH_OUTPUT_SCAN_MAX_BYTES as usize;
    let mut body = vec![b'x'; boundary - 1];
    body.extend_from_slice(b"abc");
    body.extend_from_slice(&vec![b'y'; 2_000]);
    let digest = pet_kernel::canonical::sha256_digest(&body);
    let mut outputs = HashMap::new();
    outputs.insert(digest.clone(), body.clone());
    let records = vec![
        record_with_text(1, "user_intent", "the user sent a user_message", "run it"),
        tool_output_record(2, "exec.run", &digest),
    ];
    let source = Log::with_outputs(records, outputs);
    let tool = Recall::new(source);
    let ctx = context();

    let request = SearchRequest::parse("abc", None, None, Some(2)).expect("request");
    let legacy = format!("srch:{}:2:0:1:1:1:0:2", request.digest());
    assert_eq!(
        SearchCursor::parse(&legacy)
            .expect("legacy parses")
            .range_capped,
        None
    );

    let first = call(
        &tool,
        &ctx,
        json!({"about": "abc", "toSequence": 2, "cursor": legacy}),
    )
    .await;
    assert_eq!(first.outcome, Outcome::Succeeded, "{}", first.summary);
    assert!(hit_sequences(&first).is_empty(), "{}", first.summary);
    let cut_cursor = next_cursor(&first).expect("budget cut issues a continuation");
    let parsed_cut = SearchCursor::parse(&cut_cursor).expect("cut cursor parses");
    assert_eq!(parsed_cut.range_capped, None);
    assert_eq!(
        parsed_cut.output_offset,
        RECALL_SEARCH_OUTPUT_SCAN_MAX_BYTES
    );
    assert!(
        !parsed_cut.output_carry.is_empty(),
        "the cut cursor must carry the tail it read: {cut_cursor}"
    );

    let second = call(
        &tool,
        &ctx,
        json!({"about": "abc", "toSequence": 2, "cursor": cut_cursor}),
    )
    .await;
    assert_eq!(second.outcome, Outcome::Succeeded, "{}", second.summary);
    assert_eq!(
        hit_sequences(&second),
        [2],
        "the straddling word must be found after resuming the legacy-origin cut: {}",
        second.summary
    );
}

struct ShortInheritanceSource {
    records: Vec<RecallRecord>,
    declared: Vec<bool>,
    override_batch: bool,
}

impl RecallSource for ShortInheritanceSource {
    fn recall(
        &self,
        _scope: &RecallScope,
        _query: &RecallQuery,
    ) -> Result<RecallAnswer, RecallFault> {
        Ok(RecallAnswer::Records {
            records: self.records.clone(),
            next: None,
            total: None,
        })
    }

    fn inherits_many(
        &self,
        scope: &RecallScope,
        records: &[RecallRecord],
    ) -> Result<Vec<bool>, RecallFault> {
        if self.override_batch {
            Ok(self.declared.clone())
        } else {
            Ok(records
                .iter()
                .map(|record| {
                    record.session_id == scope.session_id && record.branch_id == scope.branch_id
                })
                .collect())
        }
    }
}

/// `answer_in` must enforce `inherits_many` length equality: a short vector cannot make
/// `zip` skip tail records that are outside the caller's scope.
#[tokio::test]
async fn short_inherits_many_answer_fails_closed_instead_of_skipping_tail_records() {
    let mut foreign_one = record(9, "model_message", "foreign answer");
    foreign_one.branch_id = "branch:foreign".to_string();
    let mut foreign_two = record(10, "model_message", "second foreign answer");
    foreign_two.branch_id = "branch:foreign".to_string();

    // Two records returned, source's inherits_many answers only one `true`: tail must not pass.
    let short_two = Recall::new(Arc::new(ShortInheritanceSource {
        records: vec![foreign_one.clone(), foreign_two.clone()],
        declared: vec![true],
        override_batch: true,
    }));
    let one_rejected = call(&short_two, &context(), json!({"fromSequence": 1})).await;
    assert_eq!(
        one_rejected.outcome,
        Outcome::NotStarted,
        "short inherits_many must be refused: {}",
        one_rejected.summary
    );
    assert_eq!(one_rejected.error_class, Some(ErrorClass::ExternalError));
    assert!(
        one_rejected.details.is_none(),
        "refused page must not leak records"
    );

    // One foreign record returned, empty inherits_many answer: zip produced no pairs at all.
    let empty_batch = Recall::new(Arc::new(ShortInheritanceSource {
        records: vec![foreign_one],
        declared: Vec::new(),
        override_batch: true,
    }));
    let none_rejected = call(&empty_batch, &context(), json!({"fromSequence": 1})).await;
    assert_eq!(
        none_rejected.outcome,
        Outcome::NotStarted,
        "empty inherits_many for non-empty records must be refused: {}",
        none_rejected.summary
    );
    assert_eq!(none_rejected.error_class, Some(ErrorClass::ExternalError));

    // Default `inherits_many` (via default batch length == 1) still refuses foreign branch rows.
    struct DefaultBatchSource(Vec<RecallRecord>);
    impl RecallSource for DefaultBatchSource {
        fn recall(
            &self,
            _scope: &RecallScope,
            _query: &RecallQuery,
        ) -> Result<RecallAnswer, RecallFault> {
            Ok(RecallAnswer::Records {
                records: self.0.clone(),
                next: None,
                total: None,
            })
        }
        fn inherits(
            &self,
            scope: &RecallScope,
            record: &RecallRecord,
        ) -> Result<bool, RecallFault> {
            Ok(record.session_id == scope.session_id && record.branch_id == scope.branch_id)
        }
    }
    let default_batch = Recall::new(Arc::new(DefaultBatchSource(vec![foreign_two])));
    let default_refused = call(&default_batch, &context(), json!({"fromSequence": 1})).await;
    assert_eq!(default_refused.outcome, Outcome::NotStarted);
    assert_eq!(default_refused.error_class, Some(ErrorClass::ExternalError));
}
