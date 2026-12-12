//! 完全开放档的**直接**权限证据（2026-11-21 自主性收尾批）。
//!
//! 三条机器判据，全部落成 store 里的事件，不靠推断：
//!
//! 1. `host-auto` + `approval = allow`：一条常规工作区写 + 一条常规 exec **都完成**，
//!    而且审批通道**一次都没被问过**（`asked == 0`，也没有任何 `decision == "ask"`）。
//! 2. `read-only`：同一条写被拒、文件没写出来（"完全开放"没有把低档一起放开）。
//! 3. `workspace` + 交互（ask）：同一条写**仍然会问**（`asked >= 1`），人答了才落地。
//!
//! 这三条一起把"少问"与"少审批"隔开：档位决定的是问不问，不是"能不能"。

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;

use serde_json::{json, Value};

use pet_kernel::event::Category;
use pet_kernel::event::RespondedBy;
use pet_kernel::ports::PermissionMode;
use pet_kernel::{CancelToken, Identity};
use pet_loop::{
    ApprovalBroker, ApprovalDecision, ApprovalReply, ApprovalRequest, LoopConfig, NullDisplay,
    ProcessVerifier, SharedSteering, TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::{ExecTier, PolicyConfig};
use pet_providers::{Script, ScriptedProvider};
use pet_store::{Store, StoreOptions};

const WRITTEN: &str = "inside.txt";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-autonomy-open-{label}-{}-{}",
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

/// 一条常规写 + 一条常规 exec：都在工作区里，都没有敏感目标。
fn routine_script(workspace: &Path) -> String {
    let write = format!("{}/{WRITTEN}", display(workspace));
    json!({
        "providerId": "test-scripted",
        "modelId": "test-model",
        "limits": {"contextWindow": 131072, "maxOutputTokens": 8192},
        "turns": [
            {
                "text": "",
                "finishReason": "tool_use",
                "toolCalls": [
                    {"name": "fs.write", "arguments": {"path": write, "content": "hello"}},
                    {"name": "exec.run",
                     "arguments": {"program": "cmd", "args": ["/c", "echo", "hi"]}},
                ],
            },
            {"text": "done", "finishReason": "stop"},
        ],
    })
    .to_string()
}

/// 会记账的审批通道：`asked` 就是"这一轮被问了几次"。
struct CountingBroker {
    asked: Arc<AtomicU64>,
    decision: ApprovalDecision,
}

impl ApprovalBroker for CountingBroker {
    fn request<'a>(
        &'a self,
        _request: ApprovalRequest,
    ) -> pet_kernel::ports::BoxFut<'a, ApprovalReply> {
        self.asked.fetch_add(1, Ordering::SeqCst);
        let decision = self.decision;
        Box::pin(async move {
            ApprovalReply {
                reason: None,
                responder_connection_id: None,
                decision,
                responded_at: pet_kernel::time::now_epoch_millis().to_string(),
                responded_by: RespondedBy::User,
            }
        })
    }
}

struct Fixture {
    workspace: PathBuf,
    store: Store,
    runner: TurnRunner,
    asked: Arc<AtomicU64>,
}

fn fixture(label: &str, tier: Option<ExecTier>, mode: PermissionMode) -> Fixture {
    let root = temp_root(label);
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:test",
        "instance:autonomy",
        1,
    ))
    .expect("store opens");
    let mut policy = PolicyConfig::for_workspace(&display(&workspace), 1)
        .journal_root(&display(&root.join("store")));
    policy
        .declare_exec_tier(tier, false)
        .expect("one statement, no contradiction");
    let provider = Arc::new(ScriptedProvider::new(
        Script::from_json(&routine_script(&workspace)).expect("the script parses"),
    ));
    let loop_config = LoopConfig {
        provider_id: provider.script().provider_id.clone(),
        model_id: provider.script().model_id.clone(),
        interactive: mode == PermissionMode::Interactive,
        ui_available: mode == PermissionMode::Interactive,
        mode,
        ..LoopConfig::default()
    };
    let runner = TurnRunner::new(
        store.clone(),
        provider.clone(),
        pet_tools::registry(&workspace),
        policy,
        Arc::new(ProcessVerifier::new()),
        loop_config,
    );
    Fixture {
        workspace,
        store,
        runner,
        asked: Arc::new(AtomicU64::new(0)),
    }
}

impl Fixture {
    async fn run(&self) {
        let identity = Identity::new(
            "profile:test",
            "instance:autonomy",
            1,
            "backend:local-harness",
            "session:s1",
            "branch:b1",
        )
        .with_turn("turn:t1");
        let submission_id = "submission:s1".to_string();
        let payload = json!({"text": "do the work", "verification": null});
        let dedup = pet_kernel::DedupKey::from_identity(&identity, &submission_id);
        let receipt = match self
            .store
            .accept_submission(&dedup, &payload, "receipt:r1", None)
            .expect("accept")
        {
            pet_kernel::AcceptOutcome::New(receipt)
            | pet_kernel::AcceptOutcome::Duplicate(receipt) => receipt,
            pet_kernel::AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
        };
        let request = TurnRequest {
            identity,
            submission_id,
            receipt,
            payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
            intent_kind: pet_kernel::IntentKind::UserMessage,
            source_kind: None,
            host_system: None,
            content: "do the work".to_string(),
            verification: None,
            attachments: Vec::new(),
        };
        let broker = Arc::new(CountingBroker {
            asked: Arc::clone(&self.asked),
            decision: ApprovalDecision::Allow,
        });
        let control = TurnControl {
            cancel: CancelToken::new(),
            display: Arc::new(NullDisplay),
            approvals: broker as Arc<dyn ApprovalBroker>,
            steering: Arc::new(SharedSteering::new()),
        };
        self.runner
            .run_turn(request, control)
            .await
            .expect("the turn runs to a terminal");
    }

    fn payloads(&self, category: Category) -> Vec<Value> {
        self.store
            .read_all_events("session:s1", "branch:b1")
            .expect("read events")
            .iter()
            .filter(|event| event.category == category)
            .map(|event| event.payload.clone())
            .collect()
    }

    fn outcomes(&self) -> Vec<String> {
        self.payloads(Category::ToolResult)
            .iter()
            .map(|payload| payload["outcome"].as_str().unwrap_or("<none>").to_string())
            .collect()
    }

    fn decisions(&self) -> Vec<Value> {
        self.payloads(Category::PermissionDecision)
    }

    fn asked(&self) -> u64 {
        self.asked.load(Ordering::SeqCst)
    }

    fn written(&self) -> Option<String> {
        std::fs::read_to_string(self.workspace.join(WRITTEN)).ok()
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn host_auto_with_allow_writes_and_runs_without_asking_once() {
    let fixture = fixture("open", Some(ExecTier::HostAuto), PermissionMode::Yolo);
    fixture.run().await;

    let outcomes = fixture.outcomes();
    assert_eq!(
        outcomes,
        vec!["succeeded".to_string(), "succeeded".to_string()],
        "常规写 + 常规 exec 都该完成：{outcomes:?}"
    );
    assert_eq!(
        fixture.written().as_deref(),
        Some("hello"),
        "完全开放档写完就该真的落盘"
    );
    assert_eq!(
        fixture.asked(),
        0,
        "完全开放档下常规读写/exec 不该问任何人（asked = {}）",
        fixture.asked()
    );
    let asks = fixture
        .decisions()
        .into_iter()
        .filter(|payload| payload["decision"] == "ask")
        .collect::<Vec<_>>();
    assert!(asks.is_empty(), "没有一次是问出来的：{asks:?}");
}

#[tokio::test(flavor = "multi_thread")]
async fn read_only_still_refuses_the_same_write() {
    let fixture = fixture("readonly", Some(ExecTier::ReadOnly), PermissionMode::Yolo);
    fixture.run().await;

    let outcomes = fixture.outcomes();
    assert_ne!(
        outcomes.first().map(String::as_str),
        Some("succeeded"),
        "只读档不许写：{outcomes:?}"
    );
    assert!(fixture.written().is_none(), "只读档把一个字节写下去了");
}

#[tokio::test(flavor = "multi_thread")]
async fn ask_mode_still_asks_for_the_same_workspace_write() {
    let fixture = fixture(
        "ask",
        Some(ExecTier::Workspace),
        PermissionMode::Interactive,
    );
    fixture.run().await;

    assert!(
        fixture.asked() >= 1,
        "工作区档 + 交互模式必须问一次（asked = {}）",
        fixture.asked()
    );
    let decisions = fixture.decisions();
    assert!(
        decisions
            .iter()
            .any(|payload| payload["decision"] == "ask" || payload["approval"].is_object()),
        "审批档没有在事件里留下「问过」的证据：{decisions:?}"
    );
    assert_eq!(
        fixture.written().as_deref(),
        Some("hello"),
        "人答了 allow 之后写要真的落地"
    );
}
