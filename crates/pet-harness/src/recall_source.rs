//! The `recall` tool's data source, on the harness's own store (X10 / A06).
//!
//! `pet-tools` implements the tool but holds no store handle, and `pet-tools -> pet-store`
//! is not an edge this architecture allows. The harness already depends on both, so the
//! source lives here: [`StoreRecall`] answers a [`RecallQuery`] out of the branch the turn
//! is running in, and nothing else.
//!
//! Three rules, because each one is a way this could go wrong:
//!
//! * **Unpublished rows are not history.** Every read goes through
//!   [`Store::read_events`]/[`Store::read_recent_events`]/[`Store::event_by_id`], which only
//!   serve `published_at IS NOT NULL` rows: a record a turn has not settled is not something
//!   the model may quote back to itself.
//! * **A digest is read through the same gate `blob.read` uses.** [`Store::read_referenced_blob`]
//!   is one leased decision, so retention cannot take the bytes away between "is it
//!   referenced?" and "give me the bytes". Bytes no record references are refused, never
//!   served from the raw blob table.
//! * **A page says how to continue.** Its cursor carries the next sequence and any original
//!   upper bound, so the next page continues the same range.

use std::sync::Arc;

use serde_json::Value;

use pet_kernel::event::{Category, EventEnvelope};
use pet_store::{ReferencedBlob, Store, StoreError};
use pet_tools::{RecallAnswer, RecallFault, RecallQuery, RecallRecord, RecallScope, RecallSource};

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

    /// One record, as the tool may report it.
    fn record(&self, event: &EventEnvelope) -> RecallRecord {
        let payload = &event.payload;
        let (summary, tool_name) = describe(event);
        RecallRecord {
            event_id: event.event_id.clone(),
            sequence: event.sequence,
            category: category_name(event.category).to_string(),
            session_id: event.identity.session_id.clone(),
            branch_id: event.identity.branch_id.clone(),
            summary,
            text: self.text_of(event),
            tool_name,
            output_digest: payload
                .get("outputDigest")
                .and_then(Value::as_str)
                .map(str::to_string)
                .filter(|digest| !digest.is_empty()),
        }
    }

    /// The text a record itself holds — the user's words, the model's answer.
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
            _ => None,
        }
    }

    /// One page of records from `from` upwards, bounded by `limit` and optionally by `to`.
    fn range(
        &self,
        scope: &RecallScope,
        from: u64,
        to: Option<u64>,
        limit: u64,
    ) -> Result<RecallAnswer, RecallFault> {
        // One extra row answers "is there another page?" without a second query and without
        // counting work the tool's own ceiling does not need.
        let want = limit.saturating_add(1).min(u32::MAX as u64) as u32;
        let mut events = self
            .store
            .read_events(&scope.session_id, &scope.branch_id, from, want)
            .map_err(StoreRecall::fault)?;
        if let Some(to) = to {
            events.retain(|event| event.sequence <= to);
        }
        let mut next = None;
        if events.len() as u64 > limit {
            events.truncate(limit as usize);
            next = events
                .last()
                .and_then(|event| event.sequence.checked_add(1))
                .map(|sequence| match to {
                    Some(to) => format!("seq:{sequence}..{to}"),
                    None => format!("seq:{sequence}"),
                });
        }
        let records: Vec<RecallRecord> = events.iter().map(|event| self.record(event)).collect();
        Ok(RecallAnswer::Records {
            records,
            next,
            // A total would be a scan of the whole branch per call, and the tool's own
            // answer is a page: the count it prints is the count it read.
            total: None,
        })
    }
}

fn cursor_range(cursor: &str) -> Option<(u64, Option<u64>)> {
    let sequence = cursor.strip_prefix("seq:")?;
    match sequence.split_once("..") {
        Some((from, to)) => {
            let from: u64 = from.parse().ok()?;
            let to = to.parse().ok()?;
            (from > 0 && from <= to).then_some((from, Some(to)))
        }
        None => Some((sequence.parse().ok()?, None)),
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
    }
}

/// One line saying what a record is, and the tool it names when it names one.
fn describe(event: &EventEnvelope) -> (String, Option<String>) {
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
            let summary = if kind.is_empty() {
                "the user sent a message".to_string()
            } else {
                format!("the user sent a {kind}")
            };
            (summary, None)
        }
        Category::ModelMessage => {
            let blocks = payload
                .get("blocks")
                .and_then(Value::as_array)
                .map(|blocks| blocks.len())
                .unwrap_or(0);
            let finish = text("finishReason");
            let summary = if finish.is_empty() {
                format!("the model answered ({blocks} block(s))")
            } else {
                format!("the model answered ({blocks} block(s), finished: {finish})")
            };
            (summary, None)
        }
        Category::ToolCall => {
            let tool = text("toolName");
            let target = payload
                .pointer("/target/normalizedTarget")
                .and_then(Value::as_str)
                .unwrap_or_default()
                .to_string();
            let summary = if target.is_empty() {
                format!("called {tool}")
            } else {
                format!("called {tool} on {target}")
            };
            (summary, Some(tool))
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
            (summary, None)
        }
        Category::TurnTerminal => {
            let state = payload
                .get("terminal")
                .and_then(|terminal| terminal.get("state"))
                .and_then(Value::as_str)
                .or_else(|| payload.get("state").and_then(Value::as_str))
                .unwrap_or_default();
            let summary = if state.is_empty() {
                "the turn ended".to_string()
            } else {
                format!("the turn ended {state}")
            };
            (summary, None)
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
            (
                format!("the history from #{from} to #{to} was folded into a summary"),
                None,
            )
        }
        Category::VerificationEvidence => {
            let verdict = text("verdict");
            let summary = if verdict.is_empty() {
                "verification evidence was recorded".to_string()
            } else {
                format!("verification evidence: {verdict}")
            };
            (summary, None)
        }
        other => (category_name(other).replace('_', " "), None),
    }
}

impl RecallSource for StoreRecall {
    fn recall(
        &self,
        scope: &RecallScope,
        query: &RecallQuery,
    ) -> Result<RecallAnswer, RecallFault> {
        match query {
            RecallQuery::Sequence(sequence) => {
                let events = self
                    .store
                    .read_events(&scope.session_id, &scope.branch_id, *sequence, 1)
                    .map_err(StoreRecall::fault)?;
                match events.first() {
                    Some(event) if event.sequence == *sequence => Ok(RecallAnswer::Records {
                        records: vec![self.record(event)],
                        next: None,
                        total: None,
                    }),
                    _ => Err(self.not_in_scope(scope, &format!("sequence {sequence}"))),
                }
            }
            RecallQuery::Id(id) => {
                let Some(event) = self.store.event_by_id(id).map_err(StoreRecall::fault)? else {
                    return Err(self.not_in_scope(scope, &format!("id {id}")));
                };
                // The record is returned as it is, with the session and branch it really
                // belongs to: a record from another branch is then refused by the tool's own
                // scope check, which is the one place that decision is made.
                Ok(RecallAnswer::Records {
                    records: vec![self.record(&event)],
                    next: None,
                    total: None,
                })
            }
            RecallQuery::Range { from, to, limit } => self.range(scope, *from, *to, *limit),
            RecallQuery::Page { cursor, limit } => match cursor_range(cursor) {
                Some((from, to)) => self.range(scope, from, to, *limit),
                None => Err(RecallFault::invalid(format!(
                    "recall: {cursor:?} is not a cursor this log produced; take the \
                     nextCursor a listing printed"
                ))),
            },
            RecallQuery::Output {
                digest,
                offset,
                max_bytes,
            } => match self
                .store
                .read_referenced_blob(&scope.profile_id, digest)
                .map_err(StoreRecall::fault)?
            {
                ReferencedBlob::Bytes(bytes) => output_page(&bytes, *offset, *max_bytes),
                // The bytes are gone from the reachable set: that is a refusal about the
                // reference, not a missing file, and it is stated as one.
                ReferencedBlob::Unreferenced => Err(RecallFault::not_found(format!(
                    "recall: no record of {} references {digest} any more, so its bytes are \
                     not reachable from this branch",
                    scope.label()
                ))),
            },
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
                return Err(RecallFault::invalid(
                    "recall: maxBytes is too small to carry one UTF-8 character; use at least 4",
                ));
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

    async fn recall_page(
        tool: &pet_tools::Recall,
        ctx: &ToolContext,
        args: Value,
    ) -> (Vec<u64>, Value) {
        let prepared = tool.prepare(&args, ctx).expect("prepare recall");
        let result = tool
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        let details = result
            .details
            .unwrap_or_else(|| panic!("{}", result.summary));
        let sequences = details["records"]
            .as_array()
            .expect("records")
            .iter()
            .map(|record| record["sequence"].as_u64().expect("sequence"))
            .collect();
        (sequences, details["nextCursor"].clone())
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
            assert_eq!(cursor, json!("seq:5"));
            let (second, next) = recall_page(&tool, &ctx, json!({"cursor": cursor})).await;
            assert_eq!(second, [5, 6, 7, 8]);
            assert_eq!(next, Value::Null);
        })
        .await;
    }

    #[test]
    fn text_requests_cannot_start_mid_character_or_stall() {
        let bytes = "🙂".as_bytes();
        assert!(output_page(bytes, 1, 4)
            .unwrap_err()
            .message
            .contains("offset"));
        assert!(output_page(bytes, 0, 3)
            .unwrap_err()
            .message
            .contains("maxBytes"));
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
}
