//! The `recall` tool's data source, on the harness's own store (X10 / A06).
//!
//! `pet-tools` implements the tool but holds no store handle, and `pet-tools -> pet-store`
//! is not an edge this architecture allows. The harness already depends on both, so the
//! source lives here: [`StoreRecall`] answers a [`RecallQuery`] out of the branch the turn
//! is running in, and nothing else.
//!
//! Four rules, because each one is a way this could go wrong:
//!
//! * **Only visible history is read, at lineage positions.** Sequence, range and search
//!   walk the branch's `branch_visibility` segments — the same fork chain, cuts, retention
//!   floor and history boundary every lane read uses — and report each record at its lineage
//!   position (`offset + sequence`, the coordinate `Store::canonical_history` states), so an
//!   inherited pre-cut record and the fork's own records share one flat log. Each row is read
//!   through [`Store::read_visible_events`], so unpublished, cleared and pruned rows are not
//!   history; only the segments overlapping the requested range are read, in bounded chunks,
//!   and at most `limit + 1` qualifying rows are collected. An id read through the raw writer
//!   lookup is served only after the same visible row is confirmed on its branch (and, for an
//!   ancestor, inside the caller's lineage cut). A record a turn has not settled or the user
//!   cleared is not something the model may quote back to itself.
//! * **The default view is the model-visible history before this request.** Listing and search
//!   return only the categories the prompt renders ([`Category::reaches_model_history`]), skip
//!   empty `model_message`s and the recall tool's own call/result (explicit handles and
//!   `search tool=recall` remain the audit paths). Filtering happens before `limit + 1` is
//!   counted, so a page never skips intervening history. The upper bound is anchored before the
//!   request that issued the call — resolved from the identity's operation id — rather than the
//!   live tail at execute time, which already contains the caller's own published records; a
//!   synthetic operation with no durable `tool_call` keeps the live-end fallback.
//! * **A digest is read through the same gate `blob.read` uses, scoped to the branch.**
//!   [`Store::read_referenced_blob_in_scope`] takes the read lease first, then checks that at
//!   least one record visible in the caller's lineage segments references the digest, and only
//!   then reads the bytes: retention cannot take the bytes away between the check and the read,
//!   and a reference from another session, a fork cut, a clear boundary or a pruned row does
//!   not open the digest. Bytes no visible record in scope references are refused, never served
//!   from the raw blob table.
//! * **A page says how to continue.** Its cursor carries the next sequence and the range's
//!   upper bound — the caller's `toSequence` capped by the request anchor, or the anchor when
//!   an unbounded listing starts — so later pages continue the same snapshot rather than the
//!   live tail; an empty or terminal page says the history as of this request has ended.

use std::collections::BTreeMap;
use std::sync::Arc;

use serde_json::Value;

use pet_kernel::event::{Category, ErrorClass, EventEnvelope};
use pet_store::{BranchVisibility, ReferencedBlob, Store, StoreError};
use pet_tools::{
    RecallAnswer, RecallFault, RecallQuery, RecallRecord, RecallScope, RecallSource, RECALL_TOOL,
};

use crate::task_messages::{GUIDANCE_EVENT_KIND, RESPONSE_EVENT_KIND};

/// How many visible rows one filtered read asks for at a time while filling a page.
///
/// Engine plumbing (transitions, permission decisions, projections) outnumbers model-visible
/// history several times over, so a page of qualifying records may span several chunks. The
/// read stays bounded: it never materialises more than the chunk it is testing, and the chunk
/// is kept small so a dense model-visible page does not decode rows it never uses.
const RANGE_CHUNK_ROWS: u64 = 16;

/// Initial forward window when looking for a call's allowed answer before the snapshot's
/// pairing bound. A neighbouring result sits in the first two rows; only calls with engine
/// plumbing in between widen the next window (doubling, capped at `PAIR_WINDOW_MAX`).
const PAIR_ANSWER_FIRST_WINDOW: u64 = 2;
const PAIR_WINDOW_MAX: u64 = 32;

/// Window for walking the rows between a result and its call (round boundary / duplicate
/// result checks).
const PAIR_GAP_WINDOW: u64 = 8;

/// Initial backward window and growth factor for finding a result's call. Windows are
/// non-overlapping so a widening search never decodes the same rows twice.
const RESULT_CALL_FIRST_WINDOW: u64 = 8;
const RESULT_CALL_WINDOW_FACTOR: u64 = 4;

/// How far back the caller-request anchor looks for this call's `tool_call` and the
/// `model_message` that issued it. Both sit a handful of rows above the execute point; the
/// cap only guards a synthetic store whose operation was never recorded.
const CALLER_ANCHOR_LOOKBACK_MAX: u64 = 2048;

/// Whether a `model_message` carries any text the prompt projection renders.
///
/// The prompt renders `kind=text` blocks only; a message whose only blocks are empty text
/// or tool-use/reasoning placeholders is skipped there and is not history here either.
fn model_message_has_text(event: &EventEnvelope) -> bool {
    event
        .payload
        .get("blocks")
        .and_then(Value::as_array)
        .is_some_and(|blocks| {
            blocks.iter().any(|block| {
                block.get("kind").and_then(Value::as_str) == Some("text")
                    && block
                        .get("text")
                        .and_then(Value::as_str)
                        .is_some_and(|text| !text.is_empty())
            })
        })
}

/// Whether a record belongs in the default model-visible history view.
///
/// This is the category/text/self part of the prompt's own projection
/// ([`Category::reaches_model_history`]). The range view additionally applies the same-round
/// call/result pairing before calling a record model-visible. Explicit handles
/// (`id`/`sequence`/`digest`) and `search tool=recall` remain audit paths.
fn default_history_visible(
    event: &EventEnvelope,
    record: &RecallRecord,
    include_self: bool,
) -> bool {
    if !event.category.reaches_model_history() {
        return false;
    }
    if event.category == Category::ModelMessage && !model_message_has_text(event) {
        return false;
    }
    if !include_self && record.tool_name.as_deref() == Some(RECALL_TOOL) {
        return false;
    }
    true
}

/// Cap a caller-requested upper bound by the anchor for this request.
fn cap_upper_bound(bound: Option<u64>, to: Option<u64>) -> Option<u64> {
    match (to, bound) {
        (Some(to), Some(bound)) => Some(to.min(bound)),
        (Some(to), None) => Some(to),
        (None, bound) => bound,
    }
}

/// One segment of a branch's visible lineage, with the offset that turns its own
/// branch-local sequence into the lineage position `canonical_history` reports.
#[derive(Clone, Debug, PartialEq, Eq)]
struct LineageSpan {
    branch_id: String,
    retained_from: u64,
    last_sequence: u64,
    records: u64,
    offset: u64,
}

impl LineageSpan {
    fn contains_raw(&self, sequence: u64) -> bool {
        self.records > 0 && sequence >= self.retained_from && sequence <= self.last_sequence
    }

    fn position_of(&self, sequence: u64) -> Option<u64> {
        if !self.contains_raw(sequence) {
            return None;
        }
        Some(self.offset.saturating_add(sequence))
    }

    fn raw_at(&self, position: u64) -> Option<u64> {
        if self.records == 0 || position < self.start_position() || position > self.end_position() {
            return None;
        }
        Some(position - self.offset)
    }

    fn start_position(&self) -> u64 {
        self.offset.saturating_add(self.retained_from)
    }

    fn end_position(&self) -> u64 {
        self.offset.saturating_add(self.last_sequence)
    }
}

/// The lineage segments of `visibility`, root first, each tagged with its offsets.
///
/// This is the same projection `Store::canonical_history` applies to a branch's
/// `LineageSegment`s: a segment's records sit at `offset + sequence`, and the next
/// segment's offset advances by the previous segment's last sequence. The spans come
/// from `Store::branch_visibility`, which resolves the fork chain, cuts, retention floor
/// and history boundary the same way every lane read does, so recall keeps no second
/// copy of the fork rules.
fn lineage_spans(visibility: &BranchVisibility) -> Vec<LineageSpan> {
    let mut offset = 0u64;
    visibility
        .segments
        .iter()
        .map(|segment| {
            let span = LineageSpan {
                branch_id: segment.branch_id.clone(),
                retained_from: segment.retained_from,
                last_sequence: segment.last_sequence,
                records: segment.records,
                offset,
            };
            offset = offset.saturating_add(segment.last_sequence);
            span
        })
        .collect()
}

#[derive(Clone, Copy)]
struct RangePageSpec {
    from: u64,
    to: Option<u64>,
    limit: u64,
    pairing_bound: Option<u64>,
    range_capped: Option<bool>,
}

struct CursorRange {
    from: u64,
    to: Option<u64>,
    range_capped: Option<bool>,
    snapshot: Option<u64>,
}

/// One durable log, read through the scope the calling turn belongs to.
pub struct StoreRecall {
    store: Store,
}

impl StoreRecall {
    pub fn new(store: Store) -> StoreRecall {
        StoreRecall { store }
    }

    pub fn into_source(self) -> Arc<dyn RecallSource> {
        Arc::new(self)
    }

    fn fault(error: StoreError) -> RecallFault {
        // A store error is not "nothing is there": the model must be able to tell a
        // failure to read from a record that does not exist, or it will conclude the log
        // is empty and answer from memory.
        RecallFault::unavailable(format!("recall: the log could not be read: {error}"))
    }

    fn not_in_scope(&self, scope: &RecallScope, what: &str) -> RecallFault {
        RecallFault::not_found(format!(
            "recall: no record of {} in {}; this tool reads one branch and does not search \
             the others",
            what,
            scope.label()
        ))
    }

    fn outside_scope(&self, scope: &RecallScope, event: &EventEnvelope, id: &str) -> RecallFault {
        RecallFault {
            class: ErrorClass::ExternalError,
            message: format!(
                "recall: record {id} from {}/{} is outside {}; this tool reads one branch \
                 and the branches it inherits through a fork, and refuses the rest",
                event.identity.session_id,
                event.identity.branch_id,
                scope.label()
            ),
        }
    }

    fn digest_not_referenced(&self, scope: &RecallScope, digest: &str) -> RecallFault {
        RecallFault::not_found(format!(
            "recall: no record of {} references {digest} any more, so its bytes are \
             not reachable from this branch",
            scope.label()
        ))
    }

    /// The branch's lineage segments in lineage coordinates, from the store's own
    /// visibility projection.
    fn visibility_spans(&self, scope: &RecallScope) -> Result<Vec<LineageSpan>, RecallFault> {
        let visibility = self
            .store
            .branch_visibility(&scope.session_id, &scope.branch_id)
            .map_err(StoreRecall::fault)?;
        Ok(lineage_spans(&visibility))
    }

    /// The lineage position of a visible lineage event from `read_recent_visible_events_of_categories`.
    fn lineage_position(spans: &[LineageSpan], event: &EventEnvelope) -> Option<u64> {
        spans
            .iter()
            .find(|span| span.branch_id == event.identity.branch_id)
            .and_then(|span| span.position_of(event.sequence))
    }

    /// The upper bound of the history readable by this call: before the request that issued
    /// it.
    ///
    /// The engine publishes a call's `tool_call` and its intent/permission/authorized/started
    /// records *before* the tool executes, so the live tail at execute time already contains
    /// the caller. The anchor resolves this call's `tool_call` by the identity's operation id
    /// and stops before the nearest preceding `model_message` — the request that issued the
    /// call — so neither the current call nor any sibling call of the same request is history.
    /// Both lookups filter by category in SQL (`read_recent_visible_events_of_categories`)
    /// instead of decoding fixed 64-row blocks of unrelated rows, so a synthetic operation
    /// with no `tool_call` costs one empty `tool_call` query rather than a 2048-row backscan.
    /// A context with no operation, or one whose operation is not on this branch (unit fakes,
    /// direct source calls), keeps the live-end fallback explicitly.
    fn caller_boundary(
        &self,
        scope: &RecallScope,
        spans: &[LineageSpan],
        live_end: u64,
    ) -> Result<u64, RecallFault> {
        let Some(operation_id) = scope.operation_id.as_deref() else {
            return Ok(live_end);
        };
        let mut before_row_id = None;
        let mut scanned_calls = 0u64;
        let call_position = loop {
            let page_size = if before_row_id.is_none() { 4 } else { 64 };
            let page = self
                .store
                .read_recent_visible_events_of_categories(
                    &scope.session_id,
                    &scope.branch_id,
                    &[Category::ToolCall],
                    before_row_id,
                    page_size,
                )
                .map_err(StoreRecall::fault)?;
            if page.events.is_empty() {
                break None;
            }
            let mut found = None;
            for event in &page.events {
                scanned_calls = scanned_calls.saturating_add(1);
                let Some(position) = Self::lineage_position(spans, event) else {
                    continue;
                };
                if position > live_end {
                    continue;
                }
                if event.payload.get("operationId").and_then(Value::as_str) == Some(operation_id) {
                    found = Some(position);
                    break;
                }
            }
            if found.is_some() {
                break found;
            }
            match page.next_before_row_id {
                Some(next) if scanned_calls < CALLER_ANCHOR_LOOKBACK_MAX => {
                    before_row_id = Some(next);
                }
                _ => break None,
            }
        };
        let Some(call_position) = call_position else {
            return Ok(live_end);
        };
        let mut before_row_id = None;
        let mut scanned_messages = 0u64;
        loop {
            let page = self
                .store
                .read_recent_visible_events_of_categories(
                    &scope.session_id,
                    &scope.branch_id,
                    &[Category::ModelMessage],
                    before_row_id,
                    16,
                )
                .map_err(StoreRecall::fault)?;
            if page.events.is_empty() {
                break;
            }
            // Pages arrive newest first in lineage order, so the first message below the
            // call's position is the nearest preceding model_message.
            for event in &page.events {
                scanned_messages = scanned_messages.saturating_add(1);
                if let Some(position) = Self::lineage_position(spans, event) {
                    if position < call_position {
                        return Ok(position.saturating_sub(1));
                    }
                }
            }
            match page.next_before_row_id {
                Some(next) if scanned_messages < CALLER_ANCHOR_LOOKBACK_MAX => {
                    before_row_id = Some(next);
                }
                _ => break,
            }
        }
        Ok(call_position.saturating_sub(1))
    }

    /// Whether `event_id` at `sequence` is a visible row of `branch_id`.
    fn visible_on_branch(
        &self,
        session_id: &str,
        branch_id: &str,
        sequence: u64,
        event_id: &str,
    ) -> Result<bool, StoreError> {
        let events = self
            .store
            .read_visible_events(session_id, branch_id, sequence, 1)?;
        Ok(events
            .first()
            .is_some_and(|event| event.sequence == sequence && event.event_id == event_id))
    }

    /// Batch equivalent of `visible_on_branch` for `checks` (`sequence`, `event_id`) pairs on
    /// one branch: nearby sequences share one bounded window read instead of a SQL read each.
    fn visible_batch_on_branch(
        &self,
        session_id: &str,
        branch_id: &str,
        checks: &[(u64, &str)],
    ) -> Result<Vec<bool>, StoreError> {
        let mut ordered: Vec<(usize, u64, &str)> = checks
            .iter()
            .enumerate()
            .map(|(index, (sequence, event_id))| (index, *sequence, *event_id))
            .collect();
        ordered.sort_by_key(|(_, sequence, _)| *sequence);
        let mut out = vec![false; checks.len()];
        let mut cursor = 0usize;
        while cursor < ordered.len() {
            let start_seq = ordered[cursor].1;
            let mut end_seq = start_seq;
            let mut last = cursor;
            while last + 1 < ordered.len() {
                let next_seq = ordered[last + 1].1;
                if next_seq.saturating_sub(start_seq) >= 32 {
                    break;
                }
                end_seq = next_seq;
                last += 1;
            }
            end_seq = end_seq.max(ordered[last].1);
            let take = (end_seq.saturating_sub(start_seq).saturating_add(1)).min(64) as u32;
            let rows = self
                .store
                .read_visible_events(session_id, branch_id, start_seq, take)?;
            let mut row_index = 0usize;
            for (index, sequence, event_id) in &ordered[cursor..=last] {
                while row_index < rows.len() && rows[row_index].sequence < *sequence {
                    row_index += 1;
                }
                if rows
                    .get(row_index)
                    .is_some_and(|row| row.sequence == *sequence && &row.event_id == event_id)
                {
                    out[*index] = true;
                }
            }
            cursor = last + 1;
        }
        Ok(out)
    }

    /// Prompt projection drops an unanswered call, a result whose call cannot be replayed,
    /// and every late or unknown result. Recall applies that same round boundary instead of
    /// presenting audit-only rows as conversation the model actually saw.
    fn prompt_pair_visible(
        &self,
        event: &EventEnvelope,
        pair_raw_to: u64,
        chunk: &[EventEnvelope],
        chunk_exhausted: bool,
        dispatched: &mut Dispatched,
    ) -> Result<bool, RecallFault> {
        match event.category {
            Category::ToolCall => dispatched
                .call_has_visible_answer(&self.store, event, pair_raw_to, chunk, chunk_exhausted)
                .map_err(StoreRecall::fault),
            Category::ToolResult => {
                if !pet_kernel::event::tool_result_allowed_into_history(&event.payload) {
                    return Ok(false);
                }
                dispatched
                    .result_has_visible_call(&self.store, event, chunk, chunk_exhausted)
                    .map_err(StoreRecall::fault)
            }
            _ => Ok(true),
        }
    }

    /// One record, as the tool may report it, at its lineage position.
    ///
    /// A tool result is named by the call that dispatched it (see [`Dispatched`]); its summary,
    /// output digest and scope stay the facts this read already reported.
    fn record(
        &self,
        event: &EventEnvelope,
        position: u64,
        dispatched: &mut Dispatched,
    ) -> Result<RecallRecord, RecallFault> {
        let payload = &event.payload;
        dispatched.absorb(event);
        Ok(RecallRecord {
            event_id: event.event_id.clone(),
            sequence: position,
            category: category_name(event.category).to_string(),
            session_id: event.identity.session_id.clone(),
            branch_id: event.identity.branch_id.clone(),
            summary: describe(event),
            text: self.text_of(event),
            tool_name: self.tool_of(event, dispatched)?,
            output_digest: payload
                .get("outputDigest")
                .and_then(Value::as_str)
                .map(str::to_string)
                .filter(|digest| !digest.is_empty()),
        })
    }

    /// The tool a record names: a call names itself, a result the call that dispatched it.
    ///
    /// Nothing else names a tool. In particular no word of a record's output does: an output
    /// that mentions `fs.read` is a result *about* that name, not proof that `fs.read` ran.
    fn tool_of(
        &self,
        event: &EventEnvelope,
        dispatched: &mut Dispatched,
    ) -> Result<Option<String>, RecallFault> {
        let payload = &event.payload;
        match event.category {
            Category::ToolCall => Ok(payload
                .get("toolName")
                .and_then(Value::as_str)
                .map(str::to_string)),
            Category::ToolResult => {
                let Some(operation) = payload.get("operationId").and_then(Value::as_str) else {
                    return Ok(None);
                };
                // A refusal has no dispatch to look up; newer records carry the requested
                // tool's name in their own payload, while older ones stay unnamed.
                if payload.get("pairState").and_then(Value::as_str) == Some("unpaired_synthetic") {
                    return Ok(payload
                        .get("toolName")
                        .and_then(Value::as_str)
                        .map(str::to_string));
                }
                dispatched
                    .name_of(&self.store, event, operation)
                    .map_err(StoreRecall::fault)
            }
            _ => Ok(None),
        }
    }

    /// The text a record itself holds — the user's words, the model's answer, a task message.
    ///
    /// Read from the blob the record references, because that is where the turn put it: a
    /// preview is a courtesy field and may be absent. A blob the store can no longer serve
    /// leaves the text out rather than inventing one.
    fn text_of(&self, event: &EventEnvelope) -> Option<String> {
        let payload = &event.payload;
        match event.category {
            Category::UserIntent => {
                let digest = payload
                    .pointer("/contentRef/digest")
                    .and_then(Value::as_str)?;
                let bytes = self.store.get_blob(digest).ok()?;
                Some(String::from_utf8_lossy(&bytes).to_string())
            }
            Category::ModelMessage => {
                let blocks = payload.get("blocks").and_then(Value::as_array)?;
                let mut text = String::new();
                for block in blocks {
                    match block.get("kind").and_then(Value::as_str) {
                        Some("text") => {
                            if let Some(piece) = block.get("text").and_then(Value::as_str) {
                                text.push_str(piece);
                            }
                        }
                        Some("reasoning_text") => {
                            if let Some(piece) = block.get("text").and_then(Value::as_str) {
                                text.push_str(piece);
                            }
                        }
                        _ => {}
                    }
                }
                if text.is_empty() {
                    None
                } else {
                    Some(text)
                }
            }
            // A durable parent <-> child message *is* text: `task.send` writes the guidance
            // body and `task.respond` the response body. A page that shortens one names this
            // record, so leaving it out would make the page's own reference a dead end.
            Category::Branch => {
                let kind = payload.get("kind").and_then(Value::as_str)?;
                if kind != GUIDANCE_EVENT_KIND && kind != RESPONSE_EVENT_KIND {
                    return None;
                }
                payload
                    .get("message")
                    .and_then(Value::as_str)
                    .filter(|message| !message.is_empty())
                    .map(str::to_string)
            }
            _ => None,
        }
    }

    /// One page of records from lineage position `from` upwards, bounded by `limit` and
    /// optionally by display bound `to`.
    ///
    /// Positions are the lineage coordinate `Store::canonical_history` reports: the segments
    /// before the leaf's own are its ancestors through each fork cut, each shifted by its
    /// offset. Only the segments overlapping the requested range are read, in bounded chunks
    /// ([`RANGE_CHUNK_ROWS`]), and the page is filled with qualifying records only: engine
    /// plumbing, projections, empty model messages, non-replayable tool pairs and the recall
    /// tool's own call/result are filtered before `limit + 1` is counted, so a page never skips
    /// intervening history and never materialises the whole branch. Tool calls are paired by
    /// looking forward up to `pairing_bound` (the first pinned snapshot bound), never cut off by `to`.
    fn range(
        &self,
        scope: &RecallScope,
        spans: &[LineageSpan],
        spec: RangePageSpec,
    ) -> Result<RecallAnswer, RecallFault> {
        let RangePageSpec {
            from,
            to,
            limit,
            pairing_bound,
            range_capped,
        } = spec;
        // One extra qualifying row answers "is there another page?".
        let want = limit.saturating_add(1).min(u32::MAX as u64);
        let mut dispatched = Dispatched::default();
        let mut rows: Vec<(RecallRecord, u64)> = Vec::new();
        'spans: for span in spans {
            if span.records == 0 || span.last_sequence < span.retained_from {
                continue;
            }
            let start = span.start_position();
            let end = span.end_position();
            if to.is_some_and(|to| start > to) {
                break;
            }
            if end < from {
                continue;
            }
            let raw_from = if from > span.offset {
                (from - span.offset).max(span.retained_from)
            } else {
                span.retained_from
            };
            let raw_to = match to {
                Some(to) if to <= span.offset => continue,
                Some(to) => (to - span.offset).min(span.last_sequence),
                None => span.last_sequence,
            };
            let pair_raw_to = match pairing_bound {
                Some(bound) if bound >= span.offset => {
                    (bound - span.offset).min(span.last_sequence)
                }
                _ => span.last_sequence,
            };
            if raw_from > raw_to || raw_from > span.last_sequence || raw_to < span.retained_from {
                continue;
            }
            let mut cursor = raw_from;
            while cursor <= raw_to && (rows.len() as u64) < want {
                let remaining = want.saturating_sub(rows.len() as u64);
                let take = remaining.max(RANGE_CHUNK_ROWS).min(u32::MAX as u64) as u32;
                let events = self
                    .store
                    .read_visible_events(&scope.session_id, &span.branch_id, cursor, take)
                    .map_err(StoreRecall::fault)?;
                if events.is_empty() {
                    break;
                }
                let fetched = events.len();
                let chunk_exhausted = fetched < take as usize;
                for event in &events {
                    dispatched.absorb(event);
                }
                let mut last_visible = cursor.saturating_sub(1);
                let mut past_to = false;
                for event in &events {
                    if event.sequence > raw_to {
                        past_to = true;
                        break;
                    }
                    last_visible = event.sequence;
                    // Cheap category/text/pairState checks before building a record avoid
                    // tool-name lookups and blob reads for rows the view never returns.
                    if !event.category.reaches_model_history() {
                        continue;
                    }
                    if event.category == Category::ModelMessage && !model_message_has_text(event) {
                        continue;
                    }
                    if event.category == Category::ToolResult
                        && !scope.include_self
                        && !pet_kernel::event::tool_result_allowed_into_history(&event.payload)
                    {
                        continue;
                    }
                    let position = span.offset.saturating_add(event.sequence);
                    let record = self.record(event, position, &mut dispatched)?;
                    if !default_history_visible(event, &record, scope.include_self) {
                        continue;
                    }
                    if !scope.include_self
                        && !self.prompt_pair_visible(
                            event,
                            pair_raw_to,
                            &events,
                            chunk_exhausted,
                            &mut dispatched,
                        )?
                    {
                        continue;
                    }
                    rows.push((record, position));
                    if (rows.len() as u64) >= want {
                        break;
                    }
                }
                if (rows.len() as u64) >= want || past_to {
                    break;
                }
                if fetched < take as usize {
                    // The span has no more visible rows above this chunk.
                    break;
                }
                let next_cursor = last_visible.saturating_add(1);
                if next_cursor <= cursor {
                    break;
                }
                cursor = next_cursor;
            }
            if (rows.len() as u64) >= want {
                break 'spans;
            }
        }
        let mut next = None;
        if rows.len() as u64 > limit {
            rows.truncate(limit as usize);
            next = rows
                .last()
                .and_then(|(_, position)| position.checked_add(1))
                .map(|sequence| match (to, range_capped) {
                    (Some(to), Some(true)) => {
                        let snapshot = pairing_bound.unwrap_or(to);
                        format!("seq:{sequence}..{to}:r:{snapshot}")
                    }
                    (Some(to), Some(false)) => format!("seq:{sequence}..{to}:s"),
                    (Some(to), None) => format!("seq:{sequence}..{to}"),
                    (None, _) => format!("seq:{sequence}"),
                });
        }
        let records = rows.into_iter().map(|(record, _)| record).collect();
        Ok(RecallAnswer::Records {
            records,
            next,
            // A total would be a scan of the whole branch per call, and the tool's own
            // answer is a page: the count it prints is the count it read.
            total: None,
        })
    }

    fn bound_for_spans(
        &self,
        scope: &RecallScope,
        spans: &[LineageSpan],
    ) -> Result<Option<u64>, RecallFault> {
        let Some(live_end) = spans.iter().map(LineageSpan::end_position).max() else {
            return Ok(None);
        };
        Ok(Some(self.caller_boundary(scope, spans, live_end)?))
    }

    fn listing_with_spans(
        &self,
        scope: &RecallScope,
        spans: &[LineageSpan],
        query: &RecallQuery,
        pinned: Option<(Option<u64>, Option<bool>)>,
    ) -> Result<RecallAnswer, RecallFault> {
        match query {
            RecallQuery::Range { from, to, limit } => {
                let (pairing_bound, range_capped) = match pinned {
                    Some((bound, range_capped)) => (bound, range_capped),
                    None => (self.bound_for_spans(scope, spans)?, None),
                };
                self.range(
                    scope,
                    spans,
                    RangePageSpec {
                        from: *from,
                        to: cap_upper_bound(pairing_bound, *to),
                        limit: *limit,
                        pairing_bound,
                        range_capped,
                    },
                )
            }
            RecallQuery::Page { cursor, limit } => match cursor_range(cursor) {
                Some(parsed) => {
                    let (to, pairing_bound, range_capped) = match pinned {
                        Some((pairing_bound, range_capped)) => (
                            cap_upper_bound(pairing_bound, parsed.to),
                            pairing_bound,
                            range_capped.or(parsed.range_capped),
                        ),
                        None => {
                            let bound = self.bound_for_spans(scope, spans)?;
                            let to = cap_upper_bound(bound, parsed.to);
                            let pairing_bound = match (parsed.range_capped, parsed.snapshot) {
                                (Some(false), _) => to,
                                (Some(true), Some(snapshot)) => {
                                    Some(bound.map_or(snapshot, |b| b.min(snapshot)))
                                }
                                _ => bound,
                            };
                            (to, pairing_bound, parsed.range_capped)
                        }
                    };
                    self.range(
                        scope,
                        spans,
                        RangePageSpec {
                            from: parsed.from,
                            to,
                            limit: *limit,
                            pairing_bound,
                            range_capped,
                        },
                    )
                }
                None => Err(RecallFault::invalid(format!(
                    "recall: {cursor:?} is not a cursor this log produced; take the \
                     nextCursor a listing printed"
                ))),
            },
            _ => self.recall(scope, query),
        }
    }

    fn inherits_with_spans(
        &self,
        scope: &RecallScope,
        spans: &[LineageSpan],
        records: &[RecallRecord],
    ) -> Result<Vec<bool>, RecallFault> {
        let mut results = vec![false; records.len()];
        let mut by_branch: BTreeMap<String, Vec<(usize, u64)>> = BTreeMap::new();
        for (index, record) in records.iter().enumerate() {
            if record.session_id != scope.session_id {
                continue;
            }
            let Some(span) = spans.iter().find(|span| span.branch_id == record.branch_id) else {
                continue;
            };
            if let Some(raw) = span.raw_at(record.sequence) {
                by_branch
                    .entry(record.branch_id.clone())
                    .or_default()
                    .push((index, raw));
            }
        }
        for (branch_id, entries) in by_branch {
            let checks: Vec<(u64, &str)> = entries
                .iter()
                .map(|(index, raw)| (*raw, records[*index].event_id.as_str()))
                .collect();
            let visible = self
                .visible_batch_on_branch(&scope.session_id, &branch_id, &checks)
                .map_err(StoreRecall::fault)?;
            for ((index, _), ok) in entries.iter().zip(visible) {
                results[*index] = ok;
            }
        }
        Ok(results)
    }

    fn check_inherited_flags(
        scope: &RecallScope,
        records: &[RecallRecord],
        inherited: &[bool],
    ) -> Result<(), RecallFault> {
        if inherited.len() != records.len() {
            return Err(RecallFault {
                class: ErrorClass::ExternalError,
                message: format!(
                    "recall: the log source answered {} inheritance checks for {} records in {}; \
                     refusing the answer",
                    inherited.len(),
                    records.len(),
                    scope.label()
                ),
            });
        }
        for (record, ok) in records.iter().zip(inherited.iter()) {
            if !ok {
                return Err(RecallFault {
                    class: ErrorClass::ExternalError,
                    message: format!(
                        "recall: the log source answered with a record from {}/{} while the turn \
                         runs in {}; this tool reads one branch and the branches it inherits \
                         through a fork, and refuses the rest",
                        record.session_id,
                        record.branch_id,
                        scope.label()
                    ),
                });
            }
        }
        Ok(())
    }
}

/// The calls a read has walked past, and the tool each operation dispatched.
///
/// A `tool_result` records an outcome; it does not carry the name of the tool that ran. The
/// durable pair is the `operationId` it shares with the `tool_call` that dispatched it, so the
/// name is read from that call — same session, same branch — and never guessed from the
/// output. The map is filled by every call the read passes, so a page resolves its results
/// from the page itself, and a result whose call is further back is looked up backward from
/// `RESULT_CALL_FIRST_WINDOW` rows in non-overlapping slices widening by
/// `RESULT_CALL_WINDOW_FACTOR` down to the oldest record the store still holds. A paired result
/// whose call retention took is left unnamed; an `unpaired_synthetic` refusal instead uses the
/// `toolName` its own payload carries.
#[derive(Default)]
struct Dispatched {
    /// `session/branch` -> `operationId` -> the tool the call named.
    calls: BTreeMap<String, BTreeMap<String, String>>,
    /// `session/branch` -> `operationId` -> the call's branch-local sequence.
    call_positions: BTreeMap<String, BTreeMap<String, u64>>,
    /// `session/branch` -> the oldest record the store still holds.
    floors: BTreeMap<String, u64>,
}

impl Dispatched {
    fn fragment(event: &EventEnvelope) -> String {
        format!("{}/{}", event.identity.session_id, event.identity.branch_id)
    }

    /// Remember the call this record makes, when it makes one.
    fn absorb(&mut self, event: &EventEnvelope) {
        if event.category != Category::ToolCall {
            return;
        }
        let (Some(operation), Some(name)) = (
            event.payload.get("operationId").and_then(Value::as_str),
            event.payload.get("toolName").and_then(Value::as_str),
        ) else {
            return;
        };
        if operation.is_empty() || name.is_empty() {
            return;
        }
        let fragment = Self::fragment(event);
        self.calls
            .entry(fragment.clone())
            .or_default()
            .insert(operation.to_string(), name.to_string());
        self.call_positions
            .entry(fragment)
            .or_default()
            .insert(operation.to_string(), event.sequence);
    }

    /// The tool `operation` dispatched in this record's branch, when the log still holds it.
    fn name_of(
        &mut self,
        store: &Store,
        event: &EventEnvelope,
        operation: &str,
    ) -> Result<Option<String>, StoreError> {
        let fragment = Self::fragment(event);
        let mut upper = event.sequence;
        let mut window = RESULT_CALL_FIRST_WINDOW;
        loop {
            if let Some(name) = self
                .calls
                .get(&fragment)
                .and_then(|calls| calls.get(operation))
            {
                return Ok(Some(name.clone()));
            }
            let floor = match self.floors.get(&fragment).copied() {
                Some(floor) => floor,
                None => {
                    let floor = store
                        .oldest_available(&event.identity.session_id, &event.identity.branch_id)?;
                    self.floors.insert(fragment.clone(), floor);
                    floor
                }
            };
            let from = upper.saturating_sub(window).max(floor).max(1);
            if from >= upper {
                return Ok(None);
            }
            let take = (upper - from).min(u32::MAX as u64) as u32;
            let rows = store.read_visible_events(
                &event.identity.session_id,
                &event.identity.branch_id,
                from,
                take,
            )?;
            let fetched = rows.len();
            for row in rows {
                if row.sequence < upper {
                    self.absorb(&row);
                }
            }
            if from <= floor || fetched < take as usize {
                // Nothing older is still in the store above `from`: the call this result
                // names is gone or already absorbed.
                return Ok(self
                    .calls
                    .get(&fragment)
                    .and_then(|calls| calls.get(operation))
                    .cloned());
            }
            upper = from;
            window = window.saturating_mul(RESULT_CALL_WINDOW_FACTOR);
        }
    }

    /// Whether `row` breaks the round before `result_sequence` or is an allowed result that
    /// already answered `operation` in this interval (prompt duplicate suppression).
    fn is_round_break_or_prior_answer(
        row: &EventEnvelope,
        operation: &str,
        result_sequence: u64,
    ) -> bool {
        if row.sequence >= result_sequence {
            return false;
        }
        if matches!(row.category, Category::ModelMessage | Category::UserIntent) {
            return true;
        }
        row.category == Category::ToolResult
            && row.payload.get("operationId").and_then(Value::as_str) == Some(operation)
            && pet_kernel::event::tool_result_allowed_into_history(&row.payload)
    }

    fn result_has_visible_call(
        &mut self,
        store: &Store,
        event: &EventEnvelope,
        chunk: &[EventEnvelope],
        chunk_exhausted: bool,
    ) -> Result<bool, StoreError> {
        let Some(operation) = event.payload.get("operationId").and_then(Value::as_str) else {
            return Ok(false);
        };
        if self.name_of(store, event, operation)?.is_none() {
            return Ok(false);
        }
        let fragment = Self::fragment(event);
        let Some(call_sequence) = self
            .call_positions
            .get(&fragment)
            .and_then(|positions| positions.get(operation))
            .copied()
        else {
            return Ok(false);
        };
        if call_sequence >= event.sequence {
            return Ok(false);
        }
        let mut cursor = call_sequence + 1;
        if let Some(first) = chunk.first().map(|row| row.sequence) {
            if call_sequence >= first {
                for row in chunk {
                    if row.sequence <= call_sequence {
                        continue;
                    }
                    if Self::is_round_break_or_prior_answer(row, operation, event.sequence) {
                        return Ok(false);
                    }
                }
                let last = chunk.last().map(|row| row.sequence).unwrap_or(first);
                if chunk_exhausted || last >= event.sequence {
                    return Ok(true);
                }
                cursor = last.saturating_add(1);
            }
        }
        while cursor < event.sequence {
            let take = (event.sequence - cursor).min(PAIR_GAP_WINDOW) as u32;
            let events = store.read_visible_events(
                &event.identity.session_id,
                &event.identity.branch_id,
                cursor,
                take,
            )?;
            if events.is_empty() {
                return Ok(false);
            }
            let fetched = events.len();
            let mut last_before = None;
            for row in &events {
                if row.sequence >= event.sequence {
                    return Ok(true);
                }
                last_before = Some(row.sequence);
                if Self::is_round_break_or_prior_answer(row, operation, event.sequence) {
                    return Ok(false);
                }
            }
            if fetched < take as usize {
                return Ok(true);
            }
            let Some(last) = last_before else {
                return Ok(true);
            };
            let next = last.saturating_add(1);
            if next <= cursor {
                return Ok(true);
            }
            cursor = next;
        }
        Ok(true)
    }

    fn call_has_visible_answer(
        &mut self,
        store: &Store,
        event: &EventEnvelope,
        pair_raw_to: u64,
        chunk: &[EventEnvelope],
        chunk_exhausted: bool,
    ) -> Result<bool, StoreError> {
        let Some(operation) = event.payload.get("operationId").and_then(Value::as_str) else {
            return Ok(false);
        };
        let mut cursor = event.sequence.saturating_add(1);
        if cursor <= pair_raw_to {
            for row in chunk {
                if row.sequence <= event.sequence {
                    continue;
                }
                if row.sequence > pair_raw_to {
                    return Ok(false);
                }
                if matches!(row.category, Category::ModelMessage | Category::UserIntent) {
                    return Ok(false);
                }
                if row.category == Category::ToolResult
                    && row.payload.get("operationId").and_then(Value::as_str) == Some(operation)
                    && pet_kernel::event::tool_result_allowed_into_history(&row.payload)
                {
                    return Ok(true);
                }
            }
            if let Some(last) = chunk.last().map(|row| row.sequence) {
                if last >= event.sequence {
                    if chunk_exhausted || last >= pair_raw_to {
                        return Ok(false);
                    }
                    cursor = last.saturating_add(1);
                }
            }
        }
        let mut window = PAIR_ANSWER_FIRST_WINDOW;
        while cursor <= pair_raw_to {
            let take = (pair_raw_to - cursor + 1).min(window) as u32;
            let events = store.read_visible_events(
                &event.identity.session_id,
                &event.identity.branch_id,
                cursor,
                take,
            )?;
            if events.is_empty() {
                return Ok(false);
            }
            let fetched = events.len();
            let mut last_seq = None;
            for row in &events {
                if row.sequence > pair_raw_to {
                    break;
                }
                last_seq = Some(row.sequence);
                if matches!(row.category, Category::ModelMessage | Category::UserIntent) {
                    return Ok(false);
                }
                if row.category == Category::ToolResult
                    && row.payload.get("operationId").and_then(Value::as_str) == Some(operation)
                    && pet_kernel::event::tool_result_allowed_into_history(&row.payload)
                {
                    return Ok(true);
                }
            }
            if fetched < take as usize {
                return Ok(false);
            }
            let Some(last) = last_seq else {
                return Ok(false);
            };
            let next = last.saturating_add(1);
            if next <= cursor {
                return Ok(false);
            }
            cursor = next;
            window = (window * 2).min(PAIR_WINDOW_MAX);
        }
        Ok(false)
    }
}

fn cursor_range(cursor: &str) -> Option<CursorRange> {
    let sequence = cursor.strip_prefix("seq:")?;
    let parts: Vec<&str> = sequence.split(':').collect();
    let (body, range_capped, snapshot) = match parts.as_slice() {
        [body] => (*body, None, None),
        [body, "s"] => (*body, Some(false), None),
        [body, "r"] => (*body, Some(true), None),
        [body, "r", snap] => {
            let snap: u64 = snap.parse().ok()?;
            if snap == 0 {
                return None;
            }
            (*body, Some(true), Some(snap))
        }
        _ => return None,
    };
    match body.split_once("..") {
        Some((from, to)) => {
            let from: u64 = from.parse().ok()?;
            let to = to.parse().ok()?;
            (from > 0 && from <= to).then_some(CursorRange {
                from,
                to: Some(to),
                range_capped,
                snapshot,
            })
        }
        None => {
            let from: u64 = body.parse().ok()?;
            (from > 0).then_some(CursorRange {
                from,
                to: None,
                range_capped,
                snapshot,
            })
        }
    }
}

fn category_name(category: Category) -> &'static str {
    match category {
        Category::UserIntent => "user_intent",
        Category::ModelMessage => "model_message",
        Category::ToolCall => "tool_call",
        Category::ToolResult => "tool_result",
        Category::OperationTransition => "operation_transition",
        Category::PermissionDecision => "permission_decision",
        Category::ContextCompaction => "context_compaction",
        Category::Branch => "branch",
        Category::VerificationEvidence => "verification_evidence",
        Category::Delivery => "delivery",
        Category::TurnTerminal => "turn_terminal",
        Category::CancelResolution => "cancel_resolution",
        Category::QuestionPending => "question_pending",
        Category::QuestionAnswered => "question_answered",
        Category::ContextProjection => "context_projection",
        Category::PlanRevision => "plan_revision",
        Category::SteeringReceipt => "steering_receipt",
        Category::LiveContextBlock => "live_context_block",
        Category::ContextFoldDeclined => "context_fold_declined",
        Category::SideQuestionStarted => "side_question_started",
        Category::SideQuestionCompleted => "side_question_completed",
        Category::SideQuestionFailed => "side_question_failed",
        Category::SideQuestionCancelled => "side_question_cancelled",
    }
}

/// One line saying what a record is.
///
/// The tool a record names is not part of this line: [`StoreRecall::tool_of`] answers that,
/// because a tool result's tool is a fact about another record.
fn describe(event: &EventEnvelope) -> String {
    let payload = &event.payload;
    let text = |key: &str| {
        payload
            .get(key)
            .and_then(Value::as_str)
            .unwrap_or_default()
            .to_string()
    };
    match event.category {
        Category::UserIntent => {
            let kind = text("intentKind");
            if kind.is_empty() {
                "the user sent a message".to_string()
            } else {
                format!("the user sent a {kind}")
            }
        }
        Category::ModelMessage => {
            let blocks = payload
                .get("blocks")
                .and_then(Value::as_array)
                .map(|blocks| blocks.len())
                .unwrap_or(0);
            let finish = text("finishReason");
            if finish.is_empty() {
                format!("the model answered ({blocks} block(s))")
            } else {
                format!("the model answered ({blocks} block(s), finished: {finish})")
            }
        }
        Category::ToolCall => {
            let tool = text("toolName");
            let target = payload
                .pointer("/target/normalizedTarget")
                .and_then(Value::as_str)
                .unwrap_or_default()
                .to_string();
            if target.is_empty() {
                format!("called {tool}")
            } else {
                format!("called {tool} on {target}")
            }
        }
        Category::ToolResult => {
            let outcome = text("outcome");
            let class = text("errorClass");
            let truncated = payload
                .get("truncated")
                .and_then(Value::as_bool)
                .unwrap_or(false);
            let mut summary = format!("a tool result: {outcome}");
            if !class.is_empty() {
                summary.push_str(&format!(" ({class})"));
            }
            if truncated {
                summary.push_str("; the answer the model got was cut short");
            }
            summary
        }
        Category::TurnTerminal => {
            let state = payload
                .get("terminal")
                .and_then(|terminal| terminal.get("state"))
                .and_then(Value::as_str)
                .or_else(|| payload.get("state").and_then(Value::as_str))
                .unwrap_or_default();
            if state.is_empty() {
                "the turn ended".to_string()
            } else {
                format!("the turn ended {state}")
            }
        }
        Category::ContextCompaction => {
            let from = payload
                .pointer("/eventRange/fromSequence")
                .and_then(Value::as_u64)
                .unwrap_or_default();
            let to = payload
                .pointer("/eventRange/toSequence")
                .and_then(Value::as_u64)
                .unwrap_or_default();
            format!("the history from #{from} to #{to} was folded into a summary")
        }
        Category::VerificationEvidence => {
            let verdict = text("verdict");
            if verdict.is_empty() {
                "verification evidence was recorded".to_string()
            } else {
                format!("verification evidence: {verdict}")
            }
        }
        // A task message is text a reader opens; the line has to say which message it is, or
        // the record reads as an unnamed branch fact.
        Category::Branch => {
            let kind = text("kind");
            let task = text("taskId");
            if kind == GUIDANCE_EVENT_KIND {
                format!("guidance from the coordinator to task `{task}`")
            } else if kind == RESPONSE_EVENT_KIND {
                let response_kind = text("responseKind");
                format!("a child's {response_kind} response from `{task}`")
            } else {
                "a task message".to_string()
            }
        }
        other => category_name(other).replace('_', " "),
    }
}

impl RecallSource for StoreRecall {
    /// A branch reads its own records and the records it inherited through a fork.
    ///
    /// A fork cut is a sequence, so "inherited" is a range and not a set of branch names: a
    /// record written on the parent *after* the cut is the parent's later history and belongs
    /// to no descendant, while every record at or below the cut is the history the fork
    /// continues. Retention moves the floor, so the range is the visibility's own segment —
    /// the same coordinate every other lane read uses, never a second copy of the fork rules.
    /// The record's `sequence` is its lineage position; the spanning segment translates it
    /// back to the raw sequence, and the raw row must still be visible on its own branch.
    fn inherits(&self, scope: &RecallScope, record: &RecallRecord) -> Result<bool, RecallFault> {
        self.inherits_many(scope, std::slice::from_ref(record))
            .map(|results| results.into_iter().next().unwrap_or(false))
    }

    fn inherits_many(
        &self,
        scope: &RecallScope,
        records: &[RecallRecord],
    ) -> Result<Vec<bool>, RecallFault> {
        if records.is_empty() {
            return Ok(Vec::new());
        }
        // Lineage spans already encode root vs fork branch membership, fork cuts and retention
        // floors; resolving them once per batch serves both root and forked branches.
        let spans = self.visibility_spans(scope)?;
        self.inherits_with_spans(scope, &spans, records)
    }

    fn snapshot_upper_bound(&self, scope: &RecallScope) -> Result<Option<u64>, RecallFault> {
        let spans = self.visibility_spans(scope)?;
        self.bound_for_spans(scope, &spans)
    }

    fn recall(
        &self,
        scope: &RecallScope,
        query: &RecallQuery,
    ) -> Result<RecallAnswer, RecallFault> {
        match query {
            RecallQuery::Sequence(sequence) => {
                let spans = self.visibility_spans(scope)?;
                let Some((span, raw)) = spans
                    .iter()
                    .find_map(|span| span.raw_at(*sequence).map(|raw| (span, raw)))
                else {
                    return Err(self.not_in_scope(scope, &format!("sequence {sequence}")));
                };
                let events = self
                    .store
                    .read_visible_events(&scope.session_id, &span.branch_id, raw, 1)
                    .map_err(StoreRecall::fault)?;
                match events.first() {
                    Some(event)
                        if event.sequence == raw && event.identity.branch_id == span.branch_id =>
                    {
                        let mut dispatched = Dispatched::default();
                        Ok(RecallAnswer::Records {
                            records: vec![self.record(event, *sequence, &mut dispatched)?],
                            next: None,
                            total: None,
                        })
                    }
                    _ => Err(self.not_in_scope(scope, &format!("sequence {sequence}"))),
                }
            }
            RecallQuery::Id(id) => {
                let Some(event) = self.store.event_by_id(id).map_err(StoreRecall::fault)? else {
                    return Err(self.not_in_scope(scope, &format!("id {id}")));
                };
                if event.identity.session_id != scope.session_id {
                    return Err(self.outside_scope(scope, &event, id));
                }
                // `event_by_id` is the raw writer lookup and may return a durable row that
                // was never published, was cleared, or was pruned. Only a row the visible
                // history view still serves on its own branch becomes a record here.
                if !self
                    .visible_on_branch(
                        &event.identity.session_id,
                        &event.identity.branch_id,
                        event.sequence,
                        &event.event_id,
                    )
                    .map_err(StoreRecall::fault)?
                {
                    return Err(self.not_in_scope(scope, &format!("id {id}")));
                }
                let position = if event.identity.branch_id == scope.branch_id
                    && self
                        .store
                        .branch_fork(&scope.session_id, &scope.branch_id)
                        .map_err(StoreRecall::fault)?
                        .is_none()
                {
                    event.sequence
                } else {
                    let spans = self.visibility_spans(scope)?;
                    let found = spans.iter().find_map(|span| {
                        if span.branch_id != event.identity.branch_id {
                            return None;
                        }
                        span.position_of(event.sequence)
                    });
                    match found {
                        Some(position) => position,
                        None if event.identity.branch_id == scope.branch_id => {
                            return Err(self.not_in_scope(scope, &format!("id {id}")));
                        }
                        None => return Err(self.outside_scope(scope, &event, id)),
                    }
                };
                let mut dispatched = Dispatched::default();
                Ok(RecallAnswer::Records {
                    records: vec![self.record(&event, position, &mut dispatched)?],
                    next: None,
                    total: None,
                })
            }
            listing @ (RecallQuery::Range { .. } | RecallQuery::Page { .. }) => {
                // Direct source callers pass Range without an origin tag; Page keeps its own
                // recorded origin for pairing. Both resolve current visibility spans once.
                let spans = self.visibility_spans(scope)?;
                self.listing_with_spans(scope, &spans, listing, None)
            }
            RecallQuery::Output {
                digest,
                offset,
                max_bytes,
            } => match self
                .store
                .read_referenced_blob_in_scope(
                    &scope.profile_id,
                    &scope.session_id,
                    &scope.branch_id,
                    digest,
                )
                .map_err(StoreRecall::fault)?
            {
                ReferencedBlob::Bytes(bytes) => output_page(&bytes, *offset, *max_bytes),
                // No visible reference in this scope remains: the batch is gone from the
                // reachable set, which is a refusal about the reference, not a missing file.
                ReferencedBlob::Unreferenced => Err(self.digest_not_referenced(scope, digest)),
            },
        }
    }

    fn recall_with_bound(
        &self,
        scope: &RecallScope,
        query: &RecallQuery,
        snapshot_bound: Option<u64>,
        range_capped: Option<bool>,
    ) -> Result<RecallAnswer, RecallFault> {
        match query {
            listing @ (RecallQuery::Range { .. } | RecallQuery::Page { .. }) => {
                let spans = self.visibility_spans(scope)?;
                self.listing_with_spans(
                    scope,
                    &spans,
                    listing,
                    Some((snapshot_bound, range_capped)),
                )
            }
            _ => self.recall(scope, query),
        }
    }

    fn recall_in_scope(
        &self,
        scope: &RecallScope,
        query: &RecallQuery,
        pinned: Option<(Option<u64>, Option<bool>)>,
    ) -> Result<RecallAnswer, RecallFault> {
        match query {
            listing @ (RecallQuery::Range { .. } | RecallQuery::Page { .. }) => {
                // One visibility_spans read serves both the page scan and the inheritance
                // checks of this page, including on forked branches.
                let spans = self.visibility_spans(scope)?;
                let answer = self.listing_with_spans(scope, &spans, listing, pinned)?;
                if let RecallAnswer::Records { records, .. } = &answer {
                    let flags = self.inherits_with_spans(scope, &spans, records)?;
                    Self::check_inherited_flags(scope, records, &flags)?;
                }
                Ok(answer)
            }
            _ => {
                let answer = match pinned {
                    Some((bound, rc)) => self.recall_with_bound(scope, query, bound, rc)?,
                    None => self.recall(scope, query)?,
                };
                if let RecallAnswer::Records { records, .. } = &answer {
                    let flags = self.inherits_many(scope, records)?;
                    Self::check_inherited_flags(scope, records, &flags)?;
                }
                Ok(answer)
            }
        }
    }
}

fn output_page(bytes: &[u8], offset: u64, max_bytes: u64) -> Result<RecallAnswer, RecallFault> {
    let total_bytes = bytes.len() as u64;
    let start = offset.min(total_bytes) as usize;
    let mut end = (start as u64 + max_bytes).min(total_bytes) as usize;
    if start < bytes.len() {
        if let Ok(text) = std::str::from_utf8(bytes) {
            if !text.is_char_boundary(start) {
                return Err(RecallFault::invalid(
                    "recall: offset is inside a UTF-8 character; use the previous nextOffset",
                ));
            }
            end = text.floor_char_boundary(end);
            if end == start {
                return Ok(RecallAnswer::Output {
                    bytes: Vec::new(),
                    total_bytes,
                    offset,
                });
            }
        }
    }
    Ok(RecallAnswer::Output {
        bytes: bytes[start..end].to_vec(),
        total_bytes,
        offset,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use pet_kernel::ports::{Tool, ToolContext};
    use pet_kernel::{CancelToken, Identity};
    use serde_json::json;

    async fn with_recall_store<F, Fut>(label: &str, check: F)
    where
        F: FnOnce(pet_tools::Recall, ToolContext) -> Fut,
        Fut: std::future::Future<Output = ()>,
    {
        let root = std::env::temp_dir().join(format!(
            "pet-recall-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        struct TempStore(std::path::PathBuf);
        impl Drop for TempStore {
            fn drop(&mut self) {
                let _ = std::fs::remove_dir_all(&self.0);
            }
        }
        let root = TempStore(root);
        let identity = Identity::new(
            "profile:recall",
            "instance:recall",
            1,
            "backend:local-harness",
            "session:recall",
            "branch:main",
        )
        .with_turn("turn:recall")
        .with_operation("operation:recall");
        let store = Store::open(pet_store::StoreOptions::new(
            root.0.join("store"),
            &identity.profile_id,
            &identity.instance_id,
            1,
        ))
        .expect("open store");
        let events = store
            .append_events(
                (1..=8)
                    .map(|n| {
                        pet_store::NewEvent::new(
                            format!("event:recall-{n}"),
                            Category::ModelMessage,
                            &identity,
                            json!({
                                "requestId": "request:recall",
                                "providerId": "provider:recall",
                                "modelId": "model:recall",
                                "blocks": [{"kind": "text", "text": "record"}],
                            }),
                        )
                    })
                    .collect(),
            )
            .expect("seed events");
        store
            .publish_through(
                &identity.session_id,
                &identity.branch_id,
                events[7].sequence,
            )
            .expect("publish events");
        let tool = pet_tools::Recall::new(StoreRecall::new(store).into_source());
        let ctx = ToolContext {
            identity,
            workspace_root: root.0.clone(),
            permission_revision: 1,
            non_interactive: true,
            outside_workspace: false,
        };
        check(tool, ctx).await;
    }

    /// The details one recall call answered with, asserting it succeeded.
    async fn recall_details(tool: &pet_tools::Recall, ctx: &ToolContext, args: Value) -> Value {
        let prepared = tool.prepare(&args, ctx).expect("prepare recall");
        let result = tool
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        assert_eq!(
            result.outcome,
            pet_kernel::event::Outcome::Succeeded,
            "{}",
            result.summary
        );
        result
            .details
            .unwrap_or_else(|| panic!("{}", result.summary))
    }

    async fn recall_page(
        tool: &pet_tools::Recall,
        ctx: &ToolContext,
        args: Value,
    ) -> (Vec<u64>, Value) {
        let details = recall_details(tool, ctx, args).await;
        let sequences = details["records"]
            .as_array()
            .expect("records")
            .iter()
            .map(|record| record["sequence"].as_u64().expect("sequence"))
            .collect();
        (sequences, details["nextCursor"].clone())
    }

    fn hit_sequences(details: &Value) -> Vec<u64> {
        details["hits"]
            .as_array()
            .expect("hits")
            .iter()
            .map(|hit| hit["sequence"].as_u64().expect("sequence"))
            .collect()
    }

    #[tokio::test]
    async fn recall_bounded_cursor_stops_at_original_to_sequence() {
        with_recall_store("bounded", |tool, ctx| async move {
            let (first, cursor) = recall_page(
                &tool,
                &ctx,
                json!({"fromSequence": 1, "toSequence": 5, "limit": 4}),
            )
            .await;
            assert_eq!(first, [1, 2, 3, 4]);
            assert!(cursor.is_string());
            let (second, next) = recall_page(&tool, &ctx, json!({"cursor": cursor})).await;
            assert_eq!(second, [5], "continuation must stop at toSequence=5");
            assert_eq!(next, Value::Null);
        })
        .await;
    }

    #[tokio::test]
    async fn recall_legacy_cursor_continues_without_an_upper_bound() {
        with_recall_store("legacy", |tool, ctx| async move {
            let (sequences, next) = recall_page(&tool, &ctx, json!({"cursor": "seq:5"})).await;
            assert_eq!(sequences, [5, 6, 7, 8]);
            assert_eq!(next, Value::Null);
        })
        .await;
    }

    #[tokio::test]
    async fn recall_unbounded_range_keeps_its_cursor_and_continuation() {
        with_recall_store("unbounded", |tool, ctx| async move {
            let (first, cursor) =
                recall_page(&tool, &ctx, json!({"fromSequence": 1, "limit": 4})).await;
            assert_eq!(first, [1, 2, 3, 4]);
            assert_eq!(cursor, json!("seq:5..8:s"));
            let (second, next) = recall_page(&tool, &ctx, json!({"cursor": cursor})).await;
            assert_eq!(second, [5, 6, 7, 8]);
            assert_eq!(next, Value::Null);
        })
        .await;
    }

    #[test]
    fn text_requests_reject_mid_character_and_report_a_short_utf8_budget() {
        let bytes = "🙂".as_bytes();
        assert!(output_page(bytes, 1, 4)
            .unwrap_err()
            .message
            .contains("offset"));
        assert_eq!(
            output_page(bytes, 0, 3),
            Ok(RecallAnswer::Output {
                bytes: Vec::new(),
                total_bytes: 4,
                offset: 0,
            })
        );
        assert_eq!(
            output_page(bytes, 0, 4),
            Ok(RecallAnswer::Output {
                bytes: bytes.to_vec(),
                total_bytes: 4,
                offset: 0,
            })
        );
    }

    #[test]
    fn empty_past_eof_and_binary_pages_keep_their_byte_semantics() {
        for (input, offset, expected) in [
            (&b""[..], 0, &b""[..]),
            (&b"x"[..], 2, &b""[..]),
            (&b"\xffx"[..], 0, &b"\xff"[..]),
        ] {
            assert_eq!(
                output_page(input, offset, 1),
                Ok(RecallAnswer::Output {
                    bytes: expected.to_vec(),
                    total_bytes: input.len() as u64,
                    offset,
                })
            );
        }
    }

    /// What the seeded log produced, so a check can name the digests it expects back.
    struct ToolLog {
        /// The digest of the output `fs.read` produced.
        read: String,
        /// The digest of an output whose call this branch does not hold.
        unpaired: String,
    }

    /// A log with two real tool round-trips and two results the log cannot pair.
    ///
    /// The phrase a search looks for sits *only* in tool output — the shape the stable run's
    /// `tool=fs.read` miss was about. `#3` is `fs.read`'s result, `#5` is `exec.run`'s, `#6` is
    /// a refusal that was never a call, and `#7` is a result whose call this branch lost.
    async fn with_tool_log<F, Fut>(label: &str, check: F)
    where
        F: FnOnce(pet_tools::Recall, ToolContext, ToolLog) -> Fut,
        Fut: std::future::Future<Output = ()>,
    {
        let root = std::env::temp_dir().join(format!(
            "pet-recall-tool-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        struct TempStore(std::path::PathBuf);
        impl Drop for TempStore {
            fn drop(&mut self) {
                let _ = std::fs::remove_dir_all(&self.0);
            }
        }
        let root = TempStore(root);
        let identity = Identity::new(
            "profile:recall",
            "instance:recall",
            1,
            "backend:local-harness",
            "session:recall",
            "branch:main",
        )
        .with_turn("turn:recall")
        // The call itself runs under an operation, as it does in a turn: `prepare` refuses to
        // build a call whose operation is unbound. This is the same identity the listing tests
        // above use.
        .with_operation("operation:recall");
        let store = Store::open(pet_store::StoreOptions::new(
            root.0.join("store"),
            &identity.profile_id,
            &identity.instance_id,
            1,
        ))
        .expect("open store");
        let read = serde_json::to_value(
            store
                .put_blob(b"the amber compass points north")
                .expect("put read output"),
        )
        .expect("blobref");
        let unpaired = serde_json::to_value(
            store
                .put_blob(b"amber compass, from a call this branch does not hold")
                .expect("put unpaired output"),
        )
        .expect("blobref");
        let log = ToolLog {
            read: read["digest"].as_str().expect("digest").to_string(),
            unpaired: unpaired["digest"].as_str().expect("digest").to_string(),
        };
        let call = |id: &str, operation: &str, tool: &str, effect: &str, target: &str| {
            pet_store::NewEvent::new(
                id,
                Category::ToolCall,
                &identity.with_operation(operation),
                json!({
                    "operationId": operation,
                    "toolName": tool,
                    "toolImplementationVersion": "1",
                    "argumentsDigest": pet_kernel::canonical::sha256_digest(b"{}"),
                    "effectClass": effect,
                    "target": {"targetKind": "file", "normalizedTarget": target},
                }),
            )
        };
        let events = store
            .append_events(vec![
                pet_store::NewEvent::new(
                    "event:tool-message",
                    Category::ModelMessage,
                    &identity,
                    json!({
                        "requestId": "request:recall",
                        "providerId": "provider:recall",
                        "modelId": "model:recall",
                        "blocks": [{"kind": "text", "text": "reading the notes"}],
                    }),
                ),
                call(
                    "event:tool-call-read",
                    "operation:read",
                    "fs.read",
                    "read",
                    "notes.md",
                ),
                pet_store::NewEvent::new(
                    "event:tool-result-read",
                    Category::ToolResult,
                    &identity.with_operation("operation:read"),
                    json!({
                        "operationId": "operation:read",
                        "outcome": "succeeded",
                        "pairState": "paired",
                        "outputRef": read,
                        "outputDigest": &log.read,
                        "summary": "read notes.md",
                    }),
                ),
                call(
                    "event:tool-call-run",
                    "operation:run",
                    "exec.run",
                    "execute",
                    "cargo test",
                ),
                pet_store::NewEvent::new(
                    "event:tool-result-run",
                    Category::ToolResult,
                    &identity.with_operation("operation:run"),
                    json!({
                        "operationId": "operation:run",
                        "outcome": "succeeded",
                        "pairState": "paired",
                        "summary": "compiled",
                    }),
                ),
                pet_store::NewEvent::new(
                    "event:tool-result-refused",
                    Category::ToolResult,
                    &identity.with_operation("operation:refused"),
                    json!({
                        "operationId": "operation:refused",
                        "outcome": "not_started",
                        "pairState": "unpaired_synthetic",
                        "errorClass": "permission_denied",
                        "summary": "refused before dispatch",
                    }),
                ),
                pet_store::NewEvent::new(
                    "event:tool-result-lost",
                    Category::ToolResult,
                    &identity.with_operation("operation:lost"),
                    json!({
                        "operationId": "operation:lost",
                        "outcome": "succeeded",
                        "pairState": "paired",
                        "outputRef": unpaired,
                        "outputDigest": &log.unpaired,
                    }),
                ),
            ])
            .expect("seed events");
        store
            .publish_through(
                &identity.session_id,
                &identity.branch_id,
                events.last().expect("events").sequence,
            )
            .expect("publish events");
        let tool = pet_tools::Recall::new(StoreRecall::new(store).into_source());
        let ctx = ToolContext {
            identity,
            workspace_root: root.0.clone(),
            permission_revision: 1,
            non_interactive: true,
            outside_workspace: false,
        };
        check(tool, ctx, log).await;
    }

    /// The defect the stable run found: a tool result was named by nobody, so `tool=` narrowed
    /// past the output that actually held the words.
    #[tokio::test]
    async fn a_tool_result_is_named_by_the_call_that_dispatched_it() {
        with_tool_log("named", |tool, ctx, log| async move {
            let details =
                recall_details(&tool, &ctx, json!({"fromSequence": 1, "limit": 20})).await;
            let records = details["records"].as_array().expect("records");
            let names: Vec<Value> = records
                .iter()
                .map(|record| record["toolName"].clone())
                .collect();
            assert_eq!(
                names,
                [
                    Value::Null,
                    json!("fs.read"),
                    json!("fs.read"),
                    json!("exec.run"),
                    json!("exec.run"),
                ],
                "only complete prompt-visible pairs enter the default view"
            );
            let read = &records[2];
            assert_eq!(read["category"], json!("tool_result"));
            assert_eq!(
                read["summary"],
                json!("a tool result: succeeded"),
                "the summary still says what the record is, not who produced it"
            );
            assert_eq!(
                read["outputDigest"],
                json!(log.read),
                "the digest the record addresses is still reported"
            );
        })
        .await;
    }

    #[tokio::test]
    async fn a_tool_filter_finds_the_outputs_that_tool_produced() {
        with_tool_log("filter", |tool, ctx, log| async move {
            let read = recall_details(
                &tool,
                &ctx,
                json!({"about": "amber compass", "tool": "fs.read"}),
            )
            .await;
            assert_eq!(
                hit_sequences(&read),
                [3],
                "the words are in fs.read's output, and fs.read is the tool named; hits: {}",
                read["hits"]
            );
            let hit = &read["hits"][0];
            assert_eq!(hit["toolName"], json!("fs.read"));
            assert_eq!(hit["outputDigest"], json!(log.read));
            assert_eq!(
                hit["outputOffset"],
                json!(4),
                "the hit locates the matched bytes inside the recorded output: {hit}"
            );
            let prepared = tool
                .prepare(
                    &json!({"digest": log.read, "offset": hit["outputOffset"], "maxBytes": 64}),
                    &ctx,
                )
                .expect("prepare digest read at the hit offset");
            let page = tool
                .execute(&prepared, ctx.clone(), CancelToken::new())
                .await;
            assert_eq!(page.outcome, pet_kernel::event::Outcome::Succeeded);
            let body = String::from_utf8(page.output.expect("output bytes")).expect("utf8");
            assert!(
                body.starts_with("amber compass"),
                "the byte the hit names starts the matched words in the recorded output: {body:?}"
            );

            let other = recall_details(
                &tool,
                &ctx,
                json!({"about": "amber compass", "tool": "exec.run"}),
            )
            .await;
            assert!(
                hit_sequences(&other).is_empty(),
                "a filter never inherits another tool's output; hits: {}",
                other["hits"]
            );
        })
        .await;
    }

    /// A multi-byte body whose summary already holds one query word: the store's exact-byte
    /// offset lands on the body phrase itself, and explicit digest/id/sequence reads all open
    /// the same record without UTF-8 boundary errors or re-paging from zero.
    #[tokio::test]
    async fn a_store_hit_names_the_body_phrase_and_opens_by_offset_id_and_sequence() {
        let root = std::env::temp_dir().join(format!(
            "pet-recall-store-hit-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        struct TempStore(std::path::PathBuf);
        impl Drop for TempStore {
            fn drop(&mut self) {
                let _ = std::fs::remove_dir_all(&self.0);
            }
        }
        let root = TempStore(root);
        let identity = Identity::new(
            "profile:recall",
            "instance:recall",
            1,
            "backend:local-harness",
            "session:recall",
            "branch:main",
        )
        .with_turn("turn:recall")
        .with_operation("operation:recall");
        let store = Store::open(pet_store::StoreOptions::new(
            root.0.join("store"),
            &identity.profile_id,
            &identity.instance_id,
            1,
        ))
        .expect("open store");

        let mut body = String::from("succeeded export 台账 header\n");
        let filler = "entry row 台账 reconciliation line\n";
        while body.len() < 14_000 {
            body.push_str(filler);
        }
        let phrase_at = body.len() as u64;
        body.push_str("audit seal AUDIT-STORE-77 issued for quarterly reconciliation\r\n");
        body.push_str(&filler.repeat(40));
        let total = body.len() as u64;
        let blob = serde_json::to_value(store.put_blob(body.as_bytes()).expect("put body"))
            .expect("blobref");
        let digest = blob["digest"].as_str().expect("digest").to_string();
        let read_identity = identity.with_operation("operation:ledger-read");
        let events = store
            .append_events(vec![
                pet_store::NewEvent::new(
                    "event:ledger-user",
                    Category::ModelMessage,
                    &identity,
                    json!({
                        "requestId": "request:recall",
                        "providerId": "provider:recall",
                        "modelId": "model:recall",
                        "blocks": [{"kind": "text", "text": "reading the ledger"}],
                    }),
                ),
                pet_store::NewEvent::new(
                    "event:ledger-call",
                    Category::ToolCall,
                    &read_identity,
                    json!({
                        "operationId": "operation:ledger-read",
                        "toolName": "fs.read",
                        "toolImplementationVersion": "1",
                        "argumentsDigest": pet_kernel::canonical::sha256_digest(b"{}"),
                        "effectClass": "read",
                        "target": {"targetKind": "file", "normalizedTarget": "ledger.txt"},
                    }),
                ),
                pet_store::NewEvent::new(
                    "event:ledger-result",
                    Category::ToolResult,
                    &read_identity,
                    json!({
                        "operationId": "operation:ledger-read",
                        "outcome": "succeeded",
                        "pairState": "paired",
                        "outputRef": blob,
                        "outputDigest": digest,
                        "summary": "ledger read completed",
                    }),
                ),
            ])
            .expect("append ledger events");
        store
            .publish_through(
                &identity.session_id,
                &identity.branch_id,
                events[2].sequence,
            )
            .expect("publish ledger events");

        let tool = pet_tools::Recall::new(StoreRecall::new(store).into_source());
        let ctx = ToolContext {
            identity,
            workspace_root: root.0.clone(),
            permission_revision: 1,
            non_interactive: true,
            outside_workspace: false,
        };

        let details = recall_details(
            &tool,
            &ctx,
            json!({"about": "succeeded \"audit seal\"", "tool": "fs.read"}),
        )
        .await;
        assert_eq!(hit_sequences(&details), [3], "hits: {}", details["hits"]);
        let hit = &details["hits"][0];
        assert_eq!(hit["outputOffset"], json!(phrase_at), "hit: {hit}");

        let page = tool
            .prepare(
                &json!({"digest": digest, "offset": hit["outputOffset"]}),
                &ctx,
            )
            .expect("prepare digest read at hit offset");
        let page = tool.execute(&page, ctx.clone(), CancelToken::new()).await;
        assert_eq!(
            page.outcome,
            pet_kernel::event::Outcome::Succeeded,
            "{}",
            page.summary
        );
        assert_eq!(
            String::from_utf8(page.output.clone().expect("bytes")).expect("utf8"),
            &body[phrase_at as usize..]
        );
        let page_details = page.details.as_ref().expect("page details");
        assert_eq!(page_details["totalBytes"], json!(total));
        assert_eq!(page_details["bytesRead"], json!(total - phrase_at));
        assert_eq!(page_details["eof"], json!(true));

        let by_id = recall_details(&tool, &ctx, json!({"id": "event:ledger-result"})).await;
        assert_eq!(by_id["records"][0]["sequence"], json!(3));
        let by_sequence = recall_details(&tool, &ctx, json!({"sequence": 3})).await;
        assert_eq!(
            by_sequence["records"][0]["eventId"],
            json!("event:ledger-result")
        );
    }

    /// Without `tool`, a search reads every output that prompt projection can replay.
    #[tokio::test]
    async fn a_search_without_a_tool_filter_reads_every_prompt_visible_output() {
        with_tool_log("unfiltered", |tool, ctx, log| async move {
            let all = recall_details(&tool, &ctx, json!({"about": "amber compass"})).await;
            assert_eq!(
                hit_sequences(&all),
                [3],
                "a result without its call is explicit-handle audit data, not prompt history; hits: {}",
                all["hits"]
            );
            assert_eq!(all["hits"][0]["outputDigest"], json!(log.read));
        })
        .await;
    }

    /// A result whose call the log does not hold is named by nobody — on every read path.
    #[tokio::test]
    async fn a_result_without_a_call_in_the_log_is_read_back_unnamed() {
        with_tool_log("unnamed", |tool, ctx, _log| async move {
            let refused = recall_details(&tool, &ctx, json!({"sequence": 6})).await;
            let record = &refused["records"][0];
            assert!(record["toolName"].is_null(), "{record}");
            assert_eq!(
                record["summary"],
                json!("a tool result: not_started (permission_denied)")
            );

            let lost = recall_details(&tool, &ctx, json!({"id": "event:tool-result-lost"})).await;
            let record = &lost["records"][0];
            assert!(
                record["toolName"].is_null(),
                "a call this branch does not hold cannot name the result: {record}"
            );
            assert!(
                record["outputDigest"].is_string(),
                "the record still reports the output it addresses: {record}"
            );

            let call = recall_details(&tool, &ctx, json!({"sequence": 2})).await;
            assert_eq!(call["records"][0]["toolName"], json!("fs.read"));
        })
        .await;
    }

    #[tokio::test]
    async fn a_named_result_still_serves_its_output_and_scope() {
        with_tool_log("output", |tool, ctx, log| async move {
            let output = recall_details(
                &tool,
                &ctx,
                json!({"digest": log.read, "offset": 0, "maxBytes": 1024}),
            )
            .await;
            assert_eq!(output["totalBytes"], json!(30));
            assert_eq!(output["eof"], json!(true));
            assert_eq!(output["scope"]["sessionId"], json!("session:recall"));
            assert_eq!(output["scope"]["branchId"], json!("branch:main"));
        })
        .await;
    }

    #[test]
    fn a_utf8_boundary_too_small_for_a_character_is_an_empty_page_not_an_unreadable_log() {
        let answer = output_page("界".as_bytes(), 0, 1).expect("a bounded empty page");
        let RecallAnswer::Output {
            bytes,
            total_bytes,
            offset,
        } = answer
        else {
            panic!("expected output page");
        };
        assert!(bytes.is_empty());
        assert_eq!(total_bytes, 3);
        assert_eq!(offset, 0);
    }
}
