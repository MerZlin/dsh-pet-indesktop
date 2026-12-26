//! `events.schema.json` — adopted verbatim from the accepted contract
//! in G1-10: the declaration below is the single source, the JSON Schema and
//! the Python typed stub are generated from it.
//!
//! Source document: contracts/events.schema.json (frozen by G1-10).
use crate::contracts::turn_lifecycle::{
    cancel_payload_node, pair_state_node, tool_effect_class_node, tool_outcome_node,
    tool_resolution_node,
};
use crate::schema::*;

pub fn build() -> Node {
    document(
        "https://petcore.example/contracts/events.schema.json",
        "G1-2 neutral durable event envelope",
        object([
                    ("eventId", def_ref("namespacedId")),
                    ("schemaVersion", const_str("g1-events-v1")),
                    ("category", def_ref("eventCategory")),
                    ("identity", def_ref("eventIdentity")),
                    ("sequence", integer()
                    .min(1)
                    .describe("Monotonic within (sessionId, branchId). Never a global counter across branches.")),
                    ("watermark", def_ref("watermark")),
                    ("recordedAt", def_ref("timestamp")),
                    ("payload", object_bare()),
                ])
                .required(["eventId", "schemaVersion", "category", "identity", "sequence", "watermark", "recordedAt", "payload"])
                .closed()
                .and_all_of(vec![
                    when(
                        properties_only([
                            ("category", const_str("user_intent")),
                        ])
                        .required(["category"]),
                        properties_only([
                            ("payload", def_ref("payloadUserIntent")),
                        ]),
                    ),
                    when(
                        properties_only([
                            ("category", const_str("model_message")),
                        ])
                        .required(["category"]),
                        properties_only([
                            ("payload", def_ref("payloadModelMessage")),
                        ]),
                    ),
                    when(
                        properties_only([
                            ("category", const_str("tool_call")),
                        ])
                        .required(["category"]),
                        properties_only([
                            ("payload", def_ref("payloadToolCall")),
                        ]),
                    ),
                    when(
                        properties_only([
                            ("category", const_str("tool_result")),
                        ])
                        .required(["category"]),
                        properties_only([
                            ("payload", def_ref("payloadToolResult")),
                        ]),
                    ),
                    when(
                        properties_only([
                            ("category", const_str("operation_transition")),
                        ])
                        .required(["category"]),
                        properties_only([
                            ("payload", def_ref("payloadOperationTransition")),
                        ]),
                    ),
                    when(
                        properties_only([
                            ("category", const_str("permission_decision")),
                        ])
                        .required(["category"]),
                        properties_only([
                            ("payload", def_ref("payloadPermissionDecision")),
                        ]),
                    ),
                    when(
                        properties_only([
                            ("category", const_str("context_compaction")),
                        ])
                        .required(["category"]),
                        properties_only([
                            ("payload", def_ref("payloadContextCompaction")),
                        ]),
                    ),
                    when(
                        properties_only([
                            ("category", const_str("branch")),
                        ])
                        .required(["category"]),
                        properties_only([
                            ("payload", def_ref("payloadBranch")),
                        ]),
                    ),
                    when(
                        properties_only([
                            ("category", const_str("verification_evidence")),
                        ])
                        .required(["category"]),
                        properties_only([
                            ("payload", def_ref("payloadVerificationEvidence")),
                        ]),
                    ),
                    when(
                        properties_only([
                            ("category", const_str("delivery")),
                        ])
                        .required(["category"]),
                        properties_only([
                            ("payload", def_ref("payloadDelivery")),
                        ]),
                    ),
                    when(
                        properties_only([
                            ("category", const_str("turn_terminal")),
                        ])
                        .required(["category"]),
                        properties_only([
                            ("payload", def_ref("payloadTurnTerminal")),
                        ]),
                    ),
                    when(
                        properties_only([
                            ("category", const_str("cancel_resolution")),
                        ])
                        .required(["category"]),
                        properties_only([
                            ("payload", def_ref("payloadCancelResolution")),
                        ])
                        .describe("A cancelled turn's resolution rides the durable stream as its own record: the same 19 fields the lifecycle document holds, associated with the turn through the envelope identity, so a client reads the record rather than a summary of it. It is published after the terminal it explains."),
                    ),
                    when(
                        properties_only([
                            ("category", const_str("context_projection")),
                        ])
                        .required(["category"]),
                        properties_only([
                            ("payload", def_ref("payloadContextProjection")),
                        ])
                        .describe("One dispatched request's cache identity: the epoch it was booked under, the structural projection of what it carried and the guard's verdict against the request before it. These events are the only place the cache epochs of a conversation exist: `(profileId, epochId)` records, their open/close transitions and each transition's loss are rebuilt from them, and a restart reads the previous projection back from here instead of starting with no baseline."),
                    ),
                    when(
                        properties_only([
                            ("category", const_str("question_pending")),
                        ])
                        .required(["category"]),
                        properties_only([
                            ("payload", def_ref("payloadQuestionPending")),
                        ])
                        .describe("A question the model asked the person, written before anything waits on it. A card a client draws is a projection of this record, so a window that reconnects rebuilds the same card instead of asking the transport to remember, and a restart finds no waiter to resurrect."),
                    ),
                    when(
                        properties_only([
                            ("category", const_str("question_answered")),
                        ])
                        .required(["category"]),
                        properties_only([
                            ("payload", def_ref("payloadQuestionAnswered")),
                        ])
                        .describe("What became of that question: the person's words verbatim when somebody answered, or the honest reason nobody did (unavailable / expired / cancelled). The answer is a person's statement about a question, never a permission: no grant, approval or policy change is expressible here."),
                    ),
                    when(
                        properties_only([("category", const_str("plan_revision"))]).required(["category"]),
                        properties_only([("payload", def_ref("payloadPlanRevision"))]),
                    ),
                    when(
                        properties_only([("category", const_str("steering_receipt"))]).required(["category"]),
                        properties_only([("payload", def_ref("payloadSteeringReceipt"))]),
                    ),
                    when(
                        properties_only([("category", const_str("live_context_block"))]).required(["category"]),
                        properties_only([("payload", def_ref("payloadLiveContextBlock"))]),
                    ),
                    when(
                        properties_only([("category", const_str("context_fold_declined"))]).required(["category"]),
                        properties_only([("payload", def_ref("payloadContextFoldDeclined"))])
                        .describe("One assembly needed a cut and found none. The record names why (no readable records, no boundary, a boundary that would split a call from its result, or a cut that would not advance) and the numbers the decision used, so \"over budget and never compacted\" stops being an unexplained state. It never replaces the context_compaction record a real cut writes: a decline is a fact about an attempt, not a cut."),
                    ),
                    when(
                        properties_only([("category", const_str("side_question_started"))]).required(["category"]),
                        properties_only([("payload", def_ref("payloadSideQuestion"))]),
                    ),
                    when(
                        properties_only([("category", const_str("side_question_completed"))]).required(["category"]),
                        properties_only([("payload", def_ref("payloadSideQuestion"))]),
                    ),
                    when(
                        properties_only([("category", const_str("side_question_failed"))]).required(["category"]),
                        properties_only([("payload", def_ref("payloadSideQuestion"))]),
                    ),
                    when(
                        properties_only([("category", const_str("side_question_cancelled"))]).required(["category"]),
                        properties_only([("payload", def_ref("payloadSideQuestion"))]),
                    ),
                ])
                .describe("Provider-neutral event taxonomy for the authoritative event log. An event has exactly two watermark stages, durable and published: a record only exists at all after its transaction committed, and only a published record may be served to subscribers. There is no accepted stage on an event — acceptance is a lifecycle of the separate submission receipt record (see durability.md §2.1). Streaming display snapshots and progress frames are transport-level and are never events.")
        ,
        vec![
            ("namespacedId", string()
            .min_len(3)
            .max_len(256)
            .pattern("^[a-z][a-z0-9-]{1,31}:[A-Za-z0-9][A-Za-z0-9._~-]{0,219}$")),
            ("digest", string()
            .pattern("^sha256:[0-9a-f]{64}$")),
            ("timestamp", string()
            .min_len(20)
            .max_len(40)
            .format("date-time")),
            ("eventCategory", enum_strs(&["user_intent", "model_message", "tool_call", "tool_result", "operation_transition", "permission_decision", "context_compaction", "branch", "verification_evidence", "delivery", "turn_terminal", "cancel_resolution", "question_pending", "question_answered", "context_projection", "plan_revision", "steering_receipt", "live_context_block", "context_fold_declined", "side_question_started", "side_question_completed", "side_question_failed", "side_question_cancelled"])
            .typed(TypeName::String)),
            ("eventIdentity", object([
                ("profileId", def_ref("namespacedId")),
                ("instanceId", def_ref("namespacedId")),
                ("instanceEpoch", integer()
                .min(1)),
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
            .closed()),
            ("watermark", object([
                ("stage", enum_strs(&["durable", "published"])
                .typed(TypeName::String)
                .describe("Event-level ladder only: durable then published. There is deliberately no accepted stage here. A submission's acceptance receipt is a different record with its own lifecycle (durability.md §2.1); an event that is present at all has already been committed, so 'the receipt is durable but the event is not yet durable' is expressible as the absence of the event, never as a stage of it.")),
                ("durableAt", def_ref("timestamp")
                .describe("Set by definition: this record only exists after the authoritative transaction committed with synchronous=FULL.")),
                ("publishedAt", one_of(vec![
                    def_ref("timestamp"),
                    null_type(),
                ])
                .describe("Set only after the record is visible to subscribers. A record is never visible before it is durable, and a durable-only record must leave this null (enforced below).")),
                ("durableCommit", object([
                    ("transactionId", string()
                    .min_len(1)
                    .max_len(128)),
                    ("storeKind", const_str("sqlite-wal")),
                    ("synchronous", const_str("FULL")),
                    ("fsyncScope", enum_strs(&["process_kill", "power_loss"])
                    .typed(TypeName::String)),
                ])
                .required(["transactionId", "storeKind", "synchronous"])
                .closed()),
            ])
            .required(["stage", "durableAt", "publishedAt", "durableCommit"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("stage", const_str("durable")),
                    ])
                    .required(["stage"]),
                    properties_only([
                        ("publishedAt", null_type()),
                    ]),
                ),
                when(
                    properties_only([
                        ("stage", const_str("published")),
                    ])
                    .required(["stage"]),
                    properties_only([
                        ("publishedAt", def_ref("timestamp")),
                    ]),
                ),
            ])),
            ("blobRef", object([
                ("blobId", string()
                .pattern("^blob:sha256:[0-9a-f]{64}$")
                .describe("Content-addressed blob under blobs/<sha256>. The reference is committed only after the blob bytes are durably landed.")),
                ("digest", def_ref("digest")),
                ("totalBytes", integer()
                .min(0)),
                ("preview", string()
                .max_len(4096)),
                ("durability", const_str("fsynced")
                .describe("Only fsynced references may be committed, so an event never carries an unverified reference. 'unverified' exists only in pre-commit staging records, which are not events; making it unrepresentable here removes the 'event committed, blob landed later' window structurally.")),
                ("reachable", const_bool(true)
                .describe("The reference is committed only when the bytes landed, so a committed record asserts reachability. A blob that is missing later is a read-time explicit error (blob_missing) plus an audit record, never a mutated field: records are immutable.")),
            ])
            .required(["blobId", "digest", "totalBytes", "durability"])
            .closed()),
            ("payloadUserIntent", object([
                ("submissionId", def_ref("namespacedId")),
                ("acceptanceReceiptRef", string()
                .min_len(1)
                .max_len(512)),
                ("intentKind", enum_strs(&["user_message", "steering", "command"])
                .typed(TypeName::String)),
                ("sourceKind", enum_strs(&["ui", "island", "cli", "headless", "dsh", "scheduler", "integration"])
                .typed(TypeName::String)),
                ("payloadDigest", def_ref("digest")),
                ("canonicalizationVersion", const_str("g1-cjson-v1")),
                ("attachments", array_of(object([
                    ("kind", const_str("image")),
                    ("path", string().min_len(1)),
                    ("bytes", integer().min(1)),
                    ("sha256", def_ref("digest")),
                ]).required(["kind", "path", "bytes"]).closed())),
                ("contentRef", def_ref("blobRef")),
                ("userTextRef", def_ref("blobRef")),
                ("userTextVersion", const_int(1)),
                ("workspaceId", string().min_len(1)),
                ("personaId", string().min_len(1)),
                ("applicationSource", object_bare()),
                ("committedTextRef", def_ref("blobRef")),
            ])
            .required(["submissionId", "intentKind", "sourceKind", "payloadDigest", "canonicalizationVersion", "acceptanceReceiptRef"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([("userTextRef", def_ref("blobRef"))]).required(["userTextRef"]),
                    properties_only([("intentKind", const_str("user_message")), ("sourceKind", const_str("ui"))])
                        .required(["userTextVersion"]),
                ),
                when(
                    properties_only([("userTextVersion", const_int(1))]).required(["userTextVersion"]),
                    properties_only([("userTextRef", def_ref("blobRef"))]).required(["userTextRef"]),
                ),
            ])),
            ("payloadModelMessage", object([
                ("requestId", def_ref("namespacedId")),
                ("providerId", string()
                .min_len(1)
                .max_len(128)),
                ("modelId", string()
                .min_len(1)
                .max_len(256)),
                ("finishReason", enum_strs(&["stop", "length", "tool_use", "content_filter", "error", "cancelled"])
                .typed(TypeName::String)),
                ("blocks", array_of(
                    one_of(vec![
                        def_ref("textBlock"),
                        def_ref("reasoningBlock"),
                        def_ref("opaqueSignatureBlock"),
                    ]),
                )
                .min_items(1)),
                ("usage", def_ref("usageBlock")),
            ])
            .required(["requestId", "providerId", "modelId", "blocks"])
            .closed()),
            ("usageBlock", object([
                    ("requestId", def_ref("namespacedId")
                    .describe("The logical request this row belongs to. Carried on the block itself because a row is read back from a turn, where the event that first carried it is not at hand.")),
                    ("attempt", integer()
                    .min(1)
                    .describe("Retry ordinal; the contract's uniqueness key is (…, requestId, attempt).")),
                    ("usageSource", enum_strs(&["provider_reported", "provider_stream_final", "provider_missing"])
                    .typed(TypeName::String)
                    .describe("Where this request's numbers came from. The enum has no estimate member: an estimate is not a usage record.")),
                    ("accountingBasis", const_str("full_input")),
                    ("epochId", string()
                    .min_len(1)
                    .max_len(128)
                    .describe("The cache epoch of the stable prefix this request carried, so the event can be reconciled with cache_epoch.")),
                    ("requestKind", enum_strs(&["planner", "answer", "compaction", "finalization"])
                    .typed(TypeName::String)),
                    ("inputTokens", integer()
                    .min(0)),
                    ("cachedInputTokens", one_of(vec![
                        integer()
                        .min(0),
                        null_type(),
                    ])
                    .describe("The part of inputTokens the provider reported as a cache hit. Null means the provider said nothing about caching; it is not 0.")),
                    ("cacheWriteTokens", one_of(vec![
                        integer()
                        .min(0),
                        null_type(),
                    ])),
                    ("outputTokens", integer()
                    .min(0)),
                    ("reasoningTokens", one_of(vec![
                        integer()
                        .min(0),
                        null_type(),
                    ])),
                    ("providerRaw", one_of(vec![
                        def_ref("blobRef"),
                        null_type(),
                    ])
                    .describe("The provider's own usage object, verbatim, as an fsynced blob: the row carries the reference, so vendor fields this build does not parse survive a restart without the schema ever accepting an unvalidated object. Null or absent means the provider sent no object; it is not an empty one.")),
                    ("totalTokens", integer()
                    .min(0)),
                    ("missing", one_of(vec![
                        object([
                            ("reason", enum_strs(&["provider_did_not_report", "http_error_no_body", "cancelled_before_first_usage"])
                            .typed(TypeName::String)),
                        ])
                        .required(["reason"])
                        .closed(),
                        null_type(),
                    ])),
                    ("cache", object([
                        ("previousEpochId", one_of(vec![
                            string()
                            .min_len(1)
                            .max_len(128),
                            null_type(),
                        ])),
                        ("prefixEpochUnchanged", boolean()
                        .describe("True when this request's epoch equals the previous request's: the stable prefix bytes are the same, so their cached-input numbers are comparable.")),
                        ("previousCachedInputTokens", one_of(vec![
                            integer()
                            .min(0),
                            null_type(),
                        ])),
                        ("cachedDelta", one_of(vec![
                            integer(),
                            null_type(),
                        ])),
                        ("hitRate", one_of(vec![
                            number()
                            .min(0),
                            null_type(),
                        ])
                        .describe("cachedInputTokens / inputTokens, null when either side is unknown. A 0 here means a reported miss, never a missing observation.")),
                        ("previousInputTokens", one_of(vec![
                            integer()
                            .min(0),
                            null_type(),
                        ])
                        .describe("Full input of the previous comparable Round row (planner/answer), null when there is none or this row is not a Round request. Used to tell a normal append from an unexplained miss.")),
                        ("cacheMissTokens", one_of(vec![
                            integer()
                            .min(0),
                            null_type(),
                        ])
                        .describe("inputTokens - cachedInputTokens when measured usage reported a cached count no larger than the input; null when the cache is unreported or the provider's count exceeds the input (inconsistent with L8 and never saturated into a fabricated full hit).")),
                        ("missKind", one_of(vec![
                            enum_strs(&["cache_unreported", "cold_start", "epoch_break", "shape_change", "normal_append", "server_miss_or_unknown"])
                            .typed(TypeName::String),
                            null_type(),
                        ])
                        .describe("Observation category for this request's cache miss: cache_unreported (no measured cache), cold_start (first comparable Round request), epoch_break (different prefix epoch), shape_change (non-Round request with no comparable Round prefix), normal_append (same epoch, miss within appended input plus alignment tolerance), server_miss_or_unknown (same epoch, larger miss or uncomputable). An observation, not a server-side diagnosis.")),
                    ])
                    .required(["previousEpochId", "prefixEpochUnchanged", "previousCachedInputTokens", "cachedDelta", "hitRate"])
                    .closed()),
                    ("estimated", one_of(vec![
                        object([
                            ("estimatorVersion", string()
                            .min_len(1)
                            .max_len(64)),
                            ("inputTokens", integer()
                            .min(0)),
                            ("outputTokens", integer()
                            .min(0)),
                        ])
                        .required(["estimatorVersion", "inputTokens", "outputTokens"])
                        .closed(),
                        null_type(),
                    ])
                    .describe("The labelled charge taken for a request the provider did not report on, so a budget can be enforced without counting an estimate as a measurement.")),
                    ("contextComposition", one_of(vec![
                        def_ref("contextComposition"),
                        null_type(),
                    ])
                    .describe("What this request's prompt was made of, when the producer states it. Optional and additive: a row written before this field existed carries no composition and is still a valid row, which is why an older log needs no migration. It is a **split of one estimate**, not a second usage account: every number in it is bytes-per-token arithmetic, the row's own inputTokens/outputTokens stay the only measurements, and `estimatedInputTokens` is the number the assembler's own estimate stated. A reader that finds a provider report must use it and treat the split as a hypothesis — which is what `measured` inside the composition is for.")),
                    ("requestShape", one_of(vec![
                        object([
                            ("intent", enum_strs(&["round", "parent_wrap_up", "finalization", "checkpoint", "summary"])
                            .typed(TypeName::String)
                            .describe("The raw request intent the loop asked for: a plain Round, a parent wrap-up, a length/shape finalization, a checkpoint, or a compaction summary. Kept separate from requestKind, which merges the recovery shapes into finalization.")),
                            ("reasoningEnabled", one_of(vec![
                                boolean(),
                                null_type(),
                            ])
                            .describe("Whether the request asked the provider to think, or null when the producer did not know (the interrupted-turn backfill carries no communication facts).")),
                            ("toolsOffered", one_of(vec![
                                boolean(),
                                null_type(),
                            ])
                            .describe("Whether the request attached the turn's tool declarations, or null when unknown (the interrupted-turn backfill).")),
                            ("shapeChanges", array_of(enum_strs(&["reasoning_disabled", "reasoning_enabled", "tools_withheld", "tools_restored"])
                            .typed(TypeName::String))
                            .max_items(2)
                            .describe("How a Round request differs from the previous Round row's (reasoningEnabled, toolsOffered): reasoning_disabled/reasoning_enabled and tools_withheld/tools_restored. Empty for non-Round requests, for the first Round request, and for any dimension either side leaves unknown.")),
                        ])
                        .required(["intent", "reasoningEnabled", "toolsOffered", "shapeChanges"])
                        .closed(),
                        null_type(),
                    ])
                    .describe("What shape this request had on the wire, so a cache miss can be read against the request that caused it (a reasoning-disabled retry, a tools-withheld finalization, a checkpoint or a summary). Optional and additive: a row written before this field existed omits it (or carries null) and still validates with no migration.")),
                ])
                .required(["requestId", "attempt", "usageSource", "accountingBasis", "epochId", "requestKind", "inputTokens", "cachedInputTokens", "cacheWriteTokens", "outputTokens", "reasoningTokens", "totalTokens", "missing", "cache", "estimated"])
                .closed()
                .describe("The request's own usage row, carried on the message it belongs to. A turn total without rows is a number nobody can decompose.")),
            ("contextComposition", object([
                ("estimatorVersion", string()
                .min_len(1)
                .max_len(64)
                .describe("Which estimator produced every number below, so a stored composition can be re-derived rather than trusted.")),
                ("windowTokens", integer()
                .min(0)
                .describe("The context window this request was really assembled against — the narrowed window when an overflow recovery narrowed it, not the declared one. It is the ring's denominator.")),
                ("reservedOutputTokens", integer()
                .min(0)
                .describe("The room the answer was given out of that window: the request's own output ceiling, which the prompt can only shrink and never widen. The window, this number and the parts below are the whole ring: reserved plus input is what the request claimed of the window.")),
                ("systemPromptTokens", integer()
                .min(0)
                .describe("The system prompt's own text, without the per-message envelope counted below.")),
                ("toolSchemaTokens", integer()
                .min(0)
                .describe("The tool table the prompt was charged for. Read together with `toolSchemaBasis`: this number is a charge, and on a request that attached no tools it is an estimate of what the assembly reserved rather than a count of what was sent.")),
                ("toolSchemaBasis", enum_strs(&["attached", "assembly_charge"])
                .typed(TypeName::String)
                .describe("Whether the tool table above is what the request carried ('attached') or what the assembly charged the prompt for while the request itself attached no declarations ('assembly_charge': a finalization or summary ask withholds the tools, and a round whose model cannot call tools attaches none). Stating the basis is what keeps a full-table estimate from being read as tokens of tool schema that reached the endpoint.")),
                ("protocolOverheadTokens", integer()
                .min(0)
                .describe("The envelopes of every message in the request (role, separators, per-message framing). It is the one part of a prompt that does not grow with the conversation.")),
                ("prefixTokens", integer()
                .min(0)
                .describe("The stable head's records — a compaction summary included — without the system prompt and without the envelopes counted above.")),
                ("dynamicTailTokens", integer()
                .min(0)
                .describe("The part re-sent with every request and growing with the conversation.")),
                ("extraTokens", integer()
                .min(0)
                .describe("Parts of the request the assembler never tokenized and the endpoint still counts: image payloads, and a notice the loop appended to this same request after it was assembled.")),
                ("estimatedInputTokens", integer()
                .min(0)
                .describe("The sum of the six parts above, and the only total this record states. It is deliberately not clamped: a prompt larger than its window is stated as larger, because a ring that hides an overrun is worse than no ring. It is an estimate, never a measurement (the row's inputTokens is the measurement, and `measured` below repeats it when there is one).")),
                ("measured", one_of(vec![
                    object([
                        ("inputTokens", integer()
                .min(0)),
                    ])
                    .required(["inputTokens"])
                    .closed()
                    .describe("The provider's own full input for this request. Prefer it over `estimatedInputTokens` for any occupancy figure: an estimate cannot outrank a measurement."),
                    null_type(),
                ])
                .describe("The measurement that supersedes the estimate, or null when the provider reported nothing. Null is an absence, never a measured zero: it is the same fact the row's usageSource states, repeated here so a reader holding only the composition cannot mistake a `provider_missing` row's zero for a request that cost nothing.")),
            ])
            .required(["estimatorVersion", "windowTokens", "reservedOutputTokens", "systemPromptTokens", "toolSchemaTokens", "toolSchemaBasis", "protocolOverheadTokens", "prefixTokens", "dynamicTailTokens", "extraTokens", "estimatedInputTokens", "measured"])
            .closed()
            .describe("What one request's prompt was made of. A split of the estimate the assembler already charged rather than a second token account: the parts add up to estimatedInputTokens, and that total is the number the budget used. Every figure is bytes-per-token arithmetic except `measured`, which is the provider's own statement and the one number to prefer once it exists.")),
            ("textBlock", object([
                ("kind", const_str("text")),
                ("text", string()
                .max_len(65536)),
                ("contentRef", def_ref("blobRef")),
                ("truncated", boolean()),
            ])
            .required(["kind", "text"])
            .closed()),
            ("reasoningBlock", object([
                ("kind", const_str("reasoning_text")),
                ("text", string()),
                ("contentRef", def_ref("blobRef")),
                ("portable", const_bool(true)
                .describe("Portable reasoning text may be replayed to another provider as ordinary assistant text. It is not a signature.")),
            ])
            .required(["kind", "text", "portable"])
            .closed()),
            ("opaqueSignatureBlock", object([
                ("kind", const_str("opaque_signature")),
                ("opaqueRef", def_ref("blobRef")),
                ("opaqueDigest", def_ref("digest")),
                ("portable", const_bool(false)
                .describe("Provider-private signature material. It is stored as opaque bytes and never interpreted by the harness.")),
                ("providerScope", object([
                    ("providerId", string()
                    .min_len(1)
                    .max_len(128)),
                    ("modelId", string()
                    .min_len(1)
                    .max_len(256)),
                ])
                .required(["providerId", "modelId"])
                .closed()),
                ("replayPolicy", const_str("never_replay_across_provider")),
            ])
            .required(["kind", "opaqueRef", "opaqueDigest", "portable", "providerScope", "replayPolicy"])
            .closed()),
            ("payloadToolCall", object([
                ("operationId", def_ref("namespacedId")),
                ("toolName", string()
                .min_len(1)
                .max_len(128)),
                ("toolImplementationVersion", string()
                .min_len(1)
                .max_len(128)),
                ("argumentsDigest", def_ref("digest")),
                ("argumentsRef", def_ref("blobRef")),
                ("effectClass", enum_strs(&["read", "write", "delete", "network", "execute", "desktop"])
                .typed(TypeName::String)),
                ("declaredReadOnly", boolean()),
                ("declaredConcurrentSafe", boolean()),
                ("timeoutMs", integer()
                .min(1)),
                ("maxOutputBytes", integer()
                .min(1)),
                ("target", object([
                    ("targetKind", enum_strs(&["file", "directory", "remote", "process", "desktop", "unknown"])
                    .typed(TypeName::String)),
                    ("normalizedTarget", string()
                    .max_len(4096)),
                    ("versionState", enum_strs(&["present", "absent", "unknown"])
                    .typed(TypeName::String)
                    .describe("Whether the target existed at dispatch. Required for write/delete effects so that creating a new file (absent) is distinguishable from modifying a known version (present) and from a target that could not be observed (unknown).")),
                    ("targetVersion", one_of(vec![
                        def_ref("digest"),
                        null_type(),
                    ])
                    .describe("Version/hash of the target as observed at dispatch. Required (non-null) when versionState is present; null is correct only for absent/unknown targets.")),
                ])
                .required(["targetKind"])
                .closed()
                .and_all_of(vec![
                    when(
                        properties_only([
                            ("versionState", const_str("present")),
                        ])
                        .required(["versionState"]),
                        properties_only([
                            ("targetVersion", def_ref("digest")),
                        ]),
                    ),
                ])),
            ])
            .required(["operationId", "toolName", "toolImplementationVersion", "argumentsDigest", "effectClass", "target"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("effectClass", enum_strs(&["write", "delete"])),
                    ])
                    .required(["effectClass"]),
                    properties_only([
                        ("target", requires(["versionState"])),
                    ]),
                ),
            ])),
            ("payloadToolResult", object([
                ("operationId", def_ref("namespacedId")),
                ("outcome", enum_strs(&["not_started", "succeeded", "failed", "cancelled_quiescent", "outcome_unknown"])
                .typed(TypeName::String)
                .describe("outcome_unknown means the side effect may or may not have happened. It is never silently retried and never reported as not executed.")),
                ("pairState", enum_strs(&["paired", "unpaired_synthetic", "audit_only"])
                .typed(TypeName::String)),
                ("toolName", string()
                .min_len(1)
                .max_len(128)
                .describe("The tool the model asked for when this is an `unpaired_synthetic` result written for a call refused before a `tool_call` record existed (invalid arguments, policy refusal, cancellation, unknown tool). Absent for paired results (their `tool_call` record names the tool) and for older records.")),
                ("target", object([
                    ("targetKind", enum_strs(&["file", "directory", "remote", "process", "desktop", "unknown"])
                    .typed(TypeName::String)),
                    ("normalizedTarget", string()
                    .max_len(4096)),
                    ("versionState", enum_strs(&["present", "absent", "unknown"])
                    .typed(TypeName::String)),
                    ("targetVersion", one_of(vec![
                        def_ref("digest"),
                        null_type(),
                    ])),
                ])
                .required(["targetKind"])
                .closed()
                .describe("A bounded, safe description of the target a refused call named, when its arguments carried one that can be extracted without recording the arguments themselves or any sensitive value. Present only on `unpaired_synthetic` results that preserve the refused call's known identity; absent when no safe target exists or on older records.")),
                ("outputRef", def_ref("blobRef")),
                ("outputDigest", def_ref("digest")),
                ("summary", string()
                .max_len(4096)),
                ("exitCode", integer()),
                ("errorClass", enum_strs(&["timeout", "cancelled", "permission_denied", "not_found", "invalid_input", "resource_exhausted", "external_error", "internal_error", "unknown"])
                .typed(TypeName::String)),
                ("truncated", boolean()),
                ("executionQuiescent", boolean()
                .describe("Whether the process tree this tool started was **proven** gone when the result was written. Absent means the tool starts no process (or did not run). false is \"nobody proved it stopped\", which is what keeps the branch lease held (D4.5-A6); it is not a claim that it is still running.")),
                ("lateNotice", boolean()
                .describe("True when the result arrived after the owning turn already reached a terminal state. Such a result is audit/reconcile material only.")),
                ("media", array_of(
                    object([
                        ("kind", string()
                        .min_len(1)
                        .describe("`image` today; a second kind adds its own value and never reuses this one.")),
                        ("source", string()
                        .min_len(1)
                        .describe("Where the bytes came from: the path the tool resolved and normalized. An audit has to be able to find the file again, and the digest below is what binds the fact to the bytes.")),
                        ("mime", string()
                        .min_len(1)
                        .describe("Decided from the bytes themselves, never from the file name.")),
                        ("sha256", def_ref("digest")
                        .describe("The digest of the file as the tool read it.")),
                        ("bytes", integer()
                        .min(0)),
                        ("wireSha256", def_ref("digest")
                        .describe("The digest of the bytes an image part would carry. Recorded separately even when it equals `sha256`: \"no conversion happened\" is a fact to state, not to infer. Absent when nothing can be carried.")),
                        ("wireBytes", integer()
                        .min(0)),
                        ("wireWidth", integer()
                        .min(0)
                        .describe("The pixel width of the bytes `wireSha256` is the digest of, when it is known. Absent when the picture was never measured — a header that does not state its size, and no decode.")),
                        ("wireHeight", integer()
                        .min(0)),
                        ("reencode", object([
                            ("sourceMime", string()
                            .min_len(1)
                            .describe("The file's own media type. `mime` above is the type of the copy.")),
                            ("sourceBytes", integer()
                            .min(0)),
                            ("sourceSha256", def_ref("digest")),
                            ("sourceWidth", integer()
                            .min(0)),
                            ("sourceHeight", integer()
                            .min(0)),
                            ("sentWidth", integer()
                            .min(1)
                            .describe("The pixel size of the copy that travels.")),
                            ("sentHeight", integer()
                            .min(1)),
                            ("jpegQuality", integer()
                            .min(1)
                            .max(100)
                            .describe("The quality a JPEG copy was encoded at. Absent when the copy is lossless (a PNG that stayed PNG), which is the fact a reader needs to know whether the copy cost anything.")),
                            ("alphaFlattened", boolean()
                            .describe("Whether a transparent pixel was composited onto white to fit a format with no alpha channel.")),
                        ])
                        .required(["sourceMime", "sourceBytes", "sourceSha256", "sourceWidth", "sourceHeight", "sentWidth", "sentHeight", "alphaFlattened"])
                        .closed()
                        .describe("Present exactly when the bytes an image part carries are **not** the file's own bytes. Its presence is the statement: there is no `converted` flag beside it to fall out of step. The file's own type, size, digest and pixel size are repeated here so \"what the user has\" and \"what the model saw\" are both readable from one event, and so a reader can compute the scale factor without the file.")),
                        ("visionBasis", enum_strs(&["native_image", "none"])
                        .typed(TypeName::String)
                        .describe("`native_image` when a real image part can carry these bytes; `none` when it cannot. A text fallback would be a third value and must not be reported as `native_image` on the day it exists.")),
                        ("reason", string()
                        .max_len(4096)
                        .describe("Why no image part can be built from this file, when none can.")),
                    ])
                    .required(["kind", "source", "mime", "sha256", "bytes", "visionBasis"])
                    .closed()
                    .describe("One picture this result recorded. Both digests are here so the claim \"the model was shown this file\" can be checked after the turn ended; the bytes themselves are **not**, because the blob store holds them and an event is not a second copy of an image."),
                )
                .max_items(32)
                .describe("The pictures this result recorded (B12/F14). Optional: a build before this field existed never wrote it, and a result that read no picture has nothing to say.")),
                ("planRevision", def_ref("payloadPlanRevision")),
                ("artifacts", object([
                    ("version", string()
                    .min_len(1)
                    .max_len(64)
                    .describe("`pet-tool-artifacts-v1` today. A reader that does not know the version it finds contributes no artifacts rather than half of some.")),
                    ("complete", boolean()
                    .describe("True only when the execution's own scans reached the end of the tree **and** nothing was dropped to fit this block's bounds. Then `added`/`modified`/`removed` are the whole difference; false says they are the part that fits, and `dropped` says how much is missing. Absent-vs-false is the difference between \"no attribution was recorded\" and \"one was recorded and it is incomplete\".")),
                    ("sourceComplete", boolean()
                    .describe("What the execution's own scan said about itself, kept apart from the bounds above: a scan cut short by its ceilings and a record cut short by this block are different losses, and only the first one is a fact about the workspace.")),
                    ("root", string()
                    .min_len(1)
                    .max_len(4096)
                    .describe("The scanned root, as displayed. The paths below are absolute and forward-slashed, in the form the artifact manifest and the checker take.")),
                    ("added", array_of(def_ref("toolArtifactEntry"))
                    .max_items(64)
                    .describe("Files that were not there before the execution, in path order.")),
                    ("modified", array_of(def_ref("toolArtifactEntry"))
                    .max_items(64)
                    .describe("Files that were there and whose bytes changed, in path order. `previousSha256` is what makes an overwrite of a real file distinguishable from a write that created one, without a second scan.")),
                    ("removed", array_of(def_ref("toolArtifactEntry"))
                    .max_items(64)
                    .describe("Files that were there and are gone, in path order. Recorded, never an artifact: a check cannot verify the digest of a file that no longer exists.")),
                    ("refused", array_of(def_ref("toolArtifactRefusal"))
                    .max_items(64)
                    .describe("Entries the execution's scan refused to look at, with the scan's own reason code. \"Not in the list\" and \"never looked at\" are different facts, and only the first is a statement about the workspace.")),
                    ("dropped", def_ref("toolArtifactDropped")
                    .describe("How many entries each list lost to the bounds above. This is what keeps truncation from being silent: a cut block states `complete: false` and names how many files it is missing, per list.")),
                ])
                .required(["version", "complete", "sourceComplete", "root", "added", "modified", "removed", "refused", "dropped"])
                .closed()
                .describe("What this execution changed in the workspace, per file, with the digest of the bytes it left. `exec.run` computes a before/after scan of the tree and states the difference in the tool execution's own details; this field is that same fact folded into the durable record, by the loop, without a second scan. Present only for an execution whose effect class can change the workspace (write, delete, execute) **and** that reported a scan: a tool that writes one named path states it through its own payload, and a read-only call has nothing to attribute. Absent therefore means \"no attribution was recorded\", which is not the same as \"nothing changed\" — that fact is `complete` with three empty lists. Bounded in both directions (64 entries per list, 32 KiB of path-and-digest text in total); every entry the bounds leave out is counted in `dropped` and forces `complete: false`.")),
            ])
            .required(["operationId", "outcome", "pairState"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("outcome", const_str("outcome_unknown")),
                    ])
                    .required(["outcome"]),
                    properties_only([
                        ("pairState", const_str("audit_only")),
                    ]),
                ),
                when(
                    properties_only([
                        ("lateNotice", const_bool(true)),
                    ])
                    .required(["lateNotice"]),
                    properties_only([
                        ("pairState", const_str("audit_only")),
                    ]),
                ),
            ])),
            ("payloadOperationTransition", object([
                ("operationId", def_ref("namespacedId")),
                ("fromState", enum_strs(&["none", "intent", "authorized", "started", "observed", "committed", "unknown", "reconciled"])
                .typed(TypeName::String)),
                ("toState", enum_strs(&["intent", "authorized", "started", "observed", "committed", "unknown", "reconciled"])
                .typed(TypeName::String)),
                ("intentDigest", def_ref("digest")),
                ("authorizationDigest", def_ref("digest")),
                ("authorizationRef", string()
                .min_len(1)
                .max_len(512)),
                ("reconcile", object([
                    ("method", enum_strs(&["file_version_check", "idempotency_key_lookup", "manual_required"])
                    .typed(TypeName::String)),
                    ("resolvedState", enum_strs(&["committed", "not_executed", "unknown"])
                    .typed(TypeName::String)
                    .describe("What the reconciler says the external state is. It is a statement, not a tool outcome: the operation still ends `reconciled` and its `tool_result` stays `outcome_unknown`/`audit_only`.")),
                    ("evidenceRef", string()
                    .min_len(1)
                    .max_len(512)
                    .describe("What the reconciler read. Required for the two machine methods (`file_version_check`, `idempotency_key_lookup`): a machine closure that names no record is an assertion, not evidence (D4.5-A1).")),
                    ("reconcileOwner", enum_strs(&["user", "current_process", "next_start"])
                    .typed(TypeName::String)
                    .describe("Who owes the decision: a person (`user`), this process (`current_process`), or the next start (`next_start`). Recovery writes `next_start`; it may never write `user`. A machine closure writes `current_process` — the process that performed the read-only check owns the finding.")),
                    ("attestation", enum_strs(&["user_attested"])
                    .typed(TypeName::String)
                    .describe("Present only when a person confirmed the external state by hand. A `manual_required` reconciliation is legal **only** with this attestation and `reconcileOwner=user`, so no recovery or machine path can close an unknown while claiming it was checked (D4.5-A1). A machine method must not carry it: a file-version check is a read, not a person's word (D4.5-A1 machine evidence). It records that the user checked; it never means the harness verified anything.")),
                    ("note", string()
                    .min_len(1)
                    .max_len(1024)
                    .describe("What the person checked, in their own words. Required (or `evidenceRef`) for a manual attestation.")),
                ])
                .required(["method", "resolvedState"])
                .closed()),
            ])
            .required(["operationId", "fromState", "toState"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("toState", const_str("reconciled")),
                    ])
                    .required(["toState"]),
                    requires(["reconcile"]),
                ),
                // D4.5-A1 machine evidence (`durability.md` U5): the two machine methods
                // may close an unknown, but only into a state they resolved and only
                // while naming the record they read. The mirror rule lives in
                // `crates/pet-kernel/src/event.rs::validate_payload`.
                when(
                    properties_only([
                        ("toState", const_str("reconciled")),
                        ("reconcile", object([
                            ("method", enum_strs(&["file_version_check", "idempotency_key_lookup"])
                            .typed(TypeName::String)),
                        ])
                        .required(["method"])),
                    ])
                    .required(["toState", "reconcile"]),
                    properties_only([
                        ("reconcile", object([
                            ("evidenceRef", string()
                            .min_len(1)
                            .max_len(512)),
                            ("resolvedState", enum_strs(&["committed", "not_executed"])
                            .typed(TypeName::String)),
                            ("reconcileOwner", enum_strs(&["current_process", "next_start"])
                            .typed(TypeName::String)),
                        ])
                        .required(["evidenceRef", "resolvedState", "reconcileOwner"])),
                    ]),
                ),
            ])),
            ("payloadPermissionDecision", object([
                ("requestId", def_ref("namespacedId")),
                ("decision", enum_strs(&["allow", "ask", "deny"])
                .typed(TypeName::String)),
                ("decisionReason", enum_strs(&["hard_guard_deny", "hard_guard_ask", "config_allow", "config_ask", "session_grant", "user_approval", "noninteractive_default_deny", "plugin_suggestion_rejected", "parent_scope_narrowed", "no_ui_fail_closed"])
                .typed(TypeName::String)),
                ("ruleSource", enum_strs(&["hard_guard", "policy_config", "session_grant", "user_approval", "mode_auto", "mode_yolo", "noninteractive", "plugin_suggestion", "parent_scope"])
                .typed(TypeName::String)),
                ("permissionRevision", integer()
                .min(0)),
                ("hardGuard", object([
                    ("evaluated", const_bool(true)
                    .describe("Hard guards are always evaluated before any configurable allow/ask rule.")),
                    ("verdict", enum_strs(&["deny", "ask", "allow"])
                    .typed(TypeName::String)),
                    ("ruleIds", array_of(
                        string()
                        .min_len(1)
                        .max_len(128),
                    )),
                ])
                .required(["evaluated", "verdict", "ruleIds"])
                .closed()),
                ("targetBinding", object([
                    ("normalizedTarget", string()
                    .min_len(1)
                    .max_len(4096)),
                    ("targetVersion", one_of(vec![
                        def_ref("digest"),
                        null_type(),
                    ])),
                    ("toolImplementationVersion", string()
                    .min_len(1)
                    .max_len(128)),
                    ("operationId", def_ref("namespacedId")),
                ])
                .required(["normalizedTarget", "toolImplementationVersion"])
                .closed()),
                ("approval", object([
                    ("approvalId", def_ref("namespacedId")),
                    ("responseKind", enum_strs(&["approved", "denied", "expired", "cancelled"])
                    .typed(TypeName::String)),
                    ("respondedBy", enum_strs(&["user", "system_timeout", "policy"])
                    .typed(TypeName::String)),
                    ("respondedAt", def_ref("timestamp")),
                    ("expiresAt", def_ref("timestamp")),
                    ("approvalScope", string()
                    .max_len(512)),
                    ("permissionRevision", integer()
                    .min(0)),
                ])
                .required(["approvalId", "responseKind", "respondedBy", "respondedAt", "permissionRevision"])
                .closed()),
            ])
            .required(["requestId", "decision", "decisionReason", "ruleSource", "permissionRevision", "hardGuard", "targetBinding"])
            .closed()),
            ("payloadContextProjection", object([
                ("epochId", string()
                .min_len(1)
                .max_len(128)),
                ("projection", object_bare()
                .describe("The context builder's own `request_projection` object, carried verbatim: it states the epoch identity, the stable bytes' digests, the record identities the prefix was built from and its own content-addressed id. This record makes it durable; it does not re-model it.")),
                ("assertion", one_of(vec![
                    object_bare(),
                    null_type(),
                ])
                .describe("The context builder's own `prefix_assertion` object for this request against the previous one, or null when nothing was compared. A cross-epoch pair states its cacheLoss; a same-epoch pair states the message-prefix comparison.")),
                ("driftGeneration", integer()
                .min(0)
                .describe("How many times this conversation's prefix had been replaced instead of extended when the request was made. It is an epoch input and is not recoverable from the projection, so a restart that read only the projection would derive a different epoch for the same identity.")),
                ("baselineSource", enum_strs(&["process", "durable", "none"])
                .typed(TypeName::String)
                .describe("Where the previous request came from: this process's memory, the durable log after a restart, or nowhere. `none` is an explicit absence — no prefix claim was made — and it may not carry an assertion.")),
            ])
            .required(["epochId", "projection", "baselineSource", "driftGeneration"])
            .closed()),
            ("payloadContextCompaction", object([
                ("contextRevision", integer()
                .min(0)),
                ("cacheEpoch", string()
                .min_len(1)
                .max_len(128)),
                ("reason", enum_strs(&["manual", "budget", "overflow", "branch"])
                .typed(TypeName::String)),
                ("summaryRef", def_ref("blobRef")),
                ("losslessPointer", object([
                    ("eventRangeStart", integer()
                    .min(1)),
                    ("eventRangeEnd", integer()
                    .min(1)),
                    ("rawRef", def_ref("blobRef")),
                ])
                .required(["eventRangeStart", "eventRangeEnd"])
                .closed()),
                ("eventRange", object([
                    ("fromSequence", integer()
                    .min(1)),
                    ("toSequence", integer()
                    .min(1)),
                ])
                .required(["fromSequence", "toSequence"])
                .closed()),
                ("splitsToolPair", const_bool(false)
                .describe("A compaction cut never separates a tool_call from its paired tool_result.")),
            ])
            .required(["contextRevision", "cacheEpoch", "reason", "summaryRef", "eventRange", "losslessPointer", "splitsToolPair"])
            .closed()),
            ("payloadBranch", one_of(vec![
                def_ref("payloadBranchFork"),
                def_ref("payloadBranchLane"),
            ])
            .describe("`category: \"branch\"` records two different things and they never overlap. A record with **no** `kind` is the fork declaration (`payloadBranchFork`): it states which branch was created and has no room for anything else. A record with a `kind` is one of the lane's own audit records (`payloadBranchLane`): where an approval question went, what a delegated approval decided, a retain or stop decision about a background process, and the blob references of its streams. Which shape a record is, is decided by the presence of `kind` alone; the fork arm is closed without one, so a declaration cannot slip past the fork rules by wearing a lane kind, and a lane record cannot pose as a fork by dropping its own.")),
            ("payloadBranchFork", object([
                ("branchId", def_ref("namespacedId")
                    .describe("The branch this record creates. It is not the branch the record is written in: the record joins the **parent's** log, after the cut.")),
                ("parentBranchId", def_ref("namespacedId")),
                ("forkedAtSequence", integer().min(0)
                    .describe("The last parent record the new branch inherits. Everything after it on the parent stays on the parent: a record written there later (a late terminal, a cancelled turn's event) is audit evidence and never part of the new branch's history. `0` states 'none of the parent's own records' — the case of taking back the first message a forked branch itself sent, where the branch still inherits its parent's inherited prefix.")),
                ("reason", enum_strs(&["undo", "retry", "manual_fork", "import"]).typed(TypeName::String)),
                ("fromTurnId", def_ref("namespacedId")
                    .describe("The turn this fork leaves behind on the parent branch. Named so the record says which turn was taken back, not only where the cut is.")),
                ("anchorEventId", def_ref("namespacedId")
                    .describe("The user record the cut is anchored in front of. A reader that cannot find it in the parent's log at `anchorSequence` reports an unrecoverable anchor instead of guessing where to cut.")),
                ("anchorSequence", integer().min(1)
                    .describe("That user record's own sequence in the parent branch; `forkedAtSequence` must be its predecessor, so the recalled message and everything after it stay on the parent. A sequence of 1 means the cut is at 0: legal only when the parent branch is itself a fork (there is inherited history in front of it), which the store checks — a fork before a root branch's first event has no anchor at all and is refused.")),
                ("actor", enum_strs(&["user", "policy", "system"]).typed(TypeName::String)
                    .describe("Who asked for the fork. `user` is a person taking a message back; `policy`/`system` are the harness itself. Creation time is the envelope's `recordedAt`, not a second field: two clocks could disagree.")),
                ("anchorBranchId", def_ref("namespacedId")
                    .describe("The ancestor branch that owns `anchorEventId` when the recalled message was inherited through earlier forks. Optional: records written before inherited-anchor support omit it and sit on a parent-local cut.")),
                ("anchorLineagePosition", integer().min(1)
                    .describe("The anchor's position in the parent's visible lineage. Present with `anchorBranchId`, and exactly one after `lineageCut`.")),
                ("lineageCut", integer().min(0)
                    .describe("The last visible lineage position the child inherits when `anchorBranchId` is set; `0` states no inherited record remains before the new head. Present with `anchorBranchId`.")),
            ])
            .required(["branchId", "parentBranchId", "forkedAtSequence", "reason", "fromTurnId", "anchorEventId", "anchorSequence", "actor"])
            .closed()),
            ("payloadBranchLane", one_of(vec![
object([
                    ("kind", const_str("approval_route_result")),
                    ("requestId", def_ref("namespacedId")
                        .describe("The approval request whose routing this record states.")),
                    ("responderConnectionId", one_of(vec![
                    integer().min(0),
                    null_type(),
                ])
                        .describe("The connection that answered. `null` means policy answered instead: no client was asked, only a reason is on record.")),
                    ("reason", one_of(vec![
                    string(),
                    null_type(),
                ])
                        .describe("Why the answer was what it was. Always written, even when `null`: a route that names neither a connection nor a reason routed nothing, and the record only exists when one of the two is set.")),
            ])
            .required(["kind", "requestId", "responderConnectionId", "reason"])
            .closed(),
object([
                    ("kind", const_str("approval_delegation_result")),
                    ("parentIdentity", def_ref("eventIdentity")
                        .describe("The parent turn that handed the question on, at the turn and operation it was asked under.")),
                    ("childIdentity", def_ref("eventIdentity")
                        .describe("The child turn that answered it. Named in full so the record says which delegation decided, not only that one did.")),
                    ("requestId", def_ref("namespacedId")),
                    ("responderConnectionId", one_of(vec![
                    integer().min(0),
                    null_type(),
                ])),
                    ("reason", one_of(vec![
                    string(),
                    null_type(),
                ])),
                    ("decision", enum_strs(&["Allow", "Deny", "Expired", "Cancelled"]).typed(TypeName::String)
                        .describe("What the delegated answer resolved to. These are the four outcomes a delegation can reach: allowed, denied (a refused or over-quota answer is still a denial), expired, and cancelled because the parent turn ended first.")),
            ])
            .required(["kind", "parentIdentity", "childIdentity", "requestId", "responderConnectionId", "reason", "decision"])
            .closed(),
object([
                    ("kind", const_str("background_retention")),
                    ("action", enum_strs(&["retain", "stop"]).typed(TypeName::String)
                        .describe("The decision: a turn gave the process up to the session, or the process was stopped. One record per decision, written before the answer that reports it.")),
                    ("taskId", string().min_len(1)
                        .describe("The background process this decision is about.")),
                    ("program", string().min_len(1)
                        .describe("What was started. Read back with the record so a later reader does not have to trust the process table, which does not survive a restart.")),
                    ("ownerScope", enum_strs(&["turn", "session"]).typed(TypeName::String)
                        .describe("Who holds the process after this decision, and who held it before.")),
                    ("previousOwnerScope", enum_strs(&["turn", "session"]).typed(TypeName::String)),
                    ("ownerSessionId", def_ref("namespacedId")),
                    ("ownerTurnId", one_of(vec![
                    def_ref("namespacedId"),
                    null_type(),
                ])
                        .describe("The turn that owned it, when a turn did. `null` after a retain that moved the process to the session: the record then says the turn let go.")),
                    ("revision", integer().min(1)
                        .describe("The control revision this decision produces. A decision checked against a stale revision is refused, so the revision is part of the record.")),
                    ("creationIdentity", def_ref("eventIdentity")
                        .describe("The turn that started the process, which is not necessarily the one that decided what happens to it.")),
                    ("actor", def_ref("eventIdentity")
                        .describe("Who made this decision.")),
                    ("retainedAt", one_of(vec![
                    def_ref("timestamp"),
                    null_type(),
                ])
                        .describe("When the process was retained, carried forward by a later stop so the record still names the retain it ends. `null` when it never was.")),
                    ("deadlineAt", one_of(vec![
                    def_ref("timestamp"),
                    null_type(),
                ])
                        .describe("The deadline still in force, if any, and what kind it is.")),
                    ("deadlineScope", enum_strs(&["explicit", "session_end"]).typed(TypeName::String)),
                    ("stillRunning", boolean()
                        .describe("Whether the process was still running when the decision was recorded. A retain of a process that had already exited is a fact worth keeping, not a failure.")),
            ])
            .required(["kind", "action", "taskId", "program", "ownerScope", "previousOwnerScope", "ownerSessionId", "ownerTurnId", "revision", "creationIdentity", "actor", "retainedAt", "deadlineAt", "deadlineScope", "stillRunning"])
            .closed(),
object([
                    ("kind", const_str("background_output")),
                    ("stream", enum_strs(&["stdout", "stderr"]).typed(TypeName::String)
                        .describe("Which of the process's two streams this reference holds.")),
                    ("outputRef", def_ref("blobRef")
                        .describe("The whole stream, once the process ended. The record is what makes the bytes reachable: `blob.read` refuses a digest no record of this profile references.")),
            ])
            .required(["kind", "stream", "outputRef"])
            .closed(),
object([
                    ("kind", const_str("background_log_chunk")),
                    ("stream", enum_strs(&["stdout", "stderr"]).typed(TypeName::String)),
                    ("sequence", integer().min(0)
                        .describe("This chunk's place in the stream's order. The store is content-addressed, so neither the order nor the position can be derived from the bytes.")),
                    ("offset", integer().min(0)
                        .describe("Where this chunk starts in the stream.")),
                    ("length", integer().min(0)),
                    ("outputRef", def_ref("blobRef")),
            ])
            .required(["kind", "stream", "sequence", "offset", "length", "outputRef"])
            .closed(),
object([
                    ("kind", const_str("background_started")),
                    ("taskId", string().min_len(1)
                        .describe("The background process run this fact starts.")),
                    ("revision", integer().min(1)
                        .describe("Which run of this task id on this branch this start is. A restart may reuse an in-memory id; the revision keeps receipts distinct.")),
                    ("program", string().min_len(1)
                        .describe("What was started, read back without trusting the in-memory process table.")),
            ])
            .required(["kind", "taskId", "revision", "program"])
            .closed(),
object([
                    ("kind", const_str("background_ended")),
                    ("taskId", string().min_len(1)),
                    ("revision", integer().min(1)),
                    ("program", string().min_len(1)),
                    ("status", enum_strs(&["completed", "failed", "cancelled", "unknown"]).typed(TypeName::String)
                        .describe("The terminal status. `unknown` is the honest answer when the owner process died before recording a terminal; it is never upgraded to completed.")),
                    ("exitCode", one_of(vec![
                    integer(),
                    null_type(),
                ])
                        .describe("The process exit code when one was observed; null when the terminal is unknown.")),
                    ("stopReason", one_of(vec![
                    string(),
                    null_type(),
                ])),
                    ("stdoutRef", one_of(vec![
                    def_ref("blobRef"),
                    null_type(),
                ])
                        .describe("The complete stdout log reference, when one landed. Null states there is no reference.")),
                    ("stderrRef", one_of(vec![
                    def_ref("blobRef"),
                    null_type(),
                ])
                        .describe("The complete stderr log reference, when one landed. Null states there is no reference.")),
            ])
            .required(["kind", "taskId", "revision", "program", "status", "exitCode", "stopReason", "stdoutRef", "stderrRef"])
            .closed(),
object([
                    ("kind", const_str("background_output_finalized")),
                    ("taskId", string().min_len(1)),
                    ("revision", integer().min(1)),
                    ("stream", enum_strs(&["stdout", "stderr"]).typed(TypeName::String)),
                    ("blobRef", def_ref("blobRef")
                        .describe("The reference to one finished stream of this run. It is a separate fact because a stream can finish draining after the immutable terminal was written; the projection folds it into the run, so the terminal is never rewritten.")),
                    ("complete", boolean()
                        .describe("Whether the reader reached EOF, or stopped with an error instead.")),
                    ("error", one_of(vec![
                    string(),
                    null_type(),
                ])
                        .describe("Why the reader stopped short, when it did. Null when the whole stream was read.")),
            ])
            .required(["kind", "taskId", "revision", "stream", "blobRef", "complete", "error"])
            .closed(),
object([
                    ("kind", const_str("background_accepted")),
                    ("taskId", string().min_len(1)),
                    ("revision", integer().min(1)),
            ])
            .required(["kind", "taskId", "revision"])
            .closed(),
object([
                    ("kind", const_str("task_guidance")),
                    ("taskId", string().min_len(1)),
                    ("runGeneration", integer().min(1)
                        .describe("The child run generation this guidance targets; a resumed run never receives an earlier generation's guidance.")),
                    ("messageId", def_ref("namespacedId")),
                    ("message", string().min_len(1)),
                    ("parentTurnId", string().min_len(1)),
                    ("sourceKind", enum_strs(&["integration"]).typed(TypeName::String)
                        .describe("Provenance: coordinator guidance is machine-authored integration input, never a real user message or user authorization.")),
                    ("source", enum_strs(&["coordinator"]).typed(TypeName::String)),
                    ("provenance", def_ref("eventIdentity")
                        .describe("The sender's own identity (profile, instance, backend, session, branch, turn, operation). Optional: records written before it existed omit the key and stay readable. The envelope is the child branch's fact and names the writing instance, so the sender is only ever stated here.")),
            ])
            .required(["kind", "taskId", "runGeneration", "messageId", "message", "parentTurnId", "sourceKind", "source"])
            .closed(),
object([
                    ("kind", const_str("task_guidance_accepted")),
                    ("taskId", string().min_len(1)),
                    ("runGeneration", integer().min(1)),
                    ("messageId", def_ref("namespacedId")),
            ])
            .required(["kind", "taskId", "runGeneration", "messageId"])
            .closed(),
object([
                    ("kind", const_str("task_response")),
                    ("taskId", string().min_len(1)),
                    ("runGeneration", integer().min(1)),
                    ("responseId", def_ref("namespacedId")),
                    ("responseKind", enum_strs(&["finding", "blocker", "progress"]).typed(TypeName::String)
                        .describe("Structured child -> coordinator message kind, distinct from the child's terminal TaskResult.")),
                    ("summary", string().min_len(1)),
                    ("message", string().min_len(1)),
                    ("parentTurnId", string().min_len(1)),
                    ("sourceKind", enum_strs(&["integration"]).typed(TypeName::String)),
                    ("source", enum_strs(&["subagent"]).typed(TypeName::String)),
                    ("provenance", def_ref("eventIdentity")
                        .describe("The sending child's own identity. Optional: records written before it existed omit the key and stay readable. The response is the parent branch's fact and its envelope names the writing instance, so the child's backend/session/turn is only stated here.")),
            ])
            .required(["kind", "taskId", "runGeneration", "responseId", "responseKind", "summary", "message", "parentTurnId", "sourceKind", "source"])
            .closed(),
object([
                    ("kind", const_str("task_response_accepted")),
                    ("taskId", string().min_len(1)),
                    ("runGeneration", integer().min(1)),
                    ("responseId", def_ref("namespacedId")),
            ])
            .required(["kind", "taskId", "runGeneration", "responseId"])
            .closed(),
object([
                    ("kind", const_str("task_result")),
                    ("taskId", string().min_len(1)),
                    ("resultRevision", integer().min(1)
                        .describe("Stable revision of this child's result; a resumed run writes the next revision and never overwrites an earlier one.")),
                    ("parentTurnId", string().min_len(1)),
                    ("resultKind", string().min_len(1)),
                    ("summary", one_of(vec![
                    string(),
                    null_type(),
                ])),
                    ("resultRef", string().min_len(1)),
                    ("artifactRefs", string().min_len(1)),
                    ("verificationState", string().min_len(1)),
                    ("baseDigest", one_of(vec![
                    string(),
                    null_type(),
                ])),
                    ("changedPaths", string().min_len(1)),
                    ("requestsUsed", integer().min(0)),
                    ("recordedAt", string().min_len(1)),
                    ("origin", one_of(vec![
                    string(),
                    null_type(),
                ])),
            ])
            .required(["kind", "taskId", "resultRevision", "parentTurnId", "resultKind", "summary", "resultRef", "artifactRefs", "verificationState", "baseDigest", "changedPaths", "requestsUsed", "recordedAt", "origin"])
            .closed(),
object([
                    ("kind", const_str("task_result_accepted")),
                    ("taskId", string().min_len(1)),
                    ("resultRevision", integer().min(1)),
            ])
            .required(["kind", "taskId", "resultRevision"])
            .closed(),
object([
                    ("kind", const_str("async_consumed")),
                    ("requestId", def_ref("namespacedId")
                        .describe("The logical model request whose served reply consumed this receipt; the consumption fact is written in the same transaction and publish batch as that reply's model_message, after it.")),
                    ("receipt", string().min_len(1)
                        .describe("The exact receipt identity the request carried (taskId@revision, exec:, guidance:, or reply: form). The consuming scope is the event's own session/branch/turn identity and replays through branch lineage cuts.")),
            ])
            .required(["kind", "requestId", "receipt"])
            .closed(),
object([
                    ("kind", const_str("evaluator_verdict")),
                    ("evaluatorId", def_ref("namespacedId")
                        .describe("The evaluation itself: `evaluator:<instance>-<goal>-rev-<n>`. What the judge was (provider, model) and what its request was allowed to contain (no tools, one message, none of the producing conversation) are stated in the evidence record the verdict references, not repeated here.")),
                    ("goalId", def_ref("namespacedId")),
                    ("goalRevision", integer().min(1)
                        .describe("The goal revision this verdict is about. The binding is part of the record: a verdict for revision 3 is not an answer about revision 4, and a reader that accepted it for one would be letting an old conclusion vouch for new work.")),
                    ("parentTurnId", def_ref("namespacedId")
                        .describe("The finished turn whose work was judged.")),
                    ("subjectDigest", def_ref("digest")
                        .describe("The workspace digest of the tree the evaluator read. Together with `goalRevision` it names exactly what was judged; a verdict whose digest no longer describes the tree is stale, not reusable.")),
                    ("verdict", enum_strs(&["pass", "fail", "unknown"]).typed(TypeName::String)
                        .describe("`unknown` is a real answer, not a soft `pass`: the material did not let the evaluator decide.")),
                    ("evidenceRef", string()
                        .min_len(1)
                        .max_len(512)
                        .describe("`blob:<sha256>` of the full evaluation record — the material digest, the criteria, the findings, the answer verbatim and the isolation facts. The reference is what makes the verdict checkable instead of a sentence.")),
                    ("evidenceDigest", def_ref("digest")),
            ])
            .required(["kind", "evaluatorId", "goalId", "goalRevision", "parentTurnId", "subjectDigest", "verdict", "evidenceRef", "evidenceDigest"])
            .closed(),
            ])
            .typed(TypeName::Object)
            .describe("The lane's own audit records: the facts written under `category: \"branch\"` that are not the fork declaration itself — an approval question's route, a delegated approval's decision, a background process's retention and its stream references, durable parent/child task messages, and one goal's independent evaluation verdict. Each names its `kind`, and each is a closed object, because a reader of one of these records reads the fields it states and nothing else. An unknown `kind` is refused: a record nobody declares is a record nobody reads.")),
            ("payloadQuestionPending", object([
                ("questionId", def_ref("namespacedId")),
                ("questionRevision", integer()
                .min(1)
                .describe("How many times this question has been put to the person. An answer is checked against it, so a card from an older asking cannot resolve a newer one.")),
                ("operationId", def_ref("namespacedId")),
                ("requestId", def_ref("namespacedId")),
                ("question", string()
                .min_len(1)
                .max_len(2000)),
                ("options", array_of(string()
                .min_len(1)
                .max_len(200))
                .max_items(6)),
                ("defaultAnswer", string()
                .min_len(1)
                .max_len(1000)
                .describe("What the model will do if nobody answers. Required: an unattended turn continues with it, so a question can never leave a turn unable to finish.")),
                ("askedAt", def_ref("timestamp")),
                ("expiresAt", def_ref("timestamp")),
            ])
            .required(["questionId", "questionRevision", "operationId", "requestId", "question", "defaultAnswer", "askedAt", "expiresAt"])
            .closed()),
            ("payloadQuestionAnswered", object([
                ("questionId", def_ref("namespacedId")),
                ("questionRevision", integer()
                .min(1)),
                ("operationId", def_ref("namespacedId")),
                ("status", enum_strs(&["answered", "reused", "unavailable", "expired", "cancelled"])
                .typed(TypeName::String)),
                ("answer", string()
                .min_len(1)
                .describe("The person's own words, verbatim. Present exactly when status is answered or reused: nobody answering cannot carry a sentence somebody typed.")),
                ("answeredAt", def_ref("timestamp")),
                ("answeredBy", enum_strs(&["user", "system_timeout", "policy"])
                .typed(TypeName::String)),
                ("reason", string()
                .min_len(1)
                .describe("Why nobody answered, in words a model can act on.")),
            ])
            .required(["questionId", "questionRevision", "operationId", "status", "answeredAt", "answeredBy"])
            .closed()),
            ("payloadPlanRevision", object([
                ("planId", def_ref("namespacedId")),
                ("revision", integer().min(1)),
                ("baseRevision", integer().min(0)),
                ("snapshotDigest", def_ref("digest")),
                ("changed", boolean()),
                ("removedIds", array_of(string())),
                ("replacedIds", array_of(string())),
                ("createdByTurn", one_of(vec![def_ref("namespacedId"), null_type()])),
            ]).required(["planId", "revision", "baseRevision", "snapshotDigest", "changed", "removedIds", "replacedIds"]).closed()),
            ("payloadSteeringReceipt", object([
                ("submissionId", def_ref("namespacedId")),
                ("acceptedAt", def_ref("timestamp")),
                ("targetTurnId", one_of(vec![def_ref("namespacedId"), null_type()])),
                ("status", enum_strs(&["accepted", "drained", "deferred", "undelivered"]).typed(TypeName::String)),
                ("reason", one_of(vec![string(), null_type()])),
            ]).required(["submissionId", "acceptedAt", "status"]).closed()),
            ("payloadLiveContextBlock", object([
                ("key", string()
                .min_len(1)
                .describe("Stable, namespaced name (`goal.objective`, `constraint.acceptance`, `plan.current`). A newer record for the same key replaces the older one; it never appends a second copy to the prompt.")),
                ("value", string()
                .describe("The text re-stated verbatim on every request. A compaction may not summarise it: the block is an input to the assembly, not a record the cut covers.")),
                ("revision", integer()
                .min(1)
                .describe("One bump per replacement of this key. Newest wins by (revision, sequence), so a derived block with revision 0 can never displace a recorded one.")),
                ("retired", boolean()
                .describe("Withdraws the key. The earlier records stay in the log, which is what makes retirement a fact instead of a deletion. Absent means not retired.")),
            ]).required(["key", "value", "revision"]).closed()),
            ("payloadContextFoldDeclined", object([
                ("reason", enum_strs(&["no_events", "no_boundary", "would_split_pair", "cut_would_not_advance"])
                .typed(TypeName::String)
                .describe("Why no cut was legal: there was nothing readable to cut (`no_events`), no turn start or closed round lies above the previous cut (`no_boundary`), every candidate boundary would separate a call from its result (`would_split_pair`), or the only cut available starts at or before the cut already made (`cut_would_not_advance`).")),
                ("need", enum_strs(&["manual", "budget", "overflow", "branch"])
                .typed(TypeName::String)
                .describe("What the cut was for, in the vocabulary `context_compaction.reason` already uses: the prompt did not fit (`budget`) or the window dropped records the summary does not cover (`overflow`).")),
                ("overBudget", boolean()
                .describe("True when the prompt plus its reserved answer did not fit the window, i.e. the assembly was asking for a cut because it was over budget rather than because the window had a floor. A caller that sees this with an assembly still over the window must not send it.")),
                ("fromSequence", integer()
                .min(1)
                .describe("Where this assembly's own fold may start: the previous cut's kept-from sequence, or 1.")),
                ("floorSequence", integer()
                .min(1)
                .describe("The oldest record this assembly could still read.")),
                ("estimatedTokens", integer()
                .min(0)
                .describe("What this build's estimator said the prompt weighed when the cut was refused.")),
                ("windowTokens", integer()
                .min(1)
                .describe("The window the decision was measured against, already narrowed when the caller narrowed it.")),
                ("reservedOutputTokens", integer()
                .min(0)
                .describe("What was reserved for the answer out of that window.")),
            ]).required(["reason", "need", "overBudget", "fromSequence", "floorSequence", "estimatedTokens", "windowTokens", "reservedOutputTokens"]).closed()),
            ("payloadSideQuestion", object([
                ("sideQuestionId", def_ref("namespacedId")),
                ("sideConversationId", def_ref("namespacedId")),
                ("sideSessionId", def_ref("namespacedId")),
                ("sideBranchId", def_ref("namespacedId")),
                ("seedSnapshotRef", def_ref("blobRef")),
                ("resultRef", one_of(vec![def_ref("blobRef"), null_type()])),
                ("questionPreview", string().max_len(512)),
                ("answerPreview", one_of(vec![string(), null_type()])),
                ("error", one_of(vec![string(), null_type()])),
                ("status", enum_strs(&["started", "completed", "failed", "cancelled"]).typed(TypeName::String)),
                ("usage", one_of(vec![object_bare(), null_type()])),
                ("cache", object([
                    ("usedSnapshot", boolean()),
                    ("sourceTurnId", one_of(vec![def_ref("namespacedId"), null_type()])),
                    ("cacheReadTokens", one_of(vec![integer().min(0), null_type()])),
                    ("cacheWriteTokens", one_of(vec![integer().min(0), null_type()])),
                ]).required(["usedSnapshot"]).closed()),
                ("durationMs", integer().min(0)),
            ]).required(["sideQuestionId", "questionPreview", "status", "cache", "durationMs"]).closed()
            .describe("One `/btw` side-question observability record. Side-channel data only: it never appears as a user/model message, and compact, goal accounting, todo projection and checkpoint creation ignore it.")),
            ("payloadVerificationEvidence", object([
                ("verificationId", def_ref("namespacedId")),
                ("verificationResultRef", string()
                .min_len(1)
                .max_len(512)),
                ("verificationResultDigest", def_ref("digest")),
                ("verdict", enum_strs(&["verified", "failed", "inconclusive", "manual_required"])
                .typed(TypeName::String)),
                ("verifierIndependence", enum_strs(&["separate_process", "separate_host", "human"])
                .typed(TypeName::String)),
            ])
            .required(["verificationId", "verificationResultRef", "verificationResultDigest", "verdict", "verifierIndependence"])
            .closed()),
            ("payloadDelivery", object([
                ("deliveryId", def_ref("namespacedId")),
                ("contentRef", def_ref("blobRef")),
                ("contentDigest", def_ref("digest")),
                ("partial", boolean()),
                ("verificationId", one_of(vec![
                    def_ref("namespacedId"),
                    null_type(),
                ])
                .describe("Required when the delivery is presented as a completed task; a model self-report alone never fills this.")),
                ("pendingItems", array_of(
                    string()
                    .max_len(512),
                )),
            ])
            .required(["deliveryId", "contentRef", "contentDigest", "partial"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("partial", const_bool(false)),
                    ])
                    .required(["partial"]),
                    properties_only([
                        ("verificationId", def_ref("namespacedId")),
                    ])
                    .required(["verificationId"]),
                ),
            ])),
            ("payloadCancelResolution", cancel_payload_node()),
            ("toolResolution", tool_resolution_node()),
            // The resolution node borrows these three; the events document has to be
            // self-contained for a validator to resolve them.
            ("toolEffectClass", tool_effect_class_node()),
            ("toolOutcome", tool_outcome_node()),
            ("pairState", pair_state_node()),
            ("payloadTurnTerminal", object([
                ("turnId", def_ref("namespacedId")),
                ("terminalState", enum_strs(&["completed", "failed", "cancelled", "budget_exhausted", "delivered_unverified"])
                .typed(TypeName::String)),
                ("reasonCodes", array_of(
                    def_ref("reasonCode"),
                )
                .min_items(1)
                .describe("The same structured array is what UI, session log, job record and headless output report.")),
                ("verificationId", one_of(vec![
                    def_ref("namespacedId"),
                    null_type(),
                ])
                .describe("Required when terminalState is completed. A cancelled branch never calls the model to finalize.")),
                ("quiescence", object([
                    ("cancelRequested", boolean()),
                    ("logicalResultSettled", boolean()),
                    ("executionQuiescent", boolean()
                    .describe("Physical quiescence is reported separately from the logical terminal state and never inferred from it.")),
                    ("sideEffectUnknown", boolean()),
                ])
                .required(["cancelRequested", "logicalResultSettled", "executionQuiescent", "sideEffectUnknown"])
                .closed()),
                ("partialResultsRef", def_ref("blobRef")),
                ("budgetSnapshotRef", one_of(vec![
                    def_ref("blobRef"),
                    null_type(),
                ])
                .describe("The budget snapshot a `budget_exhausted` terminal is about. A separate field from `partialResultsRef` on purpose: that one is verified partial *results*, and a resource reading is not work that survived. The blob names itself with `recordKind: budget_snapshot`.")),
                ("usage", object([
                    ("requests", array_of(
                        def_ref("usageBlock"),
                    )
                    .max_items(64)
                    .describe("Every request this turn booked, in booking order — measured rows and explicitly missing ones alike. A turn whose requests were not all recorded must not be able to claim a total: the rows are the decomposable fact, the totals are derived from them (context.md L1).")),
                    ("usageComplete", boolean()
                    .describe("True iff every logical request's latest attempt carried a provider report (context.md L9). False is a statement about the rows, never a reason to hide them.")),
                    ("missingRequestIds", array_of(
                        def_ref("namespacedId"),
                    )
                    .describe("Logical request ids whose latest attempt carried no provider report. Listed here so a reader does not have to re-derive L9 from the rows.")),
                ])
                .required(["requests", "usageComplete", "missingRequestIds"])
                .closed()
                .describe("The closed per-request ledger of this turn. Optional for records written by a build that had no such ledger, so old stores stay readable.")),
                ("pendingItems", array_of(
                    string()
                    .max_len(512),
                )),
                ("finalizationAttempts", integer()
                .min(0)
                .max(3)
                .describe("Number of bounded finalization/continuation attempts this turn consumed (0..=3).")),
            ])
            .required(["turnId", "terminalState", "reasonCodes"])
            .closed()
            .and_all_of(vec![
                when(
                    properties_only([
                        ("terminalState", const_str("completed")),
                    ])
                    .required(["terminalState"]),
                    properties_only([
                        ("verificationId", def_ref("namespacedId")),
                    ])
                    .required(["verificationId"]),
                ),
                when(
                    properties_only([
                        ("terminalState", const_str("cancelled")),
                    ])
                    .required(["terminalState"]),
                    properties_only([
                        ("finalizationAttempts", const_int(0)),
                    ])
                    .required(["finalizationAttempts"]),
                ),
                // The fifth state (W30-N07): an answer was delivered and nothing
                // independently judged it. The event contract carries no loopExit, so the
                // two facts it must pin are the ones a cheap `completed` would have to
                // fake: the verification reference is present and *null* (never a value),
                // and the only admitted reason code names the missing criterion.
                when(
                    properties_only([
                        ("terminalState", const_str("delivered_unverified")),
                    ])
                    .required(["terminalState"]),
                    properties_only([
                        ("reasonCodes", def_ref("deliveredUnverifiedReasonCodes")),
                        ("verificationId", null_type()),
                    ])
                    .required(["verificationId"]),
                ),
            ])),
            ("deliveredUnverifiedReasonCodes", array_of(
                all_of(vec![
                    def_ref("reasonCode"),
                    properties_only([
                        ("code", const_str("delivered_without_criteria")),
                        ("detail", string()
                        .min_len(1)
                        .max_len(1024)),
                    ])
                    .required(["code", "detail"]),
                ]),
            )
            .min_items(1)
            .unique()),
            ("reasonCode", object([
                ("code", string()
                .min_len(3)
                .max_len(96)
                .pattern("^[a-z][a-z0-9_]{2,95}$")),
                ("detail", string()
                .max_len(1024)),
                ("retryable", boolean()),
            ])
            .required(["code"])
            .closed()),
            // One file an execution left behind, as the execution's own scan measured it.
            // One definition for all three lists: they carry the same shape in the payload
            // (a `ToolArtifactEntry`), and `previousSha256` is simply absent where there was
            // no earlier byte to name.
            ("toolArtifactEntry", object([
                ("path", string()
                .min_len(1)
                .max_len(512)
                .describe("Absolute path, forward slashes, in the form the artifact manifest and the checker take. A longer path is not cut in half — a path cut in half names nothing — the entry is left out and counted in `dropped`.")),
                ("sha256", def_ref("digest")
                .describe("The digest of the bytes the execution left at this path, as the execution's own scan read them.")),
                ("bytes", integer()
                .min(0)
                .describe("Their size, so a reader can tell a stub from a report.")),
                ("previousSha256", def_ref("digest")
                .describe("The digest the file carried before the execution. Absent for an addition and for a removal: \"this overwrote a real file\" and \"this created one\" stay different facts without a second scan.")),
            ])
            .required(["path", "sha256", "bytes"])
            .closed()),
            ("toolArtifactRefusal", object([
                ("path", string()
                .min_len(1)
                .max_len(512)),
                ("reason", string()
                .min_len(1)
                .max_len(96)
                .describe("The scan's own reason code (`workspace_link_not_followed`, `workspace_file_too_large`, `workspace_scan_limit_reached`, `workspace_entry_unreadable`, …). A code rather than prose, because a reader filters on it.")),
            ])
            .required(["path", "reason"])
            .closed()),
            ("toolArtifactDropped", object([
                ("added", integer()
                .min(0)),
                ("modified", integer()
                .min(0)),
                ("removed", integer()
                .min(0)),
                ("refused", integer()
                .min(0)),
            ])
            .required(["added", "modified", "removed", "refused"])
            .closed()
            .describe("How many entries of each list of `payloadToolResult.artifacts` the bounds removed. All zero exactly when nothing was dropped — which is what lets `complete: false` name the loss instead of just implying one.")),
        ],
    )
}
