use pet_loop::LoopConfig;

#[test]
fn human_decision_windows_leave_model_requests_uncapped_by_default() {
    let config = LoopConfig::default();
    assert_eq!(config.approval_timeout_ms, 120_000);
    assert_eq!(config.question_timeout_ms, 120_000);
    assert_eq!(config.request_timeout_ms, 0);
    assert!(config.stream_idle_enabled);
}
