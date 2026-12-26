//! Two running facts a turn keeps about itself: the numbers it has spent so far, and the
//! **first** thing that went wrong.
//!
//! Both existed only after the turn ended. `budgetMeasurement` in the closing
//! `budget_snapshot` states the six metered dimensions — three spend, three shape — but it
//! is written at the trigger, so a product watching a live turn had nothing to show: the
//! only running number anywhere was "this round appended N times" in a progress sentence.
//! And the terminal's `reasonCodes` was an unordered-looking array whose first entry was
//! whatever the closing branch happened to push first, so "where did this turn first go
//! wrong" was answered by reading the *last* error, or by guessing.
//!
//! ## P1-13: the live reading
//!
//! [`TurnBudgetReading`] is read off the session's own counters at the moment it is asked
//! for, by the same expressions `budget_snapshot` uses, so a running display and the
//! closing record cannot disagree about one turn. It travels on the transport's existing
//! diagnostic channel ([`RUNNING_BUDGET_DIAGNOSTIC`]) rather than on a new event category:
//! `pet_kernel::event::Category` is a closed enum, every durable payload is a closed
//! contract object, and the running numbers are not a record — they are a reading of a
//! turn that has not settled. The diagnostic channel is what a live client already reads
//! for progress notes.
//!
//! ## P1-11: the first error
//!
//! [`FailureLedger`] records the **first** failure a turn observed, at the moment it was
//! observed, and [`FailureLedger::ordered`] puts that entry first in the terminal's
//! `reasonCodes`.
//!
//! Why the array and not a new field: `contracts/turn-lifecycle.schema.json`'s
//! `terminalPayload` is closed (`additionalProperties: false`, rule L0) and
//! `TurnTerminalPayload` is a kernel struct this crate does not own, so a field cannot be
//! added without changing a contract every other crate and the projection digest depend on.
//! The array is where the fact has to live, and the contract fixes nothing about its order:
//! L1 requires it to be non-empty and de-duplicated, L5 requires the four views to
//! reproduce the *same* order — neither of which a producer-side ordering can violate,
//! because there is one producer and every view is a projection of its record. So the
//! order becomes the meaning: **first error first, then the rest in the order they were
//! added.**
//!
//! Two limits keep that from turning into a contract violation:
//!
//! * a promoted code must belong to the **final** state's closed registry
//!   ([`crate::readout::registered`]). The registries barely overlap, so an earlier
//!   `provider_error` on a turn that ended in `budget_exhausted` or `cancelled` is *not*
//!   moved up, and cannot be: L3 forbids borrowing another state's code. The terminal then
//!   says what ended the turn, which is the truth about that record;
//! * a code the terminal already carries keeps **its own** detail when it moves up: the
//!   closing branch's detail explains why the turn ended, the earlier one explains what
//!   broke first, and losing either would leave the record poorer than it was.

use serde::Serialize;

use pet_kernel::event::{
    ReasonCode, TerminalState, REASON_CODES_BUDGET, REASON_CODES_CANCELLED, REASON_CODES_COMPLETED,
    REASON_CODES_DELIVERED_UNVERIFIED, REASON_CODES_FAILED,
};

use crate::progress::ProgressReading;

/// The diagnostic `kind` a turn's live budget reading travels under.
///
/// Its own kind, not `"progress"`: every note under `"progress"` today is a sentence for a
/// person ("steering applied at a safe point"), and a consumer that renders those notes
/// would show a JSON object as prose. A reader that wants the numbers filters on this word
/// and parses the note; a reader that wants sentences keeps ignoring it, unchanged.
pub const RUNNING_BUDGET_DIAGNOSTIC: &str = "budget";

/// What one turn has used, against what it may use, at the moment this was read.
///
/// The six metered dimensions of `contracts/budget.md`, in the shape the closing snapshot
/// states them: a reading beside its ceiling, so a reader recomputes the verdict instead of
/// trusting a percentage. `None` ceilings serialize as `null`: a turn without an explicit
/// request ceiling or token gate says so rather than reporting zero.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct TurnBudgetReading {
    /// Model rounds entered so far. A diagnostic number only: there is no round limit
    /// (`contracts/budget.md` §1), and nothing gates on this.
    pub rounds: u64,
    /// Requests issued, counted the way the request ceiling counts them.
    pub model_calls: u64,
    /// The explicit request ceiling in force, including a top-up that arrived mid-turn, or
    /// `None` when the turn has no request-count ceiling.
    pub max_model_requests: Option<u64>,
    /// The explicit whole-turn token gate in force, or `None` when the turn has no
    /// cumulative token ceiling.
    pub max_tokens: Option<u64>,
    /// Measured + estimated + reserved: what the token gate is compared against.
    pub tokens_spent: u64,
    /// The provider's own reports, so a reader can tell a measurement from a charge.
    pub tokens_measured: u64,
    /// Charged on behalf of requests nobody reported on, including reservations.
    pub tokens_estimated: u64,
    /// Held for requests the endpoint never answered. The third part of
    /// [`TurnBudgetReading::tokens_spent`], stated separately so a reader can add the three
    /// up: a total that cannot be decomposed is a number nobody can act on
    /// (`contracts/context.md` §8).
    pub tokens_reserved: u64,
    /// The wall-clock ceiling in force, in milliseconds.
    pub max_wall_clock_ms: Option<u64>,
    /// Wall clock this turn has run, excluding time a person spent answering an approval or
    /// a question: a person thinking is not the turn running.
    pub wall_clock_used_ms: u64,
    /// Tool calls dispatched so far.
    pub tool_executions: u64,
    /// The three shape dimensions of `contracts/budget.md` §3–§5, straight out of the
    /// ledger that decides them: no second counter, and no second notion of a stall.
    pub progress: ProgressReading,
}

/// The first reason code that put this turn on a failing path.
///
/// First write wins, for the whole turn: the point of the ledger is the *earliest* failure,
/// so a later one cannot overwrite it. Recording is separate from promoting — a turn whose
/// first failure is not a code its final state's registry admits
/// (see [`FailureLedger::ordered`]) keeps the terminal exactly as it was.
#[derive(Clone, Debug, Default)]
pub(crate) struct FailureLedger {
    first: Option<ReasonCode>,
}

impl FailureLedger {
    pub(crate) fn new() -> FailureLedger {
        FailureLedger { first: None }
    }

    /// Records a failure the turn observed, when it is the first one.
    ///
    /// The detail is the operative message from the moment it happened, so a reader of the
    /// terminal learns what broke first in the turn's own words at that moment — not a
    /// retro-fitted sentence written by the closing branch.
    pub(crate) fn note(&mut self, code: &str, detail: &str) {
        if self.first.is_none() {
            self.first = Some(ReasonCode::new(code, Some(detail)));
        }
    }

    /// Records the closing branch's own first code when nothing earlier was observed.
    ///
    /// A failing terminal always has a first error, and this is what keeps the ledger from
    /// being empty on the paths that end where they broke (a plain `provider_error`, a
    /// budget trigger): the terminal's own first code *is* the first error there.
    pub(crate) fn note_terminal(&mut self, code: &ReasonCode) {
        if self.first.is_none() {
            self.first = Some(code.clone());
        }
    }

    /// The terminal's codes with the first error first, when the state admits it.
    ///
    /// Three cases, all deliberate:
    ///
    /// * no first error, or one the final state's registry does not admit — the codes are
    ///   returned unchanged (with duplicates folded, which L1 requires anyway);
    /// * the first error is already among them — that entry moves to the front and keeps
    ///   its own detail;
    /// * the first error is absent from them — it is prepended, with the detail it was
    ///   recorded with. This is the case P1-11 is about: a turn that retried an empty
    ///   completion and then died on a provider error used to report only the
    ///   `provider_error`, and the terminal read as if nothing had gone wrong until the end.
    pub(crate) fn ordered(&self, state: TerminalState, codes: Vec<ReasonCode>) -> Vec<ReasonCode> {
        let Some(first) = self.first.as_ref() else {
            return deduplicated(codes);
        };
        if !registered(state, &first.code) {
            return deduplicated(codes);
        }
        let mut head: Option<ReasonCode> = None;
        let mut rest: Vec<ReasonCode> = Vec::with_capacity(codes.len());
        for code in codes {
            if code.code == first.code {
                if head.is_none() {
                    head = Some(code);
                }
                continue;
            }
            if rest.iter().any(|kept| kept.code == code.code) {
                continue;
            }
            rest.push(code);
        }
        let mut ordered = Vec::with_capacity(rest.len() + 1);
        ordered.push(head.unwrap_or_else(|| first.clone()));
        ordered.extend(rest);
        ordered
    }
}

/// Whether `code` belongs to `state`'s closed reason-code registry
/// (`contracts/turn-lifecycle.md` §2.2, rule L3).
///
/// The registries are the kernel's own constants, not a copy: a code this build cannot
/// recognise is a code it must not put on a record, and the list that decides that is the
/// one the write gate validates against.
fn registered(state: TerminalState, code: &str) -> bool {
    let registry: &[&str] = match state {
        TerminalState::Completed => REASON_CODES_COMPLETED,
        TerminalState::DeliveredUnverified => REASON_CODES_DELIVERED_UNVERIFIED,
        TerminalState::Failed => REASON_CODES_FAILED,
        TerminalState::Cancelled => REASON_CODES_CANCELLED,
        TerminalState::BudgetExhausted => REASON_CODES_BUDGET,
    };
    registry.contains(&code)
}

/// The same array with repeated codes folded, first occurrence kept.
///
/// A terminal's codes were already unique in practice; this keeps that a property of the
/// producer rather than a hope, which is what L1's `uniqueItems` asks for.
fn deduplicated(codes: Vec<ReasonCode>) -> Vec<ReasonCode> {
    let mut kept: Vec<ReasonCode> = Vec::with_capacity(codes.len());
    for code in codes {
        if kept.iter().any(|existing| existing.code == code.code) {
            continue;
        }
        kept.push(code);
    }
    kept
}

/// Whether a running reading is worth telling the operator about.
///
/// A normal turn stays silent: the harness promises that an ordinary conversation produces
/// no notes, and a per-round budget line would break that promise every round. So the
/// threshold is "something is actually at stake":
///
/// * a **spend** ceiling is half spent or more — the number is now a planning input for
///   whoever is watching ("do I let this run to the end?");
/// * or a **shape** ceiling has already recorded a step it would stop on (a repeated
///   answer, a stall, a failure streak), which is the warning before the turn is cut.
///
/// Half is deliberately not a tunable: it is the point where "how much is left" changes from
/// trivia to a decision, and a declared knob for it would be a number nobody asked to set.
pub fn worth_reporting(reading: &TurnBudgetReading) -> bool {
    let requests_half = reading
        .max_model_requests
        .is_some_and(|limit| limit > 0 && reading.model_calls.saturating_mul(2) >= limit);
    let wall_half = reading
        .max_wall_clock_ms
        .is_some_and(|wall| wall > 0 && reading.wall_clock_used_ms.saturating_mul(2) >= wall);
    let tokens_half = reading
        .max_tokens
        .is_some_and(|limit| limit > 0 && reading.tokens_spent.saturating_mul(2) >= limit);
    let shape_warning = reading.progress.triggered.is_some()
        || reading.progress.max_repeats > 1
        || reading.progress.stall_steps > 0
        || reading.progress.max_consecutive_failures > 0;
    requests_half || wall_half || tokens_half || shape_warning
}

#[cfg(test)]
mod tests {
    use super::*;

    fn code(name: &str) -> ReasonCode {
        ReasonCode::new(name, Some("detail"))
    }

    fn codes(names: &[&str]) -> Vec<ReasonCode> {
        names.iter().map(|name| code(name)).collect()
    }

    /// The case P1-11 exists for: the first failure was not in the closing array, and it is
    /// prepended with the words it was recorded with.
    #[test]
    fn the_first_error_is_prepended_with_its_own_detail() {
        let mut ledger = FailureLedger::new();
        ledger.note("empty_response", "the provider completed with no text");
        let ordered = ledger.ordered(TerminalState::Failed, codes(&["provider_error"]));
        assert_eq!(
            ordered.iter().map(|c| c.code.as_str()).collect::<Vec<_>>(),
            vec!["empty_response", "provider_error"]
        );
        assert_eq!(
            ordered[0].detail.as_deref(),
            Some("the provider completed with no text")
        );
    }

    /// A code the terminal already carries moves up and keeps the detail the closing branch
    /// wrote: the position is the fact being changed, not the explanation. Two sentences
    /// about one code — "what broke first" and "why the turn ended here" — must not be
    /// traded for each other.
    #[test]
    fn a_promoted_code_already_in_the_array_keeps_the_terminals_detail() {
        let mut ledger = FailureLedger::new();
        ledger.note(
            "length_limit_exhausted",
            "recorded when the ceiling was hit",
        );
        let mut truncated = code("length_limit_exhausted");
        truncated.detail = Some("output was truncated".to_string());
        let ordered = ledger.ordered(
            TerminalState::Failed,
            vec![code("finalization_timeout"), truncated],
        );
        assert_eq!(
            ordered.iter().map(|c| c.code.as_str()).collect::<Vec<_>>(),
            vec!["length_limit_exhausted", "finalization_timeout"]
        );
        assert_eq!(ordered[0].detail.as_deref(), Some("output was truncated"));
    }

    /// The variant the same rule produces when the first error is the one already last:
    /// `[finalization_timeout, length_limit_exhausted]` becomes
    /// `[length_limit_exhausted, finalization_timeout]`, because the output ceiling is what
    /// went wrong first and the timed-out continuation is what ended the turn.
    #[test]
    fn the_earlier_error_moves_ahead_of_the_one_that_ended_the_turn() {
        let mut ledger = FailureLedger::new();
        ledger.note(
            "length_limit_exhausted",
            "the provider stopped at the ceiling",
        );
        let ordered = ledger.ordered(
            TerminalState::Failed,
            codes(&["finalization_timeout", "length_limit_exhausted"]),
        );
        assert_eq!(
            ordered.iter().map(|c| c.code.as_str()).collect::<Vec<_>>(),
            vec!["length_limit_exhausted", "finalization_timeout"]
        );
    }

    /// L3: a code from another state's registry is never borrowed. A turn that first failed
    /// on a provider error and then ran out of budget reports the budget code, because
    /// `provider_error` is not a code `budget_exhausted` may carry.
    #[test]
    fn a_code_outside_the_states_registry_is_not_promoted() {
        let mut ledger = FailureLedger::new();
        ledger.note("provider_error", "the endpoint refused the request");
        let ordered = ledger.ordered(TerminalState::BudgetExhausted, codes(&["budget_tokens"]));
        assert_eq!(
            ordered.iter().map(|c| c.code.as_str()).collect::<Vec<_>>(),
            vec!["budget_tokens"]
        );
    }

    /// A success code can never be promoted: `completed` admits one code, and a turn that
    /// ends completed leaves the earlier misadventure off the record.
    #[test]
    fn a_completed_terminal_is_left_alone() {
        let mut ledger = FailureLedger::new();
        ledger.note("empty_response", "an empty completion was retried");
        let ordered = ledger.ordered(TerminalState::Completed, codes(&["completed_verified"]));
        assert_eq!(ordered.len(), 1);
        assert_eq!(ordered[0].code, "completed_verified");
    }

    /// L1: the producer folds repeats, so `uniqueItems` is not a property the array happens
    /// to have.
    #[test]
    fn repeated_codes_are_folded_to_their_first_occurrence() {
        let ledger = FailureLedger::new();
        let ordered = ledger.ordered(
            TerminalState::Failed,
            codes(&["provider_error", "provider_error", "internal_error"]),
        );
        assert_eq!(
            ordered.iter().map(|c| c.code.as_str()).collect::<Vec<_>>(),
            vec!["provider_error", "internal_error"]
        );
    }

    /// An empty ledger leaves the terminal exactly as the closing branch built it.
    #[test]
    fn an_empty_ledger_changes_nothing() {
        let ledger = FailureLedger::new();
        let ordered = ledger.ordered(TerminalState::Failed, codes(&["internal_error"]));
        assert_eq!(ordered[0].code, "internal_error");
        assert!(ledger.first.is_none());
    }

    /// The terminal's own first code seeds the ledger, and a second call does not replace
    /// it: `first` means first.
    #[test]
    fn the_first_recorded_failure_is_the_one_kept() {
        let mut ledger = FailureLedger::new();
        ledger.note("verification_failed", "the check rejected the answer");
        ledger.note("provider_error", "the endpoint then failed");
        ledger.note_terminal(&code("internal_error"));
        assert_eq!(
            ledger.first.as_ref().map(|entry| entry.code.as_str()),
            Some("verification_failed")
        );
    }

    /// The reading serializes under the names the closing snapshot uses, so a product that
    /// reads one can read the other.
    #[test]
    fn the_reading_serializes_under_the_snapshots_names() {
        let reading = TurnBudgetReading {
            rounds: 3,
            model_calls: 2,
            max_model_requests: Some(32),
            max_tokens: Some(100_000),
            tokens_spent: 1_000,
            tokens_measured: 900,
            tokens_estimated: 60,
            tokens_reserved: 40,
            max_wall_clock_ms: Some(60_000),
            wall_clock_used_ms: 1_234,
            tool_executions: 5,
            progress: ProgressReading {
                stall_steps: 2,
                max_repeats: 1,
                max_consecutive_failures: 0,
                failures_by_class: Vec::new(),
                triggered: None,
                warnings: Vec::new(),
            },
        };
        let value = serde_json::to_value(&reading).expect("the reading serializes");
        assert_eq!(value["maxModelRequests"], 32);
        assert_eq!(
            value["maxTokens"], 100_000,
            "the token gate rides the same reading: a reader who can see what was spent and \
             not what it was spent against has half the fact"
        );
        assert_eq!(value["maxWallClockMs"], 60_000);
        assert_eq!(value["wallClockUsedMs"], 1_234);
        assert_eq!(value["tokensSpent"], 1_000);
        // The three parts add up to the total: a reading a reader cannot decompose is a
        // number nobody can act on.
        assert_eq!(
            value["tokensMeasured"].as_u64().unwrap()
                + value["tokensEstimated"].as_u64().unwrap()
                + value["tokensReserved"].as_u64().unwrap(),
            1_000
        );
        assert_eq!(value["progress"]["stallSteps"], 2);
        assert_eq!(value["progress"]["triggered"], serde_json::Value::Null);

        // A turn with no request ceiling and no token gate says `null`, never `0`.
        let unlimited = TurnBudgetReading {
            max_model_requests: None,
            max_tokens: None,
            progress: ProgressReading {
                stall_steps: 0,
                max_repeats: 0,
                max_consecutive_failures: 0,
                failures_by_class: Vec::new(),
                triggered: None,
                warnings: Vec::new(),
            },
            ..reading
        };
        let value = serde_json::to_value(&unlimited).expect("the reading serializes");
        assert_eq!(value["maxModelRequests"], serde_json::Value::Null);
        assert_eq!(value["maxTokens"], serde_json::Value::Null);
        assert!(
            !worth_reporting(&unlimited),
            "no ceiling plus no shape warning stays silent"
        );
    }
}
