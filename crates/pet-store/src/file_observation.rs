//! Durable file observations projected from the session's tool history.
//!
//! A tool call records the target revision it observed (`toolCall.target.targetVersion`) and
//! its arguments blob; a successful paired result records what happened. Those two records
//! are the only proof that the model really read or wrote a file — nothing here touches the
//! disk, so a file that merely exists after a restart is never treated as history the model
//! saw.
//!
//! The projection is deliberately conservative. A legacy or incomplete record that cannot
//! prove both the whole-file revision and the read range is skipped, leaving the tool layer
//! to demand an active read.

use std::collections::{BTreeMap, HashMap};

use pet_kernel::canonical::{is_digest, sha256_digest};
use pet_kernel::event::{
    Category, EventEnvelope, Outcome, PairState, ToolCallPayload, ToolResultPayload,
};
use serde_json::{Map, Value};

use crate::Store;

/// The summary prefix `fs.read` writes when it collapses an identical repeat read. Its result
/// omits the body and does not carry the original window's truncation, so it is not used as
/// a new observation; the original read in the lineage already states the observation.
const UNCHANGED_READ_PREFIX: &str = "File unchanged since the last read:";

/// One file observation the session's durable history proves.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct DurableFileObservation {
    pub normalized_path: String,
    /// Whole-file digest at the observation, never the digest of an answer blob.
    pub revision: String,
    /// True unless the record proves the whole file was covered by the read.
    pub truncated: bool,
    /// Tool that established the observation (`fs.read`, `fs.write`, `fs.edit`,
    /// `doc.read`, `doc.replace`).
    pub source_operation: String,
    /// Lineage position of the result record that established it.
    pub source_sequence: u64,
}

impl Store {
    /// Projects the effective branch lineage's file observations.
    ///
    /// Reads the same writer history as `plan.update` (ancestors through the fork/rewind cut
    /// plus this branch's own records), so a post-cut parent record never leaks into a child.
    pub fn durable_file_observations(
        &self,
        session_id: &str,
        branch_id: &str,
    ) -> Result<Vec<DurableFileObservation>, crate::StoreError> {
        let events = self.writer_history_events(session_id, branch_id)?;
        Ok(project(self, &events))
    }
}

fn project(store: &Store, events: &[EventEnvelope]) -> Vec<DurableFileObservation> {
    let mut calls: HashMap<String, ToolCallPayload> = HashMap::new();
    let mut latest: BTreeMap<String, DurableFileObservation> = BTreeMap::new();
    for event in events {
        match event.category {
            Category::ToolCall => {
                let Ok(call) = serde_json::from_value::<ToolCallPayload>(event.payload.clone())
                else {
                    continue;
                };
                if matches!(
                    call.tool_name.as_str(),
                    "fs.read" | "doc.read" | "fs.write" | "fs.edit" | "doc.replace"
                ) {
                    calls.insert(call.operation_id.clone(), call);
                }
            }
            Category::ToolResult => {
                let Ok(result) = serde_json::from_value::<ToolResultPayload>(event.payload.clone())
                else {
                    continue;
                };
                if result.outcome != Outcome::Succeeded || result.pair_state != PairState::Paired {
                    continue;
                }
                let Some(call) = calls.get(&result.operation_id) else {
                    continue;
                };
                let Some(normalized_path) = call
                    .target
                    .normalized_target
                    .clone()
                    .filter(|path| !path.is_empty())
                else {
                    continue;
                };
                let observation = match call.tool_name.as_str() {
                    "fs.read" => {
                        if result
                            .summary
                            .as_deref()
                            .is_some_and(|summary| summary.starts_with(UNCHANGED_READ_PREFIX))
                        {
                            continue;
                        }
                        let Some(revision) = proven_revision(call) else {
                            continue;
                        };
                        let Some(arguments) = arguments_object(store, call) else {
                            continue;
                        };
                        let Some(result_truncated) = result.truncated else {
                            continue;
                        };
                        let Some(truncated) = line_range_truncated(&arguments, result_truncated)
                        else {
                            continue;
                        };
                        (revision, truncated)
                    }
                    "doc.read" => {
                        let Some(revision) = proven_revision(call) else {
                            continue;
                        };
                        let Some(arguments) = arguments_object(store, call) else {
                            continue;
                        };
                        let Some(result_truncated) = result.truncated else {
                            continue;
                        };
                        let Some(truncated) = char_range_truncated(&arguments, result_truncated)
                        else {
                            continue;
                        };
                        (revision, truncated)
                    }
                    "fs.write" => {
                        let Some(arguments) = arguments_object(store, call) else {
                            continue;
                        };
                        let Some(content) = arguments.get("content").and_then(Value::as_str) else {
                            continue;
                        };
                        (sha256_digest(content.as_bytes()), false)
                    }
                    "fs.edit" | "doc.replace" => {
                        let Some(revision) = report_revision_after(store, &result) else {
                            continue;
                        };
                        (revision, false)
                    }
                    _ => continue,
                };
                latest.insert(
                    normalized_path.clone(),
                    DurableFileObservation {
                        normalized_path,
                        revision: observation.0,
                        truncated: observation.1,
                        source_operation: call.tool_name.clone(),
                        source_sequence: event.sequence,
                    },
                );
            }
            _ => {}
        }
    }
    let mut observations: Vec<DurableFileObservation> = latest.into_values().collect();
    observations.sort_by_key(|observation| observation.source_sequence);
    observations
}

fn proven_revision(call: &ToolCallPayload) -> Option<String> {
    let revision = call.target.target_version.clone().flatten()?;
    is_digest(&revision).then_some(revision)
}

fn arguments_object(store: &Store, call: &ToolCallPayload) -> Option<Map<String, Value>> {
    let reference = call.arguments_ref.as_ref()?;
    let bytes = store.get_blob(&reference.digest).ok()?;
    match serde_json::from_slice::<Value>(&bytes).ok()? {
        Value::Object(map) => Some(map),
        _ => None,
    }
}

/// Whether an `fs.read` covered less than the whole file, proven from its arguments window.
///
/// The tool's own `truncated` flag alone is not enough: a read starting in the middle of a
/// file and running to EOF reports `truncated=false` while still not covering the file.
fn line_range_truncated(arguments: &Map<String, Value>, result_truncated: bool) -> Option<bool> {
    let start_line = match arguments.get("startLine") {
        None => 1,
        Some(value) => value.as_u64().filter(|line| *line >= 1)?,
    };
    Some(start_line != 1 || result_truncated)
}

/// The `doc.read` counterpart: a page starting past character 0 is not a whole-file read
/// even when no further page remains.
fn char_range_truncated(arguments: &Map<String, Value>, result_truncated: bool) -> Option<bool> {
    let start_char = match arguments.get("startChar") {
        None => 0,
        Some(value) => value.as_u64()?,
    };
    Some(start_char != 0 || result_truncated)
}

fn report_revision_after(store: &Store, result: &ToolResultPayload) -> Option<String> {
    let reference = result.output_ref.as_ref()?;
    let bytes = store.get_blob(&reference.digest).ok()?;
    let report: Value = serde_json::from_slice(&bytes).ok()?;
    let revision = report.get("revisionAfter")?.as_str()?;
    is_digest(revision).then(|| revision.to_string())
}
