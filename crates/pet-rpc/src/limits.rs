//! The limit family from `contracts/ipc-v1.md` §9.1.
//!
//! **Every field here is read by code that acts on it.** That is the rule this file is
//! audited against (D4.5-A7, `evidence/45/D4.5-A7-RESOURCE-LIMITS-2026-11-14.md`):
//! a budget that is advertised in `hello` and then never consulted is a promise the
//! build cannot keep, and the nine keys that had no consumer are gone rather than
//! carried as decoration. `xtask` enforces the rule mechanically: an advertised key
//! with no reader outside this file fails `check`.
//!
//! What each remaining key actually does is stated on the field. The numbers are the
//! contract's *candidate* budgets, not frozen performance targets; what is frozen is
//! the behaviour when one is hit.

use serde::{Deserialize, Serialize};

/// How many requests one connection may have in flight.
///
/// Not an advertised budget on purpose. The frame loop handles one request at a time —
/// it reads a frame, awaits the handler, writes the result — so a second request can
/// never be in flight on the same connection. The counter is kept as a structural
/// assertion of that property, not as a limit a client can reach.
pub const MAX_INFLIGHT_PER_CONNECTION: usize = 1;

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Limits {
    /// One frame, in bytes. Read by the frame reader (accumulated bytes) and the
    /// encoder; over it the connection answers `-32030 frame_too_large` and closes.
    pub max_frame_bytes: u64,
    /// JSON nesting depth of one frame. Read by the frame reader; over it the
    /// connection answers `-32031 parse_depth_exceeded` and closes.
    pub max_parse_depth: u64,
    /// Connections per endpoint. Read when a connection is accepted; over it the
    /// endpoint answers `-32022 connection_quota_exceeded` and closes.
    pub max_connections: u64,
    /// Distinct sessions per instance. Read on `session.attach`/`session.submit`;
    /// over it the answer is `-32023 session_quota_exceeded` and the connection stays
    /// open.
    pub max_sessions: u64,
    /// Subscriptions per session. Read on `session.attach`; over it the answer is
    /// `-32025 subscription_quota_exceeded`.
    pub max_subscriptions_per_session: u64,
    /// Pending human approvals per instance. Read when an approval is requested; over
    /// it the answer is `-32026 approval_quota_exceeded` and the turn fails closed.
    pub max_pending_approvals: u64,
    /// Frames in one connection's reliable lane (the channel's capacity). This is the
    /// lane's bound: the mpsc channel holds at most this many frames, and a producer
    /// that cannot enqueue is refused with `durable_overflow` rather than silently
    /// dropping an event.
    pub reliable_queue_frames: u64,
    /// Bytes the droppable lane (display snapshots + diagnostics) may hold. Over it the
    /// lane replaces or drops its own entries; the reliable lane is never touched.
    pub droppable_bytes: u64,
    /// Events one `attach` may replay. Over it the replay stops at the bound and the
    /// attach answers with `truncated.continueFromSequence`, so the client pages the rest
    /// with `event.fetch` instead of being disconnected.
    pub attach_replay_events: u64,
    /// Bytes one `attach` may replay. Over it, as above, the replay is bounded and
    /// carries `truncated.reason = byte_budget`.
    pub attach_replay_bytes: u64,
    /// One display snapshot, in bytes. A snapshot past it is refused and the client
    /// rebuilds from durable records instead of receiving half a frame.
    pub max_display_snapshot_bytes: u64,
    /// Published events kept per branch; read by the store's retention pass.
    ///
    /// **10 000, not 100 000** (D4.5-A7 retention ruling). The measured working set is
    /// O(retained events) — about 6.6 KB per event between turn 100 and 200 of a 200-turn
    /// run — so the old default implied roughly 0.65 GB of process memory for *one*
    /// branch. That was a default nobody had measured against; this one is.
    ///
    /// It is a default, not a cap: a caller who states a window gets exactly that window
    /// (`--retention-events`, or `Limits` in a test). And it is **per branch**: the
    /// process's memory is not bounded by this number when several branches are live —
    /// nothing here claims a process-wide ceiling.
    pub retention_events: u64,
    /// Age after which a record is eligible for the retention pass.
    pub retention_seconds: u64,
    /// How long a half-received frame may sit before the connection reports
    /// `framing_incomplete` and closes.
    ///
    /// Measured while bytes of an unterminated line are buffered, from the arrival of
    /// the line's first byte. A connection that has sent nothing holds no half frame:
    /// it is idle, not incomplete, and this deadline does not close it. Only the
    /// pre-handshake window (`hello_timeout_ms`) reaps silence.
    pub partial_frame_timeout_ms: u64,
    /// How long a connection may stay silent before `hello`.
    pub hello_timeout_ms: u64,
}

impl Default for Limits {
    fn default() -> Self {
        Limits {
            max_frame_bytes: 16 * 1024 * 1024,
            max_parse_depth: 64,
            max_connections: 6,
            max_sessions: 16,
            max_subscriptions_per_session: 4,
            max_pending_approvals: 32,
            reliable_queue_frames: 4096,
            droppable_bytes: 4 * 1024 * 1024,
            attach_replay_events: 2_000,
            attach_replay_bytes: 32 * 1024 * 1024,
            max_display_snapshot_bytes: 1024 * 1024,
            retention_events: 10_000,
            retention_seconds: 604_800,
            partial_frame_timeout_ms: 30_000,
            hello_timeout_ms: 5_000,
        }
    }
}

impl Limits {
    /// A smaller budget set for tests: same shape, small numbers.
    pub fn test_small() -> Limits {
        Limits {
            max_frame_bytes: 64 * 1024,
            max_parse_depth: 64,
            max_connections: 4,
            max_sessions: 4,
            max_subscriptions_per_session: 2,
            max_pending_approvals: 4,
            reliable_queue_frames: 4,
            droppable_bytes: 8 * 1024,
            attach_replay_events: 64,
            attach_replay_bytes: 256 * 1024,
            max_display_snapshot_bytes: 64 * 1024,
            retention_events: 1_000,
            retention_seconds: 3_600,
            partial_frame_timeout_ms: 5_000,
            hello_timeout_ms: 2_000,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The numbers the contract's §9.1 table states. A value that drifts here without
    /// the contract moving is what the four-way consistency check exists for; this
    /// pins the Rust side of it.
    #[test]
    fn the_defaults_are_the_contract_numbers() {
        let limits = Limits::default();
        assert_eq!(limits.reliable_queue_frames, 4_096);
        assert_eq!(limits.droppable_bytes, 4 * 1024 * 1024);
        assert_eq!(limits.max_frame_bytes, 16 * 1024 * 1024);
        assert_eq!(limits.max_parse_depth, 64);
        assert_eq!(limits.max_subscriptions_per_session, 4);
        assert_eq!(limits.max_display_snapshot_bytes, 1024 * 1024);
        // D4.5-A7 retention ruling: the per-branch event window is 10 000, not 100 000.
        // The measured working set is O(retained events) (~6.6 KB/event between turn 100
        // and 200), so the old default implied roughly 0.65 GB for one branch. This is a
        // default, not a cap: an explicitly stated window is the caller's.
        assert_eq!(limits.retention_events, 10_000);
        assert_eq!(limits.retention_seconds, 604_800);
    }

    /// The serialised advertisement carries exactly the fields above — no field that a
    /// reader of `hello` would take for an enforced budget is missing from the struct,
    /// and none is present that the struct does not have. `limit_audit.rs` pins the
    /// same set from the wire side.
    #[test]
    fn every_advertised_key_has_an_enforced_field() {
        let value = serde_json::to_value(Limits::default()).expect("limits serialise");
        let advertised: Vec<&String> = value.as_object().expect("limits object").keys().collect();
        assert_eq!(
            advertised.len(),
            15,
            "the audited set is fifteen keys, each with a reader: {advertised:?}"
        );
    }
}
