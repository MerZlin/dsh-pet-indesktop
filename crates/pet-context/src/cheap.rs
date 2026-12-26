//! The two **cheap** compaction layers that run before a round is folded (P1-17).
//!
//! The ladder these belong to has five rungs, cheapest first. Only the most expensive one
//! existed: fold a whole round into a summary. That layer rewrites the stable head — a new
//! summary is a new `stableBytes.summaryDigest`, so it opens a new cache epoch — and a prompt
//! that overshot the window by a few hundred tokens paid that price in full.
//!
//! The two rungs here sit in front of it and are deliberately narrow:
//!
//! * **the noise pass** removes bytes that carry no information: runs of blank lines, a line
//!   repeated in a row, consecutive long lines that only repeat one row of a homogeneous
//!   table, heartbeat/progress lines, and the body of a read that a later read of the same
//!   target in the same turn already replaced;
//! * **the micro-compaction** hands over the head and the tail of one over-long tool result
//!   and elides the middle, naming the character range, the argument the producing tool
//!   actually takes to read on ([`Continuation`]) and the recorded output so the model can
//!   read it back — that is a page, not a truncation.
//!
//! What they must never do, and the reason every decision here is a pure function of the
//! recorded payload:
//!
//! * **rewrite a byte the request already froze.** The system prompt and the summary are
//!   never touched, and a past turn renders to the same bytes whether it is sent as the tail
//!   or has aged into the prefix — supersession is decided *within one turn* over results
//!   that have not been sent, and the assembler carries an already-sent record's decision
//!   forward verbatim instead of recomputing it from later events.
//! * **act silently.** Every removed byte is recorded ([`CheapAccount`]): what kind, how many
//!   lines, how many bytes, why it could go. A sweep that would save less than the note that
//!   names it is not applied at all.
//!
//! Both rungs are switched off together by `ContextBudget::cheap_layers = false`, which
//! reproduces the fold-only bytes exactly.

use pet_kernel::canonical::{canonicalize, sha256_hex};
use pet_kernel::event::{Category, EventEnvelope};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::{BTreeMap, BTreeSet};

/// A run of at least this many blank lines is replaced by one blank line.
///
/// Three, not two: two blank lines are how people and tools separate paragraphs, and a rule
/// that ate the second one would rewrite output nobody would call noise.
pub const NOISE_BLANK_RUN: usize = 3;

/// A line repeated this many times in a row is one line of information, not N.
pub const NOISE_REPEAT_RUN: usize = 3;

/// A line at least this wide is "long". Short lines are never collapsed as homogeneous: a
/// table of `}` and `},` is cheap, and dropping rows of it would read as corruption.
pub const NOISE_LONG_LINE_CHARS: usize = 160;

/// Long lines that agree on their first [`NOISE_PREFIX_CHARS`] characters, this many in a row,
/// are one row of a homogeneous table.
pub const NOISE_HOMOGENEOUS_RUN: usize = 3;

/// How much of a long line two rows must share to count as homogeneous.
pub const NOISE_PREFIX_CHARS: usize = 60;

/// A heartbeat/progress line longer than this is treated as content: at that width it is
/// carrying something (a path, a count, a name) and is not a metronome.
pub const NOISE_PROGRESS_CHARS: usize = 120;

/// How much of one dropped line an account row quotes, so a reader can see what went.
pub const NOISE_EXAMPLE_CHARS: usize = 60;

/// A sweep that removes fewer bytes than the note that has to name it is not worth applying:
/// the delivered text would grow. Same idea as `MIN_FOLD_SAVING_TOKENS`, one rung lower.
pub const MIN_NOISE_SAVING_BYTES: usize = 200;

/// An elision that would save fewer characters than this is not applied: a page whose marker
/// costs about what it saves is noise of its own, and the head-and-tail split only pays above
/// this margin.
pub const MIN_ELISION_SAVING_CHARS: usize = MIN_NOISE_SAVING_BYTES;

/// A plain-text tool result longer than this is delivered as its head **and** its tail.
///
/// Below the delivery ceiling (`MAX_TOOL_TEXT_CHARS`, 24 000) on purpose: the point of this
/// rung is to save window *before* anything has to be folded, and a 10 000-character log
/// where the interesting part is the last compiler error is exactly the case it is for.
pub const MICRO_COMPACT_TRIGGER_CHARS: usize = pet_kernel::tool_delivery::TOOL_PAGE_PAYLOAD_CHARS;

/// Three parts in five of the delivery budget go to the head and two to the tail. The head is
/// where a tool states what it did; the tail is where the failure, the summary or the exit
/// line sits.
pub const MICRO_COMPACT_HEAD_PARTS: usize = 3;

/// The part of the budget the tail keeps (`5 - MICRO_COMPACT_HEAD_PARTS`).
pub const MICRO_COMPACT_TAIL_PARTS: usize = 2;

/// The elision marker may extend the micro-compaction budget by at most this much.
pub const MICRO_MARKER_CHARS: usize = 400;

/// The elision marker may extend the **delivery ceiling** by at most this much. The ceiling is
/// a contract number (its note is bounded too), so the marker that names the cut has to stay
/// inside a fixed allowance rather than grow with the numbers it quotes. 288 characters fits
/// the omitted range, the producing tool's own cursor and the `recall` call that reads the
/// omitted bytes from the recorded blob together.
pub const DELIVERY_MARKER_CHARS: usize = 288;

/// Every rule the account can name, in the order the account lists them.
///
/// A reader that wants to know what this build can drop does not have to read the rules: the
/// list is the enumeration, and a rule added without extending it is a rule no report mentions.
pub const DROPPED_KIND_ALL: [DroppedKind; 5] = [
    DroppedKind::BlankRun,
    DroppedKind::RepeatedLine,
    DroppedKind::HomogeneousLines,
    DroppedKind::ProgressLine,
    DroppedKind::SupersededRead,
];

/// Which cheap rule removed a byte, in the vocabulary the account and the summary use.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DroppedKind {
    /// A run of blank lines, kept as one blank line.
    BlankRun,
    /// A line repeated in a row, kept as one occurrence.
    RepeatedLine,
    /// Consecutive long lines that only repeat one row of a homogeneous table.
    HomogeneousLines,
    /// A heartbeat/progress line: it reports the passage of time, not a result.
    ProgressLine,
    /// The body of a read that a later read of the same target in the same turn replaced.
    SupersededRead,
}

impl DroppedKind {
    /// The token the account and the summary text name this kind by.
    pub fn as_str(self) -> &'static str {
        match self {
            DroppedKind::BlankRun => "blank runs",
            DroppedKind::RepeatedLine => "repeated lines",
            DroppedKind::HomogeneousLines => "homogeneous long lines",
            DroppedKind::ProgressLine => "progress lines",
            DroppedKind::SupersededRead => "superseded reads",
        }
    }

    /// Why bytes of this kind could be dropped — the clause a reader checks the rule against.
    pub fn reason(self) -> &'static str {
        match self {
            DroppedKind::BlankRun => "a run of blank lines carries no information",
            DroppedKind::RepeatedLine => {
                "the same line repeated in a row is one line of information"
            }
            DroppedKind::HomogeneousLines => {
                "consecutive long lines that differ in nothing but their tail repeat one row"
            }
            DroppedKind::ProgressLine => {
                "a heartbeat/progress line reports the passage of time, not a result"
            }
            DroppedKind::SupersededRead => {
                "a later read of the same target in this turn states the current content"
            }
        }
    }
}

/// One row of the account: what kind of byte went, how many lines, how many bytes, why.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct NoiseDrop {
    pub kind: DroppedKind,
    /// Lines removed (for [`DroppedKind::SupersededRead`], results whose body was replaced).
    pub units: u64,
    /// Bytes not delivered because of this rule.
    pub bytes: u64,
    /// Why the bytes could be dropped, quoted from the rule.
    pub reason: String,
    /// The first line the rule removed, bounded — what a reader wants to see.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub example: Option<String>,
}

/// What the cheap layers removed from one prompt, in total and by kind.
///
/// Recorded **before** anything is dropped, and carried on the state that reports it, because
/// a compaction nobody can audit is indistinguishable from a bug that loses output. It is not
/// a token account: `bytes_dropped` is the gross byte count of the removed text, and the note
/// that names the sweep costs a few bytes of its own — which is why a sweep that saves less
/// than [`MIN_NOISE_SAVING_BYTES`] is not applied at all.
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CheapAccount {
    /// How many tool results the cheap layers changed at all.
    ///
    /// An account with this number but no rows is not empty and not a loss: the
    /// micro-compaction shortened a result that was simply too long, and its middle is one
    /// call away (the marker names the argument that call takes — [`Continuation`] — and the
    /// recorded blob).
    pub tool_results: u64,
    /// One row per rule that fired, in a fixed order.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub dropped: Vec<NoiseDrop>,
    /// The gross bytes the rows above account for.
    pub bytes_dropped: u64,
}

impl CheapAccount {
    /// Whether anything was removed. An empty account is not recorded at all.
    pub fn is_empty(&self) -> bool {
        self.dropped.is_empty() && self.bytes_dropped == 0 && self.tool_results == 0
    }

    /// Folds another result's removals into this account.
    pub fn absorb(&mut self, other: CheapAccount) {
        self.tool_results += other.tool_results;
        for row in other.dropped {
            match self.dropped.iter_mut().find(|mine| mine.kind == row.kind) {
                Some(mine) => {
                    mine.units += row.units;
                    mine.bytes += row.bytes;
                    if mine.example.is_none() {
                        mine.example = row.example;
                    }
                }
                None => self.dropped.push(row),
            }
        }
        self.dropped.sort_by_key(|row| row.kind);
    }

    /// One line naming every rule that fired and what it cost.
    pub fn note(&self) -> String {
        let rows: Vec<String> = self
            .dropped
            .iter()
            .map(|row| {
                format!(
                    "{} ({} unit(s), {} bytes)",
                    row.kind.as_str(),
                    row.units,
                    row.bytes
                )
            })
            .collect();
        rows.join("; ")
    }
}

/// What one pass over one body found, and what is left of it.
pub(crate) struct NoisePass {
    /// The bytes to deliver. Byte-identical to the input when nothing was dropped.
    pub(crate) text: String,
    /// What was removed, already accumulated by kind.
    pub(crate) drops: Vec<NoiseDrop>,
}

impl NoisePass {
    /// The gross bytes this pass removed.
    pub(crate) fn bytes(&self) -> u64 {
        self.drops.iter().map(|row| row.bytes).sum()
    }

    /// The note that names the sweep, or `None` when nothing was removed.
    pub(crate) fn note(&self) -> Option<String> {
        if self.drops.is_empty() {
            return None;
        }
        let account = CheapAccount {
            tool_results: 1,
            dropped: self.drops.clone(),
            bytes_dropped: self.bytes(),
        };
        Some(format!(
            "[noise dropped before this result reached the model: {}; the recorded output still holds every byte]",
            account.note()
        ))
    }
}

/// Accumulates one kind's removals while a body is scanned.
#[derive(Default)]
struct Tally {
    units: u64,
    bytes: u64,
    example: Option<String>,
}

/// Removes the noise the rules above name, and says what it removed.
///
/// A pure function of the body: the same bytes always produce the same result and the same
/// account, which is what lets a rebuild of the same history send the same prefix.
pub(crate) fn drop_noise(body: &str) -> NoisePass {
    let chunks: Vec<&str> = body.split_inclusive('\n').collect();
    let mut out = String::with_capacity(body.len());
    let mut tallies: BTreeMap<DroppedKind, Tally> = BTreeMap::new();
    // The run of repetitions and of homogeneous long lines currently being tracked.
    let mut repeat_key: Option<String> = None;
    let mut repeat_run = 0usize;
    let mut long_key: Option<String> = None;
    let mut long_run = 0usize;
    let mut index = 0usize;
    while index < chunks.len() {
        let chunk = chunks[index];
        let line = chunk.trim_end_matches(['\n', '\r']);
        let trimmed = line.trim();
        if trimmed.is_empty() {
            // A blank run is decided as a run, not a line: the first one is always kept, and
            // the rest go only when the run is long enough to be layout rather than spacing.
            let mut end = index;
            while end < chunks.len() && chunks[end].trim_end_matches(['\n', '\r']).trim().is_empty()
            {
                end += 1;
            }
            out.push_str(chunk);
            if end - index >= NOISE_BLANK_RUN {
                for inner in &chunks[index + 1..end] {
                    record(&mut tallies, DroppedKind::BlankRun, inner, "");
                }
            } else {
                for inner in &chunks[index + 1..end] {
                    out.push_str(inner);
                }
            }
            repeat_key = None;
            repeat_run = 0;
            long_key = None;
            long_run = 0;
            index = end;
            continue;
        }
        if is_progress_line(trimmed) {
            record(&mut tallies, DroppedKind::ProgressLine, chunk, trimmed);
            repeat_key = None;
            repeat_run = 0;
            long_key = None;
            long_run = 0;
            index += 1;
            continue;
        }
        match &repeat_key {
            Some(key) if key == trimmed => repeat_run += 1,
            _ => {
                repeat_key = Some(trimmed.to_string());
                repeat_run = 1;
            }
        }
        if trimmed.chars().count() >= NOISE_LONG_LINE_CHARS {
            let opening: String = trimmed.chars().take(NOISE_PREFIX_CHARS).collect();
            match &long_key {
                Some(key) if *key == opening => long_run += 1,
                _ => {
                    long_key = Some(opening);
                    long_run = 1;
                }
            }
        } else {
            long_key = None;
            long_run = 0;
        }
        if repeat_run >= NOISE_REPEAT_RUN {
            record(&mut tallies, DroppedKind::RepeatedLine, chunk, trimmed);
        } else if long_run >= NOISE_HOMOGENEOUS_RUN {
            record(&mut tallies, DroppedKind::HomogeneousLines, chunk, trimmed);
        } else {
            out.push_str(chunk);
        }
        index += 1;
    }
    let drops: Vec<NoiseDrop> = tallies
        .into_iter()
        .map(|(kind, tally)| NoiseDrop {
            kind,
            units: tally.units,
            bytes: tally.bytes,
            reason: kind.reason().to_string(),
            example: tally.example,
        })
        .collect();
    NoisePass { text: out, drops }
}

/// Counts one removed chunk under its rule, quoting the first one it saw.
fn record(
    tallies: &mut BTreeMap<DroppedKind, Tally>,
    kind: DroppedKind,
    chunk: &str,
    trimmed: &str,
) {
    let tally = tallies.entry(kind).or_default();
    tally.units += 1;
    tally.bytes += chunk.len() as u64;
    // A blank line has nothing to quote; every other rule shows what it removed.
    if tally.example.is_none() && !trimmed.is_empty() {
        tally.example = Some(example_of(trimmed));
    }
}

/// The first line a rule removed, flattened and bounded.
fn example_of(trimmed: &str) -> String {
    let flat: String = trimmed
        .chars()
        .map(|ch| if ch.is_control() { ' ' } else { ch })
        .collect();
    let flat = flat.split_whitespace().collect::<Vec<_>>().join(" ");
    let mut bounded: String = flat.chars().take(NOISE_EXAMPLE_CHARS).collect();
    if flat.chars().count() > NOISE_EXAMPLE_CHARS {
        bounded.push('…');
    }
    bounded
}

/// Heartbeat openings: a line that starts with one of these is reporting the clock.
const PROGRESS_OPENINGS: [&str; 11] = [
    "heartbeat",
    "keepalive",
    "keep-alive",
    "still running",
    "still working",
    "waiting for",
    "elapsed:",
    "elapsed ",
    "progress:",
    "progress ",
    "eta:",
];

/// Whether one line is a heartbeat/progress line rather than a result.
///
/// Deliberately narrow. A line is a heartbeat when it says nothing but the clock, a bare
/// percentage or the shape of a progress bar, or when it opens with one of the few words that
/// announce exactly that — and it has to be short, because a wide line of that shape is
/// carrying something.
pub(crate) fn is_progress_line(trimmed: &str) -> bool {
    if trimmed.is_empty() || trimmed.chars().count() > NOISE_PROGRESS_CHARS {
        return false;
    }
    if is_bare_percentage(trimmed) || is_bar(trimmed) {
        return true;
    }
    let lower = trimmed.to_ascii_lowercase();
    PROGRESS_OPENINGS
        .iter()
        .any(|opening| lower.starts_with(opening))
}

/// A line that is only a percentage, with or without brackets: `12%`, `[12 %]`, `100%`.
fn is_bare_percentage(trimmed: &str) -> bool {
    let inner = trimmed
        .trim_start_matches('[')
        .trim_end_matches(']')
        .trim_end_matches('%')
        .trim_end();
    let mut seen_digit = false;
    for ch in inner.chars() {
        match ch {
            '0'..='9' => seen_digit = true,
            '.' | ' ' => {}
            _ => return false,
        }
    }
    seen_digit && trimmed.contains('%')
}

/// A line that is the shape of a progress bar: `====>     `, `[####----]`.
fn is_bar(trimmed: &str) -> bool {
    if trimmed.chars().count() < 6 {
        return false;
    }
    let mut blocks = 0;
    for ch in trimmed.chars() {
        match ch {
            '=' | '#' => blocks += 1,
            '-' | '.' | '>' | '|' | '[' | ']' | '%' | ' ' | '\t' => {}
            _ => return false,
        }
    }
    blocks >= 3
}

/// Whether a body is structured output (a JSON object or array).
///
/// Structured output is never noise-passed: a rule that removes lines from JSON is a rule that
/// decides which of them were load-bearing, and it would leave the reader with text that is no
/// longer the document it claims to be. An over-long JSON body is handled by the layer below
/// this one, which keeps both ends and names the range.
pub(crate) fn is_structured(body: &str) -> bool {
    matches!(
        serde_json::from_str::<Value>(body),
        Ok(Value::Object(_)) | Ok(Value::Array(_))
    )
}

/// What a cursor counts, in the unit the tool's own schema counts it.
///
/// Not a decoration: six thousand characters of Chinese are eighteen thousand bytes, and a line
/// number is a third thing again — the same cut is a different number in each unit, and quoting
/// the wrong one addresses text the reader has not seen.
#[derive(Clone, Copy)]
pub(crate) enum CursorUnit {
    /// Bytes of the body, as delivered.
    Bytes,
    /// 1-based lines, numbered the way the tool numbers them.
    Lines,
}

/// The argument that asks one tool for the rest of a body, spelled the way its own schema
/// spells it.
///
/// `pub(crate)` for one reason only: it is the vocabulary of [`Continuation`], and a field type
/// more private than the enum carrying it is a private-interface warning.
#[derive(Clone, Copy)]
pub(crate) struct Cursor {
    /// The argument name, copied from the tool's `parameters` schema and nowhere else.
    arg: &'static str,
    /// What the number passed there counts.
    unit: CursorUnit,
}

impl Cursor {
    const fn bytes(arg: &'static str) -> Self {
        Self {
            arg,
            unit: CursorUnit::Bytes,
        }
    }

    const fn lines(arg: &'static str) -> Self {
        Self {
            arg,
            unit: CursorUnit::Lines,
        }
    }

    /// `{arg}={value}` for the first thing this layer did **not** deliver, or `None` when the
    /// delivered head does not hold the fact the argument needs.
    ///
    /// `head` is the text in front of the elided range, so the answer costs no second pass over
    /// the body and cannot disagree with what was shown.
    fn way_back(self, head: &str) -> Option<String> {
        let value = match self.unit {
            // A byte offset measured on the delivered page. A noise pass that removed bytes in
            // front of the cut can only move it backwards, and a page that itself started at a
            // nonzero offset understates it for the same reason: the reader re-reads text it
            // has already seen, and never skips text it has not.
            CursorUnit::Bytes => head.len() as u64,
            // A line number can be wrong in the other direction — one too high addresses a line
            // the reader never saw — so it is read off the answer's own line map and never
            // counted from a character total.
            CursorUnit::Lines => resume_line(head)?,
        };
        Some(format!("{}={value}", self.arg))
    }
}

/// The first line of `head` that was **not** delivered whole, read off the numbers the tool put
/// on its own lines.
///
/// `fs.read` writes every line as `{line}→{text}` (U+2192, `contracts/context.md` §7.4), which
/// makes an answer its own line map: a window that started at line 500 says so on every line it
/// carries, so the window's starting line never has to reach this layer for the continuation to
/// be right. `None` when no line carries a prefix — a body that is not the tool's own cannot be
/// given a line number, and the marker says nothing rather than pointing at a line nobody wrote.
fn resume_line(head: &str) -> Option<u64> {
    let mut resume = None;
    for line in head.split_inclusive('\n') {
        let complete = line.ends_with('\n');
        let text = line.strip_suffix('\n').unwrap_or(line);
        if let Some(number) = line_prefix_number(text) {
            // A line that ended inside the head was delivered whole, so the window continues
            // after it. A line the cut landed inside was delivered in part, and re-reading it is
            // the only line address its remainder has.
            resume = Some(if complete { number + 1 } else { number });
        }
    }
    resume
}

/// The number in a `{line}→` prefix, or `None` when the line does not start with one.
fn line_prefix_number(text: &str) -> Option<u64> {
    let (digits, _) = text.split_once('→')?;
    if digits.is_empty() || !digits.bytes().all(|byte| byte.is_ascii_digit()) {
        return None;
    }
    digits.parse().ok()
}

/// How the marker names the way back into a body it cut.
///
/// A pointer the producing tool refuses is not a pointer: `web.fetch` documents `url`, `urls`
/// and `offset` and rejects every other key, `fs.read` documents `path`, `startLine` and
/// `lineCount`, and `skill.read` continues at `cursor`. So the argument name comes from the
/// **consumer's** contract, never from this layer's habit, and the value is quoted in the unit
/// that argument measures.
#[derive(Clone, Copy)]
pub(crate) enum Continuation {
    /// The tool takes a cursor this layer can compute from the delivered head.
    InHead(Cursor),
    /// No argument of the tool asks for the rest back.
    ///
    /// The marker then states the omission and the recorded output, and stops: an invented
    /// `startChar=` is not a weaker pointer, it is a call the tool refuses, and the model pays a
    /// round trip to learn that.
    Unaddressable,
}

impl Continuation {
    /// The continuation of the tool that produced the body, from that tool's own schema.
    ///
    /// The tools that read on **and** whose cursor this layer can state — the argument name and
    /// the unit are both the tool's own, and the value is read off the answer:
    ///
    /// * `web.fetch` — `offset`, **bytes**, the same unit its own `truncated.nextOffset` states
    ///   (`crates/pet-tools/src/web.rs`, `WEB_FETCH_OFFSET_ARG`);
    /// * `recall` — `offset`, **bytes** of one recorded output, with the cursor in `nextOffset`
    ///   (`crates/pet-tools/src/recall.rs`);
    /// * `skill.read` — `cursor`, **bytes** into a reference file, set to a previous answer's
    ///   `nextOffset` (`crates/pet-tools/src/skills.rs`);
    /// * `fs.read` — `startLine`, a **1-based line**, with the cursor in `nextStartLine`
    ///   (`crates/pet-tools/src/lib.rs`).
    ///
    /// The two that read on through a cursor this layer must **not** restate are named
    /// explicitly below rather than left to the catch-all: their answer is a JSON envelope, and
    /// this layer never slices one — so the number in it belongs to the envelope, and a number
    /// computed here would be a number of the JSON. Both answer `Unaddressable`, the same as a
    /// tool with no cursor; what differs is *why*, and that is what their comments state.
    pub(crate) fn for_tool(tool: &str) -> Self {
        match tool {
            "web.fetch" | "recall" => Self::InHead(Cursor::bytes("offset")),
            "skill.read" => Self::InHead(Cursor::bytes("cursor")),
            "fs.read" => Self::InHead(Cursor::lines("startLine")),
            // `doc.read` pages by `startChar`/`nextStartChar` over the text it extracted, and a
            // page too large for the delivery ceiling is fitted **through** that cursor
            // (`fit_paged_envelope`), which reads the page's own `startChar`. It is 0-based, and
            // one counted from a character total would skip the character at the seam.
            "doc.read" => Self::Unaddressable,
            // `exec.run` continues at `readBack.nextStartLine`: a line of the read-back file,
            // which is what `fs.read`'s `startLine` takes. That block is inside the envelope the
            // tool wrote, so the line this layer could count is a line of escaped JSON — a
            // different file. The answer states the pointer itself, and when the answer was cut
            // short the tool's own summary puts the path and that `fs.read` call in front of the
            // bytes (`with_truncation_note`).
            "exec.run" => Self::Unaddressable,
            // Every other registered tool takes no cursor at all: `fs.list`, `fs.search`,
            // `fs.glob`, `fs.write`, `fs.edit`, `doc.replace`, `plan.update`,
            // `exec.start`/`exec.list`/`exec.stop`, `ask`, `web.search`, `skill.list`/
            // `skill.update`, and every `mcp:` tool whose own schema this build cannot read. The
            // marker says what was omitted and where the recorded output is, and claims no
            // argument — an invented one is a call the tool refuses.
            _ => Self::Unaddressable,
        }
    }

    /// `{argument}={value}`, or `None` when this tool has no cursor this layer can state.
    fn way_back(self, head: &str) -> Option<String> {
        match self {
            Self::InHead(cursor) => cursor.way_back(head),
            Self::Unaddressable => None,
        }
    }
}

/// How to read omitted characters back from the recorded blob this result came from.
#[derive(Clone, Copy)]
pub(crate) struct RecordedSource<'a> {
    pub digest: &'a str,
    /// The recorded body when its bytes are valid UTF-8. A byte offset computed on
    /// lossily decoded text does not address the original bytes, so it is `None` there.
    pub original_text: Option<&'a str>,
    /// Bytes the noise pass prepended in front of the kept lines (`note.len() + 1`), or 0.
    pub noise_prefix_bytes: usize,
}

impl RecordedSource<'_> {
    /// `(byte offset, page maxBytes)` into the recorded blob: `offset` never skips past the
    /// first omitted character, and `maxBytes` bounds the first page by the omitted span so
    /// a short hole does not fetch a full page of tail overlap.
    ///
    /// Without noise bytes prepended, `head_text.len()` is the exact byte index of the first
    /// omitted character and `original.len() - offset - tail_text.len()` is the exact omitted
    /// byte span. With a noise note prepended (and lines removed before the cut), subtracting
    /// the note length gives a lower bound on the corresponding position in the original
    /// body — removed noise lines only push the original position further forward, so
    /// forward paging from `offset` still never skips unseen bytes. Flooring to a UTF-8
    /// character boundary of the original body makes it an offset `recall` accepts.
    fn recall_window(self, head_text: &str, tail_text: &str) -> Option<(u64, u64)> {
        let original = self.original_text?;
        let mut offset = head_text
            .len()
            .saturating_sub(self.noise_prefix_bytes)
            .min(original.len());
        while !original.is_char_boundary(offset) {
            offset -= 1;
        }
        let page_cap = pet_kernel::tool_delivery::TOOL_PAGE_PAYLOAD_CONSERVATIVE_BYTES;
        let span = original
            .len()
            .saturating_sub(offset)
            .saturating_sub(tail_text.len())
            .clamp(1, page_cap) as u64;
        Some((offset as u64, span))
    }
}

/// The head and the tail of an over-long text, with the middle named instead of shown.
///
/// `limit` is the number of characters of the text itself that are delivered; the marker that
/// names the cut is added on top of it and bounded by `marker_limit`. `source` names the
/// recorded blob and how to offset into it; `continuation` is the argument the tool that
/// produced `text` takes to read on from the cut; `min_saving` refuses an elision that would
/// not pay for its own marker.
pub(crate) fn elide_ends(
    text: &str,
    limit: usize,
    continuation: Continuation,
    source: Option<RecordedSource<'_>>,
    marker_limit: usize,
    min_saving: usize,
) -> Option<String> {
    let total = text.chars().count();
    if total <= limit {
        return None;
    }
    let head =
        limit * MICRO_COMPACT_HEAD_PARTS / (MICRO_COMPACT_HEAD_PARTS + MICRO_COMPACT_TAIL_PARTS);
    let tail = limit - head;
    if total.saturating_sub(head + tail) < min_saving {
        return None;
    }
    let head_text: String = text.chars().take(head).collect();
    let tail_text: String = text.chars().skip(total - tail).collect();
    let way_back = continuation.way_back(&head_text);
    let recall_call = source.map(|source| {
        let mut arguments = serde_json::Map::new();
        arguments.insert(
            "digest".to_string(),
            Value::String(source.digest.to_string()),
        );
        if let Some((offset, max_bytes)) = source.recall_window(&head_text, &tail_text) {
            arguments.insert("maxBytes".to_string(), Value::from(max_bytes));
            arguments.insert("offset".to_string(), Value::from(offset));
        }
        let json = serde_json::to_string(&Value::Object(arguments))
            .unwrap_or_else(|_| "{\"digest\":\"\"}".to_string());
        format!("recall {json}")
    });
    let marker = elision_marker(
        head,
        tail,
        total,
        way_back.as_deref(),
        source.map(|source| source.digest),
        recall_call.as_deref(),
        marker_limit,
    );
    Some(format!("{head_text}\n[{marker}]\n{tail_text}"))
}

/// The sentence that replaces the elided middle, in the most detailed form that fits.
///
/// The shortest form still says the two things a reader must not have to guess: how much was
/// shown, and how to ask for the rest. `way_back` is the argument of *this* tool, already
/// spelled with its own number (`offset=12003`, `startLine=5001`). `recall_call` is a complete
/// `recall` invocation with the blob's digest and a UTF-8 byte offset into it: unlike a bare
/// digest it names both the model tool that can read a recorded output and the exact byte to
/// resume at, and its `"offset":N` JSON spelling never collides with a producer's `offset=`.
fn elision_marker(
    head: usize,
    tail: usize,
    total: usize,
    way_back: Option<&str>,
    pointer: Option<&str>,
    recall_call: Option<&str>,
    limit: usize,
) -> String {
    let delivered = head + tail;
    let first = head + 1;
    let last = total.saturating_sub(tail);
    let recall_read = recall_call.map(|call| format!("read omitted with {call}"));
    let rest = match (way_back, recall_read.as_deref()) {
        (Some(way_back), Some(recall_read)) => {
            Some(format!("read on from {way_back}; {recall_read}"))
        }
        (Some(way_back), None) => Some(format!("read on from {way_back}")),
        (None, Some(recall_read)) => Some(format!("no cursor argument; {recall_read}")),
        (None, None) => pointer.map(|pointer| format!("recorded output {pointer}")),
    };
    let mut candidates: Vec<String> = Vec::new();
    if let Some(rest) = &rest {
        candidates.push(format!(
            "tool output truncated: showed {delivered} of {total} characters; characters \
             {first}..={last} are not delivered; {rest}"
        ));
        candidates.push(format!(
            "tool output truncated: showed {delivered} of {total} characters; {rest}"
        ));
    }
    if let Some(way_back) = way_back {
        candidates.push(format!(
            "tool output truncated: showed {delivered} of {total} characters; read on from \
             {way_back}"
        ));
    }
    candidates.push(format!(
        "tool output truncated: showed {delivered} of {total} characters ({head} at the start, \
         {tail} at the end); characters {first}..={last} are not delivered"
    ));
    candidates.push(format!(
        "tool output truncated: showed {delivered} of {total} characters; characters \
         {first}..={last} are not delivered"
    ));
    candidates.push(format!(
        "tool output truncated: showed {delivered} of {total} characters"
    ));
    candidates
        .into_iter()
        .find(|candidate| candidate.chars().count() <= limit)
        .unwrap_or_else(|| {
            format!("tool output truncated: showed {delivered} of {total} characters")
                .chars()
                .take(limit)
                .collect()
        })
}

/// The body of a read that a later read in the same turn already replaced.
///
/// The message stays — a `tool_call` without its result is a request the endpoint rejects —
/// but it stops carrying bytes that a later record states better, and it says where they are.
pub(crate) fn superseded_stub(superseding: u64, digest: Option<&str>) -> String {
    match digest {
        Some(digest) => format!(
            "[this read's output was replaced by the later read of the same target at sequence \
             {superseding}, which states the current content; the bytes of this one are still in \
             the durable log under {digest}]"
        ),
        None => format!(
            "[this read's output was replaced by the later read of the same target at sequence \
             {superseding}, which states the current content; its bytes are still in the durable \
             log]"
        ),
    }
}

/// Which tool results a later result in the **same turn** already replaced.
///
/// Turn-local on purpose. Across a turn boundary a file may have changed, so "read twice" is
/// not "read the same thing twice"; and inside a turn, a write between the two reads makes
/// the earlier body the only record of what the file held before it — so a write to the same
/// target cancels the supersession. The actually returned file window must also agree, and a
/// process observation includes its output: the same command line can print a different result.
///
/// Results the endpoint has already seen (`sent`, by durable event id) are neither replaced
/// nor used to replace another: the request that carried them is frozen history.
pub(crate) fn superseded_reads(
    events: &[EventEnvelope],
    blobs: &dyn super::BlobReader,
    sent: &BTreeSet<&str>,
) -> BTreeMap<u64, u64> {
    let mut out: BTreeMap<u64, u64> = BTreeMap::new();
    let mut index = 0usize;
    while index < events.len() {
        let mut end = index + 1;
        while end < events.len() && events[end].category != Category::UserIntent {
            end += 1;
        }
        scan_turn(&events[index..end], blobs, sent, false, &mut out);
        index = end;
    }
    out
}

/// The supersession decision an **older build** made for these sent events, recovered from
/// its recorded events when a legacy projection carries no per-record wire decision.
///
/// This mirrors the rule before the sent boundary and semantic output fingerprint existed:
/// a verified file window was compared as before, a process compared only its command line and
/// directory, and the whole turn was scanned. It is best-effort recovery for rendering; the
/// guard still declares the legacy boundary degraded rather than claiming prefix ok.
pub(crate) fn legacy_superseded_reads(
    events: &[EventEnvelope],
    blobs: &dyn super::BlobReader,
) -> BTreeMap<u64, u64> {
    let empty: BTreeSet<&str> = BTreeSet::new();
    let mut out: BTreeMap<u64, u64> = BTreeMap::new();
    let mut index = 0usize;
    while index < events.len() {
        let mut end = index + 1;
        while end < events.len() && events[end].category != Category::UserIntent {
            end += 1;
        }
        scan_turn(&events[index..end], blobs, &empty, true, &mut out);
        index = end;
    }
    out
}

/// Coverage is taken from the durable, numbered output: an argument's line count is
/// a request, and the budget or EOF can return fewer lines. Missing blobs and older
/// unnumbered outputs cannot prove that a newer read covers the same range.
#[derive(PartialEq, Eq)]
enum FileCoverage {
    Image,
    Lines {
        start: u64,
        end: u64,
        single_truncated_digest: Option<String>,
    },
}

impl FileCoverage {
    fn from_result(payload: &Value, blobs: &dyn super::BlobReader) -> Option<Self> {
        if payload
            .get("media")
            .and_then(Value::as_array)
            .is_some_and(|facts| {
                facts
                    .iter()
                    .any(|fact| fact.get("kind").and_then(Value::as_str) == Some("image"))
            })
        {
            return Some(Self::Image);
        }
        let digest = super::reference_digest(payload, "outputRef")?;
        let bytes = blobs.read_blob(&digest)?;
        let text = std::str::from_utf8(&bytes).ok()?;
        let mut numbers = text.split('\n').map(|line| {
            let (number, _) = line.split_once('\u{2192}')?;
            number.parse::<u64>().ok().filter(|number| *number > 0)
        });
        let start = numbers.next()??;
        let mut end = start;
        for number in numbers {
            end = end.checked_add(1)?;
            if number != Some(end) {
                return None;
            }
        }
        // A truncated single-line output may stop inside the line. Without a durable
        // column cursor, identical output is sufficient proof of identical coverage.
        let single_truncated_digest = (start == end
            && payload.get("truncated") == Some(&Value::Bool(true)))
        .then_some(digest);
        Some(Self::Lines {
            start,
            end,
            single_truncated_digest,
        })
    }
}

/// A successful result inside one turn: which call it answered, and where it is recorded.
struct Read {
    sequence: u64,
    tool: String,
    target: String,
    /// What kind of thing the call named: `file`, `directory`, `process`, …
    target_kind: String,
    /// The digest of the call's arguments. For a process this is the command line, one half
    /// of the observation; its output is the other. The executable is only where it ran.
    arguments: String,
    /// The directory the command ran in, resolved by the tool before authorization. The
    /// same command line observes different files in different directories.
    effective_cwd: Option<String>,
    coverage: Option<FileCoverage>,
    /// What a non-file-window result carried, semantically: the command line alone is not a
    /// process observation, and a paged read is not the same page just because the target
    /// is the same file.
    output: Option<String>,
}

/// One call of a turn, as recorded before its result arrived.
struct Call {
    tool: String,
    target: String,
    target_kind: String,
    arguments: String,
    effective_cwd: Option<String>,
    write: bool,
    /// An execution that may change the workspace, wherever its command line points.
    state_changing_execution: bool,
}

/// Whether two results in the same turn state the same observation, so the earlier may give
/// way to the later.
///
/// Only an `fs.read` whose returned line/image window was verified ([`FileCoverage`]) uses
/// the file shortcut: a verified window is a stronger identity than its arguments. A paged
/// tool such as `doc.read` has no file coverage here — its different `startChar` pages share
/// one target file — so it must agree on both arguments and actual output. A process is
/// named by its arguments, directory and output, because the target alone is not the
/// observation: every `findstr` shares `findstr.exe`, two runs in different directories read
/// different trees, and the same command can print a different answer.
fn same_observation(earlier: &Read, later: &Read) -> bool {
    if later.tool != earlier.tool
        || later.target != earlier.target
        || later.coverage != earlier.coverage
    {
        return false;
    }
    if earlier.tool == "fs.read" && earlier.coverage.is_some() {
        return true;
    }
    if earlier.arguments.is_empty() || later.arguments != earlier.arguments {
        return false;
    }
    if earlier.target_kind == "process"
        && (earlier.effective_cwd.is_none() || later.effective_cwd != earlier.effective_cwd)
    {
        return false;
    }
    earlier.output.is_some() && later.output == earlier.output
}

/// The observation rule the build that wrote a legacy projection used. Kept separate so the
/// current rule can reject `doc.read` pages and process output differences without changing
/// what an old projection's sent events are recovered as.
fn same_observation_legacy(earlier: &Read, later: &Read) -> bool {
    if later.tool != earlier.tool
        || later.target != earlier.target
        || later.coverage != earlier.coverage
    {
        return false;
    }
    if earlier.target_kind == "file" {
        return true;
    }
    if earlier.arguments.is_empty() || later.arguments != earlier.arguments {
        return false;
    }
    if earlier.target_kind == "process" {
        return earlier.effective_cwd.is_some() && later.effective_cwd == earlier.effective_cwd;
    }
    true
}

/// The semantic fingerprint of one tool result's recorded output.
///
/// `exec.run` records a real JSON envelope whose `durationMs` changes between identical
/// runs. Every other field is preserved in the comparison, so exit status, truncation,
/// stdout/stderr and the rest still distinguish genuinely different answers. A result whose
/// blob is unavailable falls back to its durable digest, which can only prove inequality
/// less often, never erase a real difference.
fn observation_fingerprint(
    tool: &str,
    payload: &Value,
    blobs: &dyn super::BlobReader,
) -> Option<String> {
    let digest = super::reference_digest(payload, "outputRef")?;
    let Some(bytes) = blobs.read_blob(&digest) else {
        return Some(digest);
    };
    if tool == "exec.run" {
        if let Some(stable) = stable_exec_envelope(&bytes) {
            return Some(stable);
        }
    }
    Some(format!("sha256:{}", sha256_hex(&bytes)))
}

/// `exec.run`'s recorded envelope without its wall-clock duration. Returned only when the
/// bytes really are that envelope, so arbitrary text or another JSON shape keeps its raw
/// digest.
fn stable_exec_envelope(bytes: &[u8]) -> Option<String> {
    let mut value: Value = serde_json::from_slice(bytes).ok()?;
    let fields = value.as_object_mut()?;
    let is_exec_envelope = fields.contains_key("exitCode")
        && fields.contains_key("outcome")
        && fields.contains_key("stdout")
        && fields.contains_key("stderr");
    if !is_exec_envelope {
        return None;
    }
    fields.remove("durationMs");
    canonicalize(&value)
        .ok()
        .map(|text| format!("sha256:{}", sha256_hex(text.as_bytes())))
}

/// One turn's reads, and which of them a later read replaced.
fn scan_turn(
    events: &[EventEnvelope],
    blobs: &dyn super::BlobReader,
    sent: &BTreeSet<&str>,
    legacy: bool,
    out: &mut BTreeMap<u64, u64>,
) {
    let mut reads: Vec<Read> = Vec::new();
    // The calls of this turn, by operation id: a result is about the tool its own call named.
    let mut calls: BTreeMap<String, Call> = BTreeMap::new();
    // Every write call of this turn, with the target it wrote.
    let mut writes: Vec<(u64, String)> = Vec::new();
    // Execution results that can change files anywhere, so old evidence across them stays.
    let mut execution_barriers: Vec<u64> = Vec::new();
    for event in events {
        match event.category {
            Category::ToolCall => {
                let operation = super::operation_of(&event.payload);
                let tool = event
                    .payload
                    .get("toolName")
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .to_string();
                let target = event
                    .payload
                    .pointer("/target/normalizedTarget")
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .to_string();
                let effect = event
                    .payload
                    .get("effectClass")
                    .and_then(Value::as_str)
                    .unwrap_or_default();
                let write = if legacy {
                    super::is_write_legacy(&tool)
                } else {
                    super::is_write(&tool) || effect == "write"
                };
                let state_changing_execution =
                    tool == "exec.run" || tool == "exec.start" || effect == "execute";
                if write && !target.is_empty() {
                    writes.push((event.sequence, target.clone()));
                }
                if !operation.is_empty() {
                    let call = Call {
                        tool,
                        target,
                        target_kind: event
                            .payload
                            .pointer("/target/targetKind")
                            .and_then(Value::as_str)
                            .unwrap_or_default()
                            .to_string(),
                        arguments: event
                            .payload
                            .get("argumentsDigest")
                            .and_then(Value::as_str)
                            .unwrap_or_default()
                            .to_string(),
                        effective_cwd: event
                            .payload
                            .get("effectiveCwd")
                            .and_then(Value::as_str)
                            .map(str::to_string),
                        write,
                        state_changing_execution,
                    };
                    calls.insert(operation, call);
                }
            }
            Category::ToolResult => {
                let operation = super::operation_of(&event.payload);
                let outcome = event
                    .payload
                    .get("outcome")
                    .and_then(Value::as_str)
                    .unwrap_or_default();
                // The old build had no execution barrier; legacy recovery must reproduce
                // its decisions rather than applying this newer write-cancellation rule.
                if !legacy {
                    if let Some(called) = calls.get(&operation) {
                        if called.state_changing_execution && outcome != "not_started" {
                            execution_barriers.push(event.sequence);
                        }
                    }
                }
                if sent.contains(event.event_id.as_str()) {
                    continue;
                }
                let Some(call) = calls.get(&operation) else {
                    continue;
                };
                if call.write || call.tool.is_empty() || call.target.is_empty() {
                    continue;
                }
                let succeeded = event
                    .payload
                    .get("outcome")
                    .and_then(Value::as_str)
                    .is_some_and(|outcome| outcome == "succeeded");
                if !succeeded {
                    // A failure is a fact about this turn, not a stale copy of a later one.
                    continue;
                }
                let coverage = if call.tool == "fs.read" {
                    let Some(coverage) = FileCoverage::from_result(&event.payload, blobs) else {
                        continue;
                    };
                    Some(coverage)
                } else {
                    None
                };
                let output = if call.tool == "fs.read" && coverage.is_some() {
                    None
                } else {
                    observation_fingerprint(&call.tool, &event.payload, blobs)
                };
                reads.push(Read {
                    sequence: event.sequence,
                    tool: call.tool.clone(),
                    target: call.target.clone(),
                    target_kind: call.target_kind.clone(),
                    arguments: call.arguments.clone(),
                    effective_cwd: call.effective_cwd.clone(),
                    coverage,
                    output,
                });
            }
            _ => {}
        }
    }
    for (position, read) in reads.iter().enumerate() {
        let later = reads[position + 1..].iter().rev().find(|later| {
            if legacy {
                same_observation_legacy(read, later)
            } else {
                same_observation(read, later)
            }
        });
        let Some(later) = later else {
            continue;
        };
        let wrote_between = writes.iter().any(|(sequence, target)| {
            *sequence > read.sequence && *sequence < later.sequence && *target == read.target
        });
        let executed_between = execution_barriers
            .iter()
            .any(|sequence| *sequence > read.sequence && *sequence < later.sequence);
        if !wrote_between && !executed_between {
            out.insert(read.sequence, later.sequence);
        }
    }
}
