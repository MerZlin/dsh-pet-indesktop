//! `stdio` transport: a helper process the host declared, spoken to one JSON-RPC line at a time.
//!
//! The process half is **not** written here — it is `crate::child_wire`, the same code the
//! document worker uses (suspended-then-job-object spawn, `env_clear` + the allow-list, bounded
//! readers, kill the tree then drain both pipes). The only thing this file adds is the MCP
//! framing and the credential step: a declaration names variables, and the value is copied from
//! this process's environment into the child's at spawn time. It is never written anywhere else —
//! not into a state row, an answer, a log line, or the diagnosis of a failure.

use serde_json::Value;

use pet_kernel::CancelToken;

use super::client::{McpFault, McpWire};
use super::config::{McpServerDoc, StdioSpec};
use crate::child_wire::{ChildWire, WireFault};

/// How much of the helper's stderr is kept for the diagnosis.
const STDERR_LIMIT_BYTES: usize = 8 * 1024;

/// The largest request this transport will write. A `tools/call` with a large argument object is
/// still a request, not a payload; anything bigger is a mistake worth naming.
const REQUEST_LIMIT_BYTES: usize = 1024 * 1024;

/// How many messages one exchange may collect before it is treated as a protocol failure.
const MESSAGES_PER_EXCHANGE: usize = 64;

pub struct StdioWire {
    server_id: String,
    wire: ChildWire,
    max_output_bytes: usize,
}

impl StdioWire {
    pub fn open(doc: &McpServerDoc, spec: &StdioSpec) -> Result<StdioWire, McpFault> {
        let mut extra_env: Vec<(String, String)> = Vec::new();
        for credential in &spec.env {
            let value = std::env::var(&credential.credential_ref).map_err(|_| {
                McpFault::internal(format!(
                    "{}: the declaration needs the credential {:?} and this process has no such \
                     variable, so the server is not started with a guess",
                    doc.server_id, credential.credential_ref
                ))
            })?;
            extra_env.push((credential.name.clone(), value));
        }
        let wire = ChildWire::open(
            &spec.command,
            spec.cwd.as_deref(),
            &extra_env,
            doc.limits.max_output_bytes as usize,
            STDERR_LIMIT_BYTES,
            REQUEST_LIMIT_BYTES,
        )
        .map_err(|fault| McpFault {
            class: if fault.started {
                pet_kernel::event::ErrorClass::InternalError
            } else {
                pet_kernel::event::ErrorClass::ExternalError
            },
            reason: format!("{}: {}", doc.server_id, fault.reason),
            code: None,
        })?;
        Ok(StdioWire {
            server_id: doc.server_id.clone(),
            wire,
            max_output_bytes: doc.limits.max_output_bytes as usize,
        })
    }

    fn fault(&mut self, fault: WireFault) -> McpFault {
        let said = self.wire.stderr_tail_text(400);
        let detail = if said.is_empty() {
            String::new()
        } else {
            format!(" Its own last words: {said}")
        };
        match fault {
            WireFault::Cancelled(reason) => {
                McpFault::cancelled(format!("{}: {reason}.{detail}", self.server_id))
            }
            WireFault::Timeout(reason) => {
                McpFault::timed_out(format!("{}: {reason}.{detail}", self.server_id))
            }
            WireFault::Closed(reason) => McpFault::external(format!(
                "{}: the connection ended without an answer ({reason}){}{detail}",
                self.server_id,
                match self.wire.exit_code() {
                    Some(code) => format!("; the helper exited with {code}"),
                    None => String::new(),
                },
            )),
            WireFault::Write(reason) => {
                McpFault::internal(format!("{}: {reason}.{detail}", self.server_id))
            }
        }
    }
}

impl McpWire for StdioWire {
    fn exchange(
        &mut self,
        request: &Value,
        deadline: std::time::Instant,
        cancel: &CancelToken,
    ) -> Result<Vec<Value>, McpFault> {
        let line = serde_json::to_vec(request)
            .map_err(|error| McpFault::internal(format!("the request is not JSON: {error}")))?;
        if let Err(fault) = self.wire.write_line(&line) {
            let mapped = self.fault(fault);
            return Err(mapped);
        }
        let wanted = request.get("id").cloned().unwrap_or(Value::Null);
        let mut collected: Vec<Value> = Vec::new();
        loop {
            match self.wire.read_frame(deadline, cancel) {
                Ok(Some(frame)) => {
                    if frame.is_empty() {
                        continue;
                    }
                    let Ok(message) = serde_json::from_slice::<Value>(&frame) else {
                        // A line that is not JSON is a broken server, not an empty answer.
                        let reason = format!(
                            "{}: the server wrote a line that is not JSON ({} bytes)",
                            self.server_id,
                            frame.len()
                        );
                        self.wire.stop();
                        return Err(McpFault::external(reason));
                    };
                    let is_reply = message.get("id").map(|id| id == &wanted).unwrap_or(false);
                    collected.push(message);
                    if is_reply || collected.len() >= MESSAGES_PER_EXCHANGE {
                        return Ok(collected);
                    }
                }
                Ok(None) => {
                    let code = self.wire.exit_code();
                    let said = self.wire.stderr_tail_text(400);
                    let reason = format!(
                        "{}: the helper stopped before answering (exit {}){}",
                        self.server_id,
                        code.map(|code| code.to_string())
                            .unwrap_or_else(|| "<unknown>".to_string()),
                        if said.is_empty() {
                            String::new()
                        } else {
                            format!("; its last words: {said}")
                        }
                    );
                    return Err(McpFault::external(reason));
                }
                Err(fault) => {
                    let mapped = self.fault(fault);
                    return Err(mapped);
                }
            }
        }
    }

    fn send(&mut self, message: &Value) -> Result<(), McpFault> {
        let line = serde_json::to_vec(message)
            .map_err(|error| McpFault::internal(format!("the message is not JSON: {error}")))?;
        if line.len() > REQUEST_LIMIT_BYTES {
            return Err(McpFault::internal(format!(
                "the message is {} bytes, over the {REQUEST_LIMIT_BYTES}-byte protocol limit",
                line.len()
            )));
        }
        self.wire.write_line(&line).map_err(|fault| McpFault {
            class: pet_kernel::event::ErrorClass::InternalError,
            reason: format!("{}: {}", self.server_id, fault.reason()),
            code: None,
        })
    }

    fn describe(&self) -> String {
        format!(
            "stdio {} ({} bytes per answer)",
            self.server_id, self.max_output_bytes
        )
    }
}
