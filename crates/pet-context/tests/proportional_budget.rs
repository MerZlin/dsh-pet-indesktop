//! Proportional compaction trigger and retained-tail target.
//!
//! A fold becomes due once the prompt exceeds `threshold_permille` of the input
//! budget (`max_tokens - reserved_output_tokens`), and the verbatim tail it leaves
//! aims to fit `retain_permille` of that same budget — the ratio is the same at 8k
//! and 200k. The current user ask is never folded when a turn boundary exists, the
//! last four complete turns stay verbatim while they fit the target, and invalid
//! ratios are refused instead of clamped.

use pet_context::{
    adopt_semantic_summary, assemble, build, message_tokens, summary_request, CompactionHaltReason,
    ContextBudget, History, SummaryAdoption, SummarySource,
};
use pet_kernel::event::{Category, CompactionReason, EventEnvelope, FsyncScope, Watermark};
use pet_kernel::ports::{ModelLimits, Role};
use pet_kernel::Identity;
use serde_json::{json, Value};

const WINDOWS: [u64; 4] = [8_000, 32_000, 128_000, 200_000];

fn identity() -> Identity {
    Identity::new(
        "profile:p",
        "instance:i",
        1,
        "backend:b",
        "session:s",
        "branch:br",
    )
    .with_turn("turn:t1")
}

fn event(sequence: u64, category: Category, payload: Value) -> EventEnvelope {
    let now = "2026-01-01T00:00:00.000Z";
    EventEnvelope {
        event_id: format!("event:e{sequence}"),
        schema_version: pet_kernel::event::EVENTS_SCHEMA_VERSION.to_string(),
        category,
        identity: identity(),
        sequence,
        watermark: Watermark::durable(now, "tx-1", FsyncScope::ProcessKill),
        recorded_at: now.to_string(),
        payload,
    }
}

fn user(sequence: u64, text: &str) -> EventEnvelope {
    event(
        sequence,
        Category::UserIntent,
        json!({
            "submissionId": format!("submission:s{sequence}"),
            "acceptanceReceiptRef": "receipt:r",
            "intentKind": "user_message",
            "sourceKind": "cli",
            "payloadDigest": "sha256:".to_string() + &"a".repeat(64),
            "canonicalizationVersion": "g1-cjson-v1",
            "contentRef": {
                "blobId": "blob:sha256:".to_string() + &"b".repeat(64),
                "digest": "sha256:".to_string() + &"b".repeat(64),
                "totalBytes": text.len(),
                "preview": text,
                "durability": "fsynced",
                "reachable": true,
            },
        }),
    )
}

fn assistant(sequence: u64, text: &str) -> EventEnvelope {
    event(
        sequence,
        Category::ModelMessage,
        json!({
            "requestId": format!("request:r{sequence}"),
            "providerId": "test",
            "modelId": "m",
            "finishReason": "stop",
            "blocks": [{"kind": "text", "text": text}],
        }),
    )
}

/// A declared "hh:mm:ss" style budget; cheap layers stay off so text tokens are the
/// only thing these tests measure.
fn budget(
    window: u64,
    reserve: u64,
    keep_recent_turns: u32,
    threshold_permille: u32,
    retain_permille: u32,
) -> ContextBudget {
    ContextBudget {
        max_tokens: window,
        reserved_output_tokens: reserve,
        keep_recent_turns,
        threshold_permille,
        retain_permille,
        force_fold: false,
        cheap_layers: false,
    }
}

/// The budget that measures the raw prompt without folding anything.
fn measuring_budget() -> ContextBudget {
    budget(10_000_000, 0, 4, 1000, 999)
}

/// `turns` turns, each a user ask plus an assistant reply, with the same byte budget
/// per message so the total prompt scales linearly with the window.
fn scaled_history(turns: usize, bytes_per_message: usize) -> Vec<EventEnvelope> {
    let mut events = Vec::with_capacity(turns * 2);
    for turn in 0..turns {
        let sequence = (turn * 2 + 1) as u64;
        let ask = format!("ask-{turn:02} {}", "u".repeat(bytes_per_message));
        let answer = format!("answer-{turn:02} {}", "a".repeat(bytes_per_message));
        events.push(user(sequence, &ask));
        events.push(assistant(sequence + 1, &answer));
    }
    events
}

fn tail_messages(state: &pet_context::ContextState) -> Vec<pet_kernel::ports::ChatMessage> {
    let messages = state.messages();
    assert!(
        state.compaction.is_some(),
        "the state under test carries a fold"
    );
    assert_eq!(messages[0].role, Role::System);
    assert_eq!(messages[1].role, Role::User, "the summary message");
    assert!(messages[1].text.starts_with(pet_context::SUMMARY_MARKER));
    messages[2..].to_vec()
}

fn user_messages(messages: &[pet_kernel::ports::ChatMessage]) -> Vec<String> {
    messages
        .iter()
        .filter(|message| message.role == Role::User)
        .map(|message| message.text.clone())
        .collect()
}

#[test]
fn the_fold_threshold_and_retain_target_scale_with_the_window() {
    for window in WINDOWS {
        let reserve = window / 20;
        let budget = budget(window, reserve, 4, 800, 160);
        let available = window - reserve;
        let target = budget.retain_target_tokens();
        assert_eq!(target, available * 160 / 1000);
        assert_eq!(budget.threshold_tokens(), available * 800 / 1000);

        // 0.65 of the window plus a 0.05 reserve: below 0.8, nothing folds.
        let per_message_below = ((window * 65 / 100) / 24 * 4) as usize;
        let below = scaled_history(12, per_message_below);
        let state = assemble(
            "system",
            History::of(&below),
            None,
            &budget,
            &pet_context::NoBlobs,
            0,
        );
        assert!(
            state.compaction.is_none(),
            "{window}: a prompt at ~0.70 of the window is below the 0.8 threshold and must not fold (estimated {})",
            state.estimated_tokens
        );

        // 0.85 of the window plus the reserve: above 0.8, a budget fold is due.
        let per_message_above = ((window * 85 / 100) / 24 * 4) as usize;
        let above = scaled_history(12, per_message_above);
        let state = assemble(
            "system",
            History::of(&above),
            None,
            &budget,
            &pet_context::NoBlobs,
            0,
        );
        let plan = state
            .compaction
            .clone()
            .unwrap_or_else(|| panic!("{window}: a prompt above 0.8 must fold"));
        assert_eq!(plan.reason, CompactionReason::Budget);
        assert!(
            state.compaction_halt.is_none(),
            "{window}: the fold should fit the window, not halt"
        );

        let tail = tail_messages(&state);
        let kept = user_messages(&tail);
        let tail_tokens = message_tokens(&tail);
        assert_eq!(
            kept.len(),
            2,
            "{window}: a 0.16 retain target keeps about two of twelve equal turns: {kept:?}"
        );
        assert!(
            tail_tokens <= target,
            "{window}: retained tail {tail_tokens} exceeds the 0.16 target {target}"
        );
        assert!(
            kept.iter().any(|ask| ask.starts_with("ask-11 ")),
            "{window}: the current ask is kept verbatim"
        );
        for folded in 0..10 {
            let prefix = format!("ask-{folded:02} ");
            assert!(
                kept.iter().all(|ask| !ask.starts_with(&prefix)),
                "{window}: turn {folded} should be behind the cut"
            );
        }
        assert!(
            state.estimated_tokens <= budget.threshold_tokens(),
            "{window}: the folded prompt fits back below the threshold"
        );
    }
}

#[test]
fn the_threshold_boundary_is_exactly_the_configured_permille() {
    let history = scaled_history(12, 800);
    let measured = assemble(
        "system",
        History::of(&history),
        None,
        &measuring_budget(),
        &pet_context::NoBlobs,
        0,
    )
    .estimated_tokens;
    let reserve = 100;
    // The threshold is a fraction of the input budget B = window - reserve, so choose B
    // directly: the smallest B whose threshold meets the measured prompt does not fold; a
    // one-token smaller B does.
    let mut available = measured * 1000 / 800;
    while available * 800 / 1000 < measured {
        available += 1;
    }
    let window = available + reserve;
    assert_eq!(
        assemble(
            "system",
            History::of(&history),
            None,
            &budget(window, reserve, 4, 800, 160),
            &pet_context::NoBlobs,
            0,
        )
        .compaction,
        None,
        "measured {measured} equals the threshold at window {window} (available {available})"
    );
    let tight_window = window - 1;
    assert_eq!(
        assemble(
            "system",
            History::of(&history),
            None,
            &budget(tight_window, reserve, 4, 800, 160),
            &pet_context::NoBlobs,
            0,
        )
        .compaction
        .map(|plan| plan.reason),
        Some(CompactionReason::Budget),
        "measured {measured} exceeds the threshold at window {tight_window}"
    );
}

#[test]
fn threshold_and_retain_use_the_available_window_after_the_reserve() {
    for (window, reserve) in [
        (8_000u64, 400u64),
        (32_000, 4_000),
        (128_000, 16_384),
        (200_000, 4_096),
    ] {
        let budget = budget(window, reserve, 4, 800, 160);
        let available = window - reserve;
        assert_eq!(budget.threshold_tokens(), available * 800 / 1000);
        assert_eq!(budget.retain_target_tokens(), available * 160 / 1000);
        assert!(
            budget.threshold_tokens() < window,
            "{window}: the threshold is derived from the available window, not the raw window"
        );
        assert_eq!(
            budget.request_output_tokens(0),
            reserve,
            "{window}: request_output_tokens keeps its own semantics"
        );
        assert_eq!(
            budget.request_output_tokens(window - 1),
            1,
            "{window}: one token of room is one token of answer"
        );
    }
}

#[test]
fn the_reserve_is_not_subtracted_twice_from_the_fold_trigger() {
    let window = 10_000;
    let reserve = 2_000;
    let budget = budget(window, reserve, 4, 800, 160);
    let available = window - reserve;
    assert_eq!(budget.threshold_tokens(), available * 800 / 1000);
    // A prompt between the available-window threshold and that threshold plus the reserve:
    // folding here would mean the reserve was subtracted a second time from the prompt.
    let history = scaled_history(6, 1_800);
    let measured = assemble(
        "system",
        History::of(&history),
        None,
        &measuring_budget(),
        &pet_context::NoBlobs,
        0,
    )
    .estimated_tokens;
    assert!(measured <= budget.threshold_tokens(), "measured {measured}");
    assert!(
        measured + reserve > budget.threshold_tokens(),
        "the fixture must sit above the old prompt-plus-reserve threshold: measured {measured}"
    );
    let state = assemble(
        "system",
        History::of(&history),
        None,
        &budget,
        &pet_context::NoBlobs,
        0,
    );
    assert_eq!(
        state.compaction,
        None,
        "measured {measured} fits the available-window threshold {}",
        budget.threshold_tokens()
    );
}

#[test]
fn a_reserve_larger_than_the_window_leaves_zero_available_budget() {
    let budget = budget(1_000, 5_000, 4, 800, 160);
    assert_eq!(budget.threshold_tokens(), 0);
    assert_eq!(budget.retain_target_tokens(), 0);
    assert!(
        budget.validate().is_ok(),
        "the ratio invariant still holds; the zero comes from the window arithmetic"
    );
    assert_eq!(
        budget.request_output_tokens(100),
        900,
        "request_output_tokens still caps by the room the window leaves"
    );
    let state = assemble(
        "system",
        History::of(&[
            user(1, "ask one"),
            assistant(2, "answer one"),
            user(3, "ask two"),
        ]),
        None,
        &budget,
        &pet_context::NoBlobs,
        0,
    );
    // With no available window every non-empty prompt is over the threshold; assembly says so
    // rather than clamping the budget or refusing to run.
    assert!(state.compaction.is_some() || state.compaction_halt.is_some());
}

#[test]
fn narrowing_or_a_caller_cap_recomputes_the_available_window_without_changing_the_reserve() {
    let model = ContextBudget::for_model(
        ModelLimits::declared(32_000, 4_000).expect("limits"),
        Some(1_000),
    );
    assert_eq!(model.reserved_output_tokens, 1_000);
    assert_eq!(model.threshold_tokens(), 31_000 * 800 / 1000);
    assert_eq!(model.retain_target_tokens(), 31_000 * 160 / 1000);

    let declared =
        ContextBudget::for_model(ModelLimits::declared(32_000, 4_000).expect("limits"), None);
    assert_eq!(declared.reserved_output_tokens, 4_000);
    assert_eq!(declared.threshold_tokens(), 28_000 * 800 / 1000);
    assert_eq!(declared.retain_target_tokens(), 28_000 * 160 / 1000);

    let narrowed = model.narrowed_to(75);
    assert_eq!(narrowed.max_tokens, 24_000);
    assert_eq!(
        narrowed.reserved_output_tokens, 1_000,
        "narrowing never changes the answer ceiling"
    );
    assert_eq!(narrowed.threshold_tokens(), 23_000 * 800 / 1000);
    assert_eq!(narrowed.retain_target_tokens(), 23_000 * 160 / 1000);

    let below_reserve = model.narrowed_to(2);
    assert_eq!(below_reserve.max_tokens, 640);
    assert_eq!(below_reserve.reserved_output_tokens, 1_000);
    assert_eq!(below_reserve.threshold_tokens(), 0);
    assert_eq!(below_reserve.retain_target_tokens(), 0);

    // A caller cap above the declaration never widens the reserve; zero means "no cap".
    let capped_high = ContextBudget::for_model(
        ModelLimits::declared(32_000, 4_000).expect("limits"),
        Some(64_000),
    );
    assert_eq!(capped_high.reserved_output_tokens, 4_000);
    assert_eq!(capped_high.threshold_tokens(), 28_000 * 800 / 1000);
    let capped_zero = ContextBudget::for_model(
        ModelLimits::declared(32_000, 4_000).expect("limits"),
        Some(0),
    );
    assert_eq!(capped_zero.reserved_output_tokens, 4_000);
}

#[test]
fn the_last_four_turns_stay_verbatim_when_they_fit_the_retain_target() {
    let window = 32_000;
    let budget = budget(window, 400, 4, 800, 160);
    let mut events = Vec::new();
    // Three bulk turns (~9 000 tokens each) drive the prompt over the threshold.
    for turn in 0..3u64 {
        let sequence = turn * 2 + 1;
        let bulk = "x".repeat(18_000);
        events.push(user(sequence, &format!("bulk-{turn} {bulk}")));
        events.push(assistant(
            sequence + 1,
            &format!("bulk-answer-{turn} {bulk}"),
        ));
    }
    // Four tiny recent turns fit comfortably inside the 0.16 target (5 120 tokens).
    for turn in 3..7u64 {
        let sequence = turn * 2 + 1;
        events.push(user(sequence, &format!("recent-{turn} ask")));
        events.push(assistant(sequence + 1, &format!("recent-{turn} answer")));
    }
    let state = assemble(
        "system",
        History::of(&events),
        None,
        &budget,
        &pet_context::NoBlobs,
        0,
    );
    let plan = state
        .compaction
        .clone()
        .expect("the bulk turns trigger a fold");
    assert_eq!(
        plan.keep_from_sequence, 7,
        "the cut lands at the start of the fourth turn, keeping the last four turns verbatim"
    );
    let tail = tail_messages(&state);
    let kept = user_messages(&tail);
    assert_eq!(kept.len(), 4, "{kept:?}");
    for turn in 3..7 {
        assert!(
            kept.iter().any(|ask| ask == &format!("recent-{turn} ask")),
            "recent turn {turn} stays verbatim: {kept:?}"
        );
    }
    assert!(
        message_tokens(&tail) <= budget.retain_target_tokens(),
        "the four-turn tail fits the 0.16 target"
    );
}

#[test]
fn the_retain_target_advances_the_cut_but_never_folds_the_current_ask() {
    let window = 16_000;
    let budget = budget(window, 400, 4, 800, 160);
    let target = budget.retain_target_tokens();
    let mut events = Vec::new();
    for turn in 0..2u64 {
        let sequence = turn * 2 + 1;
        let bulk = "p".repeat(8_000);
        events.push(user(sequence, &format!("earlier-{turn} {bulk}")));
        events.push(assistant(
            sequence + 1,
            &format!("earlier-answer-{turn} {bulk}"),
        ));
    }
    let current_ask = format!("CURRENT-ASK-MARKER {}", "q".repeat(20_000));
    events.push(user(5, &current_ask));
    let state = assemble(
        "system",
        History::of(&events),
        None,
        &budget,
        &pet_context::NoBlobs,
        0,
    );
    let plan = state.compaction.clone().expect("a fold is due");
    assert!(
        plan.cut_sequence < 5,
        "the current ask (sequence 5) is not in the folded range: {:?}",
        plan
    );
    assert!(
        message_tokens(&tail_messages(&state)) > target,
        "the current ask alone exceeds the 0.16 target"
    );
    let messages = state.messages();
    let kept = user_messages(&messages);
    assert!(
        kept.iter().any(|text| text == &current_ask),
        "the current ask arrives verbatim even past the retain target: {kept:?}"
    );
}

#[test]
fn old_budget_json_reads_defaults_and_invalid_ratios_are_refused() {
    let old: Value = json!({
        "maxTokens": 32_768,
        "reservedOutputTokens": 4_096,
        "keepRecentTurns": 4,
        "forceFold": false,
        "cheapLayers": true,
    });
    let budget: ContextBudget = serde_json::from_value(old).expect("old JSON reads");
    assert_eq!(budget.threshold_permille, 800);
    assert_eq!(budget.retain_permille, 160);
    let encoded = serde_json::to_value(&budget).expect("serializes");
    assert_eq!(encoded["thresholdPermille"], json!(800));
    assert_eq!(encoded["retainPermille"], json!(160));

    let model =
        ContextBudget::for_model(ModelLimits::declared(32_000, 4_000).expect("limits"), None);
    assert_eq!(model.threshold_permille, 800);
    assert_eq!(model.retain_permille, 160);
    let narrowed = model.narrowed_to(75);
    assert_eq!(narrowed.threshold_permille, 800);
    assert_eq!(narrowed.retain_permille, 160);
    let custom = ContextBudget {
        threshold_permille: 900,
        retain_permille: 200,
        ..model.clone()
    };
    let custom_narrowed = custom.narrowed_to(50);
    assert_eq!(custom_narrowed.threshold_permille, 900);
    assert_eq!(custom_narrowed.retain_permille, 200);

    for (threshold, retain) in [
        (800, 0),
        (800, 800),
        (800, 801),
        (0, 0),
        (1001, 160),
        (160, 160),
    ] {
        let invalid = ContextBudget {
            threshold_permille: threshold,
            retain_permille: retain,
            ..model.clone()
        };
        assert!(
            invalid.validate().is_err(),
            "({threshold}, {retain}) must be refused, not clamped"
        );
        let json = json!({
            "maxTokens": 32_000,
            "reservedOutputTokens": 4_000,
            "keepRecentTurns": 4,
            "thresholdPermille": threshold,
            "retainPermille": retain,
        });
        assert!(
            serde_json::from_value::<ContextBudget>(json).is_err(),
            "({threshold}, {retain}) must fail deserialization"
        );
    }
}

#[test]
#[should_panic(expected = "retain_permille")]
fn an_invalid_ratio_is_refused_at_assembly() {
    let budget = budget(32_000, 400, 4, 800, 900);
    let _ = assemble(
        "system",
        History::of(&[user(1, "ask")]),
        None,
        &budget,
        &pet_context::NoBlobs,
        0,
    );
}

fn folded_plan_and_events() -> (Vec<EventEnvelope>, pet_context::CompactionPlan) {
    // A 12-turn history with bulk assistant output: the cut folds several asks and pins
    // the newest folded one.
    let mut events = Vec::new();
    for turn in 0..12u64 {
        let sequence = turn * 2 + 1;
        let ask = format!("TASK-{turn:02} {}", "t".repeat(120));
        events.push(user(sequence, &ask));
        events.push(assistant(
            sequence + 1,
            &format!("work-{turn} {}", "w".repeat(800)),
        ));
    }
    let budget = budget(2_000, 50, 4, 800, 160);
    let state = assemble(
        "system",
        History::of(&events),
        None,
        &budget,
        &pet_context::NoBlobs,
        0,
    );
    let plan = state.compaction.clone().expect("bulk work folds");
    (events, plan)
}

#[test]
fn the_pinned_task_is_kept_inside_the_summary_budget_with_many_earlier_asks() {
    let (_events, plan) = folded_plan_and_events();
    let sections = plan.sections.as_ref().expect("sections");
    let pinned = sections.pinned_task.as_ref().expect("a pinned task");
    assert!(
        pinned.contains("TASK-09") || pinned.contains("TASK-10"),
        "the pinned task is the newest folded ask: {pinned}"
    );
    assert!(
        sections.earlier_tasks.len() <= pet_context::SUMMARY_ASK_LIMIT,
        "at most {} earlier asks are quoted: {}",
        pet_context::SUMMARY_ASK_LIMIT,
        sections.earlier_tasks.len()
    );
    assert!(
        plan.summary_text.chars().count() <= pet_context::SUMMARY_BUDGET_CHARS,
        "summary is {} chars",
        plan.summary_text.chars().count()
    );
    assert!(
        plan.summary_text.contains("task (pinned, newest folded)"),
        "the pinned slot is rendered: {}",
        plan.summary_text
    );
    assert!(
        plan.summary_text.contains(pinned),
        "the pinned task itself is rendered: {}",
        plan.summary_text
    );
    let request = summary_request(&plan).expect("sections can ask the model");
    let material = &request.messages[0].text;
    assert!(
        material.contains(pinned),
        "the summary request quotes the pinned task it may not shorten"
    );
    assert_eq!(request.max_chars, pet_context::SUMMARY_BUDGET_CHARS);
}

#[test]
fn a_rejected_or_empty_model_summary_keeps_the_deterministic_summary() {
    let (_events, plan) = folded_plan_and_events();
    assert_eq!(plan.summary_source, SummarySource::Mechanical);
    assert_eq!(plan.summary_fallback, None);
    assert!(!plan.summary_text.trim().is_empty());

    for reply in [
        "",
        "not json at all",
        "{}",
        r#"{"unfinished": "not an array"}"#,
        r#"{"unfinished": [{"text": "x", "sequence": 999}]}"#,
    ] {
        let mut candidate = plan.clone();
        match adopt_semantic_summary(&mut candidate, reply) {
            SummaryAdoption::Rejected(reason) => assert!(!reason.is_empty()),
            SummaryAdoption::Adopted => panic!("{reply:?} must not be adopted"),
        }
        assert_eq!(
            candidate.summary_text, plan.summary_text,
            "{reply:?} must leave the deterministic summary unchanged"
        );
        assert_eq!(candidate.summary_source, SummarySource::Mechanical);
        assert!(!candidate.summary_text.trim().is_empty());
    }

    let mut adopted = plan.clone();
    let pinned_before = adopted
        .sections
        .as_ref()
        .and_then(|sections| sections.pinned_task.clone());
    let reply = r#"{"pinnedTask":"short","unfinished":["run the acceptance check"]}"#;
    assert_eq!(
        adopt_semantic_summary(&mut adopted, reply),
        SummaryAdoption::Adopted
    );
    assert_eq!(adopted.summary_source, SummarySource::Model);
    assert_eq!(
        adopted
            .sections
            .as_ref()
            .and_then(|sections| sections.pinned_task.clone()),
        pinned_before,
        "the model cannot replace the pinned task"
    );
    assert!(adopted.summary_text.contains("run the acceptance check"));
}

#[test]
fn consecutive_low_yield_folds_stop_with_the_halt_reason() {
    let mut events = Vec::new();
    for turn in 0..12u64 {
        events.push(user(turn * 2 + 1, "ok"));
        events.push(assistant(turn * 2 + 2, "yes"));
    }
    // A tiny window preserves the exact legacy boundary semantics of the low-yield rule.
    let budget = budget(60, 5, 2, 1000, 999);
    let state = build("system", &events, None, &budget);
    let plan = state
        .compaction
        .clone()
        .expect("the first fold is still worth it");
    assert!(plan.cut_sequence <= 20);
    let halt = state
        .compaction_halt
        .expect("folding stops with a reason instead of failing later");
    assert_eq!(halt.reason, CompactionHaltReason::LowYield);
    assert_eq!(
        halt.consecutive_low_yield_folds, 2,
        "MAX_LOW_YIELD_FOLDS = 2 stops the loop"
    );
}
