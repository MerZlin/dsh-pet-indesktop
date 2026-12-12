//! What a declared MCP server is: transport, enablement, filter, limits.
//!
//! The declaration is the host's (`pet_tools::HostTools`, one JSON object in
//! `PET_HARNESS_HOST_TOOLS`), and it is read by exactly one parser — [`parse_documents`]. A
//! server the declaration got wrong is **reported** (`problems`), never silently dropped: "the
//! server I configured is not there" and "the declaration is unreadable" are different facts
//! and the UI has to be able to say which one happened.
//!
//! Nothing in this file grants anything. A declaration names a command or a URL, which is the
//! same thing the user typing that command would name — that is the whole authority a server
//! gets from being declared (`docs/design/FEIYU-T0-AGENT-DESIGN.md` §16.1). What a *tool* may do
//! is decided by the tool table and the permission policy, not here.

use std::path::PathBuf;

use serde_json::Value;

/// The protocol revision this build speaks, and the only one it accepts.
///
/// Locked on purpose: `initialize` must not "work anyway" across a version boundary. A server
/// answering another revision is refused with that revision named, because a silently
/// half-working connection is how a tool call becomes "it said it did it".
pub const MCP_PROTOCOL_VERSION: &str = "2025-06-18";

/// Where a server's tools are looked up in the host declaration.
pub const MCP_DECLARATION_KEY: &str = "mcp";

/// Prefix every tool from a server carries, so a third-party tool can never shadow a local one.
pub const MCP_TOOL_PREFIX: &str = "mcp:";

/// The default deadline for one request on a connection.
pub const MCP_DEFAULT_TIMEOUT_MS: u64 = 10_000;

/// The deadline a declaration may ask for at most.
pub const MCP_MAX_TIMEOUT_MS: u64 = 120_000;

/// The deadline a declaration may ask for at least.
pub const MCP_MIN_TIMEOUT_MS: u64 = 100;

/// One answer's ceiling when the declaration does not name one.
pub const MCP_DEFAULT_MAX_OUTPUT_BYTES: u64 = 256 * 1024;

/// The ceiling above which a declaration is refused rather than clipped: an answer this large is
/// not an answer, it is a file transfer nobody asked for.
pub const MCP_MAX_OUTPUT_CEILING: u64 = 8 * 1024 * 1024;

/// How many tools one server may contribute when the declaration does not say.
pub const MCP_DEFAULT_MAX_TOOLS: usize = 64;

/// The most tools one server may contribute at all.
pub const MCP_MAX_TOOLS_CEILING: usize = 512;

/// A credential a declared server needs: **the name only**.
///
/// A declaration never carries the secret. `name` is the variable the helper gets,
/// `credentialRef` is the name of the variable in *this* process whose value is copied across at
/// spawn time — the rule `exec.run` and the document worker already follow. The value lives in
/// this process's memory for as long as it takes to start the child, and never appears in an
/// answer, a state row, a log line or a report.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Credential {
    pub name: String,
    pub credential_ref: String,
}

/// Where the connection goes.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Transport {
    Stdio(StdioSpec),
    Http(HttpSpec),
}

impl Transport {
    pub fn kind(&self) -> &'static str {
        match self {
            Transport::Stdio(_) => "stdio",
            Transport::Http(_) => "http",
        }
    }

    /// What the state row may say about where this connection goes.
    ///
    /// For `stdio` it is the program (never the whole argv: a declaration may pass a token as an
    /// argument, and this string reaches the UI). For `http` it is the URL with any user-info and
    /// query removed.
    pub fn described(&self) -> String {
        match self {
            Transport::Stdio(spec) => spec
                .command
                .first()
                .cloned()
                .unwrap_or_else(|| "<empty command>".to_string()),
            Transport::Http(spec) => redact_url(&spec.url),
        }
    }

    pub fn credentials(&self) -> &[Credential] {
        match self {
            Transport::Stdio(spec) => &spec.env,
            Transport::Http(spec) => &spec.headers,
        }
    }
}

/// A helper process the host declared.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct StdioSpec {
    /// argv, used exactly as written: no shell, no re-splitting, no expansion.
    pub command: Vec<String>,
    pub cwd: Option<PathBuf>,
    /// Variables the helper gets beyond the allow-list — names, never values.
    pub env: Vec<Credential>,
}

/// A Streamable HTTP endpoint the host declared.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct HttpSpec {
    pub url: String,
    pub headers: Vec<Credential>,
    pub oauth: Option<OAuthSpec>,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct OAuthSpec {
    pub client_id: String,
    pub redirect_uri: String,
    pub token_file: PathBuf,
}

/// Which of a server's tools this deployment offers.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct ToolFilter {
    /// Globs (`*`, `?`) that may be offered; empty means every tool.
    pub allow: Vec<String>,
    /// Globs that may not be offered; checked first, so `deny` always wins.
    pub deny: Vec<String>,
}

impl ToolFilter {
    pub fn allows(&self, tool: &str) -> bool {
        if self.deny.iter().any(|pattern| glob_match(pattern, tool)) {
            return false;
        }
        if self.allow.is_empty() {
            return true;
        }
        self.allow.iter().any(|pattern| glob_match(pattern, tool))
    }
}

/// The bounds one connection lives inside.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Limits {
    pub timeout_ms: u64,
    pub max_output_bytes: u64,
    pub max_tools: usize,
}

impl Default for Limits {
    fn default() -> Limits {
        Limits {
            timeout_ms: MCP_DEFAULT_TIMEOUT_MS,
            max_output_bytes: MCP_DEFAULT_MAX_OUTPUT_BYTES,
            max_tools: MCP_DEFAULT_MAX_TOOLS,
        }
    }
}

/// One declared server.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct McpServerDoc {
    /// The addressable name. `[A-Za-z0-9_-]` only, so `mcp:<serverId>:<tool>` unambiguously
    /// names one server and one tool.
    pub server_id: String,
    /// What a person calls it.
    pub label: String,
    pub transport: Transport,
    pub enabled: bool,
    pub tool_filter: ToolFilter,
    pub limits: Limits,
}

impl McpServerDoc {
    /// Whether this server may contribute this tool.
    pub fn allows(&self, tool: &str) -> bool {
        self.enabled && self.tool_filter.allows(tool)
    }

    /// The tool name this server's tool is offered under.
    pub fn tool_name(&self, tool: &str) -> String {
        format!("{MCP_TOOL_PREFIX}{}:{tool}", self.server_id)
    }

    /// Parses one entry of the declaration's `mcp.servers` array.
    pub fn parse(value: &Value) -> Result<McpServerDoc, String> {
        let object = value
            .as_object()
            .ok_or_else(|| "a server entry must be a JSON object".to_string())?;
        for key in object.keys() {
            if ![
                "serverId",
                "label",
                "transport",
                "enabled",
                "toolFilter",
                "limits",
            ]
            .contains(&key.as_str())
            {
                // An unknown key is refused rather than ignored: a declaration that says
                // `enable` and is read as `enabled` would leave a server the user believes is
                // on, off — or the reverse.
                return Err(format!("`{key}` is not a field of an MCP server entry"));
            }
        }
        let server_id = text(object.get("serverId"), "serverId")?;
        if !server_id
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_')
        {
            return Err(format!(
                "serverId {server_id:?} may only use letters, digits, `-` and `_`: the tool name \
                 `mcp:<serverId>:<tool>` has to stay unambiguous"
            ));
        }
        let label = match object.get("label") {
            None | Some(Value::Null) => server_id.clone(),
            Some(value) => text(Some(value), "label")?,
        };
        let transport_value = object
            .get("transport")
            .ok_or_else(|| "`transport` is missing: say `stdio` or `http`".to_string())?;
        let transport = parse_transport(transport_value)?;
        let enabled = match object.get("enabled") {
            None | Some(Value::Null) => false,
            Some(Value::Bool(enabled)) => *enabled,
            Some(other) => {
                return Err(format!(
                    "`enabled` must be true or false, not {}",
                    describe(other)
                ))
            }
        };
        let tool_filter = parse_filter(object.get("toolFilter"))?;
        let limits = parse_limits(object.get("limits"))?;
        Ok(McpServerDoc {
            server_id,
            label,
            transport,
            enabled,
            tool_filter,
            limits,
        })
    }

    /// The state row a UI may show: where it goes, and never a secret.
    pub fn describe_json(&self) -> Value {
        serde_json::json!({
            "serverId": self.server_id,
            "label": self.label,
            "transport": self.transport.kind(),
            "target": self.transport.described(),
            "enabled": self.enabled,
            "toolFilter": {
                "allow": self.tool_filter.allow,
                "deny": self.tool_filter.deny,
            },
            "limits": {
                "timeoutMs": self.limits.timeout_ms,
                "maxOutputBytes": self.limits.max_output_bytes,
                "maxTools": self.limits.max_tools,
            },
            "credentials": self
                .transport
                .credentials()
                .iter()
                .map(|credential| serde_json::json!({
                    "name": credential.name,
                    "credentialRef": credential.credential_ref,
                }))
                .collect::<Vec<Value>>(),
        })
    }
}

fn parse_transport(value: &Value) -> Result<Transport, String> {
    let object = value
        .as_object()
        .ok_or_else(|| "`transport` must be an object with a `kind`".to_string())?;
    let kind = text(object.get("kind"), "transport.kind")?;
    match kind.as_str() {
        "stdio" => {
            for key in object.keys() {
                if !["kind", "command", "cwd", "env"].contains(&key.as_str()) {
                    return Err(format!("`{key}` is not a field of a stdio transport"));
                }
            }
            let command: Vec<String> = object
                .get("command")
                .and_then(Value::as_array)
                .ok_or_else(|| {
                    "a stdio transport needs `command` as an argv array (no shell string)"
                        .to_string()
                })?
                .iter()
                .map(|item| {
                    item.as_str()
                        .map(str::to_string)
                        .ok_or_else(|| "every element of `command` must be a string".to_string())
                })
                .collect::<Result<Vec<String>, String>>()?;
            if command.is_empty() || command.iter().any(|part| part.trim().is_empty()) {
                return Err(
                    "`command` must name a program: an empty argv element is not a command"
                        .to_string(),
                );
            }
            let cwd = match object.get("cwd") {
                None | Some(Value::Null) => None,
                Some(value) => Some(PathBuf::from(text(Some(value), "cwd")?)),
            };
            let env = parse_credentials(object.get("env"), "env")?;
            Ok(Transport::Stdio(StdioSpec { command, cwd, env }))
        }
        "http" => {
            for key in object.keys() {
                if !["kind", "url", "headers", "oauth"].contains(&key.as_str()) {
                    return Err(format!("`{key}` is not a field of an http transport"));
                }
            }
            let url = text(object.get("url"), "transport.url")?;
            let lowered = url.to_ascii_lowercase();
            if !(lowered.starts_with("http://") || lowered.starts_with("https://")) {
                return Err(format!(
                    "transport.url {url:?} must be an http:// or https:// address"
                ));
            }
            let headers = parse_credentials(object.get("headers"), "headers")?;
            let oauth = object
                .get("oauth")
                .map(|value| {
                    let fields = value.as_object().ok_or("oauth must be an object")?;
                    if fields.keys().any(|key| {
                        !["clientId", "redirectUri", "tokenFile"].contains(&key.as_str())
                    }) {
                        return Err("unknown OAuth configuration field".to_string());
                    }
                    let spec = OAuthSpec {
                        client_id: text(fields.get("clientId"), "oauth.clientId")?,
                        redirect_uri: text(fields.get("redirectUri"), "oauth.redirectUri")?,
                        token_file: PathBuf::from(text(
                            fields.get("tokenFile"),
                            "oauth.tokenFile",
                        )?),
                    };
                    super::oauth::validate_url(&spec.redirect_uri).map_err(|fault| fault.reason)?;
                    Ok(spec)
                })
                .transpose()?;
            if oauth.is_some()
                && headers
                    .iter()
                    .any(|header| header.name.eq_ignore_ascii_case("authorization"))
            {
                return Err(
                    "OAuth cannot be combined with an Authorization credential header".to_string(),
                );
            }
            Ok(Transport::Http(HttpSpec {
                url,
                headers,
                oauth,
            }))
        }
        other => Err(format!(
            "transport.kind {other:?} is not one this build speaks (stdio, http)"
        )),
    }
}

fn parse_credentials(value: Option<&Value>, field: &str) -> Result<Vec<Credential>, String> {
    let Some(value) = value else {
        return Ok(Vec::new());
    };
    let array = value
        .as_array()
        .ok_or_else(|| format!("`{field}` must be an array of {{name, credentialRef}} objects"))?;
    let mut credentials = Vec::new();
    for item in array {
        let object = item
            .as_object()
            .ok_or_else(|| format!("each entry of `{field}` must be an object"))?;
        for key in object.keys() {
            if !["name", "credentialRef"].contains(&key.as_str()) {
                // A literal secret in a declaration would be a secret in a log line; the only
                // accepted form is a reference.
                return Err(format!(
                    "`{key}` is not a field of a `{field}` entry: a credential is a name plus a \
                     `credentialRef`, never a value"
                ));
            }
        }
        let name = text(object.get("name"), &format!("{field}.name"))?;
        let credential_ref = text(
            object.get("credentialRef"),
            &format!("{field}.credentialRef"),
        )?;
        if !credentials
            .iter()
            .all(|other: &Credential| other.name != name)
        {
            return Err(format!("`{field}` names {name:?} twice"));
        }
        credentials.push(Credential {
            name,
            credential_ref,
        });
    }
    Ok(credentials)
}

fn parse_filter(value: Option<&Value>) -> Result<ToolFilter, String> {
    let Some(value) = value else {
        return Ok(ToolFilter::default());
    };
    if value.is_null() {
        return Ok(ToolFilter::default());
    }
    let object = value
        .as_object()
        .ok_or_else(|| "`toolFilter` must be an object with `allow` / `deny` arrays".to_string())?;
    for key in object.keys() {
        if !["allow", "deny"].contains(&key.as_str()) {
            return Err(format!("`{key}` is not a field of `toolFilter`"));
        }
    }
    let read = |name: &str| -> Result<Vec<String>, String> {
        let Some(value) = object.get(name) else {
            return Ok(Vec::new());
        };
        value
            .as_array()
            .ok_or_else(|| format!("`toolFilter.{name}` must be an array of globs"))?
            .iter()
            .map(|item| {
                item.as_str()
                    .map(str::to_string)
                    .ok_or_else(|| format!("every element of `toolFilter.{name}` must be a string"))
            })
            .collect()
    };
    Ok(ToolFilter {
        allow: read("allow")?,
        deny: read("deny")?,
    })
}

fn parse_limits(value: Option<&Value>) -> Result<Limits, String> {
    let mut limits = Limits::default();
    let Some(value) = value else {
        return Ok(limits);
    };
    if value.is_null() {
        return Ok(limits);
    }
    let object = value
        .as_object()
        .ok_or_else(|| "`limits` must be an object".to_string())?;
    for key in object.keys() {
        if !["timeoutMs", "maxOutputBytes", "maxTools"].contains(&key.as_str()) {
            return Err(format!("`{key}` is not a field of `limits`"));
        }
    }
    if let Some(item) = object.get("timeoutMs") {
        let value = item.as_u64().ok_or_else(|| {
            "`limits.timeoutMs` must be a whole number of milliseconds".to_string()
        })?;
        if !(MCP_MIN_TIMEOUT_MS..=MCP_MAX_TIMEOUT_MS).contains(&value) {
            return Err(format!(
                "`limits.timeoutMs` {value} is outside {MCP_MIN_TIMEOUT_MS}..={MCP_MAX_TIMEOUT_MS}"
            ));
        }
        limits.timeout_ms = value;
    }
    if let Some(item) = object.get("maxOutputBytes") {
        let value = item
            .as_u64()
            .ok_or_else(|| "`limits.maxOutputBytes` must be a whole number".to_string())?;
        if value == 0 || value > MCP_MAX_OUTPUT_CEILING {
            return Err(format!(
                "`limits.maxOutputBytes` {value} is outside 1..={MCP_MAX_OUTPUT_CEILING}"
            ));
        }
        limits.max_output_bytes = value;
    }
    if let Some(item) = object.get("maxTools") {
        let value = item
            .as_u64()
            .ok_or_else(|| "`limits.maxTools` must be a whole number".to_string())?;
        if value == 0 || value as usize > MCP_MAX_TOOLS_CEILING {
            return Err(format!(
                "`limits.maxTools` {value} is outside 1..={MCP_MAX_TOOLS_CEILING}"
            ));
        }
        limits.max_tools = value as usize;
    }
    Ok(limits)
}

/// Reads the declaration's `mcp` block.
///
/// Returns the servers it could read plus one problem per server it could not — a declaration
/// with one broken entry must not take the others down with it (§16.1: "一个 server 坏了不抹掉
/// 别人的工具").
pub fn parse_documents(value: Option<&Value>) -> (Vec<McpServerDoc>, Vec<String>) {
    let Some(value) = value else {
        return (Vec::new(), Vec::new());
    };
    if !value.is_object() {
        return (
            Vec::new(),
            vec![format!(
                "`{MCP_DECLARATION_KEY}` must be an object with a `servers` array; got {}",
                describe(value)
            )],
        );
    }
    let mut problems = Vec::new();
    for key in value
        .as_object()
        .map(|object| object.keys())
        .into_iter()
        .flatten()
    {
        if !["servers", "problem"].contains(&key.as_str()) {
            problems.push(format!(
                "`{MCP_DECLARATION_KEY}.{key}` is not a field of the MCP declaration"
            ));
        }
    }
    let mut servers: Vec<McpServerDoc> = Vec::new();
    if let Some(servers_value) = value.get("servers") {
        match servers_value.as_array() {
            None => problems.push("`mcp.servers` must be an array".to_string()),
            Some(array) => {
                for (index, entry) in array.iter().enumerate() {
                    match McpServerDoc::parse(entry) {
                        Ok(server) => {
                            if servers
                                .iter()
                                .any(|other| other.server_id == server.server_id)
                            {
                                problems.push(format!(
                                    "two servers are called {:?}: only the first is used, because \
                                     a server id has to address one server",
                                    server.server_id
                                ));
                                continue;
                            }
                            servers.push(server);
                        }
                        Err(reason) => problems.push(format!("servers[{index}]: {reason}")),
                    }
                }
            }
        }
    }
    (servers, problems)
}

fn text(value: Option<&Value>, field: &str) -> Result<String, String> {
    match value {
        Some(Value::String(text)) if !text.trim().is_empty() => Ok(text.trim().to_string()),
        Some(Value::String(_)) => Err(format!("`{field}` must not be empty")),
        Some(other) => Err(format!(
            "`{field}` must be a string, not {}",
            describe(other)
        )),
        None => Err(format!("`{field}` is missing")),
    }
}

fn describe(value: &Value) -> &'static str {
    match value {
        Value::Null => "null",
        Value::Bool(_) => "a boolean",
        Value::Number(_) => "a number",
        Value::String(_) => "a string",
        Value::Array(_) => "an array",
        Value::Object(_) => "an object",
    }
}

/// An address as a UI may show it: no user-info, no query string.
pub fn redact_url(url: &str) -> String {
    let mut text = url.to_string();
    if let Some(scheme_end) = text.find("://") {
        let rest = &text[scheme_end + 3..];
        let authority_end = rest
            .find(['/', '?', '#'])
            .map(|offset| scheme_end + 3 + offset)
            .unwrap_or(text.len());
        if let Some(at) = text[scheme_end + 3..authority_end].rfind('@') {
            let user_info_start = scheme_end + 3;
            text.replace_range(user_info_start..user_info_start + at + 1, "");
        }
    }
    if let Some(query) = text.find('?') {
        text.truncate(query);
    }
    if let Some(fragment) = text.find('#') {
        text.truncate(fragment);
    }
    text
}

/// `*` matches any run of characters, `?` one. Anchored at both ends.
pub fn glob_match(pattern: &str, text: &str) -> bool {
    let pattern: Vec<char> = pattern.chars().collect();
    let text: Vec<char> = text.chars().collect();
    let (mut p, mut t) = (0usize, 0usize);
    let (mut star, mut resume) = (usize::MAX, 0usize);
    while t < text.len() {
        if p < pattern.len() && (pattern[p] == '?' || pattern[p] == text[t]) {
            p += 1;
            t += 1;
        } else if p < pattern.len() && pattern[p] == '*' {
            star = p;
            resume = t;
            p += 1;
        } else if star != usize::MAX {
            p = star + 1;
            resume += 1;
            t = resume;
        } else {
            return false;
        }
    }
    while p < pattern.len() && pattern[p] == '*' {
        p += 1;
    }
    p == pattern.len()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_server_id_with_a_colon_cannot_be_a_tool_prefix() {
        let refused = McpServerDoc::parse(&serde_json::json!({
            "serverId": "a:b",
            "transport": {"kind": "stdio", "command": ["x"]},
        }))
        .unwrap_err();
        assert!(refused.contains("letters, digits"), "{refused}");
    }

    #[test]
    fn a_literal_secret_in_a_declaration_is_refused_by_name() {
        let refused = McpServerDoc::parse(&serde_json::json!({
            "serverId": "s",
            "transport": {"kind": "http", "url": "https://x/y", "headers": [{"name": "Authorization", "value": "Bearer t"}]},
        }))
        .unwrap_err();
        assert!(refused.contains("credentialRef"), "{refused}");
    }

    #[test]
    fn deny_wins_over_allow() {
        let filter = ToolFilter {
            allow: vec!["db.*".to_string()],
            deny: vec!["db.drop".to_string()],
        };
        assert!(filter.allows("db.query"));
        assert!(!filter.allows("db.drop"));
        assert!(!filter.allows("fs.read"));
    }

    #[test]
    fn globs_are_anchored() {
        assert!(glob_match("db.*", "db.query"));
        assert!(!glob_match("db.*", "xdb.query"));
        assert!(glob_match("*", ""));
        assert!(glob_match("a?c", "abc"));
    }

    #[test]
    fn one_broken_entry_does_not_remove_the_others() {
        let (servers, problems) = parse_documents(Some(&serde_json::json!({
            "servers": [
                {"serverId": "good", "transport": {"kind": "stdio", "command": ["x"]}, "enabled": true},
                {"serverId": "bad", "transport": {"kind": "carrier-pigeon"}},
            ]
        })));
        assert_eq!(servers.len(), 1, "{problems:?}");
        assert_eq!(servers[0].server_id, "good");
        assert!(problems[0].contains("servers[1]"), "{problems:?}");
    }

    #[test]
    fn a_url_a_ui_may_show_keeps_no_user_info_and_no_query() {
        assert_eq!(
            redact_url("https://user:pw@example.test/mcp?token=abc#frag"),
            "https://example.test/mcp"
        );
    }
}
