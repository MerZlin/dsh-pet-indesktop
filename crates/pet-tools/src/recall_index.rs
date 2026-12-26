//! The turn index: the branch's durable records, grouped under the message that opened them
//! and searchable by the words they hold.
//!
//! `recall` could already open a record by sequence and page a branch forward. What it could
//! not do was answer "where did this come up", so a long turn that needed one fact from twenty
//! rounds earlier had to page from the beginning of the branch — or ask the model to re-read
//! the file that produced the fact. Both spend the budget the index exists to save.
//!
//! **The index is derived, never stored.** It is a fold over [`RecallRecord`]s, which are the
//! durable log's own records as the source hands them over. There is no index file to fall out
//! of step with the log, nothing to rebuild on startup, and no restart that can lose a hit:
//! the same records always fold to the same bytes. [`TurnIndex::extend`] is the only writer,
//! and it is the same function whether the records arrive in one slice or page by page — a
//! test pins the two to byte-identical serializations.
//!
//! **A turn is the span a user message opens.** Every record after a `user_intent`, up to the
//! next one, belongs to that turn, and `turn` is its 1-based ordinal in this branch. This is
//! the segmentation a reader already uses; it is also the only one the records carry, because
//! [`RecallRecord`] does not hold the `turnId` the envelope has. `turnSequence` names the
//! record that opened the turn so a hit can be re-read with `recall sequence=…`, and a resumed
//! scan that starts mid-branch is seeded with the turn in force at its first record.
//!
//! **A search reads what the log itself says.** The indexed text is a record's summary, its
//! own text (the user's words or the model's answer) and, for a call, the tool it names. A
//! tool result's tool is attribution rather than text: it narrows `tool=` and labels the hit
//! line, and it is never matched as a word — the call that dispatched the result is where
//! that name is written. A tool result's *body* is read through the same digest gate
//! `recall digest=… offset=…` uses, in bounded windows: the index keeps the record's identity,
//! the byte offset the words were found at, and one bounded excerpt — never the body itself. A
//! body that could not be read is counted and reported, so "nothing matched" never silently
//! covers bytes the search could not look at.
//!
//! **A page continues at the first hit it did not deliver.** [`SearchCursor`] carries the
//! scan position and the last delivered hit as two separate facts: the next page rescans from
//! the record after that hit (or from the exact byte of a tool output whose scan was cut by
//! the read budget), so a hit that was scanned but not carried is found again instead of
//! being stepped over.

use pet_kernel::canonical::sha256_hex;
use serde::Serialize;

use crate::recall::{RecallRecord, RECALL_EXCERPT_CHARS};

/// How a search cursor says what it continues, so one tool can tell a log page from a search
/// page without a second argument.
pub const SEARCH_CURSOR_PREFIX: &str = "srch:";

/// The most records one search call reads before it hands back a cursor.
///
/// **Bounded by the tool's own deadline.** A branch can hold a hundred thousand records; a
/// call that reads all of them cannot answer inside the descriptor's five seconds, and a call
/// that is cut off without a cursor is the "truncated with no way to continue" shape this tool
/// must not produce. So the scan stops here, says how far it reached (`scannedThrough`,
/// `complete`), and the cursor resumes where the reader stopped. The bound limits how much one
/// answer *reads*, not what the log holds: a query that needs more continues.
pub const RECALL_SEARCH_SCAN_MAX_RECORDS: u64 = 2_000;

/// Bytes of recorded tool output one search call reads before it hands back a cursor.
///
/// **Bounded by the tool's own deadline, and never by what the branch holds.** A recorded
/// output can be megabytes; reading every body in a two-thousand-record window cannot answer
/// inside the descriptor's five seconds. So one call scans at most this many output bytes —
/// in windows that are dropped once their words have been tested — and the answer states the
/// gap (`complete=false`) with a cursor that resumes at the exact byte it stopped on. A tool
/// result the store can no longer serve is counted the same way, so a search never reports
/// "nothing matched" over bytes it did not read.
pub const RECALL_SEARCH_OUTPUT_SCAN_MAX_BYTES: u64 = 1_048_576;

/// The category whose record opens a turn.
const TURN_OPENER_CATEGORY: &str = "user_intent";

/// The category whose record carries a tool's name in its own payload.
const CALL_CATEGORY: &str = "tool_call";

/// The widest `about` a caller may submit, in characters — the same order as the other
/// handle-shaped arguments this tool accepts, so a query is a query and not a document.
pub const RECALL_SEARCH_QUERY_MAX_CHARS: usize = 512;

/// The widest search cursor a caller may send back. A cursor carries the query digest, the
/// scan positions, one flag per term, the pinned snapshot bound and the bounded output tail
/// (at most [`RECALL_SEARCH_QUERY_MAX_CHARS`] characters, UTF-8 encoded) — wider than the
/// short listing cursor limit because the tail can take several bytes per character.
pub(crate) const RECALL_SEARCH_CURSOR_MAX_CHARS: usize = 4_096;

/// One word or one quoted phrase a search requires.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct SearchTerm {
    /// Lowercased; matching is case-insensitive by construction.
    text: String,
    phrase: bool,
}

impl SearchTerm {
    pub fn text(&self) -> &str {
        &self.text
    }
}

/// What a search asked for: every term must appear, narrowed by optional tool, turn and upper
/// sequence bound.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct SearchRequest {
    terms: Vec<SearchTerm>,
    tool: Option<String>,
    turn: Option<u32>,
    to: Option<u64>,
}

impl SearchRequest {
    /// Parse `about` into terms. Whitespace separates terms; a double quote groups the words
    /// inside it into one phrase. Every term is required (AND), because a model asking about
    /// two things means both, and an OR would return the whole branch for a common word.
    pub fn parse(
        about: &str,
        tool: Option<&str>,
        turn: Option<u64>,
        to: Option<u64>,
    ) -> Result<SearchRequest, String> {
        if about.trim().is_empty() {
            return Err("about must name at least one word to look for".to_string());
        }
        if about.chars().count() > RECALL_SEARCH_QUERY_MAX_CHARS {
            return Err(format!(
                "about must be at most {RECALL_SEARCH_QUERY_MAX_CHARS} characters (got {})",
                about.chars().count()
            ));
        }
        let terms = parse_terms(about)?;
        let turn = match turn {
            Some(0) => return Err("turn starts at 1".to_string()),
            Some(turn) => Some(
                u32::try_from(turn)
                    .map_err(|_| format!("turn {turn} is larger than this log can number"))?,
            ),
            None => None,
        };
        if to == Some(0) {
            return Err("toSequence starts at 1".to_string());
        }
        Ok(SearchRequest {
            terms,
            tool: tool.map(|tool| tool.to_lowercase()),
            turn,
            to,
        })
    }

    pub fn terms(&self) -> &[SearchTerm] {
        &self.terms
    }

    pub fn tool_name(&self) -> Option<&str> {
        self.tool.as_deref()
    }

    pub fn turn(&self) -> Option<u32> {
        self.turn
    }

    pub fn to(&self) -> Option<u64> {
        self.to
    }

    /// A stable, short identity for the query. A cursor carries it so a page cannot be
    /// continued under different words — that would splice two searches into one answer.
    pub fn digest(&self) -> String {
        let mut canonical = String::new();
        for term in &self.terms {
            canonical.push_str(if term.phrase { "p:" } else { "w:" });
            canonical.push_str(&term.text);
            canonical.push('\u{1f}');
        }
        canonical.push_str("tool:");
        canonical.push_str(self.tool.as_deref().unwrap_or(""));
        canonical.push('\u{1f}');
        canonical.push_str(&format!("turn:{:?}\u{1f}", self.turn));
        canonical.push_str(&format!("to:{:?}", self.to));
        sha256_hex(canonical.as_bytes())[..12].to_string()
    }

    /// The query as an answer states it, so a reader can tell what was searched for.
    pub fn describe(&self) -> String {
        let mut text = String::new();
        for (index, term) in self.terms.iter().enumerate() {
            if index > 0 {
                text.push(' ');
            }
            if term.phrase {
                text.push('"');
                text.push_str(&term.text);
                text.push('"');
            } else {
                text.push_str(&term.text);
            }
        }
        if let Some(tool) = &self.tool {
            text.push_str(&format!(" tool={tool}"));
        }
        if let Some(turn) = self.turn {
            text.push_str(&format!(" turn={turn}"));
        }
        if let Some(to) = self.to {
            text.push_str(&format!(" toSequence={to}"));
        }
        text
    }

    pub fn matches(&self, entry: &IndexEntry) -> bool {
        self.narrows_to(entry) && self.terms_match(entry)
    }

    /// Whether a record passes the query's narrowing — tool, turn and upper sequence — with
    /// no claim about its words. A record this refuses is not worth reading its output for.
    pub fn narrows_to(&self, entry: &IndexEntry) -> bool {
        if let Some(turn) = self.turn {
            if entry.turn != turn {
                return false;
            }
        }
        if let Some(to) = self.to {
            if entry.sequence > to {
                return false;
            }
        }
        if let Some(tool) = &self.tool {
            match &entry.tool_name {
                Some(name) if name.to_lowercase() == *tool => {}
                _ => return false,
            }
        }
        true
    }

    /// Whether every term is in the record's own text, or the record's *output* was already
    /// found to hold them. The second half is set by the search's own bounded output read;
    /// the body is never copied into the index.
    pub fn terms_match(&self, entry: &IndexEntry) -> bool {
        entry.output_match.is_some()
            || self
                .terms
                .iter()
                .all(|term| entry.haystack.contains(&term.text))
    }
}

fn parse_terms(about: &str) -> Result<Vec<SearchTerm>, String> {
    let mut terms = Vec::new();
    let mut current = String::new();
    let mut in_quote = false;
    for character in about.chars() {
        match character {
            '"' if in_quote => {
                if current.trim().is_empty() {
                    return Err("about has an empty quoted phrase".to_string());
                }
                terms.push(SearchTerm {
                    text: current.trim().to_lowercase(),
                    phrase: true,
                });
                current.clear();
                in_quote = false;
            }
            '"' => {
                // `foo"bar baz"` is two terms: the word before the quote, then the phrase.
                if !current.trim().is_empty() {
                    terms.push(SearchTerm {
                        text: current.trim().to_lowercase(),
                        phrase: false,
                    });
                    current.clear();
                }
                in_quote = true;
            }
            character if character.is_whitespace() && !in_quote => {
                if !current.trim().is_empty() {
                    terms.push(SearchTerm {
                        text: current.trim().to_lowercase(),
                        phrase: false,
                    });
                }
                current.clear();
            }
            character => current.push(character),
        }
    }
    if in_quote {
        return Err("about has a quoted phrase that is never closed; close it with \"".to_string());
    }
    if !current.trim().is_empty() {
        terms.push(SearchTerm {
            text: current.trim().to_lowercase(),
            phrase: false,
        });
    }
    if terms.is_empty() {
        return Err("about must name at least one word to look for".to_string());
    }
    Ok(terms)
}

/// Where one turn's records start and end in a scanned window.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct TurnSpan {
    /// 1-based ordinal in this branch.
    pub turn: u32,
    /// The record that opened the turn, as this index saw it.
    pub opener_sequence: u64,
    pub first_sequence: u64,
    pub last_sequence: u64,
}

/// The record's recorded output held the query at this byte offset, with a bounded excerpt.
///
/// It is the *locator*, not the body: the search reads the output through its digest in
/// bounded windows, keeps this, and drops the window. A reader that wants the bytes around the
/// hit asks for `digest` at `offset`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct OutputMatch {
    pub offset: u64,
    pub preview: String,
}

/// One record as the index holds it: the identity a hit reports, and the text it is matched on.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct IndexEntry {
    pub event_id: String,
    pub sequence: u64,
    pub turn: u32,
    pub turn_sequence: u64,
    pub category: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tool_name: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub output_digest: Option<String>,
    pub summary: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub text: Option<String>,
    /// Set when the record's recorded output — not its own text — held the query.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub output_match: Option<OutputMatch>,
    /// Lowercased summary, text and tool name — the bytes a query is matched against.
    pub haystack: String,
}

impl IndexEntry {
    fn new(record: &RecallRecord, turn: u32, turn_sequence: u64) -> IndexEntry {
        let mut haystack = record.summary.to_lowercase();
        if let Some(text) = &record.text {
            haystack.push('\n');
            haystack.push_str(&text.to_lowercase());
        }
        // A call's own payload names its tool, so that name is part of what the call says and
        // is matched like any other word. A result's name is resolved *from that call*: it is
        // the `tool=` narrowing and the line's attribution, not the result's own text, so a
        // query without `tool` matches exactly the bytes it matched before the name existed.
        if let Some(tool) = &record.tool_name {
            if record.category == CALL_CATEGORY {
                haystack.push('\n');
                haystack.push_str(&tool.to_lowercase());
            }
        }
        IndexEntry {
            event_id: record.event_id.clone(),
            sequence: record.sequence,
            turn,
            turn_sequence,
            category: record.category.clone(),
            tool_name: record.tool_name.clone(),
            output_digest: record.output_digest.clone(),
            summary: record.summary.clone(),
            text: record.text.clone(),
            output_match: None,
            haystack,
        }
    }
}

/// The branch's records, folded into turns.
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct TurnIndex {
    spans: Vec<TurnSpan>,
    entries: Vec<IndexEntry>,
    /// The turn in force after the last record absorbed; `None` before the first.
    current_turn: Option<u32>,
    /// The record that opened [`TurnIndex::current_turn`], when this index saw it.
    current_opener: Option<u64>,
}

impl TurnIndex {
    pub fn new() -> TurnIndex {
        TurnIndex::default()
    }

    /// An index that starts mid-branch, with `turn` already in force and `opener` the record
    /// that opened it.
    ///
    /// A resumed scan cannot see the message that opened the turn before its first record, so
    /// the caller states the turn it was in *and* its opener. Without the opener, a hit on a
    /// resumed page would name its own sequence as the opener and differ from the same hit on
    /// a page that started at sequence 1 — the page size would change the answer.
    pub fn resumed(turn: u32, opener: u64) -> TurnIndex {
        TurnIndex {
            spans: Vec::new(),
            entries: Vec::new(),
            current_turn: (turn > 0).then_some(turn),
            current_opener: (turn > 0).then_some(opener),
        }
    }

    pub fn spans(&self) -> &[TurnSpan] {
        &self.spans
    }

    pub fn last_sequence(&self) -> Option<u64> {
        self.entries.last().map(|entry| entry.sequence)
    }

    /// The turn the last absorbed record belongs to.
    pub fn last_turn(&self) -> Option<u32> {
        self.current_turn
    }

    /// Absorb records in sequence order.
    ///
    /// A record at or below the last sequence seen is skipped: a retried page must not grow
    /// the index twice, and a branch never rewinds a sequence. That makes `extend` idempotent
    /// per record, which is what lets a cursor re-read the tail of its window to find the hits
    /// a full page did not carry.
    pub fn extend(&mut self, records: &[RecallRecord]) {
        for record in records {
            self.absorb(record);
        }
    }

    /// Absorb one record; `false` when it was already at or below the last sequence seen.
    ///
    /// The search reads its window one record at a time — it must test that record's own text
    /// and, only if that misses, its recorded output — and the turn numbering has to be final
    /// before either test. Absorbing one record at a time gives it that ordering; folding in
    /// slices is the same function, which is why both produce the same bytes.
    pub fn absorb(&mut self, record: &RecallRecord) -> bool {
        if let Some(last) = self.last_sequence() {
            if record.sequence <= last {
                return false;
            }
        }
        let opens = record.category == TURN_OPENER_CATEGORY;
        let turn = match self.current_turn {
            None => {
                self.current_turn = Some(1);
                self.current_opener = Some(record.sequence);
                1
            }
            Some(current) if opens => {
                let next = current.saturating_add(1);
                self.current_turn = Some(next);
                self.current_opener = Some(record.sequence);
                next
            }
            Some(current) => current,
        };
        let turn_sequence = self.current_opener.unwrap_or(record.sequence);
        self.entries
            .push(IndexEntry::new(record, turn, turn_sequence));
        match self.spans.last_mut() {
            Some(span) if span.turn == turn => span.last_sequence = record.sequence,
            _ => self.spans.push(TurnSpan {
                turn,
                opener_sequence: turn_sequence,
                first_sequence: record.sequence,
                last_sequence: record.sequence,
            }),
        }
        true
    }

    /// The entry just absorbed.
    pub fn last_entry(&self) -> Option<&IndexEntry> {
        self.entries.last()
    }

    /// The entry at `sequence`, if this scan absorbed it.
    pub fn entry(&self, sequence: u64) -> Option<&IndexEntry> {
        self.entries
            .binary_search_by_key(&sequence, |entry| entry.sequence)
            .ok()
            .map(|index| &self.entries[index])
    }

    /// The last entry strictly before `sequence`.
    pub fn entry_before(&self, sequence: u64) -> Option<&IndexEntry> {
        let index = match self
            .entries
            .binary_search_by_key(&sequence, |entry| entry.sequence)
        {
            Ok(index) | Err(index) => index,
        };
        index.checked_sub(1).map(|index| &self.entries[index])
    }

    /// Record that this record's *output* held the query, at `offset`, with `preview`.
    ///
    /// Only the locator and the excerpt are kept; the window they were read from is dropped
    /// by the caller as soon as it has been tested.
    pub fn attach_output_match(&mut self, sequence: u64, offset: u64, preview: String) -> bool {
        let Ok(index) = self
            .entries
            .binary_search_by_key(&sequence, |entry| entry.sequence)
        else {
            return false;
        };
        self.entries[index].output_match = Some(OutputMatch { offset, preview });
        true
    }

    /// Every match after `after_sequence`, in sequence order — the order the log is in, so a
    /// page boundary is a sequence and taking the next page cannot reorder what remains.
    pub fn hits(&self, request: &SearchRequest, after_sequence: u64) -> Vec<SearchHit> {
        self.entries
            .iter()
            .filter(|entry| entry.sequence > after_sequence)
            .filter(|entry| request.matches(entry))
            .map(|entry| SearchHit::new(entry, request))
            .collect()
    }
}

/// One located match: where it is, which turn holds it, and the fragment the query landed on.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct SearchHit {
    pub event_id: String,
    pub sequence: u64,
    pub turn: u32,
    pub turn_sequence: u64,
    pub category: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tool_name: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub output_digest: Option<String>,
    /// Where in the recorded output the words were found, when that is what matched.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub output_offset: Option<u64>,
    pub preview: String,
}

impl SearchHit {
    fn new(entry: &IndexEntry, request: &SearchRequest) -> SearchHit {
        let (output_offset, preview) = match &entry.output_match {
            Some(found) => (Some(found.offset), found.preview.clone()),
            None => (None, preview(entry, request)),
        };
        SearchHit {
            event_id: entry.event_id.clone(),
            sequence: entry.sequence,
            turn: entry.turn,
            turn_sequence: entry.turn_sequence,
            category: entry.category.clone(),
            tool_name: entry.tool_name.clone(),
            output_digest: entry.output_digest.clone(),
            output_offset,
            preview,
        }
    }

    /// One answer line: the turn and sequence a reader can open it with, then the fragment.
    pub fn line(&self) -> String {
        let mut line = format!(
            "T{} #{} {} · {}",
            self.turn, self.sequence, self.category, self.preview
        );
        if let Some(tool) = &self.tool_name {
            line.push_str(&format!(" [{tool}]"));
        }
        line.push_str(&format!(" — id={}", self.event_id));
        if let Some(digest) = &self.output_digest {
            line.push_str(&format!(" output={digest}"));
            if let Some(offset) = self.output_offset {
                line.push_str(&format!(
                    " offset={offset} (recall digest={digest} offset={offset})"
                ));
            }
        }
        line
    }
}

/// The fragment around the first term, bounded by the excerpt width every recall line uses.
///
/// A window centred on the match is what makes a hit readable: the head of a long answer says
/// nothing about why it matched. The window is cut by characters, and a lowered copy that is
/// not the same byte length as the original falls back to the head rather than risk slicing
/// the record at an offset that no longer names the same place.
fn preview(entry: &IndexEntry, request: &SearchRequest) -> String {
    let composed = match &entry.text {
        Some(text) if !text.is_empty() => format!("{}\n{}", entry.summary, text),
        _ => entry.summary.clone(),
    };
    let lowered = composed.to_lowercase();
    if lowered.len() != composed.len() {
        return head(&composed);
    }
    let offset = request
        .terms
        .iter()
        .filter_map(|term| lowered.find(&term.text))
        .min();
    let Some(offset) = offset else {
        return head(&composed);
    };
    excerpt_around(&composed, offset)
}

/// The excerpt around the first of `terms` present in `lowered`, for a reader that already
/// knows the text matches. A lowered copy whose byte length differs cannot be mapped back to
/// the original, so the head is shown instead of slicing at a meaningless offset.
pub(crate) fn excerpt_around_terms(text: &str, lowered: &str, terms: &[SearchTerm]) -> String {
    if lowered.len() != text.len() {
        return head(text);
    }
    match terms
        .iter()
        .filter_map(|term| lowered.find(&term.text))
        .min()
    {
        Some(offset) => excerpt_around(text, offset),
        None => head(text),
    }
}

pub(crate) fn excerpt_around(composed: &str, offset: usize) -> String {
    let before = composed
        .char_indices()
        .take_while(|(index, _)| *index < offset)
        .count();
    let total = composed.chars().count();
    let start = before.saturating_sub(RECALL_EXCERPT_CHARS / 3);
    let taken = total.saturating_sub(start).min(RECALL_EXCERPT_CHARS);
    let mut excerpt: String = composed.chars().skip(start).take(taken).collect();
    if start > 0 {
        excerpt.insert(0, '…');
    }
    if start + taken < total {
        excerpt.push('…');
    }
    excerpt
}

fn head(text: &str) -> String {
    let mut excerpt: String = text.chars().take(RECALL_EXCERPT_CHARS).collect();
    if text.chars().count() > RECALL_EXCERPT_CHARS {
        excerpt.push('…');
    }
    excerpt
}

/// The position a search page continues from.
///
/// Two positions, kept apart, because conflating them is how a page loses a hit:
///
/// * `from` — the record the next page starts reading.
/// * `output_offset` — when `from`'s recorded output was only partly read, the exact byte the
///   next page resumes at (0 for a record that was not started).
/// * `after` — the sequence of the last hit the reader was *shown*. Every hit at or below it
///   is already delivered, so a rescan of the same records can never repeat one.
///
/// When a page carries fewer hits than it scanned, `from` is the record after the last shown
/// hit — never the end of the scan — so the hits that were scanned but not carried are read
/// again instead of being stepped over. It also carries the query digest (so a page cannot be
/// continued under other words) and the turn in force before `from`, with its opener, so turn
/// numbers and `turnSequence` agree with a single fold from sequence 1.
///
/// `output_seen` is the other half of a cut body read. A query is an AND over the words, and a
/// record's body can be longer than one call may read: the terms found in the windows already
/// read are stated here, so the continuation resumes the AND from them. Without it, a term that
/// appeared only once, in a window the previous page read, is never seen again and a hit deep in
/// the body stays unfound. Empty when no body read was cut — the flags are only meaningful for
/// the record `from` names, at `output_offset`.
///
/// `output_carry` keeps the tail of the last window read, so a term *straddling* the byte the
/// cut fell on is still matched when the continuation prefixes that tail to its next window.
/// `range_capped` records whether the traversal's upper bound came from the caller's
/// `toSequence` before the snapshot ended (`Some(false)` means the pinned snapshot/branch end;
/// `None` is an unrecorded/legacy origin, encoded as `n` when trailing fields are written so
/// `output_carry` is never dropped for an unknown origin).
/// `snapshot_bound` is the first request's snapshot upper bound used for pairing, when known.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct SearchCursor {
    pub digest: String,
    pub from: u64,
    pub output_offset: u64,
    pub after: u64,
    pub turn_before: u32,
    pub opener_before: u64,
    /// One flag per query term, in query order: found in the windows already read.
    pub output_seen: Vec<bool>,
    /// Snapshot upper sequence bound the traversal's first page pinned (`0` in the wire format
    /// for an unbounded legacy cursor). Absent on cursors issued before this field existed.
    pub scan_to: Option<u64>,
    /// Tail of the recorded output read before `output_offset`, bounded by the query width.
    pub output_carry: String,
    /// Whether the scan's upper bound was the caller's `toSequence` before the snapshot ended.
    pub range_capped: Option<bool>,
    /// First request's snapshot bound for call/result pairing on continuation pages.
    pub snapshot_bound: Option<u64>,
}

impl SearchCursor {
    pub fn format(&self) -> String {
        let seen: String = self
            .output_seen
            .iter()
            .map(|found| if *found { '1' } else { '0' })
            .collect();
        let mut cursor = format!(
            "{SEARCH_CURSOR_PREFIX}{}:{}:{}:{}:{}:{}:{}:{}",
            self.digest,
            self.from,
            self.output_offset,
            self.after,
            self.turn_before,
            self.opener_before,
            seen,
            self.scan_to.unwrap_or(0)
        );
        if self.range_capped.is_some()
            || !self.output_carry.is_empty()
            || self.snapshot_bound.is_some()
        {
            cursor.push(':');
            if !self.output_carry.is_empty() {
                cursor.push_str(&pet_kernel::base64::encode(self.output_carry.as_bytes()));
            }
            cursor.push(':');
            cursor.push(match self.range_capped {
                Some(true) => '1',
                Some(false) => '0',
                None => 'n',
            });
            if let Some(snapshot_bound) = self.snapshot_bound {
                cursor.push(':');
                cursor.push_str(&snapshot_bound.to_string());
            }
        }
        cursor
    }

    pub fn looks_like_search(cursor: &str) -> bool {
        cursor.starts_with(SEARCH_CURSOR_PREFIX)
    }

    pub fn parse(cursor: &str) -> Result<SearchCursor, String> {
        let rest = cursor
            .strip_prefix(SEARCH_CURSOR_PREFIX)
            .ok_or_else(|| format!("{cursor:?} is not a search cursor"))?;
        let mut parts = rest.split(':');
        let digest = parts.next().unwrap_or_default();
        let from = parts.next().and_then(|value| value.parse::<u64>().ok());
        let output_offset = parts.next().and_then(|value| value.parse::<u64>().ok());
        let after = parts.next().and_then(|value| value.parse::<u64>().ok());
        let turn_before = parts.next().and_then(|value| value.parse::<u32>().ok());
        let opener_before = parts.next().and_then(|value| value.parse::<u64>().ok());
        let (Some(from), Some(output_offset), Some(after), Some(turn_before), Some(opener_before)) =
            (from, output_offset, after, turn_before, opener_before)
        else {
            return Err(format!("{cursor:?} is not a search cursor"));
        };
        let output_seen = match parts.next() {
            Some(bits) if bits.chars().all(|character| matches!(character, '0' | '1')) => {
                bits.chars().map(|character| character == '1').collect()
            }
            Some(_) => return Err(format!("{cursor:?} is not a search cursor")),
            None => Vec::new(),
        };
        let scan_to = match parts.next() {
            None | Some("0") => None,
            Some(value) => match value.parse::<u64>() {
                Ok(bound) if bound > 0 => Some(bound),
                _ => return Err(format!("{cursor:?} is not a search cursor")),
            },
        };
        let (output_carry, range_capped, snapshot_bound) = match parts.next() {
            None => (String::new(), None, None),
            Some(encoded) => {
                let carry = if encoded.is_empty() {
                    String::new()
                } else {
                    let bytes = pet_kernel::base64::decode(encoded)
                        .map_err(|_| format!("{cursor:?} is not a search cursor"))?;
                    let text = String::from_utf8(bytes)
                        .map_err(|_| format!("{cursor:?} is not a search cursor"))?;
                    if text.chars().count() > RECALL_SEARCH_QUERY_MAX_CHARS {
                        return Err(format!("{cursor:?} is not a search cursor"));
                    }
                    text
                };
                let range_capped = match parts.next() {
                    Some("1") => Some(true),
                    Some("0") => Some(false),
                    Some("n") => None,
                    _ => return Err(format!("{cursor:?} is not a search cursor")),
                };
                let snapshot_bound = match parts.next() {
                    None => None,
                    Some(value) => Some(
                        value
                            .parse::<u64>()
                            .map_err(|_| format!("{cursor:?} is not a search cursor"))?,
                    ),
                };
                (carry, range_capped, snapshot_bound)
            }
        };
        if parts.next().is_some()
            || digest.len() != 12
            || !digest
                .chars()
                .all(|character| character.is_ascii_hexdigit())
            || from == 0
            || (turn_before == 0 && opener_before != 0)
        {
            return Err(format!("{cursor:?} is not a search cursor"));
        }
        Ok(SearchCursor {
            digest: digest.to_string(),
            from,
            output_offset,
            after,
            turn_before,
            opener_before,
            output_seen,
            scan_to,
            output_carry,
            range_capped,
            snapshot_bound,
        })
    }
}
