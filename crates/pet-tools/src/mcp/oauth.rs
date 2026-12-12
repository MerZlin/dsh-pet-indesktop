use std::fs::{self, OpenOptions};
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::time::Duration;

use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use base64::Engine;
use reqwest::blocking::Client;
use reqwest::Url;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};

use super::client::McpFault;
use super::config::{HttpSpec, OAuthSpec};

fn fault(message: &str) -> McpFault {
    McpFault::external(format!("OAuth: {message}"))
}

pub fn validate_url(value: &str) -> Result<Url, McpFault> {
    let url = Url::parse(value).map_err(|_| fault("invalid endpoint URL"))?;
    if !url.username().is_empty()
        || url.password().is_some()
        || url.fragment().is_some()
        || !(url.scheme() == "https"
            || (url.scheme() == "http"
                && matches!(url.host_str(), Some("localhost" | "127.0.0.1" | "[::1]"))))
    {
        return Err(fault(
            "HTTPS is required except on loopback; user-info and fragments are forbidden",
        ));
    }
    Ok(url)
}

fn client() -> Result<Client, McpFault> {
    Client::builder()
        .timeout(Duration::from_secs(10))
        .redirect(reqwest::redirect::Policy::none())
        .build()
        .map_err(|_| fault("HTTP client could not be created"))
}

fn json_response(response: reqwest::blocking::Response) -> Result<Value, McpFault> {
    let status = response.status();
    if !status.is_success() {
        return Err(fault(&format!(
            "endpoint answered HTTP {}",
            status.as_u16()
        )));
    }
    let mut bytes = Vec::new();
    response
        .take(262145)
        .read_to_end(&mut bytes)
        .map_err(|_| fault("response read failed"))?;
    if bytes.len() > 262144 {
        return Err(fault("response exceeds size limit"));
    }
    serde_json::from_slice(&bytes).map_err(|_| fault("invalid JSON response"))
}

fn get_json(client: &Client, url: &str) -> Result<Value, McpFault> {
    validate_url(url)?;
    json_response(
        client
            .get(url)
            .send()
            .map_err(|_| fault("metadata request failed"))?,
    )
}

fn parameter(header: &str, name: &str) -> Option<String> {
    let bytes = header.as_bytes();
    let mut index = 0;
    while index < bytes.len() {
        while index < bytes.len() && !(bytes[index].is_ascii_alphanumeric() || bytes[index] == b'_')
        {
            index += 1;
        }
        let start = index;
        while index < bytes.len() && (bytes[index].is_ascii_alphanumeric() || bytes[index] == b'_')
        {
            index += 1;
        }
        let key = &header[start..index];
        while index < bytes.len() && bytes[index].is_ascii_whitespace() {
            index += 1;
        }
        if bytes.get(index) != Some(&b'=') {
            continue;
        }
        index += 1;
        while index < bytes.len() && bytes[index].is_ascii_whitespace() {
            index += 1;
        }
        let mut value = String::new();
        if bytes.get(index) == Some(&b'"') {
            index += 1;
            while index < bytes.len() && bytes[index] != b'"' {
                if bytes[index] == b'\\' {
                    index += 1;
                }
                if index < bytes.len() {
                    value.push(bytes[index] as char);
                    index += 1;
                }
            }
            index += usize::from(index < bytes.len());
        } else {
            let start = index;
            while index < bytes.len() && bytes[index] != b',' && !bytes[index].is_ascii_whitespace()
            {
                index += 1;
            }
            value.push_str(&header[start..index]);
        }
        if key.eq_ignore_ascii_case(name) {
            return Some(value);
        }
    }
    None
}

#[derive(Clone, Debug)]
pub struct Discovery {
    pub resource: String,
    pub issuer: String,
    pub authorization_endpoint: String,
    pub token_endpoint: String,
    pub scope: Option<String>,
}

pub fn discover(resource: &str) -> Result<Discovery, McpFault> {
    let url = validate_url(resource)?;
    if url.query().is_some() {
        return Err(fault("resource URL must not contain a query"));
    }
    let client = client()?;
    let response = client
        .get(url.clone())
        .send()
        .map_err(|_| fault("resource discovery failed"))?;
    let headers: Vec<String> = response
        .headers()
        .get_all("www-authenticate")
        .iter()
        .filter_map(|value| value.to_str().ok().map(str::to_string))
        .collect();
    discover_with_headers(resource, &headers)
}

pub fn discover_with_headers(resource: &str, headers: &[String]) -> Result<Discovery, McpFault> {
    let url = validate_url(resource)?;
    if url.query().is_some() {
        return Err(fault("resource URL must not contain a query"));
    }
    let client = client()?;
    let challenge = headers
        .iter()
        .filter(|header| header.to_ascii_lowercase().contains("bearer"));
    let advertised = challenge
        .clone()
        .find_map(|header| parameter(header, "resource_metadata"));
    let challenged_scope = challenge
        .clone()
        .find_map(|header| parameter(header, "scope"));
    let origin = url.origin().ascii_serialization();
    let path = url.path().trim_end_matches('/');
    let candidates = advertised.map(|value| vec![value]).unwrap_or_else(|| {
        let mut urls = vec![format!(
            "{origin}/.well-known/oauth-protected-resource{path}"
        )];
        let root = format!("{origin}/.well-known/oauth-protected-resource");
        if !urls.contains(&root) {
            urls.push(root);
        }
        urls
    });
    let mut protected = None;
    for candidate in candidates {
        if let Ok(value) = get_json(&client, &candidate) {
            protected = Some(value);
            break;
        }
    }
    let protected = protected.ok_or_else(|| fault("protected-resource metadata unavailable"))?;
    let declared_resource = protected["resource"]
        .as_str()
        .ok_or_else(|| fault("metadata lacks resource"))?;
    if validate_url(declared_resource)? != url {
        return Err(fault("protected-resource identity mismatch"));
    }
    let issuer = protected["authorization_servers"]
        .as_array()
        .and_then(|values| values.first())
        .and_then(Value::as_str)
        .ok_or_else(|| fault("metadata lacks authorization server"))?;
    let issuer_url = validate_url(issuer)?;
    if issuer_url.query().is_some() {
        return Err(fault("issuer must not contain a query"));
    }
    let origin = issuer_url.origin().ascii_serialization();
    let path = issuer_url.path().trim_end_matches('/');
    let mut candidates = vec![
        format!("{origin}/.well-known/oauth-authorization-server{path}"),
        format!("{origin}/.well-known/openid-configuration{path}"),
    ];
    if !path.is_empty() {
        candidates.push(format!("{origin}{path}/.well-known/openid-configuration"));
    }
    let mut metadata = None;
    for candidate in candidates {
        if let Ok(value) = get_json(&client, &candidate) {
            metadata = Some(value);
            break;
        }
    }
    let metadata = metadata.ok_or_else(|| fault("authorization-server metadata unavailable"))?;
    if metadata["issuer"].as_str() != Some(issuer) {
        return Err(fault("issuer identity mismatch"));
    }
    if !metadata["code_challenge_methods_supported"]
        .as_array()
        .is_some_and(|methods| methods.iter().any(|method| method == "S256"))
    {
        return Err(fault("authorization server does not advertise PKCE S256"));
    }
    let endpoint = |key: &str| -> Result<String, McpFault> {
        let value = metadata[key]
            .as_str()
            .ok_or_else(|| fault("metadata lacks endpoint"))?;
        validate_url(value)?;
        Ok(value.to_string())
    };
    let scope = challenged_scope.or_else(|| {
        protected["scopes_supported"].as_array().map(|values| {
            values
                .iter()
                .filter_map(Value::as_str)
                .collect::<Vec<_>>()
                .join(" ")
        })
    });
    Ok(Discovery {
        resource: url.to_string(),
        issuer: issuer.to_string(),
        authorization_endpoint: endpoint("authorization_endpoint")?,
        token_endpoint: endpoint("token_endpoint")?,
        scope,
    })
}

pub struct Authorization {
    pub url: String,
    discovery: Discovery,
    spec: OAuthSpec,
    verifier: String,
    state: String,
}

fn random() -> Result<String, McpFault> {
    let mut bytes = [0u8; 32];
    getrandom::getrandom(&mut bytes).map_err(|_| fault("secure randomness unavailable"))?;
    Ok(URL_SAFE_NO_PAD.encode(bytes))
}

impl Authorization {
    pub fn begin(spec: &HttpSpec) -> Result<Self, McpFault> {
        let oauth = spec
            .oauth
            .clone()
            .ok_or_else(|| fault("no preregistered client configured"))?;
        let discovery = discover(&spec.url)?;
        let verifier = random()?;
        let state = random()?;
        let mut url = validate_url(&discovery.authorization_endpoint)?;
        url.query_pairs_mut().extend_pairs([
            ("response_type", "code"),
            ("client_id", &oauth.client_id),
            ("redirect_uri", &oauth.redirect_uri),
            ("resource", &discovery.resource),
            ("code_challenge_method", "S256"),
            (
                "code_challenge",
                &URL_SAFE_NO_PAD.encode(Sha256::digest(verifier.as_bytes())),
            ),
            ("state", &state),
        ]);
        if let Some(scope) = &discovery.scope {
            url.query_pairs_mut().append_pair("scope", scope);
        }
        Ok(Self {
            url: url.to_string(),
            discovery,
            spec: oauth,
            verifier,
            state,
        })
    }

    pub fn complete(self, callback: &str) -> Result<(), McpFault> {
        let callback = validate_url(callback.trim())?;
        let redirect = validate_url(&self.spec.redirect_uri)?;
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
        if one("state")? != self.state {
            return Err(fault("callback state mismatch"));
        }
        if pairs.iter().any(|(key, _)| key == "error") {
            return Err(fault("authorization denied"));
        }
        let code = one("code")?;
        let token = request_token(
            &self.discovery.token_endpoint,
            &self.discovery.resource,
            &self.spec.client_id,
            &[
                ("grant_type", "authorization_code"),
                ("code", &code),
                ("redirect_uri", &self.spec.redirect_uri),
                ("code_verifier", &self.verifier),
            ],
            None,
        )?;
        save(&self.spec.token_file, &token)
    }
}

#[derive(Clone, Serialize, Deserialize)]
pub struct Tokens {
    pub access_token: String,
    pub refresh_token: Option<String>,
    pub expires_at: Option<u64>,
}

fn now() -> u64 {
    (pet_kernel::time::now_epoch_millis() / 1000) as u64
}

/// Redeems or refreshes a token at one token endpoint, and validates the shape that comes back.
///
/// The one implementation on purpose: the shape check (a Bearer token with a non-empty access
/// token, a bounded body) and the endpoint's own error mapping are security-relevant, and a
/// second copy is a second thing that can drift. `fields` are the grant-specific form fields;
/// `client_id` and `resource` are appended here because every grant carries them.
pub fn request_token(
    token_endpoint: &str,
    resource: &str,
    client_id: &str,
    fields: &[(&str, &str)],
    previous_refresh: Option<&str>,
) -> Result<Tokens, McpFault> {
    let mut fields = fields.to_vec();
    fields.extend([("client_id", client_id), ("resource", resource)]);
    let response = client()?
        .post(token_endpoint)
        .form(&fields)
        .send()
        .map_err(|_| fault("token request failed"))?;
    let value = json_response(response)?;
    if !value["token_type"]
        .as_str()
        .is_some_and(|kind| kind.eq_ignore_ascii_case("bearer"))
    {
        return Err(fault("token endpoint did not return Bearer token"));
    }
    let access_token = value["access_token"]
        .as_str()
        .filter(|value| !value.is_empty())
        .ok_or_else(|| fault("token endpoint lacks access token"))?
        .to_string();
    let refresh_token = value["refresh_token"]
        .as_str()
        .map(str::to_string)
        .or_else(|| previous_refresh.map(str::to_string));
    Ok(Tokens {
        access_token,
        refresh_token,
        expires_at: value["expires_in"]
            .as_u64()
            .map(|seconds| now().saturating_add(seconds)),
    })
}

/// The rules a credential file obeys: absolute, not a symlink, and inside this account's profile.
pub fn check_path(path: &Path) -> Result<(), McpFault> {
    if !path.is_absolute() {
        return Err(fault("token file path must be absolute"));
    }
    if fs::symlink_metadata(path).is_ok_and(|metadata| metadata.file_type().is_symlink()) {
        return Err(fault("token file must not be a symlink"));
    }
    #[cfg(windows)]
    {
        let profile = std::env::var_os("USERPROFILE")
            .map(PathBuf::from)
            .ok_or_else(|| fault("USERPROFILE unavailable"))?;
        let parent = path
            .parent()
            .ok_or_else(|| fault("token file requires parent"))?
            .canonicalize()
            .map_err(|_| fault("token parent unavailable"))?;
        let profile = profile
            .canonicalize()
            .map_err(|_| fault("profile unavailable"))?;
        if !parent.starts_with(profile) {
            return Err(fault(
                "Windows token file must be inside the current user profile",
            ));
        }
    }
    Ok(())
}

/// Writes `bytes` to `path` readable by this account only, or fails naming what it was writing.
///
/// Public because the harness's `mcp authorize` writes the pending half of an authorization
/// beside the token file, and "which file is a credential file and how its permissions are
/// narrowed" must have exactly one implementation. `what` only shapes the error message.
pub fn write_private(path: &Path, bytes: &[u8], what: &str) -> Result<(), McpFault> {
    let mut options = OpenOptions::new();
    options.write(true).create(true).truncate(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    let mut file = options
        .open(path)
        .map_err(|_| fault(&format!("{what} cannot be written")))?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        file.set_permissions(fs::Permissions::from_mode(0o600))
            .map_err(|_| fault(&format!("{what} permissions could not be restricted")))?;
    }
    #[cfg(windows)]
    {
        let domain =
            std::env::var("USERDOMAIN").map_err(|_| fault("Windows account unavailable"))?;
        let user = std::env::var("USERNAME").map_err(|_| fault("Windows account unavailable"))?;
        let grant = format!("{domain}\\{user}:(F)");
        let reset = std::process::Command::new("icacls.exe")
            .arg(path)
            .arg("/reset")
            .output()
            .map_err(|_| fault(&format!("{what} ACL could not be reset")))?;
        if !reset.status.success() {
            return Err(fault(&format!("{what} ACL could not be reset")));
        }
        let narrowed = std::process::Command::new("icacls.exe")
            .arg(path)
            .args(["/inheritance:r", "/grant:r", &grant])
            .output()
            .map_err(|_| fault(&format!("{what} ACL could not be restricted")))?;
        if !narrowed.status.success() {
            return Err(fault(&format!("{what} ACL could not be restricted")));
        }
    }
    file.write_all(bytes)
        .and_then(|_| file.sync_all())
        .map_err(|_| fault(&format!("{what} write failed")))
}

/// Stores a token set where the session will look for it next time.
pub fn save(path: &Path, tokens: &Tokens) -> Result<(), McpFault> {
    check_path(path)?;
    let bytes = serde_json::to_vec(tokens).map_err(|_| fault("token serialization failed"))?;
    write_private(path, &bytes, "token file")
}

pub struct OAuthSession {
    spec: OAuthSpec,
    resource: String,
}

impl OAuthSession {
    pub fn open(spec: &HttpSpec) -> Result<Option<Self>, McpFault> {
        let Some(oauth) = spec.oauth.clone() else {
            return Ok(None);
        };
        check_path(&oauth.token_file)?;
        Ok(Some(Self {
            spec: oauth,
            resource: spec.url.clone(),
        }))
    }

    fn load(&self) -> Result<Option<Tokens>, McpFault> {
        check_path(&self.spec.token_file)?;
        match fs::read(&self.spec.token_file) {
            Ok(bytes) => serde_json::from_slice(&bytes)
                .map(Some)
                .map_err(|_| fault("invalid token file")),
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(None),
            Err(_) => Err(fault("token file cannot be read")),
        }
    }

    pub fn expired(&self) -> bool {
        self.load()
            .ok()
            .flatten()
            .and_then(|tokens| tokens.expires_at)
            .is_some_and(|expiry| expiry <= now())
    }

    pub fn access_token(&mut self) -> Result<Option<String>, McpFault> {
        let mut tokens = self.load()?;
        if tokens
            .as_ref()
            .and_then(|tokens| tokens.expires_at)
            .is_some_and(|expiry| expiry <= now())
        {
            self.refresh()?;
            tokens = self.load()?;
        }
        Ok(tokens.map(|tokens| tokens.access_token))
    }

    pub fn refresh(&mut self) -> Result<(), McpFault> {
        self.refresh_with_headers(None)
    }

    pub fn refresh_with_headers(&mut self, headers: Option<&[String]>) -> Result<(), McpFault> {
        let refresh = self
            .load()?
            .and_then(|tokens| tokens.refresh_token)
            .ok_or_else(|| fault("authorization required; start authorization"))?;
        let discovery = match headers {
            Some(headers) => discover_with_headers(&self.resource, headers)?,
            None => discover(&self.resource)?,
        };
        let tokens = request_token(
            &discovery.token_endpoint,
            &discovery.resource,
            &self.spec.client_id,
            &[("grant_type", "refresh_token"), ("refresh_token", &refresh)],
            Some(&refresh),
        )?;
        save(&self.spec.token_file, &tokens)
    }

    pub fn authorization_required(&mut self) -> McpFault {
        match discover(&self.resource) {
            Ok(_) => fault("authorization required; start authorization"),
            Err(error) => error,
        }
    }

    pub fn authorization_required_with_headers(&mut self, headers: &[String]) -> McpFault {
        match discover_with_headers(&self.resource, headers) {
            Ok(_) => fault("authorization required; start authorization"),
            Err(error) => error,
        }
    }
}

pub fn clear(spec: &OAuthSpec) -> Result<PathBuf, McpFault> {
    check_path(&spec.token_file)?;
    match fs::remove_file(&spec.token_file) {
        Ok(()) => {}
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
        Err(_) => return Err(fault("token file could not be deleted")),
    }
    Ok(spec.token_file.clone())
}
