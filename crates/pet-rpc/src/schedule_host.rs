use super::*;
use pet_kernel::CancelToken;
use serde::Deserialize;
use std::sync::Weak;
use std::time::{Duration, Instant};

pub const FEATURE: &str = "scheduleHost.v1";
pub const TIMEOUT_MS: u64 = 60_000;
const REQUEST_BYTES: usize = 4096;
const RESPONSE_BYTES: usize = 16_384;

pub type BindScheduleHost<'a> = dyn FnMut(&Identity) -> Option<ScheduleHost> + 'a;

pub struct ScheduleHost {
    server: Weak<Server>,
    turn: String,
    connection: u64,
    submit_reply: Arc<tokio::sync::Notify>,
    delivered: StdMutex<BTreeSet<String>>,
}

#[derive(Default)]
pub(super) struct Registry {
    hosts: HashMap<String, ConnectionLanes>,
    pending: HashMap<String, Pending>,
}

struct Pending {
    identity: Identity,
    connection: u64,
    deadline: Instant,
    cancel: CancelToken,
    verb: &'static str,
    cancel_proof: Option<String>,
    reply: oneshot::Sender<Value>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Response {
    identity: Identity,
    receipt: Receipt,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Receipt {
    status: String,
    #[serde(default)]
    task_id: String,
    #[serde(default)]
    next_at: String,
    #[serde(default)]
    code: String,
    #[serde(default, rename = "enabled_changed")]
    _enabled_changed: Option<bool>,
    #[serde(default, rename = "execution_available")]
    _execution_available: Option<bool>,
    #[serde(default)]
    tasks: Vec<TaskSummary>,
    #[serde(default)]
    truncated: bool,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct TaskSummary {
    task_id: String,
    title: String,
    action: String,
    next_at: String,
    state: String,
}

fn status(status: &str) -> Value {
    json!({"status": status})
}

impl Receipt {
    fn valid(&self) -> bool {
        matches!(
            self.status.as_str(),
            "created"
                | "cancelled"
                | "listed"
                | "invalid"
                | "withdrawn"
                | "outcome_unknown"
                | "conflict"
                | "not_found"
                | "read_only"
                | "no_surface"
                | "expired"
                | "rejected"
                | "denied"
                | "disabled"
                | "candidate"
                | "busy"
                | "receipt_limit"
                | "limit_exceeded"
                | "task_failed"
                | "service_unavailable"
                | "service_disabled"
                | "enable_failed"
                | "not_started"
        ) && self.task_id.len() <= 128
            && self.next_at.len() <= 48
            && self.code.len() <= 128
            && self.tasks.len() <= 60
            && self.tasks.iter().all(|task| {
                task.task_id.len() <= 128
                    && task.title.chars().count() <= 80
                    && matches!(task.action.as_str(), "notify" | "remember")
                    && task.next_at.len() <= 48
                    && task.state.len() <= 48
            })
            && (self.status == "listed" || (self.tasks.is_empty() && !self.truncated))
            && (!matches!(self.status.as_str(), "created" | "cancelled")
                || !self.task_id.is_empty())
    }
}

impl Registry {
    pub(super) fn release_connection(&mut self, connection: u64) {
        self.hosts
            .retain(|_, lanes| lanes.connection_id != connection);
        self.pending
            .retain(|_, pending| pending.connection != connection);
    }
}

impl ScheduleHost {
    pub(super) fn bind(
        server: &Arc<Server>,
        identity: &Identity,
        lanes: &ConnectionLanes,
        submit_reply: Arc<tokio::sync::Notify>,
    ) -> Option<Self> {
        if identity.profile_id != server.info.profile_id
            || identity.backend_id != server.info.backend_id
            || identity.instance_id != server.info.instance_id
            || identity.instance_epoch != server.info.instance_epoch
        {
            return None;
        }
        let turn = identity.turn_id.as_ref()?.clone();
        let mut registry = server.schedule_host.lock().ok()?;
        let std::collections::hash_map::Entry::Vacant(entry) = registry.hosts.entry(turn.clone())
        else {
            return None;
        };
        entry.insert(lanes.clone());
        Some(Self {
            server: Arc::downgrade(server),
            turn,
            connection: lanes.connection_id,
            submit_reply,
            delivered: StdMutex::default(),
        })
    }

    pub async fn request(
        &self,
        identity: Identity,
        verb: &'static str,
        arguments: &Value,
        cancel: CancelToken,
    ) -> Value {
        let Some(server) = self.server.upgrade() else {
            return status("no_host");
        };
        if identity.turn_id.as_deref() != Some(&self.turn)
            || !matches!(verb, "create" | "list" | "cancel")
        {
            return status("no_host");
        }
        tokio::select! {
            biased;
            _ = cancel.cancelled() => return status("not_started"),
            // Carry the permit to the next operation in this same turn.
            _ = self.submit_reply.notified() => self.submit_reply.notify_one(),
        }
        let (Some(turn), Some(operation)) = (&identity.turn_id, &identity.operation_id) else {
            return status("no_host");
        };
        let key = pet_kernel::canonical::payload_digest(&json!([
            FEATURE,
            identity.profile_id,
            identity.backend_id,
            identity.session_id,
            identity.branch_id,
            turn,
            operation,
            verb,
        ]))
        .expect("schedule operation identity is serializable");
        let request_id = format!("request:schedule-{}", key.trim_start_matches("sha256:"));
        let identity = identity.with_request(&request_id);
        let deadline = Instant::now() + Duration::from_millis(TIMEOUT_MS);
        let expires_at = pet_kernel::time::format_rfc3339_millis(
            pet_kernel::time::now_epoch_millis() + u128::from(TIMEOUT_MS),
        );
        let mut request = notification(
            "scheduleHost.request",
            json!({
                "identity": identity.to_value(), "correlationId": key, "verb": verb,
                "workspaceId": server.info.workspace_id, "deadline": expires_at, "arguments": arguments,
            }),
        );
        if verb == "create" {
            let Some(token) =
                server
                    .backend
                    .bind_schedule_receipt(&identity, &expires_at, arguments)
            else {
                return status("delivery_failed");
            };
            request["params"]["receiptToken"] = json!(token);
        }
        let (tx, rx) = oneshot::channel();
        {
            let Ok(mut registry) = server.schedule_host.lock() else {
                return status("no_host");
            };
            let Some(lanes) = registry
                .hosts
                .get(turn_id(&identity))
                .filter(|lanes| lanes.connection_id == self.connection)
            else {
                return status("no_host");
            };
            let Ok(mut delivered) = self.delivered.lock() else {
                return status("no_host");
            };
            if delivered.contains(&request_id) {
                return status("outcome_unknown");
            }
            if delivered.len() >= 256 {
                return status("delivery_failed");
            }
            if cancel.is_cancelled() {
                return status("not_started");
            }
            let Ok(slot) = lanes.control.try_reserve() else {
                return status("delivery_failed");
            };
            let mut cancel_proof = None;
            if verb == "cancel" {
                let Some(task) = arguments["taskId"].as_str() else {
                    return status("delivery_failed");
                };
                let Some(proof) = server
                    .backend
                    .record_schedule_cancel_dispatch(&identity, task)
                else {
                    return status("delivery_failed");
                };
                // The proof is durable before the reserved frame is visible.
                request["params"]["arguments"]["deliveryProof"] = json!(proof);
                cancel_proof = Some(proof);
            }
            let Ok(bytes) = encode_frame(
                &request,
                REQUEST_BYTES.min(server.info.limits.max_frame_bytes as usize),
            ) else {
                return status("delivery_failed");
            };
            if cancel.is_cancelled() || Instant::now() >= deadline {
                return status("not_started");
            }
            slot.send(Outgoing::new(bytes, &lanes.queue));
            delivered.insert(request_id.clone());
            registry.pending.insert(
                request_id.clone(),
                Pending {
                    identity,
                    connection: self.connection,
                    deadline,
                    cancel: cancel.clone(),
                    verb,
                    cancel_proof,
                    reply: tx,
                },
            );
        }
        let _lease = PendingLease(&server, &request_id);
        tokio::select! {
            biased;
            result = rx => result.unwrap_or_else(|_| status("outcome_unknown")),
            _ = cancel.cancelled() => status("outcome_unknown"),
            _ = tokio::time::sleep_until(deadline.into()) => status(if verb == "list" { "timeout" } else { "outcome_unknown" }),
        }
    }
}

fn turn_id(identity: &Identity) -> &str {
    identity.turn_id.as_deref().unwrap_or_default()
}

struct PendingLease<'a>(&'a Server, &'a str);
impl Drop for PendingLease<'_> {
    fn drop(&mut self) {
        if let Ok(mut registry) = self.0.schedule_host.lock() {
            registry.pending.remove(self.1);
        }
    }
}

impl Drop for ScheduleHost {
    fn drop(&mut self) {
        if let Some(server) = self.server.upgrade() {
            if let Ok(mut registry) = server.schedule_host.lock() {
                registry.hosts.remove(&self.turn);
            }
        }
    }
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct ProjectionMaintenance {
    instance_id: String,
    instance_epoch: u64,
}

impl Connection {
    pub(super) fn handle_schedule_projection_maintenance(
        &self,
        params: &Value,
    ) -> Result<(Value, bool), RpcFault> {
        let request: ProjectionMaintenance =
            serde_json::from_value(params.clone()).map_err(|_| {
                RpcFault::new(
                    RpcCode::InvalidParams,
                    "invalid schedule projection maintenance",
                )
            })?;
        let info = &self.server.info;
        if request.instance_id != info.instance_id || request.instance_epoch != info.instance_epoch
        {
            return Err(RpcFault::new(
                RpcCode::EpochChanged,
                "schedule projection instance changed",
            ));
        }
        let capacity = self.server.backend.maintain_schedule_projection()?;
        Ok((
            json!({"kind":"scheduleProjectionCapacity", "instanceId":info.instance_id,
            "instanceEpoch":info.instance_epoch, "capacity":capacity}),
            false,
        ))
    }

    pub(super) fn handle_schedule_host_respond(
        &self,
        params: &Value,
    ) -> Result<(Value, bool), RpcFault> {
        let invalid = || RpcFault::new(RpcCode::InvalidParams, "invalid schedule host response");
        if serde_json::to_vec(params).map_err(|_| invalid())?.len() > RESPONSE_BYTES {
            return Err(invalid());
        }
        let response: Response = serde_json::from_value(params.clone()).map_err(|_| invalid())?;
        if !response.receipt.valid() || response.identity.to_value() != params["identity"] {
            return Err(invalid());
        }
        let non_owner = || {
            RpcFault::new(
                RpcCode::NotAttached,
                "schedule request was not sent to this connection or scope",
            )
        };
        let request_id = response
            .identity
            .request_id
            .as_ref()
            .ok_or_else(non_owner)?;
        let mut registry =
            self.server.schedule_host.lock().map_err(|_| {
                RpcFault::new(RpcCode::InternalError, "schedule registry unavailable")
            })?;
        let pending = registry.pending.get(request_id).ok_or_else(non_owner)?;
        if pending.connection != self.lanes.connection_id || pending.identity != response.identity {
            return Err(non_owner());
        }
        if matches!(
            (pending.verb, response.receipt.status.as_str()),
            ("list" | "cancel", "created" | "candidate")
                | ("list" | "create", "cancelled")
                | ("create" | "cancel", "listed")
        ) {
            return Err(invalid());
        }
        if pending.cancel.is_cancelled() || Instant::now() >= pending.deadline {
            return Err(RpcFault::new(
                RpcCode::NotAttached,
                "schedule request is no longer live",
            ));
        }
        if let Some(proof) = &pending.cancel_proof {
            if matches!(
                response.receipt.status.as_str(),
                "denied"
                    | "withdrawn"
                    | "invalid"
                    | "not_found"
                    | "expired"
                    | "not_started"
                    | "no_surface"
                    | "service_disabled"
            ) {
                self.server
                    .backend
                    .discard_schedule_cancel_dispatch(proof)?;
            }
        }
        let pending = registry.pending.remove(request_id).ok_or_else(non_owner)?;
        let accepted = pending.reply.send(params["receipt"].clone()).is_ok();
        Ok((json!({"kind": "scheduleHost", "accepted": accepted}), false))
    }
}

#[cfg(test)]
mod tests {
    // The control queue is deliberately not drained: no timing or writer task is needed
    // to distinguish an unavailable recipient from one whose bounded lane is full.
    use super::*;
    use std::sync::atomic::Ordering;

    #[tokio::test]
    async fn bounded_control_lane_and_disconnect_are_distinct() {
        use pet_kernel::{AcceptOutcome, AcceptanceReceipt};
        struct UnusedBackend;
        impl Backend for UnusedBackend {
            fn service(&self) -> ServiceInfo {
                ServiceInfo {
                    instance_id: "instance:test".into(),
                    instance_epoch: 1,
                    profile_id: "profile:test".into(),
                    endpoint_id: "endpoint:test".into(),
                    endpoint_mode: EndpointMode::Stdio,
                    limits: Limits::default(),
                    features: vec![],
                    server_started_at: String::new(),
                    store_root: String::new(),
                    workspace_root: String::new(),
                    workspace_id: "workspace:test".into(),
                    backend_id: "backend:test".into(),
                    connection_id: None,
                    server_pid: u64::from(std::process::id()),
                }
            }
            fn accept(
                &self,
                _: &Identity,
                _: &str,
                _: &Value,
                _: Option<&str>,
            ) -> Result<AcceptOutcome, RpcFault> {
                unreachable!()
            }
            fn start_turn(
                &self,
                _: &Identity,
                _: &AcceptanceReceipt,
                _: &str,
                _: &Value,
            ) -> Result<Option<String>, RpcFault> {
                unreachable!()
            }
            fn high_watermark(&self, _: &str, _: &str) -> Result<u64, RpcFault> {
                unreachable!()
            }
            fn oldest_available(&self, _: &str, _: &str) -> Result<u64, RpcFault> {
                unreachable!()
            }
            fn read_events(
                &self,
                _: &str,
                _: &str,
                _: u64,
                _: u32,
            ) -> Result<Vec<EventEnvelope>, RpcFault> {
                unreachable!()
            }
            fn cancel(
                &self,
                _: &Identity,
                _: Option<&str>,
                _: &str,
            ) -> Result<CancelOutcome, RpcFault> {
                unreachable!()
            }
            fn respond_approval(
                &self,
                _: &ApprovalRespondRequest,
            ) -> Result<ApprovalOutcome, RpcFault> {
                unreachable!()
            }
            fn list_sessions(
                &self,
                _: &str,
                _: &str,
                _: Option<(&str, &str)>,
                _: u32,
            ) -> Result<Vec<SessionSummaryData>, RpcFault> {
                unreachable!()
            }
            fn read_referenced_blob(&self, _: &str, _: &str) -> Result<Option<Vec<u8>>, RpcFault> {
                unreachable!()
            }
            fn turn_usage(
                &self,
                _: &str,
                _: &str,
                _: Option<&str>,
                _: u32,
            ) -> Result<Option<TurnUsageData>, RpcFault> {
                unreachable!()
            }
            fn reconcile_operation(
                &self,
                _: &pet_loop::ReconcileRequest,
            ) -> Result<ReconcileReply, RpcFault> {
                unreachable!()
            }
            fn shutdown(&self) {
                unreachable!()
            }
            fn running_turn(&self, _: &str, _: &str) -> Option<String> {
                unreachable!()
            }
            fn display_snapshot(&self, _: &str, _: &str) -> Option<Value> {
                unreachable!()
            }
        }
        let server = Server::new(Arc::new(UnusedBackend));
        let connection_id = server.connections.fetch_add(1, Ordering::SeqCst) + 1;
        let (control, _rx) = mpsc::channel(1);
        let (reliable, _reliable_rx) = mpsc::channel(1);
        let lanes = ConnectionLanes {
            connection_id,
            control,
            reliable,
            display: Arc::new(DisplayLane::new(1024, 1024)),
            labels: Arc::default(),
            disconnect: Arc::default(),
            queue: server.queue.clone(),
        };
        let identity = Identity::new(
            "profile:test",
            "instance:test",
            1,
            "backend:test",
            "session:test",
            "branch:main",
        )
        .with_turn("turn:test")
        .with_operation("operation:list");
        let reply = Arc::new(tokio::sync::Notify::new());
        reply.notify_one();
        let host = ScheduleHost::bind(&server, &identity, &lanes, reply).unwrap();
        assert!(server.push_control(&lanes, vec![b'\n']));
        assert_eq!(
            host.request(identity.clone(), "list", &json!({}), CancelToken::new())
                .await,
            status("delivery_failed")
        );
        assert_eq!(
            host.request(
                identity.clone(),
                "cancel",
                &json!({"taskId":"0123456789abcdef0123456789abcdef"}),
                CancelToken::new()
            )
            .await,
            status("delivery_failed")
        );
        server
            .schedule_host
            .lock()
            .unwrap()
            .release_connection(connection_id);
        assert_eq!(
            host.request(identity, "list", &json!({}), CancelToken::new())
                .await,
            status("no_host")
        );
    }
}
