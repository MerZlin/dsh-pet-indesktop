//! The configuration service: the one owner of "how this machine is allowed to work".
//!
//! ## Why this is not the settings file
//!
//! Before this module the answer to "which model, which workspace, may it run
//! commands" was assembled in four places: the product translated `chat_agent_*`
//! into command-line flags, `harness_session` derived a second policy from the
//! same keys, the loop built a third view for the prompt, and the panel showed a
//! fourth. Those drifted — `evidence/45/H0-FIX-W5A` measured the model being told
//! "nothing is denied" while every write was denied. This service exists so that
//! there is one document per fact domain, one CAS, one mutation ledger, and one
//! [`EffectiveRuntimeSnapshot`] that the tool declarations, the prompt's capability
//! section and the panel all read.
//!
//! ## What it is not
//!
//! * Not a second SQLite writer: every write goes through `pet-store`'s single
//!   writer thread, one transaction per mutation (`pet_store::config`).
//! * Not a turn: a settings save is a configuration mutation, never a fabricated
//!   user message in the event log.
//! * Not a provider: the connection directory is data. Adding a protocol is adding
//!   an adapter (D2) *and* a schema version, never a new hard-coded path here.
//!
//! ## Revocation is the exception to "next turn"
//!
//! Ordinary edits take effect at the next turn: a running turn keeps the snapshot
//! it started with, so a mid-turn model change cannot half-rewrite a conversation.
//! Taking a permission *away* is the opposite — it is applied immediately and moves
//! the policy generation, so an approval granted under the old generation cannot
//! authorize a side effect started under the new one. Widening is not
//! retroactive for the same reason it is not immediate.
//!
//! Narrowing and "needs a restart" are separate answers, and one save can be both.
//! A save that moves the workspace *and* revokes a permission is a revocation now
//! and an identity change later: the label says `restart_required` (the process is
//! still running in the old workspace) and `revoke_immediate` is still set (the
//! revoked permission must not survive the save). Reporting `applied` because the
//! narrowing branch ran first would claim the user's new workspace is in force
//! while every memory row written by that process still carries the old id.
//!
//! "Needs a restart" is decided by the **launch fact**, not by "did the value change":
//! writing the workspace key for the first time, or writing the identity this process was
//! started with, changes nothing about the process (see [`workspace_identity_changes`]).
//! A fresh profile's first save therefore takes effect immediately, and only a save that
//! names a *different* identity than the one this process runs under is a restart.

use std::collections::{BTreeMap, BTreeSet};
use std::path::Path;

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use pet_kernel::canonical::payload_digest;
use pet_kernel::ports::ToolRegistry;
use pet_permission::PolicyConfig;
use pet_providers::AuthMode;
use pet_store::{ConfigDocumentRow, ConfigPatchOutcome, ConfigPatchRequest, Store};

use crate::tasks::model::MAX_PARALLEL_CHILDREN;

/// Re-exported so a caller names the activation vocabulary from one place.
pub use pet_store::Activation;

/// The schema this build speaks. A panel that does not know this string must not
/// guess at field semantics: it is the one version marker for both documents.
pub const SCHEMA_VERSION: &str = "pet-config-v1";

/// Connection directory and per-session model selection.
pub const CONNECTIONS_NAMESPACE: &str = "harness.connections";
/// Workspace, execution tier, approval mode, budgets, host services.
pub const EXECUTION_NAMESPACE: &str = "harness.execution";

/// The legacy-import version stamped on every imported key's provenance row.
pub const MIGRATION_VERSION: &str = "pet-config-migration-v1";

/// The protocols this build can actually encode on the wire.
///
/// D2 adds Anthropic, Gemini and OpenAI Responses here *with* their adapters and
/// their own recorded-wire tests. A protocol that has an adapter but no tests is
/// still not offerable — the panel must never show a choice the harness cannot
/// honour, so the list is the adapter list, not the vendor list.
///
/// `anthropic_messages` arrived with [`pet_providers::anthropic`] and its
/// `tests/anthropic_wire.rs`: the observable protocol is `POST {base}/messages` with an
/// `x-api-key` header and a pinned `anthropic-version`, and the recorded shapes are the
/// Messages stream events. `gemini_generate_content` arrived the same way
/// ([`pet_providers::gemini`] + `tests/gemini_wire.rs`): `POST {base}/models/{model}:…`
/// with an `x-goog-api-key` header, `:streamGenerateContent?alt=sse` for a stream and
/// `:generateContent` for one JSON object, and a tool round whose pairing is the declared
/// function name because the wire carries no call id. `openai_responses` arrived with
/// [`pet_providers::responses`] + `tests/responses_wire.rs`: `POST {base}/responses` with a
/// bearer key, no terminator payload, top-level `function_call` items paired by `call_id`,
/// and a usage fold where the reasoning tokens are a subset of the output rather than an
/// addend.
///
/// The first entry stays first: it is what a deployment that never chooses reports, and its
/// wire is byte-pinned elsewhere (`crates/pet-providers/tests/openai_wire_golden.rs`).
pub const SUPPORTED_PROTOCOLS: &[&str] = &[
    "openai_chat",
    "anthropic_messages",
    "gemini_generate_content",
    "openai_responses",
];

const EXEC_TIERS: &[&str] = &["read-only", "workspace", "host-auto"];
const APPROVAL_MODES: &[&str] = &["ask", "allow", "deny"];
const SEARCH_ENGINES: &[&str] = &["none", "host"];

// ---------------------------------------------------------------------------
// Fish school (F1, Batch C): the switch, the legacy role directory, model prices and records
// ---------------------------------------------------------------------------
//
// The active contract is the switch alone: `{"fishSchool": {"enabled": bool}}`. The Rust
// harness generates its own built-in role templates and picks each child's role and model from
// the committed connections directory, so `roles[]` is kept only as a readable legacy shape
// (unknown fields are still refused by the closed schema). Three rules shape everything below:
//
// * **One main model.** `assistantModelRef` stays the only truth. A legacy `coordinator` role
//   may restate it (the panel writes both together so an old directory reads as one list) but a
//   coordinator that disagrees with it is refused: two answers to "which model is the main
//   brain" is exactly the second source of truth this design forbids.
// * **Unknown is unknown.** A price field that was never stated stays absent — nothing here
//   writes a `0`, because `0` reads as "free" and unknown reads as "nobody said".
// * **Evidence or silence.** A measurement record without a task, a real attempt count and
//   at least one evidence reference is a sentence nobody can check, so it is refused rather
//   than stored.
//
// Every key set is closed: an unknown key inside `fishSchool`, a legacy role, `pricing` or an
// `evaluation` record is refused, so a typo cannot silently become a field the runtime ignores
// while the panel shows it as saved.

/// Duty templates a role may choose from (`kind`). `custom` roles pick a template **and** a
/// unique id; the four built-ins are the ones the directory ships with.
const FISH_ROLE_KINDS: &[&str] = &["coordinator", "executor", "planner", "reviewer", "custom"];
/// The keys of one role. `authorization`/`tools` are deliberately absent: a role carries a
/// duty, not a permission — permissions stay where they are (`harness.execution`).
const FISH_ROLE_KEYS: &[&str] = &[
    "roleId",
    "name",
    "kind",
    "modelRef",
    "enabled",
    "instructions",
];
const FISH_SCHOOL_KEYS: &[&str] = &["enabled", "roles"];
/// A pricing block may only carry these keys; a missing rate is *unknown*, not zero.
const PRICING_KEYS: &[&str] = &[
    "currency",
    "inputPerMillion",
    "outputPerMillion",
    "cachedInputPerMillion",
    "source",
    "effectiveAt",
];
/// The three per-million rates. At least one has to be stated, otherwise the block says
/// nothing while looking like a price.
const PRICING_RATES: &[&str] = &[
    "inputPerMillion",
    "outputPerMillion",
    "cachedInputPerMillion",
];
/// One measurement record: what was run, how often, what it produced, and where the evidence
/// lives. It is read-only product evidence, never an authorization.
const EVALUATION_KEYS: &[&str] = &[
    "suite",
    "version",
    "scope",
    "attempts",
    "successes",
    "tokens",
    "latencyMs",
    "cacheHits",
    "evidenceRefs",
    "measuredAt",
];
/// Longest accepted `roleId`. It is a selection key the coordinator names in `task.spawn`, so
/// it stays short, lowercase and machine-shaped.
const ROLE_ID_MAX_CHARS: usize = 40;

/// The document key that names the workspace identity.
///
/// It is the one restart-only path that is **not** judged by "did the value change": the
/// first save of a fresh profile writes it for the first time, and a process already running
/// in that workspace must not be told to restart for a save that changed nothing about it.
/// See [`workspace_identity_changes`].
const WORKSPACE_IDENTITY_PATH: &str = "workspace";

/// Keys of the **execution** document whose change only takes effect after a restart.
///
/// The declared search endpoint is read at launch and folded into the policy as an
/// endpoint grant (`pet_permission::EndpointGrant`), so a new endpoint cannot
/// retroactively authorize anything: it is recorded now and enforced from the next
/// start.
///
/// This list is about one namespace. The connections document has its own restart fact —
/// `connections[].authMode`, whose provider header is decided once at launch — and it is
/// judged by [`auth_mode_restarts`], not by a dotted path here: the field lives inside an
/// array, which a path lookup over objects cannot express, and comparing it needs the
/// connection identity rather than a value. It reaches the panel's catalogue through
/// [`CONNECTION_AUTH_MODE_PATH`] / [`restart_only_catalogue`].
const RESTART_ONLY_PATHS: &[&str] = &[
    "hostServices.webSearchEndpoint",
    "hostServices.webSearchEngine",
    // The workspace identity is a launch fact: `--workspace-id` is fixed for the life of
    // the process, and every memory row a turn writes is filed under it. A save that
    // repoints it therefore cannot take effect in this process — its identity, its memory
    // scope and its tool context keep the id they started with.
    //
    // It stays on this list (the panel's catalogue needs it, and a repoint *is* a restart
    // for a process that was told a different identity) but it is the one entry judged by
    // [`workspace_identity_changes`] rather than by a raw value comparison: otherwise
    // *writing the key for the first time* looks like a change.
    //
    // The registry (`workspaces`) is deliberately not on this list. Adding an entry for
    // another directory changes nothing about the workspace this process is in, and every
    // change to *this* workspace's entry has to move `workspace` with it — the validator
    // refuses a projection that disagrees with its entry.
    WORKSPACE_IDENTITY_PATH,
];

/// The one connection fact whose change only takes effect after a restart.
///
/// Named here because two readers use it: the judgement itself ([`auth_mode_restarts`]) and the
/// panel's catalogue (`restartOnlyPaths`), which renders "重启后生效" from the same list. A
/// restart-only field missing from that catalogue would be drawn as live.
const CONNECTION_AUTH_MODE_PATH: &str = "connections[].authMode";

// ---------------------------------------------------------------------------
// Errors, validation
// ---------------------------------------------------------------------------

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ValidationError {
    /// Dotted path into the document, so the panel can put the message next to the
    /// control instead of in a banner.
    pub path: String,
    pub code: String,
    pub message: String,
}

#[derive(Debug)]
pub enum ConfigError {
    UnknownNamespace(String),
    Invalid(Vec<ValidationError>),
    Store(pet_store::StoreError),
}

impl From<pet_store::StoreError> for ConfigError {
    fn from(error: pet_store::StoreError) -> ConfigError {
        ConfigError::Store(error)
    }
}

impl std::fmt::Display for ConfigError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            ConfigError::UnknownNamespace(namespace) => {
                write!(formatter, "unknown configuration namespace {namespace}")
            }
            ConfigError::Invalid(errors) => {
                let first = errors
                    .first()
                    .map(|error| format!("{}: {}", error.path, error.message))
                    .unwrap_or_else(|| "no detail".to_string());
                write!(
                    formatter,
                    "{} field(s) are invalid; first is {first}",
                    errors.len()
                )
            }
            ConfigError::Store(error) => write!(formatter, "{error}"),
        }
    }
}

impl std::error::Error for ConfigError {}

fn error(path: &str, code: &str, message: impl Into<String>) -> ValidationError {
    ValidationError {
        path: path.to_string(),
        code: code.to_string(),
        message: message.into(),
    }
}

// ---------------------------------------------------------------------------
// Requests and replies
// ---------------------------------------------------------------------------

/// What the caller knows about work in flight.
///
/// The service does not read the turn registry itself: whoever owns the runtime
/// states the fact, and the activation answer is a function of it. That keeps the
/// service testable without a running loop and keeps the "is a turn running"
/// question with the one component that can answer it.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct LiveState {
    pub turn_running: Option<String>,
}

impl LiveState {
    pub fn idle() -> LiveState {
        LiveState { turn_running: None }
    }

    pub fn turn_running(session_id: impl Into<String>) -> LiveState {
        LiveState {
            turn_running: Some(session_id.into()),
        }
    }

    fn busy(&self) -> bool {
        self.turn_running.is_some()
    }
}

#[derive(Clone, Debug, PartialEq)]
pub struct PatchRequest {
    pub namespace: String,
    /// The revision the caller read; `None` creates the namespace.
    pub expected_revision: Option<u64>,
    /// An RFC 7396 merge patch. `null` removes a key, so "forget this connection"
    /// is expressible without sending a whole document.
    pub patch: Value,
    pub mutation_id: String,
}

/// Which model a session (one pet, one window) is configured to use.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ModelRef {
    pub connection_id: String,
    pub model_id: String,
    pub protocol: String,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct FieldDifference {
    pub path: String,
    pub draft: Value,
    pub current: Value,
}

#[derive(Clone, Debug, PartialEq)]
pub struct Committed {
    pub namespace: String,
    pub revision: u64,
    pub document: Value,
    pub activation: Activation,
    /// True when this answer came from the ledger: the save already happened and
    /// the caller is seeing its original receipt again.
    pub replayed: bool,
    /// True only for a narrowing change, which takes effect immediately.
    pub revoke_immediate: bool,
    /// The stored policy generation after this save. A dispatcher that starts a
    /// side effect must read this and refuse work approved under an older one.
    pub policy_revision: u64,
    pub mutation_id: String,
}

#[derive(Clone, Debug, PartialEq)]
pub struct Conflict {
    pub namespace: String,
    pub current_revision: u64,
    pub current_document: Value,
    /// The caller's own document, handed back unchanged so the panel can keep
    /// showing what the user typed.
    pub draft: Value,
    pub differences: Vec<FieldDifference>,
}

#[derive(Clone, Debug, PartialEq)]
pub enum PatchReply {
    Committed(Committed),
    Conflict(Conflict),
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ConfigGetReply {
    pub namespace: String,
    pub revision: u64,
    pub document: Value,
    pub updated_at: String,
}

// ---------------------------------------------------------------------------
// The effective runtime snapshot
// ---------------------------------------------------------------------------

/// The snapshot itself lives in `pet-loop`, because the turn is what consumes it: the
/// `tools` array of each request and the capability section of the prompt are read from
/// this one object. Re-exported here so the panel's reader names the same type the turn
/// does — one definition, two readers.
pub use pet_loop::snapshot::{CapabilityFact, EffectiveRuntimeSnapshot, WithheldTool};

/// Everything the snapshot is built from that the service cannot look up itself.
pub struct RuntimeInputs<'a> {
    pub session_id: Option<String>,
    pub policy: &'a PolicyConfig,
    pub tools: &'a ToolRegistry,
    pub registry_revision: String,
    /// The model this process is really using, when it knows.
    pub live_model: Option<ModelRef>,
    pub limits: Value,
    pub host_services: Value,
}

// ---------------------------------------------------------------------------
// Legacy import
// ---------------------------------------------------------------------------

#[derive(Clone, Debug, PartialEq)]
pub struct LegacyValue {
    /// The key as the old configuration spelled it.
    pub key: String,
    pub value: Value,
    pub source: String,
}

#[derive(Clone, Debug, PartialEq)]
pub struct LegacySettings {
    pub migration_version: String,
    pub values: Vec<LegacyValue>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ImportRow {
    pub key: String,
    pub source: String,
    pub migration_version: String,
    /// `imported` / `ignored` / `diagnosed`.
    pub disposition: String,
    /// Where it landed in the new document, when it landed anywhere.
    pub path: String,
}

#[derive(Clone, Debug, PartialEq)]
pub struct ImportReport {
    pub already_imported: bool,
    pub revision: u64,
    pub imported: Vec<ImportRow>,
    /// Keys this build does not understand. Reported, never dropped: a user who set
    /// something the new chain ignores has to be able to see that.
    pub diagnosed: Vec<ImportRow>,
}

// ---------------------------------------------------------------------------
// The service
// ---------------------------------------------------------------------------

#[derive(Clone, Debug, Default)]
pub struct RuntimeFacts {
    pub connection_id: Option<String>,
    pub provider_id: Option<String>,
    /// The workspace identity this process was **started** with (`--workspace-id`).
    ///
    /// It is a fact of this process, not of the document: the store's newest document can
    /// name another workspace the moment someone saves, while this process keeps writing
    /// memory under the id its turn snapshot was built from. `None` (or an empty string)
    /// means the launch never stated one, and the document's value is the best answer there
    /// is — which is exactly what described a workspace before this field existed.
    pub workspace_id: Option<String>,
    /// The working **root** this process was started in (`--workspace`).
    ///
    /// The second half of the same launch fact. `policy.workspace_root` is read once at
    /// launch and the stored document can never move it (`StorePolicySource::policy_now`
    /// clones the launch policy and only folds tiers and denied tools onto it), so a save
    /// that moves `workspace.canonicalPath` describes a directory this process is *not*
    /// working in. Comparing the identity alone would call that save `applied`.
    /// `None` means the launch never stated one.
    pub workspace_root: Option<String>,
    /// How this process's own requests authenticate (`--auth-mode`), when it dials a model.
    ///
    /// The third launch fact of the same kind: `provider_and_target` resolves it once at
    /// launch and the provider it builds is never rebuilt, so the stored
    /// `connections[].authMode` can say `none` while this process keeps sending a bearer
    /// header. `None` means the launch assembled no provider at all (a scripted turn), which
    /// makes no claim about credentials for a document to contradict.
    pub auth_mode: Option<pet_providers::AuthMode>,
}

pub struct ConfigService {
    store: Store,
    runtime: RuntimeFacts,
    tool_names: Vec<String>,
}

impl ConfigService {
    pub const CONNECTIONS: &'static str = CONNECTIONS_NAMESPACE;
    pub const EXECUTION: &'static str = EXECUTION_NAMESPACE;

    pub fn new(store: Store) -> ConfigService {
        ConfigService {
            store,
            runtime: RuntimeFacts::default(),
            tool_names: Vec::new(),
        }
    }

    pub fn with_tool_names(mut self, tool_names: Vec<String>) -> Self {
        self.tool_names = tool_names;
        self
    }

    pub fn with_runtime(mut self, runtime: RuntimeFacts) -> Self {
        self.runtime = runtime;
        self
    }

    /// The panel's catalogue: which namespaces exist, what each field is called,
    /// where it belongs (`primary` first screen, `advanced` folded) and what it is
    /// called in words a user would search for.
    pub fn schema(&self) -> Value {
        json!({
            "schemaVersion": SCHEMA_VERSION,
            "protocols": SUPPORTED_PROTOCOLS,
            "activationValues": ["applied", "next_turn", "restart_required"],
            "migrationVersion": MIGRATION_VERSION,
            "namespaces": [
                {
                    "id": CONNECTIONS_NAMESPACE,
                    "title": "模型与连接",
                    "description": "用哪个服务商、哪个模型。密钥不进这份文档，只留一个引用。",
                    "fields": [
                        field("connections", "连接", "enum", "primary", &["服务商", "接口地址", "连接"]),
                        field("assistantModelRef", "默认模型", "enum", "primary", &["模型", "默认"]),
                        field("sessionModelRefs", "每个宠物的模型", "enum", "advanced", &["角色", "分别", "多宠物"]),
                    ],
                },
                {
                    "id": EXECUTION_NAMESPACE,
                    "title": "工作区与执行",
                    "description": "在哪干活、能做到哪一步、花多少预算。",
                    "fields": [
                        field("workspace", "工作区", "string", "primary", &["目录", "文件夹", "工作区"]),
                        field("execTier", "执行档", "enum", "primary", &["权限", "能不能执行", "跑命令"]),
                        field(
                            "execTierByWorkspace",
                            "每个工作区的执行档",
                            "enum",
                            "advanced",
                            &["工作区", "分别", "记一下"],
                        ),
                        field("approvalMode", "审批", "enum", "primary", &["要不要问", "确认"]),
                        field("budgets", "预算", "integer", "advanced", &["次数", "花费", "上限"]),
                        field("disabledTools", "禁用的工具", "list", "advanced", &["关掉", "工具"]),
                        field("hostServices", "宿主服务", "enum", "advanced", &["搜索", "联网"]),
                        field(
                            "taskChildren",
                            "子任务上限",
                            "integer",
                            "advanced",
                            &["子任务", "并行", "孩子"],
                        ),
                    ],
                },
            ],
            "restartOnlyPaths": restart_only_catalogue(),
            "execTiers": EXEC_TIERS,
            "approvalModes": APPROVAL_MODES,
        })
    }

    pub fn get(&self, namespace: &str) -> Result<Option<ConfigGetReply>, ConfigError> {
        ensure_namespace(namespace)?;
        Ok(self.store.config_get(namespace)?.map(|row| ConfigGetReply {
            namespace: row.namespace,
            revision: row.revision,
            document: row.document,
            updated_at: row.updated_at,
        }))
    }

    pub fn validate(&self, namespace: &str, document: &Value) -> Vec<ValidationError> {
        match namespace {
            CONNECTIONS_NAMESPACE => validate_connections(document),
            EXECUTION_NAMESPACE => validate_execution(document, &self.tool_names),
            _ => vec![error(
                "",
                "unknown_namespace",
                format!("{namespace} is not a configuration namespace"),
            )],
        }
    }

    /// One save. Either it commits, or the caller is told what won — never both and
    /// never a silent overwrite.
    pub fn patch(
        &self,
        request: PatchRequest,
        live: &LiveState,
    ) -> Result<PatchReply, ConfigError> {
        ensure_namespace(&request.namespace)?;
        ensure_mutation_id(&request.mutation_id)?;

        // The base is the document the caller says it read. Reading it here is not a
        // race: the CAS below decides, and if it succeeds the base *was* the current
        // revision.
        let current = self.store.config_get(&request.namespace)?;
        let base = current
            .as_ref()
            .map(|row| row.document.clone())
            .unwrap_or_else(|| json!({}));
        let candidate = merge_patch(&base, &request.patch);

        let fingerprint = json!({
            "namespace": request.namespace,
            "expectedRevision": request.expected_revision,
            "patch": request.patch,
            "schemaVersion": SCHEMA_VERSION,
        });

        // A replay is answered from the ledger even when the document changed since:
        // the caller is asking "what happened to *my* save", not "what is the value
        // now". Without this an invalid-document check would run against a document
        // the retry never meant to produce.
        let replay = self.store.config_mutation(&request.mutation_id)?;
        let errors = if replay.is_some() {
            Vec::new()
        } else {
            self.validate(&request.namespace, &candidate)
        };
        if !errors.is_empty() {
            return Err(ConfigError::Invalid(errors));
        }

        // Whether *this save* restates the workspace: the panel and the first save do, a
        // mode-bit save does not (unless the document had no workspace to begin with, in
        // which case the required-field seeding adds it).
        let states_workspace = request
            .patch
            .get(WORKSPACE_IDENTITY_PATH)
            .map(|value| !value.is_null())
            .unwrap_or(false);
        let activation = activation_for(
            &request.namespace,
            &base,
            &candidate,
            live,
            WorkspaceFacts {
                running_id: self.runtime.workspace_id.as_deref(),
                running_root: self.runtime.workspace_root.as_deref(),
                states_workspace,
                running_connection: self.runtime.connection_id.as_deref(),
            },
        );
        let outcome = self.store.config_patch(ConfigPatchRequest {
            namespace: request.namespace.clone(),
            expected_revision: request.expected_revision,
            document: candidate.clone(),
            fingerprint,
            mutation_id: request.mutation_id.clone(),
            activation: activation.0,
        })?;

        match outcome {
            ConfigPatchOutcome::Applied(row) => {
                self.audit_save(&row, &activation, false);
                Ok(PatchReply::Committed(Committed {
                    namespace: row.namespace,
                    revision: row.revision,
                    document: row.document,
                    activation: activation.0,
                    replayed: false,
                    revoke_immediate: activation.1,
                    policy_revision: row.revision,
                    mutation_id: request.mutation_id,
                }))
            }
            ConfigPatchOutcome::Replayed { record, document } => {
                Ok(PatchReply::Committed(Committed {
                    namespace: record.namespace,
                    revision: record.applied_revision,
                    document: document.document,
                    activation: record.activation,
                    replayed: true,
                    revoke_immediate: false,
                    policy_revision: record.applied_revision,
                    mutation_id: record.mutation_id,
                }))
            }
            ConfigPatchOutcome::Conflict {
                current_revision,
                current_document,
            } => Ok(PatchReply::Conflict(Conflict {
                namespace: request.namespace,
                current_revision,
                differences: differences("", &candidate, &current_document),
                current_document,
                draft: candidate,
            })),
        }
    }

    /// Which model one session should use: its own selection, else the assistant
    /// default. Never another pet's — two pets are two sessions of one profile, and a
    /// model choice is theirs, not the profile's.
    pub fn resolve_model(&self, session_id: Option<&str>) -> Result<Option<ModelRef>, ConfigError> {
        let Some(document) = self.store.config_get(CONNECTIONS_NAMESPACE)? else {
            return Ok(None);
        };
        Ok(resolve_model_ref(&document.document, session_id))
    }

    /// Builds the snapshot every consumer of "what may this turn do" reads.
    ///
    /// The facts assembled here are the ones only the service can look up — the stored
    /// documents and their revisions, the protocol, the capability statements probed for
    /// this model. The decision itself (which tools are offered, which are withheld and
    /// why) is taken by `pet_loop::snapshot`, the same call a turn makes, so the panel and
    /// the turn are two readers of one answer.
    ///
    /// The turn's own facts (mode, interactivity) are taken from [`TurnFacts::default`]
    /// here: a caller that has them — the running loop — uses
    /// [`ConfigService::describe_with_turn`] and gets the identical object it will run.
    pub fn describe(
        &self,
        inputs: &RuntimeInputs<'_>,
    ) -> Result<EffectiveRuntimeSnapshot, ConfigError> {
        self.describe_with_turn(inputs, pet_loop::TurnFacts::default())
    }

    /// The same snapshot, with the turn facts the caller really has.
    pub fn describe_with_turn(
        &self,
        inputs: &RuntimeInputs<'_>,
        turn: pet_loop::TurnFacts,
    ) -> Result<EffectiveRuntimeSnapshot, ConfigError> {
        let execution = self.store.config_get(EXECUTION_NAMESPACE)?;
        let connections = self.store.config_get(CONNECTIONS_NAMESPACE)?;
        let execution_document = execution
            .as_ref()
            .map(|row| row.document.clone())
            .unwrap_or_else(|| json!({}));
        let connections_document = connections
            .as_ref()
            .map(|row| row.document.clone())
            .unwrap_or_else(|| json!({}));

        let configured = resolve_model_ref(&connections_document, inputs.session_id.as_deref());
        let live = inputs.live_model.clone();
        let model_agrees = match (&configured, &live) {
            (Some(configured), Some(live)) => {
                (live.connection_id.is_empty() || configured.connection_id == live.connection_id)
                    && configured.model_id == live.model_id
                    && configured.protocol == live.protocol
            }
            // Nothing to disagree with: a process that never stated a model is not
            // making a claim the configuration can contradict.
            _ => true,
        };
        let effective = live.as_ref().or(configured.as_ref()).cloned();

        // 认证方式：**运行值**是启动事实（`--auth-mode` 在 `provider_and_target` 里解析一次，
        // 那次构造的 provider 之后再也不重建），**保存值**是那条连接文档里的一句话。两者不
        // 一致就是"面板存了 `none`、这一进程照旧发 `BEARER`"——那是关于凭据会不会外发的一句
        // 假话，所以它必须能从这里被看见，而不是只靠保存应答的 activation 去猜。
        let running_auth = self.runtime.auth_mode;
        let stated_auth = effective
            .as_ref()
            .filter(|model| !model.connection_id.is_empty())
            // The live model may not name its connection (`--connection-id` is optional, and
            // `model_agrees` treats an empty id as "any"). Then the configured connection is
            // the one whose saved mode is being compared — the same fallback, for the same
            // reason: a panel that saved a mode must hear about it.
            .or(configured.as_ref())
            .and_then(|model| {
                connection_entry(&connections_document, &model.connection_id)
                    .and_then(Value::as_object)
            })
            .map(pet_providers::auth_mode_of_connection);
        let auth_agrees = match (running_auth, stated_auth) {
            (Some(running), Some(Ok(stated))) => running == stated,
            // 文档写了一个本版读不懂的拼写：它没有说出任何能与运行值相符的方式。
            (Some(_), Some(Err(_))) => false,
            // 没有 provider 的启动（`--script`）与"文档里没有这条连接"都不构成一句可被推翻的
            // 声明 —— 与 `model_agrees_with_configuration` 同一条口径。
            _ => true,
        };

        let assemble = pet_loop::snapshot::RuntimeInputs {
            session_id: inputs.session_id.clone(),
            policy: inputs.policy,
            turn,
            tools: inputs.tools,
            registry_revision: Some(inputs.registry_revision.clone()),
            provider_id: self
                .runtime
                .provider_id
                .clone()
                .or_else(|| effective.as_ref().map(|model| model.connection_id.clone())),
            model_id: effective.as_ref().map(|model| model.model_id.clone()),
            protocol: effective.as_ref().map(|model| model.protocol.clone()),
            auth_mode: running_auth.map(|mode| mode.as_str().to_string()),
            auth_mode_agrees_with_configuration: auth_agrees,
            config_revision: execution.as_ref().map(|row| row.revision).unwrap_or(0),
            connections_revision: connections.as_ref().map(|row| row.revision).unwrap_or(0),
            approval_mode: execution_document
                .get("approvalMode")
                .and_then(Value::as_str)
                .unwrap_or("ask")
                .to_string(),
            // Project rules use the exact launch id. An absent id leaves the process
            // unbound, even if the document already names a workspace for a future launch.
            workspace_id: self.runtime.workspace_id.clone().unwrap_or_default(),
            limits: inputs.limits.clone(),
            budgets: execution_document
                .get("budgets")
                .cloned()
                .unwrap_or_else(|| json!({})),
            host_services: inputs.host_services.clone(),
            capability_facts: capability_facts(&connections_document, effective.as_ref()),
            model_agrees_with_configuration: model_agrees,
        };
        EffectiveRuntimeSnapshot::assemble(assemble)
            .map_err(|cause| ConfigError::Invalid(vec![error("", "unserializable", cause)]))
    }

    /// One-shot import of the keys the old chain used.
    ///
    /// Every imported key keeps the file it came from and the migration version, so
    /// "where did this value come from" is answerable later without reading the old
    /// file. Keys this build does not understand are reported, not dropped and not
    /// written. The caller's old files are never touched: this only writes the new
    /// documents.
    pub fn import_legacy(&self, legacy: &LegacySettings) -> Result<ImportReport, ConfigError> {
        let mut document: BTreeMap<String, Value> = BTreeMap::new();
        let mut imported: Vec<ImportRow> = Vec::new();
        let mut diagnosed: Vec<ImportRow> = Vec::new();

        let existing = self.store.config_get(EXECUTION_NAMESPACE)?;
        let base = existing
            .as_ref()
            .map(|row| row.document.clone())
            .unwrap_or_else(|| json!({}));
        if let Some(object) = base.as_object() {
            document.extend(object.clone());
        }
        let mut provenance: Vec<Value> = base
            .get("provenance")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default();

        for value in &legacy.values {
            let Some(translation) = translate_legacy(value) else {
                diagnosed.push(ImportRow {
                    key: value.key.clone(),
                    source: value.source.clone(),
                    migration_version: legacy.migration_version.clone(),
                    disposition: "diagnosed".to_string(),
                    path: String::new(),
                });
                continue;
            };
            for (path, assigned) in &translation {
                set_path(&mut document, path, assigned.clone());
            }
            imported.push(ImportRow {
                key: value.key.clone(),
                source: value.source.clone(),
                migration_version: legacy.migration_version.clone(),
                disposition: "imported".to_string(),
                path: translation
                    .iter()
                    .map(|(path, _)| path.clone())
                    .collect::<Vec<_>>()
                    .join(","),
            });
            provenance.push(json!({
                "key": value.key,
                "source": value.source,
                "migrationVersion": legacy.migration_version,
            }));
        }

        // An import that found nothing usable must not rewrite the document.
        if imported.is_empty() {
            return Ok(ImportReport {
                already_imported: true,
                revision: existing.as_ref().map(|row| row.revision).unwrap_or(0),
                imported,
                diagnosed,
            });
        }
        if !provenance.is_empty() {
            document.insert("provenance".to_string(), Value::Array(provenance));
        }
        // Two defaults, both of them the conservative reading of "the old file said
        // nothing": asking before acting, and not running commands unattended. A
        // default that widened anything would be the import granting a permission the
        // user never stated.
        document
            .entry("approvalMode".to_string())
            .or_insert_with(|| json!("ask"));
        document
            .entry("execTier".to_string())
            .or_insert_with(|| json!("read-only"));
        let candidate = Value::Object(document.into_iter().collect());
        let errors = self.validate(EXECUTION_NAMESPACE, &candidate);
        if !errors.is_empty() {
            return Err(ConfigError::Invalid(errors));
        }

        // Idempotent by construction: the mutation id is derived from *what was
        // imported*, so running the same import again replays instead of adding.
        let fingerprint = json!({
            "namespace": EXECUTION_NAMESPACE,
            "import": legacy.values.iter().map(|value| json!({
                "key": value.key,
                "value": value.value,
                "source": value.source,
            })).collect::<Vec<_>>(),
        });
        let mutation_id = format!(
            "mutation:legacy-import:{}",
            payload_digest(&fingerprint)
                .map(|digest| digest.trim_start_matches("sha256:").to_string())
                .unwrap_or_else(|_| "undigestable".to_string())
        );
        let outcome = self.store.config_patch(ConfigPatchRequest {
            namespace: EXECUTION_NAMESPACE.to_string(),
            expected_revision: Some(existing.as_ref().map(|row| row.revision).unwrap_or(0)),
            document: candidate,
            fingerprint,
            mutation_id,
            activation: Activation::NextTurn,
        })?;
        match outcome {
            ConfigPatchOutcome::Applied(row) => {
                self.audit_save(&row, &(Activation::NextTurn, false), false);
                Ok(ImportReport {
                    already_imported: false,
                    revision: row.revision,
                    imported,
                    diagnosed,
                })
            }
            ConfigPatchOutcome::Replayed { record, .. } => Ok(ImportReport {
                already_imported: true,
                revision: record.applied_revision,
                imported,
                diagnosed,
            }),
            // Somebody saved between the read and the write. Reporting "imported"
            // here would be a lie; the caller retries and gets the real answer.
            ConfigPatchOutcome::Conflict {
                current_revision, ..
            } => Err(ConfigError::Invalid(vec![error(
                "",
                "import_conflict",
                format!(
                    "configuration moved to revision {current_revision} while the legacy import \
                         was running; nothing was imported"
                ),
            )])),
        }
    }

    /// Writes the snapshot digest into the audit trail, together with the identity it
    /// describes. This is the record a later "what was the model told" question is
    /// answered from.
    ///
    /// The row is the same shape the loop writes for each model request
    /// (`stage: "describe"` here, `stage: "request"` there), so one query on one kind
    /// answers "which snapshot did the panel see" and "which snapshot did the request go
    /// out under" without two schemas to reconcile.
    pub fn record_snapshot(&self, snapshot: &EffectiveRuntimeSnapshot) -> Result<(), ConfigError> {
        self.store.audit(
            "runtime_snapshot",
            snapshot.audit_detail("describe", None, None),
        )?;
        Ok(())
    }

    fn audit_save(&self, row: &ConfigDocumentRow, activation: &(Activation, bool), replayed: bool) {
        // The audit is best-effort by design: a save that committed must not report
        // failure because the note about it could not be written.
        let _ = self.store.audit(
            "config_mutation",
            json!({
                "namespace": row.namespace,
                "revision": row.revision,
                "mutationId": row.last_mutation_id,
                "activation": activation.0.as_str(),
                "revokeImmediate": activation.1,
                "replayed": replayed,
            }),
        );
    }
}

fn field(name: &str, title: &str, kind: &str, disclosure: &str, aliases: &[&str]) -> Value {
    json!({
        "path": name,
        "title": title,
        "kind": kind,
        "disclosure": disclosure,
        "searchAliases": aliases,
    })
}

fn ensure_namespace(namespace: &str) -> Result<(), ConfigError> {
    match namespace {
        CONNECTIONS_NAMESPACE | EXECUTION_NAMESPACE => Ok(()),
        other => Err(ConfigError::UnknownNamespace(other.to_string())),
    }
}

fn ensure_mutation_id(mutation_id: &str) -> Result<(), ConfigError> {
    if mutation_id.trim().is_empty() {
        return Err(ConfigError::Invalid(vec![error(
            "mutationId",
            "missing",
            "a save must carry an id so a lost reply can be retried without applying twice",
        )]));
    }
    Ok(())
}

/// RFC 7396 merge patch: objects merge, `null` removes, everything else replaces.
fn merge_patch(base: &Value, patch: &Value) -> Value {
    let Some(patch_object) = patch.as_object() else {
        return patch.clone();
    };
    let mut merged = base.as_object().cloned().unwrap_or_default();
    for (key, value) in patch_object {
        if value.is_null() {
            merged.remove(key);
        } else {
            let next = match merged.get(key) {
                Some(existing) => merge_patch(existing, value),
                None => merge_patch(&Value::Null, value),
            };
            merged.insert(key.clone(), next);
        }
    }
    Value::Object(merged)
}

fn changed_paths(prefix: &str, before: &Value, after: &Value, out: &mut BTreeSet<String>) {
    match (before, after) {
        (Value::Object(left), Value::Object(right)) => {
            let keys: BTreeSet<&String> = left.keys().chain(right.keys()).collect();
            for key in keys {
                let next = if prefix.is_empty() {
                    key.clone()
                } else {
                    format!("{prefix}.{key}")
                };
                changed_paths(
                    &next,
                    left.get(key).unwrap_or(&Value::Null),
                    right.get(key).unwrap_or(&Value::Null),
                    out,
                );
            }
        }
        (left, right) if left == right => {}
        _ => {
            if !prefix.is_empty() {
                out.insert(prefix.to_string());
            }
        }
    }
}

fn differences(prefix: &str, draft: &Value, current: &Value) -> Vec<FieldDifference> {
    let mut paths = BTreeSet::new();
    changed_paths(prefix, current, draft, &mut paths);
    paths
        .into_iter()
        .map(|path| FieldDifference {
            path: path.clone(),
            draft: value_at(draft, &path).cloned().unwrap_or(Value::Null),
            current: value_at(current, &path).cloned().unwrap_or(Value::Null),
        })
        .collect()
}

fn value_at<'a>(document: &'a Value, path: &str) -> Option<&'a Value> {
    let mut cursor = document;
    for segment in path.split('.') {
        cursor = cursor.get(segment)?;
    }
    Some(cursor)
}

fn set_path(document: &mut BTreeMap<String, Value>, path: &str, value: Value) {
    let mut segments = path.split('.').peekable();
    let Some(first) = segments.next() else {
        return;
    };
    if segments.peek().is_none() {
        document.insert(first.to_string(), value);
        return;
    }
    let mut nested: BTreeMap<String, Value> = document
        .remove(first)
        .and_then(|existing| existing.as_object().cloned())
        .unwrap_or_default()
        .into_iter()
        .collect();
    set_path(&mut nested, &path[first.len() + 1..], value);
    document.insert(
        first.to_string(),
        Value::Object(nested.into_iter().collect()),
    );
}

fn exec_tier_rank(tier: &str) -> i32 {
    match tier {
        "read-only" => 0,
        "workspace" => 1,
        "host-auto" => 2,
        _ => -1,
    }
}

/// One workspace path, folded to the form two spellings of it can agree on.
///
/// Only two things are folded, and both are properties of the platform rather than of the
/// user's intent: the separator (`/` and `\` name the same folder) and ASCII case (a
/// Windows path is case-insensitive). Trailing separators go too, because `D:/work/` and
/// `D:/work` are one directory. Nothing else is normalised — no prefix matching, no
/// dropping of `..`, no basename comparison: those would hand a tier to a folder the user
/// never chose, which is a permission widening built out of a convenience.
fn workspace_key(path: &str) -> String {
    let mut folded = path.replace('\\', "/").to_ascii_lowercase();
    while folded.len() > 1 && folded.ends_with('/') {
        folded.pop();
    }
    folded
}

/// The tier a document states for **this** workspace, in the order the plan fixed:
///
/// ```text
/// execTierByWorkspace[workspaceRoot]  →  execTier  →  (the launch statement, added by the caller)
/// ```
///
/// `None` means the document says nothing for this workspace, and the caller keeps whatever
/// it already had — which is the launch policy. Nothing is invented at the end of the chain:
/// a process nobody told a tier keeps `None`, exactly as it did before tiers existed.
///
/// The key is the workspace root **as this process knows it** (`PolicyConfig::workspace_root`,
/// canonicalised at launch). A workspace that is renamed or moved therefore starts from
/// `execTier` again; the old entry stays in the document, unused, rather than being guessed
/// at. That trade is registered in the plan (§7 U4) and is preferable to matching on a
/// directory's last segment.
///
/// A path has more than one spelling, and the lookup has to survive that (W14-CONFIG-WIRE):
/// this process canonicalises to `D:/work/project` while a Windows panel naturally saves
/// `D:\work\project`, and before the normalisation below the second one **never matched** —
/// the turn silently ran `execTier` instead, so a user who had just chosen the wide tier for
/// one folder kept the narrow one with no error anywhere. Separator and case are folded;
/// everything else stays a path comparison (a different directory, or one that merely shares
/// a prefix, is still not a match).
pub fn stated_tier(document: &Value, workspace_root: &str) -> Option<pet_permission::ExecTier> {
    let wanted = workspace_key(workspace_root);
    let per_workspace = document
        .get("execTierByWorkspace")
        .and_then(Value::as_object)
        .and_then(|map| {
            map.get(workspace_root).or_else(|| {
                // The normalised second look: same folder, other spelling. Windows paths
                // are case-insensitive and either separator is legal, so a key that differs
                // only in those two respects is the same place.
                map.iter().find_map(|(key, value)| {
                    if workspace_key(key) == wanted {
                        Some(value)
                    } else {
                        None
                    }
                })
            })
        })
        .and_then(Value::as_str)
        .and_then(pet_permission::ExecTier::parse);
    per_workspace.or_else(|| {
        document
            .get("execTier")
            .and_then(Value::as_str)
            .and_then(pet_permission::ExecTier::parse)
    })
}

fn budget_of(document: &Value) -> i64 {
    [
        "maxRequests",
        "maxInputTokens",
        "maxOutputTokens",
        "maxWallClockSeconds",
    ]
    .iter()
    .filter_map(|key| {
        document
            .get("budgets")
            .and_then(|budgets| budgets.get(*key))
    })
    .filter_map(Value::as_i64)
    .sum()
}

/// Whether this change takes something away.
///
/// Narrowing is the only change that may not wait for the next turn: a running turn
/// that keeps a permission the user just revoked is the defect this whole module
/// exists to prevent.
fn is_narrowing(namespace: &str, before: &Value, after: &Value) -> bool {
    if namespace != EXECUTION_NAMESPACE {
        return false;
    }
    let before_tier = before
        .get("execTier")
        .and_then(Value::as_str)
        .unwrap_or("workspace");
    let after_tier = after
        .get("execTier")
        .and_then(Value::as_str)
        .unwrap_or("workspace");
    if exec_tier_rank(after_tier) < exec_tier_rank(before_tier) {
        return true;
    }
    // A per-workspace entry is a tier too, so lowering one is the same revocation as
    // lowering `execTier` — the reach of *this* process is what the running turn keeps, and
    // a save that takes it away may not wait for the next turn (§3.6). Comparing every
    // workspace, not just this process's, is deliberate: this function is a pure document
    // comparison, and "one workspace lost reach" is narrowing whichever workspace it is.
    let before_map = before.get("execTierByWorkspace").and_then(Value::as_object);
    let after_map = after.get("execTierByWorkspace").and_then(Value::as_object);
    let mut workspaces: BTreeSet<&String> = BTreeSet::new();
    for map in [before_map, after_map].into_iter().flatten() {
        workspaces.extend(map.keys());
    }
    for workspace in workspaces {
        // No entry for a workspace means the document default (`execTier`) decides, which is
        // why the fallback is the other half of this same comparison and not a third value.
        let rank_in = |map: Option<&serde_json::Map<String, Value>>, default: &str| -> i32 {
            match map
                .and_then(|map| map.get(workspace))
                .and_then(Value::as_str)
            {
                Some(tier) => exec_tier_rank(tier),
                None => exec_tier_rank(default),
            }
        };
        if rank_in(after_map, after_tier) < rank_in(before_map, before_tier) {
            return true;
        }
    }
    let disabled_before = tool_names(before, "disabledTools");
    let disabled_after = tool_names(after, "disabledTools");
    if !disabled_after.is_subset(&disabled_before) {
        return true;
    }
    // Turning approval off is a widening; turning it back on is not a revocation of
    // a capability but it does make the product ask again, which the next turn owns.
    budget_of(after) < budget_of(before)
}

fn tool_names(document: &Value, key: &str) -> BTreeSet<String> {
    document
        .get(key)
        .and_then(Value::as_array)
        .map(|items| {
            items
                .iter()
                .filter_map(Value::as_str)
                .map(str::to_string)
                .collect()
        })
        .unwrap_or_default()
}

/// What an activation decision needs to know about the workspace.
///
/// The first two fields are the **launch facts** (frozen for the life of the process); the
/// third is about *this save* — whether it restates the workspace at all. That distinction is
/// what keeps one save's label from carrying the blame for a document that already disagreed
/// with the launch before the save happened.
///
/// `running_connection` is the other launch fact a connection save can contradict: the
/// connection this process was started on (`--connection-id`), whose authentication was
/// resolved once at launch.
#[derive(Clone, Copy)]
struct WorkspaceFacts<'a> {
    running_id: Option<&'a str>,
    running_root: Option<&'a str>,
    /// Does the request's patch carry a `workspace` key?
    states_workspace: bool,
    /// The connection this process dials (`--connection-id`), when the launch named one.
    running_connection: Option<&'a str>,
}

fn touches_restart_only(
    namespace: &str,
    before: &Value,
    after: &Value,
    facts: WorkspaceFacts<'_>,
) -> bool {
    match namespace {
        EXECUTION_NAMESPACE => {
            if workspace_identity_changes(before, after, facts) {
                return true;
            }
            RESTART_ONLY_PATHS
                .iter()
                .filter(|path| **path != WORKSPACE_IDENTITY_PATH)
                .any(|path| restart_value(before, path) != restart_value(after, path))
        }
        CONNECTIONS_NAMESPACE => auth_mode_restarts(before, after, facts.running_connection),
        _ => false,
    }
}

/// Every path the panel's catalogue calls restart-only.
///
/// The execution list plus the one connection fact ([`CONNECTION_AUTH_MODE_PATH`]): the panel
/// renders "重启后生效" from this list, so a restart-only field that is missing here would be
/// drawn as if it had taken effect — the exact lie the activation verdict refuses.
fn restart_only_catalogue() -> Vec<&'static str> {
    let mut paths: Vec<&'static str> = RESTART_ONLY_PATHS.to_vec();
    paths.push(CONNECTION_AUTH_MODE_PATH);
    paths
}

/// Whether this save changes a connection's **authentication** in a way this process cannot
/// follow.
///
/// `authMode` is a launch fact for the process that sends the requests: `provider_and_target`
/// resolves it once — from `--auth-mode`, which the product derives from this very document —
/// builds the provider there, and never rebuilds it. A save that flips the field therefore
/// leaves the running process sending (or withholding) the header it decided at launch, so
/// answering `applied` would be a lie about a credential travelling. Only a restart changes it.
///
/// The comparison is by **connection id and effective mode**, never by the raw key text:
///
/// * an absent field and an explicit `"bearer"` are one statement, so re-saving an old
///   connection changes nothing;
/// * when this process named its connection, exactly that connection is compared — a mode
///   changed on some other directory entry describes a connection this process never dials;
/// * when it named none, every id present on both sides is compared. A connection that only
///   appears in the new document is not a launch fact anybody is contradicting (a fresh
///   profile's first save writes them all), so it is not compared.
///
/// An unreadable spelling is compared by its own text: two different unreadable statements are
/// not "no change", and the validator refuses such a save before it lands.
fn auth_mode_restarts(before: &Value, after: &Value, running_connection: Option<&str>) -> bool {
    let modes = |document: &Value| -> BTreeMap<String, String> {
        document
            .get("connections")
            .and_then(Value::as_array)
            .map(|connections| {
                connections
                    .iter()
                    .filter_map(|connection| {
                        let object = connection.as_object()?;
                        let id = object.get("connectionId").and_then(Value::as_str)?;
                        let mode = pet_providers::auth_mode_of_connection(object)
                            .map(|mode| mode.as_str().to_string())
                            .unwrap_or_else(|stated| stated);
                        Some((id.to_string(), mode))
                    })
                    .collect()
            })
            .unwrap_or_default()
    };
    let before = modes(before);
    let after = modes(after);
    match running_connection
        .map(str::trim)
        .filter(|id| !id.is_empty())
    {
        // The connection this process dials, whether or not the save mentions it: a field
        // removed from under a running connection is as much a restart as one rewritten.
        Some(running) => {
            before.get(running).map(String::as_str).unwrap_or("bearer")
                != after.get(running).map(String::as_str).unwrap_or("bearer")
        }
        None => after
            .iter()
            .any(|(id, mode)| before.get(id).is_some_and(|old| old != mode)),
    }
}

/// The workspace a document names, as `(workspaceId, canonicalPath)`; `("", "")` when it
/// names none.
fn workspace_named(document: &Value) -> (&str, &str) {
    let workspace = document.get(WORKSPACE_IDENTITY_PATH);
    let field = |key: &str| {
        workspace
            .and_then(|workspace| workspace.get(key))
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
    };
    (field("workspaceId"), field("canonicalPath"))
}

/// Whether this save leaves the workspace **this process is running under** not in force.
///
/// A restart label answers one question: *will this process be doing what the document says
/// once the save lands?* The workspace half of that question is a pair, because both halves
/// are launch facts — `--workspace-id` fixes what memory rows are filed under and
/// `--workspace` fixes the root every tool resolves against (`policy.workspace_root` is
/// cloned from the launch policy and a stored document can never move it). Comparing only the
/// id calls "same workspace, new directory" applied, and then the panel says the move is in
/// force while tools keep working in the old tree.
///
/// The rules, in the order they apply:
///
/// * the save neither restates the workspace nor changes it → not this save's question. A
///   save about tiers cannot be blamed for a document that already disagreed with the launch;
/// * no launch fact (never told an id) → there is no active identity for the save to
///   contradict. A fresh profile can save its initial workspace without a restart label,
///   and the running process stays unbound;
/// * otherwise a restart is needed when either half disagrees with the launch: a different
///   identity (memory scope would not match) or a different root (tools would resolve in the
///   old tree). A save that restates the identity this process already holds — including a
///   directory move that keeps the id — is in force.
fn workspace_identity_changes(before: &Value, after: &Value, facts: WorkspaceFacts<'_>) -> bool {
    let before_named = workspace_named(before);
    let after_named = workspace_named(after);
    let changed = !same_workspace(after_named, before_named);
    if !changed && !facts.states_workspace {
        return false;
    }
    let Some(running_id) = facts.running_id.map(str::trim).filter(|id| !id.is_empty()) else {
        return false;
    };
    if after_named.0 != running_id {
        return true;
    }
    let Some(running_root) = facts
        .running_root
        .map(str::trim)
        .filter(|root| !root.is_empty())
    else {
        // Nothing was stated about the running root, so there is no root fact to contradict.
        return false;
    };
    !same_root(after_named.1, running_root)
}

fn same_workspace(left: (&str, &str), right: (&str, &str)) -> bool {
    left.0 == right.0 && same_root(left.1, right.1)
}

/// Two spellings of one directory are one directory.
///
/// `canonicalPath` is written from `display_path` and the launch root is folded through the
/// same function here, so a trailing separator or a backslash cannot turn one directory into
/// "a different root" and invent a restart.
fn same_root(left: &str, right: &str) -> bool {
    workspace_display_path(left) == workspace_display_path(right)
}

/// One restart-only field's value, with "nothing declared" spelled one way.
///
/// An absent key, an explicit `null` and the engine choice `none` all say "nothing
/// was declared"; comparing them as three different values would report a restart
/// for a save that changed nothing.
fn restart_value(document: &Value, path: &str) -> Value {
    match value_at(document, path) {
        None => Value::Null,
        Some(value) if value.is_null() => Value::Null,
        Some(value) if path == "hostServices.webSearchEngine" && value.as_str() == Some("none") => {
            Value::Null
        }
        Some(value) => value.clone(),
    }
}

fn persisted_rules_narrow(before: &Value, after: &Value, workspace: Option<&str>) -> bool {
    let effects = |document: &Value| {
        let mut effects = BTreeMap::new();
        for rule in applicable_permission_rules(document, workspace.unwrap_or_default()) {
            let (Some(tool), Some(effect)) = (rule["matcher"].as_str(), rule["effect"].as_str())
            else {
                continue;
            };
            // No explicit rule lies between an explicit allow and a mandatory ask.
            let rank = match effect {
                "allow" => 0,
                "ask" => 2,
                "deny" => 3,
                _ => continue,
            };
            effects
                .entry(tool.to_owned())
                .and_modify(|old: &mut u8| *old = (*old).max(rank))
                .or_insert(rank);
        }
        effects
    };
    let before = effects(before);
    let after = effects(after);
    before
        .keys()
        .chain(after.keys())
        .any(|tool| after.get(tool).copied().unwrap_or(1) > before.get(tool).copied().unwrap_or(1))
}

fn activation_for(
    namespace: &str,
    before: &Value,
    after: &Value,
    live: &LiveState,
    facts: WorkspaceFacts<'_>,
) -> (Activation, bool) {
    let narrowing = is_narrowing(namespace, before, after)
        || namespace == EXECUTION_NAMESPACE
            && persisted_rules_narrow(before, after, facts.running_id);
    // Restart-only is read first because the two answers are independent and one save can
    // be both: a save that moves the workspace and tightens a permission revokes now and
    // moves the identity later. Letting the narrowing branch answer `applied` would tell the
    // user their new workspace is in force while this process still runs, and writes, in the
    // old one. The revocation is not lost by that ordering — it travels as the second half
    // of the answer, which is what the dispatch reads.
    if touches_restart_only(namespace, before, after, facts) {
        return (Activation::RestartRequired, narrowing);
    }
    if narrowing {
        return (Activation::Applied, true);
    }
    if live.busy() {
        return (Activation::NextTurn, false);
    }
    (Activation::Applied, false)
}

fn resolve_model_ref(document: &Value, session_id: Option<&str>) -> Option<ModelRef> {
    if let Some(session_id) = session_id {
        if let Some(selected) = document
            .get("sessionModelRefs")
            .and_then(|refs| refs.get(session_id))
            .and_then(model_ref_from)
        {
            return Some(selected);
        }
    }
    document.get("assistantModelRef").and_then(model_ref_from)
}

fn model_ref_from(value: &Value) -> Option<ModelRef> {
    let connection_id = value.get("connectionId")?.as_str()?.to_string();
    let model_id = value.get("modelId")?.as_str()?.to_string();
    let protocol = value
        .get("protocol")
        .and_then(Value::as_str)
        .unwrap_or("openai_chat")
        .to_string();
    Some(ModelRef {
        connection_id,
        model_id,
        protocol,
    })
}

// ---------------------------------------------------------------------------
// The live policy the dispatch reads
// ---------------------------------------------------------------------------

/// The child cap a stored execution document states, if it states one.
///
/// `None` means "this document does not say", which is different from `0` ("no children"): the
/// caller's launch default applies, exactly as it did before the key existed.
pub fn stated_task_children(document: &Value) -> Option<usize> {
    let value = document.get("taskChildren")?.as_u64()?;
    Some((value as usize).min(MAX_PARALLEL_CHILDREN))
}

/// The child cap in force **now**: the stored `taskChildren` when a save stated one, else what
/// this process was launched with.
///
/// Read per spawn on purpose. A save takes effect on the next spawn, and a child that is already
/// running is never stopped by it — the cap is a gate in front of starting work, not a kill
/// switch. A store read that fails falls back to the launch value: a configuration we cannot
/// read must not silently become "no children".
pub fn configured_task_children(store: &Store, launch_default: usize) -> usize {
    store
        .config_get(EXECUTION_NAMESPACE)
        .ok()
        .flatten()
        .and_then(|row| stated_task_children(&row.document))
        .unwrap_or(launch_default.min(MAX_PARALLEL_CHILDREN))
}

// ---------------------------------------------------------------------------
// The turn wall clock the settings document states
// ---------------------------------------------------------------------------

/// Seconds of wall clock turned into milliseconds, checked.
///
/// The one conversion for this setting: `budgets.maxWallClockSeconds` is the panel's spelling
/// (seconds, because a settings file is read by people) and every turn deadline counts
/// milliseconds. The write entry asks the same question this reader asks, so a document can
/// never pass validation and then fail to convert at the turn.
fn wall_clock_ms(seconds: i64) -> Option<u64> {
    u64::try_from(seconds).ok()?.checked_mul(1_000)
}

/// The wall clock a stored execution document states, in **milliseconds**.
///
/// `None` means the document states no ceiling: the key is absent, `0`, negative, not a
/// whole number, or too large to convert. None of those is a number this build may turn into
/// a deadline, and this function never substitutes one for them. The build default an
/// unstated turn carries is [`pet_loop::DEFAULT_MAX_WALL_CLOCK_MS`], defined once in
/// `pet-loop` and deliberately **not** copied here — and it is a default, not a ceiling:
/// [`pet_loop::LoopConfig::wall_clock_limit_ms`] answers `None` until something states one.
pub fn stated_wall_clock_ms(document: &Value) -> Option<u64> {
    let seconds = document
        .get("budgets")
        .and_then(|budgets| budgets.get("maxWallClockSeconds"))
        .and_then(Value::as_i64)
        .filter(|seconds| *seconds > 0)?;
    wall_clock_ms(seconds)
}

/// The ceiling in force for a turn started **now**, when the document states one.
///
/// Read per turn rather than once at launch, for the same reason
/// [`configured_task_children`] is read per spawn: a save has to be able to bound the next
/// turn of a process that is already running. A store read that fails states nothing and the
/// launch value stands — a configuration we cannot read must not silently become "no
/// ceiling", and must not become a ceiling either.
pub fn configured_wall_clock_ms(store: &Store) -> Option<u64> {
    store
        .config_get(EXECUTION_NAMESPACE)
        .ok()
        .flatten()
        .and_then(|row| stated_wall_clock_ms(&row.document))
}

/// Folds a stated ceiling onto one turn's configuration, and reports whether it became that
/// turn's limit.
///
/// **An explicit statement wins.** `--max-wall-clock-ms` sets
/// [`pet_loop::LoopConfig::wall_clock_explicit`] at launch and a goal continuation states its
/// own remaining bound; both are statements about *this* turn, and a settings document may
/// not overrule either. Only a turn nobody stated a ceiling for takes the stored value — and
/// it takes it **as a statement** (`wall_clock_explicit = true`), because the loop reads a
/// bare number in `budget.max_wall_clock_ms` as the build's own default and never enforces it
/// ([`pet_loop::LoopConfig::wall_clock_limit_ms`]). Without that flag the document's number
/// would be a ceiling on paper only.
///
/// The turn already has its own copy of the configuration, so a save that lands while it runs
/// is read by the next turn (through [`configured_wall_clock_ms`]) and never rewrites a
/// deadline already in force.
pub fn apply_stated_wall_clock(config: &mut pet_loop::LoopConfig, stated_ms: Option<u64>) -> bool {
    if config.wall_clock_explicit {
        return false;
    }
    let Some(stated_ms) = stated_ms.filter(|milliseconds| *milliseconds > 0) else {
        return false;
    };
    config.budget.max_wall_clock_ms = stated_ms;
    config.wall_clock_explicit = true;
    true
}

/// The policy generation in force **now**, read from the stored execution document.
///
/// Plan D1 asks for two reads per tool call — one before dispatching, one before the side
/// effect starts — so that a save which takes a permission away refuses the call even when
/// a human approved it a moment earlier. This is the source those reads come from, and it
/// is deliberately **narrowing only**:
///
/// * the launch policy is the floor. `disabledTools` can add names to `denied_tools` and
///   `execTier` can lower the tier; neither can remove a launch denial or raise a tier,
///   because widening is what "takes effect next turn" means and a running turn must not
///   acquire new capability from a save that landed while it was working;
/// * the generation moves with the document revision, monotonically. An approval carries
///   the generation it was granted under, and `pet_permission::verify_execution` refuses an
///   approval whose generation is no longer the current one — that is what "an old approval
///   cannot cover a new revocation" is made of.
///
/// With no stored execution document this returns the launch policy unchanged, which is
/// exactly the behaviour a process nobody can reconfigure had before this existed.
pub struct StorePolicySource {
    store: Store,
    base: PolicyConfig,
    workspace_id: String,
    tool_names: Vec<String>,
}

impl StorePolicySource {
    pub fn new(
        store: Store,
        base: PolicyConfig,
        workspace_id: impl Into<String>,
        tool_names: Vec<String>,
    ) -> StorePolicySource {
        StorePolicySource {
            store,
            base,
            workspace_id: workspace_id.into(),
            tool_names,
        }
    }
}

impl StorePolicySource {
    pub(crate) fn validate_stored_rules(&self) -> Result<(), pet_store::StoreError> {
        if let Some(row) = self.store.config_get(EXECUTION_NAMESPACE)? {
            if let Some(issue) = permission_rule_errors(&row.document, &self.tool_names).first() {
                return Err(pet_store::StoreError::IllegalState(format!(
                    "{}: {}",
                    issue.path, issue.message
                )));
            }
        }
        Ok(())
    }
}

impl pet_loop::LivePolicy for StorePolicySource {
    /// Reloads one committed revision at each policy read. An in-flight turn keeps its
    /// advertised tool set, but dispatch consults the newest rules for those tools. This
    /// makes revocations visible without a file watcher or a second source of policy.
    /// `execTier` retains its legacy override semantics; named denials and launch hard
    /// guards are not removed by persisted rules.
    fn policy_now(&self) -> PolicyConfig {
        let row = match self.store.config_get(EXECUTION_NAMESPACE) {
            Ok(Some(row)) => row,
            Ok(None) => return self.base.clone(),
            Err(error) => {
                let mut policy = self.base.clone();
                policy.capability_declaration_error = Some(error.to_string());
                return policy;
            }
        };
        let mut policy = self.base.clone();
        // The generation moves with the document, monotonically, so an approval granted
        // under an earlier save cannot authorize a side effect started under this one.
        policy.permission_revision = self.base.permission_revision.saturating_add(row.revision);
        if let Some(stated) = stated_tier(&row.document, &self.base.workspace_root) {
            policy.exec_tier = Some(stated);
            // The compatibility flag is the other spelling of `workspace`; leaving it set
            // next to a stricter tier would make `exec_tier_now` and a reader of the flag
            // disagree. The fold prefers `exec_tier`, and clearing the flag keeps the two
            // spellings saying one thing.
            if stated != pet_permission::ExecTier::Workspace {
                policy.allow_interpreters = false;
            }
        }
        if let Some(names) = row.document.get("disabledTools").and_then(Value::as_array) {
            for name in names.iter().filter_map(Value::as_str) {
                if !policy.denied_tools.iter().any(|known| known == name) {
                    policy.denied_tools.push(name.to_string());
                }
            }
        }
        apply_persisted_permission_rules(
            &mut policy,
            &row.document,
            &self.workspace_id,
            Some(&self.tool_names),
        );
        policy
    }
}

/// One connection entry of the connections document, by id.
///
/// The one lookup: the capability facts and the describe snapshot's authentication fact both
/// ask it, so a panel and a turn cannot read two different entries as "this connection".
fn connection_entry<'a>(document: &'a Value, connection_id: &str) -> Option<&'a Value> {
    document
        .get("connections")
        .and_then(Value::as_array)
        .and_then(|connections| {
            connections.iter().find(|connection| {
                connection.get("connectionId").and_then(Value::as_str) == Some(connection_id)
            })
        })
}

fn capability_facts(document: &Value, model: Option<&ModelRef>) -> Vec<CapabilityFact> {
    let Some(model) = model else {
        return Vec::new();
    };
    let entry = connection_entry(document, &model.connection_id)
        .and_then(|connection| connection.get("models"))
        .and_then(Value::as_array)
        .and_then(|models| {
            models.iter().find(|entry| {
                entry.get("id").and_then(Value::as_str) == Some(model.model_id.as_str())
            })
        });
    let Some(entry) = entry else {
        return Vec::new();
    };
    let Some(facts) = entry.get("facts").and_then(Value::as_object) else {
        return Vec::new();
    };
    let mut out = Vec::new();
    for (name, fact) in facts {
        let state = fact
            .get("state")
            .and_then(Value::as_str)
            .or_else(|| {
                // A window fact states a value rather than a tri-state; "unknown" is
                // the honest reading of a null, and a number is a user statement, not
                // a probe result.
                if fact.get("value").is_some() {
                    Some(match fact.get("value") {
                        Some(Value::Null) | None => "unknown",
                        _ => "supported",
                    })
                } else {
                    None
                }
            })
            .unwrap_or("unknown")
            .to_string();
        let source = fact
            .get("source")
            .and_then(Value::as_str)
            .unwrap_or("absent")
            .to_string();
        out.push(CapabilityFact {
            name: name.clone(),
            state,
            source,
        });
    }
    out.sort_by(|left, right| left.name.cmp(&right.name));
    out
}

// ---------------------------------------------------------------------------
// Validation
// ---------------------------------------------------------------------------

/// A `roleId` is the key the coordinator names when it picks a role, so it has to be
/// machine-shaped: lowercase ascii, digits, `-`/`_`/`.`/`:` for namespacing, and it may not
/// start with punctuation (a leading `-` reads as a flag in every CLI that will ever print
/// it).
fn role_id_is_well_formed(text: &str) -> bool {
    let mut characters = text.chars();
    let Some(first) = characters.next() else {
        return false;
    };
    if !(first.is_ascii_lowercase() || first.is_ascii_digit()) {
        return false;
    }
    text.chars().count() <= ROLE_ID_MAX_CHARS
        && text.chars().all(|character| {
            character.is_ascii_lowercase()
                || character.is_ascii_digit()
                || matches!(character, '-' | '_' | '.' | ':')
        })
}

/// `pricing` on one model: optional, closed, and "unstated" is not "zero".
///
/// A block that states no rate is refused: the panel reads the presence of `pricing` as
/// "somebody told us what this costs", and a block that only carries a currency would make
/// that read false. Individual rates may be absent — those stay unknown upstream.
fn validate_model_pricing(model: &Value, path: &str, errors: &mut Vec<ValidationError>) {
    let Some(pricing) = model.get("pricing") else {
        return;
    };
    if pricing.is_null() {
        return;
    }
    let Some(pricing) = pricing.as_object() else {
        errors.push(error(
            &format!("{path}.pricing"),
            "type",
            "pricing must be an object (leave it out when the price is unknown)",
        ));
        return;
    };
    for key in pricing.keys() {
        if !PRICING_KEYS.contains(&key.as_str()) {
            errors.push(error(
                &format!("{path}.pricing.{key}"),
                "unknown_field",
                format!("{key} is not part of a model price block"),
            ));
        }
    }
    let mut stated_rate = false;
    for rate in PRICING_RATES {
        let Some(value) = pricing.get(*rate) else {
            continue;
        };
        // An explicit `null` is the same statement as leaving the key out: nobody knows.
        // Turning it into an error would teach callers to write `0` instead.
        if value.is_null() {
            continue;
        }
        stated_rate = true;
        match value.as_f64() {
            Some(amount) if amount >= 0.0 => {}
            Some(_) => errors.push(error(
                &format!("{path}.pricing.{rate}"),
                "range",
                "a price is a non-negative amount per million tokens; a negative one is not \
                 a discount, it is a typo",
            )),
            None => errors.push(error(
                &format!("{path}.pricing.{rate}"),
                "type",
                "a price is a number (per million tokens), not text",
            )),
        }
    }
    if !stated_rate {
        errors.push(error(
            &format!("{path}.pricing"),
            "missing",
            "a price block has to state at least one rate; if the price is unknown, leave \
             pricing out instead of writing an empty one",
        ));
        return;
    }
    // A price nobody can trace is not evidence: currency, source and date are what make the
    // number checkable later.
    for key in ["currency", "source", "effectiveAt"] {
        match pricing.get(key).and_then(Value::as_str) {
            Some(text) if !text.trim().is_empty() => {}
            Some(_) => errors.push(error(
                &format!("{path}.pricing.{key}"),
                "empty",
                "a stated price needs this to be readable",
            )),
            None => errors.push(error(
                &format!("{path}.pricing.{key}"),
                "missing",
                "a stated price needs a currency, a source and the date it was effective",
            )),
        }
    }
}

/// One non-negative whole number that a record may carry (`tokens`/`latencyMs`/`cacheHits`).
/// Absent means unknown and stays absent; `0` is a real observation only when it was stated.
fn optional_count(
    record: &serde_json::Map<String, Value>,
    key: &str,
    path: &str,
    errors: &mut Vec<ValidationError>,
) -> Option<i64> {
    let value = record.get(key)?;
    if value.is_null() {
        return None;
    }
    match value.as_i64() {
        Some(count) if count >= 0 => Some(count),
        Some(_) => {
            errors.push(error(
                &format!("{path}.{key}"),
                "range",
                "a count cannot be negative; leave it out when it was not measured",
            ));
            None
        }
        None => {
            errors.push(error(
                &format!("{path}.{key}"),
                "type",
                "a count is a whole number",
            ));
            None
        }
    }
}

/// `evaluation[]` on one model: read-only measurement records.
///
/// What makes a record checkable is the task, the attempt count and the evidence: without
/// those three it is an opinion with numbers attached. `successes > attempts` is impossible,
/// and `attempts: 0` measured nothing at all (it is not "0% pass rate").
fn validate_model_evaluation(model: &Value, path: &str, errors: &mut Vec<ValidationError>) {
    let Some(records) = model.get("evaluation") else {
        return;
    };
    if records.is_null() {
        return;
    }
    let Some(records) = records.as_array() else {
        errors.push(error(
            &format!("{path}.evaluation"),
            "type",
            "evaluation is a list of measurement records",
        ));
        return;
    };
    for (index, record) in records.iter().enumerate() {
        let record_path = format!("{path}.evaluation[{index}]");
        let Some(record) = record.as_object() else {
            errors.push(error(
                &record_path,
                "type",
                "a measurement record must be an object",
            ));
            continue;
        };
        for key in record.keys() {
            if !EVALUATION_KEYS.contains(&key.as_str()) {
                errors.push(error(
                    &format!("{record_path}.{key}"),
                    "unknown_field",
                    format!("{key} is not part of a measurement record"),
                ));
            }
        }
        for key in ["suite", "version", "scope", "measuredAt"] {
            match record.get(key).and_then(Value::as_str) {
                Some(text) if !text.trim().is_empty() => {}
                Some(_) => errors.push(error(
                    &format!("{record_path}.{key}"),
                    "missing",
                    "an empty value is not a fact; fill it in or leave the record out",
                )),
                None => errors.push(error(
                    &format!("{record_path}.{key}"),
                    "missing",
                    "a measurement record needs the task, its version, its scope and when it \
                     was measured",
                )),
            }
        }
        let attempts = match record.get("attempts") {
            Some(value) => match value.as_i64() {
                Some(count) if count >= 1 => Some(count),
                Some(_) => {
                    errors.push(error(
                        &format!("{record_path}.attempts"),
                        "range",
                        "a record needs at least one attempt; zero attempts measured nothing",
                    ));
                    None
                }
                None => {
                    errors.push(error(
                        &format!("{record_path}.attempts"),
                        "type",
                        "attempts is a whole number",
                    ));
                    None
                }
            },
            None => {
                errors.push(error(
                    &format!("{record_path}.attempts"),
                    "missing",
                    "a record without a number of attempts cannot be read as a rate",
                ));
                None
            }
        };
        let successes = match record.get("successes") {
            Some(value) => match value.as_i64() {
                Some(count) if count >= 0 => Some(count),
                Some(_) => {
                    errors.push(error(
                        &format!("{record_path}.successes"),
                        "range",
                        "successes cannot be negative",
                    ));
                    None
                }
                None => {
                    errors.push(error(
                        &format!("{record_path}.successes"),
                        "type",
                        "successes is a whole number",
                    ));
                    None
                }
            },
            None => {
                errors.push(error(
                    &format!("{record_path}.successes"),
                    "missing",
                    "a record needs its successes so the rate can be read honestly",
                ));
                None
            }
        };
        if let (Some(attempts), Some(successes)) = (attempts, successes) {
            if successes > attempts {
                errors.push(error(
                    &format!("{record_path}.successes"),
                    "range",
                    "more successes than attempts is not a better score, it is a bad record",
                ));
            }
        }
        for key in ["tokens", "latencyMs", "cacheHits"] {
            optional_count(record, key, &record_path, errors);
        }
        match record.get("evidenceRefs") {
            Some(Value::Array(items)) if !items.is_empty() => {
                for (position, item) in items.iter().enumerate() {
                    match item.as_str() {
                        Some(text) if !text.trim().is_empty() => {}
                        _ => errors.push(error(
                            &format!("{record_path}.evidenceRefs[{position}]"),
                            "empty",
                            "an evidence reference is a path to something a reader can open",
                        )),
                    }
                }
            }
            Some(Value::Array(_)) => errors.push(error(
                &format!("{record_path}.evidenceRefs"),
                "missing",
                "a measurement record without evidence is an unverifiable claim",
            )),
            Some(_) => errors.push(error(
                &format!("{record_path}.evidenceRefs"),
                "type",
                "evidenceRefs is a list of evidence paths",
            )),
            None => errors.push(error(
                &format!("{record_path}.evidenceRefs"),
                "missing",
                "a measurement record without evidence is an unverifiable claim",
            )),
        }
    }
}

/// `fishSchool` on the connections document: the switch and any legacy role directory.
///
/// The switch alone (`{"enabled": bool}`) is the active contract; `roles[]` stays readable for
/// old documents and is validated with the same closed shape, but it no longer drives dispatch.
/// `check_ref` is the same closure the rest of the document uses for model references, so a
/// legacy role can only name a connection/model pair that already exists in the directory this
/// save writes — no role invents a model, and no file name alone selects one.
fn validate_fish_school(
    value: &Value,
    assistant: Option<&Value>,
    protocols_by_connection: &BTreeMap<String, String>,
    check_ref: &dyn Fn(&Value, &str, &mut Vec<ValidationError>),
) -> Vec<ValidationError> {
    let mut errors = Vec::new();
    if value.is_null() {
        return errors;
    }
    let Some(school) = value.as_object() else {
        errors.push(error(
            "fishSchool",
            "type",
            "fishSchool must be an object (leave it out to keep the school off)",
        ));
        return errors;
    };
    for key in school.keys() {
        if !FISH_SCHOOL_KEYS.contains(&key.as_str()) {
            errors.push(error(
                &format!("fishSchool.{key}"),
                "unknown_field",
                format!("{key} is not part of fishSchool"),
            ));
        }
    }
    match school.get("enabled") {
        None | Some(Value::Null) => {}
        Some(Value::Bool(_)) => {}
        Some(_) => errors.push(error(
            "fishSchool.enabled",
            "type",
            "enabled is a boolean; anything else would make \"off\" ambiguous",
        )),
    }
    let roles = match school.get("roles") {
        None | Some(Value::Null) => return errors,
        Some(Value::Array(roles)) => roles,
        Some(_) => {
            errors.push(error(
                "fishSchool.roles",
                "type",
                "roles is a list of role entries",
            ));
            return errors;
        }
    };

    let assistant_pair = assistant.and_then(|reference| {
        let reference = reference.as_object()?;
        Some((
            reference.get("connectionId")?.as_str()?.to_string(),
            reference.get("modelId")?.as_str()?.to_string(),
        ))
    });
    let mut seen_ids: BTreeSet<String> = BTreeSet::new();
    let mut coordinators = 0usize;
    for (index, entry) in roles.iter().enumerate() {
        let path = format!("fishSchool.roles[{index}]");
        let Some(role) = entry.as_object() else {
            errors.push(error(&path, "type", "a role must be an object"));
            continue;
        };
        for key in role.keys() {
            if !FISH_ROLE_KEYS.contains(&key.as_str()) {
                errors.push(error(
                    &format!("{path}.{key}"),
                    "unknown_field",
                    format!(
                        "{key} is not part of a role; a role carries a duty, not its own \
                         permissions or tool grants"
                    ),
                ));
            }
        }
        let role_id = role.get("roleId").and_then(Value::as_str).unwrap_or("");
        if role_id.is_empty() {
            errors.push(error(
                &format!("{path}.roleId"),
                "missing",
                "a role needs a stable id: it is how the coordinator names it",
            ));
        } else if !role_id_is_well_formed(role_id) {
            errors.push(error(
                &format!("{path}.roleId"),
                "format",
                format!(
                    "a role id is up to {ROLE_ID_MAX_CHARS} lowercase letters, digits or \
                     - _ . : and starts with a letter or digit (got {role_id:?})"
                ),
            ));
        } else if !seen_ids.insert(role_id.to_string()) {
            errors.push(error(
                &format!("{path}.roleId"),
                "duplicate",
                "two roles cannot share one id: picking one would pick both",
            ));
        }
        match role.get("name").and_then(Value::as_str) {
            Some(name) if !name.trim().is_empty() => {}
            _ => errors.push(error(
                &format!("{path}.name"),
                "missing",
                "a role needs the name a user will read in the directory",
            )),
        }
        let kind = role.get("kind").and_then(Value::as_str).unwrap_or("");
        match kind {
            "" => errors.push(error(
                &format!("{path}.kind"),
                "missing",
                "a role needs one duty template",
            )),
            other if !FISH_ROLE_KINDS.contains(&other) => errors.push(error(
                &format!("{path}.kind"),
                "enum",
                format!(
                    "{other} is not a duty template; expected one of {}",
                    FISH_ROLE_KINDS.join(", ")
                ),
            )),
            other => {
                if other == "coordinator" {
                    coordinators += 1;
                    if coordinators > 1 {
                        errors.push(error(
                            &format!("{path}.kind"),
                            "duplicate",
                            "the school has one main brain; a second coordinator is a second \
                             answer to \"who is in charge\"",
                        ));
                    }
                }
            }
        }
        match role.get("enabled") {
            None | Some(Value::Null) | Some(Value::Bool(_)) => {}
            Some(_) => errors.push(error(
                &format!("{path}.enabled"),
                "type",
                "enabled is a boolean",
            )),
        }
        match role.get("instructions") {
            None | Some(Value::Null) => {}
            Some(Value::String(_)) => {}
            Some(_) => errors.push(error(
                &format!("{path}.instructions"),
                "type",
                "instructions is free text",
            )),
        }
        match role.get("modelRef") {
            // A role with no model yet is a real state, not an error: the panel shows it as
            // unconfigured and the coordinator follows `assistantModelRef` by itself.
            None | Some(Value::Null) => {}
            Some(reference) => {
                check_ref(reference, &format!("{path}.modelRef"), &mut errors);
                match reference
                    .as_object()
                    .and_then(|reference| reference.get("protocol"))
                {
                    None | Some(Value::Null) => {}
                    Some(Value::String(protocol)) if protocol.is_empty() => {}
                    Some(Value::String(_)) => {}
                    Some(_) => errors.push(error(
                        &format!("{path}.modelRef.protocol"),
                        "type",
                        "protocol is the wire name (openai_chat, …), not a nested object",
                    )),
                }
                if let Some(protocol) = reference
                    .as_object()
                    .and_then(|reference| reference.get("protocol"))
                    .and_then(Value::as_str)
                    .filter(|protocol| !protocol.is_empty())
                {
                    if !SUPPORTED_PROTOCOLS.contains(&protocol) {
                        errors.push(error(
                            &format!("{path}.modelRef.protocol"),
                            "unsupported",
                            format!(
                                "{protocol} has no adapter in this build; expected one of {}",
                                SUPPORTED_PROTOCOLS.join(", ")
                            ),
                        ));
                    } else {
                        let stated = reference
                            .as_object()
                            .and_then(|reference| reference.get("connectionId"))
                            .and_then(Value::as_str)
                            .unwrap_or("");
                        if let Some(known) = protocols_by_connection.get(stated) {
                            if known != protocol {
                                errors.push(error(
                                    &format!("{path}.modelRef.protocol"),
                                    "protocol_mismatch",
                                    format!(
                                        "{stated} speaks {known}, not {protocol}; a role cannot \
                                         claim a wire its connection does not speak"
                                    ),
                                ));
                            }
                        }
                    }
                }
                if kind == "coordinator" {
                    let pair = reference.as_object().map(|reference| {
                        (
                            reference
                                .get("connectionId")
                                .and_then(Value::as_str)
                                .unwrap_or("")
                                .to_string(),
                            reference
                                .get("modelId")
                                .and_then(Value::as_str)
                                .unwrap_or("")
                                .to_string(),
                        )
                    });
                    match (&assistant_pair, &pair) {
                        (Some(assistant), Some(pair)) if assistant == pair => {}
                        _ => errors.push(error(
                            &format!("{path}.modelRef"),
                            "coordinator_mismatch",
                            "the coordinator runs on assistantModelRef; a different model here \
                             would be a second main-model truth. Choose the main model in the \
                             model page and the school follows it",
                        )),
                    }
                }
            }
        }
    }
    errors
}

fn validate_connections(document: &Value) -> Vec<ValidationError> {
    let mut errors = Vec::new();
    let Some(object) = document.as_object() else {
        return vec![error(
            "",
            "type",
            "the connections document must be an object",
        )];
    };
    let known = [
        "connections",
        "assistantModelRef",
        "sessionModelRefs",
        "fishSchool",
        "provenance",
    ];
    for key in object.keys() {
        if !known.contains(&key.as_str()) {
            errors.push(error(
                key,
                "unknown_field",
                format!("{key} is not part of {CONNECTIONS_NAMESPACE} v1"),
            ));
        }
    }

    let mut connection_ids: BTreeSet<String> = BTreeSet::new();
    let mut models_by_connection: BTreeMap<String, BTreeSet<String>> = BTreeMap::new();
    // A role's `modelRef` may restate the wire it expects; the connection's own protocol is
    // the authority, so the pair is kept here for that one comparison.
    let mut protocols_by_connection: BTreeMap<String, String> = BTreeMap::new();
    match object.get("connections") {
        Some(Value::Array(connections)) => {
            for (index, connection) in connections.iter().enumerate() {
                let path = format!("connections[{index}]");
                let Some(connection) = connection.as_object() else {
                    errors.push(error(&path, "type", "a connection must be an object"));
                    continue;
                };
                let id = connection
                    .get("connectionId")
                    .and_then(Value::as_str)
                    .unwrap_or("");
                if id.is_empty() {
                    errors.push(error(
                        &format!("{path}.connectionId"),
                        "missing",
                        "a connection needs a stable id",
                    ));
                } else if !connection_ids.insert(id.to_string()) {
                    errors.push(error(
                        &format!("{path}.connectionId"),
                        "duplicate",
                        "two connections cannot share one id",
                    ));
                }
                match connection.get("protocol").and_then(Value::as_str) {
                    Some(protocol) if SUPPORTED_PROTOCOLS.contains(&protocol) => {}
                    Some(protocol) => errors.push(error(
                        &format!("{path}.protocol"),
                        "unsupported",
                        format!(
                            "{protocol} has no adapter in this build; only {} can be saved \
                             (a protocol is offered once it can be encoded and tested)",
                            SUPPORTED_PROTOCOLS.join(", ")
                        ),
                    )),
                    None => errors.push(error(
                        &format!("{path}.protocol"),
                        "missing",
                        "choose the protocol this connection speaks",
                    )),
                }
                match connection.get("baseUrl").and_then(Value::as_str) {
                    Some(url) if url.starts_with("https://") || url.starts_with("http://") => {}
                    Some(_) => errors.push(error(
                        &format!("{path}.baseUrl"),
                        "scheme",
                        "the endpoint must be an http(s) URL",
                    )),
                    None => errors.push(error(
                        &format!("{path}.baseUrl"),
                        "missing",
                        "the endpoint is required",
                    )),
                }
                // `authMode`: how this connection's requests prove who they are. The reading
                // rule is `pet_providers::auth_mode_of_connection` — the same one the provider
                // factory and the describe snapshot ask — so absent is `bearer` (literally what
                // every document saved before the field existed meant) and a stated value must
                // be a spelling. This validator writes nothing, so an old document reads back
                // byte for byte (the same rule `fishSchool` follows).
                //
                // Two refusals, neither of them rounded into something that looks like a
                // decision:
                // * a spelling nobody knows, the empty string included. Reading a typo as
                //   `bearer` sends a credential the user asked not to send; reading it as
                //   `none` stops sending one they need.
                // * `none` on a protocol whose adapter has no such switch, judged by
                //   `AuthMode::honoured_by` — the same call the factory and the launch make, so
                //   a saved switch can never be one the launch quietly drops.
                match pet_providers::auth_mode_of_connection(connection) {
                    Ok(mode) => {
                        let protocol = connection
                            .get("protocol")
                            .and_then(Value::as_str)
                            .unwrap_or("");
                        if !mode.honoured_by(protocol) {
                            errors.push(error(
                                &format!("{path}.authMode"),
                                "unsupported",
                                format!(
                                    "`{}` is implemented by the {} adapters alone, because \
                                     those are the wires a local engine speaks; `{protocol}` \
                                     always sends its own credential header",
                                    mode.as_str(),
                                    pet_providers::NONE_AUTH_PROTOCOLS.join(", ")
                                ),
                            ));
                        }
                    }
                    Err(stated) => errors.push(error(
                        &format!("{path}.authMode"),
                        "enum",
                        format!(
                            "authMode is one of {}; {stated:?} is neither, and a mode nobody \
                             knows is never rounded to one of them",
                            AuthMode::spellings()
                        ),
                    )),
                }
                let mut model_ids: BTreeSet<String> = BTreeSet::new();
                if let Some(models) = connection.get("models").and_then(Value::as_array) {
                    for (model_index, model) in models.iter().enumerate() {
                        let model_path = format!("{path}.models[{model_index}]");
                        let id = model.get("id").and_then(Value::as_str).unwrap_or("");
                        if id.trim().is_empty() {
                            errors.push(error(
                                &format!("{model_path}.id"),
                                "missing",
                                "a model needs its exact identifier",
                            ));
                        } else if id != id.trim() {
                            errors.push(error(
                                &format!("{model_path}.id"),
                                "whitespace",
                                "the identifier is sent verbatim; leading or trailing spaces \
                                 would silently select a different model",
                            ));
                        } else if !model_ids.insert(id.to_string()) {
                            errors.push(error(
                                &format!("{model_path}.id"),
                                "duplicate",
                                "the same model is listed twice on one connection",
                            ));
                        }
                        validate_model_pricing(model, &model_path, &mut errors);
                        validate_model_evaluation(model, &model_path, &mut errors);
                        if let Some(facts) = model.get("facts") {
                            let Some(facts) = facts.as_object() else {
                                errors.push(error(
                                    &format!("{model_path}.facts"),
                                    "type",
                                    "facts must be an object",
                                ));
                                continue;
                            };
                            for (name, fact) in facts {
                                let fact_path = format!("{model_path}.facts.{name}");
                                let Some(fact) = fact.as_object() else {
                                    errors.push(error(
                                        &fact_path,
                                        "type",
                                        "a fact must be an object",
                                    ));
                                    continue;
                                };
                                if let Some(state) = fact.get("state") {
                                    match state.as_str() {
                                        Some("supported") | Some("unsupported")
                                        | Some("unknown") => {}
                                        _ => errors.push(error(
                                            &fact_path,
                                            "state",
                                            "state must be supported, unsupported or unknown",
                                        )),
                                    }
                                }
                                if let Some(value) = fact.get("value") {
                                    // `reasoningEfforts` is the one facts entry whose value is a
                                    // level list rather than a number: the product writes the
                                    // provider's declared levels as `{"value": ["low","high"]}`
                                    // and the launch reads them straight out of this document
                                    // (`provider_factory::efforts_from_fact`). Refusing a list
                                    // here made the only shape the product could write
                                    // unsaveable, so the levels never reached the CLI at all.
                                    if matches!(
                                        name.as_str(),
                                        "reasoningEfforts" | "reasoning_efforts"
                                    ) {
                                        let names: Option<Vec<&str>> = match value {
                                            Value::Array(items) => items
                                                .iter()
                                                .map(Value::as_str)
                                                .collect::<Option<Vec<&str>>>(),
                                            Value::String(text) => Some(text.split(',').collect()),
                                            _ => None,
                                        };
                                        match names {
                                            Some(names) => {
                                                if let Err(reason) =
                                                    pet_providers::ReasoningEfforts::parse_names(
                                                        names,
                                                    )
                                                {
                                                    errors.push(error(&fact_path, "value", reason));
                                                }
                                            }
                                            None => errors.push(error(
                                                &fact_path,
                                                "type",
                                                "reasoningEfforts must be a list of level names",
                                            )),
                                        }
                                    } else if !(value.is_null() || value.as_i64().unwrap_or(0) > 0)
                                    {
                                        errors.push(error(
                                            &fact_path,
                                            "range",
                                            "a size, when stated, is a positive whole number or null",
                                        ));
                                    }
                                }
                            }
                            // The two numbers that decide every request's shape
                            // (`contracts/context.md` §7.3). Each is checked on its own
                            // above; what was missing is that they are checked
                            // **against each other**, so a model declaring an answer
                            // ceiling larger than its whole window saved cleanly here
                            // and then failed on the first turn — the same statement
                            // `--max-tokens`/`--context-window` refuses at startup
                            // (`crates/pet-harness/src/main.rs`), which is why the
                            // sentence is the same one.
                            let window = facts
                                .get("contextWindow")
                                .and_then(Value::as_object)
                                .and_then(|fact| fact.get("value"))
                                .and_then(Value::as_i64);
                            let ceiling = facts
                                .get("maxOutputTokens")
                                .and_then(Value::as_object)
                                .and_then(|fact| fact.get("value"))
                                .and_then(Value::as_i64);
                            if let (Some(window), Some(ceiling)) = (window, ceiling) {
                                if ceiling >= window {
                                    errors.push(error(
                                        &format!("{model_path}.facts.maxOutputTokens"),
                                        "range",
                                        "one answer is part of the same window: \
                                         maxOutputTokens must be smaller than contextWindow, \
                                         or the request that carries the prompt has no room \
                                         left for the prompt",
                                    ));
                                }
                            }
                        }
                    }
                }
                if !id.is_empty() {
                    if let Some(protocol) = connection.get("protocol").and_then(Value::as_str) {
                        protocols_by_connection.insert(id.to_string(), protocol.to_string());
                    }
                    models_by_connection.insert(id.to_string(), model_ids);
                }
            }
        }
        Some(_) => errors.push(error("connections", "type", "connections must be an array")),
        None => errors.push(error(
            "connections",
            "missing",
            "a connection directory needs at least one connection",
        )),
    }

    let check_ref = |value: &Value, path: &str, errors: &mut Vec<ValidationError>| {
        let Some(reference) = value.as_object() else {
            errors.push(error(path, "type", "a model reference must be an object"));
            return;
        };
        let connection_id = reference
            .get("connectionId")
            .and_then(Value::as_str)
            .unwrap_or("");
        let model_id = reference
            .get("modelId")
            .and_then(Value::as_str)
            .unwrap_or("");
        if connection_id.is_empty() || model_id.is_empty() {
            errors.push(error(
                path,
                "missing",
                "a model reference needs both a connection and a model",
            ));
            return;
        }
        match models_by_connection.get(connection_id) {
            None => errors.push(error(
                path,
                "unknown_connection",
                format!("{connection_id} is not in the directory"),
            )),
            Some(models) if !models.contains(model_id) => errors.push(error(
                path,
                "unknown_model",
                format!("{model_id} is not listed on {connection_id}"),
            )),
            Some(_) => {}
        }
    };

    if let Some(reference) = object.get("assistantModelRef") {
        if !reference.is_null() {
            check_ref(reference, "assistantModelRef", &mut errors);
        }
    }
    if let Some(school) = object.get("fishSchool") {
        errors.extend(validate_fish_school(
            school,
            object.get("assistantModelRef"),
            &protocols_by_connection,
            &check_ref,
        ));
    }
    match object.get("sessionModelRefs") {
        Some(Value::Object(map)) => {
            for (session_id, reference) in map {
                if session_id.trim().is_empty() {
                    errors.push(error(
                        "sessionModelRefs",
                        "empty_key",
                        "a session selection needs a session id",
                    ));
                    continue;
                }
                check_ref(
                    reference,
                    &format!("sessionModelRefs.{session_id}"),
                    &mut errors,
                );
            }
        }
        Some(_) => errors.push(error(
            "sessionModelRefs",
            "type",
            "per-session selections must be an object",
        )),
        None => {}
    }
    errors
}

/// Applies the validated persisted rules as deny-dominant layer-B inputs.
///
/// User and workspace rules share one effect ordering. A workspace allow cannot cancel a
/// user deny: deny is the strongest effect regardless of scope, and existing hard guards
/// remain outside this merge so neither scope can lift a host or launch restriction.
fn apply_persisted_permission_rules(
    policy: &mut PolicyConfig,
    document: &Value,
    workspace_id: &str,
    known_tools: Option<&[String]>,
) {
    if let Some(issue) = permission_rule_errors(document, known_tools.unwrap_or_default()).first() {
        policy.capability_declaration_error = Some(format!("{}: {}", issue.path, issue.message));
        return;
    }
    for rule in applicable_permission_rules(document, workspace_id) {
        let tool = rule
            .get("matcher")
            .and_then(Value::as_str)
            .unwrap_or_default();
        let effect = rule
            .get("effect")
            .and_then(Value::as_str)
            .unwrap_or_default();
        if known_tools.is_some_and(|known| !known.iter().any(|name| name == tool)) {
            policy.refuse_declaration(format!("permission rule references unknown tool {tool:?}"));
            return;
        }
        match effect {
            "deny" => {
                if !policy.denied_tools.iter().any(|name| name == tool) {
                    policy.denied_tools.push(tool.to_string());
                }
            }
            "ask" => {
                if !policy.permission_ask_tools.iter().any(|name| name == tool) {
                    policy.permission_ask_tools.push(tool.to_string());
                }
            }
            "allow" => {
                if !policy.allowed_tools.iter().any(|name| name == tool) {
                    policy.allowed_tools.push(tool.to_string());
                }
            }
            _ => {
                policy.refuse_declaration(format!("permission rule has invalid effect {effect:?}"));
                return;
            }
        }
    }
}

fn applicable_permission_rules<'a>(
    document: &'a Value,
    workspace_id: &str,
) -> impl Iterator<Item = &'a Value> {
    let project =
        (!workspace_id.is_empty()).then(|| &document["permissionRulesByWorkspace"][workspace_id]);
    [Some(&document["permissionRules"]), project]
        .into_iter()
        .flatten()
        .filter_map(Value::as_array)
        .flatten()
}

fn validate_permission_rules(
    rules: &Value,
    at: &str,
    tool_names: &[String],
    errors: &mut Vec<ValidationError>,
) {
    let Some(rules) = rules.as_array() else {
        errors.push(error(at, "type", "permission rules must be an array"));
        return;
    };
    for (index, rule) in rules.iter().enumerate() {
        let path = format!("{at}[{index}]");
        let Some(rule) = rule.as_object() else {
            errors.push(error(&path, "type", "a permission rule must be an object"));
            continue;
        };
        for key in rule.keys() {
            if !["source", "effect", "matcher", "reason"].contains(&key.as_str()) {
                errors.push(error(
                    &format!("{path}.{key}"),
                    "unknown_field",
                    "unknown permission rule field",
                ));
            }
        }
        for key in ["source", "effect", "matcher", "reason"] {
            if rule
                .get(key)
                .and_then(Value::as_str)
                .is_none_or(|text| text.trim().is_empty())
            {
                errors.push(error(
                    &format!("{path}.{key}"),
                    "required",
                    "a non-empty string is required",
                ));
            }
        }
        if rule
            .get("effect")
            .and_then(Value::as_str)
            .is_some_and(|effect| !["deny", "ask", "allow"].contains(&effect))
        {
            errors.push(error(
                &format!("{path}.effect"),
                "enum",
                "effect must be deny, ask, or allow",
            ));
        }
        if rule
            .get("matcher")
            .and_then(Value::as_str)
            .is_some_and(|matcher| !tool_names.iter().any(|name| name == matcher))
        {
            errors.push(error(
                &format!("{path}.matcher"),
                "format",
                "matcher must be an exact tool name",
            ));
        }
    }
}

fn permission_rule_errors(document: &Value, tool_names: &[String]) -> Vec<ValidationError> {
    let mut errors = Vec::new();
    let Some(object) = document.as_object() else {
        return errors;
    };
    for (field_name, scoped) in [
        ("permissionRules", false),
        ("permissionRulesByWorkspace", true),
    ] {
        let Some(value) = object.get(field_name) else {
            continue;
        };
        if scoped {
            let Some(map) = value.as_object() else {
                errors.push(error(
                    field_name,
                    "type",
                    "workspace permission rules must be an object keyed by workspace id",
                ));
                continue;
            };
            for (workspace_id, rules) in map {
                if workspace_id.trim().is_empty() {
                    errors.push(error(field_name, "key", "workspace id must not be empty"));
                }
                validate_permission_rules(
                    rules,
                    &format!("{field_name}.{workspace_id}"),
                    tool_names,
                    &mut errors,
                );
            }
        } else {
            validate_permission_rules(value, field_name, tool_names, &mut errors);
        }
    }

    errors
}

fn validate_execution(document: &Value, tool_names: &[String]) -> Vec<ValidationError> {
    let mut errors = Vec::new();
    let Some(object) = document.as_object() else {
        return vec![error(
            "",
            "type",
            "the execution document must be an object",
        )];
    };
    let known = [
        "workspace",
        "workspaces",
        "execTier",
        "execTierByWorkspace",
        "approvalMode",
        "budgets",
        "disabledTools",
        "permissionRules",
        "permissionRulesByWorkspace",
        "hostServices",
        "taskChildren",
        "provenance",
    ];
    for key in object.keys() {
        if !known.contains(&key.as_str()) {
            errors.push(error(
                key,
                "unknown_field",
                format!("{key} is not part of {EXECUTION_NAMESPACE} v1"),
            ));
        }
    }

    match object.get("workspace") {
        Some(Value::Object(workspace)) => {
            for key in ["workspaceId", "canonicalPath"] {
                match workspace.get(key).and_then(Value::as_str) {
                    Some(text) if !text.trim().is_empty() => {}
                    _ => errors.push(error(
                        &format!("workspace.{key}"),
                        "missing",
                        "the workspace needs an id and the path it was registered at",
                    )),
                }
            }
        }
        Some(_) => errors.push(error("workspace", "type", "workspace must be an object")),
        None => errors.push(error("workspace", "missing", "choose a workspace")),
    }

    validate_workspace_registry(object, &mut errors);

    match object.get("execTier").and_then(Value::as_str) {
        Some(tier) if EXEC_TIERS.contains(&tier) => {}
        Some(other) => errors.push(error(
            "execTier",
            "enum",
            format!(
                "{other} is not an execution tier; expected one of {}",
                EXEC_TIERS.join(", ")
            ),
        )),
        None => errors.push(error("execTier", "missing", "choose what this turn may do")),
    }

    // The per-workspace memory (§3.6 of the mode-selector plan). Two things a panel can get
    // wrong are refused here rather than read as "no entry":
    //
    // * a key that is not a path is a typo nobody will ever look up, so it is refused
    //   instead of quietly never matching;
    // * a value this build cannot parse is **not** repaired to the nearest tier — a value
    //   nobody stated must never become an authorization.
    match object.get("execTierByWorkspace") {
        Some(Value::Object(map)) => {
            for (workspace, tier) in map {
                if workspace.trim().is_empty() {
                    errors.push(error(
                        "execTierByWorkspace",
                        "key",
                        "a workspace entry needs the workspace root it is about",
                    ));
                    continue;
                }
                match tier.as_str() {
                    Some(text) if EXEC_TIERS.contains(&text) => {}
                    Some(other) => errors.push(error(
                        &format!("execTierByWorkspace.{workspace}"),
                        "enum",
                        format!(
                            "{other} is not an execution tier; expected one of {}",
                            EXEC_TIERS.join(", ")
                        ),
                    )),
                    None => errors.push(error(
                        &format!("execTierByWorkspace.{workspace}"),
                        "type",
                        "each workspace entry is one execution tier spelled as a string",
                    )),
                }
            }
        }
        Some(_) => errors.push(error(
            "execTierByWorkspace",
            "type",
            "the per-workspace tiers must be an object keyed by workspace root",
        )),
        None => {}
    }

    match object.get("approvalMode").and_then(Value::as_str) {
        Some(mode) if APPROVAL_MODES.contains(&mode) => {}
        Some(other) => errors.push(error(
            "approvalMode",
            "enum",
            format!(
                "{other} is not an approval mode; expected one of {}",
                APPROVAL_MODES.join(", ")
            ),
        )),
        None => errors.push(error(
            "approvalMode",
            "missing",
            "choose whether to ask first",
        )),
    }

    match object.get("budgets") {
        Some(Value::Object(budgets)) => {
            for key in budgets.keys() {
                if ![
                    "maxRequests",
                    "maxInputTokens",
                    "maxOutputTokens",
                    "maxWallClockSeconds",
                ]
                .contains(&key.as_str())
                {
                    errors.push(error(
                        &format!("budgets.{key}"),
                        "unknown_field",
                        format!("{key} is not a budget this build enforces"),
                    ));
                }
            }
            for key in [
                "maxRequests",
                "maxInputTokens",
                "maxOutputTokens",
                "maxWallClockSeconds",
            ] {
                match budgets.get(key) {
                    Some(value) if value.as_i64().unwrap_or(0) > 0 => {}
                    Some(_) => errors.push(error(
                        &format!("budgets.{key}"),
                        "range",
                        "a budget is a positive whole number",
                    )),
                    None => {}
                }
            }
            // Seconds become milliseconds at the consumer, so the write entry is where a
            // number that cannot survive that conversion is refused. Saving it would be a
            // ceiling that reads back as "nothing stated" and leaves the turn on the launch
            // default — a save the panel would report as applied while it bounded nothing.
            if let Some(seconds) = budgets
                .get("maxWallClockSeconds")
                .and_then(Value::as_i64)
                .filter(|seconds| *seconds > 0)
            {
                if wall_clock_ms(seconds).is_none() {
                    errors.push(error(
                        "budgets.maxWallClockSeconds",
                        "range",
                        format!(
                            "{seconds} seconds is more wall clock than this build can state \
                             in milliseconds"
                        ),
                    ));
                }
            }
        }
        Some(_) => errors.push(error("budgets", "type", "budgets must be an object")),
        None => {}
    }

    match object.get("disabledTools") {
        Some(Value::Array(items)) => {
            for (index, item) in items.iter().enumerate() {
                if item
                    .as_str()
                    .map(str::trim)
                    .filter(|text| !text.is_empty())
                    .is_none()
                {
                    errors.push(error(
                        &format!("disabledTools[{index}]"),
                        "type",
                        "a disabled tool is named by its tool name",
                    ));
                }
            }
        }
        Some(_) => errors.push(error(
            "disabledTools",
            "type",
            "disabledTools must be an array",
        )),
        None => {}
    }

    errors.extend(permission_rule_errors(document, tool_names));

    match object.get("hostServices") {
        Some(Value::Object(services)) => {
            for key in services.keys() {
                if !["webSearchEngine", "webSearchEndpoint"].contains(&key.as_str()) {
                    errors.push(error(
                        &format!("hostServices.{key}"),
                        "unknown_field",
                        format!("{key} is not a host service this build reads"),
                    ));
                }
            }
            match services.get("webSearchEngine").and_then(Value::as_str) {
                Some(engine) if SEARCH_ENGINES.contains(&engine) => {}
                Some(other) => errors.push(error(
                    "hostServices.webSearchEngine",
                    "enum",
                    format!(
                        "{other} is not available; expected one of {}",
                        SEARCH_ENGINES.join(", ")
                    ),
                )),
                None => {}
            }
            if let Some(endpoint) = services.get("webSearchEndpoint") {
                if !endpoint.is_null() && endpoint.as_str().is_none() {
                    errors.push(error(
                        "hostServices.webSearchEndpoint",
                        "type",
                        "the endpoint is a URL string or null",
                    ));
                }
            }
        }
        Some(_) => errors.push(error(
            "hostServices",
            "type",
            "hostServices must be an object",
        )),
        None => {}
    }

    // The child cap (F0 task 4). One whole number in `0..=MAX_PARALLEL_CHILDREN`, and nothing
    // else: a string "2", a boolean, a negative number and 5 are all refused here rather than
    // repaired into the nearest value, because a number nobody stated must never become how
    // many children the product will start. `0` is a real choice ("no children"), not "unset".
    match object.get("taskChildren") {
        Some(Value::Number(number)) => match number.as_u64() {
            Some(value) if value <= MAX_PARALLEL_CHILDREN as u64 => {}
            _ => errors.push(error(
                "taskChildren",
                "range",
                format!(
                    "taskChildren is how many child tasks may run at once: a whole number from 0 to {MAX_PARALLEL_CHILDREN} (got {number})"
                ),
            )),
        },
        Some(_) => errors.push(error(
            "taskChildren",
            "type",
            format!(
                "taskChildren is a whole number from 0 to {MAX_PARALLEL_CHILDREN}, not a string or a boolean"
            ),
        )),
        None => {}
    }
    errors
}

// ---------------------------------------------------------------------------
// The workspace registry
// ---------------------------------------------------------------------------

/// The registered workspaces: one identity per directory, one directory per identity.
///
/// `workspace` keeps its meaning — the workspace this document is *currently* about — but it
/// is now a projection of one registry entry, not an independent fact. A registry exists so
/// that renaming or moving a directory stops changing its identity: the id is minted once
/// (or adopted from what the workspace already used) and the path moves under it, because
/// memory rows are partitioned by `scope_id` and an id that follows the path strands every
/// fact the user taught the assistant.
///
/// Three things are refused rather than read as "close enough":
///
/// * two entries with one id — one identity, two directories, so a memory row cannot say
///   which workspace it is about;
/// * two entries with one canonical path — one directory, two identities, which is the split
///   this table exists to make impossible;
/// * a `formerPaths` entry that is still another entry's canonical path, or that repeats its
///   own entry's path — a path cannot be both where a workspace is and where it used to be.
///
/// And the projection must be consistent: when a registry is present, `workspace.workspaceId`
/// has to name an entry and `workspace.canonicalPath` has to be that entry's path. A save
/// that points at an unregistered id is refused instead of quietly minting a second identity
/// for one directory. Documents written before there was a registry have no `workspaces` and
/// stay valid: nothing here may retroactively invalidate a save that was legal when it was
/// made.
fn validate_workspace_registry(
    object: &serde_json::Map<String, Value>,
    errors: &mut Vec<ValidationError>,
) {
    let Some(value) = object.get("workspaces") else {
        return;
    };
    let Some(entries) = value.as_array() else {
        errors.push(error(
            "workspaces",
            "type",
            "the workspace registry is a list of registered workspaces",
        ));
        return;
    };
    let mut by_id: BTreeMap<&str, &serde_json::Map<String, Value>> = BTreeMap::new();
    let mut by_path: BTreeMap<&str, &str> = BTreeMap::new();
    // (former path, the entry that claims it as history)
    let mut former: BTreeMap<&str, &str> = BTreeMap::new();
    for (index, item) in entries.iter().enumerate() {
        let at = format!("workspaces[{index}]");
        let Some(entry) = item.as_object() else {
            errors.push(error(&at, "type", "a registry entry is an object"));
            continue;
        };
        let id = entry
            .get("workspaceId")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        let canonical = entry
            .get("canonicalPath")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        if id.is_empty() {
            errors.push(error(
                &format!("{at}.workspaceId"),
                "missing",
                "a registered workspace needs the id it was minted with",
            ));
        } else if by_id.insert(id, entry).is_some() {
            errors.push(error(
                &format!("{at}.workspaceId"),
                "duplicate",
                format!("{id} is registered more than once"),
            ));
        }
        if canonical.is_empty() {
            errors.push(error(
                &format!("{at}.canonicalPath"),
                "missing",
                "a registered workspace needs the path it is at now",
            ));
        } else if by_path.insert(canonical, id).is_some() {
            errors.push(error(
                &format!("{at}.canonicalPath"),
                "duplicate",
                format!("{canonical} is registered more than once"),
            ));
        }
        match entry.get("formerPaths") {
            None | Some(Value::Null) => {}
            Some(Value::Array(paths)) => {
                for (position, path) in paths.iter().enumerate() {
                    let path_at = format!("{at}.formerPaths[{position}]");
                    let Some(text) = path.as_str().map(str::trim) else {
                        errors.push(error(&path_at, "type", "a former path is a string"));
                        continue;
                    };
                    if text.is_empty() {
                        errors.push(error(&path_at, "missing", "a former path is a path"));
                        continue;
                    }
                    if text == canonical {
                        errors.push(error(
                            &path_at,
                            "duplicate",
                            "a workspace cannot have its current path among its former ones",
                        ));
                        continue;
                    }
                    if let Some(owner) = former.insert(text, id) {
                        if owner != id {
                            errors.push(error(
                                &path_at,
                                "duplicate",
                                format!("{text} is already a former path of {owner}"),
                            ));
                        }
                    }
                }
            }
            Some(_) => errors.push(error(
                &format!("{at}.formerPaths"),
                "type",
                "former paths are a list of paths",
            )),
        }
        if let Some(registered_at) = entry.get("registeredAt") {
            let stated = registered_at.as_str().map(str::trim).unwrap_or("");
            if !registered_at.is_null() && stated.is_empty() {
                errors.push(error(
                    &format!("{at}.registeredAt"),
                    "type",
                    "when a workspace was registered, if stated, is a timestamp string",
                ));
            }
        }
    }
    // A path that one entry lists as history cannot still be where another entry lives: the
    // same directory would claim two identities, one of them through the back door of a
    // rename that was recorded wrong.
    for (path, owner) in &former {
        if let Some(current) = by_path.get(*path) {
            if current != owner {
                errors.push(error(
                    "workspaces",
                    "duplicate",
                    format!("{path} is both {current}'s current path and {owner}'s former path"),
                ));
            }
        }
    }
    let Some(workspace) = object.get("workspace").and_then(Value::as_object) else {
        // The `workspace` check above already reported the missing/invalid projection.
        return;
    };
    let declared_id = workspace
        .get("workspaceId")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    let declared_path = workspace
        .get("canonicalPath")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    if declared_id.is_empty() {
        return;
    }
    match by_id.get(declared_id) {
        None => errors.push(error(
            "workspace.workspaceId",
            "unknown_workspace",
            format!(
                "{declared_id} is not registered; register it instead of pointing the document at it"
            ),
        )),
        Some(entry) => {
            let registered = entry
                .get("canonicalPath")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim();
            if !declared_path.is_empty() && declared_path != registered {
                errors.push(error(
                    "workspace.canonicalPath",
                    "registry_mismatch",
                    format!("{declared_id} is registered at {registered}, not at {declared_path}"),
                ));
            }
        }
    }
}

// ---------------------------------------------------------------------------
// Legacy key translation
// ---------------------------------------------------------------------------

/// The identity a workspace path maps to: `ws:` + the first 16 hex digits of the
/// SHA-256 of that path's [`pet_kernel::paths::display_path`] spelling.
///
/// This is the Rust half of one derivation, not a second one. The other half is
/// `pet.assistant.harness_config._derived_workspace_id` in the product, which hashes the
/// same string; it is the value the product passes as `--workspace-id` and the value the
/// memory page reads back out of `runtime.describe.workspaceId`. Anything that derives
/// an id differently puts a directory's memories in a workspace nobody else reads.
///
/// It used to hash `payload_digest(&json!(path))` — the canonical JSON encoding of the
/// path, quotes and all. Those are different bytes from the path itself, so a legacy
/// import and the product's own derivation gave one directory two ids: memories written
/// through one were invisible through the other.
///
/// A path that cannot be resolved still gets an id — `display_path` falls back to the
/// text it was given — because the import runs before anything has mkdir'd the workspace.
pub fn derived_workspace_id(canonical_path: &str) -> String {
    let display = workspace_display_path(canonical_path);
    workspace_id_of_display(&display)
}

/// The canonical text of a workspace path — the string the id is hashed from, and the
/// string a document should record as `workspace.canonicalPath` so the two agree.
pub fn workspace_display_path(canonical_path: &str) -> String {
    trim_root_trailing_separator(&pet_kernel::paths::display_path(Path::new(
        canonical_path.trim(),
    )))
}

fn workspace_id_of_display(display: &str) -> String {
    if display.is_empty() {
        return String::new();
    }
    format!(
        "ws:{}",
        &pet_kernel::canonical::sha256_hex(display.as_bytes())[..16]
    )
}

/// `D:/a/` and `D:/a` are one directory, so they must be one id. `display_path` already
/// strips this for a path that resolves; an unresolved one keeps whatever the caller
/// typed, and the two spellings must not split a workspace in half.
fn trim_root_trailing_separator(text: &str) -> String {
    let mut text = text;
    while text.len() > 1 && text.ends_with('/') {
        let body = &text[..text.len() - 1];
        // `C:/` is a drive root: trimming it yields `C:`, which means "current directory
        // on C:" to the OS and is not the same place at all.
        if body.len() == 2 && body.as_bytes()[1] == b':' {
            break;
        }
        text = body;
    }
    text.to_string()
}

/// One old key's destination in the new document, or `None` when this build does not
/// know the key.
///
/// The mapping is deliberately explicit and small: a wildcard rule would silently
/// adopt a key nobody reviewed, which is how the old chain grew a fourth opinion.
fn translate_legacy(value: &LegacyValue) -> Option<Vec<(String, Value)>> {
    let raw = &value.value;
    let mapping: Vec<(String, Value)> = match value.key.as_str() {
        "assistant_harness_exec_tier" => match raw.as_str() {
            Some(tier) if EXEC_TIERS.contains(&tier) => {
                vec![("execTier".to_string(), json!(tier))]
            }
            // A value nobody stated must not become an authorization.
            _ => return None,
        },
        "chat_agent_exec" => {
            let enabled = raw
                .as_bool()
                .or_else(|| raw.as_i64().map(|value| value != 0));
            match enabled {
                // With execution switched off, the old chain denied every interpreter
                // call; the equivalent statement here is the read-only tier.
                Some(false) => vec![("execTier".to_string(), json!("read-only"))],
                Some(true) => Vec::new(),
                None => return None,
            }
        }
        "assistant_harness_approval" => match raw.as_str() {
            Some("ask") => vec![("approvalMode".to_string(), json!("ask"))],
            Some("allow") => vec![("approvalMode".to_string(), json!("allow"))],
            Some("deny") => vec![("approvalMode".to_string(), json!("deny"))],
            _ => return None,
        },
        "chat_agent_tool_rounds" => match raw.as_i64() {
            Some(rounds) if rounds > 0 => {
                vec![("budgets.maxRequests".to_string(), json!(rounds))]
            }
            _ => return None,
        },
        "assistant_harness_timeout" => match raw.as_i64() {
            Some(seconds) if seconds > 0 => {
                vec![("budgets.maxWallClockSeconds".to_string(), json!(seconds))]
            }
            _ => return None,
        },
        // The workspace the old chain ran in is the one fact the import cannot invent.
        "assistant_harness_root" => {
            match raw.as_str().map(str::trim).filter(|text| !text.is_empty()) {
                Some(root) => {
                    // One derivation, shared with the product: the id and the
                    // `canonicalPath` next to it hash and record the same string, so
                    // "which workspace is this" is answerable from either half.
                    let canonical = workspace_display_path(root);
                    let id = workspace_id_of_display(&canonical);
                    vec![
                        ("workspace.canonicalPath".to_string(), json!(canonical)),
                        ("workspace.workspaceId".to_string(), json!(id)),
                    ]
                }
                None => return None,
            }
        }
        // Understood, but with nothing to carry: the new chain derives these from the
        // registry and the HostWiring instead of a stored list.
        "assistant_harness_verify"
        | "assistant_harness_args"
        | "assistant_harness_engine"
        | "assistant_harness_panel"
        | "assistant_harness_plan_context"
        | "assistant_harness_script"
        | "assistant_harness_wiring"
        | "chat_agent_exec_trust_mode"
        | "chat_agent_write_trust_mode" => Vec::new(),
        _ => return None,
    };
    Some(mapping)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_connections_document_can_declare_reasoning_effort_levels() {
        // 产品把目录/供应商声明的档位写进 models[i].facts.reasoningEfforts 的
        // {"value": [...]} —— 之前这份文档连保存都过不了（value 只认正整数）。
        let mut document = json!({
            "connections": [{
                "connectionId": "conn:ds",
                "protocol": "openai_chat",
                "baseUrl": "https://api.deepseek.com/v1",
                "credentialRef": "provider/ds",
                "models": [{
                    "id": "deepseek-flash",
                    "facts": {
                        "reasoningEfforts": {
                            "value": ["low", "high", "max"],
                            "source": "provider"
                        }
                    }
                }]
            }]
        });
        let errors = validate_connections(&document);
        assert!(errors.is_empty(), "levels must be saveable: {errors:?}");

        // 字符串写法也认（逗号分隔）。
        document["connections"][0]["models"][0]["facts"]["reasoningEfforts"] =
            json!({"value": "low,high"});
        assert!(validate_connections(&document).is_empty());

        // 不认识的档位名要拒：一份被默默半读懂的声明不是声明。
        document["connections"][0]["models"][0]["facts"]["reasoningEfforts"] =
            json!({"value": ["low", "ultra"], "source": "user"});
        let errors = validate_connections(&document);
        assert!(
            errors
                .iter()
                .any(|error| error.message.contains("reasoning level")),
            "{errors:?}"
        );

        // 其它事实仍然只收正整数。
        document["connections"][0]["models"][0]["facts"]["reasoningEfforts"] =
            json!({"value": ["low"]});
        document["connections"][0]["models"][0]["facts"]["contextWindow"] =
            json!({"value": ["nope"], "source": "user"});
        let errors = validate_connections(&document);
        assert!(
            errors
                .iter()
                .any(|error| error.path.ends_with("contextWindow")),
            "{errors:?}"
        );
    }

    #[test]
    fn the_workspace_id_is_the_path_and_not_the_json_payload_of_it() {
        // The pinned value is the product's own output for this path
        // (`pet.assistant.harness_config._derived_workspace_id`), asserted there with the
        // same literal: one derivation, two languages, and a red test the moment they
        // drift again. `D:/projects/demo` does not exist here, so both sides hash the
        // text as given — which is exactly what the migration import runs on.
        assert_eq!(
            derived_workspace_id("D:/projects/demo"),
            "ws:b5316416a64931f0"
        );
        assert_ne!(
            derived_workspace_id("D:/projects/demo"),
            format!(
                "ws:{}",
                payload_digest(&json!("D:/projects/demo"))
                    .expect("digest")
                    .trim_start_matches("sha256:")
                    .chars()
                    .take(16)
                    .collect::<String>()
            ),
            "the JSON payload of a path is not the path: hashing it gave one directory \
             two workspaces"
        );
        assert_eq!(
            workspace_id_of_display(""),
            String::new(),
            "no path is no workspace, not one shared by every machine"
        );
    }

    #[test]
    fn trailing_separators_do_not_split_a_workspace() {
        assert_eq!(trim_root_trailing_separator("D:/a/"), "D:/a");
        assert_eq!(trim_root_trailing_separator("D:/a//"), "D:/a");
        assert_eq!(
            trim_root_trailing_separator("C:/"),
            "C:/",
            "C: means 'the current directory on C:' — a different place entirely"
        );
        assert_eq!(trim_root_trailing_separator("/"), "/");
        assert_eq!(derived_workspace_id("D:/a/"), derived_workspace_id("D:/a"));
    }

    #[test]
    fn merge_patch_removes_with_null_and_merges_objects() {
        let base = json!({"a": {"b": 1, "c": 2}, "d": 3});
        let patched = merge_patch(&base, &json!({"a": {"c": null}, "d": 4}));
        assert_eq!(patched, json!({"a": {"b": 1}, "d": 4}));
    }

    #[test]
    fn a_narrower_budget_is_a_revocation() {
        let before = json!({"budgets": {"maxRequests": 40}, "execTier": "workspace"});
        let after = json!({"budgets": {"maxRequests": 10}, "execTier": "workspace"});
        assert!(is_narrowing(EXECUTION_NAMESPACE, &before, &after));
        assert!(!is_narrowing(EXECUTION_NAMESPACE, &after, &before));
    }

    /// The panel's spelling is seconds; the loop counts milliseconds. Both ends are pinned
    /// here, including the spellings that state **nothing**, because a number this build
    /// cannot honour must not become a deadline of some other length.
    #[test]
    fn a_stored_wall_clock_is_read_as_milliseconds_and_nothing_else_invents_one() {
        assert_eq!(
            stated_wall_clock_ms(&json!({"budgets": {"maxWallClockSeconds": 2}})),
            Some(2_000)
        );
        assert_eq!(
            stated_wall_clock_ms(&json!({"budgets": {"maxWallClockSeconds": 1800}})),
            Some(1_800_000)
        );
        for silent in [
            json!({}),
            json!({"budgets": {}}),
            json!({"budgets": {"maxRequests": 40}}),
            json!({"budgets": {"maxWallClockSeconds": 0}}),
            json!({"budgets": {"maxWallClockSeconds": -5}}),
            json!({"budgets": {"maxWallClockSeconds": 1.5}}),
            json!({"budgets": {"maxWallClockSeconds": "1800"}}),
            json!({"budgets": {"maxWallClockSeconds": i64::MAX}}),
        ] {
            assert_eq!(
                stated_wall_clock_ms(&silent),
                None,
                "{silent} states no ceiling this build can honour"
            );
        }
    }

    /// The number has to arrive as a **statement**. A bare `budget.max_wall_clock_ms` is the
    /// build default and is never enforced, so a document value that did not set the flag
    /// would bound nothing — the defect this wiring exists to end.
    #[test]
    fn a_stored_ceiling_becomes_a_stated_limit_and_an_explicit_one_stands() {
        let mut unstated = pet_loop::LoopConfig::default();
        assert_eq!(
            unstated.wall_clock_limit_ms(),
            None,
            "a turn nobody stated a ceiling for has none"
        );
        assert!(apply_stated_wall_clock(&mut unstated, Some(600_000)));
        assert_eq!(unstated.budget.max_wall_clock_ms, 600_000);
        assert_eq!(unstated.wall_clock_limit_ms(), Some(600_000));

        // `--max-wall-clock-ms` (and a goal's remaining bound) set the flag; the document
        // may not overrule either.
        let mut stated = pet_loop::LoopConfig::default();
        stated.budget.max_wall_clock_ms = 1_500;
        stated.wall_clock_explicit = true;
        assert!(!apply_stated_wall_clock(&mut stated, Some(600_000)));
        assert_eq!(stated.wall_clock_limit_ms(), Some(1_500));

        // Nothing stored: the launch configuration is left exactly as it was, default and
        // all. The one default lives in `pet-loop` and is not restated here.
        let mut untouched = pet_loop::LoopConfig::default();
        for nothing in [None, Some(0)] {
            assert!(!apply_stated_wall_clock(&mut untouched, nothing));
            assert_eq!(
                untouched.budget.max_wall_clock_ms,
                pet_loop::DEFAULT_MAX_WALL_CLOCK_MS
            );
            assert_eq!(untouched.wall_clock_limit_ms(), None);
        }
    }

    /// A save lands between two turns, so the two turns may differ. A deadline already in
    /// force is the turn's own copy and is never rewritten by the save.
    #[test]
    fn a_later_revision_is_read_fresh_and_never_rewrites_a_running_turns_deadline() {
        let first = json!({"budgets": {"maxWallClockSeconds": 60}});
        let mut in_flight = pet_loop::LoopConfig::default();
        assert!(apply_stated_wall_clock(
            &mut in_flight,
            stated_wall_clock_ms(&first)
        ));
        assert_eq!(in_flight.wall_clock_limit_ms(), Some(60_000));

        let saved = json!({"budgets": {"maxWallClockSeconds": 5}});
        assert_eq!(
            stated_wall_clock_ms(&saved),
            Some(5_000),
            "the next turn reads the newest document"
        );
        assert_eq!(
            in_flight.wall_clock_limit_ms(),
            Some(60_000),
            "the turn already running keeps the ceiling it started with"
        );
    }

    #[test]
    fn persisted_rule_receipt_reports_revocation_but_defers_widening() {
        let effect = |effect| {
            json!({"permissionRules": [
                {"source": "operator", "reason": "test", "effect": effect, "matcher": "fs.read"}
            ]})
        };
        let busy = LiveState::turn_running("session:test");
        for (before, after, expected) in [
            (effect("allow"), effect("ask"), (Activation::Applied, true)),
            (effect("ask"), effect("deny"), (Activation::Applied, true)),
            (
                effect("deny"),
                effect("allow"),
                (Activation::NextTurn, false),
            ),
            (effect("allow"), json!({}), (Activation::Applied, true)),
            (json!({}), effect("ask"), (Activation::Applied, true)),
        ] {
            assert_eq!(
                activation_for(
                    EXECUTION_NAMESPACE,
                    &before,
                    &after,
                    &busy,
                    WorkspaceFacts {
                        running_id: Some("ws:test"),
                        running_root: None,
                        states_workspace: false,
                        running_connection: None
                    }
                ),
                expected
            );
        }
    }

    #[test]
    fn a_new_disabled_tool_is_a_revocation_but_reenabling_it_is_not() {
        let before = json!({"disabledTools": [], "execTier": "workspace"});
        let after = json!({"disabledTools": ["exec.run"], "execTier": "workspace"});
        assert!(is_narrowing(EXECUTION_NAMESPACE, &before, &after));
        assert!(!is_narrowing(EXECUTION_NAMESPACE, &after, &before));
    }

    /// The restart question is about the **launch facts**, not about the value changing.
    ///
    /// A fresh profile's first save writes the workspace key for the first time; a process
    /// already running in that workspace must not be told to restart. And a save that keeps
    /// the id but moves the directory *is* a restart, because the root is frozen too.
    #[test]
    fn a_workspace_save_is_a_restart_only_when_it_leaves_the_launch_facts_behind() {
        let absent = json!({});
        let named = json!({"workspace": {"workspaceId": "ws:one", "canonicalPath": "D:/a"}});
        let other = json!({"workspace": {"workspaceId": "ws:two", "canonicalPath": "D:/b"}});
        let moved = json!({"workspace": {"workspaceId": "ws:one", "canonicalPath": "D:/b"}});
        // Same id, same directory, spelled with a trailing separator.
        let respelled = json!({"workspace": {"workspaceId": "ws:one", "canonicalPath": "D:/a/"}});
        let facts =
            |id: Option<&'static str>, root: Option<&'static str>, stated: bool| WorkspaceFacts {
                running_id: id,
                running_root: root,
                states_workspace: stated,
                running_connection: None,
            };

        // 首次保存：写的就是这个进程正在跑的 (id, root) ⇒ 即时生效。
        assert!(!workspace_identity_changes(
            &absent,
            &named,
            facts(Some("ws:one"), Some("D:/a"), true)
        ));
        // 同一个 id、同一个目录、换个拼法：仍是同一个根，不重启。
        assert!(!workspace_identity_changes(
            &named,
            &respelled,
            facts(Some("ws:one"), Some("D:/a"), true)
        ));
        // 同 id 换目录（重绑定）：身份没动，但运行根没跟着动 ⇒ 要重启。
        assert!(workspace_identity_changes(
            &named,
            &moved,
            facts(Some("ws:one"), Some("D:/a"), true)
        ));
        // 换成别的身份 ⇒ 要重启。
        assert!(workspace_identity_changes(
            &named,
            &other,
            facts(Some("ws:one"), Some("D:/a"), true)
        ));
        // 文档已经是赢家的样子，而这一进程手里是败方：这一轮**重述**了它 ⇒ 不许说 apply。
        assert!(workspace_identity_changes(
            &other,
            &other,
            facts(Some("ws:loser"), Some("D:/b"), true)
        ));
        // 只改档位的保存（不重述 workspace）不替既存的不一致背锅。
        assert!(!workspace_identity_changes(
            &other,
            &other,
            facts(Some("ws:loser"), Some("D:/b"), false)
        ));
        // 没有启动身份：文档就是它报出来的身份 ⇒ 即时生效。
        assert!(!workspace_identity_changes(
            &named,
            &other,
            facts(None, None, true)
        ));
        assert!(!workspace_identity_changes(
            &named,
            &other,
            facts(Some(""), Some("  "), true)
        ));
        // 有身份但启动没声明根：没有可被推翻的根事实。
        assert!(!workspace_identity_changes(
            &moved,
            &moved,
            facts(Some("ws:one"), None, true)
        ));
    }
}
