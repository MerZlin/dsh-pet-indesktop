//! The model-request ceiling is always in force, and the near-limit note asks the model
//! to converge once without adding work requests or changing the terminal reason code.

use std::path::{Path, PathBuf};
use std::sync::Arc;

use serde_json::{json, Value};

use pet_kernel::event::{Category, EventEnvelope, TerminalState};
use pet_kernel::ports::PermissionMode;
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering,
    TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_store::{Store, StoreOptions};

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

struct Fixture {
    root: PathBuf,
    store: Store,
    provider: Arc<ScriptedProvider>,
    identity: Identity,
    workspace: PathBuf,
}

impl Fixture {
    fn new(label: &str, build: impl FnOnce(&Path) -> Vec<ScriptedTurn>) -> Fixture {
        let root = std::env::temp_dir().join(format!(
            "pet-request-limit-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        let store = Store::open(StoreOptions::new(
            root.join("store"),
            "profile:test",
            "instance:request-limit",
            1,
        ))
        .expect("store opens");
        let turns = build(&workspace);
        Fixture {
            root,
            store,
            provider: Arc::new(ScriptedProvider::new(Script::new(turns))),
            identity: Identity::new(
                "profile:test",
                "instance:request-limit",
                1,
                "backend:local-harness",
                "session:s1",
                "branch:b1",
            )
            .with_turn("turn:t1"),
            workspace,
        }
    }

    fn cleanup(self) {
        drop(self.store);
        let _ = std::fs::remove_dir_all(&self.root);
    }

    fn runner(&self, limit: u64, turn_checkpoints: bool) -> TurnRunner {
        let mut config = LoopConfig {
            provider_id: self.provider.script().provider_id.clone(),
            model_id: self.provider.script().model_id.clone(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            turn_checkpoints,
            ..LoopConfig::default()
        };
        config.budget.max_tokens = None;
        config.budget.max_model_requests = Some(limit);
        TurnRunner::new(
            self.store.clone(),
            self.provider.clone(),
            pet_tools::registry(&self.workspace),
            PolicyConfig::for_workspace(&display(&self.workspace), 1)
                .journal_root(&display(&self.root.join("store"))),
            Arc::new(ProcessVerifier::new()),
            config,
        )
    }

    fn control(&self) -> TurnControl {
        TurnControl {
            cancel: CancelToken::new(),
            display: Arc::new(NullDisplay),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        }
    }

    fn request(&self, text: &str) -> TurnRequest {
        let payload = json!({"text": text});
        let dedup = DedupKey::from_identity(&self.identity, "submission:sub1");
        let receipt = match self
            .store
            .accept_submission(&dedup, &payload, "receipt:r1", None)
            .expect("accept")
        {
            AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
            AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
        };
        TurnRequest {
            identity: self.identity.clone(),
            submission_id: "submission:sub1".to_string(),
            receipt,
            payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
            intent_kind: pet_kernel::IntentKind::UserMessage,
            source_kind: None,
            host_system: None,
            content: text.to_string(),
            verification: None,
            attachments: Vec::new(),
        }
    }

    async fn run(&self, limit: u64, turn_checkpoints: bool) -> pet_loop::TurnReport {
        self.runner(limit, turn_checkpoints)
            .run_turn(self.request("finish the task"), self.control())
            .await
            .expect("the turn runs")
    }

    fn events(&self) -> Vec<EventEnvelope> {
        self.store
            .read_all_events("session:s1", "branch:b1")
            .expect("read events")
    }

    fn near_limit_notes(&self) -> Vec<Value> {
        self.events()
            .into_iter()
            .filter(|event| event.category == Category::UserIntent)
            .map(|event| event.payload)
            .filter(|payload| {
                payload
                    .get("submissionId")
                    .and_then(Value::as_str)
                    .is_some_and(|id| id.contains("near-request-limit"))
            })
            .collect()
    }
}

fn write_turn(workspace: &Path, index: usize) -> ScriptedTurn {
    ScriptedTurn::tool_use(vec![ScriptedToolCall {
        name: "fs.write".to_string(),
        arguments: json!({
            "path": display(&workspace.join(format!("note-{index}.txt"))),
            "content": format!("body {index}"),
        }),
        delay_ms: None,
    }])
}

fn work_turns(workspace: &Path, count: usize) -> Vec<ScriptedTurn> {
    (0..count)
        .map(|index| write_turn(workspace, index))
        .collect()
}

#[tokio::test(flavor = "multi_thread")]
async fn a_near_limit_note_is_written_once_and_the_ceiling_still_ends_the_turn() {
    let fixture = Fixture::new("note-once", |workspace| {
        let mut turns = work_turns(workspace, 4);
        turns.push(ScriptedTurn::text("预算到了，这是最终答复。"));
        turns
    });
    let report = fixture.run(4, false).await;

    assert_eq!(report.terminal_state, TerminalState::BudgetExhausted);
    assert_eq!(
        report.reason_codes[0].code, "budget_user_limit",
        "{:?}",
        report.reason_codes
    );
    assert!(
        report.answer.contains("预算到了"),
        "the one tools-withheld wrap-up delivers the answer: {:?}",
        report.answer
    );

    let notes = fixture.near_limit_notes();
    assert_eq!(
        notes.len(),
        1,
        "the near-limit note is written once: {notes:?}"
    );

    let requests = fixture.provider.requests();
    assert_eq!(
        requests.len(),
        5,
        "four work requests against the ceiling plus one wrap-up request: {}",
        requests.len()
    );
    assert_eq!(
        requests
            .iter()
            .filter(|request| request.tools.is_empty())
            .count(),
        1,
        "exactly one tools-withheld request (the wrap-up)"
    );
    assert!(
        !requests[0].tools.is_empty() && !requests[1].tools.is_empty(),
        "the first two work requests keep their tools"
    );
    let note_in_third = requests[2]
        .messages
        .iter()
        .any(|message| message.text.contains("work requests remain"));
    assert!(
        note_in_third,
        "the note rides the next work request once two remain: {:?}",
        requests[2]
            .messages
            .iter()
            .map(|message| message.text.clone())
            .collect::<Vec<_>>()
    );
    let note_in_second = requests[1]
        .messages
        .iter()
        .any(|message| message.text.contains("work requests remain"));
    assert!(
        !note_in_second,
        "no note while more than two requests remain"
    );
    let wrap_up = requests.last().expect("wrap-up request");
    assert_eq!(
        wrap_up
            .messages
            .iter()
            .filter(|message| message.text.contains("work requests remain"))
            .count(),
        1,
        "the wrap-up carries the earlier conversation's note once and adds no second note"
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_turn_at_its_spent_ceiling_makes_no_extra_work_request() {
    let fixture = Fixture::new("spent", |workspace| {
        let mut turns = work_turns(workspace, 2);
        turns.push(ScriptedTurn::text("达到上限后的答复。"));
        turns
    });
    let report = fixture.run(2, false).await;

    assert_eq!(report.terminal_state, TerminalState::BudgetExhausted);
    assert_eq!(report.reason_codes[0].code, "budget_user_limit");
    let requests = fixture.provider.requests();
    assert_eq!(
        requests.len(),
        3,
        "two work requests plus one wrap-up; the note never buys another work request"
    );
    assert_eq!(
        requests
            .iter()
            .filter(|request| !request.tools.is_empty())
            .count(),
        2,
        "only the two budgeted work requests carry tools"
    );
    assert_eq!(fixture.near_limit_notes().len(), 1);
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn turn_checkpoints_still_obey_the_request_ceiling() {
    let fixture = Fixture::new("checkpoints", |workspace| {
        let mut turns = work_turns(workspace, 2);
        turns.push(ScriptedTurn::text("检查点模式下的答复。"));
        turns
    });
    let report = fixture.run(2, true).await;

    assert_eq!(report.terminal_state, TerminalState::BudgetExhausted);
    assert_eq!(
        report.reason_codes[0].code, "budget_user_limit",
        "turn_checkpoints no longer disables the request ceiling: {:?}",
        report.reason_codes
    );
    let requests = fixture.provider.requests();
    assert!(
        requests.len() <= 3,
        "two work requests plus at most one wrap-up, got {}",
        requests.len()
    );
    fixture.cleanup();
}
