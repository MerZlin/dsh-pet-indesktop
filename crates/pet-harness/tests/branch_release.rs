//! A turn frees its branch at the moment its terminal is published, and not later.
//!
//! `start_turn` refuses a second submission while the branch claims a running turn.
//! The claim used to be released by the task's guard, i.e. after the loop wrote its
//! ledger and the task body returned — a window in which the turn is already over for
//! every client (`turn_terminal` is durable and fanned out) but still "running" for
//! the next submission, which then got `-32002 protocol_violation` for a turn that had
//! ended. A client that reacts to the terminal and submits again is exactly what the
//! product does (assistant panel: `on_terminal` → user sends the next message), so the
//! window is user-visible, not theoretical (D1.5-3 §6.3).
//!
//! The window cannot be reached from outside, so the test enters it from the inside:
//! the transport's `durable` hook is called *by the loop* right after the terminal is
//! published, and that is where the second submission is made. Two outcomes are
//! asserted in the same run:
//!
//! * the submission made at that instant is accepted (the claim is settled);
//! * a submission made while the *next* turn genuinely runs is still refused (the
//!   guard is alive — the first assertion is not passing because the check broke).

use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::json;

use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::event::{Category, EventEnvelope};
use pet_kernel::{AcceptOutcome, Identity};
use pet_providers::{Script, ScriptedProvider, ScriptedTurn};
use pet_rpc::{
    ApprovalFanoutReply, ApprovalFanoutRequest, Backend, DisplayFanout, Fanout, RpcCode, RpcFault,
};

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-harness-release-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn identity() -> Identity {
    Identity::new(
        "profile:release",
        "instance:release",
        1,
        "backend:local-harness",
        "session:release",
        "branch:main",
    )
}

/// One attempt made from inside the terminal's publication.
#[derive(Clone, Debug, PartialEq, Eq)]
enum Attempt {
    Started(String),
    Refused(String),
}

struct TerminalProbe {
    harness: Mutex<Option<Arc<Harness>>>,
    attempts: Mutex<Vec<Attempt>>,
    attempted: tokio::sync::Notify,
    observed_running_at_terminal: Mutex<Vec<Option<String>>>,
}

impl TerminalProbe {
    fn new() -> Arc<TerminalProbe> {
        Arc::new(TerminalProbe {
            harness: Mutex::new(None),
            attempts: Mutex::new(Vec::new()),
            attempted: tokio::sync::Notify::new(),
            observed_running_at_terminal: Mutex::new(Vec::new()),
        })
    }

    fn attach(&self, harness: Arc<Harness>) {
        *self.harness.lock().expect("probe harness") = Some(harness);
    }

    fn attempts(&self) -> Vec<Attempt> {
        self.attempts.lock().expect("probe attempts").clone()
    }

    fn submit(&self, harness: &Arc<Harness>, submission_id: &str, text: &str) -> Attempt {
        let identity = identity();
        let payload = json!({ "text": text });
        let receipt = match harness.accept(&identity, submission_id, &payload, None) {
            Ok(AcceptOutcome::New(receipt)) | Ok(AcceptOutcome::Duplicate(receipt)) => receipt,
            other => return Attempt::Refused(format!("accept failed: {other:?}")),
        };
        match harness.start_turn(&identity, &receipt, submission_id, &payload) {
            Ok(turn_id) => Attempt::Started(turn_id.unwrap_or_default()),
            Err(RpcFault { code, .. }) => Attempt::Refused(format!("{code:?}")),
        }
    }
}

impl Fanout for TerminalProbe {
    fn durable(&self, event: &EventEnvelope) {
        if event.category != Category::TurnTerminal {
            return;
        }
        let harness = self
            .harness
            .lock()
            .expect("probe harness")
            .clone()
            .expect("the probe is attached before the turn starts");
        self.observed_running_at_terminal
            .lock()
            .expect("probe running")
            .push(harness.running_turn("session:release", "branch:main"));
        if !self.attempts().is_empty() {
            return;
        }
        // The instant the terminal is published: is the branch free?
        let first = self.submit(&harness, "submission:probe-2", "the second task");
        self.attempts.lock().expect("probe attempts").push(first);
        // Control: the turn that was just accepted really owns the branch now.
        let control = self.submit(&harness, "submission:probe-3", "the third task");
        self.attempts.lock().expect("probe attempts").push(control);
        self.attempted.notify_one();
    }

    fn display(&self, _update: DisplayFanout) {}

    fn diagnostic(&self, _identity: &Identity, _kind: &str, _note: &str) {}

    fn request_approval<'a>(
        &'a self,
        _request: ApprovalFanoutRequest,
    ) -> pet_kernel::ports::BoxFut<'a, ApprovalFanoutReply> {
        Box::pin(async move { panic!("the probe never asks for approval") })
    }
}

fn harness_with(root: &std::path::Path, turns: usize) -> Arc<Harness> {
    let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.profile_id = "profile:release".to_string();
    config.instance_id = "instance:release".to_string();
    config.instance_epoch = 1;
    let script = Script::new(
        (0..turns)
            .map(|index| ScriptedTurn::text(&format!("answer {index}")))
            .collect(),
    );
    Arc::new(
        Harness::open(config)
            .expect("open the harness")
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(Arc::new(ScriptedProvider::new(script))),
    )
}

async fn wait_until_idle(harness: &Harness) {
    let deadline = Instant::now() + Duration::from_secs(20);
    while Instant::now() < deadline {
        if harness
            .running_turn("session:release", "branch:main")
            .is_none()
        {
            return;
        }
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    panic!(
        "the branch still claims a running turn: {:?}",
        harness.running_turn("session:release", "branch:main")
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn a_submission_made_when_the_terminal_is_published_is_accepted() {
    let root = temp_root("settled");
    let harness = harness_with(&root, 2);
    let probe = TerminalProbe::new();
    probe.attach(Arc::clone(&harness));
    harness.attach_fanout(probe.clone());

    let identity = identity();
    let payload = json!({ "text": "the first task" });
    let receipt = match harness.accept(&identity, "submission:probe-1", &payload, None) {
        Ok(AcceptOutcome::New(receipt)) | Ok(AcceptOutcome::Duplicate(receipt)) => receipt,
        other => panic!("unexpected accept outcome: {other:?}"),
    };
    let first_turn = harness
        .start_turn(&identity, &receipt, "submission:probe-1", &payload)
        .expect("the first turn starts")
        .expect("the harness names the turn it started");

    tokio::time::timeout(Duration::from_secs(20), probe.attempted.notified())
        .await
        .expect("terminal callback performed both submissions");
    wait_until_idle(&harness).await;
    let attempts = probe.attempts();
    assert_eq!(
        attempts.len(),
        2,
        "the probe made exactly two attempts: {attempts:?}"
    );
    match &attempts[0] {
        Attempt::Started(turn_id) => {
            assert!(
                turn_id.starts_with("turn:"),
                "the harness names its turn: {turn_id}"
            );
            assert_ne!(
                turn_id, &first_turn,
                "the accepted submission became a *new* turn, not the finished one"
            );
        }
        other => panic!(
            "a submission made when the terminal was just published must start its turn; \
             it was {other:?} — that is the window where the branch was still claimed by the \
             turn whose terminal every client had already seen"
        ),
    }
    assert_eq!(
        attempts[1],
        Attempt::Refused(format!("{:?}", RpcCode::ProtocolViolation)),
        "a second turn on a branch that is genuinely running is still refused"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn the_claim_is_still_held_while_the_turn_is_running() {
    // Negative control: before any terminal exists, the same two calls are refused.
    let root = temp_root("running");
    let harness = harness_with(&root, 1);
    let identity = identity();
    let payload = json!({ "text": "the only task" });
    let receipt = match harness.accept(&identity, "submission:held-1", &payload, None) {
        Ok(AcceptOutcome::New(receipt)) | Ok(AcceptOutcome::Duplicate(receipt)) => receipt,
        other => panic!("unexpected accept outcome: {other:?}"),
    };
    harness
        .start_turn(&identity, &receipt, "submission:held-1", &payload)
        .expect("the first turn starts");
    let deadline = Instant::now() + Duration::from_secs(20);
    let mut refused = false;
    while Instant::now() < deadline {
        let second = harness.accept(&identity, "submission:held-2", &payload, None);
        if let Ok(AcceptOutcome::New(receipt)) | Ok(AcceptOutcome::Duplicate(receipt)) = second {
            match harness.start_turn(&identity, &receipt, "submission:held-2", &payload) {
                Ok(_) => break,
                Err(error) => {
                    assert_eq!(error.code, RpcCode::ProtocolViolation);
                    refused = true;
                    break;
                }
            }
        }
    }
    assert!(refused, "a running turn holds the branch");
    wait_until_idle(&harness).await;
}
