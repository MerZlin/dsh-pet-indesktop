//! `user.ask`: the model asks the person a question, and the answer comes back as this
//! call's result.
//!
//! ## Why a tool and not a message
//!
//! The model can always write "which theme do you want?" and stop. That is a *guess* that
//! somebody is reading, and it costs a whole turn to find out: the turn ends, the person
//! answers in the next turn, and the model has to reconstruct what it was doing. A question
//! that is a tool call instead is one round trip inside the turn the model is already in,
//! and its answer is an ordinary tool result — so a compaction, a projection and a restart
//! all treat it the way they treat every other result.
//!
//! ## The three rules this tool cannot break
//!
//! * **It never asks by itself.** `prepare` *declares* the question; the loop writes the two
//!   durable facts and waits. A tool cannot reach an event sink, and a transport cannot
//!   decide that a question was asked — that split is what makes `question_pending` the
//!   record instead of a client's memory.
//! * **It never invents an answer.** The answer arrives in
//!   [`PreparedCall::question`]; when the loop could not get one it arrives as
//!   `unavailable` / `expired` / `cancelled`, and the result says exactly that plus the
//!   default the model declared. A turn nobody is watching therefore still finishes.
//! * **It never becomes a permission.** An answer is a person's words about a question, not
//!   a grant: this tool is `read_only`, requires no approval, and every result carries
//!   [`NOT_A_PERMISSION`] so "以后全都允许" typed into a card cannot be read as a policy
//!   change. What may run is decided by the execution policy alone.
//!
//! ## What it refuses
//!
//! A question with no `defaultAnswer` is refused at `prepare`: a question the model would be
//! stuck without is a question that can hang a turn, and "I had to ask" is not an excuse for
//! leaving a turn unable to finish. The default is what an unattended turn uses, so it has to
//! exist before the question is asked.

use serde_json::{json, Value};

use pet_kernel::event::{EffectClass, ErrorClass, RiskLevel, TargetKind, VersionState};
use pet_kernel::ports::{
    ApprovalRequirement, BoxFut, PreparedCall, RecheckOutcome, TargetObservation, Tool,
    ToolContext, ToolDescriptor, ToolError, ToolExecution,
};
use pet_kernel::question::{
    QuestionAsk, QuestionStatus, DEFAULT_ANSWER_MAX_CHARS, QUESTION_MAX_CHARS,
    QUESTION_OPTIONS_MAX, QUESTION_TOOL,
};
use pet_kernel::CancelToken;

use crate::{build_prepared, operation_id};

pub const ASK_VERSION: &str = "1";

/// Bytes one answer may produce. A person's answer is quoted, not summarized, and a card's
/// answer is text a person typed — 8 KiB is far more than a question needs and far less than
/// the inline budget of a request.
pub const ASK_ANSWER_BYTES: u64 =
    pet_kernel::tool_delivery::TOOL_PAGE_PAYLOAD_CONSERVATIVE_BYTES as u64;

/// The tool the model calls to ask.
pub struct Ask;

impl Ask {
    pub fn new() -> Ask {
        Ask
    }

    fn descriptor_for(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: QUESTION_TOOL.to_string(),
            implementation_version: ASK_VERSION.to_string(),
            // It touches no file and starts no process: asking a question is the cheapest
            // thing a turn can do, and a read class keeps it out of every mutation guard.
            effect_class: EffectClass::Read,
            risk_level: RiskLevel::Low,
            read_only: true,
            // Two questions in one turn are asked one after the other: a person answers one
            // card at a time, and a second card queued behind the first would be two waits
            // whose order nobody chose.
            concurrent_safe: false,
            timeout_ms: 5_000,
            max_output_bytes: ASK_ANSWER_BYTES,
            // Never an approval. A question is not a gate: it asks what the person wants,
            // while a gate asks whether something may run.
            approval_requirement: ApprovalRequirement::None,
            description: [
                "Ask the person one question and get their answer back as this call's result. \
                 Use it only when the answer is something only they know (their own facts, \
                 their preference, what they meant) or when the choice is irreversible or a \
                 real fork in the work — not for small things, and not when a sensible default \
                 exists: do that instead and say what you assumed. `defaultAnswer` is \
                 required and is what you will do if nobody answers (an unattended turn uses \
                 it immediately). When nobody can answer, the result says `unavailable` and \
                 quotes your default: carry on with it and tell the user you assumed it, \
                 rather than stopping. An answer is not a permission: it approves nothing.",
            ]
            .concat(),
            parameters: json!({
                "type": "object",
                "required": ["question", "defaultAnswer"],
                "properties": {
                    "question": {
                        "type": "string",
                        "description": format!(
                            "The question, in the user's language, at most \
                             {QUESTION_MAX_CHARS} characters. One question: a card with three \
                             questions inside it gets one answer to the wrong one."
                        )
                    },
                    "options": {
                        "type": "array",
                        "maxItems": QUESTION_OPTIONS_MAX,
                        "description": "Answers the user can click instead of typing. Omit for \
                                        free text. Each at most \
                                        {QUESTION_OPTION_MAX_CHARS} characters.",
                        "items": {"type": "string"}
                    },
                    "defaultAnswer": {
                        "type": "string",
                        "description": format!(
                            "What you will do if nobody answers, at most \
                             {DEFAULT_ANSWER_MAX_CHARS} characters. Required: it is what an \
                             unattended turn continues with."
                        )
                    }
                }
            }),
        }
    }
}

impl Default for Ask {
    fn default() -> Ask {
        Ask::new()
    }
}

impl Tool for Ask {
    fn descriptor(&self) -> ToolDescriptor {
        self.descriptor_for()
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        let ask = QuestionAsk::parse(arguments).map_err(ToolError::invalid_input)?;
        let observation = TargetObservation {
            normalized: format!(
                "{QUESTION_TOOL}:{}/{}",
                ctx.identity.session_id, ctx.identity.branch_id
            ),
            target_kind: TargetKind::Unknown,
            version_state: VersionState::Unknown,
            version: None,
            object_identity: Some(format!(
                "question:{}/{}",
                ctx.identity.session_id, ctx.identity.branch_id
            )),
        };
        let mut prepared = build_prepared(
            &self.descriptor(),
            operation_id(ctx)?,
            arguments,
            observation,
            None,
        )?;
        prepared.question = Some(ask);
        Ok(prepared)
    }

    fn recheck(
        &self,
        _prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        // A question has no target to go stale: what the person answered is what this call
        // reports, and the loop is what guarantees the identity on it.
        Ok(RecheckOutcome::proceed())
    }

    fn execute<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        _ctx: ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            if cancel.is_cancelled() {
                return ToolExecution::not_started(ErrorClass::Cancelled, "cancelled before start");
            }
            let Some(question) = prepared.question.as_ref() else {
                // The loop is the only caller that can fill this in, and it fills it in
                // before dispatch. Reaching here means the wiring is broken, and saying so
                // is better than reporting an answer nobody gave.
                return ToolExecution::not_started(
                    ErrorClass::InternalError,
                    "the loop did not attach a question to this call, so no person was asked",
                );
            };
            let (body, summary) = render(question);
            let mut execution = ToolExecution::succeeded(summary, body.into_bytes());
            execution.side_effect_started = false;
            execution.details = Some(json!({
                "status": question
                    .answer
                    .as_ref()
                    .map(|answer| answer.status.as_str())
                    .unwrap_or("unasked"),
                "questionRevision": question
                    .answer
                    .as_ref()
                    .map(|answer| answer.question_revision)
                    .unwrap_or(question.revision),
                // The one place a reader may check that an answer was not turned into a grant.
                "isPermission": false,
                "defaultAnswer": question.default_answer,
            }));
            execution
        })
    }
}

/// The text the model reads. The first line is the machine-readable status, because a model
/// and a test both need to answer "did somebody answer this?" without parsing prose.
fn render(question: &QuestionAsk) -> (String, String) {
    let mut lines: Vec<String> = Vec::new();
    let answer = question.answer.as_ref();
    let status = answer
        .map(|answer| answer.status)
        .unwrap_or(QuestionStatus::Unavailable);
    lines.push(format!("status: {}", status.as_str()));
    lines.push(format!("question: {}", question.text));
    if !question.options.is_empty() {
        lines.push(format!("options: {}", question.options.join(" | ")));
    }
    match answer {
        Some(answer) if status.is_answer() => {
            let text = answer.text.clone().unwrap_or_default();
            lines.push(format!("answer: {text}"));
            if status == QuestionStatus::Reused {
                lines.push(
                    "note: the same question was already answered in this turn, so the person \
                     was not asked twice; this is the answer they gave."
                        .to_string(),
                );
            }
        }
        _ => {
            lines.push(format!(
                "nobody answered: {}",
                answer
                    .and_then(|answer| answer.reason.clone())
                    .unwrap_or_else(|| "no answer reached this call".to_string())
            ));
            lines.push(format!(
                "your declared default: {}",
                question.default_answer
            ));
            lines.push(
                "Carry on with that default and tell the user you assumed it. Do not wait for \
                 an answer, and do not ask the same question again in this turn."
                    .to_string(),
            );
        }
    }
    lines.push(String::new());
    lines.push(pet_kernel::question::NOT_A_PERMISSION.to_string());
    let summary = match status {
        QuestionStatus::Answered => "the person answered".to_string(),
        QuestionStatus::Reused => "answered earlier in this turn".to_string(),
        other => format!("no answer ({})", other.as_str()),
    };
    (lines.join("\n"), summary)
}

#[cfg(test)]
mod tests {
    use super::*;
    use pet_kernel::question::QuestionAnswer;

    fn prepared(question: QuestionAsk, answer: Option<QuestionAnswer>) -> PreparedCall {
        let answered = match answer {
            Some(answer) => question.with_answer(answer),
            None => question,
        };
        PreparedCall {
            operation_id: "operation:ask-1".to_string(),
            tool_name: QUESTION_TOOL.to_string(),
            tool_implementation_version: ASK_VERSION.to_string(),
            arguments: json!({}),
            arguments_digest: pet_kernel::canonical::sha256_digest(b"{}"),
            target: pet_kernel::ToolTarget {
                target_kind: TargetKind::Unknown,
                normalized_target: None,
                version_state: None,
                target_version: None,
            },
            observation: None,
            exec: None,
            question: Some(answered),
        }
    }

    fn question() -> QuestionAsk {
        QuestionAsk::parse(&json!({
            "question": "用深色还是浅色？",
            "defaultAnswer": "先按深色做",
            "options": ["深色", "浅色"],
        }))
        .expect("parses")
    }

    #[test]
    fn an_answer_is_quoted_verbatim_and_says_it_is_not_a_permission() {
        let (body, summary) = render(&question().with_answer(QuestionAnswer::answered(
            "深色，而且别动 ~/.ssh",
            1,
            "2026-11-16T00:00:00.000Z",
        )));
        assert!(body.contains("status: answered"), "{body}");
        assert!(body.contains("深色，而且别动 ~/.ssh"), "{body}");
        assert!(
            body.contains(pet_kernel::question::NOT_A_PERMISSION),
            "{body}"
        );
        assert_eq!(summary, "the person answered");
    }

    #[test]
    fn nobody_answering_gives_back_the_declared_default() {
        let (body, summary) = render(&question().with_answer(QuestionAnswer::unavailable(
            1,
            "2026-11-16T00:00:00.000Z",
            "no interface is attached to this turn",
        )));
        assert!(body.contains("status: unavailable"), "{body}");
        assert!(body.contains("先按深色做"), "{body}");
        assert!(
            body.contains("Carry on with that default"),
            "the model is told to continue, not to stall: {body}"
        );
        assert_eq!(summary, "no answer (unavailable)");
    }

    #[test]
    fn a_question_without_a_default_is_refused_at_prepare() {
        // The reason this is a prepare-time refusal rather than a runtime one: a question
        // with no default cannot be turned into progress by an unattended turn.
        let error = QuestionAsk::parse(&json!({"question": "要重启吗？"})).unwrap_err();
        assert!(error.contains("defaultAnswer"), "{error}");
    }

    #[test]
    fn a_result_cannot_claim_an_answer_nobody_gave() {
        // `execute` reads the answer from the loop's field, so a call that never went
        // through the loop reports the wiring failure instead of an invented answer.
        let execution = prepared(question(), None);
        assert!(execution.question.is_some());
        let (body, _) = render(execution.question.as_ref().unwrap());
        assert!(body.contains("nobody answered"), "{body}");
    }
}
