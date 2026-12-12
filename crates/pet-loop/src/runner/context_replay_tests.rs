use super::tool_call::RejectedCall;
use super::RejectionReplay;

use pet_kernel::event::ErrorClass;
use pet_kernel::ports::{ChatMessage, Role};

fn refusal(id: &str, answer: &str) -> RejectedCall {
    RejectedCall {
        operation_id: id.into(),
        tool_name: "fs.edit".into(),
        arguments: r#"{"path":"report.md"}"#.into(),
        answer: answer.into(),
        error_class: ErrorClass::InvalidInput,
    }
}

#[test]
fn failed_dispatch_preserves_pair_and_successful_dispatch_consumes_it_once() {
    let calls = vec![refusal("op:first", "prior read required")];
    let mut failed_turn = RejectionReplay::default();
    let mut request = vec![ChatMessage::new(Role::User, "continue")];
    failed_turn.append_to(&calls, &mut request);
    assert_eq!(request.len(), 3);
    failed_turn.note_dispatch(&calls, false);
    let mut retry = vec![ChatMessage::new(Role::User, "retry")];
    failed_turn.append_to(&calls, &mut retry);
    assert_eq!(retry.len(), 3);
    failed_turn.note_dispatch(&calls, true);
    let mut next_request = vec![ChatMessage::new(Role::User, "continue")];
    failed_turn.append_to(&calls, &mut next_request);
    assert_eq!(next_request.len(), 1);
}

#[test]
fn concurrent_turns_replay_only_their_pairs_across_failed_and_successful_dispatch() {
    use std::sync::{Arc, Barrier};
    use std::thread;

    let gate = Arc::new(Barrier::new(2));
    let first_gate = gate.clone();
    let first = thread::spawn(move || {
        let calls = vec![refusal("turn-a:op", "turn A refusal")];
        let mut state = RejectionReplay::default();
        let mut first_request = Vec::new();
        state.append_to(&calls, &mut first_request);
        first_gate.wait();
        state.note_dispatch(&calls, false);
        let mut retry_request = Vec::new();
        state.append_to(&calls, &mut retry_request);
        first_gate.wait();
        state.note_dispatch(&calls, true);
        let mut final_request = Vec::new();
        state.append_to(&calls, &mut final_request);
        (first_request, retry_request, final_request)
    });

    let second_gate = gate.clone();
    let second = thread::spawn(move || {
        let calls = vec![refusal("turn-b:op", "turn B refusal")];
        let mut state = RejectionReplay::default();
        let mut first_request = Vec::new();
        state.append_to(&calls, &mut first_request);
        second_gate.wait();
        state.note_dispatch(&calls, true);
        let mut final_request = Vec::new();
        state.append_to(&calls, &mut final_request);
        second_gate.wait();
        (first_request, final_request)
    });

    let (a_first, a_retry, a_final) = first.join().expect("turn A thread");
    let (b_first, b_final) = second.join().expect("turn B thread");
    let pair_ids = |messages: &[ChatMessage]| {
        messages
            .iter()
            .flat_map(|message| message.tool_calls.iter().map(|call| call.id.clone()))
            .collect::<Vec<_>>()
    };
    assert_eq!(pair_ids(&a_first), ["turn-a:op"]);
    assert_eq!(pair_ids(&a_retry), ["turn-a:op"]);
    assert!(pair_ids(&a_final).is_empty());
    assert_eq!(pair_ids(&b_first), ["turn-b:op"]);
    assert!(pair_ids(&b_final).is_empty());
    assert!(a_first
        .iter()
        .any(|message| message.text == "turn A refusal"));
    assert!(a_retry
        .iter()
        .all(|message| !message.text.contains("turn B refusal")));
    assert!(b_first
        .iter()
        .all(|message| !message.text.contains("turn A refusal")));
}
