//! The harness: store, loop, tools, providers and transport wired together.
//!
//! This is the only crate allowed to know all of them. It owns the process-level
//! identity (instance id, epoch), the running-turn registry, the approval bridge
//! between the loop and the RPC fan-out, and the recovery pass that runs once at
//! startup before any client can submit.

use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::atomic::Ordering;
use std::sync::{Arc, Mutex};

use serde_json::{json, Value};
use settlement::{RunningTurn, RunningTurnGuard, Settlement};
use tool_table::{HostPorts, MemoryIdentity, ToolTable};
use turn_lifecycle::TurnLifecycle;

pub mod acp;
pub mod artifacts;
pub mod async_inputs;
pub mod background_journal;
mod branch_resolution;
pub mod child_results;
pub mod compact;
pub mod config_service;
pub mod delivery_probe;
pub mod document_worker;
mod fish_review;
pub mod goals;
mod hooks_wiring;
pub mod import;
pub mod mcp_source;
pub mod memory_inject;
pub mod memory_read;
pub mod memory_service;
pub mod output_blob;
pub mod provider_factory;
pub mod recall;
pub mod recall_source;
pub mod review;
pub mod rewind_service;
mod schedule_receipt;
pub mod side_conversation;
pub mod side_question;
pub mod skills_source;
pub mod task_messages;
pub mod tasks;

#[path = "harness/tool_table.rs"]
mod tool_table;

#[path = "harness/turn_lifecycle.rs"]
mod turn_lifecycle;

#[cfg(test)]
#[path = "harness/branch_lease_tests.rs"]
mod branch_lease_tests;
#[path = "harness/settlement.rs"]
mod settlement;

use pet_kernel::event::EventEnvelope;
use pet_kernel::ports::{
    AcceptanceReceipt, BoxFut, ModelCapabilities, ModelLimits, Provider, ProviderError,
    ProviderErrorClass, ProviderOutcome, ProviderRequest, ProviderSink,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalBroker, ApprovalDecision as LoopApprovalDecision, ApprovalReply, ApprovalRequest,
    BudgetConfig, DisplaySink, DisplayStream, DisplayUpdate, LoopConfig, QuestionBroker,
    QuestionReply, QuestionRequest, RefusingBroker, ScriptedBroker, SharedSteering, TurnControl,
    TurnReport, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_rpc::{
    ApprovalFanoutDecision, ApprovalFanoutReply, ApprovalFanoutRequest, ApprovalOutcome,
    ApprovalRespondRequest, Backend, CancelOutcome, EndpointMode, Fanout, ReconcileReply, RpcCode,
    RpcFault, Server, ServiceInfo, SessionSummaryData, SessionTerminalData,
};
use pet_store::{CorruptionKind, Store, StoreError, StoreOptions};

/// How the harness answers approval requests when no client can.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ApprovalPolicy {
    Ask,
    Allow,
    Deny,
}

#[derive(Clone, Debug)]
pub struct HarnessConfig {
    pub root: PathBuf,
    pub workspace: PathBuf,
    pub profile_id: String,
    pub instance_id: String,
    pub instance_epoch: u64,
    pub backend_id: String,
    pub workflow: ApprovalPolicy,
    pub interactive: bool,
    pub limits: pet_rpc::Limits,
    pub loop_config: LoopConfig,
    pub verifier_timeout_ms: Option<u64>,
    /// The shared budget for independent reviewer/evaluator requests and reviewer children:
    /// optional absolute deadline, progress-aware idle allowance and optional output cap.
    pub review_budget: crate::review::ReviewBudget,
    /// Which executable answers `verify-artifacts` for goal acceptance.
    ///
    /// `None` means "this same executable", which is what a shipped harness is: the goal
    /// acceptance path spawns its own binary to recompute the digests. A test runs inside its
    /// own test executable, where that subcommand does not exist, so it names the built
    /// harness binary here instead of the judgement silently reading "no verdict".
    pub artifact_verifier_exe: Option<PathBuf>,
    pub policy: PolicyConfig,
    /// Offer the test surface (`test.sleep`, `test.gate`) instead of the production tool set.
    ///
    /// `pet-tools` keeps the probes out of `registry()` (H0-B14/F15), so a test that
    /// needs a tool held open for a cancel — or held until the test itself releases it —
    /// has to ask for it explicitly. This flag is that ask, and it is a **construction**
    /// fact on purpose: an environment variable would let the test surface appear in a
    /// production process with nothing on the command line to show for it — which is the
    /// shape B14 removed.
    pub test_tools: bool,
    /// How long `turn.recall` waits for the turn it stopped to be proven stopped.
    ///
    /// A policy, not a test seam: a recall that cannot prove quiescence must answer "not yet"
    /// rather than fork a branch whose execution may still be alive, and the caller has to know
    /// how long "yet" is.
    pub recall_quiescence_window_ms: u64,
    /// The host product's launch declaration (B10/B11), read **once** by `main.rs` — the only
    /// read of [`pet_tools::HOST_TOOLS_ENV`] in this crate — with this build's own document
    /// worker appended. Kept as the raw text so this crate does not own a second parser:
    /// `pet_tools::HostTools::parse` is the one reader, and an unreadable declaration produces
    /// no search tool and a recorded reason.
    pub host_tools: Option<String>,
    /// Which wire protocol this process's provider speaks.
    ///
    /// A fact about the launch, not a constant: the panel's `runtime.describe` reports
    /// this value, and a snapshot that says `openai_chat` while the process is talking
    /// Messages would be the "two descriptions" problem this service exists to end.
    /// Defaults to the first protocol, so a deployment that never selects another one
    /// reports exactly what it reported before.
    pub protocol: String,
    pub connection_id: Option<String>,
    /// How this process's own requests authenticate (`--auth-mode`), when it dials a model.
    ///
    /// The launch fact `runtime.describe` reports beside the protocol, and the reason it is a
    /// field here rather than read from the connections document: `provider_and_target`
    /// resolves it once, the provider it builds is never rebuilt, and a save that flips
    /// `connections[].authMode` therefore cannot change the header this process sends.
    ///
    /// `None` is a launch that assembles **no** provider (`--script`): it sends no request, so
    /// it has no credential mode to report — stating `bearer` for it would make a scripted
    /// process look like it disagreed with a document it never dials.
    pub auth_mode: Option<pet_providers::AuthMode>,
    /// The registered workspace id, when this process was told one.
    ///
    /// It is what a memory fact about "this project" is filed under, and the reason a
    /// workspace fact from another project cannot become context here: the injection asks
    /// for this id and gets nothing else. Empty means no workspace was registered, which
    /// means no workspace-scoped memory is injected — not "all of them".
    pub workspace_id: String,
    /// The character slot this process runs for, when the host has one. It narrows the
    /// memory scope to that persona; it never widens it.
    pub persona_id: Option<String>,
    /// Whether this launch reads what the assistant remembers into the model's prompt.
    ///
    /// A launch fact, not a per-turn query: the host states it with `--memory on|off`, and
    /// an unstated launch keeps the behaviour every earlier build had (`on`). When it is
    /// off no memory source is attached at all, so the system message carries no memory
    /// section — the same shape as a deployment with no memory rather than a section that
    /// says it was muted. Short-term conversation history is not this switch: it is read
    /// from the store per turn either way.
    pub memory_enabled: bool,
    /// How many child tasks one turn may run at once (D6, design §16.3).
    ///
    /// `2` is the default. `0` withholds `task.*` from model requests and records
    /// `HG-U-TASKS` in the runtime snapshot. Values above four are clamped
    /// by [`crate::tasks::TaskConfig`], because a fan-out nobody bounded is not a feature.
    pub task_children: usize,
    /// Idle drain allowance for subtask cancellation, in milliseconds (default 20 s). Every
    /// progress signal resets it; a parent's explicit wall clock remains the hard ceiling.
    pub task_cancel_drain_idle_ms: u64,
    /// Whether this launch registers the builtin `StepCeilingGuard` as a runtime hook.
    ///
    /// Off by default: the loop enforces the same ceiling inline, so a launch that states
    /// nothing keeps the turn exactly as it was (no registration, no hook machinery). On,
    /// the guard is installed for each session by `hooks_wiring`; it enforces the same rule
    /// the inline check enforces, so a turn that reaches the ceiling ends with the same
    /// terminal and the same events either way.
    pub step_ceiling_hook: bool,
    /// Whether a fish-school parent turn whose changed candidate was not already covered by a
    /// model-spawned reviewer whose result the model received gets an automatic reviewer.
    ///
    /// On by default: the user's fish-school switch is the only switch that matters in a
    /// deployment. A test that turns the school on solely to resolve reviewer roles for the
    /// goal evaluator can state `false` without losing role lookup.
    pub fish_auto_review: bool,
}

/// The result of one manual reconcile, plus what happened to the branch claim.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ReconcileReport {
    /// The record that landed (or the identical one that was already there).
    pub outcome: pet_loop::ReconcileOutcome,
    /// True only when this call handed a held claim back to the branch.
    pub claim_released: bool,
}

/// A per-process instance identity.
///
/// `instanceId` is the process instance identity: unique for one process
/// lifetime and never reused after exit (submit-acceptance §1). A constant would
/// make two restarts indistinguishable to `expectInstance` checks and to the
/// audit trail, so it is generated per call from pid + monotonic clock + counter.
pub fn fresh_instance_id() -> String {
    static COUNTER: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
    let counter = COUNTER.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|duration| duration.as_nanos())
        .unwrap_or(0);
    format!("instance:{:x}-{nanos:x}-{counter:x}", std::process::id())
}

/// The model this process is really using, from the loop's own configuration.
///
/// Shared by the panel's `runtime.describe` and the turn's snapshot source, so the two
/// cannot report a different "what is running now".
fn live_model_of(
    loop_config: &LoopConfig,
    protocol: &str,
    connection_id: Option<&str>,
) -> Option<config_service::ModelRef> {
    let model_id = loop_config.model_id.trim();
    if model_id.is_empty() {
        // A process that never stated a model is not claiming one; the snapshot
        // then says nothing rather than inventing agreement.
        return None;
    }
    Some(config_service::ModelRef {
        connection_id: connection_id.unwrap_or_default().to_string(),
        model_id: model_id.to_string(),
        protocol: protocol.to_string(),
    })
}

/// Answers "what does the turn about to start run under" from the stored configuration.
///
/// This is the seam plan D1 asks for. The turn no longer builds its own capability
/// description: it is handed the one `runtime.describe` also answers, from the same
/// `ConfigService::describe_with_turn` call — so the panel's snapshot, the request's
/// `tools` array, the prompt's capability section and the digest in each request's audit
/// row are one object with two readers instead of two descriptions that usually agree.
struct HarnessRuntimeSource {
    store: Store,
    /// The protocol this process's provider speaks, reported by `runtime.describe`.
    protocol: String,
    runtime: config_service::RuntimeFacts,
    host_tools: Option<String>,
    loop_config: LoopConfig,
    /// The same object the dispatch reads: the snapshot's policy and the dispatch's policy
    /// cannot be two derivations of the stored document if they are one call.
    policy: Arc<dyn pet_loop::LivePolicy>,
    max_frame_bytes: u64,
    max_pending_approvals: u64,
    /// The same plan table the dispatch reads (H0-W76): the snapshot offers the model the
    /// tools the dispatch will allow, so a plan turn is not offered `fs.write` and then
    /// refused when it uses it.
    plan: Arc<dyn pet_loop::PlanSource>,
}

impl HarnessRuntimeSource {
    fn of(
        config: &HarnessConfig,
        store: Store,
        policy: Arc<dyn pet_loop::LivePolicy>,
        plan: Arc<dyn pet_loop::PlanSource>,
    ) -> HarnessRuntimeSource {
        HarnessRuntimeSource {
            store,
            protocol: config.protocol.clone(),
            runtime: config_service::RuntimeFacts {
                connection_id: config.connection_id.clone(),
                provider_id: Some(config.loop_config.provider_id.clone()),
                // The mode the provider in **this** process was built with, so `runtime.describe`
                // can say "your saved `authMode` is not what I am sending" instead of leaving
                // the panel to trust the save's activation word.
                auth_mode: config.auth_mode,
                // The identity this process was launched with is the one its memory writes
                // carry, so the turn's snapshot must report that and not the newest document.
                workspace_id: Some(config.workspace_id.clone()),
                // The root is the other half of the same launch fact: `policy.workspace_root`
                // is fixed here too, and a save that moves it cannot take effect in this
                // process. Without it the activation check can only compare identities and
                // would call "same id, new directory" applied.
                workspace_root: Some(pet_kernel::paths::display_path(&config.workspace)),
            },
            host_tools: config.host_tools.clone(),
            loop_config: config.loop_config.clone(),
            policy,
            max_frame_bytes: config.limits.max_frame_bytes,
            max_pending_approvals: config.limits.max_pending_approvals,
            plan,
        }
    }
}

impl pet_loop::RuntimeSnapshotSource for HarnessRuntimeSource {
    fn snapshot_for_turn(
        &self,
        session_id: Option<&str>,
        tools: &pet_kernel::ports::ToolRegistry,
    ) -> Result<pet_loop::EffectiveRuntimeSnapshot, String> {
        let service = config_service::ConfigService::new(self.store.clone())
            .with_runtime(self.runtime.clone());
        let mut policy = self.policy.policy_now();
        // Plan mode narrows exactly as it does at dispatch: the snapshot's offered tools,
        // its withheld list and the capability sentence are the ones the dispatch will
        // honour (H0-W76).
        if session_id.is_some_and(|session| self.plan.plan_mode(session)) {
            policy.plan_mode = true;
        }
        let inputs = config_service::RuntimeInputs {
            session_id: session_id.map(str::to_string),
            policy: &policy,
            tools,
            registry_revision: pet_loop::snapshot::registry_revision(tools),
            live_model: live_model_of(
                &self.loop_config,
                &self.protocol,
                self.runtime.connection_id.as_deref(),
            ),
            limits: json!({
                "maxTurnRequests": self.loop_config.request_limit(),
                "maxTurnTokens": self.loop_config.budget.max_tokens,
                "maxFrameBytes": self.max_frame_bytes,
                "maxPendingApprovals": self.max_pending_approvals,
            }),
            host_services: json!({
                "webSearchEngine": if pet_tools::HostTools::parse(self.host_tools.as_deref())
                    .web_search
                    .is_some()
                {
                    "host"
                } else {
                    "none"
                },
            }),
        };
        service
            .describe_with_turn(&inputs, pet_loop::TurnFacts::of(&self.loop_config))
            .map_err(|error| format!("the runtime snapshot could not be built: {error}"))
    }
}

impl HarnessConfig {
    fn verifier(&self) -> Arc<pet_loop::ProcessVerifier> {
        Arc::new(match self.verifier_timeout_ms {
            Some(timeout_ms) => pet_loop::ProcessVerifier::with_timeout_ms(timeout_ms),
            None => pet_loop::ProcessVerifier::new(),
        })
    }

    /// The one artifact checker this process's goal acceptance uses.
    ///
    /// Built from the configured executable so a test judges with the harness binary rather
    /// than with itself; `None` is the shipped case, `this same executable`.
    fn artifact_verifier(&self) -> pet_loop::ArtifactVerifier {
        match &self.artifact_verifier_exe {
            Some(exe) => pet_loop::ArtifactVerifier::with_exe(exe.clone()),
            None => pet_loop::ArtifactVerifier::new(),
        }
    }

    /// The shipped defaults; nothing about the host product is read here.
    ///
    /// The product's three switches arrive through the launch environment
    /// (`pet_permission::DISABLED_CAPABILITIES_ENV`), and the only process that was launched
    /// by it reads them: `main.rs`'s `build_config`, which passes the text to
    /// [`HarnessConfig::new_with_declaration`]. A default constructor that read them would
    /// give every call site — tests above all — its own answer to a launch question.
    pub fn new(root: impl Into<PathBuf>, workspace: impl Into<PathBuf>) -> HarnessConfig {
        HarnessConfig::new_with_declaration(root, workspace, None)
    }

    /// The shipped defaults, plus the host product's switch declaration.
    ///
    /// `declared` is the text the launched process read once from
    /// `pet_permission::DISABLED_CAPABILITIES_ENV`: `None` and a blank string both mean the
    /// product narrowed nothing, and text that cannot be parsed fails closed
    /// (`pet_permission::PolicyConfig::apply_host_declaration`).
    pub fn new_with_declaration(
        root: impl Into<PathBuf>,
        workspace: impl Into<PathBuf>,
        declared: Option<&str>,
    ) -> HarnessConfig {
        let root = root.into();
        let workspace = workspace.into();
        let workspace_text = pet_kernel::paths::display_path(&workspace);
        let loop_config = LoopConfig {
            system_prompt: system_prompt_for(&workspace_text),
            ..LoopConfig::default()
        };
        HarnessConfig {
            root,
            workspace,
            profile_id: "profile:local".to_string(),
            instance_id: fresh_instance_id(),
            // A floor only: the store resolves the epoch it actually grants.
            instance_epoch: 1,
            backend_id: "backend:local-harness".to_string(),
            workflow: ApprovalPolicy::Ask,
            interactive: true,
            limits: pet_rpc::Limits::default(),
            loop_config,
            verifier_timeout_ms: None,
            review_budget: crate::review::ReviewBudget::default(),
            artifact_verifier_exe: None,
            policy: PolicyConfig::for_workspace_with_declaration(&workspace_text, 1, declared),
            test_tools: false,
            recall_quiescence_window_ms: crate::recall::DEFAULT_RECALL_QUIESCENCE_WINDOW_MS,
            host_tools: None,
            // The first protocol, unchanged: a launch that says nothing about protocols
            // reports exactly what it reported before this field existed.
            protocol: config_service::SUPPORTED_PROTOCOLS[0].to_string(),
            connection_id: None,
            // A config that never names a provider: the launch paths fill this in once they
            // know there is a provider to state a mode for.
            auth_mode: None,
            workspace_id: String::new(),
            persona_id: None,
            // Unstated is `on`: every launch before this field existed injected memory, and
            // a flag nobody passed must not silently turn it off.
            memory_enabled: true,
            task_children: crate::tasks::DEFAULT_PARALLEL_CHILDREN,
            task_cancel_drain_idle_ms: crate::tasks::SUBTASK_CANCEL_DRAIN.as_millis() as u64,
            step_ceiling_hook: false,
            fish_auto_review: true,
        }
    }
}

/// What the model is told about where it is.
///
/// Measured, not hypothetical: with only the default one-liner a real model spent every
/// round of a coding task guessing absolute paths (`D:/workspace/report.docx`,
/// `D:/dsh-pet-4.5/evidence/45/r0-runtime/workspace/report.docx`) and was refused each
/// time (`evidence/45/d1-coding/FINDING-relative-paths.md`). It was never told the root,
/// so it could not have done better. The root is constant for the life of a turn, so
/// stating it keeps the cache prefix stable.
///
/// This is the *caller's* layer only. The identity and the working protocol are the loop's
/// own, versioned base prompt (H0-A01), and the capability facts are generated from the
/// live configuration there (H0-A03). In particular, only the live capability layer
/// states whether paths outside the workspace are allowed.
fn system_prompt_for(workspace: &str) -> String {
    format!(
        "The workspace root is {workspace}. Tool paths may be absolute or relative to that root. \
         `exec.run` uses that root when `cwd` is omitted."
    )
}

/// A reconcile refusal has to stay legible on the wire: "wrong scope" and "nothing to
/// close" are different answers, and a client that cannot tell them apart will retry
/// the wrong thing (D4.5-A1).
fn reconcile_fault(error: pet_loop::ReconcileError) -> RpcFault {
    match error {
        pet_loop::ReconcileError::NotOwned(detail) => {
            RpcFault::new(RpcCode::NotAttached, detail).with_data(json!({"reason": "scope"}))
        }
        pet_loop::ReconcileError::NotReconcilable { state, detail } => {
            RpcFault::new(RpcCode::ProtocolViolation, detail)
                .with_data(json!({"reason": "not_unknown", "state": state}))
        }
        pet_loop::ReconcileError::Conflict(detail) => {
            RpcFault::new(RpcCode::ProtocolViolation, detail)
                .with_data(json!({"reason": "already_reconciled"}))
        }
        pet_loop::ReconcileError::Store(detail) => RpcFault::new(RpcCode::InternalError, detail),
    }
}

fn store_error(error: StoreError) -> RpcFault {
    let code = match &error {
        StoreError::LeaseHeld { .. } => RpcCode::ProtocolViolation,
        StoreError::Corrupt { .. } => RpcCode::InternalError,
        StoreError::SubmissionConflict(_) => RpcCode::InvalidParams,
        StoreError::StorageFull(_) => RpcCode::Backpressure,
        _ => RpcCode::InternalError,
    };
    RpcFault::new(code, error.to_string()).with_data(json!({"storageCode": error.code()}))
}

// ---------------------------------------------------------------------------
// Budget top-up (D3)
// ---------------------------------------------------------------------------

/// The submission field that asks for the one budget top-up a spent round may be given.
///
/// It rides on `session.submit` rather than a method of its own because a top-up *is* a
/// submission: it starts the turn that spends the grant, and `session.submit` is the only
/// way a turn is started. The payload object is open by contract (`ipc.schema.json`
/// describes `submission.payload` as an object), so a field the loop does not recognise
/// stays ignored — which is what every client that never asks for a top-up sends.
pub const BUDGET_TOP_UP_FIELD: &str = "budgetTopUp";

/// The durable ledger of granted top-ups, beside the store this process owns.
///
/// A file, not a store table: the grant is this harness's own decision about its own
/// budget, nothing in the event log or the turn tables models it, and a new table would
/// be a schema change for one record kind. One fsynced line per grant is enough to answer
/// the only question the ledger is asked — "has this round already had its one top-up?" —
/// and it is readable by a person.
const BUDGET_TOP_UP_LEDGER_FILE: &str = "budget-top-up.jsonl";

/// One top-up ask as the submission payload carries it.
struct BudgetTopUpAskOnWire {
    stopped_turn_id: String,
    requested_by: String,
    ask: pet_loop::BudgetTopUpAsk,
}

/// Reads `payload.budgetTopUp`.
///
/// Absent or `null` is the legacy shape and fine — every client that never asks for a
/// top-up submits exactly what it always did. Present-but-wrong is refused by name: a
/// grant whose size this build had to guess would put a number in the durable record that
/// nobody asked for.
fn parse_budget_top_up(payload: &Value) -> Result<Option<BudgetTopUpAskOnWire>, String> {
    let Some(value) = payload.get(BUDGET_TOP_UP_FIELD) else {
        return Ok(None);
    };
    if value.is_null() {
        return Ok(None);
    }
    let object = value
        .as_object()
        .ok_or_else(|| format!("`{BUDGET_TOP_UP_FIELD}` must be an object"))?;
    let stopped_turn_id = object
        .get("stoppedTurnId")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|text| !text.is_empty())
        .ok_or_else(|| {
            format!(
                "`{BUDGET_TOP_UP_FIELD}.stoppedTurnId` is missing: a top-up extends one \
                 specific spent round, and without it this build would have to guess which"
            )
        })?
        .to_string();
    let requested_by = object
        .get("requestedBy")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|text| !text.is_empty())
        .ok_or_else(|| {
            format!(
                "`{BUDGET_TOP_UP_FIELD}.requestedBy` is missing: only `user` may raise a \
                 ceiling, so an ask that does not name who is asking is refused"
            )
        })?
        .to_string();
    Ok(Some(BudgetTopUpAskOnWire {
        stopped_turn_id,
        requested_by,
        ask: pet_loop::BudgetTopUpAsk::parse(value)?,
    }))
}

/// The reason codes a `turn_terminal` payload carries, in the order it stated them.
fn terminal_reason_codes(payload: &Value) -> Vec<String> {
    payload
        .get("reasonCodes")
        .and_then(Value::as_array)
        .map(|codes| {
            codes
                .iter()
                .filter_map(|code| {
                    code.get("code")
                        .and_then(Value::as_str)
                        .or_else(|| code.as_str())
                        .map(str::to_string)
                })
                .collect()
        })
        .unwrap_or_default()
}

impl Harness {
    fn budget_top_up_ledger_path(&self) -> PathBuf {
        self.inner.config.root.join(BUDGET_TOP_UP_LEDGER_FILE)
    }

    /// Every row of the top-up ledger, or the reason the ledger cannot be trusted.
    ///
    /// A missing file is an empty ledger — nothing was ever granted. Every other read
    /// failure, a line that is not JSON, and a row this build cannot decode are errors:
    /// a ledger that cannot be read is not an empty ledger, and treating it as one would
    /// let a round spend a second top-up it may already have used.
    fn read_budget_top_ups(&self) -> Result<Vec<pet_loop::BudgetTopUpGrant>, String> {
        let path = self.budget_top_up_ledger_path();
        let text = match std::fs::read_to_string(&path) {
            Ok(text) => text,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(Vec::new()),
            Err(error) => {
                return Err(format!(
                    "the budget top-up ledger at {} could not be read: {error}",
                    pet_kernel::paths::display_path(&path)
                ));
            }
        };
        let mut grants = Vec::new();
        for (index, line) in text.lines().enumerate() {
            let line = line.trim();
            if line.is_empty() {
                continue;
            }
            let unreadable = |error: String| {
                format!(
                    "the budget top-up ledger at {} has an unreadable line {}: {error}",
                    pet_kernel::paths::display_path(&path),
                    index + 1
                )
            };
            let value: Value =
                serde_json::from_str(line).map_err(|error| unreadable(error.to_string()))?;
            let grant = pet_loop::BudgetTopUpGrant::from_value(&value).map_err(unreadable)?;
            grants.push(grant);
        }
        Ok(grants)
    }

    fn ledger_read_fault(error: String) -> RpcFault {
        RpcFault::new(
            RpcCode::InternalError,
            format!("the budget top-up was not granted: {error}"),
        )
        .with_data(json!({"reason": "ledger_unreadable"}))
    }

    /// Every granted top-up this store root has recorded, oldest first.
    ///
    /// This accessor is for inspection. The granting decision reads the ledger through
    /// [`Self::read_budget_top_ups`], which fails closed instead of treating an
    /// unreadable file or row as an empty ledger.
    pub fn budget_top_ups(&self) -> Vec<pet_loop::BudgetTopUpGrant> {
        match self.read_budget_top_ups() {
            Ok(grants) => grants,
            Err(error) => {
                eprintln!("pet-harness: {error}");
                Vec::new()
            }
        }
    }

    /// The earlier grant this round's chain already has, if any.
    ///
    /// The chain is keyed on the round the person originally asked for: a grant for the
    /// root turn and a grant that paid for *this* stopped turn are the same fact — the
    /// round had its one top-up.
    ///
    /// A grant is only spent once its granted turn has a start row in `turns`. This is the
    /// same recovery rule [`crate::goals::recovery`] applies to a goal reservation: a
    /// write that never bought a turn is refundable, while a turn row means the turn was
    /// admitted, terminal or not. Without it a crash between the fsynced grant and
    /// `record_turn_start` left the ledger naming a turn that never existed, and every
    /// retry was refused as `already_granted`.
    fn prior_budget_top_up(
        &self,
        stopped_turn_id: &str,
    ) -> Result<Option<pet_loop::BudgetTopUpGrant>, RpcFault> {
        let grants = self
            .read_budget_top_ups()
            .map_err(Self::ledger_read_fault)?;
        for grant in grants.into_iter().filter(|grant| {
            grant.root_turn_id == stopped_turn_id
                || grant.stopped_turn_id == stopped_turn_id
                || grant.granted_turn_id == stopped_turn_id
        }) {
            if self
                .inner
                .store
                .turn(&grant.granted_turn_id)
                .map_err(store_error)?
                .is_some()
            {
                return Ok(Some(grant));
            }
        }
        Ok(None)
    }

    /// Decides one top-up ask against the stopped round's durable record and the ledger,
    /// and **writes the grant before anything spends it**.
    ///
    /// The order matters: the turn that is about to run the grant must not be able to
    /// spend a top-up the ledger does not know about, or a crash between the two would
    /// leave a round that can be topped up twice.
    fn grant_budget_top_up(
        &self,
        identity: &Identity,
        ask: &BudgetTopUpAskOnWire,
        granted_turn_id: &str,
    ) -> Result<pet_loop::BudgetTopUpGrant, RpcFault> {
        let terminal = self
            .inner
            .store
            .read_turn_terminal(
                &identity.session_id,
                &identity.branch_id,
                Some(&ask.stopped_turn_id),
            )
            .map_err(store_error)?;
        let Some(terminal) = terminal else {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                format!(
                    "{} names a turn this branch has no terminal for: {}",
                    BUDGET_TOP_UP_FIELD, ask.stopped_turn_id
                ),
            )
            .with_data(json!({"reason": "unknown_stopped_turn"})));
        };
        let terminal_state = terminal
            .payload
            .get("terminalState")
            .and_then(Value::as_str)
            .unwrap_or_default()
            .to_string();
        let codes = terminal_reason_codes(&terminal.payload);
        let stopped = pet_loop::StoppedRound {
            turn_id: &ask.stopped_turn_id,
            terminal_state: &terminal_state,
            reason_codes: &codes,
        };
        let prior = self.prior_budget_top_up(&ask.stopped_turn_id)?;
        let grant = pet_loop::decide_budget_top_up(
            &stopped,
            granted_turn_id,
            &ask.requested_by,
            &ask.ask,
            prior.as_ref(),
            &self.inner.config.loop_config.budget,
        )
        .map_err(|refusal| {
            RpcFault::new(RpcCode::InvalidParams, refusal.detail()).with_data(json!({
                "reason": refusal.code(),
                "stoppedTurnId": ask.stopped_turn_id,
            }))
        })?;
        self.append_budget_top_up(&grant)?;
        Ok(grant)
    }

    /// Lands one grant durably. A failure here refuses the top-up: a grant nobody can read
    /// back is a grant that can be spent twice.
    fn append_budget_top_up(&self, grant: &pet_loop::BudgetTopUpGrant) -> Result<(), RpcFault> {
        let path = self.budget_top_up_ledger_path();
        let line = serde_json::to_string(&grant.to_value()).map_err(|error| {
            RpcFault::new(
                RpcCode::InternalError,
                format!("the budget top-up record could not be serialised: {error}"),
            )
        })?;
        let written = (|| -> std::io::Result<()> {
            use std::io::Write;
            if let Some(parent) = path.parent() {
                std::fs::create_dir_all(parent)?;
            }
            let mut file = std::fs::OpenOptions::new()
                .create(true)
                .append(true)
                .open(&path)?;
            writeln!(file, "{line}")?;
            file.sync_all()
        })();
        written.map_err(|error| {
            RpcFault::new(
                RpcCode::InternalError,
                format!(
                    "the budget top-up was not granted: its record could not be written to \
                     {} ({error})",
                    pet_kernel::paths::display_path(&path)
                ),
            )
            .with_data(json!({"reason": "ledger_unwritable"}))
        })
    }

    fn budgeted_parent_runner(
        &self,
        identity: &Identity,
        grant: Option<&pet_loop::BudgetTopUpGrant>,
    ) -> Result<TurnRunner, String> {
        // Every parent turn — the one-shot `run_once` and the RPC submission — is built
        // here, so this is where the launch's builtins are installed for the turn's session:
        // once, before the runner that reads the registry exists.
        self.inner.hooks.install_builtins(&identity.session_id);
        let mut config = self.inner.config.loop_config.clone();
        config.fish_school_enabled = self.inner.tasks.fish_school_enabled();
        // Top-up turns deliberately run without the task table.
        config.fish_review =
            (config.fish_school_enabled && self.inner.config.fish_auto_review && grant.is_none())
                .then(|| fish_review::port(Arc::clone(&self.inner.tasks)));
        // The settings document's ceiling bounds this turn unless the launch stated one for
        // it, and it is folded in *before* a granted top-up so the grant adds on top of the
        // ceiling instead of being swallowed by it.
        config_service::apply_stated_wall_clock(
            &mut config,
            config_service::configured_wall_clock_ms(&self.inner.store),
        );
        if let Some(grant) = grant {
            config.budget = config.budget.topped_up(grant);
        }
        config.provider_refuses_before_dispatch = true;
        let runner = Harness::build_runner(
            &self.inner,
            self.inner.provider.clone(),
            config,
            if grant.is_none() {
                self.inner.tool_table.task_control()
            } else {
                None
            },
            grant.is_none(),
        );
        self.attach_parent_pool(identity, runner, self.inner.provider.clone())
    }

    fn parent_budget_provider(
        &self,
        identity: &Identity,
        request_limit: Option<u64>,
        wall_clock_ms: Option<u64>,
        inner: Arc<dyn Provider>,
    ) -> Result<Arc<dyn Provider>, String> {
        let pool = self.inner.tasks.begin_turn_with_wall_clock(
            &task_pool_key(identity),
            &self.inner.config.workspace,
            request_limit,
            wall_clock_ms,
        )?;
        Ok(ParentBudgetedProvider::wrap(
            inner,
            pool,
            Arc::clone(&self.inner.tasks),
        ))
    }

    fn attach_parent_pool(
        &self,
        identity: &Identity,
        runner: TurnRunner,
        inner: Arc<dyn Provider>,
    ) -> Result<TurnRunner, String> {
        let provider = self.parent_budget_provider(
            identity,
            runner.request_limit(),
            runner.config().wall_clock_limit_ms(),
            inner,
        )?;
        Ok(runner.with_provider(provider))
    }
}

/// The one `last_text` key `FanoutDisplay` writes streamed answer text under and
/// `display_snapshot` reads back. Keep in sync with `FanoutDisplay`'s `assistant_text` arm.
pub(crate) fn assistant_display_key(session_id: &str) -> String {
    format!("{session_id}:assistant_text")
}

/// The key the task service files a parent turn under.
///
/// The identity's own turn id is what `pet-tools` puts in `ctx.identity.turn_id`, and that
/// is the `parentTurnId` a spawn carries, so the two halves of the budget name the same
/// turn only if this produces the same string. When an identity carries no turn id,
/// `pet-tools` falls back to `<session>/<branch>`; this is that same fallback, stated here
/// because a parent that charged one key while its children reserved under another would
/// be two pools again — the exact defect this wiring exists to remove.
fn task_pool_key(identity: &Identity) -> String {
    identity
        .turn_id
        .clone()
        .unwrap_or_else(|| format!("{}/{}", identity.session_id, identity.branch_id))
}

/// A parent turn's provider: every request it makes is charged to the pool its children
/// reserve from, before the request is sent.
///
/// This is the parent half of `tasks::runner`'s `BudgetedProvider`, and the rule is the
/// same one, deliberately: charge first, refuse before dispatch, and never refund a
/// failure — a request that went wrong still spent the endpoint's time and the user's
/// budget. Before this wrapper the parent's own dispatch was billed nowhere, so a turn with
/// `maxModelRequests: 2` could make its two requests *and* hand a child a second pool of
/// two: the ceiling the user stated bounded each half and neither total.
///
/// What it does **not** do is keep a second counter. `pet-loop` already owns the turn's
/// request ceiling and reports `budget_user_limit` from it; this wrapper owns only the
/// shared pool, and it refuses a request only when the pool — including what children have
/// reserved — has nothing left. On a refusal of an explicit finite pool it attaches the
/// pool's [`pet_kernel::ports::ParentBudgetFacts`] to the error so the loop can close the
/// turn as `budget_exhausted` with a real snapshot; an unbounded default pool never refuses.
/// Turns a pool refusal into the provider error the loop classifies, with the refusal-time
/// parent facts frozen in the same critical section as the charge.
fn parent_budget_refusal_error(
    error: &crate::tasks::BudgetError,
    facts: Option<pet_kernel::ports::ParentBudgetFacts>,
) -> ProviderError {
    let accounting_overflow = error.accounting_overflow;
    let class = if accounting_overflow {
        ProviderErrorClass::RequestRejected
    } else {
        ProviderErrorClass::ParentBudgetExhausted
    };
    let mut refusal = ProviderError::new(class, format!("parent budget: {}", error.message()));
    if let Some(facts) = facts {
        refusal = refusal.with_parent_budget(facts);
    }
    refusal
}

struct ParentBudgetedProvider {
    inner: Arc<dyn Provider>,
    pool: Arc<Mutex<crate::tasks::BudgetPool>>,
    tasks: Arc<crate::tasks::TaskService>,
}

impl ParentBudgetedProvider {
    fn wrap(
        inner: Arc<dyn Provider>,
        pool: Arc<Mutex<crate::tasks::BudgetPool>>,
        tasks: Arc<crate::tasks::TaskService>,
    ) -> Arc<dyn Provider> {
        Arc::new(ParentBudgetedProvider { inner, pool, tasks })
    }
}

impl Provider for ParentBudgetedProvider {
    fn provider_id(&self) -> &str {
        self.inner.provider_id()
    }

    fn default_model_id(&self) -> &str {
        self.inner.default_model_id()
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        self.inner.model_limits()
    }

    fn model_capabilities(&self) -> Option<ModelCapabilities> {
        self.inner.model_capabilities()
    }

    fn dispatch_accounting(&self) -> pet_kernel::ports::DispatchAccounting {
        self.inner.dispatch_accounting()
    }

    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        self.charge_and_stream(request, sink, cancel, false)
    }

    fn stream_parent_wrap_up<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        self.charge_and_stream(request, sink, cancel, true)
    }
}

impl ParentBudgetedProvider {
    fn charge_and_stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
        wrap_up: bool,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            let pool = Arc::clone(&self.pool);
            let tasks = Arc::clone(&self.tasks);
            pet_kernel::ports::with_model_dispatch_authority(
                self.inner.dispatch_accounting(),
                cancel.clone(),
                request.attempts_remaining,
                move || {
                    // The charge and, on refusal, the frozen ParentBudgetFacts come from one
                    // service critical section (parents -> pool). Reading the facts after
                    // releasing the pool let a child settle and refund in between, turning a
                    // genuine zero-balance refusal into a contradictory "2 left".
                    match tasks.charge_parent_pool(&pool, wrap_up) {
                        Ok(()) => Ok(()),
                        Err(failure) => {
                            let (error, facts) = failure.into_parts();
                            Err(Box::new(parent_budget_refusal_error(&error, facts)))
                        }
                    }
                },
                || self.inner.stream(request, sink, cancel),
            )
            .await
        })
    }
}

/// Which sessions the host has put in **plan mode** (H0-W76), for this process only.
///
/// Plan mode is a statement about one session that the user can flip between two turns, so
/// it is neither a launch flag nor a stored preference: the product states it with each
/// submission and this table remembers the latest statement. Nothing is written to the
/// store, so a crash cannot leave a machine read-only, and a restart starts every session
/// out of plan mode — the product re-states it on the next submission.
///
/// It is deliberately **not** a second gate: it answers [`pet_loop::PlanSource`], and the
/// loop turns its answer into `PolicyConfig::plan_mode`, which the one existing judgement
/// (`PolicyConfig::host_switch`) already refuses writes and processes with. So the refused
/// call, the withheld declaration and the sentence in the capability section are one
/// answer, not three.
#[derive(Default)]
struct PlanSessions {
    active: Mutex<std::collections::BTreeSet<String>>,
}

impl PlanSessions {
    fn set(&self, session_id: &str, active: bool) {
        let Ok(mut set) = self.active.lock() else {
            // A poisoned lock means another thread panicked while updating this table.
            // Fail closed for the *statement* (no session is treated as plan mode) would be
            // the wrong direction — the gate is the dispatch, which reads this answer — so
            // the honest choice is to keep the last known set rather than invent "off".
            return;
        };
        if active {
            set.insert(session_id.to_string());
        } else {
            set.remove(session_id);
        }
    }
}

impl pet_loop::PlanSource for PlanSessions {
    fn plan_mode(&self, session_id: &str) -> bool {
        match self.active.lock() {
            Ok(set) => set.contains(session_id),
            // Unreadable state: report "not in plan mode" only where nothing was ever
            // stated. A poisoned lock is reported as plan mode ON, which is the strict
            // direction: it refuses side effects rather than allowing them.
            Err(_) => true,
        }
    }
}

struct HarnessInner {
    permission_catalogue: Vec<String>,
    config: HarnessConfig,
    store: Store,
    provider: Arc<dyn pet_kernel::Provider>,
    runner: Arc<TurnRunner>,
    /// The declared MCP servers, one instance per process: the connections are long-lived and
    /// the state rows have to describe the connections the turn actually used.
    mcp: pet_tools::mcp::McpServers,
    /// The transport this process is attached to, if any.
    ///
    /// An `Arc` around the cell so the loop's question bridge can hold *it* rather than the
    /// harness: a broker stored inside the runner that held `Arc<HarnessInner>` would make the
    /// harness un-freeable (runner → broker → inner → runner), and a test suite that opens
    /// hundreds of harnesses would keep every store handle alive.
    fanout: Arc<Mutex<Option<Arc<dyn Fanout>>>>,
    settlement: Settlement,
    turn_lifecycle: TurnLifecycle,
    goal_claims: goals::conversation::GoalClaims,
    last_text: Mutex<HashMap<String, String>>,
    shutdown: Mutex<bool>,
    recovery: Mutex<Option<pet_loop::RecoveryOutcome>>,
    /// D6: one task service per process, shared by every turn it serves. The children it spawns
    /// live in this process and in this store, which is what makes the budget and the cancel
    /// sequence one story rather than one per caller.
    tasks: Arc<crate::tasks::TaskService>,
    /// What child turns are built from. Refreshed by [`Harness::rebuild_runner`], so a child
    /// never inherits a provider, a policy or a model the operator has already changed.
    task_parts: Arc<Mutex<Option<crate::tasks::TaskRunnerParts>>>,
    tool_table: ToolTable,
    /// W18/W19: the background processes this deployment owns (`exec.start`).
    ///
    /// One instance for the life of the harness, handed back to every rebuild of the tool
    /// table: a fresh registry would forget every running process, and forgetting it is not a
    /// neutral act — the entries would vanish from `exec.list` while their processes kept
    /// running.
    background: Arc<pet_tools::background::BackgroundProcesses>,
    /// One async input source for task receipts, exec terminals, and the blocking wait entry.
    async_inputs: Arc<async_inputs::AsyncInputs>,
    /// Which sessions the host has put in plan mode (H0-W76). Read by the turn's policy and
    /// by the runtime snapshot, so "not offered" and "refused" are one answer.
    plan: Arc<PlanSessions>,
    /// The last request each conversation made, for the prefix guard (CACHE Task 1).
    ///
    /// One per process, shared with every runner this harness builds: a runner is rebuilt per
    /// turn (its provider charges that turn's pool), so a memory held by a runner would be
    /// per-turn memory and the first request of every turn would have nothing to compare.
    context_memory: Arc<pet_loop::ContextMemory>,
    /// The loop's runtime hook points, wired once per process.
    ///
    /// One registry for every runner this harness builds (a rebuild must not forget a host's
    /// registration), and registrations are keyed by session inside it, so one session's hook
    /// cannot act on another's turn.
    hooks: hooks_wiring::HookWiring,
    /// The latest cache-safe main request per (session, branch), captured before each round
    /// request leaves for the provider. `/btw` reuses it without touching the conversation.
    side_snapshots: side_question::SnapshotStore,
    /// In-flight `/btw` side questions keyed by sideQuestionId: independent cancel tokens
    /// and their exact (session, branch) ownership, plus a bounded finished ledger.
    side_questions: side_question::RegistryHandle,
    /// Serialises history clear/delete against side-question terminal decisions and event
    /// publication, so no terminal event can cross a cleanup watermark.
    side_history: side_question::HistoryGateHandle,
    /// Manual compactions and recall/fork reservations in flight, keyed by `session:branch`
    /// (recall/fork uses a NUL-delimited auxiliary key on the same branch), mapping to the
    /// operation id. Held for the whole operation so a second compact answers `alreadyRunning`
    /// and no turn can start on the same branch until the cut is durable, cancelled, or the
    /// declaration is committed; releases notify waiters through the table's watch version.
    compacting: compact::CompactionTable,
}

/// The live durable fanout for facts published outside the turn loop's own emit path.
///
/// Holding the fanout **cell** rather than the harness keeps the journal free of an ownership
/// cycle while still delivering every journal-published event to whatever transport is
/// attached. The notifier is invoked under the branch publication gate, so its delivery order
/// is the sequence order.
fn durable_published_notifier(
    fanout: &Arc<Mutex<Option<Arc<dyn Fanout>>>>,
) -> crate::background_journal::PublishedNotifier {
    let fanout = Arc::clone(fanout);
    Arc::new(move |event: &EventEnvelope| {
        let attached = fanout.lock().ok().and_then(|cell| cell.clone());
        if let Some(fanout) = attached {
            fanout.durable(event);
        }
    })
}

#[derive(Clone)]
pub struct Harness {
    inner: Arc<HarnessInner>,
}

impl Harness {
    /// Opens the store (lease, format gate, recovery) and builds the runner.
    pub fn open(mut config: HarnessConfig) -> Result<Harness, StoreError> {
        let mut options = StoreOptions::new(
            &config.root,
            &config.profile_id,
            &config.instance_id,
            config.instance_epoch,
        );
        // The two retention numbers are advertised to every client in `hello`, so they
        // are turned into a window the store really enforces rather than a promise
        // nobody reads.
        options.retention = Some(pet_store::RetentionPolicy::from_limits(
            config.limits.retention_events,
            config.limits.retention_seconds,
        ));
        let store = Store::open(options)?;
        pet_store::tasks::remember_harness_backend(&store, &config.backend_id)?;
        // The store owns the epoch: take the one it granted so the service info,
        // the recovery identity and every event agree on a monotonic number.
        config.instance_epoch = store.instance_epoch();
        let provider: Arc<dyn pet_kernel::Provider> = Arc::new(
            pet_providers::ScriptedProvider::new(pet_providers::Script::new(vec![
                pet_providers::ScriptedTurn::text("no script was configured for this turn"),
            ])),
        );
        // The model can only claim "the full history is in the durable log" if a tool
        // can read that log. The store exists by now, so the recall source is wired at
        // construction rather than left for a caller to remember (X10/A06).
        let declared = pet_tools::HostTools::parse(config.host_tools.as_deref());
        let mcp = crate::mcp_source::from_declaration(&declared);
        // The service backs the task declarations; policy controls which reach model requests.
        // A child spends the parent's model-request ceiling, not a second budget.
        let task_parts: Arc<Mutex<Option<crate::tasks::TaskRunnerParts>>> =
            Arc::new(Mutex::new(None));
        let tasks = crate::tasks::TaskService::new(
            crate::tasks::TaskConfig::new(config.task_children)
                .with_cancel_drain_idle_ms(config.task_cancel_drain_idle_ms),
            Arc::new(crate::tasks::TurnChildRunner::new(Arc::clone(&task_parts))),
            config.root.join("tasks"),
        )
        .with_store(store.clone());
        let tool_table = ToolTable::new(&tasks, &config);
        let background = Arc::new(pet_tools::background::BackgroundProcesses::new());
        crate::background_journal::recover_open_execs(&store).map_err(StoreError::IllegalState)?;
        let fanout: Arc<Mutex<Option<Arc<dyn Fanout>>>> = Arc::new(Mutex::new(None));
        let published_notifier = durable_published_notifier(&fanout);
        tasks.set_published_notifier(Arc::clone(&published_notifier));
        let async_inputs = Arc::new(
            async_inputs::AsyncInputs::new(
                store.clone(),
                Arc::clone(&tasks),
                Arc::clone(&background),
            )
            .with_published_notifier(Arc::clone(&published_notifier)),
        );
        let tools = ToolTable::tools_for(
            &store,
            &config.workspace,
            config.test_tools,
            config.host_tools.as_deref(),
            Some(&mcp),
            HostPorts {
                memory: MemoryIdentity {
                    workspace_id: &config.workspace_id,
                    persona_id: config.persona_id.as_deref(),
                },
                tasks: tool_table.task_control(),
                background: Arc::clone(&background),
                async_inputs: Some(async_inputs.async_inputs()),
                published: Some(published_notifier),
                offer_goals: ToolTable::offer_goals(&config, true),
            },
        );
        let policy = Harness::policy_with_declared_endpoints(&config);
        let permission_catalogue = tools.names();
        let source = config_service::StorePolicySource::new(
            store.clone(),
            policy.clone(),
            config.workspace_id.clone(),
            permission_catalogue.clone(),
        );
        source.validate_stored_rules()?;
        let live_policy: Arc<dyn pet_loop::LivePolicy> = Arc::new(source);
        // H0-W76: one plan table for the process, read by the runner and by the snapshot.
        let plan: Arc<PlanSessions> = Arc::new(PlanSessions::default());
        // The hook registry this process's turns consult. Built here so the first runner and
        // every rebuilt one share it; a launch that stated nothing gets an empty one, which
        // is what keeps a hookless turn byte-for-byte the one this loop sent before hooks.
        let hooks = hooks_wiring::HookWiring::build(&config);
        let side_snapshots: side_question::SnapshotStore =
            Arc::new(Mutex::new(side_question::SnapshotCache::new()));
        let runner = Arc::new(
            TurnRunner::new(
                store.clone(),
                Arc::clone(&provider),
                tools,
                policy.clone(),
                config.verifier(),
                config.loop_config.clone(),
            )
            // The turn reads its declarations and capability section from the same
            // snapshot `runtime.describe` answers …
            .with_snapshot_source(Arc::new(HarnessRuntimeSource::of(
                &config,
                store.clone(),
                live_policy.clone(),
                Arc::clone(&plan) as Arc<dyn pet_loop::PlanSource>,
            )))
            // … and it re-reads the policy generation before each dispatch and again
            // before each side effect, so a revocation reaches a turn that is running.
            .with_live_policy(Arc::clone(&live_policy))
            // … and it asks the same table whether the user is still in plan mode, so a
            // write is refused in layer A rather than executed and apologised for.
            .with_plan_source(Arc::clone(&plan) as Arc<dyn pet_loop::PlanSource>)
            .with_child_results(async_inputs.child_results())
            .with_async_inputs(async_inputs.async_inputs())
            .with_rewind(Arc::new(rewind_service::RewindService(store.clone())))
            .with_hooks(Arc::clone(hooks.registry()))
            .with_request_observer(side_question::SnapshotObserver::into_observer(
                Arc::clone(&side_snapshots),
                store.clone(),
            )),
        );
        let harness = Harness {
            inner: Arc::new(HarnessInner {
                permission_catalogue,
                config,
                store,
                provider: provider.clone(),
                runner,
                mcp,
                fanout,
                settlement: Settlement::default(),
                turn_lifecycle: TurnLifecycle::default(),
                goal_claims: goals::conversation::GoalClaims::default(),
                last_text: Mutex::new(HashMap::new()),
                shutdown: Mutex::new(false),
                recovery: Mutex::new(None),
                tasks,
                task_parts,
                tool_table,
                background,
                async_inputs,
                plan,
                context_memory: pet_loop::ContextMemory::new(),
                hooks,
                side_snapshots,
                side_questions: Arc::new(Mutex::new(side_question::Registry::default())),
                side_history: Arc::new(side_question::HistoryGate::default()),
                compacting: compact::CompactionTable::new(),
            }),
        };
        Harness::refresh_task_parts(&harness.inner);
        let identity = harness.instance_identity();
        let outcome =
            pet_loop::recover(&harness.inner.store, &identity).map_err(|error| match error {
                pet_loop::LoopError::Store(error) => error,
                // Recovery never builds a prompt, so it cannot overflow a window; the arm
                // exists because the error type says a turn can fail that way.
                pet_loop::LoopError::Internal(message)
                | pet_loop::LoopError::ContextOverflow(message)
                | pet_loop::LoopError::ContextOverflowRecovery(message) => {
                    StoreError::IllegalState(message)
                }
            })?;
        *harness.inner.recovery.lock().expect("recovery lock") = Some(outcome);
        // The children a previous process left in `spawned`/`queued`/`running` are settled here,
        // exactly once: this is the moment the process becomes the owner of the store (the lease
        // taken in `Store::open` is what makes it the only one), and this process' live registry is
        // empty, so every such row really is somebody else's leftover. A per-`Harness`-clone or
        // per-rebuild call would be a different thing — it would settle a live child of another
        // service on the same store — which is why the call lives here and nowhere else, and why
        // the pass reads the store's process-local liveness registry instead of trusting a row.
        // Nothing is re-run: the rows become `unknown` (or `settled`/`cancelled` when they never
        // started), and the durable record is the report.
        //
        // A store that refuses a read or a write fails the **open**: returning a healthy harness
        // over an unsettled record is how rows keep saying `running` while nothing is.
        let restarted = harness.inner.tasks.reconcile_after_restart_checked()?;
        // Every review that is still `pending` now has no writer. This process holds the
        // store's single-writer lease, so a second harness or `doctor` is refused at
        // `Store::open` before it can reach this line; the child rows this review may have
        // been waiting on were just reconciled above; and this process' live registry is empty.
        //
        // Enumerating the bindings themselves — rather than only the child rows that pass
        // settled — is what also covers the shapes that list cannot name: a reviewer that
        // wrote its own result before its binding was, a child a previous open retired while
        // that open died before retiring the binding, and a binding whose child row never
        // existed at all. `kept_live` names the rows the pass refused to settle; those are the
        // only children whose review may still be answered, so they keep their binding.
        let mut live: Vec<String> = restarted.kept_live;
        live.extend(harness.inner.store.task_live_ids());
        harness
            .inner
            .store
            .task_retire_pending_evaluators(&live, &pet_kernel::time::now_rfc3339_millis())?;
        // A goal continuation commits its budget reservation and turn row together. If a
        // previous process died after that commit and before the fold, turn the leftover
        // into a visible blocked reason instead of leaving `spent > consumed` forever.
        crate::goals::recovery::reconcile_after_restart(
            &harness.inner.store,
            &harness.inner.config.workspace_id,
        )
        .map_err(StoreError::IllegalState)?;
        // Recovery settles whatever the previous process left open, which is what makes
        // those records eligible at all. Draining one bounded pass here means a store
        // that was over its window for days starts shrinking on the first start rather
        // than waiting for the next turn; the rest drains at later settlement points.
        let _ = harness.inner.store.prune();
        Ok(harness)
    }

    /// The policy this process evaluates calls with: the configured policy plus the network
    /// endpoints the host declaration **saved**, as grants.
    ///
    /// Astra's capability plan (F §1) ruled the old behaviour too strict: a self-hosted search
    /// server the user configured still had to be approved by a human on every call, so a turn
    /// nobody was watching could not search at all. Saving the endpoint *is* the grant — and
    /// what it grants is exactly what was declared: scheme, host, port and base path, for the
    /// tool that uses it (`web.search`), at this policy revision
    /// (`pet_permission::EndpointGrant`). An address outside the declaration keeps asking.
    ///
    /// Caller-supplied grants are kept: this adds the declaration's, it does not replace the
    /// policy a caller handed in.
    fn policy_with_declared_endpoints(config: &HarnessConfig) -> PolicyConfig {
        let mut policy = config.policy.clone();
        policy.tasks_disabled |= config.task_children == 0;
        let declared = pet_tools::HostTools::parse(config.host_tools.as_deref());
        let Some(source) = declared.web_search.as_ref() else {
            return policy;
        };
        // A host-served engine (W11-WEBBRIDGE) grants nothing here: this process dials no
        // address for it, so there is no endpoint to bind a grant to. The network the helper
        // uses is the product's own, and that one already vets every address it opens.
        let backend = match source {
            pet_tools::SearchSource::Api(backend) => backend,
            pet_tools::SearchSource::Host(_) => return policy,
        };
        let Ok(grant) = pet_permission::EndpointGrant::parse(
            &backend.endpoint,
            pet_permission::ENDPOINT_PURPOSE_WEB_SEARCH,
            policy.permission_revision,
        ) else {
            // An endpoint this build cannot read grants nothing; the search tool refuses it
            // for the same reason (`web.search: the endpoint is unusable`).
            return policy;
        };
        if !policy.endpoint_grants.contains(&grant) {
            policy.endpoint_grants.push(grant);
        }
        policy
    }

    /// Rebuilds the runner from the current configuration. The runner is cheap to
    /// construct and holds the config by value, so every configuration change must
    /// go through here rather than leaving a stale copy inside the runner.
    /// The one place a parent runner is built from an inner, a provider, a loop config and
    /// a tool table. Those four are the only things that ever differ between callers, and
    /// deriving the rest twice is how two runners end up behaving differently.
    ///
    /// `tasks` is explicit rather than read from the inner because it is a decision each
    /// caller has to make: the process-wide runner, a turn's own runner and a goal turn
    /// offer `task.*`; a child-facing runner and the top-up runner deliberately do not.
    /// `offer_goals` is separate for the one case this distinction exists for: a goal turn
    /// may fan out into child tasks but must not create another goal.
    fn build_runner(
        inner: &HarnessInner,
        provider: Arc<dyn Provider>,
        config: LoopConfig,
        tasks: Option<Arc<dyn pet_tools::tasks::TaskControl>>,
        offer_goals: bool,
    ) -> TurnRunner {
        let policy = Harness::policy_with_declared_endpoints(&inner.config);
        let tools = ToolTable::tools_for(
            &inner.store,
            &inner.config.workspace,
            inner.config.test_tools,
            inner.config.host_tools.as_deref(),
            Some(&inner.mcp),
            HostPorts {
                memory: MemoryIdentity {
                    workspace_id: &inner.config.workspace_id,
                    persona_id: inner.config.persona_id.as_deref(),
                },
                tasks: tasks.clone(),
                background: Arc::clone(&inner.background),
                async_inputs: Some(inner.async_inputs.async_inputs()),
                published: Some(durable_published_notifier(&inner.fanout)),
                offer_goals: ToolTable::offer_goals(&inner.config, offer_goals),
            },
        );
        let live_policy: Arc<dyn pet_loop::LivePolicy> =
            Arc::new(config_service::StorePolicySource::new(
                inner.store.clone(),
                policy.clone(),
                inner.config.workspace_id.clone(),
                inner.permission_catalogue.clone(),
            ));
        let runner = TurnRunner::new(
            inner.store.clone(),
            provider,
            tools,
            policy,
            inner.config.verifier(),
            config,
        )
        .with_snapshot_source(Arc::new(HarnessRuntimeSource::of(
            &inner.config,
            inner.store.clone(),
            live_policy.clone(),
            Arc::clone(&inner.plan) as Arc<dyn pet_loop::PlanSource>,
        )))
        .with_live_policy(Arc::clone(&live_policy))
        .with_plan_source(Arc::clone(&inner.plan) as Arc<dyn pet_loop::PlanSource>)
        // The model may ask the person a question; the transport is what knows whether
        // anyone is attached, so the bridge (not the loop) answers that part. It holds the
        // fan-out cell, not the harness: see `HarnessInner::fanout`.
        .with_questions(Arc::new(FanoutQuestionBroker {
            fanout: Arc::clone(&inner.fanout),
        }))
        .with_memory_persona(inner.config.persona_id.clone())
        .with_memory_workspace(Some(inner.config.workspace_id.clone()));
        // What the assistant remembers reaches the turn here. The source owns the scope
        // arbitration and the rendering; a deployment with no memory simply gets no
        // section. A launch that states `--memory off` attaches no source at all, which is
        // what makes the system message identical to a deployment that serves no memory.
        let runner = if inner.config.memory_enabled {
            runner.with_memory_source(Arc::new(crate::memory_inject::StoreMemorySource::new(
                inner.store.clone(),
            )))
        } else {
            runner
        };
        runner
            // §16.3 T2: a child's finished result reaches the parent's **next** request
            // while the parent is still working, instead of arriving after a terminal that
            // will not change. The source owns what is eligible, how it is rendered and when
            // it counts as read.
            .with_child_results(inner.async_inputs.child_results())
            .with_async_inputs(inner.async_inputs.async_inputs())
            .with_rewind(Arc::new(rewind_service::RewindService(inner.store.clone())))
            // The prefix guard's cross-turn half: every runner this harness builds shares the
            // process's memory, so turn N+1's first request is compared against turn N's last.
            .with_context_memory(Arc::clone(&inner.context_memory))
            // The process's hook registry, so a host registration made on the harness is what
            // this turn's runner consults. Empty until something is registered for the turn's
            // session, in which case the loop answers "no hooks" with one lookup.
            .with_hooks(Arc::clone(inner.hooks.registry()))
            // Every main round request is copied here before it leaves, so `/btw` can reuse
            // the cache-safe prefix without touching the conversation.
            .with_request_observer(side_question::SnapshotObserver::into_observer(
                Arc::clone(&inner.side_snapshots),
                inner.store.clone(),
            ))
    }

    /// Rebuilds the runner from the current configuration. The runner is cheap to
    /// construct and holds the config by value, so every configuration change must
    /// go through here rather than leaving a stale copy inside the runner.
    fn rebuild_runner(inner: &mut HarnessInner) {
        let runner = Harness::build_runner(
            inner,
            Arc::clone(&inner.provider),
            inner.config.loop_config.clone(),
            inner.tool_table.task_control(),
            true,
        );
        inner.runner = Arc::new(runner);
        Harness::refresh_task_parts(inner);
    }

    fn refresh_task_parts(inner: &HarnessInner) {
        let store = inner.store.clone();
        let test_tools = inner.config.test_tools;
        let host_tools = inner.config.host_tools.clone();
        let workspace_id = inner.config.workspace_id.clone();
        let persona_id = inner.config.persona_id.clone();
        let mcp = inner.mcp.clone();
        let background = Arc::clone(&inner.background);
        let async_inputs = Arc::clone(&inner.async_inputs);
        let published = durable_published_notifier(&inner.fanout);
        let tools: Arc<dyn Fn(&std::path::Path) -> pet_kernel::ports::ToolRegistry + Send + Sync> =
            Arc::new(move |workspace: &std::path::Path| {
                // The same builder the parent used, with **no** task control: a child has no
                // `task.*` tool, which is the structural half of "one level of delegation".
                ToolTable::tools_for(
                    &store,
                    workspace,
                    test_tools,
                    host_tools.as_deref(),
                    Some(&mcp),
                    HostPorts {
                        memory: MemoryIdentity {
                            workspace_id: &workspace_id,
                            persona_id: persona_id.as_deref(),
                        },
                        tasks: None,
                        background: Arc::clone(&background),
                        async_inputs: Some(async_inputs.async_inputs()),
                        published: Some(Arc::clone(&published)),
                        offer_goals: false,
                    },
                )
            });
        let provider = Arc::clone(&inner.provider);
        let policy = Harness::policy_with_declared_endpoints(&inner.config);
        let parts = crate::tasks::TaskRunnerParts {
            store: inner.store.clone(),
            provider,
            live_policy: Some(Arc::new(config_service::StorePolicySource::new(
                inner.store.clone(),
                policy.clone(),
                inner.config.workspace_id.clone(),
                inner.permission_catalogue.clone(),
            ))),
            policy,
            loop_config: inner.config.loop_config.clone(),
            verifier: inner.config.verifier(),
            approvals: Arc::new(ChildApprovalBroker {
                fanout: inner.fanout.clone(),
                settlement: inner.settlement.clone(),
                tasks: Arc::downgrade(&inner.tasks),
                store: inner.store.clone(),
            }),
            display: Some(Arc::new(ChildDisplay {
                fanout: inner.fanout.clone(),
                tasks: Arc::downgrade(&inner.tasks),
            })),
            tools,
            context_memory: Some(Arc::clone(&inner.context_memory)),
            request_observer: Some(side_question::SnapshotObserver::into_observer(
                Arc::clone(&inner.side_snapshots),
                inner.store.clone(),
            )),
        };
        if let Some(slot) = inner.task_parts.lock().ok().as_mut() {
            **slot = Some(parts);
        }
    }

    /// Replaces the provider (tests and the `run` subcommand).
    pub fn with_provider(mut self, provider: Arc<dyn pet_kernel::Provider>) -> Harness {
        let inner = Arc::get_mut(&mut self.inner).expect("the harness is not shared yet");
        inner.config.loop_config.provider_id = provider.provider_id().to_string();
        inner.provider = provider;
        Harness::rebuild_runner(inner);
        self
    }

    /// Maps the approval workflow onto the permission mode.
    ///
    /// `Allow` is not "skip the permission layer": it is the unattended
    /// auto-approve mode, so the request is evaluated as `yolo`, which waives a
    /// tool's *declared* approval requirement but never a hard guard.
    /// `Deny` is the headless default where any would-be question fails closed.
    pub fn with_workflow(mut self, workflow: ApprovalPolicy) -> Harness {
        let inner = Arc::get_mut(&mut self.inner).expect("the harness is not shared yet");
        inner.config.workflow = workflow;
        inner.config.interactive = workflow == ApprovalPolicy::Ask;
        inner.config.loop_config.interactive = inner.config.interactive;
        inner.config.loop_config.ui_available = inner.config.interactive;
        inner.config.loop_config.mode = match workflow {
            ApprovalPolicy::Ask => pet_kernel::ports::PermissionMode::Interactive,
            ApprovalPolicy::Allow => pet_kernel::ports::PermissionMode::Yolo,
            ApprovalPolicy::Deny => pet_kernel::ports::PermissionMode::NonInteractive,
        };
        Harness::rebuild_runner(inner);
        self
    }

    /// Which MCP servers this process knows about, and what the last contact with each said.
    ///
    /// This is the row a page shows and the row a CLI prints: same source as the tool table the
    /// turn was offered, so "the server is ready" and "its tools are offered" cannot disagree.
    pub fn mcp_state(&self) -> serde_json::Value {
        crate::mcp_source::state_json(&self.inner.mcp)
    }

    /// The declared MCP servers themselves (tests and the CLI's `mcp status`).
    pub fn mcp_servers(&self) -> &pet_tools::mcp::McpServers {
        &self.inner.mcp
    }

    /// The task service this process runs (D6). Read by the tool table and by tests; the service
    /// itself owns every limit, so nothing here may be used to widen one.
    pub fn tasks(&self) -> Arc<crate::tasks::TaskService> {
        Arc::clone(&self.inner.tasks)
    }

    /// The background-process registry this deployment owns (W18/W19).
    ///
    /// The same object `exec.start` registers into and `background.list` reads. It is exposed for
    /// the same reason [`Harness::tasks`] is: a test that has to see what a **real** deployment
    /// reports must start the process in the registry the deployment actually reads, not in a
    /// second one that only looks alike.
    pub fn background(&self) -> Arc<pet_tools::background::BackgroundProcesses> {
        Arc::clone(&self.inner.background)
    }

    /// The runtime hook registry every turn of this harness consults.
    ///
    /// This is the assembly port: a host registers a handler for one session here
    /// (`HookRegistry::register`) and the next turn of that session calls it. The same
    /// registry is handed to every runner the harness builds, so a provider swap or a
    /// configuration rebuild does not forget a registration. A harness whose launch
    /// enabled no builtin starts with an empty registry, which is the behaviour every
    /// turn had before this surface was wired.
    pub fn hooks(&self) -> Arc<pet_loop::HookRegistry> {
        Arc::clone(self.inner.hooks.registry())
    }

    /// Stops a turn's child tasks — the sequence a user Stop (or a process that has to give up
    /// the turn) runs.
    ///
    /// It is the service's own `cancel_parent` sequence, not a flag: stop dispatch, cancel the
    /// children's tokens, close every queued child as `not started`, terminate the processes they
    /// registered, drain their results, and record anything that outlived its cancellation. A
    /// turn that merely **ended** does not come through here: it goes through
    /// `Settlement::settle_child_tasks`, which keeps detached work (queued included) instead of
    /// cancelling it.
    ///
    /// Fire and forget on purpose: the RPC ack must not wait for a drain that can take as long
    /// as a child's own deadline, and the durable result lines are what a reader looks at.
    fn close_child_tasks(&self, turn_id: &str) {
        if !self.inner.tasks.has_parent(turn_id) {
            return;
        }
        let tasks = Arc::clone(&self.inner.tasks);
        let turn_id = turn_id.to_string();
        let Ok(handle) = tokio::runtime::Handle::try_current() else {
            // No runtime: nothing can be spawned, and pretending otherwise would hide a leak.
            // Every production path into these two call sites runs inside the async runtime.
            return;
        };
        handle.spawn(async move {
            let _ = tasks.cancel_parent(&turn_id).await;
        });
    }

    pub fn store(&self) -> &Store {
        &self.inner.store
    }

    pub fn config(&self) -> &HarnessConfig {
        &self.inner.config
    }

    /// The goal service this process judges with.
    ///
    /// One constructor rather than `GoalService::new(store)` at each call site: acceptance
    /// spawns `verify-artifacts` to recompute an artifact's digest, and the executable that
    /// answers it is a property of this harness, not of whoever happened to build a service.
    /// The workspace travels with it for the same reason: a later attestation or resume has to
    /// re-read the files a verdict vouched for, and a service built here that could not look at
    /// them would refuse every honest click with "the verdict is not accepted".
    pub fn goal_service(&self) -> crate::goals::GoalService {
        crate::goals::GoalService::new(self.inner.store.clone())
            .with_artifact_verifier(self.inner.config.artifact_verifier())
            .with_workspace_root(self.inner.config.workspace.clone())
    }

    /// P1-16: an independent review of a finished turn (or of one goal attempt).
    ///
    /// The flow itself is [`review::review_turn`]; this method only hands it the process's
    /// own provider and store, so a caller holding a harness does not have to reach into
    /// either. The **same** provider as the turn is deliberate: what makes the review
    /// independent is that its one request carries no tools and none of the conversation
    /// that produced the work, not that a second endpoint exists.
    ///
    /// What comes back is advice. The reviewer holds no write permission and advances no
    /// turn; `verification` is the judge (`docs/review-independent.md`).
    pub async fn review_turn(
        &self,
        identity: Identity,
        goal_id: Option<&str>,
        cancel: CancelToken,
    ) -> Result<review::ReviewEvidence, review::ReviewError> {
        let mut subject = review::ReviewSubject::new(identity, self.inner.config.workspace.clone());
        if let Some(goal_id) = goal_id {
            subject = subject.for_goal(goal_id);
        }
        review::review_turn_with_budget(
            &self.inner.provider,
            &self.inner.store,
            &subject,
            cancel,
            &self.inner.config.review_budget,
        )
        .await
    }

    /// Answers one `/btw` side question.
    ///
    /// This is a one-shot provider request over the latest cache-safe main request
    /// snapshot (or a fresh context build before the first main request). Every tool call
    /// is denied with `side_question_tools_denied`; nothing enters the main conversation,
    /// compaction, goals or review, and the caller's cancel token stops only this request.
    ///
    /// `branch_id` is optional: when omitted, the shared branch resolver accepts a session
    /// with exactly one branch, refuses several branches with `branch_required`, and uses
    /// the default branch for a session with no history yet. Snapshots are keyed by
    /// `(session, branch)` and events are always written to the target branch.
    pub async fn ask_side_question(
        &self,
        session_id: &str,
        branch_id: Option<&str>,
        question: &str,
        cancel: CancelToken,
    ) -> Result<side_question::SideQuestionResult, RpcFault> {
        if !pet_kernel::is_namespaced_id(session_id) {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                "session.sideQuestion requires a namespaced sessionId",
            )
            .with_data(json!({"reason": "invalid_session_id"})));
        }
        if let Some(branch) = branch_id {
            if !pet_kernel::is_namespaced_id(branch) {
                return Err(RpcFault::new(
                    RpcCode::InvalidParams,
                    "session.sideQuestion branchId must be a namespaced id",
                )
                .with_data(json!({"reason": "invalid_branch_id"})));
            }
        }
        side_question::precheck_capacity(self, session_id, branch_id, None)?;
        let resolved = crate::branch_resolution::resolve_branch(
            self,
            session_id,
            branch_id,
            "ask a side question on one branch",
        )?;
        let branch =
            resolved.unwrap_or_else(|| crate::branch_resolution::DEFAULT_BRANCH.to_string());
        Ok(side_question::ask_side_question(self, session_id, &branch, question, cancel).await)
    }

    /// Prepares one `/btw` side question synchronously (identifier validation, branch
    /// resolution, independent cancel token registration) and returns the boxed run.
    ///
    /// Registration happens before this returns, so a cancel frame processed immediately
    /// after the request frame always finds the active entry.
    pub fn begin_side_question(
        &self,
        session_id: &str,
        branch_id: Option<&str>,
        question: &str,
        requested_id: Option<&str>,
    ) -> Result<pet_rpc::server::SideQuestionStart, RpcFault> {
        if !pet_kernel::is_namespaced_id(session_id) {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                "session.sideQuestion requires a namespaced sessionId",
            )
            .with_data(json!({"reason": "invalid_session_id"})));
        }
        if let Some(branch) = branch_id {
            if !pet_kernel::is_namespaced_id(branch) {
                return Err(RpcFault::new(
                    RpcCode::InvalidParams,
                    "session.sideQuestion branchId must be a namespaced id",
                )
                .with_data(json!({"reason": "invalid_branch_id"})));
            }
        }
        if let Some(id) = requested_id {
            if !pet_kernel::is_namespaced_id(id) {
                return Err(RpcFault::new(
                    RpcCode::InvalidParams,
                    "session.sideQuestion sideQuestionId must be a namespaced id",
                )
                .with_data(json!({"reason": "invalid_side_question_id"})));
            }
        }
        side_question::precheck_capacity(self, session_id, branch_id, requested_id)?;
        let resolved = crate::branch_resolution::resolve_branch(
            self,
            session_id,
            branch_id,
            "ask a side question on one branch",
        )?;
        let branch =
            resolved.unwrap_or_else(|| crate::branch_resolution::DEFAULT_BRANCH.to_string());
        let token = CancelToken::new();
        let prepared = side_question::prepare_side_question(
            self,
            session_id,
            &branch,
            question,
            token,
            requested_id,
        )?;
        let side_question_id = prepared.side_question_id.clone();
        let registration_id = prepared.registration_id;
        let harness = self.clone();
        let run: BoxFut<'static, Result<Value, RpcFault>> = Box::pin(async move {
            let result = side_question::run_side_question(&harness, prepared).await;
            let mut value = serde_json::to_value(&result)
                .map_err(|error| RpcFault::new(RpcCode::InternalError, error.to_string()))?;
            value["kind"] = json!("sideQuestion");
            Ok(value)
        });
        Ok(pet_rpc::server::SideQuestionStart {
            session_id: session_id.to_string(),
            branch_id: branch,
            side_question_id,
            registration_id,
            run,
        })
    }

    pub fn begin_side_conversation(
        &self,
        session_id: &str,
        branch_id: Option<&str>,
        question: &str,
        requested_id: Option<&str>,
        resume: bool,
    ) -> Result<pet_rpc::server::SideQuestionStart, RpcFault> {
        if !pet_kernel::is_namespaced_id(session_id) {
            return Err(RpcFault::new(RpcCode::InvalidParams, "invalid session id"));
        }
        if requested_id.is_some_and(|id| !pet_kernel::is_namespaced_id(id)) {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                "invalid side conversation id",
            ));
        }
        let branch = crate::branch_resolution::resolve_branch(
            self,
            session_id,
            branch_id,
            "start a read-only side conversation",
        )?
        .unwrap_or_else(|| crate::branch_resolution::DEFAULT_BRANCH.to_string());
        side_conversation::begin(self, session_id, &branch, question, requested_id, resume)
    }

    /// Cancels one in-flight `/btw` side question by id with strict ownership checks.
    pub fn cancel_side_question(
        &self,
        session_id: &str,
        side_question_id: &str,
        branch_id: Option<&str>,
    ) -> Result<side_question::SideQuestionCancelResult, RpcFault> {
        if !pet_kernel::is_namespaced_id(session_id) {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                "session.sideQuestionCancel requires a namespaced sessionId",
            )
            .with_data(json!({"reason": "invalid_session_id"})));
        }
        if !pet_kernel::is_namespaced_id(side_question_id) {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                "session.sideQuestionCancel requires a namespaced sideQuestionId",
            )
            .with_data(json!({"reason": "invalid_side_question_id"})));
        }
        if let Some(branch) = branch_id {
            if !pet_kernel::is_namespaced_id(branch) {
                return Err(RpcFault::new(
                    RpcCode::InvalidParams,
                    "session.sideQuestionCancel branchId must be a namespaced id",
                )
                .with_data(json!({"reason": "invalid_branch_id"})));
            }
        }
        side_question::cancel_side_question(self, session_id, side_question_id, branch_id)
    }

    pub fn recovery(&self) -> Option<pet_loop::RecoveryOutcome> {
        self.inner.recovery.lock().expect("recovery lock").clone()
    }

    /// Settles every turn this process left running, because the process is leaving
    /// with the connection that owned it.
    ///
    /// Call **after** the runtime has been shut down: a live turn task could still be
    /// writing when this runs, and a second terminal for one turn is a second claim
    /// about it. With no task left, the store is the only writer and the returned
    /// count is exactly the turns this call sealed.
    ///
    /// The reason code is the one a restart would have written
    /// (`interrupted_by_restart`), because that is what happened; the difference is
    /// that the process that owns the facts writes them now, with the connection
    /// ending as the cause, instead of leaving a turn with no terminal at all —
    /// `serve` then exited 0 and the client saw the turn "still running" forever
    /// (SERVE-INCIDENT-20261212).
    pub fn settle_unfinished_turns(&self) -> Vec<String> {
        let identity = self.instance_identity();
        let turns = match self.inner.store.unterminated_turns() {
            Ok(turns) => turns,
            Err(error) => {
                eprintln!("pet-harness: cannot list unfinished turns: {error}");
                return Vec::new();
            }
        };
        let mut settled = Vec::new();
        for turn in turns {
            match pet_loop::recovery::settle_live(
                &self.inner.store,
                &identity,
                &turn.turn_id,
                pet_loop::recovery::SettlementCause::Disconnected,
                &pet_loop::NullDisplay,
                None,
            ) {
                Ok(Some(true)) => settled.push(turn.turn_id),
                Ok(_) => {}
                Err(error) => eprintln!(
                    "pet-harness: turn {} is left without a terminal: {error}",
                    turn.turn_id
                ),
            }
        }
        settled
    }

    pub fn instance_identity(&self) -> Identity {
        Identity::new(
            &self.inner.config.profile_id,
            &self.inner.config.instance_id,
            self.inner.config.instance_epoch,
            &self.inner.config.backend_id,
            "session:bootstrap",
            "branch:bootstrap",
        )
    }

    pub fn attach_fanout(&self, fanout: Arc<dyn Fanout>) {
        *self.inner.fanout.lock().expect("fanout lock") = Some(fanout);
    }

    /// The RPC server owns its backend. Release the reverse reference at host teardown.
    pub fn detach_fanout(&self) {
        let old = self.inner.fanout.lock().expect("fanout lock").take();
        drop(old);
    }

    fn fanout(&self) -> Option<Arc<dyn Fanout>> {
        self.inner.fanout.lock().expect("fanout lock").clone()
    }

    /// Real owner evidence that a turn's process tree is gone.
    ///
    /// The one release path besides a manual reconcile: a later record of the same turn
    /// attesting `executionQuiescent=true` (a cancelled tool that finally reaped). The
    /// branch becomes takeable again only when both the terminal is out and the quiescence
    /// fact is true — that is the contract's rule that a conflicting resource lease is not
    /// released before quiescence.
    pub fn note_execution_quiescent(&self, identity: &Identity) -> bool {
        self.inner
            .settlement
            .note_execution_quiescent(&self.inner.store, identity)
    }

    /// Closes one unknown operation with a person's attestation (D4.5-A1).
    ///
    /// The write itself lives in `pet_loop::reconcile` (same gate, same records as
    /// every other operation transition). What belongs here is the branch claim: the
    /// second legal release after real owner evidence is a manual reconcile, so once
    /// the turn has no unknown operation left the claim this process is holding is
    /// handed back — but only if it is *this* turn's claim and it is actually held.
    pub fn reconcile_operation(
        &self,
        request: &pet_loop::ReconcileRequest,
    ) -> Result<ReconcileReport, pet_loop::ReconcileError> {
        let outcome = pet_loop::reconcile_operation(&self.inner.store, request)?;
        let claim_released = self.inner.settlement.release_claim_after_manual_reconcile(
            &self.inner.store,
            &request.identity,
            &request.operation_id,
        );
        Ok(ReconcileReport {
            outcome,
            claim_released,
        })
    }

    fn goal_runner(
        &self,
        identity: &Identity,
        goal_id: &str,
        remaining_ms: Option<u64>,
    ) -> Result<TurnRunner, String> {
        // A continuation is a turn too: the launch's builtins are installed for its session
        // before the runner that reads them exists.
        self.inner.hooks.install_builtins(&identity.session_id);
        let mut config = self.inner.config.loop_config.clone();
        // Only a stated goal budget is a wall clock. With no ceiling the turn keeps the
        // launch's own rule (and its progress/request gates) instead of inventing one.
        if let Some(remaining_ms) = remaining_ms {
            config.budget.max_wall_clock_ms = config
                .wall_clock_limit_ms()
                .map_or(remaining_ms, |wall| wall.min(remaining_ms));
            config.wall_clock_explicit = true;
        }
        // One rule for both statements: a ceiling stated for *this* turn — the launch's
        // `--max-wall-clock-ms` or the goal's own remaining bound above — wins, and only a
        // turn nobody stated one for takes the settings document's, which becomes a real
        // statement the loop enforces rather than a number sitting in the same field.
        config_service::apply_stated_wall_clock(
            &mut config,
            config_service::configured_wall_clock_ms(&self.inner.store),
        );
        config.provider_refuses_before_dispatch = true;
        let mut runner = Harness::build_runner(
            &self.inner,
            self.inner.provider.clone(),
            config,
            self.inner.tool_table.task_control(),
            false,
        );
        // A goal continuation may read and submit its own goal, but only through a table that
        // could run a tool at all: `ToolTable::offer_goals` is the one decision about that,
        // and the operator's tools switch is part of it.
        if ToolTable::offer_goals(&self.inner.config, true) {
            goals::model_tools::register(
                runner.tools_mut(),
                self.store(),
                &self.config().workspace_id,
                Some(goal_id),
            );
        }
        let inner = self.parent_budget_provider(
            identity,
            runner.request_limit(),
            runner.config().wall_clock_limit_ms(),
            self.inner.provider.clone(),
        )?;
        Ok(runner.with_provider(Arc::new(goals::runner::GoalProvider {
            inner,
            store: self.store().clone(),
            goal_id: goal_id.into(),
        })))
    }

    /// Runs one turn to completion on a task of its own. Used by `run` and tests.
    ///
    /// Dropping the returned future **detaches** that task: it does not stop the turn. The turn
    /// keeps running to its terminal, runs the review it asked for, and settles and reclaims its
    /// children and its pool; a caller that wants the turn stopped sends a stop through the cancel
    /// port. That is the contract every existing caller relies on (the CLI and the tests use this
    /// future as a handle they may abandon while the record still settles), and the alternative —
    /// drop means stop — would make abandoning a slow turn silently change what it did.
    pub async fn run_once(
        &self,
        identity: Identity,
        submission_id: &str,
        payload: &Value,
        control: TurnControl,
    ) -> Result<TurnReport, String> {
        let harness = self.clone();
        let submission_id = submission_id.to_owned();
        let payload = payload.clone();
        match tokio::spawn(async move {
            harness
                .run_once_owned(identity, &submission_id, &payload, control)
                .await
        })
        .await
        {
            Ok(result) => result,
            Err(error) if error.is_panic() => std::panic::resume_unwind(error.into_panic()),
            Err(error) => Err(error.to_string()),
        }
    }

    async fn run_once_owned(
        &self,
        identity: Identity,
        submission_id: &str,
        payload: &Value,
        control: TurnControl,
    ) -> Result<TurnReport, String> {
        let request = self.turn_request(&identity, submission_id, payload)?;
        let original_user_text = original_user_text(payload, &request)?;
        let top_up_ask = parse_budget_top_up(payload)?;
        let plan_mode = plan_mode_from_payload(payload)?;
        let dedup = DedupKey::from_identity(&identity, submission_id);
        let receipt = match self.inner.store.accept_submission(
            &dedup,
            payload,
            &pet_store::derive_receipt_id(&dedup),
            None,
        ) {
            Ok(AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt)) => receipt,
            Ok(AcceptOutcome::Conflict { .. }) => {
                return Err(
                    "submission_conflict: this submission id already holds another payload"
                        .to_string(),
                );
            }
            Err(error) => return Err(error.to_string()),
        };
        let key = format!("{}:{}", identity.session_id, identity.branch_id);
        #[cfg(debug_assertions)]
        let _ = settlement::test_boundary::reach("preinstall", &request.identity);
        let (receipt, top_up, claim) = {
            let mut claims = self.inner.settlement.branch(&key);
            if let Some(fault) = crate::compact::submission_refusal(self, &identity) {
                return Err(fault.message);
            }
            {
                let admission = self
                    .inner
                    .store
                    .admission(&dedup)
                    .map_err(|error| error.to_string())?;
                if admission.is_some_and(|record| record.admitted_event_id.is_some()) {
                    return Err(
                        "submission already completed; use its stored turn result".to_string()
                    );
                }
            }
            if let Some(fault) = claims.current().and_then(|turn| turn.refusal(&identity)) {
                return Err(fault.message);
            }
            let granted_turn_id = request
                .identity
                .turn_id
                .clone()
                .ok_or("one-shot request must name a turn")?;
            let top_up = match top_up_ask {
                Some(ask) => Some(
                    self.grant_budget_top_up(&identity, &ask, &granted_turn_id)
                        .map_err(|fault| match fault.data {
                            Some(data) => format!("{} ({data})", fault.message),
                            None => fault.message,
                        })?,
                ),
                None => None,
            };
            self.store()
                .record_turn_start(&request.identity, &granted_turn_id, Some(submission_id))
                .map_err(|error| error.to_string())?;
            claims.install(RunningTurn::new(
                granted_turn_id.clone(),
                control.cancel.clone(),
                None,
                Some(dedup),
            ));
            (
                receipt,
                top_up,
                RunningTurnGuard {
                    harness: self.clone(),
                    key,
                    turn_id: granted_turn_id,
                },
            )
        };
        let mut control = control;
        control.display = Arc::new(OneShotDisplay {
            harness: self.clone(),
            display: control.display,
        });
        // A rejected submission must not change the session's plan statement. Parse and
        // validate everything before recording the accepted statement, including top-up data.
        self.inner.plan.set(&identity.session_id, plan_mode);
        let runner = match self.budgeted_parent_runner(&identity, top_up.as_ref()) {
            Ok(runner) => runner,
            Err(error) => {
                Settlement::finish_settlement_late(self.clone(), &identity, error.clone());
                return Err(error);
            }
        };
        // This turn owns its end from here — its children's sweep and its own pool, in that
        // order — on the normal path and from `Drop` if the run errors, panics, or this future is
        // dropped/aborted. A review started after the terminal needs the dispatch the sweep
        // closes, so the sweep may only run once the review has returned.
        let lifetime = crate::settlement::OrdinaryTurnLifetime::new(
            self.inner.tasks.clone(),
            task_pool_key(&identity),
        );
        let request = TurnRequest { receipt, ..request };
        // The token the claim was installed with, captured here — before the terminal — because
        // the review this turn may start runs after the terminal, when the claim is sealed and
        // the branch may already belong to the next turn. A lookup at that point could hand the
        // review a token nobody signals, or a newer turn's.
        let turn_cancel = control.cancel.clone();
        let commit = self.inner.settlement.commit_port(&request.identity);
        let outcome = std::panic::AssertUnwindSafe(runner.run_turn_with_commit(
            request,
            control,
            original_user_text,
            application_source(payload),
            Some(&commit),
        ));
        use futures_util::FutureExt;
        let outcome = match outcome.catch_unwind().await {
            Ok(outcome) => outcome,
            Err(panic) => {
                Settlement::finish_interrupted(
                    self.clone(),
                    &identity,
                    pet_loop::recovery::SettlementCause::RunnerPanicked,
                    false,
                    "one-shot runner panicked".into(),
                );
                // The pool is ended by `lifetime`'s `Drop` as this unwinds: one guard owns both
                // halves, so the panic cannot leave the pool behind.
                std::panic::resume_unwind(panic);
            }
        };
        match &outcome {
            Ok(report) => {
                if let Err(error) =
                    goals::review::finish_parent(self, &identity, report, turn_cancel).await
                {
                    eprintln!("goal fold {}: {error}", report.turn_id);
                }
            }
            Err(error) => {
                Settlement::finish_settlement_late(self.clone(), &identity, error.to_string());
            }
        }
        // The review (if any) has returned — or the run failed: either way this is the turn's one
        // end. The sweep runs first, then the pool is ended; `end_turn` keeps it exactly for a
        // child that is still running. A panic above reaches the same two calls from `Drop`.
        let _ = lifetime.finish();
        drop(claim);
        outcome.map_err(|error| error.to_string())
    }

    fn turn_request(
        &self,
        identity: &Identity,
        submission_id: &str,
        payload: &Value,
    ) -> Result<TurnRequest, String> {
        let flattened = payload
            .get("text")
            .and_then(|value| value.as_str())
            .unwrap_or_default()
            .to_string();
        // H0-A02: the trusted host may submit its context as data instead of as one
        // flattened string. When it does, the layers are read from their own fields and
        // the turn's user message is only the user's request.
        let host = parse_host_context(payload.get("context"))?;
        let request_text = match host.as_ref().and_then(|host| host.user.as_deref()) {
            Some(user) if !user.trim().is_empty() => user.to_string(),
            // The legacy path, unchanged: a submission with no structured context (or one
            // whose user section is empty) is exactly what it always was.
            _ => flattened.clone(),
        };
        // A submission may be pictures with no words: the user dropped a screenshot and
        // pressed enter. Only a submission with neither words nor a picture is empty. The
        // attachments are parsed first because that is the fact the guard is about.
        let attachments =
            parse_attachments(payload.get("attachments"), &self.inner.config.workspace)?;
        if request_text.trim().is_empty() && attachments.is_empty() {
            return Err(
                "the submission payload needs a non-empty `text` or at least one attachment"
                    .to_string(),
            );
        }
        // The user layer: this turn's request, preceded by the host's earlier conversation
        // when there is one, under a marker that says which is which. Background material
        // never moves up into the system layer — past user sentences are not rules.
        let content = match host.as_ref() {
            Some(host) if host.user.is_some() => host.user_layer(&request_text),
            _ => request_text,
        };
        let host_system = host
            .as_ref()
            .and_then(|host| host.system.clone())
            .filter(|text| !text.trim().is_empty());
        let verification = match payload.get("verification") {
            Some(value) if !value.is_null() => {
                Some(parse_verify_spec(value, &self.inner.config.workspace)?)
            }
            _ => None,
        };
        let intent_kind = intent_kind_from_payload(payload)?;
        let digest =
            pet_kernel::canonical::payload_digest(payload).map_err(|error| error.to_string())?;
        // Who submitted this turn, when the submitter says so (`contracts/submit-acceptance.md`).
        // A value outside the enum is refused rather than dropped: silently recording `cli`
        // for a client that said `island` is the defect this field exists to end, and
        // silently recording `cli` for one that said something this build does not know is
        // the same lie with a different cause.
        let source_kind = source_kind_from_payload(payload)?;
        Ok(TurnRequest {
            identity: identity.clone(),
            submission_id: submission_id.to_string(),
            receipt: AcceptanceReceipt {
                receipt_id: pet_store::derive_receipt_id(&DedupKey::from_identity(
                    identity,
                    submission_id,
                )),
                accepted_sequence: 1,
                accepted_at: pet_kernel::time::now_rfc3339_millis(),
                payload_digest: digest.clone(),
                status: "accepted".to_string(),
                result_ref: None,
                turn_id: None,
                delivery_status: None,
                plan_revision: None,
            },
            payload_digest: digest,
            intent_kind,
            source_kind,
            content,
            host_system,
            verification,
            attachments,
        })
    }

    pub fn schedule_control_server(self: &Arc<Self>) -> Arc<Server> {
        Server::with_control_only(self.clone(), true)
    }

    pub fn server(self: &Arc<Self>) -> Arc<Server> {
        let server = Server::new(self.clone());
        self.attach_fanout(server.fanout());
        server
    }

    fn workflow_broker(&self) -> Arc<dyn ApprovalBroker> {
        match self.inner.config.workflow {
            ApprovalPolicy::Ask => Arc::new(FanoutBroker {
                harness: self.clone(),
            }),
            ApprovalPolicy::Allow => Arc::new(ScriptedBroker::new(LoopApprovalDecision::Allow)),
            ApprovalPolicy::Deny => Arc::new(RefusingBroker),
        }
    }
}

fn application_source(payload: &Value) -> Option<(Value, String)> {
    if payload["sourceKind"] != "ui"
        || payload.get("goalContinuation").is_some()
        || payload["context"]["version"] != HOST_CONTEXT_VERSION
    {
        return None;
    }
    let source = payload
        .pointer("/context/structured/applicationSource")
        .filter(|source| source.is_object())
        .cloned()
        .unwrap_or_else(|| json!({}));
    Some((source, payload.get("text")?.as_str()?.to_owned()))
}

/// This turn's own user text, which a `goal.create` basis may be audited against.
///
/// Two things count as the request's own bytes, and only these two:
///
/// * the host's declaration (`context.structured.originalUserText`), for a client that keeps
///   the send gesture's snapshot apart from the host layers it submits;
/// * the submission's `text`, when the submission carries **no host layers at all** — no
///   `context` and nothing that a flattened surface would start with. A one-shot `run` task
///   file is exactly this shape: the task file is the request, so its text is the person's
///   words and there is no background for a quote to hide in. This is the same shape rule
///   `goals::provenance` already trusts for a `contentRef` anchor on the CLI transports.
///
/// Everything else stays `None`, which the goal tool refuses with "no original user text":
/// a UI submission that carries host layers and did not declare which part is the request
/// has no provable anchor, and admitting part of a flattened surface as the original is how
/// a previous reply would authorize a new goal.
fn original_user_text<'a>(
    payload: &'a Value,
    request: &TurnRequest,
) -> Result<Option<&'a str>, String> {
    let ordinary = request.source_kind == Some(pet_kernel::SourceKind::Ui)
        && request.intent_kind == pet_kernel::IntentKind::UserMessage
        && payload.get("goalContinuation").is_none();
    let structured = &payload["context"]["structured"];
    let Some(declaration) = structured.get("originalUserText") else {
        return Ok(if ordinary {
            request_only_text(payload)
        } else {
            None
        });
    };
    if !ordinary {
        return Err("originalUserText is only accepted on ordinary UI user submissions".into());
    }
    let Some(text) = declaration["text"].as_str() else {
        return Err("originalUserText.text must be a string".into());
    };
    if declaration["version"].as_u64() != Some(1)
        || text.trim().is_empty()
        || structured["userText"].as_str().map(str::trim) != Some(text.trim())
    {
        return Err("invalid originalUserText version or content".into());
    }
    Ok(Some(text))
}

/// The submission's `text` when nothing was layered around it.
///
/// `None` for a submission that carries a `context` object (the host kept its layers
/// somewhere, and `text` may be their flattened copy) and for a text that starts with a
/// host-surface marker (a pre-H0 host that submitted the surface as one string).
fn request_only_text(payload: &Value) -> Option<&str> {
    if !matches!(payload.get("context"), None | Some(Value::Null)) {
        return None;
    }
    let text = payload.get("text")?.as_str()?;
    (!text.trim().is_empty() && !crate::goals::provenance::carries_host_surface(text))
        .then_some(text)
}

fn intent_kind_from_payload(payload: &Value) -> Result<pet_kernel::IntentKind, String> {
    match payload.get("intentKind") {
        None => Ok(pet_kernel::IntentKind::UserMessage),
        Some(Value::String(name)) => match name.as_str() {
            "user_message" => Ok(pet_kernel::IntentKind::UserMessage),
            "steering" => Ok(pet_kernel::IntentKind::Steering),
            "command" => Ok(pet_kernel::IntentKind::Command),
            other => Err(format!(
                "intentKind {other:?} is not one of user_message, steering, command"
            )),
        },
        Some(other) => Err(format!(
            "intentKind must be a string (user_message, steering or command); got {other}"
        )),
    }
}

fn source_kind_from_payload(payload: &Value) -> Result<Option<pet_kernel::SourceKind>, String> {
    match payload.get("sourceKind") {
        None => Ok(None),
        Some(Value::String(name)) => {
            pet_kernel::SourceKind::parse(name)
                .map(Some)
                .ok_or_else(|| {
                    format!(
                        "sourceKind {name:?} is not a transport this build knows; use one of {}",
                        pet_kernel::SourceKind::ALL
                            .map(|kind| kind.as_str())
                            .join(", ")
                    )
                })
        }
        Some(other) => Err(format!(
            "sourceKind must be a string naming the submission transport; got {other}"
        )),
    }
}

/// Parse the session's plan-mode declaration without changing any state.
///
/// Absent means "off" — a submission that does not say the user is planning must not
/// inherit an old statement, and every client that predates this field keeps submitting
/// exactly what it used to. `null` and every other non-boolean value are rejected rather
/// than guessed: they are not an absent declaration.
fn plan_mode_from_payload(payload: &Value) -> Result<bool, String> {
    match payload.get("planMode") {
        None => Ok(false),
        Some(Value::Bool(active)) => Ok(*active),
        Some(other) => Err(format!(
            "planMode must be a boolean (true = the user is planning, so nothing is \
             written or run until the plan is approved); got {other}"
        )),
    }
}

fn suffix(value: &str) -> String {
    value
        .split_once(':')
        .map(|(_, rest)| rest.to_string())
        .unwrap_or_else(|| value.to_string())
}

/// The one `payload.context` version this build reads.
pub const HOST_CONTEXT_VERSION: &str = "assistant-context-v1";

/// The layers a trusted host may submit instead of one flattened string (H0-A02).
///
/// `sections` and `structured` are the host's own accounting and are not needed here; what
/// the kernel has to recover is **which layer each piece of text belongs to**:
///
/// * `system` — the application's standing rules for this turn. It goes to the system
///   message and nowhere else.
/// * `user` — this turn's request. It goes to the user message and nowhere else.
/// * `history` — the host's transcript of earlier turns. It is *material*, so it stays in
///   the user layer under a source marker; promoting it to the system layer would give
///   every past user sentence the standing of an operator rule.
///
/// Why the shapes are refused rather than coerced: a host that believes its system section
/// arrived as rules, while the kernel quietly treated it as user text (or the reverse),
/// is exactly the silent source loss this replaces. A field of the wrong type, or a
/// version this build does not know, is an error the sender can see.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct HostContext {
    pub version: String,
    pub system: Option<String>,
    pub history: Option<String>,
    pub user: Option<String>,
}

impl HostContext {
    /// The user layer as it should appear on the wire: labelled background first (when the
    /// host has any), then this turn's request.
    ///
    /// The label is not decoration. It is how the model can tell "what was said before"
    /// from "what is asked now" without the kernel pretending the background is an
    /// instruction — and it is the reason this text stays a `user` message.
    pub fn user_layer(&self, request: &str) -> String {
        match self
            .history
            .as_deref()
            .map(str::trim)
            .filter(|text| !text.is_empty())
        {
            Some(history) => format!(
                "{}{history}{}{request}",
                pet_context::HOST_BACKGROUND,
                pet_context::HOST_REQUEST
            ),
            None => request.to_string(),
        }
    }
}

/// Reads `payload.context` when the host sent one (H0-A02).
///
/// Absent or `null` is the legacy shape and is fine — that submission is what it always
/// was. Present-but-wrong is refused: an unknown `version`, a known version whose
/// `system`/`history`/`user` is not a string. Unknown *keys* are ignored on purpose, so a
/// host may add fields this build does not care about without a version bump.
pub fn parse_host_context(value: Option<&Value>) -> Result<Option<HostContext>, String> {
    let Some(value) = value else {
        return Ok(None);
    };
    if value.is_null() {
        return Ok(None);
    }
    let object = value
        .as_object()
        .ok_or_else(|| "`context` must be an object, not a string or a list".to_string())?;
    let version = object
        .get("version")
        .and_then(Value::as_str)
        .ok_or_else(|| {
            "`context.version` is missing; a structured context has to name its shape".to_string()
        })?;
    if version != HOST_CONTEXT_VERSION {
        return Err(format!(
            "`context.version` is {version:?}; this build reads {HOST_CONTEXT_VERSION:?}. Send \
             the legacy `text` instead of a shape the kernel would have to guess at"
        ));
    }
    let layer = |name: &str| -> Result<Option<String>, String> {
        match object.get(name) {
            None | Some(Value::Null) => Ok(None),
            Some(Value::String(text)) => Ok(Some(text.clone())),
            Some(_) => Err(format!(
                "`context.{name}` must be a string when present: the layers are carried by \
                 their own fields, never inside another layer's text"
            )),
        }
    };
    Ok(Some(HostContext {
        version: version.to_string(),
        system: layer("system")?,
        history: layer("history")?,
        user: layer("user")?,
    }))
}

/// What a submission may ask to be judged on.
///
/// Two shapes, and only two. The original one names the command that decides the claim;
/// nothing about it changed. The other (`{"mode": "artifacts"}`) names no command at all,
/// because a model that writes the criterion it is judged by has verified nothing: that
/// mode is checked against what this turn's own writes left on disk, and the expectation
/// is the harness's read-back, never the submission's.
///
/// The two are mutually exclusive by construction, and the contradictions are refused
/// here — before any model call — rather than silently resolved: a spec that says
/// `artifacts` *and* carries `command`/`expectExitCode`/`expectFile`/`expectDigest` is
/// asking for a criterion this mode does not accept, and one that also keeps a `cwd` is
/// asking for a checker process somewhere the harness did not choose.
/// Reads `payload.attachments` into the turn's declared inputs (D4.5-A9).
///
/// This is a **submission-time** check, and it is strict on purpose: the whole list is
/// refused by name rather than accepted-with-exceptions, because a sender that believes an
/// image was delivered when it was not is the exact silent loss this batch exists to remove.
/// The checks that need the file's bytes (digest, format) happen in the loop, once, when the
/// turn's workspace is its own.
///
/// What is refused here:
///
/// * a shape that is not a list of objects;
/// * `kind` other than `image` (a `.docx`/`.pdf` is staged in the workspace and read with a
///   tool — claiming it is a model input would say it was delivered when it was not);
/// * an absolute path, a `..` component, or a path that does not resolve inside the
///   workspace;
/// * more than [`pet_loop::MAX_IMAGES_PER_TURN`] images, or a declared size over
///   [`pet_loop::MAX_ATTACHMENT_BYTES`];
/// * a `sha256` that is not `sha256:<64 hex>`.
pub fn parse_attachments(
    value: Option<&Value>,
    workspace: &Path,
) -> Result<Vec<pet_loop::TurnAttachment>, String> {
    let Some(value) = value else {
        return Ok(Vec::new());
    };
    if value.is_null() {
        return Ok(Vec::new());
    }
    let entries = value.as_array().ok_or_else(|| {
        "`attachments` must be an array of {kind, path, bytes, sha256} objects".to_string()
    })?;
    if entries.len() > pet_loop::MAX_IMAGES_PER_TURN {
        return Err(format!(
            "the submission names {} attachments; at most {} are accepted per turn",
            entries.len(),
            pet_loop::MAX_IMAGES_PER_TURN
        ));
    }
    let mut attachments = Vec::with_capacity(entries.len());
    for (index, entry) in entries.iter().enumerate() {
        let object = entry
            .as_object()
            .ok_or_else(|| format!("attachments[{index}] must be an object"))?;
        let kind = object
            .get("kind")
            .and_then(Value::as_str)
            .ok_or_else(|| format!("attachments[{index}] needs a `kind`"))?;
        let kind = match kind {
            "image" => pet_loop::AttachmentKind::Image,
            other => {
                return Err(format!(
                    "attachments[{index}] declares kind {other:?}; the only kind the model receives itself is \"image\" (a document is staged in the workspace and read with a tool)"
                ));
            }
        };
        let path = object
            .get("path")
            .and_then(Value::as_str)
            .ok_or_else(|| format!("attachments[{index}] needs a workspace-relative `path`"))?;
        let bytes = object
            .get("bytes")
            .and_then(Value::as_u64)
            .ok_or_else(|| format!("attachments[{index}] needs the staged file's `bytes`"))?;
        if bytes == 0 {
            return Err(format!("attachments[{index}] declares zero bytes"));
        }
        if bytes > pet_loop::MAX_ATTACHMENT_BYTES {
            return Err(format!(
                "attachments[{index}] declares {bytes} bytes, over the {} byte per-image limit",
                pet_loop::MAX_ATTACHMENT_BYTES
            ));
        }
        let sha256 = match object.get("sha256").and_then(Value::as_str) {
            Some(digest) => {
                let hex = digest.strip_prefix("sha256:").unwrap_or("");
                if hex.len() != 64 || !hex.chars().all(|character| character.is_ascii_hexdigit()) {
                    return Err(format!(
                        "attachments[{index}].sha256 must be `sha256:<64 hex characters>`"
                    ));
                }
                Some(digest.to_string())
            }
            None => None,
        };
        // Resolved here only to refuse an escape before a turn exists; the loop resolves it
        // again when it reads the bytes, so a file swapped in between is caught there.
        let candidate = Path::new(path);
        if candidate.is_absolute()
            || candidate.components().any(|component| {
                !matches!(
                    component,
                    std::path::Component::Normal(_) | std::path::Component::CurDir
                )
            })
        {
            return Err(format!(
                "attachments[{index}].path {path:?} must be workspace-relative with no `..`"
            ));
        }
        let root = workspace
            .canonicalize()
            .map_err(|error| format!("the workspace is not readable: {error}"))?;
        let resolved = root.join(candidate).canonicalize().map_err(|error| {
            format!("attachments[{index}].path {path:?} cannot be resolved: {error}")
        })?;
        if !resolved.starts_with(&root) {
            return Err(format!(
                "attachments[{index}].path {path:?} resolves outside the workspace"
            ));
        }
        attachments.push(pet_loop::TurnAttachment {
            kind,
            path: path.to_string(),
            bytes,
            sha256,
        });
    }
    Ok(attachments)
}

fn parse_verify_spec(value: &Value, workspace: &Path) -> Result<pet_kernel::VerifySpec, String> {
    let mode = match value.get("mode").and_then(|mode| mode.as_str()) {
        None | Some("command") => pet_kernel::VerifyMode::Command,
        Some("artifacts") => pet_kernel::VerifyMode::Artifacts,
        Some(other) => {
            return Err(format!(
                "verification.mode must be \"command\" or \"artifacts\", got {other:?}; \
                 `command` is the default when `mode` is absent"
            ));
        }
    };
    if mode == pet_kernel::VerifyMode::Artifacts {
        for forbidden in [
            "command",
            "expectExitCode",
            "expectFile",
            "expectDigest",
            "cwd",
        ] {
            if value
                .get(forbidden)
                .map(|field| !field.is_null())
                .unwrap_or(false)
            {
                return Err(format!(
                    "verification.{forbidden} cannot be combined with mode \"artifacts\": that \
                     mode takes no command and no criterion from the submission — the harness \
                     checks the files this turn wrote, and a model may not write the test it \
                     is judged by"
                ));
            }
        }
        return Ok(pet_kernel::VerifySpec {
            mode,
            command: Vec::new(),
            cwd: workspace.to_path_buf(),
            expect_exit_code: 0,
            expect_file: None,
            expect_digest: None,
            // Filled in by the turn at verification time from its own writes. A
            // submission that could put entries here would be supplying the very
            // expectation the check exists to establish.
            artifacts: Vec::new(),
        });
    }
    let command: Vec<String> = value
        .get("command")
        .and_then(|command| command.as_array())
        .map(|items| {
            items
                .iter()
                .filter_map(|item| item.as_str().map(str::to_string))
                .collect()
        })
        .ok_or_else(|| "verification.command must be an array of strings".to_string())?;
    if command.is_empty() {
        return Err("verification.command must not be empty".to_string());
    }
    let cwd = value
        .get("cwd")
        .and_then(|cwd| cwd.as_str())
        .map(PathBuf::from)
        .ok_or_else(|| "verification.cwd is required".to_string())?;
    let expect_exit_code = value
        .get("expectExitCode")
        .and_then(|code| code.as_i64())
        .unwrap_or(0) as i32;
    let expect_file = value
        .get("expectFile")
        .and_then(|path| path.as_str())
        .map(PathBuf::from);
    let expect_digest = value
        .get("expectDigest")
        .and_then(|digest| digest.as_str())
        .map(str::to_string);
    Ok(pet_kernel::VerifySpec {
        mode,
        command,
        cwd,
        expect_exit_code,
        expect_file,
        expect_digest,
        artifacts: Vec::new(),
    })
}

// ---------------------------------------------------------------------------
// Display sink
// ---------------------------------------------------------------------------

struct OneShotDisplay {
    harness: Harness,
    display: Arc<dyn DisplaySink>,
}

impl DisplaySink for OneShotDisplay {
    fn owner_stop_unconfirmed(&self, identity: &Identity) {
        self.harness
            .inner
            .settlement
            .note_unproven_quiescence(identity);
    }

    fn display(&self, update: DisplayUpdate<'_>) {
        self.display.display(update);
    }
    fn diagnostic(&self, identity: &Identity, kind: &str, note: &str) {
        self.display.diagnostic(identity, kind, note);
    }
    fn durable(&self, event: &EventEnvelope) {
        self.harness.observe_claim_event(event, false);
        self.display.durable(event);
    }
}

struct FanoutDisplay {
    harness: Harness,
    goal_attempt: bool,
}

impl DisplaySink for FanoutDisplay {
    fn owner_stop_unconfirmed(&self, identity: &Identity) {
        self.harness
            .inner
            .settlement
            .note_unproven_quiescence(identity);
    }

    fn display(&self, update: DisplayUpdate<'_>) {
        if let Some(fanout) = self.harness.fanout() {
            let key = format!(
                "{}:{}",
                update.identity.session_id,
                match update.stream {
                    DisplayStream::AssistantText => "assistant_text",
                    DisplayStream::AssistantReasoning => "assistant_reasoning",
                    DisplayStream::ToolOutput => "tool_output",
                }
            );
            if update.purpose == pet_loop::DisplayPurpose::Answer {
                if let Ok(mut last) = self.harness.inner.last_text.lock() {
                    last.insert(key, update.full_text.to_string());
                }
            }
            fanout.display(pet_rpc::DisplayFanout {
                identity: update.identity.clone(),
                stream: update.stream,
                purpose: update.purpose,
                revision: update.revision,
                replace: update.replace,
                delta: update.delta.to_string(),
                full_text: update.full_text.to_string(),
                complete: update.complete,
            });
        }
    }

    fn diagnostic(&self, identity: &Identity, kind: &str, note: &str) {
        if let Some(fanout) = self.harness.fanout() {
            fanout.diagnostic(identity, kind, note);
        }
    }

    fn durable(&self, event: &EventEnvelope) {
        self.harness.observe_claim_event(event, self.goal_attempt);
        if let Some(fanout) = self.harness.fanout() {
            fanout.durable(event);
        }
    }
}

impl Harness {
    fn observe_claim_event(&self, event: &EventEnvelope, goal_attempt: bool) {
        // `executionQuiescent` may ride on the terminal (`quiescence.executionQuiescent`)
        // or on a tool result (`executionQuiescent`): both are quiescence evidence about
        // the same turn, so both are read from the payload.
        let execution_quiescent = event
            .payload
            .get("quiescence")
            .and_then(|quiescence| quiescence.get("executionQuiescent"))
            .or_else(|| event.payload.get("executionQuiescent"))
            .and_then(|value| value.as_bool());
        if event.category == pet_kernel::event::Category::ToolResult {
            let Some(operation) = event.payload["operationId"].as_str() else {
                return;
            };
            let operation_identity = event.identity.with_operation(operation);
            match execution_quiescent {
                Some(true) => {
                    self.note_execution_quiescent(&operation_identity);
                }
                Some(false) => self
                    .inner
                    .settlement
                    .note_unproven_quiescence(&operation_identity),
                None => {}
            }
        }
        if event.category == pet_kernel::event::Category::TurnTerminal {
            // Settle before transport so an immediate submission sees the terminal's
            // quiescence decision. A Goal can still own the branch for verification.
            let side_effect_unknown = event
                .payload
                .get("quiescence")
                .and_then(|quiescence| quiescence.get("sideEffectUnknown"))
                .and_then(|value| value.as_bool());
            self.inner.settlement.settle(
                &self.inner.store,
                &event.identity,
                execution_quiescent,
                side_effect_unknown,
            );
            // A settled branch is when the retention window can finally age something
            // out (only terminal turns are eligible), and it is also off the critical
            // path because the terminal has already been published.
            if !goal_attempt {
                // The turn's own finishing sweep is not decided here: an ordinary turn owns it
                // from before the run (`Settlement::OrdinaryTurnLifetime`), so a review this turn
                // starts gets an open dispatch, and an error or an aborted future still closes it.
                Settlement::prune_retention(&self.inner.store);
            }
        }
    }
}

/// A child turn's sink: the child's own frames go to the transport under the **child's**
/// identity, and nothing about the parent's turn state is touched.
///
/// The parent's [`FanoutDisplay`] is deliberately not reused. It settles a branch on every
/// terminal and rewrites the parent's last-text cache — both belong to one specific turn, and a
/// child has its own identity and its own terminal. Reusing it would let a child settle the
/// parent's branch, which is a lie about which turn ended.
struct ChildDisplay {
    fanout: Arc<Mutex<Option<Arc<dyn Fanout>>>>,
    /// The task service, so a child's own durable steps can become `Progress` lines. Weak
    /// because the service owns this sink (through `TaskRunnerParts`): a strong handle here
    /// would keep the service — and every pool in it — alive for ever.
    tasks: std::sync::Weak<crate::tasks::TaskService>,
}

/// The step a child's own durable event states, in words a person reads.
///
/// Only two categories are steps: a model reply (`model`) and a tool the child started (its
/// name, and the target when it named one). Everything else — results, operation
/// transitions, permissions, the terminal — is either the consequence of a step or the end
/// of the turn, and turning those into `Progress` would be the fake heartbeat this lane
/// exists to remove.
fn progress_step(event: &EventEnvelope) -> Option<String> {
    match event.category {
        pet_kernel::event::Category::ModelMessage => Some("model".to_string()),
        pet_kernel::event::Category::ToolCall => {
            let tool = event.payload.get("toolName").and_then(Value::as_str)?;
            let target = event
                .payload
                .get("target")
                .and_then(|target| target.get("normalizedTarget"))
                .and_then(Value::as_str)
                .filter(|target| !target.trim().is_empty());
            Some(match target {
                Some(target) => format!("{tool} {target}"),
                None => tool.to_string(),
            })
        }
        _ => None,
    }
}

impl ChildDisplay {
    fn fanout(&self) -> Option<Arc<dyn Fanout>> {
        self.fanout.lock().ok().and_then(|cell| cell.clone())
    }
}

impl DisplaySink for ChildDisplay {
    fn display(&self, update: DisplayUpdate<'_>) {
        let Some(fanout) = self.fanout() else {
            return;
        };
        fanout.display(pet_rpc::DisplayFanout {
            identity: update.identity.clone(),
            stream: update.stream,
            purpose: update.purpose,
            revision: update.revision,
            replace: update.replace,
            delta: update.delta.to_string(),
            full_text: update.full_text.to_string(),
            complete: update.complete,
        });
    }

    fn diagnostic(&self, identity: &Identity, kind: &str, note: &str) {
        if let Some(fanout) = self.fanout() {
            fanout.diagnostic(identity, kind, note);
        }
    }

    fn durable(&self, event: &EventEnvelope) {
        // The child's own record is the only honest source for "what is it doing": a step is
        // what its turn wrote down, not what a screen guessed. A repeated step writes nothing.
        let tasks = self.tasks.upgrade();
        if let Some(note) = progress_step(event) {
            if let Some(tasks) = tasks.as_ref() {
                tasks.record_progress(&event.identity.session_id, &note);
            }
        }
        if let Some(tasks) = tasks {
            tasks.notify_changes();
        }
        if let Some(fanout) = self.fanout() {
            fanout.durable(event);
        }
    }
}

// ---------------------------------------------------------------------------
// Question bridge
// ---------------------------------------------------------------------------

/// Carries the model's question from the loop to whoever is attached.
///
/// It holds the fan-out **cell**, not the harness, so the runner does not own the object that
/// owns the runner. When no transport is attached the answer is `unavailable` — the turn
/// continues with the default it declared instead of waiting for a person who is not there,
/// which is the same answer a headless turn gets without asking at all.
struct FanoutQuestionBroker {
    fanout: Arc<Mutex<Option<Arc<dyn Fanout>>>>,
}

impl QuestionBroker for FanoutQuestionBroker {
    fn ask<'a>(&'a self, request: QuestionRequest) -> pet_kernel::ports::BoxFut<'a, QuestionReply> {
        Box::pin(async move {
            let fanout = self.fanout.lock().ok().and_then(|cell| cell.clone());
            let Some(fanout) = fanout else {
                return QuestionReply::unavailable(
                    pet_kernel::time::now_rfc3339_millis(),
                    "no transport is attached to this process, so nobody could be asked",
                );
            };
            let reply = fanout
                .request_question(pet_rpc::server::QuestionFanoutRequest {
                    identity: request.identity.clone(),
                    question_id: request.question_id.clone(),
                    request_id: request.request_id.clone(),
                    operation_id: request.operation_id.clone(),
                    question_revision: request.question_revision,
                    expires_at: request.expires_at.clone(),
                    text: request.text.clone(),
                    options: request.options.clone(),
                    default_answer: request.default_answer.clone(),
                })
                .await;
            // The status the transport reports becomes the status the record keeps. Nothing
            // here invents an answer: `Answered` is the only variant that carries words, and
            // the words are the person's, unedited.
            match reply.status {
                pet_rpc::server::QuestionFanoutStatus::Answered => QuestionReply {
                    status: pet_kernel::question::QuestionStatus::Answered,
                    text: reply.text,
                    answered_at: reply.answered_at,
                    reason: None,
                },
                pet_rpc::server::QuestionFanoutStatus::Expired => QuestionReply::expired(
                    reply.answered_at,
                    reply
                        .reason
                        .unwrap_or_else(|| "nobody answered before the question expired".into()),
                ),
                pet_rpc::server::QuestionFanoutStatus::Cancelled => QuestionReply::cancelled(
                    reply.answered_at,
                    reply
                        .reason
                        .unwrap_or_else(|| "the question was withdrawn".to_string()),
                ),
                pet_rpc::server::QuestionFanoutStatus::Unavailable => QuestionReply::unavailable(
                    reply.answered_at,
                    reply
                        .reason
                        .unwrap_or_else(|| "nobody could be asked".to_string()),
                ),
            }
        })
    }
}

// ---------------------------------------------------------------------------
// Approval bridge
// ---------------------------------------------------------------------------

struct ChildApprovalBroker {
    fanout: Arc<Mutex<Option<Arc<dyn Fanout>>>>,
    settlement: Settlement,
    tasks: std::sync::Weak<tasks::TaskService>,
    store: Store,
}
impl ApprovalBroker for ChildApprovalBroker {
    fn request<'a>(
        &'a self,
        request: ApprovalRequest,
    ) -> pet_kernel::ports::BoxFut<'a, ApprovalReply> {
        Box::pin(async move {
            let refuse = || ApprovalReply {
                decision: LoopApprovalDecision::Deny,
                responded_at: pet_kernel::time::now_rfc3339_millis(),
                responded_by: pet_kernel::event::RespondedBy::Policy,
                reason: Some("parent_approval_unavailable".into()),
                responder_connection_id: None,
            };
            let Some(tasks) = self.tasks.upgrade() else {
                return refuse();
            };
            let origin = self
                .settlement
                .active_parents()
                .into_iter()
                .find_map(|parent| {
                    tasks
                        .list(&parent.turn_id)
                        .into_iter()
                        .find(|child| child.child_session_id == request.identity.session_id)
                        .map(|child| (parent.turn_id, parent.cancel, parent.ended, child.task_id))
                });
            let Some((turn, cancel, settled, task)) = origin else {
                return refuse();
            };
            let Ok(Some(row)) = self.store.turn(&turn) else {
                return refuse();
            };
            let mut parent = request.identity.clone();
            parent.session_id = row.session_id;
            parent.branch_id = row.branch_id;
            parent.turn_id = Some(turn);
            parent.operation_id = None;
            parent.request_id = None;
            let mut delegation =
                pet_loop::ApprovalDelegation::new(parent.clone(), task, cancel.clone());
            delegation.parent_ended = settled.clone();
            let active = delegation.active.clone();
            let Some(fanout) = self.fanout.lock().ok().and_then(|value| value.clone()) else {
                return refuse();
            };
            let id = request.identity.clone();
            let pending = fanout.request_approval(ApprovalFanoutRequest {
                identity: request.identity,
                request_id: request.request_id.clone(),
                operation_id: request.operation_id,
                approval_revision: request.approval_revision,
                expires_at: request.expires_at,
                target_digest: request.target_digest,
                summary: request.summary,
                tool_name: request.tool_name,
                normalized_target: request.normalized_target,
                delegation: Some(delegation),
            });
            let ended = async {
                while !settled.load(Ordering::SeqCst) && !cancel.is_cancelled() {
                    tokio::time::sleep(std::time::Duration::from_millis(10)).await;
                }
                active.store(false, Ordering::SeqCst);
            };
            let reply = tokio::select! {reply=pending=>reply,_=ended=>return refuse()};
            if settled.load(Ordering::SeqCst) || cancel.is_cancelled() {
                return refuse();
            }
            let decision = match reply.decision {
                ApprovalFanoutDecision::Allow => LoopApprovalDecision::Allow,
                ApprovalFanoutDecision::Deny | ApprovalFanoutDecision::QuotaExceeded => {
                    LoopApprovalDecision::Deny
                }
                ApprovalFanoutDecision::Expired => LoopApprovalDecision::Expired,
                ApprovalFanoutDecision::Cancelled => LoopApprovalDecision::Cancelled,
            };
            let _=self.store.append_events(vec![pet_store::NewEvent::new(format!("event:delegated-{}-{}",pet_kernel::time::now_epoch_millis(),request.request_id.replace(':',"_")),pet_kernel::event::Category::Branch,&id,json!({"kind":"approval_delegation_result","parentIdentity":parent,"childIdentity":id,"requestId":request.request_id,"responderConnectionId":reply.responder_connection_id,"reason":reply.reason,"decision":format!("{decision:?}")}))]);
            ApprovalReply {
                decision,
                responded_at: reply.responded_at,
                responded_by: if reply.responder_connection_id.is_some() {
                    pet_kernel::event::RespondedBy::User
                } else {
                    pet_kernel::event::RespondedBy::Policy
                },
                reason: reply.reason,
                responder_connection_id: reply.responder_connection_id,
            }
        })
    }
}

struct FanoutBroker {
    harness: Harness,
}

impl ApprovalBroker for FanoutBroker {
    fn request<'a>(
        &'a self,
        request: ApprovalRequest,
    ) -> pet_kernel::ports::BoxFut<'a, ApprovalReply> {
        Box::pin(async move {
            let Some(fanout) = self.harness.fanout() else {
                // No transport attached: nobody can answer, so the request is
                // denied now rather than parked (P28/P29).
                return ApprovalReply {
                    reason: None,
                    responder_connection_id: None,
                    decision: LoopApprovalDecision::Deny,
                    responded_at: pet_kernel::time::now_rfc3339_millis(),
                    responded_by: pet_kernel::event::RespondedBy::Policy,
                };
            };
            let reply: ApprovalFanoutReply = fanout
                .request_approval(ApprovalFanoutRequest {
                    delegation: request.delegation.clone(),
                    identity: request.identity.clone(),
                    request_id: request.request_id.clone(),
                    operation_id: request.operation_id.clone(),
                    approval_revision: request.approval_revision,
                    expires_at: request.expires_at.clone(),
                    target_digest: request.target_digest.clone(),
                    summary: request.summary.clone(),
                    tool_name: request.tool_name.clone(),
                    normalized_target: request.normalized_target.clone(),
                })
                .await;
            // P22: the attribution follows the outcome, not a constant. A request that
            // ran out of time was answered by the clock (`system_timeout`); one the
            // endpoint refused for quota was never asked (`policy`); allow/deny are the
            // client's answer, and a cancel is the user withdrawing the turn.
            let (decision, responded_by) = match reply.decision {
                ApprovalFanoutDecision::Allow => (
                    LoopApprovalDecision::Allow,
                    pet_kernel::event::RespondedBy::User,
                ),
                ApprovalFanoutDecision::Deny => (
                    LoopApprovalDecision::Deny,
                    pet_kernel::event::RespondedBy::User,
                ),
                ApprovalFanoutDecision::Expired => (
                    LoopApprovalDecision::Expired,
                    pet_kernel::event::RespondedBy::SystemTimeout,
                ),
                ApprovalFanoutDecision::Cancelled => (
                    LoopApprovalDecision::Cancelled,
                    pet_kernel::event::RespondedBy::User,
                ),
                ApprovalFanoutDecision::QuotaExceeded => (
                    LoopApprovalDecision::Deny,
                    pet_kernel::event::RespondedBy::Policy,
                ),
            };
            ApprovalReply {
                reason: reply.reason,
                responder_connection_id: reply.responder_connection_id,
                decision,
                responded_at: reply.responded_at,
                responded_by,
            }
        })
    }
}

// ---------------------------------------------------------------------------
// Background services (L1: retain, list, read, stop)
// ---------------------------------------------------------------------------

/// The durable log of background-service control decisions.
///
/// One event per retain/stop. It is written **before** the answer that reports the decision,
/// because the answer tells a page "this service is kept until you stop it, the session ends or
/// the product exits" — a promise about a restart, which only a durable record can make. The
/// event id is returned as the reference to the user's own action, so the receipt names the
/// record rather than describing it.
pub struct StoreRetentionLog {
    store: Store,
}

impl StoreRetentionLog {
    pub fn new(store: Store) -> StoreRetentionLog {
        StoreRetentionLog { store }
    }
}

impl pet_tools::background::RetentionLog for StoreRetentionLog {
    fn record(&self, record: &pet_tools::background::RetentionRecord) -> Result<String, String> {
        let key = crate::output_blob::next_sequence();
        let event_id = format!(
            "event:background-retention-{}-{key}",
            pet_kernel::time::now_epoch_millis()
        );
        self.store
            .append_events(vec![pet_store::NewEvent::new(
                event_id.clone(),
                pet_kernel::event::Category::Branch,
                &record.actor,
                json!({
                    "kind": "background_retention",
                    "action": record.kind,
                    "taskId": record.task_id,
                    "program": record.program,
                    "ownerScope": record.scope,
                    "previousOwnerScope": record.previous_scope,
                    "ownerSessionId": record.owner_session_id,
                    "ownerTurnId": record.owner_turn_id,
                    "revision": record.revision,
                    "creationIdentity": record.creation_identity.to_value(),
                    "actor": record.actor.to_value(),
                    "retainedAt": record.retained_at,
                    "deadlineAt": record.deadline_at,
                    "deadlineScope": record.deadline_scope,
                    "stillRunning": record.still_running,
                }),
            )])
            .map_err(|error| error.to_string())?;
        Ok(event_id)
    }
}

/// The `background.*` surface: the page's own view of what this deployment is running.
///
/// Not a model tool and not a turn: these four calls answer a view that may be reopened long
/// after the turn that started a service, so they take the page's identity and never a turn's,
/// they make zero model requests, and every answer is a fact this process holds (plus the
/// durable record that explains how it got that way).
struct HarnessBackgroundPort {
    background: Arc<pet_tools::background::BackgroundProcesses>,
}

impl HarnessBackgroundPort {
    /// One refusal, as the protocol says it.
    ///
    /// The mapping follows `task.*`: "this is not yours" is `-32042` (an identity-scope
    /// refusal), every other refusal is a fact about the object or the state and stays
    /// `-32602` with a machine-readable `data.reason` — a page that shows a reason code must
    /// not have to parse a sentence.
    fn fault(error: pet_tools::background::ControlRefusal) -> RpcFault {
        use pet_tools::background::ControlRefusal;
        let reason = error.reason();
        let message = error.message();
        let data = error.to_value();
        match error {
            ControlRefusal::NotOwner { .. } => RpcFault::new(RpcCode::NotAttached, message)
                .with_data(json!({"reason": reason, "detail": data})),
            ControlRefusal::NotRecorded { .. } => RpcFault::new(RpcCode::InternalError, message)
                .with_data(json!({"reason": reason, "detail": data})),
            _ => RpcFault::new(RpcCode::InvalidParams, message)
                .with_data(json!({"reason": reason, "detail": data})),
        }
    }
}

impl pet_rpc::BackgroundPort for HarnessBackgroundPort {
    fn list(&self, identity: &Identity) -> Result<Value, RpcFault> {
        Ok(self.background.services(identity))
    }

    fn read(&self, identity: &Identity, task_id: &str) -> Result<Value, RpcFault> {
        self.background
            .service(task_id, identity)
            // The result is `backgroundService`, and the wrapping is the contract's, not the
            // registry's: the registry answers the view itself, which is what `exec.list` also
            // reads. A client asks for `result.service`, so the envelope is built here, once.
            .map(|view| json!({"kind": "backgroundService", "service": view}))
            .map_err(HarnessBackgroundPort::fault)
    }

    fn retain(
        &self,
        identity: &Identity,
        task_id: &str,
        expected_revision: Option<u64>,
    ) -> Result<Value, RpcFault> {
        self.background
            .retain(task_id, identity, expected_revision)
            .map(|answer| {
                let mut value = answer.to_value();
                value["kind"] = json!("backgroundRetain");
                value
            })
            .map_err(HarnessBackgroundPort::fault)
    }

    fn stop(
        &self,
        identity: &Identity,
        task_id: &str,
        expected_revision: Option<u64>,
    ) -> Result<Value, RpcFault> {
        self.background
            .stop_task(
                task_id,
                identity,
                expected_revision,
                "stopped from the page",
            )
            .map(|answer| {
                let mut value = answer.to_value();
                value["kind"] = json!("backgroundStop");
                value
            })
            .map_err(HarnessBackgroundPort::fault)
    }
}

// ---------------------------------------------------------------------------
// Backend
// ---------------------------------------------------------------------------

impl Backend for Harness {
    fn history_memory(
        &self,
        identity: &Identity,
        mode: Option<&str>,
        before: Option<u64>,
        limit: Option<usize>,
        event: Option<&str>,
        candidate: Option<&Value>,
    ) -> Result<Value, RpcFault> {
        let instance = self.instance_identity();
        if identity.profile_id != instance.profile_id || identity.backend_id != instance.backend_id
        {
            return Err(RpcFault::new(RpcCode::NotAttached, "foreign history scope"));
        }
        let persona = self
            .inner
            .config
            .persona_id
            .as_deref()
            .unwrap_or("assistant");
        if mode.is_some() && event.is_some() {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                "eventId does not apply to history.invalidate",
            ));
        }
        if let Some(mode) = mode {
            let key = format!("{}:{}", identity.session_id, identity.branch_id);
            let branch = self.inner.settlement.branch(&key);
            if branch.current().is_some_and(|turn| turn.active())
                || branch.session_active(&identity.session_id)
            {
                return Err(RpcFault::new(
                    RpcCode::InvalidParams,
                    "cannot invalidate running history",
                ));
            }
            let committed =
                side_question::coordinate_history_cleanup(self, &identity.session_id, || {
                    self.inner.store.invalidate_history_memory(identity, mode)
                })
                .map_err(store_error)?;
            self.inner.context_memory.forget(&identity.session_id);
            return Ok(committed);
        }
        if let Some(event) = event {
            return self
                .inner
                .store
                .history_memory_source(
                    identity,
                    &self.inner.config.workspace_id,
                    persona,
                    event,
                    candidate,
                )
                .map_err(store_error);
        }
        let page = (before.is_some() || limit.is_some())
            .then_some(pet_store::HistoryPage { before, limit });
        self.inner
            .store
            .history_memory_sources(identity, &self.inner.config.workspace_id, persona, page)
            .map_err(store_error)
    }

    fn rewind_restore(&self, identity: &Identity, params: &Value) -> Result<Value, RpcFault> {
        let invalid = |message: String| RpcFault::new(RpcCode::InvalidParams, message);
        let source = params["sourceTurnId"]
            .as_str()
            .ok_or_else(|| invalid("sourceTurnId required".into()))?;
        let mutation = params["mutationId"]
            .as_str()
            .filter(|value| pet_kernel::is_namespaced_id(value))
            .ok_or_else(|| invalid("namespaced mutationId required".into()))?;
        let service = rewind_service::RewindService(self.inner.store.clone());
        // Checked before the revision: a card that went stale because the window
        // closed underneath it must be answered "expired", not "the revision
        // changed" — and the reason rides in `data`, so the page shows one sentence
        // instead of parsing an English message.
        let availability = service.availability(identity, source).map_err(invalid)?;
        if availability.availability == rewind_service::EXPIRED {
            return Err(invalid("rewind copy expired".into())
                .with_data(json!({"reason": "rewind_expired"})));
        }
        let entries = availability.entries;
        let revision = pet_kernel::canonical::payload_digest(&json!(entries))
            .map_err(|error| RpcFault::new(RpcCode::InternalError, error.to_string()))?;
        if params["expectedRevision"].as_str() != Some(&revision) {
            return Err(invalid("rewind revision changed".into()));
        }
        let paths: Option<Vec<String>> = params
            .get("paths")
            .map(|value| serde_json::from_value(value.clone()))
            .transpose()
            .map_err(|error| invalid(error.to_string()))?;
        let key = format!("{}:{}", identity.session_id, identity.branch_id);
        let submission = format!(
            "submission:rewind-{}",
            &pet_kernel::canonical::sha256_digest(mutation.as_bytes())[7..]
        );
        let dedup = DedupKey::from_identity(identity, &submission);
        let receipt_id = pet_store::derive_receipt_id(&dedup);
        let turn = format!(
            "turn:rewind-{}",
            &pet_kernel::canonical::sha256_digest(receipt_id.as_bytes())[7..31]
        );
        let mut restore_identity = identity.clone();
        restore_identity.turn_id = Some(turn.clone());
        restore_identity.operation_id = None;
        let payload = json!({"text":"Restore recorded files at the user's request", "sourceTurnId":source,"revision":revision,"paths":paths});
        let mut request = self
            .turn_request(&restore_identity, &submission, &payload)
            .map_err(invalid)?;
        request.identity = restore_identity.clone();
        let cancel = CancelToken::new();
        let steering = Arc::new(pet_loop::SharedSteering::new());
        let accepted =
            |duplicate| json!({"kind":"rewindRestore","turnId":turn,"duplicate":duplicate});
        let (tool, calls) = {
            let mut running = self.inner.settlement.branch(&key);
            if let Some(fault) = running
                .current()
                .filter(|entry| entry.active.turn_id != turn)
                .and_then(|entry| entry.refusal(identity))
            {
                return Err(fault);
            }
            let tool = service
                .restore_tool(identity, source, paths.as_deref())
                .map_err(invalid)?;
            if tool.0.is_empty() {
                return Err(invalid(
                    "no selected files have a verified restore copy".into(),
                ));
            }
            let receipt = self
                .inner
                .store
                .accept_submission(&dedup, &payload, &receipt_id, None)
                .map_err(store_error)?;
            if matches!(receipt, AcceptOutcome::Conflict { .. }) {
                return Err(invalid(
                    "submission_conflict: restore selection does not match the original request"
                        .into(),
                ));
            }
            // A duplicate is either this restore's own claim or its own recorded
            // turn. A *settled leftover* from the turn that just ended is neither: it
            // names a different turn, so the branch is ours to take — and the `insert`
            // below overwrites it. Reading "any claim at all" as a duplicate was the
            // other half of the old refusal: a restore arriving right after a terminal
            // was answered `duplicate: true` for work it had never done.
            let this_turn_holds_the_branch = running
                .current()
                .is_some_and(|entry| entry.active.turn_id == turn);
            if this_turn_holds_the_branch
                || self.inner.store.turn(&turn).map_err(store_error)?.is_some()
            {
                return Ok(accepted(true));
            }
            request.receipt = receipt.receipt().clone();
            let calls = tool
                .0
                .keys()
                .enumerate()
                .map(|(index, path)| pet_kernel::ToolCallDraft {
                    call_index: index as u32,
                    tool_name: "rewind.restore".into(),
                    arguments: json!({"path":path}),
                })
                .collect();
            running.install(RunningTurn::new(
                turn.clone(),
                cancel.clone(),
                None,
                Some(dedup.clone()),
            ));
            (tool, calls)
        };
        let reply = accepted(false);
        let commit = self.inner.settlement.commit_port(&restore_identity);
        let harness = self.clone();
        let control = TurnControl {
            cancel,
            display: Arc::new(FanoutDisplay {
                harness: self.clone(),
                goal_attempt: false,
            }),
            approvals: self.workflow_broker(),
            steering,
        };
        tokio::spawn(async move {
            let _release = RunningTurnGuard {
                harness: harness.clone(),
                key,
                turn_id: turn.clone(),
            };
            use futures_util::FutureExt;
            let report =
                std::panic::AssertUnwindSafe(harness.inner.runner.run_user_tools_with_commit(
                    request,
                    control,
                    vec![Arc::new(tool)],
                    calls,
                    Some(&commit),
                ))
                .catch_unwind()
                .await;
            match report {
                Ok(Ok(())) => {}
                Ok(Err(error)) => Settlement::finish_settlement_late(
                    harness.clone(),
                    &restore_identity,
                    error.to_string(),
                ),
                Err(_) => Settlement::finish_interrupted(
                    harness.clone(),
                    &restore_identity,
                    pet_loop::recovery::SettlementCause::RunnerPanicked,
                    false,
                    "restore runner panicked".into(),
                ),
            }
        });
        Ok(reply)
    }
    fn compact_session<'a>(
        &'a self,
        session_id: &'a str,
        branch_id: Option<&'a str>,
    ) -> BoxFut<'a, Result<Value, RpcFault>> {
        crate::compact::rpc_compact(self, session_id, branch_id)
    }
    fn begin_side_question(
        &self,
        session_id: &str,
        branch_id: Option<&str>,
        question: &str,
        side_question_id: Option<&str>,
    ) -> Result<pet_rpc::server::SideQuestionStart, RpcFault> {
        Harness::begin_side_question(self, session_id, branch_id, question, side_question_id)
    }
    fn begin_side_conversation(
        &self,
        session_id: &str,
        branch_id: Option<&str>,
        question: &str,
        side_question_id: Option<&str>,
        resume: bool,
    ) -> Result<pet_rpc::server::SideQuestionStart, RpcFault> {
        Harness::begin_side_conversation(
            self,
            session_id,
            branch_id,
            question,
            side_question_id,
            resume,
        )
    }
    fn side_question_cancel(
        &self,
        session_id: &str,
        side_question_id: &str,
        branch_id: Option<&str>,
    ) -> Result<Value, RpcFault> {
        let result = self.cancel_side_question(session_id, side_question_id, branch_id)?;
        let mut value = serde_json::to_value(&result)
            .map_err(|error| RpcFault::new(RpcCode::InternalError, error.to_string()))?;
        value["kind"] = json!("sideQuestionCancel");
        Ok(value)
    }
    fn side_question_cancel_registration(
        &self,
        session_id: &str,
        side_question_id: &str,
        branch_id: Option<&str>,
        registration_id: u64,
    ) -> Result<(), RpcFault> {
        side_question::cancel_side_question_registration(
            self,
            session_id,
            side_question_id,
            branch_id,
            registration_id,
        );
        Ok(())
    }
    fn rewind_read(&self, identity: &Identity, turn: &str) -> Result<Value, RpcFault> {
        let service = rewind_service::RewindService(self.inner.store.clone());
        // `availability` is the top-level answer a page needs: whether this turn can
        // be undone at all, and if not, which of the six reasons it is. A client that
        // only reads `entries` cannot tell "nothing was written" from "we no longer
        // know", which is exactly the sentence it must not invent.
        let answer = service
            .availability(identity, turn)
            .map_err(|error| RpcFault::new(RpcCode::InvalidParams, error))?;
        let revision = pet_kernel::canonical::payload_digest(&json!(answer.entries))
            .map_err(|error| RpcFault::new(RpcCode::InternalError, error.to_string()))?;
        Ok(json!({
            "kind": "rewindRead",
            "turnId": turn,
            "availability": answer.availability,
            "entries": answer.entries,
            "revision": revision,
            "owner": "rust",
        }))
    }

    fn service(&self) -> ServiceInfo {
        let config = &self.inner.config;
        ServiceInfo {
            instance_id: config.instance_id.clone(),
            instance_epoch: config.instance_epoch,
            profile_id: config.profile_id.clone(),
            endpoint_id: pet_rpc::endpoint_id_for(&config.profile_id),
            endpoint_mode: EndpointMode::WindowsNamedPipe,
            limits: config.limits.clone(),
            // The ipc/1 feature list is closed; a harness advertises only the
            // capabilities it really implements. `lease` is deliberately absent:
            // remote leases are R2 scope.
            features: vec![
                "durable-stream".to_string(),
                "display-supersede".to_string(),
                "event-fetch".to_string(),
                "approval-two-hop".to_string(),
                "diagnostics".to_string(),
                "attach-atomic".to_string(),
                pet_rpc::server::schedule_host::FEATURE.to_string(),
                "plan-revision-v1".to_string(),
            ],
            server_started_at: pet_kernel::time::now_rfc3339_millis(),
            // The process's own answer to "where am I": a client comparing this against
            // the root it meant to reach is the only thing standing between it and an
            // orphan instance in another tree (H0-W75-G5-LEGACY-14).
            store_root: pet_kernel::paths::display_path(config.root.as_path()),
            workspace_root: pet_kernel::paths::display_path(config.workspace.as_path()),
            workspace_id: config.workspace_id.clone(),
            backend_id: config.backend_id.clone(),
            connection_id: config.connection_id.clone(),
            server_pid: std::process::id() as u64,
        }
    }

    fn accept(
        &self,
        identity: &Identity,
        submission_id: &str,
        payload: &Value,
        client_digest: Option<&str>,
    ) -> Result<AcceptOutcome, RpcFault> {
        self.inner
            .turn_lifecycle
            .accept(self, identity, submission_id, payload, client_digest)
    }

    fn start_turn(
        &self,
        identity: &Identity,
        receipt: &AcceptanceReceipt,
        submission_id: &str,
        payload: &Value,
    ) -> Result<Option<String>, RpcFault> {
        self.start_turn_receipt(identity, receipt.clone(), submission_id, payload)
            .map(|receipt| receipt.turn_id)
    }

    fn start_turn_receipt(
        &self,
        identity: &Identity,
        receipt: AcceptanceReceipt,
        submission_id: &str,
        payload: &Value,
    ) -> Result<AcceptanceReceipt, RpcFault> {
        self.start_submitted_turn(identity, receipt, submission_id, payload, None)
    }

    fn start_submitted_turn(
        &self,
        identity: &Identity,
        mut receipt: AcceptanceReceipt,
        submission_id: &str,
        payload: &Value,
        bind_schedule_host: Option<&mut pet_rpc::server::schedule_host::BindScheduleHost<'_>>,
    ) -> Result<AcceptanceReceipt, RpcFault> {
        let turn_id = self.inner.turn_lifecycle.start_turn(
            self,
            identity,
            &mut receipt,
            submission_id,
            payload,
            bind_schedule_host,
        )?;
        receipt.turn_id = turn_id;
        if payload.get("intentKind").and_then(Value::as_str) != Some("steering") {
            return Ok(receipt);
        }
        let history = self
            .inner
            .store
            .read_all_events(&identity.session_id, &identity.branch_id)
            .map_err(store_error)?;
        let store = &self.inner.store;
        let key = DedupKey::from_identity(identity, submission_id);
        let durable = store
            .steering_receipt(&identity.session_id, &identity.branch_id, submission_id)
            .map_err(store_error)?;
        let pending = store.pending_steering(&key).map_err(store_error)?;
        if let Some(row) = &pending {
            if row.receipt_id != receipt.receipt_id || row.payload_digest != receipt.payload_digest
            {
                return Err(RpcFault::new(
                    RpcCode::InternalError,
                    "steering archive does not match admission",
                ));
            }
            receipt.turn_id = Some(row.target_turn_id.clone());
        }
        // A flush may have resolved the row between the two reads. Never let an
        // earlier accepted event override that terminal state.
        let state = pending.as_ref().map(|row| row.state.as_str());
        let (status, reason) = match durable.as_ref() {
            Some(record) if record.status != "accepted" => {
                receipt.turn_id = record.target_turn_id.clone().or(receipt.turn_id);
                (record.status.as_str(), record.reason.as_deref())
            }
            _ => match state {
                Some(pet_store::PENDING_STEERING_DRAINED) => ("drained", None),
                Some(pet_store::PENDING_STEERING_DEFERRED) => (
                    "deferred",
                    Some(pet_loop::recovery::deferred_steering_reason()),
                ),
                Some(pet_store::PENDING_STEERING_PENDING) => ("accepted", None),
                None if receipt.result_ref.is_none() && receipt.turn_id.is_some() => {
                    ("accepted", None)
                }
                _ => {
                    return Err(RpcFault::new(
                        RpcCode::InternalError,
                        "missing durable steering delivery state",
                    ));
                }
            },
        };
        receipt.delivery_status = Some(json!({"status": status, "reason": reason}));
        if let Some(event) = history.iter().rev().find(|event| {
            event.category == pet_kernel::event::Category::PlanRevision
                && receipt.turn_id.as_deref() == event.identity.turn_id.as_deref()
        }) {
            receipt.plan_revision = Some(json!({
                "planId": event.payload["planId"],
                "revision": event.payload["revision"],
                "baseRevision": event.payload["baseRevision"],
                "changed": event.payload["changed"],
                "removedIds": event.payload["removedIds"],
                "replacedIds": event.payload["replacedIds"],
                "createdByTurn": event.payload.get("createdByTurn").cloned().unwrap_or(Value::Null),
            }));
        }
        Ok(receipt)
    }

    fn high_watermark(&self, session: &str, branch: &str) -> Result<u64, RpcFault> {
        self.inner
            .store
            .high_watermark(session, branch)
            .map_err(store_error)
    }

    fn oldest_available(&self, session: &str, branch: &str) -> Result<u64, RpcFault> {
        // The floor the retention pass moved, not "the first row that happens to be
        // there": after a prune those are the same number, and before one a client must
        // not be told its cursor is fine when history is about to age out.
        self.inner
            .store
            .oldest_available(session, branch)
            .map_err(store_error)
    }

    fn read_events(
        &self,
        session: &str,
        branch: &str,
        from: u64,
        limit: u32,
    ) -> Result<Vec<EventEnvelope>, RpcFault> {
        let mut identity = self.instance_identity();
        identity.session_id = session.into();
        identity.branch_id = branch.into();
        self.inner
            .store
            .read_current_history_events(&identity, from, limit)
            .map_err(store_error)
    }

    fn recall_history_version(&self, identity: &Identity, sequence: u64) -> Result<u64, RpcFault> {
        self.inner
            .store
            .recall_history_version(identity, sequence)
            .map_err(store_error)
    }

    fn fact_notification_context(
        &self,
        mutation: &str,
    ) -> Result<(Option<u64>, Option<String>), RpcFault> {
        let revision = self
            .inner
            .store
            .fact_change_revision(&self.inner.config.profile_id, mutation)
            .map_err(store_error)?;
        let persona = self
            .inner
            .config
            .persona_id
            .clone()
            .unwrap_or_else(|| "assistant".into());
        Ok((revision, Some(persona)))
    }

    fn history_snapshot(
        &self,
        identity: &Identity,
        from: u64,
        limit: u32,
    ) -> Result<(Vec<EventEnvelope>, u64, u64, u64), RpcFault> {
        self.inner
            .store
            .read_current_history_snapshot(identity, from, limit)
            .map_err(store_error)
    }

    fn current_history_page(
        &self,
        identity: &Identity,
        before: Option<u64>,
        limit: u32,
    ) -> Result<(Vec<EventEnvelope>, bool, u64, u64), RpcFault> {
        self.inner
            .store
            .current_history_page(identity, before, limit)
            .map_err(store_error)
    }

    fn turn_usage(
        &self,
        session: &str,
        branch: &str,
        turn_id: Option<&str>,
        limit_rows: u32,
    ) -> Result<Option<pet_rpc::TurnUsageData>, RpcFault> {
        let terminal = self
            .inner
            .store
            .read_turn_terminal(session, branch, turn_id)
            .map_err(store_error)?;
        let Some(event) = terminal else {
            return Ok(None);
        };
        // The turn id comes from the record, not from the request: a caller that asked
        // for the newest terminal must be told which turn it actually got.
        let recorded_turn = event
            .payload
            .get("turnId")
            .and_then(|value| value.as_str())
            .map(str::to_string)
            .or_else(|| event.identity.turn_id.clone())
            .unwrap_or_default();
        if let Some(requested) = turn_id {
            if requested != recorded_turn {
                return Ok(None);
            }
        }
        // A terminal written by a build without a ledger has no `usage` key: `None` here
        // is "this turn recorded no rows", never an empty ledger pretending zero spend.
        let Some(usage) = event
            .payload
            .get("usage")
            .and_then(|value| value.as_object())
        else {
            return Ok(None);
        };
        let mut requests: Vec<Value> = usage
            .get("requests")
            .and_then(|value| value.as_array())
            .cloned()
            .unwrap_or_default();
        let truncated = requests.len() > limit_rows as usize;
        requests.truncate(limit_rows as usize);
        let missing_request_ids = usage
            .get("missingRequestIds")
            .and_then(|value| value.as_array())
            .map(|ids| {
                ids.iter()
                    .filter_map(|id| id.as_str().map(str::to_string))
                    .collect()
            })
            .unwrap_or_default();
        Ok(Some(pet_rpc::TurnUsageData {
            turn_id: recorded_turn,
            requests,
            usage_complete: usage
                .get("usageComplete")
                .and_then(|value| value.as_bool())
                .unwrap_or(false),
            missing_request_ids,
            truncated,
        }))
    }

    fn cancel(
        &self,
        identity: &Identity,
        expected_turn: Option<&str>,
        reason: &str,
    ) -> Result<CancelOutcome, RpcFault> {
        self.inner
            .turn_lifecycle
            .cancel(self, identity, expected_turn, reason)
    }

    fn recall(
        &self,
        identity: &Identity,
        anchor_event_id: &str,
    ) -> pet_rpc::BoxFut<'_, Result<pet_rpc::RecallData, RpcFault>> {
        self.inner
            .turn_lifecycle
            .recall(self, identity, anchor_event_id)
    }

    fn running_turn(&self, session: &str, branch: &str) -> Option<String> {
        self.inner.settlement.active_turn(session, branch)
    }

    fn display_snapshot(&self, session: &str, branch: &str) -> Option<Value> {
        let key = assistant_display_key(session);
        let text = self
            .inner
            .last_text
            .lock()
            .ok()
            .and_then(|last| last.get(&key).cloned())?;
        let _ = branch;
        Some(json!({
            "stream": "assistant_text",
            "revision": 1,
            "coversFromRevision": 1,
            "mode": "snapshot",
            "text": text,
            "textDigest": pet_kernel::canonical::sha256_digest(text.as_bytes()),
            "complete": false,
            "droppedSinceLast": 0,
        }))
    }

    fn respond_approval(
        &self,
        request: &ApprovalRespondRequest,
    ) -> Result<ApprovalOutcome, RpcFault> {
        let turn_ended = self
            .running_turn(&request.identity.session_id, &request.identity.branch_id)
            .is_none();
        Ok(ApprovalOutcome {
            request_id: request.request_id.clone(),
            resolved: !turn_ended,
            late: turn_ended,
            turn_ended,
            audit_only: turn_ended,
        })
    }

    fn list_sessions(
        &self,
        profile_id: &str,
        backend_id: &str,
        after: Option<(&str, &str)>,
        limit: u32,
    ) -> Result<Vec<SessionSummaryData>, RpcFault> {
        let rows = self
            .inner
            .store
            .list_sessions(profile_id, backend_id, after, limit)
            .map_err(store_error)?;
        Ok(rows
            .into_iter()
            .map(|row| SessionSummaryData {
                session_id: row.session_id,
                branch_id: row.branch_id,
                updated_at: row.updated_at,
                last_sequence: row.last_sequence,
                last_published_sequence: row.last_published_sequence,
                event_count: row.event_count,
                terminal: row.terminal.map(|terminal| SessionTerminalData {
                    turn_id: terminal.turn_id,
                    terminal_state: terminal.terminal_state,
                    recorded_at: terminal.recorded_at,
                }),
            })
            .collect())
    }

    fn read_referenced_blob(
        &self,
        profile_id: &str,
        digest: &str,
    ) -> Result<Option<Vec<u8>>, RpcFault> {
        // The store answers both halves under one read lease: the reference check and
        // the bytes cannot be separated by a retention pass collecting this digest.
        match self
            .inner
            .store
            .read_referenced_blob(profile_id, digest)
            .map_err(store_error)?
        {
            pet_store::ReferencedBlob::Bytes(bytes) => Ok(Some(bytes)),
            pet_store::ReferencedBlob::Unreferenced => Ok(None),
        }
    }

    fn reconcile_operation(
        &self,
        request: &pet_loop::ReconcileRequest,
    ) -> Result<ReconcileReply, RpcFault> {
        let report = Harness::reconcile_operation(self, request).map_err(reconcile_fault)?;
        Ok(ReconcileReply {
            outcome: report.outcome,
            claim_released: report.claim_released,
        })
    }

    fn config_port(&self) -> Option<Arc<dyn pet_rpc::ConfigPort>> {
        Some(Arc::new(HarnessConfigPort {
            harness: self.clone(),
        }))
    }

    fn goal_port(&self) -> Option<Arc<dyn pet_rpc::GoalPort>> {
        Some(Arc::new(
            crate::goals::HarnessGoalPort::new(
                self.inner.store.clone(),
                self.inner.config.workspace_id.clone(),
                format!("config:{}", self.inner.config.workspace_id),
            )
            .with_harness(self.clone()),
        ))
    }

    fn bind_schedule_receipt(
        &self,
        identity: &pet_kernel::Identity,
        deadline: &str,
        arguments: &Value,
    ) -> Option<String> {
        schedule_receipt::bind(
            self.store(),
            identity,
            &self.config().workspace_id,
            deadline,
            arguments,
        )
    }

    fn record_schedule_cancel_dispatch(
        &self,
        identity: &pet_kernel::Identity,
        task: &str,
    ) -> Option<String> {
        schedule_receipt::record_cancel(self.store(), identity, &self.config().workspace_id, task)
    }

    fn discard_schedule_cancel_dispatch(&self, proof: &str) -> Result<(), RpcFault> {
        self.store()
            .discard_schedule_cancel_dispatch(proof.into())
            .map_err(|_| {
                RpcFault::new(RpcCode::InternalError, "schedule receipt store unavailable")
            })
    }

    fn publish_schedule_receipt(&self, params: &Value) -> Result<Value, RpcFault> {
        schedule_receipt::publish(self.store(), params)
    }

    fn maintain_schedule_projection(&self) -> Result<Value, RpcFault> {
        self.store()
            .maintain_schedule_projection()
            .map(|capacity| json!(capacity))
            .map_err(|_| {
                RpcFault::new(RpcCode::InternalError, "schedule receipt store unavailable")
            })
    }

    fn memory_port(&self) -> Option<Arc<dyn pet_rpc::MemoryPort>> {
        Some(Arc::new(HarnessMemoryPort {
            service: memory_service::MemoryService::new(self.inner.store.clone()),
        }))
    }

    fn task_port(&self) -> Option<Arc<dyn pet_rpc::TaskPort>> {
        Some(Arc::new(HarnessTaskPort {
            tasks: Arc::clone(&self.inner.tasks),
            store: self.inner.store.clone(),
        }))
    }

    /// The `background.*` port: what this deployment is running, who holds it, and the two
    /// decisions a page may take about it.
    ///
    /// Always present. A page that cannot list what is running cannot offer "stop", and a
    /// deployment with background services but no view of them is the state this lane exists to
    /// end — so this is not an optional port like the goal or memory ones.
    fn background_port(&self) -> Option<Arc<dyn pet_rpc::BackgroundPort>> {
        Some(Arc::new(HarnessBackgroundPort {
            background: Arc::clone(&self.inner.background),
        }))
    }

    fn shutdown(&self) {
        if let Ok(mut flag) = self.inner.shutdown.lock() {
            *flag = true;
        }
    }
}

/// The `task.*` surface of one running harness: the product's per-child stop and read.
///
/// It holds the **service**, not a second task book: `cancel_child`/`child_view` are the same
/// facts the model's own `task.*` tools are built on, and the ownership check happens where the
/// task record lives. The store is here for one reason only — a child that this process does not
/// hold any more (after a restart) is still a recorded child, and the port has to tell "it
/// settled" from "I have never heard of it".
struct HarnessTaskPort {
    tasks: Arc<crate::tasks::TaskService>,
    store: Store,
}

impl HarnessTaskPort {
    /// Turns one task-service answer into the protocol's answer.
    ///
    /// `NotYourChild` becomes `-32042 not_attached` — the same code the approval and reconcile
    /// paths use for "this identity does not own that object", so a client has one rule for
    /// identity-scope refusals and never has to read a sentence. `UnknownTask` is a `-32602`:
    /// nothing about the caller is wrong, the id names nothing this service knows.
    fn fault(error: crate::tasks::TaskError) -> RpcFault {
        // The sentence for a child that cannot be continued is the error's **own** `Display`, the
        // same one the model's `task.resume` answer carries: one wording, not two.
        let display = error.to_string();
        match error {
            crate::tasks::TaskError::NotYourChild {
                task_id,
                parent_turn_id,
            } => RpcFault::new(
                RpcCode::NotAttached,
                format!(
                    "task `{task_id}` belongs to the parent turn `{parent_turn_id}`; a child can \
                     only be read or stopped by the turn that spawned it"
                ),
            )
            .with_data(json!({
                "reason": "not_your_child",
                "taskId": task_id,
                "parentTurnId": parent_turn_id,
            })),
            crate::tasks::TaskError::UnknownTask(task_id) => RpcFault::new(
                RpcCode::InvalidParams,
                format!("there is no task `{task_id}` in this profile"),
            )
            .with_data(json!({"reason": "unknown_task", "taskId": task_id})),
            // A child that cannot be continued is **not** an internal error: it is still running,
            // its outcome is unknown, or this process does not hold the slot a resume continues.
            // All three are facts about that child, and the sentence says which — a `-32603` here
            // sent clients looking for a harness fault and told them nothing actionable.
            crate::tasks::TaskError::NotResumable { task_id, reason } => {
                RpcFault::new(RpcCode::InvalidParams, display).with_data(json!({
                    "reason": "not_resumable",
                    "taskId": task_id,
                    "detail": reason,
                }))
            }
            other => RpcFault::new(RpcCode::InternalError, other.to_string()),
        }
    }

    /// The parts of a `task.*` request the port needs: the parent turn, the parent session and
    /// the child. The protocol layer already refused a request without a turn or a task id; this
    /// only re-reads the two fields it passed.
    fn claim(params: &Value) -> Result<(String, String, String, String), RpcFault> {
        let identity = params
            .get("identity")
            .cloned()
            .map(serde_json::from_value::<pet_kernel::Identity>)
            .transpose()
            .map_err(|error| {
                RpcFault::new(RpcCode::InvalidParams, format!("identity shape: {error}"))
            })?
            .ok_or_else(|| RpcFault::new(RpcCode::InvalidParams, "identity is required"))?;
        let task_id = params
            .get("taskId")
            .and_then(|value| value.as_str())
            .ok_or_else(|| RpcFault::new(RpcCode::InvalidParams, "taskId is required"))?;
        let turn = identity.turn_id.clone().unwrap_or_default();
        Ok((
            turn,
            identity.session_id.clone(),
            identity.branch_id.clone(),
            task_id.to_string(),
        ))
    }

    fn visible_result(
        &self,
        session: &str,
        branch: &str,
        task_id: &str,
    ) -> Result<Option<pet_store::TaskResultRow>, RpcFault> {
        let results = self
            .store
            .task_results_in_scope(session, branch)
            .map_err(store_error)?;
        Ok(results
            .into_iter()
            .filter(|row| row.task_id == task_id)
            .max_by_key(|row| row.result_revision))
    }

    fn result_not_visible(task_id: &str) -> RpcFault {
        RpcFault::new(
            RpcCode::InvalidParams,
            format!("task `{task_id}` has no durable result visible on this branch yet"),
        )
        .with_data(json!({
            "reason": "result_not_visible",
            "taskId": task_id,
        }))
    }
}

impl pet_rpc::TaskPort for HarnessTaskPort {
    fn list(&self, params: &Value) -> Result<Value, RpcFault> {
        let identity = params
            .get("identity")
            .cloned()
            .map(serde_json::from_value::<pet_kernel::Identity>)
            .transpose()
            .map_err(|error| {
                RpcFault::new(RpcCode::InvalidParams, format!("identity shape: {error}"))
            })?
            .ok_or_else(|| RpcFault::new(RpcCode::InvalidParams, "identity is required"))?;
        let turn = identity
            .turn_id
            .clone()
            .filter(|turn| !turn.trim().is_empty())
            .ok_or_else(|| {
                RpcFault::new(RpcCode::InvalidParams, "task.list needs identity.turnId")
                    .with_data(json!({"reason": "identity_turn_missing", "method": "task.list"}))
            })?;
        // The same ownership check `read` makes, at the turn's own record: a session (or
        // branch) that does not own this turn is refused, not shown an empty tree. The
        // refusal is the caller's claim being wrong, which is a fault; "no children" is an
        // answer and must not be reachable by guessing a turn id.
        let parent = self.store.turn(&turn).map_err(store_error)?;
        if parent.as_ref().is_some_and(|parent| {
            parent.session_id != identity.session_id || parent.branch_id != identity.branch_id
        }) {
            return Err(Self::fault(crate::tasks::TaskError::NotYourChild {
                task_id: turn.clone(),
                parent_turn_id: turn,
            }));
        }
        // The projection is the service's, not this file's: `tree()` already states every
        // child's phase, its result revision and the step it last reported. The result rows
        // are aligned with the branch's visible history so a clear boundary, retention or an
        // unpublished lane event hides the same result the model tools hide.
        let mut tree = self.tasks.tree(&turn);
        crate::tasks::stored::align_tree_results(
            &self.store,
            &identity.session_id,
            &identity.branch_id,
            &mut tree,
        )
        .map_err(Self::fault)?;
        tree["kind"] = json!("taskList");
        // The alias `tree()` keeps for its in-tree readers is not republished on a new method:
        // one number, one name.
        if let Some(object) = tree.as_object_mut() {
            object.remove("poolRequests");
        }
        Ok(tree)
    }

    fn read(&self, params: &Value) -> Result<Value, RpcFault> {
        let (turn, session, branch, task_id) = Self::claim(params)?;
        let parent_turn = self.store.turn(&turn).map_err(store_error)?;
        if parent_turn
            .as_ref()
            .is_some_and(|parent| parent.session_id != session || parent.branch_id != branch)
        {
            return Err(Self::fault(crate::tasks::TaskError::NotYourChild {
                task_id,
                parent_turn_id: turn,
            }));
        }
        // The same ownership check the cancel uses: reading another turn's child would hand a
        // client the tool log of work it never asked for.
        match self.tasks.child_of(&turn, &session, &task_id) {
            Ok(_) => {}
            Err(error) => {
                // A child this process does not hold: answer from the durable record, which is
                // still a fact about that child (and still only for its own parent turn).
                if let crate::tasks::TaskError::UnknownTask(_) = &error {
                    let parent = crate::tasks::DurableParent {
                        turn_id: &turn,
                        session_id: &session,
                    };
                    if let Some(mut view) =
                        crate::tasks::durable_child(&self.store, &parent, &task_id)
                            .map_err(Self::fault)?
                    {
                        let terminal =
                            matches!(view["phase"].as_str(), Some("settled") | Some("unknown"));
                        if terminal && view["result"].is_null() {
                            return Err(Self::result_not_visible(&task_id));
                        }
                        view["kind"] = json!("taskRead");
                        return Ok(view);
                    }
                }
                return Err(Self::fault(error));
            }
        }
        let mut view = self.tasks.child_view(&task_id).ok_or_else(|| {
            RpcFault::new(
                RpcCode::InternalError,
                "the child vanished while it was read",
            )
        })?;
        let visible = self.visible_result(&session, &branch, &task_id)?;
        let terminal = matches!(view["phase"].as_str(), Some("settled") | Some("unknown"));
        match visible {
            Some(row) => {
                let child_session = view["childSessionId"]
                    .as_str()
                    .unwrap_or_default()
                    .to_string();
                view["result"] = crate::tasks::stored::result_view(&row, &child_session);
            }
            None if terminal => return Err(Self::result_not_visible(&task_id)),
            None => view["result"] = Value::Null,
        }
        view["kind"] = json!("taskRead");
        Ok(view)
    }

    fn cancel<'a>(
        &'a self,
        params: &'a Value,
    ) -> pet_kernel::ports::BoxFut<'a, Result<Value, RpcFault>> {
        Box::pin(async move {
            let (turn, session, _branch, task_id) = Self::claim(params)?;
            let reason = params
                .get("reason")
                .and_then(|value| value.as_str())
                .unwrap_or("user_stop")
                .to_string();
            let outcome = match self
                .tasks
                .cancel_child(&turn, &session, &task_id, &reason)
                .await
            {
                Ok(outcome) => outcome,
                // An id that names nothing is a **business answer**, not a fault: the contract
                // says `accepted=false, reason=unknown_task`, and a client that had to catch
                // `-32602` here would treat a fact about the id as a broken call. Ownership is
                // still a fault (it is a claim about the caller), so everything else keeps the
                // mapping below.
                Err(crate::tasks::TaskError::UnknownTask(task_id)) => {
                    return Ok(json!({
                        "kind": "taskCancel",
                        "taskId": task_id,
                        "accepted": false,
                        "reason": "unknown_task",
                        // No state exists to report, so the phase is the one member the enum has
                        // for "nothing here": `unknown`. `reason` is what says why.
                        "phase": "unknown",
                        "settled": false,
                        "drained": false,
                        "quiescent": false,
                        "pending": false,
                        "processesStillRunning": [],
                        "note": "there is no child task by that id in this profile: nothing was stopped",
                    }));
                }
                Err(other) => return Err(Self::fault(other)),
            };
            let mut value = serde_json::to_value(&outcome).unwrap_or_else(|_| json!({}));
            value["kind"] = json!("taskCancel");
            Ok(value)
        })
    }

    /// `task.resume`: the same ownership check `cancel` makes, then the service's own decision.
    ///
    /// The ownership check is repeated here, before the service is asked, for the reason
    /// `task.read` makes it: a resume started for a turn that does not own the child would be
    /// work another conversation pays for. The service then decides whether the child *can* be
    /// continued (`NotResumable`, one case per reason) — this port never re-derives that.
    fn resume<'a>(
        &'a self,
        params: &'a Value,
    ) -> pet_kernel::ports::BoxFut<'a, Result<Value, RpcFault>> {
        Box::pin(async move {
            let (turn, session, branch, task_id) = Self::claim(params)?;
            let prompt = params
                .get("prompt")
                .and_then(Value::as_str)
                .unwrap_or_default()
                .trim()
                .to_string();
            let parent = self.store.turn(&turn).map_err(store_error)?;
            if parent
                .as_ref()
                .is_some_and(|parent| parent.session_id != session || parent.branch_id != branch)
            {
                return Err(Self::fault(crate::tasks::TaskError::NotYourChild {
                    task_id,
                    parent_turn_id: turn,
                }));
            }
            let receipt = self
                .tasks
                .resume_child(&turn, &session, &task_id, &prompt)
                .await
                .map_err(Self::fault)?;
            Ok(json!({
                "kind": "taskResume",
                "taskId": receipt.task_id,
                "parentTurnId": turn,
                // The **same** session the child had: a resume continues that child, it does
                // not start a new one under its id.
                "childSessionId": receipt.child_session_id,
                "status": receipt.status,
                // `status` and `queued` are one fact in two spellings, so a view that reads one
                // and a trace that reads the other cannot disagree.
                "queued": receipt.status == "queued",
            }))
        })
    }
}

/// The `memory.*` surface of one running harness.
///
/// It holds the *service*, not the store: the user profile is the store's own profile
/// id, so a client cannot name somebody else's, and the gates that refuse a credential
/// or an authorization claim run inside the store's transaction rather than here.
struct HarnessMemoryPort {
    service: memory_service::MemoryService,
}

impl HarnessMemoryPort {
    fn fault(error: memory_service::MemoryError) -> RpcFault {
        match error {
            memory_service::MemoryError::InvalidParams(message) => {
                RpcFault::new(RpcCode::InvalidParams, message)
            }
            memory_service::MemoryError::Store(error) => RpcFault::new(
                RpcCode::InternalError,
                format!("memory store failed: {error}"),
            ),
        }
    }
}

impl pet_rpc::MemoryPort for HarnessMemoryPort {
    fn query(&self, params: &Value) -> Result<Value, RpcFault> {
        self.service.query(params).map_err(Self::fault)
    }

    fn read(&self, params: &Value) -> Result<Value, RpcFault> {
        self.service.read(params).map_err(Self::fault)
    }

    fn mutate(&self, params: &Value) -> Result<Value, RpcFault> {
        self.service.mutate(params).map_err(Self::fault)
    }

    fn lookup_scheduled(&self, params: &Value) -> Result<Value, RpcFault> {
        self.service.lookup_scheduled(params).map_err(Self::fault)
    }

    fn import(&self, params: &Value) -> Result<Value, RpcFault> {
        self.service.import(params).map_err(Self::fault)
    }

    fn observe_files(&self, params: &Value) -> Result<Value, RpcFault> {
        self.service.observe_files(params).map_err(Self::fault)
    }
}

/// The `config.*` / `runtime.describe` surface of one running harness.
///
/// It reads through the harness, not around it: the snapshot's tool list is built
/// from the same registry constructor and the same policy object the turn uses, so
/// a tool that appears in the panel's "may use" list is the tool the request will
/// actually carry.
struct HarnessConfigPort {
    harness: Harness,
}

impl HarnessConfigPort {
    fn service(&self) -> config_service::ConfigService {
        config_service::ConfigService::new(self.harness.inner.store.clone())
            .with_runtime(config_service::RuntimeFacts {
                connection_id: self.harness.inner.config.connection_id.clone(),
                provider_id: Some(self.harness.inner.config.loop_config.provider_id.clone()),
                // `runtime.describe` answers "which workspace is this?" with the id this
                // process was started with: the panel compares that against the document,
                // and a process reporting the document's newer value would say it is
                // working in a workspace it has never written a row in.
                workspace_id: Some(self.harness.inner.config.workspace_id.clone()),
                // The same launch fact the describe reply above reports: this process's own
                // credential mode, so a saved `authMode` that is not in force is visible here
                // too.
                auth_mode: self.harness.inner.config.auth_mode,
                workspace_root: Some(pet_kernel::paths::display_path(
                    &self.harness.inner.config.workspace,
                )),
            })
            .with_tool_names(self.harness.inner.permission_catalogue.clone())
    }

    fn fault(error: config_service::ConfigError) -> RpcFault {
        match error {
            config_service::ConfigError::Invalid(errors) => RpcFault::new(
                RpcCode::InvalidParams,
                format!("{} configuration field(s) are invalid", errors.len()),
            )
            .with_data(json!({
                "errors": errors,
                // A panel puts each message next to its control, so the paths travel
                // with the refusal instead of only a count.
                "kind": "config.invalid",
            })),
            config_service::ConfigError::UnknownNamespace(namespace) => RpcFault::new(
                RpcCode::InvalidParams,
                format!("unknown namespace {namespace}"),
            )
            .with_data(json!({"kind": "config.unknown_namespace"})),
            config_service::ConfigError::Store(error) => {
                RpcFault::new(RpcCode::InternalError, format!("{error}"))
                    .with_data(json!({"kind": "config.store"}))
            }
        }
    }

    /// What this process is really running, as a model reference the snapshot can
    /// compare the configuration against.
    fn live_model(harness: &Harness) -> Option<config_service::ModelRef> {
        live_model_of(
            &harness.inner.config.loop_config,
            &harness.inner.config.protocol,
            harness.inner.config.connection_id.as_deref(),
        )
    }

    fn live_state(harness: &Harness) -> config_service::LiveState {
        let running = harness.inner.settlement.active_scope();
        config_service::LiveState {
            turn_running: running,
        }
    }
}

impl pet_rpc::ConfigPort for HarnessConfigPort {
    fn schema(&self) -> Result<Value, RpcFault> {
        Ok(self.service().schema())
    }

    fn get(&self, namespace: &str) -> Result<Option<Value>, RpcFault> {
        let reply = self.service().get(namespace).map_err(Self::fault)?;
        Ok(reply.map(|reply| {
            json!({
                "namespace": reply.namespace,
                "revision": reply.revision,
                "document": reply.document,
                "updatedAt": reply.updated_at,
            })
        }))
    }

    fn validate(&self, namespace: &str, document: &Value) -> Result<Value, RpcFault> {
        let errors = self.service().validate(namespace, document);
        Ok(json!({
            "valid": errors.is_empty(),
            "errors": errors,
        }))
    }

    fn patch(&self, params: &Value) -> Result<Value, RpcFault> {
        let namespace = params
            .get("namespace")
            .and_then(Value::as_str)
            .ok_or_else(|| RpcFault::new(RpcCode::InvalidParams, "namespace is required"))?;
        let mutation_id = params
            .get("mutationId")
            .and_then(Value::as_str)
            .ok_or_else(|| RpcFault::new(RpcCode::InvalidParams, "mutationId is required"))?;
        let patch = params
            .get("patch")
            .cloned()
            .ok_or_else(|| RpcFault::new(RpcCode::InvalidParams, "patch is required"))?;
        let expected = params.get("expectedRevision").and_then(Value::as_u64);
        let request = config_service::PatchRequest {
            namespace: namespace.to_string(),
            expected_revision: expected,
            patch,
            mutation_id: mutation_id.to_string(),
        };
        let live = Self::live_state(&self.harness);
        let reply = self.service().patch(request, &live).map_err(Self::fault)?;
        Ok(match reply {
            config_service::PatchReply::Committed(committed) => json!({
                "kind": "config.patch",
                "namespace": committed.namespace,
                "revision": committed.revision,
                "document": committed.document,
                "activation": committed.activation.as_str(),
                "replayed": committed.replayed,
                "revokeImmediate": committed.revoke_immediate,
                "policyRevision": committed.policy_revision,
                "mutationId": committed.mutation_id,
            }),
            // A lost compare-and-swap is an answer, not an error: the panel keeps the
            // draft on screen and shows the difference.
            config_service::PatchReply::Conflict(conflict) => json!({
                "kind": "config.patch.conflict",
                "namespace": conflict.namespace,
                "currentRevision": conflict.current_revision,
                "currentDocument": conflict.current_document,
                "draft": conflict.draft,
                "differences": conflict.differences,
            }),
        })
    }

    fn describe(&self, session_id: Option<&str>) -> Result<Value, RpcFault> {
        let harness = &self.harness;
        let config = &harness.inner.config;
        let tools = ToolTable::tools_for(
            &harness.inner.store,
            &config.workspace,
            config.test_tools,
            config.host_tools.as_deref(),
            Some(&harness.inner.mcp),
            HostPorts {
                memory: MemoryIdentity {
                    workspace_id: &config.workspace_id,
                    persona_id: config.persona_id.as_deref(),
                },
                tasks: harness.inner.tool_table.task_control(),
                background: Arc::clone(&harness.inner.background),
                async_inputs: Some(harness.inner.async_inputs.async_inputs()),
                published: Some(durable_published_notifier(&harness.inner.fanout)),
                offer_goals: ToolTable::offer_goals(config, true),
            },
        );
        // The stored execution document is part of the policy: without applying it here the
        // panel would describe the launch flags while the turn ran the saved settings — the
        // two-descriptions defect in its most expensive form. `StorePolicySource` is the same
        // derivation the turn's snapshot and the dispatch read.
        let policy = pet_loop::LivePolicy::policy_now(&config_service::StorePolicySource::new(
            harness.inner.store.clone(),
            Harness::policy_with_declared_endpoints(config),
            config.workspace_id.clone(),
            harness.inner.permission_catalogue.clone(),
        ));
        let registry_revision = format!(
            "registry:{}",
            pet_kernel::canonical::payload_digest(&json!(tools.names()))
                .map(|digest| digest.trim_start_matches("sha256:").to_string())
                .unwrap_or_else(|_| "unknown".to_string())
        );
        let inputs = config_service::RuntimeInputs {
            session_id: session_id.map(str::to_string),
            policy: &policy,
            tools: &tools,
            registry_revision,
            live_model: Self::live_model(harness),
            limits: json!({
                "maxTurnRequests": config.loop_config.request_limit(),
                "maxTurnTokens": config.loop_config.budget.max_tokens,
                "maxFrameBytes": config.limits.max_frame_bytes,
                "maxPendingApprovals": config.limits.max_pending_approvals,
            }),
            host_services: json!({
                "webSearchEngine": if pet_tools::HostTools::parse(config.host_tools.as_deref())
                    .web_search
                    .is_some()
                {
                    "host"
                } else {
                    "none"
                },
            }),
        };
        let service = self.service();
        let snapshot = service
            .describe_with_turn(&inputs, pet_loop::TurnFacts::of(&config.loop_config))
            .map_err(Self::fault)?;
        let mut value = serde_json::to_value(&snapshot)
            .map_err(|error| RpcFault::new(RpcCode::InternalError, format!("snapshot: {error}")))?;
        // The digest goes into the audit trail here, so "which snapshot was this
        // request made under" is a recorded fact and not a re-derivation.
        let _ = service.record_snapshot(&snapshot);
        value["digest"] = json!(snapshot.digest);
        value["connectionId"] = json!(config.connection_id);
        Ok(value)
    }
}

/// One-shot turn for the `run` subcommand: builds the harness, runs the turn with
/// a scripted provider and returns the process exit code the terminal state maps
/// to.
/// One task, start to finish, with no human in the loop.
///
/// A submission without a `verification` spec runs, and ends honestly.
///
/// `contracts/events.schema.json` types a `completed` turn as requiring a `verificationId`,
/// so a turn with no criterion can never complete. Since D4.5-A8 its terminal is
/// `failed·verification_inconclusive` — a partial delivery plus pending items naming the
/// missing criterion — and not the false failure `verification_failed` it used to report.
///
/// This verb used to refuse such submissions before starting them, which was right only
/// while no honest terminal existed. It exists now, and refusing would keep every open
/// task ("write the report", "clean this tree up") out of the one-shot path entirely, so
/// the refusal is gone: the task runs, the model does the work, and the record says no
/// independent judgement was made. What does **not** change is the claim: with no
/// criterion nothing can reach `completed`, and `completed_verified` still requires a
/// verdict from a separate process.
pub async fn run_one_shot(
    config: HarnessConfig,
    submission: Value,
    provider: Arc<dyn pet_kernel::Provider>,
    approval: ApprovalPolicy,
) -> Result<TurnReport, String> {
    let harness = Harness::open(config)
        .map_err(|error| format!("cannot open the store: {error}"))?
        .with_provider(provider)
        .with_workflow(approval);
    // X16: a submission may be admitted once, so the identity of *this* invocation has to
    // be its own. A task file with no `submissionId` used to fall back to one constant, and
    // the second `run` against the same store then found out inside the store — first as a
    // raw `UNIQUE constraint failed: events.event_id`, later as `illegal_state: submission
    // already admitted by …`. Neither is an answer; both are a crash wearing a name. So the
    // default is unique per invocation (two `run`s are two submissions and two turns), and a
    // caller who *reuses* an explicit id gets a refusal that says what to do, before
    // anything starts.
    let submission_id = match submission
        .get("submissionId")
        .and_then(|value| value.as_str())
    {
        Some(named) => named.to_string(),
        None => format!("submission:oneshot-{}", invocation_suffix()),
    };
    let identity = Identity::new(
        &harness.inner.config.profile_id,
        &harness.inner.config.instance_id,
        harness.inner.config.instance_epoch,
        &harness.inner.config.backend_id,
        submission
            .get("sessionId")
            .and_then(|value| value.as_str())
            .unwrap_or("session:oneshot"),
        submission
            .get("branchId")
            .and_then(|value| value.as_str())
            .unwrap_or("branch:main"),
    )
    // The turn id seeds every event id (`event:<turn suffix>-<n>`), so a constant one made
    // the second `run` against an existing store collide on `events.event_id` and die with
    // a raw `UNIQUE constraint failed` (`evidence/45/d1-real/stores/d1-9-crossturn/cross3`).
    // Two invocations are two turns; the submission identity already distinguishes them.
    .with_turn(&turn_id_for(&submission, &submission_id));
    // The check the store would make at admission time, moved to before anything runs: a
    // submission id may be admitted once, and a refusal that names the id and the remedy is
    // worth more than a rollback.
    let dedup = DedupKey::from_identity(&identity, &submission_id);
    if let Ok(Some(record)) = harness.inner.store.admission(&dedup) {
        if record.is_admitted() {
            return Err(format!(
                "submission_conflict: submission \"{submission_id}\" has already been admitted \
                 by this store (by {}); a submission id may be admitted once per session and \
                 branch, so this run started nothing. Either omit `submissionId` from the task \
                 file so each run gets its own, or give this attempt a new id, or point --root \
                 at a fresh store",
                record
                    .admitted_event_id
                    .unwrap_or_else(|| "an earlier turn".to_string())
            ));
        }
    }
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(FanoutDisplay {
            harness: harness.clone(),
            goal_attempt: false,
        }),
        approvals: harness.workflow_broker(),
        steering: Arc::new(SharedSteering::new()),
    };
    harness
        .run_once(identity, &submission_id, &submission, control)
        .await
}

/// The turn id a one-shot submission runs under.
///
/// It has to be unique **per invocation**: event ids are `event:<turn suffix>-<counter>`
/// and the store's primary key is that id, so two invocations that share a turn identity
/// collide on the second event. The submission identity alone was not enough — a task file
/// with no `submissionId` gets the same default on every run, which is how a second
/// `run <same root>` died with `store: sqlite: UNIQUE constraint failed:
/// events.event_id` instead of starting a turn (X16).
///
/// So: the caller can name the turn; otherwise the id is the submission identity plus a
/// suffix no other invocation in the same store can produce. Two invocations of the same
/// task are two turns — the same reading the `run` verb already had for two different
/// submission ids, since the store's acceptance is what deduplicates a *submission* and a
/// turn is the work one invocation does.
fn turn_id_for(submission: &serde_json::Value, submission_id: &str) -> String {
    if let Some(turn) = submission.get("turnId").and_then(|value| value.as_str()) {
        if !turn.trim().is_empty() {
            return turn.to_string();
        }
    }
    let suffix: String = submission_id
        .chars()
        .map(|character| {
            if character.is_ascii_alphanumeric() || character == '-' || character == '_' {
                character
            } else {
                '-'
            }
        })
        .collect();
    format!(
        "turn:oneshot-{}-{}",
        suffix.trim_matches('-'),
        invocation_suffix()
    )
}

/// A suffix two invocations cannot share.
///
/// Wall clock + pid separates two processes; the counter separates two calls inside one
/// process (which is how the regression is tested, and how a host may drive the one-shot
/// path twice without restarting). Digits and `-` only, so the result is a legal
/// `namespacedId` segment.
fn invocation_suffix() -> String {
    static COUNTER: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
    let ordinal = COUNTER.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
    format!(
        "{}-{}-{}",
        pet_kernel::time::now_epoch_millis(),
        std::process::id(),
        ordinal
    )
}

pub fn task_script(
    write_path: &str,
    content: &str,
    expected_digest: &str,
) -> pet_providers::Script {
    pet_providers::Script::new(vec![
        pet_providers::ScriptedTurn::tool_use(vec![pet_providers::ScriptedToolCall {
            name: "fs.write".to_string(),
            arguments: json!({"path": write_path, "content": content}),
            delay_ms: None,
        }]),
        pet_providers::ScriptedTurn::tool_use(vec![pet_providers::ScriptedToolCall {
            name: "fs.read".to_string(),
            arguments: json!({"path": write_path}),
            delay_ms: None,
        }]),
        pet_providers::ScriptedTurn::text(&format!(
            "wrote and re-read {write_path}; content digest {expected_digest}"
        )),
    ])
}

pub fn corruption_kind_name(kind: CorruptionKind) -> &'static str {
    kind.as_str()
}

pub fn workspace_root_for(config: &HarnessConfig) -> &Path {
    &config.workspace
}

pub fn loop_config_for(config: &HarnessConfig) -> LoopConfig {
    let mut loop_config = config.loop_config.clone();
    loop_config.budget = BudgetConfig::default();
    loop_config
}

#[cfg(test)]
mod tests {
    use super::*;
    use pet_kernel::ports::VerifyMode;

    fn workspace() -> PathBuf {
        PathBuf::from("D:/w")
    }

    /// The attachment declarations a submission may carry (D4.5-A9). Strict on purpose:
    /// a sender that believes an image was delivered when it was not is the silent loss
    /// this batch removes.
    #[test]
    fn attachment_declarations_are_read_or_refused_by_name() {
        let root = std::env::temp_dir().join(format!(
            "pet-harness-attachments-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(workspace.join(".dsh-attachments/turn-t1")).expect("stage dir");
        let image = workspace.join(".dsh-attachments/turn-t1/photo.png");
        std::fs::write(
            &image,
            [0x89u8, b'P', b'N', b'G', 0x0D, 0x0A, 0x1A, 0x0A, b'-'],
        )
        .expect("file");
        let digest = pet_kernel::canonical::sha256_digest(&std::fs::read(&image).expect("bytes"));
        let bytes = std::fs::metadata(&image).expect("metadata").len();

        // No key, null, and an empty list all mean "a text-only turn".
        assert!(parse_attachments(None, &workspace)
            .expect("absent")
            .is_empty());
        assert!(parse_attachments(Some(&Value::Null), &workspace)
            .expect("null")
            .is_empty());
        assert!(parse_attachments(Some(&json!([])), &workspace)
            .expect("empty")
            .is_empty());

        let good = parse_attachments(
            Some(&json!([{
                "kind": "image",
                "path": ".dsh-attachments/turn-t1/photo.png",
                "bytes": bytes,
                "sha256": digest,
            }])),
            &workspace,
        )
        .expect("a declaration the workspace can back");
        assert_eq!(good.len(), 1);
        assert_eq!(good[0].kind, pet_loop::AttachmentKind::Image);
        assert_eq!(good[0].bytes, bytes);
        assert_eq!(good[0].sha256.as_deref(), Some(digest.as_str()));

        let refusals = [
            // A kind the model does not receive itself.
            json!([{"kind": "docx", "path": ".dsh-attachments/turn-t1/photo.png", "bytes": bytes}]),
            // Out of the workspace, in the two spellings that climb out.
            json!([{"kind": "image", "path": "../escape.png", "bytes": bytes}]),
            json!([{"kind": "image", "path": "C:/escape.png", "bytes": bytes}]),
            // Not there at all.
            json!([{"kind": "image", "path": ".dsh-attachments/turn-t1/missing.png", "bytes": bytes}]),
            // Zero bytes, over the per-image cap, and a malformed digest.
            json!([{"kind": "image", "path": ".dsh-attachments/turn-t1/photo.png", "bytes": 0}]),
            json!([{"kind": "image", "path": ".dsh-attachments/turn-t1/photo.png",
                    "bytes": pet_loop::MAX_ATTACHMENT_BYTES + 1}]),
            json!([{"kind": "image", "path": ".dsh-attachments/turn-t1/photo.png",
                    "bytes": bytes, "sha256": "sha256:zz"}]),
            // A shape that is not a list.
            json!({"kind": "image"}),
        ];
        for refusal in refusals {
            let error = parse_attachments(Some(&refusal), &workspace)
                .expect_err(&format!("{refusal} must be refused"));
            assert!(!error.is_empty(), "{refusal}");
        }

        // The per-turn count is bounded, and the refusal says by how much.
        let many: Vec<Value> = (0..pet_loop::MAX_IMAGES_PER_TURN + 1)
            .map(|_| {
                json!({"kind": "image", "path": ".dsh-attachments/turn-t1/photo.png",
                       "bytes": bytes})
            })
            .collect();
        let error = parse_attachments(Some(&json!(many)), &workspace)
            .expect_err("over the per-turn image limit");
        assert!(
            error.contains(&pet_loop::MAX_IMAGES_PER_TURN.to_string()),
            "{error}"
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    /// The shape that existed before artifacts mode: a command the submission wrote, run
    /// in the cwd it named. Nothing about it may change.
    #[test]
    fn a_command_spec_is_read_exactly_as_before() {
        let value = json!({
            "command": ["cmd", "/c", "type", "D:/w/out.txt"],
            "cwd": "D:/w",
            "expectExitCode": 3,
            "expectFile": "D:/w/out.txt",
            "expectDigest": "sha256:00",
        });
        let spec = parse_verify_spec(&value, &workspace()).expect("spec");
        assert_eq!(spec.mode, VerifyMode::Command);
        assert_eq!(spec.command[0], "cmd");
        assert_eq!(spec.cwd, PathBuf::from("D:/w"));
        assert_eq!(spec.expect_exit_code, 3);
        assert_eq!(spec.expect_file, Some(PathBuf::from("D:/w/out.txt")));
        assert_eq!(spec.expect_digest.as_deref(), Some("sha256:00"));
        assert!(spec.artifacts.is_empty());
    }

    /// An explicit `mode: "command"` says the same thing as no mode at all.
    #[test]
    fn an_explicit_command_mode_is_the_same_spec() {
        let plain = parse_verify_spec(&json!({"command": ["cmd"], "cwd": "D:/w"}), &workspace())
            .expect("spec");
        let explicit = parse_verify_spec(
            &json!({"mode": "command", "command": ["cmd"], "cwd": "D:/w"}),
            &workspace(),
        )
        .expect("spec");
        assert_eq!(plain, explicit);
    }

    /// A command check with no command is still refused, unchanged.
    #[test]
    fn a_command_spec_without_a_command_is_still_refused() {
        let error =
            parse_verify_spec(&json!({"cwd": "D:/w"}), &workspace()).expect_err("no command");
        assert!(error.contains("verification.command"), "{error}");
    }

    #[test]
    fn artifacts_mode_takes_its_workspace_and_no_command() {
        let spec = parse_verify_spec(&json!({"mode": "artifacts"}), &workspace()).expect("spec");
        assert_eq!(spec.mode, VerifyMode::Artifacts);
        assert!(spec.command.is_empty());
        assert_eq!(spec.cwd, workspace(), "the harness's own workspace");
        // Nothing the submission could use as a criterion survives, and the expectations
        // are empty until the turn fills them from its own writes.
        assert!(spec.expect_file.is_none());
        assert!(spec.expect_digest.is_none());
        assert!(spec.artifacts.is_empty());
    }

    /// The one thing a model must never be able to do here: name the test it is judged by.
    #[test]
    fn artifacts_mode_refuses_every_field_that_would_be_a_criterion() {
        for extra in [
            json!({"command": ["cmd", "/c", "exit", "0"]}),
            json!({"command": []}),
            json!({"expectExitCode": 0}),
            json!({"expectFile": "D:/w/out.txt"}),
            json!({"expectDigest": "sha256:00"}),
            json!({"cwd": "D:/w"}),
        ] {
            let mut value = json!({"mode": "artifacts"});
            let fields: Vec<String> = extra.as_object().expect("object").keys().cloned().collect();
            for (key, inner) in extra.as_object().expect("object") {
                value[key] = inner.clone();
            }
            let error = parse_verify_spec(&value, &workspace())
                .expect_err("a criterion must not survive artifacts mode");
            for field in fields {
                assert!(
                    error.contains(&format!("verification.{field}")),
                    "the refusal must name the field: {error}"
                );
            }
        }
    }

    #[test]
    fn an_unknown_mode_is_refused_by_name() {
        let error = parse_verify_spec(&json!({"mode": "artefacts"}), &workspace())
            .expect_err("unknown mode");
        assert!(error.contains("artefacts"), "{error}");
        assert!(error.contains("command"), "{error}");
    }

    /// A7: the host's switches are a launch argument, not something a constructor discovers.
    ///
    /// `HarnessConfig::new` is called from every test that needs a config and from the one
    /// process the product launched. A constructor that read
    /// `pet_permission::DISABLED_CAPABILITIES_ENV` would give each of those call sites its own
    /// answer to a question only the launch may answer — and the declaration travels as text,
    /// so an unreadable one has to be able to reach the policy from here too.
    #[test]
    fn the_host_switch_declaration_arrives_as_an_argument() {
        let root = workspace();
        let open = HarnessConfig::new(root.join("store"), root.join("ws"));
        assert!(open.policy.disabled_capabilities.none_disabled());
        assert!(open.policy.capability_declaration_error.is_none());

        let closed = HarnessConfig::new_with_declaration(
            root.join("store"),
            root.join("ws"),
            Some(r#"{"tools": true, "write": true, "exec": false}"#),
        );
        assert!(closed.policy.disabled_capabilities.tools);
        assert!(closed.policy.disabled_capabilities.write);
        assert!(!closed.policy.disabled_capabilities.exec);

        // A declaration this build cannot read is not a reason to fall back to "nothing was
        // switched off": the error is recorded and every call fails closed.
        let unreadable = HarnessConfig::new_with_declaration(
            root.join("store"),
            root.join("ws"),
            Some(r#"{"tools": fal"#),
        );
        assert!(unreadable.policy.capability_declaration_error.is_some());
        assert!(unreadable.policy.disabled_capabilities.none_disabled());
    }

    struct PoolChargeRunner {
        started: std::sync::Arc<tokio::sync::Semaphore>,
        release: std::sync::Arc<tokio::sync::Semaphore>,
    }

    struct PoolChargePlan {
        started: std::sync::Arc<tokio::sync::Semaphore>,
        release: std::sync::Arc<tokio::sync::Semaphore>,
    }

    impl crate::tasks::ChildRunner for PoolChargeRunner {
        fn run(
            &self,
            _ctx: crate::tasks::ChildRunContext,
            _cancel: CancelToken,
        ) -> BoxFut<'_, crate::tasks::ChildRunOutcome> {
            Box::pin(
                async move { crate::tasks::ChildRunOutcome::failed("unpinned runner is not used") },
            )
        }

        fn pin(
            &self,
            _facts: &crate::tasks::ChildSpawnFacts,
        ) -> Result<Option<Box<dyn crate::tasks::ChildPlan>>, crate::tasks::TaskError> {
            Ok(Some(Box::new(PoolChargePlan {
                started: std::sync::Arc::clone(&self.started),
                release: std::sync::Arc::clone(&self.release),
            })))
        }
    }

    impl crate::tasks::ChildPlan for PoolChargePlan {
        fn identity(&self) -> Option<crate::tasks::ChildIdentity> {
            Some(crate::tasks::ChildIdentity {
                provider: "test-pool".to_string(),
                model_id: "test-pool-model".to_string(),
                connection_id: None,
                protocol: None,
            })
        }

        fn into_run(
            self: Box<Self>,
            ctx: crate::tasks::ChildRunContext,
            _cancel: CancelToken,
        ) -> BoxFut<'static, crate::tasks::ChildRunOutcome> {
            Box::pin(async move {
                ctx.pool
                    .lock()
                    .expect("budget pool")
                    .charge(&ctx.task_id)
                    .expect("the child charges one request from its reservation");
                self.started.add_permits(1);
                let _ = self.release.acquire().await;
                crate::tasks::ChildRunOutcome {
                    kind: crate::tasks::ResultKind::Committed,
                    summary: "child finished".to_string(),
                    changed_paths: Vec::new(),
                    artifact_refs: Vec::new(),
                    verification_state: crate::tasks::VerificationState::Unverified,
                }
            })
        }
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 4)]
    async fn parent_charge_refusal_freezes_facts_before_a_child_refund() {
        let root = std::env::temp_dir().join(format!(
            "pet-harness-f7-budget-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        let started = std::sync::Arc::new(tokio::sync::Semaphore::new(0));
        let release = std::sync::Arc::new(tokio::sync::Semaphore::new(0));
        let service = crate::tasks::TaskService::new(
            crate::tasks::TaskConfig::new(1),
            std::sync::Arc::new(PoolChargeRunner {
                started: std::sync::Arc::clone(&started),
                release: std::sync::Arc::clone(&release),
            }),
            root.join("tasks"),
        );
        let pool = service
            .begin_turn_with_wall_clock("turn:budget", &workspace, Some(5), None)
            .expect("turn budget");
        {
            let mut guard = pool.lock().expect("budget pool");
            guard.charge_parent().expect("parent request 1");
            guard.charge_parent().expect("parent request 2");
        }
        let (changes_tx, mut changes_rx) = tokio::sync::mpsc::unbounded_channel();
        service.observe_changes(std::sync::Arc::new(move || {
            let _ = changes_tx.send(());
        }));
        let parent =
            crate::tasks::ParentScope::turn("turn:budget", "session:parent", &workspace, 5);
        let receipt = service
            .spawn(
                &parent,
                crate::tasks::SpawnRequest {
                    task: "one charged request".to_string(),
                    workspace_mode: crate::tasks::WorkspaceMode::ReadOnly,
                    allowed_paths: Vec::new(),
                    budget: crate::tasks::TaskBudget::requests(3),
                    deadline_ms: None,
                    role_id: None,
                    detach: false,
                    origin: Default::default(),
                },
            )
            .await
            .expect("child spawns");
        let _ = started.acquire().await.expect("child started");
        assert_eq!(
            pool.lock().expect("budget pool").available(),
            Some(0),
            "parent 2 + child spent 1 + child reserved 2 fills the work ceiling of 5"
        );

        let budget_seam =
            pet_kernel::failpoint::arm("tasks.budget.after_charge_failure_before_facts");
        let settle_seam = pet_kernel::failpoint::arm("tasks.settlement.before_decide");
        let charge_service = std::sync::Arc::clone(&service);
        let charge_pool = std::sync::Arc::clone(&pool);
        let attempt = tokio::task::spawn_blocking(move || {
            charge_service.charge_parent_pool(&charge_pool, false)
        });
        assert!(
            budget_seam.wait_hit(std::time::Duration::from_secs(5)),
            "the refusal paused between charge failure and facts"
        );
        // The child ends and reaches settlement while the refusal still holds parents -> pool.
        release.add_permits(1);
        assert!(
            settle_seam.wait_hit(std::time::Duration::from_secs(5)),
            "the child reached settlement and tried to refund"
        );
        settle_seam.release();
        budget_seam.release();
        let (error, facts) = attempt
            .await
            .expect("charge task joins")
            .expect_err("the pool is empty at the refusal")
            .into_parts();
        assert!(error.exhausted(), "{error:?}");
        assert!(!error.accounting_overflow, "{error:?}");
        assert_eq!(error.requested, 1);
        let facts = facts.expect("refusal carries frozen parent facts");
        assert_eq!(
            facts.available, 0,
            "facts are frozen at refusal time, not after the child refunded: {facts:?}"
        );
        assert_eq!(facts.child_reserved, 2, "{facts:?}");
        assert_eq!(facts.child_spent, 1, "{facts:?}");
        assert_eq!(facts.parent_spent, 2, "{facts:?}");
        let refusal = parent_budget_refusal_error(&error, Some(facts));
        assert_eq!(refusal.class, ProviderErrorClass::ParentBudgetExhausted);
        let carried = refusal.parent_budget.expect("refusal carries parent facts");
        assert_eq!(carried.available, 0, "{carried:?}");

        loop {
            if service
                .child(&receipt.task_id)
                .is_some_and(|child| child.phase.is_terminal())
            {
                break;
            }
            tokio::time::timeout(std::time::Duration::from_secs(5), changes_rx.recv())
                .await
                .expect("child settlement wakes observers")
                .expect("observer channel stays open");
        }
        let ledger = pool.lock().expect("budget pool").ledger();
        assert_eq!(ledger.child_spent(&receipt.task_id), 1, "{ledger:?}");
        assert_eq!(ledger.child_reserved(&receipt.task_id), 0, "{ledger:?}");
        assert_eq!(ledger.parent_spent, Some(2), "{ledger:?}");
        assert_eq!(ledger.spent, 3, "{ledger:?}");
        assert_eq!(
            pool.lock().expect("budget pool").available(),
            Some(2),
            "the real ledger shows the child's unused reservation back"
        );
        let _ = std::fs::remove_dir_all(&root);
    }
}
