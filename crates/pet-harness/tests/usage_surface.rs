//! The per-request usage surface: what a real turn records, and what the read-only
//! `usage.query` port then hands back.
//!
//! The gap this closes is not "no data": every request was already booked into the
//! turn's `request_usage`, and each `model_message` carried its own row. What was
//! missing is a *closed, per-turn* record that survives the process and can be read
//! back over the port the product uses — so a panel can answer "what did this turn
//! spend, request by request, and which of those numbers were provider reports?"
//! without a second ledger and without replaying a stream the retention window may
//! have trimmed.
//!
//! Three properties are pinned here, each of which a plausible implementation could
//! get wrong:
//!
//! 1. the rows come back for the turn that was asked about (two turns never mix);
//! 2. a provider-reported row keeps its cache detail, and an unreported row stays an
//!    explicitly labelled estimate instead of a measured zero;
//! 3. every row is a valid `usageBlock` under the *shipped* events schema — the ipc
//!    contract does not restate the shape, so this is where the two are held together.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::ports::{
    BoxFut, ModelLimits, Provider, ProviderError, ProviderOutcome, ProviderRequest, ProviderSink,
    Usage,
};
use pet_kernel::{AcceptOutcome, CancelToken, Identity};
use pet_rpc::Backend;

const SESSION: &str = "session:usage-surface";
const BRANCH: &str = "branch:main";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-usage-surface-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn identity() -> Identity {
    Identity::new(
        "profile:usage-surface",
        "instance:usage-surface",
        1,
        "backend:local-harness",
        SESSION,
        BRANCH,
    )
}

/// A provider whose usage is stated by the test: a cache hit on the first call, a
/// missing report on the second. It is the only way to prove that "measured with
/// cache" and "explicitly estimated" both survive the round trip.
struct StatedUsage {
    calls: AtomicU64,
}

impl Provider for StatedUsage {
    fn provider_id(&self) -> &str {
        "test-stated-usage"
    }

    fn default_model_id(&self) -> &str {
        "test-stated-usage-model"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(ModelLimits {
            context_window: 131_072,
            max_output_tokens: 8_192,
        })
    }

    fn stream<'a>(
        &'a self,
        _request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            let call = self.calls.fetch_add(1, Ordering::SeqCst);
            if cancel.is_cancelled() {
                return Err(ProviderError::cancelled());
            }
            let text = format!("answer {call}");
            sink.on_text(&text);
            let usage = if call == 0 {
                Usage::reported(1_200, 40).with_cached(Some(900))
            } else {
                Usage::missing(pet_kernel::ports::USAGE_MISSING_PROVIDER_DID_NOT_REPORT)
            };
            Ok(ProviderOutcome {
                finish_reason: pet_kernel::event::FinishReason::Stop,
                usage,
                text,
                reasoning: String::new(),
                tool_calls: Vec::new(),
                attempts: 1,
            })
        })
    }
}

fn harness_with(root: &Path) -> Arc<Harness> {
    let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.profile_id = "profile:usage-surface".to_string();
    config.instance_id = "instance:usage-surface".to_string();
    config.instance_epoch = 1;
    Arc::new(
        Harness::open(config)
            .expect("open the harness")
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(Arc::new(StatedUsage {
                calls: AtomicU64::new(0),
            })),
    )
}

async fn run_turn(harness: &Arc<Harness>, ordinal: usize) {
    let identity = identity();
    let submission = format!("submission:usage-{ordinal}");
    let payload = json!({ "text": format!("task {ordinal}") });
    let receipt = match harness.accept(&identity, &submission, &payload, None) {
        Ok(AcceptOutcome::New(receipt)) | Ok(AcceptOutcome::Duplicate(receipt)) => receipt,
        other => panic!("unexpected accept outcome: {other:?}"),
    };
    harness
        .start_turn(&identity, &receipt, &submission, &payload)
        .expect("the turn starts")
        .expect("the harness names its turn");
    let deadline = Instant::now() + Duration::from_secs(30);
    while Instant::now() < deadline {
        if harness.running_turn(SESSION, BRANCH).is_none() {
            return;
        }
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    panic!("the branch still claims a running turn");
}

fn load_schema(name: &str) -> Value {
    let path = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .and_then(|path| path.parent())
        .expect("workspace root")
        .join("contracts")
        .join(name);
    let text = std::fs::read_to_string(&path)
        .unwrap_or_else(|error| panic!("cannot read {}: {error}", path.display()));
    serde_json::from_str(&text).unwrap_or_else(|error| panic!("{}: {error}", path.display()))
}

#[tokio::test(flavor = "multi_thread")]
async fn a_real_turns_rows_come_back_per_turn_with_cache_and_estimate_sources() {
    let root = temp_root("two-turns");
    let harness = harness_with(&root);
    run_turn(&harness, 1).await;
    run_turn(&harness, 2).await;

    // The newest terminal is the second turn; asking for it by id and by "newest" must
    // both answer with the second turn, and each turn must carry its own request ids.
    let newest = harness
        .turn_usage(SESSION, BRANCH, None, 64)
        .expect("usage query")
        .expect("the branch has a terminal");
    assert!(newest.turn_id.starts_with("turn:"), "{}", newest.turn_id);
    assert!(!newest.requests.is_empty(), "{newest:?}");
    assert!(
        !newest.usage_complete,
        "the second request had no provider report, and the ledger says so"
    );
    assert_eq!(newest.missing_request_ids.len(), 1, "{newest:?}");

    // Validate every row against the shipped events schema: the ipc contract returns
    // these as opaque objects, so this is the only place the two shapes are held
    // together.
    let events = load_schema("events.schema.json");
    let block_schema = json!({
        "$ref": "#/$defs/usageBlock",
        "$defs": events["$defs"].clone(),
    });
    let validator = jsonschema::validator_for(&block_schema).expect("usageBlock compiles");
    for row in &newest.requests {
        let errors: Vec<String> = validator
            .iter_errors(row)
            .map(|error| format!("{error} at {}", error.instance_path))
            .collect();
        assert!(
            errors.is_empty(),
            "a usage row the surface returns is not a valid usageBlock:\n{}\nrow: {}",
            errors.join("\n"),
            serde_json::to_string_pretty(row).unwrap_or_default()
        );
    }

    // The three cache observation fields are additive: a row written before they
    // existed has no such keys and must still validate against the current schema.
    let mut legacy_row = newest.requests[0].clone();
    if let Some(cache) = legacy_row.get_mut("cache").and_then(Value::as_object_mut) {
        cache.remove("previousInputTokens");
        cache.remove("cacheMissTokens");
        cache.remove("missKind");
    }
    let legacy_errors: Vec<String> = validator
        .iter_errors(&legacy_row)
        .map(|error| format!("{error} at {}", error.instance_path))
        .collect();
    assert!(
        legacy_errors.is_empty(),
        "a pre-existing usage row without the additive cache fields must stay valid:
{}
row: {}",
        legacy_errors.join(
            "
"
        ),
        serde_json::to_string_pretty(&legacy_row).unwrap_or_default()
    );

    // `requestShape` is additive the same way: a row written before it existed has no
    // such key and must still validate against the shipped schema.
    let mut pre_shape_row = legacy_row.clone();
    if let Some(object) = pre_shape_row.as_object_mut() {
        object.remove("requestShape");
    }
    let pre_shape_errors: Vec<String> = validator
        .iter_errors(&pre_shape_row)
        .map(|error| format!("{error} at {}", error.instance_path))
        .collect();
    assert!(
        pre_shape_errors.is_empty(),
        "a pre-existing usage row without requestShape must stay valid: {}",
        pre_shape_errors.join("; ")
    );

    // The first row of the second turn is the estimated one (the provider reported
    // nothing on its second call): explicit source, zero numbers, a labelled estimate.
    let estimated = newest
        .requests
        .iter()
        .find(|row| row["usageSource"] == "provider_missing")
        .expect("the unreported request is a row, not an omission");
    assert_eq!(estimated["totalTokens"], 0, "{estimated}");
    assert_eq!(estimated["inputTokens"], 0, "{estimated}");
    assert_eq!(estimated["missing"]["reason"], "provider_did_not_report");
    assert!(
        estimated["estimated"]["estimatorVersion"].is_string(),
        "the charge taken on the provider's behalf is labelled: {estimated}"
    );
    assert!(
        estimated["cachedInputTokens"].is_null(),
        "an unreported cache is unknown, never a fabricated zero: {estimated}"
    );
    assert_eq!(
        estimated["cache"]["missKind"], "cache_unreported",
        "a row without a provider report has no cache miss measurement: {estimated}"
    );
    assert!(
        estimated["cache"]["cacheMissTokens"].is_null(),
        "{estimated}"
    );

    // The first turn's measured row kept its cache detail; asking for it by id must
    // return *that* turn, not the newest one.
    let first_turn_id = {
        let store = harness.store().clone();
        let events = store.read_all_events(SESSION, BRANCH).expect("read");
        let message_caches: Vec<&Value> = events
            .iter()
            .filter(|event| event.category == pet_kernel::event::Category::ModelMessage)
            .filter_map(|event| event.payload.get("usage")?.get("cache"))
            .collect();
        assert!(
            message_caches
                .iter()
                .any(|cache| cache["missKind"] == "cold_start" && cache["cacheMissTokens"] == 300),
            "the durable model_message usage block carries the miss classification: {message_caches:?}"
        );
        let terminals: Vec<String> = events
            .iter()
            .filter(|event| event.category == pet_kernel::event::Category::TurnTerminal)
            .filter_map(|event| event.payload.get("turnId")?.as_str().map(str::to_string))
            .collect();
        assert_eq!(
            terminals.len(),
            2,
            "two turns, two terminals: {terminals:?}"
        );
        assert_eq!(
            terminals[1], newest.turn_id,
            "the newest terminal is the queried one"
        );
        terminals[0].clone()
    };
    let first = harness
        .turn_usage(SESSION, BRANCH, Some(&first_turn_id), 64)
        .expect("usage query")
        .expect("the first turn has a terminal");
    assert_eq!(
        first.turn_id, first_turn_id,
        "the asked-about turn is the answer"
    );
    assert_ne!(first.turn_id, newest.turn_id);
    let measured = first
        .requests
        .iter()
        .find(|row| row["usageSource"] == "provider_reported")
        .expect("the reported request is there");
    assert_eq!(measured["inputTokens"], 1_200, "{measured}");
    assert_eq!(
        measured["cachedInputTokens"], 900,
        "the cache hit the provider reported survives to the surface: {measured}"
    );
    assert_eq!(measured["cache"]["hitRate"], json!(0.75));
    assert_eq!(
        measured["cache"]["missKind"], "cold_start",
        "the turn's first comparable Round request is a cold start: {measured}"
    );
    assert_eq!(measured["cache"]["cacheMissTokens"], 300);
    assert!(
        measured["cache"]["previousInputTokens"].is_null(),
        "{measured}"
    );
    assert!(
        measured["estimated"].is_null(),
        "a measured row carries no estimate"
    );
    assert!(
        first.usage_complete,
        "the first turn's only request was reported"
    );

    // A foreign turn id is not served with somebody else's rows.
    let foreign = harness
        .turn_usage(SESSION, BRANCH, Some("turn:not-this-branch"), 64)
        .expect("usage query");
    assert!(foreign.is_none(), "an unknown turn has no ledger");
}

#[tokio::test(flavor = "multi_thread")]
async fn the_reader_ceiling_and_a_running_turn_are_both_honest() {
    let root = temp_root("bounds");
    let harness = harness_with(&root);
    run_turn(&harness, 1).await;

    // One turn of a one-request script is exactly one row, so a ceiling of one returns
    // it whole and must *not* claim truncation. (A genuinely clipped multi-row turn is
    // covered at the transport level: `crates/pet-rpc/tests/protocol.rs::
    // the_reader_ceiling_is_honoured_and_reported`.)
    let clipped = harness
        .turn_usage(SESSION, BRANCH, None, 1)
        .expect("usage query")
        .expect("terminal exists");
    assert_eq!(
        clipped.requests.len(),
        1,
        "the ceiling bounds the row count"
    );
    assert!(
        !clipped.truncated,
        "nothing was cut, so nothing may say it was"
    );

    // Before any turn exists on a fresh branch, "no ledger" is the answer — an empty
    // row list would claim the turn spent nothing.
    let busy = harness
        .turn_usage("session:never-run", "branch:main", None, 64)
        .expect("usage query");
    assert!(busy.is_none());
}
