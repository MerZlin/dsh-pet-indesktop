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
//! The contract's three rules that shape the code here:
//!
//! * **`effective_progress` counts stalls, not successes.** Ten different reads is
//!   `observed = 0`, not `10` (`contracts/budget.md` §2, fixture `S-TEN-ROUNDS-NOT-A-LIMIT`).
//!   That is the "10-round hard line" this repository already refused to reintroduce, so
//!   the field is named `stall_steps` and it only ever goes *up* on a step that added
//!   nothing.
//! * **A repeat fingerprint is a triple** — `toolName + argumentsDigest + resultDigest` —
//!   and only read-only calls are folded. A write that repeats is evidence of going in
//!   circles and must be *shown*, never hidden (§4, rule B9 and the A-04 counter-example).
//! * **Failures are counted per class and reset per class.** One global counter would let a
//!   permission denial and a rate limit add up to a stop on a root cause neither of them
//!   has (§5). `observed` is the maximum over the classes, with the breakdown kept.
//!
//! This module is deliberately pure: no clock, no I/O, no turn handle. The caller feeds it
//! one finished step at a time and gets back the reason code the moment a ceiling is
//! crossed, so the same rules are testable without a provider.

use std::collections::HashMap;

use serde::Serialize;

/// The ceilings one turn runs under. Defaults live in [`ProgressLimits::default`].
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct ProgressLimits {
    /// Consecutive steps that produced no new evidence before the turn is stopped.
    ///
    /// Not a round limit: a step that adds evidence resets it. 12 is room for a real
    /// exploration (list, read a handful, edit, read back) that happens not to change the
    /// environment yet — reads of files already read are what this catches, not work.
    pub max_stall_steps: u64,
    /// How often one fingerprint triple may appear before the turn is stopped.
    ///
    /// Three, which is the contract's own example of "the same failing call three times"
    /// and the point where a fourth attempt is a bet with no new information in it.
    pub max_repeats: u64,
    /// How often one failure class may repeat in a row before the turn is stopped.
    pub max_consecutive_failures: u64,
}

impl Default for ProgressLimits {
    fn default() -> Self {
        ProgressLimits {
            max_stall_steps: 12,
            max_repeats: 3,
            max_consecutive_failures: 3,
        }
    }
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

/// One finished step, as the ledger sees it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct StepOutcome<'a> {
    /// The tool this step called.
    pub tool_name: &'a str,
    /// `argumentsDigest` of the call, as recorded on the event.
    pub arguments_digest: &'a str,
    /// `resultDigest` of the answer, as recorded on the event.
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
    /// The highest single-fingerprint repeat count. The `repeat_fingerprint` dimension's
    /// `observed`.
    pub max_repeats: u64,
    /// The highest single-class streak. The `consecutive_failures` dimension's `observed`.
    pub max_consecutive_failures: u64,
    /// Per-class streaks, kept so a reader can see which root cause it was.
    pub failures_by_class: Vec<(FailureClass, u64)>,
    /// The reason code to stop the turn with, once a ceiling is crossed.
    pub triggered: Option<&'static str>,
}

/// The counters behind [`ProgressReading`].
#[derive(Clone, Debug)]
pub struct ProgressLedger {
    limits: ProgressLimits,
    stall_steps: u64,
    /// fingerprint → (times seen, read_only). A write's entry exists so novelty stays
    /// honest, but it never reaches the repeat ceiling.
    seen: HashMap<String, (u64, bool)>,
    failure_streaks: HashMap<FailureClass, u64>,
    triggered: Option<&'static str>,
    generation: u64,
}

impl ProgressLedger {
    pub fn new(limits: ProgressLimits) -> Self {
        ProgressLedger {
            limits,
            stall_steps: 0,
            seen: HashMap::new(),
            failure_streaks: HashMap::new(),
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
    }

    /// The fingerprint the contract defines: the triple, not the call on its own.
    ///
    /// Built from the two digests already on the event, so this cannot drift from what was
    /// recorded: there is no second hashing scheme here to disagree with `g1-cjson-v1`.
    pub fn fingerprint(tool_name: &str, arguments_digest: &str, result_digest: &str) -> String {
        format!("{tool_name}\u{1f}{arguments_digest}\u{1f}{result_digest}")
    }

    /// Feed one finished step. Returns the reading after it.
    ///
    /// **Two separate facts, two separate inputs.** Stall comes from the caller's
    /// `effective_progress`; repeats come from the triple this module builds itself. They
    /// must not be derived from each other: fixture `S-TEN-ROUNDS-NOT-A-LIMIT` requires ten
    /// different reads to be zero stall, while a step can add no evidence *without*
    /// repeating a triple at all (re-explaining a conclusion in new words, a heartbeat, a
    /// diagnostic) — and a stall counter fed from novelty would call those progress.
    ///
    /// Once a ceiling has been crossed the ledger stays triggered: the caller may keep
    /// recording (a turn can have calls in flight when the decision lands) but the answer
    /// never goes back to `None`, because "it recovered for one step" is not a reason to
    /// un-stop a turn that is about to be settled.
    pub fn record(&mut self, step: &StepOutcome<'_>) -> ProgressReading {
        if step.effective_progress {
            self.stall_steps = 0;
            self.generation = self.generation.saturating_add(1);
        } else {
            self.stall_steps = self.stall_steps.saturating_add(1);
        }
        let key = Self::fingerprint(step.tool_name, step.arguments_digest, step.result_digest);
        let times_before = self.seen.get(&key).map(|(count, _)| *count).unwrap_or(0);
        // A triple cannot switch class between calls: the same tool with the same arguments
        // producing the same bytes is the same kind of call every time.
        self.seen
            .insert(key, (times_before.saturating_add(1), step.read_only));

        // Failures: per class, and a success in that class resets that class only.
        match step.failure {
            Some(class) => {
                let streak = self.failure_streaks.entry(class).or_insert(0);
                *streak = streak.saturating_add(1);
            }
            None => {
                // §5's reset conditions: `tool_failure` is reset by "同工具成功一次",
                // `provider_error` by "同类请求成功一次". A step that ended in no failure
                // is both — the call ran and the request behind it was answered — so this
                // is not conditioned on the step having added evidence. A no-op read is a
                // successful tool call that happened to teach nothing.
                self.failure_streaks.remove(&FailureClass::ToolFailure);
                self.failure_streaks.remove(&FailureClass::ProviderError);
            }
        }

        if self.triggered.is_none() {
            if self.stall_steps >= self.limits.max_stall_steps {
                self.triggered = Some(REASON_STALL);
            } else if step.read_only && times_before.saturating_add(1) >= self.limits.max_repeats {
                self.triggered = Some(REASON_REPEAT);
            } else if self.failure_streaks.values().copied().max().unwrap_or(0)
                >= self.limits.max_consecutive_failures
            {
                self.triggered = Some(REASON_FAILURES);
            }
        }

        self.reading()
    }

    /// The highest repeat count among **read-only** triples.
    ///
    /// A write that repeats is evidence of going in circles, and §4 (rule B9) says that
    /// evidence must be shown rather than folded — which is what the stall counter does
    /// with it. Counting it here as well would report the same problem under a code whose
    /// stated fix ("stop re-reading, you already have that answer") is wrong for a write.
    fn max_read_only_repeats(&self) -> u64 {
        self.seen
            .values()
            .filter(|(_, read_only)| *read_only)
            .map(|(count, _)| *count)
            .max()
            .unwrap_or(0)
    }

    /// The ceilings this ledger was built with.
    pub fn limits(&self) -> ProgressLimits {
        self.limits
    }

    /// Whether this exact triple has been seen in this turn.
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

    /// The current reading, without recording anything.
    pub fn reading(&self) -> ProgressReading {
        let mut by_class: Vec<(FailureClass, u64)> = self
            .failure_streaks
            .iter()
            .filter(|(_, streak)| **streak > 0)
            .map(|(class, streak)| (*class, *streak))
            .collect();
        by_class.sort();
        ProgressReading {
            stall_steps: self.stall_steps,
            max_repeats: self.max_read_only_repeats(),
            max_consecutive_failures: by_class.iter().map(|(_, n)| *n).max().unwrap_or(0),
            failures_by_class: by_class,
            triggered: self.triggered,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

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
        }
    }

    /// The same file, byte for byte, three times: no new evidence, and the triple repeats.
    #[test]
    fn rereading_the_same_bytes_stalls_and_repeats() {
        let mut ledger = ProgressLedger::new(ProgressLimits::default());
        for _ in 0..2 {
            let reading = ledger.record(&read("same-args", "same-result", false));
            assert_eq!(reading.triggered, None);
        }
        let reading = ledger.record(&read("same-args", "same-result", false));
        assert_eq!(reading.stall_steps, 3);
        assert_eq!(reading.max_repeats, 3);
        assert_eq!(reading.triggered, Some(REASON_REPEAT));
    }

    /// Progress resets the stall counter — that is the whole difference between this and a
    /// round limit.
    #[test]
    fn evidence_resets_the_stall_counter() {
        let mut ledger = ProgressLedger::new(ProgressLimits::default());
        for _ in 0..6 {
            ledger.record(&read("a", "b", false));
        }
        assert_eq!(ledger.reading().stall_steps, 6);
        ledger.record(&read("c", "d", true));
        assert_eq!(ledger.reading().stall_steps, 0);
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
    ///
    /// A re-read of identical bytes is *both* a stall and a repeat; saying "repeat" first
    /// would name the symptom (same triple) and hide the cheaper fix (you already have that
    /// answer — read something else). Only one of the three codes may be reported for a
    /// turn, because a consumer settles on one reason.
    #[test]
    fn a_stall_and_a_repeat_report_the_stall_first() {
        let mut ledger = ProgressLedger::new(ProgressLimits {
            max_stall_steps: 3,
            max_repeats: 3,
            max_consecutive_failures: 3,
        });
        ledger.record(&read("same", "same", false));
        ledger.record(&read("same", "same", false));
        let reading = ledger.record(&read("same", "same", false));
        assert_eq!(reading.stall_steps, 3);
        assert_eq!(reading.max_repeats, 3);
        assert_eq!(reading.triggered, Some(REASON_STALL));
    }

    /// One class reaching the ceiling stops the turn; the breakdown still names which.
    ///
    /// Each step carries its own digests so the repeat table cannot also cross — with one
    /// shared triple this test would be answering "which of the two ceilings wins", which
    /// is a separate question (and `a_stall_and_a_repeat_report_the_stall_first` covers
    /// the documented precedence).
    #[test]
    fn one_failure_class_reaching_the_ceiling_stops_the_turn() {
        let mut ledger = ProgressLedger::new(ProgressLimits::default());
        let mut step = read("args-1", "result-1", false);
        step.failure = Some(FailureClass::ToolFailure);
        ledger.record(&step);
        step = read("args-2", "result-2", false);
        step.failure = Some(FailureClass::ProviderError);
        ledger.record(&step);
        assert_eq!(ledger.reading().triggered, None, "neither class reached 3");
        step = read("args-3", "result-3", false);
        step.failure = Some(FailureClass::ToolFailure);
        let reading = ledger.record(&step);
        assert_eq!(reading.max_consecutive_failures, 2);
        step = read("args-4", "result-4", false);
        step.failure = Some(FailureClass::ToolFailure);
        let reading = ledger.record(&step);
        assert_eq!(reading.max_consecutive_failures, 3);
        assert_eq!(reading.triggered, Some(REASON_FAILURES));
        assert_eq!(
            reading.failures_by_class,
            vec![
                (FailureClass::ProviderError, 1),
                (FailureClass::ToolFailure, 3)
            ]
        );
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
            ..ProgressLimits::default()
        });
        ledger.record(&read("a", "b", false));
        ledger.record(&read("c", "d", false));
        let reading = ledger.record(&read("e", "f", false));
        assert_eq!(reading.stall_steps, 3);
        assert_eq!(reading.max_repeats, 1);
        assert_eq!(reading.triggered, Some(REASON_STALL));
    }
}
