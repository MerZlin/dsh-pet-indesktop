//! What the goal card has to state before 「我已核对」 can be pressed at all.
//!
//! `goal.attestManual` refuses to run without three facts no page may invent: the `attempt` the
//! attestation belongs to, the `turnId` that attempt ran in, and the `workspaceDigest` the
//! workspace was at when that attempt was judged. The card is the only place a page can read
//! them, so these tests pin that it hands them over — and that it says `null` instead of a guess
//! when no attempt has been judged yet.

use pet_harness::goals::{
    AcceptanceSpec, Evidence, GoalBudget, GoalRecord, GoalService, HarnessGoalPort, Independence,
    TurnObservation,
};
use pet_rpc::GoalPort;
use serde_json::{json, Value};

const WORKSPACE: &str = "workspace:w41";
const GOAL: &str = "goal:w41";
const TURN: &str = "turn:w41-attempt-3";
const ATTEMPT: u64 = 3;

fn setup(label: &str) -> (std::path::PathBuf, pet_store::Store, HarnessGoalPort) {
    static SEQUENCE: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
    let root = std::env::temp_dir().join(format!(
        "w41-{label}-{}-{}",
        std::process::id(),
        SEQUENCE.fetch_add(1, std::sync::atomic::Ordering::Relaxed)
    ));
    std::fs::create_dir_all(root.join("workspace")).unwrap();
    let store = pet_store::Store::open(pet_store::StoreOptions::new(
        root.join("store"),
        "profile:w41",
        "instance:w41",
        1,
    ))
    .unwrap();
    let port = HarnessGoalPort::new(store.clone(), WORKSPACE, "config:w41");
    (root, store, port)
}

fn acceptance() -> AcceptanceSpec {
    serde_json::from_value::<AcceptanceSpec>(json!({"mode":"all","criteria":[
        {"id":"check:output","statement":"the output passes the independent check",
         "required":true,"kind":"check",
         "evidence":{"command":["cmd","/C","exit 0"],"cwd":".","timeoutMs":5000,
                     "maxOutputBytes":4096,"expectedExit":0},
         "independence":"machine"},
        {"id":"manual","statement":"a person checked the numbers against the source table",
         "required":true,"kind":"manual","evidence":{},"independence":"user_attested"}
    ]}))
    .unwrap()
}

/// One judged turn: `check:output` passed, `manual` came back "waiting for a person", and
/// the model proposed completion — the moment a manual goal asks for attestation. Every
/// criterion is judged against the same digest, and that judgement is the attempt a person
/// is answering when they press the button.
fn judged(store: &pet_store::Store) -> (GoalRecord, String) {
    let digest = pet_kernel::canonical::sha256_digest(b"workspace as it was during attempt 3");
    let mut goal = GoalRecord::create(
        GOAL,
        "deliver the report",
        WORKSPACE,
        "config:w41",
        acceptance(),
        GoalBudget::default(),
        true,
    )
    .unwrap();
    let mut evidence = Vec::new();
    for (criterion_id, independence, passed) in [
        ("check:output", Independence::Machine, true),
        ("manual", Independence::UserAttested, false),
    ] {
        let blob = store.put_blob(criterion_id.as_bytes()).unwrap();
        evidence.push(Evidence {
            criterion_id: criterion_id.into(),
            goal_revision: goal.revision,
            workspace_digest: digest.clone(),
            attempt: ATTEMPT,
            evidence_ref: blob.digest,
            independence,
            passed,
            proof_source: (criterion_id == "check:output").then(|| {
                pet_harness::goals::ProofSource::verifier(
                    pet_loop::verify::VERIFIER_ID,
                    pet_loop::verify::VERIFIER_VERSION,
                )
            }),
        });
    }
    goal.finish_turn(TurnObservation {
        turn_id: TURN.into(),
        attempt: ATTEMPT,
        workspace_digest: digest.clone(),
        content_digest: digest.clone(),
        action_digest: "action:w41".into(),
        artifact_digest: "artifact:w41".into(),
        new_facts_digest: "facts:w41".into(),
        work_requests: 1,
        active_ms: 10,
        waiting_user: false,
        blocked: false,
        model_done: true,
        evidence,
    })
    .unwrap();
    (goal, digest)
}

fn fact<'a>(card: &'a Value, criterion_id: &str) -> &'a Value {
    card["uncoveredFacts"]
        .as_array()
        .expect("the card has to list one fact row per unmet criterion")
        .iter()
        .find(|row| row["criterionId"] == json!(criterion_id))
        .unwrap_or_else(|| panic!("no fact row for {criterion_id}: {card}"))
}

#[test]
fn the_card_states_the_attempt_turn_and_digest_an_attestation_belongs_to() {
    let (root, store, port) = setup("judged");
    let (goal, digest) = judged(&store);
    GoalService::new(store.clone())
        .save(goal, None, "mutation:create")
        .unwrap();
    let card = port.read(&json!({"goalId": GOAL})).unwrap();
    assert_eq!(card["status"], json!("waiting_user"));
    assert_eq!(
        card["workspaceDigest"],
        json!(digest),
        "the card has to carry the digest this revision's evidence was judged against"
    );
    let manual = fact(&card, "manual");
    assert_eq!(
        manual["attempt"],
        json!(ATTEMPT),
        "attempt comes from the criterion's evidence"
    );
    assert_eq!(
        manual["turnId"],
        json!(TURN),
        "the turn that attempt ran in"
    );
    assert_eq!(manual["workspaceDigest"], json!(digest));
    // The 后台目标 page reads these off the criterion row it already renders, so the same facts
    // have to be there too — otherwise the button stays greyed out.
    let row = card["acceptance"]["criteria"]
        .as_array()
        .unwrap()
        .iter()
        .find(|row| row["id"] == json!("manual"))
        .unwrap();
    assert_eq!(row["attempt"], json!(ATTEMPT));
    assert_eq!(row["turnId"], json!(TURN));
    assert_eq!(row["workspaceDigest"], json!(digest));
    drop(port);
    drop(store);
    std::fs::remove_dir_all(root).unwrap();
}

#[test]
fn an_edited_acceptance_does_not_borrow_the_previous_attempt() {
    let (root, store, port) = setup("edited");
    let (goal, digest) = judged(&store);
    GoalService::new(store.clone())
        .save(goal, None, "mutation:create")
        .unwrap();
    GoalService::new(store.clone())
        .update_acceptance(GOAL, 1, acceptance(), "mutation:edit")
        .unwrap();
    let card = port.read(&json!({"goalId": GOAL})).unwrap();
    assert_eq!(card["revision"], json!(2));
    assert_eq!(
        card["workspaceDigest"],
        Value::Null,
        "nothing has been judged at this revision, so there is no digest to hand over"
    );
    let manual = fact(&card, "manual");
    assert_eq!(
        manual["attempt"],
        Value::Null,
        "the previous revision's attempt is not this one's"
    );
    assert_eq!(manual["turnId"], Value::Null);
    assert_eq!(manual["workspaceDigest"], Value::Null);
    assert_ne!(manual["workspaceDigest"], json!(digest));
    drop(port);
    drop(store);
    std::fs::remove_dir_all(root).unwrap();
}

#[test]
fn reading_the_card_writes_nothing() {
    let (root, store, port) = setup("readonly");
    let (goal, _digest) = judged(&store);
    GoalService::new(store.clone())
        .save(goal, None, "mutation:create")
        .unwrap();
    let before = store.goal_read(GOAL).unwrap().unwrap();
    let first = port.read(&json!({"goalId": GOAL})).unwrap();
    let second = port.read(&json!({"goalId": GOAL})).unwrap();
    let after = store.goal_read(GOAL).unwrap().unwrap();
    assert_eq!(
        after.revision, before.revision,
        "reading a card is not a write"
    );
    assert_eq!(after.document, before.document);
    assert_eq!(
        first, second,
        "the same record has to read as the same card"
    );
    drop(port);
    drop(store);
    std::fs::remove_dir_all(root).unwrap();
}
