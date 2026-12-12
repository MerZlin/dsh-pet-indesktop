//! W30-N07 step 6: where `delivered_unverified` lands on the two surfaces that translate it.
//!
//! The fifth terminal state says exactly one thing — an answer was delivered — and nothing else:
//! not that the goal was met, not that the facts are right, not that the work passed anything.
//! Both surfaces below have a way to get that wrong in the flattering direction, so both are
//! pinned here per terminal state and per verdict:
//!
//! * **ACP** (`acp::outcome_labels`) — a delivered answer must not be reported as `refusal` (the
//!   client would throw away an answer that exists), and it must not be reported as `verified`
//!   (there was no verification to report).
//! * **Subtasks** (`tasks::runner::child_result_shape`) — a child in the fifth state has
//!   committed work its parent may use, so it is not a plain child failure; and nothing judged
//!   that work, so it is explicitly *unverified* rather than a verification pass.
//!
//! The third test is a regression for a defect the ruling found separately: `_meta.verification`
//! used to be `"verified"` as soon as a verdict *existed*, whatever the verdict said.

use pet_harness::acp::outcome_labels;
use pet_harness::tasks::model::{ResultKind, VerificationState};
use pet_harness::tasks::runner::child_result_shape;
use pet_kernel::event::{ReasonCode, TerminalState, Verdict};

fn code(name: &str) -> ReasonCode {
    ReasonCode::new(name, None)
}

/// The fifth state's only admitted reason code. Evidence that it is read as "no judgment was
/// asked for" rather than as a verification attempt that stopped short.
fn delivered_without_criteria() -> Vec<ReasonCode> {
    vec![code("delivered_without_criteria")]
}

#[test]
fn the_fifth_state_ends_the_turn_and_asks_no_verifier() {
    let (stop, verification) = outcome_labels(
        TerminalState::DeliveredUnverified,
        &delivered_without_criteria(),
        None,
    );

    assert_eq!(
        stop, "end_turn",
        "a delivered answer is not a refusal: the client must see the turn ended with text"
    );
    assert_eq!(
        verification, "not_requested",
        "nothing was asked to judge this turn, so nothing may be claimed about it"
    );
}

#[test]
fn a_child_in_the_fifth_state_commits_unverified_work() {
    let (kind, verification) =
        child_result_shape(TerminalState::DeliveredUnverified, false, true, None);

    assert_eq!(
        kind,
        ResultKind::Committed,
        "delivered-but-unjudged is not a child failure; the parent would discard real work"
    );
    assert_eq!(
        verification,
        VerificationState::Unverified,
        "nothing judged the child's work, so it is explicitly unverified"
    );

    // The terminal state decides, not the text: an empty answer must not silently turn the fifth
    // state into a plain failure either. (The contract cannot produce this combination — the fifth
    // state requires a non-empty durable delivery — which is why the mapping must not depend on
    // the text to stay honest about the state it was given.)
    assert_eq!(
        child_result_shape(TerminalState::DeliveredUnverified, false, false, None),
        (ResultKind::Committed, VerificationState::Unverified)
    );
}

#[test]
fn a_verdict_that_is_not_verified_is_never_reported_as_verified() {
    // The defect: `verification_verdict.is_some()` answered "verified". A verdict is a judgment,
    // and only one of the four judgments is a pass.
    for verdict in [
        Verdict::Failed,
        Verdict::Inconclusive,
        Verdict::ManualRequired,
    ] {
        let (_, verification) = outcome_labels(TerminalState::Completed, &[], Some(verdict));
        assert_ne!(
            verification, "verified",
            "{verdict:?} is not a pass and must never be reported as one"
        );
    }

    assert_eq!(
        outcome_labels(TerminalState::Completed, &[], Some(Verdict::Failed)).1,
        "failed"
    );
    assert_eq!(
        outcome_labels(TerminalState::Completed, &[], Some(Verdict::Inconclusive)).1,
        "inconclusive"
    );
    assert_eq!(
        outcome_labels(TerminalState::Completed, &[], Some(Verdict::ManualRequired)).1,
        "manual_required"
    );
    assert_eq!(
        outcome_labels(TerminalState::Completed, &[], Some(Verdict::Verified)).1,
        "verified",
        "the one verdict that is a pass stays a pass"
    );
}

#[test]
fn the_old_four_states_still_map_the_way_they_did() {
    let inconclusive = [code("verification_inconclusive")];
    let verification_failed = [code("verification_failed")];
    let provider_error = [code("provider_error")];

    assert_eq!(
        outcome_labels(TerminalState::Completed, &[], None),
        ("end_turn", "not_requested")
    );
    assert_eq!(
        outcome_labels(TerminalState::Cancelled, &[], None),
        ("cancelled", "not_requested")
    );
    assert_eq!(
        outcome_labels(TerminalState::BudgetExhausted, &[], None),
        ("max_tokens", "not_requested")
    );
    // A failure that still delivered text: ACP keeps the text and `_meta` keeps the honesty.
    assert_eq!(
        outcome_labels(TerminalState::Failed, &inconclusive, None),
        ("end_turn", "inconclusive")
    );
    assert_eq!(
        outcome_labels(TerminalState::Failed, &verification_failed, None),
        ("end_turn", "inconclusive")
    );
    // A failure with nothing delivered is a refusal, as before.
    assert_eq!(
        outcome_labels(TerminalState::Failed, &provider_error, None),
        ("refusal", "not_requested")
    );
}

#[test]
fn the_old_four_states_still_shape_a_child_result_the_way_they_did() {
    assert_eq!(
        child_result_shape(
            TerminalState::Completed,
            false,
            true,
            Some(Verdict::Verified)
        ),
        (ResultKind::Committed, VerificationState::ChildSelfReported)
    );
    assert_eq!(
        child_result_shape(TerminalState::Completed, false, true, None),
        (ResultKind::Committed, VerificationState::Unverified)
    );
    assert_eq!(
        child_result_shape(TerminalState::Cancelled, false, false, None),
        (ResultKind::Cancelled, VerificationState::Unverified)
    );
    assert_eq!(
        child_result_shape(TerminalState::BudgetExhausted, false, false, None),
        (ResultKind::Failed, VerificationState::Unverified)
    );
    // The pre-existing "delivered, nothing judged" conversion (A8) is untouched.
    assert_eq!(
        child_result_shape(TerminalState::Failed, true, true, None),
        (ResultKind::Committed, VerificationState::Inconclusive)
    );
    assert_eq!(
        child_result_shape(TerminalState::Failed, false, true, Some(Verdict::Failed)),
        (ResultKind::Failed, VerificationState::Failed)
    );
}
