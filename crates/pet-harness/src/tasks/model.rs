//! The D6 subtask vocabulary: ids, requests, results, events, and the workspace facts the
//! merge rule needs.
//!
//! Everything here is data. The rules live in [`crate::tasks::fold`] (one owner for the child
//! state machine), [`crate::tasks::merge`] (five merge cases, no last-write-wins) and
//! [`crate::tasks::budget`] (one pool for the parent and every child).
//!
//! Design: `docs/design/FEIYU-T0-AGENT-DESIGN.md` §9.2-a and §16.3. What the architecture
//! permits is narrow on purpose — one level of delegation, at most a handful of children,
//! each a real turn with its own session, cancel scope and budget reservation, and results
//! folded into the parent serially. There is no team, no orphan pool and no re-delegation.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde::{Deserialize, Serialize};

use pet_kernel::canonical::sha256_digest;

/// A child task's identity. Stable across the spawn and every later read of the same task.
pub type TaskId = String;

/// Children that may run at once by default. The stored `harness.execution.taskChildren` setting
/// overrides it and accepts **`0..=4`**: `0` is a real tier ("subtasks are off" — the task tools
/// leave the table rather than staying there and always refusing), and `1..=4` is how many may
/// run at once. [`MIN_PARALLEL_CHILDREN`] is the floor for a *running* cap, not for the setting.
///
/// The product's settings page only **reads** a stored `0`; it offers `1..=4`, so a workspace that
/// saved `0` must keep it legible here instead of having it folded into "unset" (which would run
/// the launch default). There is no value that means "unbounded".
pub const DEFAULT_PARALLEL_CHILDREN: usize = 2;
pub const MIN_PARALLEL_CHILDREN: usize = 1;
pub const MAX_PARALLEL_CHILDREN: usize = 4;

/// How deep delegation may go. One: a child cannot spawn another child, so the tree has
/// exactly two levels and a runaway fan-out is not expressible.
pub const MAX_DELEGATION_DEPTH: usize = 1;

/// Where a child works.
///
/// `ReadOnly` children share the parent's inputs — nothing they do can change a byte, which
/// is what makes running several of them against the same tree safe. `IsolatedWrite` children
/// get their own snapshot directory: they may write, and those writes become a *proposal* the
/// parent merges, never a change to the live workspace.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum WorkspaceMode {
    ReadOnly,
    IsolatedWrite,
}

impl WorkspaceMode {
    pub fn as_str(self) -> &'static str {
        match self {
            WorkspaceMode::ReadOnly => "read_only",
            WorkspaceMode::IsolatedWrite => "isolated_write",
        }
    }

    pub fn parse(text: &str) -> Option<WorkspaceMode> {
        match text {
            "read_only" => Some(WorkspaceMode::ReadOnly),
            "isolated_write" => Some(WorkspaceMode::IsolatedWrite),
            _ => None,
        }
    }

    /// A child that cannot write has nothing to merge.
    pub fn may_write(self) -> bool {
        matches!(self, WorkspaceMode::IsolatedWrite)
    }
}

/// Below one second a deadline is not a bound on work, it is a race with spawn.
pub const MIN_CHILD_WALL_CLOCK_MS: u64 = 1_000;

/// How long a single tool call may make **no progress** when the caller stated no tool time.
///
/// Tool time used to be a total: five minutes across the whole child, so a child doing fifty
/// useful one-second calls was stopped at the fifty-first even while it was working. With no
/// stated total, the bound that matters is the one a stuck call needs: one call that never
/// returns. Each completed call is progress (and any durable progress event also resets the
/// idle clock), so a long child may spend hours inside tools as long as no single call goes
/// quiet for this long.
///
/// The legacy five-minute allowance is retained per idle spell pending measurements of
/// tool progress gaps. The product's `pet/assistant/turn_watchdog.py` only enforces an
/// explicit turn wall clock; child tool inactivity is owned here.
pub const DEFAULT_CHILD_TOOL_IDLE_SECONDS: u64 = 300;

/// Zero tool seconds would mean "the child may not call a tool at all", which is not a
/// budget, it is a different (much weaker) agent. One second is the floor.
pub const MIN_CHILD_TOOL_SECONDS: u64 = 1;

/// Cancel reasons that mean **a time limit ran out**, not "somebody asked to stop".
///
/// The distinction is load-bearing: a limit that ran out is a `failed` result the
/// parent has to re-plan around, while a cancel is the user's own decision. The first
/// requester owns the token's reason (`pet_kernel::CancelToken::cancel`), so whichever
/// of these was recorded is the event that actually ended the child.
pub const CANCEL_REASON_DEADLINE: &str = "task deadline";
pub const CANCEL_REASON_TOOL_TIME: &str = "task tool time limit";

/// What the parent asks a child to spend, before the pool is consulted.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TaskBudget {
    /// Model requests the child would like. The pool may grant fewer; the receipt says how
    /// many, and a child that is granted nothing is not spawned at all.
    pub model_requests: u64,
    /// Wall clock the child would like, in milliseconds. `0` means **nobody stated one**: there
    /// is no total wall clock. A stated value is raised to [`MIN_CHILD_WALL_CLOCK_MS`] by
    /// [`ChildLimits::resolve`]; there is no upper clamp, so a stated hour is an hour.
    ///
    /// "Unstated" is not a synonym for the old ten-minute default: a long child is expected to
    /// keep working while it makes progress, and explicitly stated budgets are still enforced.
    pub wall_clock_ms: u64,
    /// Tool time the child would like, in seconds. `0` means **no stated total**: tool calls are
    /// bounded per call by the no-progress idle bound
    /// ([`DEFAULT_CHILD_TOOL_IDLE_SECONDS`]) instead of by a cumulative allowance. A stated total
    /// is clamped to at most an explicit wall clock, because a tool allowance larger than an
    /// explicit deadline is no bound at all.
    pub tool_seconds: u64,
}

impl TaskBudget {
    pub fn requests(model_requests: u64) -> TaskBudget {
        TaskBudget {
            model_requests,
            ..TaskBudget::default()
        }
    }

    pub fn with_wall_clock_ms(mut self, wall_clock_ms: u64) -> TaskBudget {
        self.wall_clock_ms = wall_clock_ms;
        self
    }

    pub fn with_tool_seconds(mut self, tool_seconds: u64) -> TaskBudget {
        self.tool_seconds = tool_seconds;
        self
    }
}

impl Default for TaskBudget {
    fn default() -> Self {
        TaskBudget {
            model_requests: 4,
            // Both time dimensions are **unstated** by default. A missing budget is not an
            // instruction to stop after ten minutes; it is the absence of an instruction, and
            // the child is bounded by progress, the shared pool and the parent's cancel scope.
            wall_clock_ms: 0,
            tool_seconds: 0,
        }
    }
}

/// One tool call a child made, as the wrapper that ran it saw it.
///
/// Four facts and no arguments: the name, **what** it was aimed at (the kernel's own
/// `ToolTarget`, which is a normalised target and never the parameter text), what came of it,
/// and how long it took. That is what the product's subtask view needs to say "this child read
/// `a.txt`, took 120 ms, and it worked" — and it is deliberately *not* a transcript: the
/// arguments are the parent's authorisation scope, not the child's biography.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ToolCallRecord {
    pub tool: String,
    /// `ToolTarget.target_kind` as the closed vocabulary spells it (`file`, `url`, `unknown`…).
    pub target_kind: String,
    /// `ToolTarget.normalized_target` when the tool named one; empty when it did not.
    pub target: String,
    /// `Outcome` as its closed vocabulary spells it (`succeeded`, `failed`, `outcome_unknown`).
    pub outcome: String,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub error_class: Option<String>,
    pub duration_ms: u64,
}

impl ToolCallRecord {
    /// How the read-only RPC hands one call to the product.
    pub fn to_view(&self) -> serde_json::Value {
        serde_json::json!({
            "tool": self.tool,
            "targetKind": self.target_kind,
            "target": self.target,
            "outcome": self.outcome,
            "errorClass": self.error_class,
            "durationMs": self.duration_ms,
        })
    }
}

/// The wall clock a child has spent inside tool calls, and the bound it is spending from.
/// One clock per child, written by the runner's tool wrapper (see
/// [`crate::tasks::runner`]) and read by the service at settlement.
///
/// Two modes, both enforced by the one clock so there is no second budget source:
///
/// * a **stated cumulative allowance** ([`ToolClock::new`]): every call adds up;
/// * **no stated total** ([`ToolClock::new_progress_gated`]): only a call that makes no progress
///   is bounded, and every completed call (or durable progress event) restarts that bound.
///
/// It is a clock rather than a counter for one reason: "1 of 300 seconds used" cannot say
/// *which* dimension ran out when the deadline fires, and a parent that is told only
/// "failed" has to guess whether to give the child more time or a different plan.
///
/// The same wrapper also keeps **the calls themselves** (`calls`): the clock already sees
/// every call the child made, so the child's own tool log costs no second instrument. The list
/// is capped at [`MAX_RECORDED_TOOL_CALLS`] so a pathological loop cannot grow it without limit.
#[derive(Debug)]
pub struct ToolClock {
    /// The stated cumulative allowance. `None` = no total was stated.
    limit_ms: Option<u64>,
    /// The per-call no-progress bound. Only set when there is no cumulative allowance.
    idle_ms: Option<u64>,
    spent_ms: AtomicU64,
    /// Time spent since the last progress event. Used as the idle bound when there is no total.
    since_progress_ms: AtomicU64,
    tripped: AtomicBool,
    last_tool: Mutex<Option<String>>,
    calls: Mutex<Vec<ToolCallRecord>>,
}

/// How many calls one child's log keeps. The cap is a memory bound, not a policy: a child
/// that made more calls than this has a bigger problem than a truncated list, and the
/// dropped-count is stated by [`ToolClock::record`]'s return value rather than hidden.
pub const MAX_RECORDED_TOOL_CALLS: usize = 256;

impl ToolClock {
    /// A stated cumulative allowance: time inside tools adds up across the whole child.
    pub fn new(limit_ms: u64) -> Arc<ToolClock> {
        Arc::new(ToolClock {
            limit_ms: Some(limit_ms),
            idle_ms: None,
            spent_ms: AtomicU64::new(0),
            since_progress_ms: AtomicU64::new(0),
            tripped: AtomicBool::new(false),
            last_tool: Mutex::new(None),
            calls: Mutex::new(Vec::new()),
        })
    }

    /// No stated total: one call may run for `idle_ms` without progress, and every completed
    /// call (or durable progress event) starts that bound again.
    pub fn new_progress_gated(idle_ms: u64) -> Arc<ToolClock> {
        Arc::new(ToolClock {
            limit_ms: None,
            idle_ms: Some(idle_ms),
            spent_ms: AtomicU64::new(0),
            since_progress_ms: AtomicU64::new(0),
            tripped: AtomicBool::new(false),
            last_tool: Mutex::new(None),
            calls: Mutex::new(Vec::new()),
        })
    }

    /// The stated cumulative allowance, or `None` when tool time is unbounded in total.
    pub fn limit_ms(&self) -> Option<u64> {
        self.limit_ms
    }

    /// The per-call no-progress bound, when that is the dimension in force.
    pub fn idle_limit_ms(&self) -> Option<u64> {
        self.idle_ms
    }

    pub fn spent_ms(&self) -> u64 {
        self.spent_ms.load(Ordering::SeqCst)
    }

    /// What one more tool call may run for. Zero means the allowance is gone.
    pub fn remaining(&self) -> Duration {
        match (self.limit_ms, self.idle_ms) {
            (Some(total), _) => Duration::from_millis(total.saturating_sub(self.spent_ms())),
            (None, Some(idle)) => Duration::from_millis(
                idle.saturating_sub(self.since_progress_ms.load(Ordering::SeqCst)),
            ),
            // No bound of either kind: this is not a licence to hang, it is the absence of an
            // implemented mode. Treat it as "no allowance" rather than as infinity.
            (None, None) => Duration::ZERO,
        }
    }

    /// Starts a **new run** of the same child: the run-scoped timing state is cleared, the call
    /// log is not.
    ///
    /// A resume is a new turn. It gets its own wall clock (the service arms a fresh timer from
    /// [`ChildLimits::wall_clock`]) and its own tool allowance — a trip from the previous run
    /// must not refuse the first tool call of this one, and `spent_ms` from the previous run
    /// must not be charged to this one. The requests it already spent stay spent in the shared
    /// pool (`BudgetPool::spent_by` is keyed by task id and is never cleared here): the pool is
    /// the account, the clock is the run.
    pub fn begin_run(&self) {
        self.spent_ms.store(0, Ordering::SeqCst);
        self.since_progress_ms.store(0, Ordering::SeqCst);
        self.tripped.store(false, Ordering::SeqCst);
        if let Ok(mut last) = self.last_tool.lock() {
            *last = None;
        }
    }

    /// Records time spent inside a tool. Called with the elapsed time of every call, the
    /// ones that finished and the one that was cut off.
    pub fn charge(&self, elapsed: Duration) {
        let millis = u64::try_from(elapsed.as_millis()).unwrap_or(u64::MAX);
        self.spent_ms.fetch_add(millis, Ordering::SeqCst);
        self.since_progress_ms.fetch_add(millis, Ordering::SeqCst);
    }

    /// A step the child made (a durable progress event, or a tool call that completed). It
    /// restarts the no-progress bound; it never changes a stated cumulative allowance.
    pub fn note_progress(&self) {
        if self.limit_ms.is_none() {
            self.since_progress_ms.store(0, Ordering::SeqCst);
        }
    }

    /// True when tool time has no stated total and is bounded per call by no-progress instead.
    pub fn is_progress_gated(&self) -> bool {
        self.limit_ms.is_none() && self.idle_ms.is_some()
    }

    /// Marks the allowance as used up, naming the tool that used it. Idempotent.
    pub fn trip(&self, tool: &str) {
        if !self.tripped.swap(true, Ordering::SeqCst) {
            if let Ok(mut last) = self.last_tool.lock() {
                *last = Some(tool.to_string());
            }
        }
    }

    /// Appends one call to the child's own log. Returns `false` when the cap was already
    /// reached and the call was **not** kept, so a reader can tell "no more calls" from
    /// "the list is full".
    pub fn record(&self, call: ToolCallRecord) -> bool {
        let Ok(mut calls) = self.calls.lock() else {
            return false;
        };
        if calls.len() >= MAX_RECORDED_TOOL_CALLS {
            return false;
        }
        calls.push(call);
        true
    }

    /// The calls this child made, in the order it made them.
    pub fn calls(&self) -> Vec<ToolCallRecord> {
        self.calls
            .lock()
            .map(|calls| calls.clone())
            .unwrap_or_default()
    }

    pub fn call_count(&self) -> usize {
        self.calls.lock().map(|calls| calls.len()).unwrap_or(0)
    }

    pub fn tripped(&self) -> bool {
        self.tripped.load(Ordering::SeqCst)
    }

    pub fn tripped_tool(&self) -> Option<String> {
        self.last_tool.lock().ok().and_then(|last| last.clone())
    }

    /// The one sentence a parent pays for when this dimension is what ended the child.
    pub fn limit_report(&self) -> String {
        let tool = self.tripped_tool().unwrap_or_else(|| "a tool".to_string());
        match (self.limit_ms, self.idle_ms) {
            (Some(limit_ms), _) => format!(
                "the child's tool-time allowance of {} ms ran out: {} ms was spent inside tool \
                 calls and `{}` was the call that used the rest. This is a failure, not a success, \
                 and nothing the child wrote was merged",
                limit_ms,
                self.spent_ms(),
                tool
            ),
            (None, Some(idle_ms)) => format!(
                "the child made no progress inside a tool for {} ms: `{}` was the call that was \
                 stopped for going quiet. This is a failure, not a success, and nothing the child \
                 wrote was merged",
                idle_ms, tool
            ),
            (None, None) => format!("the child's tool `{}` was stopped", tool),
        }
    }
}

/// What one child may spend in time, resolved **once** at spawn from the parent's ask, the
/// host's deadline and the owning turn's own stated wall clock, and then never re-derived.
///
/// Resolution rule, in one place so the receipt, the child's system section and the
/// enforcement all read the same numbers:
///
/// * wall clock = the stated ask, `deadlineMs` and the parent turn's effective total, whichever
///   is tightest, raised to [`MIN_CHILD_WALL_CLOCK_MS`] when it is non-zero. **Nothing stated
///   means no total wall clock** (`0`), not the old ten-minute default. A tighter `deadlineMs`
///   or parent bound wins over a looser ask: a cap is a cap, not a preference — and a child of
///   a turn that is itself bounded cannot be told it is unbounded. There is no upper clamp: an
///   explicit hour is enforced as an hour, never silently shortened to a legacy 30 minutes.
/// * tool time = the stated `budget.toolSeconds`, clamped to
///   [`MIN_CHILD_TOOL_SECONDS`]..=`wall clock / 1000` when a wall clock was stated. **Nothing
///   stated means no cumulative total**: one call is bounded by
///   [`DEFAULT_CHILD_TOOL_IDLE_SECONDS`] without progress, and every completed call resets it.
#[derive(Clone, Debug)]
pub struct ChildLimits {
    /// `0` = no total wall clock was stated or imposed.
    pub wall_clock_ms: u64,
    pub tool: Arc<ToolClock>,
}

impl ChildLimits {
    pub fn resolve(budget: &TaskBudget, deadline_ms: Option<u64>) -> ChildLimits {
        Self::resolve_with_parent(budget, deadline_ms, None)
    }

    /// Resolve against the **turn that owns the child** as well.
    ///
    /// `parent_wall_clock_ms` is the parent turn's effective total
    /// (`LoopConfig::wall_clock_limit_ms`): `None` = nobody stated one, so the child's own ask
    /// (or `deadline_ms`) is the only source. When it is stated it is a cap like `deadline_ms`
    /// — the tighter number wins, because a child cannot be promised more time than the turn
    /// it belongs to was given.
    pub fn resolve_with_parent(
        budget: &TaskBudget,
        deadline_ms: Option<u64>,
        parent_wall_clock_ms: Option<u64>,
    ) -> ChildLimits {
        let stated_wall = (budget.wall_clock_ms > 0).then_some(budget.wall_clock_ms);
        let stated_deadline = deadline_ms.filter(|cap| *cap > 0);
        let stated_parent = parent_wall_clock_ms.filter(|cap| *cap > 0);
        // "Unstated" stays unstated. Only a real ask, a real host deadline or a real parent
        // bound produces a total; the tightest one wins.
        let wall_clock_ms = [stated_wall, stated_deadline, stated_parent]
            .into_iter()
            .flatten()
            .min()
            .unwrap_or(0);
        let wall_clock_ms = if wall_clock_ms == 0 {
            0
        } else {
            // No upper clamp: a stated bound is executed as stated (the tool schema has no
            // maximum, and a silent 30-minute cap is exactly the kind of hidden ceiling this
            // resolution exists to remove). The floor is real: below it a deadline is a race
            // with spawn.
            wall_clock_ms.max(MIN_CHILD_WALL_CLOCK_MS)
        };
        let tool = if budget.tool_seconds == 0 {
            // No cumulative allowance: a stuck call is the thing to bound, not a productive
            // child's total. Each completed call is progress and restarts the idle bound.
            ToolClock::new_progress_gated(DEFAULT_CHILD_TOOL_IDLE_SECONDS.saturating_mul(1_000))
        } else {
            let wall_seconds = wall_clock_ms / 1_000;
            let tool_seconds =
                budget
                    .tool_seconds
                    .max(MIN_CHILD_TOOL_SECONDS)
                    .min(if wall_clock_ms > 0 {
                        wall_seconds.max(MIN_CHILD_TOOL_SECONDS)
                    } else {
                        u64::MAX
                    });
            ToolClock::new(tool_seconds.saturating_mul(1_000))
        };
        ChildLimits {
            wall_clock_ms,
            tool,
        }
    }

    /// The cumulative tool allowance, or `0` when tool time is bounded per call instead.
    pub fn tool_time_ms(&self) -> u64 {
        self.tool.limit_ms().unwrap_or(0)
    }

    /// The per-call no-progress bound, when that is the dimension in force.
    pub fn tool_idle_ms(&self) -> u64 {
        self.tool.idle_limit_ms().unwrap_or(0)
    }

    /// The total wall clock, or `None` when nobody stated one.
    pub fn wall_clock(&self) -> Option<Duration> {
        (self.wall_clock_ms > 0).then(|| Duration::from_millis(self.wall_clock_ms))
    }

    pub fn wall_clock_is_unlimited(&self) -> bool {
        self.wall_clock_ms == 0
    }

    pub fn tool_time_is_unlimited(&self) -> bool {
        self.tool.limit_ms().is_none()
    }
}

/// The `task.spawn` arguments, after parsing. The tool layer builds this from the model's
/// call; nothing downstream re-reads the JSON.
/// A batch's shared brief (F3 Task 1): what the whole batch is for, and what "done" means.
///
/// Written **once** by the parent and copied into every child's durable row, so the siblings
/// cannot be told different goals and the acceptance criteria cannot drift between them. An
/// item may *narrow* it (its own task, extra constraints/acceptance) — never replace it: a
/// child that redefines the goal is a different job, not a part of this one.
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ChildBrief {
    #[serde(default)]
    pub goal: String,
    #[serde(default)]
    pub constraints: Vec<String>,
    #[serde(default)]
    pub acceptance: Vec<String>,
}

impl ChildBrief {
    /// Nothing was said: no goal, no constraints, no acceptance.
    pub fn is_empty(&self) -> bool {
        self.goal.trim().is_empty() && self.constraints.is_empty() && self.acceptance.is_empty()
    }

    /// The shared brief with one item's own narrowing appended.
    ///
    /// The goal comes from the shared side **only**: an item's `goal` (if it wrote one) is not a
    /// second goal, and the item's text is already carried by its own instruction.
    pub fn narrowed_by(&self, item: &ChildBrief) -> ChildBrief {
        let mut constraints = self.constraints.clone();
        constraints.extend(item.constraints.iter().cloned());
        let mut acceptance = self.acceptance.clone();
        acceptance.extend(item.acceptance.iter().cloned());
        ChildBrief {
            goal: self.goal.clone(),
            constraints,
            acceptance,
        }
    }
}

/// The **execution target** a child was started with, as a durable fact (F3 Task 2).
///
/// Why it exists: a resume must continue the same child, and "the same child" includes what it
/// runs as. Re-deriving that from today's directory would let a model edit, a protocol change or
/// an endpoint move silently replace the brain of a child that already worked — so the target is
/// frozen here at spawn and a resume rebuilds the provider from **this**, not from the document.
///
/// What is deliberately **not** here: any credential. The key keeps travelling through the
/// per-connection environment variable (`PET_HARNESS_CONN_KEY_<digest>`); this record names the
/// connection, never its secret.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExecSnapshot {
    /// The adapter that actually served the child. Recorded so a reader can tell "same brain"
    /// from "same model id".
    pub provider: String,
    /// The role the child ran as, when it ran as one (CACHE Task 1).
    ///
    /// The role is part of the request's cache identity, so a resume that forgot it would put
    /// the continued work in a different cache domain than the work it continues. Absent on a
    /// row written before this field existed, and absent for a child that never had a role —
    /// the two are told apart by the task row's own `TaskIdentity`, never by today's directory.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub role_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub connection_id: Option<String>,
    pub model_id: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub protocol: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub base_url: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub context_window: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_output_tokens: Option<u64>,
    /// True when `max_output_tokens` is this build's **derived** ceiling rather than a fact a
    /// source stated (AUTO-MODEL Task A).
    ///
    /// Recorded so a resume — and a reader of the row — can tell "the model says 8192" from "we
    /// picked a quarter of the window because nobody said": the two look identical as numbers,
    /// and only one of them may be presented as a model fact. A row written before this field
    /// existed reads as `false`, which is what "nobody recorded a derivation" means.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub output_derived: bool,
    /// How this child's requests authenticated, frozen at spawn from the connection's own
    /// `authMode`.
    ///
    /// A string for the same reason [`ExecSnapshot::protocol`] is one: it is a **document
    /// fact** that a resume must be able to read and refuse by name, not a value this build
    /// coerces into whichever mode it happens to know. Absent means `bearer`, which covers two
    /// writers of the same fact: a row written before the field existed, and a `bearer` child,
    /// whose snapshot writes no field at all
    /// (`provider_factory::frozen_auth_mode` is the writing half of this reading rule).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub auth_mode: Option<String>,
    /// The model's `facts` object **as it was at spawn** (the declared capabilities). Empty =
    /// nothing was declared, which is a fact, not a default.
    #[serde(default)]
    pub facts: serde_json::Value,
    /// Why the automatic role model selector picked this target. Absent for a child that ran
    /// without an automatic selection (school off, parent's own model), and for rows written
    /// before this field existed. Contains no credentials or raw arguments.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub selection_reason: Option<String>,
    /// Summary of the candidates skipped before this one was selected, as the selector
    /// recorded them (names and reasons; never key values). Empty when nothing was skipped.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub excluded_candidates: Vec<String>,
}

impl ExecSnapshot {
    /// Everything a provider needs is here. A snapshot that cannot state protocol, endpoint and
    /// a window is **not** executable: a resume must refuse rather than guess. The ceiling is
    /// always written beside a window (stated, or derived and marked `output_derived`), so a row
    /// missing it is one written before that rule existed.
    pub fn is_executable(&self) -> bool {
        self.protocol
            .as_deref()
            .is_some_and(|text| !text.is_empty())
            && self
                .base_url
                .as_deref()
                .is_some_and(|text| !text.is_empty())
            && self.context_window.is_some()
            && self.max_output_tokens.is_some()
    }
}

/// One job of a batch: the spawn it would have been, plus the narrowing it adds to the brief.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct BatchItemRequest {
    pub request: SpawnRequest,
    /// Extra constraints/acceptance for this job only. The goal is never taken from here.
    pub brief: ChildBrief,
}

/// A batch the parent asked for (F3 Task 1): one shared brief, 2–4 role jobs.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct BatchRequest {
    pub shared: ChildBrief,
    pub items: Vec<BatchItemRequest>,
}

/// What happened to one input, in **input order**.
///
/// Exactly one of the two shapes: `started` with a `task_id`, or `not_started` with the reason.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct BatchItemOutcome {
    pub index: usize,
    pub role_id: String,
    pub task_id: Option<String>,
    /// Running **now**. A queued child is not started and not failed: see `queued`.
    pub started: bool,
    /// Accepted and waiting for a slot (F3 Task 2). `task_id` is real, `started` is false, and
    /// `error` is `None` — a queued item is neither running nor a miss.
    pub queued: bool,
    pub error: Option<String>,
}

/// The batch answer.
///
/// `refusal` = the whole call was refused **before any side effect** (then `items` is empty).
/// Otherwise every input has one entry, including the ones that could not start — a partly
/// started batch is a real outcome and each miss is named.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct BatchOutcome {
    pub refusal: Option<String>,
    pub items: Vec<BatchItemOutcome>,
}

impl BatchOutcome {
    pub fn started(&self) -> usize {
        self.items.iter().filter(|item| item.started).count()
    }
}

/// Where a child task came from.
///
/// Recorded on the spawn request, copied to the durable child row, and carried unchanged by a
/// resume. It is the only source for cost attribution: prompt wording and role ids are user
/// data, not provenance.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TaskOrigin {
    /// The model called `task.spawn` (or its batch form).
    #[default]
    ModelTaskSpawn,
    /// The harness's automatic whole-delivery reviewer (`fish_review`).
    AutoReviewer,
    /// A goals evaluator child started through `TaskService::spawn_evaluator`.
    GoalsEvaluator,
    /// A durable row written before `origin` existed. Never guessed from prompt or role.
    Unknown,
}

impl TaskOrigin {
    pub const ALL: &'static [TaskOrigin] = &[
        TaskOrigin::ModelTaskSpawn,
        TaskOrigin::AutoReviewer,
        TaskOrigin::GoalsEvaluator,
        TaskOrigin::Unknown,
    ];

    pub fn as_str(self) -> &'static str {
        match self {
            TaskOrigin::ModelTaskSpawn => "model_task_spawn",
            TaskOrigin::AutoReviewer => "auto_reviewer",
            TaskOrigin::GoalsEvaluator => "goals_evaluator",
            TaskOrigin::Unknown => "unknown",
        }
    }

    /// Parses a recorded value; a missing or unrecognised value is [`TaskOrigin::Unknown`].
    pub fn parse(value: Option<&str>) -> TaskOrigin {
        match value.map(str::trim) {
            Some("model_task_spawn") => TaskOrigin::ModelTaskSpawn,
            Some("auto_reviewer") => TaskOrigin::AutoReviewer,
            Some("goals_evaluator") => TaskOrigin::GoalsEvaluator,
            _ => TaskOrigin::Unknown,
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SpawnRequest {
    pub task: String,
    pub workspace_mode: WorkspaceMode,
    #[serde(default)]
    pub allowed_paths: Vec<String>,
    #[serde(default)]
    pub budget: TaskBudget,
    /// `deadlineMs`: the host's absolute wall-clock cap for this child, in milliseconds.
    ///
    /// It exists next to `budget.wallClockMs` because they answer two different questions.
    /// The budget is what the child *asks for*; this is what the host will *enforce* — the
    /// effective deadline is the tighter of the two ([`ChildLimits::resolve`]). `None` means
    /// "only the budget's number applies", which is what a caller that does not care writes.
    ///
    /// A child with no bound at all is not expressible: an unbounded child can hold a slot,
    /// a budget reservation and a process tree forever, which is exactly the hang this field
    /// was added to end (design §8.3 "deadline" is a gate for allowing subtasks at all).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub deadline_ms: Option<u64>,
    /// A legacy fish-school role hint. With the school off, `None` keeps the pre-school
    /// behaviour (the child runs on the parent's provider and records no role). With the school
    /// on, the harness picks a built-in role from the job and `workspaceMode` when this is
    /// `None`; a legacy id maps to the built-in template by its id or old kind.
    ///
    /// It is never a model: the automatic selector picks the connection/model from the committed
    /// directory, so a caller cannot name a model the user never configured.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub role_id: Option<String>,
    /// `detached`: the parent's **normal** end neither waits for this child nor cancels it
    /// (F3B Task C1). Accepted only while the fish school is on; the durable row records it, and
    /// that record — not today's configuration — is what the parent's finish is judged on.
    ///
    /// It is not a privilege: the child still holds a slot, still spends the shared pool, and a
    /// user Stop still stops it. All it changes is what the parent's *normal delivery* does.
    #[serde(default)]
    pub detach: bool,
    /// Who asked for this child. Defaults to [`TaskOrigin::ModelTaskSpawn`]; internal callers
    /// (`fish_review`, `spawn_evaluator`) stamp their own origin before the row is written.
    #[serde(default)]
    pub origin: TaskOrigin,
}

impl Default for SpawnRequest {
    fn default() -> Self {
        SpawnRequest {
            task: String::new(),
            workspace_mode: WorkspaceMode::ReadOnly,
            allowed_paths: Vec::new(),
            budget: TaskBudget::default(),
            deadline_ms: None,
            detach: false,
            role_id: None,
            origin: TaskOrigin::ModelTaskSpawn,
        }
    }
}

/// What a newly spawned child will really run as, as the runner states it.
///
/// It is a *statement by the thing that builds the child*, not a lookup: the service records
/// what it is told rather than re-deriving a model from the directory, because "what the
/// history says" and "what the child used" have to be the same sentence.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct ChildIdentity {
    pub provider: String,
    pub model_id: String,
    /// The connection that model belongs to, **when the runner knows it** (a role child knows:
    /// it built its provider from that connection). `None` = the runner cannot say, and the
    /// service then resolves the connection from the directory by model id — a fact from the
    /// document, not a guess, and `None` when that match is ambiguous.
    pub connection_id: Option<String>,
    /// The wire protocol of that connection, from the same resolution.
    pub protocol: Option<String>,
}

/// The durable execution-time snapshot of one child (design §13.1).
///
/// Every field is `Option` on purpose. A row written before these facts existed — or a spawn
/// without a role — reads as `None` = **unknown**, and unknown is rendered as `null` rather
/// than omitted: a reader must be able to tell "nobody recorded this" from "the value is
/// empty", and neither may ever be filled in from the *current* role directory.
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TaskIdentity {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub role_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub role_name: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub role_kind: Option<String>,
    /// The model the role was **configured** with at spawn (a different fact from
    /// [`TaskIdentity::connection_id`]/[`TaskIdentity::model_id`], which say what really ran).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub role_connection_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub role_model_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub provider: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub connection_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub model_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub protocol: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub config_revision: Option<u64>,
}

impl TaskIdentity {
    /// The role half of the snapshot, every field present (`null` = unknown).
    pub fn role_view(&self) -> serde_json::Value {
        serde_json::json!({
            "roleId": self.role_id,
            "name": self.role_name,
            "kind": self.role_kind,
            // What the role was configured with; `null` when no role was named (or when the
            // row is old enough that nobody recorded one).
            "modelRef": match (&self.role_connection_id, &self.role_model_id) {
                (Some(connection), Some(model)) => serde_json::json!({
                    "connectionId": connection,
                    "modelId": model,
                }),
                _ => serde_json::Value::Null,
            },
        })
    }

    /// The execution half: what the child really ran as, and which directory revision those
    /// facts were read from.
    pub fn identity_view(&self) -> serde_json::Value {
        serde_json::json!({
            "provider": self.provider,
            "connectionId": self.connection_id,
            "modelId": self.model_id,
            "protocol": self.protocol,
            "configRevision": self.config_revision,
        })
    }
}

/// How a child ended. `Conflict` is not a failure: it is a structured result saying two
/// children (or a child and the parent) disagree about the same path.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ResultKind {
    Committed,
    Conflict,
    Failed,
    Cancelled,
    /// The child started and its effect state cannot be established — a restart met it, or a
    /// kill landed in the window where the truth is unknown. Never re-run automatically.
    Unknown,
}

impl ResultKind {
    pub fn as_str(self) -> &'static str {
        match self {
            ResultKind::Committed => "committed",
            ResultKind::Conflict => "conflict",
            ResultKind::Failed => "failed",
            ResultKind::Cancelled => "cancelled",
            ResultKind::Unknown => "unknown",
        }
    }

    pub fn parse(text: &str) -> Option<ResultKind> {
        match text {
            "committed" => Some(ResultKind::Committed),
            "conflict" => Some(ResultKind::Conflict),
            "failed" => Some(ResultKind::Failed),
            "cancelled" => Some(ResultKind::Cancelled),
            "unknown" => Some(ResultKind::Unknown),
            _ => None,
        }
    }
}

/// What the child's own verifier said — recorded, never promoted.
///
/// A child's verifier is the child's business: it does not become the parent's acceptance,
/// because the parent is the only owner of its own turn's verdict (§16.3 反例).
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum VerificationState {
    Unverified,
    /// The child ran a verifier of its own and passed. Still not parent acceptance.
    ChildSelfReported,
    Failed,
    Inconclusive,
}

impl VerificationState {
    pub fn as_str(self) -> &'static str {
        match self {
            VerificationState::Unverified => "unverified",
            VerificationState::ChildSelfReported => "child_self_reported",
            VerificationState::Failed => "failed",
            VerificationState::Inconclusive => "inconclusive",
        }
    }

    pub fn parse(text: &str) -> Option<VerificationState> {
        match text {
            "unverified" => Some(VerificationState::Unverified),
            "child_self_reported" => Some(VerificationState::ChildSelfReported),
            "failed" => Some(VerificationState::Failed),
            "inconclusive" => Some(VerificationState::Inconclusive),
            _ => None,
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ChangeKind {
    Added,
    Modified,
    Deleted,
}

impl ChangeKind {
    pub fn as_str(self) -> &'static str {
        match self {
            ChangeKind::Added => "added",
            ChangeKind::Modified => "modified",
            ChangeKind::Deleted => "deleted",
        }
    }

    pub fn parse(text: &str) -> Option<ChangeKind> {
        match text {
            "added" => Some(ChangeKind::Added),
            "modified" => Some(ChangeKind::Modified),
            "deleted" => Some(ChangeKind::Deleted),
            _ => None,
        }
    }
}

/// One path a child (or the parent) touched, with the digests on both sides.
///
/// `before_sha` is what the file looked like in the child's base snapshot; `after_sha` is what
/// the child left. The merge rule compares both against the parent's current state, which is
/// how "the parent moved this file since the base" is detected instead of being overwritten.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ChangedPath {
    pub path: String,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub before_sha: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub after_sha: Option<String>,
    pub kind: ChangeKind,
}

impl ChangedPath {
    pub fn added(path: impl Into<String>, after_sha: impl Into<String>) -> ChangedPath {
        ChangedPath {
            path: path.into(),
            before_sha: None,
            after_sha: Some(after_sha.into()),
            kind: ChangeKind::Added,
        }
    }

    pub fn modified(
        path: impl Into<String>,
        before_sha: impl Into<String>,
        after_sha: impl Into<String>,
    ) -> ChangedPath {
        ChangedPath {
            path: path.into(),
            before_sha: Some(before_sha.into()),
            after_sha: Some(after_sha.into()),
            kind: ChangeKind::Modified,
        }
    }

    pub fn deleted(path: impl Into<String>, before_sha: impl Into<String>) -> ChangedPath {
        ChangedPath {
            path: path.into(),
            before_sha: Some(before_sha.into()),
            after_sha: None,
            kind: ChangeKind::Deleted,
        }
    }
}

/// One artifact a child produced, by reference. The parent receives the reference, never the
/// bytes: a child's full log is not something a parent's context should pay for.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ArtifactRef {
    pub path: String,
    pub sha256: String,
    pub bytes: u64,
}

/// What the parent gets back from a child.
///
/// Deliberately small: a summary, a reference the parent can re-read, the artifact references,
/// and the facts the merge needs. There is no field that carries the child's transcript.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TaskResult {
    pub task_id: TaskId,
    pub parent_turn_id: String,
    pub child_session_id: String,
    pub result_revision: u64,
    pub kind: ResultKind,
    pub summary: String,
    /// Where the full result lives (`task.read` reads it). The reference is the contract; the
    /// summary is the part the parent's context pays for.
    pub result_ref: String,
    pub artifact_refs: Vec<ArtifactRef>,
    pub verification_state: VerificationState,
    /// The workspace digest the child started from.
    pub base_digest: String,
    pub changed_paths: Vec<ChangedPath>,
    pub requests_used: u64,
}

pub(super) fn run_leaf(task_id: &str, run_index: u32) -> String {
    if run_index == 0 {
        task_id.to_owned()
    } else {
        format!("{task_id}--run{run_index}")
    }
}

impl TaskResult {
    /// The value a parent (or the UI) sees: summary plus references, no transcript.
    pub fn to_view(&self) -> serde_json::Value {
        serde_json::json!({
            "taskId": self.task_id,
            "parentTurnId": self.parent_turn_id,
            "childSessionId": self.child_session_id,
            "resultRevision": self.result_revision,
            "status": self.kind.as_str(),
            "summary": self.summary,
            "resultRef": self.result_ref,
            "artifactRefs": self.artifact_refs,
            "verificationState": self.verification_state.as_str(),
            // Named so nothing downstream can mistake it for the parent's own verdict.
            "verificationIndependence": "child_self_report",
            "baseDigest": self.base_digest,
            "changedPaths": self.changed_paths,
            "requestsUsed": self.requests_used,
        })
    }
}

/// Where a child is in its own state machine. Only [`crate::tasks::fold`] advances it.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ChildPhase {
    Spawned,
    /// Accepted by the parent but **not started**: the concurrency cap was already reached, so
    /// the child waits for a slot (F3 Task 2). A queued child holds **no** budget reservation and
    /// has run nothing; it is admitted in the order the parent asked for it, and a stop while it
    /// is still queued is recorded as `cancelled` with a `not started` summary — never as a
    /// failure of work it never did.
    Queued,
    Running,
    Settled,
    /// Started, and its effect state could not be established (restart, or a kill in the
    /// unknown window). Terminal: it is never resumed.
    Unknown,
}

impl ChildPhase {
    pub fn as_str(self) -> &'static str {
        match self {
            ChildPhase::Spawned => "spawned",
            ChildPhase::Queued => "queued",
            ChildPhase::Running => "running",
            ChildPhase::Settled => "settled",
            ChildPhase::Unknown => "unknown",
        }
    }

    pub fn parse(text: &str) -> Option<ChildPhase> {
        match text {
            "spawned" => Some(ChildPhase::Spawned),
            "queued" => Some(ChildPhase::Queued),
            "running" => Some(ChildPhase::Running),
            "settled" => Some(ChildPhase::Settled),
            "unknown" => Some(ChildPhase::Unknown),
            _ => None,
        }
    }

    pub fn is_terminal(self) -> bool {
        matches!(self, ChildPhase::Settled | ChildPhase::Unknown)
    }
}

/// A child as the fold knows it.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ChildState {
    pub task_id: TaskId,
    pub parent_turn_id: String,
    /// The **parent's** session, recorded at spawn so "is this cancel from the turn that owns
    /// the child" can be answered from the task record alone. The child's own session is a
    /// different id ([`ChildState::child_session_id`]) and would prove nothing about the caller.
    #[serde(default)]
    pub parent_session_id: String,
    pub child_session_id: String,
    pub workspace_mode: WorkspaceMode,
    pub phase: ChildPhase,
    pub reserved_requests: u64,
    /// The wall clock this child was actually given, after [`ChildLimits::resolve`] clamped
    /// the ask. `0` means **no total was stated or imposed**. Recorded here so a reader never
    /// has to re-derive it from the ask.
    pub wall_clock_ms: u64,
    /// The cumulative tool time this child was actually given, in milliseconds. `0` means no
    /// cumulative total; one call is bounded by the no-progress idle bound instead.
    pub tool_time_ms: u64,
    pub result: Option<TaskResult>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TaskEventKind {
    Spawned,
    Progress,
    Result,
    Merged,
    Cancelled,
}

impl TaskEventKind {
    pub fn as_str(self) -> &'static str {
        match self {
            TaskEventKind::Spawned => "task_spawned",
            TaskEventKind::Progress => "task_progress",
            TaskEventKind::Result => "task_result",
            TaskEventKind::Merged => "task_merged",
            TaskEventKind::Cancelled => "task_cancelled",
        }
    }
}

/// One line of the task history. Every line carries the five identity fields the design
/// requires (`taskId`, `parentTurnId`, `childSessionId`, `resultRevision`, and — for results —
/// the refs), so a consumer never has to join two streams to know who a fact belongs to.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TaskEvent {
    pub kind: TaskEventKind,
    pub task_id: TaskId,
    pub parent_turn_id: String,
    pub child_session_id: String,
    pub result_revision: u64,
    pub at_ms: u64,
    /// Reserved requests on a spawn, requests spent on progress, requests used on a result.
    pub units: u64,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub note: Option<String>,
}

impl TaskEvent {
    pub fn new(
        kind: TaskEventKind,
        task_id: impl Into<TaskId>,
        parent_turn_id: impl Into<String>,
        child_session_id: impl Into<String>,
        result_revision: u64,
        units: u64,
        note: Option<String>,
    ) -> TaskEvent {
        TaskEvent {
            kind,
            task_id: task_id.into(),
            parent_turn_id: parent_turn_id.into(),
            child_session_id: child_session_id.into(),
            result_revision,
            at_ms: pet_kernel::time::now_epoch_millis() as u64,
            units,
            note,
        }
    }
}

// ---------------------------------------------------------------------------
// Workspace facts
// ---------------------------------------------------------------------------

/// Every file under `root`, keyed by `/`-separated relative path, valued by content digest.
///
/// Symlinks are followed only where the metadata says the entry is a file, and a directory
/// that cannot be read contributes nothing rather than aborting the walk: a workspace digest
/// that panics on one unreadable directory is a digest nobody can compute twice.
pub fn file_shas(root: &Path) -> BTreeMap<String, String> {
    let mut out = BTreeMap::new();
    walk(root, root, &mut out, 0);
    out
}

fn walk(root: &Path, dir: &Path, out: &mut BTreeMap<String, String>, depth: usize) {
    // A workspace is a user's tree; eight levels of nesting is already unusual, and an
    // unbounded walk over a junction loop is how a digest call turns into a hang.
    if depth > 24 {
        return;
    }
    let Ok(entries) = std::fs::read_dir(dir) else {
        return;
    };
    for entry in entries.flatten() {
        let path = entry.path();
        let Ok(meta) = std::fs::metadata(&path) else {
            continue;
        };
        if meta.is_dir() {
            walk(root, &path, out, depth + 1);
            continue;
        }
        if !meta.is_file() {
            continue;
        }
        let Ok(bytes) = std::fs::read(&path) else {
            continue;
        };
        let relative = path
            .strip_prefix(root)
            .unwrap_or(&path)
            .to_string_lossy()
            .replace('\\', "/");
        out.insert(relative, sha256_digest(&bytes));
    }
}

/// The digest of an already-snapshotted file map: one number that changes when any file does.
pub fn tree_digest_from_files(files: &BTreeMap<String, String>) -> String {
    let mut canonical = String::new();
    for (path, sha) in files {
        canonical.push_str(path);
        canonical.push('\0');
        canonical.push_str(sha);
        canonical.push('\n');
    }
    sha256_digest(canonical.as_bytes())
}

/// The digest of a whole tree: one number that changes when any file in it does.
pub fn tree_digest(root: &Path) -> String {
    tree_digest_from_files(&file_shas(root))
}

/// What changed between two snapshots of the same tree, restricted to `allowed_paths`.
///
/// `allowed` empty means "the whole tree". A path outside the child's allowance can never
/// appear in the result, which is what makes `allowedPaths` an actual fence rather than an
/// argument the child is asked to respect.
pub fn diff_snapshots(
    base: &BTreeMap<String, String>,
    after: &BTreeMap<String, String>,
    allowed: &[String],
) -> Vec<ChangedPath> {
    let permitted = |path: &str| -> bool {
        allowed.is_empty()
            || allowed.iter().any(|prefix| {
                let prefix = prefix.trim_end_matches('/').replace('\\', "/");
                path == prefix || path.starts_with(&format!("{prefix}/"))
            })
    };
    let mut paths: Vec<&String> = base.keys().chain(after.keys()).collect();
    paths.sort();
    paths.dedup();
    let mut out = Vec::new();
    for path in paths {
        if !permitted(path) {
            continue;
        }
        match (base.get(path), after.get(path)) {
            (None, Some(sha)) => out.push(ChangedPath::added(path.clone(), sha.clone())),
            (Some(sha), None) => out.push(ChangedPath::deleted(path.clone(), sha.clone())),
            (Some(before), Some(after)) if before != after => out.push(ChangedPath::modified(
                path.clone(),
                before.clone(),
                after.clone(),
            )),
            _ => {}
        }
    }
    out
}

/// Copies a tree into `destination`. Used to give an `isolated_write` child its own snapshot:
/// the alternative the design explicitly rejects is a git worktree, because a child is not a
/// branch and a half-finished child must not be able to dirty the user's repository.
pub fn snapshot_tree(source: &Path, destination: &Path) -> std::io::Result<()> {
    std::fs::create_dir_all(destination)?;
    copy_dir(source, destination, 0)
}

fn copy_dir(source: &Path, destination: &Path, depth: usize) -> std::io::Result<()> {
    if depth > 24 {
        return Ok(());
    }
    for entry in std::fs::read_dir(source)?.flatten() {
        let from = entry.path();
        let to = destination.join(entry.file_name());
        let meta = match std::fs::metadata(&from) {
            Ok(meta) => meta,
            Err(_) => continue,
        };
        if meta.is_dir() {
            std::fs::create_dir_all(&to)?;
            copy_dir(&from, &to, depth + 1)?;
        } else if meta.is_file() {
            if let Some(parent) = to.parent() {
                std::fs::create_dir_all(parent)?;
            }
            std::fs::copy(&from, &to)?;
        }
    }
    Ok(())
}

/// A child-scoped id in the store's `namespace:opaque` form.
///
/// The store validates these (`pet_kernel::ids::is_namespaced_id`: exactly one `:`, an
/// alphanumeric head, `.[]~-` only after that), so a child session cannot simply be the parent's
/// id with a task id glued on — `session:parent::task::task:17` is refused as "not a namespaced
/// id", and it was (W16-D6 red 1). This function is the one place that composition happens, so the
/// rule lives in one line instead of in every caller's memory.
pub fn namespaced_child_id(namespace: &str, parent: &str, task_id: &str) -> String {
    let parent_name = parent
        .split_once(':')
        .map(|(_, name)| name)
        .unwrap_or(parent);
    let task_name = task_id
        .split_once(':')
        .map(|(_, name)| name)
        .unwrap_or(task_id);
    let mut opaque: String = String::with_capacity(parent_name.len() + task_name.len() + 2);
    for character in format!("{parent_name}--{task_name}").chars() {
        let keep = character.is_ascii_alphanumeric() || matches!(character, '.' | '_' | '~' | '-');
        opaque.push(if keep { character } else { '-' });
    }
    // The opaque part has to start with an alphanumeric character.
    if !opaque
        .chars()
        .next()
        .map(|first| first.is_ascii_alphanumeric())
        .unwrap_or(false)
    {
        opaque.insert(0, 'c');
    }
    let limit = 200usize;
    if opaque.len() > limit {
        opaque.truncate(limit);
    }
    format!("{namespace}:{opaque}")
}

/// The directory a child works in, under the parent's task root.
pub fn child_workspace(root: &Path, task_id: &str) -> PathBuf {
    root.join(task_id.replace(':', "_")).join("workspace")
}
