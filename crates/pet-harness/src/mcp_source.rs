//! Where the declared MCP servers are assembled for one process, once — and where an OAuth
//! authorization is handed from the process that printed the URL to the one that received it.
//!
//! The client and its protocol live in `pet_tools::mcp`; this module is the harness's half:
//! it reads the declaration the host handed over (`PET_HARNESS_HOST_TOOLS`), keeps the one
//! `McpServers` the process owns, and answers the question a page or a CLI asks — "which servers
//! are there and what did talking to them cost?".
//!
//! Why one instance per process rather than one per tool table:
//!
//! * **A connection is expensive and long-lived.** A `stdio` server is a process; rebuilding the
//!   table (which happens on every configuration change, and on every `runtime.describe`) must
//!   reuse the connection, not start another one.
//! * **The state row is what the user sees.** `mcp_state()` answers from the same instance the
//!   turn's tool table came from, so the page cannot show a server the turn never contacted.
//! * **A server that fails stays visible.** The row is `error`/`degraded` with the reason, and
//!   the next rebuild tries again — with a declared deadline, so a hanging server delays
//!   assembly by its own bound rather than indefinitely.
//!
//! The second half of the module is the authorization hand-off. An OAuth code exchange needs
//! three things that exist only between "print the URL" and "the browser came back": the `state`
//! this build issued, the PKCE verifier it committed to, and the client it registered. Keeping
//! them in the process that printed the URL means the user has to complete the browser round trip
//! *while that process is still alive and its console is still in front of them* — close the
//! terminal and the authorization they granted is unreachable, and the only offered remedy is
//! "run authorize again". So `begin` writes them to a file next to the token file (`0600`, or an
//! ACL narrowed to this account on Windows) and returns; `complete` is a **different process**
//! that reads that file, checks the `state` and its age, exchanges the code, writes the token
//! file, and only then deletes the pending file. The verifier is never an argument, never on
//! stdout, and never in a log line — the only copy travels through that file.

use std::fs;
use std::path::{Path, PathBuf};

use pet_tools::mcp::config::HttpSpec;
use pet_tools::mcp::{McpFault, McpServers};
use pet_tools::HostTools;

use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};

/// Reads the declaration and builds the servers it names.
///
/// An absent section is `McpServers::default()` — no server, no `mcp:` tool, and a tool table
/// byte-for-byte what it was before this lane. A declaration this build cannot read produces
/// **no** servers plus one problem, never a server that always fails.
pub fn from_declaration(host_tools: &HostTools) -> McpServers {
    McpServers::from_host_tools(host_tools)
}

/// The rows a page shows: one per declared server, plus the declaration's own problems.
///
/// Every row carries `observedAt`, because a status without a time is a claim about now that was
/// measured at some unknown moment before.
pub fn state_json(servers: &McpServers) -> Value {
    servers.states_json()
}

fn fault(message: impl Into<String>) -> McpFault {
    McpFault::external(format!("OAuth: {}", message.into()))
}

/// How long an issued `state` may be redeemed.
///
/// Ten minutes is the length of a login: long enough for a slow consent screen, short enough that
/// a pending verifier left on a laptop is not a standing invitation.
pub const PENDING_TTL_MILLIS: u64 = 10 * 60 * 1000;

/// The file this build keeps the issued `state` and PKCE verifier in until the code comes back.
///
/// It sits beside the token file — the same directory the user already accepted as the place this
/// credential lives — and is named after it, so two servers never share one pending exchange.
pub fn pending_path(token_file: &Path) -> PathBuf {
    let mut name = token_file
        .file_name()
        .map(|name| name.to_os_string())
        .unwrap_or_default();
    name.push(".pending");
    token_file.with_file_name(name)
}

/// What one `authorize` process leaves behind for the `callback` process.
#[derive(Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
struct Pending {
    version: u32,
    resource: String,
    token_endpoint: String,
    client_id: String,
    redirect_uri: String,
    scope: Option<String>,
    state: String,
    code_verifier: String,
    created_at_millis: u64,
}

/// The URL to show the user, and where the exchange is parked until they come back.
pub struct Begun {
    pub url: String,
    pub state: String,
    pub pending_path: PathBuf,
}

fn now_millis() -> u64 {
    pet_kernel::time::now_epoch_millis() as u64
}

fn random_bytes() -> Result<[u8; 32], McpFault> {
    let mut bytes = [0u8; 32];
    getrandom::getrandom(&mut bytes).map_err(|_| fault("secure randomness unavailable"))?;
    Ok(bytes)
}

fn base64url(bytes: &[u8]) -> String {
    pet_kernel::base64::encode(bytes)
        .trim_end_matches('=')
        .replace('+', "-")
        .replace('/', "_")
}

/// Discovers the authorization server, issues a `state` and a PKCE verifier, and parks them.
///
/// Discovery is the same code the in-process flow used (`pet_tools::mcp::oauth::discover`): the
/// issuer and resource identity checks, the loopback/HTTPS rule and the "advertises S256" check
/// are not re-implemented here. What this function adds is only *where the verifier lives*.
pub fn begin(spec: &HttpSpec) -> Result<Begun, McpFault> {
    let oauth = spec
        .oauth
        .clone()
        .ok_or_else(|| fault("no preregistered client configured"))?;
    let discovery = pet_tools::mcp::oauth::discover(&spec.url)?;
    let verifier = base64url(&random_bytes()?);
    let state = base64url(&random_bytes()?);
    let challenge = base64url(&Sha256::digest(verifier.as_bytes()));
    let mut url = pet_tools::mcp::oauth::validate_url(&discovery.authorization_endpoint)?;
    url.query_pairs_mut().extend_pairs([
        ("response_type", "code"),
        ("client_id", oauth.client_id.as_str()),
        ("redirect_uri", oauth.redirect_uri.as_str()),
        ("resource", discovery.resource.as_str()),
        ("code_challenge_method", "S256"),
        ("code_challenge", challenge.as_str()),
        ("state", state.as_str()),
    ]);
    if let Some(scope) = &discovery.scope {
        url.query_pairs_mut().append_pair("scope", scope);
    }
    let pending = Pending {
        version: 1,
        resource: discovery.resource,
        token_endpoint: discovery.token_endpoint,
        client_id: oauth.client_id.clone(),
        redirect_uri: oauth.redirect_uri.clone(),
        scope: discovery.scope,
        state: state.clone(),
        code_verifier: verifier,
        created_at_millis: now_millis(),
    };
    let path = pending_path(&oauth.token_file);
    write_pending(&path, &pending)?;
    Ok(Begun {
        url: url.to_string(),
        state,
        pending_path: path,
    })
}

/// Redeems a callback URL against the pending exchange and writes the token file.
///
/// Returns the token file's path only after it is on disk. A write that fails is an error, not a
/// success with a broken file behind it; the pending exchange is kept in that case so the user
/// can fix the path and run the callback again without going back to the browser.
pub fn complete(spec: &HttpSpec, callback: &str) -> Result<PathBuf, McpFault> {
    let oauth = spec
        .oauth
        .clone()
        .ok_or_else(|| fault("no preregistered client configured"))?;
    if callback.trim().is_empty() {
        return Err(fault(
            "no callback URL was read; paste the URL the browser came back to",
        ));
    }
    let path = pending_path(&oauth.token_file);
    let pending = read_pending(&path)?;
    let callback = pet_tools::mcp::oauth::validate_url(callback.trim())?;
    let redirect = pet_tools::mcp::oauth::validate_url(&pending.redirect_uri)?;
    if callback.origin() != redirect.origin() || callback.path() != redirect.path() {
        return Err(fault("callback redirect URI mismatch"));
    }
    let pairs: Vec<_> = callback.query_pairs().collect();
    let one = |name: &str| -> Result<String, McpFault> {
        let values: Vec<_> = pairs.iter().filter(|(key, _)| key == name).collect();
        if values.len() != 1 {
            return Err(fault("callback missing or duplicate parameter"));
        }
        Ok(values[0].1.to_string())
    };
    if one("state")? != pending.state {
        return Err(fault(
            "callback state mismatch; the pending authorization was kept for a correct callback",
        ));
    }
    if pairs.iter().any(|(key, _)| key == "error") {
        return Err(fault("authorization denied"));
    }
    let code = one("code")?;
    let tokens = pet_tools::mcp::oauth::request_token(
        &pending.token_endpoint,
        &pending.resource,
        &pending.client_id,
        &[
            ("grant_type", "authorization_code"),
            ("code", &code),
            ("redirect_uri", &pending.redirect_uri),
            ("code_verifier", &pending.code_verifier),
        ],
        None,
    )?;
    pet_tools::mcp::oauth::save(&oauth.token_file, &tokens)?;
    match fs::remove_file(&path) {
        Ok(()) => {}
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
        Err(_) => {
            return Err(fault(
                "token file was written but the pending authorization could not be deleted",
            ));
        }
    }
    Ok(oauth.token_file.clone())
}

/// Drops a pending exchange, if there is one. `clear` means "this credential is gone".
pub fn remove_pending(spec: &HttpSpec) -> Result<(), McpFault> {
    let Some(oauth) = spec.oauth.as_ref() else {
        return Ok(());
    };
    drop_pending(&pending_path(&oauth.token_file))
}

fn drop_pending(path: &Path) -> Result<(), McpFault> {
    match fs::remove_file(path) {
        Ok(()) => Ok(()),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(()),
        Err(_) => Err(fault("pending authorization could not be deleted")),
    }
}

fn read_pending(path: &Path) -> Result<Pending, McpFault> {
    pet_tools::mcp::oauth::check_path(path)?;
    let bytes = match fs::read(path) {
        Ok(bytes) => bytes,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
            return Err(fault(
                "no pending authorization; run `pet-harness mcp authorize --server <id>` first",
            ));
        }
        Err(_) => return Err(fault("pending authorization cannot be read")),
    };
    let pending: Pending =
        serde_json::from_slice(&bytes).map_err(|_| fault("pending authorization is unreadable"))?;
    if pending.version != 1 {
        return Err(fault(
            "pending authorization was written by another version",
        ));
    }
    let age = now_millis().saturating_sub(pending.created_at_millis);
    if age > PENDING_TTL_MILLIS {
        drop_pending(path)?;
        return Err(fault(format!(
            "pending authorization expired {}s ago; run `mcp authorize` again",
            age / 1000
        )));
    }
    Ok(pending)
}

fn write_pending(path: &Path, pending: &Pending) -> Result<(), McpFault> {
    pet_tools::mcp::oauth::check_path(path)?;
    let bytes = serde_json::to_vec(pending)
        .map_err(|_| fault("pending authorization could not be serialized"))?;
    // Written beside the target and renamed onto it: a callback that reads the file while
    // `authorize` is still writing would otherwise see half a verifier.
    let mut temporary = path
        .file_name()
        .map(|name| name.to_os_string())
        .unwrap_or_default();
    temporary.push(format!(".{}.tmp", std::process::id()));
    let temporary = path.with_file_name(temporary);
    pet_tools::mcp::oauth::write_private(&temporary, &bytes, "pending authorization")?;
    fs::rename(&temporary, path).map_err(|_| {
        drop_pending(&temporary).ok();
        fault("pending authorization could not be stored")
    })
}
