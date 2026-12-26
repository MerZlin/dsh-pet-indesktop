use super::{TurnRunner, TurnSession};
use pet_context::ContextBudget;
use pet_kernel::ports::ToolDeclaration;
use pet_kernel::time::now_epoch_millis;
use pet_kernel::Identity;
use pet_permission::PolicyConfig;
use pet_store::Store;
use serde_json::{json, Value};
use std::sync::Arc;
use std::time::Duration;

#[derive(Default)]
pub(super) struct DisplayRevisions {
    pub(super) text: u64,
    pub(super) reasoning: u64,
}

// ---------------------------------------------------------------------------
// The tool catalog: full declarations, or names plus one line
// ---------------------------------------------------------------------------

/// How much of a tool's own description survives when the declarations are degraded.
///
/// The catalog exists to keep *discoverability* under a window that cannot hold the
/// schemas, so the description has to say what the tool is for. It does not have to be the
/// whole paragraph the registry ships: one line is the bound, and a description longer than
/// this is cut at a character boundary rather than spending the window on prose the model
/// cannot act on anyway (the parameters are what it is missing, not the adjectives).
pub const TOOL_CATALOG_LINE_CHARS: usize = 120;

/// The schema a cataloged tool travels with: an object with no declared properties.
///
/// Not an absent schema. A provider that validates its tool array needs a parameters object,
/// and an empty one is the honest shape of "this catalog no longer says which arguments this
/// tool takes" — it does not claim the tool takes none.
fn catalog_parameters() -> Value {
    json!({"type": "object", "properties": {}})
}

/// One line of a tool's description, for the catalog.
fn catalog_line(description: &str) -> String {
    let collapsed = description.split_whitespace().collect::<Vec<_>>().join(" ");
    if collapsed.chars().count() <= TOOL_CATALOG_LINE_CHARS {
        return collapsed;
    }
    let mut line: String = collapsed
        .chars()
        .take(TOOL_CATALOG_LINE_CHARS - 1)
        .collect();
    line.push('…');
    line
}

/// The same tools with their parameter schemas dropped and their descriptions cut to one
/// line. Names are never dropped: a tool the turn may dispatch but the model cannot see is
/// a capability that has become invisible, which is worse than the window pressure this
/// degradation is answering.
pub(super) fn catalog_declarations(declarations: &[ToolDeclaration]) -> Vec<ToolDeclaration> {
    declarations
        .iter()
        .map(|declaration| ToolDeclaration {
            name: declaration.name.clone(),
            description: catalog_line(&declaration.description),
            parameters: catalog_parameters(),
        })
        .collect()
}

/// What the declarations cost, both ways round, so the saving is a measured number.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) struct ToolCatalogCost {
    pub(super) tools: usize,
    pub(super) full_tokens: u64,
    pub(super) catalog_tokens: u64,
}

impl ToolCatalogCost {
    pub(super) fn saved_tokens(&self) -> u64 {
        self.full_tokens.saturating_sub(self.catalog_tokens)
    }
}

/// Which declaration set this turn's requests carry.
///
/// A turn starts full. It moves to `Degraded` at most once, and stays there for the rest of
/// the turn: the system message is the cached prefix, and alternating between two shapes of
/// it per round would spend the cache every time the window narrowed (D5/S-13 is the same
/// rule seen from the other end). The move happens on a *measured* fact — the assembled
/// prompt left no room for an answer at all — never on a guess about the window.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(super) enum ToolCatalog {
    Full,
    Degraded(ToolCatalogCost),
}

impl ToolCatalog {
    pub(super) fn degraded(&self) -> bool {
        matches!(self, ToolCatalog::Degraded(_))
    }
}

pub(super) fn declaration_tokens(declarations: &[ToolDeclaration]) -> u64 {
    match serde_json::to_string(declarations) {
        Ok(text) => pet_context::estimate_tokens(&text),
        // A declarations set that cannot be serialized is not a number to invent: the
        // request path refuses it before this matters.
        Err(_) => 0,
    }
}

/// The baseline a **restart** compares against, read back from the log.
///
/// The stored projection is the context builder's own object, so it is deserialized back into
/// one rather than re-modelled here. The two counters come with it: the stable revision is part
/// of the identity the projection states, and the replaced-prefix generation is stated beside it
/// (it is an epoch input and cannot be recovered from the projection alone).
///
/// `None` when the record cannot be read as a projection: an unreadable record is no baseline,
/// and the caller then says so instead of inventing a clean one.
pub(super) fn restored_baseline(
    stored: pet_store::cache_epoch::StoredProjection,
) -> Option<pet_context::PrefixBaseline> {
    let projection: pet_context::RequestProjection =
        serde_json::from_value(stored.projection).ok()?;
    Some(pet_context::PrefixBaseline {
        stable_context_revision: projection.epoch_identity.context_revision,
        prefix_drift_generation: stored.drift_generation,
        projection,
    })
}

/// The baselines the loop keeps so a turn's **first** request has a previous request to be
/// compared against.
///
/// A turn's own assemblies chain through `TurnSession::context`; this chains turn to turn, which
/// is the pair a cache hit is measured across. It holds `pet_context::PrefixBaseline`s — the
/// projection and two counters — and never a turn's `ContextState`, whose cut and per-assembly
/// revision belong to the turn that made them.
///
/// Process memory, not a durable fact: a restart starts without it, one request is then compared
/// against nothing (an honest `None`, not a claim), and Task 2 persists the projections that
/// answer the same question from the log.
#[derive(Default)]
pub struct ContextMemory {
    sessions: std::sync::Mutex<Vec<(String, pet_context::PrefixBaseline)>>,
}

/// How many conversations' baselines are kept.
///
/// The bound is about memory, not correctness: an evicted conversation gets no comparison for one
/// request — the loop cannot see its previous request any more — which costs one assertion, never
/// a wrong one.
pub const CONTEXT_MEMORY_SESSIONS: usize = 8;

impl ContextMemory {
    pub fn new() -> Arc<ContextMemory> {
        Arc::new(ContextMemory::default())
    }

    /// The last request this conversation made, if it is still remembered.
    pub fn recall(&self, session_id: &str) -> Option<pet_context::PrefixBaseline> {
        self.sessions
            .lock()
            .expect("context memory")
            .iter()
            .find(|(session, _)| session == session_id)
            .map(|(_, baseline)| baseline.clone())
    }

    pub fn forget(&self, session_id: &str) {
        self.sessions
            .lock()
            .expect("context memory")
            .retain(|(session, _)| session != session_id);
    }

    /// Remembers one request, most recent first.
    pub fn remember(&self, baseline: pet_context::PrefixBaseline) {
        let session = baseline.projection.epoch_identity.session_id.clone();
        let mut sessions = self.sessions.lock().expect("context memory");
        sessions.retain(|(kept, _)| kept != &session);
        sessions.insert(0, (session, baseline));
        sessions.truncate(CONTEXT_MEMORY_SESSIONS);
    }
}

impl TurnRunner {
    pub fn tools_mut(&mut self) -> &mut pet_kernel::ToolRegistry {
        &mut self.tools
    }

    /// The policy in force now. With no source this is the frozen copy, which is the only
    /// answer a process nobody can reconfigure has.
    pub(crate) fn policy_now(&self) -> PolicyConfig {
        match &self.live_policy {
            Some(source) => source.policy_now(),
            None => self.policy.clone(),
        }
    }

    /// Whether this session is in plan mode right now.
    ///
    /// One predicate for the two readers that must agree (H0-W76): the dispatch that
    /// decides whether a call runs, and the snapshot that decides what the model is offered
    /// and what the capability section says it may do. Both go through
    /// [`TurnRunner::policy_for_session`], so "not offered" and "refused" cannot diverge.
    pub fn plan_mode_for(&self, session_id: &str) -> bool {
        match &self.plan_source {
            Some(source) => source.plan_mode(session_id),
            None => false,
        }
    }

    /// The policy this session dispatches under: the live policy, narrowed by plan mode.
    ///
    /// Plan mode is applied **here** and not at the call sites, because a plan statement
    /// can never widen: `plan_mode || live` is the only composition that keeps a reading of
    /// the stored configuration and the user's plan statement from disagreeing.
    pub fn policy_for_session(&self, session_id: &str) -> PolicyConfig {
        let mut policy = self.policy_now();
        if self.plan_mode_for(session_id) {
            policy.plan_mode = true;
        }
        for name in crate::snapshot::SCHEDULE_TOOLS {
            if self.tools.get(name).is_some()
                && !policy.allowed_tools.iter().any(|tool| tool == name)
            {
                policy.allowed_tools.push(name.into());
            }
        }
        policy
    }

    /// Hands the session the grants a caller already decided on. They expire on the same
    /// clock as the ones the loop issues itself (see [`pet_permission::SESSION_GRANT_TTL_MS`]).
    pub fn with_grants(mut self, grants: Vec<pet_permission::SessionGrant>) -> TurnRunner {
        let ledger = self
            .grants
            .get_mut()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        *ledger = pet_permission::SessionGrantLedger::seed(
            grants,
            now_epoch_millis(),
            u128::from(self.session_grant_ttl_ms),
        );
        self
    }

    /// How long one answered approval scopes the calls that follow it, in wall-clock
    /// milliseconds. Configurable for the same reason `approval_timeout_ms` is: the expiry
    /// path is otherwise a half-hour test.
    pub fn with_session_grant_ttl_ms(mut self, ttl_ms: u64) -> TurnRunner {
        self.session_grant_ttl_ms = ttl_ms;
        self
    }

    /// The grants that still stand right now, across every conversation this runner serves —
    /// what a "did the answer stick?" question reads.
    ///
    /// A **turn** must not decide against this list: one runner serves every session of a
    /// connection, so read [`Self::session_grants_for`] with the turn's own session id.
    pub fn session_grants(&self) -> Vec<pet_permission::SessionGrant> {
        self.grant_ledger().live(now_epoch_millis())
    }

    /// The grants that still stand right now **for one conversation** — what one turn
    /// decides against.
    ///
    /// The session is compared inside the ledger, so a grant issued while answering a card
    /// in window A cannot stand in for a card window B never showed.
    pub fn session_grants_for(&self, session_id: &str) -> Vec<pet_permission::SessionGrant> {
        self.grant_ledger().live_for(session_id, now_epoch_millis())
    }

    fn grant_ledger(&self) -> std::sync::MutexGuard<'_, pet_permission::SessionGrantLedger> {
        // A panic elsewhere must not turn "may I run this?" into a panic here: the ledger
        // is a list of facts, and a poisoned lock still holds the last consistent one.
        self.grants
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
    }

    pub(super) fn issue_session_grant(&self, grant: pet_permission::SessionGrant) {
        self.grant_ledger().issue(
            grant,
            now_epoch_millis(),
            u128::from(self.session_grant_ttl_ms),
        );
    }

    pub(super) fn revoke_session_grants_for(&self, tool_name: &str) -> usize {
        self.grant_ledger().revoke_tool(tool_name)
    }

    pub(super) fn child_scope(identity: &Identity) -> pet_kernel::ports::ChildTurnScope {
        pet_kernel::ports::ChildTurnScope {
            session_id: identity.session_id.clone(),
            branch_id: identity.branch_id.clone(),
            turn_id: identity.turn_id.clone().unwrap_or_default(),
        }
    }

    /// The last request this conversation made, when this process still remembers it.
    pub(super) fn recall_baseline(&self, session_id: &str) -> Option<pet_context::PrefixBaseline> {
        self.context_memory
            .as_ref()
            .and_then(|memory| memory.recall(session_id))
    }

    /// Remembers this request, for the next one of the same conversation.
    pub(super) fn remember_baseline(&self, state: &pet_context::ContextState) {
        if let (Some(memory), Some(baseline)) =
            (self.context_memory.as_ref(), state.prefix_baseline())
        {
            memory.remember(baseline);
        }
    }
}

impl<'a> TurnSession<'a> {
    pub(super) fn store(&self) -> &Store {
        &self.runner.store
    }

    pub(super) fn cancelled(&self) -> bool {
        self.control.cancel.is_cancelled()
    }

    /// Everything the identity is made of except the tool table.
    pub(super) fn base_context_identity(&self) -> pet_context::ContextIdentity {
        pet_context::ContextIdentity {
            profile_id: self.identity.profile_id.clone(),
            provider_id: self.runner.config.provider_id.clone(),
            model_id: self.runner.config.model_id.clone(),
            role_id: self.runner.config.role_id.clone(),
            session_id: self.identity.session_id.clone(),
            branch_id: self.identity.branch_id.clone(),
            tool_schema_digest: String::new(),
            tool_names: Vec::new(),
            // The connection and the endpoint belong to the same identity for the same reason
            // the model does: two deployments of one adapter are two caches, and a builder that
            // named only the adapter would let one deployment's hit rate describe the other
            // (CACHE review P2-1 `endpoint-identity-gap`). Stated by the resolver, booked here.
            connection_id: self.runner.config.connection_id.clone(),
            endpoint: self.runner.config.endpoint.clone(),
            endpoint_digest: self.runner.config.endpoint_digest.clone(),
            // The physical workspace the tools resolve against; the context assembler normalizes
            // its per-run `workspace-g<N>` suffix out of the system-prompt digest so a resume
            // keeps its first run's cache epoch (the prompt still shows the real directory).
            workspace_root: self.runner.policy.workspace_root.clone(),
        }
    }

    /// The tool declarations this turn actually offers: the registry's tools, kept exactly
    /// where the turn's snapshot offers them (X14).
    ///
    /// One call, three consumers — the request's `tools` array, the token estimate that has
    /// to know what the request carries, and the snapshot that tells the model what it may
    /// do. A tool the dispatch will refuse must not appear in any of them: `evidence/45/
    /// H0-B` measured the model being told `Tools the operator denied: none` while
    /// `fs.write` was attached and every call to it was denied, which is a promise made by
    /// one layer and broken by another.
    pub(super) fn offered_declarations(&self) -> Vec<pet_kernel::ports::ToolDeclaration> {
        self.runner
            .tools
            .declarations()
            .into_iter()
            .filter(|declaration| self.snapshot.offers(&declaration.name))
            .collect()
    }

    /// The declarations this request actually attaches.
    ///
    /// `Full` is the registry's own answer. `Degraded` is the same tools with their
    /// parameter schemas dropped and their descriptions cut to one line (D6) — the shape a
    /// window that cannot hold the full set gets instead of a refusal. Both sets are built
    /// from [`TurnSession::offered_declarations`], so the estimate, the capability section
    /// and the wire can never disagree about which tools are being offered.
    pub(super) fn request_declarations(&self) -> Vec<pet_kernel::ports::ToolDeclaration> {
        let full = self.offered_declarations();
        match &self.tool_catalog {
            ToolCatalog::Full => full,
            ToolCatalog::Degraded(_) => catalog_declarations(&full),
        }
    }

    /// Whether this request's prompt is at or over the model's declared window **by the
    /// endpoint's own count**, and the assembly that produced it also reported that no cut
    /// was legal.
    ///
    /// The measured half is the one this guard owns: an estimate at or over the window is
    /// already refused where the answer ceiling is decided (with the declaration numbers the
    /// caller can act on), while an estimate *below* the window can be wrong by 9–15 %
    /// (measured on `CTX-01`: 41,818 estimated against 47,808 counted for the same request)
    /// and had nothing standing behind it. Both halves are required — a decline with the
    /// prompt in bounds is a history that could not be folded further, which the turn may
    /// still send. A measured count at or over the window stays at the window through
    /// `MeasuredRound::floor_for_window`, so an estimator-side shrink cannot bypass this
    /// guard.
    pub(super) fn prompt_is_over_window(
        &self,
        context: &pet_context::ContextState,
        prompt_tokens: u64,
        window: u64,
    ) -> bool {
        let declined = context
            .fold_declined
            .as_ref()
            .is_some_and(|decline| decline.over_budget);
        declined
            && self
                .measured_round
                .is_some_and(|measured| measured.floor_for_window(prompt_tokens, window) >= window)
    }

    /// The context budget this turn is assembled against: the model's window,
    /// narrowed by the caller's own cap when it set one.
    pub(super) fn context_budget(&self, limits: pet_kernel::ports::ModelLimits) -> ContextBudget {
        let declared = ContextBudget::for_model(limits, self.runner.config.max_output_tokens);
        let mut budget = match self.overflow_shrink_percent {
            0 => declared,
            percent => declared.narrowed_to(percent),
        };
        let permille = self.runner.config.context_threshold_permille;
        if permille != 0 {
            budget.threshold_permille = permille.clamp(budget.retain_permille + 1, 1000);
        }
        budget
    }

    pub(super) fn elapsed_without_approvals(&self) -> Duration {
        self.started
            .elapsed()
            .saturating_sub(Duration::from_millis(self.approval_wait_ms))
            .saturating_sub(Duration::from_millis(self.question_wait_ms))
    }

    /// What is left of the turn's wall clock, saturating at zero.
    pub(super) fn wall_clock_remaining(&self) -> Option<Duration> {
        self.runner.config.wall_clock_limit_ms().map(|limit| {
            Duration::from_millis(limit).saturating_sub(self.elapsed_without_approvals())
        })
    }

    /// What the turn has spent against its token gate: measurements, the labelled
    /// estimates for served requests nobody reported on, and the reservations held for
    /// requests the endpoint never answered.
    ///
    /// All three are charged, and they are reported separately: a gate that stops a turn
    /// on numbers it never received has to say which kind of number it was.
    pub(super) fn tokens_spent(&self) -> u64 {
        self.tokens_measured + self.tokens_estimated + self.tokens_reserved
    }

    /// The dimension this turn has already exceeded, with the numbers that say so.
    ///
    /// Pure bookkeeping on purpose: `TurnSession::budget_check` turns it into the
    /// budget terminal (which may still ask the verifier), while a turn that has just
    /// been through the verifier reads the same facts without asking it again.
    ///
    /// The token gate exists only when the caller stated one (`--budget-tokens` /
    /// `max_tokens`); there is no implicit whole-turn token ceiling derived from the
    /// model's window or the request count.
    /// The full reading in the inline order: token → request → wall clock.
    pub(super) fn spent_ceiling(&self) -> Option<(&'static str, String)> {
        self.token_ceiling_spent()
            .or_else(|| self.request_ceiling_spent())
            .or_else(|| self.wall_clock_spent())
    }

    /// The token gate alone (first in the inline order).
    ///
    /// The model-reply check asks each gate in this same order; with the builtin step
    /// ceiling installed the request gate is delegated to the next `StepStarting`, but the
    /// token gate still decides first and the wall-clock gate still decides only when the
    /// request ceiling was not reached.
    pub(super) fn token_ceiling_spent(&self) -> Option<(&'static str, String)> {
        let spent = self.tokens_spent();
        if let Some(ceiling) = self.runner.config.budget.token_ceiling() {
            if spent >= ceiling {
                // The three parts are named in the detail: a gate that stops a turn on numbers
                // it never received has to say which kind of number it was, and neither an
                // estimate nor a reservation may be reported as a measurement. W8-BUDGET ①
                // split the old "estimated" figure into "served without a usage report" and
                // "never answered at all", because they are different facts about the turn.
                return Some((
                    "budget_tokens",
                    format!(
                        "{} tokens used ({} measured + {} estimated for requests the provider \
                         answered without usage + {} reserved for requests it never answered) \
                         against a {} token budget",
                        spent,
                        self.tokens_measured,
                        self.tokens_estimated,
                        self.tokens_reserved,
                        ceiling
                    ),
                ));
            }
        }
        None
    }

    /// The request gate alone (second in the inline order).
    ///
    /// The ceiling is checked before the next call, so no further *work* is started once it
    /// is reached. Reaching it is a *failure* terminal with its own code: a turn that ran
    /// out of requests has not answered, and a silent stop would look like one.
    ///
    /// X15: the ceiling bounds work requests, and a triggered turn is still allowed
    /// exactly one further request with the tools withheld, so the number the user reads
    /// here and the number they are billed are not the same one. Both are stated — a
    /// sentence naming only the ceiling calls a three-request turn a two-request turn two
    /// lines above `modelCalls: 3`.
    pub(super) fn request_ceiling_spent(&self) -> Option<(&'static str, String)> {
        let limit = self
            .runner
            .request_limit()
            .filter(|limit| crate::hooks::step_ceiling_reached(self.model_calls, Some(*limit)))?;
        Some((
            "budget_user_limit",
            format!(
                "{} model requests used against a {} request budget; the budget counts \
                 work requests, and a turn that reaches it may make exactly one further \
                 request without tools to hand back what it has, so this turn can spend \
                 up to {}",
                self.model_calls,
                limit,
                limit.saturating_add(1)
            ),
        ))
    }

    /// The wall-clock gate alone (last in the inline order).
    pub(super) fn wall_clock_spent(&self) -> Option<(&'static str, String)> {
        let limit =
            self.runner.config.wall_clock_limit_ms().filter(|limit| {
                self.elapsed_without_approvals() >= Duration::from_millis(*limit)
            })?;
        Some((
            "budget_wall_clock",
            format!(
                "{} ms of wall clock (approval wait excluded) against a {} ms budget",
                self.elapsed_without_approvals().as_millis(),
                limit
            ),
        ))
    }
}
