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
//! Scope is the branch, like every other durable fact in this harness. The host's launch
//! declaration (`skills.disabled`) is the cross-session default the product can persist; a
//! branch's own decisions sit on top of it.

use std::sync::Arc;

use serde_json::Value;

use pet_kernel::event::Category;
use pet_store::{Store, StoreError};
use pet_tools::skills::{SkillScope, SkillState, SkillsState};

/// The tool whose answers carry the state.
const SKILL_UPDATE_TOOL: &str = "skill.update";

/// How many recent records the fold looks at. A `skill.update` older than this window is not
/// "no state" — the answer says the scan was bounded, so a stale verdict is visible as stale
/// instead of looking authoritative.
pub const SKILL_STATE_SCAN_EVENTS: u32 = 512;

pub struct StoreSkillState {
    store: Store,
    scan_events: u32,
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

    /// The latest complete disable list recorded by `skill.update` in this branch.
    fn fold(&self, scope: &SkillScope) -> Result<SkillsState, String> {
        let events = self
            .store
            .read_recent_events(&scope.session_id, &scope.branch_id, self.scan_events)
            .map_err(StoreSkillState::fault)?;
        let scanned = events.len() as u32;
        // `tool_result` does not carry the tool's name — the pairing is by operationId, so the
        // names come from the calls in the same window. A call from before the window is a
        // record this fold cannot name, and it is treated as "not the one we are looking for"
        // rather than as the tool it might have been.
        let mut names: std::collections::BTreeMap<String, String> =
            std::collections::BTreeMap::new();
        for event in &events {
            if event.category != Category::ToolCall {
                continue;
            }
            let operation = event
                .payload
                .get("operationId")
                .and_then(Value::as_str)
                .unwrap_or_default()
                .to_string();
            let name = event
                .payload
                .get("toolName")
                .and_then(Value::as_str)
                .unwrap_or_default()
                .to_string();
            if !operation.is_empty() && !name.is_empty() {
                names.insert(operation, name);
            }
        }
        let mut latest_partial = None;
        for event in events.iter().rev() {
            if event.category != Category::ToolResult {
                continue;
            }
            let operation = event
                .payload
                .get("operationId")
                .and_then(Value::as_str)
                .unwrap_or_default();
            if names.get(operation).map(String::as_str) != Some(SKILL_UPDATE_TOOL) {
                continue;
            }
            let paired = event
                .payload
                .get("pairState")
                .and_then(Value::as_str)
                .map(|state| state == "paired")
                .unwrap_or(true);
            if !paired {
                continue;
            }
            let Some(digest) = event
                .payload
                .pointer("/outputRef/digest")
                .and_then(Value::as_str)
                .or_else(|| event.payload.get("outputDigest").and_then(Value::as_str))
            else {
                // A state answer with no bytes to read is a decision nobody can apply; say so
                // instead of treating it as the empty set.
                return Err(format!(
                    "the last skill.update record ({}) carries no output, so its decision \
                     cannot be read back",
                    event.event_id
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
                        "the last skill.update record ({}) refers to {digest}, which this profile \
                         no longer holds",
                        event.event_id
                    ));
                }
            };
            let value: Value = serde_json::from_slice(&bytes).map_err(|error| {
                format!(
                    "the last skill.update record ({}) is not the JSON state this build writes \
                     ({error})",
                    event.event_id
                )
            })?;
            let snapshot = if let Some(state) = value.get("state") {
                state
            } else {
                if value.get("omittedDisabled").is_some() || value.get("note").is_some() {
                    latest_partial.get_or_insert(&event.event_id);
                    continue;
                }
                &value
            };
            let disabled = snapshot
                .get("disabled")
                .and_then(Value::as_array)
                .ok_or_else(|| {
                    format!(
                        "the last skill.update record ({}) has no `disabled` array",
                        event.event_id
                    )
                })?
                .iter()
                .filter_map(Value::as_str)
                .map(str::to_string)
                .collect::<Vec<String>>();
            return Ok(SkillsState {
                disabled,
                source: format!(
                    "branch log: event {} (sequence {})",
                    event.event_id, event.sequence
                ),
                scanned_events: scanned,
                scan_truncated: scanned >= self.scan_events,
            });
        }
        if let Some(event_id) = latest_partial {
            return Err(format!(
                "skill.update record ({event_id}) has a partial disable list, and no complete \
                 snapshot was found in the last {scanned} branch events"
            ));
        }
        Ok(SkillsState {
            disabled: Vec::new(),
            source: "branch log: no skill.update record in this branch (everything the host did \
                     not switch off is on)"
                .to_string(),
            scanned_events: scanned,
            scan_truncated: scanned >= self.scan_events,
        })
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
