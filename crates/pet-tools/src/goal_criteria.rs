//! What a goal criterion's `evidence` must contain — one description, three readers.
//!
//! A criterion is only worth recording when something can later judge it, and what can be
//! judged is decided by the kind's evaluator: the artifact verifier reads `path` and an
//! `expect` object over [`ARTIFACT_EXPECT_KEYS`], the rubric verifier reads a pinned
//! `rubricRef`/`judgeRef`/`rubricSha`, and a manual criterion is a person's attestation.
//! That shape was spelled three times before this module existed — the tool declaration
//! described it in prose, the acceptance gate checked presence only, and the artifact
//! verifier refused unknown `expect` keys *after* the goal was created (a goal that could
//! never pass). The three answers now come from here:
//!
//! * [`criteria_schema`] is what `goal.create` declares to the model;
//! * [`validate_evidence`] is what the acceptance gate runs before a goal is recorded;
//! * [`ARTIFACT_EXPECT_KEYS`] is what the artifact verifier will actually evaluate.
//!
//! A refusal names the field, the shape that field takes and the keys it may carry, and it
//! always states the honest way out: omit `criteria` and the goal waits for the user's
//! manual confirmation. Silence is what made the model guess; a sentence where an
//! expectation object belongs is not a check, and this module says so instead of accepting
//! it and failing the goal later.

use serde_json::{json, Value};

use pet_kernel::canonical::is_digest;

/// The most criteria one goal may carry, for the declaration and the gate alike.
pub const CRITERIA_LIMIT: usize = 8;

/// Every `expect` key the artifact verifier evaluates (`goals::service::evaluate_artifact`).
///
/// A key outside this list is refused at creation, because a goal whose expectation can
/// never be evaluated is a criterion nobody can ever meet.
pub const ARTIFACT_EXPECT_KEYS: [&str; 3] = ["exists", "sha256", "sizeMin"];

/// The way out that every refusal states: no usable machine check means no criteria.
const MANUAL_FALLBACK: &str = "If no machine-checkable condition fits, omit criteria entirely: \
     the goal then waits for the user to confirm the result manually.";

/// The artifact shape, stated once so the declaration and every refusal say the same thing.
const ARTIFACT_EXAMPLE: &str = "{\"path\": \"quarter-report.md\", \"expect\": {\"exists\": true, \
     \"sizeMin\": 1}}";

/// The criteria array `goal.create` declares.
///
/// Every field the acceptance gate checks has a type here, and `expect` is declared as the
/// object it must be — the shape the model had to guess before this existed.
pub fn criteria_schema() -> Value {
    json!({
        "type": "array",
        "maxItems": CRITERIA_LIMIT,
        "description": "Optional machine-checkable conditions. Omit the whole list when none \
            of the shapes below fits; the goal then waits for the user's manual confirmation.",
        "items": {
            "type": "object",
            "additionalProperties": false,
            "required": ["id", "statement", "required", "kind", "evidence", "independence"],
            "properties": {
                "id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Short, unique within this goal."
                },
                "statement": {
                    "type": "string",
                    "minLength": 1,
                    "description": "One sentence: what must hold."
                },
                "required": {
                    "type": "boolean",
                    "description": "The goal is complete only when every required criterion is met."
                },
                "kind": {
                    "enum": ["artifact", "rubric", "manual"],
                    "description": "artifact: a file the work must produce. rubric: a pinned \
                        rubric an independent judge evaluates. manual: the user confirms it; \
                        evidence is {}."
                },
                "evidence": {
                    "type": "object",
                    "additionalProperties": false,
                    "description": format!(
                        "artifact: {ARTIFACT_EXAMPLE} — expect is an object with at least one of \
                         exists, sha256, sizeMin. rubric: rubricRef, judgeRef, rubricSha. manual: {{}}."
                    ),
                    "properties": {
                        "path": {
                            "type": "string",
                            "minLength": 1,
                            "description": "artifact: workspace-relative path of the file the \
                                work must produce."
                        },
                        "expect": {
                            "type": "object",
                            "minProperties": 1,
                            "additionalProperties": false,
                            "description": "artifact: what must hold about that file. Only these \
                                keys are evaluated; a sentence here is not a check.",
                            "properties": {
                                "exists": {
                                    "type": "boolean",
                                    "description": "The file exists (false: it must not exist)."
                                },
                                "sha256": {
                                    "type": "string",
                                    "description": "Exact content digest, as sha256:<64 hex>."
                                },
                                "sizeMin": {
                                    "type": "integer",
                                    "minimum": 1,
                                    "description": "At least this many bytes."
                                }
                            }
                        },
                        "rubricRef": {
                            "type": "string",
                            "minLength": 1,
                            "description": "rubric: reference to the pinned rubric text."
                        },
                        "judgeRef": {
                            "type": "string",
                            "minLength": 1,
                            "description": "rubric: reference to the independent judge."
                        },
                        "rubricSha": {
                            "type": "string",
                            "description": "rubric: digest of the pinned rubric text, as \
                                sha256:<64 hex>."
                        }
                    }
                },
                "independence": {
                    "enum": ["machine", "user_attested"],
                    "description": "machine for artifact and rubric; user_attested for manual."
                }
            }
        }
    })
}

/// Checks one criterion's `evidence` against the shape its kind is evaluated by.
///
/// `kind` is the wire spelling (`artifact`, `rubric`, `manual`, `check`); an unknown kind is
/// the caller's to refuse, and falls through with the evidence object check only. The
/// messages are model-facing: a refusal here reaches the model as the tool result of its
/// `goal.create` call, so each one names the field, the usable shape and the fallback.
pub fn validate_evidence(kind: &str, id: &str, evidence: &Value) -> Result<(), String> {
    if !evidence.is_object() {
        return Err(format!(
            "criterion {id} ({kind}) needs evidence to be an object, not {}",
            describe(evidence)
        ));
    }
    match kind {
        "artifact" => validate_artifact(id, evidence),
        "rubric" => validate_rubric(id, evidence),
        "check" => validate_check(id, evidence),
        _ => Ok(()),
    }
}

fn validate_artifact(id: &str, evidence: &Value) -> Result<(), String> {
    if evidence["path"]
        .as_str()
        .is_none_or(|value| value.is_empty())
    {
        return Err(format!(
            "criterion {id} (artifact) needs evidence.path: the workspace-relative file the \
             work must produce, as a non-empty string. For example {ARTIFACT_EXAMPLE}. \
             {MANUAL_FALLBACK}"
        ));
    }
    let Some(expect) = evidence["expect"].as_object() else {
        return Err(format!(
            "criterion {id} (artifact) needs evidence.expect to be an object with at least one \
             of exists, sha256, sizeMin, for example {ARTIFACT_EXAMPLE}; got {}. A sentence in \
             expect is not a check the harness can run. {MANUAL_FALLBACK}",
            describe(&evidence["expect"])
        ));
    };
    if expect.is_empty() {
        return Err(format!(
            "criterion {id} (artifact) has an empty evidence.expect: state at least one of \
             exists, sha256, sizeMin, for example {ARTIFACT_EXAMPLE}. {MANUAL_FALLBACK}"
        ));
    }
    let mut unsupported: Vec<&str> = expect
        .keys()
        .map(String::as_str)
        .filter(|key| !ARTIFACT_EXPECT_KEYS.contains(key))
        .collect();
    unsupported.sort_unstable();
    if !unsupported.is_empty() {
        return Err(format!(
            "criterion {id} (artifact) has expectation key(s) {} that the artifact verifier \
             cannot evaluate; it evaluates only {}. {MANUAL_FALLBACK}",
            unsupported.join(", "),
            ARTIFACT_EXPECT_KEYS.join(", ")
        ));
    }
    if expect.contains_key("exists") && expect["exists"].as_bool().is_none() {
        return Err(format!(
            "criterion {id} (artifact) needs evidence.expect.exists to be true or false, got {}. \
             {MANUAL_FALLBACK}",
            describe(&expect["exists"])
        ));
    }
    if expect.contains_key("sha256") && !expect["sha256"].as_str().is_some_and(is_digest) {
        return Err(format!(
            "criterion {id} (artifact) needs evidence.expect.sha256 to be a sha256:<64 hex> \
             digest, got {}. A digest is only knowable once the file exists; use exists and \
             sizeMin while it does not, or omit criteria. {MANUAL_FALLBACK}",
            describe(&expect["sha256"])
        ));
    }
    if expect.contains_key("sizeMin") && expect["sizeMin"].as_u64().is_none_or(|bytes| bytes == 0) {
        return Err(format!(
            "criterion {id} (artifact) needs evidence.expect.sizeMin to be a positive byte \
             count, got {}. {MANUAL_FALLBACK}",
            describe(&expect["sizeMin"])
        ));
    }
    Ok(())
}

fn validate_rubric(id: &str, evidence: &Value) -> Result<(), String> {
    for field in ["rubricRef", "judgeRef"] {
        if evidence[field]
            .as_str()
            .is_none_or(|value| value.is_empty())
        {
            return Err(format!(
                "criterion {id} (rubric) needs evidence.{field}: a reference to the pinned \
                 rubric and to the independent judge that evaluates it. {MANUAL_FALLBACK}"
            ));
        }
    }
    if !evidence["rubricSha"].as_str().is_some_and(is_digest) {
        return Err(format!(
            "criterion {id} (rubric) needs evidence.rubricSha: the sha256:<64 hex> digest of \
             the pinned rubric text, got {}. {MANUAL_FALLBACK}",
            describe(&evidence["rubricSha"])
        ));
    }
    Ok(())
}

fn validate_check(id: &str, evidence: &Value) -> Result<(), String> {
    let command_ok = evidence["command"].as_array().is_some_and(|items| {
        !items.is_empty()
            && items
                .iter()
                .all(|item| item.as_str().is_some_and(|text| !text.is_empty()))
    });
    if !command_ok
        || evidence["cwd"].as_str().is_none_or(|text| text.is_empty())
        || evidence["timeoutMs"]
            .as_u64()
            .is_none_or(|value| value == 0)
        || evidence["maxOutputBytes"]
            .as_u64()
            .is_none_or(|value| value == 0)
        || evidence["expectedExit"]
            .as_i64()
            .and_then(|value| i32::try_from(value).ok())
            .is_none()
    {
        return Err(format!(
            "criterion {id} (check) needs evidence.command (a non-empty argv), evidence.cwd, \
             evidence.timeoutMs and evidence.maxOutputBytes above zero, and evidence.expectedExit \
             as an i32"
        ));
    }
    Ok(())
}

/// How a value reads inside a refusal: its type, plus the text when there is one.
fn describe(value: &Value) -> String {
    let kind = match value {
        Value::Null => "null",
        Value::Bool(_) => "a boolean",
        Value::Number(_) => "a number",
        Value::String(_) => "a string",
        Value::Array(_) => "an array",
        Value::Object(_) => "an object",
    };
    match value {
        Value::String(text) => {
            let shortened: String = text.chars().take(96).collect();
            format!("{kind} {shortened:?}")
        }
        _ => kind.to_string(),
    }
}
