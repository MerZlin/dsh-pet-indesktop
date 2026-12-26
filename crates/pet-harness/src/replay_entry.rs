//! The production entry for provider record/replay: `--provider replay --fixture`,
//! `--record`, and the two wrappers the CLI needs to put them on the same `Provider`
//! boundary the loop already uses.
//!
//! Why this file exists: `pet-providers` already owns the fixture format, the recorder
//! and the replay provider, but before this entry nothing in a shipped launch could name
//! a fixture. A recording that no command can replay is a kernel capability with no user
//! and no evidence. This module is only the wiring — it adds no second fixture format and
//! no second redaction rule.
//!
//! Two wrappers:
//!
//! * [`BoxedProvider`] lets `ProviderRecorder` wrap the `Arc<dyn Provider>` the factory
//!   returns. `ProviderRecorder::new` is generic over a concrete provider, and the launch
//!   path only has the boxed trait object.
//! * [`ReplayEntryProvider`] reproduces the transport's bounded retry over a replay. The
//!   live adapters retry a 429 inside one `stream` call; `ReplayProvider` deliberately
//!   exposes one recorded attempt per call so its unit tests can assert each attempt. The
//!   CLI wrapper walks the attempts of the request it just served, and only while that
//!   request has another one recorded — no new numeric ceiling is invented here, and a
//!   later request's answers are never spent on an earlier one.

use std::path::{Path, PathBuf};
use std::sync::Arc;

use pet_harness::provider_factory::ModelTarget;
use pet_kernel::ports::{
    BoxFut, CapabilityState, DispatchAccounting, ModelCapabilities, ModelLimits, Provider,
    ProviderError, ProviderOutcome, ProviderRequest, ProviderSink,
};
use pet_kernel::CancelToken;
use pet_providers::provider_record::{ProviderRecorder, RecordError};
use pet_providers::provider_replay::{ReplayFixture, ReplayProvider};
use pet_providers::{
    AuthMode, DeclaredLimits, OpenAiCompatConfig, OpenAiCompatProvider, ProductModelConfig,
    ReasoningEffort, ReasoningEfforts,
};

/// Builds the provider and target for `--provider replay --fixture <path>`.
///
/// The fixture is authoritative for the model and its limits: a replay that let the
/// command line restate them could be asked to send a body the recording never answers,
/// and the miss would look like a fixture bug instead of a launch one. A conflicting
/// `--model` is therefore refused by name. The wire is never dialled: an event fixture
/// is answered by [`ReplayProvider`], and a wire fixture by the adapter's own codec over
/// the recorded bytes.
pub fn replay_provider_and_target(
    args: &crate::clap_lite::Args,
    product_config: Option<ProductModelConfig>,
    workspace_root: &str,
) -> Result<(Arc<dyn Provider>, ModelTarget), String> {
    let path = args
        .value("fixture")
        .ok_or_else(|| "--provider replay needs --fixture <path>".to_string())?;
    let fixture = ReplayFixture::load(Path::new(&path))
        .map_err(|error| format!("--fixture {path}: {error}"))?;
    let model = fixture.model_id.clone();
    if let Some(stated) = args.value("model") {
        if stated != model {
            return Err(format!(
                "--model {stated} disagrees with the fixture's recorded model {model:?}: a \
                 replay sends the body it recorded, so the model is the fixture's fact"
            ));
        }
    }
    let limits = fixture_limits(args, product_config.as_ref(), &fixture, &model)?;
    let provider: Arc<dyn Provider> = if fixture.exchanges.is_empty() {
        let replay = ReplayProvider::new(fixture).with_workspace_root(workspace_root);
        Arc::new(ReplayEntryProvider::new(replay))
    } else {
        // A wire fixture is replayed through the adapter's own encoder/decoder. The
        // codec object holds no credential and dials nothing; its base URL is a
        // sentinel because no path in `FixtureCodec` reads it.
        if fixture.provider_protocol != "openai_chat" {
            return Err(format!(
                "fixture {path} records wire exchanges speaking {:?}, and this build's replay \
                 codec speaks openai_chat only; record it as an event fixture instead",
                fixture.provider_protocol
            ));
        }
        let mut config = OpenAiCompatConfig::new("http://replay.invalid/v1", &model, limits);
        config.auth_mode = AuthMode::None;
        let codec = OpenAiCompatProvider::without_key(config).ok_or_else(|| {
            "the replay codec could not be built for this fixture (the adapter refused its \
             endpoint value)"
                .to_string()
        })?;
        let replay = ReplayProvider::wired(fixture, Arc::new(codec))
            .map_err(|error| format!("fixture {path}: {error}"))?;
        Arc::new(ReplayEntryProvider::new(replay))
    };
    let target = ModelTarget {
        connection_id: args.value("connection-id").unwrap_or_default(),
        model_id: model,
        // The snapshot's honest answer: this launch's provider is a fixture, not a wire.
        protocol: "replay".to_string(),
        base_url: String::new(),
        endpoint: String::new(),
        endpoint_digest: String::new(),
        api_key_env: String::new(),
        auth_mode: AuthMode::None,
        limits,
        capabilities: ModelCapabilities::from_limits(limits),
        reasoning_effort: ReasoningEffort::Unspecified,
        declared_reasoning_efforts: ReasoningEfforts::NONE,
    };
    Ok((provider, target))
}

/// The limits a replay runs under: the fixture's own, or a declaration it left out.
///
/// A recorded fixture always carries the window it was recorded with. A hand-authored
/// one may omit it; then the command line/product path resolves it exactly as a live
/// launch would, and a model no source declares is still refused.
fn fixture_limits(
    args: &crate::clap_lite::Args,
    product_config: Option<&ProductModelConfig>,
    fixture: &ReplayFixture,
    model: &str,
) -> Result<ModelLimits, String> {
    if let Some(limits) = fixture.limits {
        let command_line = DeclaredLimits {
            context_window: crate::command_line_limit(args, "context-window")?,
            max_output_tokens: crate::command_line_limit(args, "max-output-tokens")?,
        };
        if command_line
            .context_window
            .is_some_and(|window| window != limits.context_window)
            || command_line
                .max_output_tokens
                .is_some_and(|ceiling| ceiling != limits.max_output_tokens)
        {
            return Err(format!(
                "the fixture records contextWindow {} and maxOutputTokens {}; a replay may not \
                 restate different limits, because the request body it recorded carries them",
                limits.context_window, limits.max_output_tokens
            ));
        }
        return Ok(limits);
    }
    let resolved = pet_providers::resolve(
        model,
        pet_providers::Declarations {
            command_line: DeclaredLimits {
                context_window: crate::command_line_limit(args, "context-window")?,
                max_output_tokens: crate::command_line_limit(args, "max-output-tokens")?,
            },
            product: product_config
                .map(|config| config.declaration(model))
                .unwrap_or_default(),
            provider: DeclaredLimits::default(),
        },
    )
    .map_err(|error| error.to_string())?;
    Ok(resolved.limits)
}

/// The handle a `--record` launch keeps after the turn, so it can write the fixture.
pub struct RecordingHandle {
    recorder: Arc<ProviderRecorder<BoxedProvider>>,
    path: PathBuf,
}

impl RecordingHandle {
    /// The provider the turn runs through (the recorder wrapping the real one).
    pub fn provider(&self) -> Arc<dyn Provider> {
        self.recorder.clone()
    }

    pub fn path(&self) -> &Path {
        &self.path
    }

    /// Writes the fixture: one request as the version-2 shape, several as version 3 in
    /// the order the turn made them. A refusal from `ProviderRecorder` (an expressible
    /// failure, a surviving secret) is returned here unchanged.
    pub fn finish(&self) -> Result<ReplayFixture, RecordError> {
        self.recorder.finish()
    }
}

/// Wraps a live provider so one turn is captured into `path`.
pub fn wrap_recording(
    provider: Arc<dyn Provider>,
    target: &ModelTarget,
    path: &Path,
    workspace_root: &str,
) -> RecordingHandle {
    let fixture_id = path
        .file_stem()
        .and_then(|stem| stem.to_str())
        .filter(|stem| !stem.is_empty())
        .unwrap_or("recorded")
        .to_string();
    let recorder = ProviderRecorder::new(
        BoxedProvider(provider),
        path,
        fixture_id,
        target.protocol.clone(),
    )
    .with_workspace_root(workspace_root);
    RecordingHandle {
        recorder: Arc::new(recorder),
        path: path.to_path_buf(),
    }
}

/// `Arc<dyn Provider>` with the trait's own identity. Delegation only.
pub struct BoxedProvider(Arc<dyn Provider>);

impl Provider for BoxedProvider {
    fn dispatch_accounting(&self) -> DispatchAccounting {
        self.0.dispatch_accounting()
    }

    fn provider_id(&self) -> &str {
        self.0.provider_id()
    }

    fn default_model_id(&self) -> &str {
        self.0.default_model_id()
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        self.0.model_limits()
    }

    fn model_capabilities(&self) -> Option<ModelCapabilities> {
        self.0.model_capabilities()
    }

    fn reasoning_downgrade_support(&self) -> CapabilityState {
        self.0.reasoning_downgrade_support()
    }

    fn stream_parent_wrap_up<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        self.0.stream_parent_wrap_up(request, sink, cancel)
    }

    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        self.0.stream(request, sink, cancel)
    }
}

/// Walks a fixture's recorded attempts the way the transport walks HTTP attempts.
///
/// The bound is the request being served, not the fixture: a turn that asked twice has
/// two answers, and the second one is not a retry of the first.
struct ReplayEntryProvider {
    inner: Arc<ReplayProvider>,
}

impl ReplayEntryProvider {
    fn new(replay: ReplayProvider) -> ReplayEntryProvider {
        ReplayEntryProvider {
            inner: Arc::new(replay),
        }
    }
}

impl Provider for ReplayEntryProvider {
    fn provider_id(&self) -> &str {
        self.inner.provider_id()
    }

    fn default_model_id(&self) -> &str {
        self.inner.default_model_id()
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        self.inner.model_limits()
    }

    fn model_capabilities(&self) -> Option<ModelCapabilities> {
        self.inner.model_capabilities()
    }

    fn reasoning_downgrade_support(&self) -> CapabilityState {
        self.inner.reasoning_downgrade_support()
    }

    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            // `attempts_remaining` is the caller's own request ceiling, the same bound
            // the transport honours. It is decremented locally because the request the
            // fixture matches is the recorded one, not the retry accounting.
            let mut attempts_remaining = request.attempts_remaining;
            loop {
                let result = self
                    .inner
                    .stream(request.clone(), &mut *sink, cancel.clone())
                    .await;
                match result {
                    Err(error)
                        if error.class.is_retryable()
                            && self.inner.retry_available()
                            && attempts_remaining > 1 =>
                    {
                        attempts_remaining -= 1;
                    }
                    other => return other,
                }
            }
        })
    }
}
