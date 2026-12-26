//! Event taxonomy, envelope and payload shapes from `contracts/events.schema.json`.
//!
//! Two record kinds never mix here: an event exists only after its transaction
//! committed (`stage` is `durable`), and only a `published` projection may be
//! served to subscribers. There is no `accepted` stage on an event at all —
//! acceptance is the separate receipt lifecycle in [`crate::ports`].

use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::canonical::{is_digest, payload_digest, sha256_digest, CanonicalError};
use crate::ids::{is_namespaced_id, Identity};
use crate::ports::{ToolMediaFact, VerifySpec};
use crate::time::parse_rfc3339_millis;

pub const EVENTS_SCHEMA_VERSION: &str = "g1-events-v1";

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Category {
    UserIntent,
    ModelMessage,
    ToolCall,
    ToolResult,
    OperationTransition,
    PermissionDecision,
    ContextCompaction,
    Branch,
    VerificationEvidence,
    Delivery,
    TurnTerminal,
    /// The cancelled turn's resolution record: published after the terminal, carrying
    /// the same 19-field object the lifecycle document holds (D4.5-A6).
    CancelResolution,
    /// A question the model asked the person, written **before** anything waits on it.
    ///
    /// This is why the interaction is durable at all: a card a client shows is a
    /// projection of this record, so a window that reconnects rebuilds the same card
    /// instead of asking the transport to remember, and a restart finds no waiter —
    /// the question is a fact about a finished attempt, not an open door.
    QuestionPending,
    /// What became of that question: a person's words verbatim, or the honest reason
    /// nobody answered (`unavailable` / `expired` / `cancelled`).
    QuestionAnswered,
    /// One dispatched request's **cache identity**: the epoch it was booked under, the
    /// structural projection of what it carried, and the guard's verdict against the request
    /// before it (CACHE Task 2).
    ///
    /// The record is what makes a cache epoch rebuildable: `(profileId, epochId)` epochs, their
    /// open/close transitions and the loss each transition cost are all projections of these
    /// events, so nothing about the cache is stored twice. It is also the only durable baseline
    /// a restart has — the previous request's projection, read back instead of an in-memory slot
    /// that a new process cannot have.
    ContextProjection,
    PlanRevision,
    SteeringReceipt,
    /// One keyed fact that is re-stated verbatim on every request and never folded into a
    /// summary: the task's goal, the constraint it must satisfy, the plan.
    ///
    /// A separate category rather than a field on the compaction record, because the two are
    /// opposites: a compaction replaces history with a paraphrase, and this is the history a
    /// compaction may **not** paraphrase. A newer record for the same `key` supersedes the
    /// older one; `retired` withdraws the key, and the older records stay in the log so
    /// retirement is a fact rather than a deletion.
    LiveContextBlock,
    /// One assembly's attempt to fold a prompt that did not fit, and the reason no cut
    /// was legal when there was none.
    ///
    /// Written because a "no cut" answer used to be a silent `break`: the log said the
    /// prompt was over budget and said nothing about why it never compacted, so a turn
    /// could keep asking with a window it could not hold and no operator could tell a
    /// refusal from a bug (`CTX-01`, 2026-12-13). The record carries the reason and the
    /// numbers the decision used; it is a diagnostic fact about one attribute, never a
    /// substitute for the `context_compaction` record a real cut writes.
    ContextFoldDeclined,
    /// `/btw` side-question observability: one side request started.
    ///
    /// Side-channel data: main transcript, compaction, goal accounting, todo projection
    /// and checkpoint creation ignore it.
    SideQuestionStarted,
    /// `/btw` side-question observability: the side request completed with an answer.
    SideQuestionCompleted,
    /// `/btw` side-question observability: the side request failed (provider error,
    /// denied tool call, or empty answer).
    SideQuestionFailed,
    /// `/btw` side-question observability: the side request was cancelled.
    SideQuestionCancelled,
}

impl Category {
    /// The categories that reach the model as conversation history.
    ///
    /// This is the prompt projection's own predicate: permission decisions, operation
    /// transitions, branch switches, projections and turn terminals are durable facts about
    /// the turn, not parts of the prompt. A reader that offers history back to the model
    /// (`recall`) shares this list instead of inventing a second one.
    pub fn reaches_model_history(self) -> bool {
        matches!(
            self,
            Category::UserIntent
                | Category::ModelMessage
                | Category::ToolCall
                | Category::ToolResult
        )
    }
}

/// Whether a durable tool result is allowed to answer a call in model history.
///
/// Late and unknown outcomes remain audit facts. An unpaired synthetic refusal is allowed
/// only when projection can also replay its call; pairing is decided by the prompt projector
/// and by recall's range view rather than by this payload-only predicate.
pub fn tool_result_allowed_into_history(payload: &Value) -> bool {
    if payload
        .get("lateNotice")
        .and_then(|value| value.as_bool())
        .unwrap_or(false)
    {
        return false;
    }
    match payload
        .get("pairState")
        .and_then(|value| value.as_str())
        .unwrap_or("")
    {
        "paired" | "unpaired_synthetic" => {}
        _ => return false,
    }
    !payload
        .get("outcome")
        .and_then(|value| value.as_str())
        .map(|outcome| outcome == "outcome_unknown")
        .unwrap_or(false)
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Stage {
    Durable,
    Published,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum FsyncScope {
    ProcessKill,
    PowerLoss,
}

/// Constant block the contract requires on every event, including the durable
/// stage: the record only exists because a FULL-synchronous transaction committed.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DurableCommit {
    pub transaction_id: String,
    pub store_kind: String,
    pub synchronous: String,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub fsync_scope: Option<FsyncScope>,
}

impl DurableCommit {
    pub fn new(transaction_id: &str, fsync_scope: FsyncScope) -> DurableCommit {
        DurableCommit {
            transaction_id: transaction_id.to_string(),
            store_kind: "sqlite-wal".to_string(),
            synchronous: "FULL".to_string(),
            fsync_scope: Some(fsync_scope),
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Watermark {
    pub stage: Stage,
    pub durable_at: String,
    pub published_at: Option<String>,
    pub durable_commit: DurableCommit,
}

impl Watermark {
    pub fn durable(durable_at: &str, transaction_id: &str, scope: FsyncScope) -> Watermark {
        Watermark {
            stage: Stage::Durable,
            durable_at: durable_at.to_string(),
            published_at: None,
            durable_commit: DurableCommit::new(transaction_id, scope),
        }
    }

    pub fn published(&self, published_at: &str) -> Watermark {
        Watermark {
            stage: Stage::Published,
            durable_at: self.durable_at.clone(),
            published_at: Some(published_at.to_string()),
            durable_commit: self.durable_commit.clone(),
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct BlobRef {
    pub blob_id: String,
    pub digest: String,
    pub total_bytes: u64,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub preview: Option<String>,
    pub durability: String,
    pub reachable: bool,
}

impl BlobRef {
    /// References are only ever built from a digest that was already fsynced to
    /// the blob store, so `durability`/`reachable` are constants, not flags a
    /// caller may set.
    pub fn from_digest(digest: &str, total_bytes: u64, preview: Option<String>) -> BlobRef {
        BlobRef {
            blob_id: format!("blob:{digest}"),
            digest: digest.to_string(),
            total_bytes,
            preview,
            durability: "fsynced".to_string(),
            reachable: true,
        }
    }
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct EventEnvelope {
    pub event_id: String,
    pub schema_version: String,
    pub category: Category,
    pub identity: Identity,
    pub sequence: u64,
    pub watermark: Watermark,
    pub recorded_at: String,
    pub payload: Value,
}

impl EventEnvelope {
    pub fn durable_value(&self) -> Value {
        serde_json::to_value(self).expect("event envelope serializes")
    }

    /// Canonical bytes of the stored (durable) form. The store keeps these bytes'
    /// digest as the row checksum, so a tampered row is detectable without
    /// rewriting history.
    pub fn canonical_bytes(&self) -> Result<String, CanonicalError> {
        crate::canonical::canonicalize(&self.durable_value())
    }

    pub fn row_digest(&self) -> Result<String, CanonicalError> {
        payload_digest(&self.durable_value())
    }

    /// The published projection served to subscribers. The durable record is
    /// never rewritten: the projection is generated at read time from the
    /// `publishedAt` column the publish batch advanced.
    pub fn published(&self, published_at: &str) -> EventEnvelope {
        let mut next = self.clone();
        next.watermark = self.watermark.published(published_at);
        next
    }
}

// ---------------------------------------------------------------------------
// Payloads
// ---------------------------------------------------------------------------

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum IntentKind {
    UserMessage,
    Steering,
    Command,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SourceKind {
    Ui,
    Island,
    Cli,
    Headless,
    Dsh,
    Scheduler,
    Integration,
}

impl SourceKind {
    /// Every transport this build records.
    pub const ALL: [SourceKind; 7] = [
        SourceKind::Ui,
        SourceKind::Island,
        SourceKind::Cli,
        SourceKind::Headless,
        SourceKind::Dsh,
        SourceKind::Scheduler,
        SourceKind::Integration,
    ];

    /// The wire spelling, which is the same word the contract, the record and the refusal
    /// message use.
    pub const fn as_str(self) -> &'static str {
        match self {
            SourceKind::Ui => "ui",
            SourceKind::Island => "island",
            SourceKind::Cli => "cli",
            SourceKind::Headless => "headless",
            SourceKind::Dsh => "dsh",
            SourceKind::Scheduler => "scheduler",
            SourceKind::Integration => "integration",
        }
    }

    /// The transport a submission declared, or `None` for a name this build does not know.
    ///
    /// Scanned against [`SourceKind::ALL`] and compared through [`SourceKind::as_str`], so
    /// there is exactly one spelling table: a variant added to the enum and forgotten in a
    /// second list is how "the client said island, we recorded cli" comes back.
    pub fn parse(name: &str) -> Option<SourceKind> {
        SourceKind::ALL
            .into_iter()
            .find(|kind| kind.as_str() == name)
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AttachmentKind {
    Image,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TurnAttachment {
    pub kind: AttachmentKind,
    pub path: String,
    pub bytes: u64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub sha256: Option<String>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct UserIntentPayload {
    pub submission_id: String,
    pub acceptance_receipt_ref: String,
    pub intent_kind: IntentKind,
    pub source_kind: SourceKind,
    pub payload_digest: String,
    pub canonicalization_version: String,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub attachments: Option<Vec<TurnAttachment>>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub content_ref: Option<BlobRef>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub user_text_ref: Option<BlobRef>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub user_text_version: Option<u8>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub workspace_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub persona_id: Option<String>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum FinishReason {
    Stop,
    Length,
    ToolUse,
    ContentFilter,
    Error,
    Cancelled,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(
    tag = "kind",
    rename_all = "snake_case",
    rename_all_fields = "camelCase"
)]
pub enum Block {
    Text {
        text: String,
        #[serde(skip_serializing_if = "Option::is_none", default)]
        content_ref: Option<BlobRef>,
        #[serde(skip_serializing_if = "Option::is_none", default)]
        truncated: Option<bool>,
    },
    ReasoningText {
        text: String,
        #[serde(skip_serializing_if = "Option::is_none", default)]
        content_ref: Option<BlobRef>,
        portable: bool,
    },
    OpaqueSignature {
        opaque_ref: BlobRef,
        opaque_digest: String,
        portable: bool,
        provider_scope: ProviderScope,
        replay_policy: String,
    },
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ProviderScope {
    pub provider_id: String,
    pub model_id: String,
}

impl Block {
    pub fn text(value: &str) -> Block {
        Block::Text {
            text: value.to_string(),
            content_ref: None,
            truncated: None,
        }
    }

    pub fn reasoning(value: &str) -> Block {
        Block::ReasoningText {
            text: value.to_string(),
            content_ref: None,
            portable: true,
        }
    }

    pub fn text_body(&self) -> Option<&str> {
        match self {
            Block::Text { text, .. } => Some(text),
            _ => None,
        }
    }

    pub fn reasoning_body(&self) -> Option<&str> {
        match self {
            Block::ReasoningText { text, .. } => Some(text),
            _ => None,
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ModelMessagePayload {
    pub request_id: String,
    pub provider_id: String,
    pub model_id: String,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub finish_reason: Option<FinishReason>,
    pub blocks: Vec<Block>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum EffectClass {
    Read,
    Write,
    Delete,
    Network,
    Execute,
    Desktop,
}

impl EffectClass {
    /// Effects that touch an external object and therefore need a version
    /// binding before an approval can mean anything (§3.4).
    pub fn is_mutating(self) -> bool {
        matches!(self, EffectClass::Write | EffectClass::Delete)
    }

    /// Effects that can leave a file behind, and are therefore the only ones whose tool
    /// result may carry a per-file attribution ([`ToolArtifactSummary`]).
    ///
    /// `Execute` belongs here even though it is not a "mutation" in the approval sense: a
    /// program writes through its own redirection, so `is_mutating` cannot be the gate for
    /// "could this change the workspace" without excluding exactly the case the block
    /// exists for. `Read`, `Network` and `Desktop` are out: none of them writes a path
    /// inside the fence, and a block on such a result would be a claim with no scan behind
    /// it.
    pub fn can_change_workspace(self) -> bool {
        matches!(
            self,
            EffectClass::Write | EffectClass::Delete | EffectClass::Execute
        )
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RiskLevel {
    Low,
    Medium,
    High,
    Critical,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TargetKind {
    File,
    Directory,
    Remote,
    Process,
    Desktop,
    Unknown,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum VersionState {
    Present,
    Absent,
    Unknown,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ToolTarget {
    pub target_kind: TargetKind,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub normalized_target: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub version_state: Option<VersionState>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub target_version: Option<Option<String>>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ToolCallPayload {
    pub operation_id: String,
    pub tool_name: String,
    pub tool_implementation_version: String,
    pub arguments_digest: String,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub arguments_ref: Option<BlobRef>,
    pub effect_class: EffectClass,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub declared_read_only: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub declared_concurrent_safe: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub timeout_ms: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub max_output_bytes: Option<u64>,
    /// Where an `exec.run`-shaped call actually ran, after its `cwd` was resolved against
    /// the workspace (absolute and normalized). Absent for tools without a working directory
    /// and for calls recorded before the field existed. It is part of the call's identity:
    /// the executable and its arguments do not say which directory they observed.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub effective_cwd: Option<String>,
    pub target: ToolTarget,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Outcome {
    NotStarted,
    Succeeded,
    Failed,
    CancelledQuiescent,
    OutcomeUnknown,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum PairState {
    Paired,
    UnpairedSynthetic,
    AuditOnly,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ErrorClass {
    Timeout,
    Cancelled,
    PermissionDenied,
    NotFound,
    InvalidInput,
    ResourceExhausted,
    ExternalError,
    InternalError,
    Unknown,
}

/// The schema version of [`ToolArtifactSummary`].
pub const TOOL_ARTIFACTS_VERSION: &str = "pet-tool-artifacts-v1";

/// The most entries one list of a [`ToolArtifactSummary`] carries.
pub const TOOL_ARTIFACTS_MAX_ENTRIES: usize = 64;

/// The most bytes the entries of one [`ToolArtifactSummary`] may spend. Each entry is
/// charged its own path length plus [`TOOL_ARTIFACTS_ENTRY_COST`], so the bound is about
/// the size of the record and not about how large the files were.
pub const TOOL_ARTIFACTS_MAX_BYTES: usize = 32 * 1024;

/// What one entry is charged besides its path: a digest, two sizes and the field names.
pub const TOOL_ARTIFACTS_ENTRY_COST: usize = 96;

/// The longest path one entry states. A longer path is not cut in half — a path cut in
/// half names nothing — the entry is left out and counted in
/// [`ToolArtifactDropped`].
pub const TOOL_ARTIFACTS_MAX_PATH_CHARS: usize = 512;

/// One file an execution left behind, as the execution's own scan measured it.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ToolArtifactEntry {
    /// Absolute path, forward slashes, in the form the artifact manifest and the checker
    /// both take.
    pub path: String,
    pub sha256: String,
    pub bytes: u64,
    /// The digest a rewritten file carried before the execution. Absent for a file that did
    /// not exist before it, and absent for an addition — so "this overwrote a real file"
    /// and "this created one" stay different facts without a second scan.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub previous_sha256: Option<String>,
}

/// One entry an execution's scan refused, with the reason code it refused it for.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ToolArtifactRefusal {
    pub path: String,
    /// The scan's own reason code (`workspace_link_not_followed`, `workspace_file_too_large`,
    /// …). A code rather than prose: a reader filters on it.
    pub reason: String,
}

/// How many entries each list lost to the bounds above.
///
/// This is what keeps truncation from being silent: a block that states `complete: false`
/// and `dropped: {added: 3, …}` says both "these lists are not the whole difference" and
/// "three files are missing from the first one".
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ToolArtifactDropped {
    pub added: usize,
    pub modified: usize,
    pub removed: usize,
    pub refused: usize,
}

impl ToolArtifactDropped {
    pub fn any(self) -> bool {
        self.added + self.modified + self.removed + self.refused > 0
    }
}

/// What an execution changed in the workspace, per file, in a form that survives the turn.
///
/// The same fact the loop already adopts into the turn's artifact ledger, folded out of the
/// tool's own before/after scan rather than recomputed: a second scan here would be a later
/// claim about a workspace that may already have moved on, and what the record is supposed
/// to state is what *this* execution established. The block is bounded in both directions —
/// entries per list and bytes spent — and every entry the bounds leave out is counted, so a
/// reader can never mistake a cut block for a complete one.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ToolArtifactSummary {
    pub version: String,
    /// True only when the execution's scans reached the end of the tree **and** nothing was
    /// dropped to fit the bounds: then `added`/`modified`/`removed` are the whole
    /// difference. `false` states that they are the part that fits, and `dropped` says how
    /// much is missing.
    pub complete: bool,
    /// What the execution's own scan said about itself, kept separate from the bounds above:
    /// "the scan was cut short" and "this record was cut short" are different losses, and
    /// only one of them is about the workspace.
    pub source_complete: bool,
    /// The scanned root, as displayed.
    pub root: String,
    /// Files that were not there before the execution.
    pub added: Vec<ToolArtifactEntry>,
    /// Files that were there and whose bytes changed.
    pub modified: Vec<ToolArtifactEntry>,
    /// Files that were there and are gone. Recorded, never an artifact: a check cannot
    /// verify the digest of a file that no longer exists.
    pub removed: Vec<ToolArtifactEntry>,
    /// Entries the execution's scan refused to look at.
    pub refused: Vec<ToolArtifactRefusal>,
    /// Entries the bounds above removed, in list order.
    pub dropped: ToolArtifactDropped,
}

impl ToolArtifactSummary {
    /// Whether this execution is known to have changed nothing: a complete scan with no
    /// addition, no rewrite and no removal. A blocked or cut block answers `false`, because
    /// "nothing changed" is a claim about the whole tree.
    pub fn changed_nothing(&self) -> bool {
        self.complete
            && self.added.is_empty()
            && self.modified.is_empty()
            && self.removed.is_empty()
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ToolResultPayload {
    pub operation_id: String,
    pub outcome: Outcome,
    pub pair_state: PairState,
    /// The tool the model asked for, when this is an `unpaired_synthetic` result written
    /// for a call that was refused before a `tool_call` record existed (invalid
    /// arguments, policy refusal, cancellation, unknown tool). Absent for paired results,
    /// whose `tool_call` record already names the tool, and for older records.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub tool_name: Option<String>,
    /// A bounded, safe description of the target the refused call named, when the
    /// arguments carried one that can be extracted without recording the arguments
    /// themselves or any sensitive value. Absent when there is no such target.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub target: Option<ToolTarget>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub output_ref: Option<BlobRef>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub output_digest: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub summary: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub exit_code: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub error_class: Option<ErrorClass>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub truncated: Option<bool>,
    /// Whether the tool's process tree was **proven** gone when this result was written.
    ///
    /// `false` is not "it is still running"; it is "nobody proved it stopped". The
    /// distinction is what the branch lease rests on (D4.5-A6): a turn may only hand its
    /// branch to the next turn when every tool it started has this `true` (or was never
    /// started at all).
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub execution_quiescent: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub late_notice: Option<bool>,
    /// The pictures this result recorded, with **both** digests (B12/F14, X-W5a).
    ///
    /// `ToolMediaFact` carries the file's own `sha256` and the digest of the bytes an image
    /// part would carry (`wireSha256`) precisely so "no conversion happened" is a stated
    /// fact rather than an inference. Until this field existed those two digests lived only
    /// in the turn's in-memory facts and in the tool's `details`, neither of which is
    /// durable — so after the turn ended nobody could check which picture the model was
    /// shown. The bytes themselves are **not** here: `dataBase64` is stripped when the fact
    /// becomes a record, because the blob store already holds them and the log is not a
    /// second copy of an image.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub media: Option<Vec<ToolMediaFact>>,
    /// What this execution changed in the workspace, per file (W41 phase 1).
    ///
    /// `exec.run` computes a before/after scan of the tree and states the difference in
    /// `ToolExecution::details`; until this field existed that attribution died with the
    /// process, so a durable record of "a script produced `report.csv`" could not name the
    /// file or its digest, and any artifact judgement about it had to refuse. Present only
    /// for an execution whose effect class can change the workspace *and* that reported a
    /// scan — a tool that writes one named path states it through its own payload, and a
    /// read-only call has nothing to attribute.
    ///
    /// Absent means "no attribution was recorded", which is not the same as "nothing
    /// changed": [`ToolArtifactSummary::changed_nothing`] is the fact that says nothing
    /// changed.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub artifacts: Option<ToolArtifactSummary>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub plan_revision: Option<Value>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum OperationState {
    None,
    Intent,
    Authorized,
    Started,
    Observed,
    Committed,
    Unknown,
    Reconciled,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ReconcileMethod {
    FileVersionCheck,
    IdempotencyKeyLookup,
    ManualRequired,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ResolvedState {
    Committed,
    NotExecuted,
    Unknown,
}

/// Who is responsible for closing an unknown outcome (D4.5-A1).
///
/// The distinction is the whole point of the manual path: a live process can
/// attest its own stop (`current_process`), a restart can only hand the question
/// on (`next_start`), and only a person can say "I checked the outside world"
/// (`user`). Recovery writes `next_start`; it may not write `user`.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ReconcileOwner {
    User,
    CurrentProcess,
    NextStart,
}

/// The only thing a human can contribute to an unknown outcome: their word.
///
/// There is deliberately one variant. A user attestation records that the person
/// checked — never that the harness verified anything — so it can never be
/// conflated with a `committed` tool result or a verification verdict.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Attestation {
    UserAttested,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ReconcileBlock {
    pub method: ReconcileMethod,
    pub resolved_state: ResolvedState,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub evidence_ref: Option<String>,
    /// Who owes the decision: a person, this process, or the next start.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub reconcile_owner: Option<ReconcileOwner>,
    /// Present only when a person confirmed it by hand.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub attestation: Option<Attestation>,
    /// What the person checked, in their own words (or the evidence reference).
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub note: Option<String>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct OperationTransitionPayload {
    pub operation_id: String,
    pub from_state: OperationState,
    pub to_state: OperationState,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub intent_digest: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub authorization_digest: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub authorization_ref: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub reconcile: Option<ReconcileBlock>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Decision {
    Allow,
    Ask,
    Deny,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DecisionReason {
    HardGuardDeny,
    HardGuardAsk,
    ConfigAllow,
    ConfigAsk,
    SessionGrant,
    UserApproval,
    NoninteractiveDefaultDeny,
    PluginSuggestionRejected,
    ParentScopeNarrowed,
    NoUiFailClosed,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RuleSource {
    HardGuard,
    PolicyConfig,
    SessionGrant,
    UserApproval,
    ModeAuto,
    ModeYolo,
    Noninteractive,
    PluginSuggestion,
    ParentScope,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct HardGuard {
    pub evaluated: bool,
    pub verdict: Decision,
    pub rule_ids: Vec<String>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TargetBinding {
    pub normalized_target: String,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub target_version: Option<Option<String>>,
    pub tool_implementation_version: String,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub operation_id: Option<String>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ApprovalResponseKind {
    Approved,
    Denied,
    Expired,
    Cancelled,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RespondedBy {
    User,
    SystemTimeout,
    Policy,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ApprovalBlock {
    pub approval_id: String,
    pub response_kind: ApprovalResponseKind,
    pub responded_by: RespondedBy,
    pub responded_at: String,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub expires_at: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub approval_scope: Option<String>,
    pub permission_revision: u64,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PermissionDecisionPayload {
    pub request_id: String,
    pub decision: Decision,
    pub decision_reason: DecisionReason,
    pub rule_source: RuleSource,
    pub permission_revision: u64,
    pub hard_guard: HardGuard,
    pub target_binding: TargetBinding,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub approval: Option<ApprovalBlock>,
}

/// What an independent judgement concluded about a completion claim.
///
/// `Inconclusive` means the verifier ran and could not judge (D4.5-A8); `Failed` means it
/// judged the work and it did not meet the criterion. They are different facts and the
/// turn terminal keeps them apart (`verification_failed` vs `verification_inconclusive`).
///
/// `ManualRequired` is admitted by `contracts/verification.schema.json` (rules V3/V4 bind
/// it to a `manualRequired {reason, requiredRole, instructions}` block) and **this build
/// produces it nowhere**: 4.5 has no human-verification entry, and a human rubric may not
/// approve completion (D4.5-A8 — model self-assessment and non-executable judgement cannot
/// turn a turn into `completed`). The variant is kept because deleting it would remove the
/// contract's only way to say "a human must judge this", together with the two negative
/// samples that pin V3/V4; it is annotated rather than implemented, so nobody wires a fake
/// producer. Do not treat it as a missing feature.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Verdict {
    Verified,
    Failed,
    Inconclusive,
    ManualRequired,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum VerifierIndependence {
    SeparateProcess,
    SeparateHost,
    Human,
}

/// Why a context was compacted, in `contracts/events.schema.json`'s own vocabulary.
///
/// The set is closed on purpose: `manual`, `budget`, `overflow` and `branch` are the
/// only reasons a cut can have, and a fifth reason is a contract change rather than a
/// new string at a call site.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum CompactionReason {
    Manual,
    Budget,
    Overflow,
    Branch,
}

impl CompactionReason {
    pub fn as_str(self) -> &'static str {
        match self {
            CompactionReason::Manual => "manual",
            CompactionReason::Budget => "budget",
            CompactionReason::Overflow => "overflow",
            CompactionReason::Branch => "branch",
        }
    }
}

/// The durable range one compaction folded: `[fromSequence, toSequence]`.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CompactionRange {
    pub from_sequence: u64,
    pub to_sequence: u64,
}

/// Where the records behind a summary still are. The range is the same one the
/// summary folded; `rawRef` is set only when the folded bytes were copied into a
/// blob at compaction time.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct LosslessPointer {
    pub event_range_start: u64,
    pub event_range_end: u64,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub raw_ref: Option<BlobRef>,
}

/// `category: "context_compaction"` — the durable fact that a cut happened.
///
/// A `context_compaction` event is the *only* place a summary is stated: an assembly
/// that rebuilt a summary from whichever records it could still read would answer a
/// different prompt every time the window moved, which is the prefix drift this
/// payload exists to prevent. `splitsToolPair` is a constant `false`: a cut that
/// separates a call from its result is not a compaction, it is a broken history.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ContextCompactionPayload {
    pub context_revision: u64,
    pub cache_epoch: String,
    pub reason: CompactionReason,
    pub summary_ref: BlobRef,
    pub event_range: CompactionRange,
    pub lossless_pointer: LosslessPointer,
    pub splits_tool_pair: bool,
}

/// `category: "branch"`, the fork half of the lane: the durable fact that one branch was
/// forked off another (`contracts/events.schema.json#payloadBranchFork`).
///
/// The lane carries the audit records of its own working too — approval routing, background
/// retention and stream references — and those name themselves with a `kind` instead. This
/// record names itself by carrying none: see [`BRANCH_LANE_KINDS`] for the other half.
///
/// Append-only: the record is written into the **parent's** log, after the cut, and
/// nothing is deleted or rewritten. A reader that has this record can rebuild the
/// child's history as "the parent's records through `forked_at_sequence`, then the
/// child's own records" — which is why the anchor is stated twice (`anchorEventId`
/// and `anchorSequence`) instead of being inferred from the cut: a record whose cut
/// is one event too early keeps the taken-back message inside the new branch, and a
/// reader must be able to see that instead of producing a plausible-looking prompt.
///
/// Creation time is the envelope's `recordedAt`. It is deliberately not repeated
/// here: two timestamps for one record is two clocks, and they can disagree.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct BranchForkPayload {
    pub branch_id: String,
    pub parent_branch_id: String,
    pub forked_at_sequence: u64,
    pub reason: BranchReason,
    pub from_turn_id: String,
    pub anchor_event_id: String,
    pub anchor_sequence: u64,
    pub actor: ForkActor,
    /// The branch that owns the anchor. Older fork records omit this and therefore
    /// use the parent branch's local anchor coordinate.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub anchor_branch_id: Option<String>,
    /// The anchor's position in the parent's visible lineage coordinate.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub anchor_lineage_position: Option<u64>,
    /// The last visible lineage position inherited by the new branch.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub lineage_cut: Option<u64>,
}

/// Why a branch was forked. Closed set: a fifth reason is a contract change.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum BranchReason {
    /// A message was taken back: the fork moves the head to just before it.
    Undo,
    Retry,
    ManualFork,
    Import,
}

impl BranchReason {
    pub fn as_str(self) -> &'static str {
        match self {
            BranchReason::Undo => "undo",
            BranchReason::Retry => "retry",
            BranchReason::ManualFork => "manual_fork",
            BranchReason::Import => "import",
        }
    }
}

/// Who asked for the fork: a person taking a message back, or the harness itself.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ForkActor {
    User,
    Policy,
    System,
}

impl ForkActor {
    pub fn as_str(self) -> &'static str {
        match self {
            ForkActor::User => "user",
            ForkActor::Policy => "policy",
            ForkActor::System => "system",
        }
    }
}

/// Where the previous-request baseline came from (CACHE Task 2).
///
/// Three answers, and the third is not the second: `None` means **no baseline was found**, so
/// this request made no prefix claim at all. A legacy log with no projection events reads as
/// `none` — explicitly unknown, never as "the prefix was fine".
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum BaselineSource {
    /// The same process assembled the previous request (the loop's own memory).
    Process,
    /// A projection read back from the durable log after a restart.
    Durable,
    /// Nothing to compare against — the default, because a record that says nothing about its
    /// comparison point has made no comparison.
    #[default]
    None,
}

impl BaselineSource {
    pub fn as_str(self) -> &'static str {
        match self {
            BaselineSource::Process => "process",
            BaselineSource::Durable => "durable",
            BaselineSource::None => "none",
        }
    }
}

/// `category: "context_projection"` — one dispatched request's cache identity.
///
/// `projection` and `assertion` are the context builder's own objects (`request_projection` and
/// `prefix_assertion` in `contracts/context.md`), carried verbatim rather than re-modelled here:
/// the builder states them, this record only makes them durable. `baselineSource` says whether
/// the guard had anything to compare against, because "no violation" and "no comparison" are
/// different facts.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ContextProjectionPayload {
    pub epoch_id: String,
    pub projection: serde_json::Value,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub assertion: Option<serde_json::Value>,
    pub baseline_source: BaselineSource,
    /// How many times this conversation's prefix had been **replaced** (not merely extended) when
    /// this request was made. It is part of the epoch derivation and is not recoverable from the
    /// projection, so the record states it: a restart that read only the projection would derive
    /// a different epoch for the same identity.
    #[serde(default)]
    pub drift_generation: u64,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct VerificationEvidencePayload {
    pub verification_id: String,
    pub verification_result_ref: String,
    pub verification_result_digest: String,
    pub verdict: Verdict,
    pub verifier_independence: VerifierIndependence,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DeliveryPayload {
    pub delivery_id: String,
    pub content_ref: BlobRef,
    pub content_digest: String,
    pub partial: bool,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub verification_id: Option<Option<String>>,
    #[serde(skip_serializing_if = "Vec::is_empty", default)]
    pub pending_items: Vec<String>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TerminalState {
    Completed,
    Failed,
    Cancelled,
    BudgetExhausted,
    /// Delivered, never independently verified (W30-N07).
    ///
    /// The fifth state answers exactly one question: was an answer delivered? It does not
    /// claim the goal was met, the facts are right or the artifacts are good, so it is
    /// neither a softened `completed` nor a home for "partly done". Its only admitted
    /// reason code is `delivered_without_criteria`, its `verificationId` must be an
    /// *explicit* null, and the turn must not have been cancelled, budget-stopped or left
    /// with an unresolved side effect — all enforced at write time in `validate_payload`.
    DeliveredUnverified,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ReasonCode {
    pub code: String,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub detail: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub retryable: Option<bool>,
}

impl ReasonCode {
    pub fn new(code: &str, detail: Option<&str>) -> ReasonCode {
        ReasonCode {
            code: code.to_string(),
            detail: detail.map(str::to_string),
            retryable: None,
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Quiescence {
    pub cancel_requested: bool,
    pub logical_result_settled: bool,
    pub execution_quiescent: bool,
    pub side_effect_unknown: bool,
}

// PartialEq only: the usage rows carry an `f64` hit rate, so the payload as a whole is
// not an `Eq` type. Nothing orders or hashes a terminal payload; equality is for tests.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TurnTerminalPayload {
    pub turn_id: String,
    pub terminal_state: TerminalState,
    pub reason_codes: Vec<ReasonCode>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub verification_id: Option<Option<String>>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub quiescence: Option<Quiescence>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub partial_results_ref: Option<BlobRef>,
    /// The budget snapshot a `budget_exhausted` terminal is about.
    ///
    /// A separate field from `partialResultsRef` on purpose: that one is defined as
    /// verified partial *results*, and a snapshot is a reading of the resources, not work
    /// that survived. `contracts/turn-lifecycle.schema.json` requires this to be non-null
    /// whenever the terminal state is `budget_exhausted` (rule L9), and the blob itself
    /// says `recordKind: budget_snapshot` so no reader has to guess.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub budget_snapshot_ref: Option<BlobRef>,
    /// The turn's closed per-request usage ledger.
    ///
    /// It lives on the terminal because the terminal is the only record every turn is
    /// guaranteed to write exactly once, and because a turn's usage is a fact about
    /// *that turn*: a reader asking "what did turn X spend" gets one record instead of
    /// re-deriving a set from a stream. Per-request rows also travel on the
    /// `model_message` event that produced them, which is the live, one-row-at-a-time
    /// view; this is the same producer's closed set, including the requests that never
    /// produced a message (timeout, provider error, cancel).
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub usage: Option<TurnUsage>,
    #[serde(skip_serializing_if = "Vec::is_empty", default)]
    pub pending_items: Vec<String>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub finalization_attempts: Option<u64>,
}

/// The per-request ledger of one turn, in the shape the events contract's `usageBlock`
/// defines. `requests` holds the `usage_request` rows themselves, never an aggregate:
/// a total that cannot be decomposed is exactly what `contracts/context.md` §8 forbids.
#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TurnUsage {
    pub requests: Vec<Value>,
    pub usage_complete: bool,
    pub missing_request_ids: Vec<String>,
}

// ---------------------------------------------------------------------------
// Validation
// ---------------------------------------------------------------------------

/// Structural invariants the kernel enforces on every envelope it hands to the
/// store. This is deliberately narrower than the JSON Schema (which the harness
/// tests run against the real contract file); it exists so a malformed envelope
/// can never be *written*, not as a replacement for schema conformance.
/// The most controlled no-tool continuations one turn may record: three bounded
/// length continuations, matching the loop's recovery policy.
pub const MAX_FINALIZATION_ATTEMPTS: u64 = 3;

pub fn validate_event(event: &EventEnvelope) -> Result<(), String> {
    if !is_namespaced_id(&event.event_id) {
        return Err(format!("eventId is not namespaced: {:?}", event.event_id));
    }
    if event.schema_version != EVENTS_SCHEMA_VERSION {
        return Err(format!(
            "schemaVersion must be {EVENTS_SCHEMA_VERSION}, got {:?}",
            event.schema_version
        ));
    }
    event.identity.validate()?;
    if event.sequence == 0 {
        return Err("sequence must be >= 1".to_string());
    }
    if event.watermark.durable_commit.store_kind != "sqlite-wal"
        || event.watermark.durable_commit.synchronous != "FULL"
    {
        return Err("durableCommit must be sqlite-wal/FULL".to_string());
    }
    if event.watermark.durable_commit.transaction_id.is_empty() {
        return Err("durableCommit.transactionId is required".to_string());
    }
    match event.watermark.stage {
        Stage::Durable => {
            if event.watermark.published_at.is_some() {
                return Err("stage=durable requires publishedAt=null (W1)".to_string());
            }
        }
        Stage::Published => {
            let Some(published_at) = event.watermark.published_at.as_deref() else {
                return Err("stage=published requires publishedAt (W1)".to_string());
            };
            let durable = parse_rfc3339_millis(&event.watermark.durable_at)
                .ok_or_else(|| "durableAt is not a timestamp".to_string())?;
            let published = parse_rfc3339_millis(published_at)
                .ok_or_else(|| "publishedAt is not a timestamp".to_string())?;
            if published < durable {
                return Err("durableAt must be <= publishedAt (W2)".to_string());
            }
        }
    }
    validate_payload(event)?;
    Ok(())
}

/// The records a `delivered_unverified` terminal is a claim *about*.
///
/// [`validate_payload`] judges one event against its own contract. Three of the facts the
/// fifth state rests on are not in that event at all: that the submission declared no
/// criterion, that an answer was really delivered, and that nothing verified it. A single
/// record cannot show any of them, so they are judged here, from the records themselves, by
/// the layer that holds all of them at once — `pet-loop`, immediately before it closes the
/// turn (W30-N07 §3 row 4, §6).
///
/// Every field is a *fact read back*, never a summary of one: `submitted_verification` is
/// the spec the accepted submission carried, `deliveries` are the delivery records the turn
/// wrote, `delivered_answer` is the text read back out of the blob the last delivery names,
/// and `verification_evidence` counts the evidence records the turn wrote. Nothing here is
/// inferred from the model's answer, from how many files were written, or from the wording
/// of a reason code.
#[derive(Clone, Copy, Debug)]
pub struct DeliveredUnverifiedRecords<'a> {
    /// The criterion the *submission* declared, as the submission stated it.
    ///
    /// `None` is required, and it is the only thing that can establish it: §6 of the
    /// ruling names "a criterion that was declared and then lost" as the highest risk this
    /// whole change runs, so the test is the submission's own declaration rather than
    /// anything the turn produced.
    pub submitted_verification: Option<&'a VerifySpec>,
    /// The delivery records this turn wrote, in the order it wrote them.
    pub deliveries: &'a [DeliveryPayload],
    /// The answer read back out of the last delivery's `contentRef` blob.
    ///
    /// `None` when that blob is unreachable or does not decode as text. A delivery whose
    /// bytes cannot be read is not evidence that the user can read anything, so it is
    /// refused below rather than treated as an empty answer.
    pub delivered_answer: Option<&'a str>,
    /// How many `verification_evidence` records belong to this turn.
    pub verification_evidence: u64,
}

/// Whether the turn's records support a `delivered_unverified` terminal.
///
/// The terminal's own half of the contract — explicit null `verificationId`, quiescence,
/// the single admitted reason code with a detail, real finalization attempts — is enforced
/// at write time in [`validate_payload`]. This is the other half: that there is a delivery
/// to be neutral *about*, and that nothing was ever in a position to judge it.
pub fn validate_delivered_unverified_records(
    records: &DeliveredUnverifiedRecords<'_>,
) -> Result<(), String> {
    if let Some(spec) = records.submitted_verification {
        return Err(format!(
            "the submission declared a criterion ({}), so a turn with no verdict is \
             failed·verification_inconclusive and not a neutral delivery: this state is only \
             for turns nothing was asked to judge (W30-N07 §6)",
            describe_criterion(spec)
        ));
    }
    if records.verification_evidence > 0 {
        return Err(format!(
            "{} verification evidence record(s) exist, so something did judge this turn: \
             delivered_unverified is for turns nothing judged (W30-N07)",
            records.verification_evidence
        ));
    }
    let Some(delivery) = records.deliveries.last() else {
        return Err(
            "no delivery record was written, so nothing was handed to the user and \
                    nothing was delivered (W30-N07)"
                .to_string(),
        );
    };
    // §7-1 of the ruling: a `partial: false` delivery must carry a verification reference,
    // so a complete delivery standing next to a terminal that says nothing verified this
    // turn would contradict itself. The fifth state delivers `partial: true` — that flag
    // means "not entitled to a verified completion", not "the answer was cut off".
    if !delivery.partial {
        return Err(
            "the delivery is complete (partial=false) next to a terminal that says \
                    nothing verified this turn (W30-N07 §7-1)"
                .to_string(),
        );
    }
    if delivery.verification_id.clone().flatten().is_some() {
        return Err(
            "the delivery names a verification the terminal says does not exist \
                    (W30-N07)"
                .to_string(),
        );
    }
    let Some(answer) = records.delivered_answer else {
        return Err(
            "the delivery's content blob is not readable, so \"the answer was \
                    delivered\" is not a fact this turn can show (W30-N07)"
                .to_string(),
        );
    };
    if answer.trim().is_empty() {
        return Err(
            "the delivered answer is blank: an empty body is not an answer, and the \
                    fifth state needs one that was actually given (W30-N07)"
                .to_string(),
        );
    }
    // The bytes that were read back are the bytes the record claims: without this, a
    // `contentRef` and a `contentDigest` could name two different documents and both would
    // pass every check above.
    if sha256_digest(answer.as_bytes()) != delivery.content_digest {
        return Err(
            "the delivered bytes are not the bytes the delivery record names \
                    (contentDigest mismatch) (W30-N07)"
                .to_string(),
        );
    }
    Ok(())
}

/// How an error message names the criterion a submission declared.
fn describe_criterion(spec: &VerifySpec) -> String {
    if spec.is_artifacts() {
        return "mode=artifacts".to_string();
    }
    if spec.command.is_empty() {
        return "mode=command with an empty argv".to_string();
    }
    format!("mode=command, argv={}", spec.command.join(" "))
}

// ---------------------------------------------------------------------------
// The `branch` lane's own records.
//
// `category: "branch"` carries two shapes: the fork declaration (no `kind`, eight closed
// fields) and the lane's audit records (a `kind` discriminator and that kind's fields). The
// table below is the write gate's half of `contracts/events.schema.json#payloadBranchLane`:
// one row per kind, one entry per field. The tests in this file read the schema off disk and
// fail if the two ever disagree about a kind, a field or a field's type, and an unknown
// `kind` is refused here rather than accepted as "some other lane record".
// ---------------------------------------------------------------------------

/// What one field of a lane record is, in the terms the schema states it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum LaneFieldRule {
    /// `namespacedId`
    Name,
    /// `namespacedId` or null: the key is always written, the value may be absent
    NameOrNull,
    /// A string that says something (`minLength: 1`)
    Text,
    TextOrNull,
    /// `$defs.digest`: `sha256:` and 64 lowercase hex digits
    Digest,
    /// An integer at or above the given minimum
    Count(u64),
    CountOrNull(u64),
    /// Any signed integer or null
    IntOrNull,
    Flag,
    /// A string from a closed set
    Choice(&'static [&'static str]),
    /// `timestamp` or null
    TimeOrNull,
    /// `eventIdentity`
    Identity,
    /// A field a record may leave out, held to the inner rule when it is there.
    ///
    /// A record written before the field existed is still a record a reader must be able to
    /// read, so absence is accepted; a value that is present is checked exactly as if the
    /// field were mandatory, because "optional" may not become "anything".
    Optional(&'static LaneFieldRule),
    /// `blobRef`
    Blob,
    BlobOrNull,
}

/// One kind the lane carries, and the fields it must state.
struct LaneKindRule {
    kind: &'static str,
    fields: &'static [(&'static str, LaneFieldRule)],
}

/// One receipt the model actually consumed with a served reply.
///
/// Written in the same transaction and publish batch as the `model_message` that served the
/// request, after it, keyed by the request and the exact receipt identity. Projections read
/// this fact to decide what has already been consumed, so a crash between the reply and any
/// legacy acceptance index cannot inject the same input again.
pub const ASYNC_CONSUMED_EVENT_KIND: &str = "async_consumed";

/// The lane records `category: "branch"` may carry, by kind.
///
/// Each row is written from the code that produces the record — the approval route
/// (`pet-loop/src/lib.rs`), the delegated approval (`pet-harness/src/lib.rs`), the retention
/// decision (`pet-harness/src/lib.rs`), the two stream references
/// (`pet-harness/src/output_blob.rs`) and one goal's independent evaluation
/// (`pet-harness/src/goals/evaluator.rs`). A new producer adds a row here and a matching arm in
/// `contracts/events.schema.json`; either one alone is a record its contract cannot describe.
const BRANCH_LANE_KINDS: &[LaneKindRule] = &[
    LaneKindRule {
        kind: ASYNC_CONSUMED_EVENT_KIND,
        fields: &[
            ("requestId", LaneFieldRule::Name),
            ("receipt", LaneFieldRule::Text),
        ],
    },
    LaneKindRule {
        kind: "approval_route_result",
        fields: &[
            ("requestId", LaneFieldRule::Name),
            ("responderConnectionId", LaneFieldRule::CountOrNull(0)),
            ("reason", LaneFieldRule::TextOrNull),
        ],
    },
    LaneKindRule {
        kind: "approval_delegation_result",
        fields: &[
            ("parentIdentity", LaneFieldRule::Identity),
            ("childIdentity", LaneFieldRule::Identity),
            ("requestId", LaneFieldRule::Name),
            ("responderConnectionId", LaneFieldRule::CountOrNull(0)),
            ("reason", LaneFieldRule::TextOrNull),
            (
                "decision",
                LaneFieldRule::Choice(&["Allow", "Deny", "Expired", "Cancelled"]),
            ),
        ],
    },
    LaneKindRule {
        kind: "background_retention",
        fields: &[
            ("action", LaneFieldRule::Choice(&["retain", "stop"])),
            ("taskId", LaneFieldRule::Text),
            ("program", LaneFieldRule::Text),
            ("ownerScope", LaneFieldRule::Choice(&["turn", "session"])),
            (
                "previousOwnerScope",
                LaneFieldRule::Choice(&["turn", "session"]),
            ),
            ("ownerSessionId", LaneFieldRule::Name),
            ("ownerTurnId", LaneFieldRule::NameOrNull),
            ("revision", LaneFieldRule::Count(1)),
            ("creationIdentity", LaneFieldRule::Identity),
            ("actor", LaneFieldRule::Identity),
            ("retainedAt", LaneFieldRule::TimeOrNull),
            ("deadlineAt", LaneFieldRule::TimeOrNull),
            (
                "deadlineScope",
                LaneFieldRule::Choice(&["explicit", "session_end"]),
            ),
            ("stillRunning", LaneFieldRule::Flag),
        ],
    },
    LaneKindRule {
        kind: "background_output",
        fields: &[
            ("stream", LaneFieldRule::Choice(&["stdout", "stderr"])),
            ("outputRef", LaneFieldRule::Blob),
        ],
    },
    LaneKindRule {
        kind: "background_log_chunk",
        fields: &[
            ("stream", LaneFieldRule::Choice(&["stdout", "stderr"])),
            ("sequence", LaneFieldRule::Count(0)),
            ("offset", LaneFieldRule::Count(0)),
            ("length", LaneFieldRule::Count(0)),
            ("outputRef", LaneFieldRule::Blob),
        ],
    },
    LaneKindRule {
        kind: "background_started",
        fields: &[
            ("taskId", LaneFieldRule::Text),
            ("revision", LaneFieldRule::Count(1)),
            ("program", LaneFieldRule::Text),
        ],
    },
    LaneKindRule {
        kind: "background_ended",
        fields: &[
            ("taskId", LaneFieldRule::Text),
            ("revision", LaneFieldRule::Count(1)),
            ("program", LaneFieldRule::Text),
            (
                "status",
                LaneFieldRule::Choice(&["completed", "failed", "cancelled", "unknown"]),
            ),
            ("exitCode", LaneFieldRule::IntOrNull),
            ("stopReason", LaneFieldRule::TextOrNull),
            ("stdoutRef", LaneFieldRule::BlobOrNull),
            ("stderrRef", LaneFieldRule::BlobOrNull),
        ],
    },
    LaneKindRule {
        kind: "background_output_finalized",
        fields: &[
            ("taskId", LaneFieldRule::Text),
            ("revision", LaneFieldRule::Count(1)),
            ("stream", LaneFieldRule::Choice(&["stdout", "stderr"])),
            ("blobRef", LaneFieldRule::Blob),
            ("complete", LaneFieldRule::Flag),
            ("error", LaneFieldRule::TextOrNull),
        ],
    },
    LaneKindRule {
        kind: "background_accepted",
        fields: &[
            ("taskId", LaneFieldRule::Text),
            ("revision", LaneFieldRule::Count(1)),
        ],
    },
    LaneKindRule {
        kind: "task_guidance",
        fields: &[
            ("taskId", LaneFieldRule::Text),
            ("runGeneration", LaneFieldRule::Count(1)),
            ("messageId", LaneFieldRule::Name),
            ("message", LaneFieldRule::Text),
            ("parentTurnId", LaneFieldRule::Text),
            ("sourceKind", LaneFieldRule::Choice(&["integration"])),
            ("source", LaneFieldRule::Choice(&["coordinator"])),
            // The sender's own identity: who wrote this guidance, which the envelope
            // deliberately does not say (it names the child branch and the writing instance).
            (
                "provenance",
                LaneFieldRule::Optional(&LaneFieldRule::Identity),
            ),
        ],
    },
    LaneKindRule {
        kind: "task_guidance_accepted",
        fields: &[
            ("taskId", LaneFieldRule::Text),
            ("runGeneration", LaneFieldRule::Count(1)),
            ("messageId", LaneFieldRule::Name),
        ],
    },
    LaneKindRule {
        kind: "task_response",
        fields: &[
            ("taskId", LaneFieldRule::Text),
            ("runGeneration", LaneFieldRule::Count(1)),
            ("responseId", LaneFieldRule::Name),
            (
                "responseKind",
                LaneFieldRule::Choice(&["finding", "blocker", "progress"]),
            ),
            ("summary", LaneFieldRule::Text),
            ("message", LaneFieldRule::Text),
            ("parentTurnId", LaneFieldRule::Text),
            ("sourceKind", LaneFieldRule::Choice(&["integration"])),
            ("source", LaneFieldRule::Choice(&["subagent"])),
            // The child's own identity: the response is the parent branch's fact, so the
            // envelope cannot carry the sender. Absent on records written before it existed.
            (
                "provenance",
                LaneFieldRule::Optional(&LaneFieldRule::Identity),
            ),
        ],
    },
    LaneKindRule {
        kind: "task_response_accepted",
        fields: &[
            ("taskId", LaneFieldRule::Text),
            ("runGeneration", LaneFieldRule::Count(1)),
            ("responseId", LaneFieldRule::Name),
        ],
    },
    LaneKindRule {
        kind: "task_result",
        fields: &[
            ("taskId", LaneFieldRule::Text),
            ("resultRevision", LaneFieldRule::Count(1)),
            ("parentTurnId", LaneFieldRule::Text),
            ("resultKind", LaneFieldRule::Text),
            ("summary", LaneFieldRule::TextOrNull),
            ("resultRef", LaneFieldRule::Text),
            ("artifactRefs", LaneFieldRule::Text),
            ("verificationState", LaneFieldRule::Text),
            ("baseDigest", LaneFieldRule::TextOrNull),
            ("changedPaths", LaneFieldRule::Text),
            ("requestsUsed", LaneFieldRule::Count(0)),
            ("recordedAt", LaneFieldRule::Text),
            ("origin", LaneFieldRule::TextOrNull),
        ],
    },
    LaneKindRule {
        kind: "task_result_accepted",
        fields: &[
            ("taskId", LaneFieldRule::Text),
            ("resultRevision", LaneFieldRule::Count(1)),
        ],
    },
    LaneKindRule {
        kind: "evaluator_verdict",
        fields: &[
            ("evaluatorId", LaneFieldRule::Name),
            ("goalId", LaneFieldRule::Name),
            ("goalRevision", LaneFieldRule::Count(1)),
            ("parentTurnId", LaneFieldRule::Name),
            ("subjectDigest", LaneFieldRule::Digest),
            (
                "verdict",
                LaneFieldRule::Choice(&["pass", "fail", "unknown"]),
            ),
            ("evidenceRef", LaneFieldRule::Text),
            ("evidenceDigest", LaneFieldRule::Digest),
        ],
    },
];

/// What `payloadBranchLane` and [`BRANCH_LANE_KINDS`] both say a lane record is.
///
/// Unknown kinds are refused by name: a record nobody declares is a record no reader can
/// read, and accepting it as "some lane record" is what let a misspelled kind pass. The
/// object is closed, so a field no row names is refused too — a line of evidence no contract
/// describes is indistinguishable from a field a reader will misread.
fn validate_branch_lane(kind: &str, payload: &Value) -> Result<(), String> {
    let Some(rule) = BRANCH_LANE_KINDS.iter().find(|rule| rule.kind == kind) else {
        let known: Vec<&str> = BRANCH_LANE_KINDS.iter().map(|rule| rule.kind).collect();
        return Err(format!(
            "branch.kind {kind:?} is unknown: a branch record is either a fork declaration \
             (branchId) or one of these lane kinds: {}",
            known.join(", ")
        ));
    };
    let object = payload
        .as_object()
        .ok_or_else(|| "a branch lane record must be an object".to_string())?;
    for key in object.keys() {
        if key != "kind" && !rule.fields.iter().any(|(name, _)| name == key) {
            return Err(format!(
                "branch.{key} is not a field of {kind}: a lane record is a closed object"
            ));
        }
    }
    for (name, field) in rule.fields {
        let Some(value) = object.get(*name) else {
            if matches!(field, LaneFieldRule::Optional(_)) {
                continue;
            }
            return Err(format!("branch.{name} is required by {kind}"));
        };
        lane_field_ok(name, *field, value)?;
    }
    Ok(())
}

fn lane_field_ok(name: &str, rule: LaneFieldRule, value: &Value) -> Result<(), String> {
    let null = value.is_null();
    match rule {
        LaneFieldRule::Name => {
            let text = value
                .as_str()
                .ok_or_else(|| format!("branch.{name} must be a namespaced id"))?;
            if !is_namespaced_id(text) {
                return Err(format!("branch.{name} is not a namespaced id: {text:?}"));
            }
        }
        LaneFieldRule::NameOrNull if null => {}
        LaneFieldRule::NameOrNull => lane_field_ok(name, LaneFieldRule::Name, value)?,
        LaneFieldRule::Text => {
            let text = value
                .as_str()
                .ok_or_else(|| format!("branch.{name} must be a string"))?;
            if text.trim().is_empty() {
                return Err(format!("branch.{name} must not be empty"));
            }
        }
        LaneFieldRule::TextOrNull if null => {}
        LaneFieldRule::TextOrNull => lane_field_ok(name, LaneFieldRule::Text, value)?,
        LaneFieldRule::Digest => {
            let text = value
                .as_str()
                .ok_or_else(|| format!("branch.{name} must be a sha256 digest"))?;
            if !is_digest(text) {
                return Err(format!(
                    "branch.{name} is not a sha256 digest (sha256: and 64 lowercase hex \
                     digits): {text:?}"
                ));
            }
        }
        LaneFieldRule::Count(minimum) => match value.as_u64() {
            Some(count) if count >= minimum => {}
            _ => {
                return Err(format!(
                    "branch.{name} must be an integer >= {minimum}, got {value}"
                ));
            }
        },
        LaneFieldRule::CountOrNull(_) if null => {}
        LaneFieldRule::CountOrNull(minimum) => {
            lane_field_ok(name, LaneFieldRule::Count(minimum), value)?
        }
        LaneFieldRule::IntOrNull if null => {}
        LaneFieldRule::IntOrNull => {
            if value.as_i64().is_none() {
                return Err(format!(
                    "branch.{name} must be an integer or null, got {value}"
                ));
            }
        }
        LaneFieldRule::Flag => {
            if !value.is_boolean() {
                return Err(format!("branch.{name} must be a boolean, got {value}"));
            }
        }
        LaneFieldRule::Choice(values) => {
            let text = value
                .as_str()
                .ok_or_else(|| format!("branch.{name} must be a string"))?;
            if !values.contains(&text) {
                return Err(format!(
                    "branch.{name} must be one of {}, got {text:?}",
                    values.join(", ")
                ));
            }
        }
        LaneFieldRule::TimeOrNull if null => {}
        LaneFieldRule::TimeOrNull => {
            let text = value
                .as_str()
                .ok_or_else(|| format!("branch.{name} must be a timestamp or null"))?;
            if !(20..=40).contains(&text.len()) {
                return Err(format!(
                    "branch.{name} is not an RFC 3339 timestamp: {text:?}"
                ));
            }
        }
        LaneFieldRule::Identity => lane_identity_ok(name, value)?,
        LaneFieldRule::Optional(inner) => lane_field_ok(name, *inner, value)?,
        LaneFieldRule::Blob => lane_blob_ok(name, value)?,
        LaneFieldRule::BlobOrNull if null => {}
        LaneFieldRule::BlobOrNull => lane_field_ok(name, LaneFieldRule::Blob, value)?,
    }
    Ok(())
}

/// A nested identity in a lane record: the envelope's identity rules, and only its fields.
fn lane_identity_ok(name: &str, value: &Value) -> Result<(), String> {
    const FIELDS: [&str; 11] = [
        "profileId",
        "instanceId",
        "instanceEpoch",
        "backendId",
        "sessionId",
        "branchId",
        "turnId",
        "requestId",
        "operationId",
        "petId",
        "origin",
    ];
    let object = value
        .as_object()
        .ok_or_else(|| format!("branch.{name} must be an identity object"))?;
    for key in object.keys() {
        if !FIELDS.contains(&key.as_str()) {
            return Err(format!(
                "branch.{name}.{key} is not an identity field: an identity is a closed object"
            ));
        }
    }
    let identity: Identity =
        from_payload(value).map_err(|error| format!("branch.{name}: {error}"))?;
    identity
        .validate()
        .map_err(|error| format!("branch.{name}: {error}"))?;
    if let Some(pet_id) = object.get("petId") {
        match pet_id.as_u64() {
            Some(id) if id <= 128 => {}
            _ => return Err(format!("branch.{name}.petId must be an integer 0..=128")),
        }
    }
    if let Some(origin) = object.get("origin") {
        let text = origin.as_str().unwrap_or_default();
        if text.is_empty() || text.len() > 256 {
            return Err(format!("branch.{name}.origin must be 1..=256 characters"));
        }
    }
    Ok(())
}

/// A nested blob reference in a lane record, held to `$defs.blobRef`: an fsynced, reachable
/// reference whose id is its own digest. A lane record that referenced bytes that may not be
/// there would make the stream unreadable without saying so.
fn lane_blob_ok(name: &str, value: &Value) -> Result<(), String> {
    const FIELDS: [&str; 6] = [
        "blobId",
        "digest",
        "totalBytes",
        "preview",
        "durability",
        "reachable",
    ];
    let object = value
        .as_object()
        .ok_or_else(|| format!("branch.{name} must be a blob reference"))?;
    for key in object.keys() {
        if !FIELDS.contains(&key.as_str()) {
            return Err(format!("branch.{name}.{key} is not a blob reference field"));
        }
    }
    let blob: BlobRef = from_payload(value).map_err(|error| format!("branch.{name}: {error}"))?;
    if !is_digest(&blob.digest) {
        return Err(format!("branch.{name}.digest is not a sha256 digest"));
    }
    if blob.blob_id != format!("blob:{}", blob.digest) {
        return Err(format!(
            "branch.{name}.blobId must name its own digest, got {:?}",
            blob.blob_id
        ));
    }
    if blob.durability != "fsynced" || !blob.reachable {
        return Err(format!(
            "branch.{name} must be an fsynced, reachable blob: a record that references \
             bytes that may not be there is a stream nobody can page"
        ));
    }
    if let Some(preview) = &blob.preview {
        if preview.len() > 4096 {
            return Err(format!("branch.{name}.preview must be at most 4096 bytes"));
        }
    }
    Ok(())
}

fn validate_payload(event: &EventEnvelope) -> Result<(), String> {
    let payload = &event.payload;
    match event.category {
        Category::UserIntent => {
            let user: UserIntentPayload = from_payload(payload)?;
            if user.canonicalization_version != crate::canonical::CANONICALIZATION_VERSION {
                return Err("user_intent must carry canonicalizationVersion=g1-cjson-v1".into());
            }
            if !is_digest(&user.payload_digest) {
                return Err("user_intent.payloadDigest is not a sha256 digest".into());
            }
            if user.acceptance_receipt_ref.is_empty() {
                return Err("user_intent must reference its acceptance receipt (A4)".into());
            }
            match (user.user_text_version, user.user_text_ref.as_ref()) {
                (None, None) => (),
                (Some(1), Some(reference))
                    if user.intent_kind == IntentKind::UserMessage
                        && user.source_kind == SourceKind::Ui
                        && is_digest(&reference.digest)
                        && reference.total_bytes > 0 => {}
                _ => return Err("invalid original user text reference".into()),
            }
            if let Some(attachments) = &user.attachments {
                for attachment in attachments {
                    if attachment.bytes == 0
                        || attachment.path.trim().is_empty()
                        || attachment
                            .sha256
                            .as_ref()
                            .is_some_and(|digest| !is_digest(digest))
                    {
                        return Err("invalid user intent attachments".into());
                    }
                }
            }
        }
        Category::ModelMessage => {
            let message: ModelMessagePayload = from_payload(payload)?;
            if message.blocks.is_empty() {
                return Err("model_message.blocks must not be empty".into());
            }
        }
        Category::ToolCall => {
            let call: ToolCallPayload = from_payload(payload)?;
            if !is_digest(&call.arguments_digest) {
                return Err("tool_call.argumentsDigest is not a sha256 digest".into());
            }
            if matches!(call.effect_class, EffectClass::Write | EffectClass::Delete)
                && call.target.version_state.is_none()
            {
                return Err("write/delete tool_call requires target.versionState".into());
            }
            if matches!(call.target.version_state, Some(VersionState::Present)) {
                let version = call.target.target_version.clone().flatten();
                match version {
                    Some(version) if is_digest(&version) => {}
                    _ => {
                        return Err(
                            "versionState=present requires a sha256 targetVersion".to_string()
                        );
                    }
                }
            }
        }
        Category::ToolResult => {
            let result: ToolResultPayload = from_payload(payload)?;
            if matches!(result.outcome, Outcome::OutcomeUnknown)
                && !matches!(result.pair_state, PairState::AuditOnly)
            {
                return Err("outcome_unknown requires pairState=audit_only (O4)".into());
            }
            if result.late_notice == Some(true)
                && !matches!(result.pair_state, PairState::AuditOnly)
            {
                return Err("lateNotice=true requires pairState=audit_only (O3)".into());
            }
            if matches!(result.outcome, Outcome::NotStarted)
                && matches!(result.pair_state, PairState::AuditOnly)
            {
                return Err("not_started cannot be audit_only".into());
            }
        }
        Category::OperationTransition => {
            let transition: OperationTransitionPayload = from_payload(payload)?;
            if transition.from_state == transition.to_state {
                return Err("operation_transition must change state".into());
            }
            if transition.from_state == OperationState::None
                && !matches!(
                    transition.to_state,
                    OperationState::Intent | OperationState::Committed | OperationState::Unknown
                )
            {
                return Err("none may only move to intent (O1)".into());
            }
            if transition.from_state == OperationState::Committed
                && transition.to_state == OperationState::Started
            {
                return Err("committed -> started is forbidden (no re-execution)".into());
            }
            if transition.from_state == OperationState::Unknown
                && transition.to_state == OperationState::Started
            {
                return Err("unknown -> started is forbidden (no unverified re-run)".into());
            }
            if transition.to_state == OperationState::Reconciled && transition.reconcile.is_none() {
                return Err("toState=reconciled requires a reconcile block (O2)".into());
            }
            if let Some(block) = &transition.reconcile {
                // D4.5-A1: a manual reconcile is a person's statement, and the record
                // has to say so. Without this rule the recovery pass could (and did)
                // write `unknown -> reconciled` with `manual_required`, sealing the
                // operation while nobody had checked anything — and `event.rs` forbids
                // a same-state transition, so the person who later checked had no legal
                // place to record it.
                if block.attestation.is_some()
                    && !matches!(block.method, ReconcileMethod::ManualRequired)
                {
                    return Err(
                        "attestation belongs only to method=manual_required (A1)".to_string()
                    );
                }
                if transition.to_state == OperationState::Reconciled
                    && matches!(block.method, ReconcileMethod::ManualRequired)
                {
                    if !matches!(block.attestation, Some(Attestation::UserAttested)) {
                        return Err(
                            "a manual_required reconcile requires attestation=user_attested \
                             (a machine may not close what only a person can check, A1)"
                                .to_string(),
                        );
                    }
                    if !matches!(block.reconcile_owner, Some(ReconcileOwner::User)) {
                        return Err(
                            "a user attestation requires reconcileOwner=user (A1)".to_string()
                        );
                    }
                    let note = block.note.as_deref().unwrap_or("").trim();
                    if note.is_empty() && block.evidence_ref.is_none() {
                        return Err(
                            "a manual attestation must state a note or an evidenceRef (A1)"
                                .to_string(),
                        );
                    }
                }
                // D4.5-A1 machine evidence (`durability.md` U3): a machine may close an
                // unknown outcome, but only by naming the record it read and only into a
                // state it actually resolved. Without these rules a machine-shaped block
                // said "committed" and pointed at nothing, which is an assertion wearing
                // an evidence field's clothes.
                if transition.to_state == OperationState::Reconciled
                    && !matches!(block.method, ReconcileMethod::ManualRequired)
                {
                    if block
                        .evidence_ref
                        .as_deref()
                        .unwrap_or("")
                        .trim()
                        .is_empty()
                    {
                        return Err(
                            "a machine reconcile must name the evidence it read in evidenceRef \
                             (A1)"
                                .to_string(),
                        );
                    }
                    if matches!(block.resolved_state, ResolvedState::Unknown) {
                        return Err(
                            "a machine reconcile must resolve the state; leaving it unknown is \
                             what method=manual_required is for (A1)"
                                .to_string(),
                        );
                    }
                    if matches!(block.reconcile_owner, Some(ReconcileOwner::User)) {
                        return Err(
                            "a machine reconcile cannot claim reconcileOwner=user (A1)".to_string()
                        );
                    }
                }
            }
        }
        Category::PermissionDecision => {
            let decision: PermissionDecisionPayload = from_payload(payload)?;
            if !decision.hard_guard.evaluated {
                return Err("permission_decision.hardGuard.evaluated must be true (P1)".into());
            }
            match decision.decision {
                Decision::Deny => {
                    if !matches!(
                        decision.decision_reason,
                        DecisionReason::HardGuardDeny
                            | DecisionReason::PluginSuggestionRejected
                            | DecisionReason::ParentScopeNarrowed
                            | DecisionReason::NoninteractiveDefaultDeny
                            | DecisionReason::NoUiFailClosed
                    ) {
                        return Err(
                            "deny needs a deny-class decisionReason (§4.3 mapping)".to_string()
                        );
                    }
                }
                Decision::Allow => {
                    if !matches!(
                        decision.decision_reason,
                        DecisionReason::ConfigAllow
                            | DecisionReason::SessionGrant
                            | DecisionReason::UserApproval
                    ) {
                        return Err(
                            "allow needs an allow-class decisionReason (§4.3 mapping)".to_string()
                        );
                    }
                }
                Decision::Ask => {}
            }
            if let Some(approval) = &decision.approval {
                if matches!(approval.response_kind, ApprovalResponseKind::Approved)
                    && !matches!(approval.responded_by, RespondedBy::User)
                {
                    return Err("approved requires respondedBy=user (P22)".into());
                }
                // P22's other direction: `expired` means nobody answered in time, so
                // the attribution is the clock (`system_timeout`) or the endpoint's
                // own refusal (`policy`). `user` would record a human who was never
                // asked — the one reading the durable record cannot support.
                if matches!(approval.response_kind, ApprovalResponseKind::Expired)
                    && !matches!(
                        approval.responded_by,
                        RespondedBy::SystemTimeout | RespondedBy::Policy
                    )
                {
                    return Err("expired requires respondedBy=system_timeout|policy (P22)".into());
                }
            }
        }
        Category::VerificationEvidence => {
            let evidence: VerificationEvidencePayload = from_payload(payload)?;
            if !is_digest(&evidence.verification_result_digest) {
                return Err("verification evidence needs a sha256 result digest".into());
            }
        }
        Category::Delivery => {
            let delivery: DeliveryPayload = from_payload(payload)?;
            if !delivery.partial && delivery.verification_id.clone().flatten().is_none() {
                return Err("non-partial delivery requires verificationId (V5)".into());
            }
        }
        Category::CancelResolution => {
            // The 19-field object is shared with `turn-lifecycle.schema.json`
            // (`cancelPayload`); the schema is the structural authority. What this arm
            // enforces is the set of write-time invariants that must never reach disk
            // even if a caller assembles the object by hand: the structural constants,
            // the aggregate honesty (C10), the per-resolution pins (C11), the fact list
            // order (C7), and the rule that a synthetic result is an audit record rather
            // than a resolved operation (C5).
            let cancel = payload;
            for key in [
                "cancelReason",
                "requestedBy",
                "requestedAt",
                "ackAt",
                "summaryKind",
                "modelCallsAfterCancel",
                "finalizationAttemptsAfterCancel",
                "toolResolutions",
                "partialResultsDigest",
                "partialResultsRef",
                "logicalResultSettled",
                "executionQuiescent",
                "sideEffectUnknown",
                "gracefulWindowMs",
                "forcedTermination",
                "cascadedChildTurns",
                "reconcileOwner",
                "partialFacts",
                "quiescenceAttested",
            ] {
                if cancel.get(key).is_none() {
                    return Err(format!("cancel_resolution.{key} is required"));
                }
            }
            if cancel["summaryKind"] != "deterministic_no_model" {
                return Err(
                    "cancel_resolution.summaryKind must be deterministic_no_model (C1)".into(),
                );
            }
            if cancel["modelCallsAfterCancel"] != 0
                || cancel["finalizationAttemptsAfterCancel"] != 0
            {
                return Err("a cancel branch calls no model and runs no finalization (C1)".into());
            }
            if cancel["logicalResultSettled"] != true {
                return Err("cancel_resolution.logicalResultSettled is structurally true".into());
            }
            let digest = cancel["partialResultsDigest"].as_str().ok_or_else(|| {
                "cancel_resolution.partialResultsDigest must be a digest".to_string()
            })?;
            if !is_digest(digest) {
                return Err("cancel_resolution.partialResultsDigest is not a sha256 digest".into());
            }
            let attested = cancel["quiescenceAttested"].as_bool().unwrap_or(false);
            let quiescent = cancel["executionQuiescent"].as_bool().unwrap_or(false);
            if quiescent && !attested {
                return Err("an unattested cancel cannot claim quiescence (C10/C11)".into());
            }
            let reason = cancel["cancelReason"].as_str().unwrap_or_default();
            let requested_by = cancel["requestedBy"].as_str().unwrap_or_default();
            let expected_by = match reason {
                "user_stop" => "user",
                "parent_cancel" => "parent_turn",
                "owner_destroy" => "owner_process",
                "system_timeout" => "watchdog",
                other => {
                    return Err(format!(
                        "cancel reason {other:?} is not one of the four (C1)"
                    ));
                }
            };
            if requested_by != expected_by {
                return Err(format!(
                    "cancel reason {reason:?} must be requested by {expected_by:?} (C6)"
                ));
            }
            let Some(facts) = cancel["partialFacts"].as_array() else {
                return Err("cancel_resolution.partialFacts must be a list".into());
            };
            let mut previous: Option<&str> = None;
            for fact in facts {
                let Some(text) = fact.as_str() else {
                    return Err("cancel_resolution.partialFacts entries are strings".into());
                };
                if let Some(last) = previous {
                    if last.as_bytes() >= text.as_bytes() {
                        return Err(
                            "partialFacts must be strict byte order, deduplicated (C7)".into()
                        );
                    }
                }
                previous = Some(text);
            }
            let Some(resolutions) = cancel["toolResolutions"].as_array() else {
                return Err("cancel_resolution.toolResolutions must be a list".into());
            };
            let mut previous_id: Option<&str> = None;
            let mut any_unknown = false;
            let mut all_quiescent = true;
            for resolution in resolutions {
                let operation = resolution["operationId"]
                    .as_str()
                    .ok_or_else(|| "toolResolution.operationId is required".to_string())?;
                if let Some(last) = previous_id {
                    if last.as_bytes() >= operation.as_bytes() {
                        return Err(
                            "toolResolutions must be ordered by operationId, one each (C5)".into(),
                        );
                    }
                }
                previous_id = Some(operation);
                if resolution["syntheticResult"] == true {
                    return Err(
                        "a synthetic result has no operation identity and is audit-only (C5)"
                            .into(),
                    );
                }
                let resolution_quiescent =
                    resolution["executionQuiescent"].as_bool().unwrap_or(false);
                all_quiescent &= resolution_quiescent;
                if resolution["leaseReleased"] == true && !resolution_quiescent {
                    return Err("a released lease requires an attested stop (C3)".into());
                }
                if resolution["sideEffectUnknown"] == true {
                    any_unknown = true;
                }
                if resolution["outcome"] == "outcome_unknown"
                    && resolution["reconcileRequired"] != true
                {
                    return Err("an unknown outcome owes a reconcile (C4)".into());
                }
                if resolution["toolState"] == "started_uncooperative"
                    && resolution["outcome"] == "outcome_unknown"
                    && resolution_quiescent
                {
                    return Err(
                        "an uncooperative unknown result cannot be attested stopped (C11)".into(),
                    );
                }
                if resolution["toolState"] == "completed_uncommitted" && !resolution_quiescent {
                    return Err("a tool that reported completion has stopped (C11)".into());
                }
            }
            if attested && quiescent != all_quiescent {
                return Err("aggregate quiescence must equal all(resolutions) (C10)".into());
            }
            if cancel["sideEffectUnknown"].as_bool().unwrap_or(false) != any_unknown {
                return Err("sideEffectUnknown must equal any(resolution) (C10)".into());
            }
            // An empty list is not rejected here: whether `all(empty)` is honest depends on
            // whether the turn dispatched anything, and that fact lives in the event log,
            // not in this object. The loop only claims quiescence for an empty list when
            // it never started an execution (see `OperationLedger::quiescent`), and rule
            // C10's log-level checker (`N-EMPTY-QUIESCENT-LIE`) is what catches a record
            // that skipped that guard.
        }
        Category::TurnTerminal => {
            let terminal: TurnTerminalPayload = from_payload(payload)?;
            if terminal.reason_codes.is_empty() {
                return Err("turn_terminal.reasonCodes must not be empty (L1)".into());
            }
            let mut seen = std::collections::BTreeSet::new();
            for reason in &terminal.reason_codes {
                if !seen.insert(reason.code.clone()) {
                    return Err(format!("duplicate reason code {:?}", reason.code));
                }
                if !is_reason_code(&reason.code) {
                    return Err(format!("reason code {:?} is not registered", reason.code));
                }
            }
            // Registering a code for the fifth state must not make it available to the
            // other four: before this batch `delivered_without_criteria` was rejected on
            // every state as "not registered", and that has to stay true. Without this
            // guard, a `failed` record could carry it — the failed arm below checks only
            // that each code has a detail, and the schema's per-state registry is not what
            // this gate is.
            if terminal.terminal_state != TerminalState::DeliveredUnverified
                && seen.contains("delivered_without_criteria")
            {
                return Err(
                    "delivered_without_criteria belongs only to delivered_unverified (L3)".into(),
                );
            }
            match terminal.terminal_state {
                TerminalState::Completed => {
                    if terminal.verification_id.clone().flatten().is_none() {
                        return Err("completed requires verificationId (L2/V5)".into());
                    }
                    if !seen
                        .iter()
                        .all(|code| REASON_CODES_COMPLETED.contains(&code.as_str()))
                    {
                        return Err("completed only allows completed_verified (L3)".into());
                    }
                }
                // The fifth state (W30-N07): delivered, never independently verified. The
                // schema says what such a record may look like; this says what it must be,
                // so a caller assembling the payload by hand cannot smuggle a verification
                // claim into it, borrow another state's reason code, or dress up a turn
                // that was cancelled, budget-stopped or left with an unresolved effect.
                TerminalState::DeliveredUnverified => {
                    // `verification_id` is an `Option<Option<String>>`, and serde reads both
                    // an absent key and a literal `null` as the *outer* `None` — so the
                    // struct cannot tell "explicitly null" from "forgot to say". The ruling
                    // needs that distinction, so it is read off the payload itself.
                    match payload.get("verificationId") {
                        Some(Value::Null) => {}
                        Some(_) => {
                            return Err("delivered_unverified forbids a verificationId value: \
                                        nothing independently verified this turn (W30-N07)"
                                .into());
                        }
                        None => {
                            return Err("delivered_unverified requires an explicit null \
                                        verificationId (W30-N07)"
                                .into());
                        }
                    }
                    let quiescence = terminal.quiescence.as_ref().ok_or_else(|| {
                        "delivered_unverified requires a quiescence block (W30-N07)".to_string()
                    })?;
                    if quiescence.cancel_requested {
                        return Err(
                            "delivered_unverified requires quiescence.cancelRequested=false: a \
                             cancelled turn keeps its own terminal (W30-N07)"
                                .into(),
                        );
                    }
                    if !quiescence.logical_result_settled {
                        return Err("delivered_unverified requires \
                                    quiescence.logicalResultSettled=true (W30-N07)"
                            .into());
                    }
                    if !quiescence.execution_quiescent {
                        return Err(
                            "delivered_unverified requires quiescence.executionQuiescent=true: an \
                             unsettled execution keeps its own terminal (W30-N07)"
                                .into(),
                        );
                    }
                    if quiescence.side_effect_unknown {
                        return Err("delivered_unverified requires \
                                    quiescence.sideEffectUnknown=false (W30-N07)"
                            .into());
                    }
                    if terminal.budget_snapshot_ref.is_some() {
                        return Err(
                            "delivered_unverified must not carry a budgetSnapshotRef: a budget \
                             wrap-up keeps budget_exhausted (W30-N07)"
                                .into(),
                        );
                    }
                    if !seen
                        .iter()
                        .all(|code| REASON_CODES_DELIVERED_UNVERIFIED.contains(&code.as_str()))
                    {
                        return Err(
                            "delivered_unverified only allows delivered_without_criteria (L3)"
                                .into(),
                        );
                    }
                    for reason in &terminal.reason_codes {
                        if reason.detail.as_deref().unwrap_or("").is_empty() {
                            return Err(
                                "delivered_unverified requires a detail on every reason code (L3)"
                                    .into(),
                            );
                        }
                    }
                    match terminal.finalization_attempts {
                        Some(attempts) if attempts <= MAX_FINALIZATION_ATTEMPTS => {}
                        Some(_) => {
                            return Err("finalizationAttempts must be <= 3 (F1)".into());
                        }
                        None => {
                            return Err("delivered_unverified requires \
                                        finalizationAttempts, 0 to 3 (L2)"
                                .into());
                        }
                    }
                }
                TerminalState::Cancelled => {
                    if terminal.finalization_attempts != Some(0) {
                        return Err("cancelled requires finalizationAttempts=0 (V6)".into());
                    }
                    let quiescence = terminal
                        .quiescence
                        .as_ref()
                        .ok_or_else(|| "cancelled requires a quiescence block".to_string())?;
                    if !quiescence.cancel_requested {
                        return Err("cancelled requires quiescence.cancelRequested".into());
                    }
                }
                TerminalState::Failed | TerminalState::BudgetExhausted => {
                    for reason in &terminal.reason_codes {
                        if reason.detail.as_deref().unwrap_or("").is_empty() {
                            return Err(format!(
                                "{} requires a detail on every reason code (L3)",
                                reason.code
                            ));
                        }
                    }
                    if terminal.finalization_attempts.unwrap_or(0) > MAX_FINALIZATION_ATTEMPTS {
                        return Err("finalizationAttempts must be <= 3 (F1)".into());
                    }
                }
            }
            if let Some(attempts) = terminal.finalization_attempts {
                if attempts > MAX_FINALIZATION_ATTEMPTS {
                    return Err("finalizationAttempts must be <= 3 (F1)".into());
                }
            }
        }
        Category::ContextCompaction => {
            let compaction: ContextCompactionPayload = from_payload(payload)?;
            if compaction.splits_tool_pair {
                return Err(
                    "a compaction cut never separates a tool_call from its tool_result (C1)".into(),
                );
            }
            if compaction.event_range.from_sequence < 1
                || compaction.event_range.to_sequence < compaction.event_range.from_sequence
            {
                return Err(format!(
                    "eventRange must be an ascending range of durable sequences, got {}..={}",
                    compaction.event_range.from_sequence, compaction.event_range.to_sequence
                ));
            }
            if compaction.lossless_pointer.event_range_start != compaction.event_range.from_sequence
                || compaction.lossless_pointer.event_range_end != compaction.event_range.to_sequence
            {
                // The pointer says where the folded records still are; a pointer at a
                // different range would send the reader to records the summary never
                // covered.
                return Err(
                    "losslessPointer must name the range this compaction folded (C2)".into(),
                );
            }
            if compaction.cache_epoch.is_empty() || compaction.cache_epoch.len() > 128 {
                return Err("cacheEpoch must be 1..=128 characters (C3)".into());
            }
            if !is_digest(&compaction.summary_ref.digest) {
                return Err("summaryRef needs a sha256 digest (C3)".into());
            }
            if compaction.summary_ref.durability != "fsynced" || !compaction.summary_ref.reachable {
                return Err(
                    "summaryRef must be an fsynced, reachable blob: a summary committed before \
                     its bytes landed is a hole in the history (C4)"
                        .into(),
                );
            }
        }
        Category::Branch => {
            // The lane carries two shapes, and only one of them is a fork. The fork
            // declaration is `contracts/events.schema.json#payloadBranchFork`, which names
            // the branch it creates (`branchId`) and has no field room for anything else.
            // The lane's own audit records — background output and its chunks, background
            // retention, approval routing — are `#payloadBranchLane`: a `kind` discriminator
            // and that kind's fields, held to the closed table [`BRANCH_LANE_KINDS`] states.
            // The reader has always told them apart this way
            // (`pet_store::branch::fork_payload` skips a record it cannot read as a fork), so
            // demanding the fork's shape from every branch record rejected records that never
            // had it: `background_log_chunk` as `missing field branchId`,
            // `background_retention` as its `actor` object meeting `ForkActor`, and
            // `approval_route_result` as a null `reason` meeting `BranchReason` — the last
            // being the null that failed every approval turn at write time.
            //
            // The two shapes stay disjoint: a record that claims a `kind` may not also claim
            // a fork's `branchId`, so no declaration slips past the fork rules by wearing a
            // kind. Everything the fork rules said before still applies to every record that
            // does not name a kind.
            //
            // A `kind` is not a free-form label. Any non-empty string used to be accepted,
            // which made every misspelled or invented kind, every missing field and every
            // stray field a branch record the contract could not describe; the schema states
            // one closed shape per kind, and so does this gate.
            if payload.get("kind").is_some() {
                if payload.get("branchId").is_some() {
                    return Err(
                        "a branch record is either a fork declaration (branchId) or a lane \
                         record that names its `kind`, never both"
                            .into(),
                    );
                }
                let kind = payload["kind"].as_str().unwrap_or_default();
                if kind.trim().is_empty() {
                    return Err("branch.kind must be a non-empty string".into());
                }
                validate_branch_lane(kind, payload)?;
            } else {
                // A branch record is the whole of undo: it must say where the cut is, whose
                // message the cut is in front of, and that it is a different branch. The
                // three rules below are each a way a fork stops meaning what it says:
                let fork: BranchForkPayload = from_payload(payload)?;
                if fork.branch_id == fork.parent_branch_id {
                    return Err("a branch that is its own parent is not a fork (U4)".into());
                }
                if fork.anchor_sequence < 1 {
                    return Err("branch.anchorSequence must be >= 1".into());
                }
                if let Some(anchor_branch) = &fork.anchor_branch_id {
                    if anchor_branch.trim().is_empty() {
                        return Err("branch.anchorBranchId must not be empty".into());
                    }
                    if anchor_branch == &fork.parent_branch_id {
                        return Err(
                            "branch.anchorBranchId must name an ancestor, not the parent".into(),
                        );
                    }
                    let Some(anchor_position) = fork.anchor_lineage_position else {
                        return Err(
                            "branch.anchorLineagePosition is required for an inherited anchor"
                                .into(),
                        );
                    };
                    let Some(lineage_cut) = fork.lineage_cut else {
                        return Err("branch.lineageCut is required for an inherited anchor".into());
                    };
                    if lineage_cut.checked_add(1) != Some(anchor_position) {
                        return Err(format!(
                            "branch.anchorLineagePosition ({anchor_position}) must be exactly one after lineageCut ({lineage_cut})"
                        ));
                    }
                    if fork.forked_at_sequence != 0 {
                        return Err("an inherited anchor must leave zero parent-local records after the lineage cut".into());
                    }
                } else if fork.anchor_lineage_position.is_some() || fork.lineage_cut.is_some() {
                    return Err(
                        "branch.anchorLineagePosition and branch.lineageCut require branch.anchorBranchId"
                            .into(),
                    );
                } else if Some(fork.anchor_sequence) != fork.forked_at_sequence.checked_add(1) {
                    // One event too early keeps the taken-back turn inside the new branch;
                    // one too late silently drops an extra record from it.
                    return Err(format!(
                        "branch.anchorSequence ({}) must be exactly one after forkedAtSequence \
                         ({}) (U4): the cut is in front of the anchor, not beside it",
                        fork.anchor_sequence, fork.forked_at_sequence
                    ));
                }
                // `anchorSequence` of 1 with a cut of 0 is the one newer shape: taking back
                // the first message a *forked* branch sent. Whether the parent branch really
                // has an inherited prefix in front of it is a fact about the log, so the
                // store decides; this gate only states the arithmetic it can see.
                for (name, value) in [
                    ("fromTurnId", &fork.from_turn_id),
                    ("anchorEventId", &fork.anchor_event_id),
                ] {
                    if value.trim().is_empty() {
                        return Err(format!("branch.{name} must not be empty (U4)"));
                    }
                }
            }
        }
        Category::QuestionPending => {
            // What a client draws a card from. The write-time invariants are the ones a
            // card cannot survive without: an identity for the call, a revision an answer
            // can be checked against, and a deadline, because a question with no deadline is
            // a turn that can wait forever.
            for key in [
                "questionId",
                "questionRevision",
                "operationId",
                "requestId",
                "question",
                "defaultAnswer",
                "askedAt",
                "expiresAt",
            ] {
                if payload.get(key).is_none() {
                    return Err(format!("question_pending.{key} is required"));
                }
            }
            if payload["questionRevision"].as_u64().unwrap_or(0) == 0 {
                return Err("question_pending.questionRevision must be >= 1".into());
            }
            if payload["question"]
                .as_str()
                .unwrap_or_default()
                .trim()
                .is_empty()
            {
                return Err("question_pending.question must not be empty".into());
            }
            if payload["defaultAnswer"]
                .as_str()
                .unwrap_or_default()
                .trim()
                .is_empty()
            {
                // The default is what an unattended turn continues with; a question without
                // one is a question that can only end the turn.
                return Err("question_pending.defaultAnswer must not be empty".into());
            }
        }
        Category::PlanRevision => {
            for key in [
                "planId",
                "revision",
                "baseRevision",
                "snapshotDigest",
                "changed",
                "removedIds",
                "replacedIds",
            ] {
                if payload.get(key).is_none() {
                    return Err(format!("plan_revision must carry {key}"));
                }
            }
        }
        Category::SteeringReceipt => {
            for key in ["submissionId", "acceptedAt", "status"] {
                if payload.get(key).is_none() {
                    return Err(format!("steering_receipt must carry {key}"));
                }
            }
        }
        Category::LiveContextBlock => {
            // A block without a key cannot replace anything, and a replacement without a
            // revision cannot say which version it is: both make "newest wins" unknowable.
            let key = payload
                .get("key")
                .and_then(serde_json::Value::as_str)
                .unwrap_or_default();
            if key.trim().is_empty() {
                return Err("live_context_block.key must be a non-empty string".into());
            }
            if payload
                .get("revision")
                .and_then(serde_json::Value::as_u64)
                .unwrap_or(0)
                == 0
            {
                return Err("live_context_block.revision must be >= 1".into());
            }
            if payload.get("value").is_none() {
                return Err("live_context_block must carry value".into());
            }
            let retired = payload
                .get("retired")
                .and_then(serde_json::Value::as_bool)
                .unwrap_or(false);
            if !retired
                && payload
                    .get("value")
                    .and_then(serde_json::Value::as_str)
                    .unwrap_or_default()
                    .trim()
                    .is_empty()
            {
                return Err("live_context_block.value must not be empty unless retired".into());
            }
        }
        Category::ContextFoldDeclined => {
            // The reason is the whole point of the record: a decline without one is the
            // silence it was written to replace.
            let reason = payload
                .get("reason")
                .and_then(serde_json::Value::as_str)
                .unwrap_or_default();
            if !matches!(
                reason,
                "no_events" | "no_boundary" | "would_split_pair" | "cut_would_not_advance"
            ) {
                return Err(format!(
                    "context_fold_declined.reason {reason:?} is not one of no_events/\
                     no_boundary/would_split_pair/cut_would_not_advance"
                ));
            }
            let need = payload
                .get("need")
                .and_then(serde_json::Value::as_str)
                .unwrap_or_default();
            if !matches!(need, "manual" | "budget" | "overflow" | "branch") {
                return Err(format!(
                    "context_fold_declined.need {need:?} is not one of manual/budget/overflow/branch"
                ));
            }
            for key in [
                "fromSequence",
                "floorSequence",
                "estimatedTokens",
                "windowTokens",
                "reservedOutputTokens",
            ] {
                if payload
                    .get(key)
                    .and_then(serde_json::Value::as_u64)
                    .is_none()
                {
                    return Err(format!(
                        "context_fold_declined.{key} must be a non-negative integer"
                    ));
                }
            }
            if payload
                .get("overBudget")
                .and_then(serde_json::Value::as_bool)
                .is_none()
            {
                return Err("context_fold_declined.overBudget must be a boolean".into());
            }
        }
        Category::ContextProjection => {
            let projection: ContextProjectionPayload = from_payload(payload)?;
            if projection.epoch_id.is_empty() || projection.epoch_id.len() > 128 {
                return Err("epochId must be 1..=128 characters (E2)".into());
            }
            let projection_id = projection
                .projection
                .get("projectionId")
                .and_then(serde_json::Value::as_str)
                .unwrap_or_default();
            if projection_id.is_empty() {
                return Err("projection.projectionId is required".into());
            }
            // "Nothing to compare against" is a fact, and it must not come dressed as a verdict:
            // a record with no baseline that also claims an assertion would say a comparison
            // happened that could not have happened.
            if projection.baseline_source == BaselineSource::None && projection.assertion.is_some()
            {
                return Err(
                    "a context_projection with baselineSource=none cannot carry a prefix \
                     assertion: nothing was compared"
                        .into(),
                );
            }
        }
        Category::QuestionAnswered => {
            for key in [
                "questionId",
                "questionRevision",
                "operationId",
                "status",
                "answeredAt",
                "answeredBy",
            ] {
                if payload.get(key).is_none() {
                    return Err(format!("question_answered.{key} is required"));
                }
            }
            let status = payload["status"].as_str().unwrap_or_default();
            let answered = matches!(status, "answered" | "reused");
            if !matches!(
                status,
                "answered" | "reused" | "unavailable" | "expired" | "cancelled"
            ) {
                return Err(format!(
                    "question_answered.status {status:?} is not one of answered/reused/\
                     unavailable/expired/cancelled"
                ));
            }
            // Words exactly when a person answered, and a person's attribution exactly then:
            // "nobody answered" must not be able to carry a sentence somebody typed, and an
            // answer must not be attributed to the clock.
            if answered && payload.get("answer").is_none() {
                return Err(format!(
                    "question_answered.status={status} requires the person's answer"
                ));
            }
            if !answered && payload.get("answer").is_some() {
                return Err(format!(
                    "question_answered.status={status} cannot carry an answer: nobody gave one"
                ));
            }
            let by = payload["answeredBy"].as_str().unwrap_or_default();
            let expected_by = if answered { "user" } else { "policy" };
            let timeout_allowed = !answered && matches!(by, "system_timeout" | "user" | "policy");
            if by != expected_by && !timeout_allowed {
                return Err(format!(
                    "question_answered.status={status} must be answeredBy={expected_by}; got {by}"
                ));
            }
        }
        Category::SideQuestionStarted => {
            validate_side_question_payload(payload, "started")?;
        }
        Category::SideQuestionCompleted => {
            validate_side_question_payload(payload, "completed")?;
        }
        Category::SideQuestionFailed => {
            validate_side_question_payload(payload, "failed")?;
        }
        Category::SideQuestionCancelled => {
            validate_side_question_payload(payload, "cancelled")?;
        }
    }
    Ok(())
}

fn validate_side_question_payload(payload: &Value, expected_status: &str) -> Result<(), String> {
    let side_question_id = payload
        .get("sideQuestionId")
        .and_then(Value::as_str)
        .unwrap_or_default();
    if !is_namespaced_id(side_question_id) {
        return Err(format!(
            "side_question.sideQuestionId is not namespaced: {side_question_id:?}"
        ));
    }
    if payload
        .get("questionPreview")
        .and_then(Value::as_str)
        .is_none()
    {
        return Err("side_question.questionPreview is required".into());
    }
    let status = payload
        .get("status")
        .and_then(Value::as_str)
        .unwrap_or_default();
    if status != expected_status {
        return Err(format!(
            "side_question.status {status:?} does not match the event category ({expected_status})"
        ));
    }
    let cache = payload
        .get("cache")
        .ok_or_else(|| "side_question.cache is required".to_string())?;
    if cache.get("usedSnapshot").and_then(Value::as_bool).is_none() {
        return Err("side_question.cache.usedSnapshot must be a boolean".into());
    }
    if let Some(source) = cache.get("sourceTurnId") {
        if !source.is_null() {
            let value = source.as_str().unwrap_or_default();
            if !is_namespaced_id(value) {
                return Err(format!(
                    "side_question.cache.sourceTurnId is not namespaced: {value:?}"
                ));
            }
        }
    }
    for key in ["cacheReadTokens", "cacheWriteTokens"] {
        if let Some(value) = cache.get(key) {
            if !value.is_null() && value.as_u64().is_none() {
                return Err(format!(
                    "side_question.cache.{key} must be a non-negative integer or null"
                ));
            }
        }
    }
    if payload.get("durationMs").and_then(Value::as_u64).is_none() {
        return Err("side_question.durationMs must be a non-negative integer".into());
    }
    for key in ["answerPreview", "error"] {
        if let Some(value) = payload.get(key) {
            if !value.is_null() && value.as_str().is_none() {
                return Err(format!("side_question.{key} must be a string or null"));
            }
        }
    }
    Ok(())
}

fn from_payload<T: serde::de::DeserializeOwned>(payload: &Value) -> Result<T, String> {
    serde_json::from_value(payload.clone()).map_err(|error| format!("payload shape: {error}"))
}

/// The terminal reason code of a turn whose provider stream went silent past the
/// loop's allowance (`crates/pet-loop/src/idle.rs`).
///
/// Its own code rather than a flavour of `provider_error`, because the two name
/// different facts: a provider error is the endpoint pronouncing on the request,
/// while an idle timeout is the endpoint *never* pronouncing — and the remedy
/// (re-ask, wait, or change endpoint) depends on knowing which one happened.
/// Registered in `contracts/turn-lifecycle.md` §2.2 like every other code; the
/// constant exists so the producer and any reader spell it the same way.
pub const REASON_STREAM_IDLE_TIMEOUT: &str = "stream_idle_timeout";
pub const REASON_PARENT_BUDGET_EXHAUSTED: &str = "budget_parent_exhausted";

/// Registry from `turn-lifecycle.md` §2.2. Codes outside this list are rejected
/// at write time, which is what keeps a "failed" turn from carrying a success code.
pub const REASON_CODES_COMPLETED: &[&str] = &["completed_verified"];

/// The fifth terminal state's registry (W30-N07).
///
/// One code, and it deliberately overlaps no other state's set: `completed_verified` is a
/// success claim and `verification_inconclusive` is a failure code for a turn that *did*
/// declare a criterion, so neither may appear on a delivered-but-unverified record.
pub const REASON_CODES_DELIVERED_UNVERIFIED: &[&str] = &["delivered_without_criteria"];

pub const REASON_CODES_FAILED: &[&str] = &[
    "length_limit_exhausted",
    "reasoning_only_no_text",
    "empty_response",
    "finalization_timeout",
    "provider_error",
    REASON_PARENT_BUDGET_EXHAUSTED,
    REASON_STREAM_IDLE_TIMEOUT,
    "verification_failed",
    "verification_inconclusive",
    "tool_policy_denied",
    "context_overflow_unrecoverable",
    "side_effect_unknown_unresolved",
    "interrupted_by_restart",
    "storage_busy",
    "internal_error",
];

pub const REASON_CODES_CANCELLED: &[&str] = &[
    "user_cancelled",
    "parent_cancelled",
    "owner_destroyed",
    "system_timeout",
    "side_effect_unknown_unresolved",
    "quiescence_pending",
];

pub const REASON_CODES_BUDGET: &[&str] = &[
    "budget_tokens",
    "budget_wall_clock",
    "budget_cost",
    "budget_user_limit",
    "budget_repeat_fingerprint",
    "budget_consecutive_failures",
    "budget_no_effective_progress",
    "budget_tool_resources",
];

pub fn is_reason_code(code: &str) -> bool {
    REASON_CODES_COMPLETED.contains(&code)
        || REASON_CODES_DELIVERED_UNVERIFIED.contains(&code)
        || REASON_CODES_FAILED.contains(&code)
        || REASON_CODES_CANCELLED.contains(&code)
        || REASON_CODES_BUDGET.contains(&code)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::time::now_rfc3339_millis;
    use serde_json::json;

    /// The transport words are one table, and the parser reads that table.
    ///
    /// `sourceKind` travels from a client's submission into a durable `user_intent` row, so
    /// the spelling has to survive a round trip through the wire form the contract fixes.
    /// Three ways this used to go wrong, all of them pinned here: a variant missing from the
    /// list (a name no client can find out about), a spelling that disagrees with
    /// `serde`'s own (`ui` vs `Ui`), and a request for a name this build does not know being
    /// answered with the closest one instead of `None`.
    #[test]
    fn every_transport_round_trips_through_its_wire_name_and_only_known_names_parse() {
        for kind in SourceKind::ALL {
            let wire = serde_json::to_value(kind).expect("serializes");
            let name = wire.as_str().expect("a transport is a string on the wire");
            assert_eq!(
                name,
                kind.as_str(),
                "serde and `as_str` have to spell the same word"
            );
            assert_eq!(
                SourceKind::parse(name),
                Some(kind),
                "{name} has to parse back to the variant that spells it"
            );
        }
        assert_eq!(
            SourceKind::ALL.len(),
            7,
            "the contract's enum has seven values"
        );
        // Not "the closest one", not the default: an unknown transport is unknown.
        assert_eq!(SourceKind::parse("telegram"), None);
        assert_eq!(SourceKind::parse("UI"), None, "the wire form is lowercase");
        assert_eq!(SourceKind::parse(""), None);
    }

    fn identity() -> Identity {
        Identity::new(
            "profile:p",
            "instance:i",
            1,
            "backend:local",
            "session:s",
            "branch:b",
        )
    }

    fn envelope(category: Category, payload: Value) -> EventEnvelope {
        let now = now_rfc3339_millis();
        EventEnvelope {
            event_id: "event:e1".to_string(),
            schema_version: EVENTS_SCHEMA_VERSION.to_string(),
            category,
            identity: identity().with_turn("turn:t1"),
            sequence: 1,
            watermark: Watermark::durable(&now, "tx-1", FsyncScope::ProcessKill),
            recorded_at: now,
            payload,
        }
    }

    fn terminal(payload: TurnTerminalPayload) -> Value {
        serde_json::to_value(payload).unwrap()
    }

    #[test]
    fn durable_stage_may_not_carry_a_publish_time() {
        let mut event = envelope(
            Category::UserIntent,
            serde_json::to_value(UserIntentPayload {
                submission_id: "submission:s1".into(),
                acceptance_receipt_ref: "receipt:r1".into(),
                intent_kind: IntentKind::UserMessage,
                source_kind: SourceKind::Cli,
                payload_digest: "sha256:".to_string() + &"a".repeat(64),
                canonicalization_version: "g1-cjson-v1".into(),
                attachments: None,
                content_ref: None,
                user_text_ref: None,
                user_text_version: None,
                workspace_id: None,
                persona_id: None,
            })
            .unwrap(),
        );
        event.watermark.published_at = Some(now_rfc3339_millis());
        assert!(validate_event(&event)
            .unwrap_err()
            .contains("publishedAt=null"));
    }

    #[test]
    fn cancelled_terminal_must_not_record_a_finalization_attempt() {
        let payload = TurnTerminalPayload {
            turn_id: "turn:t1".into(),
            terminal_state: TerminalState::Cancelled,
            reason_codes: vec![ReasonCode::new("user_cancelled", Some("stopped by user"))],
            verification_id: None,
            quiescence: Some(Quiescence {
                cancel_requested: true,
                logical_result_settled: true,
                execution_quiescent: true,
                side_effect_unknown: false,
            }),
            partial_results_ref: None,
            budget_snapshot_ref: None,
            usage: None,
            pending_items: vec![],
            finalization_attempts: Some(1),
        };
        let event = envelope(Category::TurnTerminal, terminal(payload));
        assert!(validate_event(&event)
            .unwrap_err()
            .contains("finalizationAttempts=0"));
    }

    #[test]
    fn completed_terminal_without_verification_is_rejected() {
        let payload = TurnTerminalPayload {
            turn_id: "turn:t1".into(),
            terminal_state: TerminalState::Completed,
            reason_codes: vec![ReasonCode::new("completed_verified", None)],
            verification_id: None,
            quiescence: None,
            partial_results_ref: None,
            budget_snapshot_ref: None,
            usage: None,
            pending_items: vec![],
            finalization_attempts: Some(0),
        };
        let event = envelope(Category::TurnTerminal, terminal(payload));
        assert!(validate_event(&event)
            .unwrap_err()
            .contains("requires verificationId"));
    }

    #[test]
    fn failed_terminal_needs_a_detail_on_every_code() {
        let payload = TurnTerminalPayload {
            turn_id: "turn:t1".into(),
            terminal_state: TerminalState::Failed,
            reason_codes: vec![ReasonCode::new("provider_error", None)],
            verification_id: None,
            quiescence: None,
            partial_results_ref: None,
            budget_snapshot_ref: None,
            usage: None,
            pending_items: vec![],
            finalization_attempts: Some(0),
        };
        let event = envelope(Category::TurnTerminal, terminal(payload));
        assert!(validate_event(&event).unwrap_err().contains("detail"));
    }

    #[test]
    fn unregistered_reason_codes_are_rejected() {
        let payload = TurnTerminalPayload {
            turn_id: "turn:t1".into(),
            terminal_state: TerminalState::Failed,
            reason_codes: vec![ReasonCode::new("round_limit_hit", Some("10 rounds"))],
            verification_id: None,
            quiescence: None,
            partial_results_ref: None,
            budget_snapshot_ref: None,
            usage: None,
            pending_items: vec![],
            finalization_attempts: Some(0),
        };
        let event = envelope(Category::TurnTerminal, terminal(payload));
        assert!(validate_event(&event)
            .unwrap_err()
            .contains("not registered"));
    }

    #[test]
    fn unknown_outcome_cannot_be_paired() {
        let event = envelope(
            Category::ToolResult,
            serde_json::to_value(ToolResultPayload {
                operation_id: "operation:o1".into(),
                outcome: Outcome::OutcomeUnknown,
                pair_state: PairState::Paired,
                tool_name: None,
                target: None,
                output_ref: None,
                output_digest: None,
                summary: None,
                exit_code: None,
                error_class: None,
                truncated: None,
                execution_quiescent: None,
                late_notice: None,
                media: None,
                artifacts: None,
                plan_revision: None,
            })
            .unwrap(),
        );
        assert!(validate_event(&event).unwrap_err().contains("audit_only"));
    }

    #[test]
    fn reconciliation_requires_its_block() {
        let event = envelope(
            Category::OperationTransition,
            serde_json::to_value(OperationTransitionPayload {
                operation_id: "operation:o1".into(),
                from_state: OperationState::Unknown,
                to_state: OperationState::Reconciled,
                intent_digest: None,
                authorization_digest: None,
                authorization_ref: None,
                reconcile: None,
            })
            .unwrap(),
        );
        assert!(validate_event(&event).unwrap_err().contains("reconcile"));
    }

    /// D4.5-A1: a `manual_required` unknown may only be closed by a human.
    ///
    /// Recovery used to write `unknown → reconciled` itself with
    /// `method=manual_required`, which sealed the operation and left no legal
    /// second landing point for the person who actually checked the external
    /// state (`event.rs` forbids a same-state transition). The rule is structural:
    /// the manual method is only legal together with `attestation=user_attested`
    /// and a named human owner, so neither recovery nor any other machine path can
    /// close it while claiming it was verified.
    fn manual_reconcile(reconcile: Value) -> EventEnvelope {
        envelope(
            Category::OperationTransition,
            json!({
                "operationId": "operation:o1",
                "fromState": "unknown",
                "toState": "reconciled",
                "reconcile": reconcile,
            }),
        )
    }

    #[test]
    fn a_manual_required_reconcile_needs_a_user_attestation() {
        let error = validate_event(&manual_reconcile(json!({
            "method": "manual_required",
            "resolvedState": "unknown",
        })))
        .expect_err("a machine may not close a manual_required unknown");
        assert!(error.contains("attestation"), "{error}");
    }

    #[test]
    fn an_attestation_belongs_only_to_the_manual_method() {
        let error = validate_event(&manual_reconcile(json!({
            "method": "file_version_check",
            "resolvedState": "committed",
            "reconcileOwner": "user",
            "attestation": "user_attested",
        })))
        .expect_err("a file check is evidence, not a person's word");
        assert!(error.contains("attestation"), "{error}");
    }

    #[test]
    fn a_manual_attestation_must_name_the_person_and_their_evidence() {
        let no_owner = validate_event(&manual_reconcile(json!({
            "method": "manual_required",
            "resolvedState": "committed",
            "attestation": "user_attested",
            "note": "checked the output file",
        })))
        .expect_err("an attestation must name who attests");
        assert!(no_owner.contains("reconcileOwner"), "{no_owner}");

        let no_evidence = validate_event(&manual_reconcile(json!({
            "method": "manual_required",
            "resolvedState": "committed",
            "reconcileOwner": "user",
            "attestation": "user_attested",
        })))
        .expect_err("an attestation must state what was checked");
        assert!(
            no_evidence.contains("note") || no_evidence.contains("evidenceRef"),
            "{no_evidence}"
        );

        // The honest shape is accepted: the operation ends `reconciled` (never
        // `committed`), and the block says who looked and what they found.
        validate_event(&manual_reconcile(json!({
            "method": "manual_required",
            "resolvedState": "committed",
            "reconcileOwner": "user",
            "attestation": "user_attested",
            "note": "checked the output file",
        })))
        .expect("a user attestation with evidence is the legal manual reconcile");
    }

    /// D4.5-A1 machine evidence (`durability.md` U3): a machine may close an
    /// unknown outcome, but only into a state it resolved and only while naming the
    /// record it read. Before this rule a machine-shaped block carried no evidence at
    /// all, so "committed" was an assertion with nothing behind it.
    #[test]
    fn a_machine_reconcile_must_name_the_evidence_it_read() {
        let error = validate_event(&manual_reconcile(json!({
            "method": "file_version_check",
            "resolvedState": "not_executed",
            "reconcileOwner": "current_process",
        })))
        .expect_err("a machine closure that names no evidence is an assertion");
        assert!(error.contains("evidenceRef"), "{error}");

        let unresolved = validate_event(&manual_reconcile(json!({
            "method": "idempotency_key_lookup",
            "resolvedState": "unknown",
            "reconcileOwner": "current_process",
            "evidenceRef": "store:events/session:s1/branch:b1/event:x",
        })))
        .expect_err("a machine method that resolves nothing is not a reconcile");
        assert!(
            unresolved.contains("resolve") || unresolved.contains("unknown"),
            "{unresolved}"
        );

        let claims_the_user = validate_event(&manual_reconcile(json!({
            "method": "file_version_check",
            "resolvedState": "not_executed",
            "reconcileOwner": "user",
            "evidenceRef": "file:C:/work/a.txt#sha256:aa",
        })))
        .expect_err("a machine finding may not wear the user's owner");
        assert!(
            claims_the_user.contains("reconcileOwner"),
            "{claims_the_user}"
        );

        // The honest machine shape is accepted, and it carries no attestation.
        validate_event(&manual_reconcile(json!({
            "method": "file_version_check",
            "resolvedState": "not_executed",
            "reconcileOwner": "current_process",
            "evidenceRef": "file:C:/work/a.txt#sha256:aa",
            "note": "the target still holds the version the read saw",
        })))
        .expect("a named, resolved machine finding is the legal machine reconcile");
    }

    #[test]
    fn write_targets_must_state_a_version() {
        let event = envelope(
            Category::ToolCall,
            serde_json::to_value(ToolCallPayload {
                operation_id: "operation:o1".into(),
                tool_name: "fs.write".into(),
                tool_implementation_version: "1".into(),
                arguments_digest: "sha256:".to_string() + &"b".repeat(64),
                arguments_ref: None,
                effect_class: EffectClass::Write,
                declared_read_only: Some(false),
                declared_concurrent_safe: Some(false),
                timeout_ms: Some(1_000),
                max_output_bytes: Some(1_024),
                effective_cwd: None,
                target: ToolTarget {
                    target_kind: TargetKind::File,
                    normalized_target: Some("C:/work/a.txt".into()),
                    version_state: None,
                    target_version: None,
                },
            })
            .unwrap(),
        );
        assert!(validate_event(&event).unwrap_err().contains("versionState"));
    }

    /// The directory an `exec.run` call resolved is part of the call's record, under its own
    /// camelCase name, and a record written before the field existed still reads.
    #[test]
    fn a_tool_call_may_record_the_directory_it_ran_in() {
        let mut payload = json!({
            "operationId": "operation:o1",
            "toolName": "exec.run",
            "toolImplementationVersion": "3",
            "argumentsDigest": "sha256:".to_string() + &"b".repeat(64),
            "effectClass": "execute",
            "effectiveCwd": "C:/work/sub",
            "target": {
                "targetKind": "process",
                "normalizedTarget": "C:/Windows/System32/findstr.exe",
            },
        });
        let call: ToolCallPayload = serde_json::from_value(payload.clone()).expect("payload");
        assert_eq!(call.effective_cwd.as_deref(), Some("C:/work/sub"));

        payload
            .as_object_mut()
            .expect("object")
            .remove("effectiveCwd");
        let old: ToolCallPayload = serde_json::from_value(payload).expect("older payload");
        assert_eq!(old.effective_cwd, None, "absence is not an error");
    }

    /// An approval record with the given outcome, everything else held constant.
    fn permission_decision(
        response_kind: ApprovalResponseKind,
        responded_by: RespondedBy,
    ) -> Value {
        serde_json::to_value(PermissionDecisionPayload {
            request_id: "request:r1".into(),
            decision: Decision::Ask,
            decision_reason: DecisionReason::ConfigAsk,
            rule_source: RuleSource::PolicyConfig,
            permission_revision: 1,
            hard_guard: HardGuard {
                evaluated: true,
                verdict: Decision::Ask,
                rule_ids: vec!["P22".into()],
            },
            target_binding: TargetBinding {
                normalized_target: "C:/work/a.txt".into(),
                target_version: None,
                tool_implementation_version: "1".into(),
                operation_id: None,
            },
            approval: Some(ApprovalBlock {
                approval_id: "approval:a1".into(),
                response_kind,
                responded_by,
                responded_at: now_rfc3339_millis(),
                expires_at: None,
                approval_scope: Some("fs.write".into()),
                permission_revision: 1,
            }),
        })
        .unwrap()
    }

    /// P22: `responseKind=expired` is "nobody answered in time", so its attribution is
    /// the clock or the endpoint — never the user. Writing `user` here would record a
    /// human who was never asked, which is the one reading the record cannot support.
    #[test]
    fn an_expired_approval_cannot_be_attributed_to_the_user() {
        let event = envelope(
            Category::PermissionDecision,
            permission_decision(ApprovalResponseKind::Expired, RespondedBy::User),
        );
        assert!(
            validate_event(&event)
                .unwrap_err()
                .contains("expired requires respondedBy=system_timeout|policy"),
            "P22 makes expired => system_timeout|policy a runtime invariant"
        );
    }

    /// The same rule must not reject the two attributions P22 allows, so the check
    /// above is not passing for the wrong reason.
    #[test]
    fn an_expired_approval_may_be_attributed_to_the_clock_or_the_policy() {
        for responded_by in [RespondedBy::SystemTimeout, RespondedBy::Policy] {
            let event = envelope(
                Category::PermissionDecision,
                permission_decision(ApprovalResponseKind::Expired, responded_by),
            );
            validate_event(&event)
                .unwrap_or_else(|error| panic!("{responded_by:?} is a legal attribution: {error}"));
        }
    }

    /// A fork declaration is the whole of undo, so every rule about it is judged here.
    fn fork_payload(anchor_sequence: u64, forked_at_sequence: u64) -> Value {
        json!({
            "branchId": "branch:b2",
            "parentBranchId": "branch:b",
            "forkedAtSequence": forked_at_sequence,
            "reason": "undo",
            "fromTurnId": "turn:t1",
            "anchorEventId": "event:e1",
            "anchorSequence": anchor_sequence,
            "actor": "user",
        })
    }

    /// The `branch` lane carries the fork declaration **and** the lane's own audit
    /// records. Reading a record as a fork is decided by its shape
    /// (`pet-store/src/branch.rs::fork_payload` skips what it cannot read), so the write
    /// gate may not demand the fork's shape from a record that names itself with a
    /// `kind`. It did, and every one of these records became unwritable:
    ///
    /// * an approval route whose `responderConnectionId` was known but whose `reason` was
    ///   not — `reason: null` met `BranchReason` and the whole turn failed at write time
    ///   with `payload shape: invalid type: null, expected string or map`;
    /// * a retention decision, whose `actor` object met `ForkActor`;
    /// * a background output or log chunk, which has neither field and so failed as
    ///   `missing field branchId`.
    ///
    /// The examples are the producers' own (`lane_production_examples`). The shapes this
    /// test used to carry — a `responderConnectionId` written as a string, a retention
    /// record with three of its fourteen fields, a chunk with no blob reference — were not
    /// records any producer can write, and a contract that is closed per kind refuses them.
    #[test]
    fn a_branch_record_that_names_its_kind_is_not_a_fork() {
        for (kind, payload) in lane_production_examples() {
            assert!(
                payload.get("branchId").is_none(),
                "{kind} is not a declaration"
            );
            validate_event(&envelope(Category::Branch, payload.clone())).unwrap_or_else(|error| {
                panic!("a lane record must be writable under `branch` ({kind}): {error}")
            });
        }
    }

    /// The rules did not move: a record that does not name a `kind` is still a fork
    /// declaration and is still held to every fork rule.
    #[test]
    fn a_fork_declaration_is_still_held_to_the_fork_rules() {
        // The anchor is two past the cut, so the taken-back turn would stay inside the
        // new branch.
        let event = envelope(Category::Branch, fork_payload(5, 3));
        assert!(
            validate_event(&event)
                .unwrap_err()
                .contains("must be exactly one after forkedAtSequence"),
            "the anchor is one past the cut, not beside it"
        );

        // The fork's own shape, so the check above is not passing for the wrong reason.
        validate_event(&envelope(Category::Branch, fork_payload(4, 3)))
            .unwrap_or_else(|error| panic!("a well-formed fork must be written: {error}"));
    }

    /// The two shapes stay disjoint: a record may not claim a `kind` **and** a fork's
    /// `branchId`, because that is how a declaration would slip past the fork rules.
    #[test]
    fn a_branch_record_may_not_be_both_a_fork_and_a_lane_record() {
        let mut payload = fork_payload(3, 2);
        payload["kind"] = json!("undo_declaration");
        let event = envelope(Category::Branch, payload);
        assert!(
            validate_event(&event).unwrap_err().contains("never both"),
            "a record that names a kind is a lane record, not a fork"
        );
    }

    /// A `kind` that is not a non-empty string names nothing, so the record cannot be
    /// read as a lane record either; it is refused rather than accepted as "not a fork".
    #[test]
    fn a_branch_lane_record_must_name_a_real_kind() {
        let event = envelope(Category::Branch, json!({"kind": "", "stream": "stdout"}));
        assert!(validate_event(&event)
            .unwrap_err()
            .contains("branch.kind must be a non-empty string"));
    }

    // ---------------------------------------------------------------------------
    // The lane half of `category: "branch"`, held to its contract.
    //
    // The lane carries two shapes: the fork declaration (eight closed fields, no `kind`)
    // and the lane's own audit records (a `kind` discriminator plus that kind's fields).
    // Accepting any non-empty `kind` let a record with a misspelled kind, a missing field
    // or a stray field through, and `contracts/events.schema.json#payloadBranch` described
    // only the fork — so a real lane record could not be validated against the contract it
    // is part of. The tests below read the schema off disk and hold it to the records the
    // producers actually write.
    // ---------------------------------------------------------------------------

    use std::collections::{BTreeMap, BTreeSet};

    /// A field the lane's records must carry, named the way both sides state it.
    ///
    /// The strings are the vocabulary [`lane_expectations`] and [`arm_rules`] share, so a
    /// type that moves on one side and not the other cannot pass the alignment test.
    const NAMESPACED: &str = "namespacedId";
    const NAMESPACED_OR_NULL: &str = "namespacedId|null";
    const TEXT: &str = "string>=1";
    const TEXT_OR_NULL: &str = "string|null";
    const COUNT: &str = "integer>=0";
    const COUNT_OR_NULL: &str = "integer>=0|null";
    const COUNT_AT_LEAST_ONE: &str = "integer>=1";
    const FLAG: &str = "boolean";
    const TIMESTAMP_OR_NULL: &str = "timestamp|null";
    const IDENTITY: &str = "identity";
    /// A field the record may omit, held to `identity` when it is present.
    const OPTIONAL_IDENTITY: &str = "optional:identity";
    const BLOB_REF: &str = "blobRef";
    const DIGEST: &str = "digest";

    fn lane_identity_example() -> Value {
        json!({
            "profileId": "profile:p",
            "instanceId": "instance:i",
            "instanceEpoch": 1,
            "backendId": "backend:local",
            "sessionId": "session:s",
            "branchId": "branch:b",
        })
    }

    fn lane_blob_ref_example() -> Value {
        json!({
            "blobId": format!("blob:sha256:{}", "a".repeat(64)),
            "digest": format!("sha256:{}", "a".repeat(64)),
            "totalBytes": 16,
            "durability": "fsynced",
            "reachable": true,
        })
    }

    /// The records `category: "branch"` carries apart from the fork declaration, each
    /// copied field for field from the code that writes it — the contract is checked
    /// against the producers, not against a tidied-up idea of them.
    fn lane_production_examples() -> Vec<(&'static str, Value)> {
        vec![
            // pet-loop/src/lib.rs:6901 — where an approval question was routed.
            (
                "approval_route_result",
                json!({
                    "kind": "approval_route_result",
                    "requestId": "request:perm-turn_t1-1",
                    "responderConnectionId": 7,
                    "reason": "person allowed it",
                }),
            ),
            // pet-harness/src/lib.rs:2755 — the same question, delegated to a child turn.
            // `decision` is the producer's `format!("{decision:?}")`, so its values are the
            // Rust variant names and are recorded here as they are written.
            (
                "approval_delegation_result",
                json!({
                    "kind": "approval_delegation_result",
                    "parentIdentity": lane_identity_example(),
                    "childIdentity": lane_identity_example(),
                    "requestId": "request:perm-turn_t1-1",
                    "responderConnectionId": Value::Null,
                    "reason": "policy denied it",
                    "decision": "Deny",
                }),
            ),
            // pet-harness/src/lib.rs:2876 — one retain/stop decision about a process.
            (
                "background_retention",
                json!({
                    "kind": "background_retention",
                    "action": "retain",
                    "taskId": "task:t1",
                    "program": "ping",
                    "ownerScope": "session",
                    "previousOwnerScope": "turn",
                    "ownerSessionId": "session:s",
                    "ownerTurnId": "turn:t1",
                    "revision": 2,
                    "creationIdentity": lane_identity_example(),
                    "actor": lane_identity_example(),
                    "retainedAt": "2026-11-23T10:00:00.000Z",
                    "deadlineAt": Value::Null,
                    "deadlineScope": "session_end",
                    "stillRunning": true,
                }),
            ),
            // pet-harness/src/output_blob.rs:43 — a whole stream, once the process ended.
            (
                "background_output",
                json!({
                    "kind": "background_output",
                    "stream": "stdout",
                    "outputRef": lane_blob_ref_example(),
                }),
            ),
            // pet-harness/src/output_blob.rs:76 — one ordered piece of a live stream.
            (
                "background_log_chunk",
                json!({
                    "kind": "background_log_chunk",
                    "stream": "stderr",
                    "sequence": 3,
                    "offset": 48,
                    "length": 16,
                    "outputRef": lane_blob_ref_example(),
                }),
            ),
            // pet-harness/src/background_journal.rs — exec.start and its terminal.
            (
                "background_started",
                json!({
                    "kind": "background_started",
                    "taskId": "bg-1",
                    "revision": 1,
                    "program": "ping",
                }),
            ),
            (
                "background_ended",
                json!({
                    "kind": "background_ended",
                    "taskId": "bg-1",
                    "revision": 1,
                    "program": "ping",
                    "status": "completed",
                    "exitCode": 0,
                    "stopReason": Value::Null,
                    "stdoutRef": lane_blob_ref_example(),
                    "stderrRef": Value::Null,
                }),
            ),
            (
                "background_output_finalized",
                json!({
                    "kind": "background_output_finalized",
                    "taskId": "bg-1",
                    "revision": 1,
                    "stream": "stdout",
                    "blobRef": lane_blob_ref_example(),
                    "complete": true,
                    "error": Value::Null,
                }),
            ),
            (
                "background_accepted",
                json!({
                    "kind": "background_accepted",
                    "taskId": "bg-1",
                    "revision": 1,
                }),
            ),
            // pet-harness/src/task_messages.rs — parent <-> child task messages.
            // `provenance` is the sender's own identity (see `envelope_identity`): the sender's
            // backend/session/turn, which the envelope deliberately does not carry.
            (
                "task_guidance",
                json!({
                    "kind": "task_guidance",
                    "taskId": "task:1",
                    "runGeneration": 1,
                    "messageId": "message:abc123",
                    "message": "focus on the parser schema",
                    "parentTurnId": "turn:parent",
                    "sourceKind": "integration",
                    "source": "coordinator",
                    "provenance": lane_identity_example(),
                }),
            ),
            (
                "task_guidance_accepted",
                json!({
                    "kind": "task_guidance_accepted",
                    "taskId": "task:1",
                    "runGeneration": 1,
                    "messageId": "message:abc123",
                }),
            ),
            (
                "task_response",
                json!({
                    "kind": "task_response",
                    "taskId": "task:1",
                    "runGeneration": 1,
                    "responseId": "response:abc123",
                    "responseKind": "blocker",
                    "summary": "schema missing",
                    "message": "the schema file is required",
                    "parentTurnId": "turn:parent",
                    "sourceKind": "integration",
                    "source": "subagent",
                    "provenance": lane_identity_example(),
                }),
            ),
            (
                "task_response_accepted",
                json!({
                    "kind": "task_response_accepted",
                    "taskId": "task:1",
                    "runGeneration": 1,
                    "responseId": "response:abc123",
                }),
            ),
            // pet-harness/src/tasks/service.rs + pet-store/src/tasks.rs — parent-visible child
            // result and the model's acceptance of it, replayed through branch lineage cuts.
            (
                "task_result",
                json!({
                    "kind": "task_result",
                    "taskId": "task:1",
                    "resultRevision": 1,
                    "parentTurnId": "turn:parent",
                    "resultKind": "committed",
                    "summary": "the parser is split into two modules",
                    "resultRef": "task-result://task:1/1",
                    "artifactRefs": "[]",
                    "verificationState": "unverified",
                    "baseDigest": Value::Null,
                    "changedPaths": "[]",
                    "requestsUsed": 2,
                    "recordedAt": "2026-12-21T00:01:00.000Z",
                    "origin": "model_task_spawn",
                }),
            ),
            (
                ASYNC_CONSUMED_EVENT_KIND,
                json!({
                    "kind": ASYNC_CONSUMED_EVENT_KIND,
                    "requestId": "request:t1-1",
                    "receipt": "task:1@1",
                }),
            ),
            (
                "task_result_accepted",
                json!({
                    "kind": "task_result_accepted",
                    "taskId": "task:1",
                    "resultRevision": 1,
                }),
            ),
            // pet-harness/src/goals/evaluator.rs:758 — one goal's independent verdict.
            // `evidenceRef` is the producer's `format!("blob:{digest}")` over the same
            // digest it then states as `evidenceDigest`; `subjectDigest` is computed from
            // exactly the bytes the evaluator read.
            (
                "evaluator_verdict",
                json!({
                    "kind": "evaluator_verdict",
                    "evaluatorId": "evaluator:instance-i-goal-explore-rev-3",
                    "goalId": "goal:explore",
                    "goalRevision": 3,
                    "parentTurnId": "turn:t1",
                    "subjectDigest": format!("sha256:{}", "b".repeat(64)),
                    "verdict": "pass",
                    "evidenceRef": format!("blob:sha256:{}", "c".repeat(64)),
                    "evidenceDigest": format!("sha256:{}", "c".repeat(64)),
                }),
            ),
        ]
    }

    /// The field rules each lane kind is held to: field name -> type, `kind` excluded.
    ///
    /// Taken from the producers above, never from the schema: a table copied out of the file
    /// it is meant to police proves nothing.
    fn lane_expectations(kind: &str) -> Vec<(&'static str, &'static str)> {
        match kind {
            // Both fields are Option in the producer, so both keys are always written and
            // either may be null: the record only exists when one of them is not.
            "approval_route_result" => vec![
                ("requestId", NAMESPACED),
                ("responderConnectionId", COUNT_OR_NULL),
                ("reason", TEXT_OR_NULL),
            ],
            "approval_delegation_result" => vec![
                ("parentIdentity", IDENTITY),
                ("childIdentity", IDENTITY),
                ("requestId", NAMESPACED),
                ("responderConnectionId", COUNT_OR_NULL),
                ("reason", TEXT_OR_NULL),
                ("decision", "enum:Allow|Deny|Expired|Cancelled"),
            ],
            "background_retention" => vec![
                ("action", "enum:retain|stop"),
                ("taskId", TEXT),
                ("program", TEXT),
                ("ownerScope", "enum:turn|session"),
                ("previousOwnerScope", "enum:turn|session"),
                ("ownerSessionId", NAMESPACED),
                ("ownerTurnId", NAMESPACED_OR_NULL),
                ("revision", COUNT_AT_LEAST_ONE),
                ("creationIdentity", IDENTITY),
                ("actor", IDENTITY),
                ("retainedAt", TIMESTAMP_OR_NULL),
                ("deadlineAt", TIMESTAMP_OR_NULL),
                ("deadlineScope", "enum:explicit|session_end"),
                ("stillRunning", FLAG),
            ],
            "background_output" => vec![("stream", "enum:stdout|stderr"), ("outputRef", BLOB_REF)],
            "background_log_chunk" => vec![
                ("stream", "enum:stdout|stderr"),
                ("sequence", COUNT),
                ("offset", COUNT),
                ("length", COUNT),
                ("outputRef", BLOB_REF),
            ],
            "background_started" => vec![
                ("taskId", TEXT),
                ("revision", COUNT_AT_LEAST_ONE),
                ("program", TEXT),
            ],
            "background_ended" => vec![
                ("taskId", TEXT),
                ("revision", COUNT_AT_LEAST_ONE),
                ("program", TEXT),
                ("status", "enum:completed|failed|cancelled|unknown"),
                ("exitCode", "integer|null"),
                ("stopReason", TEXT_OR_NULL),
                ("stdoutRef", "blobRef|null"),
                ("stderrRef", "blobRef|null"),
            ],
            "background_output_finalized" => vec![
                ("taskId", TEXT),
                ("revision", COUNT_AT_LEAST_ONE),
                ("stream", "enum:stdout|stderr"),
                ("blobRef", BLOB_REF),
                ("complete", FLAG),
                ("error", TEXT_OR_NULL),
            ],
            "background_accepted" => vec![("taskId", TEXT), ("revision", COUNT_AT_LEAST_ONE)],
            "task_guidance" => vec![
                ("taskId", TEXT),
                ("runGeneration", COUNT_AT_LEAST_ONE),
                ("messageId", NAMESPACED),
                ("message", TEXT),
                ("parentTurnId", TEXT),
                ("sourceKind", "enum:integration"),
                ("source", "enum:coordinator"),
                ("provenance", OPTIONAL_IDENTITY),
            ],
            "task_guidance_accepted" => vec![
                ("taskId", TEXT),
                ("runGeneration", COUNT_AT_LEAST_ONE),
                ("messageId", NAMESPACED),
            ],
            "task_response" => vec![
                ("taskId", TEXT),
                ("runGeneration", COUNT_AT_LEAST_ONE),
                ("responseId", NAMESPACED),
                ("responseKind", "enum:finding|blocker|progress"),
                ("summary", TEXT),
                ("message", TEXT),
                ("parentTurnId", TEXT),
                ("sourceKind", "enum:integration"),
                ("source", "enum:subagent"),
                ("provenance", OPTIONAL_IDENTITY),
            ],
            "task_response_accepted" => vec![
                ("taskId", TEXT),
                ("runGeneration", COUNT_AT_LEAST_ONE),
                ("responseId", NAMESPACED),
            ],
            "task_result" => vec![
                ("taskId", TEXT),
                ("resultRevision", COUNT_AT_LEAST_ONE),
                ("parentTurnId", TEXT),
                ("resultKind", TEXT),
                ("summary", TEXT_OR_NULL),
                ("resultRef", TEXT),
                ("artifactRefs", TEXT),
                ("verificationState", TEXT),
                ("baseDigest", TEXT_OR_NULL),
                ("changedPaths", TEXT),
                ("requestsUsed", COUNT),
                ("recordedAt", TEXT),
                ("origin", TEXT_OR_NULL),
            ],
            "task_result_accepted" => {
                vec![("taskId", TEXT), ("resultRevision", COUNT_AT_LEAST_ONE)]
            }
            "async_consumed" => vec![("requestId", NAMESPACED), ("receipt", TEXT)],
            "evaluator_verdict" => vec![
                ("evaluatorId", NAMESPACED),
                ("goalId", NAMESPACED),
                ("goalRevision", COUNT_AT_LEAST_ONE),
                ("parentTurnId", NAMESPACED),
                ("subjectDigest", DIGEST),
                ("verdict", "enum:pass|fail|unknown"),
                ("evidenceRef", TEXT),
                ("evidenceDigest", DIGEST),
            ],
            other => panic!("{other} is not a lane kind the producers write"),
        }
    }

    fn lane_kinds() -> BTreeSet<&'static str> {
        lane_production_examples()
            .into_iter()
            .map(|(kind, _)| kind)
            .collect()
    }

    fn events_schema() -> Value {
        serde_json::from_str(include_str!("../../../contracts/events.schema.json"))
            .expect("the events schema is JSON")
    }

    fn schema_def<'a>(doc: &'a Value, name: &str) -> &'a Value {
        doc["$defs"]
            .get(name)
            .unwrap_or_else(|| panic!("the events schema has no $defs.{name}"))
    }

    fn ref_name(node: &Value) -> Option<&str> {
        node.get("$ref")
            .and_then(Value::as_str)
            .map(|reference| reference.trim_start_matches("#/$defs/"))
    }

    fn resolve_ref<'a>(doc: &'a Value, node: &'a Value) -> &'a Value {
        match ref_name(node) {
            Some(name) => schema_def(doc, name),
            None => node,
        }
    }

    /// The `oneOf` arms `payloadBranch` splits into: the fork declaration and the lane.
    fn payload_branch_arms(doc: &Value) -> (Value, Value) {
        let node = schema_def(doc, "payloadBranch");
        let arms = node
            .get("oneOf")
            .or_else(|| node.get("anyOf"))
            .and_then(Value::as_array)
            .unwrap_or_else(|| {
                panic!(
                    "payloadBranch must discriminate the fork declaration from the lane \
                     records with oneOf, got {}",
                    serde_json::to_string(node).unwrap_or_default()
                )
            });
        let mut fork = None;
        let mut lane = None;
        for arm in arms {
            match ref_name(arm) {
                Some("payloadBranchFork") => fork = Some(arm.clone()),
                Some("payloadBranchLane") => lane = Some(arm.clone()),
                other => {
                    panic!("payloadBranch has an arm that is neither fork nor lane: {other:?}")
                }
            }
        }
        (
            fork.expect("payloadBranch keeps the fork declaration as its own arm"),
            lane.expect("payloadBranch declares the lane records as their own arm"),
        )
    }

    /// One schema node, stated in the vocabulary [`lane_expectations`] uses.
    fn normalize(node: &Value) -> String {
        if let Some(name) = ref_name(node) {
            return match name {
                "eventIdentity" => IDENTITY.to_string(),
                other => other.to_string(),
            };
        }
        if let Some(value) = node.get("const").and_then(Value::as_str) {
            return format!("const:{value}");
        }
        if let Some(values) = node.get("enum").and_then(Value::as_array) {
            let rendered: Vec<&str> = values.iter().filter_map(Value::as_str).collect();
            return format!("enum:{}", rendered.join("|"));
        }
        if let Some(branches) = node.get("oneOf").and_then(Value::as_array) {
            let mut kinds: Vec<String> = branches.iter().map(normalize).collect();
            kinds.sort();
            // `oneOf: [<type>, null]` is how every nullable field in this schema is written.
            if kinds.len() == 2 && kinds.iter().any(|kind| kind == "null") {
                let other = if kinds[0] == "null" {
                    &kinds[1]
                } else {
                    &kinds[0]
                };
                return format!("{other}|null");
            }
            return kinds.join("+");
        }
        match node.get("type").and_then(Value::as_str) {
            Some("string") => match node.get("minLength").and_then(Value::as_u64) {
                Some(minimum) => format!("string>={minimum}"),
                None => "string".to_string(),
            },
            Some("integer") => match node.get("minimum").and_then(Value::as_u64) {
                Some(minimum) => format!("integer>={minimum}"),
                None => "integer".to_string(),
            },
            Some("boolean") => FLAG.to_string(),
            Some("null") => "null".to_string(),
            Some("object") => "object".to_string(),
            other => {
                panic!("payloadBranch uses a shape this test cannot read: {other:?} in {node}")
            }
        }
    }

    /// The rules one lane arm states: `kind` -> (field -> type), with the arm's own shape
    /// assertions (closed object, `kind` required and const) checked on the way.
    ///
    /// A property the arm does not require is stated `optional:<rule>`: a record written
    /// before the field existed omits the key and must still be readable, which is exactly what
    /// the schema says by leaving it out of `required`.
    fn arm_rules(doc: &Value, arm: &Value) -> (String, BTreeMap<String, String>) {
        let node = resolve_ref(doc, arm).clone();
        let kind = node["properties"]["kind"]
            .get("const")
            .and_then(Value::as_str)
            .unwrap_or_else(|| panic!("a lane arm states no const `kind`: {node}"))
            .to_string();
        assert_eq!(
            node.get("additionalProperties"),
            Some(&Value::Bool(false)),
            "lane kind {kind} must be a closed object: an extra field is a field no reader knows"
        );
        let required: Vec<&str> = node["required"]
            .as_array()
            .unwrap_or_else(|| panic!("lane kind {kind} states no required list"))
            .iter()
            .filter_map(Value::as_str)
            .collect();
        assert!(
            required.contains(&"kind"),
            "lane kind {kind} must require its own discriminator"
        );
        let properties = node["properties"]
            .as_object()
            .unwrap_or_else(|| panic!("lane kind {kind} states no properties"));
        assert!(
            properties.contains_key("kind"),
            "lane kind {kind} must declare `kind`"
        );
        assert!(
            !properties.contains_key("branchId"),
            "lane kind {kind} may not carry a fork's branchId: the two shapes are disjoint"
        );
        let mut rules = BTreeMap::new();
        for (name, property) in properties {
            if name == "kind" {
                assert_eq!(
                    property.get("const").and_then(Value::as_str),
                    Some(kind.as_str()),
                    "lane kind {kind} states a different const for its own discriminator"
                );
                continue;
            }
            let stated = normalize(property);
            let rule = if required.iter().any(|field| *field == name) {
                stated
            } else {
                format!("optional:{stated}")
            };
            rules.insert(name.clone(), rule);
        }
        for field in &required {
            assert!(
                properties.contains_key(*field),
                "lane kind {kind} requires {field} but declares no rule for it"
            );
        }
        (kind, rules)
    }

    /// Every lane kind the schema states, as its own rule table.
    fn schema_lane_kinds(doc: &Value) -> BTreeMap<String, BTreeMap<String, String>> {
        let (_, lane) = payload_branch_arms(doc);
        let node = resolve_ref(doc, &lane);
        let arms = node
            .get("oneOf")
            .and_then(Value::as_array)
            .unwrap_or_else(|| panic!("payloadBranchLane states no oneOf: {node}"));
        let mut kinds = BTreeMap::new();
        for arm in arms {
            let (kind, rules) = arm_rules(doc, arm);
            assert!(
                kinds.insert(kind.clone(), rules).is_none(),
                "lane kind {kind} is declared twice"
            );
        }
        kinds
    }

    fn type_matches(expected: &str, instance: &Value) -> bool {
        match expected {
            "object" => instance.is_object(),
            "string" => instance.is_string(),
            "integer" => instance.as_i64().is_some() || instance.as_u64().is_some(),
            "number" => instance.is_number(),
            "boolean" => instance.is_boolean(),
            "null" => instance.is_null(),
            _ => true,
        }
    }

    /// What the schema says about one value, for the keywords `payloadBranch` uses.
    ///
    /// The subset is deliberate: `pattern`, `minLength`, `maxLength` and `format` are not
    /// evaluated here (this crate has no schema engine and no regex dependency), so a test
    /// asserts the branch definition uses no `$ref` outside the four names whose runtime
    /// counterparts the gate applies by hand — `is_namespaced_id`, `is_digest`, `Identity
    /// ::validate` and the timestamp length. Everything else the contract states is checked:
    /// `type`, `const`, `enum`, `required`, `properties`, `additionalProperties: false`,
    /// `minimum`, `oneOf` and `$ref`.
    fn schema_findings(doc: &Value, node: &Value, instance: &Value, at: &str) -> Vec<String> {
        let node = resolve_ref(doc, node);
        let mut findings = Vec::new();
        if let Some(branches) = node.get("oneOf").and_then(Value::as_array) {
            let accepting = branches
                .iter()
                .filter(|branch| schema_findings(doc, branch, instance, at).is_empty())
                .count();
            if accepting != 1 {
                findings.push(format!(
                    "{at}: {accepting} of {} oneOf branches accept the value",
                    branches.len()
                ));
            }
            return findings;
        }
        if let Some(expected) = node.get("const") {
            if instance != expected {
                findings.push(format!("{at}: {instance} is not {expected}"));
            }
        }
        if let Some(values) = node.get("enum").and_then(Value::as_array) {
            if !values.contains(instance) {
                findings.push(format!("{at}: {instance} is not one of {values:?}"));
            }
        }
        if let Some(expected) = node.get("type").and_then(Value::as_str) {
            if !type_matches(expected, instance) {
                findings.push(format!("{at}: expected {expected}, got {instance}"));
            }
        }
        if let Some(minimum) = node.get("minimum").and_then(Value::as_i64) {
            if instance
                .as_i64()
                .map(|value| value < minimum)
                .unwrap_or(true)
            {
                findings.push(format!("{at}: {instance} is below the minimum {minimum}"));
            }
        }
        if let Some(object) = instance.as_object() {
            for required in node["required"].as_array().into_iter().flatten() {
                let name = required.as_str().unwrap_or_default();
                if !object.contains_key(name) {
                    findings.push(format!("{at}.{name}: a required field is missing"));
                }
            }
            if let Some(properties) = node.get("properties").and_then(Value::as_object) {
                for (name, value) in object {
                    match properties.get(name) {
                        Some(property) => findings.extend(schema_findings(
                            doc,
                            property,
                            value,
                            &format!("{at}.{name}"),
                        )),
                        None if node.get("additionalProperties") == Some(&Value::Bool(false)) => {
                            findings
                                .push(format!("{at}.{name}: an additional field is not allowed"));
                        }
                        None => {}
                    }
                }
            }
        }
        findings
    }

    fn schema_accepts(doc: &Value, payload: &Value) -> Result<(), String> {
        let findings = schema_findings(doc, schema_def(doc, "payloadBranch"), payload, "payload");
        if findings.is_empty() {
            Ok(())
        } else {
            Err(findings.join("; "))
        }
    }

    /// The write gate accepts every record the producers write. This is the anchor the rest
    /// of the block rests on: a table that rejected the real records would be a regression,
    /// not a fix.
    #[test]
    fn every_production_lane_record_is_writable_under_branch() {
        for (kind, payload) in lane_production_examples() {
            assert_eq!(payload["kind"], json!(kind));
            validate_event(&envelope(Category::Branch, payload.clone())).unwrap_or_else(|error| {
                panic!("{kind} is a record the producers write, so it must be writable: {error}")
            });
        }
    }

    /// And so does the contract the record is placed under. Before this, the schema mapped
    /// `category: "branch"` onto the fork declaration alone, so every one of these records
    /// failed the schema it is written against.
    #[test]
    fn the_events_schema_accepts_every_production_lane_record() {
        let doc = events_schema();
        for (kind, payload) in lane_production_examples() {
            schema_accepts(&doc, &payload)
                .unwrap_or_else(|error| panic!("the lane schema must accept {kind}: {error}"));
        }
    }

    /// The schema and the gate state the same kinds and the same fields, in both directions:
    /// a kind either side forgets, or a field whose type moved on one side only, fails here.
    #[test]
    fn the_schema_and_the_producers_agree_on_every_lane_kind() {
        let schema = schema_lane_kinds(&events_schema());
        let declared: BTreeSet<&str> = schema.keys().map(String::as_str).collect();
        assert_eq!(
            declared,
            lane_kinds(),
            "the lane schema must describe exactly the records the producers write"
        );
        for kind in lane_kinds() {
            let expected: BTreeMap<String, String> = lane_expectations(kind)
                .into_iter()
                .map(|(field, rule)| (field.to_string(), rule.to_string()))
                .collect();
            assert_eq!(
                schema[kind], expected,
                "lane kind {kind}: the schema and the producers state different fields"
            );
        }

        // The write gate's own table, in the same vocabulary. Three-way agreement is the
        // point: a kind or a field may not exist in two of the three places.
        let gate: BTreeMap<&str, BTreeMap<String, String>> = BRANCH_LANE_KINDS
            .iter()
            .map(|rule| {
                let fields = rule
                    .fields
                    .iter()
                    .map(|(name, field)| (name.to_string(), stated(*field)))
                    .collect();
                (rule.kind, fields)
            })
            .collect();
        let known: BTreeSet<&str> = gate.keys().copied().collect();
        assert_eq!(
            known,
            lane_kinds(),
            "the write gate must know exactly the records the producers write"
        );
        for kind in lane_kinds() {
            assert_eq!(
                gate[kind], schema[kind],
                "lane kind {kind}: the write gate and the schema state different fields"
            );
        }
    }

    /// A gate field rule, stated the way [`normalize`] states the schema's.
    fn stated(rule: LaneFieldRule) -> String {
        match rule {
            LaneFieldRule::Name => NAMESPACED.to_string(),
            LaneFieldRule::NameOrNull => NAMESPACED_OR_NULL.to_string(),
            LaneFieldRule::Text => TEXT.to_string(),
            LaneFieldRule::TextOrNull => TEXT_OR_NULL.to_string(),
            LaneFieldRule::Digest => DIGEST.to_string(),
            LaneFieldRule::Count(minimum) => format!("integer>={minimum}"),
            LaneFieldRule::CountOrNull(minimum) => format!("integer>={minimum}|null"),
            LaneFieldRule::IntOrNull => "integer|null".to_string(),
            LaneFieldRule::Flag => FLAG.to_string(),
            LaneFieldRule::Choice(values) => format!("enum:{}", values.join("|")),
            LaneFieldRule::TimeOrNull => TIMESTAMP_OR_NULL.to_string(),
            LaneFieldRule::Identity => IDENTITY.to_string(),
            LaneFieldRule::Optional(inner) => format!("optional:{}", stated(*inner)),
            LaneFieldRule::Blob => BLOB_REF.to_string(),
            LaneFieldRule::BlobOrNull => format!("{BLOB_REF}|null"),
        }
    }

    /// The branch definition may only reach for the `$defs` whose rules the write gate also
    /// states by hand; another would be a constraint nobody checks.
    #[test]
    fn the_branch_definition_reaches_only_for_definitions_the_gate_also_states() {
        let doc = events_schema();
        let allowed = [
            "payloadBranchFork",
            "payloadBranchLane",
            "namespacedId",
            "eventIdentity",
            "blobRef",
            "timestamp",
            "digest",
        ];
        let mut referenced = BTreeSet::new();
        for name in ["payloadBranch", "payloadBranchFork", "payloadBranchLane"] {
            let rendered = serde_json::to_string(schema_def(&doc, name))
                .expect("the branch definition serializes");
            for (index, _) in rendered.match_indices("#/$defs/") {
                let rest = &rendered[index + "#/$defs/".len()..];
                let reference: String = rest
                    .chars()
                    .take_while(|character| character.is_ascii_alphanumeric())
                    .collect();
                referenced.insert(reference);
            }
        }
        for name in &referenced {
            assert!(
                allowed.contains(&name.as_str()),
                "the branch definition references $defs.{name}, which this contract does not state"
            );
        }
    }

    /// An unknown `kind` names no record the contract has, so it is refused instead of being
    /// read as "some lane record". This is the hole the review found: any non-empty string
    /// used to pass.
    #[test]
    fn an_unknown_lane_kind_is_refused() {
        let mut payload = lane_production_examples()
            .into_iter()
            .find(|(kind, _)| *kind == "background_log_chunk")
            .map(|(_, payload)| payload)
            .expect("the chunk example is in the list");
        payload["kind"] = json!("background_log_chunk_v2");
        let error = validate_event(&envelope(Category::Branch, payload.clone()))
            .expect_err("a kind the contract does not name cannot be read");
        assert!(
            error.contains("background_log_chunk_v2") && error.contains("unknown"),
            "the refusal must name the kind it does not know: {error}"
        );
        assert!(
            schema_accepts(&events_schema(), &payload).is_err(),
            "the schema must refuse it too"
        );
    }

    /// A record that drops a field states nothing a reader can rebuild, so it is refused —
    /// and the schema refuses it for the same reason.
    #[test]
    fn a_lane_record_missing_a_required_field_is_refused() {
        for (kind, missing) in [
            ("background_log_chunk", "offset"),
            ("background_retention", "stillRunning"),
            ("approval_route_result", "requestId"),
            ("background_output", "outputRef"),
            ("approval_delegation_result", "decision"),
        ] {
            let mut payload = lane_production_examples()
                .into_iter()
                .find(|(name, _)| *name == kind)
                .map(|(_, payload)| payload)
                .expect("the example is in the list");
            let object = payload.as_object_mut().expect("a lane record is an object");
            assert!(
                object.remove(missing).is_some(),
                "{kind} carries {missing} before the removal"
            );
            let error = validate_event(&envelope(Category::Branch, payload.clone()))
                .expect_err("a record missing a required field is not writable");
            assert!(
                error.contains(missing),
                "the refusal must name the missing field: {error}"
            );
            assert!(
                schema_accepts(&events_schema(), &payload).is_err(),
                "the schema must refuse a {kind} without {missing}"
            );
        }
    }

    /// `provenance` arrived after the first guidance and response records were written, so a
    /// record without it is still a record both sides read: absence is accepted, while a value
    /// that is there is held to the envelope's identity rules. Without this, either the old
    /// records become unreadable or the field becomes a place to write anything.
    #[test]
    fn a_lane_record_written_before_provenance_existed_is_still_readable() {
        for kind in ["task_guidance", "task_response"] {
            let payload = lane_production_examples()
                .into_iter()
                .find(|(name, _)| *name == kind)
                .map(|(_, payload)| payload)
                .expect("the example is in the list");
            assert!(
                payload.get("provenance").is_some(),
                "{kind} writes its sender's provenance today"
            );

            let mut historical = payload.clone();
            historical
                .as_object_mut()
                .expect("a lane record is an object")
                .remove("provenance");
            validate_event(&envelope(Category::Branch, historical.clone())).unwrap_or_else(
                |error| {
                    panic!("a {kind} written before provenance existed stays writable: {error}")
                },
            );
            schema_accepts(&events_schema(), &historical).unwrap_or_else(|error| {
                panic!("the schema keeps accepting a historical {kind}: {error}")
            });

            for (label, provenance) in [
                ("a bare string", json!("backend:child")),
                (
                    "an identity missing its instance",
                    json!({
                        "profileId": "profile:p",
                        "backendId": "backend:child",
                        "sessionId": "session:s",
                        "branchId": "branch:b",
                    }),
                ),
                (
                    "an identity carrying a stray field",
                    json!({
                        "profileId": "profile:p",
                        "instanceId": "instance:i",
                        "instanceEpoch": 1,
                        "backendId": "backend:child",
                        "sessionId": "session:s",
                        "branchId": "branch:b",
                        "role": "sender",
                    }),
                ),
            ] {
                let mut broken = payload.clone();
                broken["provenance"] = provenance;
                let error = validate_event(&envelope(Category::Branch, broken.clone()))
                    .expect_err("a present provenance is held to the identity rules");
                assert!(
                    error.contains("provenance"),
                    "{label}: the refusal must name the field: {error}"
                );
                assert!(
                    schema_accepts(&events_schema(), &broken).is_err(),
                    "{label}: the schema must refuse it too"
                );
            }
        }
    }

    /// A field of the wrong type is a record a reader would misread, so it is refused.
    #[test]
    fn a_lane_record_with_a_mistyped_field_is_refused() {
        for (kind, field, value) in [
            ("background_log_chunk", "length", json!("16")),
            ("background_log_chunk", "sequence", json!(1.5)),
            ("background_retention", "stillRunning", json!(1)),
            ("background_retention", "action", json!("keep")),
            ("background_retention", "revision", json!("2")),
            ("approval_delegation_result", "decision", json!("deny")),
            ("background_output", "stream", json!("system")),
        ] {
            let mut payload = lane_production_examples()
                .into_iter()
                .find(|(name, _)| *name == kind)
                .map(|(_, payload)| payload)
                .expect("the example is in the list");
            payload[field] = value;
            let error = validate_event(&envelope(Category::Branch, payload.clone()))
                .expect_err("a field of the wrong type is not writable");
            assert!(
                error.contains(field),
                "the refusal must name the offending field: {error}"
            );
            assert!(
                schema_accepts(&events_schema(), &payload).is_err(),
                "the schema must refuse a {kind} whose {field} has the wrong type"
            );
        }
    }

    /// `subjectDigest` and `evidenceDigest` are `$defs.digest`, not "some non-empty string":
    /// they are how a verdict names exactly what was judged and where the record is. A value
    /// outside `^sha256:[0-9a-f]{64}$` names nothing, so the gate refuses it. (The schema
    /// states the same `pattern`; this crate's checker does not evaluate `pattern`, see
    /// [`schema_findings`], so the gate is the half that has to bite.)
    #[test]
    fn a_lane_record_whose_digest_is_malformed_is_refused() {
        for field in ["subjectDigest", "evidenceDigest"] {
            for (label, value) in [
                ("a body that is not hex", json!("sha256:xyz")),
                ("an empty string", json!("")),
                ("no algorithm prefix", json!("a".repeat(64))),
                ("uppercase hex", json!(format!("sha256:{}", "A".repeat(64)))),
                ("63 hex digits", json!(format!("sha256:{}", "a".repeat(63)))),
                ("65 hex digits", json!(format!("sha256:{}", "a".repeat(65)))),
                ("not a string", json!(7)),
            ] {
                let mut payload = lane_production_examples()
                    .into_iter()
                    .find(|(kind, _)| *kind == "evaluator_verdict")
                    .map(|(_, payload)| payload)
                    .expect("the verdict example is in the list");
                payload[field] = value;
                let error = validate_event(&envelope(Category::Branch, payload))
                    .expect_err("a malformed digest is not writable");
                assert!(
                    error.contains(field),
                    "the refusal must name the offending field ({label}): {error}"
                );
            }
        }
    }

    /// `ForkActor` is one of three tokens on the wire: `"user"`, `"policy"`, `"system"`.
    ///
    /// It is an enum of unit variants, so serde writes a single string — not a one-key
    /// object. Pinned here because the fork's `actor` and the lane's `actor` are easily
    /// mistaken for one another: a writer that put an identity where this token belongs
    /// would be refused by its own record, and a reader that expected `{"user": null}` would
    /// change a declaration format that is frozen (`payloadBranchFork` states
    /// `enum:user|policy|system`).
    #[test]
    fn the_fork_actor_is_one_of_three_tokens_on_the_wire() {
        for (actor, token) in [
            (ForkActor::User, "user"),
            (ForkActor::Policy, "policy"),
            (ForkActor::System, "system"),
        ] {
            assert_eq!(
                serde_json::to_value(actor).expect("the actor serializes"),
                json!(token)
            );
            assert_eq!(actor.as_str(), token);
            assert_eq!(
                serde_json::from_value::<ForkActor>(json!(token)).expect("the token reads back"),
                actor
            );
        }
        // Written form is a bare token, but a one-key object reads back as the same variant:
        // serde treats `{"user": null}` as the unit variant with an ignored payload. What a
        // `ForkActor` cannot be read out of is a *multi*-key map — which is exactly what an
        // identity is, and the message the whole-payload-as-fork gate refused every retain
        // and stop with (`invalid value: map, expected map with a single key`).
        assert_eq!(
            serde_json::from_value::<ForkActor>(json!({"user": Value::Null}))
                .expect("a one-key object is the same unit variant"),
            ForkActor::User
        );
        let error = serde_json::from_value::<ForkActor>(lane_identity_example())
            .expect_err("an identity is not a fork actor");
        assert!(
            error.to_string().contains("single key"),
            "an identity map must fail with the message the write gate used to surface: {error}"
        );
    }

    /// The lane's `actor` is an identity, and not the fork declaration's three-word token.
    ///
    /// This is the field that once refused every retain and stop: the gate read a retention
    /// record as a fork declaration, and the identity a decision is attributed to does not
    /// deserialize as `ForkActor` (`invalid value: map, expected map with a single key`). The
    /// two arms now state their own rules, and the shapes must stay unable to pass for one
    /// another — a record saying `"user"` says nothing about *which* turn decided, and a
    /// one-key object in either spelling is the fork's shape, not the lane's.
    #[test]
    fn a_lane_record_whose_actor_is_not_an_identity_is_refused() {
        let retention = || {
            lane_production_examples()
                .into_iter()
                .find(|(kind, _)| *kind == "background_retention")
                .map(|(_, payload)| payload)
                .expect("the retention example is in the list")
        };
        let identity = lane_identity_example();
        let without = |field: &str| {
            let mut value = identity.clone();
            value
                .as_object_mut()
                .expect("an identity is an object")
                .remove(field);
            value
        };
        let mut with_extra_key = identity.clone();
        with_extra_key["actor"] = Value::Null;

        for (label, actor) in [
            ("the fork declaration's own token", json!("user")),
            ("a tagged single-key object", json!({"user": Value::Null})),
            ("a policy tag", json!({"policy": Value::Null})),
            ("an identity missing a required field", without("sessionId")),
            ("an identity carrying a key no identity has", with_extra_key),
            ("a number", json!(1)),
        ] {
            let mut payload = retention();
            payload["actor"] = actor;
            let error = validate_event(&envelope(Category::Branch, payload.clone()))
                .expect_err("a lane actor that is not an identity is not writable");
            assert!(
                error.contains("actor"),
                "the refusal must name the field ({label}): {error}"
            );
            assert!(
                schema_accepts(&events_schema(), &payload).is_err(),
                "the schema must refuse {label} too"
            );
        }

        // `creationIdentity` is held to the same rule: a record cannot name its decider
        // properly and the turn that started the process as a token.
        let mut payload = retention();
        payload["creationIdentity"] = json!({"system": Value::Null});
        let error = validate_event(&envelope(Category::Branch, payload.clone()))
            .expect_err("creationIdentity is an identity as well");
        assert!(
            error.contains("creationIdentity"),
            "the refusal must name the field: {error}"
        );
        assert!(schema_accepts(&events_schema(), &payload).is_err());
    }

    /// And a field the contract never named is refused: a record that grows a field has a
    /// reader waiting for one that no schema describes.
    #[test]
    fn a_lane_record_with_an_unknown_field_is_refused() {
        let mut payload = lane_production_examples()
            .into_iter()
            .find(|(kind, _)| *kind == "background_output")
            .map(|(_, payload)| payload)
            .expect("the example is in the list");
        payload["branchId"] = json!("branch:b9");
        let error = validate_event(&envelope(Category::Branch, payload.clone()))
            .expect_err("a lane record may not carry a fork's branchId");
        assert!(
            error.contains("never both"),
            "the refusal must say why: {error}"
        );
        assert!(schema_accepts(&events_schema(), &payload).is_err());

        // An unrelated stray field is refused too, so the rule is "closed", not "no branchId".
        let mut payload = lane_production_examples()
            .into_iter()
            .find(|(kind, _)| *kind == "background_output")
            .map(|(_, payload)| payload)
            .expect("the example is in the list");
        payload["preview"] = json!("the first bytes");
        let error = validate_event(&envelope(Category::Branch, payload.clone()))
            .expect_err("a field the contract never named is not writable");
        assert!(
            error.contains("preview"),
            "the refusal must name the field: {error}"
        );
        assert!(
            schema_accepts(&events_schema(), &payload).is_err(),
            "the schema must refuse the stray field too"
        );
    }

    /// A record with no `kind` is read as a fork declaration, so a lane record that lost its
    /// discriminator cannot slip in as "some other branch record": it meets the fork rules
    /// and is refused by them.
    #[test]
    fn a_lane_record_without_a_discriminator_is_read_as_a_fork_and_refused() {
        let mut payload = lane_production_examples()
            .into_iter()
            .find(|(kind, _)| *kind == "background_log_chunk")
            .map(|(_, payload)| payload)
            .expect("the example is in the list");
        payload.as_object_mut().expect("object").remove("kind");
        let error = validate_event(&envelope(Category::Branch, payload.clone()))
            .expect_err("without a kind the record must be a fork, and it is not one");
        assert!(
            error.contains("branchId"),
            "the fork rules must name what is missing: {error}"
        );
        assert!(
            schema_accepts(&events_schema(), &payload).is_err(),
            "the schema reads it as a fork as well, and refuses it"
        );
    }

    /// The fork's own contract is untouched: the schema still states the same eight closed
    /// fields, and the gate still applies every rule to a record with no `kind`.
    #[test]
    fn the_fork_arm_still_states_the_eight_fields_the_gate_enforces() {
        let doc = events_schema();
        let (fork, _) = payload_branch_arms(&doc);
        let fork = resolve_ref(&doc, &fork);
        assert_eq!(
            fork.get("additionalProperties"),
            Some(&Value::Bool(false)),
            "the fork declaration stays closed"
        );
        let required: BTreeSet<&str> = fork["required"]
            .as_array()
            .expect("the fork states its required fields")
            .iter()
            .filter_map(Value::as_str)
            .collect();
        let expected: BTreeSet<&str> = [
            "branchId",
            "parentBranchId",
            "forkedAtSequence",
            "reason",
            "fromTurnId",
            "anchorEventId",
            "anchorSequence",
            "actor",
        ]
        .into_iter()
        .collect();
        assert_eq!(required, expected, "the fork keeps its eight fields");
        let properties = fork["properties"]
            .as_object()
            .expect("the fork states fields");
        assert!(
            !properties.contains_key("kind"),
            "a fork declaration has no kind: the discriminator is what separates the two shapes"
        );
        assert_eq!(
            normalize(&properties["reason"]),
            "enum:undo|retry|manual_fork|import"
        );
        assert_eq!(normalize(&properties["actor"]), "enum:user|policy|system");

        // The fork the producers write is still accepted, and the fork rules still bite.
        let mut fork_payload = fork_payload(4, 3);
        schema_accepts(&doc, &fork_payload).expect("the schema accepts a well-formed fork");
        fork_payload["actor"] = json!("robot");
        assert!(
            schema_accepts(&doc, &fork_payload).is_err(),
            "the schema refuses an actor outside the closed set"
        );
    }
}
