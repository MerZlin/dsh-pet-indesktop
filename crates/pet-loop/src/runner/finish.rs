use super::fish_review::HostExecObservation;
use super::model::{
    class_remedy, finish_reason_name, outcome_delivers_body, outcome_served,
    request_failure_reason, stage_prefix, ModelCall, RequestIntent,
};
use super::{TurnRunner, TurnSession};
use crate::brokers::in_millis;
use crate::{
    bounded, failing_evidence_bullet, partial_results_record_owned, ApprovalDecision,
    ApprovalReply, ApprovalRequest, LoopError, TurnReport, REASON_DETAIL_LIMIT,
};
use crate::{progress, usage};
use pet_kernel::canonical::{payload_digest, sha256_digest};
use pet_kernel::event::{
    Category, DeliveryPayload, FinishReason, Outcome, Quiescence, ReasonCode, TerminalState,
    TurnTerminalPayload, TurnUsage, Verdict, VerificationEvidencePayload, VerifierIndependence,
};
use pet_kernel::ports::{
    CapabilityState, ChatMessage, PreparedCall, ProviderError, ProviderErrorClass,
    ProviderErrorStage, ProviderOutcome, Role, ToolExecution, Usage, Verifier, VerifyContext,
    VerifyMode, VerifySpec, USAGE_MISSING_PROVIDER_DID_NOT_REPORT,
};
use pet_kernel::time::now_rfc3339_millis;
use pet_kernel::{AcceptOutcome, DedupKey};
use serde_json::{json, Value};
use std::sync::Arc;
use std::time::{Duration, Instant};

/// The one instruction a turn gets when its budget is spent and the user has been
/// told nothing yet.
///
/// It asks for words and says the tools are gone, because the alternative — a
/// `completed_verified` with an empty body — is a turn that reads as finished and
/// answers nothing. It starts no new work by construction: the request carries no
/// tool declarations.
const WRAP_UP_INSTRUCTION: &str = "The turn's budget is spent, so the work is over. The user has not been told anything yet: answer them now, in text, with what was done and what is still open. No tools are available for this reply.";

/// What a delivery whose artifacts verified but whose answer is empty names as the
/// item still open.
///
/// It is the same fact the terminal's reason detail states, in the one field
/// `contracts/events.schema.json::payloadDelivery` has for "this is not all of it".
const NO_ANSWER_PENDING: &str = "no answer text was produced: the turn stopped at its budget \
                                  before the model answered, so only the verified artifacts \
                                  are delivered";

/// What a budget terminal with nothing to hand over names as the item still open.
///
/// The delivery is empty, and saying so is the whole point: before D4.5-A4 a budget
/// terminal that declared no verification wrote **no** delivery and **no** pending item,
/// so "the budget ran out" was the only thing the record said and nothing said the user
/// had been left without an answer.
const NO_ANSWER_AT_BUDGET: &str = "no answer text was produced: the turn stopped at its budget \
                                   before the model answered, and no independent verification \
                                   ran, so nothing in this turn is confirmed complete";

/// The same, when a verification did run and did not confirm the work.
///
/// The two are different facts, and a real sample showed the first one being written for
/// the second: a turn whose artifacts check came back `inconclusive` still has to say the
/// check happened and settled nothing. "Nothing verified it" would be a claim about the
/// record that the record itself contradicts.
const NO_ANSWER_AT_BUDGET_UNCONFIRMED: &str = "no answer text was produced: the turn stopped \
                                   at its budget before the model answered, and the \
                                   independent verification that then ran did not confirm the \
                                   work, so nothing in this turn is confirmed complete";

/// What a budget terminal's delivery names when the wrap-up did produce words.
///
/// `partial: true` alone says "not all of it"; this says *why* — the words were never put
/// to the verifier, so they are a draft and not a finished answer.
const BUDGET_DRAFT_PENDING: &str = "no independent verification ran on this turn, so the answer \
                                    is a draft: the turn stopped at its budget";

/// The same, when a verification ran and did not confirm the work.
const BUDGET_DRAFT_UNCONFIRMED: &str = "the independent verification did not confirm the work \
                                    before the budget ran out, so the answer is a draft";

/// How many tools-withheld continuations a length-truncated answer may get.
///
/// Each continuation keeps and appends the text already produced; the output limit is a
/// model fact, so recovering from it is bounded by this count, the stream-idle policy,
/// and any explicit turn wall clock — never by a hidden 15 s or 120 s deadline.
pub(super) const MAX_LENGTH_CONTINUATIONS: u32 = 3;

/// How often the closing wait re-reads the children's progress, capped by the idle
/// allowance so a short configured wait in a test is polled proportionally.
///
/// What the closing wait ended with.
///
/// `TimedOut` carries the children that are still running: the parent delivers on time, but
/// its terminal/delivery record must name them as `quiescence_pending` instead of claiming
/// the whole tree is quiet. `result_landed` keeps the old behaviour where a result that
/// became available during the wait triggers another model round even when another sibling
/// is still running.
pub(super) enum ChildCloseOutcome {
    ChildrenClosed,
    ResultLanded,
    TimedOut {
        pending: ChildQuiescencePending,
        result_landed: bool,
    },
}

impl ChildCloseOutcome {
    pub(super) fn result_landed(&self) -> bool {
        match self {
            ChildCloseOutcome::ResultLanded => true,
            ChildCloseOutcome::TimedOut { result_landed, .. } => *result_landed,
            ChildCloseOutcome::ChildrenClosed => false,
        }
    }
}

/// The non-detached children that were still running when the closing wait reached its
/// idle or parent-deadline bound.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(super) struct ChildQuiescencePending {
    pub(super) running: u64,
    pub(super) children: Vec<pet_kernel::ports::ChildPending>,
    /// True when a child-state or result read failed during the closing wait, so the report
    /// names an unconfirmed state instead of pretending the children closed.
    pub(super) unconfirmed: bool,
    /// Finished task results (their `taskId@revision` receipts) that no served request has
    /// shown the model yet; the next turn's projection still offers them.
    pub(super) unshown: Vec<String>,
    /// Finished write-capable task results a served request has shown the model, but whose
    /// merge into the workspace has not committed; the next projection will not offer these
    /// again, so the delivery must state the merge still owes.
    pub(super) unmerged: Vec<String>,
    /// Transient readiness facts: a merge could not be prepared yet because a must-join
    /// child is still settling. Recomputed from the fresh join state on every recheck, so a
    /// readiness fact that has resolved cannot survive there.
    pub(super) readiness: Vec<String>,
    /// Permanent failures with no receipt of their own, such as a merge proposal that did not
    /// commit or a result read that failed. Kept apart from readiness so a recheck rebuilds
    /// transient state without erasing a real failure.
    pub(super) notes: Vec<String>,
}

impl ChildQuiescencePending {
    /// The record for pending facts that arrived after the closing wait: nothing running that
    /// this wait saw, and only the facts the caller is about to add.
    fn from_facts(facts: DeliveryFacts, notes: Vec<String>) -> ChildQuiescencePending {
        ChildQuiescencePending {
            running: facts.running,
            children: facts.children,
            unconfirmed: facts.unconfirmed,
            unshown: facts.unshown,
            unmerged: facts.owed,
            readiness: facts.readiness,
            notes,
        }
    }

    fn is_empty(&self) -> bool {
        self.running == 0
            && self.children.is_empty()
            && !self.unconfirmed
            && self.unshown.is_empty()
            && self.unmerged.is_empty()
            && self.readiness.is_empty()
            && self.notes.is_empty()
    }
}

/// Whether a receipt names a finished child task result rather than one of the other async
/// input lanes (`exec:` background terminals, `guidance:`/`reply:` child messages).
fn is_task_result_receipt(receipt: &str) -> bool {
    !receipt.starts_with("exec:")
        && !receipt.starts_with("guidance:")
        && !receipt.starts_with("reply:")
}

/// Mirrors `pet_harness::async_inputs::UNAVAILABLE_RUNNING`: the child source reports this
/// from `still_running` when its child-state read failed.
const UNAVAILABLE_RUNNING: u64 = u64::MAX;

enum ChildResultProbe {
    None,
    Landed { task_refs: Vec<String> },
    Unavailable,
}

impl ChildResultProbe {
    fn landed(&self) -> bool {
        matches!(self, ChildResultProbe::Landed { .. })
    }
}

#[derive(Default)]
struct MergeCandidateFacts {
    owed: Vec<String>,
    superseded: Vec<String>,
}

struct JoinState {
    running: u64,
    children: Vec<pet_kernel::ports::ChildPending>,
    unconfirmed: bool,
    unshown: Vec<String>,
    readiness: Vec<String>,
}

/// One reading of everything a delivery owes about its children, taken from the durable rows.
///
/// Both closing paths read the same facts through this one shape — the budget close, and the
/// post-wrap-up recheck — so "what is still pending" cannot mean two things depending on which
/// path asked.
struct DeliveryFacts {
    running: u64,
    children: Vec<pet_kernel::ports::ChildPending>,
    unconfirmed: bool,
    /// Settled results no answered request has shown yet.
    unshown: Vec<String>,
    /// Current-generation results a request has shown but no merge has committed.
    owed: Vec<String>,
    /// Older revisions a resume superseded. Reported, never pending.
    superseded: Vec<String>,
    /// Transient refusals: a merge that could not be prepared because the join is not closed.
    readiness: Vec<String>,
}

impl DeliveryFacts {
    /// Nothing known yet: no child running, nothing owed. The starting point for a pending
    /// record built from facts that arrive later.
    fn default_pass() -> DeliveryFacts {
        DeliveryFacts {
            running: 0,
            children: Vec::new(),
            unconfirmed: false,
            unshown: Vec::new(),
            owed: Vec::new(),
            superseded: Vec::new(),
            readiness: Vec::new(),
        }
    }

    /// No must-join child of this turn still holds the delivery join.
    fn join_closed(&self) -> bool {
        self.running == 0 && self.children.is_empty() && !self.unconfirmed
    }

    fn has_pending(&self) -> bool {
        self.running > 0
            || !self.children.is_empty()
            || self.unconfirmed
            || !self.unshown.is_empty()
            || !self.owed.is_empty()
            || !self.readiness.is_empty()
    }
}

/// What a delivery names when a check ran and rejected the answer.
const FAILED_DRAFT_PENDING: &str = "verification did not pass; the answer is a draft";

/// What a length-exhausted turn names as the item still open when a half answer exists.
///
/// `contracts/turn-lifecycle.md` §3.2 (降级仍失败时的诚实收口): the terminal stays
/// `failed`, the words the model did produce are handed over, and this item says what is
/// missing from them. "这一轮没做成" is not the record's text when a body exists — the
/// body exists, it just stops in the middle, and the difference between those two
/// statements is the whole of this constant.
const LENGTH_CUT_OFF_PENDING: &str = "the answer was cut off at the model's output limit after \
    three bounded continuations: the draft above is the text that exists, it stops in the \
    middle, and nothing here states the rest was written. Raise the output budget, turn \
    thinking off for this request, or point the run at a model with a larger output window";

/// What a length-exhausted turn names when it has no body to hand over either.
const LENGTH_NO_BODY_PENDING: &str = "no answer text was produced: the model hit its output \
    limit every time, so there is no draft to read. Turn thinking off for this request, raise \
    the output budget, or point the run at a model that emits text before it thinks through";

/// What an unjudged turn names when it has no answer to hand over either.
///
/// Kept separate from [`NO_ANSWER_AT_BUDGET`]: the budget variant says *why* the turn
/// stopped, and copying it here would report a budget trigger that never fired.
const NO_ANSWER_AT_INCONCLUSIVE: &str = "no answer text was produced: the turn ended without \
                                          a verdict before the model answered, so the delivery \
                                          carries no words and nothing in it is confirmed \
                                          complete";

/// What an unjudged turn names as the item still open when it declared no criterion.
///
/// A missing verification criterion is a fact, not the user's homework: the payload is
/// built by the product, so this sentence states what was and was not judged and never tells
/// the user or submission to pass a `verification` command. Before D4.5-A8 this case ended
/// `failed·verification_failed` with **no delivery and no pending item at all**, so the
/// record read as a rejected answer and named nothing.
const NO_CRITERION_PENDING: &str = "no independent criterion judged this turn: no verification \
                                     spec was supplied, so completion is not claimed as \
                                     independently verified";

/// What the terminal says when a turn delivered an answer that nothing judged (W30-N07).
///
/// Deliberately not a failure sentence: the ruling's point is that "no criterion was
/// declared" is neither success nor failure. It names what did happen (the answer was
/// delivered and can be read) and what did not (no independent judgement of it, and no
/// completion claim), without asking the user for a submission verification command.
const DELIVERY_WITHOUT_CRITERIA_NOTE: &str = "the answer was delivered and can be read, but \
    the turn declared no verification spec, so no independent criterion judged this \
    turn's work: nothing in this record says the goal was reached, the facts are right or \
    the artifacts are good, and completion is not claimed as independently verified";

/// The one bounded question asked of a model that wrote workspace deliverables and is
/// about to deliver with `request.verification = None`.
///
/// The reply can only select a candidate `VerifySpec` from commands this turn already
/// ran successfully via `exec.run`; tools are withheld on this request and it is asked
/// at most once per turn. A pass on the resulting spec is 独立执行信号而非审美结论: an
/// independent child process re-ran the command and produced an exit status, not an
/// independent judgement of taste, aesthetics or overall work quality.
const VERIFICATION_SPEC_INSTRUCTION: &str = "\
Before this turn with workspace writes can deliver without a declared verification spec, you get \
ONE chance to choose a verification check from the commands this turn ALREADY executed successfully \
with exec.run (each ran to exit code 0). Below is the complete and only list of eligible candidates as a \
JSON array; you may NOT invent any other command, script, or path for the harness to execute. \
Reply ONLY with JSON selecting one listed candidate exactly: {\"verification\":{\"command\":[\"program\",\"arg\"],\"cwd\":\"...\",\"expectExitCode\":0}}. \
The \"command\" argv and \"cwd\" must match one candidate in the list and \"expectExitCode\" must be 0. \
Do NOT use mode \"artifacts\", do NOT add expectFile/expectDigest, and do NOT substitute a different cwd or \
a cleanup/delete command that did not run above. If none of these executed checks verifies what you are \
delivering, reply {\"verification\":null}. Passing means an independent child process re-ran that command \
and got exit 0: an independent execution signal, not an aesthetic or overall quality judgement. \
No tools are available; do not call tools.\nCandidates (JSON array):\n";

const SUPPLEMENT_PROVIDER_DETAIL_LIMIT: usize = 180;
const SUPPLEMENT_PROVIDER_REMEDY_MIN: usize = 16;

/// Leading excerpt that stays inside `limit` characters, ending with a one-character
/// ellipsis when the text is longer. Used for the already-redacted provider message and
/// the fixed class remedy so one cannot consume the other's budget.
fn char_prefix_snippet(text: &str, limit: usize) -> String {
    if limit == 0 {
        return String::new();
    }
    if text.chars().count() <= limit {
        return text.to_string();
    }
    let mut kept: String = text.chars().take(limit - 1).collect();
    kept.push('…');
    kept
}

fn supplement_provider_failure_detail(error: &ProviderError) -> String {
    let usage = error.usage_for_ledger();
    let usage_note = usage
        .missing
        .as_ref()
        .map(|missing| format!(" (usage missing: {}; 0 tokens reported)", missing.reason))
        .unwrap_or_default();
    let prefix = format!("{}{:?}{usage_note}: ", stage_prefix(error), error.class);
    let remedy = class_remedy(error);
    let total = prefix.chars().count() + error.message.chars().count() + remedy.chars().count();
    if total <= SUPPLEMENT_PROVIDER_DETAIL_LIMIT {
        return format!("{prefix}{}{remedy}", error.message);
    }
    if remedy.is_empty() {
        return bounded(
            &format!("{prefix}{}", error.message),
            SUPPLEMENT_PROVIDER_DETAIL_LIMIT,
        );
    }
    let remaining = SUPPLEMENT_PROVIDER_DETAIL_LIMIT.saturating_sub(prefix.chars().count());
    if remaining == 0 {
        return char_prefix_snippet(&prefix, SUPPLEMENT_PROVIDER_DETAIL_LIMIT);
    }
    // The provider's own (already redacted) message gets priority; the fixed remedy
    // keeps a bounded leading snippet, and any unused message space returns to it.
    let remedy_min = SUPPLEMENT_PROVIDER_REMEDY_MIN
        .min(remedy.chars().count())
        .min(remaining / 3);
    let message_budget = remaining.saturating_sub(remedy_min);
    let message = char_prefix_snippet(&error.message, message_budget);
    let remedy_budget = remaining.saturating_sub(message.chars().count());
    let remedy = char_prefix_snippet(&remedy, remedy_budget);
    format!("{prefix}{message}{remedy}")
}

fn supplement_retry_note(error: &ProviderError) -> String {
    match error.attempts {
        0 => "the provider reported no attempt count; this one-shot supplement request has a retry budget of 0, so no further retry was issued".to_string(),
        1 => "1 provider attempt was spent; this one-shot supplement request has a retry budget of 0, so no further retry was issued".to_string(),
        attempts => format!(
            "{attempts} provider attempts were spent; the retry budget was exhausted and no further retry was issued"
        ),
    }
}

fn verification_spec_instruction(candidates: &[VerifySpec]) -> String {
    let listed: Vec<Value> = candidates
        .iter()
        .map(|candidate| {
            json!({
                "command": candidate.command,
                "cwd": pet_kernel::paths::display_path(&candidate.cwd),
                "expectExitCode": candidate.expect_exit_code,
            })
        })
        .collect();
    let array_text = serde_json::to_string(&listed).unwrap_or_else(|_| "[]".to_string());
    format!("{VERIFICATION_SPEC_INSTRUCTION}{array_text}")
}

/// Scope note attached to every completed/failed/budget terminal reached with a
/// model-supplemented spec: 独立执行信号而非审美结论, never a quality verdict.
const SUPPLEMENTED_VERIFICATION_SCOPE_NOTE: &str = "the verification spec was selected by the \
    model on the harness's one-time supplement request from a command this turn already ran \
    successfully with exec.run: its result is an independent execution signal of that command's \
    exit status in a separate process, not an independent judgement of overall or aesthetic quality";

/// Provenance stamped into the verification record's notes and execution_note fields
/// so a stored result alone shows where its spec came from, without schema changes.
const SUPPLEMENTED_EXECUTION_NOTE_PROVENANCE: &str = "spec provenance: model supplement selecting \
    a prior successful exec.run command of this turn";

/// Upper bound on stored verification candidates per turn.
pub(super) const VERIFICATION_CANDIDATE_SLOTS: usize = 32;

/// The same, when a criterion was declared and no verdict came back.
const UNJUDGED_PENDING: &str = "nothing judged this turn's work: the independent \
                                verifier could not reach a verdict, so the answer is a \
                                draft";

/// What the terminal says when the verifier ran and could not judge.
///
/// It keeps the verifier's own reason code (`verifier_timeout`,
/// `environment_not_reproducible`, `verifier_output_limit`, `verifier_failed`, …) because
/// "which of the four ways it could not judge" is the fact a reader needs, and it says
/// outright that no further model request was made: a missing instrument is not a finding
/// the model could act on.
const INCONCLUSIVE_NOTE: &str = "the independent verification could not judge the work, so \
                                 no verdict exists and completion cannot be claimed; no \
                                 further model request was made, because a missing or \
                                 unrunnable criterion is not a finding the model can fix";

/// What the fifth state adds when a tool's own deadline is the only thing that went wrong.
///
/// The delivered answer is the model's work and one call never came back: `web.search`
/// hitting its 20 s timeout leaves the pages it would have found unread, and the turn's other
/// work stands. Naming it is the point — before this the record said "no criterion was
/// declared" and nothing about the call that actually failed (real-work eval F1, 2026-12-12).
const TOOL_TIMEOUT_PENDING: &str = "a tool timed out and its result is not part of this \
                                    answer: nothing was written in its place and nothing was \
                                    invented, so re-run it if what it was meant to read matters";

/// What the terminal says when a criterionless turn also failed to settle its own dispatch
/// record and therefore may not stand as a delivery.
///
/// Kept apart from a clean no-criterion sentence: this one says why the work itself could
/// not be handed over. Callers put the real blocker first and keep this note after it.
const NO_CRITERION_REFUSED_NOTE: &str = "no verification spec was supplied, so nothing judged \
                                         this turn's work and completion cannot be claimed, and \
                                         the answer could not stand as a delivered one either";

/// What one finalization record states about the attempt it describes.
///
/// The fields are the contract's own: `trigger` says why finalization started
/// (`contracts/turn-lifecycle.schema.json` admits `budget_wrapup` beside `length`),
/// `attemptIndex` 0 denotes the ordinary budget wrap-up and 1..=3 the bounded
/// length continuations. `classification`/`outcome` describe **this attempt's**
/// answer rather than the one that triggered it.
struct FinalizationFacts<'a> {
    trigger: &'a str,
    attempt_index: u64,
    classification: &'a str,
    outcome: &'a str,
    reasoning_disabled: bool,
}

/// How the cancel reason the caller gave maps onto the contract's own vocabulary.
///
/// `owner_destroy` is the reason that cannot be attested: the process that would have
/// reported the stop is the one going away, so `quiescenceAttested` is false and
/// `reconcileOwner` moves to the next start. Everything else is a stop this process is
/// alive to describe, including a reason string this build does not know — the same
/// reading the terminal already takes (`user_cancelled`).
pub(crate) fn cancel_attribution(reason: &str) -> (&'static str, &'static str, bool) {
    match reason {
        "parent_cancel" => ("parent_cancel", "parent_turn", true),
        "system_timeout" => ("system_timeout", "watchdog", true),
        "owner_shutdown" | "owner_destroy" => ("owner_destroy", "owner_process", false),
        _ => ("user_stop", "user", true),
    }
}

/// What one run of the independent verifier produced.
///
/// Two outcomes, kept apart on purpose: a verdict is evidence, and "the verifier
/// could not run" is the absence of evidence. Only a `Verdict` may complete a turn.
enum VerificationAttempt {
    /// A verdict came back; the full result is stored under this reference.
    Verdict {
        verdict: Verdict,
        result_ref: pet_kernel::BlobRef,
        independence: VerifierIndependence,
    },
    /// No verdict exists, and a turn cannot be completed on a missing one.
    Unavailable(String),
    /// A model-supplemented command spec was refused by the approval gate before
    /// `begin_verification_attempt`: no process spawned, no verification evidence
    /// written, and `verify_and_record` already rolled `request.verification` back to
    /// `None` with `verification_supplemented` reset. Never mapped to `Unavailable`
    /// or `Failed · verification_inconclusive` by delivery paths.
    NotAuthorized(String),
    Cancelled,
}

/// Outcome of the ApprovalBroker gate on a model-supplemented command verification.
enum SupplementApproval {
    Approved,
    Refused(String),
    TurnCancelled,
}

const SUPPLEMENT_APPROVAL_SUMMARY_MARK: &str = "criterionSource=model_supplement";

fn unapproved_supplement_detail(reason: &str) -> String {
    format!("模型补选未获批准 (model-supplemented verification spec was not approved): {reason}")
}

/// What one verification pass decided for the turn.
pub(super) enum VerificationFinish {
    /// The verdict was not a pass and its finding is durable as a follow-up: the model
    /// answers again in the same turn, and the verifier is run again afterwards.
    FollowUp,
    /// The turn is over; the terminal has already been written.
    Terminal(Box<TurnReport>),
}

/// What the one-time verification-spec supplement request produced.
///
/// Kept explicit rather than an `Option<VerifySpec>`: a model that declined or sent an
/// unusable reply, a request that never got an answer, and the shared parent budget
/// refusing dispatch are three different facts, and only the first may read as "no
/// selection".
enum VerificationSupplement {
    /// The reply matched one stored prior `exec.run` candidate exactly.
    Selected(VerifySpec),
    /// The model answered without selecting a candidate: explicit `verification: null`,
    /// an unmatched or invalid reply, a reply carrying tools, or a non-delivering finish.
    Declined,
    /// The supplement request itself failed before a selection could be read.
    Failed(VerificationSupplementFailure),
    /// The turn was cancelled before or while the supplement request ran.
    Cancelled,
    /// The shared parent request pool refused the request before dispatch; the existing
    /// parent-budget refusal terminal owns that fact.
    ParentBudgetExhausted(ProviderError),
}

/// Why the supplement request produced no answer the turn could match.
enum VerificationSupplementFailure {
    /// The provider request failed with its own error detail (transport, HTTP error,
    /// idle timeout, or another provider failure class).
    Provider(ProviderError),
    /// The supplement prompt could not be assembled or sent at all.
    Unavailable(String),
    /// The request hit the turn's request deadline before returning an answer.
    TimedOut,
}

pub(super) enum FinalizationResult {
    Recovered(String),
    Cancelled,
    /// The recovery did not finish the answer. `partial` carries the body that **does**
    /// exist — the original truncated text plus whatever the bounded continuations added —
    /// because `contracts/turn-lifecycle.md` §3.2 forbids a length-exhausted turn from
    /// collapsing into "this round did nothing" when words were in fact produced.
    Failed {
        codes: Vec<ReasonCode>,
        partial: Option<String>,
    },
}

/// Whether a length-truncated round spent non-reasoning output that produced neither text
/// nor a usable call. The provider prunes a tool call whose JSON arguments were cut off at
/// the output limit (openai.rs `StreamAccumulator::finish`), so the recorded blocks hold
/// only the reasoning while the reported usage still counts the pruned call's tokens. That
/// is cut work, not a reasoning-only final answer, and must not enter finalization as
/// `reasoning_only_length`.
pub(super) fn length_cut_tool_call(outcome: &ProviderOutcome) -> bool {
    if outcome.finish_reason != FinishReason::Length
        || !outcome.text.trim().is_empty()
        || !outcome.tool_calls.is_empty()
        || !outcome.usage.is_measured()
    {
        return false;
    }
    match outcome.usage.reasoning_tokens {
        Some(reasoning) => outcome.usage.output_tokens > reasoning,
        // A thinking-disabled retry reports no reasoning tokens; with no reasoning text
        // either, any counted output that left neither text nor a call is a pruned call.
        None => outcome.reasoning.trim().is_empty() && outcome.usage.output_tokens > 0,
    }
}

/// Whether a length-truncated round spent its output budget on reasoning and produced
/// neither answer text nor a tool call.
///
/// Such a round was cut while thinking, with the tool table still attached. Retrying it
/// once with thinking off and the tools kept lets the model reissue a call or answer;
/// withdrawing the tools instead is what once produced tool-call markup as plain text.
///
/// `requested_max_tokens` is the output ceiling this request asked for. A provider that
/// reports no `reasoning_tokens` split is treated as reasoning-exhausted only when the
/// reported output reached that ceiling, so a short reasoning-only reply that hit some
/// other limit still follows the existing finalization classification.
pub(super) fn reasoning_exhausted_output(
    outcome: &ProviderOutcome,
    requested_max_tokens: u64,
) -> bool {
    if outcome.finish_reason != FinishReason::Length
        || !outcome.text.trim().is_empty()
        || !outcome.tool_calls.is_empty()
        || !outcome.usage.is_measured()
    {
        return false;
    }
    let output = outcome.usage.output_tokens;
    if output == 0 {
        return false;
    }
    match outcome.usage.reasoning_tokens {
        Some(reasoning) => reasoning >= output,
        None => {
            !outcome.reasoning.trim().is_empty()
                && requested_max_tokens > 0
                && output >= requested_max_tokens
        }
    }
}

/// Keeps a partial draft only when it carries text a reader can use.
fn non_empty_text(text: String) -> Option<String> {
    (!text.trim().is_empty()).then_some(text)
}

/// Builds a verification candidate ONLY from this turn's own `exec.run` call that
/// genuinely finished `Outcome::Succeeded` with `exit_code == Some(0)`. Program and
/// args come from `prepared.arguments` (preferring `exec.resolved_executable` for the
/// program), `cwd` from `exec.cwd` (defaulting to workspace root), `expect_exit_code`
/// fixed at 0 and never taken from the model. Non-zero exits and tautologies never
/// become candidates, so a later selection can never run an unexecuted command.
pub(super) fn exec_verification_candidate(
    prepared: &PreparedCall,
    execution: &ToolExecution,
    workspace_root: &str,
) -> Option<VerifySpec> {
    if prepared.tool_name != "exec.run"
        || execution.outcome != Outcome::Succeeded
        || execution.exit_code != Some(0)
    {
        return None;
    }
    let arg_program = prepared.arguments.get("program").and_then(Value::as_str)?;
    if arg_program.trim().is_empty() {
        return None;
    }
    let program = prepared
        .exec
        .as_ref()
        .and_then(|exec| exec.resolved_executable.as_deref())
        .filter(|resolved| !resolved.trim().is_empty())
        .unwrap_or(arg_program);
    let mut command = vec![program.to_string()];
    match prepared.arguments.get("args") {
        None | Some(Value::Null) => {}
        Some(Value::Array(items)) => {
            for item in items {
                command.push(item.as_str()?.to_string());
            }
        }
        Some(_) => return None,
    }
    if is_tautological_command(&command) {
        return None;
    }
    if command
        .iter()
        .any(|word| !selectable_verification_word(word))
    {
        return None;
    }
    let cwd = prepared
        .exec
        .as_ref()
        .and_then(|exec| exec.cwd.as_deref())
        .filter(|cwd| !cwd.trim().is_empty())
        .unwrap_or(workspace_root);
    Some(VerifySpec {
        mode: VerifyMode::Command,
        command,
        cwd: std::path::PathBuf::from(cwd),
        expect_exit_code: 0,
        expect_file: None,
        expect_digest: None,
        artifacts: Vec::new(),
    })
}

/// One argv word the supplement selector accepts back. Shared by candidate construction
/// and reply matching so a flagged candidate is always selectable.
fn selectable_verification_word(word: &str) -> bool {
    !word.trim().is_empty()
}

/// Whether two candidate working directories name the same directory under the same
/// platform rule the selector uses.
fn same_verification_cwd(left: &std::path::Path, right: &std::path::Path) -> bool {
    let left_key = pet_kernel::paths::display_path(left);
    let right_key = pet_kernel::paths::display_path(right);
    if cfg!(windows) {
        left_key.eq_ignore_ascii_case(&right_key)
    } else {
        left_key == right_key
    }
}

fn verification_spec_matches(
    expect_exit_code: i64,
    command: &[String],
    cwd: &std::path::Path,
    candidate: &VerifySpec,
) -> bool {
    i64::from(candidate.expect_exit_code) == expect_exit_code
        && candidate.command == command
        && same_verification_cwd(&candidate.cwd, cwd)
}

fn same_verification_spec(left: &VerifySpec, right: &VerifySpec) -> bool {
    verification_spec_matches(
        i64::from(left.expect_exit_code),
        &left.command,
        &left.cwd,
        right,
    )
}

/// Records one candidate in the turn's bounded LRU selectable pool (least recently used
/// at index 0, most recently used at the end) and answers whether this execution entered
/// or refreshed the pool. The pool stays bounded by `VERIFICATION_CANDIDATE_SLOTS`, and
/// only entries currently in it can be selected back by exact argv and cwd.
pub(super) fn record_verification_candidate(
    candidates: &mut Vec<VerifySpec>,
    candidate: Option<VerifySpec>,
) -> bool {
    let Some(candidate) = candidate else {
        return false;
    };
    if candidate.expect_exit_code != 0
        || candidate.command.is_empty()
        || candidate
            .command
            .iter()
            .any(|word| !selectable_verification_word(word))
    {
        return false;
    }
    if let Some(position) = candidates
        .iter()
        .position(|known| same_verification_spec(known, &candidate))
    {
        let known = candidates.remove(position);
        candidates.push(known);
        return true;
    }
    if candidates.len() >= VERIFICATION_CANDIDATE_SLOTS {
        candidates.remove(0);
    }
    candidates.push(candidate);
    true
}

/// Projects host observations for the outgoing review request against the current
/// candidate pool. An observation stays a selectable candidate only if it entered the
/// pool when recorded (historical admission) and its exact argv/cwd/exit code still
/// matches a live pool entry; stored observations are left unmodified.
pub(super) fn host_observations_for_review(
    observations: &[HostExecObservation],
    candidates: &[VerifySpec],
) -> Vec<HostExecObservation> {
    observations
        .iter()
        .cloned()
        .map(|mut observation| {
            observation.verification_candidate = observation.verification_candidate
                && observation.cwd.as_deref().is_some_and(|cwd| {
                    observation.exit_code.is_some_and(|exit_code| {
                        candidates.iter().any(|candidate| {
                            verification_spec_matches(
                                exit_code,
                                &observation.argv,
                                std::path::Path::new(cwd),
                                candidate,
                            )
                        })
                    })
                });
            observation
        })
        .collect()
}

/// Matches the model's supplement reply against one stored candidate: `command` argv
/// must be identical, `cwd` must resolve to the candidate's directory, and
/// `expectExitCode` must be 0. On a match the caller gets the STORED candidate spec
/// (never model-authored fields such as `expectFile`/`expectDigest`), so an unmatched
/// reply can never cause a process to run.
fn verification_spec_from_text(
    text: &str,
    candidates: &[VerifySpec],
    workspace_root: &str,
) -> Option<VerifySpec> {
    let trimmed = text.trim();
    let value: Value = match serde_json::from_str(trimmed) {
        Ok(value) => value,
        Err(_) => {
            let start = trimmed.find('{')?;
            let end = trimmed.rfind('}')?;
            if end <= start {
                return None;
            }
            serde_json::from_str(&trimmed[start..=end]).ok()?
        }
    };
    let body = value.get("verification").unwrap_or(&value);
    if body.is_null() {
        return None;
    }
    if let Some(mode) = body.get("mode") {
        if !mode.is_null() && mode.as_str() != Some("command") {
            return None;
        }
    }
    for extra in ["expectFile", "expectDigest"] {
        if body.get(extra).is_some_and(|field| !field.is_null()) {
            return None;
        }
    }
    let items = body.get("command")?.as_array()?;
    if items.is_empty() {
        return None;
    }
    let mut command = Vec::with_capacity(items.len());
    for item in items {
        let word = item.as_str()?;
        if !selectable_verification_word(word) {
            return None;
        }
        command.push(word.to_string());
    }
    let expect_exit_code = match body.get("expectExitCode") {
        None | Some(Value::Null) => 0,
        Some(value) => i32::try_from(value.as_i64()?).ok()?,
    };
    if expect_exit_code != 0 {
        return None;
    }
    let root_path = std::path::PathBuf::from(workspace_root);
    let reply_cwd = match body.get("cwd").and_then(Value::as_str) {
        None | Some("") | Some(".") => root_path,
        Some(raw) => {
            let raw_path = std::path::Path::new(raw);
            if raw_path.is_absolute() {
                raw_path.to_path_buf()
            } else {
                root_path.join(raw_path)
            }
        }
    };
    candidates
        .iter()
        .find(|candidate| {
            candidate.expect_exit_code == expect_exit_code
                && candidate.command == command
                && same_verification_cwd(&candidate.cwd, &reply_cwd)
        })
        .cloned()
}

/// Marks stored verification results produced from a supplemented spec: provenance in
/// `notes` and in the `execution_note` text carried by command/exit evidence summaries.
fn stamp_supplemented_provenance(result: &mut Value) {
    let tag = SUPPLEMENTED_EXECUTION_NOTE_PROVENANCE;
    let existing_notes = result
        .get("notes")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    let notes = if existing_notes.is_empty() {
        tag.to_string()
    } else {
        format!("{existing_notes}; {tag}")
    };
    result["notes"] = json!(bounded(&notes, 4_096));
    if let Some(evidence) = result.get_mut("evidence").and_then(Value::as_array_mut) {
        for item in evidence {
            let kind = item
                .get("kind")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string();
            if kind != "command_output" && kind != "exit_code" {
                continue;
            }
            let Some(summary) = item.get("summary").and_then(Value::as_str) else {
                continue;
            };
            let updated = if kind == "command_output" {
                if let Some(pos) = summary.find("\n--- ") {
                    format!("{}; {tag}{}", &summary[..pos], &summary[pos..])
                } else {
                    format!("{summary}; {tag}")
                }
            } else {
                format!("{summary}; {tag}")
            };
            item["summary"] = json!(bounded(&updated, 4_096));
        }
    }
}

/// Obvious always-zero commands (`true`, `sh -c "exit 0"`, bare `echo ...`) are not
/// checks. Refusing them is not a claim that every other command is non-trivial: it only
/// stops a declared no-op from being dressed up as verification.
fn is_tautological_command(command: &[String]) -> bool {
    let stem = crate::verify::program_stem(&command[0]);
    if stem == "true" {
        return true;
    }
    if !matches!(
        stem.as_str(),
        "sh" | "bash" | "dash" | "ash" | "zsh" | "ksh" | "cmd" | "powershell" | "pwsh"
    ) {
        return false;
    }
    let script = command
        .iter()
        .enumerate()
        .skip(1)
        .find(|(index, arg)| {
            let lower = arg.to_ascii_lowercase();
            *index + 1 < command.len() && (lower == "-c" || lower == "/c" || lower == "-command")
        })
        .map(|(index, _)| command[index + 1].trim().trim_end_matches(';').trim());
    let Some(script) = script else {
        return false;
    };
    let lower = script.to_ascii_lowercase();
    if matches!(
        lower.as_str(),
        "true" | ":" | "exit 0" | "exit /b 0" | "exit(0)" | "$true"
    ) {
        return true;
    }
    (lower == "echo" || lower.starts_with("echo "))
        && !script.contains('|')
        && !script.contains(';')
        && !script.contains("&&")
}

/// Whether a completion is DeepSeek's tool-call markup leaked into plain `content`.
///
/// The endpoint parses `<｜｜DSML｜｜ calls>` into `tool_calls` only when the request
/// declares tools; a tools-withheld finalization therefore receives the markup as text.
/// It is a tool intent, never answer prose to recover or deliver.
/// One bounded sentence stating the shared pool facts behind a refusal: the explicit
/// request limit, parent/child spend, child reservations, wrap-up slot and pending state.
fn parent_pool_facts_summary(facts: &pet_kernel::ports::ParentBudgetFacts) -> String {
    let mut reserved_ids: Vec<&str> = facts
        .reserved_by_child
        .iter()
        .filter(|(_, held)| **held > 0)
        .map(|(task_id, _)| task_id.as_str())
        .collect();
    reserved_ids.sort_unstable();
    let reserved_note = if reserved_ids.is_empty() {
        String::new()
    } else {
        let shown: Vec<&str> = reserved_ids.iter().take(4).copied().collect();
        let more = reserved_ids.len().saturating_sub(shown.len());
        format!(
            " by {}{}",
            shown.join(", "),
            if more > 0 {
                format!(" (+{more} more)")
            } else {
                String::new()
            }
        )
    };
    format!(
        "{} of {} work request(s) committed (parent {}, children spent {}, children reserved \
         {}{}), wrap-up slot {}, pool limit {}, pending children {}, queued children {}",
        facts.work_used(),
        facts.work_request_limit.unwrap_or(0),
        facts.parent_spent,
        facts.child_spent,
        facts.child_reserved,
        reserved_note,
        if facts.parent_wrap_up {
            "used"
        } else {
            "unused"
        },
        facts.pool_request_limit.unwrap_or(0),
        facts.pending_children,
        facts.queued_children
    )
}

fn text_is_tool_call_markup(text: &str) -> bool {
    text.contains("｜｜DSML｜｜")
}

/// Whether a finalization reply carries deliverable answer prose. Shared by both
/// finalization entry points — the length recovery and the budget wrap-up — so neither
/// accepts empty text, a tool call, tool-call markup leaked into `content`, or a reply
/// whose finish reason is not a complete `Stop`.
fn recovered_answer_usable(outcome: &ProviderOutcome) -> bool {
    outcome_delivers_body(outcome)
        && outcome.tool_calls.is_empty()
        && !text_is_tool_call_markup(&outcome.text)
}

/// How a finalization attempt's **own** answer is classified by the contract: the
/// record describes the answer this attempt got, not the one that triggered it.
fn finalization_classification(outcome: Option<&ProviderOutcome>) -> &'static str {
    match outcome {
        None => "provider_error",
        Some(outcome) => match outcome.finish_reason {
            FinishReason::Length
                if outcome.text.trim().is_empty() && outcome.reasoning.trim().is_empty() =>
            {
                "provider_error"
            }
            FinishReason::Length if outcome.text.trim().is_empty() => "reasoning_only_length",
            FinishReason::Length => "length_with_text",
            FinishReason::Stop if !outcome.text.trim().is_empty() => "normal_completion",
            _ => "provider_error",
        },
    }
}

impl<'a> TurnSession<'a> {
    /// §16.3 T2: a parent about to deliver while its own child is still working waits for a
    /// **progress-reset** drain, so a result that lands can still be folded into **this**
    /// turn instead of arriving after a terminal that will not change.
    ///
    /// This is the **only** close-wait owner: the delivery path never opens a second window,
    /// so there is one idle budget, one wall clock and one cancel token for the whole close.
    ///
    /// The wait is bounded by idle time, not by a fixed total: only progress of **this turn's
    /// must-join children** (the running count and their own durable coordinates) resets the
    /// idle clock, which is `LoopConfig::child_close_idle_ms` (20 s by default). Detached
    /// children, another turn's children, and the session-wide coordinate block never reset
    /// it: they are not part of what this delivery waits for. An explicit turn wall clock is
    /// the hard ceiling. Ending the wait while children are still running reports them as
    /// `quiescence_pending` instead of pretending they stopped. Even at zero running, a result
    /// may have landed during the last request.
    ///
    /// Notifications cannot be lost between reading the snapshot and waiting: the wait future
    /// is created and polled (which arms its subscription) *before* the snapshot is re-read,
    /// and any change seen by that second read returns to this loop instead of sleeping on a
    /// notification that already fired.
    pub(super) async fn await_finished_children(&mut self) -> ChildCloseOutcome {
        let Some(source) = self.runner.children.clone() else {
            return ChildCloseOutcome::ChildrenClosed;
        };
        let scope = TurnRunner::child_scope(&self.identity);
        let idle = Duration::from_millis(self.runner.config.child_close_idle_ms);
        let hard_deadline = self
            .wall_clock_remaining()
            .map(|remaining| Instant::now() + remaining);
        // This turn's must-join set with its own coordinates. `still_running` is the count the
        // outcome reports; `pending_children` is the same set, named, for the idle signal and
        // the timeout note. Both exclude detached children by contract.
        let initial_running = source.still_running(&scope);
        let mut last_running = initial_running;
        let mut last_pending = source.pending_children(&scope);
        let initial_probe = if initial_running == 0 || initial_running == UNAVAILABLE_RUNNING {
            Some(self.probe_child_result(&source, &scope))
        } else {
            None
        };
        let initial_unconfirmed = initial_running == UNAVAILABLE_RUNNING
            || matches!(initial_probe, Some(ChildResultProbe::Unavailable))
            || (initial_running == 0 && !last_pending.is_empty());
        if initial_running == 0 && last_pending.is_empty() && !initial_unconfirmed {
            return match initial_probe {
                Some(probe) if probe.landed() => ChildCloseOutcome::ResultLanded,
                _ => ChildCloseOutcome::ChildrenClosed,
            };
        }
        let mut last_progress = Instant::now();
        loop {
            if self.cancelled() {
                return ChildCloseOutcome::ChildrenClosed;
            }
            let running_raw = source.still_running(&scope);
            let pending = source.pending_children(&scope);
            let running_unavailable = running_raw == UNAVAILABLE_RUNNING;
            let known_running = if running_unavailable { 0 } else { running_raw };
            // A zero count next to a non-empty named pending set is itself a failed read: the
            // pending set names must-join children, so the close cannot be "all closed".
            let effective_running =
                if !running_unavailable && known_running == 0 && !pending.is_empty() {
                    pending.len() as u64
                } else {
                    known_running
                };
            let mut probe = None;
            if effective_running == 0 || running_unavailable {
                let result = self.probe_child_result(&source, &scope);
                let result_unavailable = matches!(result, ChildResultProbe::Unavailable);
                if !running_unavailable && effective_running == 0 && !result_unavailable {
                    return if result.landed() {
                        ChildCloseOutcome::ResultLanded
                    } else {
                        ChildCloseOutcome::ChildrenClosed
                    };
                }
                probe = Some(result);
            }
            let result_unavailable = matches!(probe, Some(ChildResultProbe::Unavailable));
            let unconfirmed = running_unavailable || result_unavailable;
            let now = Instant::now();
            if !unconfirmed && (effective_running != last_running || pending != last_pending) {
                last_running = effective_running;
                last_pending = pending.clone();
                last_progress = now;
            }
            let idle_expired = now.duration_since(last_progress) >= idle;
            let deadline_expired = hard_deadline.is_some_and(|deadline| now >= deadline);
            if idle_expired || deadline_expired {
                let result = probe.unwrap_or_else(|| self.probe_child_result(&source, &scope));
                let result_unavailable = matches!(result, ChildResultProbe::Unavailable);
                let unshown = match &result {
                    ChildResultProbe::Landed { task_refs } => task_refs.clone(),
                    _ => Vec::new(),
                };
                let result_landed = matches!(result, ChildResultProbe::Landed { .. });
                let pending = ChildQuiescencePending {
                    running: if running_unavailable {
                        pending.len() as u64
                    } else {
                        effective_running
                    },
                    children: pending,
                    unconfirmed: unconfirmed || result_unavailable,
                    unshown,
                    unmerged: Vec::new(),
                    readiness: Vec::new(),
                    notes: Vec::new(),
                };
                return ChildCloseOutcome::TimedOut {
                    pending,
                    result_landed,
                };
            }
            let mut sleep_for = idle;
            if let Some(remaining) = idle.checked_sub(now.duration_since(last_progress)) {
                sleep_for = remaining.max(Duration::from_millis(1));
            }
            if let Some(deadline) = hard_deadline {
                if deadline > now {
                    sleep_for = sleep_for.min(deadline - now);
                }
            }
            let Some(inputs) = self.runner.async_inputs.as_ref() else {
                if self.sleep_or_cancel(sleep_for).await {
                    return ChildCloseOutcome::ChildrenClosed;
                }
                continue;
            };
            let mut wait = inputs.wait(
                &self.identity,
                pet_kernel::ports::AsyncWaitSelector::Progress,
                sleep_for,
                self.control.cancel.clone(),
            );
            // Arm the subscription before the second read. A single poll registers the waiter
            // and stops at its first suspension point; a wait that completes here needs no
            // further reading.
            let first = std::future::poll_fn(|cx| {
                std::task::Poll::Ready(std::future::Future::poll(wait.as_mut(), cx))
            })
            .await;
            match first {
                std::task::Poll::Ready(
                    pet_kernel::ports::AsyncWaitReadiness::UserSteer
                    | pet_kernel::ports::AsyncWaitReadiness::Interrupted,
                ) => return ChildCloseOutcome::ChildrenClosed,
                // A model wait already owns the slot; the close observation does not compete
                // with it and falls back to the same cancel-aware sleep the no-source path
                // uses.
                std::task::Poll::Ready(pet_kernel::ports::AsyncWaitReadiness::AlreadyWaiting) => {
                    if self.sleep_or_cancel(sleep_for).await {
                        return ChildCloseOutcome::ChildrenClosed;
                    }
                    continue;
                }
                // Any other readiness means the state is worth reading again; the loop top
                // does exactly that.
                std::task::Poll::Ready(_) => continue,
                std::task::Poll::Pending => {}
            }
            // The subscription is armed, so any change from here on wakes the wait. What the
            // subscription cannot see is a change that happened **before** it was armed; the
            // second read is what closes that window.
            if source.still_running(&scope) != running_raw
                || source.pending_children(&scope) != pending
            {
                continue;
            }
            match wait.await {
                pet_kernel::ports::AsyncWaitReadiness::Progress
                | pet_kernel::ports::AsyncWaitReadiness::Timeout => {}
                pet_kernel::ports::AsyncWaitReadiness::UserSteer
                | pet_kernel::ports::AsyncWaitReadiness::Interrupted => {
                    return ChildCloseOutcome::ChildrenClosed;
                }
                pet_kernel::ports::AsyncWaitReadiness::AlreadyWaiting => {
                    if self.sleep_or_cancel(sleep_for).await {
                        return ChildCloseOutcome::ChildrenClosed;
                    }
                }
                pet_kernel::ports::AsyncWaitReadiness::Item(_)
                | pet_kernel::ports::AsyncWaitReadiness::Idle
                | pet_kernel::ports::AsyncWaitReadiness::Unknown => {}
            }
        }
    }

    /// Reads the next-result block and separates "nothing landed" from "the result read
    /// failed". An unavailable block carries no refs because nothing was read; treating that as
    /// "nothing to wait for" would close the turn as if its children were confirmed done.
    fn probe_child_result(
        &self,
        source: &Arc<dyn pet_kernel::ports::ChildResultSource>,
        scope: &pet_kernel::ports::ChildTurnScope,
    ) -> ChildResultProbe {
        let Some(adoption) = source.adopted_for_turn(scope) else {
            return ChildResultProbe::None;
        };
        let text = adoption.text.trim();
        if !text.is_empty() && adoption.refs.is_empty() {
            return ChildResultProbe::Unavailable;
        }
        let unaccepted: Vec<String> = adoption
            .refs
            .iter()
            .filter(|reference| !self.accepted_child_refs.contains(*reference))
            .cloned()
            .collect();
        if !text.is_empty() && !unaccepted.is_empty() {
            ChildResultProbe::Landed {
                task_refs: unaccepted
                    .into_iter()
                    .filter(|reference| is_task_result_receipt(reference))
                    .collect(),
            }
        } else {
            ChildResultProbe::None
        }
    }

    /// Sleeps for the remaining close budget unless the turn is cancelled first.
    ///
    /// Returns `true` when cancellation ended the sleep. This is the fallback used when no
    /// async source can take the wait slot; it is still bounded by the one close budget and
    /// still wakes on the turn's own cancel token.
    async fn sleep_or_cancel(&self, duration: Duration) -> bool {
        tokio::select! {
            biased;
            _ = self.control.cancel.cancelled() => true,
            _ = tokio::time::sleep(duration) => false,
        }
    }

    /// The pending item that names children still running when the closing wait ended.
    ///
    /// The contract's `pendingItems` entries are capped at 512 characters, so the note is
    /// bounded here rather than relying on every writer to remember the limit.
    fn child_quiescence_pending_note(&self) -> Option<String> {
        let pending = self.children_pending.as_ref()?;
        let named: Vec<String> = pending
            .children
            .iter()
            .map(|child| {
                format!(
                    "{} ({}, lastEventSeq {}, resultRevision {})",
                    child.task_id, child.phase, child.last_event_seq, child.result_revision
                )
            })
            .collect();
        let mut parts = Vec::new();
        if pending.running > 0 || !named.is_empty() || pending.unconfirmed {
            let detail = if named.is_empty() {
                if pending.unconfirmed {
                    "the closing wait could not confirm whether subtasks of this turn are still \
                     running: their state could not be read and the close outcome is unconfirmed"
                        .to_string()
                } else {
                    format!(
                        "{} subtask(s) of this turn were still running when it closed; their coordinates could not be read",
                        pending.running
                    )
                }
            } else if pending.unconfirmed {
                format!(
                    "{} subtask(s) of this turn were still running when it closed, but a read failed \
                     and this list is unconfirmed: {}",
                    pending.running.max(named.len() as u64),
                    named.join("; ")
                )
            } else {
                format!(
                    "{} subtask(s) of this turn were still running when it closed: {}",
                    pending.running.max(named.len() as u64),
                    named.join("; ")
                )
            };
            parts.push(detail);
        }
        if !pending.unshown.is_empty() {
            parts.push(format!(
                "a finished subtask result was not shown to the model or merged before the turn \
                 closed and stays pending for the next turn: {}",
                pending.unshown.join("; ")
            ));
        }
        if !pending.unmerged.is_empty() {
            parts.push(format!(
                "a finished subtask result was shown to the model but has not been merged into \
                 the workspace: {}",
                pending.unmerged.join("; ")
            ));
        }
        for readiness in &pending.readiness {
            parts.push(readiness.clone());
        }
        for note in &pending.notes {
            parts.push(note.clone());
        }
        if parts.is_empty() {
            return None;
        }
        Some(bounded(
            &format!("quiescence_pending: {}", parts.join("; ")),
            512,
        ))
    }

    fn prune_children_pending(&mut self) {
        if self
            .children_pending
            .as_ref()
            .is_some_and(ChildQuiescencePending::is_empty)
        {
            self.children_pending = None;
        }
    }

    /// Task result receipts that have not been shown to the model yet: the source's offered
    /// unaccepted refs plus this turn's durable unaccepted result rows, filtered to real task
    /// results (never `exec:` / `guidance:` / `reply:` async lanes).
    fn unshown_task_refs(&self, probe_refs: Vec<String>) -> Result<Vec<String>, String> {
        let mut refs: Vec<String> = probe_refs;
        if !self.turn_id.trim().is_empty() {
            let rows = self
                .store()
                .task_results_unaccepted(&self.turn_id)
                .map_err(|error| {
                    format!("the unaccepted task results could not be read: {error}")
                })?;
            for row in rows {
                let receipt = format!("{}@{}", row.task_id, row.result_revision);
                if !self.accepted_child_refs.contains(&receipt) {
                    refs.push(receipt);
                }
            }
        }
        refs.retain(|receipt| is_task_result_receipt(receipt));
        refs.sort();
        refs.dedup();
        Ok(refs)
    }

    /// The merge candidates that are still owed for this turn's **current** generation, and
    /// older result revisions that a resume has already superseded.
    ///
    /// The candidate rule is the same one `TaskService::durable_merge_inputs` uses for the
    /// real merge: only the child's current run generation can be merged. An older revision
    /// is history even when a served request once showed it, so it must never stay listed as
    /// an obligation that no merge entry could clear.
    fn unmerged_task_facts(&self) -> Result<MergeCandidateFacts, String> {
        if self.turn_id.trim().is_empty() {
            return Ok(MergeCandidateFacts::default());
        }
        let children = self
            .store()
            .task_children(&self.turn_id)
            .map_err(|error| format!("the task children could not be read: {error}"))?;
        let results = self
            .store()
            .task_results(&self.turn_id)
            .map_err(|error| format!("the task results could not be read: {error}"))?;
        let unaccepted = self
            .store()
            .task_results_unaccepted(&self.turn_id)
            .map_err(|error| format!("the unaccepted task results could not be read: {error}"))?;
        let unaccepted_receipts: std::collections::HashSet<String> = unaccepted
            .iter()
            .map(|row| format!("{}@{}", row.task_id, row.result_revision))
            .collect();
        let mut facts = MergeCandidateFacts::default();
        for result in &results {
            if !matches!(result.kind.as_str(), "committed" | "conflict") {
                continue;
            }
            if result.merge_committed_at.is_some() {
                continue;
            }
            // A legacy consumption claim with no merge-claim generation cannot be re-merged
            // or distinguished from a committed merge; only this build's claims stay owed.
            if result.consumed_at.is_some() && result.merge_claim_at.is_none() {
                continue;
            }
            let write_capable = children.iter().any(|child| {
                child.task_id == result.task_id && child.workspace_mode == "isolated_write"
            });
            if !write_capable {
                continue;
            }
            let Some(generation) = self
                .store()
                .task_generation(&result.task_id)
                .map_err(|error| format!("the child generation could not be read: {error}"))?
                .filter(|generation| *generation > 0)
            else {
                continue;
            };
            let receipt = format!("{}@{}", result.task_id, result.result_revision);
            let shown = self.accepted_child_refs.contains(&receipt)
                || !unaccepted_receipts.contains(&receipt);
            if result.result_revision != generation {
                if shown {
                    facts.superseded.push(receipt);
                }
                continue;
            }
            if shown {
                facts.owed.push(receipt);
            }
        }
        facts.owed.sort();
        facts.owed.dedup();
        facts.superseded.sort();
        facts.superseded.dedup();
        Ok(facts)
    }

    /// Records superseded historical revisions separately from merge obligations. They are
    /// not pending items: no merge will ever select them, so listing them would keep a turn
    /// partial forever.
    fn report_superseded_results(&self, superseded: &[String]) {
        if superseded.is_empty() {
            return;
        }
        self.control.display.diagnostic(
            &self.identity,
            "progress",
            &format!(
                "superseded task result(s) from an earlier run generation are history and are \
                 not awaiting merge: {}",
                superseded.join("; ")
            ),
        );
    }

    /// Reads this turn's fresh join facts from the child source: running count, named
    /// children, result-read failures and the receipts no served request has shown yet.
    fn current_join_state(
        &self,
        source: &Arc<dyn pet_kernel::ports::ChildResultSource>,
        scope: &pet_kernel::ports::ChildTurnScope,
    ) -> JoinState {
        let running_raw = source.still_running(scope);
        let children = source.pending_children(scope);
        let running_unavailable = running_raw == UNAVAILABLE_RUNNING;
        let known_running = if running_unavailable { 0 } else { running_raw };
        let effective_running =
            if !running_unavailable && known_running == 0 && !children.is_empty() {
                children.len() as u64
            } else {
                known_running
            };
        let probe = self.probe_child_result(source, scope);
        let probe_unavailable = matches!(probe, ChildResultProbe::Unavailable);
        let probe_task_refs = match probe {
            ChildResultProbe::Landed { task_refs } => task_refs,
            _ => Vec::new(),
        };
        let mut unconfirmed = running_unavailable || probe_unavailable;
        let mut readiness = Vec::new();
        let unshown = match self.unshown_task_refs(probe_task_refs) {
            Ok(refs) => refs,
            Err(error) => {
                unconfirmed = true;
                readiness.push(bounded(&error, 160));
                Vec::new()
            }
        };
        JoinState {
            running: if running_unavailable {
                children.len() as u64
            } else {
                effective_running
            },
            children,
            unconfirmed,
            unshown,
            readiness,
        }
    }

    /// The delivery's whole child ledger for one moment: the join, the receipts still unshown
    /// and the merge obligations, read from the durable rows.
    ///
    /// A read that fails is a pending fact, not a clean bill: "the rows could not be read" is
    /// the opposite of "nothing is owed", and the delivery says the first one.
    fn delivery_facts(
        &self,
        source: &Arc<dyn pet_kernel::ports::ChildResultSource>,
        scope: &pet_kernel::ports::ChildTurnScope,
    ) -> DeliveryFacts {
        let state = self.current_join_state(source, scope);
        let JoinState {
            running,
            children,
            unconfirmed,
            unshown,
            readiness,
        } = state;
        let mut facts = DeliveryFacts {
            running,
            children,
            unconfirmed,
            unshown,
            owed: Vec::new(),
            superseded: Vec::new(),
            readiness,
        };
        match self.unmerged_task_facts() {
            Ok(merge) => {
                facts.owed = merge.owed;
                facts.superseded = merge.superseded;
            }
            Err(error) => {
                facts.unconfirmed = true;
                facts.readiness.push(bounded(&error, 160));
            }
        }
        facts.readiness.sort();
        facts.readiness.dedup();
        facts
    }

    /// Records settled results this turn's delivery still owes, so the delivery cannot read as
    /// complete without them.
    ///
    /// Used when the budget cannot buy the round that would adopt them: the result is real, the
    /// answer never saw it, and "pending" is the honest word for the difference.
    pub(super) fn note_unshown_results(&mut self, receipts: &[String]) {
        if receipts.is_empty() {
            return;
        }
        let pending = self.children_pending.get_or_insert_with(|| {
            ChildQuiescencePending::from_facts(DeliveryFacts::default_pass(), Vec::new())
        });
        for receipt in receipts {
            if !pending.unshown.contains(receipt) {
                pending.unshown.push(receipt.clone());
            }
        }
        pending.unshown.sort();
        pending.unshown.dedup();
    }

    /// The settled, must-join results no answered request has shown yet.
    ///
    /// Read from the store, not from the child source: the source folds a page of results into
    /// one request, and this is the fact behind it. A source cannot see a result that became
    /// visible to the store after its own last read; the durable rows can.
    pub(super) fn unshown_settled_results(&self) -> Result<Vec<String>, String> {
        self.unshown_task_refs(Vec::new())
    }

    /// Records that a delivery-time child merge did not commit: keeps the merge-pending note
    /// and the current unmerged child result receipts on the pending facts, so any terminal
    /// that closes without that merge marks the delivery partial and names what it owes.
    pub(super) fn note_delivery_merge_not_committed(&mut self, tool_name: &str) {
        let mut pending = self.children_pending.take().unwrap_or_else(|| {
            ChildQuiescencePending::from_facts(DeliveryFacts::default_pass(), Vec::new())
        });
        let note = format!("delivery-time child merge ({tool_name}) did not commit");
        if !pending.notes.iter().any(|known| known == &note) {
            pending.notes.push(note);
        }
        match self.unmerged_task_facts() {
            Ok(merge) => pending.unmerged = merge.owed,
            Err(error) => {
                let detail = bounded(&error, 160);
                if !pending.readiness.iter().any(|known| known == &detail) {
                    pending.readiness.push(detail);
                }
            }
        }
        self.children_pending = Some(pending);
        self.prune_children_pending();
    }

    /// Records a delivery-time readiness fact that carries no receipt of its own, such as a
    /// result read that failed.
    pub(super) fn note_delivery_readiness(&mut self, note: String) {
        let pending = self.children_pending.get_or_insert_with(|| {
            ChildQuiescencePending::from_facts(DeliveryFacts::default_pass(), Vec::new())
        });
        if !pending.readiness.contains(&note) {
            pending.readiness.push(note);
        }
    }

    /// Whether a must-join child is pending right now. Used to tell a transient merge
    /// readiness refusal ("children have not settled yet") apart from a permanent failure
    /// of the delivery-time merge proposal.
    fn children_join_pending(&self) -> bool {
        let Some(source) = self.runner.children.as_ref() else {
            return false;
        };
        let scope = TurnRunner::child_scope(&self.identity);
        let running = source.still_running(&scope);
        running == UNAVAILABLE_RUNNING || running > 0 || !source.pending_children(&scope).is_empty()
    }

    /// Runs each tool's delivery-time proposal once. A proposal digest already attempted by
    /// this turn's budget close is skipped, so the post-wrap-up final check can pick up a
    /// newly ready merge without executing the same merge twice.
    async fn run_delivery_merge_proposals(
        &mut self,
        attempted: &mut std::collections::HashSet<String>,
        notes: &mut Vec<String>,
        readiness: &mut Vec<String>,
    ) -> Result<(), LoopError> {
        if self.cancelled() {
            return Ok(());
        }
        for name in self.runner.tools.names() {
            let Some(tool) = self.runner.tools.get(&name) else {
                continue;
            };
            let proposal = match tool.before_delivery(&self.identity).await {
                Ok(proposal) => proposal,
                Err(error) => {
                    // A settled result no answered request has seen is refused instead of
                    // merged. At a budget stop no round can adopt it, and the durable
                    // unshown list the caller already read names it: a second note here
                    // would report one fact twice.
                    if pet_tools::tasks::adoption_refusal_receipt(&error).is_some() {
                        continue;
                    }
                    let note = bounded(&error, 160);
                    if self.children_join_pending() {
                        if !readiness.iter().any(|known| known == &note) {
                            readiness.push(note);
                        }
                    } else if !notes.iter().any(|known| known == &note) {
                        notes.push(note);
                    }
                    continue;
                }
            };
            let Some(draft) = proposal else {
                continue;
            };
            let key = draft
                .arguments
                .get("planDigest")
                .and_then(Value::as_str)
                .map(str::to_string)
                .unwrap_or_else(|| draft.tool_name.clone());
            if !attempted.insert(key) {
                continue;
            }
            let (_stop, committed) = self.run_delivery_draft(&draft).await?;
            self.report_running_budget();
            if self.cancelled() {
                return Ok(());
            }
            if !committed {
                let note = format!(
                    "delivery-time child merge ({}) did not commit",
                    draft.tool_name
                );
                if !notes.iter().any(|known| known == &note) {
                    notes.push(note);
                }
            }
        }
        Ok(())
    }

    /// One non-blocking child/merge closure for a budget stop.
    ///
    /// A budget stop can arrive inside a model round before the ordinary closing wait and
    /// delivery-time merge, and it may not spend another model request. This reads the
    /// must-join children once, separates results not yet shown from results shown but not
    /// merged and from running/unconfirmed children, and lets a delivery-time merge proposal
    /// that is already ready run once. Pending, changed, or failed results are left as
    /// explicit pending/partial facts instead of letting the old answer read as a complete
    /// delivery. Returns the merge proposal digests attempted, so the post-wrap-up check
    /// does not execute the same merge again.
    async fn budget_child_close(&mut self) -> Result<std::collections::HashSet<String>, LoopError> {
        let mut attempted = std::collections::HashSet::new();
        if self.cancelled() {
            return Ok(attempted);
        }
        let Some(source) = self.runner.children.clone() else {
            return Ok(attempted);
        };
        let scope = TurnRunner::child_scope(&self.identity);
        let mut facts = self.delivery_facts(&source, &scope);
        let mut notes = Vec::new();
        if facts.join_closed() && !self.cancelled() {
            let mut pass_readiness = Vec::new();
            self.run_delivery_merge_proposals(&mut attempted, &mut notes, &mut pass_readiness)
                .await?;
            if self.cancelled() {
                return Ok(attempted);
            }
            // The merge this pass committed changes both the obligations and the unshown set,
            // so the pending facts are read again instead of describing what the pass ran
            // against.
            facts = self.delivery_facts(&source, &scope);
            facts.readiness.extend(pass_readiness);
            facts.readiness.sort();
            facts.readiness.dedup();
        }
        let needed = facts.has_pending() || !notes.is_empty();
        self.report_superseded_results(&facts.superseded);
        self.children_pending = needed.then(|| ChildQuiescencePending::from_facts(facts, notes));
        self.prune_children_pending();
        Ok(attempted)
    }

    /// Reconciles the budget close's pending facts with what the wrap-up request actually
    /// served and committed.
    ///
    /// The join, consumption facts and merge result are read again: a transient readiness or
    /// running fact that has resolved is dropped, while a permanent failure is kept. Both
    /// questions below are asked of the durable rows rather than of what this wrap-up
    /// happened to adopt:
    ///
    /// * **every** current-generation result the workspace still owes a merge is merged. With
    ///   two children the older one may have been adopted long before the wrap-up, and a pass
    ///   that only ran for the receipts this request adopted left that obligation behind;
    /// * a read-only result leaves nothing to merge, so no pass would run for it at all — and
    ///   the service only forms the delivery snapshot when it is asked. Once nothing is
    ///   pending, that one readiness call is what closes resume entry behind the delivery
    ///   before the independent verification judges the tree.
    ///
    /// `attempted_merges` dedups by proposal digest, so neither call executes a merge the other
    /// already ran.
    async fn reconcile_after_wrap_up(
        &mut self,
        attempted_merges: &mut std::collections::HashSet<String>,
    ) -> Result<(), LoopError> {
        let Some(source) = self.runner.children.clone() else {
            self.prune_children_pending();
            return Ok(());
        };
        let scope = TurnRunner::child_scope(&self.identity);
        let mut notes = self
            .children_pending
            .as_ref()
            .map(|pending| pending.notes.clone())
            .unwrap_or_default();
        let mut facts = self.delivery_facts(&source, &scope);
        let mut asked = false;
        if !self.cancelled() && facts.join_closed() && !facts.owed.is_empty() {
            asked = true;
            let mut pass_readiness = Vec::new();
            self.run_delivery_merge_proposals(attempted_merges, &mut notes, &mut pass_readiness)
                .await?;
            if self.cancelled() {
                return Ok(());
            }
            facts = self.delivery_facts(&source, &scope);
            facts.readiness.extend(pass_readiness);
        }
        // A read-only settlement consumes its receipt and owes no merge, so the pass above
        // never runs for it. Nothing else is pending, and the delivery still owes its seal:
        // one readiness call here is what stops a new child run from being admitted behind
        // the snapshot the verification is about to judge.
        if !asked
            && !self.cancelled()
            && facts.join_closed()
            && !facts.has_pending()
            && !self.accepted_child_refs.is_empty()
        {
            let mut pass_readiness = Vec::new();
            self.run_delivery_merge_proposals(attempted_merges, &mut notes, &mut pass_readiness)
                .await?;
            if self.cancelled() {
                return Ok(());
            }
            facts = self.delivery_facts(&source, &scope);
            facts.readiness.extend(pass_readiness);
        }
        facts.readiness.sort();
        facts.readiness.dedup();
        let needed = facts.has_pending() || !notes.is_empty();
        self.report_superseded_results(&facts.superseded);
        self.children_pending = needed.then(|| ChildQuiescencePending::from_facts(facts, notes));
        self.prune_children_pending();
        Ok(())
    }

    pub(super) async fn finalize_length(
        &mut self,
        outcome: &ProviderOutcome,
    ) -> Result<FinalizationResult, LoopError> {
        let has_text = !outcome.text.trim().is_empty();
        let has_reasoning = !outcome.reasoning.trim().is_empty();
        let classification = if !has_text && has_reasoning {
            "reasoning_only_length"
        } else if has_text {
            "length_with_text"
        } else {
            "provider_error"
        };
        if classification == "provider_error" {
            return Ok(FinalizationResult::Failed {
                codes: vec![ReasonCode::new(
                    "length_limit_exhausted",
                    Some("the provider returned length without text or reasoning"),
                )],
                // Neither a body nor thinking came back: there is nothing to hand over.
                partial: None,
            });
        }
        // The text produced so far. A length_with_text cut already has a body; a
        // reasoning-only cut starts empty and asks for text without new thinking.
        let mut accumulated = if classification == "reasoning_only_length" {
            String::new()
        } else {
            outcome.text.clone()
        };
        let mut last_failure: Option<Vec<ReasonCode>> = None;
        let reasoning_disabled = classification == "reasoning_only_length";
        if reasoning_disabled && !self.reasoning_downgrade_expressible() {
            // The record must not imply a downgrade this dialect cannot spell (H0-A13):
            // the continuations below still ask for the answer, but cannot ask the endpoint
            // to stop thinking, and saying so is the only honest option.
            self.control.display.diagnostic(
                &self.identity,
                "warning",
                "the length recovery asked for an answer without new reasoning, but this endpoint's dialect has no field that means \"do not think\" (no source declared one), so the request carried no reasoning control at all and the endpoint may keep thinking",
            );
        }
        while self.finalization_attempts < u64::from(MAX_LENGTH_CONTINUATIONS) {
            if self.cancelled() {
                // A cancelled turn does not enter finalization at all (F8).
                return Ok(FinalizationResult::Cancelled);
            }
            self.finalization_attempts += 1;
            let attempt_index = self.finalization_attempts;
            // The same request/idle/wall policy a round runs under: no hidden 15 s cap.
            let deadline = self.request_deadline();
            let attempt_started = Instant::now();
            let limits = self.model_limits()?;
            let context = self.build_context(limits, false).await?;
            // A finalization request asks for words, not for more work, and it must not resend
            // image payloads (they were already in the turn's own round requests). The
            // placeholder still rides it: a model told "answer now" without being told the image
            // never arrived would answer as if it had seen the picture.
            let (mut messages, request_extra_tokens) = self.request_messages(&context, false);
            let mut prompt_tokens = context
                .estimated_tokens
                .saturating_add(request_extra_tokens);
            // The nudge is a message this request sends, so it is charged as one: its text **and** its
            // envelope, by the same estimator. Charging the text alone left the request four tokens
            // larger than the number the answer ceiling was decided on.
            let nudge = if accumulated.trim().is_empty() {
                "Do not think further. Produce the answer text now, briefly."
            } else {
                "Continue the answer exactly where it stopped. Do not call tools."
            };
            let nudge = ChatMessage::new(Role::System, nudge);
            prompt_tokens += pet_context::message_tokens(std::slice::from_ref(&nudge));
            messages.push(nudge);
            let call = self
                .model_call(
                    &context,
                    messages,
                    prompt_tokens,
                    false,
                    deadline,
                    RequestIntent::Finalization,
                    // Words, not more work: the nudge above says "Do not call tools", so the tool
                    // declarations are **not** attached. This used to pass the model's tool-calling
                    // capability here, so a model that *could* call tools got a finalization with the
                    // whole table on the wire while the same request told it not to call any — and the
                    // usage row stated `toolSchemaBasis: attached` for a table that had no business
                    // being there (AUTO-MODEL Task D, real-binary regression). The wrap-up below
                    // already states what a finalization is: `false`.
                    false,
                )
                .await?;
            let elapsed_ms = attempt_started.elapsed().as_millis() as u64;
            let deadline_ms = deadline
                .map(|duration| duration.as_millis() as u64)
                .unwrap_or(0);
            match call {
                ModelCall::Cancelled => return Ok(FinalizationResult::Cancelled),
                ModelCall::TimedOut => {
                    self.record_finalization(
                        FinalizationFacts {
                            trigger: "length",
                            attempt_index,
                            classification: "provider_error",
                            outcome: "bounded_timeout",
                            reasoning_disabled,
                        },
                        None,
                        deadline_ms,
                        elapsed_ms,
                        Usage::missing(USAGE_MISSING_PROVIDER_DID_NOT_REPORT),
                        &context,
                    )?;
                    return Ok(FinalizationResult::Failed {
                        codes: vec![
                            ReasonCode::new(
                                "finalization_timeout",
                                Some("the bounded continuation ran past its deadline"),
                            ),
                            ReasonCode::new("length_limit_exhausted", Some("output was truncated")),
                        ],
                        // The continuation timed out, but the body produced so far is
                        // still what the model wrote.
                        partial: non_empty_text(accumulated),
                    });
                }
                // A finalization that died of silence is filed like any other failed
                // finalization attempt: the classification vocabulary is the contract's
                // (`provider_error` covers every non-length problem, F4), and the error
                // message carries the idle fact in prose.
                ModelCall::Failed(error) | ModelCall::IdleTimeout(error, _) => {
                    self.record_finalization(
                        FinalizationFacts {
                            trigger: "length",
                            attempt_index,
                            classification: "provider_error",
                            outcome: "failed_other",
                            reasoning_disabled,
                        },
                        None,
                        deadline_ms,
                        elapsed_ms,
                        // What this attempt cost is what its own failure says (H0-A20): the
                        // usage it had already observed, or an absence its stage may claim.
                        error.usage_for_ledger(),
                        &context,
                    )?;
                    return Ok(FinalizationResult::Failed {
                        codes: vec![request_failure_reason(&error)],
                        // The attempt failed, not the answer produced so far.
                        partial: non_empty_text(accumulated),
                    });
                }
                ModelCall::Answered(recovered) => {
                    let served = outcome_served(&recovered);
                    let previous = accumulated.clone();
                    if served {
                        accumulated.push_str(&recovered.text);
                    }
                    let still_length = recovered.finish_reason == FinishReason::Length;
                    let markup_only = !recovered.tool_calls.is_empty()
                        || text_is_tool_call_markup(&recovered.text)
                        || text_is_tool_call_markup(&accumulated);
                    let usable = recovered_answer_usable(&recovered) && !markup_only;
                    if served {
                        self.record_served_reply(&recovered).await?;
                    }
                    self.record_finalization(
                        FinalizationFacts {
                            trigger: "length",
                            attempt_index,
                            classification: finalization_classification(Some(&recovered)),
                            outcome: if still_length {
                                "still_length"
                            } else if usable {
                                "recovered_text"
                            } else {
                                "failed_other"
                            },
                            reasoning_disabled,
                        },
                        Some(&recovered),
                        deadline_ms,
                        elapsed_ms,
                        recovered.usage.clone(),
                        &context,
                    )?;
                    if still_length {
                        last_failure = Some(vec![ReasonCode::new(
                            "length_limit_exhausted",
                            Some("the bounded continuation also hit the output limit"),
                        )]);
                        continue;
                    }
                    if markup_only {
                        return Ok(FinalizationResult::Failed {
                            codes: vec![ReasonCode::new(
                                "length_limit_exhausted",
                                Some(
                                    "the continuation returned tool-call markup instead of \
                                     answer text; tools were withheld, so nothing was executed",
                                ),
                            )],
                            // Only the text before the rejected reply is a draft; nothing
                            // from the markup or an incomplete call is delivered.
                            partial: non_empty_text(previous),
                        });
                    }
                    if !usable {
                        return Ok(FinalizationResult::Failed {
                            codes: vec![ReasonCode::new(
                                "length_limit_exhausted",
                                Some("the continuation did not stop with usable new text"),
                            )],
                            partial: non_empty_text(previous),
                        });
                    }
                    return Ok(FinalizationResult::Recovered(accumulated));
                }
            }
        }
        let mut codes = last_failure.unwrap_or_else(|| {
            vec![ReasonCode::new(
                "length_limit_exhausted",
                Some("the output limit was reached again after the bounded continuations"),
            )]
        });
        if codes.len() == 1
            && classification == "reasoning_only_length"
            && accumulated.trim().is_empty()
        {
            codes.push(ReasonCode::new(
                "reasoning_only_no_text",
                Some("still no answer text after disabling reasoning"),
            ));
        }
        Ok(FinalizationResult::Failed {
            codes,
            partial: non_empty_text(accumulated),
        })
    }

    /// The bounded finalization attempt, as the turn-lifecycle contract records it.
    ///
    /// `observed`, `classification` and `outcome` describe **this attempt's own
    /// answer**, which is what the contract's fixtures do too; `trigger` says why
    /// finalization started. Every field states something the turn knows, and the
    /// metering block is the one that used to lie: `usageRecorded` was a constant `true`
    /// written over `Usage::default()`, so an attempt that received no usage object
    /// claimed a measured zero — and `cachedInputTokens: 0` claimed a cache nobody saw.
    fn record_finalization(
        &mut self,
        facts: FinalizationFacts<'_>,
        attempt: Option<&ProviderOutcome>,
        deadline_ms: u64,
        elapsed_ms: u64,
        usage: Usage,
        context: &pet_context::ContextState,
    ) -> Result<(), LoopError> {
        // The request this attempt actually issued. `last_request_max_tokens` was set by
        // it, and a downgrade never changes the ceiling, so the observed ceiling and the
        // attempt's ceiling are the same number by construction.
        let request_id = self
            .last_request_id
            .clone()
            .unwrap_or_else(|| format!("request:{}-{}", self.turn_suffix, self.model_calls));
        let observed = match attempt {
            Some(outcome) => json!({
                "finishReason": finish_reason_name(outcome.finish_reason),
                "textBlocks": u64::from(!outcome.text.is_empty()),
                "reasoningBlocks": u64::from(!outcome.reasoning.is_empty()),
                "outputTokens": outcome.usage.output_tokens,
                "maxOutputTokens": self.last_request_max_tokens,
            }),
            None => json!({
                // No answer arrived at all: nothing was observed, and the record says
                // that instead of borrowing the triggering answer's facts.
                "finishReason": "error",
                "textBlocks": 0,
                "reasoningBlocks": 0,
                "outputTokens": 0,
                "maxOutputTokens": self.last_request_max_tokens,
            }),
        };
        let record = json!({
            "recordKind": "finalization_attempt",
            "schemaVersion": "g1-turn-lifecycle-v1",
            "recordId": format!(
                "finalization:{}-{}",
                self.turn_suffix, self.finalization_attempts
            ),
            "turnId": self.turn_id,
            "identity": serde_json::to_value(self.identity.clone().with_request(&request_id))
                .unwrap_or(Value::Null),
            "recordedAt": now_rfc3339_millis(),
            "finalization": {
                "turnId": self.turn_id,
                "attemptIndex": facts.attempt_index,
                "trigger": facts.trigger,
                "observed": observed,
                "classification": facts.classification,
                "request": {
                    "requestId": request_id,
                    "reasoningEnabled": false,
                    "maxOutputTokens": self.last_request_max_tokens,
                    "contextRevision": context.revision,
                    "cacheEpoch": context.cache_epoch,
                },
                "downgrade": {
                    // `disable_reasoning` is a claim about the wire: it says the request
                    // asked the endpoint not to think *and* the adapter could say so in
                    // the dialect's own field. A dialect with no such field is recorded as
                    // a continuation — the answer was asked for again, and the thinking
                    // was never turned off (H0-A13).
                    "applied": facts.attempt_index > 0,
                    "kind": if facts.attempt_index == 0 {
                        "none"
                    } else if facts.reasoning_disabled && self.reasoning_downgrade_expressible()
                    {
                        "disable_reasoning"
                    } else {
                        "continuation"
                    },
                    "maxTokensUnchanged": true,
                    "replayedSteering": false,
                    "replayedToolCalls": false,
                    "performedWrites": false,
                },
                "effects": {"toolCallsStarted": 0, "writes": 0, "steeringReplays": 0},
                "outcome": facts.outcome,
                "bounded": {"deadlineMs": deadline_ms, "elapsedMs": elapsed_ms},
                "metering": {
                    "inputTokens": usage.input_tokens,
                    "outputTokens": usage.output_tokens,
                    // Null, not 0: this build only knows the cached part when the
                    // provider reported it, and an unobserved cache is not an empty one.
                    "cachedInputTokens": usage.cached_input_tokens,
                    "reasoningTokens": usage.reasoning_tokens,
                    "costMicroUsd": Value::Null,
                    "usageRecorded": usage.is_measured(),
                    "usageSource": usage::usage_source_name(usage.source),
                    "missing": usage.missing.as_ref().map(|missing| json!({
                        "reason": missing.reason,
                    })),
                },
            },
        });
        let bytes = serde_json::to_vec_pretty(&record).expect("record serializes");
        // A plain write, deliberately: no event names this digest — the record reaches its
        // reader as a `BlobRef` on the returned report (`finalizationRecords`) — so there is no
        // owner to adopt and no durable reference the collection check could ever see. Adding a
        // claim here would only pretend to protect bytes until the session ends, which is the
        // same instant the report leaves this process.
        let reference = self.store().put_blob(&bytes)?;
        self.finalization_refs.push(reference);
        Ok(())
    }

    /// The instruction the harness gives the model when it has to ask for the answer.
    ///
    /// Written as a durable `user_intent` with `intentKind: "steering"` — the stream
    /// the protocol already has for an instruction the *harness* injected rather than
    /// the human — so a rebuild of this request reads the same prompt this turn sent.
    /// Its persisted source is the machine origin (`sourceKind: "integration"` and the
    /// `applicationSource.machine` subtype), never the submitting user's source.
    async fn write_prompt_intent(&mut self, kind: &str, text: &str) -> Result<(), LoopError> {
        let submission_id = format!("submission:{}-{kind}", self.turn_suffix);
        let receipt_id = format!("receipt:{}-{kind}", self.turn_suffix);
        // Owned until `emit_intent` below commits the record that names it.
        let content_put = self.store().put_blob_owned(text.as_bytes())?;
        let content_ref = content_put.reference().clone();
        let payload = json!({"text": text});
        let dedup = DedupKey::from_identity(&self.identity, &submission_id);
        let receipt = match self
            .store()
            .accept_submission(&dedup, &payload, &receipt_id, None)?
        {
            AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
            AcceptOutcome::Conflict { .. } => {
                return Err(LoopError::Internal(format!(
                    "{submission_id} was already accepted with a different payload"
                )));
            }
        };
        let payload_digest = payload_digest(&payload)
            .map_err(|error| LoopError::Internal(format!("{kind} digest: {error}")))?;
        let origin = crate::brokers::SteeringOrigin::Machine(
            crate::brokers::MachineSteeringKind::parse(kind),
        );
        let mut intent_payload = json!({
            "submissionId": submission_id,
            "acceptanceReceiptRef": receipt.receipt_id,
            "intentKind": "steering",
            "sourceKind": origin.source_kind(),
            "payloadDigest": payload_digest,
            "canonicalizationVersion": "g1-cjson-v1",
            "contentRef": content_ref,
        });
        if let Some(subtype) = origin.machine_subtype() {
            intent_payload["applicationSource"] = json!({
                "machine": {"subtype": subtype, "source": "harness"}
            });
        }
        self.emit_intent(intent_payload)?;
        content_put.adopt();
        Ok(())
    }

    /// Asks for the answer a turn failed to give, once.
    ///
    /// The failure this exists for is on the record: a real long session ended with
    /// `completed_verified` and an empty body, because the spend gate fired on the
    /// round the model was still working and the independent verifier then passed the
    /// files (`evidence/45/D1-REAL-2026-11-13.md` §3f). The work was done; the words
    /// never came.
    ///
    /// So: one request, with the tools withheld and a bounded deadline, recorded as the
    /// contract's `budget_wrapup` finalization attempt. `None` means the turn still has
    /// nothing to deliver — either the model answered nothing again, or the turn's own
    /// facts (cancelled, unknown side effect, no request left) forbid asking.
    ///
    /// Every dimension gets this one request, and the reason is the same for all three.
    /// Bounding a dimension bounds the *work*; the sentence the user was promised is not
    /// work, and a turn that spent everything on tool calls and then said nothing has
    /// failed the user rather than the budget. What keeps that from becoming a retry
    /// policy is that it is **one** request, bounded, and `None` on every later attempt:
    ///
    /// * `budget_tokens` is a spend gate, and one request that only asks for the answer
    ///   is what the spend already bought;
    /// * `budget_user_limit` and `budget_wall_clock` were previously refused on the
    ///   grounds that asking would break the number that ran out — which was true, and
    ///   also left those turns with no delivery at all (D4.5-A4). The number is now
    ///   exceeded by exactly this one request, which the snapshot and the finalization
    ///   record both show, instead of the turn silently saying nothing.
    ///
    /// The real-user steering submissions still pending for this turn, from the durable
    /// pending rows and the in-memory queue alike. Machine continuations are excluded: a
    /// checkpoint or wrap-up marker is not a user correction of the candidate answer.
    fn pending_real_user_steering(&self) -> Result<Vec<String>, LoopError> {
        let mut ids = std::collections::BTreeSet::new();
        if let Some(turn_id) = self.identity.turn_id.as_deref() {
            let rows = self.store().pending_steering_for_turn(
                &self.identity.session_id,
                &self.identity.branch_id,
                turn_id,
            )?;
            for row in rows {
                let origin = crate::brokers::SteeringOrigin::from_persisted(
                    &row.submission_id,
                    &row.source_kind,
                    row.machine_subtype.as_deref(),
                );
                if origin.is_user() {
                    ids.insert(row.submission_id);
                }
            }
        }
        for input in self.control.steering.queued(false) {
            let origin = self.control.steering.steering_origin(&input.submission_id);
            let origin = if origin.is_machine() {
                origin
            } else {
                crate::brokers::SteeringOrigin::classify(&input.submission_id, None)
            };
            if origin.is_user() {
                ids.insert(input.submission_id);
            }
        }
        Ok(ids.into_iter().collect())
    }

    /// Whether the budget wrap-up request can still legally be sent. Mirrors the eligibility
    /// checks of [`TurnSession::wrap_up_answer`] without its `last_answer` check, because a
    /// stale candidate is exactly what this decision may invalidate.
    fn wrap_up_can_send(&self) -> bool {
        if self.wrap_up_attempted
            || self.finalization_attempts >= u64::from(MAX_LENGTH_CONTINUATIONS)
            || self.cancelled()
            || self.side_effect_unknown
        {
            return false;
        }
        let has_work = !self.operations.facts().is_empty();
        let declares_verification = self.request.verification.is_some();
        if !has_work && !declares_verification && self.answered_requests == 0 {
            return false;
        }
        // One request past the ceiling, never more: a turn that is already further over
        // than that does not get a delivery at the price of a second breach.
        self.runner
            .request_limit()
            .is_none_or(|limit| self.model_calls <= limit)
    }

    /// A budget delivery candidate is bound by the same real-user steering generation as an
    /// ordinary Stop. When the wrap-up can still be sent, the stale candidate is invalidated so
    /// the wrap-up answers the correction instead of delivering the superseded draft. The
    /// correction itself is admitted only inside [`TurnSession::wrap_up_answer`], provisionally,
    /// because `wrap_up_can_send` is an eligibility check — it does not promise the context will
    /// build. Draining the correction here, before the build, would report it processed by the
    /// model even when the wrap-up request never leaves the harness. When the wrap-up cannot be
    /// sent at all, the candidate stays and the closing pass defers the correction;
    /// `finish_terminal` mirrors that deferred item into the delivery as partial.
    async fn reconcile_budget_candidate_steering(&mut self) -> Result<(), LoopError> {
        let pending = self.pending_real_user_steering()?;
        if pending.is_empty() || !self.wrap_up_can_send() {
            return Ok(());
        }
        self.invalidate_delivery_candidate();
        Ok(())
    }

    async fn wrap_up_answer(&mut self) -> Result<Option<String>, LoopError> {
        if self.wrap_up_attempted || !self.last_answer.trim().is_empty() {
            return Ok(None);
        }
        // Nothing to deliver, nothing to say. This request exists to turn something the
        // turn already *has* into words the user can read: work it committed, a request the
        // model answered, or an artifact it declared a verification for. A turn with none
        // of those has neither work nor words — asking again would only retry the endpoint
        // the turn's own clock just stopped, and a slow provider would hold the turn open
        // past the budget that fired (A12).
        if !self.wrap_up_can_send() {
            return Ok(None);
        }
        self.write_prompt_intent("wrap-up", WRAP_UP_INSTRUCTION)
            .await?;
        let limits = self.model_limits()?;
        // A real-user correction that arrived while the last work Stop was in flight is put into
        // the branch here, provisionally, so this request carries it. The admission writes only
        // the intent and the `accepted` receipt and leaves the pending row unresolved; it is
        // settled `drained` only once a request carrying it actually leaves the harness. If no
        // request is sent (a context overflow, say), the row stays pending and the closing pass
        // defers it — so the correction is never reported as model-processed when nothing was
        // sent.
        let mut settlements = Vec::new();
        if !self.pending_real_user_steering()?.is_empty() {
            let (_, provisional) = self.admit_steering_provisional()?;
            settlements = provisional;
        }
        let context = match self.build_context(limits, false).await {
            Ok(context) => context,
            // No request carrying the correction is sent: leave the admission provisional
            // (accepted receipt, pending row) so the closing pass defers it and the terminal
            // names it partial. It was never shown to the model.
            Err(error) => return Err(error),
        };
        let (messages, request_extra_tokens) = self.request_messages(&context, false);
        let prompt_tokens = context
            .estimated_tokens
            .saturating_add(request_extra_tokens);
        let attempt_started = Instant::now();
        // H0-A13: this used to pass `true` unconditionally, so a model declared unable to
        // reason was asked to think on the one request that matters most — the delivery.
        // The downgrade is a wire decision like any other, and it is taken from the same
        // declaration the rounds use.
        let reasoning_allowed = self.capability_states().2 != CapabilityState::Unsupported;
        // The one request is allowed *past* the ceiling that fired. When that ceiling is
        // the wall clock itself, what is left is zero — and a zero deadline is not a bound,
        // it is a race against the timer that the delivery loses: the request would be cut
        // before it could answer and the turn would hand the user nothing, which is the
        // failure this whole path exists to prevent. So the remaining wall clock only
        // shortens the wrap-up while it still has time to give; once it is spent, the
        // request/idle policy bounds the reply instead of a fixed 120 s or 15 s cutoff.
        //
        // The caller's explicit per-request cap, when configured, still bounds it the same
        // way it bounds a round. With neither an explicit cap nor a remaining wall clock
        // there is no absolute deadline: the stream-idle watchdog (300 s per phase, reset
        // by every valid chunk) and Stop bound the wait.
        let remaining_wall = self
            .wall_clock_remaining()
            .filter(|remaining| !remaining.is_zero());
        let request_cap = self.runner.config.request_timeout_ms;
        let wrap_up_deadline = match (remaining_wall, request_cap) {
            (None, 0) => None,
            (Some(remaining), 0) => Some(remaining),
            (None, cap) => Some(Duration::from_millis(cap)),
            (Some(remaining), cap) => Some(remaining.min(Duration::from_millis(cap))),
        }
        .map(|duration| duration.max(Duration::from_millis(1)));
        let call = self
            .model_call(
                &context,
                messages,
                prompt_tokens,
                reasoning_allowed,
                wrap_up_deadline,
                RequestIntent::ParentWrapUp,
                false,
            )
            .await;
        let call = match call {
            Ok(call) => {
                // A request carrying the correction left the harness: it reached the model, so
                // the provisional admission is settled `drained`.
                if !settlements.is_empty() {
                    crate::recovery::settle_provisional_steering(
                        self.store(),
                        &self.identity,
                        settlements,
                    )?;
                }
                call
            }
            // The request could not be sent; the admission stays provisional and the closing pass
            // defers the still-pending row, so the terminal names it partial.
            Err(error) => return Err(error),
        };
        let elapsed_ms = attempt_started.elapsed().as_millis() as u64;
        self.wrap_up_attempted = true;
        let deadline_ms = wrap_up_deadline
            .map(|duration| duration.as_millis() as u64)
            .unwrap_or(0);
        let answer = match &call {
            ModelCall::Answered(outcome) => {
                let served = outcome_served(outcome);
                let usable = recovered_answer_usable(outcome);
                if served {
                    self.record_served_reply(outcome).await?;
                }
                // A wrap-up is a finalization attempt like any other, and the terminal
                // has to say so: `finalizationPayload.trigger` has a `budget_wrapup`
                // value for exactly this record. The counter moves here, not before the
                // request, because a cancelled attempt must leave no record and no count
                // behind (rule F8).
                self.finalization_attempts += 1;
                self.record_finalization(
                    FinalizationFacts {
                        trigger: "budget_wrapup",
                        attempt_index: 0,
                        classification: finalization_classification(Some(outcome)),
                        outcome: if usable {
                            "recovered_text"
                        } else {
                            "failed_other"
                        },
                        reasoning_disabled: !reasoning_allowed,
                    },
                    Some(outcome),
                    deadline_ms,
                    elapsed_ms,
                    outcome.usage.clone(),
                    &context,
                )?;
                usable.then(|| outcome.text.clone())
            }
            ModelCall::TimedOut => {
                self.finalization_attempts += 1;
                self.record_finalization(
                    FinalizationFacts {
                        trigger: "budget_wrapup",
                        attempt_index: 0,
                        classification: "provider_error",
                        outcome: "bounded_timeout",
                        reasoning_disabled: !reasoning_allowed,
                    },
                    None,
                    deadline_ms,
                    elapsed_ms,
                    Usage::missing(USAGE_MISSING_PROVIDER_DID_NOT_REPORT),
                    &context,
                )?;
                None
            }
            ModelCall::Cancelled => None,
            ModelCall::Failed(error) | ModelCall::IdleTimeout(error, _) => {
                self.finalization_attempts += 1;
                self.record_finalization(
                    FinalizationFacts {
                        trigger: "budget_wrapup",
                        attempt_index: 0,
                        classification: "provider_error",
                        outcome: "failed_other",
                        reasoning_disabled: !reasoning_allowed,
                    },
                    None,
                    deadline_ms,
                    elapsed_ms,
                    error.usage_for_ledger(),
                    &context,
                )?;
                self.control.display.diagnostic(
                    &self.identity,
                    "warning",
                    &format!(
                        "the wrap-up request failed: {}{:?}: {}{}",
                        stage_prefix(error),
                        error.class,
                        error.message,
                        class_remedy(error),
                    ),
                );
                None
            }
        };
        if let Some(text) = answer.as_ref() {
            self.last_answer = text.clone();
            self.control.display.diagnostic(
                &self.identity,
                "progress",
                "the budget was spent before the answer; one wrap-up request produced it",
            );
        }
        Ok(answer)
    }

    // -- terminal states -------------------------------------------------

    /// Concludes a turn that reached an answer, with the verifier's verdict on it.
    ///
    /// A verdict that did not pass is not automatically the end of the turn. The
    /// verifier is a separate process that read the workspace and said, in its own
    /// record, which checks failed and on which files; the model is the only actor that
    /// can fix that. So the failing record goes back to the model as a follow-up user
    /// intent in the same turn and it answers again — at most
    /// `LoopConfig::verification_follow_up_limit` times, with the verifier run again after every
    /// answer, so attempt N+1's evidence is produced after the model acted and is never
    /// inherited from attempt N.
    ///
    /// The follow-up is refused, and the turn ends as it always did, when the turn's own
    /// facts forbid another model request: it was cancelled, an operation's outcome is
    /// unknown, a human refused an approval, or a resource ceiling has been reached.
    ///
    /// One exception happens *before* the `None` branch below: a turn that really wrote
    /// workspace deliverables, has `request.verification = None` and already ran at least
    /// one zero-exit `exec.run` command gets one bounded, tools-withheld model request to
    /// select one of those exact commands as the verification spec. If it matches a
    /// stored candidate, `request.verification` is set to that candidate and the exact
    /// same `verify_and_record` / follow-up / exhausted-`failed` machinery below runs.
    /// If the model declines or sends no usable selection, nothing is recorded as a spec
    /// or evidence and the turn closes `delivered_unverified` exactly as before. If the
    /// supplement request itself fails, the same fifth state names that failure and the
    /// prior successful `exec.run` candidates that already existed in its reason detail
    /// and pending items; the turn does not claim the model declined or that no candidate
    /// existed. Shared-parent-budget refusal and cancellation keep their own terminals.
    /// A selected pass is an independent execution signal, never an aesthetic or overall
    /// quality judgement.
    pub(super) async fn verify_and_finish(
        &mut self,
        answer: &str,
    ) -> Result<VerificationFinish, LoopError> {
        let mut supplement_failure = None;
        if self.request.verification.is_none() && self.can_supplement_verification(answer) {
            self.verification_spec_prompt_attempted = true;
            match self.supplement_verification_spec().await {
                VerificationSupplement::Selected(spec) => {
                    self.request.verification = Some(spec);
                    self.verification_supplemented = true;
                }
                VerificationSupplement::Declined => {}
                VerificationSupplement::Failed(failure) => {
                    supplement_failure = Some(self.supplement_failure_note(&failure));
                }
                VerificationSupplement::ParentBudgetExhausted(error) => {
                    let progress = self
                        .progress
                        .reading()
                        .triggered
                        .or_else(|| self.progress.checkpoint_reason())
                        .map(|code| (code, self.progress_detail()));
                    let report = self.finish_parent_budget_refusal(error, progress).await?;
                    return Ok(VerificationFinish::Terminal(Box::new(report)));
                }
                VerificationSupplement::Cancelled => {
                    let report = self.cancel_terminal().await?;
                    return Ok(VerificationFinish::Terminal(Box::new(report)));
                }
            }
        }
        let Some(spec) = self.request.verification.clone() else {
            // A submission with no criterion is not a failed task: nothing was ever in a
            // position to judge it, and its answer is still an answer the user asked for.
            // It gets the fifth terminal instead of the false failure this branch used to
            // report (W30-N07; see [`TurnSession::finish_delivered_unverified`]).
            let report = match supplement_failure.as_deref() {
                Some(note) => {
                    self.finish_delivered_unverified_with_note(answer, Some(note))
                        .await?
                }
                None => self.finish_delivered_unverified(answer).await?,
            };
            return Ok(VerificationFinish::Terminal(Box::new(report)));
        };
        let (verdict, result_ref) = match self.verify_and_record(spec).await? {
            VerificationAttempt::NotAuthorized(reason) => {
                let note = unapproved_supplement_detail(&reason);
                if self.verification_evidence_records == 0 {
                    // Clean unapproved delivery: kernel's cross-record gate requires
                    // zero evidence records, which holds on first-verification refusal.
                    let report = self
                        .finish_delivered_unverified_with_note(answer, Some(&note))
                        .await?;
                    return Ok(VerificationFinish::Terminal(Box::new(report)));
                }
                // An earlier approved verification already wrote evidence (its failing
                // verdict drove this follow-up). The kernel forbids `delivered_unverified`
                // once evidence exists, and this refusal never spawns or writes new
                // evidence: end honestly `failed` on the last real failed verification.
                self.prepare_delivery(answer, false, vec![FAILED_DRAFT_PENDING.to_string()])?;
                let report = self
                    .finish_failed_after_verification(vec![ReasonCode::new(
                        "verification_failed",
                        Some(&bounded(
                            &format!("{note}; earlier verification failure stands"),
                            REASON_DETAIL_LIMIT,
                        )),
                    )])
                    .await?;
                return Ok(VerificationFinish::Terminal(Box::new(report)));
            }
            VerificationAttempt::Cancelled => {
                let report = self.cancel_terminal().await?;
                return Ok(VerificationFinish::Terminal(Box::new(report)));
            }
            VerificationAttempt::Verdict {
                verdict,
                result_ref,
                ..
            } => (verdict, result_ref),
            VerificationAttempt::Unavailable(error) => {
                // The verifier could not be reached at all: no verdict exists, and a turn
                // without a verdict cannot claim completion. This is the absence of
                // evidence, not evidence of failure.
                let report = self
                    .finish_inconclusive(
                        Some(self.verification_id.clone()),
                        Some(&format!("the verifier could not run: {error}")),
                        answer,
                    )
                    .await?;
                return Ok(VerificationFinish::Terminal(Box::new(report)));
            }
        };

        if verdict == Verdict::Verified {
            self.prepare_delivery(answer, true, Vec::new())?;
            // Built before the terminal call: the code builder takes `&mut self` (it
            // consumes the checkpoint note), and the terminal writer needs the same borrow.
            let codes = self.completed_reason_codes();
            let report = self
                .finish_terminal(
                    TerminalState::Completed,
                    codes,
                    Quiescence {
                        cancel_requested: false,
                        logical_result_settled: true,
                        execution_quiescent: self.execution_quiescent,
                        side_effect_unknown: self.side_effect_unknown,
                    },
                    Some(self.verification_id.clone()),
                    self.finalization_attempts,
                    None,
                    Vec::new(),
                    None,
                )
                .await?;
            return Ok(VerificationFinish::Terminal(Box::new(report)));
        }

        // A verdict that is not a pass. Before the finding goes back to the model, the
        // turn itself gets a say: a cancelled turn or one at a ceiling has an existing
        // terminal, and neither may be talked out of it by a retry.
        if let Some(report) = self
            .stop_after_failed_verification(verdict, &result_ref, answer)
            .await?
        {
            return Ok(VerificationFinish::Terminal(Box::new(report)));
        }

        // `Inconclusive` is not a judgement about the work: the verifier ran and could not
        // reach one (its own deadline, its capture bound, or a run that never produced an
        // exit status). Handing that back as a finding would ask the model to fix an
        // instrument it does not control, and spend a request per attempt doing it. The
        // turn ends where the absence of a verdict leaves it — unjudged, not failed.
        if verdict == Verdict::Inconclusive {
            let cause = self.inconclusive_cause(&result_ref);
            let report = self
                .finish_inconclusive(Some(self.verification_id.clone()), Some(&cause), answer)
                .await?;
            return Ok(VerificationFinish::Terminal(Box::new(report)));
        }

        let refusal = self.follow_up_refusal();
        let follow_up_limit = self.runner.config.verification_follow_up_limit;
        if refusal.is_none()
            && !crate::hooks::follow_up_ceiling_reached(
                self.verification_follow_ups,
                follow_up_limit,
            )
        {
            let feedback = self.verification_feedback(&result_ref, verdict)?;
            self.write_verification_follow_up(feedback).await?;
            // P1-11: the check that rejected this answer is the first error of the turn
            // whenever a later attempt — a provider failure on the follow-up, a second
            // rejection's timeout — ended it. Recording it here is what stops the terminal
            // from attributing the whole turn to that later event.
            self.note_failure(
                "verification_failed",
                &format!(
                    "the independent verification {} judged attempt {} and did not pass it \
                     ({verdict:?}); the finding was handed back to the model",
                    self.verification_id, self.verification_attempts
                ),
            );
            return Ok(VerificationFinish::FollowUp);
        }

        // Out of attempts (or forbidden one): the draft is delivered and the turn
        // fails, with every attempt's evidence still on the record and the terminal
        // naming the last one.
        let detail = self.verification_failure_detail(verdict, &result_ref, refusal.as_deref());
        self.prepare_delivery(answer, false, vec![FAILED_DRAFT_PENDING.to_string()])?;
        let report = self
            .finish_failed_after_verification(vec![ReasonCode::new(
                "verification_failed",
                Some(&detail),
            )])
            .await?;
        Ok(VerificationFinish::Terminal(Box::new(report)))
    }

    /// Whether this turn qualifies for its single verification-spec supplement chance.
    ///
    /// Pure Q&A and no-write turns fail `workspace_deliverable_written`; turns without a
    /// zero-exit `exec.run` candidate fail `verification_candidates` — neither ever sends
    /// a supplement request. Ceiling, cancel, unknown-side-effect and human-refusal guards
    /// mirror the follow-up guards below so the supplement never talks a stopped turn into
    /// work, and the request-limit check reserves every configured follow-up slot.
    fn can_supplement_verification(&self, answer: &str) -> bool {
        self.request.verification.is_none()
            && !self.verification_spec_prompt_attempted
            && !answer.trim().is_empty()
            && self.workspace_deliverable_written
            && !self.verification_candidates.is_empty()
            && !self.cancelled()
            && self.execution_quiescent
            && self.spent_ceiling().is_none()
            && self.follow_up_refusal().is_none()
            // Reserve one slot for the supplement AND every configured verification
            // follow-up, so an accepted failing spec cannot spend the turn into
            // `budget_exhausted` when the turn without a spec would close clean unverified.
            && self.runner.request_limit().is_none_or(|limit| {
                self.model_calls
                    .saturating_add(1)
                    .saturating_add(u64::from(
                        self.runner.config.verification_follow_up_limit,
                    )) < limit
            })
    }

    /// One tools-withheld request to select a candidate `VerifySpec`, under the turn's
    /// ordinary request deadline policy (`request_timeout_ms` / remaining wall clock /
    /// stream-idle policy — no hardcoded short cap).
    ///
    /// The result keeps Selected, Declined and Failed apart. A request path that fails
    /// (including a transport failure booked as `http_error_no_body`) is never flattened
    /// into "the model did not choose a command": its provider detail reaches the
    /// supplement failure note. Selection still only matches a stored candidate, and a
    /// reply that declines or cannot be matched leaves `request.verification` `None` and
    /// `verification_evidence_records` at zero so `finish_delivered_unverified` and its
    /// kernel cross-record gate still hold.
    async fn supplement_verification_spec(&mut self) -> VerificationSupplement {
        let limits = match self.model_limits() {
            Ok(limits) => limits,
            Err(error) => {
                return VerificationSupplement::Failed(VerificationSupplementFailure::Unavailable(
                    error.to_string(),
                ))
            }
        };
        let context = match self.build_context(limits, false).await {
            Ok(context) => context,
            Err(error) => {
                return VerificationSupplement::Failed(VerificationSupplementFailure::Unavailable(
                    error.to_string(),
                ))
            }
        };
        if self.cancelled() {
            return VerificationSupplement::Cancelled;
        }
        if self.spent_ceiling().is_some() {
            return VerificationSupplement::Declined;
        }
        let (mut messages, _) = self.request_messages(&context, false);
        let instruction = verification_spec_instruction(&self.verification_candidates);
        messages.push(ChatMessage::new(Role::System, instruction));
        let tokens = pet_context::message_tokens(&messages);
        let budget = self.context_budget(limits);
        let max_output = budget.request_output_tokens(tokens);
        if self.prompt_is_over_window(&context, tokens, limits.context_window) || max_output == 0 {
            return VerificationSupplement::Declined;
        }
        if let Some(ceiling) = self.runner.config.budget.token_ceiling() {
            if self
                .tokens_spent()
                .saturating_add(tokens)
                .saturating_add(max_output)
                >= ceiling
            {
                return VerificationSupplement::Declined;
            }
        }
        let call = match self
            .model_call(
                &context,
                messages,
                tokens,
                false,
                self.request_deadline(),
                RequestIntent::Checkpoint,
                false,
            )
            .await
        {
            Ok(call) => call,
            Err(error) => {
                return VerificationSupplement::Failed(VerificationSupplementFailure::Unavailable(
                    error.to_string(),
                ))
            }
        };
        if self.cancelled() {
            return VerificationSupplement::Cancelled;
        }
        match call {
            ModelCall::Cancelled => VerificationSupplement::Cancelled,
            ModelCall::TimedOut => {
                VerificationSupplement::Failed(VerificationSupplementFailure::TimedOut)
            }
            ModelCall::IdleTimeout(error, _) => {
                VerificationSupplement::Failed(VerificationSupplementFailure::Provider(error))
            }
            ModelCall::Failed(error)
                if error.class == ProviderErrorClass::ParentBudgetExhausted =>
            {
                VerificationSupplement::ParentBudgetExhausted(error)
            }
            ModelCall::Failed(error) => {
                VerificationSupplement::Failed(VerificationSupplementFailure::Provider(error))
            }
            ModelCall::Answered(outcome)
                if outcome_delivers_body(&outcome) && outcome.tool_calls.is_empty() =>
            {
                match verification_spec_from_text(
                    &outcome.text,
                    &self.verification_candidates,
                    &self.runner.policy.workspace_root,
                ) {
                    Some(spec) => VerificationSupplement::Selected(spec),
                    None => VerificationSupplement::Declined,
                }
            }
            ModelCall::Answered(_) => VerificationSupplement::Declined,
        }
    }

    /// Names a failed supplement request honestly in the terminal detail and pending item.
    ///
    /// The note carries the provider's own error detail (stage, class, usage absence,
    /// attempt count and any exhausted retry budget) and states that prior successful
    /// `exec.run` candidates existed. It says outright that this is a supplement request
    /// failure rather than a model refusal or a turn with no candidate, because the fifth
    /// state must not quietly turn one into the other.
    fn supplement_failure_note(&self, failure: &VerificationSupplementFailure) -> String {
        let count = self.verification_candidates.len();
        let candidates = if count == 1 {
            "1 successful exec.run candidate already existed".to_string()
        } else {
            format!("{count} successful exec.run candidates already existed")
        };
        let failed = match failure {
            VerificationSupplementFailure::Provider(error) => format!(
                "the verification-spec supplement request failed: {}; {}",
                supplement_provider_failure_detail(error),
                supplement_retry_note(error)
            ),
            VerificationSupplementFailure::Unavailable(message) => format!(
                "the verification-spec supplement request could not be sent: {}; no further retry was issued",
                bounded(message, 180)
            ),
            VerificationSupplementFailure::TimedOut => "the verification-spec supplement request failed: it exceeded its deadline and returned no selection; no further retry was issued".to_string(),
        };
        let note = format!(
            "{failed}; {candidates}; this is a supplement request failure, not a model refusal or an absence of verification candidates"
        );
        bounded(&note, REASON_DETAIL_LIMIT / 2)
    }

    /// Which of the ways a verifier can fail to judge this run took.
    ///
    /// Read out of the verifier's own record rather than guessed from the turn: the code
    /// there (`verifier_timeout`, `verifier_output_limit`, `verifier_failed`,
    /// `environment_not_reproducible`, `no_machine_check_available`) is the fact a reader
    /// needs to decide whether to fix the machine, the command or the submission.
    fn inconclusive_cause(&self, result_ref: &pet_kernel::BlobRef) -> String {
        let result: Value = self
            .store()
            .get_blob(&result_ref.digest)
            .ok()
            .and_then(|bytes| serde_json::from_slice(&bytes).ok())
            .unwrap_or(Value::Null);
        let first = result
            .get("reasonCodes")
            .and_then(|codes| codes.as_array())
            .and_then(|codes| codes.first());
        let code = first
            .and_then(|entry| entry.get("code"))
            .and_then(|code| code.as_str())
            .unwrap_or("no_reason_recorded");
        let said = first
            .and_then(|entry| entry.get("detail"))
            .and_then(|detail| detail.as_str())
            .unwrap_or("");
        if said.is_empty() {
            code.to_string()
        } else {
            format!("{code}: {}", bounded(said, REASON_DETAIL_LIMIT / 2))
        }
    }

    /// Ends a turn that delivered an answer nothing judged (W30-N07, the fifth state).
    ///
    /// A *separate* closing function rather than a branch of
    /// [`TurnSession::finish_inconclusive`]. That one serves three different facts — no
    /// criterion, a verifier that could not be reached, a verifier that could not reach a
    /// verdict — and only the first of them is a delivery. Splitting exactly that branch out
    /// leaves `failed · verification_inconclusive` meaning what it meant for the other two,
    /// which is what the ruling asked for: this change moves one case, not a category
    /// (W30-N07 §7-2).
    ///
    /// Eligibility is read out of the turn's own records, never out of its answer. The facts
    /// that keep a turn *out* of here are: a cancel request, an operation whose outcome is
    /// unknown, an execution that is not quiescent, a tool that still owes something at turn
    /// end, a spent resource ceiling, exceeding the continuation limit, an operation that
    /// failed or ended without a result, and any refusal a person or a stop issued. Each of
    /// those already has its own terminal, and the fifth state must not become the place
    /// where an awkward ending is re-labelled as a neutral delivery (W30-N07 §2). The one
    /// recovery exception is an `exec.run` timeout followed by a paired, quiescent success
    /// of the same command: the later result supplies the observation the timeout missed.
    /// A stop
    /// checkpoint that could not decide is **not** one of them: it passed no judgement on the
    /// work, so the answer is still delivered and the reason it blocked is carried in
    /// `pendingItems` rather than turned into a verdict. Neither is a read that timed out: it
    /// left the answer missing an input, not the turn with work it cannot vouch for. Whether
    /// the *submission* declared a criterion is not re-checked here on purpose: the caller
    /// entered this function because it declared none, and the kernel's cross-record gate —
    /// which is handed the submission's own spec below — is the single authority for that
    /// fact (§6).
    ///
    /// Which dispatched operations may stand inside the delivered answer is read out of
    /// [`TurnSession::operations_settled_for_delivery`], and the line it draws lives in
    /// [`super::refusals`]. A malformed call the harness refused before anything ran is not
    /// an execution error: the model was handed the reason in the next request, and the
    /// answer this terminal carries is what it produced with that correction in hand. A
    /// failed execution, an unknown outcome, a refused approval and a cancel are execution
    /// errors (or stops) and keep their own terminals — §2's "无执行错误" still holds, it is
    /// read against what the refusal *was*, not against whether one ever happened.
    ///
    /// A **read** whose own deadline expired is the one failure this state may carry: the
    /// result never arrived, nothing was written, and the answer was produced without it. The
    /// terminal says so — the tool is named in the reason detail and in `pendingItems` —
    /// because a record that only said "no criterion was declared" left the reader without
    /// the fact that actually shaped the turn (real-work eval F1, 2026-12-12).
    pub(super) async fn finish_delivered_unverified(
        &mut self,
        answer: &str,
    ) -> Result<TurnReport, LoopError> {
        self.finish_delivered_unverified_with_note(answer, None)
            .await
    }

    /// [`TurnSession::finish_delivered_unverified`], optionally leading the reason
    /// detail with one extra fact and adding it to pending items (an unapproved
    /// model-supplemented spec, or a failed verification-spec supplement request).
    /// When a delivery blocker redirects the turn to `finish_inconclusive`, the same
    /// extra fact travels there instead of being dropped. `None` produces byte-identical
    /// output to the plain entry point.
    async fn finish_delivered_unverified_with_note(
        &mut self,
        answer: &str,
        extra_detail: Option<&str>,
    ) -> Result<TurnReport, LoopError> {
        if self.cancelled() {
            return self.cancel_terminal().await;
        }
        let (tools_quiet, _owed) = self.tool_quiet_at_turn_end().await;
        if self.cancelled() {
            return self.cancel_terminal().await;
        }
        if let Some(blocker) = self.delivery_blocker(answer, tools_quiet) {
            // The same facts the gate just read, quoted: this terminal must not become the
            // place where "no criterion was declared" stands in for a turn that also left
            // something unresolved (see the eval this replaces). A supplement failure note
            // still travels into this terminal so a spent ceiling cannot swallow it.
            return self
                .finish_inconclusive_with_note(None, Some(&blocker), answer, extra_detail)
                .await;
        }

        // A checkpoint that could not decide is part of what is still open: the answer was
        // not judged *and* the gate that was supposed to say "done" did not say it. It is a
        // pending item rather than a reason code because the fifth state's code is closed to
        // `delivered_without_criteria`; nothing judged the work, and that did not change.
        let mut pending_items = vec![NO_CRITERION_PENDING.to_string()];
        if let Some(extra) = extra_detail {
            pending_items.push(bounded(extra, REASON_DETAIL_LIMIT / 2));
        }
        let timed_out = self.timed_out_tools_for_delivery();
        if let Some(note) = self.checkpoint_note.take() {
            pending_items.push(format!(
                "the stop checkpoint could not decide whether the goal was met: {}",
                bounded(&note, REASON_DETAIL_LIMIT / 2)
            ));
        }
        if !timed_out.is_empty() {
            pending_items.push(bounded(
                &format!("{}: {TOOL_TIMEOUT_PENDING}", timed_out.join(", ")),
                REASON_DETAIL_LIMIT / 2,
            ));
        }
        self.prepare_delivery(answer, false, pending_items.clone())?;
        let delivered_answer = self
            .pending_delivery
            .as_ref()
            .map(|delivery| self.store().get_blob(&delivery.content_ref.digest))
            .transpose()?
            .and_then(|bytes| String::from_utf8(bytes).ok());
        pet_kernel::event::validate_delivered_unverified_records(
            &pet_kernel::event::DeliveredUnverifiedRecords {
                submitted_verification: self.request.verification.as_ref(),
                deliveries: self.pending_delivery.as_slice(),
                delivered_answer: delivered_answer.as_deref(),
                verification_evidence: self.verification_evidence_records,
            },
        )
        .map_err(LoopError::Internal)?;

        // No further model request and no invented phase events: a complete answer closes
        // through the same bounded finalization every non-cancel exit uses, and
        // `finalizationAttempts` counts the bounded attempts this turn spent (W30-N07 §2).
        let (partial_ref, _digest) = self.partial_results()?;
        // The timeout sentence leads: it is the fact that shaped this turn, and the reason
        // text used to name only the missing criterion (real-work eval F1).
        let base_detail = if timed_out.is_empty() {
            bounded(DELIVERY_WITHOUT_CRITERIA_NOTE, REASON_DETAIL_LIMIT)
        } else {
            bounded(
                &format!(
                    "{} timed out and its result is not part of this answer. \
                     {DELIVERY_WITHOUT_CRITERIA_NOTE}",
                    timed_out.join(", ")
                ),
                REASON_DETAIL_LIMIT,
            )
        };
        let detail = match extra_detail {
            Some(extra) => bounded(&format!("{extra}; {base_detail}"), REASON_DETAIL_LIMIT),
            None => base_detail,
        };
        self.finish_terminal(
            TerminalState::DeliveredUnverified,
            vec![ReasonCode::new("delivered_without_criteria", Some(&detail))],
            Quiescence {
                cancel_requested: self.cancelled(),
                logical_result_settled: true,
                execution_quiescent: self.execution_quiescent,
                side_effect_unknown: self.side_effect_unknown,
            },
            None,
            self.finalization_attempts,
            partial_ref,
            pending_items,
            None,
        )
        .await
    }

    /// Why this answer may not stand as the fifth state's delivery, or `None` when it may.
    ///
    /// The one reading of the gate: [`TurnSession::finish_delivered_unverified`] enters the
    /// neutral state exactly when this answers `None`, and the terminal it falls back to
    /// quotes the same sentence. A gate read twice — once as a `bool` and once as prose —
    /// drifts, and that drift is what once made a timed-out search read as "no criterion was
    /// declared" (real-work eval F1).
    fn delivery_blocker(&self, answer: &str, tools_quiet: bool) -> Option<String> {
        if answer.trim().is_empty() {
            return Some("the model produced no answer text".to_string());
        }
        if self.side_effect_unknown {
            return Some(
                "an operation's side effect may have started and its outcome is unknown"
                    .to_string(),
            );
        }
        if !self.execution_quiescent {
            return Some("an execution this turn started was not confirmed stopped".to_string());
        }
        if !tools_quiet {
            return Some("a tool still owed something at turn end".to_string());
        }
        if !self.operations_settled_for_delivery() {
            return Some(
                self.unsettled_operations_for_delivery()
                    .unwrap_or_else(|| "the turn's dispatch record is not settled".to_string()),
            );
        }
        if let Some((ceiling, detail)) = self.spent_ceiling() {
            return Some(format!("the turn spent its {ceiling} ceiling: {detail}"));
        }
        if self.finalization_attempts > u64::from(MAX_LENGTH_CONTINUATIONS) {
            return Some(format!(
                "the turn already spent {} finalization attempts",
                self.finalization_attempts
            ));
        }
        None
    }

    /// Ends a turn that produced work and no judgement about it (D4.5-A8).
    ///
    /// Two different facts arrive here and neither of them is "the work failed":
    ///
    /// * a criterion was declared and the verifier could not be reached at all;
    /// * the verifier ran and could not reach a verdict (`cause` carries its own reason).
    ///
    /// (The third case this used to carry — a submission with no criterion at all — is its
    /// own terminal since W30-N07; see
    /// [`TurnSession::finish_delivered_unverified`].)
    ///
    /// `verification_id` chooses the sentence, not only the field: when a criterion was
    /// declared the verifier is what could not judge, and when none was declared (`None`)
    /// there was never a verifier to blame — the `cause` then says what the records did keep
    /// the turn out of the neutral state for. Saying "the independent verification could not
    /// judge the work" for a turn whose real blocker was a tool result would name a
    /// verification that never existed, which is the mislabelling this branch used to make
    /// (real-work eval F1, 2026-12-12).
    ///
    /// Both end `failed·verification_inconclusive`, never `completed`: a turn nothing judged
    /// cannot claim completion, and the model's own word is not evidence. The two facts that
    /// keep this honest to the user are that the draft is still **delivered** (`partial:
    /// true`, the answer in a blob) and that `pendingItems` — on the delivery and on the
    /// terminal — name the judgement that is missing, rather than the old `finish_failed`,
    /// which wrote no delivery at all and left the answer only in the process.
    pub(super) async fn finish_inconclusive(
        &mut self,
        verification_id: Option<String>,
        cause: Option<&str>,
        answer: &str,
    ) -> Result<TurnReport, LoopError> {
        self.finish_inconclusive_with_note(verification_id, cause, answer, None)
            .await
    }

    /// [`TurnSession::finish_inconclusive`], carrying one extra fact already produced by a
    /// delivery blocker path (a failed verification-spec supplement request). `None`
    /// produces byte-identical output to the plain entry point.
    async fn finish_inconclusive_with_note(
        &mut self,
        verification_id: Option<String>,
        cause: Option<&str>,
        answer: &str,
        extra_detail: Option<&str>,
    ) -> Result<TurnReport, LoopError> {
        let judged = verification_id.is_some();
        let pending = match (cause, judged) {
            (None, _) => NO_CRITERION_PENDING.to_string(),
            (Some(cause), true) => format!(
                "{UNJUDGED_PENDING} ({})",
                bounded(cause, REASON_DETAIL_LIMIT / 2)
            ),
            // Real blocker leads; missing criterion is stated as fact without submission homework.
            (Some(cause), false) => format!(
                "unresolved delivery blocker: {}; no independent criterion judged this turn's work either",
                bounded(cause, REASON_DETAIL_LIMIT / 2)
            ),
        };
        let mut pending_items = vec![pending.clone()];
        if let Some(extra) = extra_detail {
            pending_items.push(bounded(extra, REASON_DETAIL_LIMIT / 2));
        }
        if answer.trim().is_empty() {
            pending_items.push(NO_ANSWER_AT_INCONCLUSIVE.to_string());
        }
        let detail = match (cause, judged) {
            (None, _) => "no verification spec was supplied, so nothing independently judged \
                          this turn's work and completion cannot be claimed"
                .to_string(),
            (Some(cause), true) => format!(
                "{INCONCLUSIVE_NOTE} ({})",
                bounded(cause, REASON_DETAIL_LIMIT / 2)
            ),
            (Some(cause), false) => format!(
                "{}; {NO_CRITERION_REFUSED_NOTE}",
                bounded(cause, REASON_DETAIL_LIMIT / 2)
            ),
        };
        let detail = match extra_detail {
            Some(extra) => bounded(&format!("{extra}; {detail}"), REASON_DETAIL_LIMIT),
            None => detail,
        };
        self.prepare_delivery(answer, false, pending_items.clone())?;
        let (partial_ref, _digest) = self.partial_results()?;
        self.finish_terminal(
            TerminalState::Failed,
            vec![ReasonCode::new(
                "verification_inconclusive",
                Some(&bounded(&detail, REASON_DETAIL_LIMIT)),
            )],
            Quiescence {
                cancel_requested: self.cancelled(),
                logical_result_settled: true,
                execution_quiescent: self.execution_quiescent,
                side_effect_unknown: self.side_effect_unknown,
            },
            verification_id,
            self.finalization_attempts,
            partial_ref,
            pending_items,
            None,
        )
        .await
    }

    /// Ends a turn whose prompt will not fit the endpoint's window, honestly and partially.
    ///
    /// The shape is the one D4.5-A8 established for "the work exists but the turn cannot
    /// claim it is finished": `failed` + the reason code that names *this* fact +
    /// `partialResultsRef` for the committed operations + `pendingItems` for what is open.
    /// It is deliberately not `provider_error` (nothing was wrong with the request) and not a
    /// new terminal state (the four states stay four).
    pub(super) async fn finish_context_overflow(
        &mut self,
        detail: String,
    ) -> Result<TurnReport, LoopError> {
        let pending = format!(
            "the prompt did not fit the model's context window after {} bounded compaction attempt(s): {} request(s) were spent. Raise the declared window, shorten the task, or drop an attachment",
            self.overflow_recoveries, self.model_calls
        );
        let pending_items = vec![pending.clone()];
        let answer = self.last_answer.clone();
        self.prepare_delivery(&answer, false, pending_items.clone())?;
        let (partial_ref, _digest) = self.partial_results()?;
        self.finish_terminal(
            TerminalState::Failed,
            vec![ReasonCode::new(
                "context_overflow_unrecoverable",
                Some(&bounded(&detail, REASON_DETAIL_LIMIT)),
            )],
            Quiescence {
                cancel_requested: self.cancelled(),
                logical_result_settled: true,
                execution_quiescent: self.execution_quiescent,
                side_effect_unknown: self.side_effect_unknown,
            },
            None,
            self.finalization_attempts,
            partial_ref,
            pending_items,
            None,
        )
        .await
    }

    /// Ends a turn whose verification did not pass, when the turn cannot go on anyway.
    ///
    /// Both ways out are existing terminals, not new ones. A cancelled turn settles
    /// through [`TurnSession::cancel_terminal`]: the user stopped the turn, and writing
    /// `failed` over that would report the harness's own decision as the model's. A turn
    /// at a resource ceiling settles through the budget terminal, carrying the verdict
    /// that did not rescue it — the same shape [`TurnSession::budget_terminal`] produces,
    /// except that the verifier is not run a second time over the state it just judged.
    async fn stop_after_failed_verification(
        &mut self,
        verdict: Verdict,
        result_ref: &pet_kernel::BlobRef,
        answer: &str,
    ) -> Result<Option<TurnReport>, LoopError> {
        if self.cancelled() {
            return Ok(Some(self.cancel_terminal().await?));
        }
        let Some((code, detail)) = self.spent_ceiling() else {
            return Ok(None);
        };
        if self.verification_supplemented {
            // A supplemented turn already has a real adverse verdict. Running out of requests
            // prevents another follow-up; it does not turn that verdict into a different cause.
            let detail = self.verification_failure_detail(verdict, result_ref, Some(&detail));
            self.prepare_delivery(answer, false, vec![FAILED_DRAFT_PENDING.to_string()])?;
            let report = self
                .finish_failed_after_verification(vec![ReasonCode::new(
                    "verification_failed",
                    Some(&detail),
                )])
                .await?;
            return Ok(Some(report));
        }
        let ceiling = self.runner.config.budget.token_ceiling();
        let note = bounded(
            &format!(
                "{detail}; no further model request was made; the independent verification {} ran \
                 on the artifacts as they stood and returned {:?} (result blob:{})",
                self.verification_id, verdict, result_ref.digest
            ),
            REASON_DETAIL_LIMIT,
        );
        let snapshot = self.budget_snapshot(ceiling, code, &detail)?;
        let report = self
            .finish_budget_stop(
                code,
                &note,
                Some(self.verification_id.clone()),
                Some(snapshot),
            )
            .await?;
        Ok(Some(report))
    }

    /// The reason codes of a verified completion.
    ///
    /// The code stays `completed_verified` in both modes — a reader that only knows that
    /// vocabulary keeps working — but the detail says *how far* the verdict reaches. A
    /// command check met the criterion the submission wrote. An artifacts check met a
    /// narrower one, and a UI that showed the two as the same thing would be telling the
    /// user a document was checked for its content when only its bytes were.
    /// The codes a completed turn carries: always exactly `completed_verified`, with the
    /// detail that explains how it got there.
    ///
    /// The detail collects facts that cost nothing to state and would otherwise be lost,
    /// and it is built by **appending**, never by choosing: an artifacts completion keeps
    /// its scope note, a recovered empty completion keeps its retry note, and a turn whose
    /// stop checkpoint could not decide (its own request was refused for length) says so
    /// here. That last one is a diagnostic about the *gate*, not a second verdict — the
    /// code stays `completed_verified`, nothing is added to `pendingItems` (the
    /// independent verifier judged the work and passed it), and a gate that did decide
    /// leaves the note empty, so its detail is exactly what it was before this existed.
    fn completed_reason_codes(&mut self) -> Vec<ReasonCode> {
        // A turn that recovered from an empty completion says so. The outcome is still
        // `completed_verified` (the contract's completed set is closed to that one code),
        // so the detail is the only place the retry can be recorded — and a retry that
        // costs a real request must be visible somewhere a reader can find it.
        let mut parts: Vec<String> = Vec::new();
        if self.verification_is_artifacts() {
            parts.push(pet_kernel::ARTIFACT_SCOPE_NOTE.to_string());
        }
        if self.empty_completions > 0 {
            parts.push(
                "bounded retry was issued after the provider completed with no text, no reasoning \
                 and no tool call (the retry is a request in this turn's usage rows)"
                    .to_string(),
            );
        }
        if let Some(note) = self.checkpoint_note.take() {
            parts.push(format!(
                "the stop checkpoint could not decide ({})",
                bounded(&note, REASON_DETAIL_LIMIT / 3)
            ));
        }
        let detail = bounded(&parts.join("; "), REASON_DETAIL_LIMIT);
        vec![ReasonCode::new(
            "completed_verified",
            (!detail.is_empty()).then_some(detail.as_str()),
        )]
    }

    /// Why no follow-up may be issued, when the turn's own facts forbid one.
    ///
    /// Each of these is a fact about the turn rather than about the finding: an
    /// operation's outcome is unknown (so the workspace is not a state to build on), or a
    /// human refused a call the model asked for — a follow-up would invite the model to
    /// work around an answer this turn already has. Cancellation and the resource
    /// ceilings are settled before this is asked (see
    /// [`TurnSession::stop_after_failed_verification`]), so they do not appear here.
    fn follow_up_refusal(&self) -> Option<String> {
        if self.side_effect_unknown {
            return Some("an operation's outcome is unknown".to_string());
        }
        self.follow_up_blocked.clone()
    }

    /// The finding, as text the model can act on.
    ///
    /// Built only from the verifier's own record: the checks that did not pass, the
    /// paths or commands they name, their exit codes, and — for the command that failed —
    /// its own words from the capture the verifier made and redacted when it ran, with
    /// the failing lines chosen before the passing ones (see [`crate::failure_focused_quote`]).
    /// Nothing else is quoted: not the environment block, not a transcript, not any other
    /// tool's output, and no second run of the command. The whole thing is cut at
    /// [`VERIFICATION_FEEDBACK_LIMIT`] characters, with the command's own words given
    /// [`crate::CAPTURE_QUOTE_LIMIT`] of that budget because a finding that says only `exit 1`
    /// is a finding the model cannot act on.
    fn verification_feedback(
        &self,
        result_ref: &pet_kernel::BlobRef,
        verdict: Verdict,
    ) -> Result<String, LoopError> {
        let result: Value = self
            .store()
            .get_blob(&result_ref.digest)
            .ok()
            .and_then(|bytes| serde_json::from_slice(&bytes).ok())
            .unwrap_or(Value::Null);

        let mut text = String::new();
        text.push_str(
            "An independent verifier process checked this turn's completion claim after your \
             answer, and did not accept it. Its own record follows. It is not your summary of \
             the work, and it does not care what is finished in your view.\n\n",
        );
        text.push_str(&format!(
            "verification: {}\nverdict: {:?}\nattempt: {} of at most {} this turn\n\n",
            self.verification_id,
            verdict,
            self.verification_attempts,
            self.runner.config.verification_follow_up_limit + 1
        ));

        text.push_str("checks that did not pass:\n");
        let mut failing = 0;
        for evidence in result["evidence"].as_array().into_iter().flatten() {
            let confirms = evidence["confirms"].as_str().unwrap_or_default();
            if matches!(confirms, "pass" | "match") {
                continue;
            }
            // The exit-code item repeats the command item's status and the same command
            // line; quoting it twice would spend feedback budget on a duplicate instead of
            // on what the command said.
            if evidence["kind"].as_str() == Some("exit_code") {
                continue;
            }
            failing += 1;
            let bullet = failing_evidence_bullet(evidence);
            if evidence["kind"].as_str() == Some("command_output") {
                // The bullet quotes `selected_stream` (stdout first), which drops stderr
                // whenever a failing command wrote both. The real exit code, the verifier's
                // durationMs and stderr belong in the follow-up ahead of any long stdout
                // capture so the feedback ceiling never cuts them away.
                let summary = evidence["summary"].as_str().unwrap_or_default();
                let header = summary.lines().next().unwrap_or(summary);
                let (head, tail) = bullet
                    .split_once('\n')
                    .map_or((bullet.as_str(), None), |(head, rest)| (head, Some(rest)));
                text.push_str(head);
                text.push('\n');
                text.push_str(&format!("  verifier run facts: {header}\n"));
                if let Some(stderr) = crate::verify::recorded_streams(summary)
                    .into_iter()
                    .find(|stream| stream.name == "stderr" && stream.total_chars > 0)
                {
                    text.push_str(&format!("  captured stderr ({}):\n", stderr.describe()));
                    for line in stderr.body.lines() {
                        text.push_str("  ");
                        text.push_str(line);
                        text.push('\n');
                    }
                }
                if let Some(tail) = tail {
                    text.push_str(tail);
                    text.push('\n');
                }
            } else {
                text.push_str(&bullet);
                text.push('\n');
            }
        }
        if failing == 0 {
            text.push_str("- the verifier recorded no per-check detail, only its verdict\n");
        }

        text.push_str(
            "\nContinue the work until a fresh run of this same verification passes: fix exactly \
             what the failing checks above name, then answer again. Do not report the work as \
             done before that run passes — your word is not the evidence.\n",
        );

        for code in result["reasonCodes"].as_array().into_iter().flatten() {
            let code_text = code["code"].as_str().unwrap_or("unknown");
            let detail = code["detail"].as_str().unwrap_or_default();
            text.push_str(&format!("reason {code_text}: {detail}\n"));
        }
        if let Some(notes) = result["notes"].as_str() {
            if !notes.trim().is_empty() {
                text.push_str(&format!("notes: {notes}\n"));
            }
        }
        Ok(bounded(&text, VERIFICATION_FEEDBACK_LIMIT))
    }

    /// Writes the finding into the same turn as a follow-up user intent.
    ///
    /// This is the stop-hook follow-up of the upstream harness in this loop's terms: a
    /// durable `user_intent` that the next round's context reads as a user message, so
    /// the model acts on the verifier's words rather than on a paraphrase of them. It is
    /// accepted and admitted like any other submission — its own submission id, its own
    /// receipt — so the record shows the turn continued because something was accepted,
    /// not because the loop talked to itself.
    ///
    /// `intentKind` stays `user_message`: `contracts/events.schema.json` closes that enum
    /// over `user_message`/`steering`/`command`, and this is not the operator speaking.
    /// What it is, it says itself — the content names a verifier process and refuses the
    /// completion claim, and the ids carry `verification-followup`.
    async fn write_verification_follow_up(&mut self, feedback: String) -> Result<(), LoopError> {
        self.verification_follow_ups += 1;
        let ordinal = self.verification_follow_ups;
        self.write_note("verification-followup", ordinal, feedback)
            .await?;
        self.control.display.diagnostic(
            &self.identity,
            "progress",
            "the verifier's finding was handed back to the model as a follow-up",
        );
        Ok(())
    }

    /// The terminal reason for a turn whose verification never passed.
    ///
    /// Every attempt keeps its own evidence; this names the last one (the same id the
    /// terminal and any delivery carry), how many attempts ran, and why no further
    /// attempt was made.
    fn verification_failure_detail(
        &self,
        verdict: Verdict,
        result_ref: &pet_kernel::BlobRef,
        refusal: Option<&str>,
    ) -> String {
        let why = match refusal {
            Some(reason) => format!("no follow-up was issued: {reason}"),
            None => format!(
                "{} follow-up(s) used of at most {}",
                self.verification_follow_ups, self.runner.config.verification_follow_up_limit
            ),
        };
        bounded(
            &format!(
                "the independent verifier never passed: {:?} on {} in {} attempt(s), result \
                 blob:{}; {}",
                verdict, self.verification_id, self.verification_attempts, result_ref.digest, why
            ),
            REASON_DETAIL_LIMIT,
        )
    }

    /// Names this run of the verifier and makes it the turn's current attempt.
    ///
    /// The first attempt keeps `verification:<turn>`: that is the id existing records,
    /// reports and readers already use, and renaming it would rewrite the history of
    /// every turn that only ever made one attempt. Later attempts carry their ordinal,
    /// so attempt 2 can never be read as attempt 1 — the verifier derives its evidence
    /// ids from this id, the result blob is content-addressed, and the terminal and any
    /// delivery name the last attempt.
    fn begin_verification_attempt(&mut self) -> String {
        self.verification_attempts += 1;
        // A new attempt has no verdict yet: until this run returns one, the turn must not
        // report a verdict from the attempt before it.
        self.last_verdict = None;
        self.verification_id = if self.verification_attempts == 1 {
            format!("verification:{}", self.turn_suffix)
        } else {
            format!(
                "verification:{}-attempt-{}",
                self.turn_suffix, self.verification_attempts
            )
        };
        self.verification_id.clone()
    }

    /// Asks the ApprovalBroker once for one supplemented command verification run.
    ///
    /// Only this single ask + cancel race lives here — no policy `evaluate`, no session
    /// grant read or write, no `ApprovalRecord` construction or persistence, no
    /// operation/ledger dispatch, and no `PermissionDecision` event. Every call asks
    /// afresh (`approval_scope=once` is never reused). Unattended turns still consult
    /// the host broker: its default refusal fails closed, while an explicit host Allow
    /// is honored instead of being rejected merely because no UI is present.
    async fn request_supplemented_verification_approval(
        &mut self,
        spec: &VerifySpec,
    ) -> Result<SupplementApproval, LoopError> {
        self.verification_approval_asks = self.verification_approval_asks.saturating_add(1);
        let ordinal = self.verification_approval_asks;
        let request_id = format!("approval:verification-{}-{ordinal}", self.turn_suffix);
        let argv_text =
            serde_json::to_string(&spec.command).unwrap_or_else(|_| format!("{:?}", spec.command));
        let cwd_text = pet_kernel::paths::display_path(&spec.cwd);
        let summary = format!(
            "{SUPPLEMENT_APPROVAL_SUMMARY_MARK} approve one independent verification child run \
             of a prior exec.run command (not a grant): argv={argv_text} cwd={cwd_text}"
        );
        let target_digest = payload_digest(&json!({
            "criterionSource": "model_supplement",
            "command": spec.command,
            "cwd": cwd_text,
            "expectExitCode": 0,
        }))
        .unwrap_or_else(|_| sha256_digest(format!("{argv_text}\n{cwd_text}").as_bytes()));

        let request = ApprovalRequest {
            identity: self.identity.clone(),
            request_id: request_id.clone(),
            operation_id: format!("verification-supplement-{ordinal}"),
            approval_revision: self.runner.policy.permission_revision.max(1),
            expires_at: in_millis(self.runner.config.approval_timeout_ms),
            target_digest,
            summary,
            notification_id: format!(
                "notification:{}-verification-approval-{ordinal}",
                self.turn_suffix
            ),
            tool_name: "exec.run".to_string(),
            normalized_target: cwd_text.clone(),
            delegation: None,
        };
        let waiting_since = Instant::now();
        let reply: Option<ApprovalReply> = tokio::select! {
            reply = self.control.approvals.request(request) => Some(reply),
            _ = self.control.cancel.cancelled() => None,
        };
        self.approval_wait_ms = self
            .approval_wait_ms
            .saturating_add(waiting_since.elapsed().as_millis() as u64);
        let Some(reply) = reply else {
            return Ok(SupplementApproval::TurnCancelled);
        };
        // Last look: even a broker that answered Allow after the turn's cancel token fired
        // must never lead to a spawn.
        if self.cancelled() {
            return Ok(SupplementApproval::TurnCancelled);
        }
        let broker_reason = reply.reason.as_deref().unwrap_or("").trim().to_string();
        let (approved, label, detail) = match reply.decision {
            ApprovalDecision::Allow => (
                true,
                "Allow",
                format!(
                    "host ApprovalBroker answered Allow for this one run (approval_scope=once, \
                     responded_by={:?}, reason={broker_reason:?}); never reused for later runs",
                    reply.responded_by
                ),
            ),
            ApprovalDecision::Deny => (
                false,
                "Deny",
                format!(
                    "ApprovalBroker answered Deny (responded_by={:?}, reason={broker_reason:?})",
                    reply.responded_by
                ),
            ),
            ApprovalDecision::Expired => (
                false,
                "Expired",
                format!(
                    "approval card expired unanswered (responded_by={:?}, reason={broker_reason:?})",
                    reply.responded_by
                ),
            ),
            ApprovalDecision::Cancelled => (
                false,
                "Cancelled",
                format!(
                    "approval request was cancelled (responded_by={:?}, reason={broker_reason:?})",
                    reply.responded_by
                ),
            ),
        };
        self.emit_verification_approval_receipt(
            &request_id,
            reply.responder_connection_id,
            label,
            &detail,
            &argv_text,
            &cwd_text,
        )
        .await?;
        if approved {
            Ok(SupplementApproval::Approved)
        } else {
            Ok(SupplementApproval::Refused(format!("{label}: {detail}")))
        }
    }

    /// Writes the durable `Branch` receipt for one verification approval ask.
    ///
    /// Uses the closed `approval_route_result` lane shape so neither
    /// `events.schema.json` nor `pet-kernel`'s `BRANCH_LANE_KINDS` table has to change;
    /// `reason` leads with `verification_approval` and states decision, provenance,
    /// full argv and cwd. No `ApprovalRecord` or `PermissionDecision` is fabricated.
    async fn emit_verification_approval_receipt(
        &mut self,
        request_id: &str,
        responder_connection_id: Option<u64>,
        decision_label: &str,
        detail: &str,
        argv_text: &str,
        cwd_text: &str,
    ) -> Result<(), LoopError> {
        let reason = bounded(
            &format!(
                "verification_approval: decision={decision_label}; criterionSource=model_supplement; \
                 {detail}; argv={argv_text}; cwd={cwd_text}"
            ),
            4_096,
        );
        let identity = self.identity.clone();
        let _ = self
            .emit(
                Category::Branch,
                &identity,
                json!({
                    "kind": "approval_route_result",
                    "requestId": request_id,
                    "responderConnectionId": responder_connection_id,
                    "reason": reason,
                }),
            )
            .await?;
        Ok(())
    }

    /// Runs the turn's declared verification once and makes the verdict durable before
    /// anything is concluded from it.
    ///
    /// Both honest ways to finish verified go through here — the model answered, or a
    /// budget ran out with the work already on disk — because both need the same
    /// independent-process evidence. `Unavailable` means no verdict exists, and is
    /// never read as `verified`.
    async fn verify_and_record(
        &mut self,
        mut spec: VerifySpec,
    ) -> Result<VerificationAttempt, LoopError> {
        let verifier: &Arc<dyn Verifier> = if spec.is_artifacts() {
            // The expectation is the harness's own record of what this turn wrote — the
            // one input a model cannot author, and the reason artifacts mode needs no
            // command from the submission.
            spec.artifacts = self.artifacts.clone();
            if spec.cwd.as_os_str().is_empty() {
                spec.cwd = std::path::PathBuf::from(&self.runner.policy.workspace_root);
            }
            &self.runner.artifact_verifier
        } else {
            &self.runner.verifier
        };
        if self.cancelled() {
            return Ok(VerificationAttempt::Cancelled);
        }
        if self.verification_supplemented && !spec.is_artifacts() {
            // Candidate match is selection, not re-run authorization. Every command
            // verification (including every post-follow-up re-verification and budget
            // stop verification) asks the ApprovalBroker afresh before an attempt id
            // is minted or a child process can spawn.
            match self
                .request_supplemented_verification_approval(&spec)
                .await?
            {
                SupplementApproval::Approved => {}
                SupplementApproval::TurnCancelled => {
                    return Ok(VerificationAttempt::Cancelled);
                }
                SupplementApproval::Refused(reason) => {
                    self.request.verification = None;
                    if self.verification_evidence_records == 0 {
                        self.verification_supplemented = false;
                    }
                    // `verification_spec_prompt_attempted` stays true: one chance is one.
                    // With an earlier verdict, keep provenance for the terminal even though the
                    // newly refused attempt never started and wrote no evidence of its own.
                    if self.cancelled() {
                        return Ok(VerificationAttempt::Cancelled);
                    }
                    return Ok(VerificationAttempt::NotAuthorized(reason));
                }
            }
        }
        if self.cancelled() {
            return Ok(VerificationAttempt::Cancelled);
        }
        let verification_id = self.begin_verification_attempt();
        let context = VerifyContext {
            turn_id: self.turn_id.clone(),
            verification_id: verification_id.clone(),
            workspace_root: std::path::PathBuf::from(&self.runner.policy.workspace_root),
            spec,
            target: self.identity.clone(),
            cancel: self.control.cancel.clone(),
        };
        let outcome = match super::tool_call::with_progress(
            Arc::clone(&self.control.display),
            self.identity.clone(),
            "the verification command",
            verifier.verify(context),
        )
        .await
        {
            Ok(_) if self.cancelled() => return Ok(VerificationAttempt::Cancelled),
            Ok(outcome) => outcome,
            Err(error) if !self.cancelled() => return Ok(VerificationAttempt::Unavailable(error)),
            Err(_) => return Ok(VerificationAttempt::Cancelled),
        };
        // The evidence record below is what names these bytes, so the claim ends with it.
        let mut result_value = outcome.result;
        if self.verification_supplemented {
            stamp_supplemented_provenance(&mut result_value);
        }
        let result_put = self
            .store()
            .put_blob_owned(&serde_json::to_vec_pretty(&result_value).unwrap_or_default())?;
        let result_ref = result_put.reference().clone();
        self.last_verdict = Some(outcome.verdict);
        let evidence_payload = serde_json::to_value(VerificationEvidencePayload {
            verification_id,
            verification_result_ref: format!("blob:{}", result_ref.digest),
            verification_result_digest: result_ref.digest.clone(),
            verdict: outcome.verdict,
            verifier_independence: outcome.independence,
        })
        .expect("payload serializes");
        let identity = self.identity.clone();
        self.emit(Category::VerificationEvidence, &identity, evidence_payload)
            .await?;
        result_put.adopt();
        self.verification_evidence_records += 1;
        if self.cancelled() {
            return Ok(VerificationAttempt::Cancelled);
        }
        Ok(VerificationAttempt::Verdict {
            verdict: outcome.verdict,
            result_ref,
            independence: outcome.independence,
        })
    }

    /// The completion announcement: the answer text, the verification that covers it,
    /// and whether it is the final answer or an explicit draft.
    /// Announces what the turn hands the user.
    ///
    /// `incomplete` is the third case the two-value `verified` could not say: the
    /// artifacts passed the independent verifier, and there is still no answer to read.
    /// `contracts/turn-lifecycle.md` §1 names exactly this shape — the partiality of a
    /// turn is expressed by `partial` + `pendingItems` + the reason code, never by a
    /// fifth terminal state — so a verified-but-wordless delivery is `partial: true`
    /// with the missing answer as its pending item, and its `verificationId` stays: the
    /// verdict did happen.
    ///
    /// `pending` is the list itself rather than one reason, because a turn can have more
    /// than one thing open (D4.5-A8: no verdict *and* no answer), and a delivery that
    /// named only the first would hide the second.
    fn prepare_delivery(
        &mut self,
        answer: &str,
        verified: bool,
        pending: Vec<String>,
    ) -> Result<(), LoopError> {
        // The claim travels with the payload: the `delivery` event is written in the terminal
        // batch, so the bytes have to stay uncollectable until then and must stop being
        // protected the moment that payload is gone.
        let put = self.store().put_blob_owned(answer.as_bytes())?;
        let content_ref = put.reference().clone();
        let record = DeliveryPayload {
            delivery_id: format!("delivery:{}", self.turn_suffix),
            content_ref,
            content_digest: sha256_digest(answer.as_bytes()),
            partial: !verified || !pending.is_empty(),
            verification_id: if verified {
                Some(Some(self.verification_id.clone()))
            } else {
                None
            },
            pending_items: pending,
        };
        self.pending_delivery = Some(record);
        self.pending_delivery_put = Some(put);
        Ok(())
    }

    pub(super) async fn cancel_terminal(&mut self) -> Result<TurnReport, LoopError> {
        self.pending_delivery = None;
        // A cancelled turn delivers nothing, so the claim on the answer's bytes ends with the
        // payload instead of waiting for a terminal batch that will not name it.
        self.pending_delivery_put = None;
        // The closing record is derived from committed facts only: no model call, no new
        // tool, no steering replay. What it points at is the operation ledger — see
        // [`TurnSession::partial_results`] — and never a narrative list: W57 measured that
        // one, and on a turn whose memory had nothing to inject it opened with a 75-byte
        // `memory: nothing to inject` sentence instead of naming the file the turn had
        // already written. W70 removed that list entirely (G1): with no reader left, a
        // per-turn prose buffer is not a fact a record may rest on.
        let (reason, requested_at) = self
            .control
            .cancel
            .request()
            .cloned()
            .unwrap_or_else(|| ("user_stop".to_owned(), now_rfc3339_millis()));

        // -- the deterministic cancel resolution (D4.5-A6) --------------------
        //
        // Everything below is a projection of the turn's own operation ledger. The
        // linearization point of the cancel is this seal: the turn has stopped taking
        // work, and nothing else can commit an operation after it because the same
        // task writes the record next. An operation that returned *after* the stop was
        // requested but before the seal is therefore `committed_before_cancel` in the
        // contract's sense — its result record is durable and its `recordedAt` says so.
        let (cancel_reason, requested_by, owner_can_attest) = cancel_attribution(&reason);
        // Tool resolutions cannot attest a provider we dropped without a result.
        let quiescence_attested = owner_can_attest && !self.provider_stop_unconfirmed;
        // The request time is the token's own: that is when the stop was accepted,
        // before this turn got to observe it. `ackAt` is the seal below.
        let ack_at = now_rfc3339_millis();
        let facts = self.operations.facts();
        let (partial_results, partial_results_digest) = self.partial_results()?;
        // The resolution below and the terminal both name this digest, and both are written in
        // the same batch; the claim travels to `finish_terminal`, which ends it after that append.
        let partial_results_ref = partial_results.as_ref().map(|put| put.reference().clone());
        // An attested stop is `all(resolutions)`, never `any`: one unproven tool keeps
        // the turn from claiming quiescence, and an owner that cannot attest at all
        // reports false instead of guessing.
        let execution_quiescent = quiescence_attested && self.operations.execution_quiescent();
        let side_effect_unknown = self.operations.side_effect_unknown();
        let resolutions = self.operations.resolutions();

        let code = match reason.as_str() {
            "parent_cancel" => "parent_cancelled",
            "owner_shutdown" | "owner_destroy" => "owner_destroyed",
            "system_timeout" => "system_timeout",
            _ => "user_cancelled",
        };
        let mut codes = vec![ReasonCode::new(
            code,
            Some(&format!(
                "cancelled by {reason}; {} committed operation(s) kept",
                facts.len()
            )),
        )];
        if side_effect_unknown {
            codes.push(ReasonCode::new(
                "side_effect_unknown_unresolved",
                Some("an operation's outcome is unknown and needs reconciliation"),
            ));
        }
        self.control.display.diagnostic(
            &self.identity,
            "progress",
            "cancel settled without a model call",
        );
        let recorded_at = now_rfc3339_millis();
        let record = json!({
            "cancelReason": cancel_reason,
            "requestedBy": requested_by,
            "requestedAt": requested_at,
            "ackAt": ack_at,
            // The attestation *is* this write; a stop nobody can attest has none.
            "quiescentAt": if quiescence_attested {
                Value::String(recorded_at.clone())
            } else {
                Value::Null
            },
            "summaryKind": "deterministic_no_model",
            "modelCallsAfterCancel": 0,
            "finalizationAttemptsAfterCancel": 0,
            "toolResolutions": resolutions,
            "partialResultsDigest": partial_results_digest,
            "partialResultsRef": partial_results_ref,
            "logicalResultSettled": true,
            "executionQuiescent": execution_quiescent,
            "sideEffectUnknown": side_effect_unknown,
            "gracefulWindowMs": 0,
            "forcedTermination": false,
            "cascadedChildTurns": 0,
            "reconcileOwner": if quiescence_attested {
                "current_process"
            } else {
                "next_start"
            },
            "partialFacts": facts,
            "quiescenceAttested": quiescence_attested,
        });
        self.pending_cancel_resolution = Some(record);
        self.finish_terminal(
            TerminalState::Cancelled,
            codes,
            Quiescence {
                cancel_requested: true,
                logical_result_settled: true,
                execution_quiescent,
                side_effect_unknown,
            },
            None,
            0,
            // The same reference the resolution above states, from the same call: a
            // cancelled turn that committed work hands over an entry point into it,
            // and a turn that committed nothing hands over `null`.
            partial_results,
            Vec::new(),
            None,
        )
        .await
    }

    /// Settles a turn whose drive returned an error: the terminal record is the only
    /// thing that separates "failed" from "hung" for a client, so it is written here
    /// rather than left to startup recovery. Best effort — when the store is what
    /// failed there is nothing left to write, and the original error still travels.
    ///
    /// A prompt that no longer fits the window is settled by [`TurnSession::finish_context_overflow`]
    /// rather than as a bare `failed` (R3-5). The same terminal code has two ways to be
    /// reached — the endpoint's last rejection exhausting the bounded recovery, and this
    /// pre-send refusal — and they used to deliver differently: the first handed over
    /// `partialResultsRef` + `pendingItems`, the second handed over nothing. A long task
    /// whose tools have already written files then ended with no entry point into them.
    /// The terminal state and the reason code are unchanged (`failed` /
    /// `context_overflow_unrecoverable`), and `run_turn` still returns the error: what
    /// changed is only that the settlement now names what the turn committed and what is
    /// still open.
    pub(super) async fn settle_failed(&mut self, error: &LoopError) -> Option<TurnReport> {
        self.pending_delivery = None;
        self.pending_delivery_put = None;
        if self.terminal_sealed {
            // The append may have succeeded. Only settlement recovery may take over.
            return None;
        }
        match error {
            LoopError::ContextOverflow(detail) | LoopError::ContextOverflowRecovery(detail) => {
                self.finish_context_overflow(detail.clone()).await.ok()
            }
            _ => self.finish_failed(vec![error.as_reason_code()]).await.ok(),
        }
    }

    /// The bare failure terminal.
    ///
    /// It points at whatever this turn committed, for the same reason the cancel, budget
    /// and `verification_failed` settlements do: the contract allows `partialResultsRef` to
    /// be null **only for a turn with no progress**, and a request that broke after a tool
    /// had already written a file is a turn with progress. `None` stays the answer when
    /// nothing was committed (`partial_results` returns it for an empty ledger), so the
    /// no-progress case is unchanged.
    pub(super) async fn finish_failed(
        &mut self,
        codes: Vec<ReasonCode>,
    ) -> Result<TurnReport, LoopError> {
        self.finish_failed_with(codes, Vec::new()).await
    }

    /// [`TurnSession::finish_failed`], with the items this turn leaves open.
    ///
    /// The pending list is not decoration: `contracts/turn-lifecycle.md` §3.2 requires a
    /// length-exhausted turn to name what is unresolved, and a terminal whose
    /// `pendingItems` is empty claims there is nothing left to say.
    async fn finish_failed_with(
        &mut self,
        codes: Vec<ReasonCode>,
        pending_items: Vec<String>,
    ) -> Result<TurnReport, LoopError> {
        let (partial_results_ref, _digest) = self.partial_results()?;
        self.finish_terminal(
            TerminalState::Failed,
            codes,
            Quiescence {
                cancel_requested: self.cancelled(),
                logical_result_settled: true,
                execution_quiescent: self.execution_quiescent,
                side_effect_unknown: self.side_effect_unknown,
            },
            None,
            self.finalization_attempts,
            partial_results_ref,
            pending_items,
            None,
        )
        .await
    }

    /// The terminal for a turn that hit the output limit and could not finish recovering.
    ///
    /// `contracts/turn-lifecycle.md` §3.2 (降级仍失败时的诚实收口) asks for three things,
    /// and this is all three:
    ///
    /// 1. the terminal stays `failed` with `length_limit_exhausted` — the codes are the
    ///    ones `finalize_length` built, unchanged;
    /// 2. what the turn did produce is handed over: the truncated body (plus whatever the
    ///    bounded continuations added) is **delivered as a draft**, `partial: true`, exactly
    ///    the way a budget wrap-up hands over the answer it managed to get. The body that
    ///    exists and the rest of the body that does not are two facts, and the delivery
    ///    and its pending item state them separately;
    /// 3. the pending item names the operative paths out (raise the output budget, turn
    ///    thinking off, use a model with a bigger output window).
    ///
    /// Before this, the whole body was discarded: the store held the model message, the
    /// user got "this round did not work", and nothing anywhere said a half answer existed.
    pub(super) async fn finish_length_exhausted(
        &mut self,
        codes: Vec<ReasonCode>,
        partial: Option<String>,
    ) -> Result<TurnReport, LoopError> {
        let body = partial.filter(|text| !text.trim().is_empty());
        let pending = vec![match &body {
            Some(_) => LENGTH_CUT_OFF_PENDING,
            None => LENGTH_NO_BODY_PENDING,
        }
        .to_string()];
        match body {
            Some(text) => {
                self.last_answer = text.clone();
                // Nothing verified it and it stops in the middle: a draft, labelled.
                self.prepare_delivery(&text, false, pending.clone())?;
            }
            None => {
                // A delivery with no words in it says nothing a reader can use, and the
                // budget path already settles that shape this way (`NO_ANSWER_PENDING`
                // travels on the terminal instead).
            }
        }
        self.finish_failed_with(codes, pending).await
    }

    /// A per-request ceiling stopped the turn, and the artifacts it already wrote still
    /// get their own verdict (W8-BUDGET ②).
    ///
    /// The sample this exists for (`evidence/45/H0-D-REAL-DOCS-DATA` §4.2, `t05-table`):
    /// the last model request exceeded this build's 120 s per-request cap and was
    /// abandoned, the turn settled `failed·provider_error`, and the external verifier
    /// graded the very same artifacts **green**. The product's own record said
    /// `verificationId: null` — the loop never ran the declared verification on that path,
    /// so the only thing its record said about the work was "failed". Two facts were
    /// flattened into one.
    ///
    /// Three rules keep them apart, and none of them is a new vocabulary:
    ///
    /// * the terminal stays `failed` with the **registered** code `provider_error`. It is
    ///   not turned into `completed` (the model never delivered, and the plan's ruling is
    ///   that delivery status and verification status are separate badges, not a fifth
    ///   state), and it is not given a new code: the reason-code registry is closed, and a
    ///   code an existing consumer does not know reads as *status unknown* — a worse
    ///   answer than a `provider_error` whose detail names the ceiling and the verdict;
    /// * the detail says which ceiling fired **and** what the verifier returned, so
    ///   "one request was too slow" cannot be read as "the work failed";
    /// * the verdict is recorded where every other verdict is: `verificationId`, the
    ///   `verification_evidence` event, and `TurnReport::verification_verdict`.
    ///
    /// The verifier is not asked when the turn cannot honestly be judged: a cancelled
    /// turn, or one whose workspace holds an unresolved side effect, is exactly the state
    /// that must not be treated as evidence (same guards as `budget_terminal`).
    pub(super) async fn finish_request_cap(
        &mut self,
        code: &'static str,
        detail: String,
    ) -> Result<TurnReport, LoopError> {
        let spec = match self.request.verification.clone() {
            Some(spec) if !self.cancelled() && !self.side_effect_unknown => Some(spec),
            _ => None,
        };
        let Some(spec) = spec else {
            let note = bounded(
                &format!(
                    "{detail}; the artifacts were not verified — {}",
                    if self.cancelled() {
                        "the turn was cancelled, and a workspace a cancel left behind is not evidence"
                    } else if self.side_effect_unknown {
                        "an external side effect of this turn is unresolved, so the workspace \
                         is not evidence of what it holds"
                    } else {
                        "this submission declared no verification"
                    }
                ),
                REASON_DETAIL_LIMIT,
            );
            return self
                .finish_failed(vec![ReasonCode::new(code, Some(&note))])
                .await;
        };
        let note = match self.verify_and_record(spec).await? {
            VerificationAttempt::Cancelled => return self.cancel_terminal().await,
            VerificationAttempt::Verdict {
                verdict: Verdict::Verified,
                result_ref,
                ..
            } => format!(
                "{detail}; this is a per-request transport bound and not a verdict on the \
                 work: the artifacts as they stood passed the independent verification {} \
                 (separate process, result blob:{}), so the work is verified even though the \
                 request that would have reported it timed out",
                self.verification_id, result_ref.digest
            ),
            VerificationAttempt::Verdict {
                verdict,
                result_ref,
                ..
            } => format!(
                "{detail}; this is a per-request transport bound and not a verdict on the \
                 work: the independent verification {} ran on the artifacts as they stood \
                 and returned {:?} (result blob:{})",
                self.verification_id, verdict, result_ref.digest
            ),
            VerificationAttempt::NotAuthorized(reason) => {
                let note = bounded(
                    &format!("{detail}; {}", unapproved_supplement_detail(&reason)),
                    REASON_DETAIL_LIMIT,
                );
                return self
                    .finish_failed(vec![ReasonCode::new(code, Some(&note))])
                    .await;
            }
            VerificationAttempt::Unavailable(error) => format!(
                "{detail}; the independent verification {} could not run, so no verdict \
                 exists: {}",
                self.verification_id, error
            ),
        };
        let note = bounded(&note, REASON_DETAIL_LIMIT);
        self.finish_failed_after_verification(vec![ReasonCode::new(code, Some(&note))])
            .await
    }

    /// Whether a provider failure is a transport break (a header-stage send failure or
    /// transport-class failure) rather than a verdict on the request itself.
    fn provider_transport_failure(error: &ProviderError) -> bool {
        matches!(error.class, ProviderErrorClass::Transport)
            || (error.class == ProviderErrorClass::Internal
                && error.stage == Some(ProviderErrorStage::Header))
    }

    /// Whether a stored verification record is independent evidence rather than a
    /// self-report wearing a Verified verdict.
    fn verification_result_is_trusted(&self, result_ref: &pet_kernel::BlobRef) -> bool {
        let Ok(bytes) = self.store().get_blob(&result_ref.digest) else {
            return false;
        };
        let Ok(result) = serde_json::from_slice::<Value>(&bytes) else {
            return false;
        };
        if result
            .get("selfReportUsedAsEvidence")
            .and_then(Value::as_bool)
            != Some(false)
        {
            return false;
        }
        let independent =
            |name: &str| matches!(name, "separate_process" | "separate_host" | "human");
        let verifier_ok = result
            .pointer("/verifier/independence")
            .and_then(Value::as_str)
            .is_some_and(independent);
        let evidence_ok = result
            .get("evidence")
            .and_then(Value::as_array)
            .is_some_and(|items| {
                items.iter().any(|evidence| {
                    let kind = evidence.get("kind").and_then(Value::as_str);
                    let independence = evidence.get("independence").and_then(Value::as_str);
                    // V7: human_attestation requires independence=human; machine
                    // independence cannot stand in for a human attestation. The other
                    // contract evidence kinds accept any independent verifier.
                    let kind_independence_ok = match kind {
                        Some("human_attestation") => independence == Some("human"),
                        Some(
                            "command_output"
                            | "exit_code"
                            | "test_report"
                            | "file_state"
                            | "file_digest"
                            | "process_state"
                            | "environment_snapshot",
                        ) => independence.is_some_and(independent),
                        _ => false,
                    };
                    kind_independence_ok
                        && matches!(
                            evidence.get("confirms").and_then(Value::as_str),
                            Some("pass" | "match" | "present")
                        )
                })
            });
        verifier_ok && evidence_ok
    }

    /// Settles a turn whose last model request died with a provider transport error.
    ///
    /// The real run-04 shape: the work on disk already satisfied every criterion, but the
    /// next POST failed at the header stage before the model could answer. Replaying that
    /// POST risks double billing, so nothing is retried. When the submission declared an
    /// explicit command verification, the same independent verifier gets one chance on the
    /// artifacts as they stand. A verified result completes the turn with an explicit local
    /// settlement note as the durable answer (it states that the model connection was
    /// interrupted and that the independent verification confirmed the delivery, and never
    /// pretends the model wrote it). Any other outcome — failed, inconclusive, a timeout,
    /// an untrusted/self-reported record, or a verifier that could not run — keeps
    /// `provider_error` and leaves the turn failed. No criterion, artifacts-only mode and
    /// model-authored scripts are not equivalent criteria and are left on the plain failure
    /// path.
    pub(super) async fn finish_provider_transport_failure(
        &mut self,
        error: &ProviderError,
    ) -> Result<TurnReport, LoopError> {
        let reason = request_failure_reason(error);
        if !Self::provider_transport_failure(error) {
            return self.finish_failed(vec![reason]).await;
        }
        self.settle_interrupted_request(reason).await
    }

    pub(super) async fn settle_interrupted_request(
        &mut self,
        reason: ReasonCode,
    ) -> Result<TurnReport, LoopError> {
        let provider_detail = reason.detail.as_deref().unwrap_or_default();
        let code = &reason.code;
        if self.cancelled() {
            return self.cancel_terminal().await;
        }
        let spec = self.request.verification.clone().filter(|spec| {
            !spec.is_artifacts() && !spec.command.is_empty() && !self.side_effect_unknown
        });
        let Some(spec) = spec else {
            return self.finish_failed(vec![reason]).await;
        };
        match self.verify_and_record(spec).await? {
            VerificationAttempt::Cancelled => self.cancel_terminal().await,
            VerificationAttempt::Verdict {
                verdict,
                result_ref,
                independence,
            } => {
                let trusted = verdict == Verdict::Verified
                    && matches!(
                        independence,
                        VerifierIndependence::SeparateProcess
                            | VerifierIndependence::SeparateHost
                            | VerifierIndependence::Human
                    )
                    && self.verification_result_is_trusted(&result_ref);
                if trusted {
                    let answer = format!(
                        "The turn did not receive a model answer: the model connection was \
                         interrupted ({provider_detail}). The artifacts on disk were checked by \
                         the independent verification {} after that interruption, and it passed \
                         (separate process, result blob:{}). This delivery is confirmed by that \
                         independent verification. This text is a local settlement note written \
                         by the harness, not an answer written by the model.",
                        self.verification_id, result_ref.digest
                    );
                    let note = bounded(
                        &format!(
                            "{provider_detail}; the model connection was interrupted, and the \
                             independent verification {} ran on the artifacts as they stood and \
                             returned Verified (separate process, result blob:{}); the turn \
                             completes on that verdict with a local settlement note as its \
                             durable answer, and no further model request was made",
                            self.verification_id, result_ref.digest
                        ),
                        REASON_DETAIL_LIMIT,
                    );
                    self.last_answer = answer.clone();
                    self.prepare_delivery(&answer, true, Vec::new())?;
                    return self
                        .finish_terminal(
                            TerminalState::Completed,
                            vec![ReasonCode::new("completed_verified", Some(&note))],
                            Quiescence {
                                cancel_requested: false,
                                logical_result_settled: true,
                                execution_quiescent: self.execution_quiescent,
                                side_effect_unknown: self.side_effect_unknown,
                            },
                            Some(self.verification_id.clone()),
                            self.finalization_attempts,
                            None,
                            Vec::new(),
                            None,
                        )
                        .await;
                }
                let why = if verdict == Verdict::Verified {
                    self.last_verdict = Some(Verdict::Failed);
                    "the independent verification record was not trusted (expected a \
                     separate-process verification record with confirming evidence and no \
                     self-report), so its Verified claim was rejected"
                        .to_string()
                } else {
                    format!(
                        "the independent verification {} ran on the artifacts as they stood \
                         and returned {verdict:?} (result blob:{})",
                        self.verification_id, result_ref.digest
                    )
                };
                let note = bounded(
                    &format!(
                        "{provider_detail}; {why}; the {code} stands and the turn \
                         stays failed"
                    ),
                    REASON_DETAIL_LIMIT,
                );
                self.finish_failed_after_verification(vec![ReasonCode::new(code, Some(&note))])
                    .await
            }
            VerificationAttempt::NotAuthorized(reason) => {
                let note = bounded(
                    &format!(
                        "{provider_detail}; {}; the {code} stands and the turn stays failed",
                        unapproved_supplement_detail(&reason)
                    ),
                    REASON_DETAIL_LIMIT,
                );
                self.finish_failed(vec![ReasonCode::new(code.as_str(), Some(&note))])
                    .await
            }
            VerificationAttempt::Unavailable(error) => {
                let note = bounded(
                    &format!(
                        "{provider_detail}; the independent verification {} could not run, so \
                         no verdict exists and the {code} stands: {error}",
                        self.verification_id
                    ),
                    REASON_DETAIL_LIMIT,
                );
                self.finish_failed_after_verification(vec![ReasonCode::new(code, Some(&note))])
                    .await
            }
        }
    }

    /// A failure terminal that names the verification which never passed.
    ///
    /// `finish_failed` leaves `verificationId` empty because most failures never ran
    /// one. This one did — several times — so the terminal points at the last attempt,
    /// the same id its reason detail and any delivery carry. A reader can then go from
    /// the terminal to the evidence blob without searching the log for the newest
    /// `verification_evidence`.
    ///
    /// It carries the turn's committed operations for the same reason a cancel and a
    /// budget terminal do: a criterion that did not pass is a verdict on the work, not a
    /// statement that the work does not exist. A turn that wrote a file and then failed
    /// the check used to settle with `partialResultsRef: null`, which the contract allows
    /// only for a turn with no progress at all — so the file it had already changed had no
    /// entry point in the record (W57).
    async fn finish_failed_after_verification(
        &mut self,
        codes: Vec<ReasonCode>,
    ) -> Result<TurnReport, LoopError> {
        let (partial_results_ref, _digest) = self.partial_results()?;
        self.finish_terminal(
            TerminalState::Failed,
            codes,
            Quiescence {
                cancel_requested: self.cancelled(),
                logical_result_settled: true,
                execution_quiescent: self.execution_quiescent,
                side_effect_unknown: self.side_effect_unknown,
            },
            Some(self.verification_id.clone()),
            self.finalization_attempts,
            partial_results_ref,
            Vec::new(),
            None,
        )
        .await
    }

    /// What the terminal detail says when a shape ceiling stopped the turn.
    ///
    /// Names the dimension that fired and the numbers behind it, because "no progress" on
    /// its own reads as a verdict on the work rather than a statement about the shape of
    /// the loop — the user's next move (ask differently, give it a narrower job) depends on
    /// knowing which of the three it was.
    pub(super) fn progress_detail(&self) -> String {
        let reading = self.progress.reading();
        let limits = self.progress.limits();
        let mut what = vec![format!(
            "{} consecutive steps without new evidence (ceiling {})",
            reading.stall_steps, limits.max_stall_steps
        )];
        if reading.max_repeats > 1 {
            what.push(format!(
                "the same tool call with the same arguments was repeated {} times (ceiling {})",
                reading.max_repeats, limits.max_repeats
            ));
        }
        if reading.max_consecutive_failures > 1 {
            let classes: Vec<String> = reading
                .failures_by_class
                .iter()
                .map(|(class, streak)| format!("{}×{}", class.as_str(), streak))
                .collect();
            what.push(format!(
                "failures in a row (ceiling {}): {}",
                limits.max_consecutive_failures,
                classes.join(", ")
            ));
        }
        let history = self.progress.history_summary();
        if !history.is_empty() {
            what.push(format!("history: {history}"));
        }
        what.join("; ")
    }

    /// A budget trigger, decided by the verification when the turn declared one.
    ///
    /// The failure this exists for: 72 successful tool calls, three criteria that
    /// would have passed, and 426 039 tokens over a 400 000 budget one step before the
    /// next request. The turn ended `budget_exhausted` with `verificationId=null` — a
    /// finished artifact reported as a casualty. Exhausting a resource is a fact about
    /// the turn, not a verdict on the work, so the turn stops asking the model and asks
    /// the independent verifier exactly once instead. The model still never approves
    /// itself: only a separate process's verdict can complete the turn.
    pub(super) async fn budget_terminal(
        &mut self,
        token_ceiling: Option<u64>,
        code: &'static str,
        detail: String,
    ) -> Result<TurnReport, LoopError> {
        // Written first, and kept either way: a turn must not be able to hide that it
        // ran out, or by how much, by finishing.
        let snapshot = self.budget_snapshot(token_ceiling, code, &detail)?;
        // One non-blocking child/merge closure before the answer or the verdict: a ready
        // merge can land under the independent verification, and a result still unshown or
        // unmerged stays an explicit pending/partial fact on the delivery.
        let mut attempted_merges = self.budget_child_close().await?;
        self.reconcile_budget_candidate_steering().await?;
        // The delivery is asked for *before* the verdict, because the two answer
        // different questions: the verifier judges the files, and this turn still has
        // to say something the user can read. A turn that used every request on tool
        // calls has done the work and given no answer.
        let wrap_up_note = self.budget_wrap_up_note(&mut attempted_merges).await?;
        if self.cancelled() {
            // The cancel landed during the wrap-up request. Nothing may follow it — no
            // verification command, no completion — so the turn settles the way every
            // cancelled turn does.
            return self.cancel_terminal().await;
        }
        self.verify_at_budget_stop(code, &format!("{detail}{wrap_up_note}"), Some(snapshot))
            .await
    }

    async fn budget_wrap_up_note(
        &mut self,
        attempted_merges: &mut std::collections::HashSet<String>,
    ) -> Result<String, LoopError> {
        let wrapped_up = match self.wrap_up_answer().await {
            Ok(answer) => answer.is_some(),
            Err(LoopError::ContextOverflow(_) | LoopError::ContextOverflowRecovery(_)) => {
                return Ok("; wrap-up not sent: no room in the context window".to_string());
            }
            Err(error) => return Err(error),
        };
        if self.wrap_up_attempted {
            self.reconcile_after_wrap_up(attempted_merges).await?;
        }
        // X15: the wrap-up is a request that is paid for, so the total it brought the turn
        // to is stated beside the ceiling — one number for the budget, one for the bill.
        let billed = match self.runner.request_limit() {
            Some(limit) => format!(
                " ({} model requests in total against a {limit} request budget)",
                self.model_calls
            ),
            None => format!(" ({} model requests in total)", self.model_calls),
        };
        let wrap_up_note = if self.wrap_up_attempted {
            if wrapped_up {
                format!(
                    "; one wrap-up request without tools \
                     produced the answer the turn had not given{billed}"
                )
            } else {
                format!(
                    "; one wrap-up request without tools \
                     was made after the trigger and the model still said nothing the user can \
                     read{billed}"
                )
            }
        } else {
            "; no further model request was made".to_string()
        };
        Ok(wrap_up_note)
    }

    /// The shared pool's refusal, closed by the budget-stop rule.
    ///
    /// A pool refusal proves one thing — no further model request may be made — and says
    /// nothing about the work already on disk. So the turn stops asking the model and asks
    /// its own criterion once instead: a declared `VerifySpec` runs, and only a pass may
    /// `complete`.
    ///
    /// When an explicit request ceiling was stated and the shared pool is truly exhausted,
    /// the refusal is a budget stop like any other: the refusal's [`ParentBudgetFacts`]
    /// build a real `budget_snapshot` and the terminal is `budget_exhausted` with
    /// `budget_user_limit` (the explicit request-ceiling code). A pool refusal with no
    /// explicit ceiling (an unbounded pool never refuses) or an accounting overflow keeps
    /// the old `failed · budget_parent_exhausted` answer with no snapshot. In every case the
    /// user's answer, if the turn has one, is delivered as a draft by
    /// [`TurnSession::finish_budget_stop`].
    ///
    /// `progress` carries the shape ceiling that had already fired (its code and the
    /// bounded observation that explains it), on the one path where a checkpoint was asked
    /// *because of* that ceiling and the pool refused it. Both facts go into the same
    /// detail with a budget each, so neither can cut the other off: "the task is stuck" and
    /// "the budget is spent" have different next steps, and a reader needs both.
    ///
    /// [`ParentBudgetFacts`]: pet_kernel::ports::ParentBudgetFacts
    pub(super) async fn finish_parent_budget_refusal(
        &mut self,
        error: ProviderError,
        progress: Option<(&str, String)>,
    ) -> Result<TurnReport, LoopError> {
        let reason = request_failure_reason(&error);
        let pool_detail = bounded(
            reason.detail.as_deref().unwrap_or(&error.message),
            REASON_DETAIL_LIMIT / 4,
        );
        let explicit_pool = error
            .parent_budget
            .as_ref()
            .filter(|facts| facts.explicit_request_budget() && facts.exhausted());
        let code = if explicit_pool.is_some() {
            "budget_user_limit".to_string()
        } else {
            reason.code.clone()
        };
        let mut detail = if let Some((shape_code, shape)) = progress.as_ref() {
            format!(
                "the turn's progress ceiling had also fired ({shape_code}): {}; {pool_detail}; no further work request was made",
                bounded(shape, REASON_DETAIL_LIMIT / 4)
            )
        } else {
            format!("{pool_detail}; no further work request was made")
        };
        if let Some(facts) = explicit_pool {
            detail = format!(
                "{detail}; shared task budget exhausted: {}",
                parent_pool_facts_summary(facts)
            );
        }
        // Contract §8.2: the budget snapshot is written at the trigger, before wrap-up.
        let snapshot = match explicit_pool {
            Some(facts) => Some(self.budget_snapshot_with_parent(
                self.runner.config.budget.token_ceiling(),
                &code,
                &detail,
                Some(facts),
            )?),
            None => None,
        };
        // The shared work pool is a *work* ceiling, not a delivery ceiling: the pool keeps
        // one parent wrap-up slot (see `BudgetPool::charge_parent_wrap_up`). A turn that spent
        // its last work request on tools still owes the user an answer, so ask once with
        // tools withheld before settling. Without this the refusal moved straight to failure
        // and left a finished workspace with no final words.
        let mut attempted_merges = self.budget_child_close().await?;
        self.reconcile_budget_candidate_steering().await?;
        let wrap_up_note = self.budget_wrap_up_note(&mut attempted_merges).await?;
        if self.cancelled() {
            return self.cancel_terminal().await;
        }
        detail.push_str(&wrap_up_note);
        self.verify_at_budget_stop(&code, &detail, snapshot).await
    }

    async fn verify_at_budget_stop(
        &mut self,
        code: &str,
        detail: &str,
        snapshot: Option<pet_store::BlobPut>,
    ) -> Result<TurnReport, LoopError> {
        if self.cancelled() {
            return self.cancel_terminal().await;
        }
        let Some(spec) = self
            .request
            .verification
            .clone()
            .filter(|_| !self.side_effect_unknown)
        else {
            return self.finish_budget_stop(code, detail, None, snapshot).await;
        };
        let artifacts_mode = spec.is_artifacts();
        let snapshot_note = snapshot.as_ref().map_or_else(String::new, |put| {
            format!("; budget snapshot blob:{}", put.reference().digest)
        });
        match self.verify_and_record(spec).await? {
            VerificationAttempt::Cancelled => return self.cancel_terminal().await,
            VerificationAttempt::Verdict {
                verdict: Verdict::Verified,
                result_ref,
                ..
            } => {
                let answer = self.last_answer.clone();
                // Verified work with nothing to say is not a normal finish
                // (`contracts/budget.md` §1.5 keeps `completed` when the verification
                // passed; `contracts/turn-lifecycle.md` §1 makes the empty delivery a
                // `partial` one with its pending item named). The alternative — a
                // `completed_verified` whose body is "" — is a turn the user cannot
                // read a word of.
                let missing_answer = answer.trim().is_empty();
                let note = bounded(
                    &format!(
                        "{code} triggered at {detail}; the artifacts as they \
                         stood passed the independent verification {} (separate process, \
                         result blob:{}) after the budget was exhausted, so the turn \
                         completes on that verdict and not on the model's word{snapshot_note}{}{}",
                        self.verification_id,
                        result_ref.digest,
                        if artifacts_mode {
                            format!("; {}", pet_kernel::ARTIFACT_SCOPE_NOTE)
                        } else {
                            String::new()
                        },
                        if missing_answer {
                            format!(
                                "; no user-visible answer: the turn stopped at its budget \
                                 before the model produced answer text, so the delivery is \
                                 marked partial and names that as its pending item{}",
                                if self.wrap_up_attempted {
                                    " (a wrap-up request was made and produced none)"
                                } else {
                                    ""
                                }
                            )
                        } else {
                            String::new()
                        }
                    ),
                    REASON_DETAIL_LIMIT,
                );
                self.prepare_delivery(
                    &answer,
                    true,
                    if missing_answer {
                        vec![NO_ANSWER_PENDING.to_string()]
                    } else {
                        Vec::new()
                    },
                )?;
                self.finish_terminal(
                    TerminalState::Completed,
                    vec![ReasonCode::new("completed_verified", Some(&note))],
                    Quiescence {
                        cancel_requested: false,
                        logical_result_settled: true,
                        execution_quiescent: self.execution_quiescent,
                        side_effect_unknown: self.side_effect_unknown,
                    },
                    Some(self.verification_id.clone()),
                    self.finalization_attempts,
                    None,
                    Vec::new(),
                    snapshot,
                )
                .await
            }
            VerificationAttempt::Verdict {
                verdict,
                result_ref,
                ..
            } => {
                let note = format!(
                    "{detail}; the independent verification \
                     {} ran on the artifacts as they stood and returned {verdict:?} (result \
                     blob:{}){snapshot_note}",
                    self.verification_id, result_ref.digest
                );
                if self.verification_supplemented && verdict == Verdict::Failed {
                    let detail =
                        self.verification_failure_detail(verdict, &result_ref, Some(note.as_str()));
                    self.prepare_delivery(
                        &self.last_answer.clone(),
                        false,
                        vec![FAILED_DRAFT_PENDING.to_string()],
                    )?;
                    self.finish_failed_after_verification(vec![ReasonCode::new(
                        "verification_failed",
                        Some(&detail),
                    )])
                    .await
                } else {
                    self.finish_budget_stop(
                        code,
                        &note,
                        Some(self.verification_id.clone()),
                        snapshot,
                    )
                    .await
                }
            }
            VerificationAttempt::NotAuthorized(reason) => {
                // Refusal is not an unavailable/inconclusive verifier verdict. Keep the
                // original budget code, state and snapshot; run no child and mint no
                // verificationId (rollback already cleared request.verification).
                let note = bounded(
                    &format!("{}; {detail}", unapproved_supplement_detail(&reason)),
                    REASON_DETAIL_LIMIT,
                );
                self.finish_budget_stop(code, &note, None, snapshot).await
            }
            VerificationAttempt::Unavailable(error) => {
                let note = format!(
                    "{detail}; the independent verification {} \
                     could not run, so no verdict exists: {}",
                    self.verification_id, error
                );
                self.finish_budget_stop(code, &note, Some(self.verification_id.clone()), snapshot)
                    .await
            }
        }
    }

    /// The budget terminal itself. `verification_id` is set when a verification was
    /// attempted after the trigger, so a reader can see the verdict that did *not*
    /// rescue the turn instead of an unexplained `null`.
    ///
    /// The snapshot is passed in rather than derived here: the trigger fired at a
    /// moment, and a snapshot re-derived after a two-minute verification would describe
    /// a different moment than the one the terminal is about.
    ///
    /// Three records come out of here, and they are three different facts (D4.5-A4):
    ///
    /// * `budgetSnapshotRef` — the trigger, its numbers and the usage behind them;
    /// * `partialResultsRef` — the facts this turn committed, exactly as a cancelled
    ///   turn's partial results are built. It used to hold the snapshot, which the
    ///   contract defines as verified partial *results*: a reader could not tell a
    ///   resource reading from work that survived;
    /// * the delivery — the answer if the wrap-up produced one (marked a draft, since
    ///   nothing verified it), or an empty one whose `pendingItems` name the missing
    ///   answer. A turn that says only "the budget ran out" has told the user nothing
    ///   about what they did not get.
    async fn finish_budget_stop(
        &mut self,
        code: &str,
        detail: &str,
        verification_id: Option<String>,
        snapshot: Option<pet_store::BlobPut>,
    ) -> Result<TurnReport, LoopError> {
        let state = if snapshot.is_some() {
            TerminalState::BudgetExhausted
        } else {
            // A shared-pool refusal without an explicit request ceiling (or an accounting
            // overflow) has its own registered failed reason and no budget reading to claim.
            TerminalState::Failed
        };
        let answer = self.last_answer.clone();
        let has_answer = !answer.trim().is_empty();
        let missing = match (has_answer, verification_id.is_some()) {
            // A verification ran (that is what the id means) and did not rescue the turn:
            // say that instead of claiming nothing checked the work.
            (true, false) => BUDGET_DRAFT_PENDING,
            (true, true) => BUDGET_DRAFT_UNCONFIRMED,
            (false, false) => NO_ANSWER_AT_BUDGET,
            (false, true) => NO_ANSWER_AT_BUDGET_UNCONFIRMED,
        };
        self.prepare_delivery(&answer, false, vec![missing.to_string()])?;
        let (partial_results_ref, _) = self.partial_results()?;
        self.finish_terminal(
            state,
            vec![ReasonCode::new(
                code,
                Some(&bounded(detail, REASON_DETAIL_LIMIT)),
            )],
            Quiescence {
                cancel_requested: self.cancelled(),
                logical_result_settled: true,
                execution_quiescent: self.execution_quiescent,
                side_effect_unknown: self.side_effect_unknown,
            },
            verification_id,
            self.finalization_attempts,
            partial_results_ref,
            vec![missing.to_string()],
            snapshot,
        )
        .await
    }

    /// The partial results a terminal points at, and the digest a record states.
    ///
    /// The operation ledger feeds [`partial_results_record_owned`], which is also what the
    /// recovery settlement calls — with facts read back out of durable rows instead of
    /// out of memory, because the process that held the ledger is the one that died. One
    /// builder, so a reader comparing a cancelled, budget-exhausted, failed or recovered
    /// turn is comparing the same kind of list under the same digest.
    ///
    /// The claim comes back with the bytes: the terminal (or the cancel resolution) is the
    /// record that names the digest, so the caller passes it on and adopts it there.
    fn partial_results(&self) -> Result<(Option<pet_store::BlobPut>, String), LoopError> {
        // The operation ledger, and never the turn's narrative list: a fact has to be a
        // record a reader can recompute, or comparing two terminals compares two
        // different things (W57).
        partial_results_record_owned(self.store(), &self.turn_id, &self.operations.facts())
    }

    /// The snapshot a budget terminal points at: which dimension fired, on what
    /// numbers, and the usage that led there. A recomputable projection, not a private
    /// counter.
    ///
    /// It says what it is. `recordKind` is the same field the turn-lifecycle record
    /// branch keys on, so a blob a terminal names as its budget snapshot cannot be read
    /// as a result blob by anything that knows the contract.
    fn budget_snapshot(
        &self,
        token_ceiling: Option<u64>,
        code: &str,
        detail: &str,
    ) -> Result<pet_store::BlobPut, LoopError> {
        self.budget_snapshot_with_parent(token_ceiling, code, detail, None)
    }

    /// The same snapshot, with the shared parent pool's reading when the trigger was a
    /// pool refusal on an explicit request ceiling.
    fn budget_snapshot_with_parent(
        &self,
        token_ceiling: Option<u64>,
        code: &str,
        detail: &str,
        parent_pool: Option<&pet_kernel::ports::ParentBudgetFacts>,
    ) -> Result<pet_store::BlobPut, LoopError> {
        // The dimension the trigger belongs to. Six codes can reach here: the three spend
        // ceilings (`spent_ceiling`) and the three shape ceilings (`contracts/budget.md`
        // §3–§5). The fallback is unreachable — it exists to keep the mapping total rather
        // than to describe a seventh budget.
        let reading = self.progress.reading();
        let shape_limits = self.progress.limits();
        let (dimension, observed, limit, model_requests_used, model_requests_budget) =
            if let Some(facts) = parent_pool {
                let used = facts.work_used();
                (
                    "model_requests",
                    used,
                    facts.work_request_limit.unwrap_or(0),
                    used,
                    facts.work_request_limit,
                )
            } else {
                match code {
                    progress::REASON_STALL => (
                        "effective_progress",
                        reading.stall_steps,
                        shape_limits.max_stall_steps,
                        self.model_calls,
                        self.runner.request_limit(),
                    ),
                    progress::REASON_REPEAT => (
                        "repeat_fingerprint",
                        reading.max_repeats,
                        shape_limits.max_repeats,
                        self.model_calls,
                        self.runner.request_limit(),
                    ),
                    progress::REASON_FAILURES => (
                        "consecutive_failures",
                        reading.max_consecutive_failures,
                        shape_limits.max_consecutive_failures,
                        self.model_calls,
                        self.runner.request_limit(),
                    ),
                    "budget_wall_clock" => (
                        "wall_clock",
                        self.elapsed_without_approvals().as_millis() as u64,
                        self.runner
                            .config
                            .wall_clock_limit_ms()
                            .expect("wall clock trigger requires a limit"),
                        self.model_calls,
                        self.runner.request_limit(),
                    ),
                    "budget_user_limit" => {
                        (
                            "model_requests",
                            self.model_calls,
                            self.runner.config.budget.max_model_requests.expect(
                                "request-ceiling trigger requires an explicit request ceiling",
                            ),
                            self.model_calls,
                            self.runner.request_limit(),
                        )
                    }
                    _ => (
                        "tokens",
                        self.tokens_spent(),
                        token_ceiling.expect("token trigger requires an explicit token ceiling"),
                        self.model_calls,
                        self.runner.request_limit(),
                    ),
                }
            };
        let snapshot = json!({
            "recordKind": "budget_snapshot",
            "schemaVersion": "g1-turn-lifecycle-v1",
            "recordId": format!("budget:{}", self.turn_suffix),
            "turnId": self.turn_id,
            "recordedAt": now_rfc3339_millis(),
            "identity": serde_json::to_value(&self.identity).unwrap_or(Value::Null),
            // What this build measures, and — with the same weight — what it does not
            // (D4.5-A7). The full eight-dimension `budgetPayload` of `contracts/budget.md`
            // is not produced: cost, a separate user cost budget and tool resources are
            // not metered, and a record that wrote zeros for them would be claiming they
            // were fine. The six that are metered — the three spend ceilings and the three
            // shape ceilings — each carry their reading beside their ceiling.
            "budgetMeasurement": {
                "turnId": self.turn_id,
                "scope": {
                    "meteringSince": self.started_at,
                    "source": "durable_event_projection",
                },
                "trigger": {
                    "code": code,
                    "dimension": dimension,
                    "observed": observed,
                    "limit": limit,
                    "firedAt": now_rfc3339_millis(),
                    "detail": bounded(detail, REASON_DETAIL_LIMIT),
                },
                "measured": {
                    "tokens": {
                        "used": self.tokens_spent(),
                        // What the provider reported, and what was charged on its behalf.
                        // A reader must be able to tell the two apart without the trigger
                        // text.
                        "measured": self.tokens_measured,
                        // The reservation is not a field here: `budgetMeasurement` is a
                        // closed contract object (`turn-lifecycle.schema.json`), and a
                        // refusal is already stated per request by the row's
                        // `missing.reason` (W8-BUDGET ①).
                        "estimated": self.tokens_estimated,
                        // The snapshot schema types `budget` as a number; `0` is the
                        // schema's way of saying no whole-turn token ceiling was stated
                        // (the live reading carries `null` when the caller set none).
                        "budget": token_ceiling.unwrap_or(0),
                        "usageComplete": self.usage_complete(),
                        "missingRequestIds": self.missing_usage_requests(),
                    },
                    "wallClock": {
                        "usedMs": self.elapsed_without_approvals().as_millis() as u64,
                        "budgetMs": self.runner.config.wall_clock_limit_ms(),
                        "approvalWaitMs": self.approval_wait_ms,
                    },
                    "modelRequests": {
                        "used": model_requests_used,
                        "budget": model_requests_budget,
                    },
                    // The three shape ceilings of `contracts/budget.md` §3–§5. Reported
                    // beside the spend ceilings because they are the same kind of fact: a
                    // reading and the ceiling it was compared against, so a reader can
                    // recompute the verdict instead of trusting the trigger text.
                    "effectiveProgress": {
                        "stallSteps": reading.stall_steps,
                        "budget": shape_limits.max_stall_steps,
                        "lastProgressAt": self
                            .last_progress_at
                            .map(|at| pet_kernel::time::format_rfc3339_millis(at as u128)),
                    },
                    "repeatFingerprint": {
                        "maxRepeats": reading.max_repeats,
                        "budget": shape_limits.max_repeats,
                    },
                    "consecutiveFailures": {
                        "max": reading.max_consecutive_failures,
                        "budget": shape_limits.max_consecutive_failures,
                        "byClass": reading
                            .failures_by_class
                            .iter()
                            .map(|(class, streak)| {
                                json!({"class": class.as_str(), "streak": streak})
                            })
                            .collect::<Vec<Value>>(),
                    },
                },
                "notMetered": [
                    {
                        "dimension": "cost",
                        "reason": "no pricing table: cost is unknown, and reporting 0 would make a cost budget untriggerable",
                    },
                    {
                        "dimension": "user_budget",
                        "reason": "token spend is reported under tokens and request count under modelRequests; there is no separate user-stated cost budget",
                    },
                    {
                        "dimension": "tool_resources",
                        "reason": "no in-flight operation count is projected into the budget",
                    },
                ],
                "rounds": self.rounds.max(1),
                "modelCalls": self.model_calls,
                "toolExecutions": self.tool_executions,
            },
        });
        // Owned until the terminal that names it commits: a budget snapshot is written at the
        // trigger, and the wrap-up request and the verification run before that terminal.
        Ok(self.store().put_blob_owned(
            serde_json::to_string_pretty(&snapshot)
                .unwrap_or_default()
                .as_bytes(),
        )?)
    }

    /// What the registered tools say about the end of this turn: `(all_quiet, what they
    /// still owe)`.
    ///
    /// Asked once per turn and remembered. Both readers — the fifth state's eligibility
    /// test and the terminal writer below — must see the same answer: a tool that refused
    /// to stop would otherwise be asked a second time and could report quiet on the retry,
    /// and the terminal would then claim a quiescence this turn does not have.
    /// True when every tool answers "nothing is owed" at turn end, with the answers.
    async fn tool_quiet_at_turn_end(&mut self) -> (bool, Vec<String>) {
        if let Some(facts) = self.turn_end_facts.clone() {
            return facts;
        }
        let mut quiet = true;
        let mut owed = Vec::new();
        for name in self.runner.tools.names() {
            if let Some(tool) = self.runner.tools.get(&name) {
                let pending = tool.on_turn_end(&self.identity).await;
                if !pending.is_empty() {
                    quiet = false;
                    owed.extend(pending);
                }
            }
        }
        let facts = (quiet, owed);
        self.turn_end_facts = Some(facts.clone());
        facts
    }

    #[allow(clippy::too_many_arguments)]
    async fn finish_terminal(
        &mut self,
        state: TerminalState,
        reason_codes: Vec<ReasonCode>,
        quiescence: Quiescence,
        verification_id: Option<String>,
        finalization_attempts: u64,
        // The claims on the bytes this batch names. They end with the append below: the
        // terminal (and the cancel resolution beside it) is what makes those digests readable.
        partial_results: Option<pet_store::BlobPut>,
        pending_items: Vec<String>,
        budget_snapshot: Option<pet_store::BlobPut>,
    ) -> Result<TurnReport, LoopError> {
        let (tools_quiet, tool_pending) = self.tool_quiet_at_turn_end().await;
        if state != TerminalState::Cancelled && self.cancelled() {
            return Box::pin(self.cancel_terminal()).await;
        }
        // P1-11: the first error goes first, and the three closing paths (`finish_failed`,
        // `budget_terminal`, `cancel_terminal`) all pass through here, so they cannot
        // disagree about which entry is the first one. A failing terminal always has a first
        // error: when the turn ends where it broke, the branch's own first code is it.
        if matches!(
            state,
            TerminalState::Failed | TerminalState::BudgetExhausted | TerminalState::Cancelled
        ) {
            if let Some(first) = reason_codes.first() {
                self.failures.note_terminal(first);
            }
        }
        // The order is the meaning: `reasonCodes[0]` is the earliest failure this turn
        // observed, when this state's closed registry admits that code. See
        // `readout::FailureLedger::ordered` for why the array and not a new field.
        let reason_codes = self.failures.ordered(state, reason_codes);
        let mut quiescence = quiescence;
        let mut pending_items = pending_items;
        if self.closing.is_none() {
            let deferred = self.admit_steering(true)?;
            let unresolved = crate::recovery::settle_open_operations(
                self.store(),
                &self.identity,
                self.control.display.as_ref(),
            )?;
            self.closing = Some(ClosingFacts {
                deferred,
                unresolved,
            });
        }
        let facts = self.closing.as_ref().expect("closing facts");
        let deferred_notes: Vec<String> = facts
            .deferred
            .iter()
            .cloned()
            .map(crate::recovery::deferred_steering_note)
            .collect();
        pending_items.extend(deferred_notes.iter().cloned());
        if !deferred_notes.is_empty() {
            if let Some(delivery) = self.pending_delivery.as_mut() {
                for note in &deferred_notes {
                    if !delivery.pending_items.iter().any(|item| item == note) {
                        delivery.pending_items.push(note.clone());
                    }
                }
                delivery.partial = true;
            }
        }
        let unresolved = &facts.unresolved;
        let owner_unconfirmed = state == TerminalState::Cancelled
            && self
                .control
                .cancel
                .reason()
                .as_deref()
                .is_some_and(|reason| !cancel_attribution(reason).2);
        if !tools_quiet || owner_unconfirmed || self.provider_stop_unconfirmed {
            quiescence.execution_quiescent = false;
            self.control.display.owner_stop_unconfirmed(&self.identity);
        }
        pending_items.extend(tool_pending);
        let unclosed_operations = !unresolved.is_empty();
        if unclosed_operations {
            quiescence.execution_quiescent = false;
            quiescence.side_effect_unknown = true;
            pending_items.extend(
                unresolved
                    .iter()
                    .map(|id| format!("{id}: reconcile required")),
            );
        }
        let (state, reason_codes, verification_id) = if unclosed_operations
            && matches!(
                state,
                TerminalState::Completed | TerminalState::DeliveredUnverified
            ) {
            (
                TerminalState::Failed,
                vec![ReasonCode::new(
                    "side_effect_unknown_unresolved",
                    Some("the operation journal did not settle before delivery"),
                )],
                None,
            )
        } else {
            (state, reason_codes, verification_id)
        };
        let mut reason_codes = reason_codes;
        if self.verification_supplemented
            && matches!(
                state,
                TerminalState::Completed | TerminalState::Failed | TerminalState::BudgetExhausted
            )
        {
            if let Some(first) = reason_codes.first_mut() {
                let existing = first.detail.as_deref().unwrap_or("");
                let combined = if existing.is_empty() {
                    SUPPLEMENTED_VERIFICATION_SCOPE_NOTE.to_string()
                } else {
                    format!("{SUPPLEMENTED_VERIFICATION_SCOPE_NOTE}; {existing}")
                };
                first.detail = Some(bounded(&combined, REASON_DETAIL_LIMIT));
            }
        }
        if let Some(note) = self.child_quiescence_pending_note() {
            // A cancelled turn's registry admits `quiescence_pending`; every other state
            // carries the same fact in `pendingItems` (its reason-code set is closed).
            if state == TerminalState::Cancelled
                && !reason_codes
                    .iter()
                    .any(|reason| reason.code == "quiescence_pending")
            {
                reason_codes.push(ReasonCode::new("quiescence_pending", Some(&note)));
            }
            pending_items.push(note.clone());
            if let Some(delivery) = self.pending_delivery.as_mut() {
                if !delivery.pending_items.iter().any(|item| item == &note) {
                    delivery.pending_items.push(note);
                }
                delivery.partial = true;
            }
        }
        let payload = serde_json::to_value(TurnTerminalPayload {
            turn_id: self.turn_id.clone(),
            terminal_state: state,
            reason_codes: reason_codes.clone(),
            // The fifth state's contract is an **explicit** null, and a skipped field is not
            // one: `Option<Option<String>>` writes `null` only for `Some(None)`, while
            // `None` leaves the key out and the write gate then rejects the record because
            // it cannot tell "null" from "forgot to say" (W30-N07 §3 row 2).
            verification_id: match state {
                TerminalState::DeliveredUnverified => Some(None),
                _ => verification_id.clone().map(Some),
            },
            quiescence: Some(quiescence.clone()),
            partial_results_ref: partial_results.as_ref().map(|put| put.reference().clone()),
            budget_snapshot_ref: budget_snapshot.as_ref().map(|put| put.reference().clone()),
            // The turn's own ledger, produced by the same `request_usage` rows the
            // budget and the CLI report already read. A closed set per turn, so a
            // reader (product panel, `usage.query`) never has to reassemble it from a
            // stream that may have aged out.
            usage: Some(TurnUsage {
                requests: self
                    .request_usage
                    .iter()
                    .map(|row| row.to_event_block())
                    .collect(),
                usage_complete: self.usage_complete(),
                missing_request_ids: self.missing_usage_requests(),
            }),
            pending_items,
            finalization_attempts: Some(finalization_attempts),
        })
        .expect("payload serializes");
        let identity = self.identity.clone();
        let mut entries = Vec::with_capacity(2);
        if let Some(delivery) = self.pending_delivery.take() {
            entries.push((
                Category::Delivery,
                identity.clone(),
                serde_json::to_value(delivery).expect("payload serializes"),
            ));
        }
        // Partial text already shown to the user rides the terminal batch in the same
        // transaction: non-served `finishReason` marker, before `TurnTerminal`, never a
        // `Delivery`, never a tool call or a second model request. On Failed/Cancelled only.
        if matches!(state, TerminalState::Cancelled | TerminalState::Failed) {
            if let Some(partial) = self.pending_partial_assistant.clone() {
                entries.push((Category::ModelMessage, identity.clone(), partial));
            }
        }
        entries.push((Category::TurnTerminal, identity.clone(), payload));
        if let Some(mut resolution) = self.pending_cancel_resolution.take() {
            resolution["executionQuiescent"] = json!(quiescence.execution_quiescent);
            resolution["sideEffectUnknown"] = json!(quiescence.side_effect_unknown);
            entries.push((Category::CancelResolution, identity, resolution));
        }
        let entries = self.prepare_events(entries);
        #[cfg(feature = "test-terminal-boundary")]
        if state != TerminalState::Cancelled {
            crate::test_terminal_boundary::reach(&self.identity.session_id);
        }
        use crate::SealDecision;
        let decision = match self.terminal_commit {
            Some(commit) => commit(&self.identity, state, &entries),
            None if state != TerminalState::Cancelled && self.cancelled() => {
                SealDecision::MustCancel
            }
            None => SealDecision::Sealed,
        };
        match decision {
            SealDecision::MustCancel => return Box::pin(self.cancel_terminal()).await,
            SealDecision::NotOwner => {
                return Err(LoopError::Internal(
                    "terminal attempt no longer owns its claim".into(),
                ))
            }
            SealDecision::Sealed => self.terminal_sealed = true,
        }
        let written = self.append_events_published(entries)?;
        self.pending_partial_assistant = None;
        // The terminal batch names the delivery, the partial results and the budget snapshot, so
        // every claim that bridged the writes and this commit is spent — including the delivery's,
        // which lives beside the payload because that is exactly how long it has to last.
        if let Some(delivery) = self.pending_delivery_put.take() {
            delivery.adopt();
        }
        if let Some(partial) = partial_results {
            partial.adopt();
        }
        if let Some(snapshot) = budget_snapshot {
            snapshot.adopt();
        }
        let event = written
            .iter()
            .find(|event| event.category == Category::TurnTerminal)
            .cloned()
            .ok_or_else(|| LoopError::Internal("terminal batch produced no event".into()))?;
        let resolution = written
            .iter()
            .find(|event| event.category == Category::CancelResolution);
        let state_name = match state {
            TerminalState::Completed => "completed",
            TerminalState::Failed => "failed",
            TerminalState::Cancelled => "cancelled",
            TerminalState::BudgetExhausted => "budget_exhausted",
            // The stored name is the enum's own wire name, so a reader cannot see one word
            // here and a different one in the terminal payload (W30-N07).
            TerminalState::DeliveredUnverified => "delivered_unverified",
        };
        self.store()
            .record_turn_terminal(&self.turn_id, state_name, &event.event_id)?;
        Ok(TurnReport {
            turn_id: self.turn_id.clone(),
            terminal_state: state,
            reason_codes,
            terminal_event_id: event.event_id.clone(),
            terminal_sequence: event.sequence,
            terminal_event: event,
            verification_id: verification_id.clone(),
            // The last verdict the turn's verifier actually produced — `verified` for a
            // completion, `failed` for a turn whose attempts never passed, and nothing
            // when no verdict exists (no spec, or a verifier that could not run). A
            // terminal that merely *names* a verification is not evidence of a verdict.
            verification_verdict: self.last_verdict,
            answer: self.last_answer.clone(),
            model_calls: self.model_calls,
            tool_executions: self.tool_executions,
            rounds: self.rounds,
            finalization_attempts,
            tokens_measured: self.tokens_measured,
            tokens_estimated: self.tokens_estimated,
            tokens_reserved: self.tokens_reserved,
            usage_complete: self.usage_complete(),
            usage_missing_requests: self.missing_usage_requests(),
            usage_reserved_requests: self.reserved_usage_requests(),
            request_usage: self.request_usage.clone(),
            finalization_records: self.finalization_refs.clone(),
            cancel_resolution: resolution.map(|event| event.payload.clone()),
            cancel_resolution_event_id: resolution.map(|event| event.event_id.clone()),
            events_written: self.events_written,
            active_ms: self.elapsed_without_approvals().as_millis() as u64,
            execution_quiescent: quiescence.execution_quiescent,
            side_effect_unknown: quiescence.side_effect_unknown,
            exit_code: TurnReport::exit_code_for(state),
            images: self.image_reports(),
        })
    }
}

// ---------------------------------------------------------------------------
// Verification follow-ups
// ---------------------------------------------------------------------------

pub(super) struct ClosingFacts {
    deferred: Vec<String>,
    unresolved: Vec<String>,
}

/// How much of the verifier's finding is handed back to the model, in characters.
///
/// The same 2 KiB the upstream hook allows a blocking reason: enough for the failing
/// paths, the failing checks and their notes, and short enough that the follow-up
/// cannot turn into a second prompt that drowns the task.
const VERIFICATION_FEEDBACK_LIMIT: usize = 2 * 1024;

#[cfg(test)]
mod verification_candidate_tests {
    use super::{
        exec_verification_candidate, host_observations_for_review, record_verification_candidate,
        verification_spec_from_text, VERIFICATION_CANDIDATE_SLOTS,
    };
    use pet_kernel::event::{Outcome, TargetKind, ToolTarget, VersionState};
    use pet_kernel::ports::{ExecShape, PreparedCall, ToolExecution};
    use serde_json::json;

    fn prepared_exec(program: &str, args: &[&str]) -> PreparedCall {
        PreparedCall {
            operation_id: "operation:test".into(),
            tool_name: "exec.run".into(),
            tool_implementation_version: "1".into(),
            arguments: json!({"program": program, "args": args}),
            arguments_digest: "digest".into(),
            target: ToolTarget {
                target_kind: TargetKind::Unknown,
                normalized_target: None,
                version_state: Some(VersionState::Unknown),
                target_version: None,
            },
            observation: None,
            exec: Some(ExecShape {
                dialect: "cmd".into(),
                program: program.into(),
                resolved_executable: Some("C:/Python/python.exe".into()),
                opaque_constructs: Vec::new(),
                cwd: Some("C:/workspace".into()),
            }),
            question: None,
        }
    }

    fn exit_zero() -> ToolExecution {
        let mut execution = ToolExecution::succeeded("exit 0", Vec::new());
        execution.exit_code = Some(0);
        execution
    }

    /// The selector refuses an empty argv word. A candidate whose argv contains one can
    /// never be selected back, so it must not be marked as a verification candidate.
    #[test]
    fn an_empty_argv_word_is_not_marked_a_verification_candidate_because_it_cannot_be_selected() {
        let prepared = prepared_exec(
            "python",
            &["-c", "import sys; assert sys.argv[1] == ''", ""],
        );
        let candidate = exec_verification_candidate(&prepared, &exit_zero(), "C:/workspace");
        assert!(
            candidate.is_none(),
            "an argv word the selector rejects must not become a candidate: {candidate:?}"
        );
    }

    fn candidate_for(args: &[&str]) -> pet_kernel::ports::VerifySpec {
        let prepared = prepared_exec("python", args);
        exec_verification_candidate(&prepared, &exit_zero(), "C:/workspace")
            .expect("exit-zero command produces a candidate")
    }

    fn selection_reply(command: &[String], cwd: &str, expect_exit_code: i64) -> String {
        json!({
            "verification": {
                "command": command,
                "cwd": cwd,
                "expectExitCode": expect_exit_code,
            }
        })
        .to_string()
    }

    /// The flag answers whether this execution entered the bounded selectable pool.
    /// The 33rd distinct zero-exit command is retained by LRU and evicts the oldest entry.
    #[test]
    fn verification_candidate_flag_matches_the_final_selectable_command_set() {
        let mut candidates = Vec::new();
        for index in 1..=VERIFICATION_CANDIDATE_SLOTS {
            let code = format!("print({index})");
            let spec = candidate_for(&["-c", code.as_str()]);
            assert!(record_verification_candidate(
                &mut candidates,
                Some(spec.clone())
            ));
            assert_eq!(candidates.len(), index);
            let reply = selection_reply(&spec.command, "C:/workspace", 0);
            assert!(verification_spec_from_text(&reply, &candidates, "C:/workspace").is_some());
        }

        let thirty_third = candidate_for(&["-c", "print(33)"]);
        assert!(record_verification_candidate(
            &mut candidates,
            Some(thirty_third.clone())
        ));
        assert_eq!(candidates.len(), VERIFICATION_CANDIDATE_SLOTS);
        assert_eq!(candidates.last(), Some(&thirty_third));
        let evicted_reply = selection_reply(
            &candidate_for(&["-c", "print(1)"]).command,
            "C:/workspace",
            0,
        );
        assert!(
            verification_spec_from_text(&evicted_reply, &candidates, "C:/workspace").is_none(),
            "the evicted oldest command is no longer selectable"
        );
        let newest_reply = selection_reply(&thirty_third.command, "C:/workspace", 0);
        assert_eq!(
            verification_spec_from_text(&newest_reply, &candidates, "C:/workspace"),
            Some(thirty_third)
        );
    }

    #[test]
    fn verification_candidates_refresh_recency_on_hit_and_keep_argv_matching_exact() {
        let mut candidates = Vec::new();
        let probes: Vec<_> = (0..VERIFICATION_CANDIDATE_SLOTS)
            .map(|index| candidate_for(&["-c", format!("probe_{index}").as_str()]))
            .collect();
        for spec in &probes {
            assert!(record_verification_candidate(
                &mut candidates,
                Some(spec.clone())
            ));
        }

        let reused = probes[0].clone();
        assert!(record_verification_candidate(
            &mut candidates,
            Some(reused.clone())
        ));
        assert_eq!(candidates.len(), VERIFICATION_CANDIDATE_SLOTS);
        assert_eq!(candidates.last(), Some(&reused));
        assert_eq!(candidates[0], probes[1]);

        let final_verify = candidate_for(&["tools/final_verify.py"]);
        assert!(record_verification_candidate(
            &mut candidates,
            Some(final_verify.clone())
        ));
        assert_eq!(candidates.len(), VERIFICATION_CANDIDATE_SLOTS);
        assert_eq!(candidates[0], probes[2]);
        assert_eq!(candidates[candidates.len() - 2], reused);
        assert_eq!(candidates.last(), Some(&final_verify));

        let evicted_reply = selection_reply(&probes[1].command, "C:/workspace", 0);
        assert!(verification_spec_from_text(&evicted_reply, &candidates, "C:/workspace").is_none());
        assert!(verification_spec_from_text(
            &selection_reply(&final_verify.command, "C:/workspace", 0),
            &candidates,
            "C:/workspace"
        )
        .is_some());
        assert!(
            verification_spec_from_text(
                &selection_reply(&final_verify.command, "C:/other", 0),
                &candidates,
                "C:/workspace"
            )
            .is_none(),
            "a different cwd cannot impersonate a pooled candidate"
        );
        assert!(
            verification_spec_from_text(
                &selection_reply(&final_verify.command, "C:/workspace", 1),
                &candidates,
                "C:/workspace"
            )
            .is_none(),
            "a non-zero expectation is refused"
        );
        let altered_argv = vec![
            final_verify.command[0].clone(),
            "tools/other.py".to_string(),
        ];
        assert!(
            verification_spec_from_text(
                &selection_reply(&altered_argv, "C:/workspace", 0),
                &candidates,
                "C:/workspace"
            )
            .is_none(),
            "argv must match exactly"
        );
        let mut failed_candidate = final_verify.clone();
        failed_candidate.expect_exit_code = 1;
        assert!(!record_verification_candidate(
            &mut candidates,
            Some(failed_candidate)
        ));
        assert!(!record_verification_candidate(&mut candidates, None));
        assert_eq!(candidates.len(), VERIFICATION_CANDIDATE_SLOTS);
    }

    #[test]
    fn late_final_verify_survives_and_unrefreshed_oldest_probe_is_evicted() {
        let mut candidates = Vec::new();
        for index in 0..VERIFICATION_CANDIDATE_SLOTS {
            let code = format!("early_probe_{index}");
            assert!(record_verification_candidate(
                &mut candidates,
                Some(candidate_for(&["-c", code.as_str()]))
            ));
        }
        let verify_render = candidate_for(&["tools/verify_render.py"]);
        assert!(record_verification_candidate(
            &mut candidates,
            Some(verify_render.clone())
        ));
        for index in 0..VERIFICATION_CANDIDATE_SLOTS - 1 {
            let code = format!("later_probe_{index}");
            assert!(record_verification_candidate(
                &mut candidates,
                Some(candidate_for(&["-c", code.as_str()]))
            ));
        }
        assert_eq!(candidates[0], verify_render);

        assert!(record_verification_candidate(
            &mut candidates,
            Some(verify_render.clone())
        ));
        let final_verify = candidate_for(&["tools/final_verify.py"]);
        assert!(record_verification_candidate(
            &mut candidates,
            Some(final_verify.clone())
        ));
        assert_eq!(candidates.len(), VERIFICATION_CANDIDATE_SLOTS);
        assert!(candidates.contains(&verify_render));
        assert!(candidates.contains(&final_verify));
        assert!(candidates.iter().all(|spec| spec.expect_exit_code == 0));
        assert!(verification_spec_from_text(
            &selection_reply(&verify_render.command, "C:/workspace", 0),
            &candidates,
            "C:/workspace"
        )
        .is_some());
        assert!(verification_spec_from_text(
            &selection_reply(&final_verify.command, "C:/workspace", 0),
            &candidates,
            "C:/workspace"
        )
        .is_some());
    }

    /// Equivalence-class sequence of S4's 75 `exec.run` calls (69 exit-zero, 58 distinct
    /// zero-exit commands), replayed read-only from `harness.sqlite3`. Class 44 is
    /// `python tools/verify_render.py` (45th distinct success) and class 58 is
    /// `python tools/final_verify.py` (56th distinct success).
    #[test]
    fn s4_exec_sequence_keeps_both_verification_scripts_under_lru() {
        let sequence: [(usize, bool); 75] = [
            (0, true),
            (1, true),
            (2, true),
            (3, true),
            (4, true),
            (5, true),
            (6, true),
            (7, true),
            (8, true),
            (9, true),
            (10, true),
            (11, true),
            (12, true),
            (13, true),
            (14, true),
            (15, true),
            (16, true),
            (17, true),
            (18, true),
            (19, false),
            (19, true),
            (20, true),
            (21, true),
            (21, true),
            (22, true),
            (23, true),
            (24, true),
            (23, true),
            (25, true),
            (26, true),
            (23, true),
            (27, true),
            (28, true),
            (29, true),
            (30, true),
            (31, true),
            (32, true),
            (33, true),
            (34, true),
            (35, true),
            (36, true),
            (37, true),
            (38, true),
            (39, false),
            (40, true),
            (41, true),
            (42, true),
            (43, false),
            (43, true),
            (44, false),
            (45, true),
            (43, true),
            (44, true),
            (46, false),
            (47, true),
            (48, true),
            (48, true),
            (43, true),
            (44, true),
            (49, true),
            (50, true),
            (43, true),
            (44, true),
            (51, true),
            (43, true),
            (44, true),
            (52, true),
            (53, false),
            (54, true),
            (55, true),
            (56, true),
            (57, true),
            (58, true),
            (59, true),
            (60, true),
        ];
        let mut candidates = Vec::new();
        let mut zero_exit_count = 0;
        for (id, ok) in sequence {
            if ok {
                zero_exit_count += 1;
            }
            let code = format!("s4_command_{id}");
            let spec = ok.then(|| candidate_for(&["-c", code.as_str()]));
            record_verification_candidate(&mut candidates, spec);
            assert!(candidates.len() <= VERIFICATION_CANDIDATE_SLOTS);
        }
        assert_eq!(zero_exit_count, 69);
        assert_eq!(candidates.len(), VERIFICATION_CANDIDATE_SLOTS);
        assert!(candidates.iter().all(|spec| spec.expect_exit_code == 0));
        let verify_render = candidate_for(&["-c", "s4_command_44"]);
        let final_verify = candidate_for(&["-c", "s4_command_58"]);
        assert_eq!(
            candidates.iter().position(|spec| spec == &verify_render),
            Some(23)
        );
        assert_eq!(
            candidates.iter().position(|spec| spec == &final_verify),
            Some(29)
        );
        for spec in [&verify_render, &final_verify] {
            assert!(verification_spec_from_text(
                &selection_reply(&spec.command, "C:/workspace", 0),
                &candidates,
                "C:/workspace"
            )
            .is_some());
        }
    }

    #[test]
    fn review_snapshot_recomputes_candidate_flags_against_live_pool() {
        use super::super::workspace_evidence::exec_host_observation;

        let mut pool = Vec::new();
        let mut observations = Vec::new();
        for index in 0..33 {
            let code = format!("probe_{index}");
            let prepared = prepared_exec("python", &["-c", code.as_str()]);
            let spec =
                exec_verification_candidate(&prepared, &exit_zero(), "C:/workspace").unwrap();
            let entered = record_verification_candidate(&mut pool, Some(spec));
            observations.push(
                exec_host_observation(&prepared, &exit_zero(), "C:/workspace", entered).unwrap(),
            );
        }
        assert_eq!(pool.len(), VERIFICATION_CANDIDATE_SLOTS);
        assert!(observations[0].verification_candidate);

        let refreshed = candidate_for(&["-c", "probe_1"]);
        assert!(record_verification_candidate(
            &mut pool,
            Some(refreshed.clone())
        ));

        let retained_obs = observations[1].clone();
        let evicted_obs = observations[0].clone();

        let mut failed_exec = exit_zero();
        failed_exec.outcome = Outcome::Failed;
        failed_exec.exit_code = Some(3);
        let prepared_failed = prepared_exec("python", &["-c", "probe_1"]);
        let failed_obs =
            exec_host_observation(&prepared_failed, &failed_exec, "C:/workspace", false).unwrap();
        let mut malformed_nonzero_true = failed_obs.clone();
        malformed_nonzero_true.verification_candidate = true;

        let mut wrong_cwd_obs = retained_obs.clone();
        wrong_cwd_obs.cwd = Some("C:/other-workspace".to_string());

        let mut originally_ineligible_obs = retained_obs.clone();
        originally_ineligible_obs.verification_candidate = false;

        let empty_word_prepared = prepared_exec("python", &["-c", "print(1)", ""]);
        let empty_word_spec =
            exec_verification_candidate(&empty_word_prepared, &exit_zero(), "C:/workspace");
        let empty_word_flag = record_verification_candidate(&mut pool, empty_word_spec);
        let empty_word_obs = exec_host_observation(
            &empty_word_prepared,
            &exit_zero(),
            "C:/workspace",
            empty_word_flag,
        )
        .unwrap();

        let input = vec![
            evicted_obs,
            retained_obs,
            failed_obs,
            malformed_nonzero_true,
            wrong_cwd_obs,
            originally_ineligible_obs,
            empty_word_obs,
        ];
        let projected = host_observations_for_review(&input, &pool);
        assert!(!projected[0].verification_candidate, "evicted pool member");
        assert!(projected[1].verification_candidate, "refreshed pool member");
        assert!(!projected[2].verification_candidate, "non-zero exit");
        assert!(
            !projected[3].verification_candidate,
            "non-zero exit even if stored flag were true"
        );
        assert!(!projected[4].verification_candidate, "different cwd");
        assert!(
            !projected[5].verification_candidate,
            "originally ineligible stays false"
        );
        assert!(
            !projected[6].verification_candidate,
            "empty argv word stays ineligible"
        );
        assert!(
            input[0].verification_candidate,
            "stored observations are not mutated"
        );
        assert_eq!(pool.len(), VERIFICATION_CANDIDATE_SLOTS);
        assert!(pool.contains(&refreshed));
        assert!(verification_spec_from_text(
            &selection_reply(&refreshed.command, "C:/workspace", 0),
            &pool,
            "C:/workspace"
        )
        .is_some());
    }
}
