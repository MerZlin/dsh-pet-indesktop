//! P1-4: the final steering flush closes admission before it reads the last pending rows,
//! and a steering submission that was persisted but rejected by the closed queue is not
//! acknowledged as a success while its durable fact is still owed to the next turn.

use std::path::PathBuf;
use std::sync::mpsc;
use std::sync::Arc;
use std::time::Duration;

use serde_json::{json, Value};

use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::event::Category;
use pet_kernel::Identity;
use pet_providers::{Script, ScriptedProvider, ScriptedTurn};
use pet_rpc::Backend;
use tokio::sync::oneshot;

const WAIT: Duration = Duration::from_secs(20);

struct Root(PathBuf);

impl Drop for Root {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn fixture(
    label: &str,
    turns: Vec<ScriptedTurn>,
) -> (Root, Arc<Harness>, Arc<ScriptedProvider>, Identity) {
    let root = Root(std::env::temp_dir().join(format!(
        "pet-steering-terminal-close-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    )));
    let workspace = root.0.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let provider = Arc::new(ScriptedProvider::new(Script::new(turns)));
    let mut config = HarnessConfig::new(root.0.join("store"), &workspace);
    config.profile_id = format!(
        "profile:steer-close-{label}-{}",
        pet_kernel::time::now_epoch_millis()
    );
    let harness = Arc::new(
        Harness::open(config)
            .expect("harness opens")
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(provider.clone()),
    );
    let mut identity = harness.instance_identity();
    identity.session_id = format!("session:steer-close-{label}");
    identity.branch_id = "branch:main".into();
    (root, harness, provider, identity)
}

fn submit(
    harness: &Harness,
    identity: &Identity,
    submission: &str,
    payload: &Value,
) -> Result<Option<String>, pet_rpc::RpcFault> {
    let receipt = harness.accept(identity, submission, payload, None)?;
    harness.start_turn(identity, receipt.receipt(), submission, payload)
}

async fn until(mut ready: impl FnMut() -> bool) {
    tokio::time::timeout(WAIT, async {
        while !ready() {
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .expect("observable state deadline");
}

fn terminal_projected(harness: &Harness, turn: &str) -> bool {
    harness
        .store()
        .turn(turn)
        .ok()
        .flatten()
        .is_some_and(|row| row.terminal_event_id.is_some())
}

fn steering_intents(harness: &Harness, identity: &Identity, submission: &str) -> Vec<Value> {
    harness
        .store()
        .read_all_events(&identity.session_id, &identity.branch_id)
        .expect("events")
        .into_iter()
        .filter(|event| {
            event.category == Category::UserIntent
                && event.payload["submissionId"] == submission
                && event.payload["intentKind"] == "steering"
        })
        .map(|event| event.payload)
        .collect()
}

fn steering_receipt_statuses(
    harness: &Harness,
    identity: &Identity,
    submission: &str,
) -> Vec<String> {
    harness
        .store()
        .read_all_events(&identity.session_id, &identity.branch_id)
        .expect("events")
        .into_iter()
        .filter(|event| {
            event.category == Category::SteeringReceipt
                && event.payload["submissionId"] == submission
        })
        .filter_map(|event| event.payload["status"].as_str().map(str::to_string))
        .collect()
}

#[derive(Default)]
struct BoundaryGate {
    ready: Option<oneshot::Sender<()>>,
    release: Option<mpsc::Receiver<()>>,
}

impl BoundaryGate {
    fn reach(&mut self) {
        if let Some(ready) = self.ready.take() {
            ready.send(()).unwrap();
        }
        if let Some(release) = self.release.take() {
            tokio::task::block_in_place(|| release.recv_timeout(WAIT).expect("release boundary"));
        }
    }
}

/// A steering submission injected at the terminal boundary (after the closing pass has
/// stopped admission and read its last pending rows, before the terminal is sealed) must
/// not be answered with a success that nothing consumed.
#[tokio::test(flavor = "multi_thread", worker_threads = 3)]
async fn steering_at_the_terminal_boundary_is_refused_not_falsely_acknowledged() {
    let (_root, harness, provider, identity) = fixture(
        "boundary",
        vec![
            ScriptedTurn::text("first answer"),
            ScriptedTurn::text("second answer"),
        ],
    );
    let (ready, reached) = oneshot::channel();
    let (release, blocked) = mpsc::channel();
    pet_loop::test_terminal_boundary::install(
        identity.session_id.clone(),
        Box::new(move || {
            BoundaryGate {
                ready: Some(ready),
                release: Some(blocked),
            }
            .reach()
        }),
    );

    let turn = submit(
        &harness,
        &identity,
        "submission:boundary-primary",
        &json!({"text": "first turn"}),
    )
    .unwrap()
    .unwrap();
    tokio::time::timeout(WAIT, reached)
        .await
        .expect("boundary reached")
        .unwrap();

    let steer = "submission:boundary-steer";
    let result = submit(
        &harness,
        &identity,
        steer,
        &json!({"turnId": turn, "intentKind": "steering", "text": "late correction"}),
    );
    assert!(
        result.is_err(),
        "a steering submission at the terminal boundary must not be acknowledged as \
         accepted into a turn that already closed admission: {result:?}"
    );
    assert!(
        steering_intents(&harness, &identity, steer).is_empty(),
        "a refused submission must not admit a steering intent"
    );

    release.send(()).unwrap();
    until(|| terminal_projected(&harness, &turn)).await;
    let terminal = harness
        .store()
        .read_turn_terminal(&identity.session_id, &identity.branch_id, Some(&turn))
        .expect("terminal")
        .expect("terminal exists");
    let pending: Vec<&str> = terminal.payload["pendingItems"]
        .as_array()
        .expect("pending items")
        .iter()
        .filter_map(Value::as_str)
        .collect();
    assert!(
        pending.iter().all(|item| !item.contains(steer)),
        "a submission refused before it was persisted is not owed to the next turn: {pending:?}"
    );

    let second = submit(
        &harness,
        &identity,
        "submission:boundary-second",
        &json!({"text": "second turn"}),
    )
    .unwrap()
    .unwrap();
    until(|| terminal_projected(&harness, &second)).await;
    let requests = provider.requests();
    assert!(
        !requests
            .iter()
            .any(|request| format!("{:?}", request).contains("late correction")),
        "a refused steering submission must not surface in a later model request"
    );
    assert!(
        requests.len() >= 2,
        "both turns really ran: {}",
        requests.len()
    );
}

/// A steering submission that committed its pending row before the closing pass stopped
/// admission, and whose in-memory offer the closed queue then refused, must not be answered
/// as a success. Its durable row is read by that same closing pass and becomes an explicit
/// deferred intent the next turn of this same process reads once.
#[tokio::test(flavor = "multi_thread", worker_threads = 3)]
async fn persisted_but_queue_rejected_steering_is_refused_and_deferred_once() {
    let (_root, harness, provider, identity) = fixture(
        "persisted",
        vec![
            ScriptedTurn::text("first answer"),
            ScriptedTurn::text("second answer"),
        ],
    );
    let (ready, mut reached) = oneshot::channel();
    let (release, blocked) = mpsc::channel();
    pet_loop::test_terminal_boundary::install(
        identity.session_id.clone(),
        Box::new(move || {
            BoundaryGate {
                ready: Some(ready),
                release: Some(blocked),
            }
            .reach()
        }),
    );
    let turn = submit(
        &harness,
        &identity,
        "submission:persisted-primary",
        &json!({"text": "first turn"}),
    )
    .unwrap()
    .unwrap();
    tokio::time::timeout(WAIT, provider.wait_for_call())
        .await
        .expect("first request starts");

    let seam = pet_kernel::failpoint::arm(pet_loop::recovery::STEERING_AFTER_PENDING_SAVE);
    let steering_harness = Arc::clone(&harness);
    let steering_identity = identity.clone();
    let steering_turn = turn.clone();
    let steer = "submission:persisted-steer";
    let steering = std::thread::spawn(move || {
        submit(
            &steering_harness,
            &steering_identity,
            steer,
            &json!({"turnId": steering_turn, "intentKind": "steering", "text": "durable correction"}),
        )
    });
    assert!(
        seam.wait_hit(WAIT),
        "the steering submission persists its pending row before the offer"
    );
    // While that admission is in flight (persisted, not yet offered), the final closing
    // pass must stop new admission and wait for it before reading its last pending rows and
    // sealing; it must not reach the boundary with the row still in flight.
    tokio::time::sleep(Duration::from_millis(250)).await;
    assert!(
        matches!(reached.try_recv(), Err(oneshot::error::TryRecvError::Empty)),
        "the closing pass must wait for the in-flight admission before it reads pending rows"
    );
    seam.release();
    let result = steering.join().expect("steering thread joins");
    assert!(
        result.is_err(),
        "a persisted submission whose queue offer was refused must not be reported as success: \
         {result:?}"
    );
    tokio::time::timeout(WAIT, reached)
        .await
        .expect("boundary reached after the in-flight admission finished")
        .unwrap();
    release.send(()).unwrap();
    until(|| terminal_projected(&harness, &turn)).await;

    let intents = steering_intents(&harness, &identity, steer);
    assert_eq!(
        intents.len(),
        1,
        "the persisted correction enters the branch exactly once"
    );
    assert_eq!(
        steering_receipt_statuses(&harness, &identity, steer),
        vec!["accepted", "deferred"],
        "the durable receipt names its deferred destination"
    );
    let dedup = pet_kernel::DedupKey::from_identity(&identity.with_turn(&turn), steer);
    let pending = harness
        .store()
        .pending_steering(&dedup)
        .expect("pending row")
        .expect("row");
    assert_eq!(pending.state, pet_store::PENDING_STEERING_DEFERRED);

    let terminal = harness
        .store()
        .read_turn_terminal(&identity.session_id, &identity.branch_id, Some(&turn))
        .expect("terminal")
        .expect("terminal exists");
    let pending_items: Vec<&str> = terminal.payload["pendingItems"]
        .as_array()
        .expect("pending items")
        .iter()
        .filter_map(Value::as_str)
        .collect();
    assert_eq!(
        pending_items
            .iter()
            .filter(|item| item.contains(steer))
            .count(),
        1,
        "the terminal names the deferred correction exactly once: {pending_items:?}"
    );

    let second = submit(
        &harness,
        &identity,
        "submission:persisted-second",
        &json!({"text": "second turn"}),
    )
    .unwrap()
    .unwrap();
    until(|| terminal_projected(&harness, &second)).await;
    let requests = provider.requests();
    let second_request = requests
        .iter()
        .find(|request| {
            request.messages.iter().any(|message| {
                message.role == pet_kernel::ports::Role::User
                    && message.text.contains("second turn")
            })
        })
        .expect("the second turn made a request");
    assert!(
        second_request
            .messages
            .iter()
            .any(|message| message.text.contains("durable correction")),
        "the next turn in the same process reads the deferred correction"
    );
    assert_eq!(
        steering_intents(&harness, &identity, steer).len(),
        1,
        "the next turn does not duplicate the deferred intent"
    );
}
