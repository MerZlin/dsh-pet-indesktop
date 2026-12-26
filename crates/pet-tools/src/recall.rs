//! The `recall` tool: the branch's own durable record, read back in pages.
//!
//! Compaction says the full history is still in the durable log. Until this tool existed
//! that was a claim the model could not act on: every other tool in [`crate::registry`]
//! addresses a workspace file or runs a program, so the only copy of the tail of a long turn
//! was something the model would have had to *re-run* to see again (B06/A06).
//!
//! Two rules shape the contract:
//!
//! * **The scope is the turn's, not the model's.** A recall call may read the session and
//!   branch the running turn belongs to, and nothing else. Neither is an argument: they come
//!   from [`ToolContext::identity`], and a record the source returns from another branch is a
//!   refusal, not a result.
//! * **There is no store to name.** The model cannot pass a database path, a file, or a
//!   directory — the only handles are a record's sequence, its id, and the digest an earlier
//!   answer carried. A source that does not exist is not a tool that guesses: [`Recall`] holds
//!   the [`RecallSource`] it was built with, and `crate::registry` does not register it at all,
//!   so a turn without a wired log has no recall tool rather than one that always fails.

use std::sync::Arc;

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use pet_kernel::event::{EffectClass, ErrorClass, Outcome, RiskLevel, TargetKind, VersionState};
use pet_kernel::ports::{
    ApprovalRequirement, BoxFut, PreparedCall, RecheckOutcome, TargetObservation, Tool,
    ToolContext, ToolDescriptor, ToolError, ToolExecution,
};
use pet_kernel::CancelToken;

use crate::recall_index::{
    excerpt_around, excerpt_around_terms, SearchCursor, SearchHit, SearchRequest, TurnIndex,
    TurnSpan, RECALL_SEARCH_CURSOR_MAX_CHARS, RECALL_SEARCH_OUTPUT_SCAN_MAX_BYTES,
    RECALL_SEARCH_QUERY_MAX_CHARS, RECALL_SEARCH_SCAN_MAX_RECORDS,
};
use crate::{build_prepared, operation_id};

pub const RECALL_TOOL: &str = "recall";
pub const RECALL_VERSION: &str = "1";

/// Records one answer carries. The answer, not this page, is what ends a read: a longer
/// walk is a sequence of pages, each with the cursor the previous one returned.
pub const RECALL_MAX_RECORDS: u64 = 20;

/// Bytes one page of a recorded output may carry.
///
/// **Bounded by what one tool answer is delivered whole.** The context layer elides a plain
/// text result above the shared page limit into its
/// head and its tail, and the model is then looking at a page whose **middle it never saw** —
/// so it asks again with a new offset, and again, and every one of those calls counts as new
/// evidence because the bytes differ. Measured on a two-file comparison
/// (`evidence/45/effect-same-task-20261201`): eleven `recall` calls, the turn ending on the
/// spend ceiling with no artifact written. A page the model can read in full cannot start that
/// loop; a longer recorded output is still reachable, in pages it can actually see.
pub const RECALL_OUTPUT_MAX_BYTES: u64 =
    pet_kernel::tool_delivery::TOOL_PAGE_PAYLOAD_CONSERVATIVE_BYTES as u64;

/// What one answer may produce in total — the descriptor's promise, kept by the renderer.
pub const RECALL_ANSWER_BYTES: u64 =
    pet_kernel::tool_delivery::TOOL_PAGE_PAYLOAD_CONSERVATIVE_BYTES as u64;

/// Characters of a record's own text one line may carry.
pub(crate) const RECALL_EXCERPT_CHARS: usize = 400;

/// The branch a recall call may read.
///
/// It is built from the turn's identity and from nothing else: a caller that could name its
/// own scope could read another session's history, and no argument of this tool takes one.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RecallScope {
    pub profile_id: String,
    pub session_id: String,
    pub branch_id: String,
    /// The operation id of the tool call asking, when the context carries one. A store-backed
    /// source resolves this call's own `tool_call` and the request that issued it, and bounds
    /// the readable history before that request. `None` keeps the source's fallback for a
    /// context with no operation bound (unit fakes and direct source calls).
    pub operation_id: Option<String>,
    /// Whether the caller explicitly asked for the recall tool's own call/result records.
    /// Default false: `recall` itself is not part of the history it reads back; an audit path
    /// (`search tool=recall`) sets this, and `id`/`sequence` already open any record.
    pub include_self: bool,
}

impl RecallScope {
    pub fn of(ctx: &ToolContext) -> RecallScope {
        RecallScope {
            profile_id: ctx.identity.profile_id.clone(),
            session_id: ctx.identity.session_id.clone(),
            branch_id: ctx.identity.branch_id.clone(),
            operation_id: ctx.identity.operation_id.clone(),
            include_self: false,
        }
    }

    /// The name this scope travels under in the tool's target, so a refusal and an audit
    /// line both say which branch was read.
    pub fn label(&self) -> String {
        format!("{}/{}", self.session_id, self.branch_id)
    }
}

/// One record of the log, as a tool may report it.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RecallRecord {
    pub event_id: String,
    pub sequence: u64,
    pub category: String,
    pub session_id: String,
    pub branch_id: String,
    /// One line: what this record is.
    pub summary: String,
    /// The record's own text, bounded — a user's words, a model's answer.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub text: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub tool_name: Option<String>,
    /// The recorded output of a tool result, addressed by a digest this branch references.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub output_digest: Option<String>,
}

impl RecallRecord {
    fn belongs_to(&self, scope: &RecallScope) -> bool {
        self.session_id == scope.session_id && self.branch_id == scope.branch_id
    }
}

impl RecallQuery {
    /// The same query, asking for at most `limit` records.
    ///
    /// Only the two listing shapes carry a page size; opening one record or one output page
    /// has nothing to narrow, and `None` says so rather than pretending otherwise.
    pub(crate) fn with_limit(&self, limit: u64) -> Option<RecallQuery> {
        match self {
            RecallQuery::Range { from, to, .. } => Some(RecallQuery::Range {
                from: *from,
                to: *to,
                limit,
            }),
            RecallQuery::Page { cursor, .. } => Some(RecallQuery::Page {
                cursor: cursor.clone(),
                limit,
            }),
            RecallQuery::Id(_) | RecallQuery::Sequence(_) | RecallQuery::Output { .. } => None,
        }
    }
}

/// What bounded a listing page's end, so the answer states whether the history as of this
/// request ended or only the range the caller asked for.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum EndScope {
    /// The end of the snapshot/history this request may read.
    History,
    /// The end of a caller-supplied `toSequence` before the snapshot/history ended.
    RequestedRange,
    /// A legacy bounded cursor that did not record where its upper bound came from and
    /// whose bound differs from the current snapshot's: neither a requested range nor a
    /// proven end of history may be claimed for it.
    Unknown,
}

/// Normalize a lineage listing cursor against the snapshot bound pinned before the first read.
///
/// New listing cursors carry their upper-bound origin (`seq:from..to:s` for a pinned snapshot
/// bound, `seq:from..to:r:{snapshot}` for a caller's `toSequence` below that snapshot, where
/// `{snapshot}` is the first request's snapshot bound used for pairing). Continuations classify
/// the page's end and the pairing snapshot from the cursor alone, never from a newer request's
/// grown anchor. The cursor handed to [`RecallSource::recall`] keeps the plain `seq:from..to`
/// shape sources already parse. The tuple is `(source_cursor, end_scope, range_capped,
/// pairing_snapshot_bound)`. Legacy unmarked cursors stay readable: `seq:N` pins to `bound`,
/// and `seq:N..M` with `M < bound` gets [`EndScope::Unknown`].
fn normalize_page_cursor(
    cursor: &str,
    bound: Option<u64>,
) -> Option<(String, EndScope, Option<bool>, Option<u64>)> {
    let rest = cursor.strip_prefix("seq:")?;
    let parts: Vec<&str> = rest.split(':').collect();
    let (body, origin, persisted_snapshot) = match parts.as_slice() {
        [body] => (*body, None, None),
        [body, "s"] => (*body, Some(EndScope::History), None),
        [body, "r"] => (*body, Some(EndScope::RequestedRange), None),
        [body, "r", snap] => {
            let snap: u64 = snap.parse().ok()?;
            if snap == 0 {
                return None;
            }
            (*body, Some(EndScope::RequestedRange), Some(snap))
        }
        _ => return None,
    };
    let (from, to) = match body.split_once("..") {
        Some((from, to)) => {
            let from: u64 = from.parse().ok()?;
            let to: u64 = to.parse().ok()?;
            if from == 0 || from > to {
                return None;
            }
            (from, Some(to))
        }
        None => {
            let from: u64 = body.parse().ok()?;
            if from == 0 {
                return None;
            }
            (from, None)
        }
    };
    if bound.is_some_and(|bound| bound < from) {
        // The snapshot ends before this page starts: the source answers an empty page, and
        // that empty page is the snapshot's end.
        let plain = match to {
            Some(to) => format!("seq:{from}..{to}"),
            None => format!("seq:{from}"),
        };
        return Some((
            plain,
            EndScope::History,
            origin.map(|origin| origin == EndScope::RequestedRange),
            bound,
        ));
    }
    if let Some(origin) = origin {
        let range_capped = Some(origin == EndScope::RequestedRange);
        let effective_to = match (to, bound) {
            (Some(to), Some(bound)) => Some(to.min(bound)),
            (Some(to), None) => Some(to),
            (None, Some(bound)) => Some(bound),
            (None, None) => None,
        };
        let source_cursor = match effective_to {
            Some(effective_to) => format!("seq:{from}..{effective_to}"),
            None => format!("seq:{from}"),
        };
        let pairing_bound = match (origin, persisted_snapshot) {
            (EndScope::History, _) => effective_to,
            (EndScope::RequestedRange, Some(snapshot)) => {
                Some(bound.map_or(snapshot, |b| b.min(snapshot)))
            }
            (EndScope::RequestedRange, None) => effective_to,
            (EndScope::Unknown, _) => effective_to,
        };
        return Some((source_cursor, origin, range_capped, pairing_bound));
    }
    let Some(bound) = bound else {
        return Some((
            cursor.to_string(),
            if to.is_some() {
                EndScope::Unknown
            } else {
                EndScope::History
            },
            None,
            to,
        ));
    };
    let effective_to = to.map_or(bound, |to| to.min(bound));
    let scope = match to {
        None => EndScope::History,
        Some(to) if to < bound => EndScope::Unknown,
        Some(_) => EndScope::History,
    };
    Some((
        format!("seq:{from}..{effective_to}"),
        scope,
        None,
        Some(effective_to),
    ))
}

/// What a recall call asked for.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum RecallQuery {
    /// One record by its event id.
    Id(String),
    /// One record by its sequence in this branch.
    Sequence(u64),
    /// A range of sequences: `from`, optionally bounded by `to`.
    Range {
        from: u64,
        to: Option<u64>,
        /// Records this page may carry — the tool's own ceiling, not the source's.
        limit: u64,
    },
    /// The next page of the answer whose cursor this is.
    Page { cursor: String, limit: u64 },
    /// A page of one recorded output.
    Output {
        digest: String,
        offset: u64,
        max_bytes: u64,
    },
}

/// What a source answered.
#[derive(Clone, Debug, PartialEq)]
pub enum RecallAnswer {
    Records {
        records: Vec<RecallRecord>,
        /// The cursor for the next page, when there is one.
        next: Option<String>,
        /// How many records the query matches in total, when the source can say.
        total: Option<u64>,
    },
    Output {
        bytes: Vec<u8>,
        total_bytes: u64,
        offset: u64,
    },
}

/// A refusal from the source, in the tool's own vocabulary.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RecallFault {
    pub class: ErrorClass,
    pub message: String,
}

impl RecallFault {
    pub fn not_found(message: impl Into<String>) -> RecallFault {
        RecallFault {
            class: ErrorClass::NotFound,
            message: message.into(),
        }
    }

    pub fn invalid(message: impl Into<String>) -> RecallFault {
        RecallFault {
            class: ErrorClass::InvalidInput,
            message: message.into(),
        }
    }

    pub fn unavailable(message: impl Into<String>) -> RecallFault {
        RecallFault {
            class: ErrorClass::ExternalError,
            message: message.into(),
        }
    }
}

/// The read-only view a [`Recall`] tool is built on.
///
/// The scope is passed in on every call, so a source has no state of its own to widen: the
/// only thing it may answer is the branch it was asked about. An implementation lives where
/// the store does (the harness binary), not here — this crate holds no store handle.
pub trait RecallSource: Send + Sync {
    fn recall(&self, scope: &RecallScope, query: &RecallQuery)
        -> Result<RecallAnswer, RecallFault>;

    /// Answer a query for which the caller already resolved this call's snapshot bound.
    ///
    /// `snapshot_bound` is the value [`RecallSource::snapshot_upper_bound`] returned for this
    /// call, and `range_capped` records whether the listing's upper bound came from the
    /// caller's `toSequence` (`Some(true)`), the snapshot (`Some(false)`), or an unmarked legacy
    /// cursor whose origin is unknown (`None`). The default forwards to [`Self::recall`] so
    /// custom sources keep their own behaviour; a store-backed source overrides it to reuse
    /// the already-resolved bound instead of resolving the request anchor again.
    fn recall_with_bound(
        &self,
        scope: &RecallScope,
        query: &RecallQuery,
        _snapshot_bound: Option<u64>,
        _range_capped: Option<bool>,
    ) -> Result<RecallAnswer, RecallFault> {
        self.recall(scope, query)
    }

    /// Batch form of [`RecallSource::inherits`]: result `i` answers for `records[i]`.
    ///
    /// The returned vector MUST have exactly `records.len()` entries; a caller enforces
    /// scope with this vector and refuses a mismatched length rather than skipping rows.
    /// The default calls `inherits` per record; a store-backed source overrides it to resolve
    /// branch/visibility coordinates once per batch rather than once per record.
    fn inherits_many(
        &self,
        scope: &RecallScope,
        records: &[RecallRecord],
    ) -> Result<Vec<bool>, RecallFault> {
        records
            .iter()
            .map(|record| self.inherits(scope, record))
            .collect()
    }

    /// Answer a query and enforce the `inherits` scope rule on any returned records.
    ///
    /// The default composes [`Self::recall_with_bound`] (or [`Self::recall`] when `pinned` is
    /// `None`) with [`Self::inherits_many`] and fails closed if the inheritance answer count
    /// differs from the record count. A store-backed source overrides this to share one
    /// lineage visibility read between the page scan and the inheritance checks; overrides
    /// must keep the same equal-length and per-record enforcement.
    fn recall_in_scope(
        &self,
        scope: &RecallScope,
        query: &RecallQuery,
        pinned: Option<(Option<u64>, Option<bool>)>,
    ) -> Result<RecallAnswer, RecallFault> {
        let answer = match pinned {
            Some((snapshot_bound, range_capped)) => {
                self.recall_with_bound(scope, query, snapshot_bound, range_capped)?
            }
            None => self.recall(scope, query)?,
        };
        enforce_answer_scope(self, scope, answer)
    }

    /// Whether a record from `record`'s branch belongs to the history `scope` inherits.
    ///
    /// A branch reads its own records, and — for a source that knows about forks — the records
    /// of the branch it was forked from, within that fork's cut. The default is the strict
    /// rule (this branch, nothing else), so a source that says nothing about lineage keeps the
    /// narrow behaviour instead of silently widening it; a store-backed source overrides this
    /// with the same visibility coordinate its lane reads use. `Err` is a read that failed —
    /// not a record that was refused — because the two are different facts and only one of
    /// them means "do not look for it again".
    fn inherits(&self, scope: &RecallScope, record: &RecallRecord) -> Result<bool, RecallFault> {
        Ok(record.belongs_to(scope))
    }

    /// The highest position visible in `scope` when a traversal starts, used to pin an
    /// otherwise unbounded listing or search so its later pages read that same snapshot rather
    /// than chasing records appended between pages. `None` leaves the bound to the source.
    fn snapshot_upper_bound(&self, _scope: &RecallScope) -> Result<Option<u64>, RecallFault> {
        Ok(None)
    }
}

fn enforce_answer_scope<S: RecallSource + ?Sized>(
    source: &S,
    scope: &RecallScope,
    answer: RecallAnswer,
) -> Result<RecallAnswer, RecallFault> {
    if let RecallAnswer::Records { records, .. } = &answer {
        let inherited = source.inherits_many(scope, records)?;
        enforce_inherited_flags(records, &inherited, scope)?;
    }
    Ok(answer)
}

fn enforce_inherited_flags(
    records: &[RecallRecord],
    inherited: &[bool],
    scope: &RecallScope,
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
                    "recall: the log source answered with a record from {}/{} while the turn runs \
                     in {}; this tool reads one branch and the branches it inherits through a \
                     fork, and refuses the rest",
                    record.session_id,
                    record.branch_id,
                    scope.label()
                ),
            });
        }
    }
    Ok(())
}

/// Reads back the branch's own durable record.
pub struct Recall {
    source: Arc<dyn RecallSource>,
}

impl Recall {
    pub fn new(source: Arc<dyn RecallSource>) -> Recall {
        Recall { source }
    }

    /// The source's answer, with the scope enforced on the way in *and* on the way out.
    ///
    /// A source is trusted to read its own store, not to decide what this turn may see: a
    /// record outside the history this branch inherits is refused, and the refusal
    /// deliberately does not carry the record it refused.
    fn answer(&self, ctx: &ToolContext, query: &RecallQuery) -> Result<RecallAnswer, RecallFault> {
        let scope = RecallScope::of(ctx);
        self.answer_in(&scope, query, None)
    }

    /// The source's answer for an already-built scope. Search builds its scope once (so
    /// `include_self` travels with `tool=recall`); every other call uses [`Recall::answer`].
    /// `pinned` carries `(snapshot_bound, range_capped)` when the caller already resolved
    /// the snapshot for this tool call, so page reads do not re-resolve it.
    fn answer_in(
        &self,
        scope: &RecallScope,
        query: &RecallQuery,
        pinned: Option<(Option<u64>, Option<bool>)>,
    ) -> Result<RecallAnswer, RecallFault> {
        self.source.recall_in_scope(scope, query, pinned)
    }

    /// A full-text search over the branch, built by folding the source's own pages.
    ///
    /// The scan is the *same* read the listing does — [`RecallQuery::Range`] pages through the
    /// source, one page at a time, all within one upper bound pinned at the first page and carried
    /// by the cursor — so the search needs no second store path, no side index to keep honest,
    /// and no privileged access. What it adds is where the page lands: a
    /// [`TurnIndex`] groups the records under the message that opened their turn, the query is
    /// matched against that fold, and a tool result's recorded output is read through the same
    /// digest gate `recall digest=…` uses, in bounded windows, for its words. The index is
    /// rebuilt from the durable records on every call, which is why a restart cannot lose a
    /// hit and why two identical scans produce identical bytes.
    ///
    /// Three bounds, all stated in the answer: the scan reads at most
    /// [`RECALL_SEARCH_SCAN_MAX_RECORDS`] records and at most
    /// [`RECALL_SEARCH_OUTPUT_SCAN_MAX_BYTES`] of recorded output per call, and the page
    /// carries at most what the answer budget holds. Every bound hands back a cursor, and the
    /// cursor names the first *hit* the reader has not been shown — so a page that was cut can
    /// always be continued, and no hit inside the scanned window is ever stepped over. The two
    /// positions are kept apart on purpose: `from` says which record to read next, `after` says
    /// which hit was the last one delivered.
    fn search(
        &self,
        ctx: &ToolContext,
        call: &RecallSearch,
        cancel: &CancelToken,
    ) -> Result<ToolExecution, RecallFault> {
        let mut scope = RecallScope::of(ctx);
        scope.include_self = call.request.tool_name() == Some(RECALL_TOOL);
        let requested_to = call.request.to();
        let current_bound = self.source.snapshot_upper_bound(&scope)?;
        let cursor_scan_to = call.cursor.as_ref().and_then(|cursor| cursor.scan_to);
        let effective_bound = match (cursor_scan_to, current_bound) {
            (Some(bound), Some(current)) => Some(bound.min(current)),
            (Some(bound), None) => Some(bound),
            (None, current) => current,
        };
        let scan_to = match (requested_to, effective_bound) {
            (Some(to), Some(bound)) => Some(to.min(bound)),
            (Some(to), None) => Some(to),
            (None, bound) => bound,
        };
        // A caller's `toSequence` that stops before the snapshot ends bounds this scan to a
        // requested range; it is not a complete scan of the history as of this request.
        // `None` marks a cursor without the recorded flag whose origin cannot be decided
        // from the cursor itself — never re-guessed against a newer request's grown bound.
        let range_capped: Option<bool> = match call.cursor.as_ref() {
            Some(cursor) => match cursor.range_capped {
                Some(flag) => Some(flag),
                None => match requested_to {
                    None => Some(false),
                    Some(to) => match cursor.scan_to {
                        Some(scan_to) if scan_to < to => Some(false),
                        _ => None,
                    },
                },
            },
            None => Some(requested_to.is_some_and(|to| match current_bound {
                Some(bound) => to < bound,
                None => true,
            })),
        };
        // Pairing on continuation pages uses the first request's pinned snapshot bound
        // (restored from the cursor, capped by what is still visible now), never the
        // current request's grown bound.
        let pinned_pairing_bound: Option<u64> = match &call.cursor {
            Some(cursor) => {
                let cursor_bound = cursor
                    .snapshot_bound
                    .or(cursor.scan_to)
                    .or(scan_to)
                    .or(current_bound);
                match (cursor_bound, current_bound) {
                    (Some(bound), Some(current)) => Some(bound.min(current)),
                    (bound, _) => bound,
                }
            }
            None => current_bound,
        };
        let (
            mut from,
            mut output_offset,
            mut index,
            after,
            seed_turn,
            seed_opener,
            body_seen,
            output_carry,
        ) = match &call.cursor {
            Some(cursor) => (
                cursor.from,
                cursor.output_offset,
                TurnIndex::resumed(cursor.turn_before, cursor.opener_before),
                cursor.after,
                cursor.turn_before,
                cursor.opener_before,
                cursor.output_seen.clone(),
                cursor.output_carry.clone(),
            ),
            None => (1, 0, TurnIndex::new(), 0, 0, 0, Vec::new(), String::new()),
        };
        let scanned_from = from;
        let mut remaining_records = RECALL_SEARCH_SCAN_MAX_RECORDS;
        let mut remaining_output = RECALL_SEARCH_OUTPUT_SCAN_MAX_BYTES;
        let mut scanned_through = from.saturating_sub(1);
        let mut output_gaps = 0u64;
        let mut blocked: Option<BlockedOutput> = None;
        let mut matched = 0usize;
        let mut stop = ScanStop::End;
        let limit = call.limit as usize;

        'scan: while remaining_records > 0 {
            if cancel.is_cancelled() {
                // A read that was cancelled mid-scan has produced no answer; it is reported as
                // cancelled and quiescent, not as an empty page the model might read as "the
                // log holds nothing".
                let mut execution = ToolExecution::not_started(
                    ErrorClass::Cancelled,
                    "cancelled while searching the log",
                );
                execution.outcome = Outcome::CancelledQuiescent;
                return Ok(execution);
            }
            let want = remaining_records.min(RECALL_MAX_RECORDS);
            let page = self.answer_in(
                &scope,
                &RecallQuery::Range {
                    from,
                    to: scan_to,
                    limit: want,
                },
                Some((pinned_pairing_bound, range_capped)),
            )?;
            let records = match page {
                RecallAnswer::Records { records, .. } => records,
                RecallAnswer::Output { .. } => {
                    return Err(RecallFault::unavailable(
                        "recall: the log source answered a range query with output bytes",
                    ))
                }
            };
            let Some(last) = records.last() else {
                stop = ScanStop::End;
                break;
            };
            let read = records.len() as u64;
            let short = read < want;
            let next_from = last.sequence.saturating_add(1);

            for record in &records {
                // The saved byte belongs to the record the cursor named, not to whichever
                // record a store happens to return first when that one is no longer published.
                let offset = if record.sequence == from {
                    output_offset
                } else {
                    0
                };
                if !index.absorb(record) {
                    // A retried page cannot grow the index; it is still a record the scan saw.
                    scanned_through = record.sequence;
                    continue;
                }
                let narrowed = index
                    .entry(record.sequence)
                    .is_some_and(|entry| call.request.narrows_to(entry));
                let own_text = index
                    .entry(record.sequence)
                    .is_some_and(|entry| call.request.terms_match(entry));
                if narrowed && !own_text {
                    if let Some(digest) = &record.output_digest {
                        // Terms the record's own text already holds are not required again in
                        // the body: a query is an AND over the record, wherever its words sit.
                        let seeded: Vec<bool> = index
                            .entry(record.sequence)
                            .map(|entry| {
                                call.request
                                    .terms()
                                    .iter()
                                    .map(|term| entry.haystack.contains(term.text()))
                                    .collect()
                            })
                            .unwrap_or_default();
                        // A body whose earlier windows this cursor already read resumes the AND
                        // from the terms they found; a term that appeared once, before the cut,
                        // must not be demanded again.
                        let continuation = record.sequence == from && offset > 0;
                        let mut seen = if continuation && !body_seen.is_empty() {
                            body_seen.clone()
                        } else {
                            seeded
                        };
                        let initial_carry = if continuation {
                            output_carry.as_str()
                        } else {
                            ""
                        };
                        match self.scan_output(
                            ctx,
                            digest,
                            OutputResume {
                                offset,
                                carry: initial_carry,
                            },
                            &call.request,
                            &mut seen,
                            &mut remaining_output,
                        ) {
                            OutputScan::Match { at, preview } => {
                                index.attach_output_match(record.sequence, at, preview);
                            }
                            OutputScan::NoMatch => {}
                            OutputScan::Unreadable => {
                                output_gaps = output_gaps.saturating_add(1);
                            }
                            OutputScan::Blocked { resume, carry } => {
                                blocked = Some(BlockedOutput {
                                    sequence: record.sequence,
                                    resume,
                                    seen,
                                    carry,
                                });
                                stop = ScanStop::Output;
                                break 'scan;
                            }
                        }
                    }
                }
                scanned_through = record.sequence;
                let found = record.sequence > after
                    && index
                        .entry(record.sequence)
                        .is_some_and(|entry| call.request.matches(entry));
                if found {
                    matched = matched.saturating_add(1);
                    if matched > limit {
                        // One match beyond the page is what proves there is a next page, so a
                        // full page never ends with a cursor that leads to an empty answer.
                        stop = ScanStop::PageFull;
                        break 'scan;
                    }
                }
            }

            from = next_from;
            output_offset = 0;
            remaining_records = remaining_records.saturating_sub(read);
            if short {
                stop = ScanStop::End;
                break;
            }
            if remaining_records == 0 {
                stop = ScanStop::Records;
            }
        }

        let matches = index.hits(&call.request, after);
        let page: Vec<&SearchHit> = matches.iter().take(limit).collect();
        // A hit line is bounded by the excerpt width, so one always fits; the floor is what
        // guarantees the cursor can advance past it instead of stalling on a page of nothing.
        let fitted =
            fitted_lines(page.iter().map(|hit| hit.line())).max(usize::from(!page.is_empty()));
        let shown: Vec<&SearchHit> = page.iter().take(fitted).copied().collect();
        let last_shown = shown.last().copied();
        let delivered_through = last_shown.map_or(after, |hit| hit.sequence.max(after));
        let next = if shown.len() < matches.len() {
            // Scanned but not carried: continue at the record after the last *shown* hit, so
            // the hits this page left behind are read again instead of being skipped.
            let anchor = last_shown.expect("a page with undelivered matches carries one");
            Some(SearchCursor {
                digest: call.request.digest(),
                from: anchor.sequence.saturating_add(1),
                output_offset: 0,
                after: delivered_through,
                turn_before: anchor.turn,
                opener_before: anchor.turn_sequence,
                output_seen: Vec::new(),
                scan_to,
                output_carry: String::new(),
                range_capped,
                snapshot_bound: pinned_pairing_bound,
            })
        } else if let Some(blocked) = blocked {
            // The output budget stopped mid-record: resume at that record's exact byte, with
            // every hit before it already delivered, the terms the earlier windows found and
            // the tail that straddles the cut carried along, so the AND continues instead of
            // restarting from the record.
            let (turn_before, opener_before) = match index.entry_before(blocked.sequence) {
                Some(entry) => (entry.turn, entry.turn_sequence),
                None => (seed_turn, seed_opener),
            };
            Some(SearchCursor {
                digest: call.request.digest(),
                from: blocked.sequence,
                output_offset: blocked.resume,
                after: delivered_through,
                turn_before,
                opener_before,
                output_seen: blocked.seen,
                scan_to,
                output_carry: blocked.carry,
                range_capped,
                snapshot_bound: pinned_pairing_bound,
            })
        } else if stop != ScanStop::End {
            let next_from = scanned_through.saturating_add(1);
            let (turn_before, opener_before) = match index.entry(scanned_through) {
                Some(entry) => (entry.turn, entry.turn_sequence),
                None => (seed_turn, seed_opener),
            };
            Some(SearchCursor {
                digest: call.request.digest(),
                from: next_from,
                output_offset: 0,
                after: delivered_through,
                turn_before,
                opener_before,
                output_seen: Vec::new(),
                scan_to,
                output_carry: String::new(),
                range_capped,
                snapshot_bound: pinned_pairing_bound,
            })
        } else {
            None
        };
        Ok(render_search(
            &scope,
            call,
            &SearchPage {
                hits: &shown,
                spans: index.spans(),
                next: next.as_ref(),
                stop,
                output_gaps,
                omitted: matches.len().saturating_sub(shown.len()),
                scanned_from,
                scanned_through,
                after,
                range_capped,
                scan_to,
            },
        ))
    }

    /// Reads one recorded output in bounded windows until the query's terms are all found.
    ///
    /// `seen` marks the terms already accounted for: the ones the record's own text holds, and
    /// — when this is a continuation — the ones an earlier page found in the body's earlier
    /// windows. Only the rest are looked for, so a query whose words are split between the
    /// record's text and its body, or between windows of one body, is still an AND over the
    /// record. The flags are updated in place, which is what lets [`OutputScan::Blocked`] hand
    /// the caller the exact state to put in its cursor: a term found before the cut is not
    /// demanded again after it. The same holds for [`OutputResume::carry`], the tail of the
    /// previous page's last window: joining it to the next window is what finds a term
    /// straddling the cut, and [`OutputScan::Blocked`] hands the new tail back for the next
    /// page to carry.
    /// The window itself is dropped once its words are tested: what survives is the exact
    /// byte where the earliest term this window newly matched starts, and one bounded excerpt
    /// around that same position. A window
    /// that could not be read is [`OutputScan::Unreadable`], never "no match", and running out
    /// of the call's bytes or receiving an empty window before the end is
    /// [`OutputScan::Blocked`] with the exact byte to resume at — so the answer can state the
    /// gap and continue instead of claiming the branch holds nothing.
    fn scan_output(
        &self,
        ctx: &ToolContext,
        digest: &str,
        resume: OutputResume<'_>,
        request: &SearchRequest,
        seen: &mut Vec<bool>,
        remaining: &mut u64,
    ) -> OutputScan {
        let mut offset = resume.offset;
        let mut carry = resume.carry.to_string();
        if seen.len() != request.terms().len() {
            // The caller states one flag per term; a shorter vector would silently drop the
            // terms it does not name and answer a narrower query than the one asked.
            seen.resize(request.terms().len(), false);
        }
        loop {
            if *remaining == 0 {
                return OutputScan::Blocked {
                    resume: offset,
                    carry,
                };
            }
            let window = *remaining;
            let answer = match self.answer(
                ctx,
                &RecallQuery::Output {
                    digest: digest.to_string(),
                    offset,
                    max_bytes: window,
                },
            ) {
                Ok(answer) => answer,
                Err(_) => return OutputScan::Unreadable,
            };
            let RecallAnswer::Output {
                bytes, total_bytes, ..
            } = answer
            else {
                return OutputScan::Unreadable;
            };
            let read = bytes.len() as u64;
            if read == 0 {
                return if offset < total_bytes {
                    // A valid UTF-8 window too small for the next character makes no progress
                    // at this byte: that is the budget's boundary, not the body's end.
                    OutputScan::Blocked {
                        resume: offset,
                        carry,
                    }
                } else {
                    OutputScan::NoMatch
                };
            }
            *remaining = remaining.saturating_sub(read);
            let text = String::from_utf8_lossy(&bytes);
            let combined = if carry.is_empty() {
                text.to_string()
            } else {
                format!("{carry}{text}")
            };
            let lowered = combined.to_lowercase();
            let mut found_now = false;
            let mut earliest_new: Option<usize> = None;
            for (index, term) in request.terms().iter().enumerate() {
                if seen[index] {
                    continue;
                }
                if let Some(position) = lowered.find(term.text()) {
                    seen[index] = true;
                    found_now = true;
                    earliest_new = Some(match earliest_new {
                        Some(best) => best.min(position),
                        None => position,
                    });
                }
            }
            if found_now && seen.iter().all(|found| *found) {
                let located = earliest_new.and_then(|matched_at| {
                    matched_byte_offset(&combined, &lowered, matched_at, offset, carry.len(), read)
                        .map(|byte| (byte, matched_at))
                });
                return OutputScan::Match {
                    at: located.map_or(offset, |(byte, _)| byte),
                    preview: match located {
                        Some((_, position)) => excerpt_around(&combined, position),
                        None => excerpt_around_terms(&combined, &lowered, request.terms()),
                    },
                };
            }
            let next = offset.saturating_add(read);
            if next >= total_bytes {
                return OutputScan::NoMatch;
            }
            carry = tail_chars(&combined, RECALL_SEARCH_QUERY_MAX_CHARS);
            offset = next;
        }
    }
}

/// The byte in the recorded output for `matched_at`, a byte position in `lowered` of a term
/// this window newly matched.
///
/// A hit's offset is the byte a reader passes to `recall digest=… offset=…`, so it must name
/// the matched bytes rather than the start of the scan window that read them. `combined` is
/// the carried tail followed by the window of `read` bytes that starts at `window_offset`; a
/// term straddling that cut starts inside the carried tail. Every position in `lowered` maps
/// back to the same byte of `combined` only when every character's lowercase mapping keeps its
/// UTF-8 byte length: equal total length alone can hide shrinking (`K`) and growing (`İ`)
/// characters cancelling out while positions after them shift. Lossy decoding or lowercasing
/// that changes a character's byte length makes the position unprovable, so the caller keeps
/// the window start.
fn matched_byte_offset(
    combined: &str,
    lowered: &str,
    matched_at: usize,
    window_offset: u64,
    carry_bytes: usize,
    read: u64,
) -> Option<u64> {
    if lowered.len() != combined.len() || combined.len().saturating_sub(carry_bytes) as u64 != read
    {
        return None;
    }
    let lower_preserves_lengths = combined.chars().all(|character| {
        character.is_ascii()
            || character.to_lowercase().map(char::len_utf8).sum::<usize>() == character.len_utf8()
    });
    if !lower_preserves_lengths || !combined.is_char_boundary(matched_at) {
        return None;
    }
    let base = window_offset.checked_sub(carry_bytes as u64)?;
    base.checked_add(matched_at as u64)
}

/// Why one search page stopped short of the branch's end, as its answer states it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum ScanStop {
    /// The last page was short: nothing is after it.
    End,
    /// The record bound was reached.
    Records,
    /// The page was full; one more match proves the next page is not empty.
    PageFull,
    /// The output read budget was reached in the middle of a record.
    Output,
}

/// Where one recorded-output scan starts: the byte to resume at and the tail the previous
/// page read before that byte, prefixed to the first window so a term straddling the cut is
/// still found.
struct OutputResume<'a> {
    offset: u64,
    carry: &'a str,
}

/// Where an output read was cut, what its earlier windows already found, and the tail its
/// continuation prefixes to the next window so a term straddling the cut is not missed.
///
/// The flags and the carry are what the cursor carries: a body can be longer than one call
/// may read, and the terms found (or the characters seen) before the cut are not required to
/// appear again after it.
struct BlockedOutput {
    sequence: u64,
    resume: u64,
    seen: Vec<bool>,
    carry: String,
}

/// What reading one recorded output found.
enum OutputScan {
    /// The words are in it, at the exact byte the earliest newly matched term starts, with a
    /// bounded excerpt.
    Match {
        at: u64,
        preview: String,
    },
    NoMatch,
    /// The bytes could not be read (retention took them, or the store failed).
    Unreadable,
    /// The call's output budget ran out before the body was fully read; `carry` is the tail
    /// the next page's first window must be prefixed with.
    Blocked {
        resume: u64,
        carry: String,
    },
}

/// The last `chars` characters of `text`, carried across a window boundary so a term that
/// straddles the cut is still found. Bounded by the query width, so it is tiny.
fn tail_chars(text: &str, chars: usize) -> String {
    let total = text.chars().count();
    if total <= chars {
        return text.to_string();
    }
    text.chars().skip(total - chars).collect()
}

/// The arguments this tool accepts, and what each one means.
const KNOWN_ARGUMENTS: &[&str] = &[
    "id",
    "sequence",
    "fromSequence",
    "toSequence",
    "cursor",
    "limit",
    "digest",
    "offset",
    "maxBytes",
    "about",
    "tool",
    "turn",
];

fn unknown_argument(arguments: &Value) -> Option<String> {
    let object = arguments.as_object()?;
    let mut unknown: Vec<&str> = object
        .keys()
        .map(String::as_str)
        .filter(|key| !KNOWN_ARGUMENTS.contains(key))
        .collect();
    unknown.sort_unstable();
    unknown.first().map(|key| key.to_string())
}

fn string_argument<'v>(
    arguments: &'v Value,
    name: &str,
    max_chars: usize,
) -> Result<Option<&'v str>, ToolError> {
    let Some(value) = arguments.get(name) else {
        return Ok(None);
    };
    if value.is_null() {
        return Ok(None);
    }
    let Some(text) = value.as_str() else {
        return Err(ToolError::invalid_input(format!(
            "recall: {name} must be a string (got {value})"
        )));
    };
    if text.trim().is_empty() {
        return Err(ToolError::invalid_input(format!(
            "recall: {name} must not be empty"
        )));
    }
    if text.chars().count() > max_chars {
        return Err(ToolError::invalid_input(format!(
            "recall: {name} must be at most {max_chars} characters (got {})",
            text.chars().count()
        )));
    }
    Ok(Some(text))
}

fn integer_argument(arguments: &Value, name: &str) -> Result<Option<u64>, ToolError> {
    let Some(value) = arguments.get(name) else {
        return Ok(None);
    };
    if value.is_null() {
        return Ok(None);
    }
    let Some(number) = value.as_u64() else {
        return Err(ToolError::invalid_input(format!(
            "recall: {name} must be a non-negative integer (got {value})"
        )));
    };
    Ok(Some(number))
}

/// The query a call asked for, or the refusal that names what was read wrong.
///
/// Exactly one of `id`, `sequence`, `fromSequence`, `cursor` and `digest` selects what is
/// read; the rest narrow it. Ambiguity is refused instead of resolved by precedence — a
/// model that passed two of them is asking two questions.
pub fn recall_query(arguments: &Value) -> Result<RecallQuery, ToolError> {
    if let Some(unknown) = unknown_argument(arguments) {
        // A store path is the specific thing this tool must never accept, and a model that
        // sends one has to be told which argument was wrong — a silent ignore would read as
        // "the log is empty" rather than "you asked for the wrong thing".
        return Err(ToolError::invalid_input(format!(
            "recall: {unknown} is not an argument of this tool. It reads the branch this turn \
             runs in; the handles are `sequence`, `id`, `fromSequence`/`toSequence`, `cursor`, \
             `digest` with `offset`/`maxBytes` for a recorded output, and `about` for a \
             full-text search — never a database or file path"
        )));
    }
    for name in ["about", "tool", "turn"] {
        if arguments.get(name).is_some_and(|value| !value.is_null()) {
            return Err(ToolError::invalid_input(format!(
                "recall: `{name}` narrows a full-text search; a record read takes `sequence`, \
                 `id`, `fromSequence`/`toSequence` or `digest`, and searching takes `about` \
                 with optional `tool`, `turn` and `toSequence`"
            )));
        }
    }
    let id = string_argument(arguments, "id", 256)?;
    let sequence = integer_argument(arguments, "sequence")?;
    let from = integer_argument(arguments, "fromSequence")?;
    let cursor = string_argument(arguments, "cursor", 512)?;
    let digest = string_argument(arguments, "digest", 80)?;
    let limit = integer_argument(arguments, "limit")?;
    let offset = integer_argument(arguments, "offset")?;
    let max_bytes = integer_argument(arguments, "maxBytes")?;
    let to = integer_argument(arguments, "toSequence")?;

    let selectors = [
        id.is_some(),
        sequence.is_some(),
        from.is_some(),
        cursor.is_some(),
        digest.is_some(),
    ]
    .iter()
    .filter(|present| **present)
    .count();
    if selectors == 0 {
        return Err(ToolError::invalid_input(
            "recall: say what to read — `sequence`, `id`, `fromSequence` (with `cursor` for the \
             next page), `digest` for a recorded output, or `about` to search the run for words",
        ));
    }
    if selectors > 1 {
        return Err(ToolError::invalid_input(
            "recall: `id`, `sequence`, `fromSequence`, `cursor` and `digest` select different \
             things; pass one of them, and `cursor` only to continue a page",
        ));
    }

    if let Some(digest) = digest {
        if !pet_kernel::canonical::is_digest(digest) {
            return Err(ToolError::invalid_input(format!(
                "recall: digest must be sha256:<64 lowercase hex> (got {digest:?})"
            )));
        }
        if cursor.is_some() || from.is_some() || to.is_some() || id.is_some() || sequence.is_some()
        {
            return Err(ToolError::invalid_input(
                "recall: `digest` reads one recorded output with `offset`/`maxBytes`; the \
                 sequence selectors belong to a record query",
            ));
        }
        let max_bytes = max_bytes.unwrap_or(RECALL_OUTPUT_MAX_BYTES);
        if !(1..=RECALL_OUTPUT_MAX_BYTES).contains(&max_bytes) {
            return Err(ToolError::invalid_input(format!(
                "recall: maxBytes must be between 1 and {RECALL_OUTPUT_MAX_BYTES} (got {max_bytes})"
            )));
        }
        if limit.is_some() {
            return Err(ToolError::invalid_input(
                "recall: `limit` bounds records; a recorded output is bounded by `maxBytes`",
            ));
        }
        return Ok(RecallQuery::Output {
            digest: digest.to_string(),
            offset: offset.unwrap_or(0),
            max_bytes,
        });
    }

    if offset.is_some() || max_bytes.is_some() {
        // `id` reads one record, and its text is read with the same two arguments a recorded
        // output uses: a page starts at `offset` and carries at most `maxBytes`. Anything else
        // that names records — a range, a cursor — has no single text to window.
        if id.is_none() {
            return Err(ToolError::invalid_input(
                "recall: `offset` and `maxBytes` address one recorded output (with `digest`) or \
                 one record's text (with `id`), so they need one of those selectors",
            ));
        }
    }
    if let Some(limit) = limit {
        if !(1..=RECALL_MAX_RECORDS).contains(&limit) {
            return Err(ToolError::invalid_input(format!(
                "recall: limit must be between 1 and {RECALL_MAX_RECORDS} records (got {limit})"
            )));
        }
    }
    if let Some(id) = id {
        if !pet_kernel::ids::is_namespaced_id(id) {
            return Err(ToolError::invalid_input(format!(
                "recall: id must be a record id such as event:<opaque> (got {id:?})"
            )));
        }
        if from.is_some() || to.is_some() || cursor.is_some() {
            return Err(ToolError::invalid_input(
                "recall: `id` reads one record; the range arguments belong to `fromSequence`",
            ));
        }
        if let Some(max_bytes) = max_bytes {
            if !(1..=RECALL_OUTPUT_MAX_BYTES).contains(&max_bytes) {
                return Err(ToolError::invalid_input(format!(
                    "recall: maxBytes must be between 1 and {RECALL_OUTPUT_MAX_BYTES} (got \
                     {max_bytes})"
                )));
            }
        }
        return Ok(RecallQuery::Id(id.to_string()));
    }
    if let Some(sequence) = sequence {
        if sequence < 1 {
            return Err(ToolError::invalid_input(
                "recall: sequences start at 1; `sequence` must be at least 1",
            ));
        }
        if from.is_some() || to.is_some() || cursor.is_some() {
            return Err(ToolError::invalid_input(
                "recall: `sequence` reads one record; the range arguments belong to `fromSequence`",
            ));
        }
        return Ok(RecallQuery::Sequence(sequence));
    }
    if let Some(cursor) = cursor {
        if from.is_some() || to.is_some() {
            return Err(ToolError::invalid_input(
                "recall: `cursor` already carries the range it continues; pass it alone",
            ));
        }
        return Ok(RecallQuery::Page {
            cursor: cursor.to_string(),
            limit: limit.unwrap_or(RECALL_MAX_RECORDS),
        });
    }
    let from = from.unwrap_or(1);
    if from < 1 {
        return Err(ToolError::invalid_input(
            "recall: sequences start at 1; `fromSequence` must be at least 1",
        ));
    }
    if let Some(to) = to {
        if to < from {
            return Err(ToolError::invalid_input(format!(
                "recall: toSequence ({to}) must not be before fromSequence ({from})"
            )));
        }
    }
    Ok(RecallQuery::Range {
        from,
        to,
        limit: limit.unwrap_or(RECALL_MAX_RECORDS),
    })
}

/// A full-text search over the branch's own records.
///
/// It is a mode of *this* tool, not a second one: it pages the same source through
/// [`RecallQuery::Range`], renders inside the same answer budget, and continues with the same
/// kind of cursor. What it adds is the question the listing could not answer — *where* a
/// phrase comes up — and it answers with the turn, the sequence and a fragment.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RecallSearch {
    pub request: SearchRequest,
    pub cursor: Option<SearchCursor>,
    /// Matches this page may carry — the tool's own ceiling, not the scan's.
    pub limit: u64,
}

/// What one call reads: the log by position, or the log by words.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum RecallCall {
    Records(RecallQuery),
    Search(RecallSearch),
}

/// The call a set of arguments asks for, or the refusal that names what was read wrong.
///
/// The selector stays one: `about` (or a cursor a search printed) asks for a search, and every
/// other shape is the listing [`recall_query`] already defined. A model that passes `about`
/// together with `sequence` is asking two questions and is told so.
pub fn recall_call(arguments: &Value) -> Result<RecallCall, ToolError> {
    let about = arguments.get("about").is_some_and(|value| !value.is_null());
    let search_cursor = arguments
        .get("cursor")
        .and_then(Value::as_str)
        .is_some_and(SearchCursor::looks_like_search);
    if about || search_cursor {
        return Ok(RecallCall::Search(recall_search(arguments)?));
    }
    recall_query(arguments).map(RecallCall::Records)
}

fn recall_search(arguments: &Value) -> Result<RecallSearch, ToolError> {
    if let Some(unknown) = unknown_argument(arguments) {
        return Err(ToolError::invalid_input(format!(
            "recall: {unknown} is not an argument of this tool. A search takes `about` with \
             `tool`, `turn`, `toSequence` or `cursor`; a record read takes `sequence`, `id`, \
             `fromSequence`/`toSequence` or `digest` — never a database or file path"
        )));
    }
    for name in [
        "id",
        "sequence",
        "fromSequence",
        "digest",
        "offset",
        "maxBytes",
    ] {
        if arguments.get(name).is_some_and(|value| !value.is_null()) {
            return Err(ToolError::invalid_input(format!(
                "recall: `about` searches the log by words; `{name}` addresses one record or \
                 one recorded output. Pass `about` alone, narrowed by `tool`, `turn` or \
                 `toSequence`, and continue it with `cursor`"
            )));
        }
    }
    let about = string_argument(arguments, "about", RECALL_SEARCH_QUERY_MAX_CHARS)?;
    let tool = string_argument(arguments, "tool", 128)?;
    let turn = integer_argument(arguments, "turn")?;
    let to = integer_argument(arguments, "toSequence")?;
    let limit = integer_argument(arguments, "limit")?;
    let cursor = string_argument(arguments, "cursor", RECALL_SEARCH_CURSOR_MAX_CHARS)?;
    let Some(about) = about else {
        return Err(ToolError::invalid_input(
            "recall: a search page continues with `about` and `cursor` together — repeat the \
             words and pass the cursor the previous answer printed",
        ));
    };
    if let Some(limit) = limit {
        if !(1..=RECALL_MAX_RECORDS).contains(&limit) {
            return Err(ToolError::invalid_input(format!(
                "recall: limit must be between 1 and {RECALL_MAX_RECORDS} matches (got {limit})"
            )));
        }
    }
    let cursor = match cursor {
        Some(text) => Some(SearchCursor::parse(text).map_err(|error| {
            ToolError::invalid_input(format!(
                "recall: {error}; take the nextCursor a search answer printed"
            ))
        })?),
        None => None,
    };
    let request = SearchRequest::parse(about, tool, turn, to)
        .map_err(|error| ToolError::invalid_input(format!("recall: {error}")))?;
    if let Some(cursor) = &cursor {
        if cursor.digest != request.digest() {
            return Err(ToolError::invalid_input(
                "recall: this cursor continues a different search — its words, `tool`, `turn` \
                 or `toSequence` differ from the ones it was issued for. Repeat the original \
                 query with the cursor, or start a new search without it",
            ));
        }
        if !cursor.output_seen.is_empty() && cursor.output_seen.len() != request.terms().len() {
            return Err(ToolError::invalid_input(
                "recall: this cursor's partly read body carries one flag per term, and `about` \
                 names a different number of them; take the nextCursor the search answer printed",
            ));
        }
    }
    Ok(RecallSearch {
        request,
        cursor,
        limit: limit.unwrap_or(RECALL_MAX_RECORDS),
    })
}

/// One line for one record: what it is, and the handle that opens it.
fn record_line(record: &RecallRecord) -> String {
    let mut line = format!(
        "#{} {} {}",
        record.sequence, record.event_id, record.category
    );
    if let Some(tool) = &record.tool_name {
        line.push_str(&format!(" {tool}"));
    }
    line.push_str(" · ");
    line.push_str(&record.summary);
    if let Some(text) = &record.text {
        let excerpt: String = text.chars().take(RECALL_EXCERPT_CHARS).collect();
        line.push_str(&format!(" — {excerpt}"));
        if text.chars().count() > RECALL_EXCERPT_CHARS {
            // The continuation is the byte this excerpt stopped on, in the record's own text:
            // "open the id again" would show the same 400 characters and read as a loop, so a
            // listing never says that.
            line.push_str(&format!(
                " … ({} byte(s) total; read on with recall `{{\"id\":\"{}\",\"offset\":{}}}`)",
                text.len(),
                record.event_id,
                excerpt.len()
            ));
        }
    }
    if let Some(digest) = &record.output_digest {
        line.push_str(&format!(
            " — output {digest}: read it with recall digest={digest} offset=0"
        ));
    }
    line
}

/// The window of one record's own text an answer carries.
struct TextWindow {
    /// Byte offset into the record's text.
    offset: u64,
    /// The caller's own cap, when it asked for one.
    max_bytes: Option<u64>,
}

/// The text window a call asked for, read from the arguments `recall_query` already validated.
fn text_window(arguments: &Value) -> TextWindow {
    TextWindow {
        offset: arguments.get("offset").and_then(Value::as_u64).unwrap_or(0),
        max_bytes: arguments.get("maxBytes").and_then(Value::as_u64),
    }
}

/// One record's own text, rendered as a page: the locator, the window, and where the next one
/// starts.
///
/// This is the other half of an elided async-input page. The page named `recall {"id": …}`
/// because the body did not fit the request, so opening that id has to reach the **whole**
/// body — in pages when the body is longer than one answer, with the continuation printed so a
/// reader that only holds the answer can still follow it. The window is bounded by this tool's
/// own answer budget, because an answer that ignores its page is elided by the context layer
/// and the model then reads a middle it never asked for.
fn render_record_text(
    scope: &RecallScope,
    records: &[RecallRecord],
    arguments: &Value,
) -> Result<Option<ToolExecution>, RecallFault> {
    let [record] = records else {
        return Ok(None);
    };
    let Some(text) = record.text.as_deref().filter(|text| !text.is_empty()) else {
        return Ok(None);
    };
    let locator = format!(
        "#{} {} {} · {}",
        record.sequence, record.event_id, record.category, record.summary
    );
    let used = locator.len() + 1;
    let room = (RECALL_ANSWER_BYTES as usize)
        .saturating_sub(used + crate::ANSWER_TRAILER_RESERVE_BYTES + 1);
    if room == 0 {
        // A locator that already spends the answer leaves no page to carry text: the ordinary
        // record line is the honest answer, not a text page of zero bytes.
        return Ok(None);
    }
    let window = text_window(arguments);
    let total = text.len();
    let start = window.offset.min(total as u64) as usize;
    if !text.is_char_boundary(start) {
        return Err(RecallFault::invalid(
            "recall: offset is inside a UTF-8 character; use the previous nextOffset",
        ));
    }
    let wanted = window.max_bytes.unwrap_or(room as u64).min(room as u64) as usize;
    let mut end = start.saturating_add(wanted).min(total);
    while end > start && !text.is_char_boundary(end) {
        end -= 1;
    }
    if end == start && start < total {
        return Err(RecallFault::invalid(
            "recall: maxBytes is too small to carry one UTF-8 character; use at least 4",
        ));
    }
    let next = (end < total).then_some(end as u64);
    let trailer = match next {
        Some(next) => {
            let id = serde_json::to_string(&record.event_id).unwrap_or_else(|_| "\"\"".into());
            format!("read on with recall `{{\"id\":{id},\"offset\":{next}}}`")
        }
        None => "end of the record text".to_string(),
    };
    let body = format!(
        "{locator}\n{}\n[record text: {} of {} byte(s) at offset {}; {trailer}]",
        &text[start..end],
        end - start,
        total,
        start
    );
    let summary = match next {
        Some(next) => format!(
            "read {} of {total} byte(s) at offset {start} of {}; continue with recall \
             `{{\"id\":\"{}\",\"offset\":{next}}}`",
            end - start,
            record.event_id,
            record.event_id
        ),
        None => format!(
            "read the last {} of {total} byte(s) of {}",
            end - start,
            record.event_id
        ),
    };
    let details = json!({
        "scope": {"sessionId": scope.session_id, "branchId": scope.branch_id},
        "records": [record_json(record)],
        "nextCursor": Value::Null,
        "total": 1,
        "listed": 1,
        "omitted": 0,
        "textOffset": start,
        "textBytes": end - start,
        "textTotalBytes": total,
        "textNextOffset": next,
        "continuation": match next {
            Some(next) => json!({
                "tool": RECALL_TOOL,
                "arguments": {"id": record.event_id, "offset": next},
            }),
            None => Value::Null,
        },
    });
    let mut execution = ToolExecution::succeeded(summary, body.into_bytes());
    execution.truncated = next.is_some();
    execution.side_effect_started = false;
    execution.details = Some(details);
    Ok(Some(execution))
}

impl Tool for Recall {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: RECALL_TOOL.to_string(),
            implementation_version: RECALL_VERSION.to_string(),
            effect_class: EffectClass::Read,
            risk_level: RiskLevel::Low,
            read_only: true,
            concurrent_safe: true,
            timeout_ms: 5_000,
            max_output_bytes: RECALL_ANSWER_BYTES,
            approval_requirement: ApprovalRequirement::None,
            description: "Read earlier history — records compaction summarizes, calls, outputs \
                          — from this branch's durable log. Read-only, session/branch-scoped. \
                          List with `fromSequence` (optional `toSequence`), open one by \
                          `id`/`sequence`, continue with `cursor`, read long tool results by \
                          `digest` with `offset`/`maxBytes`. Search with `about`: all words (or \
                          quoted phrases) must appear; hits give turn/sequence; `cursor` \
                          continues. No hits says so, not an error."
                .to_string(),
            parameters: json!({
                "type": "object",
                "properties": {
                    "id": {
                        "type": "string",
                        "description": "Record id (event:...); opens it."
                    },
                    "sequence": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "Record at this branch sequence."
                    },
                    "fromSequence": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "Start listing at this sequence."
                    },
                    "toSequence": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "Stop at this sequence, inclusive."
                    },
                    "cursor": {
                        "type": "string",
                        "description": "Previous `nextCursor` for next page (search repeats \
                                        `about`)."
                    },
                    "about": {
                        "type": "string",
                        "description": "Words in branch records (messages/answers/calls/\
                                        summaries); all terms required, quote for adjacency; hits \
                                        give turn/sequence, `cursor` continues."
                    },
                    "tool": {
                        "type": "string",
                        "description": "Only records naming this tool; narrows `about`."
                    },
                    "turn": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "Only this turn (1-based user-message ordinal); \
                                        narrows `about`."
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": RECALL_MAX_RECORDS,
                        "description": format!(
                            "Max records/page (max {RECALL_MAX_RECORDS})."
                        )
                    },
                    "digest": {
                        "type": "string",
                        "description": "Output digest (sha256:...), as printed; reads bytes in \
                                        pages."
                    },
                    "offset": {
                        "type": "integer",
                        "minimum": 0,
                        "description": "Byte offset; needs `digest` (recorded output) or `id` (record text)."
                    },
                    "maxBytes": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": RECALL_OUTPUT_MAX_BYTES,
                        "description": format!(
                            "Max bytes/output page (max {RECALL_OUTPUT_MAX_BYTES})."
                        )
                    }
                }
            }),
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        // The query is validated before anything is read, and `execute` reads the same
        // arguments through the same function, so the page that was authorized is the page
        // that is answered.
        recall_call(arguments)?;
        let scope = RecallScope::of(ctx);
        let observation = TargetObservation {
            normalized: format!("{RECALL_TOOL}:{}", scope.label()),
            target_kind: TargetKind::Unknown,
            version_state: VersionState::Unknown,
            version: None,
            object_identity: Some(format!("log:{}", scope.label())),
        };
        build_prepared(
            &self.descriptor(),
            operation_id(ctx)?,
            arguments,
            observation,
            None,
        )
    }

    fn recheck(
        &self,
        _prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        // A log is append-only: what the record said when the call was authorized is what it
        // says when the call runs, and a new record after it does not change the old ones.
        Ok(RecheckOutcome::proceed())
    }

    fn execute<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        ctx: ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            if cancel.is_cancelled() {
                return ToolExecution::not_started(ErrorClass::Cancelled, "cancelled before start");
            }
            let call = match recall_call(&prepared.arguments) {
                Ok(call) => call,
                Err(error) => return ToolExecution::not_started(error.class, error.message),
            };
            let query = match call {
                RecallCall::Records(query) => query,
                RecallCall::Search(search) => {
                    return match self.search(&ctx, &search, &cancel) {
                        Ok(execution) => execution,
                        Err(fault) => fault_execution(fault),
                    };
                }
            };
            let scope = RecallScope::of(&ctx);
            // Pin the snapshot before the first read: every listing query — an explicit
            // `toSequence` included, a legacy `seq:N` cursor included — reads up to the bound
            // this request saw, and a budget-fitted `with_limit` re-read asks for that same
            // bound, never a newer live tail after concurrent appends. Sources whose default
            // `snapshot_upper_bound` is `None` keep the original query untouched.
            let mut end_scope = None;
            let mut pinned_snapshot = None;
            let query = match &query {
                RecallQuery::Range { from, to, limit } => {
                    match self.source.snapshot_upper_bound(&scope) {
                        Ok(bound) => {
                            let range_capped = to.is_some_and(|to| match bound {
                                Some(bound) => to < bound,
                                None => true,
                            });
                            end_scope = Some(if range_capped {
                                EndScope::RequestedRange
                            } else {
                                EndScope::History
                            });
                            pinned_snapshot = Some((bound, Some(range_capped)));
                            match bound {
                                Some(bound) => {
                                    let effective_to = to.map_or(bound, |to| to.min(bound));
                                    RecallQuery::Range {
                                        from: *from,
                                        to: Some(effective_to),
                                        limit: *limit,
                                    }
                                }
                                None => query.clone(),
                            }
                        }
                        Err(fault) => return fault_execution(fault),
                    }
                }
                RecallQuery::Page { cursor, limit } => {
                    match self.source.snapshot_upper_bound(&scope) {
                        Ok(bound) => match normalize_page_cursor(cursor, bound) {
                            Some((cursor, scope, range_capped, pairing_bound)) => {
                                end_scope = Some(scope);
                                pinned_snapshot = Some((pairing_bound, range_capped));
                                RecallQuery::Page {
                                    cursor,
                                    limit: *limit,
                                }
                            }
                            None => {
                                end_scope = Some(EndScope::History);
                                pinned_snapshot = Some((bound, None));
                                query.clone()
                            }
                        },
                        Err(fault) => return fault_execution(fault),
                    }
                }
                _ => query.clone(),
            };
            match self.answer_in(&scope, &query, pinned_snapshot) {
                Ok(RecallAnswer::Records {
                    records,
                    next,
                    total,
                }) => {
                    // Opening one record by id is how an elided page's own reference is
                    // followed, so that read carries the record's text in pages. A listing is
                    // left alone: its cursor is the thing that continues it, and a single-record
                    // page of a listing must never lose it.
                    if matches!(query, RecallQuery::Id(_)) {
                        match render_record_text(&scope, &records, &prepared.arguments) {
                            Ok(Some(execution)) => return execution,
                            Ok(None) => {}
                            Err(fault) => return fault_execution(fault),
                        }
                    }
                    // A page is authoritative about where the *next* page starts. When the
                    // answer budget drops some of the records this page scanned, handing back
                    // the source's cursor would skip exactly those records: the cursor points
                    // past the last record the source read, not past the last one the model
                    // saw (2026-12-02 review, `recall` list: #1-#4 shown, cursor at #21).
                    // So the page is re-read with a limit equal to what actually fits, which
                    // puts the cursor right after the last shown record.
                    let fitted = fitted_records(&records);
                    let (records, next, total) = if fitted < records.len() {
                        match query.with_limit(fitted.max(1) as u64) {
                            Some(narrowed) => {
                                match self.answer_in(&scope, &narrowed, pinned_snapshot) {
                                    Ok(RecallAnswer::Records {
                                        records: narrowed_records,
                                        next: narrowed_next,
                                        total: narrowed_total,
                                    }) if narrowed_records.len() <= records.len() => {
                                        (narrowed_records, narrowed_next, narrowed_total)
                                    }
                                    _ => (records, next, total),
                                }
                            }
                            None => (records, next, total),
                        }
                    } else {
                        (records, next, total)
                    };
                    let mut execution =
                        render_records(&scope, &records, next.as_deref(), total, end_scope);
                    execution.side_effect_started = false;
                    execution
                }
                Ok(RecallAnswer::Output {
                    bytes,
                    total_bytes,
                    offset,
                }) => {
                    let read = bytes.len() as u64;
                    if read == 0 && offset < total_bytes {
                        // `output_page` keeps returning an empty window for the search's
                        // internal Blocked resume, but a direct digest page must never
                        // succeed with a continuation at the unchanged offset.
                        return fault_execution(RecallFault::invalid(
                            "recall: maxBytes is too small to carry one UTF-8 character; use at least 4",
                        ));
                    }
                    let next = offset + read;
                    let eof = next >= total_bytes;
                    let mut summary = if total_bytes == 0 {
                        format!("the recorded output of {} is empty", scope.label())
                    } else {
                        format!(
                            "read {read} of {total_bytes} byte(s) at offset {offset} of a \
                             recorded output"
                        )
                    };
                    if !eof {
                        let next_call = json!({
                            "digest": preview_digest(&prepared.arguments),
                            "offset": next,
                        });
                        summary.push_str(&format!("; continue with recall {next_call}"));
                    }
                    let details = json!({
                        "scope": {"sessionId": scope.session_id, "branchId": scope.branch_id},
                        "offset": offset,
                        "bytesRead": read,
                        "totalBytes": total_bytes,
                        "eof": eof,
                        "nextOffset": if eof { Value::Null } else { json!(next) },
                        "continuation": if eof {
                            Value::Null
                        } else {
                            json!({
                                "tool": RECALL_TOOL,
                                "arguments": {
                                    "digest": preview_digest(&prepared.arguments),
                                    "offset": next,
                                    "maxBytes": RECALL_OUTPUT_MAX_BYTES,
                                }
                            })
                        },
                    });
                    let mut execution = ToolExecution::succeeded(summary, bytes);
                    execution.truncated = !eof;
                    execution.side_effect_started = false;
                    execution.details = Some(details);
                    execution
                }
                Err(fault) => fault_execution(fault),
            }
        })
    }
}

/// A refusal from the source, as an execution the loop can record.
fn fault_execution(fault: RecallFault) -> ToolExecution {
    ToolExecution {
        outcome: if fault.class == ErrorClass::NotFound {
            Outcome::Failed
        } else {
            Outcome::NotStarted
        },
        summary: fault.message,
        output: None,
        output_digest: None,
        exit_code: None,
        error_class: Some(fault.class),
        truncated: false,
        execution_quiescent: true,
        side_effect_started: false,
        details: None,
    }
}

/// The digest the answer's continuation should carry back.
fn preview_digest(arguments: &Value) -> Value {
    arguments.get("digest").cloned().unwrap_or(Value::Null)
}

/// How many of these lines fit the answer budget — the one rule both listings obey.
///
/// A page that ignores the budget is a page the context layer elides, and an elided middle is
/// the loop this tool exists to end; a page that fits is one the model can read whole. Every
/// listing here counts with the same walk, so "does it fit" cannot be answered two ways.
pub(crate) fn fitted_lines(lines: impl IntoIterator<Item = String>) -> usize {
    let mut budget = crate::AnswerBudget::new(RECALL_ANSWER_BYTES as usize);
    lines
        .into_iter()
        .take_while(|line| budget.take(line))
        .count()
}

/// How many of these records fit the answer budget.
///
/// The count is what lets a page be re-read with a limit that matches the answer, so the
/// cursor a reader follows starts at the first record it has not seen yet.
pub(crate) fn fitted_records(records: &[RecallRecord]) -> usize {
    fitted_lines(records.iter().map(record_line))
}

/// What one search call scanned and what it carries, as the renderer states it.
struct SearchPage<'a> {
    hits: &'a [&'a SearchHit],
    spans: &'a [TurnSpan],
    next: Option<&'a SearchCursor>,
    stop: ScanStop,
    output_gaps: u64,
    omitted: usize,
    scanned_from: u64,
    scanned_through: u64,
    after: u64,
    range_capped: Option<bool>,
    scan_to: Option<u64>,
}

/// The search page: what matched, where it sits, and how to read on.
///
/// Three facts are always stated, because each one is a way a search could mislead: how far
/// the scan reached (`complete`, `scannedFrom`–`scannedThrough`, unreadable outputs), how many
/// matches the page carried, and the cursor that continues it. A page with no matches says so
/// in its summary and is still a successful answer — "the log does not hold this" is a fact,
/// not a fault; when some output could not be read, the answer says that too instead of
/// letting "nothing matched" cover bytes it never saw. The end is stated for what it is: the
/// requested `toSequence` range, the end of this request's snapshot, or the whole branch.
fn render_search(scope: &RecallScope, call: &RecallSearch, page: &SearchPage<'_>) -> ToolExecution {
    let SearchPage {
        hits,
        spans,
        next,
        stop,
        output_gaps,
        omitted,
        scanned_from,
        scanned_through,
        after,
        range_capped,
        scan_to,
    } = *page;
    let query = call.request.describe();
    let complete = stop == ScanStop::End && output_gaps == 0 && range_capped == Some(false);
    let end_label = match range_capped {
        Some(true) => match call.request.to() {
            Some(to) => format!("the requested range (toSequence={to})"),
            None => "the requested range".to_string(),
        },
        Some(false) => match scan_to {
            Some(bound) => format!("the end of this request's snapshot at #{bound}"),
            None => "the whole branch".to_string(),
        },
        None => match scan_to {
            Some(bound) => {
                format!("the pinned scan upper bound at #{bound} (legacy cursor origin unrecorded)")
            }
            None => "the pinned scan range (legacy cursor origin unrecorded)".to_string(),
        },
    };
    let mut coverage = if stop == ScanStop::End {
        if scanned_through < scanned_from {
            format!("the scan starts at #{scanned_from} ({end_label})")
        } else {
            format!("scanned #{scanned_from}–#{scanned_through}, {end_label}")
        }
    } else if scanned_through < scanned_from {
        format!("the scan starts at #{scanned_from}")
    } else {
        let reason = match stop {
            ScanStop::Records => "where the scan stopped at its bound",
            ScanStop::PageFull => "where the page was full",
            ScanStop::Output => "where the output read budget stopped it",
            ScanStop::End => "at the end of the branch",
        };
        format!("scanned #{scanned_from}–#{scanned_through}, {reason}")
    };
    if output_gaps > 0 {
        coverage.push_str(&format!("; {output_gaps} tool output(s) could not be read"));
    }
    let next_text = next.map(SearchCursor::format);

    let mut lines = Vec::with_capacity(hits.len());
    for hit in hits {
        lines.push(hit.line());
    }
    let mut body = lines.join("\n");
    if !body.is_empty() {
        body.push('\n');
    }
    body.push_str(&format!(
        "[search: {} match(es) shown, {omitted} not carried; {coverage}{}]",
        lines.len(),
        match &next_text {
            Some(cursor) => {
                format!("; continue with recall about=… (the same words) cursor={cursor}")
            }
            None => String::new(),
        }
    ));

    let summary = if hits.is_empty() {
        if after > 0 {
            format!(
                "no further record in {} matches {query} after #{after}; {coverage}",
                scope.label()
            )
        } else if range_capped == Some(true) {
            format!(
                "no record in {} matches {query} within the requested range; {coverage}",
                scope.label()
            )
        } else {
            format!("no record in {} matches {query}; {coverage}", scope.label())
        }
    } else {
        format!(
            "{} match(es) for {query} in {}; {coverage}",
            hits.len(),
            scope.label()
        )
    };
    let details = json!({
        "scope": {"sessionId": scope.session_id, "branchId": scope.branch_id},
        "query": {
            "terms": call.request.terms().iter().map(|term| term.text()).collect::<Vec<_>>(),
            "tool": call.request.tool_name(),
            "turn": call.request.turn(),
            "toSequence": call.request.to(),
        },
        "indexSource": "scan",
        "complete": complete,
        "outputGaps": output_gaps,
        "scannedFrom": scanned_from,
        "scannedThrough": scanned_through,
        "scanTo": scan_to,
        "turns": spans,
        "hits": hits,
        "listed": lines.len(),
        "omitted": omitted,
        "nextCursor": next_text,
    });
    let mut execution = ToolExecution::succeeded(summary, body.into_bytes());
    execution.truncated = next.is_some() || omitted > 0 || output_gaps > 0 || stop != ScanStop::End;
    execution.side_effect_started = false;
    execution.details = Some(details);
    execution
}

/// The records page: one line per record inside the declared answer budget, plus the cursor
/// that continues it. A page that was cut says so, because an answer that silently stops is
/// an answer that reads as "that is all of it". `end_scope` states what a finished listing
/// ended at, so a caller-supplied range is never reported as the end of history.
fn render_records(
    scope: &RecallScope,
    records: &[RecallRecord],
    next: Option<&str>,
    total: Option<u64>,
    end_scope: Option<EndScope>,
) -> ToolExecution {
    let header = match total {
        Some(total) => format!(
            "{} record(s) from {} ({} shown)",
            total,
            scope.label(),
            records.len()
        ),
        None => format!("{} record(s) from {}", records.len(), scope.label()),
    };
    if records.is_empty() {
        let end_of_history: Option<bool> = if next.is_some() {
            Some(false)
        } else {
            match end_scope {
                Some(EndScope::RequestedRange) => Some(false),
                Some(EndScope::Unknown) => None,
                _ => Some(true),
            }
        };
        let (summary, history) = if end_of_history == Some(true) {
            (
                format!(
                    "no record in {} matches that query; no model-visible history in this range \
                     as of this request",
                    scope.label()
                ),
                "no model-visible records in this range as of this request; nothing further to \
                 read"
                    .to_string(),
            )
        } else if end_of_history.is_none() {
            (
                format!(
                    "no model-visible record in {} up to the cursor's pinned upper bound (cursor \
                     upper-bound origin unrecorded)",
                    scope.label()
                ),
                "no model-visible records up to the cursor's pinned upper bound; whether the \
                 cursor stopped at a requested range or an earlier snapshot is unrecorded"
                    .to_string(),
            )
        } else {
            (
                format!(
                    "no model-visible record in {} within the requested range; the range ends \
                     here and history may continue after it",
                    scope.label()
                ),
                "no model-visible records in the requested range; the range ends here and \
                 history may continue after it"
                    .to_string(),
            )
        };
        let body = format!("{header}\n[history: {history}]");
        let details = json!({
            "scope": {"sessionId": scope.session_id, "branchId": scope.branch_id},
            "records": [],
            "nextCursor": Value::Null,
            "total": total,
            "listed": 0,
            "omitted": 0,
            "endOfRange": true,
            "endOfHistory": end_of_history,
        });
        let mut execution = ToolExecution::succeeded(summary, body.into_bytes());
        execution.side_effect_started = false;
        execution.details = Some(details);
        return execution;
    }
    let mut budget = crate::AnswerBudget::new(RECALL_ANSWER_BYTES as usize);
    let mut lines = Vec::new();
    let mut omitted = 0usize;
    for record in records {
        let line = record_line(record);
        if !budget.take(&line) {
            omitted += 1;
            continue;
        }
        lines.push(line);
    }
    let mut body = lines.join("\n");
    let mut summary = header.clone();
    let end_of_listing = end_scope.is_some() && next.is_none() && omitted == 0;
    let end_of_history: Option<bool> = if !end_of_listing {
        Some(false)
    } else {
        match end_scope {
            Some(EndScope::History) => Some(true),
            Some(EndScope::RequestedRange) => Some(false),
            Some(EndScope::Unknown) => None,
            None => Some(false),
        }
    };
    if omitted > 0 || next.is_some() {
        if !body.is_empty() {
            body.push('\n');
        }
        let cursor = next.map(str::to_string).unwrap_or_default();
        body.push_str(&format!(
            "[page: {} record(s) listed, {} not carried{}{}]",
            lines.len(),
            omitted,
            if cursor.is_empty() {
                String::new()
            } else {
                format!("; continue with recall cursor={cursor}")
            },
            match total {
                Some(total) => format!("; {total} in total"),
                None => String::new(),
            }
        ));
        summary.push_str(&format!(
            "; {} record(s) listed{}",
            lines.len(),
            if cursor.is_empty() {
                String::new()
            } else {
                format!(", continue with cursor={cursor}")
            }
        ));
    } else if end_of_listing {
        let last_sequence = records.last().map(|record| record.sequence).unwrap_or(0);
        if !body.is_empty() {
            body.push('\n');
        }
        match end_scope {
            Some(EndScope::History) => {
                body.push_str(&format!(
                    "[page: end of this range at sequence #{last_sequence}; {} record(s) listed; \
                     no further model-visible history as of this request]",
                    lines.len()
                ));
                summary.push_str(&format!(
                    "; end of this range at #{last_sequence} (no further model-visible history as \
                     of this request)"
                ));
            }
            Some(EndScope::RequestedRange) => {
                body.push_str(&format!(
                    "[page: end of the requested range at sequence #{last_sequence}; {} record(s) \
                     listed; history may continue after this range]",
                    lines.len()
                ));
                summary.push_str(&format!(
                    "; end of the requested range at #{last_sequence} (history may continue after it)"
                ));
            }
            _ => {
                body.push_str(&format!(
                    "[page: end of the listed range at sequence #{last_sequence}; {} record(s) \
                     listed; this cursor's upper-bound origin is unrecorded]",
                    lines.len()
                ));
                summary.push_str(&format!("; end of the listed range at #{last_sequence}"));
            }
        }
    }
    let records_json: Vec<Value> = records.iter().map(record_json).collect();
    let details = json!({
        "scope": {"sessionId": scope.session_id, "branchId": scope.branch_id},
        "records": records_json,
        "nextCursor": next,
        "total": total,
        "listed": lines.len(),
        "omitted": omitted,
        "endOfRange": end_of_listing,
        "endOfHistory": end_of_history,
    });
    let mut execution = ToolExecution::succeeded(summary, body.into_bytes());
    execution.truncated = omitted > 0 || next.is_some();
    execution.details = Some(details);
    execution
}

fn record_json(record: &RecallRecord) -> Value {
    json!({
        "eventId": record.event_id,
        "sequence": record.sequence,
        "category": record.category,
        "summary": record.summary,
        "text": record.text,
        "toolName": record.tool_name,
        "outputDigest": record.output_digest,
    })
}
