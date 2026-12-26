use std::sync::Arc;

use pet_kernel::event::Category;
use pet_kernel::ports::{
    BoxFut, ModelLimits, PermissionMode, Provider, ProviderError, ProviderErrorClass,
    ProviderErrorStage, ProviderOutcome, ProviderRequest, ProviderSink, Usage,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, LoopConfig, ProcessVerifier, ScriptedBroker, SharedSteering, TurnControl,
    TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_store::{Store, StoreOptions};
use serde_json::{json, Value};

const SESSION: &str = "session:machine-intent";
const BRANCH: &str = "branch:main";

struct MalformedThenAnswer {
    calls: std::sync::Mutex<usize>,
}

impl Provider for MalformedThenAnswer {
    fn provider_id(&self) -> &str {
        "provider:machine-intent"
    }

    fn default_model_id(&self) -> &str {
        "model:machine-intent"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(ModelLimits::declared(131_072, 8_192).expect("limits"))
    }

    fn stream<'a>(
        &'a self,
        _request: ProviderRequest,
        _sink: &'a mut dyn ProviderSink,
        _cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        let mut calls = self.calls.lock().expect("calls");
        let nth = *calls;
        *calls += 1;
        drop(calls);
        Box::pin(async move {
            if nth == 0 {
                Err(ProviderError::new(
                    ProviderErrorClass::MalformedToolCall,
                    "tool arguments were not valid JSON",
                )
                .with_stage(ProviderErrorStage::Stream))
            } else {
                Ok(ProviderOutcome {
                    finish_reason: pet_kernel::ports::FinishReason::Stop,
                    usage: Usage::reported(20, 5),
                    text: "fixed and answered".to_string(),
                    reasoning: String::new(),
                    tool_calls: Vec::new(),
                    attempts: 1,
                })
            }
        })
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn machine_notes_carry_machine_steering_fields_and_stay_schema_valid() {
    let root = std::env::temp_dir().join(format!(
        "pet-machine-intent-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("workspace");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:machine-intent",
        "instance:machine-intent",
        1,
    ))
    .expect("store opens");
    let policy = PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&root), 1)
        .journal_root(&pet_kernel::paths::display_path(&root.join("store")));
    let mut config = LoopConfig {
        provider_id: "provider:machine-intent".to_string(),
        model_id: "model:machine-intent".to_string(),
        environment_tail: false,
        fish_school_enabled: false,
        turn_checkpoints: false,
        ..LoopConfig::default()
    };
    config.mode = PermissionMode::Interactive;
    let runner = TurnRunner::new(
        store.clone(),
        Arc::new(MalformedThenAnswer {
            calls: std::sync::Mutex::new(0),
        }),
        pet_tools::registry(&root),
        policy,
        Arc::new(ProcessVerifier::new()),
        config,
    );

    let identity = Identity::new(
        "profile:machine-intent",
        "instance:machine-intent",
        1,
        "backend:local-harness",
        SESSION,
        BRANCH,
    )
    .with_turn("turn:machine-intent-1");
    let payload = json!({"text": "write something"});
    let submission_id = "submission:machine-intent-1";
    let receipt = match store
        .accept_submission(
            &DedupKey::from_identity(&identity, submission_id),
            &payload,
            "receipt:machine-intent-1",
            None,
        )
        .expect("accept")
    {
        AcceptOutcome::New(r) | AcceptOutcome::Duplicate(r) => r,
        AcceptOutcome::Conflict { .. } => panic!("fresh submission"),
    };
    let request = TurnRequest {
        identity: identity.clone(),
        submission_id: submission_id.to_string(),
        receipt,
        payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
        intent_kind: pet_kernel::IntentKind::UserMessage,
        source_kind: None,
        host_system: None,
        content: "write something".to_string(),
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
        .expect("turn settles");

    let events = store
        .read_all_events(SESSION, BRANCH)
        .expect("read branch events");
    let intents: Vec<&Value> = events
        .iter()
        .filter(|e| e.category == Category::UserIntent)
        .map(|e| &e.payload)
        .collect();
    let machine_intents: Vec<&&Value> = intents
        .iter()
        .filter(|p| p.pointer("/applicationSource/machine/subtype").is_some())
        .collect();
    assert!(
        !machine_intents.is_empty(),
        "write_note emitted at least one machine UserIntent: {intents:#?}"
    );

    let schema_text = std::fs::read_to_string(
        std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .and_then(|p| p.parent())
            .expect("workspace root")
            .join("contracts")
            .join("events.schema.json"),
    )
    .expect("events.schema.json");
    let schema: Value = serde_json::from_str(&schema_text).expect("parse schema");
    let validator = jsonschema::validator_for(&json!({
        "$ref": "#/$defs/payloadUserIntent",
        "$defs": schema["$defs"].clone(),
    }))
    .expect("payloadUserIntent validator compiles");

    for note in machine_intents {
        assert_eq!(
            note["intentKind"],
            json!("steering"),
            "machine note intentKind is distinguishable from user_message: {note}"
        );
        assert_eq!(
            note["sourceKind"],
            json!("integration"),
            "machine note sourceKind is integration, not cli: {note}"
        );
        assert_eq!(
            note["applicationSource"]["machine"]["source"],
            json!("harness")
        );
        let errors: Vec<String> = validator
            .iter_errors(note)
            .map(|e| format!("{e} at {}", e.instance_path))
            .collect();
        assert!(
            errors.is_empty(),
            "machine intent still schema-valid: {errors:?}"
        );
    }

    let human: Vec<&&Value> = intents
        .iter()
        .filter(|p| p.pointer("/applicationSource/machine/subtype").is_none())
        .collect();
    assert_eq!(human.len(), 1, "one human user intent in this turn");
    assert_eq!(human[0]["intentKind"], json!("user_message"));
    assert_eq!(human[0]["sourceKind"], json!("cli"));

    let _ = std::fs::remove_dir_all(&root);
}
