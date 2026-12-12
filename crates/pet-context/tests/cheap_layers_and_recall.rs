//! P1-17 / P1-18: the two cheap compaction layers, and a summary that can be traced back.
//!
//! Two things are pinned here that the fold-only build could not do at all:
//!
//! * a prompt that overshoots the window by a little is brought back inside it **without**
//!   folding a round away — the noise pass drops bytes that carry no information and the
//!   micro-compaction hands over both ends of one over-long tool result — and both are
//!   recorded before anything is dropped;
//! * a summary states the span of the records it covers and, for every fact it keeps, the
//!   record that fact came from, so a later reader can read the original back instead of
//!   trusting the paraphrase.
//!
//! What must not change is the part the endpoint caches: the system prompt and the summary.
//! Every test below that touches the layers also checks the head, and
//! [`a_turn_renders_the_same_bytes_as_the_tail_and_later_as_the_prefix`] checks that a turn
//! renders to the same bytes whether it is sent as the tail today or has aged into the prefix
//! tomorrow.

use pet_context::{
    assemble, entry_blob, entry_source, summary_document, ContextBudget, ContextState, DroppedKind,
    History, SummaryAdoption, DROPPED_KIND_ALL,
};
use pet_kernel::event::{Category, EventEnvelope, FsyncScope, Watermark, EVENTS_SCHEMA_VERSION};
use pet_kernel::ports::{ChatMessage, Role};
use pet_kernel::tool_delivery::TOOL_DELIVERY_MAX_CHARS as DELIVERY_CEILING;
use pet_kernel::Identity;
use serde_json::{json, Value};

// ---------------------------------------------------------------------------
// A log to compress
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

fn blob_ref(digest: &str, total: u64) -> Value {
    json!({
        "blobId": format!("blob:{digest}"),
        "digest": digest,
        "totalBytes": total,
        "durability": "fsynced",
        "reachable": true,
    })
}

fn user(sequence: u64, turn: &str, at: &str, text: &str) -> EventEnvelope {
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
            "payloadDigest": format!("sha256:{}", "a".repeat(64)),
            "canonicalizationVersion": "g1-cjson-v1",
            "contentRef": {
                "blobId": format!("blob:sha256:{}", "b".repeat(64)),
                "digest": format!("sha256:{}", "b".repeat(64)),
                "totalBytes": text.len() as u64,
                "preview": text,
                "durability": "fsynced",
                "reachable": true,
            },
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

fn tool_call(
    sequence: u64,
    turn: &str,
    at: &str,
    operation: &str,
    tool: &str,
    target: &str,
) -> EventEnvelope {
    event(
        sequence,
        Category::ToolCall,
        turn,
        at,
        json!({
            "operationId": operation,
            "toolName": tool,
            "toolImplementationVersion": "fs-read-v1",
            "argumentsDigest": format!("sha256:{}", "c".repeat(64)),
            "argumentsRef": blob_ref(&format!("sha256:{}", "c".repeat(64)), 24),
            "effectClass": "read",
            "target": {"normalizedTarget": target},
        }),
    )
}

/// An `exec.run` call: its target is the executable, so the command line and the directory
/// it ran in are what tell two runs apart. The digest is derived from `arguments`, which is
/// exactly what the harness records (`payload_digest(arguments)`), so identical commands
/// share it and different ones do not; `cwd` is the resolved directory the tool records.
fn exec_call(
    sequence: u64,
    turn: &str,
    at: &str,
    operation: &str,
    arguments: &str,
    cwd: &str,
) -> EventEnvelope {
    let digest = pet_kernel::canonical::sha256_digest(arguments.as_bytes());
    event(
        sequence,
        Category::ToolCall,
        turn,
        at,
        json!({
            "operationId": operation,
            "toolName": "exec.run",
            "toolImplementationVersion": "3",
            "argumentsDigest": digest,
            "argumentsRef": blob_ref(&digest, arguments.len() as u64),
            "effectClass": "execute",
            "effectiveCwd": cwd,
            "target": {
                "normalizedTarget": "C:/Windows/System32/findstr.exe",
                "targetKind": "process",
            },
        }),
    )
}

fn tool_result(
    sequence: u64,
    turn: &str,
    at: &str,
    operation: &str,
    output_digest: &str,
    total: u64,
) -> EventEnvelope {
    event(
        sequence,
        Category::ToolResult,
        turn,
        at,
        json!({
            "operationId": operation,
            "outcome": "succeeded",
            "pairState": "paired",
            "outputRef": blob_ref(output_digest, total),
        }),
    )
}

/// The blob store a caller hands the assembler.
#[derive(Default)]
struct Blobs(std::collections::BTreeMap<String, Vec<u8>>);

impl Blobs {
    fn put(&mut self, digest: &str, body: &str) {
        self.0.insert(digest.to_string(), body.as_bytes().to_vec());
    }
}

impl pet_context::BlobReader for Blobs {
    fn read_blob(&self, digest: &str) -> Option<Vec<u8>> {
        self.0.get(digest).cloned()
    }
}

/// A digest-shaped name for one seeded body.
fn seed(letter: char) -> String {
    format!("sha256:{}", letter.to_string().repeat(64))
}

/// A body full of the four kinds of noise, long enough that dropping it pays for its note.
fn noisy_body() -> String {
    let mut body = String::from("report header\n");
    body.push_str("\n\n\n\n\n\n");
    body.push_str("progress: 10%\n");
    body.push_str("progress: 40%\n");
    body.push_str("progress: 70%\n");
    body.push_str("============\n");
    for _ in 0..4 {
        body.push_str("same line again\n");
    }
    for index in 0..6 {
        body.push_str(&format!("{}{index}\n", "z".repeat(200)));
    }
    body.push_str("the last line of the report\n");
    body
}

/// A body of distinct lines: no noise rule fires, so only the micro-compaction can shorten it.
fn long_plain_body(lines: usize) -> String {
    let mut body = String::new();
    for index in 0..lines {
        body.push_str(&format!(
            "row {index:05}: the generated line of a plain-text report, distinct from its \
             neighbours\n"
        ));
    }
    body
}

/// A page of Chinese text: three bytes per character, which is what tells a byte offset apart
/// from a character index.
fn long_cjk_page(rows: usize) -> String {
    let mut body = String::new();
    for index in 0..rows {
        body.push_str(&format!(
            "第 {index:05} 段：这一页是抓回来的正文，用它自己的话说清它讲了什么，不要改动意思\n"
        ));
    }
    body
}

/// The body one `fs.read` answer carries: every line prefixed with its own **file** line number
/// and U+2192, starting at `start` (`crates/pet-tools/src/lib.rs`; `contracts/context.md` §7.4).
///
/// The fixture has to be the tool's real shape, because that prefix is the only line map there
/// is: a continuation stated for a body without one would be a line number nobody wrote.
fn fs_read_page(start: u64, lines: u64, content: impl Fn(u64) -> String) -> String {
    let mut body = String::new();
    for offset in 0..lines {
        body.push_str(&format!("{}→{}\n", start + offset, content(start + offset)));
    }
    body
}

/// The first line of an `fs.read` body that a delivered head does **not** cover, counted from
/// the head's own newlines rather than from the implementation's line parse.
fn next_line_after(body: &str, delivered_chars: usize) -> u64 {
    let first = body.lines().next().expect("the body has a first line");
    let start: u64 = first
        .split_once('→')
        .expect("the first line carries its number")
        .0
        .parse()
        .expect("a line number");
    let head: String = body.chars().take(delivered_chars).collect();
    start + head.matches('\n').count() as u64
}

/// The integer that follows `prefix` in a marker, e.g. `offset=12003`.
fn number_after(text: &str, prefix: &str) -> u64 {
    let at = text
        .find(prefix)
        .unwrap_or_else(|| panic!("no {prefix:?} in {text}"))
        + prefix.len();
    let digits: String = text[at..]
        .chars()
        .take_while(char::is_ascii_digit)
        .collect();
    digits
        .parse()
        .unwrap_or_else(|_| panic!("no number after {prefix:?} in {text}"))
}

/// The `{first}..={last}` character range a marker states, as 1-based indexes.
fn elided_range(text: &str) -> (usize, usize) {
    let at = text
        .find("..=")
        .expect("the marker states the elided range");
    let start = text[..at]
        .char_indices()
        .rev()
        .find(|(_, ch)| !ch.is_ascii_digit())
        .map(|(index, ch)| index + ch.len_utf8())
        .unwrap_or(0);
    let first = text[start..at]
        .parse()
        .expect("the first index of the range");
    let digits: String = text[at + 3..]
        .chars()
        .take_while(char::is_ascii_digit)
        .collect();
    let last = digits.parse().expect("the last index of the range");
    (first, last)
}

fn budget(window: u64, reserve: u64, keep_recent_turns: u32) -> ContextBudget {
    ContextBudget {
        max_tokens: window,
        reserved_output_tokens: reserve,
        keep_recent_turns,
        force_fold: false,
        cheap_layers: true,
    }
}

fn messages(state: &ContextState) -> Vec<ChatMessage> {
    let mut out = state.stable_prefix.clone();
    out.extend(state.dynamic_tail.iter().cloned());
    out
}

fn tool_messages(state: &ContextState) -> Vec<String> {
    messages(state)
        .into_iter()
        .filter(|message| message.role == Role::Tool)
        .map(|message| message.text)
        .collect()
}

/// Five turns: the first carries a noisy result, the second a superseded read pair, the third a
/// long plain-text result. Timestamps walk forward so a summary has a span to state.
fn noisy_log(blobs: &mut Blobs) -> Vec<EventEnvelope> {
    let mut events = Vec::new();
    // Turn 1: one result whose body is mostly noise.
    events.push(user(
        1,
        "turn:1",
        "2026-03-01T09:00:00.000Z",
        "整理第一轮的读取结果",
    ));
    events.push(assistant(
        2,
        "turn:1",
        "2026-03-01T09:00:05.000Z",
        "先读报告",
    ));
    events.push(tool_call(
        3,
        "turn:1",
        "2026-03-01T09:00:06.000Z",
        "operation:o1",
        "fs.search",
        "D:/w/report.txt",
    ));
    let noisy = noisy_body();
    blobs.put(&seed('1'), &noisy);
    events.push(tool_result(
        4,
        "turn:1",
        "2026-03-01T09:00:07.000Z",
        "operation:o1",
        &seed('1'),
        noisy.len() as u64,
    ));
    // Turn 2: the same file read twice; the second read states the current content.
    events.push(user(
        5,
        "turn:2",
        "2026-03-01T09:45:00.000Z",
        "再读一遍同一份报告",
    ));
    events.push(assistant(6, "turn:2", "2026-03-01T09:45:05.000Z", "重读"));
    events.push(tool_call(
        7,
        "turn:2",
        "2026-03-01T09:45:06.000Z",
        "operation:o2",
        "fs.read",
        "D:/w/same.txt",
    ));
    let stale = format!("1→stale copy of the report\n2→{}", "q".repeat(600));
    blobs.put(&seed('2'), &stale);
    events.push(tool_result(
        8,
        "turn:2",
        "2026-03-01T09:45:07.000Z",
        "operation:o2",
        &seed('2'),
        stale.len() as u64,
    ));
    events.push(tool_call(
        9,
        "turn:2",
        "2026-03-01T09:46:00.000Z",
        "operation:o3",
        "fs.read",
        "D:/w/same.txt",
    ));
    let current = format!("1→current copy of the report\n2→{}", "r".repeat(600));
    blobs.put(&seed('3'), &current);
    events.push(tool_result(
        10,
        "turn:2",
        "2026-03-01T09:46:01.000Z",
        "operation:o3",
        &seed('3'),
        current.len() as u64,
    ));
    // Turn 3: a long plain-text result.
    events.push(user(
        11,
        "turn:3",
        "2026-03-01T10:30:00.000Z",
        "读那份很长的纯文本报告",
    ));
    events.push(assistant(
        12,
        "turn:3",
        "2026-03-01T10:30:05.000Z",
        "读长文",
    ));
    events.push(tool_call(
        13,
        "turn:3",
        "2026-03-01T10:30:06.000Z",
        "operation:o4",
        "fs.search",
        "D:/w/long.txt",
    ));
    let long = long_plain_body(120);
    blobs.put(&seed('4'), &long);
    events.push(tool_result(
        14,
        "turn:3",
        "2026-03-01T10:30:07.000Z",
        "operation:o4",
        &seed('4'),
        long.len() as u64,
    ));
    // Two clean turns so a fold has somewhere to land and a tail has something to keep.
    events.push(user(
        15,
        "turn:4",
        "2026-03-01T12:00:00.000Z",
        "把结论写成一段",
    ));
    events.push(assistant(
        16,
        "turn:4",
        "2026-03-01T12:00:09.000Z",
        "写好了",
    ));
    events.push(user(17, "turn:5", "2026-03-01T14:00:00.000Z", "再确认一次"));
    events.push(assistant(
        18,
        "turn:5",
        "2026-03-01T14:00:04.000Z",
        "确认完毕",
    ));
    events
}

// ---------------------------------------------------------------------------
// 1. The head the endpoint caches is not rewritten
// ---------------------------------------------------------------------------

#[test]
fn the_cheap_layers_never_rewrite_the_stable_head() {
    let mut blobs = Blobs::default();
    let events = noisy_log(&mut blobs);
    let window = budget(200_000, 4_096, 1);

    let on = assemble(
        "system prompt",
        History::of(&events),
        None,
        &window,
        &blobs,
        0,
    );
    let off = assemble(
        "system prompt",
        History::of(&events),
        None,
        &budget(200_000, 4_096, 1).with_cheap_layers(false),
        &blobs,
        0,
    );
    // The same history twice is the same bytes: a layer that is not a pure function of the
    // records would show up right here.
    let again = assemble(
        "system prompt",
        History::of(&events),
        None,
        &window,
        &blobs,
        0,
    );
    assert_eq!(on.stable_prefix, again.stable_prefix);
    assert_eq!(on.dynamic_tail, again.dynamic_tail);

    // The system message is the first message and the layers never touch it.
    assert_eq!(on.stable_prefix[0], off.stable_prefix[0]);
    assert_eq!(on.stable_prefix[0].role, Role::System);
    // Neither does anything else the layers are not about: user and assistant messages are
    // byte-identical with the layers on and off.
    let plain = |state: &ContextState| -> Vec<ChatMessage> {
        messages(state)
            .into_iter()
            .filter(|message| message.role != Role::Tool)
            .collect()
    };
    assert_eq!(plain(&on), plain(&off), "the layers only touch tool output");

    // And they really did something, or the assertions above prove nothing.
    let on_tool = tool_messages(&on);
    let off_tool = tool_messages(&off);
    assert_eq!(on_tool.len(), off_tool.len(), "no tool message is dropped");
    assert!(
        on_tool.iter().zip(&off_tool).any(|(on, off)| on != off),
        "the cheap layers must change at least one delivered tool result: {on_tool:#?}"
    );
    assert!(
        on.estimated_tokens < off.estimated_tokens,
        "the point of the layers is a smaller prompt: {} vs {}",
        on.estimated_tokens,
        off.estimated_tokens
    );
}

#[test]
fn a_turn_renders_the_same_bytes_as_the_tail_and_later_as_the_prefix() {
    let mut blobs = Blobs::default();
    let events = noisy_log(&mut blobs);
    // One turn verbatim: with five turns the prefix is turns 1..=4 and the tail is turn 5.
    let window = budget(200_000, 4_096, 1);
    let first = assemble(
        "system prompt",
        History::of(&events),
        None,
        &window,
        &blobs,
        0,
    );
    assert!(!first.dynamic_tail.is_empty(), "a tail to migrate");

    // The next turn arrives: what was the tail is now the prefix, and it must be the same
    // bytes — the sweep of a turn is decided inside that turn, so nothing re-renders it.
    let mut extended = events.clone();
    extended.push(user(19, "turn:6", "2026-03-01T15:00:00.000Z", "继续"));
    extended.push(assistant(20, "turn:6", "2026-03-01T15:00:03.000Z", "好"));
    let next = assemble(
        "system prompt",
        History::of(&extended),
        None,
        &window,
        &blobs,
        0,
    );

    let mut expected = first.stable_prefix.clone();
    expected.extend(first.dynamic_tail.iter().cloned());
    assert_eq!(
        next.stable_prefix, expected,
        "a migrated turn is not rewritten: the new prefix is the old prefix plus the old tail,          byte for byte"
    );
}

// ---------------------------------------------------------------------------
// 2. What was dropped is recorded, and the summary names the classes
// ---------------------------------------------------------------------------

#[test]
fn dropped_noise_is_accounted_before_it_goes() {
    let mut blobs = Blobs::default();
    let events = noisy_log(&mut blobs);
    let state = assemble(
        "system prompt",
        History::of(&events),
        None,
        &budget(200_000, 4_096, 1),
        &blobs,
        0,
    );
    let account = state.cheap.clone().expect("an account of what was dropped");
    assert!(account.bytes_dropped > 0, "bytes are counted: {account:?}");
    assert!(
        account.tool_results >= 2,
        "the noisy result and the stale read: {account:?}"
    );

    let kinds: Vec<DroppedKind> = account.dropped.iter().map(|row| row.kind).collect();
    for expected in DROPPED_KIND_ALL {
        assert!(
            kinds.contains(&expected),
            "{expected:?} must be accounted for, got {kinds:?}"
        );
    }
    let blank = account
        .dropped
        .iter()
        .find(|row| row.kind == DroppedKind::BlankRun)
        .expect("the blank row");
    assert!(blank.units >= 3, "the run's length is stated: {blank:?}");
    assert!(blank.bytes > 0);
    assert!(!blank.reason.is_empty(), "every row says why it could go");
    let repeated = account
        .dropped
        .iter()
        .find(|row| row.kind == DroppedKind::RepeatedLine)
        .expect("the repeated-line row");
    assert!(
        repeated
            .example
            .as_deref()
            .is_some_and(|line| !line.is_empty()),
        "and quotes what it removed: {repeated:?}"
    );

    // The delivered body names the sweep, so a model reading it knows something is missing.
    let noisy = &tool_messages(&state)[0];
    assert!(
        noisy.contains("noise dropped") && noisy.contains("recorded output still holds"),
        "the note must name the loss and where the bytes are: {noisy}"
    );
    assert!(noisy.contains("report header"), "the content still arrives");

    // The stale read is replaced by a pointer, not by nothing: the pair stays closed.
    let stale = &tool_messages(&state)[1];
    assert!(
        stale.contains("replaced by the later read of the same target at sequence 10"),
        "the superseded read says which record replaced it: {stale}"
    );

    // With the switch off, nothing is dropped and nothing is accounted.
    let off = assemble(
        "system prompt",
        History::of(&events),
        None,
        &budget(200_000, 4_096, 1).with_cheap_layers(false),
        &blobs,
        0,
    );
    assert!(off.cheap.is_none(), "a switched-off build records no drops");
    assert!(tool_messages(&off)[1].contains("stale copy of the report"));
}

#[test]
fn the_folded_summary_lists_the_classes_it_did_not_have_to_carry() {
    let mut blobs = Blobs::default();
    let events = noisy_log(&mut blobs);
    // A window that cannot hold the log, so a fold covers the turns that hold the noise.
    let state = assemble(
        "system prompt",
        History::of(&events),
        None,
        &budget(1_200, 100, 1),
        &blobs,
        0,
    );
    let plan = state.compaction.expect("a fold");
    assert!(
        plan.to_sequence >= 14,
        "the noisy records were folded: {plan:?}"
    );
    assert!(
        plan.summary_text.contains("dropped before folding"),
        "the summary names the classes it dropped:\n{}",
        plan.summary_text
    );
    assert!(
        plan.summary_text.contains("repeated lines"),
        "and which ones:\n{}",
        plan.summary_text
    );
    let sections = plan.sections.clone().expect("sections");
    assert!(
        sections
            .dropped
            .iter()
            .any(|entry| entry.key.contains("progress lines")),
        "the record keeps the rows, not only the text: {sections:#?}"
    );

    let document: Value = serde_json::from_slice(&summary_document(&plan)).expect("the blob");
    let dropped = document["dropped"]
        .as_array()
        .expect("dropped at top level");
    assert!(!dropped.is_empty(), "{document}");
    assert!(
        dropped.iter().all(|row| row["text"]
            .as_str()
            .is_some_and(|text| text.contains("because"))),
        "every row states why the bytes could go: {document}"
    );
}

// ---------------------------------------------------------------------------
// 3. Read windows arrive whole until the delivery ceiling
// ---------------------------------------------------------------------------

#[test]
fn a_10_5_kb_file_read_delivers_the_whole_window() {
    let mut blobs = Blobs::default();
    let body = fs_read_page(1, 120, |line| {
        format!("row {line:05}: the generated line of a plain-text report, distinct from its neighbours")
    });
    let total = body.chars().count();
    assert!(
        total > pet_context::MICRO_COMPACT_TRIGGER_CHARS && total < DELIVERY_CEILING,
        "the fixture sits between the cheap threshold and the delivery ceiling: {total}"
    );
    blobs.put(&seed('9'), &body);
    let events = vec![
        user(1, "turn:1", "2026-03-02T08:00:00.000Z", "读长文"),
        assistant(2, "turn:1", "2026-03-02T08:00:02.000Z", "读"),
        tool_call(
            3,
            "turn:1",
            "2026-03-02T08:00:03.000Z",
            "operation:o1",
            "fs.read",
            "D:/w/long.txt",
        ),
        tool_result(
            4,
            "turn:1",
            "2026-03-02T08:00:04.000Z",
            "operation:o1",
            &seed('9'),
            total as u64,
        ),
    ];
    let state = assemble(
        "system prompt",
        History::of(&events),
        None,
        &budget(200_000, 4_096, 4),
        &blobs,
        0,
    );
    let delivered = &tool_messages(&state)[0];
    println!(
        "fs.read window: {} of {} bytes delivered",
        delivered.len(),
        body.len()
    );
    let middle = "60→row 00060:";
    println!(
        "{middle} {}; {}",
        delivered.contains(middle),
        delivered
            .lines()
            .find(|line| line.contains("tool output truncated"))
            .unwrap_or("no truncation marker")
    );
    assert!(delivered.contains(middle));
    assert_eq!(delivered, &body);
    assert!(state.cheap.is_none());
}

#[test]
fn a_result_over_the_delivery_ceiling_keeps_both_ends_inside_it() {
    let body = fs_read_page(1, 2_000, |line| {
        format!("row {line:05}: the generated line of a plain-text report, distinct from its neighbours")
    });
    let total = body.chars().count();
    assert!(total > DELIVERY_CEILING);
    let mut blobs = Blobs::default();
    blobs.put(&seed('8'), &body);
    let events = vec![
        user(1, "turn:1", "2026-03-02T09:00:00.000Z", "读超大文件"),
        assistant(2, "turn:1", "2026-03-02T09:00:02.000Z", "读"),
        tool_call(
            3,
            "turn:1",
            "2026-03-02T09:00:03.000Z",
            "operation:o1",
            "fs.read",
            "D:/w/huge.txt",
        ),
        tool_result(
            4,
            "turn:1",
            "2026-03-02T09:00:04.000Z",
            "operation:o1",
            &seed('8'),
            total as u64,
        ),
    ];
    let state = assemble(
        "system prompt",
        History::of(&events),
        None,
        &budget(200_000, 4_096, 4),
        &blobs,
        0,
    );
    let cut = &tool_messages(&state)[0];
    assert!(
        cut.chars().count() <= DELIVERY_CEILING + pet_context::DELIVERY_MARKER_CHARS,
        "the ceiling plus its own marker: {}",
        cut.chars().count()
    );
    assert!(
        cut.starts_with("1→row 00001:"),
        "the head survives the ceiling"
    );
    assert!(
        cut.trim_end().ends_with("neighbours"),
        "and so does the tail — a head-only cut loses where a command or a compiler ends"
    );
    assert!(cut.contains(&format!("of {total} characters")));
    // `DELIVERY_MARKER_CHARS` is 128, which is not enough for the range *and* the cursor. The
    // cursor is the half that makes the answer a page instead of a truncation, so it is the half
    // that survives.
    let resume = number_after(cut, "read on from startLine=");
    let head_chars = DELIVERY_CEILING * 3 / 5;
    assert_eq!(
        resume,
        next_line_after(&body, head_chars),
        "the over-ceiling cut still names the line to read on from: {cut}"
    );
    assert!(
        !cut.contains("startChar=") && !cut.contains("offset="),
        "and names nothing `fs.read` refuses: {cut}"
    );
}

// ---------------------------------------------------------------------------
// 3b. The marker names the continuation the producing tool actually takes
// ---------------------------------------------------------------------------

#[test]
fn a_web_fetch_body_resumes_with_the_offset_it_accepts() {
    let body = long_cjk_page(200);
    let total = body.chars().count();
    assert!(
        total > pet_context::MICRO_COMPACT_TRIGGER_CHARS && total < DELIVERY_CEILING,
        "the fixture sits between the cheap threshold and the delivery ceiling: {total}"
    );
    let mut blobs = Blobs::default();
    blobs.put(&seed('7'), &body);
    let events = vec![
        user(1, "turn:1", "2026-03-04T08:00:00.000Z", "读这一页长文"),
        assistant(2, "turn:1", "2026-03-04T08:00:02.000Z", "抓取"),
        tool_call(
            3,
            "turn:1",
            "2026-03-04T08:00:03.000Z",
            "operation:o1",
            "web.fetch",
            "https://example.com/long-page",
        ),
        tool_result(
            4,
            "turn:1",
            "2026-03-04T08:00:04.000Z",
            "operation:o1",
            &seed('7'),
            body.len() as u64,
        ),
    ];
    let state = assemble(
        "system prompt",
        History::of(&events),
        None,
        &budget(200_000, 4_096, 4),
        &blobs,
        0,
    );
    let delivered = &tool_messages(&state)[0];
    assert!(
        delivered.chars().count() < total,
        "the layer has to shorten something: {} of {total}",
        delivered.chars().count()
    );
    assert!(
        delivered.contains("read on from offset="),
        "web.fetch reads on with `offset`: {delivered}"
    );
    // `web.fetch` documents `url`/`urls`/`offset` and rejects every other key, so a
    // `startChar` here was never a weaker pointer — it was a call the tool refuses.
    assert!(
        !delivered.contains("startChar="),
        "and names nothing the tool does not take: {delivered}"
    );
    assert!(
        delivered.contains(&seed('7')),
        "the recorded output is still the way back to the whole body: {delivered}"
    );

    // The number has to be where the first **not** delivered character starts, in the unit
    // `offset` counts. Character index and byte offset differ by a factor of three here, so a
    // character index smuggled into `offset` would re-read a third of the page.
    let (first, last) = elided_range(delivered);
    let resume = number_after(delivered, "read on from offset=") as usize;
    let resume_char_bytes: usize = body.chars().take(first - 1).map(char::len_utf8).sum();
    assert_eq!(
        resume, resume_char_bytes,
        "offset={resume} has to be the first byte of character {first}"
    );
    assert!(
        body.is_char_boundary(resume),
        "and land between two characters, not inside one: {resume}"
    );
    assert!(
        resume > first - 1,
        "three bytes per character, so `offset` and a character index cannot be the same \
         number: offset={resume}, character index={}",
        first - 1
    );
    assert_eq!(
        body[resume..].chars().count(),
        total - (first - 1),
        "everything from there on is what the marker says is not delivered"
    );
    assert!(
        last < total,
        "the marker's range ends inside the body: {last} of {total}"
    );
}

#[test]
fn the_same_bytes_are_elided_only_for_the_unexempt_tool() {
    // One body, two producers: the tool name, not the shape of the text, selects the policy.
    let body = fs_read_page(1, 120, |line| {
        format!("row {line:05}: the generated line of a plain-text report, distinct from its neighbours")
    });
    let total = body.chars().count();
    let mut blobs = Blobs::default();
    blobs.put(&seed('6'), &body);
    let events = vec![
        user(1, "turn:1", "2026-03-04T09:00:00.000Z", "两个来源一起看"),
        assistant(2, "turn:1", "2026-03-04T09:00:02.000Z", "一起读"),
        tool_call(
            3,
            "turn:1",
            "2026-03-04T09:00:03.000Z",
            "operation:o1",
            "web.fetch",
            "https://example.com/page",
        ),
        tool_call(
            4,
            "turn:1",
            "2026-03-04T09:00:03.500Z",
            "operation:o2",
            "fs.read",
            "D:/w/page.txt",
        ),
        tool_result(
            5,
            "turn:1",
            "2026-03-04T09:00:04.000Z",
            "operation:o1",
            &seed('6'),
            total as u64,
        ),
        tool_result(
            6,
            "turn:1",
            "2026-03-04T09:00:04.500Z",
            "operation:o2",
            &seed('6'),
            total as u64,
        ),
    ];
    let state = assemble(
        "system prompt",
        History::of(&events),
        None,
        &budget(200_000, 4_096, 4),
        &blobs,
        0,
    );
    let delivered = tool_messages(&state);
    assert_eq!(delivered.len(), 2, "both answers reach the model");

    let (first, _) = elided_range(&delivered[0]);
    assert!(
        delivered[0].contains("read on from offset=") && !delivered[0].contains("startLine="),
        "the fetched page names `offset`: {}",
        delivered[0]
    );
    let offset = number_after(&delivered[0], "read on from offset=") as usize;
    let first_byte: usize = body.chars().take(first - 1).map(char::len_utf8).sum();
    assert_eq!(
        offset, first_byte,
        "`offset` counts bytes, so it is the first byte of character {first}: {}",
        delivered[0]
    );

    assert_eq!(delivered[1], body);
    assert!(total > pet_context::MICRO_COMPACT_TRIGGER_CHARS);
}

#[test]
fn a_middle_page_resumes_at_the_lines_it_carries() {
    // The second page of a file: `fs.read` was called with `startLine=500`, and every line it
    // carries says so. The continuation is therefore a line of the **file** — 500-and-something,
    // not 1-and-something, which is what a character-counting layer would have produced.
    let body = fs_read_page(500, 400, |line| {
        format!(
            "row {line:05}: a line of the middle of a long file, kept distinct from its neighbours"
        )
    });
    let total = body.chars().count();
    let mut blobs = Blobs::default();
    blobs.put(&seed('5'), &body);
    let events = vec![
        user(1, "turn:2", "2026-03-04T10:00:00.000Z", "接着上一页读"),
        assistant(2, "turn:2", "2026-03-04T10:00:02.000Z", "读"),
        tool_call(
            3,
            "turn:2",
            "2026-03-04T10:00:03.000Z",
            "operation:o1",
            "fs.read",
            "D:/w/middle.txt",
        ),
        tool_result(
            4,
            "turn:2",
            "2026-03-04T10:00:04.000Z",
            "operation:o1",
            &seed('5'),
            total as u64,
        ),
    ];
    let state = assemble(
        "system prompt",
        History::of(&events),
        None,
        &budget(200_000, 4_096, 4),
        &blobs,
        0,
    );
    let delivered = &tool_messages(&state)[0];
    assert!(
        delivered.starts_with("500→row 00500:"),
        "the page carries the file's own numbering: {delivered}"
    );
    let head_chars = DELIVERY_CEILING * 3 / 5;
    let resume = number_after(delivered, "read on from startLine=");
    assert_eq!(
        resume,
        next_line_after(&body, head_chars),
        "the continuation is the first line the head did not cover: {delivered}"
    );
    assert!(
        resume > 500,
        "a page that started at line 500 cannot resume at line {}: the number is read off the \
         answer, not counted from 1",
        resume
    );
}

#[test]
fn a_cjk_page_gets_a_line_cursor_and_never_a_character_index() {
    // Three bytes per character: a body where a character index, a byte offset and a line number
    // are three different numbers. `fs.read` takes the line.
    let body = fs_read_page(1, 700, |line| {
        format!("第 {line:05} 行：这一页是文件正文，用它自己的话说清它讲了什么，不要改动意思")
    });
    let total = body.chars().count();
    let mut blobs = Blobs::default();
    blobs.put(&seed('4'), &body);
    let events = vec![
        user(1, "turn:3", "2026-03-04T11:00:00.000Z", "读中文长文"),
        assistant(2, "turn:3", "2026-03-04T11:00:02.000Z", "读"),
        tool_call(
            3,
            "turn:3",
            "2026-03-04T11:00:03.000Z",
            "operation:o1",
            "fs.read",
            "D:/w/中文.txt",
        ),
        tool_result(
            4,
            "turn:3",
            "2026-03-04T11:00:04.000Z",
            "operation:o1",
            &seed('4'),
            total as u64,
        ),
    ];
    let state = assemble(
        "system prompt",
        History::of(&events),
        None,
        &budget(200_000, 4_096, 4),
        &blobs,
        0,
    );
    let delivered = &tool_messages(&state)[0];
    assert!(
        delivered.contains("read on from startLine=") && !delivered.contains("startChar="),
        "a CJK page read by line resumes by line: {delivered}"
    );
    let head_chars = DELIVERY_CEILING * 3 / 5;
    let resume = number_after(delivered, "read on from startLine=");
    assert_eq!(resume, next_line_after(&body, head_chars), "{delivered}");
    assert!(
        resume <= 701,
        "the body has 700 lines, so the continuation is one of them — a character index would be \
         in the thousands: {resume}"
    );
    assert!(
        body.len() >= 2 * total,
        "three bytes per CJK character, so this body is wide enough for the units to differ: {} \
         bytes over {total} characters",
        body.len()
    );
}

#[test]
fn a_tool_without_a_cursor_is_not_given_one() {
    // `fs.search` takes `pattern`, `path` and `limit`: there is no argument that asks for the
    // rest of an answer, so the marker states the omission and the recorded output and stops. An
    // invented `startChar=` would not be a weaker pointer — it is a call the tool refuses, and
    // the model pays a round trip to find out.
    let body = long_plain_body(120);
    let total = body.chars().count();
    let mut blobs = Blobs::default();
    blobs.put(&seed('3'), &body);
    let events = vec![
        user(1, "turn:4", "2026-03-04T12:00:00.000Z", "搜一下"),
        assistant(2, "turn:4", "2026-03-04T12:00:02.000Z", "搜"),
        tool_call(
            3,
            "turn:4",
            "2026-03-04T12:00:03.000Z",
            "operation:o1",
            "fs.search",
            "D:/w",
        ),
        tool_result(
            4,
            "turn:4",
            "2026-03-04T12:00:04.000Z",
            "operation:o1",
            &seed('3'),
            total as u64,
        ),
    ];
    let state = assemble(
        "system prompt",
        History::of(&events),
        None,
        &budget(200_000, 4_096, 4),
        &blobs,
        0,
    );
    let delivered = &tool_messages(&state)[0];
    assert!(
        delivered.contains("tool output truncated: showed"),
        "the cut is still named: {delivered}"
    );
    assert!(
        !delivered.contains("read on from") && !delivered.contains("startChar="),
        "and no argument is claimed for it: {delivered}"
    );
    assert!(
        !delivered.contains("offset=") && !delivered.contains("startLine="),
        "not another tool's argument either: {delivered}"
    );
    assert!(
        delivered.contains("no cursor argument"),
        "the marker says why there is nothing to follow: {delivered}"
    );
    assert!(
        delivered.contains(&seed('3')),
        "and where the whole answer is recorded: {delivered}"
    );
    assert!(
        delivered.contains(&format!("of {total} characters")),
        "the marker still measures the omission against the whole body: {delivered}"
    );
}

#[test]
fn the_switch_reproduces_the_fold_only_bytes() {
    let body = long_plain_body(120);
    let total = body.chars().count();
    let mut blobs = Blobs::default();
    blobs.put(&seed('9'), &body);
    let events = vec![
        user(1, "turn:1", "2026-03-02T10:00:00.000Z", "读长文"),
        assistant(2, "turn:1", "2026-03-02T10:00:02.000Z", "读"),
        tool_call(
            3,
            "turn:1",
            "2026-03-02T10:00:03.000Z",
            "operation:o1",
            "fs.read",
            "D:/w/long.txt",
        ),
        tool_result(
            4,
            "turn:1",
            "2026-03-02T10:00:04.000Z",
            "operation:o1",
            &seed('9'),
            total as u64,
        ),
    ];
    let off = assemble(
        "system prompt",
        History::of(&events),
        None,
        &budget(200_000, 4_096, 4).with_cheap_layers(false),
        &blobs,
        0,
    );
    assert_eq!(
        tool_messages(&off)[0],
        body,
        "switched off, the whole body is delivered exactly as recorded"
    );
    assert!(off.cheap.is_none());
}

// ---------------------------------------------------------------------------
// 4. A summary with a time range, source pointers, and a way back to the bytes
// ---------------------------------------------------------------------------

#[test]
fn a_summary_states_its_time_range_and_every_fact_points_at_its_record() {
    let mut blobs = Blobs::default();
    let events = noisy_log(&mut blobs);
    let state = assemble(
        "system prompt",
        History::of(&events),
        None,
        &budget(1_200, 100, 1),
        &blobs,
        0,
    );
    let plan = state.compaction.expect("a fold");
    let sections = plan.sections.clone().expect("sections");
    let range = sections.time_range.clone().expect("a time range");
    let folded: Vec<&EventEnvelope> = events
        .iter()
        .filter(|event| event.sequence >= plan.from_sequence && event.sequence <= plan.to_sequence)
        .collect();
    let earliest = folded.iter().map(|event| event.recorded_at.as_str()).min();
    let latest = folded.iter().map(|event| event.recorded_at.as_str()).max();
    assert_eq!(Some(range.from_recorded_at.as_str()), earliest);
    assert_eq!(Some(range.to_recorded_at.as_str()), latest);
    assert!(
        plan.summary_text.contains(&format!(
            "recorded {}..={}",
            range.from_recorded_at, range.to_recorded_at
        )),
        "the rendered summary carries the span too:\n{}",
        plan.summary_text
    );

    let facts = &sections.facts;
    assert!(
        !facts.is_empty(),
        "the folded reads are facts: {sections:#?}"
    );
    for entry in facts {
        let origin = entry
            .origin
            .as_ref()
            .unwrap_or_else(|| panic!("every fact points at its record: {entry:?}"));
        assert!(
            origin.sequence >= plan.from_sequence && origin.sequence <= plan.to_sequence,
            "the pointer lies inside the folded range: {origin:?}"
        );
        assert!(
            origin.recorded_at.is_some(),
            "and states when it was recorded"
        );
        assert!(
            origin.digest.is_some(),
            "a fact read from a tool result names its output blob: {origin:?}"
        );
    }

    // The blob a reader (or another process) picks up states the span and the entry back.
    let document: Value = serde_json::from_slice(&summary_document(&plan)).expect("the blob");
    assert_eq!(
        document["timeRange"]["fromRecordedAt"],
        range.from_recorded_at
    );
    assert_eq!(document["timeRange"]["toRecordedAt"], range.to_recorded_at);
    assert_eq!(document["recall"]["fromSequence"], plan.from_sequence);
    assert_eq!(document["recall"]["toSequence"], plan.to_sequence);
    assert!(
        document["recall"]["how"]
            .as_str()
            .is_some_and(|how| how.contains("origin.sequence") && how.contains("durable log")),
        "the entry says how to use it: {document}"
    );
    assert_eq!(
        document["sections"]["facts"][0]["origin"]["sequence"],
        facts[0].origin.as_ref().expect("an origin").sequence,
        "the nested copy carries the same pointer"
    );
}

#[test]
fn a_pointer_reads_the_original_back_instead_of_trusting_the_paraphrase() {
    let mut blobs = Blobs::default();
    let events = noisy_log(&mut blobs);
    let state = assemble(
        "system prompt",
        History::of(&events),
        None,
        &budget(1_200, 100, 1),
        &blobs,
        0,
    );
    let plan = state.compaction.expect("a fold");
    let sections = plan.sections.clone().expect("sections");
    // The fact about the first read of the report: its pointer must lead back to the record and
    // to the exact bytes that were recorded, not to the compressed note.
    let fact = sections
        .facts
        .iter()
        .find(|entry| entry.text.contains("report.txt"))
        .unwrap_or_else(|| panic!("a fact about the report: {sections:#?}"));
    let origin = fact.origin.as_ref().expect("an origin");
    let source = entry_source(fact, &events).expect("the record the fact came from");
    assert_eq!(source.sequence, origin.sequence);
    assert_eq!(source.category, Category::ToolResult);
    assert_eq!(
        source.recorded_at,
        origin.recorded_at.clone().expect("a time")
    );
    let bytes = entry_blob(fact, &blobs).expect("the recorded output");
    let original = String::from_utf8(bytes).expect("text");
    assert!(
        original.contains("============") && original.contains("progress: 70%"),
        "the pointer reads the recorded body, noise included: {original}"
    );
}

#[test]
fn a_model_answer_may_cite_a_record_and_a_pointer_outside_the_range_is_refused() {
    let mut blobs = Blobs::default();
    let events = noisy_log(&mut blobs);
    let mut state = assemble(
        "system prompt",
        History::of(&events),
        None,
        &budget(1_200, 100, 1),
        &blobs,
        0,
    );
    let mut plan = state.compaction.take().expect("a fold");
    let request = pet_context::summary_request(&plan).expect("a summary ask");
    let asked = &request.messages[0].text;
    assert!(
        asked.contains(&format!(
            "sequences {}..={}",
            plan.from_sequence, plan.to_sequence
        )),
        "the ask states the frozen range a citation must lie in:\n{asked}"
    );
    assert!(
        asked.contains("\"sequence\""),
        "and shows the shape of a citation: {asked}"
    );

    let inside = plan.from_sequence + 3;
    let reply = format!(
        r#"{{"unfinished":[],"facts":[{{"text":"the report says X","sequence":{inside}}}]}}"#
    );
    assert_eq!(
        pet_context::adopt_semantic_summary(&mut plan, &reply),
        SummaryAdoption::Adopted
    );
    let adopted = plan
        .sections
        .clone()
        .expect("sections")
        .facts
        .into_iter()
        .find(|entry| entry.text == "the report says X")
        .expect("the adopted fact");
    assert_eq!(
        adopted.origin.as_ref().map(|origin| origin.sequence),
        Some(inside)
    );

    // A citation outside the range the summary was given cannot be resolved by any reader, so
    // it is refused as an answer rather than stored as a pointer.
    let outside = plan.to_sequence + 50;
    let reply =
        format!(r#"{{"unfinished":[],"facts":[{{"text":"invented","sequence":{outside}}}]}}"#);
    match pet_context::adopt_semantic_summary(&mut plan, &reply) {
        SummaryAdoption::Rejected(reason) => assert!(
            reason.contains("outside the frozen range"),
            "the refusal says what was wrong: {reason}"
        ),
        SummaryAdoption::Adopted => panic!("a pointer outside the range must be refused"),
    }
}

/// The rules the account can name, so a reader of the type can enumerate them.
#[test]
fn every_rule_the_account_can_name_is_reachable() {
    assert_eq!(DROPPED_KIND_ALL.len(), 5);
}

/// The budgets are counted in **characters**, not bytes: a CJK page is three bytes per character,
/// so a byte-based split would deliver a third of the budget and could cut a character in half.
#[test]
fn a_cjk_body_is_elided_by_characters_and_never_splits_one() {
    let mut body = String::new();
    for index in 0..400 {
        body.push_str(&format!(
            "第{index:03}行：这是一份中文报告的一行正文，各行的内容互不相同。\n"
        ));
    }
    let total = body.chars().count();
    assert!(
        total > pet_context::MICRO_COMPACT_TRIGGER_CHARS,
        "the fixture is over the threshold: {total}"
    );
    let mut blobs = Blobs::default();
    blobs.put(&seed('7'), &body);
    let events = vec![
        user(1, "turn:1", "2026-03-03T08:00:00.000Z", "读中文报告"),
        assistant(2, "turn:1", "2026-03-03T08:00:02.000Z", "读"),
        tool_call(
            3,
            "turn:1",
            "2026-03-03T08:00:03.000Z",
            "operation:o1",
            "fs.search",
            "D:/w/zh.txt",
        ),
        tool_result(
            4,
            "turn:1",
            "2026-03-03T08:00:04.000Z",
            "operation:o1",
            &seed('7'),
            body.len() as u64,
        ),
    ];
    let state = assemble(
        "system prompt",
        History::of(&events),
        None,
        &budget(200_000, 4_096, 4),
        &blobs,
        0,
    );
    let delivered = &tool_messages(&state)[0];
    assert!(
        delivered.chars().count()
            <= pet_context::MICRO_COMPACT_TRIGGER_CHARS + pet_context::MICRO_MARKER_CHARS,
        "the character budget is the same for CJK: {}",
        delivered.chars().count()
    );
    assert!(delivered.starts_with("第000行："));
    assert!(
        delivered.contains("第399行"),
        "the tail is the last line, not a fragment of one: {delivered}"
    );
}

// ---------------------------------------------------------------------------
// Supersession is about the call, not the executable
// ---------------------------------------------------------------------------

/// Every `findstr` call shares one executable, but each command line is a different
/// observation. Folding on the executable alone replaced the output of a search of
/// `notes/large.log` with the output of a search of `attention-out/report.md` — the model
/// then re-ran commands to recover evidence the history had deleted.
#[test]
fn process_calls_with_different_arguments_keep_every_output() {
    let mut blobs = Blobs::default();
    let padding = "context line of the same search output\n".repeat(40);
    let large_rare = format!("notes/large.log:1500: 1500 异常：RARE-FERN-613\n{padding}");
    let large_exception = format!("notes/large.log:4: 约定：遇到异常先记录\n{padding}");
    let report = format!("attention-out/report.md:12: 结论：RARE-FERN-613 已定位\n{padding}");
    blobs.put(&seed('5'), &large_rare);
    blobs.put(&seed('6'), &large_exception);
    blobs.put(&seed('7'), &report);
    let events = vec![
        user(
            1,
            "turn:1",
            "2026-03-04T09:00:00.000Z",
            "三个命令的结果都要留着",
        ),
        assistant(2, "turn:1", "2026-03-04T09:00:05.000Z", "分别搜"),
        exec_call(
            3,
            "turn:1",
            "2026-03-04T09:00:06.000Z",
            "operation:a",
            "findstr /N /C:RARE- notes/large.log",
            "C:/ws",
        ),
        tool_result(
            4,
            "turn:1",
            "2026-03-04T09:00:07.000Z",
            "operation:a",
            &seed('5'),
            large_rare.len() as u64,
        ),
        exec_call(
            5,
            "turn:1",
            "2026-03-04T09:00:10.000Z",
            "operation:b",
            "findstr /N /C:异常 notes/large.log",
            "C:/ws",
        ),
        tool_result(
            6,
            "turn:1",
            "2026-03-04T09:00:11.000Z",
            "operation:b",
            &seed('6'),
            large_exception.len() as u64,
        ),
        exec_call(
            7,
            "turn:1",
            "2026-03-04T09:00:14.000Z",
            "operation:c",
            "findstr /N /C:RARE- attention-out/report.md",
            "C:/ws",
        ),
        tool_result(
            8,
            "turn:1",
            "2026-03-04T09:00:15.000Z",
            "operation:c",
            &seed('7'),
            report.len() as u64,
        ),
    ];
    let state = assemble(
        "system prompt",
        History::of(&events),
        None,
        &budget(200_000, 4_096, 1),
        &blobs,
        0,
    );
    let bodies = tool_messages(&state);
    assert_eq!(bodies.len(), 3);
    assert!(
        bodies[0].contains("notes/large.log:1500"),
        "the first command's output stays: {bodies:#?}"
    );
    assert!(
        bodies[1].contains("notes/large.log:4"),
        "the same file under a different pattern stays: {bodies:#?}"
    );
    assert!(
        bodies[2].contains("attention-out/report.md:12"),
        "a different file stays: {bodies:#?}"
    );
    assert!(
        bodies
            .iter()
            .all(|body| !body.contains("replaced by the later read")),
        "none of these calls replaced another: {bodies:#?}"
    );
}

/// The executable and the command line do not name a directory. The same `findstr` run in
/// two directories reads two files of the same name; neither output may stand for the other.
#[test]
fn process_calls_with_the_same_arguments_in_different_directories_keep_both_outputs() {
    let mut blobs = Blobs::default();
    let padding = "context line of the same search output\n".repeat(40);
    let build = format!("1500→the one in build: RARE-FERN-613\n{padding}");
    let vendor = format!("1500→the one in vendor: RARE-FERN-613\n{padding}");
    blobs.put(&seed('a'), &build);
    blobs.put(&seed('b'), &vendor);
    let command = "findstr /N /C:RARE- notes/large.log";
    let events = vec![
        user(
            1,
            "turn:1",
            "2026-03-06T09:00:00.000Z",
            "两条同名文件的结果都要留着",
        ),
        assistant(2, "turn:1", "2026-03-06T09:00:05.000Z", "两个目录各搜一次"),
        exec_call(
            3,
            "turn:1",
            "2026-03-06T09:00:06.000Z",
            "operation:a",
            command,
            "C:/ws/build",
        ),
        tool_result(
            4,
            "turn:1",
            "2026-03-06T09:00:07.000Z",
            "operation:a",
            &seed('a'),
            build.len() as u64,
        ),
        exec_call(
            5,
            "turn:1",
            "2026-03-06T09:00:10.000Z",
            "operation:b",
            command,
            "C:/ws/vendor",
        ),
        tool_result(
            6,
            "turn:1",
            "2026-03-06T09:00:11.000Z",
            "operation:b",
            &seed('b'),
            vendor.len() as u64,
        ),
    ];
    let state = assemble(
        "system prompt",
        History::of(&events),
        None,
        &budget(200_000, 4_096, 1),
        &blobs,
        0,
    );
    let bodies = tool_messages(&state);
    assert_eq!(bodies.len(), 2);
    assert!(
        bodies[0].contains("the one in build"),
        "the first directory's output stays: {bodies:#?}"
    );
    assert!(
        bodies[1].contains("the one in vendor"),
        "the second directory's output stays: {bodies:#?}"
    );
    assert!(
        bodies
            .iter()
            .all(|body| !body.contains("replaced by the later read")),
        "an identical command line in another directory replaced nothing: {bodies:#?}"
    );
    // The directory decides identity; it is not content the model should be handed.
    for body in &bodies {
        assert!(
            !body.contains("C:/ws/build") && !body.contains("C:/ws/vendor"),
            "the working directory is not rendered: {body}"
        );
    }
}

/// The case the fold exists for: the very same command in the very same directory, run
/// again. Its later output states the same thing, so the earlier body may point at it.
#[test]
fn a_repeated_process_call_is_replaced_by_its_own_later_run() {
    let mut blobs = Blobs::default();
    let body = format!(
        "notes/large.log:1500: 1500 异常：RARE-FERN-613\n{}",
        "row of the same search output\n".repeat(100)
    );
    blobs.put(&seed('8'), &body);
    blobs.put(&seed('9'), &body);
    let command = "findstr /N /C:RARE- notes/large.log";
    let events = vec![
        user(
            1,
            "turn:1",
            "2026-03-05T09:00:00.000Z",
            "同一条命令再跑一次",
        ),
        assistant(2, "turn:1", "2026-03-05T09:00:05.000Z", "重跑核对"),
        exec_call(
            3,
            "turn:1",
            "2026-03-05T09:00:06.000Z",
            "operation:a",
            command,
            "C:/ws",
        ),
        tool_result(
            4,
            "turn:1",
            "2026-03-05T09:00:07.000Z",
            "operation:a",
            &seed('8'),
            body.len() as u64,
        ),
        exec_call(
            5,
            "turn:1",
            "2026-03-05T09:00:10.000Z",
            "operation:b",
            command,
            "C:/ws",
        ),
        tool_result(
            6,
            "turn:1",
            "2026-03-05T09:00:11.000Z",
            "operation:b",
            &seed('9'),
            body.len() as u64,
        ),
    ];
    let state = assemble(
        "system prompt",
        History::of(&events),
        None,
        &budget(200_000, 4_096, 1),
        &blobs,
        0,
    );
    let bodies = tool_messages(&state);
    assert_eq!(bodies.len(), 2);
    assert!(
        bodies[0].contains("replaced by the later read of the same target at sequence 6"),
        "an identical re-run is the one thing that may be folded: {bodies:#?}"
    );
    assert!(
        bodies[1].contains("notes/large.log:1500"),
        "the later run still carries the output: {bodies:#?}"
    );
}
