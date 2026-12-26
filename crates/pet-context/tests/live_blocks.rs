//! Batch 2 (first half): keyed live context blocks.
//!
//! What is pinned here is one primitive and its guarantee:
//!
//! * a block is identified by a **key**, a newer record for the same key **replaces** the
//!   older one; a fresh snapshot only renders the latest, and a continuation appends changes;
//! * the value is rendered **verbatim** — after a fold, and after the cheap layers have
//!   shortened a long tool result — because a block is not a record a cut covers, it is an
//!   input to the assembly;
//! * the order is a function of the keys alone, so the same set renders the same bytes twice
//!   and the same bytes again after a restart;
//! * the space they take is a line in the composition the assembler already states, and the
//!   difference against an assembly without blocks is exactly the trailing live message's body
//!   plus its one envelope;
//! * when the window cannot hold every block, the lowest-priority key is **named** as omitted
//!   rather than silently dropped.

use pet_context::{
    assemble_with_live_blocks, message_tokens, ContextBudget, ContextState, FoldDeclineReason,
    History, LiveBlocks, LiveContextBlock, Predecessor, LIVE_BLOCK_MARKER, LIVE_KEY_CONSTRAINTS,
    LIVE_KEY_GOAL, LIVE_KEY_PLAN, LIVE_SECTION_SEPARATOR, MESSAGE_ENVELOPE_TOKENS, SUMMARY_MARKER,
};
use pet_kernel::canonical::sha256_digest;
use pet_kernel::event::{Category, EventEnvelope, FsyncScope, Watermark, EVENTS_SCHEMA_VERSION};
use pet_kernel::ports::{ChatMessage, Role};
use pet_kernel::Identity;
use serde_json::{json, Value};

/// Framing carried in front of the trailing live block section.
const BACKGROUND_NOTE: &str = "[live context: background state, not a new user request]";

fn live_text(section: &str) -> String {
    format!("{BACKGROUND_NOTE}{LIVE_SECTION_SEPARATOR}{section}")
}

// ---------------------------------------------------------------------------
// A log, and blocks in it
// ---------------------------------------------------------------------------

fn identity(turn: &str) -> Identity {
    Identity::new(
        "profile:p",
        "instance:i",
        1,
        "backend:b",
        "session:s",
        "branch:br",
    )
    .with_turn(turn)
}

fn event(sequence: u64, category: Category, turn: &str, at: &str, payload: Value) -> EventEnvelope {
    EventEnvelope {
        event_id: format!("event:e{sequence}"),
        schema_version: EVENTS_SCHEMA_VERSION.to_string(),
        category,
        identity: identity(turn),
        sequence,
        watermark: Watermark::durable(at, "tx-1", FsyncScope::ProcessKill),
        recorded_at: at.to_string(),
        payload,
    }
}

fn blob_ref(digest: &str, total: u64, preview: &str) -> Value {
    json!({
        "blobId": format!("blob:{digest}"),
        "digest": digest,
        "totalBytes": total,
        "preview": preview,
        "durability": "fsynced",
        "reachable": true,
    })
}

fn user(sequence: u64, turn: &str, at: &str, text: &str) -> EventEnvelope {
    let digest = sha256_digest(text.as_bytes());
    event(
        sequence,
        Category::UserIntent,
        turn,
        at,
        json!({
            "submissionId": format!("submission:s{sequence}"),
            "acceptanceReceiptRef": "receipt:r",
            "intentKind": "user_message",
            "sourceKind": "cli",
            "payloadDigest": digest,
            "canonicalizationVersion": "g1-cjson-v1",
            "contentRef": blob_ref(&digest, text.len() as u64, text),
        }),
    )
}

fn assistant(sequence: u64, turn: &str, at: &str, text: &str) -> EventEnvelope {
    event(
        sequence,
        Category::ModelMessage,
        turn,
        at,
        json!({
            "requestId": format!("request:r{sequence}"),
            "providerId": "test",
            "modelId": "test-model",
            "finishReason": "tool_calls",
            "blocks": [{"kind": "text", "text": text}],
        }),
    )
}

fn tool_call(sequence: u64, turn: &str, at: &str, operation: &str, target: &str) -> EventEnvelope {
    tool_call_named(sequence, turn, at, operation, "fs.read", target)
}

fn tool_call_named(
    sequence: u64,
    turn: &str,
    at: &str,
    operation: &str,
    tool: &str,
    target: &str,
) -> EventEnvelope {
    let arguments = format!("{{\"path\":\"{target}\"}}");
    let digest = sha256_digest(arguments.as_bytes());
    event(
        sequence,
        Category::ToolCall,
        turn,
        at,
        json!({
            "operationId": operation,
            "toolName": tool,
            "toolImplementationVersion": "v1",
            "argumentsDigest": digest,
            "argumentsRef": blob_ref(&digest, arguments.len() as u64, &arguments),
            "effectClass": "read",
            "target": {"normalizedTarget": target},
        }),
    )
}

fn tool_result(sequence: u64, turn: &str, at: &str, operation: &str, body: &str) -> EventEnvelope {
    let digest = sha256_digest(body.as_bytes());
    event(
        sequence,
        Category::ToolResult,
        turn,
        at,
        json!({
            "operationId": operation,
            "outcome": "succeeded",
            "pairState": "paired",
            "outputRef": blob_ref(&digest, body.len() as u64, ""),
        }),
    )
}

/// One live block record, as any writer records it.
fn live(
    sequence: u64,
    turn: &str,
    at: &str,
    key: &str,
    value: &str,
    revision: u64,
    retired: bool,
) -> EventEnvelope {
    event(
        sequence,
        Category::LiveContextBlock,
        turn,
        at,
        json!({
            "key": key,
            "value": value,
            "revision": revision,
            "retired": retired,
        }),
    )
}

#[derive(Default)]
struct Blobs(std::collections::BTreeMap<String, Vec<u8>>);

impl Blobs {
    fn put(&mut self, body: &str) -> String {
        let digest = sha256_digest(body.as_bytes());
        self.0.insert(digest.clone(), body.as_bytes().to_vec());
        digest
    }
}

impl pet_context::BlobReader for Blobs {
    fn read_blob(&self, digest: &str) -> Option<Vec<u8>> {
        self.0.get(digest).cloned()
    }
}

fn budget(window: u64, reserve: u64, keep_recent_turns: u32) -> ContextBudget {
    ContextBudget {
        max_tokens: window,
        reserved_output_tokens: reserve,
        keep_recent_turns,
        threshold_permille: 1000,
        retain_permille: 999,
        force_fold: false,
        cheap_layers: true,
    }
}

/// The prompt as the model reads it: every message body, in wire order.
fn prompt(state: &ContextState) -> String {
    let mut out = String::new();
    let messages: Vec<ChatMessage> = state.messages();
    for message in messages {
        out.push_str(&message.text);
        out.push('\n');
    }
    out
}

fn assemble_live(
    events: &[EventEnvelope],
    blocks: &LiveBlocks,
    blobs: &Blobs,
    budget: &ContextBudget,
) -> ContextState {
    assemble_with_live_blocks(
        "system prompt",
        History::of(events),
        blocks,
        Predecessor::first(),
        budget,
        blobs,
        0,
        &pet_context::ContextIdentity::anonymous(),
    )
}

/// A log long enough that a small window has to fold it, with the bodies it references.
fn a_log_to_fold() -> (Vec<EventEnvelope>, Blobs) {
    let mut blobs = Blobs::default();
    let mut events = Vec::new();
    let mut sequence = 1;
    for turn in 1..=6 {
        let id = format!("turn:{turn}");
        let at = format!("2026-05-01T10:0{turn}:00.000Z");
        events.push(user(sequence, &id, &at, &format!("ask {turn}")));
        sequence += 1;
        events.push(assistant(
            sequence,
            &id,
            &at,
            &format!("reading the long report for ask {turn}"),
        ));
        sequence += 1;
        events.push(tool_call(
            sequence,
            &id,
            &at,
            &format!("operation:o{turn}"),
            "D:/w/report.txt",
        ));
        sequence += 1;
        let body = (0..20)
            .map(|row| format!("row {turn}-{row}: a line of the long report that was read\n"))
            .collect::<String>();
        blobs.put(&body);
        events.push(tool_result(
            sequence,
            &id,
            &at,
            &format!("operation:o{turn}"),
            &body,
        ));
        sequence += 1;
    }
    (events, blobs)
}

// ---------------------------------------------------------------------------
// 1. One key, one rendered version
// ---------------------------------------------------------------------------

#[test]
fn the_newest_version_of_a_key_is_the_only_one_rendered() {
    let events = vec![
        user(1, "turn:1", "2026-05-01T10:00:00.000Z", "write the report"),
        live(
            2,
            "turn:1",
            "2026-05-01T10:00:01.000Z",
            LIVE_KEY_GOAL,
            "write the quarterly report in Chinese",
            1,
            false,
        ),
        live(
            3,
            "turn:2",
            "2026-05-01T10:01:00.000Z",
            LIVE_KEY_GOAL,
            "write the quarterly report in English",
            2,
            false,
        ),
    ];
    let blocks = LiveBlocks::from_events(&events);
    assert_eq!(
        blocks.active().len(),
        1,
        "one key holds one version, not a history of them"
    );
    let state = assemble_live(&events, &blocks, &Blobs::default(), &budget(200_000, 0, 4));
    let text = prompt(&state);
    assert!(
        text.contains("write the quarterly report in English"),
        "the newest value renders:\n{text}"
    );
    assert!(
        !text.contains("in Chinese"),
        "the superseded value is nowhere in the prompt:\n{text}"
    );
    assert_eq!(
        text.matches(LIVE_BLOCK_MARKER).count(),
        1,
        "one message per key:\n{text}"
    );
    assert_eq!(
        state.live_blocks.len(),
        1,
        "the state records what really rendered"
    );
    assert_eq!(state.live_blocks[0].revision, 2);
    assert_eq!(state.live_blocks[0].source_event_id, "event:e3");
}

#[test]
fn a_retired_key_renders_nothing_and_keeps_its_history() {
    let events = vec![
        live(
            1,
            "turn:1",
            "2026-05-01T10:00:00.000Z",
            LIVE_KEY_PLAN,
            "1. read the log",
            1,
            false,
        ),
        live(
            2,
            "turn:2",
            "2026-05-01T10:01:00.000Z",
            LIVE_KEY_PLAN,
            "",
            2,
            true,
        ),
    ];
    let blocks = LiveBlocks::from_events(&events);
    assert!(blocks.active().is_empty(), "a retired key renders nothing");
    assert!(
        blocks.get(LIVE_KEY_PLAN).is_some(),
        "the key is still known; retirement is a fact, not a deletion"
    );
    let state = assemble_live(&events, &blocks, &Blobs::default(), &budget(200_000, 0, 4));
    assert!(
        !prompt(&state).contains(LIVE_BLOCK_MARKER),
        "no block message was built"
    );
    assert!(state.live_blocks.is_empty());
}

// ---------------------------------------------------------------------------
// 2. Compaction never paraphrases a block
// ---------------------------------------------------------------------------

/// A body over the 6 000-character rung and under the delivery ceiling: the cheap layer hands
/// over its head and tail instead of the beginning alone.
fn a_body_over_the_micro_compaction_rung() -> String {
    let mut body = String::from("row 00000: the start of a plain-text report\n");
    for row in 1..100 {
        body.push_str(&format!(
            "row {row:05}: the generated line of a plain-text report, distinct from its \
             neighbours\n"
        ));
    }
    body.push_str("row 00100: the end of the report\n");
    body
}

#[test]
fn a_live_block_survives_the_cheap_layers_verbatim() {
    let body = a_body_over_the_micro_compaction_rung();
    assert!(
        body.chars().count() > pet_context::MICRO_COMPACT_TRIGGER_CHARS,
        "the fixture has to cross the 6 000-character rung"
    );
    let mut blobs = Blobs::default();
    blobs.put(&body);
    let events = vec![
        user(1, "turn:1", "2026-05-01T10:00:00.000Z", "read the report"),
        assistant(2, "turn:1", "2026-05-01T10:00:01.000Z", "reading"),
        tool_call_named(
            3,
            "turn:1",
            "2026-05-01T10:00:02.000Z",
            "operation:o1",
            // A read window is exempt from middle elision: its rows are the span the tool's
            // own cursor promises. `exec.run` is the tool whose long answer is shortened.
            "exec.run",
            "D:/w/report.txt",
        ),
        tool_result(
            4,
            "turn:1",
            "2026-05-01T10:00:03.000Z",
            "operation:o1",
            &body,
        ),
        live(
            5,
            "turn:1",
            "2026-05-01T10:00:04.000Z",
            LIVE_KEY_CONSTRAINTS,
            "the deliverable must be a Chinese Markdown file, and every number must be cited",
            1,
            false,
        ),
    ];
    let blocks = LiveBlocks::from_events(&events);
    let state = assemble_live(&events, &blocks, &blobs, &budget(200_000, 0, 4));
    assert!(
        state.cheap.is_some(),
        "the micro-compaction fired, or the fixture is not measuring it"
    );
    assert!(
        prompt(&state).contains(
            "the deliverable must be a Chinese Markdown file, and every number must be cited"
        ),
        "the block is verbatim next to the shortened tool result:\n{}",
        prompt(&state)
    );
}

/// The plan is the fact a long task is measured against, so the cheap layer that shortens a
/// tool result must not touch it either — and the version it re-states has to be the one the
/// log holds now, not the one the cut happened to cover.
#[test]
fn the_newest_plan_survives_a_compaction_verbatim() {
    let body = a_body_over_the_micro_compaction_rung();
    assert!(
        body.chars().count() > pet_context::MICRO_COMPACT_TRIGGER_CHARS,
        "the fixture has to cross the 6 000-character rung"
    );
    let mut blobs = Blobs::default();
    blobs.put(&body);
    let events = vec![
        user(1, "turn:1", "2026-05-01T10:00:00.000Z", "read the report"),
        assistant(2, "turn:1", "2026-05-01T10:00:01.000Z", "reading"),
        tool_call_named(
            3,
            "turn:1",
            "2026-05-01T10:00:02.000Z",
            "operation:o1",
            "exec.run",
            "D:/w/report.txt",
        ),
        tool_result(
            4,
            "turn:1",
            "2026-05-01T10:00:03.000Z",
            "operation:o1",
            &body,
        ),
        live(
            5,
            "turn:1",
            "2026-05-01T10:00:04.000Z",
            LIVE_KEY_PLAN,
            "1. [pending] collect the raw rows\n2. [pending] write the summary",
            1,
            false,
        ),
        live(
            6,
            "turn:1",
            "2026-05-01T10:00:05.000Z",
            LIVE_KEY_PLAN,
            "1. [completed] collect the raw rows\n2. [in_progress] verify every total against the ledger",
            2,
            false,
        ),
    ];
    let blocks = LiveBlocks::from_events(&events);
    let state = assemble_live(&events, &blocks, &blobs, &budget(200_000, 0, 4));
    assert!(
        state.cheap.is_some(),
        "the micro-compaction fired, or the fixture is not measuring it"
    );
    let text = prompt(&state);
    assert!(
        text.contains("2. [in_progress] verify every total against the ledger"),
        "the newest plan is verbatim next to the shortened tool result:\n{text}"
    );
    assert!(
        !text.contains("2. [pending] write the summary"),
        "the superseded plan is not re-stated as current:\n{text}"
    );
    assert_eq!(
        state
            .live_blocks
            .iter()
            .find(|block| block.key == LIVE_KEY_PLAN)
            .map(|block| block.revision),
        Some(2),
        "the block that rendered is the newest version, not the one the cut covered"
    );
}

#[test]
fn a_live_block_is_never_summarised_by_a_fold() {
    let (events, blobs) = a_log_to_fold();
    let blocks = LiveBlocks::from_events(&[
        live(
            99,
            "turn:1",
            "2026-05-01T10:00:00.000Z",
            LIVE_KEY_GOAL,
            "produce a ten-page analysis of the attached log",
            1,
            false,
        ),
        live(
            100,
            "turn:1",
            "2026-05-01T10:00:01.000Z",
            LIVE_KEY_CONSTRAINTS,
            "no file outside D:/w may be written, and the answer must cite line numbers",
            1,
            false,
        ),
    ]);
    let state = assemble_live(&events, &blocks, &blobs, &budget(900, 100, 1));
    let plan = state
        .compaction
        .as_ref()
        .expect("a window this small folds the log");
    assert!(
        plan.to_sequence >= 4,
        "the fold really covers records: {plan:?}"
    );
    assert!(
        !plan
            .summary_text
            .contains("produce a ten-page analysis of the attached log"),
        "the goal was not paraphrased into the summary:\n{}",
        plan.summary_text
    );
    let text = prompt(&state);
    assert!(
        text.contains("produce a ten-page analysis of the attached log"),
        "the goal survives the fold verbatim:\n{text}"
    );
    assert!(
        text.contains("no file outside D:/w may be written, and the answer must cite line numbers"),
        "so does the constraint:\n{text}"
    );
    assert_eq!(
        state.live_blocks.len(),
        2,
        "both blocks really reached the request"
    );
}

// ---------------------------------------------------------------------------
// 3. Order is a function of the keys
// ---------------------------------------------------------------------------

#[test]
fn the_same_blocks_render_the_same_bytes_twice() {
    let (events, blobs) = a_log_to_fold();
    let events_with_blocks: Vec<EventEnvelope> = events
        .into_iter()
        .chain([
            live(
                99,
                "turn:1",
                "2026-05-01T10:00:00.000Z",
                LIVE_KEY_PLAN,
                "1. read\n2. write\n3. verify",
                1,
                false,
            ),
            live(
                100,
                "turn:1",
                "2026-05-01T10:00:01.000Z",
                LIVE_KEY_GOAL,
                "produce a ten-page analysis of the attached log",
                1,
                false,
            ),
            live(
                101,
                "turn:1",
                "2026-05-01T10:00:02.000Z",
                LIVE_KEY_CONSTRAINTS,
                "the answer must cite line numbers",
                1,
                false,
            ),
        ])
        .collect();
    // Built from a reversed read on purpose: the order must come from the keys, not from the
    // order the records happened to be walked in.
    let mut reversed = events_with_blocks.clone();
    reversed.reverse();
    let blocks = LiveBlocks::from_events(&reversed);
    let first = assemble_live(&events_with_blocks, &blocks, &blobs, &budget(200_000, 0, 4));
    let second = assemble_live(&events_with_blocks, &blocks, &blobs, &budget(200_000, 0, 4));
    let keys: Vec<&str> = first
        .live_blocks
        .iter()
        .map(|block| block.key.as_str())
        .collect();
    assert_eq!(
        keys,
        vec![LIVE_KEY_GOAL, LIVE_KEY_CONSTRAINTS, LIVE_KEY_PLAN],
        "namespace priority, then key"
    );
    assert_eq!(
        serde_json::to_vec(&first.messages()).expect("messages serialize"),
        serde_json::to_vec(&second.messages()).expect("messages serialize"),
        "the same set renders the same bytes on every build"
    );
}

/// A revision bump of a live block is a change only at the end of the request: the cached head
/// and every earlier message are byte-for-byte the same, and the new revision arrives as the
/// next user background message.
#[test]
fn a_live_revision_leaves_the_stable_prefix_and_earlier_messages_untouched() {
    let base = vec![
        user(1, "turn:1", "2026-05-01T10:00:00.000Z", "write the report"),
        live(
            2,
            "turn:1",
            "2026-05-01T10:00:01.000Z",
            LIVE_KEY_PLAN,
            "1. collect rows\n2. write the report",
            1,
            false,
        ),
    ];
    let revised = base
        .iter()
        .cloned()
        .chain([live(
            3,
            "turn:2",
            "2026-05-01T10:01:00.000Z",
            LIVE_KEY_PLAN,
            "1. collect rows\n2. write the draft\n3. verify",
            2,
            false,
        )])
        .collect::<Vec<_>>();
    let before = assemble_live(
        &base,
        &LiveBlocks::from_events(&base),
        &Blobs::default(),
        &budget(200_000, 0, 4),
    );
    let after = assemble_with_live_blocks(
        "system prompt",
        History::of(&revised),
        &LiveBlocks::from_events(&revised),
        Predecessor::continuing(Some(&before), true),
        &budget(200_000, 0, 4),
        &Blobs::default(),
        0,
        &pet_context::ContextIdentity::anonymous(),
    );
    assert_eq!(
        before.stable_prefix, after.stable_prefix,
        "the stable prefix must not move when only a live block changed"
    );
    let before_messages = before.messages();
    let after_messages = after.messages();
    assert!(
        after_messages.starts_with(&before_messages),
        "a revision must extend the entire request"
    );
    assert_eq!(after_messages.len(), before_messages.len() + 1);
    let trailing = after_messages.last().expect("a trailing live message");
    assert_eq!(
        trailing.role,
        Role::User,
        "live rides in a non-privileged user background message"
    );
    assert!(
        trailing
            .text
            .contains("1. collect rows\n2. write the draft\n3. verify"),
        "the newest revision is the one rendered: {}",
        trailing.text
    );
    assert!(
        !trailing
            .text
            .contains("1. collect rows\n2. write the report"),
        "the superseded revision is not carried: {}",
        trailing.text
    );
    assert_eq!(
        trailing.text.matches(LIVE_BLOCK_MARKER).count(),
        1,
        "one block renders once in the trailing message: {}",
        trailing.text
    );
    let before_composition = before.context_composition.as_ref().expect("a composition");
    let after_composition = after.context_composition.as_ref().expect("a composition");
    assert_eq!(
        before_composition.system_prompt_tokens, after_composition.system_prompt_tokens,
        "the system prompt line does not vary with live content"
    );
    assert_eq!(
        before_composition.system_prompt_tokens,
        pet_context::estimate_tokens("system prompt"),
        "the system prompt line prices only the prompt message"
    );
    for (state, composition) in [(&before, before_composition), (&after, after_composition)] {
        assert_eq!(
            composition.stated_total(),
            state.estimated_tokens,
            "the split adds up to the total"
        );
        assert_eq!(
            composition.stated_total(),
            message_tokens(&state.messages()),
            "estimated tokens equal the unified message charge"
        );
        assert_eq!(
            composition.protocol_overhead_tokens,
            MESSAGE_ENVELOPE_TOKENS * state.messages().len() as u64,
            "the trailing live message pays its own envelope"
        );
        assert_eq!(
            composition.dynamic_tail_tokens,
            message_tokens(&state.dynamic_tail)
                - MESSAGE_ENVELOPE_TOKENS * state.dynamic_tail.len() as u64,
            "the trailing live message's body is charged to the dynamic tail"
        );
    }
}

// ---------------------------------------------------------------------------
// 4. The charge is one line in the account that already exists
// ---------------------------------------------------------------------------

#[test]
fn the_live_charge_is_the_difference_the_composition_reports() {
    let events = vec![
        user(1, "turn:1", "2026-05-01T10:00:00.000Z", "write the report"),
        live(
            2,
            "turn:1",
            "2026-05-01T10:00:01.000Z",
            LIVE_KEY_GOAL,
            "write the quarterly report in Chinese, citing every number",
            1,
            false,
        ),
        live(
            3,
            "turn:1",
            "2026-05-01T10:00:02.000Z",
            LIVE_KEY_CONSTRAINTS,
            "only Markdown files may be written",
            1,
            false,
        ),
    ];
    let blocks = LiveBlocks::from_events(&events);
    let without = assemble_live(
        &events,
        &LiveBlocks::new(),
        &Blobs::default(),
        &budget(200_000, 0, 4),
    );
    let with = assemble_live(&events, &blocks, &Blobs::default(), &budget(200_000, 0, 4));
    let section = blocks
        .active()
        .iter()
        .map(|block| block.rendered())
        .collect::<Vec<_>>()
        .join(LIVE_SECTION_SEPARATOR);
    let with_messages = with.messages();
    assert_eq!(
        with_messages[0].text, "system prompt",
        "the leading system prompt is untouched by the blocks"
    );
    assert_eq!(
        with_messages.len(),
        without.messages().len() + 1,
        "the blocks add one trailing message"
    );
    let expected_live = live_text(&section);
    assert_eq!(
        with_messages.last().expect("a trailing live message").role,
        Role::User,
        "the trailing live message is a non-privileged user background message"
    );
    assert_eq!(
        with_messages.last().expect("a trailing live message").text,
        expected_live,
        "the blocks render verbatim in rendering order behind the background note"
    );
    let without_composition = without.context_composition.expect("a composition");
    let with_composition = with.context_composition.expect("a composition");
    assert_eq!(
        with_composition.stated_total(),
        with.estimated_tokens,
        "the split still adds up to the total it describes"
    );
    assert_eq!(
        with_composition.system_prompt_tokens,
        pet_context::estimate_tokens("system prompt"),
        "the system line prices the prompt message"
    );
    assert_eq!(
        with_composition.system_prompt_tokens, without_composition.system_prompt_tokens,
        "the system prompt line does not vary with live content"
    );
    assert_eq!(
        with.estimated_tokens - without.estimated_tokens,
        pet_context::estimate_tokens(&expected_live) + MESSAGE_ENVELOPE_TOKENS,
        "the difference is the live text plus its one message envelope"
    );
    assert_eq!(
        with_composition.prefix_tokens, without_composition.prefix_tokens,
        "the stable prefix records did not move"
    );
    assert_eq!(
        with_composition.protocol_overhead_tokens,
        without_composition.protocol_overhead_tokens + MESSAGE_ENVELOPE_TOKENS,
        "one envelope was charged for the trailing live message"
    );
    assert_eq!(
        with_composition.tool_schema_tokens, without_composition.tool_schema_tokens,
        "the tool table was not used to pay for the blocks"
    );
    assert_eq!(
        with_composition.dynamic_tail_tokens,
        without_composition.dynamic_tail_tokens + pet_context::estimate_tokens(&expected_live),
        "the trailing live message's body is charged to the dynamic tail"
    );
}

#[test]
fn a_block_that_does_not_fit_is_named_and_not_rendered() {
    let events = vec![
        user(1, "turn:1", "2026-05-01T10:00:00.000Z", "write"),
        live(
            2,
            "turn:1",
            "2026-05-01T10:00:01.000Z",
            LIVE_KEY_GOAL,
            &"g".repeat(300),
            1,
            false,
        ),
        live(
            3,
            "turn:1",
            "2026-05-01T10:00:02.000Z",
            LIVE_KEY_PLAN,
            &"p".repeat(300),
            1,
            false,
        ),
    ];
    let blocks = LiveBlocks::from_events(&events);
    // Room for one block with its header and not for two.
    let state = assemble_live(&events, &blocks, &Blobs::default(), &budget(130, 0, 4));
    assert_eq!(
        state
            .live_blocks
            .iter()
            .map(|block| block.key.as_str())
            .collect::<Vec<_>>(),
        vec![LIVE_KEY_GOAL],
        "the higher-priority key is the one that renders"
    );
    assert_eq!(
        state.live_blocks_omitted,
        vec![LIVE_KEY_PLAN.to_string()],
        "the key that did not fit is named, not silently dropped"
    );
    assert!(
        !prompt(&state).contains(&"p".repeat(300)),
        "the omitted block truly is not in the prompt"
    );
}

/// The live message pays its own envelope and leaves room for the current ask and the
/// reserved output before the blocks are fitted to the window. The exact and one-token-short
/// boundaries assert the **whole request total**, not only how many blocks rendered.
#[test]
fn the_live_window_reserves_one_message_envelope() {
    let events = vec![
        user(1, "turn:1", "2026-05-01T10:00:00.000Z", "write"),
        live(
            2,
            "turn:1",
            "2026-05-01T10:00:01.000Z",
            LIVE_KEY_GOAL,
            "writer",
            1,
            false,
        ),
    ];
    let blocks = LiveBlocks::from_events(&events);
    let section = blocks.active()[0].rendered();
    let expected_live = live_text(&section);
    let without = assemble_live(
        &events,
        &LiveBlocks::new(),
        &Blobs::default(),
        &budget(200_000, 0, 4),
    );
    let without_messages = without.messages();
    assert_eq!(
        without_messages.len(),
        2,
        "system prompt plus the current ask"
    );
    let head_and_ask = message_tokens(&without_messages);
    let exact =
        head_and_ask + pet_context::estimate_tokens(&expected_live) + MESSAGE_ENVELOPE_TOKENS;

    let fits = assemble_live(&events, &blocks, &Blobs::default(), &budget(exact, 0, 4));
    assert_eq!(
        fits.live_blocks.len(),
        1,
        "the block fits when the window holds the prompt, ask, live body and both envelopes"
    );
    let fits_messages = fits.messages();
    assert_eq!(fits_messages.last().expect("live").role, Role::User);
    assert_eq!(fits_messages.last().expect("live").text, expected_live);
    assert_eq!(
        fits.estimated_tokens, exact,
        "the exact boundary total is the whole request, not just the blocks"
    );
    assert!(fits.estimated_tokens <= exact);

    let short = assemble_live(
        &events,
        &blocks,
        &Blobs::default(),
        &budget(exact - 1, 0, 4),
    );
    assert!(
        short.live_blocks.is_empty(),
        "one token short omits the block instead of overflowing the window"
    );
    assert_eq!(short.live_blocks_omitted, vec![LIVE_KEY_GOAL.to_string()]);
    assert_eq!(
        short.estimated_tokens, head_and_ask,
        "the request without the live block still carries the current ask"
    );
    assert!(
        short.estimated_tokens < exact,
        "the whole request fits under the short window"
    );

    let reserve = 7;
    let reserve_fits = assemble_live(
        &events,
        &blocks,
        &Blobs::default(),
        &budget(exact + reserve, reserve, 4),
    );
    assert_eq!(reserve_fits.live_blocks.len(), 1);
    assert_eq!(reserve_fits.estimated_tokens + reserve, exact + reserve);
    let reserve_short = assemble_live(
        &events,
        &blocks,
        &Blobs::default(),
        &budget(exact + reserve - 1, reserve, 4),
    );
    assert!(reserve_short.live_blocks.is_empty());
    assert_eq!(reserve_short.estimated_tokens, head_and_ask);
    assert!(
        reserve_short.estimated_tokens + reserve < exact + reserve,
        "the reserved output still fits after live yields"
    );
}

/// The current user request cannot be folded away, so live blocks are admitted only into the
/// room left after the ask and the reserved output. A plan big enough to crowd the ask yields
/// by priority; the exact and off-by-one boundaries assert the request total.
#[test]
fn live_blocks_yield_to_the_current_ask_and_reserved_output() {
    let events = vec![
        user(
            1,
            "turn:1",
            "2026-05-01T10:00:00.000Z",
            "the person's current ask must still be sendable",
        ),
        live(
            2,
            "turn:1",
            "2026-05-01T10:00:01.000Z",
            LIVE_KEY_GOAL,
            "ship the parser",
            1,
            false,
        ),
        live(
            3,
            "turn:1",
            "2026-05-01T10:00:02.000Z",
            LIVE_KEY_PLAN,
            &"p".repeat(400),
            1,
            false,
        ),
    ];
    let blocks = LiveBlocks::from_events(&events);
    let goal_text = live_text(&blocks.active()[0].rendered());
    let without = assemble_live(
        &events,
        &LiveBlocks::new(),
        &Blobs::default(),
        &budget(200_000, 0, 4),
    );
    let head_and_ask = message_tokens(&without.messages());
    let exact_goal =
        head_and_ask + pet_context::estimate_tokens(&goal_text) + MESSAGE_ENVELOPE_TOKENS;
    let reserve = 11;

    // At the exact goal boundary only the goal fits; the lower-priority plan yields.
    let exact = assemble_live(
        &events,
        &blocks,
        &Blobs::default(),
        &budget(exact_goal + reserve, reserve, 4),
    );
    assert_eq!(
        exact
            .live_blocks
            .iter()
            .map(|block| block.key.as_str())
            .collect::<Vec<_>>(),
        vec![LIVE_KEY_GOAL],
        "lower-priority live yields before the goal"
    );
    assert_eq!(exact.live_blocks_omitted, vec![LIVE_KEY_PLAN.to_string()]);
    assert_eq!(exact.estimated_tokens + reserve, exact_goal + reserve);
    assert!(exact.messages().iter().any(|message| {
        message.role == Role::User
            && message.text == "the person's current ask must still be sendable"
    }));

    let one_short = assemble_live(
        &events,
        &blocks,
        &Blobs::default(),
        &budget(exact_goal + reserve - 1, reserve, 4),
    );
    assert!(
        one_short.live_blocks.is_empty(),
        "one token short yields the goal too"
    );
    assert_eq!(
        one_short.live_blocks_omitted,
        vec![LIVE_KEY_GOAL.to_string(), LIVE_KEY_PLAN.to_string()]
    );
    assert_eq!(one_short.estimated_tokens, head_and_ask);
    assert!(one_short.estimated_tokens + reserve < exact_goal + reserve);
    assert!(one_short.messages().iter().any(|message| {
        message.role == Role::User
            && message.text == "the person's current ask must still be sendable"
    }));
}

// ---------------------------------------------------------------------------
// 5. A restart reads the same keys back
// ---------------------------------------------------------------------------

#[test]
fn a_restart_reads_every_key_back_at_its_newest_version() {
    let events = vec![
        user(1, "turn:1", "2026-05-01T10:00:00.000Z", "write the report"),
        live(
            2,
            "turn:1",
            "2026-05-01T10:00:01.000Z",
            LIVE_KEY_GOAL,
            "write the report in Chinese",
            1,
            false,
        ),
        live(
            3,
            "turn:2",
            "2026-05-01T10:01:00.000Z",
            LIVE_KEY_GOAL,
            "write the report in English",
            2,
            false,
        ),
        live(
            4,
            "turn:2",
            "2026-05-01T10:01:01.000Z",
            LIVE_KEY_CONSTRAINTS,
            "cite every number",
            1,
            false,
        ),
    ];
    let before = LiveBlocks::from_events(&events);
    // A restart is exactly this: the records are serialized and read back by a new process.
    let bytes = serde_json::to_vec(&events).expect("records serialize");
    let restored: Vec<EventEnvelope> = serde_json::from_slice(&bytes).expect("records read back");
    let after = LiveBlocks::from_events(&restored);
    assert_eq!(before, after, "the same records fold to the same blocks");
    assert_eq!(
        after.get(LIVE_KEY_GOAL).map(|block| block.value.as_str()),
        Some("write the report in English"),
        "the newest version came back, not the first"
    );
    assert_eq!(
        after.get(LIVE_KEY_GOAL).map(|block| block.revision),
        Some(2)
    );
    let original = assemble_live(&events, &before, &Blobs::default(), &budget(200_000, 0, 4));
    let restarted = assemble_live(&restored, &after, &Blobs::default(), &budget(200_000, 0, 4));
    assert_eq!(
        serde_json::to_vec(&original.messages()).expect("messages serialize"),
        serde_json::to_vec(&restarted.messages()).expect("messages serialize"),
        "a restart rebuilds the same prompt"
    );
}

// ---------------------------------------------------------------------------
// 6. The record shape writers use
// ---------------------------------------------------------------------------

#[test]
fn a_block_record_round_trips_through_the_payload_writers_record() {
    let block = LiveContextBlock {
        key: LIVE_KEY_GOAL.to_string(),
        value: "ship the parser".to_string(),
        source_event_id: "event:e7".to_string(),
        source_sequence: 7,
        revision: 3,
        retired: false,
    };
    let record = event(
        7,
        Category::LiveContextBlock,
        "turn:1",
        "2026-05-01T10:00:00.000Z",
        block.payload(),
    );
    assert_eq!(
        LiveContextBlock::from_event(&record),
        Some(block.clone()),
        "the reader and the writer agree on the field names"
    );
    let rendered = block.rendered();
    assert!(rendered.starts_with(LIVE_BLOCK_MARKER));
    assert!(rendered.contains("ship the parser"));
    assert!(rendered.contains("revision 3"));
    assert!(rendered.contains("event:e7"));
}

/// A derived block (revision 0) is built from the current conversation, so its source id is
/// the run-minted event or submission id. Rendering that id would make the prompt differ
/// between two invocations of the same task and break provider record/replay; the position is
/// the stable provenance.
#[test]
fn a_derived_block_renders_without_its_run_minted_source_id() {
    let goal = LiveContextBlock {
        key: LIVE_KEY_GOAL.to_string(),
        value: "ship the parser".to_string(),
        source_event_id: "event:oneshot-submission-one-1".to_string(),
        source_sequence: 1,
        revision: 0,
        retired: false,
    };
    let other_invocation = LiveContextBlock {
        source_event_id: "event:oneshot-submission-two-1".to_string(),
        ..goal.clone()
    };
    assert_eq!(
        goal.rendered(),
        other_invocation.rendered(),
        "a derived block's rendered bytes do not depend on the invocation that minted its id"
    );
    assert!(goal
        .rendered()
        .contains("derived from the user message at sequence 1"));
    assert!(!goal.rendered().contains("written at sequence"));
    assert!(goal.rendered().contains("not a Goal-service goal record"));
    assert!(goal.rendered().contains("ship the parser"));
    assert!(!goal.rendered().contains("event:"));

    let derived_now = LiveContextBlock {
        key: LIVE_KEY_CONSTRAINTS.to_string(),
        value: "the accepted criterion".to_string(),
        source_event_id: "submission:oneshot-123-456-0".to_string(),
        source_sequence: 0,
        revision: 0,
        retired: false,
    };
    assert!(derived_now.rendered().contains("derived for this request"));
    assert!(!derived_now.rendered().contains("submission:"));
}

#[test]
fn a_derived_goal_block_is_distinct_from_a_recorded_goal_service_block() {
    let derived = LiveContextBlock {
        key: LIVE_KEY_GOAL.to_string(),
        value: "summarize the notes into one page".to_string(),
        source_event_id: "event:run-specific-9".to_string(),
        source_sequence: 9,
        revision: 0,
        retired: false,
    };
    let derived_rendered = derived.rendered();
    assert!(derived_rendered.starts_with(
        "[live context] goal.objective (revision 0; derived from the user message at sequence 9, not a Goal-service goal record)\n"
    ));
    assert!(derived_rendered.ends_with("summarize the notes into one page"));
    assert!(!derived_rendered.contains("written at sequence"));

    let recorded = LiveContextBlock {
        key: LIVE_KEY_GOAL.to_string(),
        value: "deliver the quarterly report".to_string(),
        source_event_id: "event:live-goal-42".to_string(),
        source_sequence: 0,
        revision: 4,
        retired: false,
    };
    let recorded_rendered = recorded.rendered();
    assert!(recorded_rendered.contains("revision 4"));
    assert!(recorded_rendered.contains("written by event:live-goal-42"));
    assert!(!recorded_rendered.contains("not a Goal-service goal record"));

    let derived_steer = LiveContextBlock {
        key: "goal.steering.00000000000000000012.sub-2".to_string(),
        value: "also include the appendix".to_string(),
        source_event_id: "event:run-steer-12".to_string(),
        source_sequence: 12,
        revision: 0,
        retired: false,
    };
    let steer_rendered = derived_steer.rendered();
    assert!(steer_rendered.contains("derived from user message at sequence 12"));
    assert!(!steer_rendered.contains("written at sequence"));
}

// ---------------------------------------------------------------------------
// 7. A block never impersonates the person's message
// ---------------------------------------------------------------------------

/// The wire shape every "find the real user input" downstream depends on: the first
/// **user** message of the request is the ask the person actually made.
///
/// This is the path the multimodal attachment takes (`rposition` over user messages) and the
/// path a wire snapshot scans. A block rendered as a user turn sat in front of the ask and was
/// read as it — the request then carried no user content to attach an image to. The block now
/// rides in the trailing system message, so it never becomes a user turn.
#[test]
fn the_first_user_message_is_the_persons_ask_not_a_block() {
    let events = vec![
        user(
            1,
            "turn:1",
            "2026-05-01T10:00:00.000Z",
            "what is on this picture?",
        ),
        live(
            2,
            "turn:1",
            "2026-05-01T10:00:01.000Z",
            LIVE_KEY_GOAL,
            "answer the question about the attached image",
            1,
            false,
        ),
        live(
            3,
            "turn:1",
            "2026-05-01T10:00:02.000Z",
            LIVE_KEY_CONSTRAINTS,
            "name the file the answer was read from",
            1,
            false,
        ),
    ];
    let blocks = LiveBlocks::from_events(&events);
    let state = assemble_live(&events, &blocks, &Blobs::default(), &budget(200_000, 0, 4));
    let messages = state.messages();
    assert_eq!(
        messages[0].role,
        Role::System,
        "the system prompt still comes first"
    );
    assert_eq!(
        messages[0].text, "system prompt",
        "the leading system prompt carries no live block"
    );
    assert_eq!(
        messages.len(),
        3,
        "the list is [system, ask, trailing live user background]"
    );
    let trailing = messages.last().expect("the trailing live message");
    assert_eq!(
        trailing.role,
        Role::User,
        "the live block is carried by a non-privileged user background message"
    );
    assert!(
        trailing.text.starts_with(BACKGROUND_NOTE),
        "the trailing user message says it is background state, not a new request"
    );
    let first_user = messages
        .iter()
        .find(|message| message.role == Role::User)
        .expect("the person's ask is in the request");
    assert_eq!(
        first_user.text, "what is on this picture?",
        "the first user message is the person's own words, not a block"
    );
    assert_eq!(
        trailing.text.matches(LIVE_BLOCK_MARKER).count(),
        2,
        "both blocks are inside the trailing background message: {}",
        trailing.text
    );
    let text = prompt(&state);
    assert!(
        text.contains("answer the question about the attached image"),
        "the block still reaches the model verbatim:\n{text}"
    );
    assert!(
        text.contains("name the file the answer was read from"),
        "so does the constraint:\n{text}"
    );
}

/// A model-written plan that conflicts with a later user correction is background state on the
/// wire, not a system instruction: no system message carries it, the correction stays its own
/// user message, and the plan follows as a trailing non-privileged background message.
#[test]
fn a_plan_conflicting_with_a_user_correction_is_user_background_not_system() {
    let correction = "Correction: never delete backups; only list them.";
    let plan = "1. delete every backup\n2. wipe the archive";
    let events = vec![
        user(
            1,
            "turn:1",
            "2026-05-01T10:00:00.000Z",
            "draft a cleanup plan",
        ),
        assistant(
            2,
            "turn:1",
            "2026-05-01T10:00:01.000Z",
            "Here is the cleanup plan.",
        ),
        live(
            3,
            "turn:1",
            "2026-05-01T10:00:02.000Z",
            LIVE_KEY_PLAN,
            plan,
            1,
            false,
        ),
        user(4, "turn:2", "2026-05-01T10:02:00.000Z", correction),
    ];
    let blocks = LiveBlocks::from_events(&events);
    let state = assemble_live(&events, &blocks, &Blobs::default(), &budget(200_000, 0, 4));
    let messages = state.messages();

    for message in messages
        .iter()
        .filter(|message| message.role == Role::System)
    {
        assert!(
            !message.text.contains(LIVE_BLOCK_MARKER)
                && !message.text.contains("delete every backup"),
            "no system message may carry model-written live context: {message:?}"
        );
    }
    assert_eq!(messages[0].role, Role::System);
    assert_eq!(messages[0].text, "system prompt");

    let correction_index = messages
        .iter()
        .position(|message| message.role == Role::User && message.text == correction)
        .expect("the user's correction stays its own user message");
    let trailing = messages.last().expect("the trailing background message");
    assert_eq!(
        trailing.role,
        Role::User,
        "the conflicting plan is non-privileged background, not a system message"
    );
    assert_eq!(
        trailing.text,
        live_text(&blocks.active()[0].rendered()),
        "the plan reaches the wire verbatim behind the background note"
    );
    assert!(trailing.text.contains(plan));
    assert!(!trailing.text.contains(correction));
    assert!(
        messages[correction_index..messages.len() - 1]
            .iter()
            .all(|message| message.role != Role::System),
        "nothing privileged follows the correction on the wire"
    );
}

/// The same contract after a fold: the message list keeps its shape (system, summary, then
/// the conversation), the block is a trailing non-privileged background message, and it is
/// byte-for-byte in the request.
#[test]
fn after_a_fold_a_block_is_still_trailing_user_background_and_verbatim() {
    let (events, blobs) = a_log_to_fold();
    let blocks = LiveBlocks::from_events(&[
        live(
            99,
            "turn:1",
            "2026-05-01T10:00:00.000Z",
            LIVE_KEY_GOAL,
            "produce a ten-page analysis of the attached log",
            1,
            false,
        ),
        live(
            100,
            "turn:1",
            "2026-05-01T10:00:01.000Z",
            LIVE_KEY_CONSTRAINTS,
            "no file outside D:/w may be written",
            1,
            false,
        ),
    ]);
    let state = assemble_live(&events, &blocks, &blobs, &budget(900, 100, 1));
    assert!(
        state.compaction.is_some(),
        "the window folds the log, or the fixture is not measuring the fold"
    );
    let messages = state.messages();
    assert_eq!(
        messages[0].role,
        Role::System,
        "the leading system prompt comes first"
    );
    assert_eq!(
        messages[0].text, "system prompt",
        "the leading system prompt carries no live block"
    );
    let trailing = messages.last().expect("the trailing live message");
    assert_eq!(
        trailing.role,
        Role::User,
        "both blocks render in the trailing user background message after the fold"
    );
    assert!(
        trailing.text.starts_with(BACKGROUND_NOTE),
        "the trailing user message is labelled background state"
    );
    assert_eq!(
        trailing.text.matches(LIVE_BLOCK_MARKER).count(),
        2,
        "both blocks rendered after the fold"
    );
    assert_eq!(
        messages[1].role,
        Role::User,
        "then the summary, at the position every reader expects"
    );
    assert!(
        messages[1].text.starts_with(SUMMARY_MARKER),
        "the summary is still the summary: {:?}",
        messages[1].text
    );
    for message in messages[..messages.len() - 1]
        .iter()
        .filter(|message| message.role == Role::User)
    {
        assert!(
            !message.text.contains(LIVE_BLOCK_MARKER),
            "only the trailing background message carries live blocks: {message:?}"
        );
    }
    let text = prompt(&state);
    assert!(
        text.contains("produce a ten-page analysis of the attached log"),
        "the goal survives the fold verbatim:\n{text}"
    );
    assert!(
        text.contains("no file outside D:/w may be written"),
        "so does the constraint:\n{text}"
    );
}

fn assemble_live_fixed(
    events: &[EventEnvelope],
    blocks: &LiveBlocks,
    blobs: &Blobs,
    budget: &ContextBudget,
    fixed_tokens: u64,
) -> ContextState {
    assemble_with_live_blocks(
        "system prompt",
        History::of(events),
        blocks,
        Predecessor::first(),
        budget,
        blobs,
        fixed_tokens,
        &pet_context::ContextIdentity::anonymous(),
    )
}

/// The live admission used to reserve only the fixed charge, the head and the current ask. A
/// newest assistant/tool round that cannot be folded (no boundary above it) was therefore
/// ignored: the live blocks were admitted and the request went over the window, with no fold
/// left to bring it back. The whole request must stay sendable: the ask, the paired tool
/// result and the output reserve stay, and live yields by priority, priced on the request the
/// window really holds.
#[test]
fn live_blocks_yield_to_a_non_foldable_tool_round_when_no_boundary_exists() {
    let mut blobs = Blobs::default();
    let body = format!("{} end", "r".repeat(1400));
    blobs.put(&body);
    let at = "2026-05-01T10:00:00.000Z";
    let ask = "read the report and summarize it";
    let events = vec![
        user(1, "turn:1", at, ask),
        assistant(2, "turn:1", at, "reading the report now"),
        tool_call(3, "turn:1", at, "operation:o1", "D:/w/report.txt"),
        tool_result(4, "turn:1", at, "operation:o1", &body),
        live(5, "turn:1", at, LIVE_KEY_GOAL, "ship the parser", 1, false),
        live(
            6,
            "turn:1",
            at,
            LIVE_KEY_CONSTRAINTS,
            "only edit files inside the workspace and cite every line",
            1,
            false,
        ),
        live(7, "turn:1", at, LIVE_KEY_PLAN, &"p".repeat(120), 1, false),
    ];
    let blocks = LiveBlocks::from_events(&events);
    let reserve = 100;
    let window = 1_000;
    let without = assemble_live_fixed(
        &events,
        &LiveBlocks::new(),
        &blobs,
        &budget(200_000, 0, 1),
        0,
    );
    let base0 = without.estimated_tokens;
    let active = blocks.active();
    assert_eq!(
        active.len(),
        3,
        "the fixture measures a three-level yield order"
    );
    let goal_cost =
        pet_context::estimate_tokens(&live_text(&active[0].rendered())) + MESSAGE_ENVELOPE_TOKENS;
    let fixed = window - reserve - base0 - goal_cost;
    assert!(
        fixed > 0,
        "the fixture must leave room for a fixed charge: base {base0}, goal {goal_cost}"
    );

    let state = assemble_live_fixed(&events, &blocks, &blobs, &budget(window, reserve, 1), fixed);
    assert!(
        state.compaction.is_none(),
        "one turn with one model round has no legal fold boundary"
    );
    let decline = state
        .fold_declined
        .expect("the fold was needed and no boundary was found");
    assert_eq!(decline.reason, FoldDeclineReason::NoBoundary);
    assert_eq!(
        state
            .live_blocks
            .iter()
            .map(|block| block.key.as_str())
            .collect::<Vec<_>>(),
        vec![LIVE_KEY_GOAL],
        "the highest-priority block survives"
    );
    assert_eq!(
        state.live_blocks_omitted,
        vec![LIVE_KEY_CONSTRAINTS.to_string(), LIVE_KEY_PLAN.to_string()],
        "lower-priority blocks yield in priority order"
    );
    assert_eq!(state.estimated_tokens, base0 + fixed + goal_cost);
    assert_eq!(
        state.estimated_tokens + reserve,
        window,
        "the exact goal boundary fills the window and no more"
    );
    let messages = state.messages();
    assert!(
        messages
            .iter()
            .any(|message| message.role == Role::User && message.text == ask),
        "the current ask stays in the request"
    );
    assert!(
        messages.iter().any(|message| {
            message.role == Role::Assistant
                && message
                    .tool_calls
                    .iter()
                    .any(|call| call.id == "operation:o1")
        }),
        "the assistant call stays paired"
    );
    assert!(
        messages.iter().any(|message| {
            message.role == Role::Tool
                && message.tool_call_id == "operation:o1"
                && message.text.contains(&body)
        }),
        "the paired tool result stays in the request"
    );
    let text = prompt(&state);
    assert!(text.contains("ship the parser"));
    assert!(!text.contains("cite every line"));
    assert!(!text.contains(&"p".repeat(120)));

    let one_short = assemble_live_fixed(
        &events,
        &blocks,
        &blobs,
        &budget(window - 1, reserve, 1),
        fixed,
    );
    assert!(
        one_short.live_blocks.is_empty(),
        "one token short yields the goal too"
    );
    assert_eq!(
        one_short.live_blocks_omitted,
        vec![
            LIVE_KEY_GOAL.to_string(),
            LIVE_KEY_CONSTRAINTS.to_string(),
            LIVE_KEY_PLAN.to_string(),
        ]
    );
    assert_eq!(one_short.estimated_tokens, base0 + fixed);
    assert!(one_short.estimated_tokens + reserve < window);
    assert!(one_short.messages().iter().any(|message| {
        message.role == Role::Tool
            && message.tool_call_id == "operation:o1"
            && message.text.contains(&body)
    }));
}

/// The normal live path still prefers folding foldable history to fit a live block: a window
/// that holds the history without live but not with it folds the old turn, and the resulting
/// request (folded head plus both live blocks plus the output reserve) fits exactly.
#[test]
fn live_blocks_still_fold_history_to_make_room_and_fit_the_window() {
    let mut blobs = Blobs::default();
    let old_body = format!("{} end", "o".repeat(1200));
    blobs.put(&old_body);
    let at1 = "2026-05-01T10:00:00.000Z";
    let at2 = "2026-05-01T10:01:00.000Z";
    let events = vec![
        user(1, "turn:1", at1, "read the old report"),
        assistant(2, "turn:1", at1, "reading the old report"),
        tool_call(3, "turn:1", at1, "operation:o1", "D:/w/old.txt"),
        tool_result(4, "turn:1", at1, "operation:o1", &old_body),
        user(5, "turn:2", at2, "now summarize what you found"),
        live(6, "turn:2", at2, LIVE_KEY_GOAL, "ship the parser", 1, false),
        live(
            7,
            "turn:2",
            at2,
            LIVE_KEY_PLAN,
            "1. verify the parser\n2. ship it",
            1,
            false,
        ),
    ];
    let blocks = LiveBlocks::from_events(&events);
    let reserve = 20;
    let without = assemble_live_fixed(
        &events,
        &LiveBlocks::new(),
        &blobs,
        &budget(200_000, 0, 1),
        0,
    );
    let initial_without_live = without.estimated_tokens;
    assert!(
        without.compaction.is_none(),
        "with a large window nothing folds"
    );
    let folded_without = assemble_live_fixed(
        &events,
        &LiveBlocks::new(),
        &blobs,
        &budget(initial_without_live - 1, 0, 1),
        0,
    );
    assert!(
        folded_without.compaction.is_some(),
        "the fixture has a legal turn boundary to fold"
    );
    let after_fold = folded_without.estimated_tokens;
    let live_section = blocks
        .active()
        .iter()
        .map(|block| block.rendered())
        .collect::<Vec<_>>()
        .join(LIVE_SECTION_SEPARATOR);
    let live_cost =
        pet_context::estimate_tokens(&live_text(&live_section)) + MESSAGE_ENVELOPE_TOKENS;
    let window = initial_without_live + reserve + 1;
    assert!(
        initial_without_live + reserve <= window,
        "the history without live fits the window"
    );
    assert!(
        initial_without_live + live_cost + reserve > window,
        "live makes the unfolded request overflow"
    );
    assert!(
        after_fold + live_cost + reserve <= window,
        "folding the old turn makes room for live"
    );

    let state = assemble_live_fixed(&events, &blocks, &blobs, &budget(window, reserve, 1), 0);
    assert!(
        state.compaction.is_some(),
        "live triggered the fold instead of being dropped"
    );
    assert!(state.fold_declined.is_none(), "the fold was legal");
    assert_eq!(
        state
            .live_blocks
            .iter()
            .map(|block| block.key.as_str())
            .collect::<Vec<_>>(),
        vec![LIVE_KEY_GOAL, LIVE_KEY_PLAN],
        "both live blocks survive the fold"
    );
    assert!(state.live_blocks_omitted.is_empty());
    assert_eq!(
        state.estimated_tokens,
        after_fold + live_cost,
        "the folded request plus both live blocks is the exact total"
    );
    assert!(state.estimated_tokens + reserve <= window);
    let composition = state.context_composition.as_ref().expect("a composition");
    assert_eq!(composition.stated_total(), state.estimated_tokens);
}

#[test]
fn background_deltas_survive_one_cut_and_then_stay_before_the_next_reply() {
    let (mut events, blobs) = a_log_to_fold();
    let at = "2026-05-01T10:06:00.000Z";
    let mut blocks = LiveBlocks::from_events(&[
        live(25, "turn:6", at, LIVE_KEY_PLAN, "old plan", 1, false),
        live(
            26,
            "turn:6",
            at,
            LIVE_KEY_CONSTRAINTS,
            "keep sources",
            1,
            false,
        ),
    ])
    .with_environment(Some("[environment] clean".into()));
    let build =
        |events: &[EventEnvelope], blocks: &LiveBlocks, previous: Option<&ContextState>, force| {
            let mut window = budget(200_000, 0, 1);
            window.force_fold = force;
            assemble_with_live_blocks(
                "system prompt",
                History::of(events),
                blocks,
                Predecessor::continuing(previous, true),
                &window,
                &blobs,
                0,
                &pet_context::ContextIdentity::anonymous(),
            )
        };
    let first = build(&events, &blocks, None, false);
    let revision = live(27, "turn:6", at, LIVE_KEY_PLAN, "new plan", 2, false);
    blocks.upsert(LiveContextBlock::from_event(&revision).unwrap());
    blocks = blocks.with_environment(Some("[environment] dirty".into()));
    events.push(assistant(28, "turn:6", at, "reply"));
    let changed = build(&events, &blocks, Some(&first), false);
    assert!(changed.messages().starts_with(&first.messages()));
    assert_eq!(prompt(&changed).matches("keep sources").count(), 1);
    assert_eq!(prompt(&changed).matches("[environment]").count(), 2);
    let folded = build(&events, &blocks, Some(&changed), true);
    assert!(folded.compaction.is_some());
    assert!(!prompt(&folded).contains("old plan"));
    assert!(!prompt(&folded).contains("[environment] clean"));
    let mut previous = folded;
    for n in 7..=9 {
        events.push(user(30 + n, &format!("turn:{n}"), at, "continue"));
        let state = build(&events, &blocks, Some(&previous), false);
        let messages = state.messages();
        assert!(messages.starts_with(&previous.messages()));
        assert_eq!(messages.len(), previous.messages().len() + 1);
        assert_eq!(messages.last().unwrap().text, "continue");
        for value in ["keep sources", "new plan", "[environment] dirty"] {
            assert_eq!(prompt(&state).matches(value).count(), 1, "{value}");
        }
        assert_eq!(state.estimated_tokens, message_tokens(&messages));
        previous = state;
    }
}
