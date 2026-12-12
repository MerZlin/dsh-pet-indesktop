use super::model::{
    body_of, class_remedy, finish_reason_name, request_failure_reason, stage_prefix, ModelCall,
    RequestIntent,
};
use super::{TurnRunner, TurnSession};
use crate::{
    bounded, failing_evidence_bullet, partial_results_record, LoopConfig, LoopError, TurnReport,
    REASON_DETAIL_LIMIT,
};
use crate::{progress, usage};
use pet_kernel::canonical::{payload_digest, sha256_digest};
use pet_kernel::event::{
    Category, DeliveryPayload, FinishReason, Quiescence, ReasonCode, TerminalState,
    TurnTerminalPayload, TurnUsage, Verdict, VerificationEvidencePayload,
};
use pet_kernel::ports::{
    CapabilityState, ChatMessage, ModelLimits, ProviderError, ProviderOutcome, Role, Usage,
    Verifier, VerifyContext, VerifySpec, USAGE_MISSING_PROVIDER_DID_NOT_REPORT,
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

/// How long the single wrap-up request may take.
///
/// Bounded because the turn is already past a ceiling: an unbounded wait would spend
/// what is left of the wall clock on the delivery instead of ending.
const WRAP_UP_DEADLINE: Duration = Duration::from_secs(120);

/// How long a parent that is about to deliver waits for its own still-running child
/// (§16.3 T2).
///
/// Bounded on purpose, and always further bounded by the turn's own wall clock: waiting
/// past the ceiling to maybe fold a result delivers nothing at all, and a parent the user
/// is watching must not turn "answer now" into "answer in half a minute".
const CHILD_CLOSE_WAIT: Duration = Duration::from_secs(20);

/// How often that wait re-asks whether the child has finished.
///
/// A store read next to the request this turn just made, so the cost is noise; the wait is
/// what it buys, not the interval.
const CHILD_CLOSE_POLL: Duration = Duration::from_millis(200);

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
    one bounded continuation: the draft above is the text that exists, it stops in the middle, \
    and nothing here states the rest was written. Raise the output budget, turn thinking off \
    for this request, or point the run at a model with a larger output window";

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
/// The actionable half matters as much as the fact: "not verified" without "what to add"
/// leaves the user with a failure they cannot fix. Before D4.5-A8 this case ended
/// `failed·verification_failed` with **no delivery and no pending item at all**, so the
/// record read as a rejected answer and named nothing.
const NO_CRITERION_PENDING: &str = "no independent criterion judged this turn: pass \
                                     `verification` in the submission (a command that \
                                     checks the result, run as a separate process) so that \
                                     completion is decided by evidence";

/// What the terminal says when a turn delivered an answer that nothing judged (W30-N07).
///
/// Deliberately not a failure sentence: the ruling's point is that "no criterion was
/// declared" is neither success nor failure. It names what did happen (the answer was
/// delivered and can be read), what did not (no independent judgement of it), and the one
/// action that changes the answer.
const DELIVERY_WITHOUT_CRITERIA_NOTE: &str = "the answer was delivered and can be read, but \
    the submission declared no verification spec, so no independent criterion judged this \
    turn's work: nothing in this record says the goal was reached, the facts are right or \
    the artifacts are good. Pass `verification` in the submission payload (a command that \
    checks the result, run as a separate process) to have a turn judged";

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
/// Kept apart from the "no verification spec was supplied" sentence, which is a statement
/// about the *submission*; this one says why the work itself could not be handed over, and
/// the caller appends the record's own reason.
const NO_CRITERION_REFUSED_NOTE: &str = "no verification spec was supplied, so nothing judged \
                                         this turn's work and completion cannot be claimed, and \
                                         the answer could not stand as a delivered one either";

/// What one finalization record states about the attempt it describes.
///
/// The fields are the contract's own: `trigger` says why finalization started
/// (`contracts/turn-lifecycle.schema.json` admits `budget_wrapup` beside `length`),
/// `attemptIndex` 0 is the attempt as the loop normally makes it and 1 the single
/// controlled downgrade, and `classification`/`outcome` describe **this attempt's**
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
    },
    /// No verdict exists, and a turn cannot be completed on a missing one.
    Unavailable(String),
    Cancelled,
}

/// What one verification pass decided for the turn.
pub(super) enum VerificationFinish {
    /// The verdict was not a pass and its finding is durable as a follow-up: the model
    /// answers again in the same turn, and the verifier is run again afterwards.
    FollowUp,
    /// The turn is over; the terminal has already been written.
    Terminal(Box<TurnReport>),
}

pub(super) enum FinalizationResult {
    Recovered(String),
    Cancelled,
    /// The recovery did not finish the answer. `partial` carries the body that **does**
    /// exist — the original truncated text plus whatever the one continuation added —
    /// because `contracts/turn-lifecycle.md` §3.2 forbids a length-exhausted turn from
    /// collapsing into "this round did nothing" when words were in fact produced.
    Failed {
        codes: Vec<ReasonCode>,
        partial: Option<String>,
    },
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
            _ => "normal_completion",
        },
    }
}

impl LoopConfig {
    fn finalization_deadline_ms(&self) -> u64 {
        15_000
    }
}

impl<'a> TurnSession<'a> {
    /// Tells the child-result source that this round's request went out.
    ///
    /// Called on the answer, never on the offer: a request that failed, timed out or was
    /// cancelled taught the model nothing, and the same block has to be carried again by
    /// the next request. Marking it at offer time would lose a child's result to one
    /// network error — the "consumed means delivered" mistake §16.3 forbids.
    pub(super) fn children_accepted(&mut self) {
        if self.pending_child_refs.is_empty() {
            return;
        }
        let Some(source) = self.runner.children.clone() else {
            self.pending_child_refs.clear();
            return;
        };
        let refs = std::mem::take(&mut self.pending_child_refs);
        source.accepted(&TurnRunner::child_scope(&self.identity), &refs);
    }

    /// §16.3 T2: a parent about to deliver while its own child is still working waits a
    /// bounded moment, so that result can still be folded into **this** turn instead of
    /// arriving after a terminal that will not change.
    ///
    /// `true` means something landed and the model should be asked again with it. The wait
    /// is bounded twice — by [`CHILD_CLOSE_WAIT`] and by the turn's own wall clock — because
    /// the wall clock is the ceiling that decides whether this turn delivers anything at
    /// all, and waiting past it would trade a good answer for a late one. A turn that
    /// spawned nothing pays one integer comparison and no sleep.
    pub(super) async fn await_finished_children(&mut self) -> bool {
        let Some(source) = self.runner.children.clone() else {
            return false;
        };
        let scope = TurnRunner::child_scope(&self.identity);
        if source.still_running(&scope) == 0 {
            return false;
        }
        let deadline = Instant::now()
            + self
                .wall_clock_remaining()
                .map_or(CHILD_CLOSE_WAIT, |remaining| {
                    remaining.min(CHILD_CLOSE_WAIT)
                });
        while source.still_running(&scope) > 0 && Instant::now() < deadline {
            if self.cancelled() {
                return false;
            }
            tokio::time::sleep(CHILD_CLOSE_POLL).await;
        }
        // Whatever landed is what the next request carries. If nothing landed, the block is
        // empty and this turn closes exactly as it would have without the wait.
        source
            .adopted_for_turn(&scope)
            .is_some_and(|adoption| !adoption.text.trim().is_empty())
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
        if self.finalization_attempts >= 1 {
            return Ok(FinalizationResult::Failed {
                codes: vec![ReasonCode::new(
                    "length_limit_exhausted",
                    Some("a second downgrade is not allowed"),
                )],
                partial: body_of(outcome),
            });
        }
        self.finalization_attempts = 1;
        if self.cancelled() {
            // A cancelled turn does not enter finalization at all (F8).
            return Ok(FinalizationResult::Cancelled);
        }
        let deadline = Duration::from_millis(self.runner.config.finalization_deadline_ms());
        let attempt_started = Instant::now();
        let limits = self.model_limits()?;
        let context = self.build_context(limits).await?;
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
        let nudge = if classification == "reasoning_only_length" {
            "Do not think further. Produce the answer text now, briefly."
        } else {
            "Continue the answer exactly where it stopped. Do not call tools."
        };
        let nudge = ChatMessage::new(Role::System, nudge);
        prompt_tokens += pet_context::message_tokens(std::slice::from_ref(&nudge));
        messages.push(nudge);
        // Bound the attempt: the loop records the elapsed time and the deadline
        // with the attempt, so an unbounded finalization is visible as data.
        let call = self
            .model_call(
                &context,
                messages,
                prompt_tokens,
                false,
                Some(deadline),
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
        let deadline_ms = deadline.as_millis() as u64;
        // The downgrade kind belongs to the attempt that was triggered: the answer that
        // hit the limit decides whether reasoning was the thing to turn off.
        let reasoning_disabled = classification == "reasoning_only_length";
        if reasoning_disabled && !self.reasoning_downgrade_expressible() {
            // The record must not imply a downgrade this dialect cannot spell (H0-A13):
            // the attempt below still asks for the answer, but it cannot ask the endpoint
            // to stop thinking, and saying so is the only honest option.
            self.control.display.diagnostic(
                &self.identity,
                "warning",
                "the length recovery asked for an answer without new reasoning, but this \
                 endpoint's dialect has no field that means \"do not think\" (no source \
                 declared one), so the request carried no reasoning control at all and the \
                 endpoint may keep thinking",
            );
        }
        match call {
            ModelCall::Cancelled => Ok(FinalizationResult::Cancelled),
            ModelCall::TimedOut => {
                self.record_finalization(
                    FinalizationFacts {
                        trigger: "length",
                        attempt_index: 1,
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
                Ok(FinalizationResult::Failed {
                    codes: vec![
                        ReasonCode::new(
                            "finalization_timeout",
                            Some("the single finalization attempt ran past its deadline"),
                        ),
                        ReasonCode::new("length_limit_exhausted", Some("output was truncated")),
                    ],
                    // The continuation timed out, but the body that started this
                    // finalization is still what the model wrote.
                    partial: body_of(outcome),
                })
            }
            // A finalization that died of silence is filed like any other failed
            // finalization attempt: the classification vocabulary is the contract's
            // (`provider_error` covers every non-length problem, F4), and the error
            // message carries the idle fact in prose.
            ModelCall::Failed(error) | ModelCall::IdleTimeout(error, _) => {
                self.record_finalization(
                    FinalizationFacts {
                        trigger: "length",
                        attempt_index: 1,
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
                Ok(FinalizationResult::Failed {
                    codes: vec![request_failure_reason(&error)],
                    // The attempt failed, not the answer that already existed.
                    partial: body_of(outcome),
                })
            }
            ModelCall::Answered(recovered) => {
                let recovered_text = if classification == "reasoning_only_length" {
                    recovered.text.clone()
                } else {
                    format!("{}{}", outcome.text, recovered.text)
                };
                let still_length = recovered.finish_reason == FinishReason::Length;
                self.record_model_message(&recovered).await?;
                self.record_finalization(
                    FinalizationFacts {
                        trigger: "length",
                        attempt_index: 1,
                        classification: finalization_classification(Some(&recovered)),
                        outcome: if still_length {
                            "still_length"
                        } else {
                            "recovered_text"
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
                    let mut codes = vec![ReasonCode::new(
                        "length_limit_exhausted",
                        Some("the downgraded attempt also hit the output limit"),
                    )];
                    if classification == "reasoning_only_length" && recovered_text.trim().is_empty()
                    {
                        codes.push(ReasonCode::new(
                            "reasoning_only_no_text",
                            Some("still no answer text after disabling reasoning"),
                        ));
                    }
                    Ok(FinalizationResult::Failed {
                        codes,
                        // Both pieces exist and are contiguous: the truncated body and the
                        // continuation that also stopped at the limit.
                        partial: Some(recovered_text),
                    })
                } else if recovered_text.trim().is_empty() {
                    Ok(FinalizationResult::Failed {
                        codes: vec![ReasonCode::new(
                            "length_limit_exhausted",
                            Some("the continuation produced no text"),
                        )],
                        partial: body_of(outcome),
                    })
                } else {
                    Ok(FinalizationResult::Recovered(recovered_text))
                }
            }
        }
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
                // 0 is the attempt as the loop normally makes it; 1 is the single
                // controlled downgrade, which always asks the endpoint not to reason
                // again (`reasoningEnabled=false`) — rule F1's two indices.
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
                    "applied": facts.attempt_index == 1,
                    "kind": if facts.attempt_index != 1 {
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
                "bounded": {"deadlineMs": deadline_ms.max(1), "elapsedMs": elapsed_ms},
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
        let reference = self.store().put_blob(&bytes)?;
        self.finalization_refs.push(reference);
        Ok(())
    }

    /// The instruction the harness gives the model when it has to ask for the answer.
    ///
    /// Written as a durable `user_intent` with `intentKind: "steering"` — the stream
    /// the protocol already has for an instruction the *harness* injected rather than
    /// the human — so a rebuild of this request reads the same prompt this turn sent.
    async fn write_prompt_intent(&mut self, kind: &str, text: &str) -> Result<(), LoopError> {
        let submission_id = format!("submission:{}-{kind}", self.turn_suffix);
        let receipt_id = format!("receipt:{}-{kind}", self.turn_suffix);
        let content_ref = self.store().put_blob(text.as_bytes())?;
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
        let intent_payload = json!({
            "submissionId": submission_id,
            "acceptanceReceiptRef": receipt.receipt_id,
            "intentKind": "steering",
            "sourceKind": self.source_kind_name(),
            "payloadDigest": payload_digest,
            "canonicalizationVersion": "g1-cjson-v1",
            "contentRef": content_ref,
        });
        self.emit_intent(intent_payload)?;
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
    async fn wrap_up_answer(&mut self) -> Result<Option<String>, LoopError> {
        if self.wrap_up_attempted || !self.last_answer.trim().is_empty() {
            return Ok(None);
        }
        if self.cancelled() || self.side_effect_unknown {
            return Ok(None);
        }
        // Nothing to deliver, nothing to say. This request exists to turn something the
        // turn already *has* into words the user can read: work it committed, a request the
        // model answered, or an artifact it declared a verification for. A turn with none
        // of those has neither work nor words — asking again would only retry the endpoint
        // the turn's own clock just stopped, and a slow provider would hold the turn open
        // past the budget that fired (A12).
        let has_work = !self.operations.facts().is_empty();
        let declares_verification = self.request.verification.is_some();
        if !has_work && !declares_verification && self.answered_requests == 0 {
            return Ok(None);
        }
        // One request past the ceiling, never more: a turn that is already further over
        // than that does not get a delivery at the price of a second breach.
        if self
            .runner
            .request_limit()
            .is_some_and(|limit| self.model_calls > limit)
        {
            return Ok(None);
        }
        self.wrap_up_attempted = true;
        self.write_prompt_intent("wrap-up", WRAP_UP_INSTRUCTION)
            .await?;
        let limits = self.model_limits()?;
        let context = self.build_context(limits).await?;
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
        // wrap-up's own bound applies, exactly as it does for a turn that declared no wall
        // clock at all.
        //
        // The caller's explicit per-request cap still bounds it, the same number a round is
        // held to: a budget stop may add one delivery request, not a longer request than
        // the configuration allows.
        let base = match self.wall_clock_remaining() {
            Some(remaining) if !remaining.is_zero() => remaining.min(WRAP_UP_DEADLINE),
            Some(_) | None => WRAP_UP_DEADLINE,
        };
        let wrap_up_deadline = match self.runner.config.request_timeout_ms {
            0 => base,
            cap => base.min(Duration::from_millis(cap)),
        };
        let call = self
            .model_call(
                &context,
                messages,
                prompt_tokens,
                reasoning_allowed,
                Some(wrap_up_deadline),
                RequestIntent::ParentWrapUp,
                false,
            )
            .await?;
        let elapsed_ms = attempt_started.elapsed().as_millis() as u64;
        let deadline_ms = WRAP_UP_DEADLINE.as_millis() as u64;
        let answer = match &call {
            ModelCall::Answered(outcome) => {
                let usable = !outcome.text.trim().is_empty() && outcome.tool_calls.is_empty();
                if usable {
                    self.record_model_message(outcome).await?;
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
    /// [`VERIFICATION_FOLLOW_UP_LIMIT`] times, with the verifier run again after every
    /// answer, so attempt N+1's evidence is produced after the model acted and is never
    /// inherited from attempt N.
    ///
    /// The follow-up is refused, and the turn ends as it always did, when the turn's own
    /// facts forbid another model request: it was cancelled, an operation's outcome is
    /// unknown, a human refused an approval, or a resource ceiling has been reached.
    pub(super) async fn verify_and_finish(
        &mut self,
        limits: ModelLimits,
        answer: &str,
    ) -> Result<VerificationFinish, LoopError> {
        let Some(spec) = self.request.verification.clone() else {
            // A submission with no criterion is not a failed task: nothing was ever in a
            // position to judge it, and its answer is still an answer the user asked for.
            // It gets the fifth terminal instead of the false failure this branch used to
            // report (W30-N07; see [`TurnSession::finish_delivered_unverified`]).
            let report = self.finish_delivered_unverified(limits, answer).await?;
            return Ok(VerificationFinish::Terminal(Box::new(report)));
        };
        let (verdict, result_ref) = match self.verify_and_record(spec).await? {
            VerificationAttempt::Cancelled => {
                let report = self.cancel_terminal().await?;
                return Ok(VerificationFinish::Terminal(Box::new(report)));
            }
            VerificationAttempt::Verdict {
                verdict,
                result_ref,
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
            .stop_after_failed_verification(limits, verdict, &result_ref)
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
        if refusal.is_none() && self.verification_follow_ups < VERIFICATION_FOLLOW_UP_LIMIT {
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
    /// end, a spent resource ceiling, more than one finalization attempt, an operation that
    /// failed or ended without a result, and any refusal a person or a stop issued. Each of
    /// those already has its own terminal, and the fifth state must not become the place
    /// where an awkward ending is re-labelled as a neutral delivery (W30-N07 §2). A stop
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
        limits: ModelLimits,
        answer: &str,
    ) -> Result<TurnReport, LoopError> {
        if self.cancelled() {
            return self.cancel_terminal().await;
        }
        let (tools_quiet, _owed) = self.tool_quiet_at_turn_end().await;
        if self.cancelled() {
            return self.cancel_terminal().await;
        }
        if let Some(blocker) = self.delivery_blocker(answer, tools_quiet, limits) {
            // The same facts the gate just read, quoted: this terminal must not become the
            // place where "no criterion was declared" stands in for a turn that also left
            // something unresolved (see the eval this replaces).
            return self.finish_inconclusive(None, Some(&blocker), answer).await;
        }

        // A checkpoint that could not decide is part of what is still open: the answer was
        // not judged *and* the gate that was supposed to say "done" did not say it. It is a
        // pending item rather than a reason code because the fifth state's code is closed to
        // `delivered_without_criteria`; nothing judged the work, and that did not change.
        let mut pending_items = vec![NO_CRITERION_PENDING.to_string()];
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
        // `finalizationAttempts` states how many attempts the turn really spent (0 here, or
        // 1 when an earlier bounded attempt had already run) — never a number invented to
        // make the field look filled (W30-N07 §2).
        let (partial_ref, _digest) = self.partial_results()?;
        // The timeout sentence leads: it is the fact that shaped this turn, and the reason
        // text used to name only the missing criterion (real-work eval F1).
        let detail = if timed_out.is_empty() {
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
    fn delivery_blocker(
        &self,
        answer: &str,
        tools_quiet: bool,
        limits: ModelLimits,
    ) -> Option<String> {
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
        if let Some((ceiling, detail)) = self.spent_ceiling(limits) {
            return Some(format!("the turn spent its {ceiling} ceiling: {detail}"));
        }
        if self.finalization_attempts > 1 {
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
        let judged = verification_id.is_some();
        let pending = match (cause, judged) {
            (None, _) => NO_CRITERION_PENDING.to_string(),
            (Some(cause), true) => format!(
                "{UNJUDGED_PENDING} ({})",
                bounded(cause, REASON_DETAIL_LIMIT / 2)
            ),
            (Some(cause), false) => format!(
                "{NO_CRITERION_PENDING} ({})",
                bounded(cause, REASON_DETAIL_LIMIT / 2)
            ),
        };
        let mut pending_items = vec![pending.clone()];
        if answer.trim().is_empty() {
            pending_items.push(NO_ANSWER_AT_INCONCLUSIVE.to_string());
        }
        let detail = match (cause, judged) {
            (None, _) => "no verification spec was supplied, so nothing judged this turn's work \
                          and completion cannot be claimed; pass `verification` in the \
                          submission payload (a command that checks the result, run as a \
                          separate process)"
                .to_string(),
            (Some(cause), true) => format!(
                "{INCONCLUSIVE_NOTE} ({})",
                bounded(cause, REASON_DETAIL_LIMIT / 2)
            ),
            (Some(cause), false) => format!(
                "{NO_CRITERION_REFUSED_NOTE}: {}",
                bounded(cause, REASON_DETAIL_LIMIT / 2)
            ),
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
        limits: ModelLimits,
        verdict: Verdict,
        result_ref: &pet_kernel::BlobRef,
    ) -> Result<Option<TurnReport>, LoopError> {
        if self.cancelled() {
            return Ok(Some(self.cancel_terminal().await?));
        }
        let Some((code, detail)) = self.spent_ceiling(limits) else {
            return Ok(None);
        };
        let ceiling = self.runner.config.budget.token_ceiling(limits);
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
                "one retry was issued after the provider completed with no text, no reasoning \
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
            VERIFICATION_FOLLOW_UP_LIMIT + 1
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
            text.push_str(&failing_evidence_bullet(evidence));
            text.push('\n');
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
                self.verification_follow_ups, VERIFICATION_FOLLOW_UP_LIMIT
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
        let verification_id = self.begin_verification_attempt();
        let context = VerifyContext {
            turn_id: self.turn_id.clone(),
            verification_id: verification_id.clone(),
            workspace_root: std::path::PathBuf::from(&self.runner.policy.workspace_root),
            spec,
            target: self.identity.clone(),
        };
        let outcome = match super::tool_call::with_progress(
            Arc::clone(&self.control.display),
            self.identity.clone(),
            "the verification command",
            verifier.verify(context),
        )
        .await
        {
            Ok(outcome) => outcome,
            Err(error) if !self.cancelled() => return Ok(VerificationAttempt::Unavailable(error)),
            Err(_) => return Ok(VerificationAttempt::Cancelled),
        };
        let result_ref = self
            .store()
            .put_blob(&serde_json::to_vec_pretty(&outcome.result).unwrap_or_default())?;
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
        self.verification_evidence_records += 1;
        if self.cancelled() {
            return Ok(VerificationAttempt::Cancelled);
        }
        Ok(VerificationAttempt::Verdict {
            verdict: outcome.verdict,
            result_ref,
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
        let content_ref = self.store().put_blob(answer.as_bytes())?;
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
        Ok(())
    }

    pub(super) async fn cancel_terminal(&mut self) -> Result<TurnReport, LoopError> {
        self.pending_delivery = None;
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
        let (partial_results_ref, partial_results_digest) = self.partial_results()?;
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
            // The same reference the resolution below states, from the same call: a
            // cancelled turn that committed work hands over an entry point into it,
            // and a turn that committed nothing hands over `null`.
            partial_results_ref,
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
    ///    one continuation added) is **delivered as a draft**, `partial: true`, exactly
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
            } => format!(
                "{detail}; this is a per-request transport bound and not a verdict on the \
                 work: the independent verification {} ran on the artifacts as they stood \
                 and returned {:?} (result blob:{})",
                self.verification_id, verdict, result_ref.digest
            ),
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
                "one answer came back {} times (ceiling {})",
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
        token_ceiling: u64,
        code: &'static str,
        detail: String,
    ) -> Result<TurnReport, LoopError> {
        // Written first, and kept either way: a turn must not be able to hide that it
        // ran out, or by how much, by finishing.
        let snapshot = self.budget_snapshot(token_ceiling, code, &detail)?;
        // The delivery is asked for *before* the verdict, because the two answer
        // different questions: the verifier judges the files, and this turn still has
        // to say something the user can read. A turn that used every request on tool
        // calls has done the work and given no answer.
        let wrapped_up = self.wrap_up_answer().await?.is_some();
        if self.cancelled() {
            // The cancel landed during the wrap-up request. Nothing may follow it — no
            // verification command, no completion — so the turn settles the way every
            // cancelled turn does.
            return self.cancel_terminal().await;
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
                    "; no further work request was made — one wrap-up request without tools \
                     produced the answer the turn had not given{billed}"
                )
            } else {
                format!(
                    "; no further work request was made — one wrap-up request without tools \
                     was made after the trigger and the model still said nothing the user can \
                     read{billed}"
                )
            }
        } else {
            "; no further model request was made".to_string()
        };
        self.verify_at_budget_stop(code, &format!("{detail}{wrap_up_note}"), Some(snapshot))
            .await
    }

    /// The shared pool's refusal, closed by the budget-stop rule.
    ///
    /// A pool refusal proves one thing — no further model request may be made — and says
    /// nothing about the work already on disk. So the turn stops asking the model and asks
    /// its own criterion once instead: a declared `VerifySpec` runs, and only a pass may
    /// `complete`; no spec, a failed verdict and a verifier that could not run all end
    /// `failed · budget_parent_exhausted` (the shared pool has no local ceiling reading, so
    /// there is no `budget_snapshot` to claim). The user's answer, if the turn has one, is
    /// delivered as a draft by [`TurnSession::finish_budget_stop`].
    ///
    /// `progress` carries the shape ceiling that had already fired (its code and the
    /// bounded observation that explains it), on the one path where a checkpoint was asked
    /// *because of* that ceiling and the pool refused it. Both facts go into the same
    /// detail with a budget each, so neither can cut the other off: "the task is stuck" and
    /// "the budget is spent" have different next steps, and a reader needs both.
    pub(super) async fn finish_parent_budget_refusal(
        &mut self,
        error: ProviderError,
        progress: Option<(&str, String)>,
    ) -> Result<TurnReport, LoopError> {
        let reason = request_failure_reason(&error);
        let pool_detail = bounded(
            reason.detail.as_deref().unwrap_or(&error.message),
            REASON_DETAIL_LIMIT / 3,
        );
        let mut detail = format!("{pool_detail}; no further model request was made");
        if let Some((code, shape)) = progress {
            detail.push_str(&format!(
                "; the turn's progress ceiling had also fired ({code}): {}",
                bounded(&shape, REASON_DETAIL_LIMIT / 3)
            ));
        }
        self.verify_at_budget_stop(&reason.code, &detail, None)
            .await
    }

    async fn verify_at_budget_stop(
        &mut self,
        code: &str,
        detail: &str,
        snapshot: Option<pet_kernel::BlobRef>,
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
        let snapshot_note = snapshot.as_ref().map_or_else(String::new, |blob| {
            format!("; budget snapshot blob:{}", blob.digest)
        });
        match self.verify_and_record(spec).await? {
            VerificationAttempt::Cancelled => return self.cancel_terminal().await,
            VerificationAttempt::Verdict {
                verdict: Verdict::Verified,
                result_ref,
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
            } => {
                let note = format!(
                    "{detail}; the independent verification \
                     {} ran on the artifacts as they stood and returned {verdict:?} (result \
                     blob:{}){snapshot_note}",
                    self.verification_id, result_ref.digest
                );
                self.finish_budget_stop(code, &note, Some(self.verification_id.clone()), snapshot)
                    .await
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
        snapshot: Option<pet_kernel::BlobRef>,
    ) -> Result<TurnReport, LoopError> {
        let state = if snapshot.is_some() {
            TerminalState::BudgetExhausted
        } else {
            // The shared pool's refusal has its own registered failed reason, with no
            // local ceiling reading to put in a budget snapshot.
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
            0,
            partial_results_ref,
            vec![missing.to_string()],
            snapshot,
        )
        .await
    }

    /// The partial results a terminal points at, and the digest a record states.
    ///
    /// The operation ledger feeds [`partial_results_record`], which is also what the
    /// recovery settlement calls — with facts read back out of durable rows instead of
    /// out of memory, because the process that held the ledger is the one that died. One
    /// builder, so a reader comparing a cancelled, budget-exhausted, failed or recovered
    /// turn is comparing the same kind of list under the same digest.
    fn partial_results(&self) -> Result<(Option<pet_kernel::BlobRef>, String), LoopError> {
        // The operation ledger, and never the turn's narrative list: a fact has to be a
        // record a reader can recompute, or comparing two terminals compares two
        // different things (W57).
        partial_results_record(self.store(), &self.turn_id, &self.operations.facts())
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
        token_ceiling: u64,
        code: &str,
        detail: &str,
    ) -> Result<pet_kernel::BlobRef, LoopError> {
        // The dimension the trigger belongs to. Six codes can reach here: the three spend
        // ceilings (`spent_ceiling`) and the three shape ceilings (`contracts/budget.md`
        // §3–§5). The fallback is unreachable — it exists to keep the mapping total rather
        // than to describe a seventh budget.
        let reading = self.progress.reading();
        let shape_limits = self.progress.limits();
        let (dimension, observed, limit) = match code {
            progress::REASON_STALL => (
                "effective_progress",
                reading.stall_steps,
                shape_limits.max_stall_steps,
            ),
            progress::REASON_REPEAT => (
                "repeat_fingerprint",
                reading.max_repeats,
                shape_limits.max_repeats,
            ),
            progress::REASON_FAILURES => (
                "consecutive_failures",
                reading.max_consecutive_failures,
                shape_limits.max_consecutive_failures,
            ),
            "budget_wall_clock" => (
                "wall_clock",
                self.elapsed_without_approvals().as_millis() as u64,
                self.runner
                    .config
                    .wall_clock_limit_ms()
                    .expect("wall clock trigger requires a limit"),
            ),
            "budget_user_limit" => (
                "model_requests",
                self.model_calls,
                self.runner.config.budget.max_model_requests,
            ),
            _ => ("tokens", self.tokens_spent(), token_ceiling),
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
            // is not produced: cost, a user token budget and tool resources are not
            // metered, and a record that wrote zeros for them would be claiming they were
            // fine. The six that are metered — the three spend ceilings and the three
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
                        "budget": token_ceiling,
                        "usageComplete": self.usage_complete(),
                        "missingRequestIds": self.missing_usage_requests(),
                    },
                    "wallClock": {
                        "usedMs": self.elapsed_without_approvals().as_millis() as u64,
                        "budgetMs": self.runner.config.wall_clock_limit_ms(),
                        "approvalWaitMs": self.approval_wait_ms,
                    },
                    "modelRequests": {
                        "used": self.model_calls,
                        "budget": self.runner.request_limit(),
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
                        "reason": "the caller's ceiling is a request count, reported under modelRequests; there is no user token budget",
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
        Ok(self.store().put_blob(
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
        partial_results_ref: Option<pet_kernel::BlobRef>,
        pending_items: Vec<String>,
        budget_snapshot_ref: Option<pet_kernel::BlobRef>,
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
        pending_items.extend(
            facts
                .deferred
                .iter()
                .cloned()
                .map(crate::recovery::deferred_steering_note),
        );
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
            partial_results_ref,
            budget_snapshot_ref,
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
        let written = self.store().append_events(entries)?;
        self.publish_written(&written)?;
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

/// How many verification-driven follow-ups one turn may issue.
///
/// Three, from the stop-hook rule this is ported from (`STOP_FOLLOW_UP_LIMIT` in
/// `dim-agent-capabilities/src/hooks/runner.rs`): a turn gets three consecutive
/// chances to act on what the check said, and the next refusal is the end of it. The
/// limit is what keeps a model that cannot fix a finding from spending the rest of
/// the budget on the same failure.
const VERIFICATION_FOLLOW_UP_LIMIT: u32 = 3;

/// How much of the verifier's finding is handed back to the model, in characters.
///
/// The same 2 KiB the upstream hook allows a blocking reason: enough for the failing
/// paths, the failing checks and their notes, and short enough that the follow-up
/// cannot turn into a second prompt that drowns the task.
const VERIFICATION_FEEDBACK_LIMIT: usize = 2 * 1024;
