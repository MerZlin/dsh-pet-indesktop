//! W31-N07: the cross-record half of the fifth terminal's admission test.
//!
//! A single `turn_terminal` payload can prove what it says about itself, and
//! `h0_w30_delivered_unverified_gate.rs` pins exactly that half. It cannot prove the three
//! facts the state actually rests on: that the *submission* declared no criterion, that an
//! answer was really delivered, and that nothing verified it. Those are facts about other
//! records, and a payload assembled by hand — or by a producer whose spec went missing —
//! passes the single-event gate while being false about the turn.
//!
//! So the ruling puts the other half where all three records are visible at once
//! (`W30-N07 §3 row 4`) and names the risk it guards: "no criterion was declared" must never
//! absorb "a criterion was declared and could not be used" (§6). The case that makes the
//! split concrete is `terminal_alone_looks_fine_while_the_submission_declared_a_criterion`
//! below: the terminal passes its own gate and the records gate still refuses it.

use pet_kernel::event::{
    validate_delivered_unverified_records, validate_event, BlobRef, Category,
    DeliveredUnverifiedRecords, DeliveryPayload, EventEnvelope, FsyncScope, Quiescence, ReasonCode,
    TerminalState, TurnTerminalPayload, Watermark, EVENTS_SCHEMA_VERSION,
};
use pet_kernel::ports::{VerifyMode, VerifySpec};
use pet_kernel::time::now_rfc3339_millis;
use pet_kernel::{canonical::sha256_digest, Identity};

const ANSWER: &str = "今天北京多云转晴，最高 21 度。";

fn spec() -> VerifySpec {
    VerifySpec {
        mode: VerifyMode::Command,
        command: vec!["cmd".to_string(), "/c".to_string(), "exit 0".to_string()],
        cwd: std::path::PathBuf::from("."),
        expect_exit_code: 0,
        expect_file: None,
        expect_digest: None,
        artifacts: Vec::new(),
    }
}

fn artifact_spec() -> VerifySpec {
    VerifySpec {
        mode: VerifyMode::Artifacts,
        ..spec()
    }
}

/// The delivery a no-criterion turn really writes: `partial: true`, no verification
/// reference, the answer's own digest.
fn delivery_of(answer: &str) -> DeliveryPayload {
    DeliveryPayload {
        delivery_id: "delivery:turn-t1".to_string(),
        content_ref: BlobRef::from_digest(
            &sha256_digest(answer.as_bytes()),
            answer.len() as u64,
            None,
        ),
        content_digest: sha256_digest(answer.as_bytes()),
        partial: true,
        verification_id: None,
        pending_items: vec!["no independent criterion judged this turn".to_string()],
    }
}

/// The honest records of an ordinary question-and-answer turn.
fn accepted<'a>(deliveries: &'a [DeliveryPayload]) -> DeliveredUnverifiedRecords<'a> {
    DeliveredUnverifiedRecords {
        submitted_verification: None,
        deliveries,
        delivered_answer: Some(ANSWER),
        verification_evidence: 0,
    }
}

fn settled() -> Quiescence {
    Quiescence {
        cancel_requested: false,
        logical_result_settled: true,
        execution_quiescent: true,
        side_effect_unknown: false,
    }
}

fn terminal_payload() -> TurnTerminalPayload {
    TurnTerminalPayload {
        turn_id: "turn:t1".into(),
        terminal_state: TerminalState::DeliveredUnverified,
        reason_codes: vec![ReasonCode::new(
            "delivered_without_criteria",
            Some("the submission declared no verification spec"),
        )],
        verification_id: Some(None),
        quiescence: Some(settled()),
        partial_results_ref: None,
        budget_snapshot_ref: None,
        usage: None,
        pending_items: vec!["no independent criterion judged this turn".to_string()],
        finalization_attempts: Some(0),
    }
}

fn validate_terminal(payload: &TurnTerminalPayload) -> Result<(), String> {
    let now = now_rfc3339_millis();
    validate_event(&EventEnvelope {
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
        payload: serde_json::to_value(payload).expect("payload serializes"),
    })
}

// ---------------------------------------------------------------------------
// 1. The records that do support it
// ---------------------------------------------------------------------------

#[test]
fn a_delivered_answer_nothing_judged_is_admitted() {
    let deliveries = [delivery_of(ANSWER)];
    assert_eq!(
        validate_delivered_unverified_records(&accepted(&deliveries)),
        Ok(())
    );
    // The terminal's own half passes too, so the two gates together admit exactly one
    // shape rather than each admitting a different one.
    assert_eq!(validate_terminal(&terminal_payload()), Ok(()));
}

/// The last delivery is the one being closed over, so an earlier draft does not confuse the
/// judgement: what is checked is the delivery the terminal follows.
#[test]
fn the_judgement_is_about_the_delivery_the_terminal_follows() {
    let mut earlier = delivery_of("a first draft");
    earlier.partial = true;
    earlier.content_digest = sha256_digest(b"a first draft");
    let deliveries = [earlier, delivery_of(ANSWER)];
    assert_eq!(
        validate_delivered_unverified_records(&accepted(&deliveries)),
        Ok(())
    );
}

// ---------------------------------------------------------------------------
// 2. The submission declared a criterion (§6, the highest-risk case)
// ---------------------------------------------------------------------------

/// A submission that named a criterion, and a terminal that says nothing was asked of the
/// answer. Both records are individually well-formed; together they are false, and this is
/// the case the ruling demands be caught by looking at the records rather than at the
/// terminal JSON.
#[test]
fn terminal_alone_looks_fine_while_the_submission_declared_a_criterion() {
    let deliveries = [delivery_of(ANSWER)];
    let declared = spec();
    let error = validate_delivered_unverified_records(&DeliveredUnverifiedRecords {
        submitted_verification: Some(&declared),
        ..accepted(&deliveries)
    })
    .expect_err("a declared criterion may not be reported as no criterion");
    assert!(
        error.contains("declared a criterion"),
        "the refusal names the fact: {error}"
    );
    assert!(
        error.contains("exit 0"),
        "and which criterion it was: {error}"
    );

    // The same error for the other mode, so neither path is forgotten.
    let artifacts = artifact_spec();
    let error = validate_delivered_unverified_records(&DeliveredUnverifiedRecords {
        submitted_verification: Some(&artifacts),
        ..accepted(&deliveries)
    })
    .expect_err("artifacts mode is a criterion too");
    assert!(error.contains("mode=artifacts"), "{error}");

    // And the point of the whole test: the single-event gate was never able to see this.
    assert_eq!(
        validate_terminal(&terminal_payload()),
        Ok(()),
        "the terminal on its own is a valid record; only the cross-record judgement \
         notices that the submission declared a criterion"
    );
}

// ---------------------------------------------------------------------------
// 3. Something judged the turn
// ---------------------------------------------------------------------------

#[test]
fn verification_evidence_closes_the_door() {
    let deliveries = [delivery_of(ANSWER)];
    let error = validate_delivered_unverified_records(&DeliveredUnverifiedRecords {
        verification_evidence: 1,
        ..accepted(&deliveries)
    })
    .expect_err("a turn with evidence was judged");
    assert!(error.contains("verification evidence"), "{error}");
}

// ---------------------------------------------------------------------------
// 4. Nothing was delivered
// ---------------------------------------------------------------------------

#[test]
fn no_delivery_record_means_nothing_was_delivered() {
    let empty: [DeliveryPayload; 0] = [];
    let error = validate_delivered_unverified_records(&accepted(&empty))
        .expect_err("no delivery, no delivery claim");
    assert!(error.contains("no delivery record"), "{error}");
}

/// A blob the reader cannot open proves nothing about what the user can see. `None` is what
/// the reader passes when the bytes are unreachable or not text, and it is refused by name
/// rather than treated as an empty answer.
#[test]
fn an_unreadable_answer_blob_is_not_a_delivery() {
    let deliveries = [delivery_of(ANSWER)];
    let error = validate_delivered_unverified_records(&DeliveredUnverifiedRecords {
        delivered_answer: None,
        ..accepted(&deliveries)
    })
    .expect_err("an unreadable blob cannot support the claim");
    assert!(error.contains("not readable"), "{error}");
}

#[test]
fn a_blank_answer_is_not_an_answer() {
    let deliveries = [delivery_of(ANSWER)];
    for blank in ["", "   ", "\n\t "] {
        let error = validate_delivered_unverified_records(&DeliveredUnverifiedRecords {
            delivered_answer: Some(blank),
            ..accepted(&deliveries)
        })
        .expect_err("a blank body is not an answer");
        assert!(error.contains("blank"), "{blank:?}: {error}");
    }
}

// ---------------------------------------------------------------------------
// 5. The delivery and the terminal disagree
// ---------------------------------------------------------------------------

/// §7-1: a `partial: false` delivery must carry a verification reference, so one standing
/// next to a terminal that says nothing verified this turn contradicts itself. A caller
/// cannot reach the fifth state by way of a "verified complete delivery".
#[test]
fn a_complete_delivery_cannot_stand_next_to_an_unverified_terminal() {
    let mut complete = delivery_of(ANSWER);
    complete.partial = false;
    complete.verification_id = Some(Some("verification:t1".to_string()));
    let deliveries = [complete];
    let error = validate_delivered_unverified_records(&accepted(&deliveries))
        .expect_err("a complete delivery claims a verification");
    assert!(error.contains("partial=false"), "{error}");
}

#[test]
fn a_delivery_that_names_a_verification_contradicts_the_terminal() {
    let mut named = delivery_of(ANSWER);
    // `partial: true` with a verification id is legal on the delivery record itself, which
    // is why the contradiction has to be caught here.
    named.verification_id = Some(Some("verification:t1".to_string()));
    let deliveries = [named];
    let error = validate_delivered_unverified_records(&accepted(&deliveries))
        .expect_err("the delivery names a verification the terminal denies");
    assert!(error.contains("names a verification"), "{error}");
}

/// The bytes read back are the bytes the record names. Without this, a `contentRef` and a
/// `contentDigest` could describe two different documents and every other check would pass.
#[test]
fn the_answer_must_be_the_bytes_the_delivery_names() {
    let mut other = delivery_of(ANSWER);
    other.content_digest = sha256_digest(b"a different answer");
    let deliveries = [other];
    let error = validate_delivered_unverified_records(&accepted(&deliveries))
        .expect_err("the digest and the bytes disagree");
    assert!(error.contains("contentDigest mismatch"), "{error}");
}
