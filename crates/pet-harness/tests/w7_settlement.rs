//! The settlement that finishes a turn whose own loop could not write its terminal.
//!
//! H0-VERIFY §1.2 red 1 was one line in a log — `store: sqlite: database is locked` — and
//! one fact in the store: `turns.terminal_state = NULL` for the rest of the process's
//! life. No client can tell that from a hang, and the next start settles it by recovery
//! with no record of why. These tests pin the function the service calls in that case:
//! it must finish the turn, name the cause, and never write a second terminal for one
//! turn (two terminals would be two claims about the same turn).
//!
//! They deliberately do not need a lock: what is under test is the *settlement*, not the
//! waiting. The end-to-end wait is covered in `concurrent_finalize.rs`, where an external
//! connection really holds the WAL write lock across a real turn.

use std::path::PathBuf;

use pet_kernel::event::{Category, Quiescence, ReasonCode, TerminalState, TurnTerminalPayload};
use pet_kernel::ids::Identity;
use pet_kernel::time::now_epoch_millis;
use pet_loop::recovery::settle_after_store_busy;
use pet_store::{NewEvent, Store, StoreOptions};
use serde_json::json;

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-settlement-{label}-{}-{}",
        std::process::id(),
        now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("create temp root");
    root
}

fn open_store(root: &PathBuf) -> Store {
    Store::open(StoreOptions::new(
        root,
        "profile:test",
        "instance:writer",
        1,
    ))
    .expect("store opens")
}

fn identity() -> Identity {
    Identity::new(
        "profile:test",
        "instance:writer",
        1,
        "backend:local-harness",
        "session:settle",
        "branch:main",
    )
    .with_turn("turn:settle-1")
}

fn terminal_payload() -> serde_json::Value {
    serde_json::to_value(TurnTerminalPayload {
        turn_id: "turn:settle-1".to_string(),
        terminal_state: TerminalState::Failed,
        reason_codes: vec![ReasonCode::new(
            "internal_error",
            Some("the loop wrote this terminal"),
        )],
        verification_id: None,
        quiescence: Some(Quiescence {
            cancel_requested: false,
            logical_result_settled: true,
            execution_quiescent: true,
            side_effect_unknown: false,
        }),
        partial_results_ref: None,
        budget_snapshot_ref: None,
        usage: None,
        pending_items: Vec::new(),
        finalization_attempts: Some(0),
    })
    .expect("payload serializes")
}

/// The state the defect leaves behind: a turn row with no terminal, and no terminal event
/// either (the loop could not write one).
#[test]
fn an_unterminated_turn_is_settled_as_a_storage_busy_failure() {
    let root = temp_root("unterminated");
    let store = open_store(&root);
    let identity = identity();
    store
        .record_turn_start(&identity, "turn:settle-1", Some("submission:settle-1"))
        .expect("the turn starts");
    assert_eq!(
        store.unterminated_turns().expect("read open turns").len(),
        1,
        "the fixture has to start from the defect's state"
    );

    let wrote = settle_after_store_busy(&store, &identity, "turn:settle-1")
        .expect("the late settlement must not fail on a store it can write");
    assert!(wrote, "this call is what had to write the terminal");

    let row = store
        .turn("turn:settle-1")
        .expect("the row is readable")
        .expect("the row exists");
    assert_eq!(
        row.terminal_state.as_deref(),
        Some("failed"),
        "a turn that could not be settled must end `failed`, never stay open"
    );
    assert!(
        store
            .unterminated_turns()
            .expect("read open turns")
            .is_empty(),
        "nothing may be left unterminated"
    );

    let terminal = store
        .read_turn_terminal("session:settle", "branch:main", Some("turn:settle-1"))
        .expect("the terminal is readable")
        .expect("the settlement wrote a terminal");
    let codes: Vec<String> = terminal.payload["reasonCodes"]
        .as_array()
        .expect("reasonCodes")
        .iter()
        .filter_map(|code| code.get("code").and_then(|value| value.as_str()))
        .map(str::to_string)
        .collect();
    assert_eq!(
        codes.first().map(String::as_str),
        Some("storage_busy"),
        "the terminal has to name the cause: {codes:?}"
    );

    // Idempotent: a second call has nothing left to do, and says so.
    let again = settle_after_store_busy(&store, &identity, "turn:settle-1")
        .expect("a second call is not an error");
    assert!(!again, "a settled turn must not be settled again");
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn two_unterminated_turns_can_both_be_settled_without_event_id_collisions() {
    let root = temp_root("two-turns");
    let store = open_store(&root);
    let identity = identity();
    for turn in ["turn:late-a", "turn:late-b"] {
        store
            .record_turn_start(&identity, turn, None)
            .expect("start");
    }
    for turn in ["turn:late-a", "turn:late-b"] {
        settle_after_store_busy(&store, &identity, turn).expect("each turn settles");
    }
    assert!(store
        .unterminated_turns()
        .expect("read open turns")
        .is_empty());
    let terminals = store
        .read_all_events("session:settle", "branch:main")
        .expect("read events")
        .into_iter()
        .filter(|event| event.category == Category::TurnTerminal)
        .count();
    assert_eq!(terminals, 2);
    drop(store);
    let _ = std::fs::remove_dir_all(&root);
}

/// The torn case: the terminal event reached the log, its projection did not.
///
/// The two are separate transactions, so a lock can land between them. Writing a second
/// terminal in that window would be a second claim about the same turn — the settlement
/// must repair the projection instead.
///
/// The returned bool answers one narrow question — did **this call** write a new
/// terminal — because its caller uses it to decide whether a late settlement deserves
/// an audit row. Repairing the projection of a terminal that already exists writes no
/// terminal, so the call says `false` while still having done its work.
#[test]
fn a_published_terminal_without_its_projection_is_repaired_not_duplicated() {
    let root = temp_root("torn");
    let store = open_store(&root);
    let identity = identity();
    store
        .record_turn_start(&identity, "turn:settle-1", Some("submission:settle-1"))
        .expect("the turn starts");
    store
        .append_events(vec![NewEvent::new(
            "event:torn-terminal",
            Category::TurnTerminal,
            &identity,
            terminal_payload(),
        )])
        .expect("the terminal event is appended");
    store
        .publish_through("session:settle", "branch:main", 1)
        .expect("the terminal event is published");
    assert!(
        store
            .turn("turn:settle-1")
            .expect("readable")
            .expect("row")
            .terminal_state
            .is_none(),
        "the fixture is only torn if the projection is still missing"
    );

    let wrote_terminal =
        settle_after_store_busy(&store, &identity, "turn:settle-1").expect("settles");
    assert!(
        !wrote_terminal,
        "a repair writes no terminal: the published one is already this turn's claim, and \
         this call only put its projection back"
    );

    let row = store.turn("turn:settle-1").expect("readable").expect("row");
    assert_eq!(
        row.terminal_state.as_deref(),
        Some("failed"),
        "the projection must agree with the terminal that was already published"
    );
    assert_eq!(
        row.terminal_event_id.as_deref(),
        Some("event:torn-terminal"),
        "the projection must point at the terminal that exists, not a new one"
    );

    let events = store
        .read_all_events("session:settle", "branch:main")
        .expect("read the log");
    let terminals = events
        .iter()
        .filter(|event| event.category == Category::TurnTerminal)
        .count();
    assert_eq!(
        terminals, 1,
        "a turn has exactly one terminal; a repair must not write a second"
    );
    let deliveries = events
        .iter()
        .filter(|event| event.category == Category::Delivery)
        .count();
    assert_eq!(
        deliveries, 0,
        "a repaired projection is not a settlement run: it must not add a delivery record"
    );

    // Idempotent: once the projection is whole, there is nothing left to do — and still
    // no terminal of this call's own.
    let wrote_again =
        settle_after_store_busy(&store, &identity, "turn:settle-1").expect("a second call settles");
    assert!(
        !wrote_again,
        "the second call finds a terminal and a whole projection, so it writes nothing"
    );
    assert_eq!(
        store
            .turn("turn:settle-1")
            .expect("readable")
            .expect("row")
            .terminal_event_id
            .as_deref(),
        Some("event:torn-terminal"),
        "the second call must not move the projection to a different terminal"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// The record the repair uses is the one the settlement would have written, so a reader
/// sees the same shape either way. Pinned because it is easy to "fix" this by writing a
/// bare projection with no settlement record behind it.
#[test]
fn a_late_settlement_writes_its_settlement_record_too() {
    let root = temp_root("record");
    let store = open_store(&root);
    let identity = identity();
    store
        .record_turn_start(&identity, "turn:settle-1", Some("submission:settle-1"))
        .expect("the turn starts");
    settle_after_store_busy(&store, &identity, "turn:settle-1").expect("settles");
    let audited: Vec<String> = store
        .audit_log(50)
        .expect("the audit log is readable")
        .into_iter()
        .map(|entry| entry.kind)
        .collect();
    assert!(
        audited.iter().any(|kind| kind == "turn_settled"),
        "a settlement leaves an audit row of its own: {audited:?}"
    );
    let settlement = store
        .read_recent_events("session:settle", "branch:main", 20)
        .expect("read the log")
        .into_iter()
        .find(|event| event.category == Category::Delivery)
        .expect("the settlement record is a delivery");
    assert_eq!(
        settlement.payload["partial"],
        json!(true),
        "a settlement is partial by definition: the work did not finish"
    );
    let _ = std::fs::remove_dir_all(&root);
}
