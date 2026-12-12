//! The MCP client: connect any third-party server, offer what it declares, never more.
//!
//! The scope is `docs/design/FEIYU-T0-AGENT-DESIGN.md` §15.3 / §16.1 and it is deliberately the
//! **interface** half of an ecosystem: there is no catalogue, no one-click install, no ratings,
//! no hosted relay — a server is something the user declared on their own machine, and this
//! module is how the model may use it.
//!
//! Four properties hold for every server, and each one is a way this feature could go wrong:
//!
//! * **One server's failure is one row.** A server that will not start, will not handshake, or
//!   dies mid-session produces an `error`/`degraded` state row and **nothing else**: the other
//!   servers' tools and every local tool stay exactly as they were (§16.1 judgement ③).
//! * **The tool name is the authority boundary.** A tool from a server is offered as
//!   `mcp:<serverId>:<tool>`; it cannot shadow `fs.write` or pretend to be one. A server tool
//!   whose name carries `:` or `/` is refused, because those characters are how the address is
//!   parsed.
//! * **Declarations are not permissions.** A `readOnlyHint` does not lower the effect class of a
//!   tool that writes; the hint is only trusted in the safe direction (a tool that says it writes
//!   is treated as writing), and every mutating MCP tool is `OnMutation` — it is asked about,
//!   under the same policy and the same execution tier as a local tool.
//! * **Nothing reverse.** No `sampling`, `roots` or `completions` capability is advertised; a
//!   server asking for one is answered `unsupported` and the refusal is recorded.
//!
//! A connection is opened lazily (the first call that needs it) and reused, because a `stdio`
//! server is a process and starting one per call would be a process per tool call. The state row
//! always carries `observedAt`, because a durable "ready" is a claim about the past.

pub mod client;
pub mod config;
pub mod http;
pub mod oauth;
pub mod prompts;
pub mod resources;
pub mod stdio;
pub mod tools;

use serde_json::{json, Value};
use std::sync::Mutex;

use pet_kernel::ports::Tool;
use pet_kernel::CancelToken;

use crate::host::HostTools;

pub use client::{McpClient, McpFault, McpToolInfo, McpWire};
pub use config::{
    parse_documents, Limits, McpServerDoc, StdioSpec, ToolFilter, Transport, MCP_DECLARATION_KEY,
    MCP_PROTOCOL_VERSION, MCP_TOOL_PREFIX,
};
pub use tools::{McpTool, McpToolKind};

/// What a server looked like the last time this process asked it anything.
///
/// `status` is the closed set the design names: `connecting` / `ready` / `degraded` / `disabled`
/// / `error`. `observedAt` is epoch milliseconds; a durable row without it would be a claim about
/// now that was measured at some unknown time before.
#[derive(Clone, Debug)]
pub struct McpServerState {
    pub server_id: String,
    pub label: String,
    pub transport: String,
    pub target: String,
    pub status: &'static str,
    pub observed_at: u64,
    pub reason: Option<String>,
    pub tool_count: usize,
    pub protocol_version: Option<String>,
    pub server_info: Value,
    /// Whether the server declared the resources / prompts capability groups.
    pub resources: bool,
    pub prompts_group: bool,
    pub tools: Vec<String>,
    pub problems: Vec<String>,
    pub reverse_refusals: Vec<String>,
    pub invalidated: bool,
    pub requests: u64,
    /// The credential *names* the declaration asked for. Never a value: an entry says which
    /// variable the helper gets and which variable in this process it comes from, which is what
    /// a person checking "did it get the right token" needs to see.
    pub credentials: Vec<(String, String)>,
}

impl McpServerState {
    fn disabled(doc: &McpServerDoc) -> McpServerState {
        McpServerState {
            server_id: doc.server_id.clone(),
            label: doc.label.clone(),
            transport: doc.transport.kind().to_string(),
            target: doc.transport.described(),
            status: "disabled",
            observed_at: pet_kernel::time::now_epoch_millis() as u64,
            reason: None,
            tool_count: 0,
            protocol_version: None,
            server_info: Value::Null,
            resources: false,
            prompts_group: false,
            tools: Vec::new(),
            problems: Vec::new(),
            reverse_refusals: Vec::new(),
            invalidated: false,
            requests: 0,
            credentials: doc
                .transport
                .credentials()
                .iter()
                .map(|credential| (credential.name.clone(), credential.credential_ref.clone()))
                .collect(),
        }
    }

    pub fn to_json(&self) -> Value {
        json!({
            "serverId": self.server_id,
            "label": self.label,
            "transport": self.transport,
            "target": self.target,
            "status": self.status,
            "observedAt": self.observed_at,
            "reason": self.reason,
            "toolCount": self.tool_count,
            "protocolVersion": self.protocol_version,
            "serverInfo": self.server_info,
            "resources": self.resources,
            "prompts": self.prompts_group,
            "tools": self.tools,
            "problems": self.problems,
            "reverseRefusals": self.reverse_refusals,
            "invalidated": self.invalidated,
            "requests": self.requests,
            "credentials": self
                .credentials
                .iter()
                .map(|(name, reference)| json!({"name": name, "credentialRef": reference}))
                .collect::<Vec<Value>>(),
        })
    }
}

/// One declared server and the connection to it, if one has been made.
pub struct McpServer {
    doc: McpServerDoc,
    connection: Mutex<Option<McpClient>>,
    state: Mutex<McpServerState>,
}

impl McpServer {
    pub fn new(doc: McpServerDoc) -> McpServer {
        let state = McpServerState::disabled(&doc);
        McpServer {
            doc,
            connection: Mutex::new(None),
            state: Mutex::new(state),
        }
    }

    pub fn doc(&self) -> &McpServerDoc {
        &self.doc
    }

    pub fn server_id(&self) -> &str {
        &self.doc.server_id
    }

    pub fn state(&self) -> McpServerState {
        self.state
            .lock()
            .map(|state| state.clone())
            .unwrap_or_else(|_| McpServerState::disabled(&self.doc))
    }

    fn record(&self, status: &'static str, reason: Option<String>) {
        if let Ok(mut state) = self.state.lock() {
            state.status = status;
            state.reason = reason;
            state.observed_at = pet_kernel::time::now_epoch_millis() as u64;
        }
    }

    /// The connection, opening it if there is not one yet.
    ///
    /// The lock is held across the call so two tools from the same server cannot interleave on
    /// one JSON-RPC stream: an MCP session is one conversation, not a pool.
    pub fn with_client<T>(
        &self,
        cancel: &CancelToken,
        operation: impl FnOnce(&mut McpClient) -> Result<T, McpFault>,
    ) -> Result<T, McpFault> {
        if !self.doc.enabled {
            return Err(McpFault::internal(format!(
                "{}: this server is switched off, so nothing was sent",
                self.doc.server_id
            )));
        }
        let mut guard = self.connection.lock().map_err(|_| {
            McpFault::internal(format!(
                "{}: the connection lock was poisoned by an earlier failure",
                self.doc.server_id
            ))
        })?;
        if guard.is_none() {
            self.record("connecting", None);
            match McpClient::connect(self.doc.clone(), cancel) {
                Ok(client) => *guard = Some(client),
                Err(fault) => {
                    self.record("error", Some(fault.reason.clone()));
                    return Err(fault);
                }
            }
        }
        let client = guard.as_mut().expect("a connection was just opened");
        let outcome = operation(client);
        let requests = client.requests();
        let invalidated = client.invalidated();
        let refusals = client.reverse_refusals().to_vec();
        if let Ok(mut state) = self.state.lock() {
            state.requests = requests;
            state.invalidated = invalidated;
            state.reverse_refusals = refusals;
            state.protocol_version = Some(client.protocol_version().to_string());
            state.server_info = client.server_info().clone();
            state.resources = client.declares("resources");
            state.prompts_group = client.declares("prompts");
            state.observed_at = pet_kernel::time::now_epoch_millis() as u64;
            match &outcome {
                Ok(_) => {
                    if state.status != "degraded" {
                        state.status = "ready";
                        state.reason = None;
                    }
                }
                Err(fault) => {
                    state.status = "degraded";
                    state.reason = Some(fault.reason.clone());
                }
            }
        }
        outcome
    }

    /// Opens the connection (if needed) and reads the server's catalogue.
    ///
    /// This is what assembly and `mcp status` both do; the difference is when.
    pub fn discover(&self, cancel: &CancelToken) -> (Vec<McpToolInfo>, Vec<String>, bool) {
        if !self.doc.enabled {
            return (Vec::new(), Vec::new(), false);
        }
        let mut problems: Vec<String> = Vec::new();
        let tools = match self.with_client(cancel, |client| client.list_tools(cancel)) {
            Ok((tools, list_problems, cut)) => {
                problems.extend(list_problems);
                (tools, cut)
            }
            Err(fault) => {
                problems.push(fault.reason);
                (Vec::new(), false)
            }
        };
        let declared = self
            .connection
            .lock()
            .ok()
            .and_then(|guard| {
                guard
                    .as_ref()
                    .map(|client| (client.declares("resources"), client.declares("prompts")))
            })
            .unwrap_or((false, false));
        if let Ok(mut state) = self.state.lock() {
            state.tool_count = tools.0.len();
            state.tools = tools.0.iter().map(|tool| tool.name.clone()).collect();
            state.problems = problems.clone();
            state.resources = declared.0;
            state.prompts_group = declared.1;
            if !problems.is_empty() && state.status == "ready" {
                state.status = "degraded";
                state.reason = Some(problems[0].clone());
            }
        }
        (tools.0, problems, tools.1)
    }

    /// Whether a `notifications/*` signal said this server's catalogue changed.
    pub fn invalidated(&self) -> bool {
        self.connection
            .lock()
            .ok()
            .and_then(|guard| guard.as_ref().map(|client| client.invalidated()))
            .unwrap_or(false)
    }

    /// Whether this server declared the resources / prompts capability group.
    pub fn declares(&self, group: &str) -> bool {
        self.connection
            .lock()
            .ok()
            .and_then(|guard| guard.as_ref().map(|client| client.declares(group)))
            .unwrap_or(false)
    }
}

/// Every server the declaration named, plus one problem per entry it could not read.
///
/// `Clone` shares the connections: two clones are two handles on the same servers, which is what
/// a wiring layer needs (the registry gets one, the state surface keeps another).
#[derive(Clone, Default)]
pub struct McpServers {
    servers: Vec<std::sync::Arc<McpServer>>,
    problems: Vec<String>,
}

impl McpServers {
    pub fn from_documents(docs: Vec<McpServerDoc>, problems: Vec<String>) -> McpServers {
        McpServers {
            servers: docs
                .into_iter()
                .map(|doc| std::sync::Arc::new(McpServer::new(doc)))
                .collect(),
            problems,
        }
    }

    /// Reads the declaration and builds the servers it names.
    pub fn from_host_tools(tools: &HostTools) -> McpServers {
        let (docs, mut problems) = parse_documents(tools.mcp.as_ref());
        if let Some(problem) = &tools.mcp_problem {
            problems.insert(0, problem.clone());
        }
        McpServers::from_documents(docs, problems)
    }

    pub fn iter(&self) -> impl Iterator<Item = &std::sync::Arc<McpServer>> {
        self.servers.iter()
    }

    pub fn problems(&self) -> &[String] {
        &self.problems
    }

    pub fn is_empty(&self) -> bool {
        self.servers.is_empty()
    }

    pub fn any_invalidated(&self) -> bool {
        self.servers.iter().any(|server| server.invalidated())
    }

    pub fn states(&self) -> Vec<McpServerState> {
        self.servers.iter().map(|server| server.state()).collect()
    }

    pub fn states_json(&self) -> Value {
        json!({
            "servers": self.states().iter().map(|state| state.to_json()).collect::<Vec<Value>>(),
            "problems": self.problems,
        })
    }

    /// Opens every enabled server and returns the tools they contribute.
    ///
    /// The tools are per server, so one server that fails contributes nothing and takes nothing
    /// with it. The capability-group tools (`resources/list`, `resources/read`,
    /// `resources/templates`, `prompts/list`, `prompts/get`) are added only when the server
    /// declared that group — offering a group the server never claimed would be this client
    /// inventing capability.
    pub fn discover_tools(&self, cancel: &CancelToken) -> Vec<std::sync::Arc<dyn Tool>> {
        let mut registered: Vec<std::sync::Arc<dyn Tool>> = Vec::new();
        for server in &self.servers {
            if !server.doc().enabled {
                continue;
            }
            let (tools, _problems, _cut) = server.discover(cancel);
            for info in tools {
                let name = server.doc().tool_name(&info.name);
                registered.push(std::sync::Arc::new(McpTool::new(
                    std::sync::Arc::clone(server),
                    name,
                    McpToolKind::Tool { info },
                )));
            }
            if server.declares("resources") {
                for (suffix, kind) in [
                    ("resources/list", McpToolKind::ResourceList),
                    ("resources/read", McpToolKind::ResourceRead),
                    ("resources/templates", McpToolKind::ResourceTemplates),
                ] {
                    registered.push(std::sync::Arc::new(McpTool::new(
                        std::sync::Arc::clone(server),
                        server.doc().tool_name(suffix),
                        kind,
                    )));
                }
            }
            if server.declares("prompts") {
                for (suffix, kind) in [
                    ("prompts/list", McpToolKind::PromptList),
                    ("prompts/get", McpToolKind::PromptGet),
                ] {
                    registered.push(std::sync::Arc::new(McpTool::new(
                        std::sync::Arc::clone(server),
                        server.doc().tool_name(suffix),
                        kind,
                    )));
                }
            }
        }
        registered
    }
}

/// The wire for one declaration.
pub(crate) fn transport_for(doc: &McpServerDoc) -> Result<Box<dyn McpWire>, McpFault> {
    match &doc.transport {
        Transport::Stdio(spec) => Ok(Box::new(stdio::StdioWire::open(doc, spec)?)),
        Transport::Http(spec) => Ok(Box::new(http::HttpWire::open(doc, spec)?)),
    }
}

/// The age of a connection in milliseconds, for a state row's `observedAt` arithmetic.
pub fn observed_at() -> u64 {
    pet_kernel::time::now_epoch_millis() as u64
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Instant;

    /// A transport that answers from a script, so the protocol logic can be tested without a
    /// process or a socket.
    pub(crate) struct ScriptedWire {
        pub replies: Vec<Value>,
        pub sent: Vec<Value>,
        pub index: usize,
        pub notifications: Vec<Value>,
    }

    impl McpWire for ScriptedWire {
        fn exchange(
            &mut self,
            request: &Value,
            _deadline: Instant,
            _cancel: &CancelToken,
        ) -> Result<Vec<Value>, McpFault> {
            self.sent.push(request.clone());
            let mut batch = Vec::new();
            if let Some(notification) = self.notifications.pop() {
                batch.push(notification);
            }
            let reply =
                self.replies.get(self.index).cloned().unwrap_or_else(
                    || json!({"jsonrpc": "2.0", "id": request["id"], "result": {}}),
                );
            self.index += 1;
            let id = request.get("id").cloned().unwrap_or(Value::Null);
            let mut reply = reply;
            if let Some(object) = reply.as_object_mut() {
                object.insert("id".to_string(), id);
            }
            batch.push(reply);
            Ok(batch)
        }

        fn send(&mut self, message: &Value) -> Result<(), McpFault> {
            self.sent.push(message.clone());
            Ok(())
        }

        fn describe(&self) -> String {
            "scripted".to_string()
        }
    }

    fn doc() -> McpServerDoc {
        McpServerDoc::parse(&json!({
            "serverId": "demo",
            "transport": {"kind": "stdio", "command": ["x"]},
            "enabled": true,
        }))
        .expect("doc")
    }

    #[test]
    fn the_handshake_advertises_nothing_backwards() {
        let wire = ScriptedWire {
            replies: vec![json!({
                "jsonrpc": "2.0",
                "result": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "demo", "version": "1.2.3"},
                }
            })],
            sent: Vec::new(),
            index: 0,
            notifications: Vec::new(),
        };
        let cancel = CancelToken::new();
        let client = match McpClient::handshake(doc(), Box::new(wire), &cancel) {
            Ok(client) => client,
            Err(fault) => panic!("the handshake should have completed: {}", fault.reason),
        };
        assert_eq!(client.protocol_version(), MCP_PROTOCOL_VERSION);
        // The second message is the `initialized` notification, and the initialize request's
        // capabilities are an empty object: no sampling, no roots, no completions.
        assert_eq!(client.server_capabilities()["tools"], json!({}));
    }

    #[test]
    fn a_version_mismatch_is_refused_not_downgraded() {
        let wire = ScriptedWire {
            replies: vec![json!({
                "jsonrpc": "2.0",
                "result": {"protocolVersion": "2024-11-05", "capabilities": {}}
            })],
            sent: Vec::new(),
            index: 0,
            notifications: Vec::new(),
        };
        let cancel = CancelToken::new();
        let fault = match McpClient::handshake(doc(), Box::new(wire), &cancel) {
            Ok(_) => panic!("a version mismatch must not connect"),
            Err(fault) => fault,
        };
        assert!(fault.reason.contains("2024-11-05"), "{}", fault.reason);
    }
}
