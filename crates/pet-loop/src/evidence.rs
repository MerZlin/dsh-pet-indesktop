//! Read-only machine evidence for an unknown operation (D4.5-A1, `durability.md` U3).
//!
//! A1 left one landing point for a `manual_required` unknown — a person — and left
//! one promise open: `contracts/durability.md` §3.2 (U3) and the `UR-FILE` /
//! `UR-IDEMPOTENCY` reconcile paths in `contracts/fixtures/events/unknown-recovery.json`
//! both say a reconcile may produce **evidence** (a file-version check or an
//! idempotency-key lookup). This module is that promise, and nothing more:
//!
//! * every judgement here is a **read**: the target file is opened and hashed, the
//!   durable log is listed. No tool is dispatched, no model is called, and the
//!   operation is never replayed;
//! * four answers are distinguished, and only the first one can close anything:
//!   `matched` (evidence exists and agrees), `mismatched` (evidence exists and
//!   disagrees), `inconclusive` (the evidence could not be read — an IO error, a
//!   directory where a file was expected, a durable row whose envelope no longer
//!   decodes), and `missing` (there was nothing to read). "Could not read" is
//!   deliberately **not** folded into "does not match": one is ignorance, the other is
//!   a finding, and only the second one may be shown to a user as a fact;
//! * it only ever resolves what it can prove. For a single recorded version there are
//!   exactly two provable states — the target still holds that version (`not_executed`)
//!   or the durable log already settled the operation successfully (`committed`). A
//!   digest that matches neither recorded value is `mismatched`, which is
//!   `manual_required` per `UR-FILE`'s third row; this module never guesses `committed`
//!   from "the bytes changed", because nothing records what they should have become;
//! * it is a **whitelist**, not a relaxation. Only the (tool, effect) pairs in
//!   [`WHITELIST`] may be closed from a file-version check, and an idempotency lookup
//!   may only close an operation whose own settlement record this store already holds.
//!   Everything else keeps its `manual_required` and stays a person's decision.
//!
//! What the caller does with a [`Verdict::Matched`] is [`crate::reconcile`]'s job:
//! this module has no write path at all.

use std::io::ErrorKind;
use std::path::Path;

use serde::{Deserialize, Serialize};

use pet_kernel::canonical::sha256_digest;
use pet_kernel::event::{
    Category, EffectClass, EventEnvelope, ReconcileMethod, ResolvedState, TargetKind,
    ToolCallPayload, VersionState,
};
use pet_store::{OperationRow, Store};

/// One operation a machine is allowed to close from read-only evidence.
///
/// The list is deliberately tiny and read-only. A read left nothing to reconcile but
/// its own absence, so "the target still holds the bytes it read" is a complete
/// answer; a write or an exec is not on it, because "the bytes changed" cannot be
/// turned into "this operation is what changed them" without re-deriving the intent
/// or re-running the tool.
pub struct WhitelistEntry {
    pub tool_name: &'static str,
    pub effect_class: EffectClass,
}

pub const WHITELIST: &[WhitelistEntry] = &[
    WhitelistEntry {
        tool_name: "fs.read",
        effect_class: EffectClass::Read,
    },
    WhitelistEntry {
        tool_name: "doc.read",
        effect_class: EffectClass::Read,
    },
    WhitelistEntry {
        tool_name: "fs.list",
        effect_class: EffectClass::Read,
    },
    WhitelistEntry {
        tool_name: "fs.search",
        effect_class: EffectClass::Read,
    },
    WhitelistEntry {
        tool_name: "fs.glob",
        effect_class: EffectClass::Read,
    },
];

/// The whitelist entry that admits `(tool_name, effect_class)`, if any.
pub fn whitelist_for(
    tool_name: &str,
    effect_class: EffectClass,
) -> Option<&'static WhitelistEntry> {
    WHITELIST
        .iter()
        .find(|entry| entry.tool_name == tool_name && entry.effect_class == effect_class)
}

/// What a read-only check found, in terms a caller can act on.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", tag = "verdict")]
pub enum Verdict {
    /// The evidence exists, was readable, and proves this resolved state.
    Matched(Evidence),
    /// The evidence exists and was readable, and it does not agree.
    Mismatched {
        method: ReconcileMethod,
        detail: String,
        observed: String,
    },
    /// The evidence could not be read. Ignorance, not a finding.
    Inconclusive {
        method: Option<ReconcileMethod>,
        reason: String,
    },
    /// There was no evidence to read.
    Missing { reason: String },
}

impl Verdict {
    /// The short name this verdict is audited under. One name per answer, so a reader
    /// can tell "could not read" from "does not match" in the audit log.
    pub fn audit_kind(&self) -> &'static str {
        match self {
            Verdict::Matched(_) => "machine_evidence_matched",
            Verdict::Mismatched { .. } => "machine_evidence_mismatched",
            Verdict::Inconclusive { .. } => "machine_evidence_inconclusive",
            Verdict::Missing { .. } => "machine_evidence_missing",
        }
    }

    pub fn method(&self) -> Option<ReconcileMethod> {
        match self {
            Verdict::Matched(evidence) => Some(evidence.method),
            Verdict::Mismatched { method, .. } => Some(*method),
            Verdict::Inconclusive { method, .. } => *method,
            Verdict::Missing { .. } => None,
        }
    }

    /// The one-line reason a reader needs. `None` for a match, which carries its own
    /// evidence instead.
    pub fn reason(&self) -> Option<&str> {
        match self {
            Verdict::Matched(_) => None,
            Verdict::Mismatched { detail, .. } => Some(detail),
            Verdict::Inconclusive { reason, .. } => Some(reason),
            Verdict::Missing { reason } => Some(reason),
        }
    }
}

/// A finding strong enough to close an operation.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Evidence {
    pub method: ReconcileMethod,
    pub resolved_state: ResolvedState,
    /// What was read, in a form a person can re-check: the path and the digest for a
    /// file-version check, the durable record for an idempotency lookup.
    pub evidence_ref: String,
    /// What the check saw, in one sentence.
    pub detail: String,
}

/// Everything the evidence pass decided about one operation.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Evaluation {
    pub operation_id: String,
    pub tool_name: String,
    pub effect_class: Option<EffectClass>,
    pub verdict: Verdict,
    /// True only when the evidence matched **and** the whitelist admits the pair: the
    /// one and only shape that may be closed without a person.
    pub machine_closable: bool,
    /// Present when the evidence matched but the operation is not on the whitelist.
    pub refusal: Option<String>,
}

impl Evaluation {
    /// The evidence to close with, when this evaluation allows a machine closure.
    pub fn closable_evidence(&self) -> Option<&Evidence> {
        if !self.machine_closable {
            return None;
        }
        match &self.verdict {
            Verdict::Matched(evidence) => Some(evidence),
            _ => None,
        }
    }

    /// Every evaluation writes exactly one audit row, under the name of its own answer.
    pub fn audit(&self) -> (&'static str, serde_json::Value) {
        let kind = if self.refusal.is_some() {
            "machine_evidence_not_whitelisted"
        } else {
            self.verdict.audit_kind()
        };
        let detail = serde_json::json!({
            "operationId": self.operation_id,
            "toolName": self.tool_name,
            "effectClass": self.effect_class,
            "method": self.verdict.method(),
            "resolvedState": match &self.verdict {
                Verdict::Matched(evidence) => Some(evidence.resolved_state),
                _ => None,
            },
            "evidenceRef": match &self.verdict {
                Verdict::Matched(evidence) => Some(evidence.evidence_ref.clone()),
                _ => None,
            },
            "observed": match &self.verdict {
                Verdict::Mismatched { observed, .. } => Some(observed.clone()),
                _ => None,
            },
            "reason": self.refusal.clone().or_else(|| self.verdict.reason().map(str::to_string)),
        });
        (kind, detail)
    }
}

/// Reads what can be read about one operation and says which of the four answers it
/// is. Pure read: no event is written, no tool runs, no model is asked.
pub fn evaluate(store: &Store, operation: &OperationRow) -> Evaluation {
    let log = match store.read_all_events(&operation.session_id, &operation.branch_id) {
        Ok(events) => events,
        // A durable row that no longer decodes is *ignorance*, never a negative
        // finding: the record exists, this process simply cannot read it.
        Err(error) => {
            return Evaluation {
                operation_id: operation.operation_id.clone(),
                tool_name: String::new(),
                effect_class: None,
                verdict: Verdict::Inconclusive {
                    method: None,
                    reason: format!(
                        "the durable log of {}/{} could not be read, so no evidence record for \
                         this operation can be trusted: {error}",
                        operation.session_id, operation.branch_id
                    ),
                },
                machine_closable: false,
                refusal: None,
            }
        }
    };

    let call = operation_call(&log, &operation.operation_id);
    let tool_name = call
        .as_ref()
        .map(|call| call.tool_name.clone())
        .unwrap_or_default();
    let effect_class = call.as_ref().map(|call| call.effect_class);

    // 1. The store's own settlement record. It is the authority the row is only a
    //    projection of (`durability.md` §3.1), so a settled success here outranks a
    //    stale row state.
    let verdict = match settled_success(&log, &operation.operation_id) {
        Some(event) => Verdict::Matched(Evidence {
            method: ReconcileMethod::IdempotencyKeyLookup,
            resolved_state: ResolvedState::Committed,
            evidence_ref: format!(
                "store:events/{}/{}/{}",
                operation.session_id, operation.branch_id, event.event_id
            ),
            detail: format!(
                "the durable log already holds a successful settlement for {}",
                operation.operation_id
            ),
        }),
        None => match call {
            Some(call) => file_version(&call),
            None => Verdict::Missing {
                reason: format!(
                    "no tool_call record for {} in this durable log, so no target version was \
                     ever bound to it",
                    operation.operation_id
                ),
            },
        },
    };

    // 2. The whitelist decides whether a match may be used. A match for an operation
    //    nobody whitelisted stays a person's decision, and the refusal is recorded with
    //    its reason rather than dropped.
    let allowed = match &verdict {
        Verdict::Matched(evidence) => admission(evidence.method, &tool_name, effect_class)
            .map(|admitted| admitted == evidence.resolved_state)
            .unwrap_or(false),
        _ => false,
    };
    let refusal = match &verdict {
        Verdict::Matched(evidence) if !allowed => Some(format!(
            "{} ({:?}) is not on the machine-evidence whitelist, so {:?} may not close {} even \
             though the check matched",
            tool_name, effect_class, evidence.method, operation.operation_id
        )),
        _ => None,
    };

    Evaluation {
        operation_id: operation.operation_id.clone(),
        tool_name,
        effect_class,
        machine_closable: allowed,
        verdict,
        refusal,
    }
}

/// The resolved state a whitelisted closure is allowed to claim, if this method may
/// close this operation at all.
fn admission(
    method: ReconcileMethod,
    tool_name: &str,
    effect_class: Option<EffectClass>,
) -> Option<ResolvedState> {
    match method {
        // `UR-IDEMPOTENCY`: the key is the operationId, and the record read is this
        // store's own durability log — conclusive for whatever tool the operation ran,
        // because no other process can write a settlement under that id.
        ReconcileMethod::IdempotencyKeyLookup => Some(ResolvedState::Committed),
        // `UR-FILE`: only a read-only operation, and only the "nothing landed" answer.
        ReconcileMethod::FileVersionCheck => {
            let effect = effect_class?;
            whitelist_for(tool_name, effect).map(|_| ResolvedState::NotExecuted)
        }
        ReconcileMethod::ManualRequired => None,
    }
}

fn operation_call(log: &[EventEnvelope], operation_id: &str) -> Option<ToolCallPayload> {
    log.iter()
        .filter(|event| event.category == Category::ToolCall)
        .filter(|event| {
            event
                .payload
                .get("operationId")
                .and_then(|value| value.as_str())
                == Some(operation_id)
        })
        .find_map(|event| serde_json::from_value::<ToolCallPayload>(event.payload.clone()).ok())
}

/// The durable record that says this operation finished successfully.
///
/// Both halves have to agree: an `outcome=succeeded` result that is paired with its
/// call, or the `committed` transition. A late (`audit_only`) result is not a
/// settlement — it is reconcile material (§3.3) — and `outcome_unknown` never counts.
/// A later row that takes the success back wins, because the log is append-only and
/// the newest statement about the same operation is the one that stands.
fn settled_success<'a>(log: &'a [EventEnvelope], operation_id: &str) -> Option<&'a EventEnvelope> {
    let mut settled: Option<&EventEnvelope> = None;
    for event in log {
        if event
            .payload
            .get("operationId")
            .and_then(|value| value.as_str())
            != Some(operation_id)
        {
            continue;
        }
        match event.category {
            Category::ToolResult => {
                let outcome = event
                    .payload
                    .get("outcome")
                    .and_then(|value| value.as_str())
                    .unwrap_or("");
                let pair = event
                    .payload
                    .get("pairState")
                    .and_then(|value| value.as_str())
                    .unwrap_or("");
                let late = event
                    .payload
                    .get("lateNotice")
                    .and_then(|value| value.as_bool())
                    .unwrap_or(false);
                settled = if outcome == "succeeded" && pair == "paired" && !late {
                    Some(event)
                } else {
                    None
                };
            }
            Category::OperationTransition => {
                settled = Some(event).filter(|event| {
                    event
                        .payload
                        .get("toState")
                        .and_then(|value| value.as_str())
                        == Some("committed")
                });
            }
            _ => {}
        }
    }
    settled
}

/// What one read of the target found.
enum TargetRead {
    Present(String),
    Absent,
    Unreadable(String),
}

fn read_target(path: &str) -> TargetRead {
    match std::fs::metadata(Path::new(path)) {
        Ok(metadata) => {
            if !metadata.is_file() {
                return TargetRead::Unreadable(format!(
                    "{path} is no longer a regular file, so the version it holds cannot be \
                     compared with the one recorded"
                ));
            }
            match std::fs::read(Path::new(path)) {
                Ok(bytes) => TargetRead::Present(sha256_digest(&bytes)),
                Err(error) => TargetRead::Unreadable(format!("{path} could not be read: {error}")),
            }
        }
        Err(error) if error.kind() == ErrorKind::NotFound => TargetRead::Absent,
        Err(error) => TargetRead::Unreadable(format!("{path} could not be read: {error}")),
    }
}

/// `UR-FILE`: compare the target with the one version the intent recorded.
fn file_version(call: &ToolCallPayload) -> Verdict {
    let method = ReconcileMethod::FileVersionCheck;
    let Some(path) = call.target.normalized_target.clone() else {
        return Verdict::Missing {
            reason: format!(
                "{} recorded no normalized target, so there is no file to check",
                call.tool_name
            ),
        };
    };
    if call.target.target_kind != TargetKind::File {
        return Verdict::Missing {
            reason: format!(
                "{} was bound to a {:?} target, which has no file version to compare",
                call.tool_name, call.target.target_kind
            ),
        };
    }
    let recorded = match call.target.version_state {
        Some(VersionState::Present) => match call.target.target_version.clone().flatten() {
            Some(digest) => Some(digest),
            // `present` without a digest is not a version binding (§3.4).
            None => {
                return Verdict::Missing {
                    reason: format!(
                        "{} was bound to a present target with no recorded digest, so there is \
                         no version to compare",
                        call.tool_name
                    ),
                }
            }
        },
        Some(VersionState::Absent) => None,
        Some(VersionState::Unknown) | None => {
            return Verdict::Missing {
                reason: format!(
                    "{} recorded no usable target version (versionState={:?})",
                    call.tool_name, call.target.version_state
                ),
            }
        }
    };

    match read_target(&path) {
        TargetRead::Unreadable(reason) => Verdict::Inconclusive {
            method: Some(method),
            reason,
        },
        TargetRead::Present(now) => match recorded {
            Some(recorded) if recorded == now => Verdict::Matched(Evidence {
                method,
                resolved_state: ResolvedState::NotExecuted,
                evidence_ref: format!("file:{path}#{now}"),
                detail: format!(
                    "{path} still holds the version {} read, so the operation left no bytes",
                    call.tool_name
                ),
            }),
            Some(recorded) => Verdict::Mismatched {
                method,
                detail: format!(
                    "{path} reads {now}, which matches neither the version {} was authorized \
                     against ({recorded}) nor anything else this store records, so nothing can \
                     say which operation wrote these bytes",
                    call.tool_name
                ),
                observed: format!("file:{path}#{now}"),
            },
            None => Verdict::Mismatched {
                method,
                detail: format!(
                    "{path} did not exist when {} was authorized and now holds {now}, so it \
                     cannot be shown that the operation left nothing behind",
                    call.tool_name
                ),
                observed: format!("file:{path}#{now}"),
            },
        },
        TargetRead::Absent => match recorded {
            None => Verdict::Matched(Evidence {
                method,
                resolved_state: ResolvedState::NotExecuted,
                evidence_ref: format!("file:{path}#absent"),
                detail: format!(
                    "{path} did not exist when {} was authorized and does not exist now",
                    call.tool_name
                ),
            }),
            Some(recorded) => Verdict::Mismatched {
                method,
                detail: format!(
                    "{path} holds {recorded} in this store's record but is gone now, so the \
                     missing bytes have no owner"
                ),
                observed: format!("file:{path}#absent"),
            },
        },
    }
}
