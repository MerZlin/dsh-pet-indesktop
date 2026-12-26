//! Which refusals a delivered answer is allowed to carry.
//!
//! `delivered_unverified` says "the answer was delivered and nothing judged it". It is a
//! neutral reading, so it must not absorb a turn that did less than it was asked: a tool
//! that ran and failed, an operation whose side effect is unknown, an approval a person
//! refused, or a cancel all keep their own (failed or cancelled) terminal, and the gates
//! upstream of the fifth state read those facts directly.
//!
//! The one class that may stand inside a delivered answer is a call refused because its
//! **arguments** were invalid: the model's own correction loop, which is what a tool result
//! is for. The goal journey produced this case: `goal.create` was refused twice for a
//! malformed criterion, the model corrected the call, and the turn's answer was recorded
//! `failed · verification_inconclusive` only because the refusals were still in its history.
//!
//! ## Why `InvalidInput` alone is not enough
//!
//! The execute barrier is written **before** `Tool::execute` is called
//! (`begin_tool_call`: `authorized → started`, then the side effect), so an
//! `outcome: not_started` result produced by a tool is *by construction* a post-barrier
//! result. The harness rewinds the durable operation row to `intent` when it records that
//! result, which says "this is how the operation is treated", not "nothing had run".
//! `goal.create` itself is exactly such a result: it crossed the barrier, then refused its
//! arguments.
//!
//! So the barrier state cannot separate "refused before anything ran" from "ran, then said
//! not_started" — every execute-time refusal has crossed it. The fact that can is the tool's
//! own execution declaration, `ToolExecution::side_effect_started`, which this harness
//! already trusts for the same question elsewhere: `rewind_service` rolls back only when it
//! is true, and `tasks::runner` upgrades a timed-out `not_started` to `outcome_unknown` when
//! it is true. A `not_started` result therefore stands inside a delivered answer only when
//! its tool declares that no side effect started. A tool that writes and then reports
//! `not_started` keeps the turn failed; a tool that lies about this declaration can lie about
//! its `outcome` just as easily, and no harness record can out-vote a tool's own account of
//! its execution.
//!
//! A call refused **before** an operation existed (an unknown tool name, a failed `prepare`)
//! never crossed a barrier at all: the record keeps it with its class, and only the
//! `InvalidInput` ones may stand beside a delivered answer.
//!
//! ## A nonzero exit is data, not an execution failure
//!
//! `exec.run` reports `outcome: failed` for any command that exits nonzero — that is the truth
//! about the command — but the operation itself did execute: the process was spawned, its
//! tree was reaped, and the exit status is one of its results (a search tool with no matches
//! exits 1; so does a program that crashed). The fifth state is about the turn, not about the
//! command's verdict, so a *completed* process may stand inside a delivered answer when the
//! result says all three of: the tool is one whose exit status is a result
//! ([`EXIT_STATUS_IS_A_RESULT`]), `failed`, class `external_error`, and an observed exit
//! status. What may not is an execution the harness could not complete: a program that never
//! resolved or never spawned carries no exit status, a timeout or a cancel is
//! `cancelled_quiescent` (or unknown), a policy refusal is `permission_denied` before the
//! process exists, and an unconfirmed process tree leaves `executionQuiescent=false` and
//! refuses the fifth state upstream. The model always receives the command's own streams with
//! that status (the tool result carries the capture envelope), so "the command exited 1 and
//! said why" is a fact it can act on rather than a harness error it cannot.
//!
//! **The tool identity is part of the judgement.** An exit status is only a *result* in a
//! tool whose contract says so. Written as a property of the result alone, this rule would
//! also excuse any other tool that reports `failed`, `external_error` and an exit code — an
//! executor that half-ran and then failed would be relabelled "delivered, nothing judged it".
//! The list below therefore names the tools whose exit status the model is meant to read, and
//! it starts with exactly one entry. A tool added to it takes on an obligation: its exit
//! status must be a verdict about the thing it ran, delivered to the model with that thing's
//! own output, not a code standing in for "the tool broke".
//!
//! The line is drawn at the error class, not at "some call was refused", because the classes
//! say different things:
//!
//! * `InvalidInput` — the model's call was malformed; it was told how to fix it.
//! * `PermissionDenied` — a person (or the policy) refused the work; the turn did less than
//!   it was asked, and `engine::a_denied_approval_starts_no_side_effect` pins that terminal.
//! * `Cancelled`, `Timeout`, `ExternalError`, `InternalError`, … — the turn was stopped or
//!   the harness failed; none of them is the model correcting itself.
//!
//! ## A timeout is a missing result, not a failed turn
//!
//! `Timeout` is on the list above by default, and for a write it belongs there: a write that
//! timed out may have landed half-way, which is a fact about the workspace and not one this
//! state may paper over. A **read** that timed out is a different fact. `web.search` timing
//! out means the pages it would have found were not read; `web.fetch` timing out means one
//! page was not read; the files the turn wrote and the answer it produced are untouched by
//! either. The result carries no output because nothing was handed over, the tool reports
//! that its execution ended ([`TIMEOUT_MAY_STAND`] narrows which effects this may be true
//! for), and the answer is the model's own work with one input missing.
//!
//! The 2026-12-12 real-work run is the case this rule was written for: a `web.search` call
//! hit its 20 s deadline, the model fetched the pages directly instead, wrote a correct
//! answer — and the turn was recorded `failed` with "no verification spec was supplied" as
//! its whole reason (real-work eval F1). A turn that delivered its work is not a failed turn
//! because one call never answered.
//!
//! ## A later successful exec retry supplies the missing observation
//!
//! An `exec.run` timeout still blocks delivery on its own. The operation ledger lifts that
//! block only when a later operation ran the same program with the same argument list and
//! working directory to a paired, quiescent success. The deadline is deliberately excluded
//! from that identity: extending a too-short deadline is a normal retry. A different command,
//! a failed retry, or a success that happened before the timeout does not reconcile it.

use pet_kernel::event::{EffectClass, ErrorClass, Outcome, PairState};
use serde::Serialize;

/// The tools whose exit status is a result of the thing they ran, not a report about the
/// harness.
///
/// `exec.run` supervises one process and hands the model that process's status and streams:
/// a search with no matches exits 1 and that is an answer to the question that was asked.
/// Every other tool keeps its own meaning for `failed · external_error` — for them the class
/// says the tool could not do its job, and an exit code, if any, is part of that failure. The
/// default is therefore "not on this list", which keeps a future tool's executor failure from
/// being read as a business result by accident.
pub(super) const EXIT_STATUS_IS_A_RESULT: [&str; 1] = ["exec.run"];

/// The tools whose `invalid_input` is a *pre-write* refusal: they read their target, found the
/// edit impossible to apply — the anchor matched zero or several times, the file changed since
/// it was read, its bytes are not text — and wrote nothing. `failed · invalid_input` with
/// `side_effect_started = false` is how they say "your edit was refused and the file is
/// untouched", so the model's next, corrected edit is exactly the correction loop the fifth
/// state must not punish.
///
/// The list is deliberately narrower than the fact: a write that failed halfway is
/// `external_error` (and a read-back that disagrees is `outcome_unknown`), so neither can be
/// read as a refusal; and an approval refusal is `not_started · permission_denied` before the
/// tool runs. `doc.replace` reports the same shape for the same reason but has not been
/// audited path by path, so it is not listed yet — an unaudited tool keeping a turn failed is
/// the safe default.
pub(super) const PRE_WRITE_REFUSAL_TOOLS: [&str; 1] = ["fs.edit"];

/// The effect classes whose timeout leaves the turn's other work intact.
///
/// `Read` never writes, and `Network` is what `web.search` and `web.fetch` declare: the query
/// or the page leaves this machine and nothing on it changes. `Write`, `Delete` and `Execute`
/// are deliberately absent — a timed-out write may have landed half-way, and that is
/// `outcome_unknown`'s question, not this one. `Desktop` is absent for the same reason: a
/// click that never reported back may still have been delivered to whatever was in front.
pub(super) const TIMEOUT_MAY_STAND: [EffectClass; 2] = [EffectClass::Read, EffectClass::Network];

/// The facts one dispatched operation contributes to the delivery question.
///
/// A record rather than seven positional arguments: the reading below mixes what the result
/// said (`outcome`, `error_class`, `exit_code`, `side_effect_started`, `execution_quiescent`)
/// with what the tool's descriptor said it could touch (`effect_class`), and swapping two
/// same-typed arguments would still compile.
pub(super) struct OperationFacts<'a> {
    pub tool_name: &'a str,
    pub effect_class: EffectClass,
    pub outcome: Option<Outcome>,
    pub pair_state: Option<PairState>,
    pub error_class: Option<ErrorClass>,
    pub exit_code: Option<i64>,
    pub side_effect_started: Option<bool>,
    pub execution_quiescent: Option<bool>,
}

/// Whether one settled operation may stand inside a delivered answer.
///
/// Four shapes may stand inside a delivered answer, and each says what really happened:
///
/// * a committed success;
/// * a refusal the harness issued for invalid arguments, before anything ran — the tool must
///   also declare that it started no side effect (`ToolExecution::side_effect_started`);
///   `None` (a fact the record does not carry, as on the recovery path, which reads results
///   back from events) is not proof and therefore not enough;
/// * a process that ran to completion and returned a nonzero status, **in a tool whose exit
///   status is a result** ([`EXIT_STATUS_IS_A_RESULT`]): `failed` + `external_error` + an
///   observed exit code. The code is a business result — the model got the streams with it —
///   not an execution error of the harness. The same shape reported by any other tool keeps
///   the turn failed;
/// * a **pre-write refusal of an edit** ([`PRE_WRITE_REFUSAL_TOOLS`]): `failed` +
///   `invalid_input` + `side_effect_started = false`, i.e. the tool rejected the anchor
///   before writing anything. The model is told what was wrong and the file is untouched, so
///   its corrected edit is the same correction loop as any other argument refusal.
/// * a **read that timed out** ([`timeout_left_a_read_unread`]): `failed` + `timeout`, in an
///   effect class that cannot change the workspace, with the tool reporting that its
///   execution ended. The result never arrived, so the answer was produced without it.
///
/// Everything else — an unknown outcome, an unpaired record, a permission or cancel refusal,
/// a spawn or executor failure, a missing exit status, a timed-out write — keeps the turn out
/// of the neutral state.
/// Why this operation keeps the turn out of the neutral state, in the record's own words.
///
/// The decision and the sentence are one function on purpose: the fifth state's gate and the
/// terminal it falls back to when the gate refuses must read the same facts, or a turn is
/// labelled with a reason the gate never checked — the defect this replaces named "no
/// criterion was declared" for a turn whose real trigger was a timed-out search.
pub(super) fn operation_refusal(facts: &OperationFacts<'_>) -> Option<String> {
    match (facts.outcome, facts.pair_state) {
        (Some(Outcome::Succeeded), Some(PairState::Paired)) => None,
        (Some(Outcome::NotStarted), Some(PairState::Paired))
            if facts.error_class == Some(ErrorClass::InvalidInput)
                && facts.side_effect_started == Some(false) =>
        {
            None
        }
        // A tool that supervises a process states its result this way; the status is proof
        // the harness ran it, and `external_error` with no status is how the same tool
        // reports a spawn that never happened. Any other tool's `failed · external_error`
        // is its own failure, whatever exit code it happens to carry.
        (Some(Outcome::Failed), Some(PairState::Paired))
            if EXIT_STATUS_IS_A_RESULT.contains(&facts.tool_name)
                && facts.error_class == Some(ErrorClass::ExternalError)
                && facts.exit_code.is_some() =>
        {
            None
        }
        (Some(Outcome::Failed), Some(PairState::Paired))
            if PRE_WRITE_REFUSAL_TOOLS.contains(&facts.tool_name)
                && facts.error_class == Some(ErrorClass::InvalidInput)
                && facts.side_effect_started == Some(false) =>
        {
            None
        }
        _ if timeout_left_a_read_unread(facts) => None,
        _ => Some(unsettled_sentence(facts)),
    }
}

/// Whether this operation's timeout is a **missing result** rather than a failed turn.
///
/// True for a read or a fetch whose own deadline expired: nothing was written, the tool says
/// its execution ended (`execution_quiescent`), and the answer simply lacks what the call
/// would have read. `execution_quiescent` is required and `None` is not enough — a result
/// that cannot say its execution stopped is not proof that nothing is still running.
pub(super) fn timeout_left_a_read_unread(facts: &OperationFacts<'_>) -> bool {
    facts.outcome == Some(Outcome::Failed)
        && facts.pair_state == Some(PairState::Paired)
        && facts.error_class == Some(ErrorClass::Timeout)
        && TIMEOUT_MAY_STAND.contains(&facts.effect_class)
        && facts.execution_quiescent == Some(true)
}

/// What a record says about an operation that may not stand inside a delivered answer.
fn unsettled_sentence(facts: &OperationFacts<'_>) -> String {
    let tool = facts.tool_name;
    let class = facts
        .error_class
        .map(|class| format!(" · {}", wire(&class)))
        .unwrap_or_default();
    match (facts.outcome, facts.pair_state) {
        (None, _) => format!("{tool} never reported a result"),
        (_, None) => format!("{tool}'s result is unpaired, so it settles nothing"),
        (Some(outcome), _) => format!("{tool} ended {}{class}", wire(&outcome)),
    }
}

/// The wire spelling of an enum the contract already names, so a sentence quotes the record's
/// own vocabulary instead of a `{:?}` rendering of it.
fn wire<T: Serialize>(value: &T) -> String {
    serde_json::to_value(value)
        .ok()
        .and_then(|value| value.as_str().map(str::to_string))
        .unwrap_or_else(|| "unknown".to_string())
}

/// Whether a call refused before an operation existed may stand inside a delivered answer.
pub(super) fn call_refused(error_class: ErrorClass) -> bool {
    error_class == ErrorClass::InvalidInput
}

/// The wire spelling of one error class (`timeout`, `permission_denied`, …), so a sentence
/// about a refused call quotes the same vocabulary the record does.
pub(super) fn class_name(class: ErrorClass) -> String {
    wire(&class)
}
