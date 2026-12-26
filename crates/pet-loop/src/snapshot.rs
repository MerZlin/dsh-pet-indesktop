//! The one snapshot of "what this turn may do", and the only source the wire and the
//! prompt read it from.
//!
//! Three layers used to answer the same question separately: the tool declarations
//! attached to a model request, the capability section of the system prompt, and the
//! panel's `runtime.describe`. Each called the same policy predicate, which is why they
//! usually agreed — but "the same function called on a separately built object" is not
//! the same thing as "one answer". `evidence/45/H0-D1-CONFIG-SERVICE` §3.4 records the
//! consequence: a configuration saved between the two constructions made the panel and
//! the turn describe different worlds for a moment, and nothing in either could tell.
//!
//! So the answer is materialised once, here, as [`EffectiveRuntimeSnapshot`]:
//!
//! * the request's `tools` array is [`EffectiveRuntimeSnapshot::offered_tools`], resolved
//!   back through the registry — a tool that is not in that list cannot reach the wire;
//! * the prompt's capability section is rendered from the same struct, so what the model
//!   is told and what it is given cannot disagree;
//! * [`EffectiveRuntimeSnapshot::digest`] is written into the audit trail of every model
//!   request, so "which configuration was in force when this request went out" is a
//!   recorded fact instead of a re-derivation from today's settings.
//!
//! The type lives in `pet-loop` because the turn is what consumes it; `pet-harness`
//! re-exports it and builds it from the stored configuration documents, so the panel and
//! the turn are two readers of one object rather than two builders of one description.

use serde::{Deserialize, Serialize};
use serde_json::Value;

use pet_kernel::canonical::payload_digest;
use pet_kernel::ports::{PermissionMode, ToolDescriptor, ToolRegistry};
use pet_permission::{ExecTier, HostSwitch, PolicyConfig};

pub(crate) const SCHEDULE_TOOLS: [&str; 3] =
    ["schedule.create", "schedule.list", "schedule.cancel"];

pub(crate) fn schedule_host_write(name: &str) -> bool {
    SCHEDULE_TOOLS.contains(&name) && name != "schedule.list"
}

pub(crate) fn withhold_tool(policy: &PolicyConfig, descriptor: &ToolDescriptor) -> Option<String> {
    if schedule_host_write(&descriptor.name) {
        // A host operation changes external state, but is not a workspace file mutation.
        let mut gate = descriptor.clone();
        gate.effect_class = pet_kernel::event::EffectClass::Write;
        return policy.withhold_reason(&gate);
    }
    policy.withhold_reason(descriptor)
}

/// The snapshot's own schema version. Bumped when a field changes meaning, not when one
/// is added: an older reader of these documents ignores what it does not know.
pub const SNAPSHOT_SCHEMA_VERSION: &str = "runtime-snapshot/v1";

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CapabilityFact {
    pub name: String,
    /// `supported` / `unsupported` / `unknown`, as declared.
    pub state: String,
    /// Where the statement came from: `user`, `probe`, `metadata`, `absent`.
    pub source: String,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct WithheldTool {
    pub name: String,
    /// The layer-A rule that withholds it (`HG-U-EXEC` …), not a paraphrase: the panel
    /// shows the technical code and never invents a friendlier cause. A tool the operator
    /// denied **by name** carries the per-tool code the dispatch will emit
    /// (`HG-U-<8 hex>`), so the refusal the model meets and the reason it was told are the
    /// same string.
    pub reason: String,
}

/// The turn's own facts, which the loop holds by value and a stored document cannot state.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct TurnFacts {
    /// The mode the turn applies. A mode that cannot be answered is a fact about the
    /// caller, not about the policy file.
    pub permission_mode: PermissionMode,
    pub interactive: bool,
    pub ui_available: bool,
}

impl TurnFacts {
    pub fn of(config: &crate::LoopConfig) -> TurnFacts {
        TurnFacts {
            permission_mode: config.mode,
            interactive: config.interactive,
            ui_available: config.ui_available,
        }
    }
}

impl Default for TurnFacts {
    /// The same defaults [`crate::LoopConfig::default`] uses: a turn nobody described is
    /// unattended, and an unattended turn refuses what it cannot have answered.
    fn default() -> TurnFacts {
        TurnFacts {
            permission_mode: PermissionMode::NonInteractive,
            interactive: false,
            ui_available: false,
        }
    }
}

/// What this turn will actually do, from the objects that decide it.
///
/// The digest is the canonical serialisation of every field below with `digest` emptied.
/// It goes into the audit record of each model request, so a later question — "was the
/// model told about a tool the dispatch refused?" — is answered by comparing digests, not
/// by re-deriving the answer from today's configuration.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct EffectiveRuntimeSnapshot {
    pub schema_version: String,
    pub session_id: Option<String>,
    /// Revision of the stored execution document.
    pub config_revision: u64,
    pub connections_revision: u64,
    /// The policy generation this turn enforces for its declarations.
    pub policy_revision: u64,
    /// Identifies the tool table this snapshot was built from.
    pub registry_revision: String,
    pub provider_id: Option<String>,
    pub model_id: Option<String>,
    pub protocol: Option<String>,
    /// The mode this process's own provider authenticates under (`--auth-mode`), rendered in
    /// the one spelling the document and the command line also use. `None` when the launch
    /// assembled no provider at all (a scripted turn), which claims nothing about credentials.
    pub auth_mode: Option<String>,
    pub workspace_id: String,
    pub limits: Value,
    pub capability_facts: Vec<CapabilityFact>,
    /// Every registered tool this turn offers, sorted. The request's `tools` array is
    /// exactly this list resolved back through the registry — no other list exists.
    pub offered_tools: Vec<String>,
    /// Every registered tool this turn withholds, with the rule that withholds it. None of
    /// these names can appear in the request.
    pub withheld_tools: Vec<WithheldTool>,
    /// The approval mode the operator *saved* (`ask`, …). The mode this turn really
    /// applies is [`EffectiveRuntimeSnapshot::permission_mode`].
    pub approval_mode: String,
    /// The execution tier in the spelling the policy uses (`read-only` …), or `unstated`.
    pub interpreter_grant: String,
    pub budgets: Value,
    pub host_services: Value,
    /// False when the running model is not the one the configuration names — the one fact
    /// that lets the panel say "this takes effect next turn" truthfully.
    pub model_agrees_with_configuration: bool,
    /// False when the saved connection's `authMode` is not the one this process's provider
    /// was built with.
    ///
    /// The sibling of the fact above, and the reason it exists: a provider resolves its
    /// credential mode once at launch, so a save that flips `authMode` cannot change the
    /// header this process sends. Without this field a panel could only repeat the save's
    /// activation word, and "已生效" beside a credential that still travels is a lie about
    /// something nobody can see on screen.
    pub auth_mode_agrees_with_configuration: bool,

    // -- the facts the capability section of the prompt is rendered from -----------
    //
    // They are here rather than re-read from the policy at render time: a section built
    // from a second read of a second object is the defect this struct exists to remove.
    /// The path tool arguments resolve against (the prompt states the path, not the id).
    pub workspace_root: String,
    /// True when a child task's hard workspace fence overrides the execution tier's reach.
    ///
    /// A child may keep the parent's `host-auto` tier for command approval semantics while
    /// `reach_outside_workspace()` is forced false by its child scope. The prompt must state
    /// that hard fence rather than promise the tier's outside-workspace reach.
    #[serde(default, skip_serializing_if = "is_false")]
    pub workspace_hard_fence: bool,
    /// The tools the operator denied **by name**. Promoted to layer A as `HG-U-<…>`.
    pub denied_tools: Vec<String>,
    /// Configured pre-approvals omit withheld tools and explicit asks; hard guards still apply.
    pub pre_approved_tools: Vec<String>,
    #[serde(skip)]
    pub(crate) initial_ask_tools: Vec<String>,
    #[serde(skip)]
    pub(crate) initial_allow_tools: Vec<String>,
    /// The mode this turn applies, as the approval sentence spells it.
    pub permission_mode: PermissionMode,
    pub interactive: bool,
    pub ui_available: bool,
    /// Set when the operator's own switch declaration exists but could not be read.
    pub capability_declaration_error: Option<String>,
    pub digest: String,
}

/// Everything the snapshot is built from.
///
/// One builder, two callers: the turn (`pet-loop`) and `runtime.describe`
/// (`pet-harness`). The facts only the harness can look up — the stored configuration
/// revisions, the protocol, the capability statements probed for this model — arrive as
/// plain data; nothing here reads a store.
pub struct RuntimeInputs<'a> {
    pub session_id: Option<String>,
    pub policy: &'a PolicyConfig,
    /// The turn's own mode and whether anybody can answer an approval.
    pub turn: TurnFacts,
    pub tools: &'a ToolRegistry,
    /// Defaults to [`registry_revision`] of `tools` when `None`, so a turn that was told
    /// nothing still states the table it was built from instead of inventing a name.
    pub registry_revision: Option<String>,
    pub provider_id: Option<String>,
    pub model_id: Option<String>,
    pub protocol: Option<String>,
    /// The provider's credential mode, in the one spelling the document uses, when the
    /// launch built one. A plain string rather than the provider crate's enum: this struct is
    /// the loop's, and the loop has no provider dependency.
    pub auth_mode: Option<String>,
    pub config_revision: u64,
    pub connections_revision: u64,
    pub approval_mode: String,
    pub workspace_id: String,
    pub limits: Value,
    pub budgets: Value,
    pub host_services: Value,
    pub capability_facts: Vec<CapabilityFact>,
    pub model_agrees_with_configuration: bool,
    /// Whether the saved connection still states the mode `auth_mode` carries.
    pub auth_mode_agrees_with_configuration: bool,
}

impl<'a> RuntimeInputs<'a> {
    /// The inputs a turn can state on its own: everything the loop holds by value.
    pub fn for_turn(
        session_id: Option<String>,
        policy: &'a PolicyConfig,
        config: &'a crate::LoopConfig,
        tools: &'a ToolRegistry,
    ) -> RuntimeInputs<'a> {
        RuntimeInputs {
            session_id,
            policy,
            turn: TurnFacts::of(config),
            tools,
            registry_revision: None,
            provider_id: Some(config.provider_id.clone()),
            model_id: Some(config.model_id.clone()),
            protocol: None,
            // A turn built without a runtime source was told nothing about the launch's
            // credential mode, so it states none rather than inventing `bearer`.
            auth_mode: None,
            config_revision: 0,
            connections_revision: 0,
            approval_mode: String::new(),
            workspace_id: String::new(),
            limits: Value::Object(Default::default()),
            budgets: Value::Object(Default::default()),
            host_services: Value::Object(Default::default()),
            capability_facts: Vec::new(),
            model_agrees_with_configuration: true,
            auth_mode_agrees_with_configuration: true,
        }
    }
}

/// A stable name for one tool table: the digest of the names it offers.
///
/// Both the turn and `runtime.describe` state it, so the two cannot claim to have been
/// built from different tables when they were built from the same one.
pub fn registry_revision(tools: &ToolRegistry) -> String {
    let names = tools.names();
    match payload_digest(&serde_json::json!(names)) {
        Ok(digest) => format!("registry:{}", digest.trim_start_matches("sha256:")),
        Err(_) => "registry:unknown".to_string(),
    }
}

impl EffectiveRuntimeSnapshot {
    /// Builds the one answer. `digest` is computed last, over everything else.
    pub fn assemble(inputs: RuntimeInputs<'_>) -> Result<EffectiveRuntimeSnapshot, String> {
        let policy = inputs.policy;
        let denied_tools: Vec<String> = policy.denied_tools.clone();
        let mut offered_tools: Vec<String> = Vec::new();
        let mut withheld_tools: Vec<WithheldTool> = Vec::new();
        for declaration in inputs.tools.declarations() {
            // One question, asked once: the same call the dispatch makes to refuse a call.
            let reason = inputs
                .tools
                .get(&declaration.name)
                .and_then(|tool| withhold_tool(policy, &tool.descriptor()));
            match reason {
                // A tool the operator withheld is in the list with the exact rule the call
                // will be refused with — a switch code, or `HG-U-<…>` for a name they denied.
                // It used to be offered here and refused there, which is the promise-broken-
                // by-another-layer defect (X14) this list removes.
                Some(reason) => withheld_tools.push(WithheldTool {
                    name: declaration.name,
                    reason,
                }),
                None => offered_tools.push(declaration.name),
            }
        }
        offered_tools.sort();
        withheld_tools.sort_by(|left, right| left.name.cmp(&right.name));

        let pre_approved_tools: Vec<String> = policy
            .allowed_tools
            .iter()
            .filter(|name| !withheld_tools.iter().any(|refused| &refused.name == *name))
            .filter(|name| !policy.permission_ask_tools.contains(name))
            .cloned()
            .collect();

        let registry_revision = inputs
            .registry_revision
            .unwrap_or_else(|| registry_revision(inputs.tools));

        let mut snapshot = EffectiveRuntimeSnapshot {
            schema_version: SNAPSHOT_SCHEMA_VERSION.to_string(),
            session_id: inputs.session_id,
            config_revision: inputs.config_revision,
            connections_revision: inputs.connections_revision,
            policy_revision: policy.permission_revision,
            registry_revision,
            provider_id: inputs.provider_id,
            model_id: inputs.model_id,
            protocol: inputs.protocol,
            auth_mode: inputs.auth_mode,
            workspace_id: inputs.workspace_id,
            limits: inputs.limits,
            capability_facts: inputs.capability_facts,
            offered_tools,
            withheld_tools,
            approval_mode: inputs.approval_mode,
            interpreter_grant: match policy.exec_tier_now() {
                Some(tier) => tier.as_str().to_string(),
                None => "unstated".to_string(),
            },
            budgets: inputs.budgets,
            host_services: inputs.host_services,
            model_agrees_with_configuration: inputs.model_agrees_with_configuration,
            auth_mode_agrees_with_configuration: inputs.auth_mode_agrees_with_configuration,
            workspace_root: policy.workspace_root.clone(),
            workspace_hard_fence: policy.child_scope_roots.is_some(),
            denied_tools,
            pre_approved_tools,
            initial_ask_tools: policy.permission_ask_tools.clone(),
            initial_allow_tools: policy.allowed_tools.clone(),
            permission_mode: inputs.turn.permission_mode,
            interactive: inputs.turn.interactive,
            ui_available: inputs.turn.ui_available,
            capability_declaration_error: policy.capability_declaration_error.clone(),
            digest: String::new(),
        };
        snapshot.digest = snapshot_digest(&snapshot)?;
        Ok(snapshot)
    }

    /// Keeps the authorization ceiling from admission while permitting live revocation.
    /// An allow must exist in both revisions; an explicit ask survives from either.
    pub(crate) fn limit_rule_relaxations(&self, current: &mut PolicyConfig) {
        current.allowed_tools.retain(|name| {
            self.initial_allow_tools.contains(name)
                || (SCHEDULE_TOOLS.contains(&name.as_str()) && self.offers(name))
        });
        for name in &self.initial_ask_tools {
            if !current.permission_ask_tools.contains(name) {
                current.permission_ask_tools.push(name.clone());
            }
        }
    }

    /// True when the turn may attach this tool name to a request.
    pub fn offers(&self, name: &str) -> bool {
        self.offered_tools.iter().any(|offered| offered == name)
    }

    /// The rule that withholds one tool, if this snapshot withholds it.
    pub fn withheld_reason(&self, name: &str) -> Option<&str> {
        self.withheld_tools
            .iter()
            .find(|withheld| withheld.name == name)
            .map(|withheld| withheld.reason.as_str())
    }

    /// The execution tier this snapshot states, if it states one.
    pub fn exec_tier(&self) -> Option<ExecTier> {
        ExecTier::parse(&self.interpreter_grant)
    }

    /// How permissive this snapshot's tier is, with an unstated tier between `read-only`
    /// and `workspace` — the same ordering [`PolicyConfig::exec_tier_rank`] uses, so a
    /// reader can compare the turn's grant with the live one.
    pub fn exec_tier_rank(&self) -> u8 {
        self.exec_tier().map(ExecTier::rank).unwrap_or(1)
    }

    /// The operator switches this snapshot's withheld list names, deduped and in code
    /// order. An explicit per-tool denial is not a switch, so it is not in here.
    pub fn withheld_switches(&self) -> Vec<HostSwitch> {
        let mut switches: Vec<HostSwitch> = self
            .withheld_tools
            .iter()
            .filter_map(|withheld| HostSwitch::from_code(&withheld.reason))
            .collect();
        switches.sort_by_key(|switch| switch.code());
        switches.dedup();
        switches
    }

    /// The audit row this snapshot writes, so a request can be traced back to the
    /// configuration, policy and registry generation that were in force.
    ///
    /// `stage` says which reader wrote it (`describe` for the panel's question, `request`
    /// for each model request, `dispatch` for a decision taken against it), and `turnId` /
    /// `requestId` are present exactly when the row belongs to one.
    pub fn audit_detail(
        &self,
        stage: &str,
        turn_id: Option<&str>,
        request_id: Option<&str>,
    ) -> Value {
        let mut detail = serde_json::json!({
            "engine": SNAPSHOT_SCHEMA_VERSION,
            "stage": stage,
            "digest": self.digest,
            "sessionId": self.session_id,
            "configRevision": self.config_revision,
            "connectionsRevision": self.connections_revision,
            "policyRevision": self.policy_revision,
            "registryRevision": self.registry_revision,
            "modelId": self.model_id,
            "offeredTools": self.offered_tools,
            "withheldTools": self.withheld_tools,
        });
        if let Some(turn_id) = turn_id {
            detail["turnId"] = Value::String(turn_id.to_string());
        }
        if let Some(request_id) = request_id {
            detail["requestId"] = Value::String(request_id.to_string());
        }
        detail
    }
}

fn is_false(value: &bool) -> bool {
    !*value
}

/// The canonical digest of a snapshot: every field with `digest` emptied.
pub fn snapshot_digest(snapshot: &EffectiveRuntimeSnapshot) -> Result<String, String> {
    let mut bare = snapshot.clone();
    bare.digest = String::new();
    let value = serde_json::to_value(&bare).map_err(|cause| format!("unserializable: {cause}"))?;
    payload_digest(&value).map_err(|cause| format!("undigestable: {cause}"))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn bare() -> EffectiveRuntimeSnapshot {
        EffectiveRuntimeSnapshot {
            schema_version: SNAPSHOT_SCHEMA_VERSION.to_string(),
            session_id: Some("session:one".to_string()),
            config_revision: 3,
            connections_revision: 2,
            policy_revision: 7,
            registry_revision: "registry:test".to_string(),
            provider_id: Some("conn:one".to_string()),
            model_id: Some("exact-model-a".to_string()),
            protocol: Some("openai_chat".to_string()),
            auth_mode: Some("bearer".to_string()),
            workspace_id: "ws:one".to_string(),
            limits: serde_json::json!({}),
            capability_facts: Vec::new(),
            offered_tools: vec!["fs.read".to_string(), "fs.list".to_string()],
            withheld_tools: vec![
                WithheldTool {
                    name: "exec.run".to_string(),
                    reason: "HG-U-EXEC".to_string(),
                },
                WithheldTool {
                    name: "fs.write".to_string(),
                    reason: pet_permission::user_deny_rule_id("fs.write"),
                },
            ],
            approval_mode: "ask".to_string(),
            interpreter_grant: "workspace".to_string(),
            budgets: serde_json::json!({}),
            host_services: serde_json::json!({}),
            model_agrees_with_configuration: true,
            auth_mode_agrees_with_configuration: true,
            workspace_root: "C:/work".to_string(),
            workspace_hard_fence: false,
            denied_tools: vec!["fs.write".to_string()],
            pre_approved_tools: vec!["fs.read".to_string(), "fs.list".to_string()],
            initial_ask_tools: Vec::new(),
            initial_allow_tools: Vec::new(),
            permission_mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            capability_declaration_error: None,
            digest: String::new(),
        }
    }

    /// The digest is a property of the facts: the same facts twice, one value.
    #[test]
    fn the_digest_is_a_property_of_the_facts_and_not_of_the_call() {
        let first = snapshot_digest(&bare()).expect("digest");
        let second = snapshot_digest(&bare()).expect("digest");
        assert_eq!(first, second);
        assert!(first.starts_with("sha256:"), "{first}");

        let mut changed = bare();
        changed.withheld_tools.push(WithheldTool {
            name: "doc.read".to_string(),
            reason: "HG-U-TOOLS".to_string(),
        });
        assert_ne!(
            first,
            snapshot_digest(&changed).expect("digest"),
            "a withheld tool is a fact: adding one must move the digest"
        );

        // The digest field itself is never part of its own input.
        let mut already_digested = bare();
        already_digested.digest = first.clone();
        assert_eq!(
            first,
            snapshot_digest(&already_digested).expect("digest"),
            "a snapshot that already carries a digest digests to the same value"
        );
    }

    /// The audit row is what makes a digest answerable later: it must name the four
    /// revisions and both tool lists, not only the digest.
    #[test]
    fn the_audit_row_names_the_revisions_and_not_only_the_digest() {
        let mut snapshot = bare();
        snapshot.digest = snapshot_digest(&snapshot).expect("digest");
        let detail = snapshot.audit_detail("request", Some("turn:one"), Some("request:1"));
        assert_eq!(detail["stage"], serde_json::json!("request"));
        assert_eq!(detail["digest"], serde_json::json!(snapshot.digest));
        assert_eq!(detail["configRevision"], serde_json::json!(3));
        assert_eq!(detail["connectionsRevision"], serde_json::json!(2));
        assert_eq!(detail["policyRevision"], serde_json::json!(7));
        assert_eq!(
            detail["registryRevision"],
            serde_json::json!("registry:test")
        );
        assert_eq!(detail["turnId"], serde_json::json!("turn:one"));
        assert_eq!(detail["requestId"], serde_json::json!("request:1"));
        assert_eq!(
            detail["withheldTools"][0]["reason"],
            serde_json::json!("HG-U-EXEC")
        );
        // A row that belongs to no request says so by leaving the key out.
        let panel = snapshot.audit_detail("describe", None, None);
        assert!(panel.get("requestId").is_none());
        assert!(panel.get("turnId").is_none());
    }

    /// A withheld list is read back as the switches it names, and a per-tool denial is not
    /// a switch: the prompt's sentence is about switches, so the difference has to hold.
    #[test]
    fn only_switch_codes_come_back_as_switches() {
        let snapshot = bare();
        let switches: Vec<&str> = snapshot
            .withheld_switches()
            .iter()
            .map(|switch| switch.code())
            .collect();
        assert_eq!(switches, vec!["HG-U-EXEC"]);
        assert!(snapshot.offers("fs.read"));
        assert!(!snapshot.offers("exec.run"));
        assert_eq!(
            snapshot
                .withheld_reason("fs.write")
                .map(|reason| reason.starts_with("HG-U-")),
            Some(true)
        );
        assert_eq!(snapshot.exec_tier(), Some(ExecTier::Workspace));
    }

    /// An unstated tier is not `workspace`: nothing stated means each command asks.
    #[test]
    fn an_unstated_tier_does_not_parse_as_a_grant() {
        let mut snapshot = bare();
        snapshot.interpreter_grant = "unstated".to_string();
        assert_eq!(snapshot.exec_tier(), None);
        snapshot.interpreter_grant = "Workspace".to_string();
        assert_eq!(
            snapshot.exec_tier(),
            None,
            "a spelling nobody stated must not be repaired into a grant"
        );
    }
}
