//! Steering durability, scope-derived receipt identities, and machine/user classification.

use std::path::PathBuf;
use std::sync::{Arc, Mutex};

use serde_json::json;

use pet_kernel::canonical::payload_digest;
use pet_kernel::event::Category;
use pet_kernel::ports::{
    AcceptanceReceipt, BoxFut, CapabilityState, FinishReason, ModelCapabilities, ModelLimits,
    PermissionMode, Provider, ProviderError, ProviderOutcome, ProviderRequest, ProviderSink,
    ToolCallDraft, Usage,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity, SourceKind};
use pet_loop::recovery::{flush_steering, recover, steering_receipt_event_id, SteeringOrigin};
use pet_loop::{
    ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering,
    SteeringInput, SteeringQueue, SteeringReceipt, SteeringStatus, TurnControl, TurnRequest,
    TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_store::{NewEvent, PendingSteeringSave, Store, StoreOptions};

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-steering-durability-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("temp root");
    root
}

fn open(root: &PathBuf, instance: &str, epoch: u64) -> Store {
    Store::open(StoreOptions::new(root, "profile:steer", instance, epoch)).expect("store opens")
}

fn identity(instance: &str, epoch: u64, session: &str, branch: &str) -> Identity {
    Identity::new(
        "profile:steer",
        instance,
        epoch,
        "backend:local-harness",
        session,
        branch,
    )
}

fn accept(
    store: &Store,
    identity: &Identity,
    submission_id: &str,
    text: &str,
    receipt_id: &str,
) -> AcceptanceReceipt {
    let payload = json!({"text": text});
    let dedup = DedupKey::from_identity(identity, submission_id);
    match store
        .accept_submission(&dedup, &payload, receipt_id, None)
        .expect("accept")
    {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        AcceptOutcome::Conflict { .. } => panic!("unexpected conflict"),
    }
}

fn steering_input(
    submission_id: &str,
    receipt: AcceptanceReceipt,
    text: &str,
    target_turn: Option<&str>,
) -> SteeringInput {
    SteeringInput {
        submission_id: submission_id.to_string(),
        steering_receipt: SteeringReceipt {
            submission_id: submission_id.to_string(),
            accepted_at: receipt.accepted_at.clone(),
            target_turn_id: target_turn.map(str::to_string),
            status: SteeringStatus::Accepted,
            reason: None,
        },
        receipt,
        text: text.to_string(),
    }
}

#[test]
fn the_same_submission_id_in_two_scopes_never_collides() {
    let root = temp_root("cross-scope");
    let store = open(&root, "instance:a", 1);
    let first_identity = identity("instance:a", 1, "session:a", "branch:main").with_turn("turn:a");
    let second_identity = identity("instance:a", 1, "session:b", "branch:main").with_turn("turn:b");
    store
        .record_turn_start(&first_identity, "turn:a", None)
        .expect("turn a");
    store
        .record_turn_start(&second_identity, "turn:b", None)
        .expect("turn b");
    let submission = "submission:same-name";
    let first_receipt = accept(
        &store,
        &first_identity,
        submission,
        "first text",
        "receipt:a-same-name",
    );
    let second_receipt = accept(
        &store,
        &second_identity,
        submission,
        "second text",
        "receipt:b-same-name",
    );

    let first_queue = SharedSteering::new();
    first_queue.push(steering_input(
        submission,
        first_receipt,
        "first text",
        Some("turn:a"),
    ));
    let (first_ids, first_written) =
        flush_steering(&store, &first_identity, &first_queue, &NullDisplay, false)
            .expect("first flush");
    assert_eq!(first_ids, vec![submission.to_string()]);
    assert!(first_written > 0);

    let second_queue = SharedSteering::new();
    second_queue.push(steering_input(
        submission,
        second_receipt,
        "second text",
        Some("turn:b"),
    ));
    let (second_ids, second_written) =
        flush_steering(&store, &second_identity, &second_queue, &NullDisplay, false)
            .expect("second flush");
    assert_eq!(second_ids, vec![submission.to_string()]);
    assert!(second_written > 0);

    let first_events = store
        .read_all_events("session:a", "branch:main")
        .expect("first branch");
    let second_events = store
        .read_all_events("session:b", "branch:main")
        .expect("second branch");
    let first_receipt_ids: Vec<&str> = first_events
        .iter()
        .filter(|event| event.category == Category::SteeringReceipt)
        .map(|event| event.event_id.as_str())
        .collect();
    let second_receipt_ids: Vec<&str> = second_events
        .iter()
        .filter(|event| event.category == Category::SteeringReceipt)
        .map(|event| event.event_id.as_str())
        .collect();
    assert_eq!(first_receipt_ids.len(), 2);
    assert_eq!(second_receipt_ids.len(), 2);
    assert!(first_receipt_ids
        .iter()
        .all(|id| !second_receipt_ids.contains(id)));
    assert_eq!(
        steering_receipt_event_id(&first_identity, submission, "accepted"),
        first_receipt_ids[0]
    );
    assert_ne!(
        steering_receipt_event_id(&first_identity, submission, "undelivered"),
        first_receipt_ids[0]
    );
    assert_ne!(
        steering_receipt_event_id(&first_identity, submission, "undelivered"),
        steering_receipt_event_id(&second_identity, submission, "undelivered")
    );

    // Replaying the same submission after a restart is idempotent: no event is written
    // and no second receipt is appended.
    let before_retry = first_events.len();
    drop(store);
    let reopened = open(&root, "instance:next", 2);
    let retry_identity =
        identity("instance:next", 2, "session:a", "branch:main").with_turn("turn:a");
    let retry_queue = SharedSteering::new();
    let retry_receipt = accept(
        &reopened,
        &retry_identity,
        submission,
        "first text",
        "receipt:a-same-name",
    );
    retry_queue.push(steering_input(
        submission,
        retry_receipt,
        "first text",
        Some("turn:a"),
    ));
    let (retry_ids, retry_written) =
        flush_steering(&reopened, &retry_identity, &retry_queue, &NullDisplay, true)
            .expect("retry flush");
    assert!(
        retry_ids.is_empty(),
        "already drained is not pending: {retry_ids:?}"
    );
    assert_eq!(retry_written, 0);
    assert_eq!(
        reopened
            .read_all_events("session:a", "branch:main")
            .expect("reopened branch")
            .len(),
        before_retry
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_mixed_batch_keeps_machine_and_real_steering_distinguishable() {
    let root = temp_root("mixed");
    let store = open(&root, "instance:a", 1);
    let identity =
        identity("instance:a", 1, "session:mixed", "branch:main").with_turn("turn:mixed");
    store
        .record_turn_start(&identity, "turn:mixed", None)
        .expect("turn start");
    let machine_id = "submission:turn-mixed-checkpoint-3";
    let machine_receipt = accept(
        &store,
        &identity,
        machine_id,
        "Stop checkpoint: continue",
        "receipt:mixed-checkpoint",
    );
    let user_id = "submission:mixed-user";
    let user_receipt = accept(
        &store,
        &identity,
        user_id,
        "real user correction",
        "receipt:mixed-user",
    );

    let queue = SharedSteering::new();
    // Machine continuation first, then a real user steering in the same batch.
    queue
        .offer_continuation(&mut || {
            Ok(steering_input(
                machine_id,
                machine_receipt.clone(),
                "Stop checkpoint: continue",
                Some("turn:mixed"),
            ))
        })
        .expect("offer continuation");
    queue.push(steering_input(
        user_id,
        user_receipt,
        "real user correction",
        Some("turn:mixed"),
    ));

    let (admitted, _written) =
        flush_steering(&store, &identity, &queue, &NullDisplay, true).expect("flush mixed");
    assert_eq!(
        admitted,
        vec![user_id.to_string()],
        "a machine continuation is not a user correction saved for the next turn"
    );

    let events = store
        .read_all_events("session:mixed", "branch:main")
        .expect("events");
    let intents: Vec<_> = events
        .iter()
        .filter(|event| {
            event.category == Category::UserIntent
                && event.payload["intentKind"].as_str() == Some("steering")
        })
        .collect();
    assert_eq!(intents.len(), 2);
    let machine = intents
        .iter()
        .find(|event| event.payload["submissionId"] == machine_id)
        .expect("machine intent");
    let user = intents
        .iter()
        .find(|event| event.payload["submissionId"] == user_id)
        .expect("user intent");
    assert_eq!(machine.payload["sourceKind"], "integration");
    assert_eq!(
        machine.payload["applicationSource"]["machine"]["subtype"],
        "checkpoint"
    );
    assert_eq!(user.payload["sourceKind"], "ui");
    assert!(user.payload.get("applicationSource").is_none());
    assert!(SteeringOrigin::classify(machine_id, Some(&machine.payload)).is_machine());
    assert!(SteeringOrigin::classify(user_id, Some(&user.payload)).is_user());
    assert!(
        SteeringOrigin::classify(machine_id, Some(&json!({"sourceKind": "ui"})),).is_machine(),
        "the persisted submission subtype keeps replay distinguishable"
    );
    let machine_receipt = store
        .steering_receipt("session:mixed", "branch:main", machine_id)
        .expect("machine receipt read")
        .expect("machine receipt");
    assert_eq!(machine_receipt.status, "deferred");
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn steering_generations_are_monotonic_and_confirmation_only_advances_adopted_ones() {
    let root = temp_root("generations");
    let store = open(&root, "instance:a", 1);
    let identity =
        identity("instance:a", 1, "session:generations", "branch:main").with_turn("turn:gen");

    let queue = Arc::new(SharedSteering::new());
    let generations = Arc::new(Mutex::new(Vec::new()));
    let observed = Arc::clone(&generations);
    queue.observe_offers_with_generation(Arc::new(move |generation| {
        observed.lock().expect("generations").push(generation);
    }));

    let first_id = "submission:gen-first";
    let second_id = "submission:gen-second";
    let first_receipt = accept(&store, &identity, first_id, "first", "receipt:gen-first");
    let second_receipt = accept(&store, &identity, second_id, "second", "receipt:gen-second");
    queue.push(steering_input(
        first_id,
        first_receipt.clone(),
        "first",
        Some("turn:gen"),
    ));
    queue.push(steering_input(
        second_id,
        second_receipt,
        "second",
        Some("turn:gen"),
    ));
    queue.push(steering_input(
        first_id,
        first_receipt,
        "first",
        Some("turn:gen"),
    ));
    assert_eq!(
        *generations.lock().expect("generations"),
        vec![1, 2],
        "duplicate offers neither advance nor re-notify the generation"
    );

    let confirmed = Arc::new(Mutex::new(Vec::new()));
    queue.admitted(first_id);
    let observed_confirm = Arc::clone(&confirmed);
    let mut confirm = |generation: Option<u64>| {
        observed_confirm.lock().expect("confirmed").push(generation);
    };
    assert!(
        !queue.confirm_drained(&mut confirm),
        "the second input is still pending"
    );
    assert_eq!(
        *confirmed.lock().expect("confirmed"),
        vec![Some(1)],
        "confirmation advances only the adopted first generation"
    );

    queue.admitted(second_id);
    assert!(queue.confirm_drained(&mut confirm));
    assert_eq!(
        *confirmed.lock().expect("confirmed"),
        vec![Some(1), Some(2)],
        "adopting the second input advances its own generation"
    );

    let machine_id = "submission:turn-gen-checkpoint-3";
    let machine_receipt = accept(
        &store,
        &identity,
        machine_id,
        "continue checkpoint",
        "receipt:gen-checkpoint",
    );
    queue
        .offer_continuation(&mut || {
            Ok(steering_input(
                machine_id,
                machine_receipt.clone(),
                "continue checkpoint",
                Some("turn:gen"),
            ))
        })
        .expect("machine continuation offered");
    assert_eq!(
        generations.lock().expect("generations").len(),
        2,
        "a machine continuation does not fire the user arrival observer"
    );
    queue.admitted(machine_id);
    assert!(queue.confirm_drained(&mut confirm));
    assert_eq!(
        *confirmed.lock().expect("confirmed"),
        vec![Some(1), Some(2), None],
        "a machine-only confirmation does not manufacture a user generation"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn interleaved_queues_on_one_thread_keep_their_generations_separate() {
    let root = temp_root("interleaved-generations");
    let store = open(&root, "instance:a", 1);
    let identity_a = identity("instance:a", 1, "session:alice", "branch:main").with_turn("turn:a");
    let identity_b = identity("instance:a", 1, "session:bob", "branch:main").with_turn("turn:b");

    let queue_a = Arc::new(SharedSteering::new());
    let queue_b = Arc::new(SharedSteering::new());
    let generations_a = Arc::new(Mutex::new(Vec::new()));
    let generations_b = Arc::new(Mutex::new(Vec::new()));
    for (queue, observed) in [(&queue_a, &generations_a), (&queue_b, &generations_b)] {
        let observed = Arc::clone(observed);
        queue.observe_offers_with_generation(Arc::new(move |generation| {
            observed.lock().expect("generations").push(generation);
        }));
    }

    let a1 = "submission:alice-1";
    let a2 = "submission:alice-2";
    let b1 = "submission:bob-1";
    let b2 = "submission:bob-2";
    let a1_receipt = accept(&store, &identity_a, a1, "a1", "receipt:alice-1");
    let a2_receipt = accept(&store, &identity_a, a2, "a2", "receipt:alice-2");
    let b1_receipt = accept(&store, &identity_b, b1, "b1", "receipt:bob-1");
    let b2_receipt = accept(&store, &identity_b, b2, "b2", "receipt:bob-2");

    queue_a.push(steering_input(a1, a1_receipt, "a1", Some("turn:a")));
    queue_b.push(steering_input(b1, b1_receipt, "b1", Some("turn:b")));
    queue_a.push(steering_input(a2, a2_receipt, "a2", Some("turn:a")));
    queue_b.push(steering_input(b2, b2_receipt, "b2", Some("turn:b")));
    assert_eq!(
        *generations_a.lock().expect("generations a"),
        vec![1, 2],
        "queue A counts its own offers"
    );
    assert_eq!(
        *generations_b.lock().expect("generations b"),
        vec![1, 2],
        "queue B counts its own offers independently"
    );

    let mut confirmed_a = Vec::new();
    let mut confirmed_b = Vec::new();
    queue_a.admitted(a1);
    {
        let mut confirm = |generation: Option<u64>| confirmed_a.push(generation);
        assert!(!queue_a.confirm_drained(&mut confirm));
    }
    queue_b.admitted(b1);
    {
        let mut confirm = |generation: Option<u64>| confirmed_b.push(generation);
        assert!(!queue_b.confirm_drained(&mut confirm));
    }
    queue_a.admitted(a2);
    {
        let mut confirm = |generation: Option<u64>| confirmed_a.push(generation);
        assert!(queue_a.confirm_drained(&mut confirm));
    }
    queue_b.admitted(b2);
    {
        let mut confirm = |generation: Option<u64>| confirmed_b.push(generation);
        assert!(queue_b.confirm_drained(&mut confirm));
    }
    assert_eq!(
        confirmed_a,
        vec![Some(1), Some(2)],
        "queue A confirms its own adopted generations in order"
    );
    assert_eq!(
        confirmed_b,
        vec![Some(1), Some(2)],
        "queue B confirms its own adopted generations in order"
    );
    let _ = std::fs::remove_dir_all(&root);
}

fn pending_save(
    identity: &Identity,
    receipt: &AcceptanceReceipt,
    content_ref: pet_kernel::BlobRef,
) -> PendingSteeringSave {
    pending_save_for(
        identity,
        "submission:survive-kill",
        receipt,
        content_ref,
        "ui",
        None,
    )
}

fn pending_save_for(
    identity: &Identity,
    submission_id: &str,
    receipt: &AcceptanceReceipt,
    content_ref: pet_kernel::BlobRef,
    source_kind: &str,
    machine_subtype: Option<&str>,
) -> PendingSteeringSave {
    PendingSteeringSave {
        dedup: DedupKey::from_identity(identity, submission_id),
        target_turn_id: identity.turn_id.clone().expect("turn"),
        receipt_id: receipt.receipt_id.clone(),
        accepted_at: receipt.accepted_at.clone(),
        payload_digest: receipt.payload_digest.clone(),
        content_ref,
        source_kind: source_kind.to_string(),
        machine_subtype: machine_subtype.map(str::to_string),
    }
}

#[test]
fn a_pending_steering_survives_a_kill_before_the_first_flush() {
    let root = temp_root("kill-before-flush");
    let submission = "submission:survive-kill";
    let text = "this correction must survive the kill";
    {
        let store = open(&root, "instance:a", 1);
        let identity =
            identity("instance:a", 1, "session:kill", "branch:main").with_turn("turn:kill");
        store
            .record_turn_start(&identity, "turn:kill", None)
            .expect("turn start");
        let receipt = accept(
            &store,
            &identity,
            submission,
            text,
            "receipt:kill-before-flush",
        );
        let content = store.put_blob(text.as_bytes()).expect("blob");
        let pending = store
            .save_pending_steering(pending_save(&identity, &receipt, content))
            .expect("save pending");
        assert_eq!(pending.target_turn_id, "turn:kill");
        assert_eq!(pending.generation, 1);
        // killed here: no flush, no steering intent, no receipt event.
    }

    let reopened = open(&root, "instance:b", 2);
    let identity = identity("instance:b", 2, "session:kill", "branch:main");
    let outcome = recover(&reopened, &identity).expect("recover");
    assert_eq!(outcome.settled.len(), 1);
    let events = reopened
        .read_all_events("session:kill", "branch:main")
        .expect("events");
    let intent = events
        .iter()
        .find(|event| {
            event.category == Category::UserIntent
                && event.payload["submissionId"] == submission
                && event.payload["intentKind"] == "steering"
        })
        .expect("the accepted steering text entered the branch without a resend");
    let digest = intent.payload["contentRef"]["digest"]
        .as_str()
        .expect("content digest");
    assert_eq!(reopened.get_blob(digest).expect("blob"), text.as_bytes());
    let receipt_states: Vec<&str> = events
        .iter()
        .filter(|event| event.category == Category::SteeringReceipt)
        .map(|event| event.payload["status"].as_str().expect("status"))
        .collect();
    assert_eq!(receipt_states, ["accepted", "deferred"]);
    let terminal = reopened
        .durable_turn_terminal("session:kill", "branch:main", "turn:kill")
        .expect("terminal")
        .expect("terminal exists");
    let pending: Vec<&str> = terminal.payload["pendingItems"]
        .as_array()
        .expect("pending items")
        .iter()
        .map(|item| item.as_str().expect("item"))
        .collect();
    assert!(
        pending.iter().any(|item| item.contains(submission)),
        "the terminal names the steering it kept: {pending:?}"
    );
    let dedup = DedupKey::from_identity(&identity.with_turn("turn:kill"), submission);
    assert_eq!(
        reopened
            .pending_steering(&dedup)
            .expect("pending row")
            .expect("row")
            .state,
        pet_store::PENDING_STEERING_DEFERRED
    );

    let before = events.len();
    recover(&reopened, &identity).expect("second recover");
    assert_eq!(
        reopened
            .read_all_events("session:kill", "branch:main")
            .expect("events")
            .len(),
        before,
        "a second recovery writes nothing"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn automatic_review_and_wrap_up_intents_never_appear_as_deferred_user_steering() {
    let root = temp_root("machine-not-pending");
    let store = open(&root, "instance:a", 1);
    let machine_identity =
        identity("instance:a", 1, "session:machine", "branch:main").with_turn("turn:machine");
    store
        .record_turn_start(&machine_identity, "turn:machine", None)
        .expect("turn start");
    store
        .append_events(vec![NewEvent::new(
            "event:machine-answer",
            Category::ModelMessage,
            &machine_identity,
            json!({
                "requestId": "request:machine-answer",
                "providerId": "test",
                "modelId": "test-model",
                "finishReason": "stop",
                "blocks": [{"kind": "text", "text": "first answer"}],
            }),
        )])
        .expect("model answer");
    let intent = |event_id: &str, submission: &str, source_kind: &str, machine: Option<&str>| {
        let mut payload = json!({
            "submissionId": submission,
            "acceptanceReceiptRef": format!("receipt:{}", submission.replace(':', "-")),
            "intentKind": "steering",
            "sourceKind": source_kind,
            "payloadDigest": payload_digest(&json!({"text": submission})).expect("digest"),
            "canonicalizationVersion": "g1-cjson-v1",
        });
        if let Some(subtype) = machine {
            payload["applicationSource"] = json!({
                "machine": {"subtype": subtype, "source": "harness"}
            });
        }
        NewEvent::new(event_id, Category::UserIntent, &machine_identity, payload)
    };
    store
        .append_events(vec![
            intent(
                "event:machine-checkpoint-intent",
                "submission:turn-machine-checkpoint-2",
                "integration",
                Some("checkpoint"),
            ),
            intent(
                "event:machine-wrap-up-intent",
                "submission:turn-machine-wrap-up",
                "integration",
                Some("wrap-up"),
            ),
            intent("event:real-user-intent", "submission:real-user", "ui", None),
        ])
        .expect("append intents");
    drop(store);

    let reopened = open(&root, "instance:b", 2);
    let restarted = identity("instance:b", 2, "session:machine", "branch:main");
    recover(&reopened, &restarted).expect("recover");
    let terminal = reopened
        .durable_turn_terminal("session:machine", "branch:main", "turn:machine")
        .expect("terminal read")
        .expect("terminal exists");
    let pending: Vec<&str> = terminal.payload["pendingItems"]
        .as_array()
        .expect("pending items")
        .iter()
        .filter_map(|item| item.as_str())
        .collect();
    assert!(
        pending
            .iter()
            .any(|item| item.contains("submission:real-user")),
        "the real user's correction stays pending: {pending:?}"
    );
    assert!(
        pending
            .iter()
            .all(|item| !item.contains("checkpoint") && !item.contains("wrap-up")),
        "automatic review/wrap-up guidance must not impersonate a user correction: {pending:?}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_pending_steering_answered_before_the_kill_converges_to_drained() {
    let root = temp_root("answered-pending");
    let submission = "submission:survive-kill";
    let text = "answered correction";
    {
        let store = open(&root, "instance:a", 1);
        let identity =
            identity("instance:a", 1, "session:answered", "branch:main").with_turn("turn:answered");
        store
            .record_turn_start(&identity, "turn:answered", None)
            .expect("turn start");
        let receipt = accept(
            &store,
            &identity,
            submission,
            text,
            "receipt:answered-pending",
        );
        let content = store.put_blob(text.as_bytes()).expect("blob");
        store
            .save_pending_steering(pending_save(&identity, &receipt, content.clone()))
            .expect("save pending");
        let accepted = SteeringReceipt {
            submission_id: submission.to_string(),
            accepted_at: receipt.accepted_at.clone(),
            target_turn_id: Some("turn:answered".to_string()),
            status: SteeringStatus::Accepted,
            reason: None,
        };
        let intent = NewEvent::new(
            "event:intent-answered-pending",
            Category::UserIntent,
            &identity,
            json!({
                "submissionId": submission,
                "acceptanceReceiptRef": receipt.receipt_id,
                "intentKind": "steering",
                "sourceKind": "ui",
                "payloadDigest": payload_digest(&json!({"text": text})).expect("digest"),
                "canonicalizationVersion": "g1-cjson-v1",
                "contentRef": content,
            }),
        );
        let accepted_event = NewEvent::new(
            steering_receipt_event_id(&identity, submission, "accepted"),
            Category::SteeringReceipt,
            &identity,
            serde_json::to_value(&accepted).expect("receipt serializes"),
        );
        store
            .append_admitted_intent_with_events(intent, vec![accepted_event])
            .expect("admit steering");
        store
            .append_events(vec![NewEvent::new(
                "event:answered-model-message",
                Category::ModelMessage,
                &identity,
                json!({
                    "requestId": "request:answered-pending",
                    "providerId": "test",
                    "modelId": "test-model",
                    "finishReason": "stop",
                    "blocks": [{"kind": "text", "text": "done after steering"}],
                }),
            )])
            .expect("model answer");
    }

    let reopened = open(&root, "instance:b", 2);
    let identity = identity("instance:b", 2, "session:answered", "branch:main");
    recover(&reopened, &identity).expect("recover");
    let dedup = DedupKey::from_identity(&identity.with_turn("turn:answered"), submission);
    assert_eq!(
        reopened
            .pending_steering(&dedup)
            .expect("pending row")
            .expect("row")
            .state,
        pet_store::PENDING_STEERING_DRAINED
    );
    let receipt = reopened
        .steering_receipt("session:answered", "branch:main", submission)
        .expect("receipt read")
        .expect("receipt");
    assert_eq!(receipt.status, "drained");
    let terminal = reopened
        .durable_turn_terminal("session:answered", "branch:main", "turn:answered")
        .expect("terminal")
        .expect("terminal exists");
    let pending = terminal
        .payload
        .get("pendingItems")
        .and_then(serde_json::Value::as_array)
        .cloned()
        .unwrap_or_default();
    assert!(
        !pending.iter().any(|item| item
            .as_str()
            .is_some_and(|value| value.contains(submission))),
        "a consumed correction is not deferred: {pending:?}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

struct WrapUpProvider {
    limits: ModelLimits,
    script: Mutex<std::collections::VecDeque<ProviderOutcome>>,
}

impl WrapUpProvider {
    fn new(script: Vec<ProviderOutcome>) -> Arc<Self> {
        Arc::new(WrapUpProvider {
            limits: ModelLimits::declared(131_072, 4_096).expect("limits"),
            script: Mutex::new(script.into()),
        })
    }
}

impl Provider for WrapUpProvider {
    fn provider_id(&self) -> &str {
        "provider:wrap-up-source"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(self.limits)
    }

    fn model_capabilities(&self) -> Option<ModelCapabilities> {
        Some(ModelCapabilities::declared(
            self.limits,
            CapabilityState::Supported,
            CapabilityState::Supported,
            CapabilityState::Unknown,
        ))
    }

    fn stream<'a>(
        &'a self,
        _request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        _cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            let outcome = self
                .script
                .lock()
                .expect("script")
                .pop_front()
                .expect("the script answers every request");
            if !outcome.text.is_empty() {
                sink.on_text(&outcome.text);
            }
            for call in &outcome.tool_calls {
                sink.on_tool_call(call.clone());
            }
            sink.on_usage(outcome.usage.clone());
            Ok(outcome)
        })
    }
}

fn outcome(finish_reason: FinishReason, text: &str) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason,
        usage: Usage::reported(10, 5),
        text: text.to_string(),
        reasoning: String::new(),
        tool_calls: Vec::new(),
        attempts: 1,
    }
}

/// The harness's own wrap-up prompt is persisted as machine-authored integration guidance,
/// never as a UI submission; the ordinary user submission in the same turn keeps its own
/// source.
#[tokio::test(flavor = "multi_thread")]
async fn a_wrap_up_intent_persists_as_machine_integration_while_the_user_intent_keeps_ui() {
    let root = temp_root("wrap-up-source");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    std::fs::write(workspace.join("note.txt"), "the note\n").expect("note");
    let store = open(&root, "instance:a", 1);
    let turn_identity =
        identity("instance:a", 1, "session:wrap-up-source", "branch:main").with_turn("turn:wrap");
    store
        .record_turn_start(&turn_identity, "turn:wrap", None)
        .expect("turn start");
    let submission = "submission:wrap-up-source";
    let receipt = accept(
        &store,
        &turn_identity,
        submission,
        "do the work",
        "receipt:wrap-user",
    );
    let request = TurnRequest {
        identity: turn_identity.clone(),
        submission_id: submission.to_string(),
        receipt,
        payload_digest: payload_digest(&json!({"text": "do the work"})).expect("digest"),
        intent_kind: pet_kernel::IntentKind::UserMessage,
        source_kind: Some(SourceKind::Ui),
        host_system: None,
        content: "do the work".to_string(),
        verification: None,
        attachments: Vec::new(),
    };
    let tool_use = ProviderOutcome {
        finish_reason: FinishReason::ToolUse,
        usage: Usage::reported(10, 5),
        text: String::new(),
        reasoning: String::new(),
        tool_calls: vec![ToolCallDraft {
            call_index: 0,
            tool_name: "fs.read".to_string(),
            arguments: json!({"path": "note.txt"}),
        }],
        attempts: 1,
    };
    let provider = WrapUpProvider::new(vec![
        tool_use,
        outcome(FinishReason::Stop, "the wrap-up answer"),
    ]);
    let mut config = LoopConfig {
        provider_id: "provider:wrap-up-source".to_string(),
        model_id: "model:wrap-up-source".to_string(),
        mode: PermissionMode::Interactive,
        interactive: true,
        ui_available: true,
        source_kind: SourceKind::Cli,
        ..LoopConfig::default()
    };
    config.budget.max_model_requests = Some(1);
    let policy = PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&workspace), 1)
        .journal_root(&pet_kernel::paths::display_path(&root.join("journal")));
    let runner = TurnRunner::new(
        store.clone(),
        provider,
        pet_tools::registry(&workspace),
        policy,
        Arc::new(ProcessVerifier::new()),
        config,
    );
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    };
    let report = runner.run_turn(request, control).await.expect("turn runs");
    assert_eq!(report.answer, "the wrap-up answer");

    let events = store
        .read_all_events("session:wrap-up-source", "branch:main")
        .expect("events");
    let intents: Vec<_> = events
        .iter()
        .filter(|event| event.category == Category::UserIntent)
        .collect();
    let user = intents
        .iter()
        .find(|event| event.payload["submissionId"] == submission)
        .expect("user intent");
    assert_eq!(user.payload["sourceKind"], "ui");
    assert!(user.payload.get("applicationSource").is_none());
    let wrap_up = intents
        .iter()
        .find(|event| {
            event.payload["intentKind"] == "steering"
                && event.payload["submissionId"]
                    .as_str()
                    .is_some_and(|id| id.ends_with("-wrap-up"))
        })
        .expect("wrap-up intent");
    assert_eq!(wrap_up.payload["sourceKind"], "integration");
    assert_eq!(
        wrap_up.payload["applicationSource"]["machine"]["subtype"],
        "wrap-up"
    );
    assert_eq!(
        wrap_up.payload["applicationSource"]["machine"]["source"],
        "harness"
    );
    let id = wrap_up.payload["submissionId"].as_str().expect("id");
    let (source_kind, subtype) = pet_loop::recovery::classify_steering_source(id, &wrap_up.payload);
    assert_eq!(source_kind, "integration");
    assert_eq!(subtype, Some("wrap-up"));
    assert!(SteeringOrigin::classify(id, Some(&wrap_up.payload)).is_machine());
    let _ = std::fs::remove_dir_all(&root);
}

/// A machine wrap-up pending row neither advances the user-input generation nor re-enters
/// the deferred-user list after recovery; both real user corrections keep their generation,
/// source and deferred rebuild.
#[test]
fn machine_wrap_up_pending_steering_keeps_user_generation_and_deferred_rebuild() {
    let root = temp_root("machine-wrap-up-pending");
    let store = open(&root, "instance:a", 1);
    let turn_identity =
        identity("instance:a", 1, "session:wrapup-pending", "branch:main").with_turn("turn:wrap");
    store
        .record_turn_start(&turn_identity, "turn:wrap", None)
        .expect("turn start");
    let first_id = "submission:user-first";
    let first = accept(
        &store,
        &turn_identity,
        first_id,
        "first user fix",
        "receipt:user-first",
    );
    let machine_id = "submission:turn-wrap-wrap-up";
    let machine = accept(
        &store,
        &turn_identity,
        machine_id,
        "the harness wrap-up instruction",
        "receipt:machine-wrap-up",
    );
    let second_id = "submission:user-second";
    let second = accept(
        &store,
        &turn_identity,
        second_id,
        "second user fix",
        "receipt:user-second",
    );
    let first_content = store.put_blob(b"first user fix").expect("blob");
    let machine_content = store
        .put_blob(b"the harness wrap-up instruction")
        .expect("blob");
    let second_content = store.put_blob(b"second user fix").expect("blob");
    let first_row = store
        .save_pending_steering(pending_save_for(
            &turn_identity,
            first_id,
            &first,
            first_content,
            "ui",
            None,
        ))
        .expect("first pending");
    let machine_row = store
        .save_pending_steering(pending_save_for(
            &turn_identity,
            machine_id,
            &machine,
            machine_content,
            "integration",
            Some("wrap-up"),
        ))
        .expect("machine pending");
    let second_row = store
        .save_pending_steering(pending_save_for(
            &turn_identity,
            second_id,
            &second,
            second_content,
            "ui",
            None,
        ))
        .expect("second pending");
    assert_eq!(first_row.generation, 1);
    assert_eq!(
        machine_row.generation, 1,
        "machine guidance does not advance the user-input generation"
    );
    assert_eq!(
        second_row.generation, 2,
        "the next real user correction keeps the next user generation"
    );
    drop(store);

    let reopened = open(&root, "instance:b", 2);
    let restarted = identity("instance:b", 2, "session:wrapup-pending", "branch:main");
    recover(&reopened, &restarted).expect("recover");
    let events = reopened
        .read_all_events("session:wrapup-pending", "branch:main")
        .expect("events");
    let steering: Vec<_> = events
        .iter()
        .filter(|event| {
            event.category == Category::UserIntent && event.payload["intentKind"] == "steering"
        })
        .collect();
    let machine_event = steering
        .iter()
        .find(|event| event.payload["submissionId"] == machine_id)
        .expect("machine intent rebuilt");
    assert_eq!(machine_event.payload["sourceKind"], "integration");
    assert_eq!(
        machine_event.payload["applicationSource"]["machine"]["subtype"],
        "wrap-up"
    );
    for id in [first_id, second_id] {
        let event = steering
            .iter()
            .find(|event| event.payload["submissionId"] == id)
            .expect("user intent rebuilt");
        assert_eq!(event.payload["sourceKind"], "ui");
        assert!(event.payload.get("applicationSource").is_none());
    }
    let terminal = reopened
        .durable_turn_terminal("session:wrapup-pending", "branch:main", "turn:wrap")
        .expect("terminal")
        .expect("terminal exists");
    let pending: Vec<&str> = terminal.payload["pendingItems"]
        .as_array()
        .expect("pending items")
        .iter()
        .filter_map(|item| item.as_str())
        .collect();
    for id in [first_id, second_id] {
        assert!(
            pending.iter().any(|item| item.contains(id)),
            "the deferred rebuild keeps the real user correction {id}: {pending:?}"
        );
    }
    assert!(
        pending.iter().all(|item| !item.contains("wrap-up")),
        "machine wrap-up guidance never returns as a deferred user correction: {pending:?}"
    );
    let _ = std::fs::remove_dir_all(&root);
}
