use super::*;

fn cut(body: &str) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason: FinishReason::Length,
        ..text(body)
    }
}

fn checked(f: &Fixture) -> TurnRequest {
    f.request_with_verification("deliver", Some(verification_spec(&f.workspace)))
}

#[tokio::test]
async fn rework_budget_wraps_the_new_work() {
    let f = fixture("rework");
    f.script(vec![
        text("obsolete"),
        write_call(&f.workspace, "out.txt", "fixed"),
        text("new answer"),
    ]);
    let report = f
        .run_with(
            checked(&f),
            Arc::new(ScriptedVerifier::new(vec![
                Verdict::Failed,
                Verdict::Verified,
            ])),
            |c| c.budget.max_model_requests = Some(2),
        )
        .await;
    assert_eq!(report.terminal_state, TerminalState::Completed);
    assert_eq!(report.answer, "new answer");
    assert_eq!(report.model_calls, 3);
    assert!(f.provider.requests()[2].contains("obsolete"));
}

#[tokio::test]
async fn empty_wrap_after_rework_does_not_deliver_rejected_draft() {
    let f = fixture("failed-rework");
    f.script(vec![
        text("obsolete"),
        write_call(&f.workspace, "out.txt", "fixed"),
        text(""),
    ]);
    let report = f
        .run_with(
            checked(&f),
            Arc::new(ScriptedVerifier::new(vec![Verdict::Failed; 2])),
            |c| c.budget.max_model_requests = Some(2),
        )
        .await;
    assert!(report.answer.is_empty());
    assert_eq!(report.terminal_state, TerminalState::BudgetExhausted);
}

#[tokio::test]
async fn continuation_needs_fresh_stop_text() {
    for reply in [
        text(""),
        text("  "),
        ProviderOutcome {
            finish_reason: FinishReason::ContentFilter,
            ..text("filtered")
        },
    ] {
        let f = fixture("cut");
        f.script(vec![cut("prefix"), reply]);
        let report = f.run("answer", |_| {}).await;
        assert_eq!(report.terminal_state, TerminalState::Failed);
        assert_eq!(report.answer, "prefix");
        assert_eq!(report.reason_codes[0].code, "length_limit_exhausted");
    }
}

#[tokio::test]
async fn rework_shares_turn_finalization_limit() {
    let f = fixture("bounded");
    f.script(vec![
        cut("one"),
        cut("two"),
        text("three"),
        cut("four"),
        cut("five"),
        text("six"),
    ]);
    let report = f
        .run_with(
            checked(&f),
            Arc::new(ScriptedVerifier::new(vec![
                Verdict::Failed,
                Verdict::Verified,
            ])),
            |_| {},
        )
        .await;
    assert_eq!(report.finalization_attempts, 3);
    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(report.answer, "fourfive");
    assert_eq!(f.provider.requests().len(), 5);
}

#[tokio::test]
async fn unlimited_continuation_uses_adapter_retry_policy() {
    let f = fixture("adapter");
    f.script(vec![cut("prefix"), text(" suffix")]);
    let report = f.run("answer", |_| {}).await;
    assert_eq!(report.answer, "prefix suffix");
    let request: ProviderRequest = serde_json::from_str(&f.provider.requests()[1]).unwrap();
    assert_eq!(request.attempts_remaining, u32::MAX);
}

fn session<'a>(f: &Fixture, runner: &'a TurnRunner, request: TurnRequest) -> TurnSession<'a> {
    let snapshot = runner
        .assemble_launch_snapshot(Some(&request.identity.session_id))
        .unwrap();
    TurnSession::new(runner, request, f.control(), snapshot, None)
}

#[tokio::test]
async fn first_assembly_consumes_forced_fold() {
    let f = fixture("fold");
    let runner = f.runner(|_| {});
    let mut turn = session(&f, &runner, f.request("fold"));
    turn.force_fold_next = true;
    let limits = turn.model_limits().unwrap();
    turn.build_context(limits, false).await.unwrap();
    assert!(!turn.force_fold_next);
    assert!(!turn.context_budget(limits).force_fold);
}

#[tokio::test]
async fn wrap_window_refusal_still_verifies_without_dispatch() {
    let f = fixture("wrap-window");
    let runner = f.runner_as(
        Arc::new(ScriptedVerifier::new(vec![Verdict::Verified])),
        |c| c.budget.max_model_requests = Some(1),
    );
    let mut request = checked(&f);
    request.host_system = Some("x".repeat(200_000));
    let mut turn = session(&f, &runner, request);
    f.store
        .record_turn_start(&f.identity, "turn:t1", Some("submission:sub1"))
        .unwrap();
    let report = turn
        .budget_terminal(None, "budget_user_limit", "spent".into())
        .await
        .unwrap();
    assert_eq!(report.terminal_state, TerminalState::Completed);
    assert!(report.reason_codes[0]
        .detail
        .as_ref()
        .unwrap()
        .contains("not sent"));
    assert_eq!(report.finalization_attempts, 0);
    assert!(f.provider.requests().is_empty());
}

struct Idle {
    acknowledge: bool,
}

impl Provider for Idle {
    fn provider_id(&self) -> &str {
        "provider:fake"
    }
    fn model_limits(&self) -> Option<ModelLimits> {
        ModelLimits::declared(32_768, 4_096).ok()
    }
    fn stream<'a>(
        &'a self,
        _: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            sink.on_text("incomplete");
            if self.acknowledge {
                cancel.cancelled().await;
            } else {
                std::future::pending::<()>().await;
            }
            Err(ProviderError::cancelled())
        })
    }
}

#[tokio::test(start_paused = true)]
async fn idle_settlement_needs_stopped_stream_and_command_evidence() {
    for (acknowledge, command) in [(false, true), (true, false), (true, true)] {
        let f = fixture("idle-settle");
        let mut request = f.request("answer");
        if command {
            let mut spec = verification_spec(&f.workspace);
            #[cfg(windows)]
            {
                spec.command = vec!["cmd.exe".into(), "/C".into(), "exit 0".into()];
            }
            #[cfg(not(windows))]
            {
                spec.command = vec!["true".into()];
            }
            request.verification = Some(spec);
        }
        let runner = f
            .runner(|c| c.stream_idle_enabled = true)
            .with_provider(Arc::new(Idle { acknowledge }));
        let report = runner.run_turn(request, f.control()).await.unwrap();
        if acknowledge && command {
            assert_eq!(
                report.terminal_state,
                TerminalState::Completed,
                "{:?}",
                report.reason_codes
            );
            assert!(report.answer.contains("local settlement note"));
        } else {
            assert_eq!(report.terminal_state, TerminalState::Failed);
            assert_eq!(report.reason_codes[0].code, "stream_idle_timeout");
        }
    }
}

#[test]
fn exact_token_ceiling_includes_reservations() {
    let f = fixture("token-equality");
    let runner = f.runner(|c| c.budget.max_tokens = Some(15));
    let mut turn = session(&f, &runner, f.request("tokens"));
    turn.tokens_measured = 10;
    turn.tokens_estimated = 4;
    assert!(turn.spent_ceiling().is_none());
    turn.tokens_reserved = 1;
    assert_eq!(
        turn.spent_ceiling().map(|(code, _)| code),
        Some("budget_tokens")
    );
}

#[tokio::test]
async fn refused_call_is_not_tool_success() {
    let f = fixture("refusal");
    let runner = f.runner(|_| {});
    let mut turn = session(&f, &runner, f.request("refusal"));
    f.store
        .record_turn_start(&f.identity, "turn:t1", Some("submission:sub1"))
        .unwrap();
    turn.progress.record(&crate::progress::StepOutcome {
        tool_name: "fs.read",
        arguments_digest: "first",
        result_digest: "failed",
        read_only: true,
        effective_progress: false,
        failure: Some(crate::progress::FailureClass::ToolFailure),
    });
    let mut call = read_call(&f.workspace, "invalid", 0);
    call.arguments = serde_json::json!({});
    turn.run_tool_call(&call).await.unwrap();
    assert_eq!(turn.progress.reading().max_consecutive_failures, 1);
}
