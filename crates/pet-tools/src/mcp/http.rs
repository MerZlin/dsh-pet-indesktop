//! Streamable HTTP: one POST per JSON-RPC message, a JSON or `text/event-stream` answer.
//!
//! What this transport is careful about, and why:
//!
//! * **The session travels.** `initialize` may answer with `Mcp-Session-Id`, and every later
//!   request has to carry it back. Losing it would silently start a second session per call —
//!   a server that keeps state would then answer as if it had never met us.
//! * **Both answer shapes are real.** A server may answer `application/json` with one message or
//!   an array, or `text/event-stream` with one JSON object per `data:` line. Reading only JSON
//!   would turn a perfectly good streaming server into "it answered nothing".
//! * **Bodies are bounded.** The answer is read through the declaration's ceiling, and a body
//!   that hit it is reported as cut rather than parsed as if it were whole.
//! * **An HTTP failure is a failure.** Only its status reaches diagnostics; response bodies
//!   can contain credentials and are never quoted.
//! * **Cancellation is honoured at the exchange boundary.** A blocking HTTP call cannot be
//!   interrupted mid-flight on this platform, so the request carries its own hard timeout; a
//!   cancelled turn never starts the next one, and the fault says which of the two happened.

use std::io::Read;
use std::time::{Duration, Instant};

use serde_json::Value;

use pet_kernel::CancelToken;

use super::client::{McpFault, McpWire};
use super::config::{HttpSpec, McpServerDoc};

pub struct HttpWire {
    server_id: String,
    client: reqwest::blocking::Client,
    url: String,
    headers: Vec<(String, String)>,
    session: Option<String>,
    max_output_bytes: usize,
    protocol_version: Option<String>,
    oauth: Option<super::oauth::OAuthSession>,
}

impl HttpWire {
    pub fn open(doc: &McpServerDoc, spec: &HttpSpec) -> Result<HttpWire, McpFault> {
        let mut headers: Vec<(String, String)> = Vec::new();
        for header in &spec.headers {
            let value = std::env::var(&header.credential_ref).map_err(|_| {
                McpFault::internal(format!(
                    "{}: the declaration needs the credential {:?} for the header {:?} and this \
                     process has no such variable, so the request is not sent with a guess",
                    doc.server_id, header.credential_ref, header.name
                ))
            })?;
            headers.push((header.name.clone(), value));
        }
        let client = reqwest::blocking::Client::builder()
            // The per-request deadline is set on each call; this is the last-resort ceiling for
            // a connection that never answers at all.
            .redirect(reqwest::redirect::Policy::none())
            .timeout(Duration::from_millis(doc.limits.timeout_ms.max(1)))
            .build()
            .map_err(|error| {
                McpFault::internal(format!("{}: no HTTP client: {error}", doc.server_id))
            })?;
        Ok(HttpWire {
            server_id: doc.server_id.clone(),
            client,
            url: spec.url.clone(),
            headers,
            session: None,
            max_output_bytes: doc.limits.max_output_bytes as usize,
            protocol_version: None,
            oauth: super::oauth::OAuthSession::open(spec)?,
        })
    }

    fn post(
        &mut self,
        message: &Value,
        deadline: Instant,
        cancel: &CancelToken,
    ) -> Result<Vec<Value>, McpFault> {
        if cancel.is_cancelled() {
            return Err(McpFault::cancelled(format!(
                "{}: the turn was cancelled before the request was sent",
                self.server_id
            )));
        }
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            return Err(McpFault::timed_out(format!(
                "{}: the deadline passed before the request was sent",
                self.server_id
            )));
        }
        let body = serde_json::to_vec(message)
            .map_err(|error| McpFault::internal(format!("the message is not JSON: {error}")))?;
        let mut refreshed = self.oauth.as_ref().is_some_and(|oauth| oauth.expired());
        let response = loop {
            let mut request = self
                .client
                .post(&self.url)
                .timeout(remaining)
                .header("content-type", "application/json")
                // Streamable HTTP: the server may answer with either, and both are answers.
                .header("accept", "application/json, text/event-stream")
                .body(body.clone());
            if let Some(oauth) = &mut self.oauth {
                if let Some(token) = oauth.access_token()? {
                    request = request.bearer_auth(token);
                }
            }
            for (name, value) in &self.headers {
                request = request.header(name, value);
            }
            if let Some(session) = &self.session {
                request = request.header("mcp-session-id", session);
            }
            if let Some(version) = &self.protocol_version {
                request = request.header("mcp-protocol-version", version);
            }
            let response = request.send().map_err(|error| {
                if error.is_timeout() {
                    McpFault::timed_out(format!("{}: HTTP request timed out", self.server_id))
                } else {
                    McpFault::external(format!("{}: HTTP request failed", self.server_id))
                }
            })?;
            if response.status() == reqwest::StatusCode::UNAUTHORIZED {
                if let Some(oauth) = &mut self.oauth {
                    if !refreshed {
                        let headers: Vec<String> = response
                            .headers()
                            .get_all("www-authenticate")
                            .iter()
                            .filter_map(|value| value.to_str().ok().map(str::to_string))
                            .collect();
                        if oauth.access_token()?.is_none() {
                            return Err(oauth.authorization_required_with_headers(&headers));
                        }
                        oauth.refresh_with_headers(Some(&headers))?;
                        refreshed = true;
                        continue;
                    }
                }
            }
            break response;
        };
        if let Some(session) = response
            .headers()
            .get("mcp-session-id")
            .and_then(|value| value.to_str().ok())
            .map(str::to_string)
        {
            self.session = Some(session);
        }
        let status = response.status();
        let content_type = response
            .headers()
            .get("content-type")
            .and_then(|value| value.to_str().ok())
            .unwrap_or("")
            .to_ascii_lowercase();
        if status == reqwest::StatusCode::ACCEPTED {
            // "Nothing to say about this one" — which is the answer to a notification.
            return Ok(Vec::new());
        }
        let (text, cut) = read_bounded(response, self.max_output_bytes)?;
        if !status.is_success() {
            return Err(McpFault::external(format!(
                "{}: the endpoint answered HTTP {}",
                self.server_id, status
            )));
        }
        if cut {
            return Err(McpFault::external(format!(
                "{}: the answer was larger than the {}-byte ceiling and was refused rather than \
                 parsed in part",
                self.server_id, self.max_output_bytes
            )));
        }
        if content_type.contains("text/event-stream") {
            Ok(parse_sse(&text))
        } else if text.trim().is_empty() {
            Ok(Vec::new())
        } else {
            let value: Value = serde_json::from_str(&text).map_err(|_| {
                McpFault::external(format!("{}: invalid JSON response", self.server_id))
            })?;
            match value {
                Value::Array(items) => Ok(items),
                other => Ok(vec![other]),
            }
        }
    }
}

impl McpWire for HttpWire {
    fn exchange(
        &mut self,
        request: &Value,
        deadline: Instant,
        cancel: &CancelToken,
    ) -> Result<Vec<Value>, McpFault> {
        let messages = self.post(request, deadline, cancel)?;
        if let Some(version) = request
            .get("params")
            .and_then(|params| params.get("protocolVersion"))
            .and_then(Value::as_str)
        {
            // Remember what we negotiated so later requests declare the same revision.
            self.protocol_version = Some(version.to_string());
        }
        Ok(messages)
    }

    fn send(&mut self, message: &Value) -> Result<(), McpFault> {
        let deadline = Instant::now() + Duration::from_secs(10);
        let cancel = CancelToken::new();
        self.post(message, deadline, &cancel).map(|_| ())
    }

    fn describe(&self) -> String {
        format!(
            "http {} ({} bytes per answer)",
            super::config::redact_url(&self.url),
            self.max_output_bytes
        )
    }
}

/// Reads at most `limit` bytes; the second value says whether there was more.
fn read_bounded(
    response: reqwest::blocking::Response,
    limit: usize,
) -> Result<(String, bool), McpFault> {
    let mut collected: Vec<u8> = Vec::new();
    let mut handle = response.take(limit as u64 + 1);
    handle
        .read_to_end(&mut collected)
        .map_err(|error| McpFault::external(format!("the answer could not be read: {error}")))?;
    let cut = collected.len() > limit;
    if cut {
        collected.truncate(limit);
    }
    Ok((String::from_utf8_lossy(&collected).to_string(), cut))
}

/// Parses one `text/event-stream` body: every `data:` line that carries JSON is a message.
fn parse_sse(body: &str) -> Vec<Value> {
    let mut messages = Vec::new();
    let mut pending = String::new();
    for line in body.lines() {
        if let Some(rest) = line.strip_prefix("data:") {
            if !pending.is_empty() {
                pending.push('\n');
            }
            pending.push_str(rest.trim_start());
            continue;
        }
        if line.trim().is_empty() && !pending.is_empty() {
            if let Ok(value) = serde_json::from_str::<Value>(&pending) {
                messages.push(value);
            }
            pending.clear();
        }
    }
    if !pending.is_empty() {
        if let Ok(value) = serde_json::from_str::<Value>(&pending) {
            messages.push(value);
        }
    }
    // A body that never had a blank line between frames (one frame, no trailing newline) is
    // still one message, and the loop above already kept it.
    messages
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn both_event_stream_framings_are_read() {
        let with_blank = "event: message\ndata: {\"jsonrpc\":\"2.0\",\"id\":1,\"result\":{}}\n\n";
        let without = "data: {\"jsonrpc\":\"2.0\",\"id\":2,\"result\":{}}";
        assert_eq!(parse_sse(with_blank).len(), 1);
        assert_eq!(parse_sse(without).len(), 1);
        assert_eq!(parse_sse(without)[0]["id"], 2);
    }
}
