//! The three bounded-failure dimensions of `contracts/budget.md` §3–§5.
//!
//! A turn can sit comfortably inside its token, request and wall-clock ceilings and still
//! be doing nothing: re-reading one file, retrying one failing call, or looping through
//! steps that produce no new evidence. Those are *shape* failures, not *spend* failures,
//! and the budget record has always named them —
//! `crates/pet-loop/src/lib.rs`'s `notMetered` said, in so many words, that
//! `effective_progress`, `repeat_fingerprint` and `consecutive_failures` were dimensions
//! with no counter behind them. The reason codes existed in `pet-kernel` with no producer.
//! This module is the counter and the producer.
//!
//! ## Warning first (aligned with zcode's model-anomaly guard)
//!
//! Long tasks routinely revisit an unchanged file or retry a failing tool while working;
//! stopping on the third repeat or the third failure killed ordinary work. The guard now
//! works in the order zcode's `model-anomaly-fallbacks.md` describes:
//!
//! * the counters produce **model-visible warnings** at the configured steps
//!   (cumulative calls 5 / 10, repeat streaks 3 / 5 / 8, stall 12 / 24, failures 3 / 6 / 9
//!   by default). The model is told
//!   the tool name and the count, never the raw arguments;
//! * the defaults configure **no hard stop**: `max_repeats`, `max_stall_steps` and
//!   `max_consecutive_failures` are `0`, which means warnings only. A turn stops on one
//!   of these dimensions only when a caller explicitly sets that field to a positive
//!   value (for example through `--progress-repeat-stop N`), and the CLI requires an
//!   explicit stop to sit above the last warning step;
//! * user input/steering or effective progress resets the repeat streak, so trying again
//!   after a correction is not counted as the same loop.
//!
//! The contract's three rules that shape the code here:
//!
//! * **`effective_progress` counts stalls, not successes.** Ten different reads is
//!   `observed = 0`, not `10` (`contracts/budget.md` §2, fixture `S-TEN-ROUNDS-NOT-A-LIMIT`).
//!   That is the "10-round hard line" this repository already refused to reintroduce, so
//!   the field is named `stall_steps` and it only ever goes *up* on a step that added
//!   nothing.
//! * **A repeat call is compared by `toolName + argumentsDigest`** (zcode's model-anomaly
//!   definition: the same tool with the same stable input called consecutively). The
//!   `toolName + argumentsDigest + resultDigest` triple is still what `seen` uses for
//!   novelty/effective-progress and telemetry, but a result digest that changes between two
//!   identical calls does not break the repeat streak. Only read-only calls are folded: a
//!   write that repeats is evidence of going in circles and must be *shown*, never hidden
//!   (§4, rule B9 and the A-04 counter-example).
//! * **Failures are counted per class and reset per class.** One global counter would let a
//!   permission denial and a rate limit add up to a stop on a root cause neither of them
//!   has (§5). `observed` is the maximum over the classes, with the breakdown kept.
//!
//! This module is deliberately pure: no clock, no I/O, no turn handle. The caller feeds it
//! one finished step at a time and takes the warnings it queued for the model.

use std::collections::{HashMap, HashSet, VecDeque};

use pet_kernel::ports::PreparedCall;
use pet_tools::{Plan, PlanStatus, PLAN_TOOL};

use crate::prompt::DIMINISHING_RETURNS_GUIDANCE;
use serde::Serialize;
use serde_json::json;

/// The ceilings one turn runs under. Defaults live in [`ProgressLimits::default`].
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ProgressLimits {
    /// Consecutive steps that produced no new evidence before the turn is stopped.
    ///
    /// Warnings fire at [`ProgressLimits::stall_warning_thresholds`] first; this is the
    /// optional higher hard stop. `0` (the default) disables the hard stop so the
    /// dimension only warns. Not a round limit: a step that adds evidence resets it.
    pub max_stall_steps: u64,
    /// How often one read-only `toolName + argumentsDigest` call may repeat in a row before
    /// the turn is stopped — the optional doom-loop fallback, above the warning thresholds.
    /// `0` (the default) disables the hard stop so the dimension only warns.
    pub max_repeats: u64,
    /// How often one failure class may repeat in a row before the turn is stopped; `0`
    /// (the default) disables the hard stop so the dimension only warns.
    pub max_consecutive_failures: u64,
    /// Model-visible warning steps for a repeated call in this turn (ascending).
    pub cumulative_repeat_warning_thresholds: Vec<u64>,
    /// Model-visible warning steps for a repeated read-only fingerprint streak (ascending).
    pub repeat_warning_thresholds: Vec<u64>,
    /// Model-visible warning steps for consecutive steps without new evidence (ascending).
    pub stall_warning_thresholds: Vec<u64>,
    /// Model-visible warning steps for one failure class in a row (ascending).
    pub failure_warning_thresholds: Vec<u64>,
}

impl Default for ProgressLimits {
    fn default() -> Self {
        ProgressLimits {
            max_stall_steps: 0,
            max_repeats: 0,
            max_consecutive_failures: 0,
            cumulative_repeat_warning_thresholds: vec![5, 10],
            repeat_warning_thresholds: vec![3, 5, 8],
            stall_warning_thresholds: vec![12, 24],
            failure_warning_thresholds: vec![3, 6, 9],
        }
    }
}

/// Base units for narrowing dwell: default narrowing emits only at the third ladder
/// rung (`9 * base`) once per Focus per attempt. Associated constants stay compatible
/// with callers that name the base scales.
impl ProgressLimits {
    pub const PRIMARY_TARGET_WARNING: u64 = 6;
    pub const WRITE_CHURN_WARNING: u64 = 5;
    pub const CYCLE_ROUNDS_WARNING: usize = 3;
    pub const PLAN_DWELL_WARNING: u64 = 12;
}

/// The failure classes `contracts/budget.md` §5 separates. Kept as an enum rather than a
/// free string so a caller cannot invent a fifth class and quietly split a streak.
///
/// `Serialize` is here for the running reading (`readout::TurnBudgetReading`): the live
/// numbers travel on the transport's diagnostic channel, so the class has to have the same
/// spelling there as [`FailureClass::as_str`] gives it in the budget record.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, PartialOrd, Ord, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum FailureClass {
    /// The provider adapter's own classification: rate limit, network, protocol, auth,
    /// truncation.
    ProviderError,
    /// A tool whose outcome was `failed`.
    ToolFailure,
    /// A permission decision of `deny`, including an approval that expired unanswered.
    PermissionDenied,
    /// A verification verdict of `failed`.
    VerificationFailure,
}

impl FailureClass {
    /// The name this class carries in the budget record (`byClass`).
    pub fn as_str(self) -> &'static str {
        match self {
            FailureClass::ProviderError => "provider_error",
            FailureClass::ToolFailure => "tool_failure",
            FailureClass::PermissionDenied => "permission_denied",
            FailureClass::VerificationFailure => "verification_failure",
        }
    }
}

/// Why the ledger stopped the turn. The strings are the closed reason-code set in
/// `crates/pet-kernel/src/event.rs`; inventing a new one here would produce a code no
/// consumer classifies.
pub const REASON_STALL: &str = "budget_no_effective_progress";
pub const REASON_REPEAT: &str = "budget_repeat_fingerprint";
pub const REASON_FAILURES: &str = "budget_consecutive_failures";

/// Which warning the guard produced.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum ProgressWarningKind {
    RepeatedToolCall,
    CumulativeRepeatedToolCall,
    AttentionNarrowing,
    Stall,
    ConsecutiveFailures,
}

impl ProgressWarningKind {
    fn budget_reason(self) -> &'static str {
        match self {
            ProgressWarningKind::Stall => REASON_STALL,
            ProgressWarningKind::ConsecutiveFailures => REASON_FAILURES,
            ProgressWarningKind::RepeatedToolCall
            | ProgressWarningKind::CumulativeRepeatedToolCall
            | ProgressWarningKind::AttentionNarrowing => REASON_REPEAT,
        }
    }
}

/// Semantic trigger identity used for deduplication. Rendered prose is never a key:
/// two reminders with different ordinals can describe the same trigger, and two distinct
/// foci can legitimately render the same fact without either being a duplicate trigger.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub(crate) enum WarningIdentity {
    RepeatedTool {
        tool: String,
        threshold: u64,
    },
    CumulativeCall {
        call_key: String,
        threshold: u64,
    },
    Focus {
        focus: Focus,
    },
    Stall {
        threshold: u64,
    },
    Failure {
        class: FailureClass,
        tool: Option<String>,
        threshold: u64,
    },
}

/// One model-visible warning produced at a configured threshold.
///
/// It names the tool (when there is one) and the count; it never carries raw tool
/// arguments, which is what keeps a warning from echoing sensitive input into the prompt
/// or the diagnostic lane.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ProgressWarning {
    pub kind: ProgressWarningKind,
    pub observed_count: u64,
    pub threshold: u64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tool_name: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub failure_class: Option<FailureClass>,
    /// True when this warning is the last configured step (the step before the hard
    /// ceiling when one is configured), or a Focus's one-shot convergence rung.
    pub high_risk: bool,
    /// The exact text injected as a model-visible note.
    pub message: String,
    /// Stable call identity used to aggregate cumulative reminders without echoing arguments.
    #[serde(skip)]
    pub repeat_call_key: Option<String>,
    #[serde(skip)]
    pub(crate) identity: WarningIdentity,
}

/// The trigger identities admitted in the current user attempt.
#[derive(Debug, Default)]
pub(crate) struct InjectedNotes {
    admitted: HashSet<WarningIdentity>,
}

impl InjectedNotes {
    pub(crate) fn admit(&mut self, warning: &ProgressWarning) -> bool {
        self.admitted.insert(warning.identity.clone())
    }

    /// An explicit user message starts a new attempt: trigger identities and the counts they
    /// name are reset together.
    pub(crate) fn restart(&mut self) {
        self.admitted.clear();
    }
}

/// One finished step, as the ledger sees it.#[derive(Clone, Debug, PartialEq, Eq)]
pub struct StepOutcome<'a> {
    /// The tool this step called.
    pub tool_name: &'a str,
    /// `argumentsDigest` of the call, as recorded on the event.
    pub arguments_digest: &'a str,
    /// `resultDigest` of the answer, as recorded on the event. Used for novelty (`seen`)
    /// and telemetry; not part of the repeat-call comparison key.
    pub result_digest: &'a str,
    /// Whether the tool is read-only. Only read-only calls may reach the repeat ceiling;
    /// writes are still counted for novelty (see [`ProgressLedger::record`]).
    pub read_only: bool,
    /// Whether this step added evidence the turn did not have: a new file, a new
    /// operation state, a changed file digest, a changed test/verification result.
    ///
    /// Supplied by the caller, not derived here, because three of the contract's five
    /// kinds of progress are not tool triples at all (`contracts/budget.md` §3).
    pub effective_progress: bool,
    /// The failure this step ended in, when it ended in one.
    pub failure: Option<FailureClass>,
}

/// What the ledger observed after one step.
///
/// `Serialize` is the live half of the same reading: [`ProgressLedger::reading`] is what the
/// turn reports while it runs (`readout::TurnBudgetReading`), and the three shape counters
/// there are these three fields, not a second derivation of them.
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ProgressReading {
    /// Consecutive steps without new evidence. The `effective_progress` dimension's
    /// `observed`.
    pub stall_steps: u64,
    /// The highest single `toolName + argumentsDigest` call streak. The
    /// `repeat_fingerprint` dimension's `observed`.
    pub max_repeats: u64,
    /// The highest single-class streak. The `consecutive_failures` dimension's `observed`.
    pub max_consecutive_failures: u64,
    /// Per-class streaks, kept so a reader can see which root cause it was.
    pub failures_by_class: Vec<(FailureClass, u64)>,
    /// The reason code to stop the turn with, once a hard ceiling is crossed. Warnings do
    /// not set this: only a final stop does.
    pub triggered: Option<&'static str>,
    /// Warnings emitted so far this turn, in order. Skipped when empty so the diagnostic
    /// JSON for an ordinary turn stays the same shape.
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub warnings: Vec<ProgressWarning>,
}

/// Retain only digests of primary arguments, never the script, path or plan text.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub(crate) enum Focus {
    Target(String),
    Write(String),
    Cycle(Vec<String>),
    PlanItem(String),
}

impl Focus {
    fn from_call(call: &PreparedCall, succeeded: bool) -> Option<Self> {
        let tool = call.tool_name.as_str();
        let args = &call.arguments;
        let path = call
            .target
            .normalized_target
            .as_deref()
            .or_else(|| args["path"].as_str());
        let primary = match tool {
            // One cross-tool key; a write must not also generate a generic path reminder.
            "fs.write" | "fs.edit" | "doc.replace" => {
                let path = path?;
                return succeeded
                    .then(|| Self::Write(pet_kernel::canonical::sha256_hex(path.as_bytes())));
            }
            "exec.run" | "exec.start" => {
                let exec = call.exec.as_ref()?;
                let program = exec.resolved_executable.as_ref().unwrap_or(&exec.program);
                let argv = args["args"].as_array();
                let first = argv.and_then(|a| a.first()).and_then(|v| v.as_str());
                // A switch such as `-c` is not a script name. Keep the full argv in that case.
                if first.is_some_and(|arg| {
                    arg.starts_with('-') || arg.starts_with('/') && arg.len() == 2
                }) {
                    json!([program, exec.cwd, argv])
                } else {
                    json!([program, exec.cwd, first])
                }
            }
            "fs.search" | "fs.glob" => json!([path, args["pattern"].as_str()?]),
            "fs.read" | "fs.list" | "doc.read" => json!(path?),
            _ => json!(args["url"]
                .as_str()
                .or_else(|| args["query"].as_str())
                .or_else(|| args["path"].as_str())?),
        };
        pet_kernel::canonical::payload_digest(&json!([tool, primary]))
            .ok()
            .map(Self::Target)
    }

    fn warning(&self, tool: &str, count: u64) -> ProgressWarning {
        let tool = prefix(tool, 128);
        let fact = match self {
            Self::Target(_) if matches!(tool.as_str(), "exec.run" | "exec.start") => {
                format!("`{tool}` has run the same command target {count} times")
            }
            Self::Target(_) => format!("`{tool}` has been called on the same target {count} times"),
            Self::Write(_) => format!("You have written or edited the same path {count} times"),
            Self::Cycle(names) => format!("The {}-tool sequence has repeated for {count} rounds", names.len()),
            Self::PlanItem(_) => format!("The same plan item has been in progress for {count} tool calls without a plan update"),
        };
        ProgressWarning {
            kind: ProgressWarningKind::AttentionNarrowing,
            observed_count: count,
            threshold: count,
            tool_name: Some(tool),
            failure_class: None,
            high_risk: false,
            message: format!("Attention narrowing: {fact} this turn. You may be spending too long on one local detail. Restate the original goal and check what remains undelivered. Then choose one: accept the current result and move on, state the unmet acceptance criterion, or switch approaches. {DIMINISHING_RETURNS_GUIDANCE}"),
            repeat_call_key: None,
            identity: WarningIdentity::Focus { focus: self.clone() },
        }
    }
}

#[derive(Clone, Debug, Default)]
struct Narrowing {
    counts: HashMap<Focus, u64>,
    recent: VecDeque<String>,
    active_item: Option<(Focus, u64)>,
    active_item_paused: bool,
    /// Foci whose deep third-rung convergence note has already been sent in this attempt.
    /// Ordinary 6/18 and 5/15 notes showed near-zero replanning in S3/S5 while costing ~1 KB
    /// each, so default narrowing keeps only one high-risk checkpoint cue per Focus.
    converged: HashSet<Focus>,
    /// Current repeating tool-cycle key and how many calls into that repetition we are;
    /// the convergence rung is the ninth cycle multiple (27 rounds for a 2-tool cycle).
    cycle_progress: Option<(Focus, u64)>,
}

fn next_narrowing_threshold(base: u64, emitted: u32) -> u64 {
    let mut threshold = base;
    for _ in 0..emitted {
        threshold = threshold.saturating_mul(3);
    }
    threshold
}

impl Narrowing {
    fn cycle(&mut self, tool: &str) -> Option<Focus> {
        const ROUNDS: usize = ProgressLimits::CYCLE_ROUNDS_WARNING;
        const MAX_PERIOD: usize = 4;
        if ROUNDS < 2 {
            return None;
        }
        self.recent.push_back(tool.to_owned());
        if self.recent.len() > MAX_PERIOD * ROUNDS {
            self.recent.pop_front();
        }
        let names = self.recent.make_contiguous();
        for period in 2..=MAX_PERIOD {
            let Some(start) = names.len().checked_sub(period * ROUNDS) else {
                break;
            };
            let window = &names[start..];
            let pattern = &window[..period];
            if pattern.iter().all(|name| name == &pattern[0])
                || !window.chunks_exact(period).all(|chunk| chunk == pattern)
            {
                continue;
            }
            // ABABAB and BABABA are the same loop, including after a break.
            let canonical = (0..period)
                .map(|shift| {
                    let mut rotation = pattern.to_vec();
                    rotation.rotate_left(shift);
                    rotation
                })
                .min()?;
            return Some(Focus::Cycle(canonical));
        }
        None
    }

    fn observe(
        &mut self,
        call: &PreparedCall,
        succeeded: bool,
        exact_repeat: bool,
    ) -> Option<ProgressWarning> {
        let tool = call.tool_name.as_str();
        if tool == PLAN_TOOL && succeeded {
            self.recent.clear();
            self.cycle_progress = None;
            return None;
        }
        let target = Focus::from_call(call, succeeded).map(|key| {
            let base = match key {
                Focus::Write(_) => ProgressLimits::WRITE_CHURN_WARNING,
                _ => ProgressLimits::PRIMARY_TARGET_WARNING,
            };
            let count = self.counts.entry(key.clone()).or_default();
            *count = count.saturating_add(1);
            (key, base, *count)
        });
        let plan = if self.active_item_paused {
            None
        } else {
            self.active_item.as_mut().map(|(key, count)| {
                *count = count.saturating_add(1);
                (key.clone(), ProgressLimits::PLAN_DWELL_WARNING, *count)
            })
        };
        let detected_cycle = self.cycle(tool);
        let cycle = detected_cycle.clone().map(|key| {
            let period = match &key {
                Focus::Cycle(names) => names.len() as u64,
                _ => 2,
            };
            let base = (ProgressLimits::CYCLE_ROUNDS_WARNING as u64).saturating_mul(period);
            let count = match &mut self.cycle_progress {
                Some((current, count)) if *current == key => {
                    *count = count.saturating_add(1);
                    *count
                }
                _ => {
                    self.cycle_progress = Some((key.clone(), base));
                    base
                }
            };
            (key, base, count)
        });
        if detected_cycle.is_none() {
            self.cycle_progress = None;
        }
        if exact_repeat {
            return None;
        }
        for (key, base, count) in [target, plan, cycle].into_iter().flatten() {
            if count < next_narrowing_threshold(base, 2) || self.converged.contains(&key) {
                continue;
            }
            self.converged.insert(key.clone());
            let shown = match &key {
                Focus::Cycle(names) => count / (names.len() as u64).max(1),
                _ => count,
            };
            let mut warning = key.warning(tool, shown);
            warning.high_risk = true;
            return Some(warning);
        }
        None
    }

    fn reset_attempt(&mut self) {
        self.counts.clear();
        self.recent.clear();
        if let Some((_, count)) = self.active_item.as_mut() {
            *count = 0;
        }
        self.cycle_progress = None;
        self.converged.clear();
    }
}

/// The counters behind [`ProgressReading`].
#[derive(Clone, Debug)]
pub struct ProgressLedger {
    limits: ProgressLimits,
    narrowing: Narrowing,
    stall_steps: u64,
    /// fingerprint → (times seen, read_only). Cumulative, for novelty (`has_seen`) and the
    /// persisted fingerprint history; the consecutive streak lives separately.
    seen: HashMap<String, (u64, bool)>,
    /// Consecutive identical-call streak (`toolName + argumentsDigest`). Only read-only calls
    /// take part in warnings and the repeat ceiling; any other step or an explicit reset
    /// clears it.
    repeat_streak: u64,
    repeat_streak_key: Option<String>,
    repeat_next_warning: usize,
    cumulative_call_counts: HashMap<String, u64>,
    cumulative_repeat_next_warning: HashMap<String, usize>,
    repeat_max: u64,
    stall_next_warning: usize,
    failure_streaks: HashMap<(FailureClass, Option<String>), u64>,
    warnings: Vec<ProgressWarning>,
    pending_warnings: VecDeque<ProgressWarning>,
    checkpoint_request: Option<String>,
    checkpoint_reason: Option<&'static str>,
    triggered: Option<&'static str>,
    generation: u64,
}

/// Sorts, deduplicates and drops zero warning steps, then drops any step that an enabled
/// hard stop (`stop > 0`) would preempt.
fn normalize_thresholds(thresholds: &mut Vec<u64>, stop: u64) {
    thresholds.sort_unstable();
    thresholds.dedup();
    thresholds.retain(|threshold| *threshold > 0 && (stop == 0 || *threshold < stop));
}

impl ProgressLedger {
    pub fn new(mut limits: ProgressLimits) -> Self {
        // A warning step at or above an enabled hard stop can never be reached; drop it so a
        // directly constructed `ProgressLimits` obeys the same invariant the CLI enforces.
        // Zero and duplicate steps are dropped for every dimension: zero would fire on the
        // first call, duplicates would emit two identical notes at the same count.
        // The cumulative reminder has no stop of its own: it fires on interleaved calls,
        // where no consecutive streak ever reaches `max_repeats`.
        normalize_thresholds(&mut limits.cumulative_repeat_warning_thresholds, 0);
        normalize_thresholds(&mut limits.repeat_warning_thresholds, limits.max_repeats);
        normalize_thresholds(&mut limits.stall_warning_thresholds, limits.max_stall_steps);
        normalize_thresholds(
            &mut limits.failure_warning_thresholds,
            limits.max_consecutive_failures,
        );
        ProgressLedger {
            limits,
            narrowing: Narrowing::default(),
            stall_steps: 0,
            seen: HashMap::new(),
            repeat_streak: 0,
            repeat_streak_key: None,
            repeat_next_warning: 0,
            cumulative_call_counts: HashMap::new(),
            cumulative_repeat_next_warning: HashMap::new(),
            repeat_max: 0,
            stall_next_warning: 0,
            failure_streaks: HashMap::new(),
            warnings: Vec::new(),
            pending_warnings: VecDeque::new(),
            checkpoint_request: None,
            checkpoint_reason: None,
            triggered: None,
            generation: 0,
        }
    }

    pub(crate) fn generation(&self) -> u64 {
        self.generation
    }

    pub(crate) fn acknowledge(&mut self) {
        self.triggered = None;
        self.stall_steps = 0;
        self.failure_streaks.clear();
        self.stall_next_warning = 0;
        // The repeat streak is deliberately kept: a checkpoint's "try another step" followed
        // by the very same unchanged call is still the same loop, not fresh work. Only
        // effective progress or an explicit user input breaks it.
        self.checkpoint_request = None;
        self.checkpoint_reason = None;
    }

    /// A new user input/steering arrived. Per-attempt streaks, cumulative counts and focus
    /// ladders start from zero so a reminder emitted after the correction names fresh facts.
    pub fn note_user_input(&mut self) {
        self.repeat_streak = 0;
        self.repeat_streak_key = None;
        self.repeat_next_warning = 0;
        self.cumulative_call_counts.clear();
        self.cumulative_repeat_next_warning.clear();
        self.failure_streaks.clear();
        self.stall_steps = 0;
        self.stall_next_warning = 0;
        self.narrowing.reset_attempt();
        self.pending_warnings.clear();
        self.checkpoint_request = None;
        self.checkpoint_reason = None;
    }

    /// The fingerprint the contract defines: the triple, not the call on its own.
    ///
    /// Built from the two digests already on the event, so this cannot drift from what was
    /// recorded: there is no second hashing scheme here to disagree with `g1-cjson-v1`.
    /// This triple owns novelty (`has_seen`) and the persisted fingerprint history.
    pub fn fingerprint(tool_name: &str, arguments_digest: &str, result_digest: &str) -> String {
        format!("{tool_name}\u{1f}{arguments_digest}\u{1f}{result_digest}")
    }

    /// The repeat-call key: `toolName + argumentsDigest`, the zcode repeated-tool-call
    /// definition. A changed result digest does not make a different call; a changed input
    /// or tool does.
    pub fn call_key(tool_name: &str, arguments_digest: &str) -> String {
        format!("{tool_name}\u{1f}{arguments_digest}")
    }

    /// Feed one finished step. Returns the reading after it.
    ///
    /// **Two separate facts, two separate inputs.** Stall comes from the caller's
    /// `effective_progress`; repeats come from the `toolName + argumentsDigest` call key
    /// this module builds itself. They must not be derived from each other: fixture
    /// `S-TEN-ROUNDS-NOT-A-LIMIT` requires ten different reads to be zero stall, while a
    /// step can add no evidence *without* repeating a call at all (re-explaining a
    /// conclusion in new words, a heartbeat, a diagnostic) — and a stall counter fed from
    /// novelty would call those progress.
    ///
    /// Once a hard ceiling has been crossed the ledger stays triggered: the caller may keep
    /// recording (a turn can have calls in flight when the decision lands) but the answer
    /// never goes back to `None`, because "it recovered for one step" is not a reason to
    /// un-stop a turn that is about to be settled. Warnings never set `triggered`.
    pub fn record(&mut self, step: &StepOutcome<'_>) -> ProgressReading {
        self.record_tool_step(step, step.failure.is_none(), None)
    }

    /// Folds the plan the model just recorded into the dwell counter.
    ///
    /// Only a *different* in-progress item is evidence that the turn's focus moved. The plan
    /// tool is the model's own statement: restating the same item in new words, reporting
    /// delivery checks, or finishing a different row says nothing about how long the active
    /// item has been in progress. A plan with no single active item pauses accrual without
    /// forgetting the last focus, so toggling a parallel item or reopening the same id cannot
    /// clear the count either.
    pub(crate) fn note_plan_update(&mut self, plan: &Plan) {
        // The plan permits several parallel items. Only a single active item is unambiguous.
        let mut active = plan
            .items
            .iter()
            .filter(|item| item.status == PlanStatus::InProgress);
        let next = match (active.next(), active.next()) {
            (Some(item), None) => Some(Focus::PlanItem(pet_kernel::canonical::sha256_hex(
                item.id.as_bytes(),
            ))),
            _ => None,
        };
        let Some(next) = next else {
            self.narrowing.active_item_paused = true;
            return;
        };
        if !matches!(
            (&self.narrowing.active_item, &next),
            (Some((current, _)), next) if current == next
        ) {
            self.narrowing.active_item = Some((next, 0));
        }
        self.narrowing.active_item_paused = false;
    }

    pub(crate) fn record_tool_step(
        &mut self,
        step: &StepOutcome<'_>,
        succeeded: bool,
        prepared: Option<&PreparedCall>,
    ) -> ProgressReading {
        if step.effective_progress {
            self.stall_steps = 0;
            self.stall_next_warning = 0;
            self.generation = self.generation.saturating_add(1);
            self.repeat_streak = 0;
            self.repeat_streak_key = None;
            self.repeat_next_warning = 0;
        } else {
            self.stall_steps = self.stall_steps.saturating_add(1);
        }
        let key = Self::fingerprint(step.tool_name, step.arguments_digest, step.result_digest);
        let times_before = self.seen.get(&key).map(|(count, _)| *count).unwrap_or(0);
        // Cumulative reminder: every tool call counts, read-only or not. The
        // edit-then-verify cycle alternates a write with a check, so a counter that only
        // saw read-only calls would stay at zero for the exact loop it exists to notice.
        let cumulative_call = Self::call_key(step.tool_name, step.arguments_digest);
        let cumulative_count = {
            let count = self
                .cumulative_call_counts
                .entry(cumulative_call)
                .or_insert(0);
            *count = count.saturating_add(1);
            *count
        };
        // A triple cannot switch class between calls: the same tool with the same arguments
        // producing the same bytes is the same kind of call every time.
        self.seen.insert(
            key.clone(),
            (times_before.saturating_add(1), step.read_only),
        );

        if step.read_only {
            let call = Self::call_key(step.tool_name, step.arguments_digest);
            if self.repeat_streak_key.as_deref() == Some(call.as_str()) {
                self.repeat_streak = self.repeat_streak.saturating_add(1);
            } else {
                self.repeat_streak_key = Some(call);
                self.repeat_streak = 1;
                self.repeat_next_warning = 0;
            }
            if self.repeat_streak > self.repeat_max {
                self.repeat_max = self.repeat_streak;
            }
        } else {
            // A write is not a repeat candidate, and it breaks a consecutive read streak.
            self.repeat_streak = 0;
            self.repeat_streak_key = None;
            self.repeat_next_warning = 0;
        }

        let failure_count = if let Some(class) = step.failure {
            let tool = (class == FailureClass::ToolFailure).then(|| step.tool_name.to_owned());
            let streak = self.failure_streaks.entry((class, tool)).or_default();
            *streak = streak.saturating_add(1);
            *streak
        } else {
            if succeeded {
                self.failure_streaks
                    .remove(&(FailureClass::ToolFailure, Some(step.tool_name.to_owned())));
                self.failure_streaks
                    .remove(&(FailureClass::ProviderError, None));
            }
            0
        };

        self.emit_warnings(step, cumulative_count, failure_count);

        if let Some(call) = prepared {
            // The exact-call guard owns this input from its first warning onward, including
            // the gap between cumulative steps 5 and 10. Still count the underlying work.
            let exact_repeat = self.repeat_next_warning > 0
                || self
                    .limits
                    .cumulative_repeat_warning_thresholds
                    .first()
                    .is_some_and(|first| cumulative_count >= *first);
            if let Some(warning) = self.narrowing.observe(call, succeeded, exact_repeat) {
                self.warnings.push(warning.clone());
                self.pending_warnings.push_back(warning);
            }
        } else {
            self.narrowing.recent.clear();
        }

        if self.triggered.is_none() {
            if self.limits.max_stall_steps > 0 && self.stall_steps >= self.limits.max_stall_steps {
                self.triggered = Some(REASON_STALL);
            } else if step.read_only
                && self.limits.max_repeats > 0
                && self.repeat_streak >= self.limits.max_repeats
            {
                self.triggered = Some(REASON_REPEAT);
            } else if self.limits.max_consecutive_failures > 0
                && self.failure_streaks.values().copied().max().unwrap_or(0)
                    >= self.limits.max_consecutive_failures
            {
                self.triggered = Some(REASON_FAILURES);
            }
        }

        self.reading()
    }

    fn emit_warnings(&mut self, step: &StepOutcome<'_>, cumulative_count: u64, failure_count: u64) {
        let mut produced: Vec<ProgressWarning> = Vec::new();

        if !self.limits.cumulative_repeat_warning_thresholds.is_empty() {
            let call = Self::call_key(step.tool_name, step.arguments_digest);
            let next = self
                .cumulative_repeat_next_warning
                .entry(call.clone())
                .or_insert(0);
            while *next < self.limits.cumulative_repeat_warning_thresholds.len()
                && cumulative_count >= self.limits.cumulative_repeat_warning_thresholds[*next]
            {
                let threshold = self.limits.cumulative_repeat_warning_thresholds[*next];
                *next += 1;
                let tool: String = step.tool_name.chars().take(128).collect();
                produced.push(ProgressWarning {
                    kind: ProgressWarningKind::CumulativeRepeatedToolCall,
                    observed_count: cumulative_count,
                    threshold,
                    tool_name: Some(tool.clone()),
                    failure_class: None,
                    high_risk: false,
                    message: format!(
                        "Repeated call reminder: `{tool}` with the same arguments has been called {cumulative_count} times this turn. If the workspace has not changed since the last result, reuse that result instead of rerunning it; if this call checks new changes, continue rebuilding or rechecking."
                    ),
                    repeat_call_key: Some(call.clone()),
                    identity: WarningIdentity::CumulativeCall {
                        call_key: call.clone(),
                        threshold,
                    },
                });
            }
        }

        if step.read_only && !self.limits.repeat_warning_thresholds.is_empty() {
            while self.repeat_next_warning < self.limits.repeat_warning_thresholds.len()
                && self.repeat_streak
                    >= self.limits.repeat_warning_thresholds[self.repeat_next_warning]
            {
                let threshold = self.limits.repeat_warning_thresholds[self.repeat_next_warning];
                let high_risk =
                    self.repeat_next_warning + 1 == self.limits.repeat_warning_thresholds.len();
                self.repeat_next_warning += 1;
                let tool: String = step.tool_name.chars().take(128).collect();
                let stop = stop_clause(self.limits.max_repeats, true);
                produced.push(ProgressWarning {
                    kind: ProgressWarningKind::RepeatedToolCall,
                    observed_count: self.repeat_streak,
                    threshold,
                    tool_name: Some(tool.clone()),
                    failure_class: None,
                    high_risk,
                    message: format!(
                        "Repeated tool call warning: `{tool}` was called with the same \
                         arguments {} times in a row (warning threshold {threshold}; {stop}). \
                         Do not repeat this call: change the arguments or take a different \
                         next step.",
                        self.repeat_streak
                    ),
                    repeat_call_key: None,
                    identity: WarningIdentity::RepeatedTool {
                        tool: tool.clone(),
                        threshold,
                    },
                });
            }
        }

        if !self.limits.stall_warning_thresholds.is_empty() {
            while self.stall_next_warning < self.limits.stall_warning_thresholds.len()
                && self.stall_steps >= self.limits.stall_warning_thresholds[self.stall_next_warning]
            {
                let threshold = self.limits.stall_warning_thresholds[self.stall_next_warning];
                let high_risk =
                    self.stall_next_warning + 1 == self.limits.stall_warning_thresholds.len();
                self.stall_next_warning += 1;
                let stop = stop_clause(self.limits.max_stall_steps, false);
                produced.push(ProgressWarning {
                    kind: ProgressWarningKind::Stall,
                    observed_count: self.stall_steps,
                    threshold,
                    tool_name: None,
                    failure_class: None,
                    high_risk,
                    message: format!(
                        "No effective progress warning: {} consecutive steps added no new \
                         evidence (warning threshold {threshold}; {stop}). Try a different \
                         approach instead of repeating steps that teach nothing.",
                        self.stall_steps
                    ),
                    repeat_call_key: None,
                    identity: WarningIdentity::Stall { threshold },
                });
            }
        }

        if let (Some(class), Ok(index)) = (
            step.failure,
            self.limits
                .failure_warning_thresholds
                .binary_search(&failure_count),
        ) {
            let high_risk = index + 1 == self.limits.failure_warning_thresholds.len();
            let stop = stop_clause(self.limits.max_consecutive_failures, false);
            let tool_name =
                (class == FailureClass::ToolFailure).then(|| prefix(step.tool_name, 128));
            let subject = tool_name.as_deref().unwrap_or(class.as_str());
            let message = format!(
                "Consecutive failure warning: {subject} failed {failure_count} times in a row (warning \
                 threshold {failure_count}; {stop}). Fix the root cause or change approach before retrying."
            );
            produced.push(ProgressWarning {
                kind: ProgressWarningKind::ConsecutiveFailures,
                observed_count: failure_count,
                threshold: failure_count,
                tool_name: tool_name.clone(),
                failure_class: Some(class),
                high_risk,
                message,
                repeat_call_key: None,
                identity: WarningIdentity::Failure {
                    class,
                    tool: tool_name,
                    threshold: failure_count,
                },
            });
        }

        let has_consecutive_repeat_warning = produced
            .iter()
            .any(|warning| warning.kind == ProgressWarningKind::RepeatedToolCall);
        for warning in produced {
            if warning.kind == ProgressWarningKind::CumulativeRepeatedToolCall
                && has_consecutive_repeat_warning
            {
                continue;
            }
            self.warnings.push(warning.clone());
            self.pending_warnings.push_back(warning);
        }
    }

    /// The ceilings this ledger was built with.
    pub fn limits(&self) -> ProgressLimits {
        self.limits.clone()
    }

    /// Warnings produced since the last call, for the caller to inject into the model's
    /// next request (and report on the diagnostic lane).
    pub fn take_warnings(&mut self) -> Vec<ProgressWarning> {
        self.pending_warnings.drain(..).collect()
    }

    /// Render a cumulative rung from the ledger's current counts at flush time, so the
    /// reported total and per-set range cannot lag calls made after the last threshold step.
    pub(crate) fn cumulative_group_message(&self, sample: &ProgressWarning) -> Option<String> {
        let tool = sample.tool_name.as_deref().unwrap_or("the tool");
        let full_tool = sample
            .repeat_call_key
            .as_deref()
            .and_then(|key| key.split_once('\u{1f}').map(|(name, _)| name))
            .unwrap_or(tool);
        let prefix = format!("{full_tool}\u{1f}");
        let mut counts: Vec<u64> = self
            .cumulative_call_counts
            .iter()
            .filter(|(key, count)| key.starts_with(&prefix) && **count >= sample.threshold)
            .map(|(_, count)| *count)
            .collect();
        counts.sort_unstable();
        let distinct = counts.len();
        if distinct == 0 {
            return None;
        }
        let total: u64 = counts.iter().sum();
        if distinct == 1 {
            return Some(format!(
                "Repeated call reminder: `{tool}` with the same arguments has been called {total} times this turn. If the workspace has not changed since the last result, reuse that result instead of rerunning it; if this call checks new changes, continue rebuilding or rechecking."
            ));
        }
        let lowest = counts[0];
        let highest = counts[distinct - 1];
        let per_set = if lowest == highest {
            format!("{lowest} times per argument set")
        } else {
            format!("between {lowest} and {highest} times per argument set")
        };
        Some(format!(
            "Repeated call reminder: `{tool}` has been called {total} times across {distinct} argument sets this turn ({per_set}). If the workspace has not changed since the last results, reuse those results instead of rerunning them; if these calls check new changes, continue rebuilding or rechecking."
        ))
    }

    pub fn checkpoint_reason(&self) -> Option<&'static str> {
        self.checkpoint_reason
    }

    /// The high-risk warning request a stop checkpoint may ask the model to converge on.
    pub fn take_checkpoint_request(&mut self) -> Option<String> {
        self.checkpoint_request.take()
    }

    pub fn restore_checkpoint_request(&mut self, detail: String) {
        if self.checkpoint_request.is_none() {
            self.checkpoint_request = Some(detail);
        }
    }

    /// Queue a checkpoint only for a warning the runner has actually admitted and written.
    /// At most one warning checkpoint is pending at a time; later high-risk notes remain
    /// model-visible without overwriting or multiplying checkpoint requests.
    pub(crate) fn request_checkpoint(&mut self, warning: &ProgressWarning) {
        if !warning.high_risk || self.checkpoint_request.is_some() {
            return;
        }
        self.checkpoint_reason = Some(warning.kind.budget_reason());
        self.checkpoint_request =
            Some(if warning.kind == ProgressWarningKind::AttentionNarrowing {
                warning.message.clone()
            } else {
                format!(
                    "progress warning at the final configured threshold: {}",
                    warning.message
                )
            });
    }

    /// Whether this exact triple has been seen in this turn (novelty, not the repeat key).
    ///
    /// Exposed because the caller — not this module — decides what counts as new evidence
    /// (`contracts/budget.md` §3 lists five kinds, three of which are not tool triples).
    /// The map still lives here, so "have I seen this answer" has exactly one owner and the
    /// caller cannot invent a second notion of novelty.
    pub fn has_seen(&self, tool_name: &str, arguments_digest: &str, result_digest: &str) -> bool {
        self.seen.contains_key(&Self::fingerprint(
            tool_name,
            arguments_digest,
            result_digest,
        ))
    }

    /// A compact, durable summary of the warning/fingerprint/count history for the
    /// terminal's trigger detail. Digests are shortened; raw arguments are never present.
    pub fn history_summary(&self) -> String {
        let mut parts: Vec<String> = Vec::new();
        if !self.warnings.is_empty() {
            let compact: Vec<String> = self
                .warnings
                .iter()
                .map(|warning| match warning.kind {
                    ProgressWarningKind::RepeatedToolCall => format!(
                        "repeat:{}@{}",
                        warning.tool_name.as_deref().unwrap_or("tool"),
                        warning.observed_count
                    ),
                    ProgressWarningKind::CumulativeRepeatedToolCall => format!(
                        "cumulative-repeat:{}@{}",
                        warning.tool_name.as_deref().unwrap_or("tool"),
                        warning.observed_count
                    ),
                    ProgressWarningKind::AttentionNarrowing => {
                        format!("narrowing@{}", warning.observed_count)
                    }
                    ProgressWarningKind::Stall => format!("stall@{}", warning.observed_count),
                    ProgressWarningKind::ConsecutiveFailures => format!(
                        "failure:{}@{}",
                        warning
                            .failure_class
                            .map(FailureClass::as_str)
                            .unwrap_or("unknown"),
                        warning.observed_count
                    ),
                })
                .collect();
            parts.push(format!("warnings [{}]", compact.join(", ")));
        }
        let mut fingerprints: Vec<(&str, &str, &str, u64)> = Vec::new();
        for (key, (count, read_only)) in &self.seen {
            if !*read_only || *count < 2 {
                continue;
            }
            let mut fields = key.split('\u{1f}');
            let tool = fields.next().unwrap_or("tool");
            let arguments = fields.next().unwrap_or("");
            let result = fields.next().unwrap_or("");
            fingerprints.push((tool, arguments, result, *count));
        }
        fingerprints.sort_by(|left, right| {
            right
                .3
                .cmp(&left.3)
                .then(left.0.cmp(right.0))
                .then(left.1.cmp(right.1))
        });
        fingerprints.truncate(3);
        if !fingerprints.is_empty() {
            let compact: Vec<String> = fingerprints
                .iter()
                .map(|(tool, arguments, result, count)| {
                    format!(
                        "{tool}(args={}...,result={}...)x{count}",
                        prefix(arguments, 12),
                        prefix(result, 12)
                    )
                })
                .collect();
            parts.push(format!("fingerprints [{}]", compact.join("; ")));
        }
        parts.join("; ")
    }

    /// The current reading, without recording anything.
    pub fn reading(&self) -> ProgressReading {
        let mut maxima = std::collections::BTreeMap::new();
        for ((class, _), streak) in &self.failure_streaks {
            let max = maxima.entry(*class).or_insert(0_u64);
            *max = (*max).max(*streak);
        }
        let by_class: Vec<_> = maxima.into_iter().collect();
        ProgressReading {
            stall_steps: self.stall_steps,
            max_repeats: self.repeat_max,
            max_consecutive_failures: by_class.iter().map(|(_, n)| *n).max().unwrap_or(0),
            failures_by_class: by_class,
            triggered: self.triggered,
            warnings: self.warnings.clone(),
        }
    }
}

fn prefix(text: &str, chars: usize) -> String {
    text.chars().take(chars).collect()
}

const WARNING_ONLY_CLAUSE: &str = "no hard stop is configured; this is a warning only";

fn stop_clause(stop: u64, repeat: bool) -> String {
    match (stop, repeat) {
        (0, _) => WARNING_ONLY_CLAUSE.to_string(),
        (stop, true) => format!("the turn stops only after {stop} consecutive repeats"),
        (stop, false) => format!("the turn stops at {stop}"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use pet_tools::{DeliveryCheck, DeliveryCheckStatus, PlanItem};

    fn read<'a>(args: &'a str, result: &'a str, progress: bool) -> StepOutcome<'a> {
        StepOutcome {
            tool_name: "fs.read",
            arguments_digest: args,
            result_digest: result,
            read_only: true,
            effective_progress: progress,
            failure: None,
        }
    }

    #[test]
    fn trigger_identity_dedupes_even_when_prose_is_made_unique() {
        let mut ledger = ProgressLedger::new(ProgressLimits::default());
        for _ in 0..3 {
            ledger.record(&read("same", "same", false));
        }
        let first = ledger.take_warnings().pop().expect("threshold-3 warning");
        let mut notes = InjectedNotes::default();
        assert!(notes.admit(&first));
        let mut ordinal_variant = first.clone();
        ordinal_variant.message.push_str(" This is reminder 2.");
        assert!(
            !notes.admit(&ordinal_variant),
            "changing rendered prose cannot reopen a spent trigger identity"
        );
        for _ in 0..2 {
            ledger.record(&read("same", "same", false));
        }
        let next_rung = ledger
            .take_warnings()
            .into_iter()
            .find(|warning| warning.kind == ProgressWarningKind::RepeatedToolCall)
            .expect("threshold-5 warning");
        assert!(
            notes.admit(&next_rung),
            "the next ladder rung is a new trigger"
        );
        notes.restart();
        assert!(notes.admit(&first), "user steering reopens the attempt");
    }

    #[test]
    fn cumulative_group_message_reads_live_ledger_counts() {
        let mut ledger = ProgressLedger::new(ProgressLimits::default());
        ledger
            .cumulative_call_counts
            .insert("fs.read\u{1f}a".into(), 6);
        ledger
            .cumulative_call_counts
            .insert("fs.read\u{1f}b".into(), 5);
        ledger
            .cumulative_call_counts
            .insert("fs.read\u{1f}c".into(), 3);
        let sample = ProgressWarning {
            kind: ProgressWarningKind::CumulativeRepeatedToolCall,
            observed_count: 5,
            threshold: 5,
            tool_name: Some("fs.read".into()),
            failure_class: None,
            high_risk: false,
            message: String::new(),
            repeat_call_key: Some("fs.read\u{1f}b".into()),
            identity: WarningIdentity::CumulativeCall {
                call_key: "fs.read\u{1f}b".into(),
                threshold: 5,
            },
        };
        let message = ledger.cumulative_group_message(&sample).unwrap();
        assert!(
            message.contains("11 times across 2 argument sets")
                && message.contains("between 5 and 6 times per argument set"),
            "{message}"
        );
        ledger
            .cumulative_call_counts
            .insert("fs.read\u{1f}a".into(), 8);
        let refreshed = ledger.cumulative_group_message(&sample).unwrap();
        assert!(refreshed.contains("13 times across 2"), "{refreshed}");
    }

    #[test]
    fn changing_shot_arguments_warn_once_but_distinct_scripts_do_not() {
        use pet_kernel::ports::{Tool, ToolContext};
        let ctx = ToolContext {
            identity: pet_kernel::Identity::new(
                "profile:test",
                "instance:test",
                1,
                "backend:test",
                "session:test",
                "branch:test",
            )
            .with_turn("turn:test")
            .with_operation("operation:test"),
            workspace_root: std::env::current_dir().unwrap(),
            permission_revision: 1,
            non_interactive: false,
            outside_workspace: false,
        };
        let mut ledger = ProgressLedger::new(ProgressLimits::default());
        for i in 1..=54 {
            for script in [format!("other{i}.js"), "shot.js".to_string()] {
                let call = pet_tools::ExecRun
                    .prepare(
                        &json!({"program":"node", "args":[script, format!("vol{i}")]}),
                        &ctx,
                    )
                    .unwrap();
                let step = StepOutcome {
                    tool_name: "exec.run",
                    read_only: false,
                    ..read(&call.arguments_digest, "ok", true)
                };
                let reading = ledger.record_tool_step(&step, true, Some(&call));
                assert!(reading.triggered.is_none() && ledger.take_checkpoint_request().is_none());
                let notes = ledger.take_warnings();
                if i == 54 && script == "shot.js" {
                    assert_eq!(notes.len(), 1);
                    assert_eq!(notes[0].kind, ProgressWarningKind::AttentionNarrowing);
                    assert!(notes[0].high_risk && !notes[0].message.contains("shot.js"));
                    assert!(notes[0].message.contains("command"));
                } else {
                    assert!(notes.is_empty(), "{i} {script}: {notes:?}");
                }
            }
        }
    }

    #[test]
    fn cycles_require_three_complete_rounds_and_ignore_constant_names() {
        for pattern in ["aa", "ab", "abac", "abcde"] {
            let mut tracker = Narrowing::default();
            let mut hits = std::collections::HashSet::new();
            for (i, ch) in pattern.repeat(7).chars().enumerate() {
                if let Some(key) = tracker.cycle(&ch.to_string()) {
                    assert!(i + 1 >= pattern.len() * 3);
                    hits.insert(key);
                }
            }
            assert_eq!(
                hits.len(),
                usize::from(matches!(pattern, "ab" | "abac")),
                "{pattern}"
            );
        }
    }

    #[test]
    fn cumulative_repeats_warn_across_interleaved_work_without_stopping() {
        let mut ledger = ProgressLedger::new(ProgressLimits {
            max_repeats: 2,
            ..ProgressLimits::default()
        });
        for index in 1..=17 {
            if index > 1 {
                ledger.record(&StepOutcome {
                    tool_name: "fs.edit",
                    arguments_digest: &format!("edit-{index}"),
                    result_digest: "changed",
                    read_only: false,
                    effective_progress: true,
                    failure: None,
                });
            }
            let result = format!("probe-result-{index}");
            let reading = ledger.record(&StepOutcome {
                tool_name: "exec.run",
                read_only: false,
                ..read("private-build-args", &result, true)
            });
            assert_eq!(reading.triggered, None);
            assert_eq!(reading.max_repeats, 0);
            assert!(ledger.take_checkpoint_request().is_none());
            let warnings = ledger.take_warnings();
            if matches!(index, 5 | 10) {
                assert_eq!(warnings.len(), 1);
                let warning = &warnings[0];
                assert_eq!(
                    warning.kind,
                    ProgressWarningKind::CumulativeRepeatedToolCall
                );
                assert_eq!((warning.observed_count, warning.threshold), (index, index));
                assert!(!warning.high_risk);
                let message = &warning.message;
                assert!(message.contains("exec.run"));
                assert!(message.contains(&format!("{index} times this turn")));
                assert!(message.contains("workspace has not changed since the last result"));
                assert!(message.contains("reuse that result instead of rerunning"));
                assert!(message.contains("continue rebuilding or rechecking"));
                assert!(!message.contains("stop"));
                assert!(!message.contains("private-build-args") && !message.contains(&result));
            } else {
                assert!(warnings.is_empty(), "{index}: {warnings:?}");
            }
        }
        assert!(ledger
            .history_summary()
            .contains("cumulative-repeat:exec.run@10"));
    }

    #[test]
    fn different_cumulative_call_keys_do_not_share_counts() {
        let mut ledger = ProgressLedger::new(ProgressLimits {
            cumulative_repeat_warning_thresholds: vec![2],
            ..ProgressLimits::default()
        });
        for (tool, args) in [("fs.read", "a"), ("fs.read", "b"), ("fs.list", "a")] {
            let reading = ledger.record(&StepOutcome {
                tool_name: tool,
                arguments_digest: args,
                result_digest: "result",
                read_only: true,
                effective_progress: false,
                failure: None,
            });
            assert!(reading.warnings.is_empty());
        }
        assert_eq!(ledger.reading().triggered, None);
    }

    #[test]
    fn a_single_step_does_not_emit_both_repeat_reminders() {
        let mut ledger = ProgressLedger::new(ProgressLimits {
            cumulative_repeat_warning_thresholds: vec![3],
            repeat_warning_thresholds: vec![3],
            ..ProgressLimits::default()
        });
        for count in 1..=3 {
            let result = format!("result-{count}");
            ledger.record(&read("same", &result, false));
        }
        let warnings = ledger.take_warnings();
        assert_eq!(warnings.len(), 1, "{warnings:?}");
        assert_eq!(warnings[0].kind, ProgressWarningKind::RepeatedToolCall);
    }

    #[test]
    fn cumulative_repeat_thresholds_are_sorted_deduped_and_fire_once_each() {
        let mut ledger = ProgressLedger::new(ProgressLimits {
            cumulative_repeat_warning_thresholds: vec![5, 2, 2, 4, 0],
            ..ProgressLimits::default()
        });
        for count in 1..=9 {
            let result = format!("result-{count}");
            ledger.record(&read("same", &result, true));
        }
        assert_eq!(
            ledger.limits().cumulative_repeat_warning_thresholds,
            vec![2, 4, 5],
            "thresholds are sorted and deduplicated"
        );
        let cumulative: Vec<_> = ledger
            .reading()
            .warnings
            .into_iter()
            .filter(|warning| warning.kind == ProgressWarningKind::CumulativeRepeatedToolCall)
            .collect();
        assert_eq!(
            cumulative
                .iter()
                .map(|w| w.observed_count)
                .collect::<Vec<_>>(),
            vec![2, 4, 5]
        );
    }

    #[test]
    fn direct_limits_normalize_warning_steps_against_enabled_hard_stops() {
        let ledger = ProgressLedger::new(ProgressLimits {
            max_repeats: 4,
            max_stall_steps: 6,
            max_consecutive_failures: 5,
            cumulative_repeat_warning_thresholds: vec![5, 10],
            repeat_warning_thresholds: vec![3, 5, 8],
            stall_warning_thresholds: vec![12, 24],
            failure_warning_thresholds: vec![3, 6, 9],
        });
        let limits = ledger.limits();
        assert_eq!(limits.repeat_warning_thresholds, vec![3]);
        assert_eq!(limits.stall_warning_thresholds, Vec::<u64>::new());
        assert_eq!(limits.failure_warning_thresholds, vec![3]);
        assert_eq!(
            limits.cumulative_repeat_warning_thresholds,
            vec![5, 10],
            "the cumulative reminder has no stop of its own"
        );
    }

    /// `contracts/budget.md` §2 / fixture `S-TEN-ROUNDS-NOT-A-LIMIT`: ten reads of ten
    /// different files is ten units of progress, not ten units of stall. Getting this
    /// backwards is how a "10-round limit" comes back in through the front door.
    #[test]
    fn ten_different_reads_are_no_stall_at_all() {
        let mut ledger = ProgressLedger::new(ProgressLimits::default());
        for index in 0..10 {
            let args = format!("args-{index}");
            let result = format!("result-{index}");
            let reading = ledger.record(&read(&args, &result, true));
            assert_eq!(reading.stall_steps, 0, "read {index} added evidence");
            assert_eq!(reading.triggered, None);
            assert!(reading.warnings.is_empty());
        }
    }

    /// The defaults are warning-only: every hard stop is disabled (`0`) and the warning
    /// steps stay in place.
    #[test]
    fn default_limits_disable_every_hard_stop_but_keep_warning_steps() {
        let limits = ProgressLimits::default();
        assert_eq!(limits.max_repeats, 0);
        assert_eq!(limits.max_stall_steps, 0);
        assert_eq!(limits.max_consecutive_failures, 0);
        assert_eq!(limits.cumulative_repeat_warning_thresholds, vec![5, 10]);
        assert_eq!(limits.repeat_warning_thresholds, vec![3, 5, 8]);
        assert_eq!(limits.stall_warning_thresholds, vec![12, 24]);
        assert_eq!(limits.failure_warning_thresholds, vec![3, 6, 9]);
    }

    /// Repeating the same read-only call past the old 12-repeat ceiling still only warns
    /// under the default limits.
    #[test]
    fn default_limits_warn_past_the_old_repeat_ceiling_without_stopping() {
        let mut ledger = ProgressLedger::new(ProgressLimits::default());
        let mut warnings = Vec::new();
        for count in 1..=15 {
            let reading = ledger.record(&read("same-args", "same-result", false));
            assert_eq!(reading.max_repeats, count);
            assert_eq!(
                reading.triggered, None,
                "repeat {count} must only warn under the defaults"
            );
            warnings.extend(ledger.take_warnings());
        }
        let repeat_warnings: Vec<&ProgressWarning> = warnings
            .iter()
            .filter(|warning| warning.kind == ProgressWarningKind::RepeatedToolCall)
            .collect();
        let observed: Vec<u64> = repeat_warnings
            .iter()
            .map(|warning| warning.observed_count)
            .collect();
        assert_eq!(observed, vec![3, 5, 8], "{warnings:?}");
        for warning in warnings
            .iter()
            .filter(|warning| warning.kind == ProgressWarningKind::RepeatedToolCall)
        {
            assert!(warning.message.contains(WARNING_ONLY_CLAUSE), "{warning:?}");
            assert!(!warning.message.contains("stops at 0"), "{warning:?}");
            assert!(
                !warning.message.contains("stops only after 0"),
                "{warning:?}"
            );
        }
    }

    /// Stalling past the old 36-step ceiling still only warns under the default limits.
    #[test]
    fn default_limits_warn_past_the_old_stall_ceiling_without_stopping() {
        let mut ledger = ProgressLedger::new(ProgressLimits::default());
        let mut warnings = Vec::new();
        for count in 1..=40 {
            let args = format!("stall-args-{count}");
            let result = format!("stall-result-{count}");
            let reading = ledger.record(&read(&args, &result, false));
            assert_eq!(reading.stall_steps, count);
            assert_eq!(reading.triggered, None, "stall step {count} must only warn");
            warnings.extend(ledger.take_warnings());
        }
        let observed: Vec<u64> = warnings
            .iter()
            .filter(|warning| warning.kind == ProgressWarningKind::Stall)
            .map(|warning| warning.observed_count)
            .collect();
        assert_eq!(observed, vec![12, 24], "{warnings:?}");
        for warning in &warnings {
            assert!(warning.message.contains(WARNING_ONLY_CLAUSE), "{warning:?}");
            assert!(!warning.message.contains("stops at 0"), "{warning:?}");
        }
    }

    /// A failure class repeating past the old 12-step ceiling still only warns under the
    /// default limits.
    #[test]
    fn default_limits_warn_past_the_old_failure_ceiling_without_stopping() {
        let mut ledger = ProgressLedger::new(ProgressLimits::default());
        let mut warnings = Vec::new();
        for count in 1..=14 {
            let args = format!("failure-args-{count}");
            let result = format!("failure-result-{count}");
            let mut step = read(&args, &result, true);
            step.failure = Some(FailureClass::ToolFailure);
            let reading = ledger.record(&step);
            assert_eq!(
                reading.max_consecutive_failures, count,
                "failure {count} keeps the class streak"
            );
            assert_eq!(reading.triggered, None, "failure {count} must only warn");
            warnings.extend(ledger.take_warnings());
        }
        let observed: Vec<u64> = warnings
            .iter()
            .filter(|warning| warning.kind == ProgressWarningKind::ConsecutiveFailures)
            .map(|warning| warning.observed_count)
            .collect();
        assert_eq!(observed, vec![3, 6, 9], "{warnings:?}");
        for warning in &warnings {
            assert!(warning.message.contains(WARNING_ONLY_CLAUSE), "{warning:?}");
            assert!(!warning.message.contains("stops at 0"), "{warning:?}");
        }
    }

    /// Repeating the same read-only triple warns at 3 / 5 / 8 and does not stop the turn.
    #[test]
    fn repeated_read_warns_at_three_five_eight_without_stopping() {
        let mut ledger = ProgressLedger::new(ProgressLimits::default());
        let mut warnings = Vec::new();
        for count in 1..=10 {
            let reading = ledger.record(&read("same-args", "same-result", false));
            assert_eq!(reading.max_repeats, count);
            assert_eq!(
                reading.triggered, None,
                "repeat {count} must not stop the turn"
            );
            warnings.extend(ledger.take_warnings());
        }
        let seen: Vec<u64> = warnings
            .iter()
            .filter(|warning| warning.kind == ProgressWarningKind::RepeatedToolCall)
            .map(|warning| warning.observed_count)
            .collect();
        assert_eq!(seen, vec![3, 5, 8], "{warnings:?}");
        let cumulative: Vec<u64> = warnings
            .iter()
            .filter(|warning| warning.kind == ProgressWarningKind::CumulativeRepeatedToolCall)
            .map(|warning| warning.observed_count)
            .collect();
        assert_eq!(
            cumulative,
            vec![10],
            "the 5th call already warned consecutively; the cumulative reminder does not repeat it"
        );
        assert!(warnings
            .iter()
            .filter(|warning| warning.kind == ProgressWarningKind::RepeatedToolCall)
            .all(|warning| matches!(warning.kind, ProgressWarningKind::RepeatedToolCall)));
        assert_eq!(warnings[0].threshold, 3);
        assert_eq!(warnings[1].threshold, 5);
        assert_eq!(warnings[2].threshold, 8);
        assert!(!warnings[0].high_risk && !warnings[1].high_risk && warnings[2].high_risk);
        assert!(warnings
            .iter()
            .all(|warning| warning.tool_name.as_deref() == Some("fs.read")));
    }

    /// zcode's repeated-tool-call key is `toolName + argumentsDigest`: a result whose digest
    /// changed between two identical calls is still the same call repeated.
    #[test]
    fn a_changed_result_digest_keeps_the_same_call_streak() {
        let mut ledger = ProgressLedger::new(ProgressLimits::default());
        let mut warnings = Vec::new();
        for count in 1..=8 {
            let result = format!("changed-result-{count}");
            let reading = ledger.record(&read("same-args", &result, false));
            assert_eq!(reading.max_repeats, count);
            assert_eq!(reading.triggered, None);
            warnings.extend(ledger.take_warnings());
        }
        let seen: Vec<u64> = warnings
            .iter()
            .map(|warning| warning.observed_count)
            .collect();
        assert_eq!(seen, vec![3, 5, 8], "{warnings:?}");
        assert_eq!(ledger.reading().stall_steps, 8);
        // The triple map still records each distinct result: novelty is a separate fact.
        assert!(ledger.has_seen("fs.read", "same-args", "changed-result-1"));
        assert!(ledger.has_seen("fs.read", "same-args", "changed-result-8"));
    }

    /// A changed argument or a different tool is a different call and resets the streak.
    #[test]
    fn different_arguments_or_tool_reset_the_repeat_streak() {
        let mut ledger = ProgressLedger::new(ProgressLimits::default());
        for _ in 0..2 {
            ledger.record(&read("args-a", "result", false));
        }
        assert_eq!(ledger.reading().max_repeats, 2);
        ledger.record(&read("args-b", "result", false));
        assert_eq!(ledger.reading().max_repeats, 2, "new arguments start at 1");
        let mut other_tool = read("args-b", "result", false);
        other_tool.tool_name = "fs.list";
        ledger.record(&other_tool);
        assert_eq!(ledger.reading().max_repeats, 2, "new tool starts at 1");
        // Two more of `fs.list` with the same arguments only reach 3.
        ledger.record(&other_tool);
        ledger.record(&other_tool);
        let reading = ledger.reading();
        assert_eq!(reading.max_repeats, 3);
        assert_eq!(reading.triggered, None);
    }

    /// A write with identical arguments never triggers the read-only repeat rule.
    #[test]
    fn a_repeated_write_with_the_same_arguments_never_warns_or_stops() {
        let mut ledger = ProgressLedger::new(ProgressLimits {
            max_repeats: 3,
            ..ProgressLimits::default()
        });
        let mut warnings = Vec::new();
        for count in 1..=6 {
            let result = format!("w-result-{count}");
            let reading = ledger.record(&StepOutcome {
                tool_name: "fs.write",
                arguments_digest: "w-args",
                result_digest: &result,
                read_only: false,
                effective_progress: false,
                failure: None,
            });
            assert_eq!(
                reading.max_repeats, 0,
                "writes never enter the repeat table"
            );
            assert_eq!(reading.triggered, None);
            warnings.extend(ledger.take_warnings());
        }
        assert!(warnings
            .iter()
            .all(|warning| warning.kind != ProgressWarningKind::RepeatedToolCall));
    }

    /// The warning names the tool and the count, not the arguments/result digest.
    #[test]
    fn a_repeat_warning_names_the_tool_and_count_without_arguments() {
        let mut ledger = ProgressLedger::new(ProgressLimits::default());
        for _ in 0..3 {
            ledger.record(&read("secret-token-xyz", "secret-result-xyz", false));
        }
        let warnings = ledger.take_warnings();
        assert_eq!(warnings.len(), 1);
        let message = &warnings[0].message;
        assert!(message.contains("fs.read"), "{message}");
        assert!(message.contains("3 times"), "{message}");
        assert!(!message.contains("secret-token-xyz"), "{message}");
        assert!(!message.contains("secret-result-xyz"), "{message}");
    }

    /// An explicitly configured hard ceiling is much higher than the warnings; it stops
    /// the turn and persists the trigger reason plus the fingerprint/count history.
    #[test]
    fn the_repeat_doom_loop_fallback_stops_only_at_the_hard_ceiling() {
        let mut ledger = ProgressLedger::new(ProgressLimits {
            max_repeats: 12,
            ..ProgressLimits::default()
        });
        let mut warnings = Vec::new();
        for count in 1..12 {
            let reading = ledger.record(&read("same-args", "same-result", false));
            assert_eq!(
                reading.triggered, None,
                "repeat {count} is still only warning"
            );
            warnings.extend(ledger.take_warnings());
        }
        assert!(warnings.iter().any(|warning| {
            warning
                .message
                .contains("the turn stops only after 12 consecutive repeats")
        }));
        let reading = ledger.record(&read("same-args", "same-result", false));
        assert_eq!(reading.stall_steps, 12);
        assert_eq!(reading.max_repeats, 12);
        assert_eq!(reading.triggered, Some(REASON_REPEAT));
        let history = ledger.history_summary();
        assert!(history.contains("warnings [repeat:fs.read@3"), "{history}");
        assert!(history.contains("fingerprints ["), "{history}");
        assert!(history.contains("args=same-args"), "{history}");
    }

    /// Hard thresholds are configurable so tests and callers can inject small values.
    #[test]
    fn configured_hard_thresholds_stop_the_turn() {
        let mut ledger = ProgressLedger::new(ProgressLimits {
            max_repeats: 4,
            repeat_warning_thresholds: vec![2, 3],
            ..ProgressLimits::default()
        });
        let mut warnings = Vec::new();
        for count in 1..4 {
            let reading = ledger.record(&read("same", "same", false));
            assert_eq!(reading.triggered, None, "repeat {count}");
            warnings.extend(ledger.take_warnings());
        }
        let reading = ledger.record(&read("same", "same", false));
        assert_eq!(reading.triggered, Some(REASON_REPEAT));
        assert!(
            warnings.iter().all(|warning| warning
                .message
                .contains("the turn stops only after 4 consecutive repeats")),
            "{warnings:?}"
        );
    }

    /// Progress resets the stall counter and the repeat streak — that is the whole
    /// difference between this and a round limit.
    #[test]
    fn evidence_resets_the_stall_counter_and_repeat_streak() {
        let mut ledger = ProgressLedger::new(ProgressLimits::default());
        for _ in 0..6 {
            ledger.record(&read("a", "b", false));
        }
        assert_eq!(ledger.reading().stall_steps, 6);
        assert_eq!(ledger.reading().max_repeats, 6);
        // Same triple marked as effective progress starts a fresh streak.
        ledger.record(&read("a", "b", true));
        assert_eq!(ledger.reading().stall_steps, 0);
        let reading = ledger.record(&read("a", "b", false));
        assert_eq!(
            reading.max_repeats, 6,
            "the highest streak is kept for the record"
        );
        assert_eq!(reading.triggered, None);
        // The reset streak warns again from the start rather than continuing the old one.
        for _ in 0..4 {
            ledger.record(&read("c", "d", false));
        }
        let warnings = ledger.take_warnings();
        assert!(
            warnings
                .iter()
                .any(|warning| warning.observed_count == 3 && warning.message.contains("3 times")),
            "{warnings:?}"
        );
    }

    /// User input/steering resets the repeat streak so a corrected retry is not a loop.
    #[test]
    fn user_input_resets_the_repeat_streak() {
        let mut ledger = ProgressLedger::new(ProgressLimits::default());
        for _ in 0..4 {
            ledger.record(&read("same", "same", false));
        }
        let _ = ledger.take_warnings();
        ledger.note_user_input();
        let reading = ledger.record(&read("same", "same", false));
        assert_eq!(reading.max_repeats, 4, "history keeps the highest streak");
        assert_eq!(reading.triggered, None);
        assert!(
            ledger.take_warnings().is_empty(),
            "a fresh streak starts at 1"
        );
    }

    /// A write is never folded into the repeat table (§4, B9): repeating a write is the
    /// evidence that the turn is going in circles, so it must not be hidden.
    #[test]
    fn a_repeated_write_never_enters_the_repeat_table() {
        let mut ledger = ProgressLedger::new(ProgressLimits::default());
        for _ in 0..5 {
            ledger.record(&StepOutcome {
                tool_name: "fs.write",
                arguments_digest: "w-args",
                result_digest: "w-result",
                read_only: false,
                effective_progress: true,
                failure: None,
            });
        }
        assert_eq!(ledger.reading().max_repeats, 0);
    }

    /// Precedence, pinned so it cannot drift: when several ceilings cross on the same step
    /// the answer is stall → repeat → failures, and once reported it never changes.
    #[test]
    fn a_stall_and_a_repeat_report_the_stall_first() {
        let mut ledger = ProgressLedger::new(ProgressLimits {
            max_stall_steps: 3,
            max_repeats: 3,
            max_consecutive_failures: 3,
            stall_warning_thresholds: Vec::new(),
            repeat_warning_thresholds: Vec::new(),
            ..ProgressLimits::default()
        });
        ledger.record(&read("same", "same", false));
        ledger.record(&read("same", "same", false));
        let reading = ledger.record(&read("same", "same", false));
        assert_eq!(reading.stall_steps, 3);
        assert_eq!(reading.max_repeats, 3);
        assert_eq!(reading.triggered, Some(REASON_STALL));
    }

    /// Stall and failure warnings fire at their configured steps before the hard ceiling.
    #[test]
    fn stall_and_failure_warn_before_the_hard_ceiling() {
        let mut ledger = ProgressLedger::new(ProgressLimits {
            max_stall_steps: 99,
            max_consecutive_failures: 99,
            max_repeats: 99,
            ..ProgressLimits::default()
        });
        let mut warnings = Vec::new();
        for index in 0..24 {
            let args = format!("args-{index}");
            let result = format!("result-{index}");
            let mut step = read(&args, &result, false);
            step.failure = Some(FailureClass::ToolFailure);
            ledger.record(&step);
            warnings.extend(ledger.take_warnings());
        }
        let stall: Vec<u64> = warnings
            .iter()
            .filter(|warning| warning.kind == ProgressWarningKind::Stall)
            .map(|warning| warning.observed_count)
            .collect();
        assert_eq!(stall, vec![12, 24], "{warnings:?}");
        let failures: Vec<u64> = warnings
            .iter()
            .filter(|warning| warning.kind == ProgressWarningKind::ConsecutiveFailures)
            .map(|warning| warning.observed_count)
            .collect();
        assert_eq!(failures, vec![3, 6, 9], "{warnings:?}");
        assert!(
            warnings
                .iter()
                .all(|warning| warning.message.contains("the turn stops at 99")),
            "an explicit stop is stated in the warning: {warnings:?}"
        );
        assert_eq!(
            ledger.reading().triggered,
            None,
            "warnings stay non-blocking"
        );
    }

    /// One class reaching the hard ceiling stops the turn after its progressive warnings;
    /// the breakdown still names which, and classes count independently.
    #[test]
    fn failure_classes_warn_and_stop_independently() {
        let mut ledger = ProgressLedger::new(ProgressLimits {
            failure_warning_thresholds: vec![3, 6],
            max_consecutive_failures: 6,
            max_stall_steps: 99,
            max_repeats: 99,
            stall_warning_thresholds: Vec::new(),
            repeat_warning_thresholds: Vec::new(),
            cumulative_repeat_warning_thresholds: Vec::new(),
        });
        let mut warnings = Vec::new();
        for index in 1..=3 {
            let args = format!("args-{index}");
            let result = format!("result-{index}");
            let mut step = read(&args, &result, true);
            step.failure = Some(FailureClass::ToolFailure);
            let reading = ledger.record(&step);
            assert_eq!(reading.triggered, None);
            warnings.extend(ledger.take_warnings());
        }
        assert_eq!(
            warnings
                .iter()
                .filter(|warning| warning.failure_class == Some(FailureClass::ToolFailure))
                .map(|warning| warning.observed_count)
                .collect::<Vec<_>>(),
            vec![3]
        );
        // A provider error gets its own streak, not added to the tool failures.
        let mut step = read("args-p", "result-p", true);
        step.failure = Some(FailureClass::ProviderError);
        ledger.record(&step);
        ledger.record(&step);
        let reading = ledger.record(&step);
        assert_eq!(
            reading.failures_by_class,
            vec![
                (FailureClass::ProviderError, 3),
                (FailureClass::ToolFailure, 3)
            ]
        );
        assert_eq!(reading.triggered, None, "neither class reached 6");
        let warnings = ledger.take_warnings();
        assert_eq!(
            warnings
                .iter()
                .filter(|warning| warning.failure_class == Some(FailureClass::ProviderError))
                .map(|warning| warning.observed_count)
                .collect::<Vec<_>>(),
            vec![3]
        );
        for index in 1..=3 {
            let args = format!("args-more-{index}");
            let result = format!("result-more-{index}");
            let mut step = read(&args, &result, true);
            step.failure = Some(FailureClass::ToolFailure);
            let reading = ledger.record(&step);
            if index < 3 {
                assert_eq!(reading.triggered, None);
            } else {
                assert_eq!(reading.max_consecutive_failures, 6);
                assert_eq!(reading.triggered, Some(REASON_FAILURES));
            }
        }
    }

    #[test]
    fn lifecycle_tool_streaks_warn_and_reset_independently() {
        let mut ledger = ProgressLedger::new(ProgressLimits::default());
        let mut exec = read("exec", "failed", false);
        exec.tool_name = "exec.run";
        exec.failure = Some(FailureClass::ToolFailure);
        let mut other = read("other", "failed", false);
        other.failure = exec.failure;
        ledger.record(&exec);
        assert_eq!(ledger.record(&other).max_consecutive_failures, 1);
        ledger.record(&read("log", "ok", true));
        ledger.record(&exec);
        ledger.record(&read("log", "ok", true));
        assert_eq!(
            ledger.record(&exec).failures_by_class,
            [(FailureClass::ToolFailure, 3)]
        );
        let warnings = ledger.take_warnings();
        assert_eq!(warnings.len(), 1);
        assert_eq!(warnings[0].tool_name.as_deref(), Some("exec.run"));
        exec.failure = None;
        assert_eq!(ledger.record(&exec).max_consecutive_failures, 0);
    }

    /// A clean step that added evidence resets the tool class, so an intermittent failure
    /// does not add up to a stop.
    #[test]
    fn a_clean_step_resets_the_classes_it_can_be_evidence_about() {
        let mut ledger = ProgressLedger::new(ProgressLimits::default());
        let mut step = read("args", "result", false);
        step.failure = Some(FailureClass::ToolFailure);
        ledger.record(&step);
        ledger.record(&step);
        ledger.record(&read("fresh", "fresh", true));
        assert_eq!(ledger.reading().max_consecutive_failures, 0);
    }

    /// Once crossed, the answer never goes back to `None`.
    #[test]
    fn a_trigger_stays_a_trigger() {
        let mut ledger = ProgressLedger::new(ProgressLimits {
            max_stall_steps: 2,
            stall_warning_thresholds: vec![1],
            ..ProgressLimits::default()
        });
        ledger.record(&read("a", "b", false));
        ledger.record(&read("a", "b", false));
        assert_eq!(ledger.reading().triggered, Some(REASON_STALL));
        ledger.record(&read("c", "d", true));
        assert_eq!(
            ledger.reading().triggered,
            Some(REASON_STALL),
            "recovering for one step does not un-stop a turn that is being settled"
        );
    }

    /// The stall ceiling alone triggers the stall code, not the repeat code — the two have
    /// different fixes and must not be reported as each other.
    #[test]
    fn the_stall_ceiling_reports_the_stall_code() {
        let mut ledger = ProgressLedger::new(ProgressLimits {
            max_stall_steps: 3,
            max_repeats: 99,
            stall_warning_thresholds: vec![2],
            repeat_warning_thresholds: Vec::new(),
            ..ProgressLimits::default()
        });
        ledger.record(&read("a", "b", false));
        ledger.record(&read("c", "d", false));
        let reading = ledger.record(&read("e", "f", false));
        assert_eq!(reading.stall_steps, 3);
        assert_eq!(reading.max_repeats, 1);
        assert_eq!(reading.triggered, Some(REASON_STALL));
    }

    #[test]
    fn checkpoint_requests_belong_to_admitted_high_risk_warnings_and_restore_once() {
        let mut ledger = ProgressLedger::new(ProgressLimits::default());
        for _ in 0..3 {
            ledger.record(&read("same", "same", false));
        }
        let early = ledger.take_warnings().pop().expect("threshold-3 warning");
        assert!(!early.high_risk);
        ledger.request_checkpoint(&early);
        assert!(ledger.take_checkpoint_request().is_none());

        for _ in 0..5 {
            ledger.record(&read("same", "same", false));
        }
        let warnings = ledger.take_warnings();
        let final_warning = warnings
            .iter()
            .find(|warning| warning.high_risk)
            .expect("threshold-8 warning");
        assert!(ledger.take_checkpoint_request().is_none());
        ledger.request_checkpoint(final_warning);
        ledger.request_checkpoint(final_warning);
        let detail = ledger
            .take_checkpoint_request()
            .expect("queued once despite duplicate requests");
        assert!(
            ledger.take_checkpoint_request().is_none(),
            "take consumes it"
        );
        assert!(
            detail.contains("fs.read") && detail.contains("8 times"),
            "{detail}"
        );
        assert_eq!(ledger.checkpoint_reason(), Some(REASON_REPEAT));
        ledger.restore_checkpoint_request(detail.clone());
        assert_eq!(ledger.take_checkpoint_request(), Some(detail));
        assert_eq!(
            ledger.checkpoint_reason(),
            Some(REASON_REPEAT),
            "restore keeps the reason for the restored request"
        );
    }

    #[test]
    fn one_focus_converges_once_at_the_third_rung_without_a_hard_stop() {
        let mut ledger = ProgressLedger::new(ProgressLimits::default());
        let mut narrowing = Vec::new();
        for index in 0..135 {
            let mut call = distinct_read(index);
            call.tool_name = "fs.write".to_owned();
            call.target.normalized_target = Some("/workspace/index.html".to_owned());
            let step = StepOutcome {
                tool_name: "fs.write",
                arguments_digest: &call.arguments_digest,
                result_digest: "result",
                read_only: false,
                effective_progress: true,
                failure: None,
            };
            let reading = ledger.record_tool_step(&step, true, Some(&call));
            assert_eq!(reading.triggered, None, "warnings never become a hard stop");
            assert!(ledger.take_checkpoint_request().is_none());
            narrowing.extend(
                ledger
                    .take_warnings()
                    .into_iter()
                    .filter(|warning| warning.kind == ProgressWarningKind::AttentionNarrowing),
            );
        }
        assert_eq!(
            narrowing.len(),
            1,
            "no 5/15 or 135 follow-up notes: {narrowing:?}"
        );
        assert_eq!(narrowing[0].observed_count, 45);
        assert!(narrowing[0].high_risk);
        assert!(!narrowing[0].message.contains("narrowing reminder"));
    }

    #[test]
    fn plan_convergence_fires_once_at_108_dwell_calls() {
        let mut ledger = ProgressLedger::new(ProgressLimits::default());
        ledger.note_plan_update(&plan_of(&[("a", "finish", PlanStatus::InProgress)]));
        let key = ledger
            .narrowing
            .active_item
            .as_ref()
            .expect("active item")
            .0
            .clone();
        ledger.narrowing.active_item = Some((key, 107));
        let notes = distinct_steps(&mut ledger, 0, 20);
        assert_eq!(notes.len(), 1, "{notes:?}");
        assert_eq!(notes[0].observed_count, 108);
        assert!(notes[0].high_risk);
    }

    #[test]
    fn distinct_write_foci_have_distinct_identities_even_with_equal_text() {
        let mut ledger = ProgressLedger::new(ProgressLimits::default());
        let mut notes = Vec::new();
        for path in ["/workspace/a.js", "/workspace/b.js"] {
            for index in 0..45 {
                let mut call = distinct_read(index);
                call.tool_name = "fs.write".to_owned();
                call.target.normalized_target = Some(path.to_owned());
                let step = StepOutcome {
                    tool_name: "fs.write",
                    arguments_digest: &call.arguments_digest,
                    result_digest: "result",
                    read_only: false,
                    effective_progress: true,
                    failure: None,
                };
                ledger.record_tool_step(&step, true, Some(&call));
                notes.extend(ledger.take_warnings());
            }
        }
        assert_eq!(notes.len(), 2, "{notes:?}");
        assert_eq!(notes[0].message, notes[1].message);
        let mut admitted = InjectedNotes::default();
        assert!(admitted.admit(&notes[0]));
        assert!(!admitted.admit(&notes[0]));
        assert!(
            admitted.admit(&notes[1]),
            "a different Focus is a new trigger"
        );
    }

    #[test]
    fn user_input_resets_failure_stall_cumulative_narrowing_and_pending_work() {
        let mut ledger = ProgressLedger::new(ProgressLimits {
            failure_warning_thresholds: vec![3],
            ..ProgressLimits::default()
        });
        for index in 0..2 {
            ledger.record(&StepOutcome {
                failure: Some(FailureClass::ToolFailure),
                ..read("missing", &format!("err-{index}"), false)
            });
        }
        let mut call = distinct_read(0);
        call.tool_name = "fs.write".to_owned();
        call.target.normalized_target = Some("/workspace/grind.js".to_owned());
        for index in 0..5 {
            ledger.record_tool_step(
                &StepOutcome {
                    tool_name: "fs.write",
                    arguments_digest: &format!("w{index}"),
                    result_digest: "result",
                    read_only: false,
                    effective_progress: true,
                    failure: None,
                },
                true,
                Some(&call),
            );
        }
        ledger.checkpoint_request = Some("stale checkpoint".into());
        ledger.note_user_input();
        assert!(ledger.pending_warnings.is_empty());
        assert!(ledger.take_checkpoint_request().is_none());
        assert_eq!(ledger.stall_steps, 0);
        assert!(ledger.narrowing.counts.is_empty());
        let after = ledger.record(&StepOutcome {
            failure: Some(FailureClass::ToolFailure),
            ..read("missing", "fresh-err", false)
        });
        assert_eq!(after.max_consecutive_failures, 1);
        assert!(ledger.take_warnings().is_empty(), "streak restarted at 1");
    }

    fn plan_of(items: &[(&str, &str, PlanStatus)]) -> Plan {
        Plan {
            items: items
                .iter()
                .map(|(id, text, status)| PlanItem {
                    id: (*id).to_owned(),
                    text: (*text).to_owned(),
                    status: *status,
                })
                .collect(),
            ..Plan::default()
        }
    }

    fn distinct_read(index: usize) -> PreparedCall {
        let path = format!("/workspace/input-{index}.txt");
        PreparedCall {
            operation_id: format!("operation:{index}"),
            tool_name: "fs.read".to_owned(),
            tool_implementation_version: "1".to_owned(),
            arguments: json!({ "path": path }),
            arguments_digest: format!("args-{index}"),
            target: pet_kernel::event::ToolTarget {
                target_kind: pet_kernel::event::TargetKind::Unknown,
                normalized_target: Some(path),
                version_state: Some(pet_kernel::event::VersionState::Unknown),
                target_version: None,
            },
            observation: None,
            exec: None,
            question: None,
        }
    }

    /// Feeds `count` distinct, successful, progress-making reads and returns every note they
    /// produced.
    fn distinct_steps(
        ledger: &mut ProgressLedger,
        from: usize,
        count: usize,
    ) -> Vec<ProgressWarning> {
        let mut notes = Vec::new();
        for index in from..from + count {
            let call = distinct_read(index);
            let step = StepOutcome {
                tool_name: "fs.read",
                arguments_digest: &call.arguments_digest,
                result_digest: "result",
                read_only: true,
                effective_progress: true,
                failure: None,
            };
            ledger.record_tool_step(&step, true, Some(&call));
            notes.extend(ledger.take_warnings());
        }
        notes
    }

    fn plan_dwell_notes(notes: Vec<ProgressWarning>) -> Vec<ProgressWarning> {
        notes
            .into_iter()
            .filter(|note| {
                note.kind == ProgressWarningKind::AttentionNarrowing
                    && note.message.contains("same plan item")
            })
            .collect()
    }

    /// A `plan.update` that restates the active item in new words, or reports delivery checks,
    /// is the same plan item still being worked on. Resetting its dwell there would let the
    /// model silence the reminder by rewording rather than by moving on.
    #[test]
    fn restating_the_same_active_item_keeps_its_dwell() {
        let mut ledger = ProgressLedger::new(ProgressLimits::default());
        ledger.note_plan_update(&plan_of(&[(
            "a",
            "read the inputs",
            PlanStatus::InProgress,
        )]));
        assert!(plan_dwell_notes(distinct_steps(&mut ledger, 0, 11)).is_empty());

        let mut reworded = plan_of(&[(
            "a",
            "inspect every input file and its neighbours",
            PlanStatus::InProgress,
        )]);
        reworded.delivery_checks.push(DeliveryCheck {
            id: "c1".to_owned(),
            requirement: "every input has been read".to_owned(),
            required: true,
            status: DeliveryCheckStatus::Addressed,
            evidence: Some("read eleven files".to_owned()),
        });
        ledger.note_plan_update(&reworded);

        assert!(plan_dwell_notes(distinct_steps(&mut ledger, 11, 1)).is_empty());
        assert_eq!(ledger.narrowing.active_item.as_ref().unwrap().1, 12);
    }

    /// Finishing a *different* item, or leaving the active item's text alone while other rows
    /// move, says nothing about how long the active item has been in progress.
    #[test]
    fn completing_another_item_keeps_the_active_items_dwell() {
        let mut ledger = ProgressLedger::new(ProgressLimits::default());
        ledger.note_plan_update(&plan_of(&[
            ("a", "work", PlanStatus::InProgress),
            ("b", "later", PlanStatus::Pending),
        ]));
        assert!(plan_dwell_notes(distinct_steps(&mut ledger, 0, 11)).is_empty());

        ledger.note_plan_update(&plan_of(&[
            ("a", "work", PlanStatus::InProgress),
            ("b", "later", PlanStatus::Completed),
        ]));
        assert!(plan_dwell_notes(distinct_steps(&mut ledger, 11, 1)).is_empty());
        assert_eq!(ledger.narrowing.active_item.as_ref().unwrap().1, 12);
    }

    /// A genuine switch of the plan's focus restarts the count on the new item.
    #[test]
    fn switching_the_in_progress_item_restarts_its_dwell() {
        let mut ledger = ProgressLedger::new(ProgressLimits::default());
        ledger.note_plan_update(&plan_of(&[("a", "first", PlanStatus::InProgress)]));
        assert!(plan_dwell_notes(distinct_steps(&mut ledger, 0, 11)).is_empty());

        ledger.note_plan_update(&plan_of(&[("b", "second", PlanStatus::InProgress)]));
        assert!(plan_dwell_notes(distinct_steps(&mut ledger, 11, 11)).is_empty());
        assert!(plan_dwell_notes(distinct_steps(&mut ledger, 22, 1)).is_empty());
        assert_eq!(ledger.narrowing.active_item.as_ref().unwrap().1, 12);
    }

    #[test]
    fn ambiguous_plan_states_pause_without_resetting_the_same_item() {
        let mut ledger = ProgressLedger::new(ProgressLimits::default());
        ledger.note_plan_update(&plan_of(&[("a", "first", PlanStatus::InProgress)]));
        assert!(plan_dwell_notes(distinct_steps(&mut ledger, 0, 11)).is_empty());

        ledger.note_plan_update(&plan_of(&[
            ("a", "first", PlanStatus::InProgress),
            ("b", "parallel", PlanStatus::InProgress),
        ]));
        assert!(
            plan_dwell_notes(distinct_steps(&mut ledger, 11, 12)).is_empty(),
            "an ambiguous plan has no single active item to accrue dwell"
        );

        assert_eq!(ledger.narrowing.active_item.as_ref().unwrap().1, 11);
        ledger.note_plan_update(&plan_of(&[("a", "first", PlanStatus::InProgress)]));
        assert!(plan_dwell_notes(distinct_steps(&mut ledger, 23, 1)).is_empty());
        assert_eq!(ledger.narrowing.active_item.as_ref().unwrap().1, 12);
    }

    #[test]
    fn completing_then_reopening_the_same_item_keeps_its_dwell() {
        let mut ledger = ProgressLedger::new(ProgressLimits::default());
        ledger.note_plan_update(&plan_of(&[("a", "first", PlanStatus::InProgress)]));
        assert!(plan_dwell_notes(distinct_steps(&mut ledger, 0, 11)).is_empty());

        ledger.note_plan_update(&plan_of(&[("a", "first", PlanStatus::Completed)]));
        assert!(plan_dwell_notes(distinct_steps(&mut ledger, 11, 5)).is_empty());
        assert_eq!(ledger.narrowing.active_item.as_ref().unwrap().1, 11);
        ledger.note_plan_update(&plan_of(&[("a", "first", PlanStatus::InProgress)]));
        assert!(plan_dwell_notes(distinct_steps(&mut ledger, 16, 1)).is_empty());
        assert_eq!(ledger.narrowing.active_item.as_ref().unwrap().1, 12);
    }

    /// Several in-progress items have no single focus, so nothing is counted; the dwell
    /// starts only once one item is active.
    #[test]
    fn a_plan_without_one_active_item_tracks_no_dwell() {
        let mut ledger = ProgressLedger::new(ProgressLimits::default());
        ledger.note_plan_update(&plan_of(&[
            ("a", "first", PlanStatus::InProgress),
            ("b", "second", PlanStatus::InProgress),
        ]));
        assert!(plan_dwell_notes(distinct_steps(&mut ledger, 0, 12)).is_empty());
        assert!(ledger.narrowing.active_item.is_none());

        ledger.note_plan_update(&plan_of(&[("b", "second", PlanStatus::InProgress)]));
        assert!(plan_dwell_notes(distinct_steps(&mut ledger, 12, 11)).is_empty());
        assert!(plan_dwell_notes(distinct_steps(&mut ledger, 23, 1)).is_empty());
        assert_eq!(ledger.narrowing.active_item.as_ref().unwrap().1, 12);
    }
}
