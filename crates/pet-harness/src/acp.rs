//! ACP thin gateway: an external ACP client drives **this** harness (§9.2-a, §C4 第 4 条).
//!
//! ## What this is
//!
//! A protocol adapter, not a second agent. Every `session/prompt` becomes one ordinary harness
//! turn through the same `pet-store`, the same provider, the same policy and the same tool
//! catalogue as `serve` and `run`: there is no parallel task truth, no separate session table
//! and no private extension of the goal model. What the gateway adds is translation — ACP
//! requests in, harness turns out, harness progress back as `session/update` notifications, and
//! harness approvals back as `session/request_permission`.
//!
//! ## The honesty rules (they are the reason this file is careful)
//!
//! 1. **Detach is not cancel.** Losing the pipe writes no cancel record: a turn only stops as
//!    cancelled when the client sends `session/cancel` (or the harness's own budgets say so).
//!    The process still ends with its connection — a gateway that outlived its client sat on
//!    the store lease and refused the next one — and a turn cut off that way is classified by
//!    the run's own recovery (`interrupted_by_restart`), not dressed up as a user decision.
//! 2. **A reconnect must not replay side effects.** A prompt carries `_meta.submissionId`; the
//!    same id twice is answered from the record — the in-process result if this gateway still
//!    has it, otherwise the turn's durable terminal — and never by running the turn again.
//! 3. **Unsupported is said out loud.** Content this build cannot carry (images, audio,
//!    embedded resources), methods it does not serve (`fs/*`, `terminal/*`, `session/set_model`)
//!    and unknown sessions all come back as explicit refusals with `data.unsupported`. A
//!    simulated success would be a lie the client cannot detect.
//! 4. **Thin means thin.** No account system, no cloud session storage, no dim private
//!    extensions: only `initialize`, `session/new|load|prompt|cancel`, `session/update` and
//!    `session/request_permission`.
//! 5. **A cancel is about one turn, and one turn only.** `session/cancel` cancels the token
//!    of the turn that is running; the next `session/prompt` starts with a fresh one. Before
//!    this the session kept a single token and cancelled it for good, so the first cancel made
//!    every later prompt answer `cancelled` with zero model calls — measured, not inferred.
//!
//! 6. **One turn at a time per session.** A second `session/prompt` while one is in flight is
//!    refused, because two turns on one branch interleave their records and the client cannot
//!    tell which answer belongs to which prompt.
//!
//! 7. **Reasoning is reasoning, a notice is a notice.** `agent_thought_chunk` carries the
//!    model's own reasoning. What this harness noticed for itself (a budget note, a fact it
//!    could not record) travels as `_meta.diagnostics` on the reply, where it is attributed
//!    and machine-readable, instead of being dressed up as the agent's inner voice.
//!
//! 8. **History is read back, never rewritten.** `session/load` projects the session's own
//!    durable records onto the wire as `user_message_chunk` / `agent_message_chunk`, and a
//!    tool call's life travels as ACP's `tool_call` → `tool_call_update` frames. This is a
//!    *projection of the one event log*, not a second source of truth: nothing here writes
//!    a record, and the count the reply states is the count that was actually sent.
//!
//! 9. **Every chunk names its message.** ACP's `ContentChunk.messageId` says which message a
//!    streamed chunk belongs to, and a change means a new message started. Live chunks carry
//!    the turn and the message ordinal (one published `ModelMessage` is one message, so the
//!    reasoning half and the answer half are separate messages); a replayed record carries its
//!    own event id, so the same record names the same message on every reconnect.
//!
//! 10. **A cut is ACP's own update, and only where it was asked for.** A `context_compaction`
//!     record travels as ACP's `compaction_update` — an ID-addressed entity with a status and
//!     a user-displayable summary — and ACP says that frame may only go to a client that
//!     advertised `session.compaction`. So this gateway reads that capability at `initialize`
//!     and, when the client did not advertise it, stays silent about the cut: there is no
//!     second frame it would dress the same fact up as. The same record is replayed by
//!     `session/load` under the same switch and at its own place in the log, because a
//!     reconnect that showed the conversation without its cuts would state a history the
//!     client's own summary never described.
//!
//! 11. **A summary is the cut's, not the agent's.** A compaction's summary is written by a
//!     model request of its own, and that request's text used to reach the client as
//!     `agent_message_chunk` — the summariser's words shown as something the agent said.
//!     Nothing about the bytes says which request wrote them, so the loop states the purpose
//!     (`DisplayPurpose`) and this sink sends nothing for that stream: the content is the
//!     cut's, it is already durable with the record, and it travels as ACP's own
//!     `compaction_summary_chunk` — under the same `compactionId` as the `compaction_update`
//!     and under the same capability switch, which is the only id that makes the text
//!     attributable to a cut.
//!
//! ## What a client sees
//!
//! ```text
//! -> {"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":1,...}}
//! <- {"jsonrpc":"2.0","id":1,"result":{"protocolVersion":1,"agentCapabilities":{...},...}}
//! -> {"jsonrpc":"2.0","id":2,"method":"session/new","params":{"cwd":"...","mcpServers":[]}}
//! <- {"jsonrpc":"2.0","id":2,"result":{"sessionId":"session:acp-1"}}
//! -> {"jsonrpc":"2.0","id":3,"method":"session/prompt","params":{"sessionId":"session:acp-1",
//!      "prompt":[{"type":"text","text":"..."}],"_meta":{"submissionId":"acp-1"}}}
//! <- {"jsonrpc":"2.0","method":"session/update","params":{"sessionId":"...","update":{...}}}
//! <- {"jsonrpc":"2.0","id":3,"result":{"stopReason":"end_turn"}}
//! ```

use std::collections::HashMap;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use futures_util::FutureExt;
use serde_json::{json, Value};
use tokio::sync::{mpsc, oneshot};

use pet_kernel::event::{Category, EventEnvelope, ReasonCode, TerminalState, Verdict};
use pet_kernel::Identity;
use pet_loop::{
    ApprovalBroker, ApprovalDecision, ApprovalReply, DisplayPurpose, DisplaySink, DisplayStream,
    DisplayUpdate, SharedSteering, TurnControl,
};

use crate::Harness;

/// The ACP protocol version this build speaks. One version, stated, not negotiated upward.
pub const PROTOCOL_VERSION: u64 = 1;

/// The branch an ACP session lives on. A gateway session has one conversation, and it is
/// the branch `session/new` declares; `session/load` replays the same branch it reads.
const SESSION_BRANCH: &str = "branch:main";

/// How many published records one `session/load` reads before it stops.
///
/// A cap that is never reached costs nothing, and a cap that is reached is *said* in the
/// reply (`truncated`): a replay that quietly stopped would claim a complete transcript.
const REPLAY_MAX_EVENTS: u32 = 2_000;

/// The largest tool-argument body this gateway puts inside one frame.
///
/// Past it the frame names the size and the digest instead of shipping the bytes: a
/// `fs.write` carries a whole file, and a notification is not the place for it.
const MAX_INLINE_ARGUMENTS: u64 = 8 * 1024;

/// Methods this gateway deliberately does not serve. Named so a refusal can say *why*.
const UNSUPPORTED_METHODS: &[&str] = &[
    "fs/read_text_file",
    "fs/write_text_file",
    "terminal/create",
    "terminal/output",
    "terminal/release",
    "terminal/wait_for_exit",
    "terminal/kill",
    "session/set_mode",
    "session/set_model",
    "authenticate",
];

type Pending = Arc<Mutex<HashMap<String, oneshot::Sender<Value>>>>;
type Sessions = Arc<Mutex<HashMap<String, Session>>>;

struct Session {
    identity: Identity,
    cancel: pet_kernel::CancelToken,
    /// Every prompt result this gateway has already answered, by submission id.
    results: HashMap<String, Value>,
    /// The turn currently running for this session, if any.
    running: Option<String>,
    /// Refusals for submissions whose turn has not reached the store yet.
    ///
    /// A panicking turn is settled by a worker after the prompt has already been
    /// answered, so the failure is the only thing this gateway can report until the
    /// terminal lands. Keeping it here is what stops an immediate retry from reading
    /// as the bookkeeping error "submission already completed", and the terminal check
    /// still runs first, so the record wins as soon as it exists.
    pending_failures: HashMap<String, Value>,
}

/// One line in, one line out; the framing ACP uses.
pub async fn serve_stdio(harness: Arc<Harness>) -> Result<(), String> {
    let (lines_tx, mut lines_rx) = mpsc::unbounded_channel::<String>();
    std::thread::Builder::new()
        .name("acp-stdin".into())
        .spawn(move || {
            use std::io::BufRead;
            let stdin = std::io::stdin();
            for line in stdin.lock().lines() {
                match line {
                    Ok(line) => {
                        if lines_tx.send(line).is_err() {
                            break;
                        }
                    }
                    Err(_) => break,
                }
            }
        })
        .map_err(|error| format!("cannot start the ACP reader: {error}"))?;

    let (out_tx, mut out_rx) = mpsc::unbounded_channel::<Value>();
    let writer = tokio::spawn(async move {
        use tokio::io::AsyncWriteExt;
        let mut stdout = tokio::io::stdout();
        while let Some(message) = out_rx.recv().await {
            let mut line = message.to_string();
            line.push('\n');
            if stdout.write_all(line.as_bytes()).await.is_err() {
                break;
            }
            if stdout.flush().await.is_err() {
                break;
            }
        }
    });

    let sessions: Sessions = Arc::new(Mutex::new(HashMap::new()));
    let pending: Pending = Arc::new(Mutex::new(HashMap::new()));
    let next_request = Arc::new(AtomicU64::new(1));
    // Whether the client advertised ACP's `session.compaction` capability. ACP is explicit
    // about the direction of this fact: `compaction_update` and `compaction_summary_chunk`
    // may only be sent to a client that asked for them, so this starts false and only the
    // client's own `initialize` can turn it on. Assuming it would push an update at a client
    // whose schema has no variant for it.
    let compaction_advertised = Arc::new(AtomicBool::new(false));

    while let Some(line) = lines_rx.recv().await {
        let line = line.trim().to_string();
        if line.is_empty() {
            continue;
        }
        let message: Value = match serde_json::from_str(&line) {
            Ok(message) => message,
            Err(error) => {
                send_error(
                    &out_tx,
                    None,
                    -32700,
                    &format!("the message is not JSON: {error}"),
                    None,
                );
                continue;
            }
        };
        // A response to something *we* asked (a permission request), not a request.
        if message.get("method").is_none() && message.get("id").is_some() {
            let id = message["id"].to_string();
            let waiter = pending.lock().ok().and_then(|mut map| map.remove(&id));
            if let Some(waiter) = waiter {
                let _ = waiter.send(message.clone());
            }
            continue;
        }
        let method = message["method"].as_str().unwrap_or_default().to_string();
        let id = message.get("id").cloned();
        let params = message.get("params").cloned().unwrap_or_else(|| json!({}));
        match method.as_str() {
            "initialize" => {
                // ACP's own rule read from ACP's own place: `session.compaction` omitted or
                // `null` means the client cannot present compaction updates, and `{}` means it
                // can present the whole contract. Nothing is inferred from `protocolVersion`.
                if params
                    .pointer("/clientCapabilities/session/compaction")
                    .is_some_and(Value::is_object)
                {
                    compaction_advertised.store(true, Ordering::SeqCst);
                }
                let result = json!({
                    "protocolVersion": PROTOCOL_VERSION,
                    "agentCapabilities": {
                        // Our own claim about what we accept, and it matches what
                        // `session/prompt` carries below. `image` is about **this gateway
                        // accepting and forwarding** a picture — it is not a claim that any
                        // model will see one. Whether the endpoint can is a separate fact,
                        // declared by the provider and reported per image in the turn's
                        // `_meta`, so a client is never told "supported" on the strength of
                        // what this process is able to do.
                        "promptCapabilities": {
                            "image": true,
                            "audio": false,
                            "embeddedContext": false,
                        },
                        // `session/load` answers for a session this process knows *and* for
                        // one whose records this profile still holds: the reply is preceded
                        // by the conversation, replayed from the log.
                        "loadSession": true,
                        "mcpCapabilities": { "http": false, "sse": false },
                    },
                    "agentInfo": {
                        "name": "feiyu-harness",
                        "title": "肥鱼 Harness（ACP 薄网关）",
                        "version": env!("CARGO_PKG_VERSION"),
                    },
                    "authMethods": [],
                });
                reply(&out_tx, id, result);
            }
            "session/new" => {
                let mut nonce = [0; 16];
                if let Err(error) = getrandom::getrandom(&mut nonce) {
                    send_error(&out_tx, id, -32603, &error.to_string(), None);
                    continue;
                }
                let mut identity = harness.instance_identity();
                identity.session_id = format!("session:acp-{:032x}", u128::from_be_bytes(nonce));
                identity.branch_id = SESSION_BRANCH.to_string();
                let session = Session {
                    identity: identity.clone(),
                    cancel: pet_kernel::CancelToken::new(),
                    results: HashMap::new(),
                    running: None,
                    pending_failures: HashMap::new(),
                };
                if let Ok(mut map) = sessions.lock() {
                    map.insert(identity.session_id.clone(), session);
                }
                reply(
                    &out_tx,
                    id,
                    json!({
                        "sessionId": identity.session_id,
                        // Not part of ACP; says what this gateway is so a client does not
                        // expect a session store or a model selector behind it.
                        "_meta": {"thinGateway": true, "persisted": true},
                    }),
                );
            }
            "session/load" => {
                let session_id = params
                    .get("sessionId")
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .to_string();
                let known = sessions
                    .lock()
                    .map(|map| map.contains_key(&session_id))
                    .unwrap_or(false);
                // A session this process never opened is still a session this profile may
                // hold: `loadSession` exists to survive a restart, so the in-process table is
                // one of two places a session can come from — the other is the log.
                let adopted = if known {
                    true
                } else {
                    match session_has_records(harness.store(), &session_id) {
                        Ok(true) => {
                            let mut identity = harness.instance_identity();
                            identity.session_id = session_id.clone();
                            identity.branch_id = SESSION_BRANCH.to_string();
                            if let Ok(mut map) = sessions.lock() {
                                map.insert(
                                    session_id.clone(),
                                    Session {
                                        identity,
                                        cancel: pet_kernel::CancelToken::new(),
                                        results: HashMap::new(),
                                        running: None,
                                        pending_failures: HashMap::new(),
                                    },
                                );
                            }
                            true
                        }
                        Ok(false) => false,
                        Err(error) => {
                            send_error(
                                &out_tx,
                                id,
                                -32603,
                                &format!("the store cannot answer for that session: {error}"),
                                Some(
                                    json!({"unsupported": "session.load", "sessionId": session_id}),
                                ),
                            );
                            continue;
                        }
                    }
                };
                if !adopted {
                    send_error(
                        &out_tx,
                        id,
                        -32602,
                        "this gateway does not know that session",
                        Some(json!({"unsupported": "session.load", "sessionId": session_id})),
                    );
                    continue;
                }
                // The conversation first, the reply second: that is the order ACP states,
                // and it is what lets a client finish reading before it sends anything.
                // The capability read at `initialize` travels with the replay: a cut is
                // only announced to a client that advertised `session.compaction`, exactly
                // as on the live path.
                let compaction = compaction_advertised.load(Ordering::SeqCst);
                let replay = match replay_history(harness.store(), &session_id, compaction, &out_tx)
                {
                    Ok(replay) => replay,
                    Err(error) => {
                        send_error(&out_tx, id, -32603, &error, None);
                        continue;
                    }
                };
                reply(
                    &out_tx,
                    id,
                    json!({
                        // The reply names no session. ACP's `LoadSessionResponse` declares
                        // `modes`, `configOptions` and `_meta` — the id is the client's own,
                        // stated in the request, and a key the schema does not declare is a
                        // frame a strict client is right to refuse.
                        //
                        // What the client just received, counted rather than asserted:
                        // `replayed` is false only when the log held nothing to replay.
                        "_meta": {
                            "replayed": replay.messages > 0,
                            "messages": replay.messages,
                            "userMessages": replay.user_messages,
                            "agentMessages": replay.agent_messages,
                            // Two numbers, because two different facts: how many cuts the
                            // range held, and how many were sent to *this* client. They
                            // differ only when the client did not advertise
                            // `session.compaction`, and then the silence is this pair's
                            // statement rather than an empty log.
                            "cuts": replay.cuts,
                            "compactions": replay.compactions,
                            "records": replay.records,
                            "truncated": replay.truncated,
                            "fromSequence": replay.from_sequence,
                            "prunedThrough": replay.pruned_through,
                        },
                    }),
                );
            }
            "session/cancel" => {
                let session_id = params
                    .get("sessionId")
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .to_string();
                if id.is_some() {
                    send_error(
                        &out_tx,
                        id,
                        -32600,
                        "session/cancel is a notification",
                        Some(json!({"unsupported": "session.cancel", "sessionId": session_id})),
                    );
                } else {
                    cancel_session(&harness, &sessions, &session_id);
                }
            }
            "session/prompt" => {
                let session_id = params
                    .get("sessionId")
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .to_string();
                let prompt = match read_prompt(&params) {
                    Ok(prompt) => prompt,
                    Err(fault) => {
                        send_error(
                            &out_tx,
                            id,
                            -32602,
                            &fault.reason(),
                            Some(json!({
                                "unsupported": fault.kind(),
                                "accepted": ["text", "image"],
                            })),
                        );
                        continue;
                    }
                };
                // A picture with no words is a submission, not a malformed prompt: the user
                // dropped a screenshot and pressed enter. Refusing it here would be this
                // gateway inventing a rule the client knows nothing about.
                if prompt.text.trim().is_empty() && prompt.images.is_empty() {
                    send_error(
                        &out_tx,
                        id,
                        -32602,
                        "the prompt carries no text and no picture",
                        None,
                    );
                    continue;
                }
                start_prompt(
                    Arc::clone(&harness),
                    sessions.clone(),
                    pending.clone(),
                    out_tx.clone(),
                    next_request.clone(),
                    Arc::clone(&compaction_advertised),
                    id,
                    session_id,
                    prompt.text,
                    prompt.images,
                    params.get("_meta").cloned().unwrap_or_else(|| json!({})),
                );
            }
            other => {
                let unsupported = UNSUPPORTED_METHODS.contains(&other);
                send_error(
                    &out_tx,
                    id,
                    -32601,
                    if unsupported {
                        "this thin gateway does not serve that method"
                    } else {
                        "method not found"
                    },
                    Some(json!({
                        "unsupported": other,
                        "served": [
                            "initialize",
                            "session/new",
                            "session/load",
                            "session/prompt",
                            "session/cancel"
                        ],
                    })),
                );
            }
        }
    }

    // Detach is not cancel: the turns keep whatever they were doing, but this process's
    // connection is over, so the gateway returns and the harness's own recovery owns the rest.
    //
    // It must actually *return*: a gateway that outlived its client would sit on the store
    // lease and refuse the next one (measured: still alive and still holding
    // `store.lease` 30 s after the client closed stdin). Dropping this sender is what ends
    // the writer; the bound covers a turn that is still holding a clone of it.
    drop(out_tx);
    let _ = tokio::time::timeout(Duration::from_millis(500), writer).await;
    Ok(())
}

/// One `session/prompt`: answer from the record when it is a replay, otherwise run a turn.
#[allow(clippy::too_many_arguments)]
fn start_prompt(
    harness: Arc<Harness>,
    sessions: Sessions,
    pending: Pending,
    out: mpsc::UnboundedSender<Value>,
    next_request: Arc<AtomicU64>,
    compaction_advertised: Arc<AtomicBool>,
    id: Option<Value>,
    session_id: String,
    text: String,
    images: Vec<InlineImage>,
    meta: Value,
) {
    // Three things happen under one lock, because they are one decision: does this session
    // exist, is a turn already running on it, and which cancel token will the turn watch.
    let taken = {
        let mut map = match sessions.lock() {
            Ok(map) => map,
            Err(_) => {
                send_error(&out, id, -32600, "the gateway lost its session table", None);
                return;
            }
        };
        match map.get_mut(&session_id) {
            None => Err((
                -32602,
                "unknown session".to_string(),
                json!({"unsupported": "session.prompt", "sessionId": session_id.clone()}),
            )),
            // Two turns on one branch would interleave their records, and no answer could be
            // attributed to the prompt that asked for it. `running` is read here; before this
            // it was written and never read.
            Some(session) if session.running.is_some() => {
                let running = session.running.clone().unwrap_or_default();
                Err((
                    -32600,
                    "this session already has a prompt turn in flight".to_string(),
                    json!({"busy": true, "sessionId": session_id.clone(), "turnId": running}),
                ))
            }
            Some(session) => {
                // A cancel is a statement about *one* turn: a fresh token per turn is what
                // makes that true, and what stops one cancel from killing the session.
                let cancel = pet_kernel::CancelToken::new();
                session.cancel = cancel.clone();
                Ok((session.identity.clone(), cancel))
            }
        }
    };
    let (identity, cancel) = match taken {
        Ok(taken) => taken,
        Err((code, message, data)) => {
            send_error(&out, id, code, &message, Some(data));
            return;
        }
    };

    // The submission id is the client's, when it gives one. Without it a reconnect cannot be
    // answered from the record — which is why the reply always echoes the id that was used.
    let named = meta
        .get("submissionId")
        .and_then(Value::as_str)
        .map(str::to_string)
        .unwrap_or_else(|| {
            format!(
                "acp-{}-{}",
                session_id.trim_start_matches("session:"),
                pet_kernel::time::now_epoch_millis()
            )
        });
    // The client's id is a *name*, not an id in the harness's namespaced vocabulary: it is put
    // in this gateway's own namespace so a client cannot name another namespace's submission.
    // (Measured, not assumed: a bare `acp-chain-1` is refused by the store with
    // `dedupKey.submissionId is not a namespaced id`.)
    let legacy_name = opaque(&named);
    let digest = pet_kernel::canonical::sha256_digest(
        json!([identity.session_id, identity.branch_id, named])
            .to_string()
            .as_bytes(),
    );
    let id_suffix = &digest[7..];
    let mut submission = format!("submission:acp2-{id_suffix}");
    let mut turn_id = format!("turn:acp2-{id_suffix}");
    let legacy_turn = format!("turn:acp-{legacy_name}");
    let legacy_terminal = harness.store().read_turn_terminal(
        &identity.session_id,
        &identity.branch_id,
        Some(&legacy_turn),
    );
    let legacy_terminal = match legacy_terminal {
        Ok(terminal) => terminal,
        Err(error) => {
            send_error(&out, id, -32603, &error.to_string(), None);
            return;
        }
    };
    let legacy_submission = format!("submission:acp-{legacy_name}");
    if legacy_terminal.is_some() {
        submission = legacy_submission;
        turn_id = legacy_turn;
    } else {
        let legacy_key = pet_kernel::DedupKey::from_identity(&identity, &legacy_submission);
        match harness.store().admission(&legacy_key) {
            Ok(Some(_)) => {
                // Honor the old acceptance even if the terminal was pruned. A receipt
                // that was never admitted may still start under a globally unique id.
                submission = legacy_submission;
            }
            Ok(None) => {}
            Err(error) => {
                send_error(&out, id, -32603, &error.to_string(), None);
                return;
            }
        }
    }

    // What this submission actually carried, as one digest. The idempotency key the client
    // chose has to mean the same thing twice, and a picture is part of the meaning: without
    // this, a client that reused an id for a *different* screenshot would be handed the first
    // one's answer, which reads as "the model saw your new picture" and is false.
    let prompt_digest = {
        let mut material = text.clone();
        for image in &images {
            material.push('\n');
            material.push_str(&pet_kernel::canonical::sha256_digest(&image.bytes));
        }
        pet_kernel::canonical::sha256_digest(material.as_bytes())
    };

    let cached = sessions.lock().ok().and_then(|map| {
        map.get(&session_id)
            .and_then(|session| session.results.get(&submission).cloned())
    });
    if let Some(recorded) = &cached {
        let answered_with = recorded["_meta"]["payloadDigest"]
            .as_str()
            .unwrap_or_default()
            .to_string();
        if !answered_with.is_empty() && answered_with != prompt_digest {
            // Two different submissions under one id. The recorded answer is about a picture
            // this client no longer sent, so replaying it would be a lie about what ran.
            send_error(
                &out,
                id,
                -32602,
                "this submission id was already answered with different content; a picture is \
                 part of what the id means, so this is a conflict rather than a replay — send \
                 it under a new id",
                Some(json!({
                    "unsupported": "submission.conflict",
                    "submissionId": named,
                })),
            );
            return;
        }
        if recorded["_meta"]["error"].is_null() || recorded["_meta"]["terminalState"].is_string() {
            let mut recorded = recorded.clone();
            recorded["_meta"]["replayed"] = json!(true);
            reply(&out, id, recorded);
            return;
        }
    }

    // Staged before the record is consulted, because the staged list is part of the payload
    // whose canonical digest decides whether this submission *is* the one that already ran.
    // The directory name carries that digest too: a replay rewrites the same bytes in the same
    // place, while different content under a recycled id lands elsewhere instead of overwriting
    // the pictures the earlier turn still points at.
    let digest_tag: String = opaque(&prompt_digest).chars().take(12).collect();
    let tag = format!("{}-{digest_tag}", opaque(&named));
    let attachments = match stage_images(crate::workspace_root_for(harness.config()), &tag, &images)
    {
        Ok(attachments) => attachments,
        Err(reason) => {
            send_error(
                &out,
                id,
                -32602,
                &reason,
                Some(json!({"unsupported": "image.stage"})),
            );
            return;
        }
    };
    // The exact payload this submission would run, built here so its digest can be compared
    // with the one on record. A client that reuses an id after a restart with different content
    // gets a conflict; replaying the old terminal would claim the model read what it never saw.
    let mut payload = json!({"text": text});
    if !attachments.is_empty() {
        // The turn takes the pictures as declared attachments: it re-reads each file, checks
        // the size, the digest and the format from the bytes, and scales a 4K screenshot with
        // the same budgets `fs.read` applies. Nothing here decides whether the model can see
        // one — that is the provider's declaration, and the turn reports it per image.
        payload["attachments"] = json!(attachments);
    }
    if let Some(verification) = meta.get("verification") {
        payload["verification"] = verification.clone();
    }
    let offered_digest = pet_kernel::canonical::payload_digest(&payload).unwrap_or_default();

    // Across a restart: the turn's own terminal is the record. Answer from it instead of
    // running the same prompt a second time — but only when that record was made for *this*
    // payload. The id alone is not evidence: it is the client's name, and ids get recycled.
    let terminal = match legacy_terminal {
        Some(terminal) => Some(terminal),
        None => match harness.store().read_turn_terminal(
            &identity.session_id,
            &identity.branch_id,
            Some(&turn_id),
        ) {
            Ok(terminal) => terminal,
            Err(error) => {
                send_error(&out, id, -32603, &error.to_string(), None);
                return;
            }
        },
    };
    if let Some(terminal) = terminal {
        let recorded_digest = match harness
            .store()
            .admission(&pet_kernel::DedupKey::from_identity(&identity, &submission))
        {
            Ok(record) => record
                .map(|record| record.payload_digest)
                .unwrap_or_default(),
            Err(error) => {
                send_error(&out, id, -32603, &error.to_string(), None);
                return;
            }
        };
        if !recorded_digest.is_empty() && recorded_digest != offered_digest {
            // The turn on record answered different content under this id. Its terminal is
            // about text and pictures this client is no longer sending.
            send_error(
                &out,
                id,
                -32602,
                "this submission id was already answered with different content; a restart does \
                 not change what the id means, so this is a conflict rather than a replay — send \
                 it under a new id",
                Some(json!({
                    "unsupported": "submission.conflict",
                    "submissionId": named,
                })),
            );
            return;
        }
        let stop = terminal.payload["terminalState"]
            .as_str()
            .unwrap_or("end_turn");
        let original_error = match harness
            .store()
            .turn_settlement_failure(&identity.with_turn(&turn_id))
        {
            Ok(error) => error,
            Err(error) => {
                send_error(&out, id, -32603, &error.to_string(), None);
                return;
            }
        };
        let mut result = json!({
            "stopReason": stop_reason(stop),
            "_meta": {
                "replayed": true,
                "submissionId": named,
                "harnessSubmissionId": submission,
                "turnId": turn_id,
                "payloadDigest": prompt_digest,
                "terminalState": stop,
                "reasonCodes": terminal.payload["reasonCodes"],
            },
        });
        if let Some(error) = original_error {
            result["_meta"]["error"] = json!(error);
        } else if let Some(recorded) = &cached {
            result["_meta"]["error"] = recorded["_meta"]["error"].clone();
        }
        if let Ok(mut map) = sessions.lock() {
            if let Some(session) = map.get_mut(&session_id) {
                session.pending_failures.remove(&submission);
                session.results.insert(submission.clone(), result.clone());
            }
        }
        reply(&out, id, result);
        return;
    }

    // The turn was admitted and its runner panicked before the terminal reached the
    // store. The settlement worker is still retrying, so the bookkeeping error the
    // harness would answer ("submission already completed") would hide the failure the
    // turn actually produced and hand back nothing. Repeat the real refusal instead;
    // the terminal check above is what makes a later retry read the durable record
    // rather than this frame.
    let pending_failure = sessions.lock().ok().and_then(|map| {
        map.get(&session_id)
            .and_then(|session| session.pending_failures.get(&submission).cloned())
    });
    if let Some(recorded) = pending_failure {
        let answered_with = recorded["_meta"]["payloadDigest"]
            .as_str()
            .unwrap_or_default()
            .to_string();
        if !answered_with.is_empty() && answered_with != prompt_digest {
            send_error(
                &out,
                id,
                -32602,
                "this submission id already ran with different content; a picture is part of \
                 what the id means, so this is a conflict rather than a replay — send it under \
                 a new id",
                Some(json!({
                    "unsupported": "submission.conflict",
                    "submissionId": named,
                })),
            );
            return;
        }
        let mut recorded = recorded;
        recorded["_meta"]["settlementPending"] = json!(true);
        reply(&out, id, recorded);
        return;
    }

    if let Some(mut recorded) = cached {
        recorded["_meta"]["replayed"] = json!(true);
        reply(&out, id, recorded);
        return;
    }

    if let Ok(mut map) = sessions.lock() {
        if let Some(session) = map.get_mut(&session_id) {
            session.running = Some(turn_id.clone());
        }
    }

    let display = Arc::new(AcpDisplay {
        session_id: session_id.clone(),
        out: out.clone(),
        store: harness.store().clone(),
        diagnostics: Arc::new(Mutex::new(Vec::new())),
        // Read once, for this turn: whether *this* client can present ACP's compaction
        // updates. A client that never said so gets nothing it cannot parse.
        compaction: compaction_advertised.load(Ordering::SeqCst),
        messages: AtomicU64::new(0),
    });
    // The same list the sink fills: what this harness noticed about this turn travels in the
    // reply instead of on a channel that means something else.
    let diagnostics = Arc::clone(&display.diagnostics);
    let approvals = Arc::new(AcpApprovals {
        session_id: session_id.clone(),
        out: out.clone(),
        pending: pending.clone(),
        next_request: next_request.clone(),
    });
    let control = TurnControl {
        cancel: cancel.clone(),
        display,
        approvals,
        steering: Arc::new(SharedSteering::new()),
    };
    // The payload was built before the replay check — its digest is what decides whether this
    // submission is the one that already ran, so it cannot be built after that decision.
    let carried_digest = prompt_digest.clone();
    tokio::spawn(async move {
        // A panicking turn is a failure this gateway has to survive, not a task that may
        // take the reply with it. The harness already settles the turn before it rethrows
        // (`run_once_owned` calls `finish_interrupted` first), so the durable record is not
        // the gateway's to lose — the *reply* and the session's own `running` are.
        let outcome = std::panic::AssertUnwindSafe(harness.run_once(
            identity.with_turn(&turn_id),
            &submission,
            &payload,
            control,
        ))
        .catch_unwind()
        .await;

        let result = match outcome {
            Ok(Ok(report)) => {
                // "Delivered, not independently verified" is not a refusal and not a completion:
                // ACP has one stop reason for "the turn ended and here is the text", and the
                // honesty lives in `_meta.verification` — both come from `outcome_labels` so the
                // two can never disagree about the same report.
                let (stop, verification) = outcome_labels(
                    report.terminal_state,
                    &report.reason_codes,
                    report.verification_verdict,
                );
                json!({
                    "stopReason": stop,
                    "_meta": {
                        "submissionId": named,
                        "harnessSubmissionId": submission,
                        "turnId": turn_id,
                        "payloadDigest": carried_digest.clone(),
                        "modelCalls": report.model_calls,
                        "toolExecutions": report.tool_executions,
                        "terminalState": report.terminal_state,
                        "reasonCodes": report.reason_codes,
                        "verification": verification,
                        "diagnostics": diagnostics_snapshot(&diagnostics),
                    },
                })
            }
            Ok(Err(error)) => json!({
                "stopReason": "refusal",
                "_meta": {
                    "submissionId": named,
                    "harnessSubmissionId": submission,
                    "turnId": turn_id,
                    "payloadDigest": carried_digest.clone(),
                    "error": error,
                },
            }),
            Err(panic) => {
                let detail = panic_detail(panic.as_ref());
                eprintln!("pet-harness: acp prompt {turn_id} panicked: {detail}");
                // Not cached in `session.results`: the turn has a durable terminal (the
                // harness settles it after this reply), and a later request under this
                // submission id must replay *that record*, not this error frame. The
                // settlement-pending entry is the bridge for the gap in between, and the
                // terminal check is what takes over from it.
                let refusal = json!({
                    "stopReason": "refusal",
                    "_meta": {
                        "submissionId": named,
                        "harnessSubmissionId": submission,
                        "turnId": turn_id,
                        "payloadDigest": carried_digest.clone(),
                        "error": format!("internal_error: the turn runner panicked: {detail}"),
                    },
                });
                if let Ok(mut map) = sessions.lock() {
                    if let Some(session) = map.get_mut(&session_id) {
                        session
                            .pending_failures
                            .insert(submission.clone(), refusal.clone());
                        session.running = None;
                    }
                }
                reply(&out, id, refusal);
                return;
            }
        };
        if let Ok(mut map) = sessions.lock() {
            if let Some(session) = map.get_mut(&session_id) {
                session.pending_failures.remove(&submission);
                session.results.insert(submission.clone(), result.clone());
                session.running = None;
            }
        }
        reply(&out, id, result);
    });
}

/// One panic's own words, for the refusal frame and the log line beside it.
fn panic_detail(panic: &(dyn std::any::Any + Send)) -> String {
    panic
        .downcast_ref::<&str>()
        .map(|detail| (*detail).to_string())
        .or_else(|| panic.downcast_ref::<String>().cloned())
        .unwrap_or_else(|| "the turn runner panicked".to_string())
}

/// What one `session/load` actually put on the wire, counted.
struct Replay {
    /// Body frames sent (`user_message_chunk` + `agent_message_chunk`).
    messages: u64,
    user_messages: u64,
    agent_messages: u64,
    /// `compaction_update` frames sent, which is zero for a client that did not advertise
    /// `session.compaction`.
    compactions: u64,
    /// `context_compaction` records the replayed range held, whether or not this client may
    /// be sent them: the number is what makes a silent client's silence a stated choice
    /// instead of an empty log.
    cuts: u64,
    /// Published records read from the log, not all of which are body frames.
    records: u64,
    /// True when the read hit [`REPLAY_MAX_EVENTS`]: the transcript stops there and says so.
    truncated: bool,
    from_sequence: u64,
    /// The sequence a retention policy pruned through, when it pruned at all — so a short
    /// transcript after a prune is explained by the reply instead of looking like an empty
    /// session.
    pruned_through: u64,
}

/// Projects a session's own durable records onto the wire — read-only, in sequence order.
///
/// The body frames are the ones ACP names for a replayed conversation
/// (`user_message_chunk`, `agent_message_chunk`), with the same `content` shape live chunks
/// use, a `messageId` that is the record's own event id (so a reconnect names each message the
/// same way twice), plus `_meta` saying which record each frame came from: a client that
/// reconnects mid-turn can then tell replayed history from a live delta.
///
/// A `context_compaction` record is replayed too, as the `compaction_update` the live path
/// sent for it — but only when `compaction` (the capability this connection declared at
/// `initialize`) is true, the same switch and for the same reason as the live sink: ACP
/// forbids that frame to a client that did not ask for it. Its **position** is the record's
/// own, because this loop is already walking the log in sequence order: a cut that happened
/// between the person's message and the answer it belongs to is replayed between them, not
/// moved to the head of the transcript or left out of it. Nothing is reordered, here or
/// anywhere else in this projection.
fn replay_history(
    store: &pet_store::Store,
    session_id: &str,
    compaction: bool,
    out: &mpsc::UnboundedSender<Value>,
) -> Result<Replay, String> {
    // One row past the cap is what makes `truncated` a fact instead of an inference: a
    // conversation of exactly `REPLAY_MAX_EVENTS` records is complete, and saying it was
    // cut would be a lie in the other direction.
    let events = store
        .read_events(
            session_id,
            SESSION_BRANCH,
            1,
            REPLAY_MAX_EVENTS.saturating_add(1),
        )
        .map_err(|error| format!("the store cannot read that session's history: {error}"))?;
    let truncated = events.len() > REPLAY_MAX_EVENTS as usize;
    let events = &events[..events.len().min(REPLAY_MAX_EVENTS as usize)];
    let records = events.len() as u64;
    let mut replay = Replay {
        messages: 0,
        user_messages: 0,
        agent_messages: 0,
        compactions: 0,
        cuts: 0,
        records,
        truncated,
        from_sequence: events.first().map(|event| event.sequence).unwrap_or(0),
        pruned_through: 0,
    };
    for event in events {
        // A cut is its own kind of frame and not part of the body transcript, so it is
        // handled before the body projection: it must not be counted as a message, and it
        // must not be skipped either — the record is where it is, and that is where the
        // client is told about it.
        if event.category == Category::ContextCompaction {
            replay.cuts += 1;
            if compaction {
                if let Some(update) = compaction_update(event, store) {
                    replay.compactions += 1;
                    let _ = out.send(json!({
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {"sessionId": session_id, "update": update},
                    }));
                }
            }
            continue;
        }
        let (kind, text) = match event.category {
            Category::UserIntent => match user_intent_text(&event.payload, store) {
                Some(text) => ("user_message_chunk", text),
                None => continue,
            },
            Category::ModelMessage => {
                let text = model_message_text(&event.payload);
                if text.trim().is_empty() {
                    // A reply that was all reasoning has no body to replay, and an empty
                    // bubble is a claim that the assistant said nothing at a point it did
                    // not speak. `agent_thought_chunk` is live-only by ACP's own rule.
                    continue;
                }
                ("agent_message_chunk", text)
            }
            // Tool calls and their results are not part of the body transcript here; a
            // replay that mixed them in would state a different conversation than the one
            // live clients saw.
            _ => continue,
        };
        replay.messages += 1;
        if kind == "user_message_chunk" {
            replay.user_messages += 1;
        } else {
            replay.agent_messages += 1;
        }
        let _ = out.send(json!({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": session_id,
                "update": {
                    "sessionUpdate": kind,
                    "content": {"type": "text", "text": text},
                    // One replayed record is one whole message, so its own id is the message
                    // id: the same record replays the same id on every reconnect, and no two
                    // messages in a transcript share one.
                    "messageId": format!("msg:{}", event.event_id),
                    "_meta": {
                        "replayed": true,
                        "eventId": event.event_id,
                        "sequence": event.sequence,
                    },
                },
            },
        }));
    }
    replay.pruned_through = store
        .retention_floor(session_id, SESSION_BRANCH)
        .unwrap_or(0);
    Ok(replay)
}

/// Whether this profile's log holds any published record for that session.
///
/// One row, not a count: the question is "does this session exist", and the answer must
/// not cost a scan of a long conversation.
fn session_has_records(store: &pet_store::Store, session_id: &str) -> Result<bool, String> {
    store
        .read_events(session_id, SESSION_BRANCH, 1, 1)
        .map(|events| !events.is_empty())
        .map_err(|error| error.to_string())
}

/// The text of a durable `user_intent`, read the way context assembly reads it.
///
/// `None` for anything that is not the person's own message: a steering note is recorded
/// so the *model* sees a correction at a safe point, and replaying it as
/// `user_message_chunk` would tell the client the person started a new request.
fn user_intent_text(payload: &Value, store: &pet_store::Store) -> Option<String> {
    if payload.get("intentKind").and_then(Value::as_str) != Some("user_message") {
        return None;
    }
    if let Some(text) = reference_text(payload.get("contentRef"), store) {
        return Some(text);
    }
    let total = payload
        .pointer("/contentRef/totalBytes")
        .and_then(Value::as_u64)
        .unwrap_or(0);
    Some(format!(
        "[the user message could not be read back: {total} bytes were recorded but the blob \
         is not reachable from this process]"
    ))
}

/// The assistant body of a `model_message`: its `text` blocks, in order.
///
/// Reasoning blocks are left out on purpose — they are `agent_thought_chunk` on the live
/// path, and ACP's own rule is that live-only notices are not replayed as history.
fn model_message_text(payload: &Value) -> String {
    let mut text = String::new();
    if let Some(blocks) = payload.get("blocks").and_then(Value::as_array) {
        for block in blocks {
            if block.get("kind").and_then(Value::as_str) != Some("text") {
                continue;
            }
            if let Some(chunk) = block.get("text").and_then(Value::as_str) {
                text.push_str(chunk);
            }
        }
    }
    text
}

/// A blob reference's text: the bytes it names, else the reference's own preview.
///
/// Both are reads. A digest whose bytes are gone is not an error here — the preview is the
/// record's own statement of what the body was, and it is what a pruned or foreign blob
/// still leaves behind.
fn reference_text(reference: Option<&Value>, store: &pet_store::Store) -> Option<String> {
    let reference = reference?;
    if let Some(digest) = reference.get("digest").and_then(Value::as_str) {
        if let Ok(bytes) = store.get_blob(digest) {
            return Some(String::from_utf8_lossy(&bytes).to_string());
        }
    }
    reference
        .get("preview")
        .and_then(Value::as_str)
        .map(str::to_string)
        .filter(|preview| !preview.is_empty())
}

/// A client-supplied token, reduced to what an opaque id segment may contain.
fn opaque(text: &str) -> String {
    text.chars()
        .map(|character| {
            if character.is_ascii_alphanumeric() || matches!(character, '.' | '_' | '~' | '-') {
                character
            } else {
                '-'
            }
        })
        .collect()
}

/// The two machine fields this gateway reports for one finished turn: ACP's `stopReason` and
/// `_meta.verification`.
///
/// They are derived together, from the same three facts, because a client that reads one without
/// the other is exactly the reader this pair exists to protect: `stopReason` says "the turn ended
/// and here is the text", and `verification` says whether anything judged that text — or whether
/// anything was ever asked to.
pub fn outcome_labels(
    terminal: TerminalState,
    reason_codes: &[ReasonCode],
    verdict: Option<Verdict>,
) -> (&'static str, &'static str) {
    // The loop's own words for "a verifier was involved and did not come back green". Any other
    // reason code (including the fifth state's `delivered_without_criteria`) means no judgment was
    // attempted at all.
    let unverified = reason_codes
        .iter()
        .any(|code| code.code == "verification_inconclusive" || code.code == "verification_failed");
    (
        stop_reason_for(terminal, unverified),
        verification_status_name(verdict, unverified),
    )
}

/// ACP's stop reason for a finished turn, from the harness's own terminal state.
///
/// ACP has one stop reason for "the turn ended and here is the text" (`end_turn`), one for a
/// refusal (`refusal`), and one each for a cancel and a budget stop. `delivered_unverified` —
/// the W30-N07 fifth state — ends like a completed turn does, because it does have an answer:
/// it is neither a refusal nor a completion, and calling it `refusal` would tell the client the
/// turn produced nothing. What it does *not* claim travels in `_meta`: the real
/// `terminalState`, its own reason code, and `verification: "not_requested"`.
fn stop_reason_for(terminal: TerminalState, unverified: bool) -> &'static str {
    match terminal {
        TerminalState::Completed => "end_turn",
        TerminalState::DeliveredUnverified => "end_turn",
        TerminalState::Cancelled => "cancelled",
        TerminalState::BudgetExhausted => "max_tokens",
        // A failed turn that nevertheless delivered an answer: `refusal` would hide the answer,
        // and `_meta.verification` records that nothing judged the work.
        TerminalState::Failed if unverified => "end_turn",
        TerminalState::Failed => "refusal",
    }
}

/// The verifier's verdict as a machine field — the verdict itself, not merely "a verdict exists".
///
/// `verification_verdict.is_some()` used to answer `"verified"` here, so a turn whose verifier
/// said `failed`, `inconclusive` or `manual_required` was reported to the ACP client as
/// independently verified — the one claim this field exists to keep honest. The vocabulary is
/// the one-shot summary's (`main.rs::verification_status_name`), with `not_requested` where that
/// one says `not_run`: on this surface the client can tell "no judgment was ever asked for"
/// (including the fifth state) from "a judgment was attempted and could not finish".
fn verification_status_name(verdict: Option<Verdict>, unverified: bool) -> &'static str {
    match verdict {
        Some(Verdict::Verified) => "verified",
        Some(Verdict::Failed) => "failed",
        Some(Verdict::Inconclusive) => "inconclusive",
        // A verdict only the user can give. Nobody has decided yet, which is not a pass.
        Some(Verdict::ManualRequired) => "manual_required",
        // No verdict *and* a reason code saying verification was attempted and stopped short:
        // "nothing was asked for" would be false.
        None if unverified => "inconclusive",
        None => "not_requested",
    }
}

/// The stop reason for a turn this gateway only has the *record* of (a reconnect). No in-process
/// verdict is available here, so it reads the terminal's own name — and the fifth one
/// (`delivered_unverified`) is an answer that was delivered, not a refusal.
fn stop_reason(terminal: &str) -> &'static str {
    match terminal {
        "completed" => "end_turn",
        "delivered_unverified" => "end_turn",
        "cancelled" => "cancelled",
        "budget_exhausted" => "max_tokens",
        _ => "refusal",
    }
}

/// Cancels the turn this session is running. `false` means there was no such session.
fn cancel_session(harness: &Harness, sessions: &Sessions, session_id: &str) {
    let prompt = sessions.lock().ok().and_then(|map| {
        let session = map.get(session_id)?;
        let turn_id = session.running.as_deref()?;
        Some((session.identity.with_turn(turn_id), session.cancel.clone()))
    });
    if let Some((identity, token)) = prompt {
        if let Some(turn_id) =
            harness
                .inner
                .settlement
                .request_prompt_stop(harness.store(), &identity, &token)
        {
            harness.close_child_tasks(&turn_id);
        }
    }
}

/// Text in, and the *name* of the first block this build cannot carry.
/// One inline picture as a client sent it, decoded but not yet written anywhere.
struct InlineImage {
    /// The mime the bytes actually are — established by decoding, never taken from what the
    /// client declared.
    mime: String,
    bytes: Vec<u8>,
}

/// What one `session/prompt` carried, before anything is written to disk or run.
struct ReadPrompt {
    text: String,
    images: Vec<InlineImage>,
}

/// Why a block could not be carried.
///
/// One name per fault class, because §16.7 requires a client to be able to tell them apart by
/// reading only the reply: "this build does not read images", "your payload is not base64",
/// "your picture is cut in half" and "your file is not the format you declared" call for four
/// different reactions from whoever sent them. Collapsing them into one string makes the first
/// indistinguishable from the rest, which is the same class of lie as a simulated success.
enum PromptFault {
    Unsupported(String),
    EmptyImage,
    NotBase64,
    NotAnImage,
    MimeMismatch { declared: String, actual: String },
    Undecodable(String),
    TooLarge { bytes: u64 },
}

impl PromptFault {
    /// The value a client reads in `error.data.unsupported`.
    fn kind(&self) -> String {
        match self {
            PromptFault::Unsupported(kind) => kind.clone(),
            PromptFault::EmptyImage => "image.empty".to_string(),
            PromptFault::NotBase64 => "image.base64".to_string(),
            PromptFault::NotAnImage => "image.not_an_image".to_string(),
            PromptFault::MimeMismatch { .. } => "image.mime_mismatch".to_string(),
            PromptFault::Undecodable(_) => "image.truncated".to_string(),
            PromptFault::TooLarge { .. } => "image.too_large".to_string(),
        }
    }

    /// The sentence a client reads in `error.message`.
    fn reason(&self) -> String {
        match self {
            PromptFault::Unsupported(kind) => format!("this harness cannot carry `{kind}`"),
            PromptFault::EmptyImage => {
                "the image block carries no bytes; nothing was run".to_string()
            }
            PromptFault::NotBase64 => {
                "the image block is not base64 (a character outside the alphabet, or padding \
                 before the end); nothing was run"
                    .to_string()
            }
            PromptFault::NotAnImage => {
                "the image block decodes, but its bytes are not a PNG, JPEG, GIF or WebP \
                 picture; nothing was run"
                    .to_string()
            }
            PromptFault::MimeMismatch { declared, actual } => format!(
                "the image block declares `{declared}` but its bytes are `{actual}`; nothing was run"
            ),
            PromptFault::Undecodable(detail) => format!(
                "the picture could not be decoded ({detail}); a truncated or corrupt file is \
                 refused instead of being sent; nothing was run"
            ),
            PromptFault::TooLarge { bytes } => format!(
                "the picture is {bytes} byte(s), over the {} byte per-image limit; nothing was run",
                pet_loop::MAX_ATTACHMENT_BYTES
            ),
        }
    }
}

/// Where a client's inline pictures are written so the turn can name them as attachments.
///
/// Workspace-relative and forward-slashed, because that is the only shape the turn's own
/// `TurnAttachment` accepts: the loop re-reads the file and re-digests its bytes, so a path it
/// cannot resolve inside the workspace is a picture that would never reach a request.
const STAGED_IMAGES_DIR: &str = "acp-images";

fn read_prompt(params: &Value) -> Result<ReadPrompt, PromptFault> {
    let blocks = params
        .get("prompt")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let mut text = String::new();
    let mut images: Vec<InlineImage> = Vec::new();
    for block in blocks {
        match block.get("type").and_then(Value::as_str) {
            Some("text") => {
                if let Some(chunk) = block.get("text").and_then(Value::as_str) {
                    if !text.is_empty() {
                        text.push('\n');
                    }
                    text.push_str(chunk);
                }
            }
            Some("image") => images.push(read_image_block(&block, images.len())?),
            Some(other) => return Err(PromptFault::Unsupported(format!("content.{other}"))),
            None => return Err(PromptFault::Unsupported("content.unknown".to_string())),
        }
    }
    Ok(ReadPrompt { text, images })
}

/// One image block, decoded and checked before anything is written.
///
/// The two checks a header read cannot do are the ones that matter here. Base64 has to be
/// base64, and the bytes have to *decode*: a 512×384 PNG with its pixel data cut off passes
/// every header check there is, and an endpoint that receives it does not say "this picture is
/// broken" — it answers about whatever it invented.
fn read_image_block(block: &Value, index: usize) -> Result<InlineImage, PromptFault> {
    if index >= pet_loop::MAX_IMAGES_PER_TURN {
        return Err(PromptFault::Unsupported(format!(
            "content.image count: a turn carries at most {}",
            pet_loop::MAX_IMAGES_PER_TURN
        )));
    }
    let declared = block
        .get("mimeType")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .to_string();
    let data = block
        .get("data")
        .and_then(Value::as_str)
        .unwrap_or_default();
    let bytes = pet_kernel::base64::decode(data).map_err(|fault| match fault {
        pet_kernel::base64::Base64Fault::Empty => PromptFault::EmptyImage,
        _ => PromptFault::NotBase64,
    })?;
    if bytes.len() as u64 > pet_loop::MAX_ATTACHMENT_BYTES {
        return Err(PromptFault::TooLarge {
            bytes: bytes.len() as u64,
        });
    }
    let actual = pet_kernel::media::verify_decodes(&bytes).map_err(|refusal| match refusal {
        pet_kernel::media::ImageRefusal::NotAnImage => PromptFault::NotAnImage,
        other => PromptFault::Undecodable(other.reason(bytes.len() as u64)),
    })?;
    if !declared.is_empty() && declared != actual {
        return Err(PromptFault::MimeMismatch {
            declared,
            actual: actual.to_string(),
        });
    }
    Ok(InlineImage {
        mime: actual.to_string(),
        bytes,
    })
}

/// Writes a submission's pictures into the workspace and describes them for the turn.
///
/// The directory is per submission, which is what keeps one prompt's pictures from being
/// mistaken for another's and what lets a submission that never reached a turn be cleaned up
/// by name. Nothing here decides whether the model can see a picture — that is the provider's
/// declaration, resolved by the turn and reported in its `_meta`.
fn stage_images(
    workspace: &std::path::Path,
    tag: &str,
    images: &[InlineImage],
) -> Result<Vec<pet_loop::TurnAttachment>, String> {
    if images.is_empty() {
        return Ok(Vec::new());
    }
    let dir = workspace.join(STAGED_IMAGES_DIR).join(tag);
    std::fs::create_dir_all(&dir).map_err(|error| {
        format!(
            "the submitted pictures could not be staged ({}); nothing was run",
            error.kind()
        )
    })?;
    let mut staged = Vec::with_capacity(images.len());
    for (index, image) in images.iter().enumerate() {
        let extension = match image.mime.as_str() {
            "image/jpeg" => "jpg",
            "image/gif" => "gif",
            "image/webp" => "webp",
            _ => "png",
        };
        let name = format!("image-{index}.{extension}");
        let path = dir.join(&name);
        std::fs::write(&path, &image.bytes).map_err(|error| {
            format!(
                "the submitted picture could not be written ({}); nothing was run",
                error.kind()
            )
        })?;
        staged.push(pet_loop::TurnAttachment {
            kind: pet_loop::AttachmentKind::Image,
            path: format!("{STAGED_IMAGES_DIR}/{tag}/{name}"),
            bytes: image.bytes.len() as u64,
            sha256: Some(pet_kernel::canonical::sha256_digest(&image.bytes)),
        });
    }
    Ok(staged)
}

struct AcpDisplay {
    session_id: String,
    out: mpsc::UnboundedSender<Value>,
    /// The store this gateway already owns, for the two reads a tool frame needs: a call's
    /// arguments and nothing else. This path still writes nothing.
    store: pet_store::Store,
    /// What this harness noticed about the running turn, in the order it noticed it. Read
    /// once, when the turn's reply is built (see [`AcpDisplay::diagnostic`]).
    diagnostics: Arc<Mutex<Vec<Value>>>,
    /// Whether this client advertised ACP's `session.compaction` capability. ACP says the
    /// compaction updates may only go to a client that did, so a false here is a silence,
    /// not a fallback to some other frame.
    compaction: bool,
    /// How many of this turn's `ModelMessage` records have been published so far. One
    /// published message is one ACP message, so this is what makes the chunks of one answer
    /// share a `messageId` and the chunks of the next one name a different one.
    messages: AtomicU64,
}

/// The collected notices, as a JSON array for the reply's `_meta`.
fn diagnostics_snapshot(diagnostics: &Arc<Mutex<Vec<Value>>>) -> Value {
    diagnostics
        .lock()
        .map(|notes| Value::Array(notes.clone()))
        .unwrap_or_else(|_| Value::Array(Vec::new()))
}

impl AcpDisplay {
    /// One tool call's life, as ACP's `tool_call` → `tool_call_update` frames.
    ///
    /// The harness records a call in three durable steps — the call (written before any
    /// authorization), the transition to `started`, and the result — and ACP has a frame
    /// for each. Before this, the only thing a client ever saw about a tool was the
    /// permission card: a call that was auto-approved, denied, or failed left no trace on
    /// the wire at all, so a client could not show a step that began and ended.
    ///
    /// Everything here is a projection of a record that was already published; nothing is
    /// invented, and an event with no ACP frame is skipped rather than shaped into one.
    fn tool_frame(&self, event: &EventEnvelope) -> Option<Value> {
        match event.category {
            Category::ToolCall => self.tool_call_begun(event),
            Category::OperationTransition => self.tool_call_running(event),
            Category::ToolResult => self.tool_call_ended(event),
            _ => None,
        }
    }

    /// The `tool_call` record, as ACP's `tool_call` frame.
    ///
    /// Status is ACP's `pending`: the call is durable and the permission decision has not
    /// been made yet — "hasn't started running because the input is awaiting approval" is
    /// ACP's own definition of that word. `kind` is the effect class in ACP's vocabulary,
    /// and `title` carries the tool plus the target it names, which is the argument summary
    /// a person reads.
    fn tool_call_begun(&self, event: &EventEnvelope) -> Option<Value> {
        let payload = &event.payload;
        let tool_call_id = payload.get("operationId").and_then(Value::as_str)?;
        let tool = payload
            .get("toolName")
            .and_then(Value::as_str)
            .unwrap_or("tool");
        let target = payload
            .pointer("/target/normalizedTarget")
            .and_then(Value::as_str)
            .filter(|target| !target.is_empty());
        let title = match target {
            Some(target) => format!("{tool} {target}"),
            None => tool.to_string(),
        };
        let arguments = payload.get("argumentsRef");
        let arguments_bytes = arguments
            .and_then(|reference| reference.get("totalBytes"))
            .and_then(Value::as_u64)
            .unwrap_or(0);
        let inline = inline_arguments(arguments, &self.store);
        let mut update = json!({
            "sessionUpdate": "tool_call",
            "toolCallId": tool_call_id,
            "title": title,
            "name": tool,
            "kind": tool_kind(payload.get("effectClass").and_then(Value::as_str)),
            "status": "pending",
            "_meta": {
                "turnId": event.identity.turn_id,
                "effectClass": payload.get("effectClass").cloned().unwrap_or(Value::Null),
                "argumentsDigest": payload
                    .get("argumentsDigest")
                    .cloned()
                    .unwrap_or(Value::Null),
                "argumentsBytes": arguments_bytes,
                // Whether `rawInput` is the arguments themselves or was withheld for
                // size. A client that reads an absent `rawInput` as "nothing was passed"
                // would be wrong on exactly the calls that matter most.
                "argumentsInline": inline.is_some(),
            },
        });
        if let Some(input) = inline {
            update["rawInput"] = input;
        }
        Some(update)
    }

    /// The durable transition to `started`, as ACP's `tool_call_update`.
    ///
    /// Only `started`: the other transitions belong to the pair around it (`intent`,
    /// `authorized` before; `observed`, `committed` after), and reporting each as a status
    /// change would make one call look like four.
    fn tool_call_running(&self, event: &EventEnvelope) -> Option<Value> {
        let payload = &event.payload;
        if payload.get("toState").and_then(Value::as_str) != Some("started") {
            return None;
        }
        let tool_call_id = payload.get("operationId").and_then(Value::as_str)?;
        Some(json!({
            "sessionUpdate": "tool_call_update",
            "toolCallId": tool_call_id,
            "status": "in_progress",
            "_meta": {
                "turnId": event.identity.turn_id,
                "operationState": "started",
            },
        }))
    }

    /// The `tool_result` record, as ACP's `tool_call_update` with a terminal status.
    ///
    /// ACP has four statuses and the harness has five outcomes, so the mapping is stated
    /// rather than guessed: `succeeded` is `completed`; everything else is `failed`,
    /// because a call that did not succeed is not completed and `failed` is the only
    /// non-success terminal ACP offers. The real outcome travels in `_meta.outcome`, so
    /// `outcome_unknown` — "nobody knows whether this happened" — is never read as "it
    /// failed safely", and `cancelled_quiescent` keeps its own name too.
    ///
    /// The output *bytes* stay in the store: the frame carries what the tool said about
    /// itself plus the digests, not a second copy of the log.
    fn tool_call_ended(&self, event: &EventEnvelope) -> Option<Value> {
        let payload = &event.payload;
        let tool_call_id = payload.get("operationId").and_then(Value::as_str)?;
        let outcome = payload
            .get("outcome")
            .and_then(Value::as_str)
            .unwrap_or("failed");
        let status = if outcome == "succeeded" {
            "completed"
        } else {
            "failed"
        };
        Some(json!({
            "sessionUpdate": "tool_call_update",
            "toolCallId": tool_call_id,
            "status": status,
            "content": [{
                "type": "content",
                "content": {"type": "text", "text": result_text(payload)},
            }],
            "_meta": {
                "turnId": event.identity.turn_id,
                "outcome": outcome,
                "pairState": payload.get("pairState").cloned().unwrap_or(Value::Null),
                "errorClass": payload.get("errorClass").cloned().unwrap_or(Value::Null),
                "exitCode": payload.get("exitCode").cloned().unwrap_or(Value::Null),
                "truncated": payload.get("truncated").cloned().unwrap_or(Value::Null),
                "outputDigest": payload.get("outputDigest").cloned().unwrap_or(Value::Null),
            },
        }))
    }

    /// The durable `context_compaction` record, as ACP's own `compaction_update`.
    ///
    /// ACP names this situation itself — an ID-addressed compaction with a lifecycle status
    /// and a user-displayable summary — so a cut this harness made travels as that update
    /// instead of being re-told as an agent message. The caller has already checked that the
    /// client advertised `session.compaction`; ACP forbids the frame otherwise.
    ///
    /// The frame is built by [`compaction_update`], which the replay path calls too: a live
    /// cut and the same cut read back after a reconnect must be the same frame, because a
    /// client that reconnects patches the entity its `compactionId` names.
    fn compaction_frame(&self, event: &EventEnvelope) -> Option<Value> {
        compaction_update(event, &self.store)
    }

    /// One `session/update` frame, when this record has one.
    fn send_frame(&self, update: Option<Value>) {
        let Some(update) = update else {
            return;
        };
        let _ = self.out.send(json!({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"sessionId": self.session_id, "update": update},
        }));
    }
}

/// One durable `context_compaction` record as ACP's `compaction_summary_chunk`.
///
/// ACP has two channels for a cut, and this is the second one: the content appended to the
/// compaction's retained summary, addressed by the same `compactionId` the update uses. That
/// id is the point — it is what makes this text *the cut's*. Which is why this frame is built
/// from the record and sent when the record is published, not while the summary request is
/// streaming: before the record exists this build has no id to attribute the words to, and a
/// chunk under an id of its own would file one cut's summary under two entities.
///
/// `None` for any other category, and `None` for a record whose summary blob this process
/// cannot read: the chunk channel carries the text and nothing else, so a cut with no
/// reachable summary says so through the update's absent `summary` instead of appending an
/// empty block here.
fn compaction_summary_chunk(event: &EventEnvelope, store: &pet_store::Store) -> Option<Value> {
    if event.category != Category::ContextCompaction {
        return None;
    }
    let text = summary_text(event.payload.get("summaryRef"), store)?;
    Some(json!({
        "sessionUpdate": "compaction_summary_chunk",
        "compactionId": event.event_id,
        "content": {"type": "text", "text": text},
        "_meta": {"turnId": event.identity.turn_id},
    }))
}

/// One durable `context_compaction` record as ACP's `compaction_update`.
///
/// The status is `completed` because the record is the cut being *finished*: the summary
/// blob and the range are already durable when this frame is built, and a compaction this
/// harness starts and never finishes leaves no record to report. `compactionId` is the
/// record's own event id, which is stable across a restart, so a client that reads the same
/// cut twice patches one entity instead of creating a second.
///
/// `None` for a record of any other category. The capability check is the caller's: ACP
/// says this frame may only go to a client that advertised `session.compaction`, and both
/// callers (the live sink and the replay) hold that decision already.
fn compaction_update(event: &EventEnvelope, store: &pet_store::Store) -> Option<Value> {
    if event.category != Category::ContextCompaction {
        return None;
    }
    let payload = &event.payload;
    let mut update = json!({
        "sessionUpdate": "compaction_update",
        "compactionId": event.event_id,
        "status": "completed",
        "_meta": {
            "turnId": event.identity.turn_id,
            "reason": payload.get("reason").cloned().unwrap_or(Value::Null),
            "contextRevision": payload
                .get("contextRevision")
                .cloned()
                .unwrap_or(Value::Null),
            "eventRange": payload.get("eventRange").cloned().unwrap_or(Value::Null),
        },
    });
    // The summary is the point of the frame, but a record whose blob is unreachable from
    // this process is still a compression that happened: the frame then states the cut
    // without claiming a summary it could not read.
    if let Some(text) = summary_text(payload.get("summaryRef"), store) {
        update["summary"] = json!([{"type": "text", "text": text}]);
    }
    Some(update)
}

impl DisplaySink for AcpDisplay {
    fn display(&self, update: DisplayUpdate<'_>) {
        // A compaction's summary is not the agent speaking. The loop states the purpose
        // (`DisplayPurpose`) because nothing about the bytes says it: an answer and a
        // summary are both text from the same model on the same channel. Until this
        // existed, a turn that cut its history sent the summariser's JSON to the client as
        // `agent_message_chunk` — nine assistant messages on the wire for six published
        // ones. The text is not dropped: the cut's own record carries it, and it is sent as
        // `compaction_summary_chunk` under the `compactionId` the record names. Nothing is
        // sent for this stream here, because at streaming time that id does not exist yet.
        if update.purpose == DisplayPurpose::CompactionSummary {
            return;
        }
        // ACP's own split, both halves: the answer is `agent_message_chunk`, and the model's
        // reasoning is `agent_thought_chunk`. Reasoning used to be dropped here while that
        // frame carried this harness's diagnostics instead — the one thing it must not be.
        let (kind, prefix) = match update.stream {
            DisplayStream::AssistantText => ("agent_message_chunk", "msg"),
            DisplayStream::AssistantReasoning => ("agent_thought_chunk", "thought"),
            // A tool's bytes already travel as the `tool_call` / `tool_call_update` frames the
            // durable records produce. A third copy on this channel would be a second story
            // about the same bytes, told in a different vocabulary.
            DisplayStream::ToolOutput => return,
        };
        if update.delta.is_empty() {
            return;
        }
        // ACP's `ContentChunk.messageId`: every chunk of one message shares it, and a change
        // means a new message started. Both halves of the split are their own message — the
        // thought is not the answer — so the two never share an id. The message number is the
        // published `ModelMessage` count ([`AcpDisplay::durable`] advances it), which is the
        // same unit `session/load` replays one frame per.
        let message_id = format!(
            "{prefix}:{}:{}",
            update.identity.turn_id.as_deref().unwrap_or("turn"),
            self.messages.load(Ordering::SeqCst).saturating_add(1)
        );
        let _ = self.out.send(json!({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": self.session_id,
                "update": {
                    "sessionUpdate": kind,
                    "content": {"type": "text", "text": update.delta},
                    "messageId": message_id,
                },
            },
        }));
    }

    /// A notice from the harness, collected for the reply's `_meta.diagnostics`.
    ///
    /// It used to be sent as `agent_thought_chunk`, which is ACP's name for the *model's*
    /// reasoning: every client therefore rendered "7 facts were not durably recorded" as the
    /// agent thinking it. ACP has no notice frame, so the honest place is the turn's own
    /// machine fields — attributed (`turnId`) and read by anyone who renders warnings.
    fn diagnostic(&self, identity: &Identity, kind: &str, note: &str) {
        if let Ok(mut notes) = self.diagnostics.lock() {
            notes.push(json!({
                "kind": kind,
                "note": note,
                "turnId": identity.turn_id,
            }));
        }
    }

    /// The durable half: every published record of this turn passes here, and the ones that
    /// ACP has a frame for become session updates.
    fn durable(&self, event: &EventEnvelope) {
        // One published `ModelMessage` is one ACP message: the chunks that followed it are
        // its own, and the next round's chunks carry the next `messageId`.
        if event.category == Category::ModelMessage {
            self.messages.fetch_add(1, Ordering::SeqCst);
        }
        // ACP says both compaction frames may only go to a client that advertised
        // `session.compaction`; for anyone else a cut is silence on those channels, and
        // there is no second frame this gateway would dress the same fact up as.
        if self.compaction {
            // A cut states itself on two of ACP's channels, under one id: the entity with
            // its lifecycle and its complete retained summary, then the content that
            // summary consists of. The update goes first because it is the record's own
            // statement (status, range, summary); the chunk appends to the entity it just
            // named — the same text, on the channel ACP reserves for it. Sending it here
            // rather than while the summary request streamed is what makes the id the
            // record's: before the record exists there is no id to attribute the words to.
            self.send_frame(self.compaction_frame(event));
            self.send_frame(compaction_summary_chunk(event, &self.store));
        }
        self.send_frame(self.tool_frame(event));
    }
}

/// An effect class in ACP's `ToolKind` vocabulary.
///
/// ACP's own list is closed and this harness's effect classes are not the same list, so
/// this is a translation with a stated destination for each: `desktop` has no ACP kind and
/// becomes `other`, which is ACP's documented default rather than a claim about the tool.
fn tool_kind(effect_class: Option<&str>) -> &'static str {
    match effect_class {
        Some("read") => "read",
        Some("write") => "edit",
        Some("delete") => "delete",
        Some("network") => "fetch",
        Some("execute") => "execute",
        _ => "other",
    }
}

/// A tool call's arguments, when one frame can carry them.
///
/// `None` means the bytes are not inlined — either the record says they are larger than
/// [`MAX_INLINE_ARGUMENTS`], or the blob is not reachable from this process. The frame
/// states which of the two it was, so an absent `rawInput` is never read as "no arguments".
fn inline_arguments(reference: Option<&Value>, store: &pet_store::Store) -> Option<Value> {
    let reference = reference?;
    let total = reference
        .get("totalBytes")
        .and_then(Value::as_u64)
        .unwrap_or(0);
    if total > MAX_INLINE_ARGUMENTS {
        return None;
    }
    let digest = reference.get("digest").and_then(Value::as_str)?;
    let bytes = store.get_blob(digest).ok()?;
    if bytes.len() as u64 > MAX_INLINE_ARGUMENTS {
        return None;
    }
    serde_json::from_slice(&bytes).ok()
}

/// The text of a compaction's summary, read from the blob the record names.
///
/// The blob is the summary *document* (`pet_context::summary_document`), whose `text` is the
/// human-readable summary. `None` means the bytes are not reachable from this process or the
/// document does not carry a text — never that the summary was empty.
fn summary_text(reference: Option<&Value>, store: &pet_store::Store) -> Option<String> {
    let digest = reference?.get("digest").and_then(Value::as_str)?;
    let bytes = store.get_blob(digest).ok()?;
    let document: Value = serde_json::from_slice(&bytes).ok()?;
    document
        .get("text")
        .and_then(Value::as_str)
        .filter(|text| !text.trim().is_empty())
        .map(str::to_string)
}

/// What the tool said about itself, in the same words the model-facing history uses.
fn result_text(payload: &Value) -> String {
    if let Some(summary) = payload.get("summary").and_then(Value::as_str) {
        if !summary.is_empty() {
            return summary.to_string();
        }
    }
    if let Some(class) = payload.get("errorClass").and_then(Value::as_str) {
        return format!("[the tool did not produce output: {class}]");
    }
    if payload.get("outputRef").is_some() {
        return "[the tool returned output; its bytes are in the store]".to_string();
    }
    "[the tool did not produce output]".to_string()
}

/// Bridges harness approvals to ACP's `session/request_permission`.
///
/// The client is the only thing that can answer, so when it does not, the answer is a refusal —
/// never a default allow. That is the same rule the RPC transport uses for approvals, expressed
/// in ACP's vocabulary.
struct AcpApprovals {
    session_id: String,
    out: mpsc::UnboundedSender<Value>,
    pending: Pending,
    next_request: Arc<AtomicU64>,
}

/// Removes a permission request from the pending table on whichever path leaves
/// [`AcpApprovals::request`] — including a drop by the loop's own cancel race.
struct PendingRelease {
    pending: Pending,
    id: String,
}

impl Drop for PendingRelease {
    fn drop(&mut self) {
        if let Ok(mut map) = self.pending.lock() {
            map.remove(&self.id);
        }
    }
}

impl ApprovalBroker for AcpApprovals {
    fn request<'a>(
        &'a self,
        request: pet_loop::ApprovalRequest,
    ) -> pet_kernel::ports::BoxFut<'a, ApprovalReply> {
        Box::pin(async move {
            let number = self.next_request.fetch_add(1, Ordering::SeqCst);
            let id = json!(number);
            let identity = request.identity.to_value();
            let (tx, rx) = oneshot::channel();
            if let Ok(mut map) = self.pending.lock() {
                map.insert(id.to_string(), tx);
            }
            // Every exit from this future — an answer, the timeout, the turn's cancel token
            // winning the loop's own race, or this future being dropped when the turn ends —
            // releases the table entry. A sender left behind is a card nobody can answer.
            let _release = PendingRelease {
                pending: Arc::clone(&self.pending),
                id: id.to_string(),
            };
            let sent = self.out.send(json!({
                "jsonrpc": "2.0",
                "id": id,
                // ACP's own vocabulary for "may I": the client sees one card.
                "method": "session/request_permission",
                "params": {
                    "sessionId": self.session_id,
                    "toolCall": {
                        // The id the `tool_call` / `tool_call_update` frames already use. A
                        // client attaches this card to the row it is showing by that id; the
                        // gateway's own request id names nothing the client has ever seen.
                        "toolCallId": request.operation_id.clone(),
                        "title": request.summary.clone(),
                        // The whole answerability of an approval: which process, which
                        // session, which branch, which turn, which operation, which revision
                        // of the permission policy, and until when.
                        "_meta": {
                            "identity": identity,
                            "tool": request.tool_name,
                            "requestId": request.request_id,
                            "operationId": request.operation_id,
                            "approvalRevision": request.approval_revision,
                            "notificationId": request.notification_id,
                            "expiresAt": request.expires_at,
                            "targetDigest": request.target_digest,
                            "normalizedTarget": request.normalized_target,
                        },
                    },
                    "options": [
                        {"optionId": "allow", "name": "允许这一步", "kind": "allow_once"},
                        {"optionId": "reject", "name": "拒绝", "kind": "reject_once"},
                    ],
                },
            }));
            let decision = if sent.is_err() {
                ApprovalDecision::Deny
            } else {
                // Bounded: a gateway that waited forever would hold the turn's lease until the
                // process died, and "the client stopped answering" is not "the user approved".
                match tokio::time::timeout(Duration::from_secs(120), rx).await {
                    Ok(Ok(answer)) => match answer["result"]["outcome"]["optionId"].as_str() {
                        Some("allow") => ApprovalDecision::Allow,
                        _ => ApprovalDecision::Deny,
                    },
                    Ok(Err(_)) => ApprovalDecision::Deny,
                    Err(_) => ApprovalDecision::Expired,
                }
            };
            ApprovalReply {
                reason: None,
                responder_connection_id: None,
                decision,
                responded_at: pet_kernel::time::now_rfc3339_millis(),
                // ACP has no "the user typed it themselves" notion in this gateway: the client
                // answered on the user's behalf, and the record says exactly that.
                responded_by: pet_kernel::event::RespondedBy::Policy,
            }
        })
    }
}

fn reply(out: &mpsc::UnboundedSender<Value>, id: Option<Value>, result: Value) {
    let Some(id) = id else { return };
    let _ = out.send(json!({"jsonrpc": "2.0", "id": id, "result": result}));
}

fn send_error(
    out: &mpsc::UnboundedSender<Value>,
    id: Option<Value>,
    code: i64,
    message: &str,
    data: Option<Value>,
) {
    let id = id.unwrap_or(Value::Null);
    let mut error = json!({"code": code, "message": message});
    if let Some(data) = data {
        error["data"] = data;
    }
    let _ = out.send(json!({"jsonrpc": "2.0", "id": id, "error": error}));
}

#[cfg(test)]
mod tests {
    //! The frames this gateway builds from a record, tested where they are built.
    //!
    //! These are the facts a wire test reaches only the long way around: "the client never
    //! advertised the capability" is a silence — the kind of thing an absence-only assertion
    //! would pass for the wrong reason — and the frame's shape is easier to state here than
    //! to dig out of a transcript. (The record itself *can* now be produced end to end:
    //! `ScriptedTurn::fail_with` states the `RequestRejected` class that
    //! `pet_kernel::overflow::classify` reads as a window overrun, so a scripted model can
    //! make a turn compact. `tests/acp_compaction_roundtrip.rs` is that path.)

    use super::*;
    use pet_kernel::event::Watermark;
    use pet_kernel::FsyncScope;

    fn identity() -> Identity {
        let mut identity = Identity::new(
            "profile:test",
            "instance:test",
            1,
            "backend:test",
            "session:acp-1",
            "branch:main",
        );
        identity.turn_id = Some("turn:acp2-test".to_string());
        identity
    }

    #[tokio::test(start_paused = true)]
    async fn permission_timeout_expires_but_a_closed_channel_denies() {
        let (out, mut frames) = mpsc::unbounded_channel();
        let broker = AcpApprovals {
            session_id: identity().session_id,
            out,
            pending: Pending::default(),
            next_request: Arc::new(AtomicU64::new(1)),
        };
        let request = || pet_loop::ApprovalRequest {
            identity: identity(),
            request_id: "request:permission".into(),
            operation_id: "operation:write".into(),
            approval_revision: 1,
            expires_at: "2026-12-18T00:02:00Z".into(),
            target_digest: "digest".into(),
            summary: "write".into(),
            notification_id: "notification:permission".into(),
            tool_name: "fs.write".into(),
            normalized_target: "out.txt".into(),
            delegation: None,
        };
        let mut reply = broker.request(request());
        assert!(futures_util::FutureExt::now_or_never(&mut reply).is_none());
        let frame = frames.recv().await.unwrap();
        assert_eq!(frame["method"], "session/request_permission");
        tokio::time::advance(Duration::from_secs(119)).await;
        assert!(futures_util::FutureExt::now_or_never(&mut reply).is_none());
        tokio::time::advance(Duration::from_secs(1)).await;
        assert_eq!(reply.await.decision, ApprovalDecision::Expired);
        assert!(broker.pending.lock().unwrap().is_empty());

        let mut reply = broker.request(request());
        assert!(futures_util::FutureExt::now_or_never(&mut reply).is_none());
        broker.pending.lock().unwrap().clear();
        assert_eq!(reply.await.decision, ApprovalDecision::Deny);
        drop(frames);
        assert_eq!(
            broker.request(request()).await.decision,
            ApprovalDecision::Deny
        );
        assert!(broker.pending.lock().unwrap().is_empty());
    }

    fn open_store(label: &str) -> pet_store::Store {
        let root =
            std::env::temp_dir().join(format!("pet-acp-unit-{label}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&root);
        pet_store::Store::open(pet_store::StoreOptions::new(
            root,
            "profile:test",
            "instance:test",
            1,
        ))
        .expect("the store opens")
    }

    fn envelope(category: Category, payload: Value) -> EventEnvelope {
        EventEnvelope {
            event_id: "event:test-1".to_string(),
            schema_version: "1".to_string(),
            category,
            identity: identity(),
            sequence: 7,
            watermark: Watermark::durable(
                "2026-01-01T00:00:00.000Z",
                "transaction:test",
                FsyncScope::ProcessKill,
            ),
            recorded_at: "2026-01-01T00:00:00.000Z".to_string(),
            payload,
        }
    }

    /// A `context_compaction` record as the loop really writes it, with its summary document
    /// in the store — the record `AcpDisplay::durable` receives on a cut it made itself.
    fn compaction(store: &pet_store::Store, text: &str) -> EventEnvelope {
        let bytes = json!({
            "kind": "context_compaction_summary",
            "schemaVersion": "g1-context-v1",
            "text": text,
        })
        .to_string();
        let reference = store.put_blob(bytes.as_bytes()).expect("the summary blob");
        let reference = serde_json::to_value(reference).expect("a blob reference");
        envelope(
            Category::ContextCompaction,
            json!({
                "contextRevision": 3,
                "cacheEpoch": "epoch:2",
                "reason": "overflow",
                "summaryRef": reference,
                "eventRange": {"fromSequence": 1, "toSequence": 6},
                "losslessPointer": {"eventRangeStart": 1, "eventRangeEnd": 6},
                "splitsToolPair": false,
            }),
        )
    }

    fn wired(
        store: pet_store::Store,
        compaction: bool,
    ) -> (Arc<AcpDisplay>, mpsc::UnboundedReceiver<Value>) {
        let (out, frames) = mpsc::unbounded_channel();
        let display = AcpDisplay {
            session_id: "session:acp-1".to_string(),
            out,
            store,
            diagnostics: Arc::new(Mutex::new(Vec::new())),
            compaction,
            messages: AtomicU64::new(0),
        };
        (Arc::new(display), frames)
    }

    fn kinds(frames: &mut mpsc::UnboundedReceiver<Value>) -> Vec<String> {
        let mut kinds = Vec::new();
        while let Ok(frame) = frames.try_recv() {
            kinds.push(
                frame["params"]["update"]["sessionUpdate"]
                    .as_str()
                    .unwrap_or_default()
                    .to_string(),
            );
        }
        kinds
    }

    #[test]
    fn a_compaction_reaches_only_a_client_that_advertised_the_capability() {
        let store = open_store("gate");
        let event = compaction(&store, "the first six records, summarised");
        // The same record, twice: once to a client that asked for ACP's compaction updates,
        // once to a client that did not.
        let (asked, mut asked_frames) = wired(store.clone(), true);
        asked.durable(&event);
        let (unasked, mut unasked_frames) = wired(store, false);
        unasked.durable(&event);
        assert_eq!(
            kinds(&mut asked_frames),
            vec![
                "compaction_update".to_string(),
                "compaction_summary_chunk".to_string()
            ],
            "ACP's own two channels for one cut, and not a second telling of it: the entity, \
             then the content its summary consists of"
        );
        assert_eq!(
            kinds(&mut unasked_frames),
            Vec::<String>::new(),
            "a client that never advertised `session.compaction` must not be sent either frame"
        );
    }

    #[test]
    fn the_compaction_frame_carries_the_id_the_status_and_the_summary() {
        let store = open_store("frame");
        let event = compaction(&store, "the first six records, summarised");
        let (sink, mut frames) = wired(store, true);
        sink.durable(&event);
        let frame = frames.try_recv().expect("one frame").clone();
        let update = &frame["params"]["update"];
        assert_eq!(frame["params"]["sessionId"], json!("session:acp-1"));
        assert_eq!(update["sessionUpdate"], json!("compaction_update"));
        assert_eq!(
            update["compactionId"],
            json!("event:test-1"),
            "the record's own id: stable across a restart, unique within the session"
        );
        assert_eq!(
            update["status"],
            json!("completed"),
            "the durable record is the cut being finished"
        );
        assert_eq!(
            update["summary"],
            json!([{"type": "text", "text": "the first six records, summarised"}]),
            "the summary the record's blob holds, as ACP's content blocks"
        );
        assert_eq!(update["_meta"]["reason"], json!("overflow"));
        assert_eq!(update["_meta"]["contextRevision"], json!(3));
        assert_eq!(update["_meta"]["turnId"], json!("turn:acp2-test"));
        // The second frame of the same record: the same id, the same text, on the channel
        // ACP reserves for a compaction's content. Not a second entity and not a re-telling.
        let chunk = frames.try_recv().expect("the summary chunk")["params"]["update"].clone();
        assert_eq!(chunk["sessionUpdate"], json!("compaction_summary_chunk"));
        assert_eq!(
            chunk["compactionId"], update["compactionId"],
            "the chunk belongs to the cut the update named: {chunk}"
        );
        assert_eq!(
            chunk["content"],
            json!({"type": "text", "text": "the first six records, summarised"}),
            "one content block, appended: {chunk}"
        );
        assert!(frames.try_recv().is_err(), "two frames, one record");
    }

    #[test]
    fn a_record_with_no_reachable_summary_still_states_the_cut() {
        let store = open_store("nosummary");
        let event = envelope(
            Category::ContextCompaction,
            json!({
                "contextRevision": 4,
                "reason": "budget",
                "summaryRef": {"digest": "sha256:0000000000000000000000000000000000000000000000000000000000000000"},
            }),
        );
        let (sink, mut frames) = wired(store, true);
        sink.durable(&event);
        let update = frames.try_recv().expect("one frame")["params"]["update"].clone();
        assert_eq!(update["sessionUpdate"], json!("compaction_update"));
        assert!(
            update.get("summary").is_none(),
            "a summary it could not read is not stated as an empty one: {update}"
        );
    }

    /// A frame the loop would send while the model streams.
    fn chunk<'a>(
        identity: &'a Identity,
        stream: DisplayStream,
        delta: &'a str,
    ) -> DisplayUpdate<'a> {
        DisplayUpdate {
            identity,
            stream,
            purpose: DisplayPurpose::Answer,
            revision: 1,
            replace: false,
            delta,
            full_text: delta,
            complete: false,
        }
    }

    #[test]
    fn a_summary_stream_is_not_sent_as_an_agent_message() {
        let (sink, mut frames) = wired(open_store("summarystream"), true);
        let identity = identity();
        sink.display(DisplayUpdate {
            identity: &identity,
            stream: DisplayStream::AssistantText,
            purpose: DisplayPurpose::CompactionSummary,
            revision: 1,
            replace: false,
            delta: r#"{"unfinished":["the cut's own words"]}"#,
            full_text: r#"{"unfinished":["the cut's own words"]}"#,
            complete: false,
        });
        assert_eq!(
            kinds(&mut frames),
            Vec::<String>::new(),
            "the summary request is not the agent speaking, and this sink has no id to file \
             its text under yet: silence, not a message the person was never sent"
        );
        // The same bytes under the other purpose are an answer, so what decides is the fact
        // the loop states and not anything about the text.
        sink.display(chunk(
            &identity,
            DisplayStream::AssistantText,
            "the answer to that",
        ));
        assert_eq!(
            kinds(&mut frames),
            vec!["agent_message_chunk".to_string()],
            "an answer still streams"
        );
    }

    #[test]
    fn the_chunks_of_one_message_share_an_id_and_the_next_message_does_not() {
        let store = open_store("messageid");
        let (sink, mut frames) = wired(store, false);
        let identity = identity();
        sink.display(chunk(&identity, DisplayStream::AssistantText, "first "));
        // A published `ModelMessage` is the end of that message, so the next chunk starts one.
        sink.durable(&envelope(
            Category::ModelMessage,
            json!({"text": "unused here"}),
        ));
        sink.display(chunk(&identity, DisplayStream::AssistantText, "second"));
        let frame = |frames: &mut mpsc::UnboundedReceiver<Value>| -> Value {
            for _ in 0..10 {
                let frame = frames.try_recv().expect("frames");
                if frame["params"]["update"]["sessionUpdate"] == json!("agent_message_chunk") {
                    return frame;
                }
            }
            panic!("no agent_message_chunk");
        };
        let first = frame(&mut frames);
        let second = frame(&mut frames);
        let id_of = |frame: &Value| {
            frame["params"]["update"]["messageId"]
                .as_str()
                .expect("every chunk names its message")
                .to_string()
        };
        assert_ne!(
            id_of(&first),
            id_of(&second),
            "the second message is a different message: {first} vs {second}"
        );
        // Two chunks of the *same* message share one id, which the reasoning half must not
        // join: ACP's own v2 split treats the thought and the answer as separate messages.
        let (sink, mut frames) = wired(open_store("messageid2"), false);
        sink.display(chunk(&identity, DisplayStream::AssistantText, "a"));
        sink.display(chunk(&identity, DisplayStream::AssistantText, "b"));
        sink.display(chunk(&identity, DisplayStream::AssistantReasoning, "c"));
        let mut seen: Vec<(String, String)> = Vec::new();
        while let Ok(frame) = frames.try_recv() {
            let update = &frame["params"]["update"];
            seen.push((
                update["sessionUpdate"]
                    .as_str()
                    .unwrap_or_default()
                    .to_string(),
                id_of(&frame),
            ));
        }
        assert_eq!(seen.len(), 3, "{seen:?}");
        assert_eq!(
            seen[0].1, seen[1].1,
            "both halves of one answer are one message: {seen:?}"
        );
        assert_ne!(
            seen[1].1, seen[2].1,
            "the model's reasoning is its own message, not a piece of the answer: {seen:?}"
        );
    }

    /// A provider that panics exactly once, then answers from a script.
    ///
    /// The panic is the real failure shape this repo already supports on the RPC path
    /// (`exceptional_settlement.rs::PanicGate`); what it exercises here is the ACP task's
    /// own cleanup: the harness starts the settlement before the panic is rethrown, so
    /// the durable terminal is the harness's to write — the gateway's job is to answer
    /// the prompt that asked, name the failure while the record is still being written,
    /// and free the session again.
    struct PanicOnce {
        inner: Arc<pet_providers::ScriptedProvider>,
        calls: AtomicU64,
    }

    impl pet_kernel::ports::Provider for PanicOnce {
        fn provider_id(&self) -> &str {
            "test:panic-once"
        }
        fn model_limits(&self) -> Option<pet_kernel::ports::ModelLimits> {
            Some(pet_kernel::ports::ModelLimits {
                context_window: 131_072,
                max_output_tokens: 8_192,
            })
        }
        fn stream<'a>(
            &'a self,
            request: pet_kernel::ports::ProviderRequest,
            sink: &'a mut dyn pet_kernel::ports::ProviderSink,
            cancel: pet_kernel::CancelToken,
        ) -> pet_kernel::ports::BoxFut<
            'a,
            Result<pet_kernel::ports::ProviderOutcome, pet_kernel::ports::ProviderError>,
        > {
            if self.calls.fetch_add(1, Ordering::SeqCst) == 0 {
                return Box::pin(
                    async move { panic!("fixture provider panicked inside the turn") },
                );
            }
            self.inner.stream(request, sink, cancel)
        }
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn a_panicking_turn_answers_its_prompt_and_frees_the_session() {
        use pet_providers::{Script, ScriptedProvider, ScriptedTurn};

        let root = std::env::temp_dir().join(format!("pet-acp-panic-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(root.join("workspace")).unwrap();
        let provider = Arc::new(PanicOnce {
            inner: Arc::new(ScriptedProvider::new(Script::new(vec![
                ScriptedTurn::text("the next prompt runs"),
            ]))),
            calls: AtomicU64::new(0),
        });
        let harness = Arc::new(
            crate::Harness::open(crate::HarnessConfig::new(
                root.join("store"),
                root.join("workspace"),
            ))
            .expect("the harness opens")
            .with_provider(provider.clone()),
        );
        let mut identity = harness.instance_identity();
        identity.session_id = "session:acp-panic".to_string();
        identity.branch_id = SESSION_BRANCH.to_string();
        let sessions: Sessions = Arc::new(Mutex::new(HashMap::new()));
        sessions.lock().expect("sessions").insert(
            identity.session_id.clone(),
            Session {
                identity: identity.clone(),
                cancel: pet_kernel::CancelToken::new(),
                results: HashMap::new(),
                running: None,
                pending_failures: HashMap::new(),
            },
        );
        let pending: Pending = Arc::new(Mutex::new(HashMap::new()));
        let (out, mut frames) = mpsc::unbounded_channel::<Value>();
        let prompt = |id: u64, submission: &str, text: &str| {
            start_prompt(
                Arc::clone(&harness),
                sessions.clone(),
                pending.clone(),
                out.clone(),
                Arc::new(AtomicU64::new(1)),
                Arc::new(AtomicBool::new(false)),
                Some(json!(id)),
                identity.session_id.clone(),
                text.to_string(),
                Vec::new(),
                json!({"submissionId": submission}),
            );
        };
        async fn await_reply(frames: &mut mpsc::UnboundedReceiver<Value>, id: u64) -> Value {
            loop {
                let frame = frames.recv().await.expect("the gateway keeps its sender");
                if frame.get("id") == Some(&json!(id))
                    && (frame.get("result").is_some() || frame.get("error").is_some())
                {
                    return frame;
                }
            }
        }

        // Fix the window the retry lives in: the settlement worker cannot write the
        // terminal until this trigger is dropped, so the reply below lands strictly
        // before the record. No sleep and no 20-second race decide what happens next.
        let sql = rusqlite::Connection::open(pet_store::schema::db_path(&root.join("store")))
            .expect("open the store for the trigger");
        sql.execute_batch(
            "CREATE TRIGGER panic_window BEFORE INSERT ON events \
             WHEN NEW.category = 'turn_terminal' \
             BEGIN SELECT RAISE(ABORT, 'panic window'); END;",
        )
        .expect("the trigger is installed");

        prompt(7, "acp-panic-1", "panic once");
        let reply = tokio::time::timeout(Duration::from_secs(10), await_reply(&mut frames, 7))
            .await
            .expect("a panicking turn must still answer the prompt it was asked");
        assert_eq!(reply["result"]["stopReason"], "refusal", "{reply}");
        assert!(
            reply["result"]["_meta"]["error"]
                .as_str()
                .is_some_and(|error| error.contains("panic")),
            "the reply names the failure instead of pretending either way: {reply}"
        );
        assert_eq!(
            sessions
                .lock()
                .expect("sessions")
                .get(&identity.session_id)
                .and_then(|session| session.running.clone()),
            None,
            "the session must not stay busy after its turn panicked"
        );
        let turn = reply["result"]["_meta"]["turnId"]
            .as_str()
            .expect("the reply names the turn")
            .to_string();
        assert!(
            harness
                .store()
                .durable_turn_terminal(&identity.session_id, SESSION_BRANCH, &turn)
                .expect("read the turn's terminal")
                .is_none(),
            "the trigger must keep the record out of the store until it is dropped"
        );

        // The immediate retry, same submission id, same payload. The turn is admitted and
        // its record does not exist yet: the answer must be the failure the turn produced,
        // not the admission bookkeeping ("submission already completed").
        prompt(8, "acp-panic-1", "panic once");
        let retried = tokio::time::timeout(Duration::from_secs(10), await_reply(&mut frames, 8))
            .await
            .expect("the retry must be answered");
        assert_eq!(retried["result"]["stopReason"], "refusal", "{retried}");
        assert_eq!(
            retried["result"]["_meta"]["error"], reply["result"]["_meta"]["error"],
            "the retry repeats the real failure, not a replay bookkeeping error: {retried}"
        );
        assert_eq!(
            retried["result"]["_meta"]["turnId"], reply["result"]["_meta"]["turnId"],
            "the retry is about the same turn"
        );
        assert_eq!(retried["result"]["_meta"]["settlementPending"], true);
        assert_eq!(
            provider.calls.load(Ordering::SeqCst),
            1,
            "the retry must not run the turn a second time"
        );

        // Let the worker write, and wait on the worker's own end rather than on a clock:
        // the entry leaves the registry only after the terminal and its projection exist.
        sql.execute_batch("DROP TRIGGER panic_window;")
            .expect("the trigger is dropped");
        tokio::time::timeout(Duration::from_secs(10), async {
            while harness.inner.settlement.workers() != 0 {
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
        })
        .await
        .expect("the settlement worker must finish once the store accepts writes");
        let terminal = harness
            .store()
            .durable_turn_terminal(&identity.session_id, SESSION_BRANCH, &turn)
            .expect("read the turn's terminal")
            .expect("the panic must not cost the turn its durable terminal");
        assert_eq!(
            terminal.payload["terminalState"], "failed",
            "the panic settles as the turn's own failure state"
        );
        assert!(
            pet_rpc::Backend::running_turn(harness.as_ref(), &identity.session_id, SESSION_BRANCH,)
                .is_none(),
            "the settled turn must release the branch"
        );

        // Once the record exists it outranks the in-memory failure: the same submission
        // replays the durable terminal instead of the refusal.
        prompt(9, "acp-panic-1", "panic once");
        let replayed = tokio::time::timeout(Duration::from_secs(10), await_reply(&mut frames, 9))
            .await
            .expect("the replay must be answered");
        assert_eq!(replayed["result"]["_meta"]["replayed"], true, "{replayed}");
        assert_eq!(
            replayed["result"]["_meta"]["terminalState"], "failed",
            "the internal error must not overwrite the turn's own state: {replayed}"
        );
        assert_eq!(
            replayed["result"]["_meta"]["reasonCodes"][0]["code"], "internal_error",
            "the record, not the gateway, states why the turn ended: {replayed}"
        );
        assert_eq!(
            replayed["result"]["_meta"]["settlementPending"],
            Value::Null,
            "a record exists, so the pending refusal is no longer the answer: {replayed}"
        );

        prompt(10, "acp-panic-2", "the next prompt");
        let next = tokio::time::timeout(Duration::from_secs(10), await_reply(&mut frames, 10))
            .await
            .expect("a later prompt is accepted after the panicking one");
        assert_eq!(next["result"]["stopReason"], "end_turn", "{next}");
        drop(sql);
        drop(harness);
        let _ = std::fs::remove_dir_all(&root);
    }
}
