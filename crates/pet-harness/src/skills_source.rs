//! Where a skill's on/off decision is read from: the branch's own durable log.
//!
//! Without a settings file, the complete `state` in a `skill.update` answer is written to the
//! branch log like any other tool result. This module uses the latest complete snapshot,
//! which is what makes the decision survive a restart without a second store:
//!
//! * one home for the fact (the log the turn already writes),
//! * one reader (`skill.list` / `skill.read` ask the [`SkillState`] port on every call, so a
//!   change made in this turn is visible in this turn and there is nothing cached to drift),
//! * and an honest failure: a state that cannot be read is an error, never "nothing is
//!   disabled" — the second one silently switches skills back on.
//!
//! Scope is the branch, like every other durable fact in this harness: the branch reads the
//! same visible lineage every other branch-fact reader uses (ancestors through their fork cut,
//! its own records after it, and nothing hidden by a history clear). The host's launch
//! declaration (`skills.disabled`) is the cross-session default the product can persist; a
//! branch's own decisions sit on top of it.
//!
//! The fold reads only the two event categories a decision can live in (`tool_call` and
//! `tool_result`), newest first, in bounded pages. Unrelated records — side-question traffic,
//! messages, terminal events — never enter the query, and a branch with more tool traffic than
//! one page is walked page by page instead of pretending its newest page is the whole log.

use std::collections::{HashMap, VecDeque};
use std::sync::Arc;

use serde_json::Value;

use pet_kernel::event::{Category, EventEnvelope};
use pet_store::{Store, StoreError};
use pet_tools::skills::{SkillScope, SkillState, SkillsState};

/// The tool whose answers carry the state.
const SKILL_UPDATE_TOOL: &str = "skill.update";

/// How many candidate `tool_call`/`tool_result` records one bounded read returns. The fold
/// pages backwards with the returned row cursor until it finds a complete snapshot or proves
/// no matching record remains; this is a page bound, not a cutoff for the whole history.
pub const SKILL_STATE_SCAN_EVENTS: u32 = 512;

pub struct StoreSkillState {
    store: Store,
    scan_events: u32,
}

/// A paired tool result waiting for the `tool_call` that names its tool. Results are newer
/// than their calls, and both are read newest first, so the call arrives in the same page or
/// an older one.
struct PendingResult {
    key: (String, String),
    event_id: String,
    sequence: u64,
    digest: Option<String>,
}

enum Resolved {
    Complete(Vec<String>),
    Partial,
}

impl StoreSkillState {
    pub fn new(store: Store) -> StoreSkillState {
        StoreSkillState {
            store,
            scan_events: SKILL_STATE_SCAN_EVENTS,
        }
    }

    pub fn into_state(self) -> Arc<dyn SkillState> {
        Arc::new(self)
    }

    fn fault(error: StoreError) -> String {
        format!("the durable skill state could not be read: {error}")
    }

    /// The latest complete disable list recorded by `skill.update` in this branch's visible
    /// lineage.
    fn fold(&self, scope: &SkillScope) -> Result<SkillsState, String> {
        let mut scanned = 0u32;
        let mut before_row_id = None;
        let mut names: HashMap<(String, String), String> = HashMap::new();
        let mut results: VecDeque<PendingResult> = VecDeque::new();
        let mut latest_partial: Option<String> = None;
        loop {
            let page = self
                .store
                .read_recent_visible_events_of_categories(
                    &scope.session_id,
                    &scope.branch_id,
                    &[Category::ToolCall, Category::ToolResult],
                    before_row_id,
                    self.scan_events,
                )
                .map_err(StoreSkillState::fault)?;
            scanned = scanned.saturating_add(page.events.len() as u32);
            for event in page.events {
                let operation = event
                    .payload
                    .get("operationId")
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .to_string();
                if operation.is_empty() {
                    continue;
                }
                let key = (event.identity.branch_id.clone(), operation);
                match event.category {
                    Category::ToolResult => {
                        let paired = event
                            .payload
                            .get("pairState")
                            .and_then(Value::as_str)
                            .map(|state| state == "paired")
                            .unwrap_or(true);
                        if !paired {
                            continue;
                        }
                        results.push_back(pending_result(key, &event));
                    }
                    Category::ToolCall => {
                        let name = event
                            .payload
                            .get("toolName")
                            .and_then(Value::as_str)
                            .unwrap_or_default()
                            .to_string();
                        if !name.is_empty() {
                            names.entry(key).or_insert(name);
                        }
                    }
                    _ => {}
                }
                // Results are judged in the order they were written (newest first), never in
                // the order their calls happened to be read: a newer result whose call has
                // not been reached yet holds back the queue rather than letting an older
                // answer win.
                if let Some(state) = self.drain_named_results(
                    scope,
                    &names,
                    &mut results,
                    &mut latest_partial,
                    scanned,
                )? {
                    return Ok(state);
                }
            }
            match page.next_before_row_id {
                Some(cursor) => before_row_id = Some(cursor),
                None => break,
            }
        }
        // Results whose call is outside the visible lineage cannot be named; they are
        // skipped in place, and older named results still get their turn in evidence order.
        while let Some(result) = results.pop_front() {
            if names.get(&result.key).map(String::as_str) != Some(SKILL_UPDATE_TOOL) {
                continue;
            }
            if let Some(state) = self.judge_result(scope, &result, &mut latest_partial, scanned)? {
                return Ok(state);
            }
        }
        if let Some(event_id) = latest_partial {
            return Err(format!(
                "skill.update record ({event_id}) has a partial disable list, and no complete \
                 snapshot was found after scanning {scanned} visible tool record(s)"
            ));
        }
        Ok(SkillsState {
            disabled: Vec::new(),
            source: "branch log: no skill.update record in this branch (everything the host did \
                     not switch off is on)"
                .to_string(),
            scanned_events: scanned,
            scan_truncated: false,
        })
    }

    fn drain_named_results(
        &self,
        scope: &SkillScope,
        names: &HashMap<(String, String), String>,
        results: &mut VecDeque<PendingResult>,
        latest_partial: &mut Option<String>,
        scanned: u32,
    ) -> Result<Option<SkillsState>, String> {
        while let Some(front) = results.front() {
            let Some(name) = names.get(&front.key) else {
                break;
            };
            let skill_update = name == SKILL_UPDATE_TOOL;
            let result = results.pop_front().expect("front result");
            if !skill_update {
                continue;
            }
            if let Some(state) = self.judge_result(scope, &result, latest_partial, scanned)? {
                return Ok(Some(state));
            }
        }
        Ok(None)
    }

    fn judge_result(
        &self,
        scope: &SkillScope,
        result: &PendingResult,
        latest_partial: &mut Option<String>,
        scanned: u32,
    ) -> Result<Option<SkillsState>, String> {
        match self.resolve_result(scope, result)? {
            Resolved::Complete(disabled) => Ok(Some(SkillsState {
                disabled,
                source: format!(
                    "branch log: event {} (sequence {})",
                    result.event_id, result.sequence
                ),
                scanned_events: scanned,
                scan_truncated: false,
            })),
            Resolved::Partial => {
                latest_partial.get_or_insert_with(|| result.event_id.clone());
                Ok(None)
            }
        }
    }

    fn resolve_result(
        &self,
        scope: &SkillScope,
        result: &PendingResult,
    ) -> Result<Resolved, String> {
        let Some(digest) = result.digest.as_deref() else {
            // A state answer with no bytes to read is a decision nobody can apply; say so
            // instead of treating it as the empty set.
            return Err(format!(
                "the last skill.update record ({}) carries no output, so its decision cannot be \
                 read back",
                result.event_id
            ));
        };
        let bytes = match self
            .store
            .read_referenced_blob(&scope.profile_id, digest)
            .map_err(StoreSkillState::fault)?
        {
            pet_store::ReferencedBlob::Bytes(bytes) => bytes,
            pet_store::ReferencedBlob::Unreferenced => {
                return Err(format!(
                    "the last skill.update record ({}) refers to {digest}, which this profile no \
                     longer holds",
                    result.event_id
                ));
            }
        };
        let value: Value = serde_json::from_slice(&bytes).map_err(|error| {
            format!(
                "the last skill.update record ({}) is not the JSON state this build writes \
                 ({error})",
                result.event_id
            )
        })?;
        let snapshot = if let Some(state) = value.get("state") {
            state
        } else {
            if value.get("omittedDisabled").is_some() || value.get("note").is_some() {
                return Ok(Resolved::Partial);
            }
            &value
        };
        let disabled = snapshot
            .get("disabled")
            .and_then(Value::as_array)
            .ok_or_else(|| {
                format!(
                    "the last skill.update record ({}) has no `disabled` array",
                    result.event_id
                )
            })?
            .iter()
            .filter_map(Value::as_str)
            .map(str::to_string)
            .collect::<Vec<String>>();
        Ok(Resolved::Complete(disabled))
    }
}

fn pending_result(key: (String, String), event: &EventEnvelope) -> PendingResult {
    let digest = event
        .payload
        .pointer("/outputRef/digest")
        .and_then(Value::as_str)
        .or_else(|| event.payload.get("outputDigest").and_then(Value::as_str))
        .map(str::to_string);
    PendingResult {
        key,
        event_id: event.event_id.clone(),
        sequence: event.sequence,
        digest,
    }
}

impl SkillState for StoreSkillState {
    fn state(&self, scope: &SkillScope) -> Result<SkillsState, String> {
        self.fold(scope)
    }
}

/// A state source that never had a log (tests, and a harness built without a store).
pub struct NoSkillState;

impl SkillState for NoSkillState {
    fn state(&self, _scope: &SkillScope) -> Result<SkillsState, String> {
        Ok(SkillsState {
            disabled: Vec::new(),
            source: "no log wired".to_string(),
            scanned_events: 0,
            scan_truncated: false,
        })
    }
}
