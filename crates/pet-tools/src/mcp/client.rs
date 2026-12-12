//! The MCP client: one connection, the protocol subset this build really speaks.
//!
//! The subset is the one `docs/design/FEIYU-T0-AGENT-DESIGN.md` §16.1 fixes, and it is small on
//! purpose: `initialize` → `notifications/initialized` → `tools/list|call`,
//! `resources/list|read|templates/list`, `prompts/list|get`, `ping`, and `notifications/*` read
//! **only** as invalidation signals. There is no `subscribe`, no embedded UI, no sampling.
//!
//! Three decisions are worth stating, because each is a way this could quietly become a
//! privilege escalation instead of a protocol client:
//!
//! * **Nothing is advertised backwards.** `clientCapabilities` is `{}`. `sampling/createMessage`
//!   would spend this machine's model budget on a server's behalf, `roots/list` would hand a
//!   third party this machine's directory scope, and `completions/complete` would let it probe
//!   what else exists. A server that asks anyway gets a JSON-RPC `-32601` naming the method as
//!   unsupported, and the refusal is recorded for the state row — never silently ignored, never
//!   half-executed.
//! * **A version mismatch is refused, not negotiated down.** `initialize` answers with the
//!   revision the server speaks; if it is not [`MCP_PROTOCOL_VERSION`], the connection fails with
//!   that version in the message.
//! * **A notification changes the catalog, not the state in flight.** `tools/list_changed` sets
//!   one flag; the next turn rebuilds the tool table from a fresh `tools/list`. Nothing is
//!   added or removed under a call that is already running.

use std::time::{Duration, Instant};

use serde_json::{json, Value};

use pet_kernel::event::ErrorClass;
use pet_kernel::CancelToken;

use super::config::{McpServerDoc, MCP_PROTOCOL_VERSION};

/// The client name and version a server sees. Not a secret and not a capability.
pub const MCP_CLIENT_NAME: &str = "pet-harness";

/// One tool a server listed, reduced to what a tool table needs.
#[derive(Clone, Debug, PartialEq)]
pub struct McpToolInfo {
    /// The server's own name for it.
    pub name: String,
    pub title: Option<String>,
    pub description: String,
    /// The argument schema as the server wrote it (passed through, never rewritten).
    pub input_schema: Value,
    /// Only an explicit `readOnlyHint: true` makes a tool read-only; a missing hint does not.
    pub read_only: bool,
    /// Only an explicit `destructiveHint: true` is reported as destructive.
    pub destructive: bool,
}

impl McpToolInfo {
    /// The digest of the argument schema, so a tool's version changes when its contract does.
    pub fn schema_digest(&self) -> String {
        pet_kernel::canonical::sha256_digest(
            serde_json::to_string(&self.input_schema)
                .unwrap_or_default()
                .as_bytes(),
        )
    }
}

/// Why one request did not produce an answer.
#[derive(Clone, Debug)]
pub struct McpFault {
    pub class: ErrorClass,
    pub reason: String,
    /// The JSON-RPC error code, when the server answered with an error object.
    pub code: Option<i64>,
}

impl McpFault {
    pub fn external(reason: impl Into<String>) -> McpFault {
        McpFault {
            class: ErrorClass::ExternalError,
            reason: reason.into(),
            code: None,
        }
    }

    pub fn internal(reason: impl Into<String>) -> McpFault {
        McpFault {
            class: ErrorClass::InternalError,
            reason: reason.into(),
            code: None,
        }
    }

    pub fn cancelled(reason: impl Into<String>) -> McpFault {
        McpFault {
            class: ErrorClass::Cancelled,
            reason: reason.into(),
            code: None,
        }
    }

    pub fn timed_out(reason: impl Into<String>) -> McpFault {
        McpFault {
            class: ErrorClass::Timeout,
            reason: reason.into(),
            code: None,
        }
    }
}

/// One transport. Both real ones are blocking; the seam exists so the protocol logic above it
/// can be tested without a socket or a process.
pub trait McpWire: Send {
    /// Sends one JSON-RPC request and returns every message the server wrote back while
    /// answering — its reply plus whatever notifications or reverse requests came with it.
    fn exchange(
        &mut self,
        request: &Value,
        deadline: Instant,
        cancel: &CancelToken,
    ) -> Result<Vec<Value>, McpFault>;

    /// Writes one message without waiting for anything (a notification, or a refusal).
    fn send(&mut self, message: &Value) -> Result<(), McpFault>;

    /// Where this wire goes, in words a person can check.
    fn describe(&self) -> String;
}

/// A connected server.
pub struct McpClient {
    doc: McpServerDoc,
    wire: Box<dyn McpWire>,
    next_id: u64,
    protocol_version: String,
    server_info: Value,
    capabilities: Value,
    instructions: Option<String>,
    /// Methods a server asked for that this client does not implement, in order of asking.
    reverse_refusals: Vec<String>,
    /// Set by `notifications/*`: the catalogue this turn used is out of date.
    invalidated: bool,
    requests: u64,
    connected_at: Instant,
}

impl McpClient {
    /// Connects, handshakes, and returns a client that is ready to answer questions.
    pub fn connect(doc: McpServerDoc, cancel: &CancelToken) -> Result<McpClient, McpFault> {
        let wire = super::transport_for(&doc)?;
        McpClient::handshake(doc, wire, cancel)
    }

    /// The handshake on an already-opened wire (tests use this with a scripted transport).
    pub fn handshake(
        doc: McpServerDoc,
        wire: Box<dyn McpWire>,
        cancel: &CancelToken,
    ) -> Result<McpClient, McpFault> {
        let mut client = McpClient {
            doc,
            wire,
            next_id: 0,
            protocol_version: String::new(),
            server_info: Value::Null,
            capabilities: Value::Null,
            instructions: None,
            reverse_refusals: Vec::new(),
            invalidated: false,
            requests: 0,
            connected_at: Instant::now(),
        };
        let reply = client.request(
            "initialize",
            json!({
                "protocolVersion": MCP_PROTOCOL_VERSION,
                // Empty, and it stays empty: this client asks nothing of the server and offers
                // it nothing to ask of this machine.
                "capabilities": {},
                "clientInfo": {
                    "name": MCP_CLIENT_NAME,
                    "version": env!("CARGO_PKG_VERSION"),
                },
            }),
            cancel,
        )?;
        let version = reply
            .get("protocolVersion")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        if version != MCP_PROTOCOL_VERSION {
            return Err(McpFault::external(format!(
                "{}: the server speaks MCP {version:?} and this build speaks \
                 {MCP_PROTOCOL_VERSION:?}. Nothing is guessed across a version boundary",
                client.doc.server_id
            )));
        }
        client.protocol_version = version;
        client.server_info = reply.get("serverInfo").cloned().unwrap_or(Value::Null);
        client.capabilities = reply.get("capabilities").cloned().unwrap_or(Value::Null);
        client.instructions = reply
            .get("instructions")
            .and_then(Value::as_str)
            .map(str::to_string);
        client
            .wire
            .send(&json!({"jsonrpc": "2.0", "method": "notifications/initialized"}))?;
        Ok(client)
    }

    pub fn doc(&self) -> &McpServerDoc {
        &self.doc
    }

    pub fn protocol_version(&self) -> &str {
        &self.protocol_version
    }

    pub fn server_info(&self) -> &Value {
        &self.server_info
    }

    /// The version the server reported for itself, when it reported one.
    pub fn server_version(&self) -> Option<&str> {
        self.server_info.get("version").and_then(Value::as_str)
    }

    /// The name the server reported for itself.
    pub fn server_name(&self) -> Option<&str> {
        self.server_info.get("name").and_then(Value::as_str)
    }

    pub fn server_capabilities(&self) -> &Value {
        &self.capabilities
    }

    pub fn instructions(&self) -> Option<&str> {
        self.instructions.as_deref()
    }

    /// Methods the server asked for and this client refused, in order.
    pub fn reverse_refusals(&self) -> &[String] {
        &self.reverse_refusals
    }

    /// Whether a `notifications/*` signal said the catalogue is out of date.
    pub fn invalidated(&self) -> bool {
        self.invalidated
    }

    pub fn requests(&self) -> u64 {
        self.requests
    }

    pub fn age(&self) -> Duration {
        self.connected_at.elapsed()
    }

    /// Whether the server declared a capability group, so a call into it is not a guess.
    pub fn declares(&self, group: &str) -> bool {
        self.capabilities
            .get(group)
            .map(|value| !value.is_null())
            .unwrap_or(false)
    }

    fn deadline(&self) -> Instant {
        Instant::now() + Duration::from_millis(self.doc.limits.timeout_ms)
    }

    /// One request/response round trip, with the protocol subset's housekeeping applied.
    pub fn request(
        &mut self,
        method: &str,
        params: Value,
        cancel: &CancelToken,
    ) -> Result<Value, McpFault> {
        if cancel.is_cancelled() {
            return Err(McpFault::cancelled(format!(
                "{}: cancelled before `{method}` was sent",
                self.doc.server_id
            )));
        }
        self.next_id += 1;
        let id = self.next_id;
        let request = json!({
            "jsonrpc": "2.0",
            "id": id,
            "method": method,
            "params": params,
        });
        self.requests += 1;
        let deadline = self.deadline();
        let messages = self.wire.exchange(&request, deadline, cancel)?;
        let mut reply: Option<Value> = None;
        let mut refusals: Vec<(Value, String)> = Vec::new();
        for message in messages {
            let message_id = message.get("id").cloned().unwrap_or(Value::Null);
            let has_method = message.get("method").and_then(Value::as_str).is_some();
            if has_method {
                let name = message
                    .get("method")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string();
                if message_id.is_null() {
                    // A notification. `tools/list_changed` and friends are invalidation signals
                    // and nothing else: the catalog is rebuilt by the next turn, never mutated
                    // underneath a call that is already running.
                    if name.starts_with("notifications/") && name.ends_with("_changed") {
                        self.invalidated = true;
                    }
                    continue;
                }
                // A server asking *this* client to do something. v1 implements none of these and
                // must say so rather than look like an empty answer.
                let refusal = format!(
                    "{name} is not implemented by this client: it advertises no sampling, roots \
                     or completions capability, and a reverse request is never executed"
                );
                self.reverse_refusals.push(name.clone());
                refusals.push((message_id, refusal));
                continue;
            }
            if message_id.as_u64() == Some(id) {
                reply = Some(message);
            }
        }
        for (message_id, reason) in refusals {
            // `-32601` is "method not found", which is what "unsupported" means on this wire.
            let _ = self.wire.send(&json!({
                "jsonrpc": "2.0",
                "id": message_id,
                "error": {"code": -32601, "message": reason},
            }));
        }
        let Some(reply) = reply else {
            return Err(McpFault::external(format!(
                "{}: the server answered no reply to `{method}`",
                self.doc.server_id
            )));
        };
        if let Some(error) = reply.get("error") {
            let code = error.get("code").and_then(Value::as_i64);
            let message = error
                .get("message")
                .and_then(Value::as_str)
                .unwrap_or("no message")
                .to_string();
            return Err(McpFault {
                class: ErrorClass::ExternalError,
                reason: format!("{}: `{method}` failed: {message}", self.doc.server_id),
                code,
            });
        }
        Ok(reply.get("result").cloned().unwrap_or(Value::Null))
    }

    /// `ping`, which the harness uses as "the connection is still the connection it was".
    pub fn ping(&mut self, cancel: &CancelToken) -> Result<(), McpFault> {
        self.request("ping", json!({}), cancel).map(|_| ())
    }

    /// Every tool the server lists, across cursor pages, cut at `maxTools`.
    ///
    /// A page that repeats a cursor stops the walk instead of looping: a server bug must not
    /// become a hang.
    pub fn list_tools(
        &mut self,
        cancel: &CancelToken,
    ) -> Result<(Vec<McpToolInfo>, Vec<String>, bool), McpFault> {
        let mut tools: Vec<McpToolInfo> = Vec::new();
        let mut problems: Vec<String> = Vec::new();
        let mut seen_cursors: Vec<String> = Vec::new();
        let mut cursor: Option<String> = None;
        let mut cut = false;
        loop {
            let params = match &cursor {
                Some(cursor) => json!({"cursor": cursor}),
                None => json!({}),
            };
            let reply = self.request("tools/list", params, cancel)?;
            for entry in reply
                .get("tools")
                .and_then(Value::as_array)
                .cloned()
                .unwrap_or_default()
            {
                let Some(name) = entry.get("name").and_then(Value::as_str) else {
                    problems.push(format!(
                        "{}: a tool entry carries no `name`, so it cannot be offered",
                        self.doc.server_id
                    ));
                    continue;
                };
                if !self.doc.tool_filter.allows(name) {
                    continue;
                }
                if name.contains(':') || name.contains('/') {
                    // `:` separates the server from the tool and `/` marks a capability-group
                    // tool; a server name carrying either would make two different tools
                    // indistinguishable.
                    problems.push(format!(
                        "{}: the tool name {name:?} contains `:` or `/`, which this build \
                         reserves for addressing; the tool is not offered",
                        self.doc.server_id
                    ));
                    continue;
                }
                if tools.iter().any(|other| other.name == name) {
                    problems.push(format!(
                        "{}: two tools are called {name:?}; only the first is offered",
                        self.doc.server_id
                    ));
                    continue;
                }
                if tools.len() >= self.doc.limits.max_tools {
                    cut = true;
                    continue;
                }
                let annotations = entry.get("annotations").cloned().unwrap_or(Value::Null);
                tools.push(McpToolInfo {
                    name: name.to_string(),
                    title: annotations
                        .get("title")
                        .and_then(Value::as_str)
                        .map(str::to_string),
                    description: entry
                        .get("description")
                        .and_then(Value::as_str)
                        .unwrap_or_default()
                        .to_string(),
                    input_schema: entry
                        .get("inputSchema")
                        .cloned()
                        .unwrap_or_else(|| json!({"type": "object"})),
                    // Only an explicit `true` is read-only. A missing hint, or both hints
                    // missing, is a mutation — "not declared" is not "harmless".
                    read_only: annotations
                        .get("readOnlyHint")
                        .and_then(Value::as_bool)
                        .unwrap_or(false),
                    destructive: annotations
                        .get("destructiveHint")
                        .and_then(Value::as_bool)
                        .unwrap_or(false),
                });
            }
            let next = reply
                .get("nextCursor")
                .and_then(Value::as_str)
                .map(str::to_string)
                .filter(|cursor| !cursor.is_empty());
            match next {
                None => break,
                Some(next) => {
                    if seen_cursors.contains(&next) {
                        problems.push(format!(
                            "{}: the tools/list cursor {next:?} repeated, so the walk stopped \
                             there",
                            self.doc.server_id
                        ));
                        break;
                    }
                    if tools.len() >= self.doc.limits.max_tools {
                        cut = true;
                        break;
                    }
                    seen_cursors.push(next.clone());
                    cursor = Some(next);
                }
            }
        }
        Ok((tools, problems, cut))
    }

    /// `tools/call`. The result object is returned whole: `content`, `isError` and anything else
    /// the server said, because the answer has to be the server's, not this client's summary.
    pub fn call_tool(
        &mut self,
        name: &str,
        arguments: Value,
        cancel: &CancelToken,
    ) -> Result<Value, McpFault> {
        self.request(
            "tools/call",
            json!({"name": name, "arguments": arguments}),
            cancel,
        )
    }

    /// `resources/list`, across cursor pages.
    pub fn list_resources(&mut self, cancel: &CancelToken) -> Result<Vec<Value>, McpFault> {
        self.paged("resources/list", "resources", cancel)
    }

    /// `resources/templates/list`.
    pub fn list_resource_templates(
        &mut self,
        cancel: &CancelToken,
    ) -> Result<Vec<Value>, McpFault> {
        self.paged("resources/templates/list", "resourceTemplates", cancel)
    }

    /// `resources/read` for one URI.
    pub fn read_resource(&mut self, uri: &str, cancel: &CancelToken) -> Result<Value, McpFault> {
        self.request("resources/read", json!({"uri": uri}), cancel)
    }

    /// `prompts/list`.
    pub fn list_prompts(&mut self, cancel: &CancelToken) -> Result<Vec<Value>, McpFault> {
        self.paged("prompts/list", "prompts", cancel)
    }

    /// `prompts/get` for one prompt.
    pub fn get_prompt(
        &mut self,
        name: &str,
        arguments: Value,
        cancel: &CancelToken,
    ) -> Result<Value, McpFault> {
        self.request(
            "prompts/get",
            json!({"name": name, "arguments": arguments}),
            cancel,
        )
    }

    fn paged(
        &mut self,
        method: &str,
        key: &str,
        cancel: &CancelToken,
    ) -> Result<Vec<Value>, McpFault> {
        let mut items: Vec<Value> = Vec::new();
        let mut seen_cursors: Vec<String> = Vec::new();
        let mut cursor: Option<String> = None;
        loop {
            let params = match &cursor {
                Some(cursor) => json!({"cursor": cursor}),
                None => json!({}),
            };
            let reply = self.request(method, params, cancel)?;
            items.extend(
                reply
                    .get(key)
                    .and_then(Value::as_array)
                    .cloned()
                    .unwrap_or_default(),
            );
            let next = reply
                .get("nextCursor")
                .and_then(Value::as_str)
                .map(str::to_string)
                .filter(|cursor| !cursor.is_empty());
            match next {
                None => break,
                Some(next) => {
                    if seen_cursors.contains(&next) || items.len() > 4_096 {
                        break;
                    }
                    seen_cursors.push(next.clone());
                    cursor = Some(next);
                }
            }
        }
        Ok(items)
    }
}
