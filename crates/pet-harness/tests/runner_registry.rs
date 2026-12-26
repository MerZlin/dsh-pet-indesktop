//! The runner registry must not outlive a turn.
//!
//! `Harness::start_turn` claims `(session, branch)` in an in-memory registry so that two
//! turns cannot run on the same branch at once. The claim used to be released by the
//! last line of the turn task, which means a task that unwinds never releases it: the
//! branch stays "running" for the life of the process and every later submission is
//! refused with `a turn is already running for this session/branch`.
//!
//! A panicking provider is the cheapest way to reach that path; it is also a real one,
//! since the loop and the store are full of `expect` calls on locks.

use std::path::PathBuf;
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde_json::json;

use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::ports::{
    BoxFut, Provider, ProviderError, ProviderOutcome, ProviderRequest, ProviderSink,
};
use pet_kernel::{AcceptOutcome, CancelToken, Identity};
use pet_rpc::Backend;

/// Panics inside the provider: the turn task unwinds instead of returning.
struct PanickingProvider;

impl Provider for PanickingProvider {
    fn provider_id(&self) -> &str {
        "test-panicking"
    }

    fn model_limits(&self) -> Option<pet_kernel::ports::ModelLimits> {
        // Stated, not inherited: the loop derives its window from this, and a test
        // provider that declares nothing would make the turn refuse to start.
        Some(pet_kernel::ports::ModelLimits {
            context_window: 131_072,
            max_output_tokens: 8_192,
        })
    }

    fn stream<'a>(
        &'a self,
        _request: ProviderRequest,
        _sink: &'a mut dyn ProviderSink,
        _cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            panic!("this provider panics on purpose");
        })
    }
}

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-harness-registry-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn identity() -> Identity {
    Identity::new(
        "profile:registry",
        "instance:registry",
        1,
        "backend:local-harness",
        "session:registry",
        "branch:main",
    )
}

async fn wait_until_clear(harness: &Harness, session: &str, branch: &str) {
    let deadline = Instant::now() + Duration::from_secs(20);
    while Instant::now() < deadline {
        if harness.running_turn(session, branch).is_none() {
            return;
        }
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    panic!(
        "the registry still claims a running turn for {session}/{branch}: {:?}",
        harness.running_turn(session, branch)
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn a_panicking_turn_releases_its_claim_on_the_branch() {
    let root = temp_root("panic");
    let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.profile_id = "profile:registry".to_string();
    config.instance_id = "instance:registry".to_string();
    config.instance_epoch = 1;
    let harness = Arc::new(
        Harness::open(config)
            .expect("open the harness")
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(Arc::new(PanickingProvider)),
    );
    let identity = identity();
    let payload = json!({"text": "make the provider panic"});

    let receipt = match harness.accept(&identity, "submission:panic-1", &payload, None) {
        Ok(AcceptOutcome::New(receipt)) | Ok(AcceptOutcome::Duplicate(receipt)) => receipt,
        other => panic!("unexpected accept outcome: {other:?}"),
    };
    harness
        .start_turn(&identity, &receipt, "submission:panic-1", &payload)
        .expect("the first turn starts");
    assert!(
        harness
            .running_turn("session:registry", "branch:main")
            .is_some(),
        "a running turn must be visible in the registry"
    );

    // The provider panics; the claim has to disappear with the task.
    wait_until_clear(&harness, "session:registry", "branch:main").await;

    // A second submission on the same branch is accepted again.
    let receipt = match harness.accept(&identity, "submission:panic-2", &payload, None) {
        Ok(AcceptOutcome::New(receipt)) | Ok(AcceptOutcome::Duplicate(receipt)) => receipt,
        other => panic!("unexpected accept outcome: {other:?}"),
    };
    harness
        .start_turn(&identity, &receipt, "submission:panic-2", &payload)
        .unwrap_or_else(|error| {
            panic!(
                "the branch is wedged by the panicked turn: {}",
                error.message
            )
        });
    wait_until_clear(&harness, "session:registry", "branch:main").await;
    // Drop the harness first: its store keeps the lease and the SQLite handles open, and
    // on Windows the directory cannot be removed while they are. Clearing the in-memory
    // registry does not itself prove those handles have finished closing.
    drop(harness);
    let deadline = Instant::now() + Duration::from_secs(20);
    loop {
        match std::fs::remove_dir_all(&root) {
            Ok(()) => break,
            Err(_) if !root.exists() => break,
            Err(error) if Instant::now() < deadline => {
                let _ = error;
                std::thread::sleep(Duration::from_millis(20));
            }
            Err(error) => panic!("could not remove the temp root {}: {error}", root.display()),
        }
    }
    assert!(
        !root.exists(),
        "the temp root was left behind: {}",
        root.display()
    );
}
