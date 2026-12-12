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
const RECALL_EXCERPT_CHARS: usize = 400;

/// The branch a recall call may read.
///
/// It is built from the turn's identity and from nothing else: a caller that could name its
/// own scope could read another session's history, and no argument of this tool takes one.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RecallScope {
    pub profile_id: String,
    pub session_id: String,
    pub branch_id: String,
}

impl RecallScope {
    pub fn of(ctx: &ToolContext) -> RecallScope {
        RecallScope {
            profile_id: ctx.identity.profile_id.clone(),
            session_id: ctx.identity.session_id.clone(),
            branch_id: ctx.identity.branch_id.clone(),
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
    /// record from another session or branch is refused, and the refusal deliberately does
    /// not carry the record it refused.
    fn answer(&self, ctx: &ToolContext, query: &RecallQuery) -> Result<RecallAnswer, RecallFault> {
        let scope = RecallScope::of(ctx);
        let answer = self.source.recall(&scope, query)?;
        match &answer {
            RecallAnswer::Records { records, .. } => {
                let foreign = records.iter().find(|record| !record.belongs_to(&scope));
                if let Some(record) = foreign {
                    return Err(RecallFault {
                        class: ErrorClass::ExternalError,
                        message: format!(
                            "recall: the log source answered with a record from {}/{} while the \
                             turn runs in {}; this tool reads one branch and refuses the rest",
                            record.session_id,
                            record.branch_id,
                            scope.label()
                        ),
                    });
                }
            }
            RecallAnswer::Output { .. } => {
                // The bytes belong to whatever digest the source resolved, and the source
                // resolves digests only against this scope's records.
            }
        }
        Ok(answer)
    }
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
             and `digest` with `offset`/`maxBytes` for a recorded output — never a database or \
             file path"
        )));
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
             next page), or `digest` for a recorded output",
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
        return Err(ToolError::invalid_input(
            "recall: `offset` and `maxBytes` address a recorded output, so they need `digest`",
        ));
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
            line.push_str(&format!(
                " … ({} character(s) total; open id={} for the record)",
                text.chars().count(),
                record.event_id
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
            description: "Read back what happened earlier in this conversation — the records a \
                          compaction summarizes, the calls that were made, and the outputs they \
                          produced — from this branch's durable log. Read-only, and scoped to \
                          the session and branch this turn runs in: there is no database or file \
                          to name. List with `fromSequence` (optionally `toSequence`), open one \
                          record by `id` or `sequence`, continue a page with `cursor`, and read \
                          a tool result that was too long to show by its `digest` with \
                          `offset`/`maxBytes`."
                .to_string(),
            parameters: json!({
                "type": "object",
                "properties": {
                    "id": {
                        "type": "string",
                        "description": "A record id, as an earlier answer printed it (event:...). \
                                        Opens that one record."
                    },
                    "sequence": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "Opens the record at this sequence in this branch."
                    },
                    "fromSequence": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "Lists records from this sequence upwards. Defaults the \
                                        direction of a listing; pass without the other selectors."
                    },
                    "toSequence": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "Stops the listing at this sequence, inclusive."
                    },
                    "cursor": {
                        "type": "string",
                        "description": "The `nextCursor` of a previous listing: reads the next \
                                        page of exactly that listing."
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": RECALL_MAX_RECORDS,
                        "description": format!(
                            "Records this page may carry, at most {RECALL_MAX_RECORDS}."
                        )
                    },
                    "digest": {
                        "type": "string",
                        "description": "A recorded output's digest (sha256:...), as a tool \
                                        result line printed it. Reads its bytes in pages, for a \
                                        result that was too long to carry inline."
                    },
                    "offset": {
                        "type": "integer",
                        "minimum": 0,
                        "description": "Byte offset into a recorded output; needs `digest`."
                    },
                    "maxBytes": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": RECALL_OUTPUT_MAX_BYTES,
                        "description": format!(
                            "Bytes one page of a recorded output may carry, at most \
                             {RECALL_OUTPUT_MAX_BYTES}."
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
        recall_query(arguments)?;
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
            let query = match recall_query(&prepared.arguments) {
                Ok(query) => query,
                Err(error) => return ToolExecution::not_started(error.class, error.message),
            };
            let scope = RecallScope::of(&ctx);
            match self.answer(&ctx, &query) {
                Ok(RecallAnswer::Records {
                    records,
                    next,
                    total,
                }) => {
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
                            Some(narrowed) => match self.answer(&ctx, &narrowed) {
                                Ok(RecallAnswer::Records {
                                    records: narrowed_records,
                                    next: narrowed_next,
                                    total: narrowed_total,
                                }) if narrowed_records.len() <= records.len() => {
                                    (narrowed_records, narrowed_next, narrowed_total)
                                }
                                _ => (records, next, total),
                            },
                            None => (records, next, total),
                        }
                    } else {
                        (records, next, total)
                    };
                    let mut execution = render_records(&scope, &records, next.as_deref(), total);
                    execution.side_effect_started = false;
                    execution
                }
                Ok(RecallAnswer::Output {
                    bytes,
                    total_bytes,
                    offset,
                }) => {
                    let read = bytes.len() as u64;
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
                        summary.push_str(&format!("; continue with recall digest=… offset={next}"));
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
                Err(fault) => ToolExecution {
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
                },
            }
        })
    }
}

/// The digest the answer's continuation should carry back.
fn preview_digest(arguments: &Value) -> Value {
    arguments.get("digest").cloned().unwrap_or(Value::Null)
}

/// How many of these records fit the answer budget — the same budget `render_records` uses.
///
/// The count is what lets a page be re-read with a limit that matches the answer, so the
/// cursor a reader follows starts at the first record it has not seen yet.
pub(crate) fn fitted_records(records: &[RecallRecord]) -> usize {
    let mut budget = crate::AnswerBudget::new(RECALL_ANSWER_BYTES as usize);
    records
        .iter()
        .take_while(|record| budget.take(&record_line(record)))
        .count()
}

/// The records page: one line per record inside the declared answer budget, plus the cursor
/// that continues it. A page that was cut says so, because an answer that silently stops is
/// an answer that reads as "that is all of it".
fn render_records(
    scope: &RecallScope,
    records: &[RecallRecord],
    next: Option<&str>,
    total: Option<u64>,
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
        return ToolExecution::succeeded(
            format!("no record in {} matches that query", scope.label()),
            header.into_bytes(),
        );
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
    }
    let records_json: Vec<Value> = records.iter().map(record_json).collect();
    let details = json!({
        "scope": {"sessionId": scope.session_id, "branchId": scope.branch_id},
        "records": records_json,
        "nextCursor": next,
        "total": total,
        "listed": lines.len(),
        "omitted": omitted,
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
