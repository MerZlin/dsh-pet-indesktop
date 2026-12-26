//! `ipc.schema.json` — adopted verbatim from the accepted contract
//! in G1-10: the declaration below is the single source, the JSON Schema and
//! the Python typed stub are generated from it.
//!
//! Source document: contracts/ipc.schema.json (frozen by G1-10).
use crate::schema::*;

pub fn build() -> Node {
    document(
        "https://petcore.example/contracts/ipc.schema.json",
        "G1-3 IPC v1 frame contract (JSON-RPC 2.0 over NDJSON)",
        one_of(vec![
                    def_ref("rpcRequest"),
                    def_ref("rpcSuccess"),
                    def_ref("rpcError"),
                    def_ref("eventNotification"),
                    def_ref("approvalRequestNotification"),
                    def_ref("questionRequestNotification"),
                    def_ref("scheduleHostRequestNotification"),
                    def_ref("serverNoticeNotification"),
                ])
                .describe("Wire shapes for one NDJSON frame of the Harness IPC. This schema pins structure only: method-to-result pairing, numeric relationships between cursor and high watermark, supersede arithmetic, retention policy and budget accounting are rule-level obligations listed in contracts/ipc-v1.md and exercised by fixtures/ipc/. The durable-event payload is deliberately NOT redefined here: a durable frame wraps the G1-2 envelope unchanged, so a second definition cannot drift away from events.schema.json.")
        ,
        {
            // The one Rust table of (errorName, code) pairs: `rpcError`'s enum,
            // its required field and its code->name pairing all derive from this list,
            // and `RpcCode::name` in pet-rpc is the producer that every frame carries.
            let error_pairs: [(&str, i64); 25] = [
                ("parse_error", -32700),
                ("invalid_request", -32600),
                ("method_not_found", -32601),
                ("invalid_params", -32602),
                ("internal_error", -32603),
                ("version_mismatch", -32001),
                ("protocol_violation", -32002),
                ("hello_required", -32003),
                ("hello_already_done", -32004),
                ("feature_unsupported", -32005),
                ("cursor_expired", -32010),
                ("epoch_changed", -32012),
                ("cursor_from_future", -32013),
                ("backpressure", -32020),
                ("connection_quota_exceeded", -32022),
                ("session_quota_exceeded", -32023),
                ("subscription_quota_exceeded", -32025),
                ("approval_quota_exceeded", -32026),
                ("frame_too_large", -32030),
                ("parse_depth_exceeded", -32031),
                ("framing_error", -32032),
                ("unauthorized", -32041),
                ("not_attached", -32042),
                ("approval_already_resolved", -32043),
                ("instance_mismatch", -32051),
            ];
            let error_names: Vec<&str> = error_pairs.iter().map(|(name, _)| *name).collect();
            let error_name_pairing: Vec<Node> = error_pairs
                .iter()
                .map(|(name, code)| {
                    when(
                        properties_only([("code", const_int(*code))]).required(["code"]),
                        properties_only([("errorName", const_str(name))])
                            .required(["errorName"]),
                    )
                })
                .collect();
            let mut defs = vec![
                ("namespacedId", string()
            .min_len(3)
            .max_len(256)
            .pattern("^[a-z][a-z0-9-]{1,31}:[A-Za-z0-9][A-Za-z0-9._~-]{0,219}$")
            .describe("Same shape as G1-1 identity.schema.json $defs.namespacedId. The IPC contract does not introduce a new ID syntax.")),
            ("digest", string()
            .pattern("^sha256:[0-9a-f]{64}$")),
            ("blobRef", object([
                ("blobId", string()
                .pattern("^blob:sha256:[0-9a-f]{64}$")),
                ("digest", def_ref("digest")),
                ("totalBytes", integer()
                .min(0)),
                ("preview", string()
                .max_len(4096)),
                ("durability", const_str("fsynced")),
                ("reachable", const_bool(true)),
            ])
            .required(["blobId", "digest", "totalBytes", "durability"])
            .closed()
            .describe("Same field set as tool.schema.json#/$defs/blobRef: a reference to bytes that landed in the existing blob store. Retention protects a digest exactly as long as some record of this profile references it, which is why a background log chunk travels as a reference and not as inline text.")),
            ("timestamp", string()
            .pattern("^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\\.[0-9]{1,9})?Z$")
            .format("date-time")),
            ("instanceEpoch", integer()
            .min(1)
            .describe("Bumped on every server start for the same profile. A cursor only means something together with the epoch it was minted in.")),
            ("protocolVersion", string()
            .pattern("^ipc/[0-9]{1,4}$")
            .describe("Major-only protocol line. Feature evolution rides on the feature list, not on minor version numbers, so there is nothing to sniff.")),
            ("rpcId", one_of(vec![
                string()
                .min_len(1)
                .max_len(128),
                integer(),
            ])
            .describe("JSON-RPC 2.0 request id. String or integer only; null is illegal on a request and on a response that answers a request.")),
            ("rpcIdOrNull", one_of(vec![
                string()
                .min_len(1)
                .max_len(128),
                integer(),
                null_type(),
            ])
            .describe("Only error responses carry null: a parse error has no id to echo. A success response with null id is a contract violation.")),
            ("identity", object([
                ("profileId", def_ref("namespacedId")),
                ("instanceId", def_ref("namespacedId")),
                ("instanceEpoch", def_ref("instanceEpoch")),
                ("backendId", def_ref("namespacedId")),
                ("sessionId", def_ref("namespacedId")),
                ("branchId", def_ref("namespacedId")),
                ("turnId", def_ref("namespacedId")),
                ("requestId", def_ref("namespacedId")),
                ("operationId", def_ref("namespacedId")),
                ("petId", integer()
                .min(0)
                .max(128)),
                ("origin", string()
                .min_len(1)
                .max_len(256)),
            ])
            .required(["profileId", "instanceId", "instanceEpoch", "backendId", "sessionId", "branchId"])
            .closed()
            .describe("Field set must stay identical to G1-1 identity.schema.json identity and to the G1-2 event envelope identity; the check script asserts that equality field by field.")),
            ("featureRequest", object([
                ("name", def_ref("featureName")),
                ("required", boolean()
                .describe("required=true means the client refuses to run without it; the server must fail the handshake rather than degrade. required=false means the client accepts featuresRejected.")),
            ])
            .required(["name", "required"])
            .closed()),
            ("featureName", enum_strs(&["durable-stream", "display-supersede", "event-fetch", "approval-two-hop", "lease", "diagnostics", "attach-atomic", "scheduleHost.v1", "plan-revision-v1"])
            .typed(TypeName::String)
            .describe("Closed list for ipc/1. A feature is a negotiated capability, never an authorization (authorization is G1-4).")),
            ("limits", object([
                ("maxFrameBytes", integer()
                .min(1024)),
                ("maxParseDepth", integer()
                .min(8)
                .max(4096)),
                ("maxConnections", integer()
                .min(1)),
                ("maxSessions", integer()
                .min(1)),
                ("maxSubscriptionsPerSession", integer()
                .min(1)),
                ("maxPendingApprovals", integer()
                .min(1)),
                ("reliableQueueFrames", integer()
                .min(1)),
                ("droppableBytes", integer()
                .min(1024)),
                ("attachReplayEvents", integer()
                .min(1)),
                ("attachReplayBytes", integer()
                .min(4096)),
                ("maxDisplaySnapshotBytes", integer()
                .min(1024)),
                ("retentionEvents", integer()
                .min(1)),
                ("retentionSeconds", integer()
                .min(1)),
                ("partialFrameTimeoutMs", integer()
                .min(1000)),
                ("helloTimeoutMs", integer()
                .min(100)),
            ])
            .required(["maxFrameBytes", "maxParseDepth", "maxConnections", "maxSessions", "maxSubscriptionsPerSession", "maxPendingApprovals", "reliableQueueFrames", "droppableBytes", "attachReplayEvents", "attachReplayBytes", "maxDisplaySnapshotBytes", "retentionEvents", "retentionSeconds", "partialFrameTimeoutMs", "helloTimeoutMs"])
            .closed()
            .describe("Per-connection advertisement of the server's candidate budgets. Numbers are candidate budgets (G1-10 freezes them); ipc-v1.md and fixtures/ipc/backpressure-limits.json must carry exactly these numbers, and the check script asserts the three sources agree. Every key here is read by code that acts on it: a budget this build cannot enforce is not advertised (ipc-v1.md §9.3 lists the keys that were withdrawn for exactly that reason).")),
            ("helloParams", object([
                ("protocolVersion", def_ref("protocolVersion")),
                ("minProtocolVersion", def_ref("protocolVersion")),
                ("clientKind", enum_strs(&["gui", "cli", "headless", "plugin", "test"])
                .typed(TypeName::String)),
                ("clientVersion", string()
                .min_len(1)
                .max_len(64)),
                ("features", array_of(
                    def_ref("featureRequest"),
                )
                .max_items(32)),
                ("expectInstance", one_of(vec![
                    object([
                        ("instanceId", def_ref("namespacedId")),
                        ("instanceEpoch", def_ref("instanceEpoch")),
                    ])
                    .required(["instanceId", "instanceEpoch"])
                    .closed(),
                    null_type(),
                ])
                .describe("null only for a first-ever attach with no prior lock-record. When non-null, a mismatch is instance_mismatch/epoch_changed, never a silent re-attach.")),
                ("endpointToken", one_of(vec![
                    string()
                    .min_len(16)
                    .max_len(256),
                    null_type(),
                ])
                .describe("Optional local hardening: short-lived secret read from an owner-only file. Defeats accidental cross-profile attach and cross-user attach; it does NOT defeat a same-user attacker who can read the file (ipc-v1.md threat model).")),
                ("transport", enum_strs(&["windows-named-pipe", "unix-socket"])
                .typed(TypeName::String)),
            ])
            .required(["protocolVersion", "minProtocolVersion", "clientKind", "clientVersion", "features", "transport"])
            .closed()),
            ("helloResult", object([
                ("kind", const_str("hello")),
                ("protocolVersion", def_ref("protocolVersion")),
                ("minProtocolVersion", def_ref("protocolVersion")),
                ("maxProtocolVersion", def_ref("protocolVersion")),
                ("instanceId", def_ref("namespacedId")),
                ("instanceEpoch", def_ref("instanceEpoch")),
                ("profileId", def_ref("namespacedId")),
                ("endpointId", def_ref("namespacedId")),
                ("endpointMode", enum_strs(&["windows-named-pipe", "unix-socket"])
                .typed(TypeName::String)),
                ("featuresAccepted", array_of(
                    def_ref("featureName"),
                )
                .max_items(32)),
                ("featuresRejected", array_of(
                    object([
                        ("name", def_ref("featureName")),
                        ("reason", string()
                        .min_len(1)
                        .max_len(128)),
                        ("wasRequired", boolean()
                        .describe("wasRequired=true must never appear in a successful handshake: the handshake must have failed instead (ipc-v1.md H4).")),
                    ])
                    .required(["name", "reason", "wasRequired"])
                    .closed(),
                )
                .max_items(32)),
                ("limits", def_ref("limits")),
                ("serverStartedAt", def_ref("timestamp")),
                ("storeRoot", string()
                .min_len(1)
                .max_len(4096)
                .describe("Where this process's durable data lives, canonicalized by the same rule as `workspaceRoot`. The pipe name is `<sha256(profileId)>` and says nothing about the root, so this is the only fact that can tell a client it reached another root's instance (H0-W75-G5-LEGACY-14).")),
                ("workspaceRoot", string()
                .min_len(1)
                .max_len(4096)
                .describe("The workspace root this process was launched with, canonicalized (absolute, verbatim prefix stripped, forward slashes).")),
                ("workspaceId", string()
                .max_len(256)
                .describe("The registered workspace id (`--workspace-id`); the empty string means none was declared, which is not the same as any particular id.")),
                ("backendId", def_ref("namespacedId")),
                ("connectionId", one_of(vec![
                    string()
                    .min_len(1)
                    .max_len(256),
                    null_type(),
                ])
                .describe("The host's launch declaration (`--connection-id`), or null when the process was given none. Verified against the client's own declaration; a null on one side and a value on the other is a mismatch, not a default.")),
                ("serverPid", integer()
                .min(1)
                .describe("The OS process id of the service. A human pointing at an orphan needs a pid, not an `instanceId`.")),
            ])
            .required(["kind", "protocolVersion", "minProtocolVersion", "maxProtocolVersion", "instanceId", "instanceEpoch", "profileId", "endpointId", "endpointMode", "featuresAccepted", "featuresRejected", "limits", "storeRoot", "workspaceRoot", "workspaceId", "backendId", "connectionId", "serverPid"])
            .closed()),
            ("acceptanceReceipt", object([
                ("receiptId", def_ref("namespacedId")),
                ("acceptedSequence", integer()
                .min(1)),
                ("acceptedAt", def_ref("timestamp")),
                ("payloadDigest", def_ref("digest")),
                ("status", const_str("accepted")),
                ("deliveryStatus", object([
                    ("status", enum_strs(&["accepted", "drained", "deferred", "undelivered"]).typed(TypeName::String)),
                    ("reason", one_of(vec![string(), null_type()])),
                ]).required(["status"]).closed()),
                ("planRevision", object([
                    ("planId", def_ref("namespacedId")),
                    ("revision", integer().min(1)),
                    ("baseRevision", integer().min(0)),
                    ("changed", boolean()),
                    ("removedIds", array_of(string())),
                    ("replacedIds", array_of(string())),
                    ("createdByTurn", one_of(vec![def_ref("namespacedId"), null_type()])),
                ]).required(["planId", "revision", "baseRevision", "changed", "removedIds", "replacedIds", "createdByTurn"]).closed()),
                ("resultRef", string()
                .min_len(1)
                .max_len(512)),
                ("turnId", def_ref("namespacedId")
                .describe("The turn that took this submission (the harness `turnId`, also carried by every event of that turn). Optional on purpose: acceptance and ownership are two different facts — a receipt whose earlier attempt was refused between acceptance and turn start has no turn yet, and claiming one there would make the client wait on a turn nobody runs (ipc-v1.md G1-1, D1.5-3).")),
            ])
            .required(["receiptId", "acceptedSequence", "acceptedAt", "payloadDigest", "status"])
            .closed()
            .describe("G1-1 $defs.acceptanceReceipt. The IPC layer does not add or rename fields; the check script asserts the field sets are equal. `turnId` is the one addition this round: the submitting client cannot otherwise tell which turn its submission became, so it reported the previous turn's terminal as the new turn's (D1.5-3).")),
            ("submitResult", object([
                ("kind", const_str("submit")),
                ("receipt", def_ref("acceptanceReceipt")),
                ("duplicateOf", one_of(vec![
                    def_ref("namespacedId"),
                    null_type(),
                ])
                .describe("Non-null when the same dedup key and the same canonical payload arrived again: the reply is the original receipt, and nothing is advanced a second time (G1-1).")),
            ])
            .required(["kind", "receipt"])
            .closed()),
            ("displaySnapshot", object([
                ("stream", enum_strs(&["assistant_text", "assistant_reasoning", "tool_output"])
                .typed(TypeName::String)),
                ("revision", integer()
                .min(1)),
                ("coversFromRevision", integer()
                .min(1)
                .describe("Lowest revision whose content is contained in this frame's text. Dropping an earlier frame is only legal when a later frame's coversFromRevision is <= the dropped frame's coversFromRevision (ipc-v1.md C3).")),
                ("mode", enum_strs(&["snapshot", "delta"])
                .typed(TypeName::String)
                .default_str("snapshot")),
                ("text", string()
                .max_len(1048576)),
                ("textDigest", def_ref("digest")),
                ("complete", boolean()
                .describe("false = streaming draft. A draft may be discarded on restart and must be replaced by durable-derived text; only the durable model_message event makes text final (ipc-v1.md C8).")),
                ("droppedSinceLast", integer()
                .min(0)),
            ])
            .required(["stream", "revision", "coversFromRevision", "text", "textDigest", "complete"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("mode", const_str("snapshot")),
                    ])
                    .required(["mode"]),
                    properties_only([
                        ("coversFromRevision", const_int(1)),
                    ]),
                ),
            ])),
            ("attachParams", object([
                ("identity", def_ref("identity")),
                ("cursor", object([
                    ("mode", enum_strs(&["resume", "from_sequence", "live_only"])
                    .typed(TypeName::String)),
                    ("instanceId", def_ref("namespacedId")),
                    ("instanceEpoch", def_ref("instanceEpoch")),
                    ("sequence", integer()
                    .min(0)
                    .describe("lastSeen durable sequence for this (session, branch). 0 = nothing seen yet. live_only ignores replayed content but still gets a high watermark and a resumeFrom.")),
                ])
                .required(["mode", "instanceId", "instanceEpoch", "sequence"])
                .closed()),
                ("subscription", object([
                    ("wantDisplay", boolean()),
                    ("streams", array_of(
                        enum_strs(&["assistant_text", "assistant_reasoning", "tool_output"])
                        .typed(TypeName::String),
                    )
                    .max_items(3)),
                    ("wantDiagnostics", boolean()),
                ])
                .required(["wantDisplay", "streams"])
                .closed()),
                ("guard", object([
                    ("replayLimitEvents", integer()
                    .min(0)),
                    ("replayLimitBytes", integer()
                    .min(0)),
                ])
                .closed()
                .describe("Client-declared ceiling for the synchronous replay. A smaller ceiling than the server budget turns a would-be attach_overrun into an explicit bounded replay plus event.fetch paging.")),
            ])
            .required(["identity", "cursor", "subscription"])
            .closed()),
            ("replayBlock", object([
                ("fromSequence", integer()
                .min(1)),
                ("toSequence", integer()
                .min(0)),
                ("events", array_of(
                    def_ref("durableEventFrameParams"),
                )
                .max_items(2000)),
                ("truncated", one_of(vec![
                    object([
                        ("reason", enum_strs(&["client_limit", "retention", "byte_budget"])
                        .typed(TypeName::String)),
                        ("continueFromSequence", integer()
                        .min(1)),
                        ("oldestAvailableSequence", one_of(vec![
                            integer()
                            .min(1),
                            null_type(),
                        ])),
                    ])
                    .required(["reason", "continueFromSequence"])
                    .closed(),
                    null_type(),
                ])
                .describe("null means the replay is complete up to highWatermark. A truncated replay is always explicit: a silently short replay is indistinguishable from data loss.")),
            ])
            .required(["fromSequence", "toSequence", "events", "truncated"])
            .closed()),
            ("attachResult", object([
                ("kind", const_str("attach")),
                ("subscriptionId", def_ref("namespacedId")),
                ("instanceId", def_ref("namespacedId")),
                ("instanceEpoch", def_ref("instanceEpoch")),
                ("visibleThroughSequence", integer().min(0)),
                ("historyVersion", integer().min(0)),
                ("highWatermark", integer()
                .min(0)
                .describe("H. Frozen at the moment the subscription was registered, in the same critical section that read the history (ipc-v1.md A1).")),
                ("replay", def_ref("replayBlock")),
                ("resumeFrom", integer()
                .min(1)
                .describe("H+1. The first live frame must carry exactly this sequence; anything larger is a gap and must be repaired with event.fetch.")),
                ("displaySnapshot", one_of(vec![
                    def_ref("displaySnapshot"),
                    null_type(),
                ])),
                ("bufferedBytes", integer()
                .min(0)),
            ])
            .required(["kind", "subscriptionId", "instanceId", "instanceEpoch", "highWatermark", "replay", "resumeFrom", "displaySnapshot", "bufferedBytes"])
            .closed()),
            ("fetchParams", object([
                ("identity", def_ref("identity")),
                ("fromSequence", integer()
                .min(1)),
                ("toSequence", one_of(vec![
                    integer()
                    .min(1),
                    null_type(),
                ])),
                ("limitEvents", integer()
                .min(1)
                .max(1000)),
                ("instance", object([
                    ("instanceId", def_ref("namespacedId")),
                    ("instanceEpoch", def_ref("instanceEpoch")),
                ])
                .required(["instanceId", "instanceEpoch"])
                .closed()),
            ])
            .required(["identity", "fromSequence", "limitEvents", "instance"])
            .closed()),
            ("canonicalFetchParams", object([
                ("identity", def_ref("identity")),
                ("canonical", const_bool(true)),
                ("beforeSequence", integer().min(1)),
                ("limitEvents", integer()
                .min(1)
                .max(1000)),
                ("instance", object([
                    ("instanceId", def_ref("namespacedId")),
                    ("instanceEpoch", def_ref("instanceEpoch")),
                ])
                .required(["instanceId", "instanceEpoch"])
                .closed()),
            ])
            .required(["identity", "canonical", "limitEvents", "instance"])
            .closed()),
            ("fetchResult", object([
                ("kind", const_str("fetch")),
                ("events", array_of(
                    def_ref("durableEventFrameParams"),
                )
                .max_items(1000)),
                ("nextSequence", integer()
                .min(1)),
                ("visibleThroughSequence", integer().min(0)),
                ("historyVersion", integer().min(0)),
                ("highWatermark", integer()
                .min(0)),
                ("exhausted", boolean()),
            ])
            .required(["kind", "events", "nextSequence", "highWatermark", "exhausted"])
            .closed()),
            ("canonicalHistoryResult", object([
                ("kind", const_str("canonicalHistory")),
                ("events", array_of(def_ref("durableEventFrameParams")).max_items(1000)
                    .describe("In this read-only result both sequence and envelope.sequence are lineage positions, not original durable branch sequences. Never apply these frames to a live projection.")),
                ("nextBeforeSequence", one_of(vec![integer().min(1), null_type()])),
                ("visibleThroughSequence", integer().min(0)),
                ("historyVersion", integer().min(0)),
            ])
            .required(["kind", "events", "nextBeforeSequence", "visibleThroughSequence", "historyVersion"])
            .closed()),
            ("detachParams", object([
                ("subscriptionId", def_ref("namespacedId")),
                ("reason", enum_strs(&["client_switch", "idle", "error"])
                .typed(TypeName::String)),
            ])
            .required(["subscriptionId", "reason"])
            .closed()),
            ("detachResult", object([
                ("kind", const_str("detach")),
                ("subscriptionId", def_ref("namespacedId")),
                ("detached", boolean()),
            ])
            .required(["kind", "subscriptionId", "detached"])
            .closed()),
            ("submitParams", object([
                ("identity", def_ref("identity")),
                ("submission", object([
                    ("submissionId", def_ref("namespacedId")),
                    ("payload", object_bare()),
                    ("payloadDigest", def_ref("digest")),
                ])
                .required(["submissionId", "payload"])
                .closed()),
            ])
            .required(["identity", "submission"])
            .closed()),
            // An answer must name **the whole approval**, not just its id: session,
            // branch, turn, operation and request. The five dimensions are what makes
            // "this is the approval I am looking at" checkable; with only the id, an older
            // turn's view could answer a newer operation inside the 120 s pending window
            // (D4.5-A2). All five are required — `identity.turnId` /
            // `identity.operationId` / `identity.requestId` are mandatory here even though
            // they stay optional on the shared identity definition.
            ("approvalRespondParams", object([
                ("identity", def_ref("identity")
                .describe("The approval's full scope: sessionId + branchId + turnId + operationId + requestId must equal the pending request's own identity.")),
                ("requestId", def_ref("namespacedId")),
                ("decision", enum_strs(&["allow", "deny"])
                .typed(TypeName::String)),
                ("approvalRevision", integer()
                .min(1)),
                ("targetDigest", def_ref("digest")),
            ])
            .required([
                "identity",
                "requestId",
                "decision",
                "approvalRevision",
                "targetDigest",
            ])
            .closed()),
            ("approvalResult", object([
                ("kind", const_str("approval")),
                ("requestId", def_ref("namespacedId")),
                ("resolved", boolean()),
                ("late", boolean()
                .describe("true = the turn had already settled. The answer is recorded for audit only; it never advances a settled turn and never creates a second paired decision (G1-4).")),
                ("turnEnded", boolean()),
                ("auditOnly", boolean()),
            ])
            .required(["kind", "requestId", "resolved", "late", "turnEnded", "auditOnly"])
            .closed()),
            // A question is not a gate: `approval.respond` answers "may this run?", this one
            // answers "what does the person want?". What the two share is the scope rule —
            // the pending entry, not the request, is the authority on *which* card this is,
            // so the five identity dimensions are required here exactly as they are on
            // `approvalRespondParams`. `questionId` alone is not an authorization: ids stay
            // valid for the whole pending window, which is how long a stale card in another
            // window could hold one. A response that names another session, branch, turn,
            // operation or request is refused **without consuming** the entry
            // (server.rs `question_scope_fault`), and `questionRevision` is the
            // compare-and-swap that keeps an older asking from resolving a newer card.
            ("questionRespondParams", object([
                ("identity", def_ref("identity")
                .describe("The question's full scope: sessionId + branchId + turnId + operationId + requestId must equal the pending question's own identity. A dimension the answer leaves out is a mismatch, not a wildcard: a turn-scoped question always names its turn, its call and its request.")),
                ("questionId", def_ref("namespacedId")),
                ("questionRevision", integer()
                .min(1)
                .describe("The revision the card carried. An answer naming another one is refused with the pending revision in `data.currentRevision` (`data.reason=stale_question_revision`) and the entry stays pending.")),
                ("answer", string()
                .max_len(16000)
                .describe("The person's own words, verbatim: a longer answer is refused with `data.reason=answer_too_long` instead of being silently trimmed, because a cut answer is a different answer.")),
            ])
            .required(["identity", "questionId", "questionRevision", "answer"])
            .closed()),
            ("scheduleHostIdentity", all_of(vec![
                def_ref("identity"),
                properties_only([]).required(["turnId", "operationId", "requestId"]),
            ])),
            ("scheduleHostRespondParams", object([
                ("identity", def_ref("scheduleHostIdentity")),
                ("receipt", object([
                    ("status", enum_strs(&["created", "cancelled", "listed", "invalid", "withdrawn",
                        "outcome_unknown", "conflict", "not_found", "read_only", "no_surface", "expired",
                        "rejected", "denied", "disabled", "candidate", "busy", "receipt_limit",
                        "limit_exceeded", "task_failed", "service_unavailable", "service_disabled",
                        "enable_failed", "not_started"]).typed(TypeName::String)),
                    ("task_id", string().max_len(128)),
                    ("next_at", string().max_len(48)),
                    ("code", string().max_len(128)),
                    ("enabled_changed", boolean()),
                    ("execution_available", boolean()),
                    ("truncated", boolean()),
                    ("tasks", array_of(object([
                        ("task_id", string().max_len(128)),
                        ("title", string().max_len(80)),
                        ("action", enum_strs(&["notify", "remember"]).typed(TypeName::String)),
                        ("next_at", string().max_len(48)),
                        ("state", string().max_len(48)),
                    ]).required(["task_id", "title", "action", "next_at", "state"]).closed()).max_items(60)),
                ]).required(["status"]).closed()),
            ]).required(["identity", "receipt"]).closed()),
            ("scheduleReceiptOrigin", object([
                ("profileId", def_ref("namespacedId")), ("backendId", def_ref("namespacedId")),
                ("workspaceId", string().min_len(1).max_len(256)),
                ("sessionId", def_ref("namespacedId")), ("branchId", def_ref("namespacedId")),
                ("turnId", def_ref("namespacedId")), ("operationId", def_ref("namespacedId")),
            ]).required(["profileId", "backendId", "workspaceId", "sessionId", "branchId", "turnId", "operationId"]).closed()),
            ("scheduleCancelSource", object([
                ("deliveryProof", string().min_len(64).max_len(64)),
                ("sessionId", def_ref("namespacedId")), ("branchId", def_ref("namespacedId")),
                ("turnId", def_ref("namespacedId")), ("operationId", def_ref("namespacedId")),
            ]).required(["sessionId", "branchId", "turnId", "operationId"]).closed()),
            ("scheduleReceipt", object([
                ("schemaVersion", integer().min(2).max(2)),
                ("cancelSource", def_ref("scheduleCancelSource")),
                ("sourceEventId", string().min_len(64).max_len(64)), ("taskId", string().min_len(32).max_len(32)),
                ("occurrenceKey", string().max_len(16)), ("phase", enum_strs(&["created", "cancelled", "occurrence"])),
                ("origin", def_ref("scheduleReceiptOrigin")), ("productId", string().min_len(1).max_len(256)),
                ("plannedAt", def_ref("timestamp")), ("recordedAt", def_ref("timestamp")),
                ("status", string().min_len(1).max_len(32)), ("code", string().max_len(64)),
            ]).required(["sourceEventId", "taskId", "occurrenceKey", "phase", "origin", "productId", "plannedAt", "recordedAt", "status", "code"]).closed().and_one_of(vec![
                not_(properties_only([]).required(["schemaVersion"])).and_not(properties_only([]).required(["cancelSource"])),
                properties_only([("phase", const_str("cancelled"))]).required(["schemaVersion", "cancelSource"]),
            ])),
            ("publishScheduleReceiptParams", object([
                ("receiptToken", string().min_len(64).max_len(64)), ("receipt", def_ref("scheduleReceipt")),
            ]).required(["receiptToken", "receipt"]).closed()),
            ("scheduleReceiptResult", object([
                ("kind", const_str("scheduleReceipt")),
                ("outcome", enum_strs(&["accepted", "replayed", "refused", "conflict", "invalid", "retired", "receipt_limit", "cancel_proof_missing"])), 
            ]).required(["kind", "outcome"]).closed()),
            ("scheduleProjectionMaintenanceParams", object([
                ("instanceId", def_ref("namespacedId")), ("instanceEpoch", def_ref("instanceEpoch")),
            ]).required(["instanceId", "instanceEpoch"]).closed()),
            ("scheduleProjectionCapacityResult", object([
                ("kind", const_str("scheduleProjectionCapacity")),
                ("instanceId", def_ref("namespacedId")), ("instanceEpoch", def_ref("instanceEpoch")),
                ("capacity", object([
                    ("generation", integer().min(0)), ("receiptSlots", integer().min(0)),
                    ("bindingSlots", integer().min(0)), ("legacyUnresolvedBindings", integer().min(0)),
                ]).required(["generation", "receiptSlots", "bindingSlots"]).closed()),
            ]).required(["kind", "instanceId", "instanceEpoch", "capacity"]).closed()),
            ("memoryDraft", object([
                ("scope", const_str("workspace")), ("scopeId", string().min_len(1).max_len(256)),
                ("kind", const_str("fact")), ("text", string().min_len(1).max_len(120)),
                ("origin", enum_strs(&["explicit_user", "observed_tool", "extracted", "legacy_import"])),
                ("observedAt", def_ref("timestamp")),
                ("sourceRefs", array_of(object([
                    ("engine", string().min_len(1)), ("sessionId", string()), ("turnId", string()),
                    ("eventId", string()), ("fileId", string()), ("sourceDigest", string()), ("observedAt", string()),
                ]).required(["engine"]).closed())),
            ]).required(["scope", "scopeId", "kind", "text", "origin"]).closed()),
            ("scheduledMemoryLookupParams", object([
                ("mutationId", string().min_len(80).max_len(80)), ("draft", def_ref("memoryDraft")),
            ]).required(["mutationId", "draft"]).closed()),
            ("scheduledMemoryLookupResult", object([
                ("kind", const_str("scheduledMemoryLookup")), ("outcome", enum_strs(&["replayed", "conflict", "unknown"])),
                ("entryId", string().min_len(1)), ("revision", integer().min(1)), ("workspaceId", string().min_len(1)),
            ]).required(["kind", "outcome"]).closed()),
            ("scheduleHostResult", object([
                ("kind", const_str("scheduleHost")),
                ("accepted", boolean()),
            ]).required(["kind", "accepted"]).closed()),
            ("goalAttestManualParams", object([
                ("identity", def_ref("identity")),
                ("goalId", def_ref("namespacedId")),
                ("expectedRevision", integer().min(1)),
                ("criterionId", string().min_len(1)),
                ("workspaceDigest", def_ref("digest")),
                ("attempt", integer().min(1)),
                ("confirmationText", string().min_len(1).max_len(16000)),
                ("mutationId", string().min_len(1)),
            ])
            .required(["identity", "goalId", "expectedRevision", "criterionId", "workspaceDigest", "attempt", "confirmationText", "mutationId"])
            .closed()),
            ("cancelParams", object([
                ("identity", def_ref("identity")),
                ("reason", enum_strs(&["user_stop", "owner_shutdown", "parent_cancel", "system_timeout"])
                .typed(TypeName::String)),
            ])
            .required(["identity", "reason"])
            .closed()),
            ("cancelResult", object([
                ("kind", const_str("cancel")),
                ("turnId", def_ref("namespacedId")),
                ("cancelRequested", const_bool(true)),
                ("ackSequence", integer()
                .min(1)),
                ("quiescent", const_bool(false)
                .describe("The ack never claims quiescence. cancel_requested and execution_quiescent are different states (ARCHITECTURE §7.1, B10 vs B11).")),
            ])
            .required(["kind", "turnId", "cancelRequested", "ackSequence", "quiescent"])
            .closed()),
            // ------------------------------------------------------------------
            // turn.recall — take one user message back by moving the branch head
            // ------------------------------------------------------------------
            ("recallParams", object([
                ("identity", def_ref("identity")
                .describe("`sessionId` + `branchId` name the branch the message lives on; `turnId` is required — the turn the message belongs to. A recall that names no turn cannot be ownership-checked, so it is refused with `data.reason=identity_turn_missing` instead of acting on whatever happens to be running.")),
                ("anchorEventId", def_ref("namespacedId")
                .describe("The `user_intent` record the cut goes in front of. The new branch inherits the branch's history through the record before it and nothing after it, so the recalled message and its answer stay on the old branch as audit evidence.")),
            ])
            .required(["identity", "anchorEventId"])
            .closed()),
            ("recallStatus", enum_strs(&["forked", "not_quiescent", "anchor_unrecoverable"])
            .typed(TypeName::String)
            .describe("`forked` is the only status that produced a branch. `not_quiescent` means the target turn's execution was not proven stopped (a cancel was asked for when one was still running) and **nothing was written**: the caller must not resend, and may ask again once the turn settles. `anchor_unrecoverable` means the log can no longer support the cut (its records were pruned) — stated, never guessed at.")),
            ("recallQuiescence", object([
                ("cancelRequested", boolean()
                .describe("True when this call asked the running turn to stop. False for a turn that was already finished.")),
                ("executionQuiescent", boolean()
                .describe("Whether the execution behind the turn is proven stopped at the moment the answer was written. A recall never forks on `false`.")),
                ("waitedMs", integer()
                .min(0)
                .describe("How long this call waited for quiescence. Zero when the turn was already stopped.")),
            ])
            .required(["cancelRequested", "executionQuiescent", "waitedMs"])
            .closed()),
            ("recallAnchor", object([
                ("eventId", def_ref("namespacedId")),
                ("sequence", integer()
                .min(1)),
                ("turnId", def_ref("namespacedId")),
                ("contentDigest", one_of(vec![
                    def_ref("digest"),
                    null_type(),
                ])
                .describe("The blob the recalled user message references, so the product can read it back with `blob.read` and refill the composer. `null` when the record carried no `contentRef`: the text then exists only in the record's own payload.")),
            ])
            .required(["eventId", "sequence", "turnId", "contentDigest"])
            .closed()),
            ("recallRefusal", object([
                ("reason", string()
                .min_len(1)
                .max_len(64)
                .describe("Machine token (`not_quiescent`, `execution_quiescent_unproven`, `cut_below_retention_floor`, …). The list is open because the store's anchor verdicts grow with retention policy; a client shows `detail` and never re-derives the reason from it.")),
                ("detail", string()
                .min_len(1)
                .max_len(512)
                .describe("One sentence saying what is true, in words a person can read.")),
            ])
            .required(["reason", "detail"])
            .closed()),
            ("recallResult", object([
                ("kind", const_str("recall")),
                ("status", def_ref("recallStatus")),
                ("turnId", def_ref("namespacedId")),
                ("quiescence", def_ref("recallQuiescence")),
                ("branchId", one_of(vec![
                    def_ref("namespacedId"),
                    null_type(),
                ])
                .describe("The branch to continue on: present exactly when `status=forked`. Written by this service, deterministic for one (branch, message, turn) — asking twice names the same branch, so a repeated click cannot fork twice.")),
                ("parentBranchId", one_of(vec![
                    def_ref("namespacedId"),
                    null_type(),
                ])),
                ("fromTurnId", one_of(vec![
                    def_ref("namespacedId"),
                    null_type(),
                ])),
                ("forkedAtSequence", one_of(vec![
                    integer()
                    .min(0),
                    null_type(),
                ])
                .describe("The last parent record the new branch inherits (`0` when the taken-back message was the forked branch's own first). `null` unless the fork happened.")),
                ("anchor", one_of(vec![
                    def_ref("recallAnchor"),
                    null_type(),
                ])),
                ("refusal", one_of(vec![
                    def_ref("recallRefusal"),
                    null_type(),
                ])),
            ])
            .required(["kind", "status", "turnId", "quiescence", "branchId", "parentBranchId", "fromTurnId", "forkedAtSequence", "anchor", "refusal"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("status", const_str("forked")),
                    ])
                    .required(["status"]),
                    properties_only([
                        ("branchId", Node::default().and_not(null_type())),
                        ("parentBranchId", Node::default().and_not(null_type())),
                        ("fromTurnId", Node::default().and_not(null_type())),
                        ("forkedAtSequence", Node::default().and_not(null_type())),
                        ("anchor", Node::default().and_not(null_type())),
                        ("refusal", null_type()),
                    ]),
                )
                .describe("A fork states the branch, the cut and the anchor it made, and claims no refusal."),
                when(
                    properties_only([
                        ("status", enum_strs(&["not_quiescent", "anchor_unrecoverable"])),
                    ])
                    .required(["status"]),
                    properties_only([
                        ("branchId", null_type()),
                        ("forkedAtSequence", null_type()),
                        ("anchor", null_type()),
                        ("refusal", Node::default().and_not(null_type())),
                    ]),
                )
                .describe("A refusal names no branch and no cut: nothing was written, so there is nothing to continue on."),
            ])),
            // ------------------------------------------------------------------
            // task.read / task.cancel — the product's view of ONE child task
            // ------------------------------------------------------------------
            ("rewindReadParams", object([
                ("identity", def_ref("identity")),
                ("turnId", def_ref("namespacedId")),
            ]).required(["identity", "turnId"]).closed()),
            ("rewindAvailability", enum_strs(&["ready", "in_progress", "no_effect", "uncertain", "expired", "no_record"])
                .typed(TypeName::String)
                .describe("Whether this turn can be undone at all. `ready` means at least one path has a trusted after-version (a partly restorable turn is still ready, and the entries that cannot be restored say why); `in_progress` means the source turn has no durable terminal yet; `no_effect` is used only where the ledger positively proves nothing was published; `uncertain` means a write may have reached the file system without leaving a credential and must not be reported as 'nothing was changed'; `expired` means this turn's undo copies are past the retention window and the files were not changed by this undo attempt; `no_record` means no undo record exists for this turn. A client that receives no `availability` from an older server must degrade conservatively and never read an empty `entries` as 'nothing was changed'.")),
            ("rewindReadResult", object([
                ("kind", const_str("rewindRead")),
                ("turnId", def_ref("namespacedId")),
                ("owner", const_str("rust")),
                ("availability", def_ref("rewindAvailability")),
                ("entries", array_of(object_bare())),
                ("revision", def_ref("digest")),
            ]).required(["kind", "turnId", "owner", "availability", "entries", "revision"]).closed()),
            ("rewindRestoreParams", object([
                ("identity", def_ref("identity")),
                ("sourceTurnId", def_ref("namespacedId")),
                ("mutationId", def_ref("namespacedId")),
                ("expectedRevision", def_ref("digest")),
                ("paths", array_of(string())),
            ]).required(["identity", "sourceTurnId", "mutationId", "expectedRevision"]).closed()),
            ("rewindRestoreResult", object([
                ("kind", const_str("rewindRestore")),
                ("turnId", def_ref("namespacedId")),
                ("duplicate", boolean()),
            ]).required(["kind", "turnId", "duplicate"]).closed()),
            // ------------------------------------------------------------------
            // session.compact — manual `/compact` over the durable compaction path.
            // ------------------------------------------------------------------
            ("sessionCompactParams", object([
                ("sessionId", def_ref("namespacedId")),
                ("branchId", def_ref("namespacedId")
                .describe("Optional explicit branch. When omitted, a session with exactly one branch resolves to it; a session with several branches is refused with -32602 (data.reason=\"branch_required\") instead of guessing.")),
            ]).required(["sessionId"]).closed()),
            ("sessionCompactResult", object([
                ("kind", const_str("sessionCompact")),
                ("sessionId", def_ref("namespacedId")),
                ("branchId", def_ref("namespacedId")),
                ("status", enum_strs(&["completed", "alreadyRunning", "empty", "cancelled"])
                    .typed(TypeName::String)
                    .describe("`completed` = one durable manual context_compaction record was written; `alreadyRunning` = another compaction holds this session/branch (nothing queued); `empty` = no conversation history or no legal boundary to fold; `cancelled` = the caller's token stopped this compaction before any cut was recorded.")),
                ("summaryRef", def_ref("blobRef")),
                ("eventId", def_ref("namespacedId")),
                ("sequence", integer().min(1)),
                ("contextRevision", integer().min(0)),
                ("reason", enum_strs(&["manual", "budget", "overflow", "branch"])
                    .typed(TypeName::String)),
                ("eventRange", object([
                    ("fromSequence", integer().min(1)),
                    ("toSequence", integer().min(1)),
                ]).required(["fromSequence", "toSequence"]).closed()),
                ("summarySource", enum_strs(&["mechanical", "model"])
                    .typed(TypeName::String)),
                ("summaryFallback", string()),
                ("detail", string()
                    .describe("A human-readable explanation for `empty`, `alreadyRunning` or `cancelled`; absent for `completed`.")),
            ]).required(["kind", "sessionId", "status"]).closed()
            .describe("One manual compaction's structured outcome. Completed cuts include the durable event/revision and summary reference; a completed result never carries an error, and an error never pretends to be completed.")),
            // ------------------------------------------------------------------
            // session.sideQuestion — the `/btw` one-shot read-only side question.
            // ------------------------------------------------------------------
            ("sideQuestionParams", object([
                ("sessionId", def_ref("namespacedId")),
                ("branchId", def_ref("namespacedId")
                .describe("Optional explicit branch. When omitted, the session's unique current history head resolves to it (a recall/fork declaration counts as the new head even before that branch has local events); a session whose branches resolve to several distinct heads is refused with -32602 (data.reason=\"branch_required\") instead of guessing; a session with no history falls back to branch:main for the first-turn fresh build.")),
                ("question", string()
                .min_len(1)
                .describe("The side question. Empty or whitespace-only input is refused by the command center before any RPC; the method itself requires a non-empty question.")),
                ("sideQuestionId", def_ref("namespacedId")
                .describe("Optional caller-supplied id so a client can cancel before the response arrives. Refused with -32602 (data.reason=\"side_question_conflict\") while active or retained in the bounded finished ledger; omitted means the server generates one.")),
            ]).required(["sessionId", "question"]).closed()
            .describe("One `/btw` side question request. At most 4 side questions may be active per connection and 8 across the harness; beyond that the request is refused locally with -32020 backpressure (data.reason=\"side_question_backpressure\", data.scope=\"connection\" or \"harness\", plus limit/active) before registration, without affecting the main turn. A request whose identity matches a live pre-cancel tombstone (same sessionId, branchId and sideQuestionId; or any branch when the cancel omitted branchId) settles as cancelled without calling the model and without occupying an active slot, with the same result shape and durable events as a normal cancellation; its id remains reserved in the finished ledger so an immediate duplicate still conflicts.")),
            ("sideConversationParams", all_of(vec![
                def_ref("sideQuestionParams"),
                object([
                    ("resume", boolean()
                    .describe("True only for an explicit continuation of an earlier completed side conversation. False starts a new independent side conversation. A resume reuses that conversation's durable history and read-only tool context; it never relaxes the old side-question id conflict rules.")),
                ]),
            ])
            .describe("One explicit new or continued `/btw` read-only side conversation.")),
            ("sideQuestionUsage", object([
                ("inputTokens", integer().min(0)),
                ("outputTokens", integer().min(0)),
                ("cachedInputTokens", one_of(vec![integer().min(0), null_type()])),
                ("cacheWriteTokens", one_of(vec![integer().min(0), null_type()])),
                ("reasoningTokens", one_of(vec![integer().min(0), null_type()])),
                ("source", enum_strs(&["provider_missing", "provider_reported", "provider_stream_final"]).typed(TypeName::String)),
                ("missing", one_of(vec![
                    object([("reason", string().min_len(1))]).required(["reason"]).closed(),
                    null_type(),
                ])),
                ("raw", Node::default()),
            ]).required(["inputTokens", "outputTokens"]).closed()),
            ("sideQuestionCache", object([
                ("usedSnapshot", boolean()
                .describe("True when the request reused the latest cache-safe main request snapshot; false on the first-turn fresh build.")),
                ("sourceTurnId", one_of(vec![def_ref("namespacedId"), null_type()])),
                ("cacheReadTokens", one_of(vec![integer().min(0), null_type()])),
                ("cacheWriteTokens", one_of(vec![integer().min(0), null_type()])),
            ]).required(["usedSnapshot"]).closed()),
            ("sideQuestionResult", object([
                ("kind", const_str("sideQuestion")),
                ("sideQuestionId", def_ref("namespacedId")),
                ("status", enum_strs(&["completed", "failed", "cancelled"]).typed(TypeName::String)),
                ("question", string().min_len(1)),
                ("answer", string()),
                ("error", string()),
                ("usage", one_of(vec![def_ref("sideQuestionUsage"), null_type()])),
                ("cache", def_ref("sideQuestionCache")),
                ("sideSessionId", def_ref("namespacedId")),
                ("sideBranchId", def_ref("namespacedId")),
                ("history", array_of(object([
                    ("question", string()),
                    ("answer", string()),
                    ("error", string()),
                    ("status", enum_strs(&["completed", "failed", "cancelled"]).typed(TypeName::String)),
                ]).required(["question", "status"]).closed())),
            ]).required(["kind", "sideQuestionId", "status", "question", "cache"]).closed()
            .describe("One `/btw` side question's structured outcome. It never enters the main conversation transcript.")),
            ("sideQuestionCancelParams", object([
                ("sessionId", def_ref("namespacedId")),
                ("sideQuestionId", def_ref("namespacedId")),
                ("branchId", def_ref("namespacedId")
                .describe("Optional explicit branch ownership check. When present it must equal the branch the side question was registered on; a mismatch is refused with -32602 (data.reason=\"side_question_mismatch\"). For an id that is not registered yet, the given branch scopes the pre-cancel tombstone to that branch; when omitted the tombstone matches the next request for that session and id on any branch, while explicit branch tombstones never affect another branch.")),
            ]).required(["sessionId", "sideQuestionId"]).closed()),
            ("sideQuestionCancelResult", object([
                ("kind", const_str("sideQuestionCancel")),
                ("sessionId", def_ref("namespacedId")),
                ("sideQuestionId", def_ref("namespacedId")),
                ("branchId", def_ref("namespacedId")),
                ("status", enum_strs(&["cancel_requested", "already_finished", "not_found"])
                    .typed(TypeName::String)
                    .describe("`cancel_requested`: the side question was still running and its own cancel token was signalled; `already_finished`: the id already has a single authoritative terminal status — it is finalizing (the terminal status is decided but the final event is still being published) or retained in the bounded finished ledger — and carries that finalStatus; a cancel never changes a finalized status; `not_found`: no active or finished registration exists (never existed, evicted, or a restarted process). For an unknown id the cancel still records a bounded pre-cancel tombstone for that session/branch/id (or any branch when branchId is omitted); the next matching sideQuestion settles cancelled once without calling the provider or occupying an active slot, while a different branch/session, a different registration after the tombstone is consumed, or an id reused after FIFO eviction is unaffected.")),
                ("cancelRequested", boolean()),
                ("alreadyRequested", boolean()
                    .describe("True when a repeated cancel hits an active side question whose token was already signalled.")),
                ("finalStatus", enum_strs(&["completed", "failed", "cancelled"]).typed(TypeName::String)),
            ]).required(["kind", "sessionId", "sideQuestionId", "status", "cancelRequested", "alreadyRequested"]).closed()
            .describe("Outcome of cancelling one side question. Cancellation only changes a still-running request; after the single authoritative terminal decision it observes already_finished with finalStatus. Never claims success for an unknown or already-finished request.")),
            // ------------------------------------------------------------------
            // background.list / read / retain / stop — the page's view of the services
            // this deployment is running. No method here takes a turnId: a page may be
            // reopened long after the turn that started a service, and reading it must
            // cost zero model requests.
            // ------------------------------------------------------------------
            ("backgroundTaskId", string()
            .min_len(4)
            .max_len(64)
            .pattern("^bg-[0-9]{1,12}$")
            .describe("The id `exec.start` returned (`bg-1`). It is the registry's own id, stable for the lifetime of the process it names, and it is what every `background.*` method and the model's own `exec.stop` take. It is not a `namespacedId`: the registry that mints it is one process's, and pretending otherwise would make a restart look like an identity change.")),
            ("backgroundOwnerRevision", integer()
            .min(1)
            .describe("The revision of this service's ownership. Every control decision (retain, stop) produces a new one, so a page that read `revision: 3` and decides on it can be told that the state moved under it instead of overwriting a newer decision. Repeated identical calls do not advance it.")),
            ("backgroundKeepAlive", object([
                ("requested", boolean()
                .describe("The model asked the page to offer \"keep running\". It is a request: `keepAlive` on `exec.start` never grants anything.")),
                ("granted", boolean()
                .describe("True only after the **user** retained the service. There is no path from a model argument to `granted: true`.")),
                ("grantSource", enum_strs(&["user", "none"]).typed(TypeName::String)),
                ("note", string()),
            ]).required(["requested", "granted", "grantSource"]).closed()),
            ("backgroundPullChunk", object([
                ("stream", enum_strs(&["stdout", "stderr"]).typed(TypeName::String)),
                ("sequence", integer().min(0)),
                ("offset", integer().min(0)
                .describe("Where this chunk starts in the stream. Contiguous chunks are what makes a log pageable byte for byte: `offset` of the next chunk equals this `offset` plus its `length`.")),
                ("length", integer().min(0)),
                ("blobRef", one_of(vec![def_ref("blobRef"), null_type()])
                .describe("Where this chunk's bytes landed, or `null` when writing it failed (`error` says why). Null is a hole in the log, not an empty chunk: it is why `missingChunks` is not always zero, and a client that sees it must not read the hole as contiguous bytes.")),
                ("error", one_of(vec![string(), null_type()])
                .describe("Set when this chunk could not be written. The entry keeps its place in the sequence with `blobRef: null`, so a log with a hole in it says so instead of looking continuous.")),
            ]).required(["stream", "sequence", "offset", "length"]).closed()),
            ("backgroundStreamView", object([
                ("text", string()
                .describe("The bounded preview. It is **not** the log: `complete: false` or a non-zero `omittedBytes` means bytes exist past this text.")),
                ("keptBytes", integer().min(0)),
                ("omittedBytes", integer().min(0)),
                ("complete", boolean()),
                ("blobRef", one_of(vec![def_ref("blobRef"), null_type()])
                .describe("The whole stream as one reference, or `null` while it is still being written or when that write failed (`blobError` says which). A page reads `chunks`; this field is the shortcut for a stream that is already complete.")),
                ("blobError", one_of(vec![string(), null_type()])),
                ("readWith", string()),
                ("chunkBytes", integer().min(1)),
                ("logBytes", integer().min(0)),
                ("missingChunks", integer().min(0)
                .describe("Chunks whose write failed. Anything but zero means the log cannot be reassembled from its references alone.")),
                ("chunks", array_of(def_ref("backgroundPullChunk"))
                .describe("The whole stream as ordered chunks, written while the process ran. Page them with `blob.read` (digest + offset + maxBytes), not by reading the preview and assuming it is the log.")),
            ]).required(["text", "keptBytes", "omittedBytes", "complete", "chunks", "missingChunks", "chunkBytes", "logBytes"]).closed()),
            ("backgroundServiceView", object([
                ("taskId", def_ref("backgroundTaskId")),
                ("state", enum_strs(&["running", "exited", "stopped", "unknown"]).typed(TypeName::String)),
                ("stopReason", one_of(vec![string(), null_type()])
                .describe("Why it stopped, in the producer's own words. `null` while it runs is honest; it is not \"no reason\".")),
                ("ownedByThisTurn", boolean()),
                ("turnId", one_of(vec![def_ref("namespacedId"), null_type()])),
                ("ownerScope", enum_strs(&["turn", "session"]).typed(TypeName::String)
                .describe("`turn` = ordinary ownership: this turn's cancel and this turn's end stop it. `session` = the user retained it: it lives until the user stops it, the session ends or the product exits. There is no third state and no run level.")),
                ("ownerSessionId", def_ref("namespacedId")),
                ("revision", def_ref("backgroundOwnerRevision")),
                ("retainedAt", one_of(vec![def_ref("timestamp"), null_type()])),
                ("userActionEventRef", one_of(vec![def_ref("namespacedId"), null_type()])
                .describe("The durable record of the last control decision about this service. It is the reference to the user's own act, so the view never has to describe an action it cannot point at.")),
                ("deadlineAt", one_of(vec![def_ref("timestamp"), null_type()])
                .describe("The explicit deadline still in force, if the caller named one. Without an explicit `lifetimeMs` no wall-clock deadline exists (`null`); a retain never lifts an explicit one.")),
                ("deadlineScope", enum_strs(&["explicit", "session_end"]).typed(TypeName::String)),
                ("lifetimeEnforced", boolean()
                .describe("Whether a wall-clock lifetime is armed for this service. It is `true` only when the caller declared an explicit `lifetimeMs` (never lifted by a retain); without one there is no timer (`false`). Without this the view would say \"running\" while a timer nobody can see is counting down to kill it.")),
                ("cancelArmed", boolean()
                .describe("Whether the owning turn's cancel token still reaches this process. True for ordinary turn ownership; a retain disarms it (`false`), which is what makes \"kept running\" mean \"this turn's cancel will not stop it\".")),
                ("keepAlive", def_ref("backgroundKeepAlive")),
                ("pid", integer().min(0)),
                ("program", string()),
                ("resolvedExecutable", one_of(vec![string(), null_type()])),
                ("args", array_of(string())),
                ("cwd", string()),
                ("startedAt", def_ref("timestamp")),
                ("ageMs", integer().min(0)),
                ("lifetimeMs", one_of(vec![integer().min(1), null_type()])
                .describe("The explicit lifetime in milliseconds when the caller declared one; `null` when no wall-clock timer is armed and the process lives until its owner ends or the user stops it.")),
                ("exitCode", one_of(vec![integer(), null_type()])),
                ("activeProcesses", one_of(vec![integer().min(0), null_type()])
                .describe("`null` when the tree cannot be enumerated: unknown, never zero.")),
                ("stdout", def_ref("backgroundStreamView")),
                ("stderr", def_ref("backgroundStreamView")),
            ]).required(["taskId", "state", "ownerScope", "ownerSessionId", "revision", "pid", "program", "cwd", "startedAt", "ageMs", "lifetimeMs", "lifetimeEnforced", "cancelArmed", "stdout", "stderr"]).closed()),
            ("backgroundListParams", object([
                ("identity", def_ref("identity")
                .describe("The page's identity. `turnId` is not required and is not used: this view answers a client, not a turn.")),
            ]).required(["identity"]).closed()),
            ("backgroundListResult", object([
                ("kind", const_str("backgroundList")),
                ("ownerSessionId", def_ref("namespacedId")),
                ("processes", array_of(def_ref("backgroundServiceView"))),
                ("runningCount", integer().min(0)),
                ("quiescent", boolean()
                .describe("True only when nothing this session started is running. Turn quiescence and deployment quiescence are different facts: a retained service keeps running after the turn that started it is over.")),
                ("captureLimitBytes", integer().min(1)),
                ("chunkBytes", integer().min(1)),
                ("maxProcesses", integer().min(1)),
            ]).required(["kind", "ownerSessionId", "processes", "runningCount", "quiescent", "captureLimitBytes", "maxProcesses"]).closed()),
            ("backgroundReadParams", object([
                ("identity", def_ref("identity")),
                ("taskId", def_ref("backgroundTaskId")),
            ]).required(["identity", "taskId"]).closed()),
            ("backgroundReadResult", object([
                ("kind", const_str("backgroundService")),
                ("service", def_ref("backgroundServiceView")),
            ]).required(["kind", "service"]).closed()),
            ("backgroundControlParams", object([
                ("identity", def_ref("identity")),
                ("taskId", def_ref("backgroundTaskId")),
                ("expectedRevision", one_of(vec![def_ref("backgroundOwnerRevision"), null_type()])
                .describe("The revision the caller read. Omitted means \"act on whatever state is current\"; a wrong value is refused with `data.reason=revision_conflict` and the current revision, never silently overwritten.")),
            ]).required(["identity", "taskId"]).closed()),
            ("backgroundControlResult", object([
                ("kind", enum_strs(&["backgroundRetain", "backgroundStop"]).typed(TypeName::String)),
                ("taskId", def_ref("backgroundTaskId")),
                ("ownerScope", enum_strs(&["turn", "session"]).typed(TypeName::String)),
                ("ownerSessionId", def_ref("namespacedId")),
                ("revision", def_ref("backgroundOwnerRevision")),
                ("state", enum_strs(&["running", "exited", "stopped", "unknown"]).typed(TypeName::String)),
                ("stopReason", one_of(vec![string(), null_type()])),
                ("activeProcesses", one_of(vec![integer().min(0), null_type()])),
                ("duplicate", boolean()
                .describe("True when the state the call asked for was already the state: repeating a retain or a stop is not a second act, and it does not advance the revision.")),
                ("retainedAt", one_of(vec![def_ref("timestamp"), null_type()])),
                ("deadlineAt", one_of(vec![def_ref("timestamp"), null_type()])),
                ("deadlineScope", enum_strs(&["explicit", "session_end"]).typed(TypeName::String)),
                ("userActionEventRef", one_of(vec![def_ref("namespacedId"), null_type()])),
            ]).required(["kind", "taskId", "ownerScope", "ownerSessionId", "revision", "state", "duplicate", "deadlineScope"]).closed()),
            ("taskTokenUsage", one_of(vec![object([
                ("inputTokens", integer().min(0)),
                ("cachedInputTokens", one_of(vec![integer().min(0), null_type()])),
                ("outputTokens", integer().min(0)),
                ("reasoningTokens", one_of(vec![integer().min(0), null_type()])),
            ]).required(["inputTokens", "outputTokens"]).closed(), null_type()])
            .describe("Measured across all runs, including resumes. Cached and reasoning counts are subsets of input and output respectively; null when not fully reported. A null usage means at least one run is unavailable or incomplete.")),
            ("taskRoleSnapshot", object([
                ("roleId", one_of(vec![string().min_len(1), null_type()])
                .describe("The role the parent named at spawn. `null` = no role was named, or the row is old enough that nobody recorded one — the two are indistinguishable on purpose, and neither may be filled in from the current role directory.")),
                ("name", one_of(vec![string(), null_type()])
                .describe("The role's display name **as it was at spawn**. Renaming the role later does not change this field: history states what ran, not what the directory says now.")),
                ("kind", one_of(vec![string(), null_type()])
                .describe("The duty template at spawn (`coordinator` / `executor` / `planner` / `reviewer` / `custom`), or `null` when it was not recorded.")),
                ("modelRef", one_of(vec![
                    object([
                        ("connectionId", def_ref("namespacedId")),
                        ("modelId", string().min_len(1)),
                    ])
                    .required(["connectionId", "modelId"])
                    .closed(),
                    null_type(),
                ])
                .describe("The model the role was **configured** with at spawn. This is a different fact from `identity`: a role child may run on the parent's provider while its role is configured for another model, and both halves have to be sayable without picking one.")),
            ])
            .required(["roleId", "name", "kind", "modelRef"])
            .closed()),
            ("taskIdentitySnapshot", object([
                ("provider", one_of(vec![string(), null_type()])
                .describe("The provider id the child's requests actually went to (the runner's `provider_id()` at the moment the spawn was pinned), or `null` when the runner could not state one.")),
                ("connectionId", one_of(vec![def_ref("namespacedId"), null_type()])
                .describe("The connection that model belongs to, resolved from the committed directory at spawn. `null` when the running model is on no connection, or on more than one — an ambiguous match is recorded as unknown rather than guessed.")),
                ("modelId", one_of(vec![string().min_len(1), null_type()])
                .describe("The model the child really requested.")),
                ("protocol", one_of(vec![string(), null_type()])
                .describe("The wire protocol of that connection, from the same directory read.")),
                ("configRevision", one_of(vec![integer().min(0), null_type()])
                .describe("The `harness.connections` revision those role/connection facts were read from. `null` = no connections document existed at spawn; `0` would claim a revision that never existed.")),
            ])
            .required([
                "provider",
                "connectionId",
                "modelId",
                "protocol",
                "configRevision",
            ])
            .closed()),
            ("taskListParams", object([
                ("identity", def_ref("identity")
                .describe("Must name the **parent turn** (`sessionId` + `branchId` + `turnId`). `turnId` is required: a list that names no turn cannot be ownership-checked, so it is refused with `data.reason=identity_turn_missing`. A request that also carries `taskId` is refused (`data.reason=task_id_not_allowed`): one child is `task.read`, and a list must not be able to smuggle one, nor be mistaken for one.")),
            ])
            .required(["identity"])
            .closed()),
            ("taskListResult", object([
                ("kind", const_str("taskList")),
                ("parentTurnId", def_ref("namespacedId")),
                ("maxChildren", integer().min(0)),
                ("workRequestLimit", one_of(vec![integer().min(0), null_type()])
                .describe("The ceiling the turn **stated** for its own work requests.")),
                ("poolRequestLimit", one_of(vec![integer().min(0), null_type()])
                .describe("The ceiling of the pool the parent and its children share: the work limit plus the one tool-less wrap-up the loop allows. Stated apart from `workRequestLimit` so neither can be read as the other.")),
                ("budgetMode", enum_strs(&["finite", "unbounded", "unknown"]).typed(TypeName::String)),
                ("available", one_of(vec![integer().min(0), null_type()])),
                ("reservedRequestsTotal", one_of(vec![integer().min(0), null_type()])
                .describe("Total requests the ledger still holds for children that have not settled: the sum of `ledger.reservedByChild`. `null` when no ledger is known. It is the committed reservation, not spent tokens or requests.")),
                ("pendingChildren", one_of(vec![integer().min(0), null_type()])
                .describe("Children that have not reached a terminal phase (spawned, running, or queued — queued children are not settled). The same count the pool refusal facts report. `null` when this process does not hold the turn and only the durable rows are known.")),
                ("queuedChildren", one_of(vec![integer().min(0), null_type()])
                .describe("Children waiting for a concurrency slot; a subset of `pendingChildren` and of the queue admission order. `null` when the live turn state is not held here.")),
                ("ledger", one_of(vec![object_bare(), null_type()])
                .describe("The pool's ledger as the service reports it (`limit`, `spent`, `parentSpent`, `spentByChild`, `reservedByChild`).")),
                ("childrenUsage", def_ref("taskTokenUsage")
                .describe("Sum across all children, null if the list or any child usage is unavailable.")),
                ("children", array_of(object([
                    ("usage", def_ref("taskTokenUsage")),
                    ("usageUnavailableReason", one_of(vec![string(), null_type()])),
                    ("taskId", def_ref("namespacedId")),
                    ("parentTurnId", def_ref("namespacedId")),
                    ("childSessionId", def_ref("namespacedId")),
                    ("workspaceMode", enum_strs(&["read_only", "isolated_write"])
                    .typed(TypeName::String)),
                    ("phase", enum_strs(&["spawned", "queued", "running", "settled", "unknown"])
                    .typed(TypeName::String)),
                    ("origin", enum_strs(&["model_task_spawn", "auto_reviewer", "goals_evaluator", "unknown"])
                    .typed(TypeName::String)
                    .describe("How the child was started, recorded at spawn: `model_task_spawn` for `task.spawn`, `auto_reviewer` for the harness's automatic whole-delivery reviewer, `goals_evaluator` for an internal goals evaluator. A resume keeps the original value; a row that predates the field reads `unknown` and is never guessed from prompt text or role id.")),
                    ("detached", boolean()
                    .describe("The detach authorization recorded at spawn (F3B C1): the user's fish school was on, so the parent's **normal** end neither waits for nor cancels this child. It is what lets a reader tell a child still `queued`/`running` under a finished turn (background work that is admitted as slots free) from a child nobody will collect (unreported). A user Stop still stops it like any other child.")),
                    ("reservedRequests", integer().min(0)),
                    ("lastProgress", one_of(vec![
                        null_type(),
                        object([
                            ("note", string()
                            .describe("The step the child last reported (`model`, or a tool and its target). It is the child's own durable step, never a summary read off the parent's tool result.")),
                            ("atMs", integer().min(0)),
                            ("spentByChild", integer().min(0)),
                        ])
                        .required(["note", "atMs"])
                        .closed(),
                    ])
                    .describe("`null` when the child has reported no step yet.")),
                    ("timeLimitsKnown", boolean()
                    .describe("True when `wallClockMs`/`toolTimeMs` are the bounds the child was resolved under. False = the durable record predates those columns: the two numbers are not a statement and the unlimited flags are absent.")),
                    ("wallClockMs", integer().min(0)),
                    ("wallClockUnlimited", boolean()
                    .describe("True when `wallClockMs` is 0 because no total wall clock applies, not because the deadline is zero.")),
                    ("toolTimeMs", integer().min(0)),
                    ("toolTimeUnlimited", boolean()
                    .describe("True when `toolTimeMs` is 0 because there is no cumulative tool allowance; individual calls are bounded by no progress.")),
                    ("toolTimeSpentMs", integer().min(0)),
                    ("toolTimeExhausted", boolean()),
                    ("result", one_of(vec![object_bare(), null_type()])
                    .describe("The child's result, with the field set `task.read` carries (`resultRevision`, `status`, `summary`, `artifactRefs`, `requestsUsed`, …). `resultRevision` is the revision this row is about; a later revision replaces it.")),
                    ("role", def_ref("taskRoleSnapshot")
                    .describe("The role recorded at spawn (`null` fields when none was named or the row predates the snapshot). Read from the row, never from the current role directory.")),
                    ("identity", def_ref("taskIdentitySnapshot")
                    .describe("The execution identity recorded at spawn: provider, connection, model, protocol and the directory revision they were read from.")),
                ])
                .required(["taskId", "parentTurnId", "childSessionId", "phase", "role", "identity"])
                .closed())),
                ("childrenSource", enum_strs(&["live", "durable"])
                .typed(TypeName::String)
                .describe("`live` = this process holds the turn and answered from its own children; `durable` = the turn belongs to an earlier process (a restart) and the rows came from the durable task record. Stated so a reader never has to guess why the live step fields are absent.")),
                ("readFailed", boolean()
                .describe("True when the durable task record could not be read: `children` is then empty and `readFailureReason` says why. A list that could not be read is never shown as an empty one that was read.")),
                ("readFailureReason", one_of(vec![string(), null_type()])
                .describe("The store's own sentence when `readFailed` is true; `null` otherwise.")),
            ])
            .required([
                "kind",
                "parentTurnId",
                "maxChildren",
                "workRequestLimit",
                "poolRequestLimit",
                "childrenSource",
                "children",
            ])
            .closed()),
            ("taskReadParams", object([
                ("identity", def_ref("identity")
                .describe("Must name the **parent turn** (`sessionId` + `branchId` + `turnId`) that spawned the child. `turnId` is not optional here: a read that names no turn cannot be ownership-checked, so it is refused with `data.reason=identity_turn_missing`. `operationId`/`requestId` are not required because a read answers no pending operation or request — requiring them would force every client to invent a value the server could not verify.")),
                ("taskId", def_ref("namespacedId")
                .describe("The child (`task:<millis>-<n>`), as `task.spawn` returned it.")),
            ])
            .required(["identity", "taskId"])
            .closed()),
            ("taskReadResult", object([
                ("kind", const_str("taskRead")),
                ("usage", def_ref("taskTokenUsage")),
                ("usageUnavailableReason", one_of(vec![string(), null_type()])),
                ("taskId", def_ref("namespacedId")),
                ("parentTurnId", def_ref("namespacedId")),
                ("childSessionId", def_ref("namespacedId")),
                ("childIdentity", object([
                    ("sessionId", def_ref("namespacedId")),
                    ("branchId", def_ref("namespacedId")),
                ]).required(["sessionId", "branchId"]).closed()),
                ("workspaceMode", enum_strs(&["read_only", "isolated_write"])
                .typed(TypeName::String)),
                ("phase", enum_strs(&["spawned", "queued", "running", "settled", "unknown"])
                .typed(TypeName::String)),
                ("origin", enum_strs(&["model_task_spawn", "auto_reviewer", "goals_evaluator", "unknown"])
                .typed(TypeName::String)
                .describe("How the child was started, recorded at spawn; a resume keeps the original value, and an old row reads `unknown` rather than a guess. The same field `task.list` carries.")),
                ("detached", boolean()
                .describe("The detach authorization recorded at spawn: the parent's normal end neither waits for nor cancels this child, and a queued one is admitted as slots free. The same bit `task.list` carries.")),
                ("reservedRequests", integer().min(0)),
                ("timeLimitsKnown", boolean()
                .describe("True when `wallClockMs`/`toolTimeMs` are the bounds the child was resolved under. False = the durable record predates those columns: the two numbers are not a statement and the unlimited flags are absent.")),
                ("wallClockMs", integer().min(0)),
                ("wallClockUnlimited", boolean()
                .describe("True when `wallClockMs` is 0 because no total wall clock applies, not because the deadline is zero.")),
                ("toolTimeMs", integer().min(0)),
                ("toolTimeUnlimited", boolean()
                .describe("True when `toolTimeMs` is 0 because there is no cumulative tool allowance; individual calls are bounded by no progress.")),
                ("toolTimeSpentMs", integer().min(0)),
                ("toolTimeExhausted", boolean()),
                ("toolCalls", array_of(object_bare())
                .describe("The child's **own** tool calls, in the order it made them: `{tool, targetKind, target, outcome, errorClass, durationMs}`. This is the whole reason the method exists — the parent's tool result carries only a summary and a reference, and a child's per-call log must never be pushed into the parent's event stream. No argument text appears here: the arguments are the parent's authorisation scope, and the target is the kernel's own normalised `ToolTarget`.")),
                ("toolCallsKnown", boolean()
                .describe("False when the answer comes from the durable record alone (a child from an earlier process): the row then has no tool log, and an empty `toolCalls` is *unknown*, not 'it called nothing'.")),
                ("toolCallsTruncated", boolean()),
                ("result", one_of(vec![object_bare(), null_type()])
                .describe("The child's folded result, or null while it is still running. Null is 'not yet', never 'no result'.")),
                ("role", def_ref("taskRoleSnapshot")
                .describe("The role recorded at spawn — the same object `task.list` carries, so a read before and after settlement names one identity.")),
                ("identity", def_ref("taskIdentitySnapshot")
                .describe("The execution identity recorded at spawn — the same object `task.list` carries.")),
            ])
            .required([
                "kind",
                "taskId",
                "parentTurnId",
                "phase",
                "toolCalls",
                "toolCallsKnown",
                "role",
                "identity",
            ])
            .closed()),
            ("taskCancelParams", object([
                ("identity", def_ref("identity")
                .describe("Must name the **parent turn** (`sessionId` + `branchId` + `turnId`) that owns the child; the server compares it with the pair recorded at spawn and refuses a mismatch with `-32042` and `data.reason=not_your_child`. A cancel that names no turn is refused with `data.reason=identity_turn_missing` before anything is stopped. `operationId`/`requestId` are not required: a cancel answers no pending operation or request, and requiring them would force a client to invent an identity dimension the server could not verify.")),
                ("taskId", def_ref("namespacedId")),
                ("reason", enum_strs(&["user_stop", "user_stop_child", "owner_shutdown", "system_timeout"])
                .typed(TypeName::String)
                .describe("Why the child is being stopped. It reaches the child's cancel token as the first requester's reason, so a later deadline cannot relabel the stop.")),
            ])
            .required(["identity", "taskId"])
            .closed()),
            ("taskCancelResult", object([
                ("kind", const_str("taskCancel")),
                ("taskId", def_ref("namespacedId")),
                ("parentTurnId", def_ref("namespacedId")),
                ("accepted", boolean()
                .describe("Whether a stop was actually issued. A refusal is this false plus a reason — a business answer, never an error code a client would retry.")),
                ("reason", enum_strs(&["cancel_requested", "already_settled", "unknown_task"])
                .typed(TypeName::String)
                .describe("`cancel_requested` = accepted; `already_settled` = nothing to stop (a terminal child); `unknown_task` = nothing by that id (the phase is then `unknown`, because there is no state to report). A child owned by another turn is refused at the fault level (-32042 not_attached) instead, because that is a claim about the caller, not a fact about the child.")),
                ("phaseBefore", enum_strs(&["spawned", "queued", "running", "settled", "unknown"])
                .typed(TypeName::String)),
                ("phase", enum_strs(&["spawned", "queued", "running", "settled", "unknown"])
                .typed(TypeName::String)),
                ("cancelRequested", boolean()),
                ("settled", boolean()
                .describe("True only when the child holds a terminal record after this call. It is **not** inferred from the stop being accepted: a settlement whose durable write or publication was refused leaves the child non-terminal, and this stays false.")),
                ("drained", boolean()
                .describe("True only when the child settled **itself** inside the drain bound and its settlement was published. False is either the timeout path or the unpublished-settlement path, and `pending` says which.")),
                ("quiescent", boolean()
                .describe("True only when the child is terminal, its settlement is published (not `pending`), AND no process it registered can still prove it is running — read from the registry at the moment of this answer, never inferred from `settled`. A terminal row whose process survives is reported here as non-quiescent.")),
                ("pending", boolean()
                .describe("True when the cancel was requested but the child's settlement was not published: its cancellation is real, its terminal record is not (yet), and its reservation stays on the turn's books. `quiescence_pending` in `note` says the same thing in words. False means `settled`/`quiescent` are the finished answer.")),
                ("processesStillRunning", array_of(string().max_len(512))
                .max_items(64)
                .describe("The processes this child registered that cannot prove they stopped, as `<taskId>: <description>` lines, read when this answer was formed. Empty is a claim the registry can back; a non-empty list means `quiescent` is false and the child's side effects may still be happening.")),
                ("note", string()
                .describe("One sentence the UI may show verbatim: what happened, and what could not be proven.")),
            ])
            .required([
                "kind",
                "taskId",
                "accepted",
                "reason",
                "phase",
                "settled",
                "drained",
                "quiescent",
                "pending",
            ])
            .closed()),
            ("taskResumeParams", object([
                ("identity", def_ref("identity")
                .describe("Must name the **parent turn** (`sessionId` + `branchId` + `turnId`) that spawned the child — the same claim `task.read` makes, checked the same way: a missing `turnId` is `-32602` with `data.reason=identity_turn_missing`, and a turn that does not own the child is `-32042 not_attached` with `data.reason=not_your_child`. `operationId`/`requestId` are not required: a resume answers no pending operation or request.")),
                ("taskId", def_ref("namespacedId")
                .describe("The child to continue, as `task.spawn` (or a previous resume) returned it.")),
                ("prompt", string()
                .min_len(1)
                .max_len(4096)
                .describe("What to do next, in the user's or the view's own words. It is appended to the child's own conversation, so the child still knows what it already did; it does not replace its history. Required: a resume with nothing new to do is the same job run twice, which is what the one-job-one-run rule forbids (`data.reason=prompt_missing`).")),
            ])
            .required(["identity", "taskId", "prompt"])
            .closed()),
            ("taskResumeResult", object([
                ("kind", const_str("taskResume")),
                ("taskId", def_ref("namespacedId")),
                ("parentTurnId", def_ref("namespacedId")),
                ("childSessionId", def_ref("namespacedId")
                .describe("The **same** session the child had before it settled: a resume continues that child, it does not start a new one under its id.")),
                ("status", enum_strs(&["running", "queued"])
                .typed(TypeName::String)
                .describe("`running` = it started now; `queued` = accepted and waiting for a free slot, exactly like any other start — a resume never bypasses the child cap.")),
                ("queued", boolean()
                .describe("The same fact as `status == \"queued\"`, spelled the way `task.list`/`task.spawn` spell it, so a view reading one field and a trace reading the other cannot disagree. `status` and `queued` are the whole receipt: whether the child could be continued at all is a fault (`-32602` with `data.reason=not_resumable`), not a field here.")),
            ])
            .required(["kind", "taskId", "parentTurnId", "childSessionId", "status", "queued"])
            .closed()),
            ("operationReconcileParams", object([
                ("identity", object_bare()
                .describe("Must name session, branch, turn **and** operation: a manual reconcile closes exactly one operation of one turn, so an identity missing a dimension is refused rather than guessed (D4.5-A1).")),
                ("resolvedState", enum_strs(&["committed", "not_executed", "unknown"])
                .typed(TypeName::String)
                .describe("What the user says the external state is. Recorded as their statement: the operation ends `reconciled`, never `committed`, and the tool result stays `outcome_unknown`/`audit_only`.")),
                ("note", string()
                .min_len(1)
                .max_len(1024)
                .describe("What the user checked, in their own words.")),
                ("evidenceRef", string()
                .min_len(1)
                .max_len(512)),
                ("reconcileOwner", const_str("user")
                .describe("Only a person can attest for a person; a machine owner is refused.")),
                ("attestation", const_str("user_attested")
                .describe("The one attestation a manual reconcile carries. It states that the user checked and takes responsibility; it is never a verification verdict.")),
            ])
            .required(["identity", "resolvedState", "reconcileOwner", "attestation"])
            .closed()),
            ("reconcileResult", object([
                ("kind", const_str("reconcile")),
                ("turnId", def_ref("namespacedId")),
                ("operationId", def_ref("namespacedId")),
                ("resolvedState", enum_strs(&["committed", "not_executed", "unknown"])
                .typed(TypeName::String)),
                ("reconcileOwner", enum_strs(&["user", "current_process", "next_start"])
                .typed(TypeName::String)),
                ("attestation", enum_strs(&["user_attested"])
                .typed(TypeName::String)),
                ("eventId", def_ref("namespacedId")),
                ("sequence", integer()
                .min(1)),
                ("alreadyRecorded", boolean()
                .describe("True when the identical attestation was already durable: a repeated click is not a second record and not an error.")),
                ("remainingUnknown", array_of(
                    def_ref("namespacedId"),
                )
                .max_items(256)
                .describe("Operations of the same turn that still owe a person a decision. Empty means this turn is fully reconciled.")),
                ("unfrozen", boolean()
                .describe("True when nothing of that turn still needs a person, i.e. the branch is not held by an unreconciled unknown any more.")),
                ("claimReleased", boolean()
                .describe("True only when this call handed back a claim the process was actually holding (a cancelled turn whose execution was not proven stopped). A restart holds no claim, so it reports false — that is not a refusal.")),
            ])
            .required(["kind", "turnId", "operationId", "resolvedState", "reconcileOwner", "attestation", "eventId", "sequence", "alreadyRecorded", "remainingUnknown", "unfrozen", "claimReleased"])
            .closed()),
            ("leaseAcquireParams", object([
                ("identity", def_ref("identity")),
                ("purpose", enum_strs(&["writer", "maintenance", "export"])
                .typed(TypeName::String)),
                ("ttlMs", integer()
                .min(1000)
                .max(3600000)),
            ])
            .required(["identity", "purpose", "ttlMs"])
            .closed()),
            ("leaseRenewParams", object([
                ("leaseId", def_ref("namespacedId")),
                ("ttlMs", integer()
                .min(1000)
                .max(3600000)),
            ])
            .required(["leaseId", "ttlMs"])
            .closed()),
            ("leaseReleaseParams", object([
                ("leaseId", def_ref("namespacedId")),
                ("reason", enum_strs(&["done", "client_gone", "superseded", "error"])
                .typed(TypeName::String)),
            ])
            .required(["leaseId", "reason"])
            .closed()),
            ("leaseStatusParams", object([
                ("leaseId", def_ref("namespacedId")),
            ])
            .required(["leaseId"])
            .closed()),
            ("leaseResult", object([
                ("kind", const_str("lease")),
                ("leaseId", def_ref("namespacedId")),
                ("status", enum_strs(&["held", "renewed", "released", "expired", "unknown"])
                .typed(TypeName::String)),
                ("expiresAt", one_of(vec![
                    def_ref("timestamp"),
                    null_type(),
                ])),
                ("holderRef", string()
                .min_len(1)
                .max_len(128)),
            ])
            .required(["kind", "leaseId", "status"])
            .closed()),
            ("usageParams", object([
                ("identity", def_ref("identity")),
                ("turnId", def_ref("namespacedId")
                .describe("Which turn's ledger to read. Omitted means the branch's newest terminal, which is what a panel wants right after a turn finishes. A turnId that belongs to another session or branch is not served.")),
                ("limitRows", integer()
                .min(1)
                .max(4096)
                .describe("Ceiling on returned request rows (default 64). Up to 4096 lets a client read a long turn's whole ledger; the bounds still cap one reply, and a caller can never be handed an unbounded array.")),
            ])
            .required(["identity"])
            .closed()),
            ("usageResult", object([
                ("kind", const_str("usage")),
                ("turnId", def_ref("namespacedId")),
                ("requests", array_of(
                    object_bare(),
                )
                .max_items(4096)
                .describe("The turn's per-request ledger rows, in booking order, each one an events-contract `usageBlock` (validated against that schema, not restated here). The rows are the fact; no total is returned, because a total that cannot be decomposed is exactly what context.md L1 forbids.")),
                ("usageComplete", boolean()
                .describe("True iff every logical request's latest attempt carried a provider report (context.md L9). False means some row is an explicit `provider_missing`, not that rows are missing from this reply.")),
                ("missingRequestIds", array_of(
                    def_ref("namespacedId"),
                )),
                ("truncated", boolean()
                .describe("True when the reader's own limitRows cut the list. An explicit short answer, never a silent one.")),
            ])
            .required(["kind", "turnId", "requests", "usageComplete", "missingRequestIds", "truncated"])
            .closed()),
            ("diagnosticsParams", object([
                ("scope", enum_strs(&["instance", "connection", "session"])
                .typed(TypeName::String)),
                ("sessionId", def_ref("namespacedId")),
            ])
            .required(["scope"])
            .closed()),
            ("diagnosticsResult", object([
                ("kind", const_str("diagnostics")),
                ("generatedAt", def_ref("timestamp")),
                ("counters", object([
                    ("connections", integer()
                    .min(0)),
                    ("sessions", integer()
                    .min(0)),
                    ("subscriptions", integer()
                    .min(0)),
                    ("queuedFrames", integer()
                    .min(0)),
                    ("queuedBytes", integer()
                    .min(0)),
                    ("droppedDiagnostics", integer()
                    .min(0)),
                    ("damagedSubscriptions", integer()
                    .min(0)),
                ])
                .required(["connections", "sessions", "subscriptions", "queuedFrames", "queuedBytes", "droppedDiagnostics", "damagedSubscriptions"])
                .closed()),
            ])
            .required(["kind", "generatedAt", "counters"])
            .closed()),
            ("pingParams", object([
                ("nonce", string()
                .min_len(1)
                .max_len(64)),
            ])
            .closed()),
            ("pingResult", object([
                ("kind", const_str("ping")),
                ("serverTime", def_ref("timestamp")),
                ("instanceEpoch", def_ref("instanceEpoch")),
                ("nonce", string()
                .min_len(1)
                .max_len(64)),
            ])
            .required(["kind", "serverTime", "instanceEpoch"])
            .closed()),
            ("shutdownParams", object([
                ("mode", enum_strs(&["graceful", "immediate"])
                .typed(TypeName::String)),
                ("reason", string()
                .min_len(1)
                .max_len(128)),
                ("drainTimeoutMs", integer()
                .min(0)
                .max(60000)),
            ])
            .required(["mode", "reason"])
            .closed()),
            ("shutdownResult", object([
                ("kind", const_str("shutdown")),
                ("stopping", const_bool(true)),
            ])
            .required(["kind", "stopping"])
            .closed()),
            ("profileScope", object([
                ("profileId", def_ref("namespacedId")),
            ])
            .required(["profileId"])
            .closed()
            .describe("A request scoped to one profile's authoritative store. The server refuses any scope that is not the profile it serves: a connection to profile A cannot enumerate or read profile B's history.")),
            ("sessionScope", object([
                ("profileId", def_ref("namespacedId")),
                ("backendId", def_ref("namespacedId")),
            ])
            .required(["profileId", "backendId"])
            .closed()
            .describe("Listing scope: one profile plus one execution-backend namespace inside it.")),
            ("sessionCursor", string()
            .min_len(3)
            .max_len(600)
            .pattern("^[^|]+\\|[^|]+$")
            .describe("Opaque keyset cursor `sessionId|branchId` naming the last entry of the previous page. Namespaced ids never contain '|', so the split is unambiguous; a forged cursor can only move the window inside the caller's own scope, never widen it.")),
            ("sessionTerminalRef", object([
                ("turnId", def_ref("namespacedId")),
                ("terminalState", enum_strs(&["completed", "failed", "cancelled", "budget_exhausted", "delivered_unverified"])
                .typed(TypeName::String)),
                ("recordedAt", def_ref("timestamp")),
            ])
            .required(["turnId", "terminalState", "recordedAt"])
            .closed()
            .describe("The branch's most recent published turn_terminal, reduced to what a session list needs. terminal=null means the branch has no terminal yet, which is not the same as completed.")),
            ("sessionSummary", object([
                ("sessionId", def_ref("namespacedId")),
                ("branchId", def_ref("namespacedId")),
                ("updatedAt", def_ref("timestamp")),
                ("lastSequence", integer()
                .min(1)),
                ("lastPublishedSequence", integer()
                .min(0)),
                ("eventCount", integer()
                .min(1)),
                ("terminal", one_of(vec![
                    def_ref("sessionTerminalRef"),
                    null_type(),
                ])),
            ])
            .required(["sessionId", "branchId", "updatedAt", "lastSequence", "lastPublishedSequence", "eventCount", "terminal"])
            .closed()
            .describe("One discovered session branch. lastSequence is the durable watermark and lastPublishedSequence the published one: when they differ there is unpublished work, which is not the same as a missing turn.")),
            ("sessionListParams", object([
                ("scope", def_ref("sessionScope")),
                ("cursor", one_of(vec![
                    def_ref("sessionCursor"),
                    null_type(),
                ])
                .describe("null starts from the beginning. The cursor is returned by the previous response as nextCursor.")),
                ("limit", integer()
                .min(1)
                .max(200)
                .default_int(50)
                .describe("Page size. Bounded on purpose: a listing must never be able to produce a response larger than one frame.")),
            ])
            .required(["scope"])
            .closed()),
            ("sessionListResult", object([
                ("kind", const_str("sessionList")),
                ("scope", def_ref("sessionScope")),
                ("sessions", array_of(def_ref("sessionSummary"))
                .max_items(200)),
                ("nextCursor", one_of(vec![
                    def_ref("sessionCursor"),
                    null_type(),
                ])),
                ("hasMore", boolean()),
            ])
            .required(["kind", "scope", "sessions", "nextCursor", "hasMore"])
            .closed()
            .describe("A bounded page ordered by (sessionId, branchId). nextCursor is null exactly when hasMore is false; a caller that ignores the cursor still makes progress because the page is bounded.")),
            ("blobReadParams", object([
                ("scope", def_ref("profileScope")),
                ("digest", def_ref("digest")),
                ("offset", integer()
                .min(0)
                .default_int(0)),
                ("maxBytes", integer()
                .min(1)
                .max(1048576)
                .default_int(262144)
                .describe("Upper bound for one response. Together with maxFrameBytes this keeps a read inside one frame even for a multi-megabyte tool output.")),
                ("encoding", enum_strs(&["utf8", "base64"])
                .typed(TypeName::String)
                .default_str("utf8")
                .describe("utf8 returns text on a character boundary; base64 returns the exact bytes for non-text content.")),
            ])
            .required(["scope", "digest"])
            .closed()
            .describe("Reads bytes of a content address that an event of this profile already references. The server refuses a digest it cannot find a reference for, so this is not a path read.")),
            ("blobReadResult", object([
                ("kind", const_str("blob")),
                ("blobId", string()
                .pattern("^blob:sha256:[0-9a-f]{64}$")),
                ("digest", def_ref("digest")),
                ("totalBytes", integer()
                .min(0)),
                ("offset", integer()
                .min(0)),
                ("bytesReturned", integer()
                .min(0)),
                ("complete", boolean()),
                ("nextOffset", one_of(vec![
                    integer()
                    .min(1),
                    null_type(),
                ])),
                ("encoding", enum_strs(&["utf8", "base64"])
                .typed(TypeName::String)),
                ("text", one_of(vec![
                    string(),
                    null_type(),
                ])),
                ("base64", one_of(vec![
                    string(),
                    null_type(),
                ])),
                ("hashVerified", const_bool(true)
                .describe("The bytes returned were hashed and matched the digest before leaving the store. A mismatch is an error, never a partial body.")),
                ("utf8BoundaryTrimmed", boolean()
                .describe("True when the requested range ended inside a multi-byte character and the response was cut back to the previous character boundary. The next read continues from nextOffset, so no byte is lost and no invalid text is produced.")),
            ])
            .required(["kind", "blobId", "digest", "totalBytes", "offset", "bytesReturned", "complete", "nextOffset", "encoding", "text", "base64", "hashVerified", "utf8BoundaryTrimmed"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("encoding", const_str("utf8")),
                    ])
                    .required(["encoding"]),
                    properties_only([
                        ("text", string()),
                        ("base64", null_type()),
                    ]),
                ),
                when(
                    properties_only([
                        ("encoding", const_str("base64")),
                    ])
                    .required(["encoding"]),
                    properties_only([
                        ("text", null_type()),
                        ("base64", string()),
                    ]),
                ),
            ])
            .describe("One bounded chunk of a referenced blob. complete=false with nextOffset set means 'call again'; complete=true means the whole content was covered by this response and every previous one.")),
            ("resultUnion", one_of(vec![
                def_ref("helloResult"),
                def_ref("submitResult"),
                def_ref("attachResult"),
                def_ref("fetchResult"),
                def_ref("canonicalHistoryResult"),
                def_ref("detachResult"),
                def_ref("approvalResult"),
                def_ref("cancelResult"),
                def_ref("recallResult"),
                def_ref("rewindReadResult"),
                def_ref("rewindRestoreResult"),
                def_ref("sessionCompactResult"),
                def_ref("sideQuestionResult"),
                def_ref("sideQuestionCancelResult"),
                def_ref("taskListResult"),
                def_ref("taskReadResult"),
                def_ref("taskCancelResult"),
                def_ref("taskResumeResult"),
                def_ref("backgroundListResult"),
                def_ref("backgroundReadResult"),
                def_ref("backgroundControlResult"),
                def_ref("reconcileResult"),
                def_ref("leaseResult"),
                def_ref("diagnosticsResult"),
                def_ref("usageResult"),
                def_ref("pingResult"),
                def_ref("shutdownResult"),
                def_ref("sessionListResult"),
                def_ref("blobReadResult"),
                object([
                    ("kind", const_str("historyMemorySources")),
                    ("sources", array_of(object([
                        ("eventId", string().min_len(1)),
                        ("recordedAt", string().min_len(1)),
                        ("userTextRef", def_ref("blobRef")),
                        ("sequence", integer().min(1)),
                        ("sourceBranch", string().min_len(1)),
                    ]).required(["eventId", "recordedAt", "userTextRef"]).closed())),
                    ("nextBeforeSequence", integer().min(1).nullable()),
                    ("authority", object_bare()),
                    ("maxSources", integer().min(1)),
                ]).required(["kind", "sources"]).closed(),
                object([
                    ("kind", const_str("historyInvalidated")),
                    ("invalidated", const_bool(true)),
                    ("visibleThroughSequence", integer().min(0)),
                    ("historyVersion", integer().min(0)),
                ]).required(["kind", "invalidated"]).closed(),
                // Seven reply shapes that already had a frozen home in `config.schema.json`,
                // inlined into this document's table (see `inlined_config_defs`). Their
                // absence from this union is why a strict validator refused every success
                // frame these six methods produced.
                def_ref("schemaReply"),
                def_ref("getPresent"),
                def_ref("getAbsent"),
                def_ref("validateReply"),
                def_ref("patchCommitted"),
                def_ref("patchConflict"),
                def_ref("runtimeDescribe"),
                // memory + question (B1 second batch): ten branches, five of them the
                // `memory.mutate` outcomes — one kind, discriminated by `outcome`, so a
                // union with a single loose branch would have declared "written" and
                // "refused" as the same shape.
                def_ref("memoryQueryResult"),
                def_ref("memoryReadResult"),
                def_ref("memoryMutationApplied"),
                def_ref("memoryMutationMerged"),
                def_ref("memoryMutationReplayed"),
                def_ref("memoryMutationConflict"),
                def_ref("memoryMutationRefused"),
                def_ref("memoryImportResult"),
                def_ref("memoryObserveResult"),
                def_ref("questionResult"),
                def_ref("scheduleHostResult"),
                def_ref("scheduleReceiptResult"),
                def_ref("scheduleProjectionCapacityResult"),
                def_ref("scheduledMemoryLookupResult"),
                // goal (B1 third batch): twenty branches. `goal.read` carries the card without
                // `accepted`; the five yes/no methods carry it; each of update/pause/resume
                // splits into accepted / refused / revision-conflict, and the conflict shape is
                // its own because the caller needs `storedRevision` to retry.
                def_ref("goalListResult"),
                def_ref("goalReadResult"),
                def_ref("goalCreateAccepted"),
                def_ref("goalCreateRefused"),
                def_ref("goalUpdateAccepted"),
                def_ref("goalUpdateRefused"),
                def_ref("goalUpdateConflict"),
                def_ref("goalPauseAccepted"),
                def_ref("goalPauseRefused"),
                def_ref("goalPauseConflict"),
                def_ref("goalResumeAccepted"),
                def_ref("goalResumeRefused"),
                def_ref("goalResumeConflict"),
                def_ref("goalAttestManualAccepted"),
                def_ref("goalAttestManualRefused"),
                def_ref("goalSubmitWindowDelivered"),
                def_ref("goalSubmitWindowAccepted"),
                def_ref("goalSubmitWindowRefused"),
            ])
            .describe("Results are discriminated by kind. Which method may answer with which kind is a rule (ipc-v1.md R6), not something JSON Schema can tie to the request.")),
            ("methodName", enum_strs(&["hello", "session.submit", "session.attach", "session.detach", "session.list", "session.compact", "session.sideQuestion", "session.sideConversation", "session.sideQuestionCancel", "history.memorySources", "history.invalidate", "event.fetch", "blob.read", "approval.respond", "question.respond", "scheduleHost.respond", "scheduleHost.publishReceipt", "scheduleHost.maintainProjection", "operation.reconcile", "turn.cancel", "turn.recall", "rewind.read", "rewind.restore", "task.list", "task.read", "task.cancel", "task.resume", "background.list", "background.read", "background.retain", "background.stop", "lease.acquire", "lease.renew", "lease.release", "lease.status", "diagnostics.query", "usage.query", "config.schema", "config.get", "config.validate", "config.patch", "runtime.describe", "memory.query", "memory.read", "memory.mutate", "memory.lookupScheduled", "memory.import", "memory.observeFiles", "goal.list", "goal.read", "goal.create", "goal.update", "goal.pause", "goal.resume", "goal.submitWindow",
                "goal.attestManual", "ping", "server.shutdown"])
            .typed(TypeName::String)
            .describe("Closed method catalog for ipc/1. Unknown methods get -32601 and the connection stays open.")),
            ("rpcRequest", object([
                ("jsonrpc", const_str("2.0")),
                ("id", def_ref("rpcId")),
                ("method", def_ref("methodName")),
                ("params", object_bare()),
            ])
            .required(["jsonrpc", "id", "method", "params"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("method", const_str("hello")),
                    ])
                    .required(["method"]),
                    properties_only([
                        ("params", def_ref("helloParams")),
                    ]),
                ),
                when(
                    properties_only([
                        ("method", const_str("session.submit")),
                    ])
                    .required(["method"]),
                    properties_only([
                        ("params", def_ref("submitParams")),
                    ]),
                ),
                when(
                    properties_only([
                        ("method", const_str("session.attach")),
                    ])
                    .required(["method"]),
                    properties_only([
                        ("params", def_ref("attachParams")),
                    ]),
                ),
                when(
                    properties_only([
                        ("method", const_str("session.detach")),
                    ])
                    .required(["method"]),
                    properties_only([
                        ("params", def_ref("detachParams")),
                    ]),
                ),
                when(
                    properties_only([
                        ("method", const_str("event.fetch")),
                    ])
                    .required(["method"]),
                    properties_only([
                        ("params", one_of(vec![def_ref("fetchParams"), def_ref("canonicalFetchParams")])),
                    ]),
                ),
                when(
                    properties_only([
                        ("method", const_str("approval.respond")),
                    ])
                    .required(["method"]),
                    properties_only([
                        ("params", def_ref("approvalRespondParams")),
                    ]),
                ),
                when(
                    properties_only([
                        ("method", const_str("question.respond")),
                    ])
                    .required(["method"]),
                    properties_only([
                        ("params", def_ref("questionRespondParams")),
                    ]),
                ),
                when(
                    properties_only([("method", const_str("scheduleHost.respond"))]).required(["method"]),
                    properties_only([("params", def_ref("scheduleHostRespondParams"))]),
                ),
                when(
                    properties_only([("method", const_str("scheduleHost.publishReceipt"))]).required(["method"]),
                    properties_only([("params", def_ref("publishScheduleReceiptParams"))]),
                ),
                when(
                    properties_only([("method", const_str("scheduleHost.maintainProjection"))]).required(["method"]),
                    properties_only([("params", def_ref("scheduleProjectionMaintenanceParams"))]).required(["params"]),
                ),
                when(
                    properties_only([("method", const_str("memory.lookupScheduled"))]).required(["method"]),
                    properties_only([("params", def_ref("scheduledMemoryLookupParams"))]),
                ),
                when(
                    properties_only([
                        ("method", const_str("goal.attestManual")),
                    ])
                    .required(["method"]),
                    properties_only([
                        ("params", def_ref("goalAttestManualParams")),
                    ]),
                ),
                when(
                    properties_only([
                        ("method", const_str("operation.reconcile")),
                    ])
                    .required(["method"]),
                    properties_only([
                        ("params", def_ref("operationReconcileParams")),
                    ]),
                ),
                when(
                    properties_only([
                        ("method", const_str("turn.cancel")),
                    ])
                    .required(["method"]),
                    properties_only([
                        ("params", def_ref("cancelParams")),
                    ]),
                ),
                when(
                    properties_only([
                        ("method", const_str("turn.recall")),
                    ])
                    .required(["method"]),
                    properties_only([
                        ("params", def_ref("recallParams")),
                    ]),
                ),
                when(
                    properties_only([("method", const_str("history.memorySources"))]).required(["method"]),
                    properties_only([("params", object([("identity", def_ref("identity")),
                        ("beforeSequence", integer().min(1)), ("maxSources", integer().min(1)),
                        ("eventId", def_ref("namespacedId")
                        .describe("Exact registered source to read. Exclusive with beforeSequence and maxSources: the answer lists at most that one source, and an id the selected branch does not hold answers with an empty list.")),
                        ("sourceCandidate", object([
                            ("sequence", integer().min(1)),
                            ("sourceBranch", def_ref("namespacedId")),
                            ("text", string().min_len(1).max_len(387)),
                            ("sourceProof", string().min_len(1).max_len(180)),
                        ]).required(["sequence", "sourceBranch", "text", "sourceProof"]).closed()),
                    ]).required(["identity"]).closed()
                    .and_not(any_of(vec![
                        properties_only([]).required(["eventId", "beforeSequence"]),
                        properties_only([]).required(["eventId", "maxSources"]),
                    ]))
                    .and_all_of(vec![when(
                        properties_only([]).required(["sourceCandidate"]),
                        properties_only([]).required(["eventId"]),
                    )]))]),
                ),
                when(
                    properties_only([("method", const_str("history.invalidate"))]).required(["method"]),
                    properties_only([("params", object([
                        ("identity", def_ref("identity")), ("mode", enum_strs(&["clear", "delete"])),
                    ]).required(["identity", "mode"]).closed())]),
                ),
                when(
                    properties_only([("method", const_str("rewind.read"))]).required(["method"]),
                    properties_only([("params", def_ref("rewindReadParams"))]),
                ),
                when(
                    properties_only([("method", const_str("rewind.restore"))]).required(["method"]),
                    properties_only([("params", def_ref("rewindRestoreParams"))]),
                ),
                when(
                    properties_only([
                        ("method", const_str("task.list")),
                    ])
                    .required(["method"]),
                    properties_only([
                        ("params", def_ref("taskListParams")),
                    ]),
                ),
                when(
                    properties_only([
                        ("method", const_str("task.read")),
                    ])
                    .required(["method"]),
                    properties_only([
                        ("params", def_ref("taskReadParams")),
                    ]),
                ),
                when(
                    properties_only([
                        ("method", const_str("task.cancel")),
                    ])
                    .required(["method"]),
                    properties_only([
                        ("params", def_ref("taskCancelParams")),
                    ]),
                ),
                when(
                    properties_only([
                        ("method", const_str("task.resume")),
                    ])
                    .required(["method"]),
                    properties_only([
                        ("params", def_ref("taskResumeParams")),
                    ]),
                ),
                when(
                    properties_only([
                        ("method", const_str("background.list")),
                    ])
                    .required(["method"]),
                    properties_only([
                        ("params", def_ref("backgroundListParams")),
                    ]),
                ),
                when(
                    properties_only([
                        ("method", const_str("background.read")),
                    ])
                    .required(["method"]),
                    properties_only([
                        ("params", def_ref("backgroundReadParams")),
                    ]),
                ),
                when(
                    properties_only([
                        ("method", const_str("background.retain")),
                    ])
                    .required(["method"]),
                    properties_only([
                        ("params", def_ref("backgroundControlParams")),
                    ]),
                ),
                when(
                    properties_only([
                        ("method", const_str("background.stop")),
                    ])
                    .required(["method"]),
                    properties_only([
                        ("params", def_ref("backgroundControlParams")),
                    ]),
                ),
                when(
                    properties_only([
                        ("method", const_str("lease.acquire")),
                    ])
                    .required(["method"]),
                    properties_only([
                        ("params", def_ref("leaseAcquireParams")),
                    ]),
                ),
                when(
                    properties_only([
                        ("method", const_str("lease.renew")),
                    ])
                    .required(["method"]),
                    properties_only([
                        ("params", def_ref("leaseRenewParams")),
                    ]),
                ),
                when(
                    properties_only([
                        ("method", const_str("lease.release")),
                    ])
                    .required(["method"]),
                    properties_only([
                        ("params", def_ref("leaseReleaseParams")),
                    ]),
                ),
                when(
                    properties_only([
                        ("method", const_str("lease.status")),
                    ])
                    .required(["method"]),
                    properties_only([
                        ("params", def_ref("leaseStatusParams")),
                    ]),
                ),
                when(
                    properties_only([
                        ("method", const_str("usage.query")),
                    ])
                    .required(["method"]),
                    properties_only([
                        ("params", def_ref("usageParams")),
                    ]),
                ),
                when(
                    properties_only([
                        ("method", const_str("diagnostics.query")),
                    ])
                    .required(["method"]),
                    properties_only([
                        ("params", def_ref("diagnosticsParams")),
                    ]),
                ),
                when(
                    properties_only([
                        ("method", const_str("ping")),
                    ])
                    .required(["method"]),
                    properties_only([
                        ("params", def_ref("pingParams")),
                    ]),
                ),
                when(
                    properties_only([
                        ("method", const_str("server.shutdown")),
                    ])
                    .required(["method"]),
                    properties_only([
                        ("params", def_ref("shutdownParams")),
                    ]),
                ),
                when(
                    properties_only([
                        ("method", const_str("session.list")),
                    ])
                    .required(["method"]),
                    properties_only([
                        ("params", def_ref("sessionListParams")),
                    ]),
                ),
                when(
                    properties_only([
                        ("method", const_str("session.compact")),
                    ])
                    .required(["method"]),
                    properties_only([
                        ("params", def_ref("sessionCompactParams")),
                    ]),
                ),
                when(
                    properties_only([
                        ("method", const_str("session.sideQuestion")),
                    ])
                    .required(["method"]),
                    properties_only([
                        ("params", def_ref("sideQuestionParams")),
                    ]),
                ),
                when(
                    properties_only([
                        ("method", const_str("session.sideConversation")),
                    ])
                    .required(["method"]),
                    properties_only([
                        ("params", def_ref("sideConversationParams")),
                    ]),
                ),
                when(
                    properties_only([
                        ("method", const_str("session.sideQuestionCancel")),
                    ])
                    .required(["method"]),
                    properties_only([
                        ("params", def_ref("sideQuestionCancelParams")),
                    ]),
                ),
                when(
                    properties_only([
                        ("method", const_str("blob.read")),
                    ])
                    .required(["method"]),
                    properties_only([
                        ("params", def_ref("blobReadParams")),
                    ]),
                ),
            ])),
            ("rpcSuccess", object([
                ("jsonrpc", const_str("2.0")),
                ("id", def_ref("rpcId")),
                ("result", def_ref("resultUnion")),
            ])
            .required(["jsonrpc", "id", "result"])
            .closed()),
            ("rpcError", object([
                ("jsonrpc", const_str("2.0")),
                ("id", def_ref("rpcIdOrNull")),
                ("error", object([
                    ("code", def_ref("errorCode")),
                    ("errorName", def_ref("errorName")),
                    ("message", string()
                    .min_len(1)
                    .max_len(256)),
                    ("data", object_bare()),
                ])
                .required(["code", "errorName", "message"])
                .closed()
                .and_all_of(error_name_pairing)),
            ])
            .required(["jsonrpc", "id", "error"])
            .closed()),
            ("errorName", enum_strs(&error_names)
            .typed(TypeName::String)
            .describe("The stable machine name of the error code, from RpcCode::name() in pet-rpc and the §12 table. Every Harness IPC error frame carries it as a required field; it is paired with its numeric `code` by the rpcError schema, so a client may branch on either without parsing `message`. ACP error frames are outside this contract.")),
            ("errorCode", enum_ints(&[-32700, -32600, -32601, -32602, -32603, -32001, -32002, -32003, -32004, -32005, -32010, -32012, -32013, -32020, -32022, -32023, -32025, -32026, -32030, -32031, -32032, -32041, -32042, -32043, -32051])
            .typed(TypeName::Integer)
            .describe("Standard JSON-RPC codes plus the ipc/1 reserved range -32000..-32099. The numeric meaning table lives in ipc-v1.md §12, and it lists exactly the codes this build produces: a code with no producer was withdrawn: `-32021`/`-32024`/`-32040` with the budgets they belonged to, and `-32011`/`-32014`/`-32044`/`-32050` because nothing ever produced them. `xtask check` compares this enum with the doc table.")),
            ("durableEventFrameParams", object([
                ("class", const_str("durable")),
                ("identity", def_ref("identity")),
                ("sequence", integer()
                .min(1)
                .describe("Must equal envelope.sequence. Duplicating the field here lets the transport enforce ordering without opening the envelope payload.")),
                ("delivery", enum_strs(&["live", "replay"])
                .typed(TypeName::String)),
                ("subscriptionId", def_ref("namespacedId")),
                ("envelope", object_bare()
                .describe("A G1-2 event envelope, unchanged. G1-3 does not restate its fields; the check script validates every envelope against events.schema.json so the two contracts cannot diverge.")),
            ])
            .required(["class", "identity", "sequence", "delivery", "envelope"])
            .closed()),
            ("displayEventFrameParams", object([
                ("class", const_str("display")),
                ("identity", def_ref("identity")),
                ("stream", enum_strs(&["assistant_text", "assistant_reasoning", "tool_output"])
                .typed(TypeName::String)),
                ("purpose", enum_strs(&["answer", "compactionSummary"])
                .typed(TypeName::String)
                .default_str("answer")
                .describe("What the request behind this text asked the model for. `stream` says which half of a reply it is; it does not say whose words they are. A turn that compacts its history asks the model to summarise the cut, and that summary is not a message the person was sent, so a client that accumulates every `assistant_text` delta into the assistant body is showing the summariser's words as the agent's own. Absent means `answer`: frames recorded before this field existed carry an answer, and reading them as a summary would silently drop real body text.")),
                ("mode", enum_strs(&["snapshot", "delta"])
                .typed(TypeName::String)),
                ("revision", integer()
                .min(1)),
                ("coversFromRevision", integer()
                .min(1)),
                ("text", string()
                .max_len(1048576)),
                ("textDigest", def_ref("digest")),
                ("complete", boolean()),
                ("droppedSinceLast", integer()
                .min(0)),
                ("supersededRevisions", array_of(
                    integer()
                    .min(1),
                )
                .max_items(512)),
            ])
            .required(["class", "identity", "stream", "mode", "revision", "coversFromRevision", "text", "textDigest", "complete", "droppedSinceLast"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("mode", const_str("snapshot")),
                    ])
                    .required(["mode"]),
                    properties_only([
                        ("coversFromRevision", const_int(1)),
                    ]),
                ),
            ])),
            ("diagnosticEventFrameParams", object([
                ("class", const_str("diagnostic")),
                ("identity", def_ref("identity")),
                ("kind", enum_strs(&["progress", "log", "heartbeat"])
                .typed(TypeName::String)),
                ("level", enum_strs(&["debug", "info", "warn", "error"])
                .typed(TypeName::String)),
                ("percent", one_of(vec![
                    integer()
                    .min(0)
                    .max(100),
                    null_type(),
                ])),
                ("sequence", integer()
                .min(1)),
                ("droppedSinceLast", integer()
                .min(0)),
                ("note", string()
                .max_len(512)
                .describe("Operator-facing line (a tool name, a phase). It is never model output: additionalProperties=false means a diagnostic frame has no field that could carry assistant text, so a dropped diagnostic can never remove characters from the answer.")),
            ])
            .required(["class", "identity", "kind", "droppedSinceLast"])
            .closed()),
            ("eventNotification", object([
                ("jsonrpc", const_str("2.0")),
                ("method", const_str("event")),
                ("params", one_of(vec![
                    def_ref("durableEventFrameParams"),
                    def_ref("displayEventFrameParams"),
                    def_ref("diagnosticEventFrameParams"),
                ])),
            ])
            .required(["jsonrpc", "method", "params"])
            .closed()),
            ("approvalRequestNotification", object([
                ("jsonrpc", const_str("2.0")),
                ("method", const_str("approval.request")),
                ("params", object([
                    ("identity", def_ref("identity")),
                    ("requestId", def_ref("namespacedId")),
                    ("approvalRevision", integer()
                    .min(1)),
                    ("expiresAt", def_ref("timestamp")),
                    ("targetDigest", def_ref("digest")),
                    ("summary", string()
                    .min_len(1)
                    .max_len(512)),
                    ("options", array_of(
                        enum_strs(&["allow", "deny"])
                        .typed(TypeName::String),
                    )
                    .min_items(1)
                    .max_items(2)),
                    ("notificationId", def_ref("namespacedId")
                    .describe("Dedupe key for the notification itself. The durable approval pair is the record of truth; this notification is only its delivery, so a reconnect re-delivers it with the same id.")),
                    ("redelivered", boolean()),
                    ("operationId", def_ref("namespacedId")),
                    ("delegation", one_of(vec![null_type(), object([
                        ("parentIdentity", def_ref("identity")),
                        ("taskId", def_ref("namespacedId")),
                        ("expiresAt", def_ref("timestamp")),
                    ]).required(["parentIdentity", "taskId", "expiresAt"]).closed()])),
                ])
                .required(["identity", "requestId", "approvalRevision", "expiresAt", "targetDigest", "summary", "options", "notificationId"])
                .closed()),
            ])
            .required(["jsonrpc", "method", "params"])
            .closed()),
            // The card a client draws. One shape in both places it is sent (first ask and
            // re-attach replay: server.rs `question_frame`), so a reconnected window rebuilds
            // the same card instead of a look-alike — which is also why there is no
            // `redelivered` flag here: the stable `notificationId` is the whole of what the
            // client needs to dedupe.
            ("questionRequestNotification", object([
                ("jsonrpc", const_str("2.0")),
                ("method", const_str("question.request")),
                ("params", object([
                    ("identity", def_ref("identity")),
                    ("questionId", def_ref("namespacedId")),
                    ("questionRevision", integer()
                    .min(1)
                    .describe("How many times this question has been put to the person. An answer is checked against it, so a card from an older asking cannot resolve a newer one.")),
                    ("requestId", def_ref("namespacedId")),
                    ("operationId", def_ref("namespacedId")),
                    ("expiresAt", def_ref("timestamp")
                    .describe("The card's own deadline. A question waits for it rather than for the transport, so closing the window is not an answer and re-attaching is not a second asking.")),
                    ("question", string()
                    .min_len(1)
                    .max_len(2000)),
                    ("options", array_of(string()
                    .min_len(1)
                    .max_len(200))
                    .max_items(6)
                    .describe("Answers to pick from. Empty means free text only.")),
                    ("defaultAnswer", string()
                    .min_len(1)
                    .max_len(1000)
                    .describe("What the model will do if nobody answers. Required: an unattended turn continues with it, so a question can never leave a turn unable to finish.")),
                    ("notificationId", def_ref("namespacedId")
                    .describe("Dedupe key for the notification itself, stable across re-delivery. The two durable question events are the record of truth; this frame is only the card's delivery.")),
                ])
                .required(["identity", "questionId", "questionRevision", "requestId", "operationId", "expiresAt", "question", "options", "defaultAnswer", "notificationId"])
                .closed()),
            ])
            .required(["jsonrpc", "method", "params"])
            .closed()),
            ("scheduleHostRequestNotification", object([
                ("jsonrpc", const_str("2.0")),
                ("method", const_str("scheduleHost.request")),
                ("params", object([
                    ("identity", def_ref("scheduleHostIdentity")),
                    ("correlationId", def_ref("digest")),
                    ("workspaceId", string().min_len(1)),
                    ("verb", enum_strs(&["create", "list", "cancel"]).typed(TypeName::String)),
                    ("deadline", def_ref("timestamp")),
                    ("arguments", object([]).describe("The parameters of the matching schedule tool. Cancel dispatch adds deliveryProof for the host to persist with its cancellation receipt.")),
                    ("receiptToken", string().min_len(64).max_len(64)),
                ]).required(["identity", "correlationId", "workspaceId", "verb", "deadline", "arguments"]).closed()),
            ]).required(["jsonrpc", "method", "params"]).closed()),
            ("serverNoticeNotification", object([
                ("jsonrpc", const_str("2.0")),
                ("method", const_str("server.notice")),
                ("params", object([
                    ("kind", enum_strs(&["draining", "stopping", "subscription_revoked", "cursor_expired", "epoch_changed", "log_pruned", "display_gap_detected", "durable_overflow", "control_overflow", "history_invalidated"])
                    .typed(TypeName::String)),
                    ("identity", def_ref("identity")),
                    ("subscriptionId", def_ref("namespacedId")),
                    ("detail", string()
                    .min_len(1)
                    .max_len(512)),
                    ("closeAfter", boolean()),
                    ("version", const_int(1)),
                    ("mode", enum_strs(&["clear", "delete", "recall", "forget", "purge"])),
                    ("throughSequence", integer().min(0)),
                    ("historyVersion", integer().min(0)),
                    ("factRevision", integer().min(1)),
                    ("factScope", object([
                        ("kind", enum_strs(&["user", "workspace", "persona", "session"])),
                        ("id", string().min_len(1)),
                    ]).required(["kind", "id"]).closed()),
                    ("resync", enum_strs(&["none", "from_cursor", "full_required"])
                    .typed(TypeName::String)
                    .describe("full_required = discard the local projection and re-attach from the server's current high watermark.")),
                ])
                .required(["kind", "detail"])
                .closed()
                .and_all_of(vec![
                    // A history boundary without a mode cannot be applied.
                    when(
                        properties_only([("kind", const_str("history_invalidated"))])
                        .required(["kind"]),
                        requires(["mode"]),
                    ),
                    // clear/delete/recall move the visible-history coordinate: the notice
                    // must name both the retired prefix and the version that orders it.
                    // The shapes themselves are the params object's own declarations.
                    when(
                        properties_only([
                            ("kind", const_str("history_invalidated")),
                            ("mode", enum_strs(&["clear", "delete", "recall"])),
                        ]).required(["kind", "mode"]),
                        requires(["version", "identity", "subscriptionId", "throughSequence",
                                  "historyVersion"]),
                    ),
                    // forget/purge change fact-memory eligibility only. They name the
                    // committed fact revision and the authorized scope, and no retired
                    // history prefix: throughSequence is 0, not a boundary.
                    when(
                        properties_only([
                            ("kind", const_str("history_invalidated")),
                            ("mode", enum_strs(&["forget", "purge"])),
                        ]).required(["kind", "mode"]),
                        properties_only([("throughSequence", const_int(0))])
                        .required(["version", "identity", "subscriptionId", "throughSequence",
                                   "factRevision", "factScope"]),
                    ),
                ])),
            ])
            .required(["jsonrpc", "method", "params"])
            .closed()),
                // ---- memory + question replies (B1, second batch) --------------------
                //
                // None of these had a union branch, so a strict validator refused every
                // success frame they produced. The shapes below are transcribed from the
                // handlers, not guessed from the store types — three details would be wrong
                // if they were: `memory.query.truncated` is a *count* rather than a flag,
                // `memory.observeFiles.entries` is a list of entry ids rather than objects,
                // and `memory.mutate` has five outcomes of which `refused` carries no entry
                // at all.
                (
                    "sourceRef",
                    object([
                        ("engine", string().min_len(1).max_len(64).describe(
                            "Who produced the fact: `chat`, `harness`, `chat-memory` for an \
                             import, …",
                        )),
                        ("sessionId", def_ref("namespacedId")),
                        ("turnId", def_ref("namespacedId")),
                        ("eventId", def_ref("namespacedId")),
                        ("fileId", string().min_len(1).max_len(128)),
                        ("sourceDigest", def_ref("digest")),
                        ("observedAt", def_ref("timestamp")),
                    ])
                    .required(["engine"])
                    .closed(),
                ),
                (
                    "memoryEntry",
                    object([
                        ("id", def_ref("namespacedId")),
                        ("userProfileId", string().min_len(1).max_len(256)),
                        ("scope", enum_strs(&["user", "workspace", "persona", "session"])),
                        ("scopeId", string().min_len(1).max_len(256)),
                        ("kind", enum_strs(&["preference", "fact", "lesson", "topic"])),
                        ("text", string().min_len(1)),
                        ("normalizedHash", def_ref("digest")),
                        ("subjectKey", string()),
                        ("predicateKey", string()),
                        ("validFrom", def_ref("timestamp")),
                        ("validUntil", def_ref("timestamp")),
                        ("origin", enum_strs(&[
                            "explicit_user",
                            "observed_tool",
                            "extracted",
                            "legacy_import",
                        ])),
                        ("sourceRefs", array_of(def_ref("sourceRef"))),
                        ("revision", integer().min(1)),
                        ("status", enum_strs(&[
                            "active",
                            "superseded",
                            "archived",
                            "conflicted",
                        ])),
                        ("supersedesId", def_ref("namespacedId")),
                        ("conflictGroupId", string()),
                        ("pinned", boolean()),
                        ("review", enum_strs(&["fresh", "stale"]).describe(
                            "`stale` means a later observation of the same source disagrees \
                             with this entry — 待复核. Review never rewrites the text and never \
                             deletes the row, so a reader must show it as a prompt to check, \
                             not as a broken fact.",
                        )),
                        ("reviewReason", string()),
                        ("observedAt", def_ref("timestamp")),
                        ("sourceDigest", def_ref("digest")),
                        ("sourcePath", string()),
                        ("importKey", string()),
                        ("legacyHits", integer().min(0)),
                        ("createdAt", def_ref("timestamp")),
                        ("updatedAt", def_ref("timestamp")),
                        ("archivedAt", def_ref("timestamp")),
                        ("retainUntil", def_ref("timestamp")),
                    ])
                    .required([
                        "id",
                        "userProfileId",
                        "scope",
                        "scopeId",
                        "kind",
                        "text",
                        "normalizedHash",
                        "origin",
                        "sourceRefs",
                        "revision",
                        "status",
                        "pinned",
                        "review",
                        "legacyHits",
                        "createdAt",
                        "updatedAt",
                    ])
                    .closed(),
                ),
                (
                    "memoryQueryResult",
                    object([
                        ("kind", const_str("memoryQuery")),
                        ("entries", array_of(def_ref("memoryEntry"))),
                        ("truncated", integer().min(0).describe(
                            "How many matching entries this page left out. A **count**, not a \
                             flag: a reader that treated it as a boolean would see one omitted \
                             entry and forty as the same page.",
                        )),
                        ("scopes", array_of(enum_strs(&[
                            "user",
                            "workspace",
                            "persona",
                            "session",
                        ]))),
                        ("nextCursor", string().nullable()),
                    ])
                    .required(["kind", "entries", "truncated", "scopes", "nextCursor"])
                    .closed(),
                ),
                (
                    "memoryReadResult",
                    object([
                        ("kind", const_str("memoryRead")),
                        ("entry", any_of(vec![def_ref("memoryEntry"), null_type()]).describe(
                            "The entry, or null. \"Not yours\" and \"not there\" answer the \
                             same way on purpose: telling them apart would confirm that \
                             another profile's entry exists.",
                        )),
                    ])
                    .required(["kind", "entry"])
                    .closed(),
                ),
                (
                    "memoryMutationApplied",
                    object([
                        ("kind", const_str("memoryMutation")),
                        ("outcome", const_str("applied")),
                        ("entry", def_ref("memoryEntry")),
                    ])
                    .required(["kind", "outcome", "entry"])
                    .closed(),
                ),
                (
                    "memoryMutationMerged",
                    object([
                        ("kind", const_str("memoryMutation")),
                        ("outcome", const_str("merged")),
                        ("entry", def_ref("memoryEntry")),
                        ("addedSource", boolean()),
                    ])
                    .required(["kind", "outcome", "entry", "addedSource"])
                    .closed(),
                ),
                (
                    "memoryMutationReplayed",
                    object([
                        ("kind", const_str("memoryMutation")),
                        ("outcome", const_str("replayed")),
                        ("entry", def_ref("memoryEntry")),
                    ])
                    .required(["kind", "outcome", "entry"])
                    .closed(),
                ),
                (
                    "memoryMutationConflict",
                    object([
                        ("kind", const_str("memoryMutation")),
                        ("outcome", const_str("conflict")),
                        ("currentRevision", integer().min(1)),
                        ("entry", any_of(vec![def_ref("memoryEntry"), null_type()]).describe(
                            "The entry the conflict is about, when it could be read. A \
                             conflict is a result, not a failure: the caller decides.",
                        )),
                    ])
                    .required(["kind", "outcome", "currentRevision", "entry"])
                    .closed(),
                ),
                (
                    "memoryMutationRefused",
                    object([
                        ("kind", const_str("memoryMutation")),
                        ("outcome", const_str("refused")),
                        ("reason", string().min_len(1).max_len(64).describe(
                            "The refusal's own word (`pet-kernel/src/memory.rs`). A free \
                             string on purpose: a closed enum here would turn the next added \
                             reason into a client-side parse failure instead of a fact it can \
                             show.",
                        )),
                        ("detail", string()),
                    ])
                    .required(["kind", "outcome", "reason", "detail"])
                    .closed(),
                ),
                (
                    "memoryImportReceipt",
                    object([
                        ("batchId", string().min_len(1).max_len(128)),
                        ("userProfileId", string().min_len(1).max_len(256)),
                        ("sourceNamespace", string().min_len(1).max_len(128)),
                        ("sourceDigest", def_ref("digest")),
                        ("importVersion", string().min_len(1).max_len(64)),
                        ("imported", integer().min(0)),
                        ("merged", integer().min(0)),
                        ("skipped", integer().min(0)),
                        ("diagnostics", array_of(
                            object([
                                ("legacyId", string()),
                                ("reason", string()),
                                ("detail", Node::default().describe(
                                    "Free-form: each diagnostic names its own shape, so \
                                     pinning one here would either lie or have to grow with \
                                     every new reason.",
                                )),
                            ])
                            .required(["legacyId", "reason", "detail"])
                            .closed(),
                        )),
                        ("recordedAt", def_ref("timestamp")),
                    ])
                    .required([
                        "batchId",
                        "userProfileId",
                        "sourceNamespace",
                        "sourceDigest",
                        "importVersion",
                        "imported",
                        "merged",
                        "skipped",
                        "diagnostics",
                        "recordedAt",
                    ])
                    .closed(),
                ),
                (
                    "memoryImportResult",
                    object([
                        ("kind", const_str("memoryImport")),
                        ("outcome", enum_strs(&["applied", "replayed"]).describe(
                            "`replayed` means this `batchId` was already imported: the counts \
                             are the recorded run's, and nothing ran twice.",
                        )),
                        ("imported", integer().min(0)),
                        ("merged", integer().min(0)),
                        ("skipped", integer().min(0)),
                        ("receipt", def_ref("memoryImportReceipt")),
                    ])
                    .required([
                        "kind",
                        "outcome",
                        "imported",
                        "merged",
                        "skipped",
                        "receipt",
                    ])
                    .closed(),
                ),
                (
                    "memoryObserveResult",
                    object([
                        // The kind is `memoryObserve`, not `memory.observeFiles`: the wire
                        // vocabulary and the method catalogue are two namespaces, and a
                        // declaration written from the method name would never match a frame.
                        ("kind", const_str("memoryObserve")),
                        ("marked", integer().min(0)),
                        ("entries", array_of(string().min_len(1)).describe(
                            "Entry **ids**, not objects: this reply says which facts were \
                             flagged for re-checking, and the caller reads them back with \
                             `memory.read`.",
                        )),
                    ])
                    .required(["kind", "marked", "entries"])
                    .closed(),
                ),
                (
                    "questionResult",
                    object([
                        // `question`, not `question.respond` — same wire-vs-catalogue split.
                        ("kind", const_str("question")),
                        ("questionId", def_ref("namespacedId")),
                        ("questionRevision", integer().min(1)),
                        ("resolved", boolean()),
                        ("late", boolean().describe(
                            "True when the answer arrived after the waiting turn stopped. \
                             `resolved` and `late` are therefore never both true: an answer \
                             that came too late resolved nothing.",
                        )),
                        ("answeredAt", def_ref("timestamp")),
                    ])
                    .required([
                        "kind",
                        "questionId",
                        "questionRevision",
                        "resolved",
                        "late",
                        "answeredAt",
                    ])
                    .closed(),
                ),
                // ---- goal replies (B1, third batch) --------------------------------
                //
                // `goalCardBody` is the card without its `kind`, so each method can compose it
                // with its own discriminant. It is deliberately **not** `closed()`: JSON
                // Schema's `additionalProperties: false` does not compose — an `allOf` of two
                // closed objects rejects everything, because each branch sees the other
                // branch's keys as additional. The `required` list is what keeps the shape
                // honest here, and a widened declaration accepts only frames a handler could
                // really have produced.
                (
                    "goalCardBody",
                    object([
                        ("goalId", string().min_len(1).max_len(128)),
                        ("revision", integer().min(1)),
                        ("storedRevision", integer().min(0)),
                        ("workspaceDigest", string().nullable()),
                        ("objective", string().min_len(1)),
                        ("status", enum_strs(&[
                            "active",
                            "paused",
                            "waiting_user",
                            // The model submitted its work for acceptance and the machine
                            // criteria pass; only a person's attestation is left. Distinct
                            // from `waiting_user`, which is a question nobody answered, and
                            // from `completed`, which a person's word has not yet supplied.
                            "waiting_review",
                            "blocked",
                            "completed",
                            "cancelled",
                        ])),
                        ("decision", enum_strs(&[
                            "continue",
                            "replan",
                            "ask_user",
                            "pause",
                            "complete",
                            "blocked",
                            "cancelled",
                        ]).describe(
                            "What the last finished turn decided to do next. A typed decision \
                             rather than a reading of `nextAction`: the card, the scheduler and \
                             the runner all have to answer \"continue, or stop and say why\", \
                             and three readers of one prose string is three guesses.",
                        )),
                        ("nextAction", string()),
                        ("budget", object([
                            ("maxContinuations", integer().min(0)),
                            ("maxWorkRequests", integer().min(0)),
                            ("maxActiveMs", integer().min(0)),
                        ])
                        .required(["maxContinuations", "maxWorkRequests", "maxActiveMs"])),
                        ("budgetSpent", object([
                            ("continuations", integer().min(0)),
                            ("workRequests", integer().min(0)),
                            ("activeMs", integer().min(0)),
                        ])
                        .required(["continuations", "workRequests", "activeMs"])),
                        ("uncovered", array_of(string().min_len(1))),
                        ("uncoveredFacts", array_of(
                            object([
                                ("criterionId", string().min_len(1)),
                                ("attempt", integer().min(0)),
                                ("turnId", string().min_len(1)),
                                ("workspaceDigest", string().min_len(1)),
                            ])
                            .required(["criterionId", "attempt", "turnId", "workspaceDigest"]),
                        )),
                        ("completionProposals", integer().min(0).describe(
                            "How many turns the model *said* it was done in — a count, not a \
                             list. It is recorded because a person is owed the difference \
                             between \"the model stopped talking\" and \"the work is proven\"; \
                             it never advances status to completed.",
                        )),
                        ("consumedTurns", integer().min(0)),
                        ("deliveredWindows", array_of(string().min_len(1))),
                        ("acceptance", object([
                            ("judge", enum_strs(&["local", "evaluator"]).describe(
                                "`local` is the compatibility default for clients and goals that omit this field; `evaluator` requests a read-only reviewer child.",
                            )),
                            ("mode", enum_strs(&["all"]).describe(
                                "The acceptance mode. `all` is the only value the engine judges: \
                                 every `required` criterion must have passing evidence of its \
                                 own kind (machine for check/artifact/rubric, a person's \
                                 attestation for manual). A mode the engine cannot honour is not \
                                 declared — the wire has no `any`, so no client can read one \
                                 shape from this file and another from the runner.",
                            )),
                            ("criteria", array_of(
                                object([
                                    ("id", string().min_len(1)),
                                    ("statement", string().min_len(1)),
                                    ("required", boolean()),
                                    ("kind", enum_strs(&[
                                        "check",
                                        "artifact",
                                        "rubric",
                                        "manual",
                                    ])),
                                    ("evidence", Node::default().describe(
                                        "The criterion's own spec. Each kind states its own \
                                         shape, so pinning one here would have to grow with \
                                         every new kind.",
                                    )),
                                    ("independence", enum_strs(&[
                                        "machine",
                                        "user_attested",
                                    ])),
                                    // These three appear only on a row whose criterion is
                                    // still uncovered at the current revision: the card folds
                                    // the fact into that row so the page can offer 「我已核对」
                                    // there instead of a separate list nobody joins up.
                                    ("attempt", integer().min(0)),
                                    ("turnId", string().min_len(1)),
                                    ("workspaceDigest", string().min_len(1)),
                                ])
                                .required([
                                    "id",
                                    "statement",
                                    "required",
                                    "kind",
                                    "evidence",
                                    "independence",
                                ]),
                            )),
                        ])
                        .required(["mode", "criteria"])),
                        ("evidence", array_of(
                            object([
                                ("criterionId", string().min_len(1)),
                                ("passed", boolean()),
                                ("evidenceRef", string().min_len(1)),
                                ("goalRevision", integer().min(1)),
                                ("attempt", integer().min(0)),
                                ("independence", enum_strs(&["machine", "user_attested"])),
                            ])
                            .required([
                                "criterionId",
                                "passed",
                                "evidenceRef",
                                "goalRevision",
                                "attempt",
                                "independence",
                            ])
                            .describe(
                                "Re-mapped by the card: six keys, and the record's own \
                                 `workspaceDigest` is not among them. A declaration written \
                                 from the Evidence struct would have declared a field no \
                                 frame carries.",
                            ),
                        )),
                    ])
                    .required([
                        "goalId",
                        "revision",
                        "storedRevision",
                        "workspaceDigest",
                        "objective",
                        "status",
                        "decision",
                        "nextAction",
                        "budget",
                        "budgetSpent",
                        "uncovered",
                        "uncoveredFacts",
                        "completionProposals",
                        "consumedTurns",
                        "deliveredWindows",
                        "acceptance",
                        "evidence",
                    ]),
                ),
                (
                    "goalCard",
                    all_of(vec![
                        def_ref("goalCardBody"),
                        object([("kind", const_str("goal.card"))]).required(["kind"]),
                    ])
                    .describe("One goal as `goal.list` puts it in its `goals` array."),
                ),
                (
                    "goalListResult",
                    object([
                        ("kind", const_str("goal.list")),
                        // Empty is a real answer: a process that has not been given a
                        // workspace yet still serves `goal.list`, and it answers with an empty
                        // id alongside an empty goal array. Declaring `min_len(1)` here made
                        // the very first reply a fresh harness sends invalid.
                        ("workspaceId", string().describe(
                            "The workspace the list is about; empty when this process has no \
                             workspace configured yet.",
                        )),
                        ("continuousWork", boolean()),
                        ("goals", array_of(def_ref("goalCard"))),
                    ])
                    .required(["kind", "workspaceId", "continuousWork", "goals"])
                    .closed(),
                ),
                (
                    "goalReadResult",
                    all_of(vec![
                        def_ref("goalCardBody"),
                        object([("kind", const_str("goal.read"))]).required(["kind"]),
                    ])
                    .describe(
                        "The card, and **no `accepted`** — a read is not an admission. The five \
                         methods that answer yes/no carry it; this one would be inventing one.",
                    ),
                ),
                (
                    "goalCreateAccepted",
                    all_of(vec![
                        def_ref("goalCardBody"),
                        object([
                            ("kind", const_str("goal.create")),
                            ("accepted", const_bool(true)),
                        ])
                        .required(["kind", "accepted"]),
                    ]),
                ),
                (
                    "goalCreateRefused",
                    object([
                        ("kind", const_str("goal.create")),
                        ("accepted", const_bool(false)),
                        ("reason", string().min_len(1)),
                        ("detail", string()),
                    ])
                    .required(["kind", "accepted", "reason"])
                    .closed(),
                ),
                (
                    "goalUpdateAccepted",
                    all_of(vec![
                        def_ref("goalCardBody"),
                        object([
                            ("kind", const_str("goal.update")),
                            ("accepted", const_bool(true)),
                        ])
                        .required(["kind", "accepted"]),
                    ]),
                ),
                (
                    "goalUpdateRefused",
                    object([
                        ("kind", const_str("goal.update")),
                        ("accepted", const_bool(false)),
                        ("reason", string().min_len(1)),
                        ("detail", string()),
                    ])
                    .required(["kind", "accepted", "reason"])
                    .closed(),
                ),
                (
                    "goalUpdateConflict",
                    object([
                        ("kind", const_str("goal.update")),
                        ("accepted", const_bool(false)),
                        ("reason", const_str("revision_conflict")),
                        ("storedRevision", integer().min(0)),
                    ])
                    .required(["kind", "accepted", "reason", "storedRevision"])
                    .closed()
                    .describe(
                        "A lost compare-and-swap is its own shape: the caller needs the stored \
                         revision to retry, and a bare `reason` string would leave it guessing.",
                    ),
                ),
                (
                    "goalPauseAccepted",
                    all_of(vec![
                        def_ref("goalCardBody"),
                        object([
                            ("kind", const_str("goal.pause")),
                            ("accepted", const_bool(true)),
                        ])
                        .required(["kind", "accepted"]),
                    ]),
                ),
                (
                    "goalPauseRefused",
                    object([
                        ("kind", const_str("goal.pause")),
                        ("accepted", const_bool(false)),
                        ("reason", string().min_len(1)),
                    ])
                    .required(["kind", "accepted", "reason"])
                    .closed(),
                ),
                (
                    "goalPauseConflict",
                    object([
                        ("kind", const_str("goal.pause")),
                        ("accepted", const_bool(false)),
                        ("reason", const_str("revision_conflict")),
                        ("storedRevision", integer().min(0)),
                    ])
                    .required(["kind", "accepted", "reason", "storedRevision"])
                    .closed(),
                ),
                (
                    "goalResumeAccepted",
                    all_of(vec![
                        def_ref("goalCardBody"),
                        object([
                            ("kind", const_str("goal.resume")),
                            ("accepted", const_bool(true)),
                        ])
                        .required(["kind", "accepted"]),
                    ]),
                ),
                (
                    "goalResumeRefused",
                    object([
                        ("kind", const_str("goal.resume")),
                        ("accepted", const_bool(false)),
                        ("reason", string().min_len(1)),
                    ])
                    .required(["kind", "accepted", "reason"])
                    .closed(),
                ),
                (
                    "goalResumeConflict",
                    object([
                        ("kind", const_str("goal.resume")),
                        ("accepted", const_bool(false)),
                        ("reason", const_str("revision_conflict")),
                        ("storedRevision", integer().min(0)),
                    ])
                    .required(["kind", "accepted", "reason", "storedRevision"])
                    .closed(),
                ),
                (
                    "goalAttestManualAccepted",
                    all_of(vec![
                        def_ref("goalCardBody"),
                        object([
                            ("kind", const_str("goal.attestManual")),
                            ("accepted", const_bool(true)),
                        ])
                        .required(["kind", "accepted"]),
                    ]),
                ),
                (
                    "goalAttestManualRefused",
                    object([
                        ("kind", const_str("goal.attestManual")),
                        ("accepted", const_bool(false)),
                        ("reason", string().min_len(1)),
                    ])
                    .required(["kind", "accepted", "reason"])
                    .closed()
                    .describe(
                        "Unlike `goal.update` / `pause` / `resume`, an attestation refusal \
                         carries **no** `storedRevision`: it is the one family member where a \
                         copy of the conflict shape would declare a field no frame carries.",
                    ),
                ),
                (
                    "goalSubmitWindowDelivered",
                    object([
                        ("kind", const_str("goal.submitWindow")),
                        ("accepted", const_bool(true)),
                        ("delivery", const_str("already_accepted")),
                        ("replayed", const_bool(true)),
                    ])
                    .required(["kind", "accepted", "delivery", "replayed"])
                    .closed(),
                ),
                (
                    "goalSubmitWindowAccepted",
                    object([
                        ("kind", const_str("goal.submitWindow")),
                        ("accepted", const_bool(true)),
                        ("delivery", const_str("accepted")),
                        ("status", enum_strs(&[
                            "active",
                            "paused",
                            "waiting_user",
                            // A window can be the turn that submits the work for review, so
                            // the reply has to be able to say the goal now waits on a person.
                            "waiting_review",
                            "blocked",
                            "completed",
                            "cancelled",
                        ])),
                    ])
                    .required(["kind", "accepted", "delivery", "status"])
                    .closed(),
                ),
                (
                    "goalSubmitWindowRefused",
                    object([
                        ("kind", const_str("goal.submitWindow")),
                        ("accepted", const_bool(false)),
                        ("reason", string().min_len(1)),
                    ])
                    .required(["kind", "accepted", "reason"])
                    .closed(),
                ),
                ];
            // The seven reply shapes this union needs for `config.*` / `runtime.describe`
            // already exist in `config.schema.json`. They are inlined rather than referenced
            // across files: a plain JSON Schema validator cannot resolve a `$ref` to another
            // document (it reports `Unretrievable` instead of fetching), and
            // `contracts/ipc.schema.json` is the file clients are told to validate against —
            // so a cross-file reference would turn "self-contained contract" into "needs a
            // networked resolver". Inlining keeps the single truth in Rust (these `Node`s come
            // from `config::build()`, not from a second hand-written copy) and still ships a
            // document that stands alone. The two definition tables are disjoint, which is what
            // lets the inlined `#/$defs/...` references keep resolving after the merge.
            defs.extend(inlined_config_defs());
            defs
        },
    )
}

/// The definitions `config` owns, ready to be merged into this document's table.
///
/// `build()` is the only source: whatever that contract declares is what gets inlined, so the
/// two cannot drift. `Box::leak` is deliberate and bounded — this runs once per process when
/// the contracts are built, and the names have to be `&'static str` because that is the shape
/// `document()` takes.
fn inlined_config_defs() -> Vec<(&'static str, Node)> {
    crate::contracts::config::build()
        .defs
        .unwrap_or_default()
        .into_iter()
        .map(|(name, node)| {
            let name: &'static str = Box::leak(name.into_boxed_str());
            (name, node)
        })
        .collect()
}
