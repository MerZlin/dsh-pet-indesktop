//! W30-N07: the three contract documents must accept the *same* fifth terminal state.
//!
//! `contracts/turn-lifecycle.schema.json`, `contracts/events.schema.json` and
//! `contracts/ipc.schema.json` each enumerate the terminal state independently, so the
//! failure this file guards against is not "the value is missing from one of them" — it is
//! a document drifting from the other two, and a value that one document accepts while
//! another rejects on different terms.
//!
//! The samples are validated against the shipped files, unmodified, through a real JSON
//! Schema engine. Each case targets one `$defs` node and carries that document's own
//! `$defs` over verbatim, so a `$ref` resolves against what ships rather than against a
//! restatement of it. Whatever is *not* asserted here is structural: `xtask check` proves
//! the files equal their declarations, and this file proves what those declarations mean.
//!
//! What the fifth state must and must not say is the ruling's boundary, not a choice made
//! here: an answer was delivered (`delivered_unverified`), nothing independently judged it
//! (`verificationId` explicitly null), and it is not a place for a cancelled turn, a budget
//! wrap-up, a declared criterion that could not be judged, or a borrowed success/failure
//! code.

use std::path::PathBuf;

use serde_json::{json, Value};

fn contracts_dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .and_then(|path| path.parent())
        .expect("workspace root")
        .join("contracts")
}

fn load(name: &str) -> Value {
    let path = contracts_dir().join(name);
    let text = std::fs::read_to_string(&path)
        .unwrap_or_else(|error| panic!("cannot read {}: {error}", path.display()));
    serde_json::from_str(&text).unwrap_or_else(|error| panic!("{}: {error}", path.display()))
}

/// A validator for one `$defs` node of a shipped contract document.
fn def_validator(schema: &Value, def: &str) -> jsonschema::Validator {
    let defs = schema
        .get("$defs")
        .cloned()
        .unwrap_or_else(|| panic!("the document declares $defs so {def} can be referred to"));
    jsonschema::validator_for(&json!({
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$ref": format!("#/$defs/{def}"),
        "$defs": defs,
    }))
    .unwrap_or_else(|error| panic!("{def} does not compile: {error}"))
}

fn schema_errors(validator: &jsonschema::Validator, instance: &Value) -> Vec<String> {
    validator
        .iter_errors(instance)
        .map(|error| format!("{error} at {}", error.instance_path))
        .collect()
}

#[track_caller]
fn accept(validator: &jsonschema::Validator, instance: &Value, what: &str) {
    let errors = schema_errors(validator, instance);
    assert!(
        errors.is_empty(),
        "{what} must be schema-valid:\n{}\ninstance: {}",
        errors.join("\n"),
        serde_json::to_string_pretty(instance).unwrap_or_default()
    );
}

#[track_caller]
fn reject(validator: &jsonschema::Validator, instance: &Value, what: &str) {
    let errors = schema_errors(validator, instance);
    assert!(
        !errors.is_empty(),
        "{what} must be rejected but the shipped schema accepted it: {}",
        serde_json::to_string_pretty(instance).unwrap_or_default()
    );
}

const DECIDED_AT: &str = "2026-11-17T00:00:00Z";

fn digest() -> String {
    format!("sha256:{}", "0".repeat(64))
}

fn settled_quiescence() -> Value {
    json!({
        "cancelRequested": false,
        "logicalResultSettled": true,
        "executionQuiescent": true,
        "sideEffectUnknown": false,
    })
}

fn bounded_finalization(attempts: u8) -> Value {
    json!({
        "attempts": attempts,
        "phaseRequired": true,
        "phaseCompleted": true,
        "deadlineMs": 1000,
        "elapsedMs": 10,
    })
}

/// The legal fifth-state `terminalPayload`, before any case mutates it.
fn terminal_payload() -> Value {
    json!({
        "turnId": "turn:t1",
        "terminalState": "delivered_unverified",
        "reasonCodes": [{
            "code": "delivered_without_criteria",
            "detail": "no verify spec was submitted with this turn",
        }],
        "loopExit": {"condition": "delivery_without_verification", "decidedAt": DECIDED_AT},
        "quiescence": settled_quiescence(),
        "finalization": bounded_finalization(0),
        "projectionDigest": digest(),
        "verificationId": null,
        "partialResultsRef": null,
        "pendingItems": [],
        "budgetSnapshotRef": null,
    })
}

/// The legal fifth-state `payloadTurnTerminal` of the events contract.
fn event_payload() -> Value {
    json!({
        "turnId": "turn:t1",
        "terminalState": "delivered_unverified",
        "reasonCodes": [{
            "code": "delivered_without_criteria",
            "detail": "no verify spec was submitted with this turn",
        }],
        "verificationId": null,
    })
}

/// The legal fifth-state `sessionTerminalRef` of the IPC contract.
fn ipc_reference() -> Value {
    json!({
        "turnId": "turn:t1",
        "terminalState": "delivered_unverified",
        "recordedAt": DECIDED_AT,
    })
}

fn validators() -> Vec<(&'static str, jsonschema::Validator)> {
    let lifecycle = load("turn-lifecycle.schema.json");
    let events = load("events.schema.json");
    let ipc = load("ipc.schema.json");
    vec![
        (
            "turn-lifecycle",
            def_validator(&lifecycle, "terminalPayload"),
        ),
        ("events", def_validator(&events, "payloadTurnTerminal")),
        ("ipc", def_validator(&ipc, "sessionTerminalRef")),
    ]
}

fn with_state(instance: &Value, state: &str) -> Value {
    let mut next = instance.clone();
    next["terminalState"] = json!(state);
    next
}

// ---------------------------------------------------------------------------
// 1. All three documents accept the same fifth state.
// ---------------------------------------------------------------------------

#[test]
fn all_three_contracts_accept_the_fifth_state() {
    let lifecycle = terminal_payload();
    let events = event_payload();
    let ipc = ipc_reference();
    for (name, validator) in validators() {
        let sample = match name {
            "turn-lifecycle" => &lifecycle,
            "events" => &events,
            _ => &ipc,
        };
        accept(&validator, sample, name);
    }
}

// ---------------------------------------------------------------------------
// 2. There is no sixth state, and no document invents its own spelling.
// ---------------------------------------------------------------------------

#[test]
fn no_contract_accepts_a_sixth_state() {
    let lifecycle = terminal_payload();
    let events = event_payload();
    let ipc = ipc_reference();
    for (name, validator) in validators() {
        for state in [
            "delivered_unjudged",
            "partial",
            "completed_unverified",
            "aborted",
        ] {
            let sample = match name {
                "turn-lifecycle" => with_state(&lifecycle, state),
                "events" => with_state(&events, state),
                _ => with_state(&ipc, state),
            };
            reject(
                &validator,
                &sample,
                &format!("{name}: terminalState={state:?}"),
            );
        }
    }
}

// ---------------------------------------------------------------------------
// 3. The verification reference: explicit null, never a value, never absent.
// ---------------------------------------------------------------------------

#[test]
fn the_two_payloads_that_carry_a_verification_reference_require_it_null() {
    for (name, validator) in validators() {
        let base = match name {
            "turn-lifecycle" => terminal_payload(),
            "events" => event_payload(),
            _ => continue,
        };

        let mut with_value = base.clone();
        with_value["verificationId"] = json!("verification:v1");
        reject(
            &validator,
            &with_value,
            &format!("{name}: verificationId carrying a value"),
        );

        let mut explicit_null = base.clone();
        explicit_null["verificationId"] = json!(null);
        accept(
            &validator,
            &explicit_null,
            &format!("{name}: explicit null"),
        );

        let mut absent = base;
        if let Some(object) = absent.as_object_mut() {
            object.remove("verificationId");
        }
        reject(
            &validator,
            &absent,
            &format!("{name}: verificationId omitted"),
        );
    }
}

// ---------------------------------------------------------------------------
// 4. The wrong exit condition is rejected — five exits, one mapping.
// ---------------------------------------------------------------------------

#[test]
fn the_new_state_admits_only_its_own_exit_condition() {
    let (_, validator) = validators()
        .into_iter()
        .find(|(name, _)| *name == "turn-lifecycle")
        .expect("turn-lifecycle is registered");

    for condition in [
        "verified_complete",
        "cannot_continue",
        "user_cancel",
        "budget_triggered",
    ] {
        let mut sample = terminal_payload();
        sample["loopExit"]["condition"] = json!(condition);
        reject(
            &validator,
            &sample,
            &format!("delivered_unverified with loopExit.condition={condition}"),
        );
    }

    let mut sample = terminal_payload();
    sample["loopExit"]["condition"] = json!("delivery_without_verification");
    accept(
        &validator,
        &sample,
        "delivered_unverified with its own exit",
    );
}

// ---------------------------------------------------------------------------
// 5. Reason codes are closed per state: no success code, no failure code.
// ---------------------------------------------------------------------------

#[test]
fn the_new_state_admits_only_its_own_reason_code() {
    for (name, validator) in validators() {
        if name == "ipc" {
            continue;
        }
        let mut base = if name == "turn-lifecycle" {
            terminal_payload()
        } else {
            event_payload()
        };
        for code in [
            "completed_verified",
            "verification_inconclusive",
            "verification_failed",
            "provider_error",
            "user_cancelled",
            "budget_tokens",
        ] {
            base["reasonCodes"] = json!([{"code": code, "detail": "borrowed from another state"}]);
            reject(&validator, &base, &format!("{name}: reason code {code}"));
        }

        // The right code, mixed with a foreign one, is still a mixed record.
        base["reasonCodes"] = json!([
            {"code": "delivered_without_criteria", "detail": "no criterion was declared"},
            {"code": "completed_verified", "detail": "and the model said it worked"},
        ]);
        reject(&validator, &base, &format!("{name}: mixed reason codes"));
    }
}

#[test]
fn the_new_states_reason_code_must_name_what_was_missing() {
    let (_, validator) = validators()
        .into_iter()
        .find(|(name, _)| *name == "turn-lifecycle")
        .expect("turn-lifecycle is registered");
    let mut sample = terminal_payload();
    sample["reasonCodes"] = json!([{"code": "delivered_without_criteria"}]);
    reject(&validator, &sample, "a code with no detail");

    let mut empty = terminal_payload();
    empty["reasonCodes"] = json!([{"code": "delivered_without_criteria", "detail": ""}]);
    reject(&validator, &empty, "a code with a blank detail");
}

// ---------------------------------------------------------------------------
// 6. What the fifth state must never swallow.
// ---------------------------------------------------------------------------

#[test]
fn the_new_state_cannot_dress_up_cancel_budget_or_an_unresolved_effect() {
    let (_, validator) = validators()
        .into_iter()
        .find(|(name, _)| *name == "turn-lifecycle")
        .expect("turn-lifecycle is registered");

    let mutations: [(&str, &str, Value); 5] = [
        ("cancel", "quiescence/cancelRequested", json!(true)),
        (
            "unresolved side effect",
            "quiescence/sideEffectUnknown",
            json!(true),
        ),
        (
            "unsettled execution",
            "quiescence/executionQuiescent",
            json!(false),
        ),
        ("budget wrap-up", "budgetSnapshotRef", json!("budget:b1")),
        (
            "unrequired finalization",
            "finalization/phaseRequired",
            json!(false),
        ),
    ];
    for (label, path, value) in mutations {
        let mut sample = terminal_payload();
        let mut cursor = &mut sample;
        for segment in path.split('/') {
            cursor = cursor.get_mut(segment).unwrap_or_else(|| {
                panic!("{path} is not a path into the terminal payload");
            });
        }
        *cursor = value;
        reject(&validator, &sample, label);
    }
}

// ---------------------------------------------------------------------------
// 7. The four accepted states are still accepted, unchanged.
// ---------------------------------------------------------------------------

#[test]
fn the_four_accepted_states_still_pass() {
    let lifecycle = load("turn-lifecycle.schema.json");
    let terminal = def_validator(&lifecycle, "terminalPayload");
    let events = load("events.schema.json");
    let event_terminal = def_validator(&events, "payloadTurnTerminal");

    let completed = json!({
        "turnId": "turn:t1",
        "terminalState": "completed",
        "reasonCodes": [{"code": "completed_verified"}],
        "loopExit": {"condition": "verified_complete", "decidedAt": DECIDED_AT},
        "quiescence": settled_quiescence(),
        "finalization": bounded_finalization(1),
        "projectionDigest": digest(),
        "verificationId": "verification:v1",
        "partialResultsRef": null,
        "pendingItems": [],
        "budgetSnapshotRef": null,
    });
    accept(&terminal, &completed, "completed");

    let failed = json!({
        "turnId": "turn:t1",
        "terminalState": "failed",
        "reasonCodes": [{"code": "provider_error", "detail": "the provider answered 500"}],
        "loopExit": {"condition": "cannot_continue", "decidedAt": DECIDED_AT},
        "quiescence": settled_quiescence(),
        "finalization": bounded_finalization(0),
        "projectionDigest": digest(),
        "verificationId": null,
        "partialResultsRef": null,
        "pendingItems": [],
        "budgetSnapshotRef": null,
    });
    accept(&terminal, &failed, "failed");

    let cancelled = json!({
        "turnId": "turn:t1",
        "terminalState": "cancelled",
        "reasonCodes": [{"code": "user_cancelled", "detail": "the user pressed stop"}],
        "loopExit": {"condition": "user_cancel", "decidedAt": DECIDED_AT},
        "quiescence": {
            "cancelRequested": true,
            "logicalResultSettled": true,
            "executionQuiescent": true,
            "sideEffectUnknown": false,
        },
        "finalization": {"attempts": 0, "phaseRequired": false, "phaseCompleted": false},
        "projectionDigest": digest(),
        "verificationId": null,
        "partialResultsRef": null,
        "pendingItems": [],
        "budgetSnapshotRef": null,
    });
    accept(&terminal, &cancelled, "cancelled");

    let budget = json!({
        "turnId": "turn:t1",
        "terminalState": "budget_exhausted",
        "reasonCodes": [{"code": "budget_tokens", "detail": "the token budget was spent"}],
        "loopExit": {"condition": "budget_triggered", "decidedAt": DECIDED_AT},
        "quiescence": settled_quiescence(),
        "finalization": bounded_finalization(1),
        "projectionDigest": digest(),
        "verificationId": null,
        "partialResultsRef": null,
        "pendingItems": [],
        "budgetSnapshotRef": "budget:b1",
    });
    accept(&terminal, &budget, "budget_exhausted");

    // The events contract keeps the same four, and keeps requiring a verification
    // reference for `completed` — the fifth state did not relax that rule.
    let event_completed = json!({
        "turnId": "turn:t1",
        "terminalState": "completed",
        "reasonCodes": [{"code": "completed_verified"}],
        "verificationId": "verification:v1",
    });
    accept(&event_terminal, &event_completed, "events: completed");

    let mut event_completed_unverified = event_completed;
    event_completed_unverified["verificationId"] = json!(null);
    reject(
        &event_terminal,
        &event_completed_unverified,
        "events: completed without a verification reference",
    );

    for (state, code) in [
        ("failed", "provider_error"),
        ("cancelled", "user_cancelled"),
        ("budget_exhausted", "budget_tokens"),
    ] {
        let mut sample = json!({
            "turnId": "turn:t1",
            "terminalState": state,
            "reasonCodes": [{"code": code, "detail": "recorded"}],
        });
        if state == "cancelled" {
            sample["finalizationAttempts"] = json!(0);
        }
        accept(&event_terminal, &sample, &format!("events: {state}"));
    }
}
