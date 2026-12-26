//! Keyed live context blocks: the facts a compaction may never summarise away.
//!
//! A summary is a replacement, and a replacement paraphrases. That is the right trade for
//! history, and the wrong one for the two things a long turn is measured against: what the
//! task **is** and what it **must** satisfy. Once those are behind a cut, every later round
//! reads a description of them, and a description that drifts is not noticed until the work
//! comes back wrong.
//!
//! A live block is the other half of that trade. It is durable state written under a stable
//! `key` (a namespaced name, not a position), it is replaceable in place — a newer record for
//! the same key supersedes the older one. The first request carries the current snapshot;
//! subsequent requests preserve that position and append changes only. A new cut starts
//! with the latest snapshot because these messages are outside the summarised records.
//!
//! It is rendered as a **user background message**, not a system message. Live blocks include
//! model-written text (`plan.current`), so carrying them in the system slot would give that
//! text system privilege and leave it after the person's newest request. The trailing user
//! message carries [`LIVE_BACKGROUND_NOTE`] and the [`LIVE_BLOCK_MARKER`] headers, so the
//! text is delivered verbatim as background state without elevating its authority. Keeping it
//! out of the first system prompt also leaves the cached prefix byte-for-byte unchanged across
//! revisions.
//!
//! The facts a block carries about itself are the ones a reader needs to trust it:
//!
//! * **who wrote it** — for a recorded block, the durable record id (`source_event_id`); a
//!   derived block (revision 0) states its sequence instead of a run-minted id, so its rendered
//!   bytes are the same in every process and a recorded turn can be replayed;
//! * **when** — the record's `sequence` (`0` when the block was derived from the current request
//!   rather than read out of the log);
//! * **which version** — `revision`, one bump per replacement, so "newest" is a number and
//!   not an ordering guess.
//!
//! Rendering order is fixed so the same set of blocks always produces the same bytes: known
//! namespaces in [`LIVE_KEY_PRIORITY`] order, then by key. A set that rendered in arrival
//! order would move the cached head every time an older block was refreshed.

use std::collections::BTreeMap;

use pet_kernel::event::{Category, EventEnvelope};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

/// The marker every live block carries in the trailing background message.
///
/// One fixed word, so a reader — and a test — can tell a block from the prompt and from a
/// message the model or the user wrote without parsing the block's own text.
pub const LIVE_BLOCK_MARKER: &str = "[live context]";

/// The framing line in front of the trailing live block section.
///
/// The blocks ride in a `Role::User` message so model-written text is never elevated to
/// system privilege. This note states the message is background state rather than a new
/// user request, so a stale plan cannot read as a newer instruction.
pub const LIVE_BACKGROUND_NOTE: &str = "[live context: background state, not a new user request]";

/// What separates one block from the next inside the trailing live context message.
///
/// One constant, because the renderer and the budget check have to agree on the same bytes: a
/// separator priced differently from the one written is a request larger than its estimate.
pub const LIVE_SECTION_SEPARATOR: &str = "\n\n";

/// The goal being worked on, as whoever set it stated it.
pub const LIVE_KEY_GOAL: &str = "goal.objective";

/// What the work must satisfy: the acceptance criterion, stated so it cannot be summarised
/// into "the tests pass".
pub const LIVE_KEY_CONSTRAINTS: &str = "constraint.acceptance";

/// The current plan, when one exists.
pub const LIVE_KEY_PLAN: &str = "plan.current";

/// Namespaces in rendering priority, highest first.
///
/// The list is the decision: a block whose namespace is not here renders after every listed
/// one, in key order. When the window cannot hold every block, the ones lower in this list
/// are the ones omitted first, so the goal survives before the plan does.
pub const LIVE_KEY_PRIORITY: [&str; 3] = ["goal", "constraint", "plan"];

/// One durable fact that is re-stated verbatim on every request until it is retired.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct LiveContextBlock {
    /// Stable, namespaced name (`goal.objective`, `constraint.acceptance`, …). A new value
    /// for the same key **replaces** the old one; it never appends.
    pub key: String,
    /// The text rendered verbatim. Never summarised, never truncated by an assembly.
    pub value: String,
    /// The durable record this version came from, or the submission a derived block came
    /// from. Provenance is part of the block because a fact with no author is a fact a later
    /// reader has to trust. Recorded blocks render this id; derived blocks (revision 0) render
    /// their position instead, so a run-minted id never reaches the prompt.
    pub source_event_id: String,
    /// That record's durable sequence. `0` for a block derived from the current submission
    /// rather than read out of the log — stated as zero rather than invented.
    pub source_sequence: u64,
    /// One bump per replacement of this key. Newest wins by `(revision, source_sequence)`.
    pub revision: u64,
    /// A withdrawn key is absent from snapshots. In an ongoing conversation a withdrawal
    /// supersedes an already dispatched value with an explicit retirement notice.
    #[serde(default)]
    pub retired: bool,
}

impl LiveContextBlock {
    /// The block a durable record states, or `None` when the record is not one.
    pub fn from_event(event: &EventEnvelope) -> Option<LiveContextBlock> {
        if event.category != Category::LiveContextBlock {
            return None;
        }
        let key = event.payload.get("key")?.as_str()?.to_string();
        if key.trim().is_empty() {
            return None;
        }
        Some(LiveContextBlock {
            key,
            value: event
                .payload
                .get("value")
                .and_then(Value::as_str)
                .unwrap_or_default()
                .to_string(),
            source_event_id: event.event_id.clone(),
            source_sequence: event.sequence,
            revision: event
                .payload
                .get("revision")
                .and_then(Value::as_u64)
                .unwrap_or(1),
            retired: event
                .payload
                .get("retired")
                .and_then(Value::as_bool)
                .unwrap_or(false),
        })
    }

    /// The payload a writer records for this block.
    ///
    /// One function, so the reader in [`LiveContextBlock::from_event`] and every writer agree
    /// on the field names — a second hand-built `json!` at a call site is the drift this
    /// exists to prevent.
    pub fn payload(&self) -> Value {
        json!({
            "key": self.key,
            "value": self.value,
            "revision": self.revision,
            "retired": self.retired,
        })
    }

    /// The text this block contributes to the request: the marker, the key, the revision and
    /// where it came from (a recorded block's durable record, or a derived block's user
    /// message position stated as derived rather than written), then the value **verbatim**.
    ///
    /// Text rather than a message. The assembly joins every carried block into the request's
    /// trailing **user** background message (see `compose`), behind [`LIVE_BACKGROUND_NOTE`],
    /// so model-written values never enter the system slot and the leading system prompt stays
    /// stable.
    ///
    /// The value may quote the person's own words; the [`LIVE_BLOCK_MARKER`] header says what
    /// the text is, so a re-stated fact reads as state rather than as a new instruction.
    pub fn rendered(&self) -> String {
        let provenance = if self.revision == 0 {
            if self.key == LIVE_KEY_GOAL {
                if self.source_sequence == 0 {
                    "derived from the current user request, not a Goal-service goal record"
                        .to_string()
                } else {
                    format!(
                        "derived from the user message at sequence {}, not a Goal-service goal record",
                        self.source_sequence
                    )
                }
            } else if self.source_sequence == 0 {
                "derived for this request".to_string()
            } else {
                format!(
                    "derived from user message at sequence {}",
                    self.source_sequence
                )
            }
        } else if self.source_sequence == 0 {
            format!("written by {}", self.source_event_id)
        } else {
            format!(
                "written by {} at sequence {}",
                self.source_event_id, self.source_sequence
            )
        };
        format!(
            "{LIVE_BLOCK_MARKER} {} (revision {}; {provenance})\n{}",
            self.key, self.revision, self.value
        )
    }

    /// Whether `self` is newer than `other` for the same key.
    ///
    /// `(revision, sequence)` and not the sequence alone: a block derived from this turn's
    /// submission carries sequence `0` and revision `0`, so it can never displace a recorded
    /// version of its key — the record wins, and a retired record stays retired.
    fn supersedes(&self, other: &LiveContextBlock) -> bool {
        (self.revision, self.source_sequence) >= (other.revision, other.source_sequence)
    }
}

/// The newest version of every key, and nothing older.
///
/// One value per key by construction: [`LiveBlocks::upsert`] replaces, so "the old version is
/// still rendered" is not a state this type can be in.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct LiveBlocks {
    blocks: BTreeMap<String, LiveContextBlock>,
    pub(crate) environment: Option<String>,
}

impl LiveBlocks {
    /// The probe's exact line travels separately from the keyed live section.
    pub fn with_environment(mut self, line: Option<String>) -> Self {
        self.environment = line;
        self
    }

    pub fn new() -> LiveBlocks {
        LiveBlocks::default()
    }

    pub fn is_empty(&self) -> bool {
        self.blocks.is_empty() && self.environment.is_none()
    }

    /// Reads every live block record in `events`, newest version per key.
    ///
    /// Events are read in log order, so a later record for a key replaces an earlier one. A
    /// record whose category is not a live block is ignored: this is the assembly's reader,
    /// and the conversation's own records are not blocks.
    pub fn from_events(events: &[EventEnvelope]) -> LiveBlocks {
        let mut blocks = LiveBlocks::default();
        for event in events {
            if let Some(block) = LiveContextBlock::from_event(event) {
                blocks.upsert(block);
            }
        }
        blocks
    }

    /// Records `block` as the newest version of its key, replacing the one held.
    ///
    /// An older version handed in (a re-read of the log, a retry of the same derivation) is
    /// ignored rather than allowed to move the rendered bytes backwards.
    pub fn upsert(&mut self, block: LiveContextBlock) {
        match self.blocks.get(&block.key) {
            Some(current) if !block.supersedes(current) => {}
            _ => {
                self.blocks.insert(block.key.clone(), block);
            }
        }
    }

    /// The newest version of one key, retired versions included.
    pub fn get(&self, key: &str) -> Option<&LiveContextBlock> {
        self.blocks.get(key)
    }

    /// The blocks a request renders, in the fixed order described on [`LIVE_KEY_PRIORITY`].
    ///
    /// Retired keys are left out. The order is a function of the keys alone, so the same set
    /// renders to the same bytes on a rebuild and after a restart.
    pub fn active(&self) -> Vec<&LiveContextBlock> {
        let mut blocks: Vec<&LiveContextBlock> = self
            .blocks
            .values()
            .filter(|block| !block.retired)
            .collect();
        blocks.sort_by(|left, right| {
            (priority(&left.key), left.key.as_str())
                .cmp(&(priority(&right.key), right.key.as_str()))
        });
        blocks
    }
}

/// Where a key's namespace sits in [`LIVE_KEY_PRIORITY`]; unlisted namespaces sort last.
fn priority(key: &str) -> usize {
    let namespace = key.split('.').next().unwrap_or_default();
    LIVE_KEY_PRIORITY
        .iter()
        .position(|known| *known == namespace)
        .unwrap_or(LIVE_KEY_PRIORITY.len())
}
