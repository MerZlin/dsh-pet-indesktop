//! W30-N07: the runtime write gate for the fifth terminal state.
//!
//! `contracts/turn-lifecycle.schema.json` says what a `delivered_unverified` record may
//! look like; this file is about the other half of the same rule — the gate that runs
//! before an envelope reaches disk. A schema cannot say "this null is the *only* null
//! allowed in this field" or "this abbreviation is the only code admitted here" without
//! the payload being assembled by a producer that never makes the mistake; the gate can,
//! and that is what these cases exercise.
//!
//! The fifth state claims exactly one thing: **an answer was delivered**. Every case below
//! is one way of claiming more than that — a verification reference with a value, a
//! success code, a failure code, a cancelled turn, an unresolved side effect, a budget
//! wrap-up — plus the four accepted states, so the new arm cannot have narrowed them.

use pet_kernel::event::{
    validate_event, BlobRef, Category, EventEnvelope, FsyncScope, Quiescence, ReasonCode,
    TerminalState, TurnTerminalPayload, Watermark, EVENTS_SCHEMA_VERSION,
};
use pet_kernel::time::now_rfc3339_millis;
use pet_kernel::Identity;

fn envelope(payload: serde_json::Value) -> EventEnvelope {
    let now = now_rfc3339_millis();
    EventEnvelope {
        event_id: "event:e1".to_string(),
        schema_version: EVENTS_SCHEMA_VERSION.to_string(),
        category: Category::TurnTerminal,
        identity: Identity::new(
            "profile:p",
            "instance:i",
            1,
            "backend:local",
            "session:s",
            "branch:b",
        )
        .with_turn("turn:t1"),
        sequence: 1,
        watermark: Watermark::durable(&now, "tx-1", FsyncScope::ProcessKill),
        recorded_at: now,
        payload,
    }
}

fn validate(payload: &TurnTerminalPayload) -> Result<(), String> {
    validate_event(&envelope(
        serde_json::to_value(payload).expect("the terminal payload serializes"),
    ))
}

fn settled() -> Quiescence {
    Quiescence {
        cancel_requested: false,
        logical_result_settled: true,
        execution_quiescent: true,
        side_effect_unknown: false,
    }
}

/// The one shape the fifth state admits: an explicit null verification reference, the
/// single code that names the absent criterion (with a detail), a settled and uncancelled
/// quiescence block, and a bounded finalization count.
fn delivered_unverified() -> TurnTerminalPayload {
    TurnTerminalPayload {
        turn_id: "turn:t1".into(),
        terminal_state: TerminalState::DeliveredUnverified,
        reason_codes: vec![ReasonCode::new(
            "delivered_without_criteria",
            Some("no verify spec was submitted with this turn"),
        )],
        verification_id: Some(None),
        quiescence: Some(settled()),
        partial_results_ref: None,
        budget_snapshot_ref: None,
        usage: None,
        pending_items: vec![],
        finalization_attempts: Some(0),
    }
}

// ---------------------------------------------------------------------------
// 1. The accepted shape.
// ---------------------------------------------------------------------------

#[test]
fn a_delivered_unverified_terminal_passes_the_gate() {
    let payload = delivered_unverified();
    assert_eq!(validate(&payload), Ok(()));
    // The null is explicit in the durable bytes, not an absent key: a reader must be able
    // to tell "nothing verified this" from "the producer forgot to say".
    let value = serde_json::to_value(&payload).expect("serializes");
    assert_eq!(value["verificationId"], serde_json::Value::Null);
    assert_eq!(
        value["terminalState"],
        serde_json::json!("delivered_unverified")
    );
}

// ---------------------------------------------------------------------------
// 2. There is no sixth state.
// ---------------------------------------------------------------------------

#[test]
fn an_unknown_sixth_state_is_rejected() {
    let mut value = serde_json::to_value(delivered_unverified()).expect("serializes");
    for state in ["delivered_unjudged", "partial", "completed_unverified", ""] {
        value["terminalState"] = serde_json::json!(state);
        let error = validate_event(&envelope(value.clone())).expect_err("no sixth terminal state");
        assert!(error.contains("unknown variant"), "{state:?} -> {error}");
    }
}

// ---------------------------------------------------------------------------
// 3. The verification reference: an explicit null, never a value, never absent.
// ---------------------------------------------------------------------------

#[test]
fn a_non_null_verification_id_is_forbidden() {
    let mut payload = delivered_unverified();
    payload.verification_id = Some(Some("verification:v1".into()));
    let error = validate(&payload).expect_err("nothing verified this turn");
    assert!(error.contains("forbids a verificationId value"), "{error}");
}

#[test]
fn an_absent_verification_id_is_forbidden() {
    let mut payload = delivered_unverified();
    payload.verification_id = None;
    let error = validate(&payload).expect_err("the null has to be stated");
    assert!(error.contains("explicit null"), "{error}");
}

// ---------------------------------------------------------------------------
// 4. Reason codes are closed per state — success and failure codes alike.
// ---------------------------------------------------------------------------

#[test]
fn a_success_code_cannot_be_borrowed() {
    let mut payload = delivered_unverified();
    payload.reason_codes = vec![ReasonCode::new(
        "completed_verified",
        Some("the model said the work was done"),
    )];
    let error = validate(&payload).expect_err("a delivery is not a verification");
    assert!(
        error.contains("only allows delivered_without_criteria"),
        "{error}"
    );
}

#[test]
fn a_failure_code_cannot_be_borrowed() {
    for code in [
        "verification_inconclusive",
        "verification_failed",
        "provider_error",
    ] {
        let mut payload = delivered_unverified();
        payload.reason_codes = vec![ReasonCode::new(code, Some("something went wrong"))];
        let error = validate(&payload).expect_err("delivered is not failed");
        assert!(
            error.contains("only allows delivered_without_criteria"),
            "{code} -> {error}"
        );
    }
}

#[test]
fn a_correct_code_mixed_with_a_foreign_one_is_rejected() {
    let mut payload = delivered_unverified();
    payload.reason_codes = vec![
        ReasonCode::new(
            "delivered_without_criteria",
            Some("no criterion was declared"),
        ),
        ReasonCode::new("provider_error", Some("one request timed out")),
    ];
    let error = validate(&payload).expect_err("one foreign code is one too many");
    assert!(
        error.contains("only allows delivered_without_criteria"),
        "{error}"
    );
}

#[test]
fn the_reason_code_needs_a_detail() {
    let mut payload = delivered_unverified();
    payload.reason_codes = vec![ReasonCode::new("delivered_without_criteria", None)];
    let error = validate(&payload).expect_err("the code has to name what was missing");
    assert!(error.contains("detail"), "{error}");
}

// ---------------------------------------------------------------------------
// 5. What the new state must never swallow.
// ---------------------------------------------------------------------------

#[test]
fn a_cancelled_turn_cannot_claim_the_new_state() {
    let mut payload = delivered_unverified();
    if let Some(quiescence) = payload.quiescence.as_mut() {
        quiescence.cancel_requested = true;
    }
    let error = validate(&payload).expect_err("a cancelled turn keeps its own terminal");
    assert!(error.contains("cancelRequested=false"), "{error}");
}

#[test]
fn an_unresolved_side_effect_cannot_claim_the_new_state() {
    let mut payload = delivered_unverified();
    if let Some(quiescence) = payload.quiescence.as_mut() {
        quiescence.side_effect_unknown = true;
    }
    let error = validate(&payload).expect_err("an unknown effect is not a delivery");
    assert!(error.contains("sideEffectUnknown=false"), "{error}");
}

#[test]
fn an_unsettled_execution_cannot_claim_the_new_state() {
    let mut payload = delivered_unverified();
    if let Some(quiescence) = payload.quiescence.as_mut() {
        quiescence.execution_quiescent = false;
    }
    let error = validate(&payload).expect_err("an execution still running is not a delivery");
    assert!(error.contains("executionQuiescent=true"), "{error}");
}

#[test]
fn a_budget_wrap_up_cannot_claim_the_new_state() {
    let mut payload = delivered_unverified();
    payload.budget_snapshot_ref = Some(BlobRef::from_digest(
        &format!("sha256:{}", "a".repeat(64)),
        12,
        None,
    ));
    let error = validate(&payload).expect_err("a budget stop keeps budget_exhausted");
    assert!(error.contains("budgetSnapshotRef"), "{error}");
}

#[test]
fn the_quiescence_block_is_required() {
    let mut payload = delivered_unverified();
    payload.quiescence = None;
    let error = validate(&payload).expect_err("quiescence is what makes the claim checkable");
    assert!(error.contains("quiescence"), "{error}");
}

#[test]
fn the_finalization_count_is_required_and_bounded() {
    let mut absent = delivered_unverified();
    absent.finalization_attempts = None;
    let error = validate(&absent).expect_err("the count is recorded, not inferred");
    assert!(error.contains("finalizationAttempts"), "{error}");

    let mut over = delivered_unverified();
    over.finalization_attempts = Some(4);
    let error = validate(&over).expect_err("at most three controlled attempts");
    assert!(error.contains("finalizationAttempts"), "{error}");
}

#[test]
fn the_new_states_code_cannot_be_borrowed_by_the_other_four() {
    // `delivered_without_criteria` was an unregistered code before this batch, so it was
    // rejected on every state. Registering it for the fifth state must not have made it
    // legal elsewhere: the failed and cancelled arms check the detail, not the registry.
    for (state, code) in [
        (TerminalState::Failed, "provider_error"),
        (TerminalState::Cancelled, "user_cancelled"),
        (TerminalState::BudgetExhausted, "budget_tokens"),
        (TerminalState::Completed, "completed_verified"),
    ] {
        let mut payload = TurnTerminalPayload {
            turn_id: "turn:t1".into(),
            terminal_state: state,
            reason_codes: vec![
                ReasonCode::new("delivered_without_criteria", Some("borrowed")),
                ReasonCode::new(code, Some("and its own code")),
            ],
            verification_id: Some(Some("verification:v1".into())),
            quiescence: Some(Quiescence {
                cancel_requested: state == TerminalState::Cancelled,
                ..settled()
            }),
            partial_results_ref: None,
            budget_snapshot_ref: None,
            usage: None,
            pending_items: vec![],
            finalization_attempts: Some(0),
        };
        let error = validate(&payload).expect_err("the fifth state's code is not a loan");
        assert!(
            error.contains("belongs only to delivered_unverified"),
            "{state:?} -> {error}"
        );

        payload.reason_codes = vec![ReasonCode::new(code, Some("its own code"))];
        assert_eq!(
            validate(&payload),
            Ok(()),
            "{state:?} with only its own code must still pass"
        );
    }
}

// ---------------------------------------------------------------------------
// 6. The four accepted states must validate exactly as before.
// ---------------------------------------------------------------------------

#[test]
fn the_four_accepted_states_still_validate() {
    let completed = TurnTerminalPayload {
        turn_id: "turn:t1".into(),
        terminal_state: TerminalState::Completed,
        reason_codes: vec![ReasonCode::new("completed_verified", None)],
        verification_id: Some(Some("verification:v1".into())),
        quiescence: Some(settled()),
        partial_results_ref: None,
        budget_snapshot_ref: None,
        usage: None,
        pending_items: vec![],
        finalization_attempts: Some(1),
    };
    assert_eq!(validate(&completed), Ok(()), "completed");

    let failed = TurnTerminalPayload {
        turn_id: "turn:t1".into(),
        terminal_state: TerminalState::Failed,
        reason_codes: vec![ReasonCode::new(
            "verification_inconclusive",
            Some("the verifier never reported a verdict"),
        )],
        verification_id: None,
        quiescence: Some(settled()),
        partial_results_ref: None,
        budget_snapshot_ref: None,
        usage: None,
        pending_items: vec!["the declared criterion was never judged".into()],
        finalization_attempts: Some(0),
    };
    assert_eq!(validate(&failed), Ok(()), "failed");

    let cancelled = TurnTerminalPayload {
        turn_id: "turn:t1".into(),
        terminal_state: TerminalState::Cancelled,
        reason_codes: vec![ReasonCode::new(
            "user_cancelled",
            Some("stopped by the user"),
        )],
        verification_id: None,
        quiescence: Some(Quiescence {
            cancel_requested: true,
            ..settled()
        }),
        partial_results_ref: None,
        budget_snapshot_ref: None,
        usage: None,
        pending_items: vec![],
        finalization_attempts: Some(0),
    };
    assert_eq!(validate(&cancelled), Ok(()), "cancelled");

    let budget = TurnTerminalPayload {
        turn_id: "turn:t1".into(),
        terminal_state: TerminalState::BudgetExhausted,
        reason_codes: vec![ReasonCode::new(
            "budget_tokens",
            Some("the turn used its whole token budget"),
        )],
        verification_id: None,
        quiescence: Some(settled()),
        partial_results_ref: None,
        budget_snapshot_ref: Some(BlobRef::from_digest(
            &format!("sha256:{}", "b".repeat(64)),
            64,
            None,
        )),
        usage: None,
        pending_items: vec![],
        finalization_attempts: Some(1),
    };
    assert_eq!(validate(&budget), Ok(()), "budget_exhausted");
}
