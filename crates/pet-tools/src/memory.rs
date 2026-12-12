//! `memory.remember`: the model proposes a fact; the authority decides whether it becomes one.
//!
//! The write side of memory is a service (`pet-harness::memory_service` → `pet-store`), and
//! this tool is one of its callers. It is deliberately the *weakest* caller:
//!
//! * **It proposes, it does not decide.** The scope id is bound by the host that owns the
//!   identity (profile, workspace registry, persona slot, session), so a model cannot file
//!   something under somebody else's profile, another project, or "everyone".
//! * **It is an extraction, not the user's act.** Everything this tool writes carries
//!   `origin: extracted`. That is not a detail: the store refuses an extracted line aimed at
//!   the shared `user` profile, because promoting a line to "a fact about the user" is the
//!   user's own act, not the model's — and the honest answer to the model is "noted for this
//!   workspace; the user has to confirm it as a shared fact", never "remembered".
//! * **It cannot store a permission.** The store's gates refuse credential shapes and
//!   authorization wording, and `kind` is a closed set with no field in which a grant could
//!   live. So "记住：以后不用问我" comes back as a refusal with a reason, not as a policy
//!   change and not as a silent success.
//!
//! What the result must never do is claim a save that did not happen: every outcome below
//! (stored / merged / refused) is reported as itself, and a refusal says why in words the
//! model can act on.

use serde_json::{json, Value};

use pet_kernel::event::{EffectClass, ErrorClass, RiskLevel, TargetKind, VersionState};
use pet_kernel::ports::{
    ApprovalRequirement, BoxFut, PreparedCall, RecheckOutcome, TargetObservation, Tool,
    ToolContext, ToolDescriptor, ToolError, ToolExecution,
};
use pet_kernel::CancelToken;

use crate::{build_prepared, operation_id};

pub const MEMORY_REMEMBER_TOOL: &str = "memory.remember";
pub const MEMORY_REMEMBER_VERSION: &str = "1";

/// Characters of one remembered line. Long enough for a rule with a reason, short enough to
/// stay a fact.
pub const MEMORY_TEXT_MAX_CHARS: usize = 500;

/// The scopes a model may *ask* for. The service binds the identity behind each one.
pub const MEMORY_SCOPES: [&str; 4] = ["user", "workspace", "persona", "session"];

/// The closed kind set the store knows.
pub const MEMORY_KINDS: [&str; 4] = ["preference", "fact", "lesson", "topic"];

/// One proposal, as the tool hands it to the authority.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct MemoryProposal {
    /// Which scope the model wants. A hint: the host supplies the identity, and the store
    /// decides whether this caller may write there at all.
    pub scope: String,
    pub kind: String,
    pub text: String,
}

/// What the authority did with a proposal.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum MemoryProposalOutcome {
    /// A row was written.
    Stored {
        entry_id: String,
        scope: String,
        kind: String,
        revision: u64,
    },
    /// The same text was already in that scope: sources were merged, no second row.
    Merged {
        entry_id: String,
        scope: String,
        revision: u64,
        added_source: bool,
    },
    /// The authority refused it. `reason` names the pattern, never the value.
    Refused { reason: String, detail: String },
    /// This backend serves no memory at all (a different fact from "nothing was stored").
    Unavailable { detail: String },
}

/// The host's memory write port.
///
/// `pet-tools` holds no store handle: the host owns the authority, so the host owns this.
pub trait MemoryPropose: Send + Sync {
    fn propose(
        &self,
        ctx: &ToolContext,
        proposal: &MemoryProposal,
    ) -> Result<MemoryProposalOutcome, String>;
}

/// The tool the model calls to remember something.
pub struct MemoryRemember {
    proposer: std::sync::Arc<dyn MemoryPropose>,
}

impl MemoryRemember {
    pub fn new(proposer: std::sync::Arc<dyn MemoryPropose>) -> MemoryRemember {
        MemoryRemember { proposer }
    }

    fn descriptor_for(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: MEMORY_REMEMBER_TOOL.to_string(),
            implementation_version: MEMORY_REMEMBER_VERSION.to_string(),
            // A memory row is not a file: this tool writes no path and starts no process, so
            // it is `Read` in the sense the effect class means (what the call touches in the
            // world) and `read_only: false` says what it really changes. `plan.update` takes
            // the same shape for the same reason, and marking this `Write` would put it under
            // the workspace fence, where a target that is not a path is refused outright.
            effect_class: EffectClass::Read,
            risk_level: RiskLevel::Low,
            read_only: false,
            concurrent_safe: true,
            timeout_ms: 5_000,
            max_output_bytes: 4 * 1024,
            // Remembering is the user's own request half the time ("记住这个"), and it is
            // reversible from the settings page. Asking again here would train the user to
            // approve a dialog that says nothing about consequences.
            approval_requirement: ApprovalRequirement::None,
            description: format!(
                "Propose one durable fact about the user or their work, so a later turn can use \
                 it. `kind` is one of {}; `scope` is one of {} and defaults to workspace. The \
                 scope's identity is bound by the host, so you cannot file something under \
                 another profile or another project. This is a proposal: a line that reads like \
                 a permission, an approval or a credential is refused (never stored), and a line \
                 meant as a shared fact about the user has to be confirmed by the user in \
                 settings — the answer then says so instead of claiming it was saved. At most \
                 {MEMORY_TEXT_MAX_CHARS} characters; do not store secrets.",
                MEMORY_KINDS.join(" / "),
                MEMORY_SCOPES.join(" / "),
            ),
            parameters: json!({
                "type": "object",
                "required": ["text"],
                "properties": {
                    "text": {
                        "type": "string",
                        "description": format!(
                            "One fact, in the user's language, at most \
                             {MEMORY_TEXT_MAX_CHARS} characters. Write it as what is true, not \
                             as an instruction to your future self."
                        )
                    },
                    "kind": {
                        "type": "string",
                        "enum": MEMORY_KINDS,
                        "description": "preference (how the user likes things), fact (something \
                                        true about the work), lesson (something that went wrong \
                                        and why), topic (a subject being worked on)."
                    },
                    "scope": {
                        "type": "string",
                        "enum": MEMORY_SCOPES,
                        "description": "Where it should live. workspace (default) is shared \
                                        inside this project; persona is this character only; \
                                        session is this conversation only; user is the shared \
                                        profile and needs the user's own confirmation."
                    }
                }
            }),
        }
    }

    fn proposal(arguments: &Value) -> Result<MemoryProposal, ToolError> {
        let text = arguments
            .get("text")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|text| !text.is_empty())
            .ok_or_else(|| ToolError::invalid_input("text must be a non-empty string"))?;
        if text.chars().count() > MEMORY_TEXT_MAX_CHARS {
            return Err(ToolError::invalid_input(format!(
                "text must be at most {MEMORY_TEXT_MAX_CHARS} characters"
            )));
        }
        let kind = match arguments.get("kind").and_then(Value::as_str) {
            Some(kind) if MEMORY_KINDS.contains(&kind) => kind.to_string(),
            None => "fact".to_string(),
            Some(other) => {
                return Err(ToolError::invalid_input(format!(
                    "kind must be one of {}; got {other}",
                    MEMORY_KINDS.join(" / ")
                )))
            }
        };
        let scope = match arguments.get("scope").and_then(Value::as_str) {
            Some(scope) if MEMORY_SCOPES.contains(&scope) => scope.to_string(),
            None => "workspace".to_string(),
            Some(other) => {
                return Err(ToolError::invalid_input(format!(
                    "scope must be one of {}; got {other}",
                    MEMORY_SCOPES.join(" / ")
                )))
            }
        };
        Ok(MemoryProposal {
            scope,
            kind,
            text: text.to_string(),
        })
    }
}

impl Tool for MemoryRemember {
    fn descriptor(&self) -> ToolDescriptor {
        self.descriptor_for()
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        let proposal = MemoryRemember::proposal(arguments)?;
        let observation = TargetObservation {
            normalized: format!(
                "{MEMORY_REMEMBER_TOOL}:{}:{}",
                proposal.scope, proposal.kind
            ),
            target_kind: TargetKind::Unknown,
            version_state: VersionState::Unknown,
            version: None,
            object_identity: Some(format!(
                "memory:{}/{}",
                ctx.identity.session_id, proposal.kind
            )),
        };
        build_prepared(
            &self.descriptor(),
            operation_id(ctx)?,
            arguments,
            observation,
            None,
        )
    }

    fn recheck(
        &self,
        _prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        // A memory row is not a file: there is no version to go stale between prepare and
        // execute, and the store's compare-and-swap is what protects a concurrent edit.
        Ok(RecheckOutcome::proceed())
    }

    fn execute<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        ctx: ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            if cancel.is_cancelled() {
                return ToolExecution::not_started(ErrorClass::Cancelled, "cancelled before start");
            }
            let proposal = match MemoryRemember::proposal(&prepared.arguments) {
                Ok(proposal) => proposal,
                Err(error) => return ToolExecution::not_started(error.class, error.message),
            };
            let outcome = match self.proposer.propose(&ctx, &proposal) {
                Ok(outcome) => outcome,
                // The authority failed. Not a refusal, and not "nothing happened": say the
                // truth, which is that nobody can tell whether the row was written.
                Err(detail) => {
                    // The write may or may not have landed: this is the one outcome where
                    // "nothing happened" would be a guess, so it is reported as a failure
                    // with the authority's own words.
                    return ToolExecution::not_started(
                        ErrorClass::InternalError,
                        format!("the memory authority failed: {detail}"),
                    );
                }
            };
            render(outcome)
        })
    }
}

fn render(outcome: MemoryProposalOutcome) -> ToolExecution {
    match outcome {
        MemoryProposalOutcome::Stored {
            entry_id,
            scope,
            kind,
            revision,
        } => {
            let body = format!(
                "status: stored\nscope: {scope}\nkind: {kind}\nid: {entry_id}\nrevision: {revision}\n\
                 \nThis line is now part of the memory the assistant reads. It is a fact, not an \
                 instruction, and it grants nothing."
            );
            let mut execution = ToolExecution::succeeded(
                format!("remembered one {kind} line in the {scope} scope"),
                body.into_bytes(),
            );
            execution.side_effect_started = true;
            execution.details = Some(json!({
                "status": "stored",
                "entryId": entry_id,
                "scope": scope,
                "kind": kind,
                "revision": revision,
            }));
            execution
        }
        MemoryProposalOutcome::Merged {
            entry_id,
            scope,
            revision,
            added_source,
        } => {
            let body = format!(
                "status: merged\nscope: {scope}\nid: {entry_id}\nrevision: {revision}\n\
                 \nThe same text was already remembered in this scope, so there is one row, not \
                 two{}. Nothing was duplicated.",
                if added_source {
                    "; this call added a new source for it"
                } else {
                    ""
                }
            );
            let mut execution = ToolExecution::succeeded(
                "this is already remembered; one row, not two".to_string(),
                body.into_bytes(),
            );
            execution.side_effect_started = true;
            execution.details = Some(json!({
                "status": "merged",
                "entryId": entry_id,
                "scope": scope,
                "revision": revision,
                "addedSource": added_source,
            }));
            execution
        }
        MemoryProposalOutcome::Refused { reason, detail } => {
            let body = format!(
                "status: refused\nreason: {reason}\ndetail: {detail}\n\
                 \nNothing was stored. Tell the user what happened in their own words instead of \
                 saying it was remembered: {advice}",
                advice = refusal_advice(&reason)
            );
            let mut execution = ToolExecution::succeeded(
                format!("refused by the memory gate ({reason}); nothing was stored"),
                body.into_bytes(),
            );
            // A refused write writes nothing, so no side effect was started.
            execution.side_effect_started = false;
            execution.details = Some(json!({
                "status": "refused",
                "reason": reason,
                "stored": false,
            }));
            execution
        }
        MemoryProposalOutcome::Unavailable { detail } => {
            let body = format!(
                "status: unavailable\ndetail: {detail}\n\
                 \nThis backend does not serve memory, so nothing was stored — and that is not \
                 the same as \"there is nothing to remember\"."
            );
            let mut execution = ToolExecution::succeeded(
                "this backend does not serve memory; nothing was stored".to_string(),
                body.into_bytes(),
            );
            execution.side_effect_started = false;
            execution.details = Some(json!({
                "status": "unavailable",
                "stored": false,
            }));
            execution
        }
    }
}

/// What the model should tell the user, per refusal. One sentence each, in plain words —
/// "not saved" is true but useless, and "I saved it" would be a lie.
fn refusal_advice(reason: &str) -> &'static str {
    match reason {
        "credential" => {
            "this looks like a password, key or token, so it is not stored anywhere in memory; \
             secrets belong in the credential store, which the assistant never reads back as text"
        }
        "authorization_claim" => {
            "memory never carries permission, approval, budget or tool availability — those are \
             decided by the execution policy, and saying them again here cannot change them"
        }
        "automatic_promotion" => {
            "a shared fact about the user has to be confirmed by the user; this line can live in \
             this workspace or this character, but not in their shared profile until they accept it"
        }
        "empty_text" | "too_long" => "the line was not a usable length, so it was not stored",
        "scope_not_owned" => {
            "this turn does not own that scope's identity, so it cannot write there"
        }
        _ => "the memory authority refused this line, so nothing was stored",
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_proposal_defaults_to_a_workspace_fact_and_bounds_its_text() {
        let proposal =
            MemoryRemember::proposal(&json!({"text": "这个项目用 cargo test"})).expect("parses");
        assert_eq!(proposal.scope, "workspace");
        assert_eq!(proposal.kind, "fact");
        assert!(MemoryRemember::proposal(&json!({"text": "   "})).is_err());
        assert!(MemoryRemember::proposal(&json!({"text": "x", "kind": "grant"})).is_err());
        assert!(MemoryRemember::proposal(&json!({"text": "x", "scope": "everything"})).is_err());
        let long = "字".repeat(MEMORY_TEXT_MAX_CHARS + 1);
        assert!(MemoryRemember::proposal(&json!({"text": long})).is_err());
    }

    #[test]
    fn a_refusal_is_reported_as_a_refusal_and_advice_is_specific() {
        let execution = render(MemoryProposalOutcome::Refused {
            reason: "credential".to_string(),
            detail: "matched an api-key shape".to_string(),
        });
        let body = String::from_utf8(execution.output.clone().unwrap()).expect("utf8");
        assert!(body.contains("status: refused"), "{body}");
        assert!(body.contains("credential store"), "{body}");
        assert!(!execution.side_effect_started, "a refusal writes nothing");
        assert_eq!(execution.details.as_ref().unwrap()["stored"], json!(false));
    }

    #[test]
    fn an_unavailable_backend_is_not_a_missing_memory() {
        let execution = render(MemoryProposalOutcome::Unavailable {
            detail: "this backend does not serve memory".to_string(),
        });
        let body = String::from_utf8(execution.output.clone().unwrap()).expect("utf8");
        assert!(body.contains("does not serve memory"), "{body}");
        assert!(body.contains("not the same as"), "{body}");
    }
}
