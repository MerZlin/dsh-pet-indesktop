//! `pet-kernel`: the provider-neutral core of the Rust harness.
//!
//! Everything shared between the loop, the store, the adapters and the transport
//! lives here: identity scopes, canonical payload digests, the event envelope,
//! and the provider/tool/permission/verifier ports. There is no I/O in this
//! crate beyond the filesystem-free timestamp and cancellation primitives, which
//! is what lets the dependency gate prove `pet-kernel` never reaches for a
//! provider, tool or transport implementation.

pub mod artifacts;
pub mod base64;
pub mod cancel;
pub mod canonical;
pub mod event;
pub mod exec_env;
pub mod external_content;
pub mod failpoint;
pub mod ids;
pub mod media;
pub mod memory;
pub mod net;
pub mod overflow;
pub mod paths;
pub mod ports;
pub mod question;
pub mod redact;
pub mod scan;
pub mod time;
pub mod token_estimate;
pub mod tool_delivery;

pub use redact::{redact_secrets, redaction_count};

pub use artifacts::{
    ArtifactCheck, ArtifactEntry, ArtifactKind, ArtifactManifest, ArtifactReport, ArtifactStatus,
    ARTIFACT_SCOPE_NOTE, ARTIFACT_WIRE_VERSION,
};

pub use cancel::CancelToken;
pub use event::{
    ApprovalBlock, ApprovalResponseKind, BlobRef, Block, Category, Decision, DecisionReason,
    DeliveryPayload, DurableCommit, EffectClass, ErrorClass, EventEnvelope, FinishReason,
    FsyncScope, HardGuard, IntentKind, ModelMessagePayload, OperationState,
    OperationTransitionPayload, Outcome, PairState, PermissionDecisionPayload, ProviderScope,
    Quiescence, ReasonCode, ReconcileBlock, ReconcileMethod, ResolvedState, RiskLevel, RuleSource,
    SourceKind, Stage, TargetBinding, TargetKind, TerminalState, ToolArtifactDropped,
    ToolArtifactEntry, ToolArtifactRefusal, ToolArtifactSummary, ToolCallPayload,
    ToolResultPayload, ToolTarget, TurnTerminalPayload, TurnUsage, UserIntentPayload, Verdict,
    VerificationEvidencePayload, VerifierIndependence, VersionState, Watermark,
};
pub use ids::{is_namespaced_id, DedupKey, Identity};
pub use overflow::{classify as classify_overflow, is_context_overflow, OverflowVerdict};
pub use ports::{
    AcceptOutcome, AcceptanceReceipt, ApprovalRequirement, BoxFut, ChatMessage, ExecShape,
    MismatchClass, PermissionMode, PermissionOutcome, PermissionRequest, PreparedCall, Provider,
    ProviderError, ProviderErrorClass, ProviderOutcome, ProviderRequest, ProviderSink,
    RecheckOutcome, RecordingSink, Role, TargetObservation, Tool, ToolCallDraft, ToolContext,
    ToolDescriptor, ToolError, ToolExecution, ToolMediaFact, ToolRegistry, Usage,
    VerificationOutcome, Verifier, VerifyContext, VerifyMode, VerifySpec, TOOL_MEDIA_KEY,
    VISION_BASIS_NATIVE, VISION_BASIS_NONE,
};
