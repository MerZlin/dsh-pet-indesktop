//! Layered, fail-closed permission evaluation (permission.md P1–P52).
//!
//! Order is fixed: layer A (hard guards) is computed first and never sees layer B;
//! layer B contributors are merged deny-dominant (never first-match-wins); the two
//! layers intersect (deny > ask > allow); and any remaining `ask` is resolved
//! fail-closed when nobody can answer. A policy `deny` is promoted to layer A as
//! `HG-U-*` (P11), which is why no `config_deny` reason code is ever needed.

pub mod pathnorm;

/// W8-NET: the network-target rules, red first.
#[cfg(test)]
mod net_rules;

use serde::{Deserialize, Serialize};

use pet_kernel::event::ToolTarget;
use pet_kernel::event::{
    ApprovalBlock, ApprovalResponseKind, Decision, DecisionReason, EffectClass, HardGuard,
    RespondedBy, RiskLevel, RuleSource, TargetBinding, TargetKind,
};
use pet_kernel::ports::{
    ApprovalRequirement, MismatchClass, PermissionMode, PermissionOutcome, PermissionRequest,
    PreparedCall, RecheckOutcome, TargetObservation, ToolDescriptor,
};

pub use pathnorm::{is_within, normalize_path, NormalizedPath, PathNormError};

/// What a declared endpoint is for. A grant names one purpose, and only that tool may use
/// it: a self-hosted search server the user saved is not thereby a license to read
/// arbitrary pages off the same machine with `web.fetch`.
pub const ENDPOINT_PURPOSE_WEB_SEARCH: &str = "web.search";

/// What a declared endpoint is for when it is a page reader rather than a search server.
pub const ENDPOINT_PURPOSE_WEB_FETCH: &str = "web.fetch";

/// One network endpoint the user declared, and the scope of that declaration.
///
/// This is the relaxation Astra's capability plan owes (F §1): a self-hosted search server
/// on the loopback interface is a service the user *configured*, and asking a human to
/// approve every call to it means a turn nobody is watching cannot search at all. The
/// declaration is therefore an endpoint grant — but only for exactly what was declared:
///
/// * `scheme`, `host`, `port` and `base_path` bind the address (`:8888` and `:9999` on the
///   same host are different services);
/// * `purpose` binds the tool (searching is not reading pages);
/// * `revision` ties it to the policy revision it was made at, so a later revision retires
///   it (P19), the same rule that retires a stale approval.
///
/// What it does **not** do: this is not a general "private network is fine" switch. An
/// address outside the declared endpoint still asks, and the ask still fails closed when
/// nobody can answer.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct EndpointGrant {
    pub scheme: String,
    pub host: String,
    pub port: u16,
    /// The path prefix the grant covers, without a trailing slash (`""` = the whole host).
    pub base_path: String,
    pub purpose: String,
    pub revision: u64,
}

impl EndpointGrant {
    /// Reads a declared endpoint into a grant. The address is parsed, not pattern-matched:
    /// a grant made from a string nobody could parse would authorize nothing —
    /// `covers` would still not match — so the error is reported instead of stored.
    pub fn parse(endpoint: &str, purpose: &str, revision: u64) -> Result<EndpointGrant, String> {
        let url = pet_kernel::net::NetUrl::parse(endpoint)
            .map_err(|error| format!("endpoint {endpoint:?} is unusable: {error}"))?;
        Ok(EndpointGrant {
            scheme: url.scheme,
            host: url.host,
            port: url.port,
            base_path: url.path.trim_end_matches('/').to_string(),
            purpose: purpose.to_string(),
            revision,
        })
    }

    /// Whether this grant authorizes `target` for `tool_name` at `revision`.
    pub fn covers(&self, target: &str, tool_name: &str, revision: u64) -> bool {
        if self.revision != revision || self.purpose != tool_name {
            return false;
        }
        let Ok(url) = pet_kernel::net::NetUrl::parse(target) else {
            return false;
        };
        if url.scheme != self.scheme || url.host != self.host || url.port != self.port {
            return false;
        }
        if self.base_path.is_empty() {
            return true;
        }
        // A prefix on a **segment** boundary: `/search` covers `/search` and
        // `/search?q=x`, and it must not cover `/search-admin`.
        let path = url.path.trim_end_matches('/');
        path == self.base_path || path.starts_with(&format!("{}/", self.base_path))
    }

    /// The sentence a client shows next to the endpoint, and the reason a decision that
    /// lifted the private-network ask can cite in the record.
    pub fn because(&self) -> String {
        format!(
            "the user declared this endpoint ({}://{}:{}{}) as a {} service at policy \
             revision {}",
            self.scheme, self.host, self.port, self.base_path, self.purpose, self.revision
        )
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PolicyConfig {
    pub permission_revision: u64,
    /// Normalized root of the declared workspace: writes outside it are denied.
    pub workspace_root: String,
    pub case_insensitive: bool,
    pub sensitive_roots: Vec<String>,
    pub credential_roots: Vec<String>,
    pub trusted_roots: Vec<String>,
    pub journal_roots: Vec<String>,
    /// Roots a parent task granted; a child may only narrow, never widen.
    pub parent_scope_roots: Vec<String>,
    /// Hard path/process scope for a child task. `Some` roots mean path targets and process
    /// working directories must stay inside them even under `host-auto` or `yolo`;
    /// `Some(vec![])` refuses every path and process target. `None` is an ordinary turn.
    ///
    /// Set by the child runner for an isolated workspace copy and for `allowedPaths`, and
    /// re-applied over the live policy on every read so a revocation cannot be widened and
    /// a live narrowing still reaches calls that have not executed yet.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub child_scope_roots: Option<Vec<String>>,
    /// Tools policy lets run without asking (still subject to every hard guard).
    pub allowed_tools: Vec<String>,
    /// Tools the user denied outright. Promoted to layer A as `HG-U-*` (P11).
    pub denied_tools: Vec<String>,
    /// Persisted tool rules that require a human answer, merged deny-dominantly in layer B.
    #[serde(default)]
    pub permission_ask_tools: Vec<String>,
    pub desktop_authorized: bool,
    /// A plugin that wants this call allowed. Never yields `allow` on its own.
    pub plugin_suggests_allow: bool,
    /// Whether the operator has said "interpreters may run unattended"
    /// (`--allow-interpreters`). It answers **only** the interpreter capability ask —
    /// every other hard-guard ask keeps failing closed. Default off.
    ///
    /// Kept as the **compatibility spelling** of [`ExecTier::Workspace`]: the two are one
    /// judgment, folded in [`PolicyConfig::exec_tier_now`], and a launch that states them
    /// contradictorily is refused ([`PolicyConfig::declare_exec_tier`]) rather than
    /// resolved behind the operator's back.
    pub allow_interpreters: bool,
    /// The operator's **visible** execution tier (`--exec-tier`), when they stated one.
    ///
    /// `None` is not "read-only" and not "workspace": it means *nobody stated a tier*, and
    /// the pre-tier behaviour then stands unchanged — writes as every other guard allows,
    /// and an interpreter asks (which an unattended turn denies). That distinction is what
    /// lets this field arrive without widening a single existing deployment, and it is why
    /// [`PolicyConfig::exec_tier_now`] — not this field — is what every decision reads.
    #[serde(default)]
    pub exec_tier: Option<ExecTier>,
    /// Capabilities the host product's user switched off before this process started
    /// (F01). Deny-dominant and class-based, so it survives every mode and every
    /// approval — see [`PolicyConfig::apply_host_declaration`].
    pub disabled_capabilities: DisabledCapabilities,
    /// Set when the launch declaration exists but could not be read. Every call is then
    /// denied (`HG-U-UNREADABLE`): a declaration that half lands is worse than none,
    /// because the user believes the switch they flipped.
    pub capability_declaration_error: Option<String>,
    /// Network endpoints the user declared, each bound to its own scheme/host/port/base
    /// path, purpose and revision. Empty by default: a build that declares nothing keeps
    /// asking about every private address, exactly as before.
    ///
    /// `#[serde(default)]` is load-bearing: a configuration written before this field
    /// existed must still load (as "no grant"), not fail to parse into "no policy".
    #[serde(default)]
    pub endpoint_grants: Vec<EndpointGrant>,
    #[serde(default)]
    pub tasks_disabled: bool,
    /// The user put this session in **plan mode** (H0-W76): plan first, approve, then act.
    ///
    /// Not a persisted preference and not a process flag: the product states it per
    /// submission, so it can only ever *narrow* the policy in force. It lands as a
    /// layer-A deny ([`HostSwitch::Plan`]) for exactly the reason the F01 switches do —
    /// "no side effect before the human said yes" has to be a property of the dispatch,
    /// not a sentence in the prompt, and no mode, approval or plugin may lift it.
    ///
    /// `#[serde(default)]` keeps every configuration written before this field existed
    /// parsing as "not in plan mode", which is what those processes are.
    #[serde(default)]
    pub plan_mode: bool,
}

/// What the host product's user switched off, declared at launch.
///
/// The product's settings page carries three switches — "let the assistant work"
/// (tools), "may write files" (write), "may run commands" (exec). Until F01 they only
/// reached a sentence in the prompt, and `evidence/45/H0-FIX-CAPE` measured what a
/// sentence is worth: with all three switched off the turn still read a canary file,
/// wrote a file and started a child process.
///
/// The declaration is **class-based, not name-based**: it denies an [`EffectClass`], so
/// a tool this build does not know yet (or a plugin's tool) cannot escape a switch the
/// user turned off. `denied_tools` stays what it is — a list of specific names — and both
/// land in layer A (P11), which is why no mode and no approval can lift either.
///
/// Absent = nothing switched off, which is exactly what every build before this one did:
/// the product writes the declaration only while at least one switch is off.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct DisabledCapabilities {
    /// Every tool, whatever its effect class.
    #[serde(default)]
    pub tools: bool,
    /// Mutating calls (`EffectClass::Write` / `Delete`). Reads stay available.
    #[serde(default)]
    pub write: bool,
    /// `EffectClass::Execute`. Running a command is its own switch, so a user who turned
    /// writes off and left execution on keeps the two independent (the product states
    /// them as two switches, and this is the executor side of that promise).
    #[serde(default)]
    pub exec: bool,
}

impl DisabledCapabilities {
    /// Whether nothing at all was switched off.
    pub fn none_disabled(&self) -> bool {
        !(self.tools || self.write || self.exec)
    }
}

/// Which of the host product's switches refuses one tool call, if any.
///
/// One predicate for the two places that must agree (X14): the layer-A deny that decides
/// whether a call runs, and the turn's capability snapshot / tool declaration, which tells
/// the model what it may do. Before this existed the two read the switches separately —
/// and then one of them did not read them at all, so the dispatch refused while the model
/// was told `Tools the operator denied: none` and offered the very tools that would fail.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum HostSwitch {
    /// The launch declaration exists but could not be read: everything is refused.
    DeclarationUnreadable,
    /// "Let the assistant work" is off: every tool is refused.
    Tools,
    /// "May write files" is off: mutating calls (`Write`/`Delete`) are refused.
    Write,
    /// "May run commands" is off: `Execute` calls are refused.
    Exec,
    Tasks,
    /// The user put the assistant in **plan mode**: nothing is written and nothing is
    /// run until the plan is approved (H0-W76).
    ///
    /// It is the same kind of answer as the three switches above — a statement the user
    /// made, landing in layer A — which is why it is here rather than in a second gate
    /// beside it: the dispatch deny, the withheld declaration and the capability sentence
    /// are one predicate (`PolicyConfig::host_switch`), so "the tool is not offered" and
    /// "the call is refused" can never be two different answers.
    Plan,
}

impl HostSwitch {
    /// The layer-A rule id this switch lands as.
    pub const fn code(self) -> &'static str {
        match self {
            HostSwitch::DeclarationUnreadable => "HG-U-UNREADABLE",
            HostSwitch::Tools => "HG-U-TOOLS",
            HostSwitch::Write => "HG-U-WRITE",
            HostSwitch::Exec => "HG-U-EXEC",
            HostSwitch::Tasks => "HG-U-TASKS",
            HostSwitch::Plan => "HG-PLAN-READONLY",
        }
    }

    /// The switch in the user's own words, for the snapshot the model reads.
    pub const fn what(self) -> &'static str {
        match self {
            HostSwitch::DeclarationUnreadable => "the switch declaration",
            HostSwitch::Tools => "the tools switch",
            HostSwitch::Write => "writing",
            HostSwitch::Exec => "running commands",
            HostSwitch::Tasks => "subtasks (--task-children 0)",
            HostSwitch::Plan => "plan mode",
        }
    }

    /// The switch that answers to one of [`HostSwitch::code`]'s rule ids, if one does.
    ///
    /// The declaration recorded for a turn states the code, not the enum (the panel shows
    /// the code and nothing else), so a reader that wants the switch's own words has to be
    /// able to get back to the enum. An `HG-U-<…>` code is a *named* denial rather than a
    /// switch, and answers `None` here on purpose.
    pub fn from_code(code: &str) -> Option<HostSwitch> {
        match code {
            "HG-U-UNREADABLE" => Some(HostSwitch::DeclarationUnreadable),
            "HG-U-TOOLS" => Some(HostSwitch::Tools),
            "HG-U-WRITE" => Some(HostSwitch::Write),
            "HG-U-EXEC" => Some(HostSwitch::Exec),
            "HG-U-TASKS" => Some(HostSwitch::Tasks),
            "HG-PLAN-READONLY" => Some(HostSwitch::Plan),
            _ => None,
        }
    }
}

/// The variable a launched harness reads the host product's declaration from.
///
/// Launch is the only moment a process-level policy can be told: the harness's own argv
/// belongs to the operator, and the product's settings are not the harness's flags. The
/// product writes it only when a switch is off, so an unset variable keeps every existing
/// deployment byte-identical.
///
/// Read exactly once, by the process that was launched (`pet-harness`'s `build_config`), and
/// passed into [`PolicyConfig::for_workspace_with_declaration`] as text. Nothing in this crate
/// reads it: the defaults constructor is a pure function of its arguments, because a
/// constructor that read the environment would answer differently in a process nobody
/// launched.
pub const DISABLED_CAPABILITIES_ENV: &str = "PET_HARNESS_DISABLED_CAPABILITIES";

impl PolicyConfig {
    /// The defaults the harness ships: one workspace, the platform's sensitive
    /// roots, and no user grants. Everything else asks and then fails closed.
    ///
    /// The host product's switches are **not** read here. They are a launch fact — the
    /// product states them once, into the environment of the process it launches — and this
    /// constructor is called from a hundred-odd places that were never launched by it
    /// (tests above all). A constructor that read the environment would give each of those
    /// call sites its own answer to a question only the launch may answer, and would make
    /// every test that builds a policy depend on whatever the test process inherited. The
    /// process that *was* launched reads `DISABLED_CAPABILITIES_ENV` once and passes the
    /// text to [`PolicyConfig::for_workspace_with_declaration`].
    pub fn for_workspace(workspace_root: &str, permission_revision: u64) -> PolicyConfig {
        PolicyConfig::for_workspace_with_declaration(workspace_root, permission_revision, None)
    }

    /// The same defaults, with the host product's switch declaration applied.
    ///
    /// `declared` is the text the launched process read from [`DISABLED_CAPABILITIES_ENV`].
    /// `None` and a blank string both mean "the product narrowed nothing"; text that cannot
    /// be parsed fails **closed** (see [`PolicyConfig::apply_host_declaration`]) rather than
    /// reopening the switches the user closed.
    ///
    /// A value that is not even valid UTF-8 cannot travel through `&str`, so a process that
    /// meets one refuses it at the read site
    /// ([`PolicyConfig::refuse_declaration`]) — the same closed verdict, one step earlier.
    pub fn for_workspace_with_declaration(
        workspace_root: &str,
        permission_revision: u64,
        declared: Option<&str>,
    ) -> PolicyConfig {
        let (sensitive, credentials) = platform_roots();
        let mut config = PolicyConfig {
            permission_revision,
            workspace_root: workspace_root.to_string(),
            case_insensitive: cfg!(windows),
            sensitive_roots: sensitive,
            credential_roots: credentials,
            // The trusted root is the *build/verification* surface, not the
            // workspace itself: protecting the workspace would deny every write
            // the workspace exists for.
            trusted_roots: vec![format!("{workspace_root}/.pet-trust")],
            journal_roots: vec![format!("{workspace_root}/.pet-store")],
            // A top-level request has no parent scope to be narrowed by.
            parent_scope_roots: vec![],
            // A top-level request has no child path scope; the child runner adds one.
            child_scope_roots: None,
            allowed_tools: vec![
                "fs.read".to_string(),
                "fs.list".to_string(),
                "exec.run".to_string(),
                // Asking the person a question is not an operation that needs a permission:
                // the question **is** the interaction, and a gate in front of it means the
                // user is asked "may the assistant ask you something?" before every card.
                // W16-D5B measured exactly that: an `user.ask` call raised
                // `ConfigAsk` (the layer that asks about any tool the policy does not list)
                // and the turn sat waiting for an approval whose summary read
                // `user.ask on user.ask:<session>/<branch>` — a dialog with nothing in it.
                // The tool touches no file and starts no process, so listing it here is the
                // same statement `fs.read` makes.
                "user.ask".to_string(),
                // Remembering is the user's own act half the time ("记住这个") and reversible
                // from the settings page; the memory gates refuse credentials and permission
                // claims regardless of mode. Asking as well would train the user to approve a
                // dialog that says nothing about consequences.
                "memory.remember".to_string(),
                // Reading memory is the same statement one step further: the two tools are
                // `read_only: true`, they read the rows this turn's own context was built
                // from, and they cannot widen a scope the host bound. A dialog in front of
                // "you were told there are six more, read them" would be a permission prompt
                // about reading what the prompt already contains — and in a headless turn it
                // would be a denial, which is exactly the dead end these tools end.
                "memory.query".to_string(),
                "memory.read".to_string(),
            ],
            denied_tools: vec![],
            permission_ask_tools: vec![],
            desktop_authorized: false,
            plugin_suggests_allow: false,
            allow_interpreters: false,
            exec_tier: None,
            disabled_capabilities: DisabledCapabilities::default(),
            capability_declaration_error: None,
            endpoint_grants: vec![],
            tasks_disabled: false,
            // Nobody is in plan mode until the product says so for one turn.
            plan_mode: false,
        };
        config.apply_host_declaration(declared);
        config
    }

    /// Applies the host product's declaration. `None` (or a blank string) means the
    /// product did not narrow anything.
    ///
    /// A declaration that cannot be read fails **closed**: `capability_declaration_error`
    /// is set and every call is denied, because falling back to "nothing was switched
    /// off" would silently reopen exactly the switches the user closed.
    pub fn apply_host_declaration(&mut self, raw: Option<&str>) {
        match raw {
            None => {
                self.disabled_capabilities = DisabledCapabilities::default();
                self.capability_declaration_error = None;
            }
            Some(text) if text.trim().is_empty() => {
                self.disabled_capabilities = DisabledCapabilities::default();
                self.capability_declaration_error = None;
            }
            Some(text) => match serde_json::from_str::<DisabledCapabilities>(text.trim()) {
                Ok(declared) => {
                    self.disabled_capabilities = declared;
                    self.capability_declaration_error = None;
                }
                Err(error) => {
                    self.disabled_capabilities = DisabledCapabilities::default();
                    self.capability_declaration_error = Some(error.to_string());
                }
            },
        }
    }

    /// Records a declaration this build could not even read as text (fail closed).
    pub fn refuse_declaration(&mut self, why: impl Into<String>) {
        self.disabled_capabilities = DisabledCapabilities::default();
        self.capability_declaration_error = Some(why.into());
    }

    /// The host product's switch that refuses this descriptor, if one does.
    ///
    /// The **one** answer to "did the operator switch this off": the permission layer
    /// turns it into the layer-A deny below, and the turn loop asks the same question to
    /// decide what to attach to the request and what to name in the capability snapshot
    /// (X14). A second copy of this logic is how declaration and dispatch came apart.
    ///
    /// Two inputs, one sentence: the product's three switches *and* the operator's
    /// [`ExecTier::ReadOnly`]. Read-only is the same statement as "may write files: no" and
    /// "may run commands: no" — so it lands as the same `HG-U-WRITE` / `HG-U-EXEC` denials
    /// instead of inventing a fourth rule, and the tool declaration the model sees drops
    /// out through this same call. That is what makes "只读档零 spawn" a property of the
    /// policy rather than a hope: the tool is not offered and the dispatch refuses it.
    ///
    /// A third input joined them in H0-W76 (`plan_mode`): the user's plan-mode statement
    /// narrows the same two classes, so it is answered here as `HG-PLAN-READONLY` rather
    /// than by a second gate the dispatch would have to consult separately.
    pub fn host_switch(&self, descriptor: &ToolDescriptor) -> Option<HostSwitch> {
        if self.capability_declaration_error.is_some() {
            // A declaration that exists but cannot be read must not be read as "nothing was
            // switched off" — that is the switches silently reopening.
            return Some(HostSwitch::DeclarationUnreadable);
        }
        if self.disabled_capabilities.tools {
            return Some(HostSwitch::Tools);
        }
        if self.tasks_disabled && descriptor.name.starts_with("task.") {
            return Some(HostSwitch::Tasks);
        }
        // Plan mode refuses exactly what "not before the human said yes" means: a side
        // effect (write/delete) and a started process. Reads stay available — the plan is
        // made by looking at the project — and so does asking the user a question.
        //
        // Its own code (`HG-PLAN-READONLY`), not `HG-U-WRITE`: "the user switched writing
        // off" and "the user is still deciding what to write" are two different statements,
        // and a refusal that names the wrong one sends the user to the wrong setting.
        // The user's own switches are checked first, so a switch the user closed always
        // reports itself, whichever also happens to apply.
        if self.plan_mode
            && (descriptor.effect_class.is_mutating()
                || matches!(descriptor.effect_class, EffectClass::Execute))
        {
            return Some(HostSwitch::Plan);
        }
        let read_only = matches!(self.exec_tier_now(), Some(ExecTier::ReadOnly));
        if (self.disabled_capabilities.write || read_only) && descriptor.effect_class.is_mutating()
        {
            return Some(HostSwitch::Write);
        }
        if (self.disabled_capabilities.exec || read_only)
            && matches!(descriptor.effect_class, EffectClass::Execute)
        {
            return Some(HostSwitch::Exec);
        }
        None
    }

    /// The layer-A rule that keeps one tool off the wire, if this policy keeps it off.
    ///
    /// Two operator statements withhold a tool and both land in layer A: a class-based
    /// switch (`HG-U-WRITE` …) and a tool the user denied **by name** (`HG-U-<8 hex>`, P11).
    /// The declaration that promises "this may run" and the dispatch that refuses it have to
    /// ask one question, so the question is asked here once instead of at each call site.
    pub fn withhold_reason(&self, descriptor: &ToolDescriptor) -> Option<String> {
        if let Some(switch) = self.host_switch(descriptor) {
            return Some(switch.code().to_string());
        }
        if self
            .denied_tools
            .iter()
            .any(|name| name == &descriptor.name)
        {
            return Some(user_deny_rule_id(&descriptor.name));
        }
        None
    }

    /// The execution tier in force, folding the compatibility flag in.
    ///
    /// The **one** place those two spellings become one answer. Every reader goes through
    /// it: the ask the tier answers in advance ([`exec_ask_answered`]), the class-based deny
    /// above, and the snapshot the model reads. `None` means nobody stated a tier, which
    /// keeps the pre-tier behaviour exactly.
    pub fn exec_tier_now(&self) -> Option<ExecTier> {
        match self.exec_tier {
            Some(tier) => Some(tier),
            None if self.allow_interpreters => Some(ExecTier::Workspace),
            None => None,
        }
    }

    /// How permissive the tier in force is, with "nobody stated a tier" placed between
    /// `read-only` and `workspace`.
    ///
    /// `None` refuses nothing the dispatch would allow and grants nothing in advance, so it
    /// is stricter than `workspace` (which answers the interpreter ask) and more permissive
    /// than `read-only` (which withholds writes and processes outright).
    pub fn exec_tier_rank(&self) -> u8 {
        self.exec_tier_now().map(ExecTier::rank).unwrap_or(1)
    }

    /// Whether the tier in force puts the whole machine in reach.
    ///
    /// The single projection [`ExecTier::answers_scope`] behind a `None` that means "no
    /// tier was stated": a launch nobody told a tier keeps the workspace fence, because a
    /// value nobody stated must never become an authorization.
    pub fn reach_outside_workspace(&self) -> bool {
        // A child scope is a hard directory boundary: no execution tier may widen it.
        if self.child_scope_roots.is_some() {
            return false;
        }
        self.exec_tier_now()
            .map(ExecTier::answers_scope)
            .unwrap_or(false)
    }

    /// Applies both launch statements that name the tier: `--exec-tier` and its older
    /// spelling `--allow-interpreters`.
    ///
    /// A pair that **disagrees** is refused, and nothing is applied. Silently letting one
    /// win is how two policies start: a launch that says "read-only" and then asks for
    /// interpreters is a contradiction only the operator can resolve, and picking a winner
    /// here would either widen a read-only turn or ignore an explicit grant.
    pub fn declare_exec_tier(
        &mut self,
        tier: Option<ExecTier>,
        legacy_flag: bool,
    ) -> Result<(), String> {
        if legacy_flag && tier == Some(ExecTier::ReadOnly) {
            return Err(
                "--allow-interpreters contradicts --exec-tier read-only: read-only never \
                 starts a process, so the flag cannot be honoured. State one of them."
                    .to_string(),
            );
        }
        self.exec_tier = tier;
        self.allow_interpreters = legacy_flag;
        Ok(())
    }

    pub fn journal_root(&self, root: &str) -> PolicyConfig {
        let mut next = self.clone();
        next.journal_roots = vec![root.to_string()];
        next
    }

    /// The same policy narrowed to a different workspace root.
    ///
    /// A child that runs in its own copy of the workspace answers to every setting the parent
    /// carries: only the root itself and the roots derived from it (trust, journal, and the
    /// parent scope fence) move to the new root. Every other field — tool rules, denied tools,
    /// approval rules, execution tier, disabled capabilities, plan mode, grants — is cloned
    /// unchanged, so rebasing cannot reset a safety setting the parent was running under.
    pub fn with_workspace_root(&self, workspace_root: &str) -> PolicyConfig {
        let mut next = self.clone();
        let from = self.workspace_root.trim_end_matches(['/', '\\']);
        let to = workspace_root.trim_end_matches(['/', '\\']);
        next.workspace_root = workspace_root.to_string();
        if from.is_empty() || from == to {
            return next;
        }
        let rebase = |root: &str| match strip_root_boundary(root, from, self.case_insensitive) {
            Some(rest) => format!("{to}{rest}"),
            None => root.to_string(),
        };
        next.trusted_roots = self.trusted_roots.iter().map(|root| rebase(root)).collect();
        next.journal_roots = self.journal_roots.iter().map(|root| rebase(root)).collect();
        next.parent_scope_roots = self
            .parent_scope_roots
            .iter()
            .map(|root| rebase(root))
            .collect();
        if let Some(roots) = &self.child_scope_roots {
            next.child_scope_roots = Some(roots.iter().map(|root| rebase(root)).collect());
        }
        next
    }

    /// Narrows this policy to a hard child path scope. Existing child scope roots are
    /// intersected with the requested set, so a live narrowing is kept rather than widened.
    pub fn with_child_scope_roots(&self, roots: Vec<String>) -> PolicyConfig {
        let mut next = self.clone();
        let normalized: Vec<String> = roots
            .into_iter()
            .map(|root| root.trim_end_matches(['/', '\\']).to_string())
            .collect();
        next.child_scope_roots = Some(match &self.child_scope_roots {
            Some(existing) => intersect_scope_roots(existing, &normalized, self.case_insensitive),
            None => normalized,
        });
        next
    }

    /// Applies the same hard scope check to one auxiliary target of a prepared call.
    ///
    /// Tools report auxiliary inputs (for example `doc.replace`'s `imagePath`) through
    /// `Tool::auxiliary_targets`; this rebuilds a scoped view of the prepared call around that
    /// target and asks [`PolicyConfig::scope_refusal`], so the path-normalization and fence
    /// rules are not duplicated here.
    pub fn auxiliary_scope_refusal(
        &self,
        descriptor: &ToolDescriptor,
        prepared: &PreparedCall,
        target: &TargetObservation,
    ) -> Option<ScopeRefusal> {
        let scoped = prepared_for_target(prepared, target);
        self.scope_refusal(descriptor, &scoped)
    }

    /// Refuses a process call whose execution tier narrowed after it was admitted.
    ///
    /// `admitted_tier` is the tier the policy stated when the tool call was prepared. A
    /// process call admitted under a wider tier (notably `host-auto`) may have relied on that
    /// tier's automatic answer to a hard-guard ask; after the live policy narrows to a lower
    /// tier, that implicit answer is void and a fresh decision is required even without an
    /// approval record. Non-process calls are untouched.
    pub fn exec_tier_narrowed_refusal(
        &self,
        descriptor: &ToolDescriptor,
        prepared: &PreparedCall,
        admitted_tier: Option<ExecTier>,
    ) -> Option<ScopeRefusal> {
        let process = prepared.exec.is_some()
            || matches!(descriptor.effect_class, EffectClass::Execute)
            || matches!(prepared.target.target_kind, TargetKind::Process)
            || prepared
                .observation
                .as_ref()
                .is_some_and(|observation| matches!(observation.target_kind, TargetKind::Process));
        if !process {
            return None;
        }
        let admitted_rank = admitted_tier.map(ExecTier::rank).unwrap_or(1);
        let current_rank = self.exec_tier_rank();
        if admitted_rank <= current_rank {
            return None;
        }
        let admitted_label = admitted_tier.map(ExecTier::as_str).unwrap_or("unstated");
        let current_label = self
            .exec_tier_now()
            .map(ExecTier::as_str)
            .unwrap_or("unstated");
        Some(ScopeRefusal {
            rule_id: "HG-EXEC-TIER-NARROWED".to_string(),
            message: format!(
                "{} was admitted under execution tier `{admitted_label}` but the live policy \
                 now states `{current_label}`; the tier-granted permission is no longer in \
                 force and a fresh decision is required before this process can run",
                descriptor.name
            ),
        })
    }

    /// The hard scope refusal for one prepared call, or `None` when it is inside.
    ///
    /// One implementation shared by permission evaluation (layer A) and the child tool
    /// wrappers' `prepare`/`recheck`/`execute`, so "allowed at dispatch" and "allowed at the
    /// execution point" cannot become two different rules.
    pub fn scope_refusal(
        &self,
        descriptor: &ToolDescriptor,
        prepared: &PreparedCall,
    ) -> Option<ScopeRefusal> {
        let observation_path = prepared.observation.as_ref().and_then(|observation| {
            matches!(
                observation.target_kind,
                TargetKind::File | TargetKind::Directory
            )
            .then_some(observation.normalized.as_str())
        });
        let path_target = matches!(
            prepared.target.target_kind,
            TargetKind::File | TargetKind::Directory
        ) || observation_path.is_some();
        let target_text = prepared
            .observation
            .as_ref()
            .map(|observation| observation.normalized.as_str())
            .or(prepared.target.normalized_target.as_deref());
        let known = prepared.observation.is_some() || prepared.target.normalized_target.is_some();
        let compare = |path: &str| {
            normalize_path(path, self.case_insensitive)
                .map(|path| path.compare_key)
                .unwrap_or_else(|_| {
                    if self.case_insensitive {
                        path.to_lowercase()
                    } else {
                        path.to_string()
                    }
                })
        };
        let within = |roots: &[String], candidate: &str| -> bool {
            let candidate = compare(candidate);
            roots
                .iter()
                .any(|root| is_within(&compare(root), &candidate))
        };
        let is_read = matches!(descriptor.effect_class, EffectClass::Read);
        let path_rule = if is_read {
            "HG-READ-SCOPE"
        } else {
            "HG-CROSS-SCOPE"
        };
        let process_target = prepared.exec.is_some()
            || matches!(prepared.target.target_kind, TargetKind::Process)
            || prepared
                .observation
                .as_ref()
                .is_some_and(|observation| matches!(observation.target_kind, TargetKind::Process));

        if let Some(scope) = self.child_scope_roots.as_deref() {
            if path_target && (!known || !within(scope, target_text.unwrap_or_default())) {
                let listed = if scope.is_empty() {
                    "no paths are allowed".to_string()
                } else {
                    format!("allowed scope: {}", scope.join(", "))
                };
                return Some(ScopeRefusal {
                    rule_id: path_rule.to_string(),
                    message: format!(
                        "{} is outside the child task's hard path scope ({listed})",
                        target_text.unwrap_or("<unresolved>")
                    ),
                });
            }
            if matches!(descriptor.effect_class, EffectClass::Execute) || process_target {
                let covers_workspace = scope.iter().any(|root| {
                    compare(root.trim_end_matches(['/', '\\']))
                        == compare(self.workspace_root.trim_end_matches(['/', '\\']))
                });
                if !covers_workspace {
                    return Some(ScopeRefusal {
                        rule_id: "HG-CROSS-SCOPE".to_string(),
                        message: format!(
                            "{} starts a process, which cannot be bounded to the child's \
                             allowedPaths; a process is only allowed when the child scope covers \
                             the whole workspace",
                            descriptor.name
                        ),
                    });
                }
                if let Some(cwd) = prepared.exec.as_ref().and_then(|exec| exec.cwd.as_deref()) {
                    if !within(scope, cwd) {
                        return Some(ScopeRefusal {
                            rule_id: "HG-CROSS-SCOPE".to_string(),
                            message: format!(
                                "the process working directory {cwd} is outside the child task's \
                                 hard path scope"
                            ),
                        });
                    }
                }
            }
        }

        let workspace_only = std::slice::from_ref(&self.workspace_root);
        if descriptor.effect_class.is_mutating() {
            let inside_workspace = target_text.is_some_and(|target| within(workspace_only, target));
            let inside_parent = self.parent_scope_roots.is_empty()
                || target_text.is_some_and(|target| within(&self.parent_scope_roots, target));
            let out_of_scope =
                !self.reach_outside_workspace() && (!inside_workspace || !inside_parent);
            if !known || out_of_scope {
                return Some(ScopeRefusal {
                    rule_id: "HG-CROSS-SCOPE".to_string(),
                    message: format!(
                        "{} targets {}, which is outside the workspace {}",
                        descriptor.name,
                        target_text.unwrap_or("<unresolved>"),
                        self.workspace_root
                    ),
                });
            }
        } else if is_read && path_target {
            let inside_workspace = target_text.is_some_and(|target| within(workspace_only, target));
            let inside_parent = self.parent_scope_roots.is_empty()
                || target_text.is_some_and(|target| within(&self.parent_scope_roots, target));
            if !self.reach_outside_workspace() && (!known || !inside_workspace || !inside_parent) {
                return Some(ScopeRefusal {
                    rule_id: "HG-READ-SCOPE".to_string(),
                    message: format!(
                        "{} reads {}, which is outside the workspace {}",
                        descriptor.name,
                        target_text.unwrap_or("<unresolved>"),
                        self.workspace_root
                    ),
                });
            }
        } else if process_target && !self.reach_outside_workspace() {
            if let Some(cwd) = prepared.exec.as_ref().and_then(|exec| exec.cwd.as_deref()) {
                if !within(workspace_only, cwd) {
                    return Some(ScopeRefusal {
                        rule_id: "HG-CROSS-SCOPE".to_string(),
                        message: format!(
                            "the process working directory {cwd} is outside the workspace {}",
                            self.workspace_root
                        ),
                    });
                }
            }
        }
        None
    }
}

/// Why one prepared call is outside a hard path/process scope.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ScopeRefusal {
    pub rule_id: String,
    pub message: String,
}

fn intersect_scope_roots(
    existing: &[String],
    requested: &[String],
    case_insensitive: bool,
) -> Vec<String> {
    let key = |root: &str| {
        let trimmed = root.trim_end_matches(['/', '\\']);
        if case_insensitive {
            trimmed.to_lowercase()
        } else {
            trimmed.to_string()
        }
    };
    let mut kept = Vec::new();
    for wanted in requested {
        let wanted_key = key(wanted);
        for current in existing {
            let current_key = key(current);
            let narrowed = if is_within(&current_key, &wanted_key) {
                Some(wanted.clone())
            } else if is_within(&wanted_key, &current_key) {
                Some(current.clone())
            } else {
                None
            };
            if let Some(root) = narrowed {
                if !kept.iter().any(|known: &String| key(known) == key(&root)) {
                    kept.push(root);
                }
            }
        }
    }
    kept
}

/// Strips `from` off `root` only at a path boundary (or when equal), preserving the suffix.
fn strip_root_boundary<'a>(root: &'a str, from: &str, case_insensitive: bool) -> Option<&'a str> {
    let at_boundary = |rest: &str| rest.is_empty() || rest.starts_with(['/', '\\']);
    if let Some(rest) = root.strip_prefix(from) {
        if at_boundary(rest) {
            return Some(rest);
        }
    }
    if case_insensitive {
        let root_lower = root.to_lowercase();
        let from_lower = from.to_lowercase();
        if let Some(rest) = root_lower.strip_prefix(&from_lower) {
            if at_boundary(rest) && root.is_char_boundary(from.len()) {
                return Some(&root[from.len()..]);
            }
        }
    }
    None
}

/// Sensitive roots (ask) and credential roots (deny) for this platform.
///
/// The credential list names specific stores — SSH keys, cloud credentials, the
/// DPAPI credential directories — instead of "the whole user profile". A guard
/// that fired for every file under `C:/Users` would deny ordinary documents,
/// which trains users to approve blindly: that is a security regression, not a
/// guard.
fn platform_roots() -> (Vec<String>, Vec<String>) {
    if cfg!(windows) {
        let profile = pet_kernel::paths::strip_verbatim(
            &std::env::var("USERPROFILE").unwrap_or_else(|_| "C:/Users/Default".to_string()),
        );
        (
            vec![
                "C:/Windows".to_string(),
                "C:/Program Files".to_string(),
                "C:/Program Files (x86)".to_string(),
                "C:/ProgramData".to_string(),
            ],
            vec![
                "C:/Windows/System32/config".to_string(),
                format!("{profile}/.ssh"),
                format!("{profile}/.aws"),
                format!("{profile}/.azure"),
                format!("{profile}/.config"),
                format!("{profile}/AppData/Roaming/Microsoft/Credentials"),
                format!("{profile}/AppData/Local/Microsoft/Credentials"),
            ],
        )
    } else {
        let home = std::env::var("HOME").unwrap_or_else(|_| "/root".to_string());
        (
            vec![
                "/etc".to_string(),
                "/usr".to_string(),
                "/bin".to_string(),
                "/sbin".to_string(),
                "/boot".to_string(),
            ],
            vec![
                "/etc/shadow".to_string(),
                format!("{home}/.ssh"),
                format!("{home}/.aws"),
                format!("{home}/.config"),
            ],
        )
    }
}

/// A session-scoped grant. Invalid the moment the session, the revision, the tool version
/// or the target prefix stops matching (P14) — grants are not permanent.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SessionGrant {
    /// The conversation the answer was given in.
    ///
    /// A grant is one person's answer to one card in one conversation, so it may not travel
    /// to another one. The ledger lives on the runner, and one runner serves every session
    /// of a connection: without this field an "allow" in one window would silently answer a
    /// card another window never showed. Nothing downstream needs to compare it — a caller
    /// asks the ledger for *this* session's grants ([`SessionGrantLedger::live_for`]) — but
    /// it is part of the grant's identity, so two sessions never collapse into one row.
    pub session_id: String,
    pub tool_name: String,
    pub tool_implementation_version: String,
    pub target_prefix: String,
    pub permission_revision: u64,
    pub revoked_epoch: u64,
}

/// How long one answered approval scopes the calls that follow it.
///
/// A grant is the residue of one answer, so it is bounded by a clock rather than by the
/// process's lifetime: "yes, write that file" at 09:00 is an answer to a call at 09:00,
/// not standing authority for the rest of the session. Half an hour is long enough that
/// a task which writes twenty files asks once, and short enough that an answer nobody
/// remembers giving has stopped standing before the user has.
pub const SESSION_GRANT_TTL_MS: u64 = 30 * 60 * 1000;

/// The most grants one session holds at once. A session that scopes thousands of distinct
/// paths has stopped reusing an answer and started accumulating one, so the oldest is
/// dropped rather than the memory growing without a bound.
const MAX_SESSION_GRANTS: usize = 64;

impl SessionGrant {
    /// The grant a human's "allow" answers, or `None` when there is nothing to scope it to.
    ///
    /// The scope is the target the human was shown — one conversation, one tool, one
    /// implementation version, one path, one policy generation — because that is what the
    /// card said. It is read through [`normalized_target`], the same normalization
    /// [`evaluate`] applies, so the second call of the same tool on the same path matches it
    /// and a different path does not: two functions deciding "is this the same target" would
    /// be the defect.
    ///
    /// A target nobody could observe yields no grant. Layer B reads `!target.known` as
    /// "this grant covers every target of the tool", which is a session-wide authorization
    /// no card ever offered.
    pub fn for_approved_call(
        request: &PermissionRequest,
        config: &PolicyConfig,
        revoked_epoch: u64,
    ) -> Option<SessionGrant> {
        let target = normalized_target(&request.prepared);
        if !target.known {
            return None;
        }
        Some(SessionGrant {
            session_id: request.identity.session_id.clone(),
            tool_name: request.descriptor.name.clone(),
            tool_implementation_version: request.descriptor.implementation_version.clone(),
            target_prefix: target.compare,
            permission_revision: config.permission_revision,
            revoked_epoch,
        })
    }
}

/// Every standing answer one connection was given, across all its conversations, with the
/// one field [`SessionGrant`] cannot carry: when the answer stops counting.
///
/// **One ledger serves many conversations.** The runner that owns it is built once per
/// connection, while sessions are conversations inside that connection, so `live` returns
/// the union and a turn must read [`SessionGrantLedger::live_for`] with its own session id.
/// The membership test (who does this grant belong to) lives here; [`layer_b`] owns what a
/// grant covers — tool, implementation version, target prefix and permission revision — so
/// `evaluate` stays the single place that decides coverage, and expiry lives here because
/// it is the one fact about a grant that is not a property of the call being decided.
///
/// Everything is in memory: these are the answers this process was given. A restart ends
/// them, and the next identical call asks again — see `TurnRunner::grants` for why that is
/// the honest boundary rather than a gap.
#[derive(Clone, Debug, Default)]
pub struct SessionGrantLedger {
    grants: Vec<IssuedGrant>,
}

#[derive(Clone, Debug)]
struct IssuedGrant {
    grant: SessionGrant,
    /// Wall-clock milliseconds, on the same clock as `pet_kernel::time::now_epoch_millis`.
    expires_at_ms: u128,
}

impl SessionGrantLedger {
    pub fn new() -> SessionGrantLedger {
        SessionGrantLedger::default()
    }

    /// A ledger holding `grants` from this moment, each for `ttl_ms`. Used to hand a
    /// deployment (or a test) the grants a caller already decided on.
    pub fn seed(
        grants: impl IntoIterator<Item = SessionGrant>,
        now_ms: u128,
        ttl_ms: u128,
    ) -> SessionGrantLedger {
        let mut ledger = SessionGrantLedger::new();
        for grant in grants {
            ledger.issue(grant, now_ms, ttl_ms);
        }
        ledger
    }

    /// Records one answer's scope. Repeating the same scope refreshes its deadline instead
    /// of stacking a second copy, so a tool approved eleven times is one grant, not eleven.
    pub fn issue(&mut self, grant: SessionGrant, now_ms: u128, ttl_ms: u128) {
        let expires_at_ms = now_ms.saturating_add(ttl_ms);
        self.grants.retain(|issued| issued.expires_at_ms > now_ms);
        if let Some(existing) = self.grants.iter_mut().find(|issued| issued.grant == grant) {
            existing.expires_at_ms = existing.expires_at_ms.max(expires_at_ms);
            return;
        }
        if self.grants.len() >= MAX_SESSION_GRANTS {
            self.grants.remove(0);
        }
        self.grants.push(IssuedGrant {
            grant,
            expires_at_ms,
        });
    }

    /// The grants that still stand at `now_ms`, in the shape `EvaluationInputs` takes.
    pub fn live(&self, now_ms: u128) -> Vec<SessionGrant> {
        self.grants
            .iter()
            .filter(|issued| issued.expires_at_ms > now_ms)
            .map(|issued| issued.grant.clone())
            .collect()
    }

    /// The grants that still stand at `now_ms` **for one conversation**.
    ///
    /// This is the accessor a turn must read: the ledger outlives conversations (one runner
    /// serves every session of a connection), so handing `live` to a turn would let an
    /// answer given in one window satisfy a card another window never showed. `session_id`
    /// is compared here, exactly once, so `evaluate` still only decides what a grant
    /// *covers* while the ledger decides who it belongs to.
    pub fn live_for(&self, session_id: &str, now_ms: u128) -> Vec<SessionGrant> {
        self.grants
            .iter()
            .filter(|issued| issued.expires_at_ms > now_ms)
            .map(|issued| &issued.grant)
            .filter(|grant| grant.session_id == session_id)
            .cloned()
            .collect()
    }

    /// Withdraws every grant for one tool, in every conversation — what an explicit "no" to
    /// that tool means.
    ///
    /// Deliberately not scoped to the refusing conversation: a "no" answers the card that
    /// was on screen, and the standing "yes" it contradicts is the same authorization
    /// wherever it was given. Revoking wider only means the next call asks again, which is
    /// the outcome the person just chose.
    ///
    /// Returns how many were dropped, so the caller's record can say whether the refusal
    /// took an authorization away or there was nothing standing to take.
    pub fn revoke_tool(&mut self, tool_name: &str) -> usize {
        let before = self.grants.len();
        self.grants
            .retain(|issued| issued.grant.tool_name != tool_name);
        before - self.grants.len()
    }
}

/// A user approval, bound to the five items of P20.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ApprovalRecord {
    pub approval_id: String,
    pub request_id: String,
    pub allow: bool,
    pub responded_at: String,
    pub expires_at: String,
    pub arguments_digest: String,
    pub target_version: Option<String>,
    pub tool_implementation_version: String,
    pub permission_revision: u64,
    pub approval_scope: String,
}

impl ApprovalRecord {
    pub fn to_block(&self) -> ApprovalBlock {
        ApprovalBlock {
            approval_id: self.approval_id.clone(),
            response_kind: if self.allow {
                ApprovalResponseKind::Approved
            } else {
                ApprovalResponseKind::Denied
            },
            responded_by: RespondedBy::User,
            responded_at: self.responded_at.clone(),
            expires_at: Some(self.expires_at.clone()),
            approval_scope: Some(self.approval_scope.clone()),
            permission_revision: self.permission_revision,
        }
    }
}

#[derive(Clone, Debug, PartialEq)]
pub struct EvaluationInputs<'a> {
    pub request: &'a PermissionRequest,
    pub config: &'a PolicyConfig,
    pub grants: &'a [SessionGrant],
    pub approval: Option<&'a ApprovalRecord>,
    pub session_revocation_epoch: u64,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Verdict {
    Allow,
    Ask,
    Deny,
}

struct LayerB {
    verdict: Option<Verdict>,
    source: Option<RuleSource>,
    plugin_involved: bool,
    parent_scope_deny: bool,
}

/// The single entry point. Returns the decision *and* the record fields, so the
/// caller cannot invent a reason code the mapping table does not allow.
pub fn evaluate(inputs: &EvaluationInputs<'_>) -> PermissionOutcome {
    evaluate_with_auxiliary(inputs, &[])
}

/// The same decision, with the call's auxiliary filesystem inputs included in the hard
/// guards (credential roots, sensitive roots, trusted/journal roots and the scope fence).
///
/// `auxiliary` carries resolved path targets from `Tool::auxiliary_targets`; it is checked
/// without reading the file, so a forbidden image is refused before any bytes are consumed.
pub fn evaluate_with_auxiliary(
    inputs: &EvaluationInputs<'_>,
    auxiliary: &[TargetObservation],
) -> PermissionOutcome {
    let request = inputs.request;
    let config = inputs.config;
    let target = normalized_target(&request.prepared);
    let hard = hard_guard_with_auxiliaries(
        &request.descriptor,
        &request.prepared,
        &target,
        config,
        auxiliary,
    );

    let binding = TargetBinding {
        normalized_target: target.value.clone(),
        // The wire types `targetBinding.targetVersion` as `digest | null`, so a
        // target whose identity is a path (a resolved program) or nothing at all (a
        // directory) reports null instead of a value the field cannot hold. The
        // in-memory approval record keeps the raw observation, which is what the
        // exec-point recheck compares.
        target_version: request
            .prepared
            .observation
            .as_ref()
            .map(|observation| observation.version.clone())
            .map(|version| version.filter(|value| pet_kernel::canonical::is_digest(value))),
        tool_implementation_version: request.descriptor.implementation_version.clone(),
        operation_id: Some(request.prepared.operation_id.clone()),
    };

    let layer_b = layer_b(inputs, &target);

    // §4.2 intersection: deny dominating, ask next, allow needs both.
    let (decision, reason, source) = match (hard.verdict, layer_b.verdict) {
        (Decision::Deny, _) => (
            Decision::Deny,
            DecisionReason::HardGuardDeny,
            RuleSource::HardGuard,
        ),
        (Decision::Allow, Some(Verdict::Deny)) | (Decision::Ask, Some(Verdict::Deny)) => {
            if layer_b.plugin_involved {
                (
                    Decision::Deny,
                    DecisionReason::PluginSuggestionRejected,
                    RuleSource::PluginSuggestion,
                )
            } else if layer_b.parent_scope_deny {
                (
                    Decision::Deny,
                    DecisionReason::ParentScopeNarrowed,
                    RuleSource::ParentScope,
                )
            } else {
                // A policy deny is promoted to layer A (P11); reaching here would
                // mean the promotion was skipped, so fail closed and say why.
                (
                    Decision::Deny,
                    DecisionReason::HardGuardDeny,
                    RuleSource::HardGuard,
                )
            }
        }
        (Decision::Ask, _) => (
            Decision::Ask,
            DecisionReason::HardGuardAsk,
            RuleSource::HardGuard,
        ),
        (Decision::Allow, Some(Verdict::Ask)) => {
            if layer_b.plugin_involved {
                (
                    Decision::Ask,
                    DecisionReason::PluginSuggestionRejected,
                    RuleSource::PluginSuggestion,
                )
            } else {
                (
                    Decision::Ask,
                    DecisionReason::ConfigAsk,
                    layer_b.source.unwrap_or(RuleSource::PolicyConfig),
                )
            }
        }
        (Decision::Allow, Some(Verdict::Allow)) => {
            let source = layer_b.source.unwrap_or(RuleSource::PolicyConfig);
            let reason = match source {
                RuleSource::SessionGrant => DecisionReason::SessionGrant,
                RuleSource::UserApproval => DecisionReason::UserApproval,
                _ => DecisionReason::ConfigAllow,
            };
            (Decision::Allow, reason, source)
        }
        (Decision::Allow, None) => (
            Decision::Ask,
            DecisionReason::ConfigAsk,
            RuleSource::PolicyConfig,
        ),
    };

    // §7: needing a human answer where no human can answer is a deny, now.
    //
    // One exception, and it is the operator's own voice: in `yolo` mode the operator has
    // already answered every ask in advance (`--approval allow` is that sentence). A hard
    // guard's *ask* is a "look at this", not a prohibition — the deny side still survives
    // yolo (see `a_hard_guard_deny_survives_yolo`). Without this, an unattended turn can
    // never run a command at all: measured on a real task, eight `exec.run` calls were
    // denied as `NoninteractiveDefaultDeny` and the model fell back to shelling out to
    // `certutil` because it could not run its own code
    // (`evidence/45/d1-experiment/runs/e1-s2`). The record keeps the guard's rule ids and
    // names the mode as the source, so the answer is auditable as "yolo, not a human".
    let (decision, reason, source) = if decision == Decision::Ask {
        let explicit_ask = config
            .permission_ask_tools
            .contains(&request.descriptor.name);
        if !explicit_ask && exec_ask_answered(config, &hard) {
            // The reason has to be allow-class (§4.3 mapping), and `ConfigAllow` is the
            // honest one of the three: the operator's configuration says so, not a human
            // (that is `UserApproval`) and not a session grant. `hard_guard.rule_ids`
            // still carries the rule that asked, so the record reads "the guard asked, the
            // configured policy answered".
            (
                Decision::Allow,
                DecisionReason::ConfigAllow,
                RuleSource::PolicyConfig,
            )
        } else if !explicit_ask
            && endpoint_grant_answered(config, &hard, &request.descriptor, &target)
        {
            // The same shape, for the same reason: the guard asked about private network
            // space, and the user's own declaration of this endpoint answered it. The rule
            // id stays in the record, so "allowed because the user declared this endpoint
            // as their search server" is auditable and not an invisible hole.
            (
                Decision::Allow,
                DecisionReason::ConfigAllow,
                RuleSource::PolicyConfig,
            )
        } else if request.mode == PermissionMode::NonInteractive || !request.interactive {
            (
                Decision::Deny,
                DecisionReason::NoninteractiveDefaultDeny,
                RuleSource::Noninteractive,
            )
        } else if !request.ui_available {
            (
                Decision::Deny,
                DecisionReason::NoUiFailClosed,
                RuleSource::Noninteractive,
            )
        } else {
            (decision, reason, source)
        }
    } else {
        (decision, reason, source)
    };

    PermissionOutcome {
        decision,
        decision_reason: reason,
        rule_source: source,
        permission_revision: config.permission_revision,
        hard_guard: HardGuard {
            evaluated: true,
            verdict: hard.verdict,
            rule_ids: hard.rule_ids,
        },
        target_binding: binding,
        approval: inputs.approval.map(ApprovalRecord::to_block),
    }
}

fn prepared_for_target(prepared: &PreparedCall, target: &TargetObservation) -> PreparedCall {
    let mut scoped = prepared.clone();
    scoped.observation = Some(target.clone());
    scoped.target = ToolTarget {
        target_kind: target.target_kind,
        normalized_target: Some(target.normalized.clone()),
        version_state: Some(target.version_state),
        target_version: Some(target.version.clone()),
    };
    scoped
}

/// The hard guards for the primary target plus every resolved auxiliary path target.
fn hard_guard_with_auxiliaries(
    descriptor: &ToolDescriptor,
    prepared: &PreparedCall,
    target: &TargetKey,
    config: &PolicyConfig,
    auxiliary: &[TargetObservation],
) -> HardOutcome {
    let mut hard = hard_guard(descriptor, prepared, target, config);
    for target_observation in auxiliary {
        let scoped = prepared_for_target(prepared, target_observation);
        let scoped_target = normalized_target(&scoped);
        let aux_hard = hard_guard(descriptor, &scoped, &scoped_target, config);
        if aux_hard.verdict == Decision::Deny {
            hard.verdict = Decision::Deny;
        } else if aux_hard.verdict == Decision::Ask && hard.verdict == Decision::Allow {
            hard.verdict = Decision::Ask;
        }
        hard.rule_ids.extend(aux_hard.rule_ids);
    }
    hard.rule_ids.sort();
    hard.rule_ids.dedup();
    hard
}

/// A live exec-point hard-guard denial for the primary and any auxiliary targets.
///
/// Asks are not returned: an approval may have answered them at dispatch. A deny here (for
/// example a credential root or a scope fence that narrowed) must stop the side effect.
pub fn hard_guard_denial(
    config: &PolicyConfig,
    descriptor: &ToolDescriptor,
    prepared: &PreparedCall,
    auxiliary: &[TargetObservation],
) -> Option<Vec<String>> {
    let target = normalized_target(prepared);
    let hard = hard_guard_with_auxiliaries(descriptor, prepared, &target, config, auxiliary);
    (hard.verdict == Decision::Deny).then_some(hard.rule_ids)
}

struct TargetKey {
    value: String,
    compare: String,
    known: bool,
}

fn normalized_target(prepared: &PreparedCall) -> TargetKey {
    if let Some(observation) = &prepared.observation {
        let compare = match normalize_path(&observation.normalized, cfg!(windows)) {
            Ok(path) => path.compare_key,
            Err(_) => observation.normalized.to_lowercase(),
        };
        return TargetKey {
            value: observation.normalized.clone(),
            compare,
            known: true,
        };
    }
    match (
        &prepared.target.normalized_target,
        prepared.target.target_kind,
    ) {
        (Some(target), _) => TargetKey {
            value: target.clone(),
            compare: target.to_lowercase(),
            known: true,
        },
        (None, TargetKind::Unknown) => TargetKey {
            value: "<unresolved>".to_string(),
            compare: String::new(),
            known: false,
        },
        (None, _) => TargetKey {
            value: "<unresolved>".to_string(),
            compare: String::new(),
            known: false,
        },
    }
}

struct HardOutcome {
    verdict: Decision,
    rule_ids: Vec<String>,
}

/// Programs whose whole job is to run something else.
///
/// A shell or interpreter can write anywhere the account can, so the write set of the
/// call cannot be read off the arguments. That is a property of the *capability*, not of
/// where the binary happens to live: `C:/Windows/System32/cmd.exe` and a copy of it in
/// the workspace are the same capability, and asking about only one of them would make
/// the guard bypassable by copying a file. This is why the rule does not live in
/// `HG-SENS-PATH` (which asks about a path being touched).
///
/// It is an ask, never a deny, and it grants nothing: the approval binds one normalized
/// program + arguments digest + revision, so approving `cmd /c exit 0` does not authorize
/// the next command (permission.md P20/P27).
fn is_interpreter_program(program: &str) -> bool {
    const INTERPRETERS: &[&str] = &[
        // Windows shells and script hosts.
        "cmd",
        "powershell",
        "pwsh",
        "wscript",
        "cscript",
        "mshta",
        "rundll32",
        "regsvr32",
        // Unix shells.
        "sh",
        "bash",
        "zsh",
        "dash",
        "ksh",
        "fish",
        "osascript",
        // Language runtimes that evaluate source given on the command line or in a file.
        "python",
        "python3",
        "pythonw",
        "py",
        "node",
        "nodejs",
        "perl",
        "ruby",
        "php",
        "lua",
        "luajit",
        "tclsh",
        "wish",
        "powershell_ise",
        // Generic wrappers that run a program given as an argument.
        "env",
        "nohup",
        "busybox",
        "xargs",
    ];
    let normalized = program.trim().replace('\\', "/");
    let last = normalized.rsplit('/').next().unwrap_or(normalized.as_str());
    let stem = last
        .strip_suffix(".exe")
        .or_else(|| last.strip_suffix(".EXE"))
        .unwrap_or(last);
    let stem = stem.to_ascii_lowercase();
    INTERPRETERS.contains(&stem.as_str())
}

/// The one hard-guard ask an operator may answer in advance.
pub const INTERPRETER_ASK_RULE: &str = "HG-EXEC-INTERPRETER";

/// An inline command shape the harness cannot decompose (`&&`, a pipeline, a redirect).
pub const OPAQUE_ASK_RULE: &str = "HG-EXEC-OPAQUE";

/// How much of this machine one turn may run: the operator's **visible** choice.
///
/// The plan's ruling (`docs/plans/HARNESS-V2-CAPABILITY-PLAN-2026-11-15.md` F row 3) came
/// from real tasks, not from taste: running a test is a basic tool for a code/table task,
/// and it used to hang on a flag buried in argv (`--allow-interpreters`) whose default kept
/// `exec.run …\python.exe` a hard-guard ask nobody could answer —
/// `deny / noninteractive_default_deny / HG-EXEC-INTERPRETER`, two of three T12 runs
/// (`evidence/45/H0-D-REAL-BOUNDARY` §F, `H0-D-REPEAT-RELIABILITY` §6.5).
///
/// The three tiers are the whole surface of "what may this turn run here":
///
/// | tier | writes in the workspace | processes | reach outside the workspace |
/// |---|---|---|---|
/// | [`ExecTier::ReadOnly`] | refused (the product's own write switch) | refused, whatever tool and whatever mode | no |
/// | [`ExecTier::Workspace`] | as every guard allows | interpreters and inline command shapes allowed attended-or-not; a critical/sensitive target still asks | no |
/// | [`ExecTier::HostAuto`] | as every guard allows | interpreters and inline command shapes allowed unattended | **yes** |
///
/// The last column is [`ExecTier::answers_scope`], and it is the tier's definition rather
/// than a side effect: the user who picks 「本机自动执行」 is telling the harness that the
/// task involves files that are not in this one directory. A tier whose name says "this
/// machine" and whose fence says "this folder" is the half-truth
/// `docs/plans/MODE-SELECTOR-AND-ECOSYSTEM-2026-11-16.md` §1.1 measured.
///
/// **Not a sandbox, and never described as one.** `Workspace` and `HostAuto` answer *asks*
/// about the execution surface; they do not confine a process. A child the model starts is
/// a normal local process under the user's own account. What the tier moves is the
/// harness's own fence — where `exec.run`'s arguments and `fs.*` targets may land — not
/// what an already-running program may read.
///
/// No tier lifts a switch the user closed: `HG-U-*` denies are evaluated first, and a
/// sensitive path, a credential root, a trust root, a journal root or a private address
/// keeps asking under every tier. Widening the reach is not a policy bypass, which is why
/// those rules do **not** read [`ExecTier::answers_scope`].
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "kebab-case")]
pub enum ExecTier {
    /// 只读: the turn may read, and nothing else.
    ReadOnly,
    /// 工作区协作: work in this workspace — including running Python/Node/tests there.
    Workspace,
    /// 本机自动执行: the same, unattended, including command shapes the harness cannot
    /// decompose.
    HostAuto,
}

impl ExecTier {
    /// The exact spelling a command line, a record and a settings page all use.
    pub const fn as_str(self) -> &'static str {
        match self {
            ExecTier::ReadOnly => "read-only",
            ExecTier::Workspace => "workspace",
            ExecTier::HostAuto => "host-auto",
        }
    }

    /// Parses one of [`ExecTier::as_str`]'s spellings, and nothing else.
    ///
    /// Case is **not** folded and near-misses are not repaired: a value nobody stated must
    /// not become an authorization, so `"readonly"`, `"Workspace"` and `""` are refused
    /// rather than resolved to the nearest tier.
    pub fn parse(value: &str) -> Option<ExecTier> {
        match value.trim() {
            "read-only" => Some(ExecTier::ReadOnly),
            "workspace" => Some(ExecTier::Workspace),
            "host-auto" => Some(ExecTier::HostAuto),
            _ => None,
        }
    }

    /// The tier in the user's own words, for the snapshot the model reads.
    pub const fn what(self) -> &'static str {
        match self {
            ExecTier::ReadOnly => "read-only (nothing is written and no process is started)",
            ExecTier::Workspace => {
                "workspace collaboration (this workspace may be written, and Python/Node/tests \
                 may run in it)"
            }
            ExecTier::HostAuto => {
                "host auto (unattended runs may also use command shapes the harness cannot \
                 decompose)"
            }
        }
    }

    /// How permissive this tier is. Higher is more permissive.
    ///
    /// The one ordering table for "is this a widening or a narrowing": a save that raises
    /// the rank is a grant that reaches the next turn, one that lowers it is a revocation
    /// that takes effect at once. Two crates ask the question (`pet-harness` when it
    /// derives the policy from a stored document, `pet-loop` when it decides a call against
    /// the turn's own grant), so it lives here rather than in either of them.
    pub const fn rank(self) -> u8 {
        match self {
            ExecTier::ReadOnly => 0,
            ExecTier::Workspace => 2,
            ExecTier::HostAuto => 3,
        }
    }

    /// Whether this tier answers one hard-guard ask **in advance**.
    ///
    /// The answer is per rule and stays narrow: a call that also raises a rule outside this
    /// list keeps asking, because a tier answers one question, not a call.
    ///
    /// `Workspace` answers the inline-command ask (`HG-EXEC-OPAQUE`) as well as the
    /// interpreter ask: once the operator has allowed running Python/Node here, whether the
    /// code arrives as a script file or as `python -c`/`node -e`/`powershell -c` is not a
    /// different capability — the file form can do anything the inline form can. Keeping the
    /// inline form denied only pushed the model into writing throwaway script files (four
    /// such refusals in one real turn, S4 2026-12-19) and broke its working rhythm. A
    /// critical/sensitive target or a path outside the workspace still asks/denies through
    /// the other rules — the tier answers one class of question, not a call.
    pub fn answers(self, rule: &str) -> bool {
        match self {
            ExecTier::ReadOnly => false,
            ExecTier::Workspace => rule == INTERPRETER_ASK_RULE || rule == OPAQUE_ASK_RULE,
            ExecTier::HostAuto => rule == INTERPRETER_ASK_RULE || rule == OPAQUE_ASK_RULE,
        }
    }

    /// Whether this tier's *reach* covers the whole machine, not just the workspace.
    ///
    /// This is the second question a tier answers, and it is deliberately a different one
    /// from [`ExecTier::answers`]: that one is about an **ask** (may this run unattended),
    /// this one is about a **boundary** (may this reach past the workspace). Only
    /// `host-auto` — the tier whose name says 「本机自动执行」 — says yes; before this
    /// projection existed, all three tiers answered "workspace only", and a user who chose
    /// the wide tier could not touch the file they were working on
    /// (`docs/plans/MODE-SELECTOR-AND-ECOSYSTEM-2026-11-16.md` §1.1, three real runs with
    /// byte-identical refusals).
    ///
    /// **One table, two readers.** The permission layer asks it for `HG-CROSS-SCOPE` /
    /// `HG-READ-SCOPE`, and the turn loop projects it into `ToolContext.outside_workspace`
    /// so the tool layer's fences ask the same question. Neither crate compares a tier
    /// *name*: a second spelling table is the defect X14 was.
    pub const fn answers_scope(self) -> bool {
        matches!(self, ExecTier::HostAuto)
    }
}

/// Whether the operator's tier answers **this** ask, and only this one.
///
/// A first attempt let `yolo` mode answer *every* hard-guard ask, which would also have
/// auto-allowed sensitive-path writes and private-network targets; that is a policy
/// bypass, not a convenience, and review rejected it. A tier is therefore as narrow as that
/// rejected attempt was wide: the ask list must be non-empty and consist only of the rules
/// [`ExecTier::answers`] names for it. Any additional rule (`HG-SENS-PATH`,
/// `HG-NET-PRIVATE`, `HG-CRED`, …) keeps the call asking, and an unattended turn still
/// fails closed on it.
fn exec_ask_answered(config: &PolicyConfig, hard: &HardOutcome) -> bool {
    let Some(tier) = config.exec_tier_now() else {
        return false;
    };
    hard.verdict == Decision::Ask
        && !hard.rule_ids.is_empty()
        && hard.rule_ids.iter().all(|rule| tier.answers(rule.as_str()))
}

/// Whether the user's **declared endpoints** answer this `HG-NET-PRIVATE` ask — and only
/// this one.
///
/// Astra's capability plan (F §1) ruled the old behaviour too strict: a self-hosted search
/// server the user saved still asked on every call, so an unattended turn could not search.
/// The relaxation is as narrow as the interpreter opt-in next door:
///
/// * the ask list must consist of `HG-NET-PRIVATE` alone — a call that also raises
///   `HG-SENS-PATH` stays a question, because the grant answers one question, not a call;
/// * **every** private address in the target must be covered by a grant, for this tool, at
///   this policy revision. One address outside the declaration keeps the ask.
///
/// Nothing else moves: an undeclared private address still asks, and an unattended turn
/// still denies it.
fn endpoint_grant_answered(
    config: &PolicyConfig,
    hard: &HardOutcome,
    descriptor: &ToolDescriptor,
    target: &TargetKey,
) -> bool {
    if hard.verdict != Decision::Ask || hard.rule_ids.is_empty() {
        return false;
    }
    if !hard.rule_ids.iter().all(|rule| rule == "HG-NET-PRIVATE") {
        return false;
    }
    let private = pet_kernel::net::private_targets(&target.value);
    if private.is_empty() {
        return false;
    }
    private.iter().all(|address| {
        config
            .endpoint_grants
            .iter()
            .any(|grant| grant.covers(&address.raw, &descriptor.name, config.permission_revision))
    })
}

fn hard_guard(
    descriptor: &ToolDescriptor,
    prepared: &PreparedCall,
    target: &TargetKey,
    config: &PolicyConfig,
) -> HardOutcome {
    let mut deny: Vec<String> = Vec::new();
    let mut ask: Vec<String> = Vec::new();

    let within = |roots: &[String]| -> bool {
        if !target.known {
            return false;
        }
        roots.iter().any(|root| {
            let root_key = if config.case_insensitive {
                root.to_lowercase()
            } else {
                root.clone()
            };
            is_within(&root_key, &target.compare)
        })
    };

    // P11: a user deny is a hard guard, so no mode can放行 it.
    if config
        .denied_tools
        .iter()
        .any(|name| name == &descriptor.name)
    {
        deny.push(user_deny_rule_id(&descriptor.name));
    }
    // F01: the host product's own switches are user denies too, and they are stated per
    // *effect class* rather than per tool name — a tool this build does not know yet (or a
    // plugin's) cannot escape a switch the user closed. Landing in layer A is what makes
    // them survive every mode and every approval: `evidence/45/H0-FIX-CAPE` measured a
    // real turn reading a file, writing a file and starting a child process with all
    // three switches off, because they had only ever reached a sentence in the prompt.
    //
    // X14: the same question is asked by the turn loop when it decides what to attach to
    // the request, so the answer lives in one place (`PolicyConfig::host_switch`) instead
    // of being restated here.
    if let Some(switch) = config.host_switch(descriptor) {
        deny.push(switch.code().to_string());
    }
    if within(&config.credential_roots) {
        deny.push("HG-CRED".to_string());
    }
    if within(&config.trusted_roots) && descriptor.effect_class.is_mutating() {
        deny.push("HG-TRUSTROOT".to_string());
    }
    if within(&config.journal_roots) {
        deny.push("HG-JOURNAL".to_string());
    }
    // Two different questions live in the sensitive-path rules, and a process target
    // only asks the second one:
    //
    // * a file/directory target under a sensitive root is a *write* into a sensitive
    //   place (`HG-SENS-PATH`);
    // * a process target is a *program*, and where a binary sits says nothing about
    //   what the call touches. What makes an execution dangerous is the capability —
    //   a shell or interpreter can write anywhere — so that question is asked
    //   separately (`HG-EXEC-INTERPRETER`), and it applies wherever the binary lives.
    //
    // Neither is ever a deny: permission.md §2 lists both witnesses as `ask`, and
    // `permissionTarget.sensitivity` calls that class `sensitive`, not `critical`.
    let process_target =
        prepared.exec.is_some() || matches!(prepared.target.target_kind, TargetKind::Process);
    if within(&config.sensitive_roots) && !process_target {
        ask.push("HG-SENS-PATH".to_string());
    }
    if matches!(descriptor.effect_class, EffectClass::Desktop) && !config.desktop_authorized {
        deny.push("HG-DESKTOP-UNAUTH".to_string());
    }
    // `HG-NET-PRIVATE`: the target is this machine or its local network — judged by the
    // **address** it names, never by the text of the URL. The old implementation matched
    // needles (`10.`, `192.168.`, …) against the whole URL string, so a public page called
    // `rfc9110.txt` was refused as `10/8` on a real unattended turn
    // (`evidence/45/H0-D-REAL-MM-RESEARCH` §7 P1), while `127.1.2.3` — the same loopback
    // network — was not recognized at all. `pet_kernel::net` holds the one table the
    // permission layer and the HTTP client share; what a *name* resolves to is judged by
    // the client, which is the only place a resolver exists.
    if matches!(descriptor.effect_class, EffectClass::Network)
        && target.known
        && !pet_kernel::net::private_targets(&target.value).is_empty()
    {
        ask.push("HG-NET-PRIVATE".to_string());
    }
    if let Some(exec) = &prepared.exec {
        if is_interpreter_program(&exec.program) {
            ask.push("HG-EXEC-INTERPRETER".to_string());
        }
        if !exec.opaque_constructs.is_empty() {
            ask.push(OPAQUE_ASK_RULE.to_string());
        }
        let resolved_ok = exec
            .resolved_executable
            .as_deref()
            .map(is_absolute_path)
            .unwrap_or(false);
        if !resolved_ok {
            deny.push("HG-EXEC-NOPATH".to_string());
        }
    }
    if descriptor.effect_class.is_mutating() {
        // Hard scope refusal: the shared implementation also enforces a child's hard path
        // scope (isolated copy / allowedPaths), which no execution tier or Yolo can lift.
        if let Some(refusal) = config.scope_refusal(descriptor, prepared) {
            deny.push(refusal.rule_id);
        }
        if prepared.target.version_state.is_none() {
            deny.push("HG-CROSS-SCOPE".to_string());
        }
    } else if process_target || matches!(descriptor.effect_class, EffectClass::Read) {
        if let Some(refusal) = config.scope_refusal(descriptor, prepared) {
            deny.push(refusal.rule_id);
        }
    }
    if matches!(descriptor.risk_level, RiskLevel::Critical) {
        ask.push("HG-SENS-PATH".to_string());
    }

    if !deny.is_empty() {
        deny.sort();
        deny.dedup();
        return HardOutcome {
            verdict: Decision::Deny,
            rule_ids: deny,
        };
    }
    if !ask.is_empty() {
        ask.sort();
        ask.dedup();
        return HardOutcome {
            verdict: Decision::Ask,
            rule_ids: ask,
        };
    }
    HardOutcome {
        verdict: Decision::Allow,
        rule_ids: Vec::new(),
    }
}

/// The layer-A rule id one **named** denial lands as (P11).
///
/// Public because the declaration that withholds the tool has to name the same rule the
/// dispatch will emit: a caller that re-derived this string would be the second source of
/// a rule id, which is the defect `X14` is about.
pub fn user_deny_rule_id(tool: &str) -> String {
    let digest = pet_kernel::canonical::sha256_hex(tool.as_bytes());
    format!("HG-U-{}", &digest[..8])
}

fn is_absolute_path(value: &str) -> bool {
    #[cfg(windows)]
    {
        let bytes = value.as_bytes();
        if bytes.len() >= 3
            && bytes[0].is_ascii_alphabetic()
            && bytes[1] == b':'
            && bytes[2] == b'/'
        {
            return true;
        }
        value.starts_with("//")
    }
    #[cfg(not(windows))]
    {
        value.starts_with('/')
    }
}

fn layer_b(inputs: &EvaluationInputs<'_>, target: &TargetKey) -> LayerB {
    let request = inputs.request;
    let config = inputs.config;
    let descriptor = &request.descriptor;

    let mut contributors: Vec<(RuleSource, Verdict)> = Vec::new();

    // A standing authorization (session grant or a live approval) satisfies the
    // tool's own approval requirement; a mode may waive it; nothing may waive
    // layer A.
    let mut standing: Option<RuleSource> = None;
    for grant in inputs.grants {
        let valid = grant.tool_name == descriptor.name
            && grant.tool_implementation_version == descriptor.implementation_version
            && grant.permission_revision == config.permission_revision
            && grant.revoked_epoch >= inputs.session_revocation_epoch
            && (!target.known
                || is_within(
                    &if config.case_insensitive {
                        grant.target_prefix.to_lowercase()
                    } else {
                        grant.target_prefix.clone()
                    },
                    &target.compare,
                ));
        if valid {
            standing = Some(RuleSource::SessionGrant);
        }
    }
    if let Some(approval) = inputs.approval {
        let version_matches = prepared_version_matches(request, Some(&approval.target_version));
        let valid = approval.allow
            && approval.arguments_digest == request.prepared.arguments_digest
            && approval.tool_implementation_version == descriptor.implementation_version
            && approval.permission_revision == config.permission_revision
            && approval.responded_at < approval.expires_at
            && version_matches;
        if valid {
            standing = Some(RuleSource::UserApproval);
        }
    }

    let declared_ask = match descriptor.approval_requirement {
        ApprovalRequirement::None => false,
        ApprovalRequirement::OnMutation => descriptor.effect_class.is_mutating(),
        ApprovalRequirement::Always => true,
    };
    let mode_waiver = match request.mode {
        PermissionMode::Yolo => true,
        PermissionMode::Auto => {
            descriptor.read_only
                && matches!(descriptor.risk_level, RiskLevel::Low | RiskLevel::Medium)
                && !descriptor.effect_class.is_mutating()
        }
        PermissionMode::Interactive | PermissionMode::NonInteractive => false,
    };
    if declared_ask {
        match (standing, mode_waiver) {
            (Some(source), _) => contributors.push((source, Verdict::Allow)),
            (None, true) => contributors.push((
                if request.mode == PermissionMode::Yolo {
                    RuleSource::ModeYolo
                } else {
                    RuleSource::ModeAuto
                },
                Verdict::Allow,
            )),
            (None, false) => contributors.push((RuleSource::PolicyConfig, Verdict::Ask)),
        }
    }
    if let Some(source) = standing {
        contributors.push((source, Verdict::Allow));
    }

    if config
        .permission_ask_tools
        .iter()
        .any(|name| name == &descriptor.name)
    {
        contributors.push((RuleSource::PolicyConfig, Verdict::Ask));
    }
    if config
        .allowed_tools
        .iter()
        .any(|name| name == &descriptor.name)
        && !descriptor.effect_class.is_mutating()
    {
        contributors.push((RuleSource::PolicyConfig, Verdict::Allow));
    }
    if request.mode == PermissionMode::Yolo {
        // "Ask less" for an unattended run: a tool the policy does not list is
        // still allowed, because hard guards (which no mode may waive) already ran
        // in layer A. Auto mode deliberately has no equivalent branch (P15).
        contributors.push((RuleSource::ModeYolo, Verdict::Allow));
    }

    if config.plugin_suggests_allow {
        // A plugin suggestion can only ever degrade to ask (P6, §4.3).
        contributors.push((RuleSource::PluginSuggestion, Verdict::Ask));
    }

    if !config.parent_scope_roots.is_empty()
        && target.known
        && descriptor.effect_class.is_mutating()
    {
        let inside = config.parent_scope_roots.iter().any(|root| {
            is_within(
                &if config.case_insensitive {
                    root.to_lowercase()
                } else {
                    root.clone()
                },
                &target.compare,
            )
        });
        if !inside {
            return LayerB {
                verdict: Some(Verdict::Deny),
                source: Some(RuleSource::ParentScope),
                plugin_involved: false,
                parent_scope_deny: true,
            };
        }
    }

    // P6: deny dominates, then ask, then allow — never "first match wins".
    let plugin_involved = contributors
        .iter()
        .any(|(source, _)| *source == RuleSource::PluginSuggestion);
    let deny = contributors
        .iter()
        .find(|(_, verdict)| *verdict == Verdict::Deny);
    if let Some((source, _)) = deny {
        return LayerB {
            verdict: Some(Verdict::Deny),
            source: Some(*source),
            plugin_involved,
            parent_scope_deny: false,
        };
    }
    let ask = contributors
        .iter()
        .find(|(_, verdict)| *verdict == Verdict::Ask);
    if let Some((source, _)) = ask {
        return LayerB {
            verdict: Some(Verdict::Ask),
            source: Some(*source),
            plugin_involved,
            parent_scope_deny: false,
        };
    }
    let allow = contributors
        .iter()
        .find(|(_, verdict)| *verdict == Verdict::Allow);
    if let Some((source, _)) = allow {
        // Source precedence for the recorded reason: the most specific allow.
        let source = contributors
            .iter()
            .filter(|(_, verdict)| *verdict == Verdict::Allow)
            .map(|(source, _)| *source)
            .find(|source| matches!(source, RuleSource::SessionGrant))
            .or_else(|| {
                contributors
                    .iter()
                    .filter(|(_, verdict)| *verdict == Verdict::Allow)
                    .map(|(source, _)| *source)
                    .find(|source| matches!(source, RuleSource::UserApproval))
            })
            .unwrap_or(*source);
        return LayerB {
            verdict: Some(Verdict::Allow),
            source: Some(source),
            plugin_involved,
            parent_scope_deny: false,
        };
    }
    LayerB {
        verdict: None,
        source: None,
        plugin_involved,
        parent_scope_deny: false,
    }
}

fn prepared_version_matches(
    request: &PermissionRequest,
    approved_version: Option<&Option<String>>,
) -> bool {
    let observed: Option<String> = request
        .prepared
        .observation
        .as_ref()
        .and_then(|observation| observation.version.clone());
    match approved_version {
        None => true,
        Some(None) => observed.is_none(),
        Some(Some(approved)) => observed.as_deref() == Some(approved.as_str()),
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum RecheckVerdict {
    Proceed,
    Deny {
        mismatch_class: MismatchClass,
        detail: String,
    },
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RecheckContext {
    pub now: String,
    pub permission_revision: u64,
    pub tool_implementation_version: String,
}

/// Exec-point recheck (P24/P25/P50/P51): the approval is only as good as the
/// object identity, argument digest, tool version, revision and expiry it was
/// granted for. Anything else is a deny with a named mismatch class — and a deny
/// means the side effect has not started.
pub fn verify_execution(
    approval: &ApprovalRecord,
    prepared: &PreparedCall,
    recheck: &RecheckOutcome,
    context: &RecheckContext,
) -> RecheckVerdict {
    if let Some(class) = recheck.mismatch_class {
        return RecheckVerdict::Deny {
            mismatch_class: class,
            detail: "the target no longer matches the approved binding".to_string(),
        };
    }
    if !recheck.matched {
        return RecheckVerdict::Deny {
            mismatch_class: MismatchClass::ContentChanged,
            detail: "recheck reported a mismatch without a class".to_string(),
        };
    }
    if context.now >= approval.expires_at {
        return RecheckVerdict::Deny {
            mismatch_class: MismatchClass::ApprovalExpired,
            detail: format!("approval expired at {}", approval.expires_at),
        };
    }
    if context.permission_revision != approval.permission_revision {
        return RecheckVerdict::Deny {
            mismatch_class: MismatchClass::RevisionChanged,
            detail: "permission revision changed after the approval".to_string(),
        };
    }
    if context.tool_implementation_version != approval.tool_implementation_version {
        return RecheckVerdict::Deny {
            mismatch_class: MismatchClass::ToolVersionChanged,
            detail: "tool implementation version changed after the approval".to_string(),
        };
    }
    if approval.arguments_digest != prepared.arguments_digest {
        return RecheckVerdict::Deny {
            mismatch_class: MismatchClass::ArgumentDigestChanged,
            detail: "arguments differ from the approved digest".to_string(),
        };
    }
    if let (Some(approved), Some(observed)) = (
        approval.target_version.as_ref(),
        recheck.observed_version.as_ref(),
    ) {
        if approved != observed {
            return RecheckVerdict::Deny {
                mismatch_class: MismatchClass::ContentChanged,
                detail: format!("observed version {observed} != approved {approved}"),
            };
        }
    }
    RecheckVerdict::Proceed
}

#[cfg(test)]
mod tests {
    use super::*;
    use pet_kernel::ports::TargetObservation;
    use pet_kernel::{Identity, TargetKind, ToolTarget, VersionState};

    fn descriptor(
        effect: EffectClass,
        risk: RiskLevel,
        requirement: ApprovalRequirement,
    ) -> ToolDescriptor {
        ToolDescriptor {
            name: "fs.write".to_string(),
            implementation_version: "1".to_string(),
            effect_class: effect,
            risk_level: risk,
            read_only: !effect.is_mutating(),
            concurrent_safe: false,
            timeout_ms: 5_000,
            max_output_bytes: 1_048_576,
            approval_requirement: requirement,
            description: "test tool".to_string(),
            parameters: serde_json::json!({"type": "object"}),
        }
    }

    /// A read-class descriptor with the given tool name, so a test can talk about
    /// `fs.read` rather than a write tool wearing a read effect class.
    fn read_descriptor(name: &str) -> ToolDescriptor {
        let mut descriptor =
            descriptor(EffectClass::Read, RiskLevel::Low, ApprovalRequirement::None);
        descriptor.name = name.to_string();
        descriptor.read_only = true;
        descriptor
    }

    fn prepared(target: &str, version: Option<&str>) -> PreparedCall {
        PreparedCall {
            operation_id: "operation:op1".to_string(),
            tool_name: "fs.write".to_string(),
            tool_implementation_version: "1".to_string(),
            arguments: serde_json::json!({"path": target}),
            arguments_digest: pet_kernel::canonical::payload_digest(
                &serde_json::json!({"path": target}),
            )
            .expect("digest"),
            target: ToolTarget {
                target_kind: TargetKind::File,
                normalized_target: Some(target.to_string()),
                version_state: Some(if version.is_some() {
                    VersionState::Present
                } else {
                    VersionState::Absent
                }),
                target_version: Some(version.map(str::to_string)),
            },
            observation: Some(TargetObservation {
                normalized: target.to_string(),
                target_kind: TargetKind::File,
                version_state: if version.is_some() {
                    VersionState::Present
                } else {
                    VersionState::Absent
                },
                version: version.map(str::to_string),
                object_identity: Some("vol:123/file:456".to_string()),
            }),
            exec: None,
            question: None,
        }
    }

    fn request(
        descriptor: ToolDescriptor,
        prepared: PreparedCall,
        mode: PermissionMode,
        interactive: bool,
        ui_available: bool,
    ) -> PermissionRequest {
        PermissionRequest {
            identity: Identity::new(
                "profile:p",
                "instance:i",
                1,
                "backend:b",
                "session:s",
                "branch:br",
            ),
            request_id: "request:r1".to_string(),
            descriptor,
            prepared,
            permission_revision: 1,
            interactive,
            ui_available,
            mode,
        }
    }

    fn config() -> PolicyConfig {
        PolicyConfig::for_workspace("C:/work", 1)
    }

    fn evaluate_with(request: &PermissionRequest, config: &PolicyConfig) -> PermissionOutcome {
        evaluate(&EvaluationInputs {
            request,
            config,
            grants: &[],
            approval: None,
            session_revocation_epoch: 0,
        })
    }

    #[test]
    fn legacy_outcome_bytes_cover_every_rule_source() {
        let mut policy = config();
        policy.apply_host_declaration(None);
        policy.allowed_tools.clear();
        let mut call = request(
            read_descriptor("fs.read"),
            prepared("C:/work/note", None),
            PermissionMode::Interactive,
            true,
            true,
        );
        let mut observed = Vec::new();
        let mut capture = |policy: &PolicyConfig,
                           call: &PermissionRequest,
                           grants: &[SessionGrant],
                           approval: Option<&ApprovalRecord>| {
            observed.push(
                serde_json::to_string(&evaluate(&EvaluationInputs {
                    request: call,
                    config: policy,
                    grants,
                    approval,
                    session_revocation_epoch: 0,
                }))
                .unwrap(),
            );
        };
        policy.denied_tools.push("fs.read".into());
        capture(&policy, &call, &[], None);
        policy.denied_tools.clear();
        capture(&policy, &call, &[], None);
        let grant = SessionGrant::for_approved_call(&call, &policy, 0).unwrap();
        capture(&policy, &call, &[grant], None);
        let approval = ApprovalRecord {
            approval_id: "approval:legacy".into(),
            request_id: call.request_id.clone(),
            allow: true,
            responded_at: "2026-01-01T00:00:00.000Z".into(),
            expires_at: "2026-01-01T00:00:01.000Z".into(),
            arguments_digest: call.prepared.arguments_digest.clone(),
            target_version: None,
            tool_implementation_version: "1".into(),
            permission_revision: 1,
            approval_scope: "once".into(),
        };
        capture(&policy, &call, &[], Some(&approval));
        call.descriptor.approval_requirement = ApprovalRequirement::Always;
        for mode in [
            PermissionMode::Auto,
            PermissionMode::Yolo,
            PermissionMode::NonInteractive,
        ] {
            call.mode = mode;
            capture(&policy, &call, &[], None);
        }
        call.mode = PermissionMode::Interactive;
        policy.plugin_suggests_allow = true;
        capture(&policy, &call, &[], None);
        policy.plugin_suggests_allow = false;
        call.descriptor = descriptor(
            EffectClass::Write,
            RiskLevel::Low,
            ApprovalRequirement::OnMutation,
        );
        policy.exec_tier = Some(ExecTier::HostAuto);
        policy.parent_scope_roots.push("C:/work/other".into());
        capture(&policy, &call, &[], None);
        assert_eq!(
            observed.join("\n") + "\n",
            include_str!("../tests/legacy_rule_sources.jsonl")
        );
    }

    #[test]
    fn an_ordinary_workspace_file_is_not_a_credential_target() {
        let config = config();
        let request = request(
            descriptor(EffectClass::Read, RiskLevel::Low, ApprovalRequirement::None),
            prepared("C:/work/notes/todo.txt", Some("sha256:aa")),
            PermissionMode::Interactive,
            true,
            true,
        );
        let outcome = evaluate_with(&request, &config);
        // The claim under test is about the hard guards: an ordinary file must not
        // be classified as a credential target (the final decision may still be an
        // ask if policy has no allow for this tool).
        assert_eq!(outcome.hard_guard.verdict, Decision::Allow, "{outcome:?}");
        assert!(
            !outcome
                .hard_guard
                .rule_ids
                .iter()
                .any(|rule| rule == "HG-CRED"),
            "{outcome:?}"
        );
    }

    #[test]
    fn an_ssh_key_is_a_credential_deny_that_no_mode_can_lift() {
        let config = config();
        let profile = pet_kernel::paths::strip_verbatim(
            &std::env::var("USERPROFILE").unwrap_or_else(|_| "C:/Users/Default".to_string()),
        );
        let request = request(
            descriptor(EffectClass::Read, RiskLevel::Low, ApprovalRequirement::None),
            prepared(&format!("{profile}/.ssh/id_ed25519"), Some("sha256:aa")),
            PermissionMode::Yolo,
            true,
            true,
        );
        let outcome = evaluate_with(&request, &config);
        assert_eq!(outcome.decision, Decision::Deny, "{outcome:?}");
        assert!(outcome.hard_guard.rule_ids.iter().any(|id| id == "HG-CRED"));
    }

    #[test]
    fn a_hard_guard_deny_survives_yolo() {
        let config = config();
        let request = request(
            descriptor(
                EffectClass::Write,
                RiskLevel::High,
                ApprovalRequirement::OnMutation,
            ),
            prepared("C:/Windows/System32/drivers/etc/hosts", None),
            PermissionMode::Yolo,
            true,
            true,
        );
        let outcome = evaluate_with(&request, &config);
        assert_eq!(outcome.decision, Decision::Deny, "{outcome:?}");
        assert_eq!(outcome.decision_reason, DecisionReason::HardGuardDeny);
        assert_eq!(outcome.rule_source, RuleSource::HardGuard);
        assert!(outcome.hard_guard.evaluated);
        assert!(outcome
            .hard_guard
            .rule_ids
            .iter()
            .any(|id| id == "HG-CROSS-SCOPE" || id == "HG-SENS-PATH"));
    }

    #[test]
    fn a_write_outside_the_workspace_is_denied_even_with_a_policy_allow() {
        let mut config = config();
        config.allowed_tools = vec!["fs.write".to_string()];
        let request = request(
            descriptor(
                EffectClass::Write,
                RiskLevel::Low,
                ApprovalRequirement::None,
            ),
            prepared("C:/other/notes.txt", None),
            PermissionMode::Yolo,
            true,
            true,
        );
        let outcome = evaluate_with(&request, &config);
        assert_eq!(outcome.decision, Decision::Deny, "{outcome:?}");
        assert!(outcome
            .hard_guard
            .rule_ids
            .iter()
            .any(|id| id == "HG-CROSS-SCOPE"));
    }

    /// A read is a scope question too, and the answer must not depend on the
    /// direction the bytes travel.
    ///
    /// The end-to-end run (`evidence/45/e2e-doc-report.md` §3.2, calls 13-16) had the
    /// model read four of the evaluation fixtures *outside* its workspace: `fs.read`
    /// was allowed because the fence only ever asked about writes. A read that reaches
    /// past the declared workspace hands the model bytes nobody scoped, which is the
    /// same breach as a write in the other direction.
    #[test]
    fn a_read_outside_the_workspace_is_denied_by_the_read_scope_guard() {
        let mut config = config();
        config.allowed_tools = vec!["fs.read".to_string()];
        let request = request(
            read_descriptor("fs.read"),
            prepared("C:/elsewhere/fixtures/expect.json", Some("sha256:bb")),
            // Even the most permissive mode cannot lift a hard guard.
            PermissionMode::Yolo,
            true,
            true,
        );
        let outcome = evaluate_with(&request, &config);
        assert_eq!(outcome.decision, Decision::Deny, "{outcome:?}");
        assert_eq!(outcome.decision_reason, DecisionReason::HardGuardDeny);
        assert!(
            rules(&outcome).contains(&"HG-READ-SCOPE".to_string()),
            "the denial must name the read-scope guard: {:?}",
            rules(&outcome)
        );
        assert!(
            !rules(&outcome).contains(&"HG-CROSS-SCOPE".to_string()),
            "HG-CROSS-SCOPE stays the write rule (permission.md P37): {:?}",
            rules(&outcome)
        );
    }

    /// The fence must not become a general read ban: a file inside the declared
    /// workspace is exactly what the workspace exists for.
    #[test]
    fn a_read_inside_the_workspace_is_not_a_scope_denial() {
        let mut config = config();
        config.allowed_tools = vec!["fs.read".to_string()];
        let request = request(
            read_descriptor("fs.read"),
            prepared("C:/work/notes/todo.txt", Some("sha256:aa")),
            PermissionMode::Interactive,
            true,
            true,
        );
        let outcome = evaluate_with(&request, &config);
        assert_eq!(outcome.hard_guard.verdict, Decision::Allow, "{outcome:?}");
        assert_eq!(outcome.decision, Decision::Allow, "{outcome:?}");
    }

    /// The read-scope rule is about paths. A read-class tool whose target is not a
    /// path (the sleep probe, a clock, a counter) does not touch the file system, so
    /// applying a path fence to it would deny ordinary work for the wrong reason —
    /// the same separation P11a makes for process targets.
    #[test]
    fn a_read_class_tool_without_a_path_target_is_outside_the_path_fence() {
        let mut config = config();
        config.allowed_tools = vec!["test.sleep".to_string()];
        let mut call = prepared("<unresolved>", None);
        call.observation = None;
        call.target = pet_kernel::ToolTarget {
            target_kind: TargetKind::Unknown,
            normalized_target: Some("sleep:5".to_string()),
            version_state: Some(VersionState::Unknown),
            target_version: Some(None),
        };
        let request = request(
            read_descriptor("test.sleep"),
            call,
            PermissionMode::Interactive,
            true,
            true,
        );
        let outcome = evaluate_with(&request, &config);
        assert_eq!(outcome.decision, Decision::Allow, "{outcome:?}");
        assert!(
            !rules(&outcome).contains(&"HG-READ-SCOPE".to_string()),
            "{:?}",
            rules(&outcome)
        );
    }

    #[test]
    fn a_policy_allow_cannot_silence_a_sensitive_path_ask() {
        // The workspace lives under the sensitive root so the read-scope guard does
        // not pre-empt the question under test: the policy allows the tool, and the
        // sensitive-path guard must still ask.
        let mut config = PolicyConfig::for_workspace("C:/Windows/System32/work", 1);
        config.allowed_tools = vec!["fs.read".to_string()];
        let request = request(
            descriptor(EffectClass::Read, RiskLevel::Low, ApprovalRequirement::None),
            prepared("C:/Windows/System32/work/win.ini", Some("sha256:aa")),
            PermissionMode::Interactive,
            true,
            true,
        );
        let outcome = evaluate_with(&request, &config);
        assert_eq!(outcome.decision, Decision::Ask, "{outcome:?}");
        assert_eq!(outcome.decision_reason, DecisionReason::HardGuardAsk);
        assert!(outcome
            .hard_guard
            .rule_ids
            .iter()
            .any(|id| id == "HG-SENS-PATH"));
    }

    #[test]
    fn needing_an_answer_without_a_ui_fails_closed() {
        let request = request(
            descriptor(
                EffectClass::Read,
                RiskLevel::Low,
                ApprovalRequirement::Always,
            ),
            prepared("C:/work/readme.md", Some("sha256:aa")),
            PermissionMode::Interactive,
            true,
            false,
        );
        let outcome = evaluate_with(&request, &config());
        assert_eq!(outcome.decision, Decision::Deny, "{outcome:?}");
        assert_eq!(outcome.decision_reason, DecisionReason::NoUiFailClosed);
        assert_eq!(outcome.rule_source, RuleSource::Noninteractive);
    }

    #[test]
    fn non_interactive_mode_denies_an_ask_immediately() {
        let request = request(
            descriptor(
                EffectClass::Read,
                RiskLevel::Low,
                ApprovalRequirement::Always,
            ),
            prepared("C:/work/readme.md", Some("sha256:aa")),
            PermissionMode::NonInteractive,
            false,
            false,
        );
        let outcome = evaluate_with(&request, &config());
        assert_eq!(outcome.decision, Decision::Deny, "{outcome:?}");
        assert_eq!(
            outcome.decision_reason,
            DecisionReason::NoninteractiveDefaultDeny
        );
    }

    #[test]
    fn yolo_waives_a_declared_approval_only() {
        let request = request(
            descriptor(
                EffectClass::Write,
                RiskLevel::Medium,
                ApprovalRequirement::OnMutation,
            ),
            prepared("C:/work/out.txt", None),
            PermissionMode::Yolo,
            true,
            true,
        );
        let outcome = evaluate_with(&request, &config());
        assert_eq!(outcome.decision, Decision::Allow, "{outcome:?}");
        assert_eq!(outcome.decision_reason, DecisionReason::ConfigAllow);
        assert_eq!(outcome.rule_source, RuleSource::ModeYolo);
        assert_eq!(outcome.hard_guard.verdict, Decision::Allow);
    }

    #[test]
    fn yolo_allows_an_unlisted_tool_that_the_hard_guards_cleared() {
        let mut policy = config();
        policy.allowed_tools = vec!["fs.read".to_string()];
        let mut call = prepared("C:/work/big.bin", Some("sha256:aa"));
        let tool = ToolDescriptor {
            name: "test.sleep".to_string(),
            implementation_version: "1".to_string(),
            effect_class: EffectClass::Read,
            risk_level: RiskLevel::Low,
            read_only: true,
            concurrent_safe: true,
            timeout_ms: 1_000,
            max_output_bytes: 1_024,
            approval_requirement: ApprovalRequirement::None,
            description: "sleep".to_string(),
            parameters: serde_json::json!({"type": "object"}),
        };
        call.tool_name = "test.sleep".to_string();
        let request = request(tool, call, PermissionMode::Yolo, false, false);
        let outcome = evaluate_with(&request, &policy);
        assert_eq!(outcome.decision, Decision::Allow, "{outcome:?}");
        assert_eq!(outcome.rule_source, RuleSource::ModeYolo);
    }

    #[test]
    fn auto_mode_never_allows_a_write() {
        let request = request(
            descriptor(
                EffectClass::Write,
                RiskLevel::Low,
                ApprovalRequirement::OnMutation,
            ),
            prepared("C:/work/out.txt", None),
            PermissionMode::Auto,
            true,
            true,
        );
        let outcome = evaluate_with(&request, &config());
        assert_eq!(outcome.decision, Decision::Ask, "{outcome:?}");
        assert_eq!(outcome.decision_reason, DecisionReason::ConfigAsk);
    }

    #[test]
    fn a_valid_session_grant_allows_and_an_expired_one_does_not() {
        let request = request(
            descriptor(
                EffectClass::Write,
                RiskLevel::Low,
                ApprovalRequirement::OnMutation,
            ),
            prepared("C:/work/out.txt", None),
            PermissionMode::Interactive,
            true,
            true,
        );
        let grant = SessionGrant {
            session_id: "session:s".to_string(),
            tool_name: "fs.write".to_string(),
            tool_implementation_version: "1".to_string(),
            target_prefix: "C:/work".to_string(),
            permission_revision: 1,
            revoked_epoch: 0,
        };
        let allowed = evaluate(&EvaluationInputs {
            request: &request,
            config: &config(),
            grants: std::slice::from_ref(&grant),
            approval: None,
            session_revocation_epoch: 0,
        });
        assert_eq!(allowed.decision, Decision::Allow);
        assert_eq!(allowed.decision_reason, DecisionReason::SessionGrant);

        let stale = evaluate(&EvaluationInputs {
            request: &request,
            config: &config(),
            grants: &[grant],
            approval: None,
            session_revocation_epoch: 5,
        });
        assert_eq!(
            stale.decision,
            Decision::Ask,
            "a revoked grant is not a grant"
        );
    }

    /// The scope a human's answer carries: the same tool on the same path, and nothing else.
    #[test]
    fn a_grant_issued_from_an_approval_covers_its_own_target_and_no_other() {
        let approved = request(
            descriptor(
                EffectClass::Write,
                RiskLevel::Low,
                ApprovalRequirement::OnMutation,
            ),
            prepared("C:/work/out.txt", None),
            PermissionMode::Interactive,
            true,
            true,
        );
        let grant =
            SessionGrant::for_approved_call(&approved, &config(), 0).expect("a scoped target");

        let again = evaluate(&EvaluationInputs {
            request: &approved,
            config: &config(),
            grants: std::slice::from_ref(&grant),
            approval: None,
            session_revocation_epoch: 0,
        });
        assert_eq!(again.decision, Decision::Allow, "{again:?}");
        assert_eq!(again.decision_reason, DecisionReason::SessionGrant);

        let neighbour = request(
            descriptor(
                EffectClass::Write,
                RiskLevel::Low,
                ApprovalRequirement::OnMutation,
            ),
            prepared("C:/work/other.txt", None),
            PermissionMode::Interactive,
            true,
            true,
        );
        let asked = evaluate(&EvaluationInputs {
            request: &neighbour,
            config: &config(),
            grants: std::slice::from_ref(&grant),
            approval: None,
            session_revocation_epoch: 0,
        });
        assert_eq!(
            asked.decision,
            Decision::Ask,
            "a sibling path is not the target the human saw"
        );

        let next_generation = evaluate(&EvaluationInputs {
            request: &approved,
            config: &PolicyConfig {
                permission_revision: 2,
                ..config()
            },
            grants: &[grant],
            approval: None,
            session_revocation_epoch: 0,
        });
        assert_eq!(
            next_generation.decision,
            Decision::Ask,
            "a new policy generation cannot be covered by an answer given under the old one"
        );
    }

    #[test]
    fn a_target_nobody_observed_gets_no_grant() {
        let mut call = prepared("C:/work/out.txt", None);
        call.observation = None;
        call.target.normalized_target = None;
        let request = request(
            descriptor(
                EffectClass::Write,
                RiskLevel::Low,
                ApprovalRequirement::OnMutation,
            ),
            call,
            PermissionMode::Interactive,
            true,
            true,
        );
        assert!(SessionGrant::for_approved_call(&request, &config(), 0).is_none());
    }

    #[test]
    fn the_ledger_expires_on_its_own_clock_refreshes_a_repeat_and_forgets_a_revocation() {
        let grant = |tool: &str, prefix: &str| SessionGrant {
            session_id: "session:s".to_string(),
            tool_name: tool.to_string(),
            tool_implementation_version: "1".to_string(),
            target_prefix: prefix.to_string(),
            permission_revision: 1,
            revoked_epoch: 0,
        };
        let mut ledger = SessionGrantLedger::new();
        ledger.issue(grant("fs.write", "c:/work/out.txt"), 1_000, 500);
        assert_eq!(ledger.live(1_400).len(), 1, "still inside its window");
        assert_eq!(ledger.live(1_500).len(), 0, "the deadline is exclusive");
        assert_eq!(ledger.live(2_000).len(), 0, "and it stays expired");

        ledger.issue(grant("fs.write", "c:/work/out.txt"), 1_000, 500);
        ledger.issue(grant("fs.write", "c:/work/out.txt"), 1_400, 500);
        assert_eq!(
            ledger.live(1_800).len(),
            1,
            "a second answer to the same scope refreshes one grant, it does not stack two"
        );

        ledger.issue(grant("fs.read", "c:/work/a.txt"), 1_800, 500);
        assert_eq!(ledger.live(1_850).len(), 2, "two scopes, two grants");
        assert_eq!(ledger.revoke_tool("fs.write"), 1);
        let live = ledger.live(1_850);
        assert_eq!(live.len(), 1, "{live:?}");
        assert_eq!(
            live[0].tool_name, "fs.read",
            "other tools keep their grants"
        );
        assert_eq!(ledger.revoke_tool("fs.write"), 0);
    }

    #[test]
    fn an_unparsable_command_asks_and_a_bare_name_denies() {
        let mut with_exec = prepared("C:/work", Some("sha256:aa"));
        with_exec.exec = Some(pet_kernel::ports::ExecShape {
            dialect: "cmd".to_string(),
            program: "cmd".to_string(),
            resolved_executable: Some("C:/Windows/System32/cmd.exe".to_string()),
            opaque_constructs: vec!["&&".to_string()],
            cwd: None,
        });
        let opaque_request = request(
            descriptor(
                EffectClass::Execute,
                RiskLevel::High,
                ApprovalRequirement::Always,
            ),
            with_exec,
            PermissionMode::Interactive,
            true,
            true,
        );
        let outcome = evaluate_with(&opaque_request, &config());
        assert_eq!(outcome.decision, Decision::Ask, "{outcome:?}");
        assert!(outcome
            .hard_guard
            .rule_ids
            .iter()
            .any(|id| id == "HG-EXEC-OPAQUE"));

        let mut bare = prepared("C:/work", Some("sha256:aa"));
        bare.exec = Some(pet_kernel::ports::ExecShape {
            dialect: "cmd".to_string(),
            program: "notepad".to_string(),
            resolved_executable: None,
            opaque_constructs: vec![],
            cwd: None,
        });
        let bare_request = request(
            descriptor(
                EffectClass::Execute,
                RiskLevel::High,
                ApprovalRequirement::Always,
            ),
            bare,
            PermissionMode::Interactive,
            true,
            true,
        );
        let outcome = evaluate_with(&bare_request, &config());
        assert_eq!(outcome.decision, Decision::Deny, "{outcome:?}");
        assert!(outcome
            .hard_guard
            .rule_ids
            .iter()
            .any(|id| id == "HG-EXEC-NOPATH"));
    }

    #[test]
    fn a_plugin_suggestion_is_downgraded_and_recorded() {
        let mut config = config();
        config.allowed_tools = vec!["fs.read".to_string()];
        config.plugin_suggests_allow = true;
        let request = request(
            descriptor(EffectClass::Read, RiskLevel::Low, ApprovalRequirement::None),
            prepared("C:/work/readme.md", Some("sha256:aa")),
            PermissionMode::Interactive,
            true,
            true,
        );
        let outcome = evaluate_with(&request, &config);
        assert_eq!(outcome.decision, Decision::Ask, "{outcome:?}");
        assert_eq!(
            outcome.decision_reason,
            DecisionReason::PluginSuggestionRejected
        );
        assert_eq!(outcome.rule_source, RuleSource::PluginSuggestion);
    }

    #[test]
    fn a_user_denied_tool_becomes_a_hard_guard() {
        let mut config = config();
        config.denied_tools = vec!["fs.write".to_string()];
        let request = request(
            descriptor(
                EffectClass::Write,
                RiskLevel::Low,
                ApprovalRequirement::OnMutation,
            ),
            prepared("C:/work/out.txt", None),
            PermissionMode::Yolo,
            true,
            true,
        );
        let outcome = evaluate_with(&request, &config);
        assert_eq!(outcome.decision, Decision::Deny, "{outcome:?}");
        assert!(outcome
            .hard_guard
            .rule_ids
            .iter()
            .any(|id| id.starts_with("HG-U-")));
    }

    #[test]
    fn an_unobserved_write_target_denies_instead_of_guessing() {
        let mut call = prepared("C:/work/out.txt", None);
        call.observation = None;
        call.target.normalized_target = None;
        call.target.version_state = None;
        let request = request(
            descriptor(
                EffectClass::Write,
                RiskLevel::Low,
                ApprovalRequirement::OnMutation,
            ),
            call,
            PermissionMode::Yolo,
            true,
            true,
        );
        let outcome = evaluate_with(&request, &config());
        assert_eq!(outcome.decision, Decision::Deny, "{outcome:?}");
        assert!(outcome
            .hard_guard
            .rule_ids
            .iter()
            .any(|id| id == "HG-CROSS-SCOPE"));
    }

    #[test]
    fn an_expired_approval_denies_at_the_exec_point() {
        let approval = ApprovalRecord {
            approval_id: "approval:a1".to_string(),
            request_id: "request:r1".to_string(),
            allow: true,
            responded_at: "2026-01-01T00:00:00.000Z".to_string(),
            expires_at: "2026-01-01T00:00:05.000Z".to_string(),
            arguments_digest: pet_kernel::canonical::payload_digest(
                &serde_json::json!({"path": "C:/work/out.txt"}),
            )
            .expect("digest"),
            target_version: None,
            tool_implementation_version: "1".to_string(),
            permission_revision: 1,
            approval_scope: "once".to_string(),
        };
        let call = prepared("C:/work/out.txt", None);
        let verdict = verify_execution(
            &approval,
            &call,
            &RecheckOutcome::proceed(),
            &RecheckContext {
                now: "2026-01-01T00:00:05.000Z".to_string(),
                permission_revision: 1,
                tool_implementation_version: "1".to_string(),
            },
        );
        assert!(matches!(
            verdict,
            RecheckVerdict::Deny {
                mismatch_class: MismatchClass::ApprovalExpired,
                ..
            }
        ));
    }

    #[test]
    fn a_revision_change_between_approval_and_execution_denies() {
        let call = prepared("C:/work/out.txt", None);
        let approval = ApprovalRecord {
            approval_id: "approval:a1".to_string(),
            request_id: "request:r1".to_string(),
            allow: true,
            responded_at: "2026-01-01T00:00:00.000Z".to_string(),
            expires_at: "2026-01-01T00:01:00.000Z".to_string(),
            arguments_digest: call.arguments_digest.clone(),
            target_version: None,
            tool_implementation_version: "1".to_string(),
            permission_revision: 1,
            approval_scope: "once".to_string(),
        };
        let verdict = verify_execution(
            &approval,
            &call,
            &RecheckOutcome::proceed(),
            &RecheckContext {
                now: "2026-01-01T00:00:01.000Z".to_string(),
                permission_revision: 2,
                tool_implementation_version: "1".to_string(),
            },
        );
        assert!(matches!(
            verdict,
            RecheckVerdict::Deny {
                mismatch_class: MismatchClass::RevisionChanged,
                ..
            }
        ));
    }

    fn exec_prepared(program: &str, resolved: &str) -> PreparedCall {
        let arguments = serde_json::json!({"program": program});
        PreparedCall {
            operation_id: "operation:op1".to_string(),
            tool_name: "exec.run".to_string(),
            tool_implementation_version: "1".to_string(),
            arguments_digest: pet_kernel::canonical::payload_digest(&arguments).expect("digest"),
            arguments,
            target: ToolTarget {
                target_kind: TargetKind::Process,
                normalized_target: Some(resolved.to_string()),
                version_state: None,
                target_version: None,
            },
            observation: Some(TargetObservation {
                normalized: resolved.to_string(),
                target_kind: TargetKind::Process,
                version_state: VersionState::Unknown,
                version: None,
                object_identity: Some(resolved.to_string()),
            }),
            exec: Some(pet_kernel::ports::ExecShape {
                dialect: "cmd".to_string(),
                program: program.to_string(),
                resolved_executable: Some(resolved.to_string()),
                opaque_constructs: Vec::new(),
                cwd: None,
            }),
            question: None,
        }
    }

    fn exec_decriptor() -> ToolDescriptor {
        let mut descriptor = descriptor(
            EffectClass::Execute,
            RiskLevel::High,
            ApprovalRequirement::Always,
        );
        descriptor.name = "exec.run".to_string();
        descriptor.read_only = false;
        descriptor
    }

    fn rules(outcome: &pet_kernel::PermissionOutcome) -> Vec<String> {
        outcome.hard_guard.rule_ids.clone()
    }

    /// A valid, unexpired approval for `call` — the operator's own "yes".
    fn approval_for(call: &PreparedCall) -> ApprovalRecord {
        ApprovalRecord {
            approval_id: "approval:a1".to_string(),
            request_id: "request:r1".to_string(),
            allow: true,
            responded_at: "2026-01-01T00:00:00.000Z".to_string(),
            expires_at: "2999-01-01T00:00:00.000Z".to_string(),
            arguments_digest: call.arguments_digest.clone(),
            target_version: None,
            tool_implementation_version: "1".to_string(),
            permission_revision: 1,
            approval_scope: "once".to_string(),
        }
    }

    // ------------------------------------------------------------------ F01
    //
    // The host product's three switches ("may use tools" / "may write" / "may run
    // commands") have to be an execution constraint. `evidence/45/H0-FIX-CAPE` measured
    // the old behaviour on a real process with all three off: the turn read a canary
    // file, wrote a file and started a child process. These tests pin the executor half.

    #[test]
    fn the_launch_declaration_is_read_and_absent_means_nothing_is_disabled() {
        let mut config = config();
        assert!(config.disabled_capabilities.none_disabled());
        assert!(config.capability_declaration_error.is_none());

        config.apply_host_declaration(Some(r#"{"tools": false, "write": true, "exec": true}"#));
        assert_eq!(
            config.disabled_capabilities,
            DisabledCapabilities {
                tools: false,
                write: true,
                exec: true
            }
        );

        // Absent / blank is "the product narrowed nothing", not an error.
        config.apply_host_declaration(None);
        assert!(config.disabled_capabilities.none_disabled());
        config.apply_host_declaration(Some("   "));
        assert!(config.disabled_capabilities.none_disabled());
        assert!(config.capability_declaration_error.is_none());
    }

    #[test]
    fn an_unreadable_declaration_fails_closed_instead_of_reopening_every_switch() {
        let mut policy = config();
        policy.apply_host_declaration(Some(r#"{"write": tru"#));
        assert!(policy.capability_declaration_error.is_some());
        let request = request(
            read_descriptor("fs.read"),
            prepared("C:/work/notes/todo.txt", Some("sha256:aa")),
            PermissionMode::Yolo,
            true,
            true,
        );
        let outcome = evaluate_with(&request, &policy);
        assert_eq!(outcome.decision, Decision::Deny, "{outcome:?}");
        assert!(
            rules(&outcome).contains(&"HG-U-UNREADABLE".to_string()),
            "an unreadable declaration must say so: {:?}",
            rules(&outcome)
        );

        // A key this build does not know is a declaration it cannot honour, so it is
        // refused the same way rather than silently ignored.
        let mut unknown = config();
        unknown.apply_host_declaration(Some(r#"{"tools": false, "network": true}"#));
        assert!(unknown.capability_declaration_error.is_some());

        // A declaration that cannot even be decoded as text is the same verdict.
        let mut not_text = config();
        not_text.refuse_declaration("the declaration is not valid UTF-8");
        assert!(not_text.capability_declaration_error.is_some());
    }

    #[test]
    fn a_switched_off_write_is_denied_in_every_mode_and_under_a_granted_approval() {
        let call = prepared("C:/work/out.txt", None);
        let approval = approval_for(&call);
        for mode in [
            PermissionMode::Interactive,
            PermissionMode::NonInteractive,
            PermissionMode::Auto,
            PermissionMode::Yolo,
        ] {
            let mut config = config();
            config.disabled_capabilities.write = true;
            let request = request(
                descriptor(
                    EffectClass::Write,
                    RiskLevel::Low,
                    ApprovalRequirement::OnMutation,
                ),
                call.clone(),
                mode,
                true,
                true,
            );
            let outcome = evaluate(&EvaluationInputs {
                request: &request,
                config: &config,
                grants: &[],
                approval: Some(&approval),
                session_revocation_epoch: 0,
            });
            assert_eq!(outcome.decision, Decision::Deny, "{mode:?}: {outcome:?}");
            assert!(
                rules(&outcome).contains(&"HG-U-WRITE".to_string()),
                "{mode:?}: {:?}",
                rules(&outcome)
            );
        }
    }

    #[test]
    fn a_switched_off_exec_is_denied_even_with_the_interpreter_opt_in() {
        let mut config = config();
        config.disabled_capabilities.exec = true;
        // The operator's "interpreters may run unattended" answers a hard-guard *ask*;
        // it must not reopen a switch the user closed.
        config.allow_interpreters = true;
        let outcome = evaluate(&EvaluationInputs {
            request: &request(
                exec_decriptor(),
                exec_prepared("cmd", "C:/Windows/System32/cmd.exe"),
                PermissionMode::Yolo,
                false,
                false,
            ),
            config: &config,
            grants: &[],
            approval: None,
            session_revocation_epoch: 0,
        });
        assert_eq!(outcome.decision, Decision::Deny, "{outcome:?}");
        assert!(
            rules(&outcome).contains(&"HG-U-EXEC".to_string()),
            "{:?}",
            rules(&outcome)
        );
    }

    #[test]
    fn the_switches_narrow_separately_rather_than_turning_everything_off() {
        // Write off, exec on: a read still works, a write does not.
        let mut write_off = config();
        write_off.disabled_capabilities.write = true;
        let read = evaluate(&EvaluationInputs {
            request: &request(
                read_descriptor("fs.read"),
                prepared("C:/work/notes/todo.txt", Some("sha256:aa")),
                PermissionMode::Interactive,
                true,
                true,
            ),
            config: &write_off,
            grants: &[],
            approval: None,
            session_revocation_epoch: 0,
        });
        assert_eq!(read.decision, Decision::Allow, "{read:?}");
        assert!(!rules(&read).contains(&"HG-U-WRITE".to_string()));

        // Exec off, write on: the write still passes, the command does not.
        let mut exec_off = config();
        exec_off.disabled_capabilities.exec = true;
        let write = evaluate(&EvaluationInputs {
            request: &request(
                descriptor(
                    EffectClass::Write,
                    RiskLevel::Low,
                    ApprovalRequirement::OnMutation,
                ),
                prepared("C:/work/out.txt", None),
                PermissionMode::Yolo,
                true,
                true,
            ),
            config: &exec_off,
            grants: &[],
            approval: None,
            session_revocation_epoch: 0,
        });
        assert_eq!(write.decision, Decision::Allow, "{write:?}");
        assert!(!rules(&write).contains(&"HG-U-EXEC".to_string()));
    }

    #[test]
    fn switching_the_tools_off_denies_even_a_read_the_policy_allows() {
        let mut config = config();
        config.disabled_capabilities.tools = true;
        let call = prepared("C:/work/notes/todo.txt", Some("sha256:aa"));
        let approval = approval_for(&call);
        let outcome = evaluate(&EvaluationInputs {
            request: &request(
                read_descriptor("fs.read"),
                call,
                PermissionMode::Yolo,
                true,
                true,
            ),
            config: &config,
            grants: &[],
            approval: Some(&approval),
            session_revocation_epoch: 0,
        });
        assert_eq!(outcome.decision, Decision::Deny, "{outcome:?}");
        assert!(
            rules(&outcome).contains(&"HG-U-TOOLS".to_string()),
            "{:?}",
            rules(&outcome)
        );
    }

    /// `--allow-interpreters` answers the interpreter capability ask and nothing else.
    ///
    /// Measured: a real unattended task had every `exec.run` denied as
    /// `NoninteractiveDefaultDeny` and could not run its own code at all
    /// (`evidence/45/d1-experiment/runs/e1-s2`). An earlier attempt let `yolo` answer *any*
    /// hard-guard ask, which would also have auto-allowed sensitive-path writes and
    /// private-network targets; review rejected that as a policy bypass, so the opt-in is
    /// narrow and explicit.
    #[test]
    fn the_operator_flag_answers_only_the_interpreter_ask() {
        let mut policy = config();
        policy.allow_interpreters = true;
        let outcome = evaluate(&EvaluationInputs {
            request: &request(
                exec_decriptor(),
                exec_prepared("cmd", "C:/Windows/System32/cmd.exe"),
                PermissionMode::Yolo,
                false,
                false,
            ),
            config: &policy,
            grants: &[],
            approval: None,
            session_revocation_epoch: 0,
        });
        assert_eq!(outcome.decision, Decision::Allow, "{outcome:?}");
        // allow-class reason only (§4.3): the configured policy said so.
        assert_eq!(outcome.decision_reason, DecisionReason::ConfigAllow);
        assert_eq!(outcome.rule_source, RuleSource::PolicyConfig);
        assert!(
            rules(&outcome).contains(&"HG-EXEC-INTERPRETER".to_string()),
            "the record still names the guard that asked: {:?}",
            rules(&outcome)
        );

        // Without the flag the same call still asks, and an unattended turn still denies.
        let unattended = evaluate(&EvaluationInputs {
            request: &request(
                exec_decriptor(),
                exec_prepared("cmd", "C:/Windows/System32/cmd.exe"),
                PermissionMode::NonInteractive,
                false,
                false,
            ),
            config: &config(),
            grants: &[],
            approval: None,
            session_revocation_epoch: 0,
        });
        assert_eq!(unattended.decision, Decision::Deny, "{unattended:?}");
        assert_eq!(
            unattended.decision_reason,
            DecisionReason::NoninteractiveDefaultDeny
        );

        // Once interpreters are allowed, an inline/opaque command shape (`python -c`,
        // `cmd /c a && b`) is the same capability as a script file — the flag answers the
        // inline-command ask too, and the record still names both guards that asked.
        let mut opaque = exec_prepared("cmd", "C:/Windows/System32/cmd.exe");
        if let Some(exec) = opaque.exec.as_mut() {
            exec.opaque_constructs = vec!["pipeline".to_string()];
        }
        let inline = evaluate(&EvaluationInputs {
            request: &request(
                exec_decriptor(),
                opaque,
                PermissionMode::Interactive,
                true,
                true,
            ),
            config: &policy,
            grants: &[],
            approval: None,
            session_revocation_epoch: 0,
        });
        assert_eq!(inline.decision, Decision::Allow, "{inline:?}");
        assert!(
            rules(&inline).contains(&"HG-EXEC-OPAQUE".to_string()),
            "the inline-command rule stays on the record: {:?}",
            rules(&inline)
        );
    }

    /// The predicate itself, rule by rule: a tier answers exactly the rules it names.
    #[test]
    fn the_tier_predicate_rejects_any_rule_it_does_not_name() {
        let mut policy = config();
        policy.exec_tier = Some(ExecTier::Workspace);
        let ask = |rules: &[&str]| HardOutcome {
            verdict: Decision::Ask,
            rule_ids: rules.iter().map(|rule| rule.to_string()).collect(),
        };
        assert!(exec_ask_answered(&policy, &ask(&["HG-EXEC-INTERPRETER"])));
        assert!(
            exec_ask_answered(&policy, &ask(&["HG-EXEC-INTERPRETER", "HG-EXEC-OPAQUE"])),
            "the workspace tier answers the inline-command ask as well as the interpreter ask"
        );
        for extra in ["HG-SENS-PATH", "HG-NET-PRIVATE"] {
            assert!(
                !exec_ask_answered(&policy, &ask(&["HG-EXEC-INTERPRETER", extra])),
                "{extra} must not be answered by the workspace tier"
            );
        }
        assert!(
            !exec_ask_answered(&policy, &ask(&[])),
            "an empty ask list is not an interpreter ask"
        );
        assert!(
            !exec_ask_answered(
                &policy,
                &HardOutcome {
                    verdict: Decision::Deny,
                    rule_ids: vec!["HG-EXEC-INTERPRETER".to_string()],
                }
            ),
            "a deny is never answered by a tier"
        );
        let off = config();
        assert!(!exec_ask_answered(&off, &ask(&["HG-EXEC-INTERPRETER"])));

        // The tier that also covers the opaque command shape answers exactly one more rule,
        // and no more than that: the sensitive-path and private-network questions are not
        // part of any execution tier.
        let mut auto = config();
        auto.exec_tier = Some(ExecTier::HostAuto);
        assert!(exec_ask_answered(
            &auto,
            &ask(&["HG-EXEC-INTERPRETER", "HG-EXEC-OPAQUE"])
        ));
        for outside in [
            "HG-SENS-PATH",
            "HG-NET-PRIVATE",
            "HG-CRED",
            "HG-CROSS-SCOPE",
        ] {
            assert!(
                !exec_ask_answered(&auto, &ask(&["HG-EXEC-OPAQUE", outside])),
                "{outside} is outside every execution tier"
            );
        }

        // Read-only answers nothing, including the evidence it refused.
        let mut read_only = config();
        read_only.exec_tier = Some(ExecTier::ReadOnly);
        assert!(!exec_ask_answered(
            &read_only,
            &ask(&["HG-EXEC-INTERPRETER"])
        ));

        // And the compatibility flag is the workspace tier, not a fourth answer.
        let mut legacy = config();
        legacy.allow_interpreters = true;
        assert_eq!(legacy.exec_tier_now(), Some(ExecTier::Workspace));
        assert!(exec_ask_answered(&legacy, &ask(&["HG-EXEC-INTERPRETER"])));
        assert!(exec_ask_answered(
            &legacy,
            &ask(&["HG-EXEC-INTERPRETER", "HG-EXEC-OPAQUE"])
        ));
    }

    /// A shell is asked for what it *is*, not for where the binary lives.
    #[test]
    fn an_interpreter_is_asked_by_capability_not_by_location() {
        let config = config();
        let system_shell = exec_prepared("cmd", "C:/Windows/System32/cmd.exe");
        let outcome = evaluate(&EvaluationInputs {
            request: &request(
                exec_decriptor(),
                system_shell,
                PermissionMode::Interactive,
                true,
                true,
            ),
            config: &config,
            grants: &[],
            approval: None,
            session_revocation_epoch: 0,
        });
        assert_eq!(outcome.decision, Decision::Ask, "{outcome:?}");
        assert!(
            rules(&outcome).contains(&"HG-EXEC-INTERPRETER".to_string()),
            "the capability rule is what asks: {:?}",
            rules(&outcome)
        );
        assert!(
            !rules(&outcome).contains(&"HG-SENS-PATH".to_string()),
            "the program's directory is not a sensitive-path write: {:?}",
            rules(&outcome)
        );

        // The same interpreter copied into the workspace: same rule, no loophole.
        let copied_shell = exec_prepared("cmd", "C:/work/tools/cmd.exe");
        let outcome = evaluate(&EvaluationInputs {
            request: &request(
                exec_decriptor(),
                copied_shell,
                PermissionMode::Interactive,
                true,
                true,
            ),
            config: &config,
            grants: &[],
            approval: None,
            session_revocation_epoch: 0,
        });
        assert!(
            rules(&outcome).contains(&"HG-EXEC-INTERPRETER".to_string()),
            "a copy of a shell is still a shell: {:?}",
            rules(&outcome)
        );

        // A system program that is not an interpreter: no execution rule at all, the
        // location alone is not the question.
        let system_tool = exec_prepared("where", "C:/Windows/System32/where.exe");
        let outcome = evaluate(&EvaluationInputs {
            request: &request(
                exec_decriptor(),
                system_tool,
                PermissionMode::Interactive,
                true,
                true,
            ),
            config: &config,
            grants: &[],
            approval: None,
            session_revocation_epoch: 0,
        });
        assert!(
            !rules(&outcome).contains(&"HG-EXEC-INTERPRETER".to_string())
                && !rules(&outcome).contains(&"HG-SENS-PATH".to_string()),
            "a read-only system tool is not sensitive by location: {:?}",
            rules(&outcome)
        );
    }

    /// The separation must not weaken writes. A sensitive path is still asked about when
    /// the write is inside the workspace (the scope guard does not fire), and a write that
    /// is both sensitive and out of scope is still a hard deny.
    #[test]
    fn persisted_ask_dominates_a_policy_allow_without_changing_default_evaluation() {
        let request = request(
            read_descriptor("fs.read"),
            prepared("C:/work/readme.md", Some("sha256:aa")),
            PermissionMode::Interactive,
            true,
            true,
        );
        let baseline = config();
        let original = evaluate_with(&request, &baseline);
        assert_eq!(original.decision, Decision::Allow);

        let mut with_ask = baseline;
        with_ask.permission_ask_tools = vec!["fs.read".to_string()];
        let asked = evaluate_with(&request, &with_ask);
        assert_eq!(asked.decision, Decision::Ask, "{asked:?}");
        assert_eq!(asked.rule_source, RuleSource::PolicyConfig);
    }

    #[test]
    fn rebasing_the_workspace_moves_only_workspace_derived_roots() {
        let mut policy = PolicyConfig::for_workspace("C:/work", 7);
        policy.allowed_tools.push("custom.allowed".to_string());
        policy.denied_tools = vec!["exec.run".to_string()];
        policy.permission_ask_tools = vec!["fs.write".to_string()];
        policy.parent_scope_roots = vec!["C:/work/sub".to_string(), "C:/other".to_string()];
        policy.plan_mode = true;
        policy.exec_tier = Some(ExecTier::ReadOnly);
        policy.disabled_capabilities = DisabledCapabilities {
            tools: true,
            write: true,
            exec: true,
        };
        policy.capability_declaration_error = Some("unreadable".to_string());
        policy.tasks_disabled = true;

        let child_root = "C:/work/tasks/task_1/workspace";
        let rebased = policy.with_workspace_root(child_root);

        let mut expected = policy.clone();
        expected.workspace_root = child_root.to_string();
        expected.trusted_roots = vec![format!("{child_root}/.pet-trust")];
        expected.journal_roots = vec![format!("{child_root}/.pet-store")];
        expected.parent_scope_roots = vec![format!("{child_root}/sub"), "C:/other".to_string()];
        assert_eq!(
            rebased, expected,
            "rebasing must move only the workspace root and the roots derived from it"
        );
    }

    #[test]
    fn a_child_scope_is_a_hard_fence_under_host_auto_and_yolo() {
        let mut policy = PolicyConfig::for_workspace("C:/work/child", 1);
        policy.exec_tier = Some(ExecTier::HostAuto);
        let policy = policy.with_child_scope_roots(vec!["C:/work/child/allowed".to_string()]);
        assert!(
            !policy.reach_outside_workspace(),
            "a child scope cannot be widened by host-auto"
        );

        let write_descriptor = descriptor(
            EffectClass::Write,
            RiskLevel::Medium,
            ApprovalRequirement::OnMutation,
        );
        let inside = evaluate_with(
            &request(
                write_descriptor.clone(),
                prepared("C:/work/child/allowed/note.txt", None),
                PermissionMode::Yolo,
                false,
                false,
            ),
            &policy,
        );
        assert_eq!(inside.decision, Decision::Allow, "{inside:?}");

        for outside in ["C:/work/child/other.txt", "C:/work/parent.txt"] {
            let outcome = evaluate_with(
                &request(
                    write_descriptor.clone(),
                    prepared(outside, None),
                    PermissionMode::Yolo,
                    false,
                    false,
                ),
                &policy,
            );
            assert_eq!(outcome.decision, Decision::Deny, "{outside}: {outcome:?}");
            assert!(
                rules(&outcome).contains(&"HG-CROSS-SCOPE".to_string()),
                "{outside}: {:?}",
                rules(&outcome)
            );
        }

        let read = evaluate_with(
            &request(
                read_descriptor("fs.read"),
                prepared("C:/work/child/other.txt", Some("sha256:aa")),
                PermissionMode::Yolo,
                false,
                false,
            ),
            &policy,
        );
        assert_eq!(read.decision, Decision::Deny, "{read:?}");
        assert!(
            rules(&read).contains(&"HG-READ-SCOPE".to_string()),
            "{:?}",
            rules(&read)
        );
    }

    #[test]
    fn narrowing_a_child_scope_intersects_and_never_widens() {
        let policy = PolicyConfig::for_workspace("C:/work/child", 1);
        let policy = policy.with_child_scope_roots(vec!["C:/work/child".to_string()]);
        assert_eq!(
            policy.child_scope_roots,
            Some(vec!["C:/work/child".to_string()])
        );

        let narrowed = policy.with_child_scope_roots(vec![
            "C:/work/child/sub".to_string(),
            "C:/other".to_string(),
        ]);
        assert_eq!(
            narrowed.child_scope_roots,
            Some(vec!["C:/work/child/sub".to_string()]),
            "a live narrowing must intersect with the child's scope"
        );

        let attempted_widening = narrowed.with_child_scope_roots(vec!["C:/work".to_string()]);
        assert_eq!(
            attempted_widening.child_scope_roots,
            Some(vec!["C:/work/child/sub".to_string()]),
            "a later read cannot widen an existing child scope"
        );
    }

    #[test]
    fn a_rebased_policy_keeps_plan_mode_and_fences_writes_to_the_new_root() {
        let mut policy = config();
        policy.plan_mode = true;
        let rebased = policy.with_workspace_root("C:/work/child");
        let write = prepared("C:/work/child/note.txt", None);
        let outcome = evaluate_with(
            &request(
                descriptor(
                    EffectClass::Write,
                    RiskLevel::Medium,
                    ApprovalRequirement::OnMutation,
                ),
                write,
                PermissionMode::Yolo,
                false,
                false,
            ),
            &rebased,
        );
        assert_eq!(outcome.decision, Decision::Deny, "{outcome:?}");
        assert!(
            rules(&outcome).contains(&"HG-PLAN-READONLY".to_string()),
            "plan mode must survive the workspace rebase: {:?}",
            rules(&outcome)
        );
    }

    #[test]
    fn a_write_to_a_sensitive_path_is_still_asked_and_out_of_scope_is_still_denied() {
        // A workspace that lives under a sensitive root, so the only question left is the
        // sensitive-path one.
        let scoped = PolicyConfig::for_workspace("C:/Windows/System32/work", 1);
        let write = prepared("C:/Windows/System32/work/hosts", None);
        let outcome = evaluate(&EvaluationInputs {
            request: &request(
                descriptor(
                    EffectClass::Write,
                    RiskLevel::Medium,
                    ApprovalRequirement::OnMutation,
                ),
                write,
                PermissionMode::Interactive,
                true,
                true,
            ),
            config: &scoped,
            grants: &[],
            approval: None,
            session_revocation_epoch: 0,
        });
        assert_eq!(outcome.decision, Decision::Ask, "{outcome:?}");
        assert!(
            rules(&outcome).contains(&"HG-SENS-PATH".to_string()),
            "the write rule is what asks: {:?}",
            rules(&outcome)
        );
        assert!(
            !rules(&outcome).contains(&"HG-EXEC-INTERPRETER".to_string()),
            "a write is not an interpreter call: {:?}",
            rules(&outcome)
        );

        // The same path outside the declared workspace: the scope guard denies it, which
        // is stricter than the ask above and must stay that way.
        let outside = prepared("C:/Windows/System32/config/SAM", None);
        let outcome = evaluate(&EvaluationInputs {
            request: &request(
                descriptor(
                    EffectClass::Write,
                    RiskLevel::Medium,
                    ApprovalRequirement::OnMutation,
                ),
                outside,
                PermissionMode::Interactive,
                true,
                true,
            ),
            config: &config(),
            grants: &[],
            approval: None,
            session_revocation_epoch: 0,
        });
        assert_eq!(outcome.decision, Decision::Deny, "{outcome:?}");
        assert!(
            rules(&outcome).contains(&"HG-CROSS-SCOPE".to_string()),
            "{:?}",
            rules(&outcome)
        );
    }
}
