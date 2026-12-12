//! P1-15: the ablation switch is a **compile-time** capability, not a runtime flag.
//!
//! The workspace had no `[features]` table and no `cfg(feature)` anywhere, so measuring what
//! a mechanism is worth meant bypassing it at run time — the code still shipped, the tests
//! still covered it, and an "ablation" run was really a second behaviour configuration.
//! `pet-providers` now declares one switch, `retry`, and these two tests are the pair that
//! makes it checkable: exactly one of them exists in any build, and each asserts what the
//! same transient failure costs.
//!
//! The subject is [`pet_providers::transport::exchange`] — the call's attempt ledger, which
//! is where the retry policy is *used* — driven with a `send` that never reaches a socket, so
//! nothing here depends on an endpoint.

use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;

use serde_json::json;

use pet_kernel::cancel::CancelToken;
use pet_kernel::ports::{ProviderError, ProviderErrorClass, ProviderErrorStage, ProviderRequest};
use pet_providers::retry::AttemptFailure;
use pet_providers::transport::{exchange, AttemptBudget, Bodies};

fn transient_failure() -> AttemptFailure {
    AttemptFailure {
        // A transport failure is the class the policy retries: the endpoint never answered,
        // so a second request is not a duplicate of a verdict.
        class: ProviderErrorClass::Transport,
        retry_after: None,
        message: "scripted: the endpoint never answered".to_string(),
        stage: ProviderErrorStage::Header,
    }
}

/// The request the exchange encodes. Nothing here is sent — `send` is scripted — so only a
/// well-formed request has to exist, not a meaningful one.
fn scripted_request() -> ProviderRequest {
    ProviderRequest {
        request_id: "request:ablation".to_string(),
        provider_id: "scripted:ablation".to_string(),
        model_id: "scripted-model".to_string(),
        messages: vec![],
        tools: vec![],
        max_tokens: 1,
        reasoning_enabled: false,
        attempts_remaining: u32::MAX,
        deadline_ms: None,
    }
}

/// Default build: the retry capability is present, so the second attempt happens and the
/// ledger names both.
#[cfg(feature = "retry")]
#[tokio::test]
async fn with_the_retry_capability_a_transient_failure_is_asked_again() {
    let cancel = CancelToken::new();
    // Two attempts allowed: one backoff wait (~the policy's initial delay), then the second
    // attempt, then the budget is spent. Small on purpose — this asserts the mechanism, not
    // the policy's full ladder (that is `tests/retry_over_http.rs`).
    let mut budget = AttemptBudget::plan(2, None).expect("a budget");
    let mut request = scripted_request();
    // The body is built before each attempt is claimed (I2). No refresh hook, so it is
    // encoded once and re-used: this test measures the attempt ledger, not the encoding.
    let mut bodies = Bodies::new(None);
    let calls = Arc::new(AtomicUsize::new(0));
    let seen = Arc::clone(&calls);
    let error = exchange(
        "sk-test-not-a-real-key",
        &mut budget,
        &cancel,
        "http://localhost/",
        |redirect| {
            bodies
                .prepare(&mut request, None, |_| Ok(json!({"probe": true})), redirect)
                .map_err(|reason| ProviderError::new(ProviderErrorClass::Internal, reason))
        },
        |target, _| Ok(reqwest::Request::new(reqwest::Method::POST, target)),
        move |_attempt| {
            let seen = Arc::clone(&seen);
            async move {
                seen.fetch_add(1, Ordering::SeqCst);
                Err(transient_failure())
            }
        },
    )
    .await
    .expect_err("every attempt fails");

    assert_eq!(
        calls.load(Ordering::SeqCst),
        2,
        "the retry policy is compiled in, so the class is asked again"
    );
    assert_eq!(error.attempts, 2, "both attempts are booked");
    assert_eq!(error.class, ProviderErrorClass::Transport);
}

/// Ablated build (`--no-default-features`): the capability is **absent**, so one attempt is
/// the whole call and there is no backoff to wait through.
#[cfg(not(feature = "retry"))]
#[tokio::test]
async fn without_the_retry_capability_one_attempt_is_the_whole_call() {
    let cancel = CancelToken::new();
    // A budget that would allow many attempts: what stops the second one is the missing
    // capability, not the caller's ceiling.
    let mut budget = AttemptBudget::plan(u32::MAX, None).expect("a budget");
    let mut request = scripted_request();
    // Same scaffold as the retry build: an attempt still needs a body, and the body is not
    // what either test is measuring.
    let mut bodies = Bodies::new(None);
    let calls = Arc::new(AtomicUsize::new(0));
    let seen = Arc::clone(&calls);
    let error = exchange(
        "sk-test-not-a-real-key",
        &mut budget,
        &cancel,
        "http://localhost/",
        |redirect| {
            bodies
                .prepare(&mut request, None, |_| Ok(json!({"probe": true})), redirect)
                .map_err(|reason| ProviderError::new(ProviderErrorClass::Internal, reason))
        },
        |target, _| Ok(reqwest::Request::new(reqwest::Method::POST, target)),
        move |_attempt| {
            let seen = Arc::clone(&seen);
            async move {
                seen.fetch_add(1, Ordering::SeqCst);
                Err(transient_failure())
            }
        },
    )
    .await
    .expect_err("the one attempt fails");

    assert_eq!(
        calls.load(Ordering::SeqCst),
        1,
        "without the retry capability there is no second request"
    );
    assert_eq!(error.attempts, 1, "the single attempt is booked");
    assert_eq!(error.class, ProviderErrorClass::Transport);
}
