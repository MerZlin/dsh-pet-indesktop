//! A write stopped at `Starting` must not cost an earlier write of the same path its undo
//! credential.
//!
//! The rewind record is per path and folds in write order: a row that says `prepared` and
//! carries no `after` reads as "this write may have changed the file", so the fold drops the
//! earlier row's `after` and marks the path `unverified`. A call the loop closed before its
//! side effect therefore has to settle its document as `not_started` — the fold skips such a
//! row, and the earlier credential survives.
//!
//! These cases drive a real `Harness` turn (rewind installed, as in production) and read the
//! rewind record the product reads: two writes of one path with the second refused at
//! `Starting`, and a batch whose refused call leaves a sibling behind the barrier.

use std::path::{Path, PathBuf};
use std::sync::Arc;

use serde_json::{json, Value};

use pet_harness::rewind_service::RewindService;
use pet_harness::{Harness, HarnessConfig};
use pet_kernel::event::TerminalState;
use pet_kernel::ports::{PermissionMode, Tool, ToolContext};
use pet_kernel::{CancelToken, Identity, Outcome};
use pet_loop::hooks::HookFuture;
use pet_loop::{
    ApprovalDecision, DisplaySink, DisplayUpdate, HookContext, HookDecision, HookPayload,
    HookPoint, HookPolicy, LoopHook, ScriptedBroker, SharedSteering, TurnControl,
};
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};

const TURN: &str = "turn:rewind-hook";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-rewind-hook-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

/// A display sink with nothing to say: these cases assert the record, not the stream.
struct Quiet;

impl DisplaySink for Quiet {
    fn display(&self, _update: DisplayUpdate<'_>) {}
    fn diagnostic(&self, _identity: &Identity, _kind: &str, _note: &str) {}
    fn durable(&self, _event: &pet_kernel::event::EventEnvelope) {}
}

/// Refuses the one call whose `content` is `content`, at `Starting`.
struct BlockWrite(&'static str);

impl LoopHook for BlockWrite {
    fn id(&self) -> &str {
        "rewind.block-write"
    }

    fn policy(&self) -> HookPolicy {
        HookPolicy::default()
    }

    fn points(&self) -> &'static [HookPoint] {
        &[HookPoint::Starting]
    }

    fn handle<'a>(&'a self, _context: &'a HookContext, payload: &'a HookPayload) -> HookFuture<'a> {
        let blocks = payload.calls.as_ref().is_some_and(|calls| {
            calls.first().is_some_and(|call| {
                call.arguments.get("content").and_then(Value::as_str) == Some(self.0)
            })
        });
        let decision = if blocks {
            HookDecision::Block {
                reason: format!("the {} write is refused at the last gate", self.0),
            }
        } else {
            HookDecision::Allow
        };
        Box::pin(async move { Ok(decision) })
    }
}

/// Refuses the call at `call_index` at `Starting`, allowing every other call of the reply.
struct BlockCallIndex(u32);

impl LoopHook for BlockCallIndex {
    fn id(&self) -> &str {
        "rewind.block-call-index"
    }

    fn policy(&self) -> HookPolicy {
        HookPolicy::default()
    }

    fn points(&self) -> &'static [HookPoint] {
        &[HookPoint::Starting]
    }

    fn handle<'a>(&'a self, _context: &'a HookContext, payload: &'a HookPayload) -> HookFuture<'a> {
        let blocks = payload
            .calls
            .as_ref()
            .is_some_and(|calls| calls.first().is_some_and(|call| call.call_index == self.0));
        let decision = if blocks {
            HookDecision::Block {
                reason: "the second read is refused at the last gate".to_string(),
            }
        } else {
            HookDecision::Allow
        };
        Box::pin(async move { Ok(decision) })
    }
}

struct Fixture {
    root: PathBuf,
    store: pet_store::Store,
    harness: Harness,
    identity: Identity,
}

impl Fixture {
    fn new(root: PathBuf, script: Script, tweak: impl FnOnce(&mut HarnessConfig)) -> Fixture {
        let provider = Arc::new(ScriptedProvider::new(script));
        let mut config = HarnessConfig::new(&root, root.join("workspace"));
        config.profile_id = "profile:rewind-hook".to_string();
        config.loop_config.mode = PermissionMode::Yolo;
        config.loop_config.interactive = true;
        config.loop_config.ui_available = true;
        config.policy.allowed_tools = vec!["fs.write".to_string(), "fs.read".to_string()];
        tweak(&mut config);
        let harness = Harness::open(config)
            .expect("the harness opens")
            .with_provider(provider);
        let identity = harness.instance_identity().with_turn(TURN);
        let store = harness.store().clone();
        Fixture {
            root,
            store,
            harness,
            identity,
        }
    }

    fn session(&self) -> String {
        self.identity.session_id.clone()
    }

    fn workspace(&self) -> PathBuf {
        self.root.join("workspace")
    }

    fn control(&self) -> TurnControl {
        TurnControl {
            cancel: CancelToken::new(),
            display: Arc::new(Quiet),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        }
    }

    async fn run(&self, text: &str) -> pet_loop::TurnReport {
        self.harness
            .run_once(
                self.identity.clone(),
                "submission:rewind-hook",
                &json!({"text": text}),
                self.control(),
            )
            .await
            .expect("the turn runs")
    }

    fn service(&self) -> RewindService {
        RewindService(self.store.clone())
    }

    /// The rewind rows this turn left, in the order the store returns them.
    fn rewind_rows(&self) -> Vec<Value> {
        self.service()
            .read(&self.identity, TURN)
            .expect("the rewind rows are readable")
    }
}

fn write_call(path: &Path, content: &str) -> ScriptedToolCall {
    ScriptedToolCall {
        name: "fs.write".to_string(),
        arguments: json!({"path": display(path), "content": content}),
        delay_ms: None,
    }
}

fn read_call(path: &Path) -> ScriptedToolCall {
    ScriptedToolCall {
        name: "fs.read".to_string(),
        arguments: json!({"path": display(path)}),
        delay_ms: None,
    }
}

/// Restores the turn's record and hands back the bytes the file ends with.
async fn restore(fixture: &Fixture) -> Vec<u8> {
    let service = fixture.service();
    let tool = service
        .restore_tool(&fixture.identity, TURN, None)
        .expect("the turn left something to restore");
    let mut identity = fixture.identity.clone();
    identity.operation_id = Some("operation:restore".to_string());
    let context = ToolContext {
        identity,
        workspace_root: fixture.workspace(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    };
    let note = fixture.workspace().join("note.txt");
    let call = tool
        .prepare(&json!({"path": display(&note)}), &context)
        .expect("the restore prepares");
    let execution = tool.execute(&call, context, CancelToken::new()).await;
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    std::fs::read(note).expect("the file")
}

/// Two writes of one path, the second refused at `Starting`: the first write stays in the
/// file, its `after` credential stays in the record, and the turn's undo restores the bytes
/// the file had before the turn.
#[tokio::test(flavor = "multi_thread")]
async fn a_write_refused_at_starting_keeps_an_earlier_write_undoable() {
    let root = temp_root("same-path");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("note.txt"), "A").expect("the original bytes");
    let path = workspace.join("note.txt");
    let fixture = Fixture::new(
        root,
        Script::new(vec![
            ScriptedTurn::tool_use(vec![write_call(&path, "B")]),
            ScriptedTurn::tool_use(vec![write_call(&path, "C")]),
            ScriptedTurn::text("the second write was refused"),
        ]),
        |_config| {},
    );
    fixture
        .harness
        .hooks()
        .register(&fixture.session(), Arc::new(BlockWrite("C")))
        .expect("registration");

    let report = fixture.run("write B, then C").await;
    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(report.reason_codes[0].code, "tool_policy_denied");

    assert_eq!(
        std::fs::read(&path).expect("the file"),
        b"B",
        "the first write stayed, and the refused second write wrote nothing"
    );

    let rows = fixture.rewind_rows();
    assert_eq!(rows.len(), 2, "one row per write: {rows:?}");
    let blocked = rows
        .iter()
        .find(|row| row["status"] == "not_started")
        .unwrap_or_else(|| panic!("the refused write is on the record: {rows:?}"));
    assert_eq!(blocked["outcome"], "not_started");
    for entry in blocked["entries"].as_array().expect("entries") {
        assert!(
            entry.get("after").is_none(),
            "a refused write claims no after: {entry}"
        );
    }
    let kept = rows
        .iter()
        .find(|row| row["status"] == "settled")
        .unwrap_or_else(|| panic!("the first write is settled: {rows:?}"));
    assert_eq!(kept["outcome"], "succeeded");
    let kept_entry = kept["entries"]
        .as_array()
        .and_then(|entries| entries.first())
        .expect("the first write names its path");
    assert!(
        kept_entry.get("after").is_some(),
        "the first write keeps its after: {kept_entry}"
    );

    assert_eq!(
        restore(&fixture).await,
        b"A",
        "undo restores the bytes the file had before the turn"
    );
}

/// The same obligation for a call the batch stop catches behind the barrier: the sibling is
/// closed by `close_unstarted` as well, and an earlier successful write of the path keeps its
/// credential.
#[tokio::test(flavor = "multi_thread")]
async fn a_batch_sibling_closed_behind_the_barrier_disturbs_no_earlier_credential() {
    let root = temp_root("sibling");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("note.txt"), "A").expect("the original bytes");
    let path = workspace.join("note.txt");
    let fixture = Fixture::new(
        root,
        Script::new(vec![
            ScriptedTurn::tool_use(vec![write_call(&path, "B")]),
            ScriptedTurn::tool_use(vec![read_call(&path), read_call(&path)]),
            ScriptedTurn::text("the second read was refused"),
        ]),
        |config| config.loop_config.parallel_read_only = true,
    );
    fixture
        .harness
        .hooks()
        .register(&fixture.session(), Arc::new(BlockCallIndex(1)))
        .expect("registration");

    let report = fixture.run("write B, then read twice").await;
    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(report.reason_codes[0].code, "tool_policy_denied");
    assert_eq!(
        std::fs::read(&path).expect("the file"),
        b"B",
        "the write stayed"
    );

    // One row: the write. The reads prepared no document, so the sibling's close is the
    // document-less arm of the same helper — and it must leave the write's row alone.
    let rows = fixture.rewind_rows();
    assert_eq!(
        rows.len(),
        1,
        "only the write prepared a document: {rows:?}"
    );
    assert_eq!(rows[0]["status"], "settled");
    let entry = rows[0]["entries"]
        .as_array()
        .and_then(|entries| entries.first())
        .expect("the write names its path");
    assert!(
        entry.get("after").is_some(),
        "the sibling's close did not touch the write's credential: {entry}"
    );

    assert_eq!(
        restore(&fixture).await,
        b"A",
        "undo still restores the original bytes"
    );
}
