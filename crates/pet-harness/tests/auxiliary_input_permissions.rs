//! A tool's auxiliary path inputs are real permission targets on an ordinary parent turn.
//!
//! `doc.replace` reads `imagePath` as well as the document. The image path must be resolved
//! without reading it, checked by the hard guards (credential roots, sensitive roots, scope),
//! and only then read at execute. These tests drive the real turn loop under `host-auto` with
//! yolo approval enabled, so a hard guard must still refuse before any file bytes are consumed.

use std::path::{Path, PathBuf};
use std::sync::Arc;

use serde_json::json;

use pet_kernel::event::Category;
use pet_kernel::ports::PermissionMode;
use pet_kernel::{CancelToken, Identity};
use pet_loop::{
    ApprovalDecision, LoopConfig, ProcessVerifier, ScriptedBroker, SharedSteering, TurnControl,
    TurnRequest, TurnRunner,
};
use pet_permission::{ExecTier, PolicyConfig};
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_store::{Store, StoreOptions};

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-aux-input-{label}-{}-{}",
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

fn call(name: &str, arguments: serde_json::Value) -> ScriptedToolCall {
    ScriptedToolCall {
        name: name.to_string(),
        arguments,
        delay_ms: None,
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn parent_host_auto_refuses_credential_and_sensitive_auxiliary_image_paths() {
    let root = temp_root("parent");
    let workspace = root.join("workspace");
    let template =
        Path::new(env!("CARGO_MANIFEST_DIR")).join("../pet-tools/tests/fixtures/template.docx");
    let document = workspace.join("report.docx");
    let document_before = std::fs::read(&template).expect("template docx");
    std::fs::write(&document, &document_before).expect("seed document");

    let profile = pet_kernel::paths::strip_verbatim(
        &std::env::var("USERPROFILE").unwrap_or_else(|_| "C:/Users/Default".to_string()),
    );
    let credential_image = format!("{profile}/.ssh/forbidden-image.png");
    let sensitive_image = if cfg!(windows) {
        "C:/Windows/forbidden-image.png".to_string()
    } else {
        "/etc/forbidden-image.png".to_string()
    };
    assert!(
        !Path::new(&credential_image).exists() && !Path::new(&sensitive_image).exists(),
        "the fixture relies on unreadable nonexistent paths: refusal must come from permission, \
         not from a file-read error"
    );

    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![call("doc.read", json!({"path": "report.docx"}))]),
        ScriptedTurn::tool_use(vec![call(
            "doc.replace",
            json!({
                "path": "report.docx",
                "operation": "insertImage",
                "anchorText": "居中说明：",
                "imagePath": credential_image,
                "alt": "credential"
            }),
        )]),
        ScriptedTurn::tool_use(vec![call(
            "doc.replace",
            json!({
                "path": "report.docx",
                "operation": "insertImage",
                "anchorText": "居中说明：",
                "imagePath": sensitive_image,
                "alt": "sensitive"
            }),
        )]),
        ScriptedTurn::text("done"),
    ])));

    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:aux",
        "instance:aux",
        1,
    ))
    .expect("store opens");
    let mut policy = PolicyConfig::for_workspace(&display(&workspace), 1);
    policy.exec_tier = Some(ExecTier::HostAuto);
    let loop_config = LoopConfig {
        provider_id: provider.script().provider_id.clone(),
        model_id: provider.script().model_id.clone(),
        mode: PermissionMode::Yolo,
        interactive: false,
        ui_available: false,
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
    let identity = Identity::new(
        "profile:aux",
        "instance:aux",
        1,
        "backend:local-harness",
        "session:s1",
        "branch:b1",
    )
    .with_turn("turn:t1");
    let payload = json!({"text": "insert a figure"});
    let dedup = pet_kernel::DedupKey::from_identity(&identity, "submission:aux-1");
    let receipt = match store
        .accept_submission(&dedup, &payload, "receipt:aux-1", None)
        .expect("accept")
    {
        pet_kernel::AcceptOutcome::New(receipt) | pet_kernel::AcceptOutcome::Duplicate(receipt) => {
            receipt
        }
        pet_kernel::AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
    };
    let request = TurnRequest {
        identity: identity.clone(),
        submission_id: "submission:aux-1".to_string(),
        receipt,
        payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
        intent_kind: pet_kernel::IntentKind::UserMessage,
        source_kind: None,
        host_system: None,
        content: "insert a figure".to_string(),
        verification: None,
        attachments: Vec::new(),
    };
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(pet_loop::NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    };
    runner
        .run_turn(request, control)
        .await
        .expect("the turn runs to a terminal");

    let decisions: Vec<serde_json::Value> = store
        .read_all_events("session:s1", "branch:b1")
        .expect("events")
        .into_iter()
        .filter(|event| event.category == Category::PermissionDecision)
        .map(|event| event.payload)
        .collect();
    let rules: Vec<String> = decisions
        .iter()
        .flat_map(|decision| {
            decision["hardGuard"]["ruleIds"]
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(|rule| rule.as_str().map(str::to_string))
                .collect::<Vec<_>>()
        })
        .collect();
    assert!(
        rules.contains(&"HG-CRED".to_string()),
        "the credential-root auxiliary image must be denied at permission evaluation: {rules:?}"
    );
    assert!(
        rules.contains(&"HG-SENS-PATH".to_string()),
        "the sensitive-root auxiliary image must be asked and fail closed under host-auto/yolo: \
         {rules:?}"
    );
    assert_eq!(
        std::fs::read(&document).expect("parent document"),
        document_before,
        "neither refused call may write the parent document"
    );
    // The calls reached permission evaluation, not a prepare-time read failure.
    let tool_text: String = provider
        .requests()
        .iter()
        .flat_map(|request| request.messages.iter())
        .filter(|message| message.role == pet_kernel::Role::Tool)
        .map(|message| message.text.clone())
        .collect::<Vec<_>>()
        .join("\n");
    assert!(
        !tool_text.contains("could not be read"),
        "the forbidden images must be refused before any read attempt:\n{tool_text}"
    );
    let _ = std::fs::remove_dir_all(&root);
}
