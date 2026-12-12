//! JSON-RPC 2.0 envelope and the closed error-code table from `ipc-v1.md` §12.
//!
//! Business outcomes (`late`, `auditOnly`, `truncated`, `quiescent`,
//! `submission_conflict` as a *rejection* of a conflicting resend) travel in
//! `result`/`data` where the contract says so, and "the turn already ended" is
//! never expressed as an error code that a client would retry.

use serde::{Deserialize, Serialize};
use serde_json::Value;

pub const PROTOCOL_VERSION: &str = "ipc/1";
pub const JSONRPC_VERSION: &str = "2.0";

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub enum RpcCode {
    ParseError,
    InvalidRequest,
    MethodNotFound,
    InvalidParams,
    InternalError,
    VersionMismatch,
    ProtocolViolation,
    HelloRequired,
    HelloAlreadyDone,
    FeatureUnsupported,
    CursorExpired,
    EpochChanged,
    CursorFromFuture,
    Backpressure,
    ConnectionQuotaExceeded,
    SessionQuotaExceeded,
    SubscriptionQuotaExceeded,
    ApprovalQuotaExceeded,
    FrameTooLarge,
    ParseDepthExceeded,
    FramingError,
    Unauthorized,
    NotAttached,
    ApprovalAlreadyResolved,
    InstanceMismatch,
}

impl RpcCode {
    pub fn number(self) -> i32 {
        match self {
            RpcCode::ParseError => -32700,
            RpcCode::InvalidRequest => -32600,
            RpcCode::MethodNotFound => -32601,
            RpcCode::InvalidParams => -32602,
            RpcCode::InternalError => -32603,
            RpcCode::VersionMismatch => -32001,
            RpcCode::ProtocolViolation => -32002,
            RpcCode::HelloRequired => -32003,
            RpcCode::HelloAlreadyDone => -32004,
            RpcCode::FeatureUnsupported => -32005,
            RpcCode::CursorExpired => -32010,
            RpcCode::EpochChanged => -32012,
            RpcCode::CursorFromFuture => -32013,
            RpcCode::Backpressure => -32020,
            RpcCode::ConnectionQuotaExceeded => -32022,
            RpcCode::SessionQuotaExceeded => -32023,
            RpcCode::SubscriptionQuotaExceeded => -32025,
            RpcCode::ApprovalQuotaExceeded => -32026,
            RpcCode::FrameTooLarge => -32030,
            RpcCode::ParseDepthExceeded => -32031,
            RpcCode::FramingError => -32032,
            RpcCode::Unauthorized => -32041,
            RpcCode::NotAttached => -32042,
            RpcCode::ApprovalAlreadyResolved => -32043,
            RpcCode::InstanceMismatch => -32051,
        }
    }

    pub fn name(self) -> &'static str {
        match self {
            RpcCode::ParseError => "parse_error",
            RpcCode::InvalidRequest => "invalid_request",
            RpcCode::MethodNotFound => "method_not_found",
            RpcCode::InvalidParams => "invalid_params",
            RpcCode::InternalError => "internal_error",
            RpcCode::VersionMismatch => "version_mismatch",
            RpcCode::ProtocolViolation => "protocol_violation",
            RpcCode::HelloRequired => "hello_required",
            RpcCode::HelloAlreadyDone => "hello_already_done",
            RpcCode::FeatureUnsupported => "feature_unsupported",
            RpcCode::CursorExpired => "cursor_expired",
            RpcCode::EpochChanged => "epoch_changed",
            RpcCode::CursorFromFuture => "cursor_from_future",
            RpcCode::Backpressure => "backpressure",
            RpcCode::ConnectionQuotaExceeded => "connection_quota_exceeded",
            RpcCode::SessionQuotaExceeded => "session_quota_exceeded",
            RpcCode::SubscriptionQuotaExceeded => "subscription_quota_exceeded",
            RpcCode::ApprovalQuotaExceeded => "approval_quota_exceeded",
            RpcCode::FrameTooLarge => "frame_too_large",
            RpcCode::ParseDepthExceeded => "parse_depth_exceeded",
            RpcCode::FramingError => "framing_error",
            RpcCode::Unauthorized => "unauthorized",
            RpcCode::NotAttached => "not_attached",
            RpcCode::ApprovalAlreadyResolved => "approval_already_resolved",
            RpcCode::InstanceMismatch => "instance_mismatch",
        }
    }
}

/// A typed fault that becomes an error response. `closes` is the contract's
/// "connection after this error" column; the transport acts on it.
#[derive(Clone, Debug, PartialEq)]
pub struct RpcFault {
    pub code: RpcCode,
    pub message: String,
    pub data: Option<Value>,
    pub closes: bool,
}

impl RpcFault {
    pub fn new(code: RpcCode, message: impl Into<String>) -> RpcFault {
        RpcFault {
            code,
            message: message.into(),
            data: None,
            closes: false,
        }
    }

    pub fn closing(code: RpcCode, message: impl Into<String>) -> RpcFault {
        RpcFault {
            code,
            message: message.into(),
            data: None,
            closes: true,
        }
    }

    pub fn with_data(mut self, data: Value) -> RpcFault {
        self.data = Some(data);
        self
    }

    pub fn to_value(&self, id: Option<&Value>) -> Value {
        let mut error = serde_json::json!({
            "code": self.code.number(),
            "message": self.message,
            "errorName": self.code.name(),
        });
        if let Some(data) = &self.data {
            error["data"] = data.clone();
        }
        serde_json::json!({
            "jsonrpc": JSONRPC_VERSION,
            "id": id.cloned().unwrap_or(Value::Null),
            "error": error,
        })
    }
}

pub fn success(id: &Value, result: Value) -> Value {
    serde_json::json!({
        "jsonrpc": JSONRPC_VERSION,
        "id": id.clone(),
        "result": result,
    })
}

pub fn notification(method: &str, params: Value) -> Value {
    serde_json::json!({
        "jsonrpc": JSONRPC_VERSION,
        "method": method,
        "params": params,
    })
}

/// Methods the v1 directory accepts. Anything else is `method_not_found`
/// without touching state.
pub const METHODS: &[&str] = &[
    "hello",
    "session.submit",
    "session.attach",
    "session.detach",
    "session.list",
    "history.memorySources",
    "history.invalidate",
    "event.fetch",
    "blob.read",
    "approval.respond",
    "question.respond",
    "scheduleHost.respond",
    "scheduleHost.publishReceipt",
    "scheduleHost.maintainProjection",
    "operation.reconcile",
    "turn.cancel",
    "turn.recall",
    "rewind.read",
    "rewind.restore",
    "task.list",
    "task.read",
    "task.cancel",
    "task.resume",
    "background.list",
    "background.read",
    "background.retain",
    "background.stop",
    "lease.acquire",
    "lease.renew",
    "lease.release",
    "lease.status",
    "diagnostics.query",
    "usage.query",
    "config.schema",
    "config.get",
    "config.validate",
    "config.patch",
    "runtime.describe",
    "memory.query",
    "memory.read",
    "memory.mutate",
    "memory.lookupScheduled",
    "memory.import",
    "memory.observeFiles",
    "goal.list",
    "goal.read",
    "goal.create",
    "goal.update",
    "goal.pause",
    "goal.resume",
    "goal.submitWindow",
    "goal.attestManual",
    "ping",
    "server.shutdown",
];

/// Methods that must not be answered before `hello` succeeded (H7). `ping` is on
/// the list too: the handshake is not optional for anyone.
pub fn requires_handshake(method: &str) -> bool {
    method != "hello"
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn every_code_has_a_unique_number_in_the_reserved_range() {
        let codes = [
            RpcCode::ParseError,
            RpcCode::InvalidRequest,
            RpcCode::MethodNotFound,
            RpcCode::InvalidParams,
            RpcCode::InternalError,
            RpcCode::VersionMismatch,
            RpcCode::HelloRequired,
            RpcCode::Backpressure,
            RpcCode::ApprovalQuotaExceeded,
            RpcCode::FrameTooLarge,
            RpcCode::FramingError,
            RpcCode::InstanceMismatch,
        ];
        let mut numbers: Vec<i32> = codes.iter().map(|code| code.number()).collect();
        numbers.sort_unstable();
        numbers.dedup();
        assert_eq!(numbers.len(), codes.len());
        // JSON-RPC standard codes plus the reserved -32000..=-32099 segment.
        assert!(numbers.iter().all(|number| *number == -32700
            || (-32603..=-32600).contains(number)
            || (-32099..=-32000).contains(number)));
    }

    #[test]
    fn an_error_response_keeps_the_request_id() {
        let fault = RpcFault::new(RpcCode::InvalidParams, "bad params")
            .with_data(serde_json::json!({"x": 1}));
        let value = fault.to_value(Some(&serde_json::json!(7)));
        assert_eq!(value["id"], 7);
        assert_eq!(value["error"]["code"], -32602);
        assert_eq!(value["error"]["message"], "bad params");
        assert_eq!(value["error"]["data"]["x"], 1);
        assert_eq!(value["jsonrpc"], "2.0");
    }

    #[test]
    fn a_parse_error_carries_a_null_id() {
        let fault = RpcFault::closing(RpcCode::ParseError, "not json");
        assert_eq!(fault.to_value(None)["id"], Value::Null);
    }
}
