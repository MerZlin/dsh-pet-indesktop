//! `pet-rpc`: JSON-RPC 2.0 over NDJSON for the harness endpoint.
//!
//! The crate owns four things and nothing else: framing (byte and depth ceilings
//! before any parse), the v1 handshake and method directory, the subscription
//! fan-out with its three lanes and backpressure, and the transports (named pipe,
//! unix socket, stdio). Session semantics live in `pet-loop`; the harness binary
//! wires them together through [`server::Backend`].

pub mod envelope;
pub mod framing;
pub mod limits;
pub mod server;
pub mod transport;
#[cfg(windows)]
pub mod windows_pipe;

pub use envelope::{RpcCode, RpcFault, JSONRPC_VERSION, METHODS, PROTOCOL_VERSION};
pub use framing::{encode_frame, read_all_frames, FrameError, FrameLimits, FrameReader};
pub use limits::Limits;
/// The boxed future a port returns when it has to wait — `cancel` does not, `recall` does.
pub use pet_kernel::ports::BoxFut;
pub use server::{
    durable_params, serve_stream, ApprovalFanoutDecision, ApprovalFanoutReply,
    ApprovalFanoutRequest, ApprovalOutcome, ApprovalRespondRequest, Backend, BackgroundPort,
    CancelOutcome, ConfigPort, EndpointMode, Fanout, GoalPort, MemoryPort, RecallAnchorData,
    RecallData, RecallQuiescenceData, RecallRefusalData, ReconcileReply, Server, ServiceInfo,
    SessionSummaryData, SessionTerminalData, TaskPort, TurnUsageData,
};
pub use transport::{
    endpoint_id_for, legacy_pipe_name_for, normalized_store_root, pipe_name_for, run_named_pipe,
    run_stdio, run_unix_socket, unix_socket_path_for,
};

/// A display update on its way to the transport. The loop's sink converts its
/// own update type into this so this crate does not depend on loop internals.
#[derive(Clone, Debug)]
pub struct DisplayFanout {
    pub identity: pet_kernel::Identity,
    pub stream: pet_loop::DisplayStream,
    /// What the request behind these bytes was asked for. Carried, not inferred: a
    /// compaction's summary and an answer are both `AssistantText` from the same model on
    /// the same channel, so a transport that dropped this would have no way to tell the
    /// client that the text it just received is not a message the person was sent.
    pub purpose: pet_loop::DisplayPurpose,
    pub revision: u64,
    /// Send a snapshot even when no frames were dropped: a new request replaced this draft.
    pub replace: bool,
    /// The text this update added. Used when the frame is sent as a delta.
    pub delta: String,
    /// The whole text so far. Used when the frame is sent as a snapshot after
    /// earlier frames were coalesced.
    pub full_text: String,
    pub complete: bool,
}

pub use pet_loop::{DisplayPurpose, DisplayStream};
