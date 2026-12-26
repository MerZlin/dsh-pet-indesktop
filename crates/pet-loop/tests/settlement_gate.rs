//! The open-operation settlement keeps its append, publish and display inside the branch
//! publication gate, so another producer cannot publish its rows on its behalf.

use std::sync::{Arc, Mutex};
use std::time::Duration;

use pet_kernel::event::{Category, EventEnvelope};
use pet_kernel::Identity;
use pet_loop::recovery::{
    settle_live_attempt, LiveAttempt, SettlementCause, SETTLEMENT_AFTER_APPEND,
};
use pet_loop::DisplaySink;
use pet_store::{NewEvent, Store, StoreOptions};
use serde_json::json;

struct Collector(Mutex<Vec<String>>);

impl DisplaySink for Collector {
    fn display(&self, _update: pet_loop::DisplayUpdate<'_>) {}
    fn diagnostic(&self, _identity: &Identity, _kind: &str, _note: &str) {}
    fn durable(&self, event: &EventEnvelope) {
        self.0
            .lock()
            .expect("display lock")
            .push(event.event_id.clone());
    }
}

fn seed_started_read(store: &Store, identity: &Identity, operation: &str) {
    let target = std::env::temp_dir().join(format!(
        "pet-settlement-gate-read-{}-{}",
        std::process::id(),
        operation.replace(':', "-")
    ));
    let _ = std::fs::remove_file(&target);
    let scope = identity.clone().with_operation(operation);
    store
        .append_events(vec![
            NewEvent::new(
                "event:gate-read-call",
                Category::ToolCall,
                &scope,
                json!({
                    "operationId": operation,
                    "toolName": "fs.read",
                    "toolImplementationVersion": "1",
                    "argumentsDigest": pet_kernel::canonical::sha256_digest(b"{}"),
                    "effectClass": "read",
                    "target": {
                        "targetKind": "file",
                        "normalizedTarget": target.display().to_string(),
                        "versionState": "absent",
                        "targetVersion": null,
                    },
                }),
            ),
            NewEvent::new(
                "event:gate-read-started",
                Category::OperationTransition,
                &scope,
                json!({
                    "operationId": operation,
                    "fromState": "authorized",
                    "toState": "started",
                }),
            ),
        ])
        .expect("seed operation events");
    store
        .set_operation_state(
            &scope,
            operation,
            pet_kernel::event::OperationState::Started,
            None,
        )
        .expect("seed operation state");
}

#[test]
fn settle_open_operations_keeps_append_publish_and_display_in_one_gate_step() {
    let root = std::env::temp_dir().join(format!(
        "pet-settle-open-gate-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    let store = Store::open(StoreOptions::new(&root, "profile:test", "instance:gate", 1))
        .expect("store opens");
    let identity = Identity::new(
        "profile:test",
        "instance:gate",
        1,
        "backend:test",
        "session:gate",
        "branch:main",
    )
    .with_turn("turn:gate");
    store
        .record_turn_start(&identity, "turn:gate", None)
        .expect("turn start");
    seed_started_read(&store, &identity, "operation:gate-read");
    let before = store
        .high_watermark("session:gate", "branch:main")
        .expect("watermark");

    let seam = pet_kernel::failpoint::arm(SETTLEMENT_AFTER_APPEND);
    let display = Arc::new(Collector(Mutex::new(Vec::new())));
    let cancel = (
        "user_stop".to_string(),
        pet_kernel::time::now_rfc3339_millis(),
    );
    let settlement = {
        let store = store.clone();
        let identity = identity.clone();
        let display = Arc::clone(&display);
        let cancel = cancel.clone();
        std::thread::spawn(move || {
            settle_live_attempt(LiveAttempt {
                store: &store,
                identity: &identity,
                turn_id: "turn:gate",
                cause: SettlementCause::StoreBusy,
                display: &*display,
                steering: None,
                cancelled_batch: None,
                cancel: Some(&cancel),
                owns_attempt: true,
            })
            .expect("settle")
        })
    };
    assert!(
        seam.wait_hit(Duration::from_secs(10)),
        "settle_open_operations reached its append->publish window"
    );
    let (published_tx, published_rx) = std::sync::mpsc::channel();
    let publisher = {
        let store = store.clone();
        std::thread::spawn(move || {
            let result = store.publish_through("session:gate", "branch:main", u64::MAX);
            published_tx.send(result).expect("send publish result");
        })
    };
    assert!(
        published_rx
            .recv_timeout(Duration::from_millis(200))
            .is_err(),
        "another publisher must not enter between settle's append and publish"
    );
    seam.release();
    let settled = settlement.join().expect("settlement thread");
    assert_eq!(settled, Some(true));
    let interleaved = published_rx
        .recv_timeout(Duration::from_secs(20))
        .expect("publisher resumes after the gate")
        .expect("publish succeeds");
    assert!(
        interleaved.is_empty(),
        "settle published its own rows: {:?}",
        interleaved
            .iter()
            .map(|event| &event.event_id)
            .collect::<Vec<_>>()
    );
    publisher.join().expect("publisher thread");
    let replay: Vec<String> = store
        .read_all_events("session:gate", "branch:main")
        .expect("events")
        .into_iter()
        .filter(|event| event.sequence > before)
        .map(|event| event.event_id)
        .collect();
    assert_eq!(display.0.lock().unwrap().as_slice(), replay.as_slice());
    assert!(
        replay.len() >= 2,
        "the operation settlement wrote and displayed its rows: {replay:?}"
    );
    drop(store);
    let _ = std::fs::remove_dir_all(&root);
}
